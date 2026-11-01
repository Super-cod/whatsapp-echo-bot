"""Run the user's actual llama3.2:3b weights (the Q4_K_M GGUF that Ollama serves) in PyTorch, layer by layer,
so a 4 GB GPU can do structural analysis (layer / head / neuron ablation, gradient importance).

The GGUF is only READ. `extract` dequantises it once into fp16 safetensors under runs/llama3b_f16/ (one file per
layer) and records every tensor's quant type and weight statistics. llama.cpp stores q/k rows permuted for its
RoPE layout; that is undone here so the stock HF LlamaDecoderLayer can be used.

Scoring: the production prompt is rendered with Ollama's exact llama3.2 template; the model's answer JSON is
teacher-forced and at each answer slot ("job", "todo", "junk", "r1"...) we read logit(" true") - logit(" false").
The slot decisions go through the same rule as app.core.email_watch.parse_match.
"""
import json
import math
import subprocess
from pathlib import Path

import numpy as np
import torch

HERE = Path(__file__).parent
F16 = HERE / "runs" / "llama3b_f16"
HF_REPO = "unsloth/Llama-3.2-3B-Instruct"  # config + tokenizer only (same tokenizer/arch as Meta's)
OLLAMA_SYSTEM = "Cutting Knowledge Date: December 2023\n\n"


def ollama_blob(model="llama3.2:3b") -> Path:
    import os
    if os.environ.get("GGUF_PATH"):  # a copy of the same blob on a machine without Ollama
        return Path(os.environ["GGUF_PATH"])
    mf = subprocess.run(["ollama", "show", model, "--modelfile"], capture_output=True, text=True).stdout
    line = next(l for l in mf.splitlines() if l.startswith("FROM "))
    return Path(line[5:].strip())


def _unpermute(w, n_head):
    return w.reshape(n_head, w.shape[0] // n_head // 2, 2, *w.shape[1:]).swapaxes(1, 2).reshape(w.shape)


GG2HF = {"attn_norm": "input_layernorm", "ffn_norm": "post_attention_layernorm", "attn_q": "self_attn.q_proj",
         "attn_k": "self_attn.k_proj", "attn_v": "self_attn.v_proj", "attn_output": "self_attn.o_proj",
         "ffn_gate": "mlp.gate_proj", "ffn_up": "mlp.up_proj", "ffn_down": "mlp.down_proj"}


def extract(model="llama3.2:3b"):
    """GGUF -> per-layer fp16 safetensors + a weight report (quant types, distributions)."""
    from gguf import GGUFReader
    from gguf.quants import dequantize
    from safetensors.torch import save_file

    F16.mkdir(parents=True, exist_ok=True)
    rd = GGUFReader(str(ollama_blob(model)))
    n_head = int(rd.fields["llama.attention.head_count"].parts[-1][0])
    n_kv = int(rd.fields["llama.attention.head_count_kv"].parts[-1][0])
    layers, glob, report = {}, {}, []
    for t in rd.tensors:
        w = dequantize(t.data, t.tensor_type).astype(np.float32)
        w = w.reshape(tuple(int(x) for x in reversed(t.shape)) if w.ndim > 1 or len(t.shape) > 1 else -1)
        name = t.name
        if name.startswith("blk."):
            _, i, kind, _ = name.split(".", 3)
            if kind == "attn_q":
                w = _unpermute(w, n_head)
            elif kind == "attn_k":
                w = _unpermute(w, n_kv)
            layers.setdefault(int(i), {})[GG2HF[kind] + ".weight"] = torch.from_numpy(w).half()
            if len(layers[int(i)]) == len(GG2HF):  # layer complete -> write it and free the RAM
                save_file(layers.pop(int(i)), str(F16 / f"layer_{i}.safetensors"))
        else:
            glob[name] = torch.from_numpy(w).half() if name != "rope_freqs.weight" else torch.from_numpy(w)
        flat = w.ravel()
        sd = float(flat.std()) or 1e-12
        report.append({"name": name, "qtype": t.tensor_type.name, "shape": list(w.shape),
                       "n_bytes": int(t.n_bytes), "mean": float(flat.mean()), "std": sd,
                       "absmax": float(np.abs(flat).max()),
                       "kurtosis": float(((flat - flat.mean()) ** 4).mean() / sd ** 4),
                       "frac_gt_6sd": float((np.abs(flat - flat.mean()) > 6 * sd).mean())})
    assert not layers, f"incomplete layers: {list(layers)}"
    save_file(glob, str(F16 / "global.safetensors"))
    (F16 / "weights_report.json").write_text(json.dumps(report, indent=1))
    print(f"extracted {len(list(F16.glob('layer_*.safetensors')))} layers to {F16}")


def hf_config():
    from huggingface_hub import hf_hub_download
    from transformers import AutoConfig, AutoTokenizer
    for f in ("config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"):
        hf_hub_download(HF_REPO, f)
    cfg = AutoConfig.from_pretrained(HF_REPO)
    cfg._attn_implementation = "sdpa"
    return cfg, AutoTokenizer.from_pretrained(HF_REPO)


class Engine:
    """Layer-streaming Llama. keep_on_gpu layers stay resident; the rest are loaded per pass from disk."""

    def __init__(self, keep_on_gpu=10, dev="cuda"):
        from safetensors.torch import load_file
        from transformers.models.llama.modeling_llama import LlamaRMSNorm, LlamaRotaryEmbedding
        self.cfg, self.tok = hf_config()
        self.dev = dev
        g = load_file(str(F16 / "global.safetensors"))
        self.embed = g["token_embd.weight"]  # CPU fp16; tied output head
        self.out_head = self.embed.to(dev)
        self.norm = LlamaRMSNorm(self.cfg.hidden_size, eps=self.cfg.rms_norm_eps).half().to(dev)
        self.norm.weight.data = g["output_norm.weight"].to(dev)
        self.rotary = LlamaRotaryEmbedding(self.cfg).to(dev)
        self.n_layers = self.cfg.num_hidden_layers
        self.cache = {}
        self.keep = keep_on_gpu
        self.hooks = {}  # layer -> dict(head_mask=Tensor[n_head], neuron_mask=Tensor[ffn])
        self._true = self.tok.encode(" true", add_special_tokens=False)
        self._false = self.tok.encode(" false", add_special_tokens=False)
        assert len(self._true) == 1 and len(self._false) == 1, (self._true, self._false)
        self._true, self._false = self._true[0], self._false[0]

    def layer(self, i):
        from safetensors.torch import load_file
        from transformers.models.llama.modeling_llama import LlamaDecoderLayer
        if i in self.cache:
            return self.cache[i]
        m = LlamaDecoderLayer(self.cfg, i).half()
        m.load_state_dict(load_file(str(F16 / f"layer_{i}.safetensors")), strict=True)
        m = m.to(self.dev).eval()
        for p in m.parameters():
            p.requires_grad_(False)
        if len(self.cache) < self.keep:
            self.cache[i] = m
        return m

    # ---- prompt / answer -------------------------------------------------------------------------
    def render(self, user_content: str) -> str:
        return ("<|begin_of_text|><|start_header_id|>system<|end_header_id|>\n\n" + OLLAMA_SYSTEM + "<|eot_id|>"
                "<|start_header_id|>user<|end_header_id|>\n\n" + user_content + "<|eot_id|>"
                "<|start_header_id|>assistant<|end_header_id|>\n\n")

    def answer_tokens(self, prompt: str, keys, values):
        """ids for prompt + teacher-forced answer, and the positions whose next-token logits pick each value."""
        ids = self.tok.encode(self.render(prompt), add_special_tokens=False)
        pos = []
        for j, (k, v) in enumerate(zip(keys, values)):
            ids += self.tok.encode(("{" if j == 0 else ", ") + f'"{k}":', add_special_tokens=False)
            pos.append(len(ids) - 1)
            ids.append(self._true if v else self._false)
        ids += self.tok.encode("}", add_special_tokens=False)
        return ids, pos

    # ---- forward ---------------------------------------------------------------------------------
    def _install(self, m, i):
        hs = []
        spec = self.hooks.get(i) or {}
        hd = self.cfg.hidden_size // self.cfg.num_attention_heads
        if spec.get("head_mask") is not None:
            hm = spec["head_mask"]
            hs.append(m.self_attn.o_proj.register_forward_pre_hook(
                lambda mod, a: ((a[0].view(*a[0].shape[:-1], -1, hd) * hm.view(-1, 1).to(a[0].dtype))
                                .view(a[0].shape),)))
        if spec.get("neuron_mask") is not None:
            nm = spec["neuron_mask"]
            hs.append(m.mlp.down_proj.register_forward_pre_hook(lambda mod, a: (a[0] * nm.to(a[0].dtype),)))
        return hs

    def forward_many(self, id_lists, skip=(), grad_masks=False, record_io=False):
        """Run several sequences layer by layer. Returns final hidden states (list), optionally the per-layer
        cosine similarity between each layer's input and output (Block Influence)."""
        hs = [self.embed[torch.tensor(ids)].to(self.dev).unsqueeze(0) for ids in id_lists]
        pe = []
        for h in hs:
            p = torch.arange(h.shape[1], device=self.dev).unsqueeze(0)
            pe.append((p, self.rotary(h, p)))
        bi = {}
        for i in range(self.n_layers):
            if i in skip:
                continue
            m = self.layer(i)
            handles = self._install(m, i)
            sims = []
            with torch.set_grad_enabled(grad_masks):
                for k, h in enumerate(hs):
                    out = m(h, attention_mask=None, position_ids=pe[k][0], position_embeddings=pe[k][1])
                    out = out[0] if isinstance(out, tuple) else out
                    if record_io:
                        sims.append(torch.nn.functional.cosine_similarity(h[0].float(), out[0].float(), dim=-1)
                                    .mean().item())
                    hs[k] = out
            for hd in handles:
                hd.remove()
            if record_io:
                bi[i] = 1 - float(np.mean(sims))
        return hs, bi

    def slot_margins(self, hs, positions):
        """logit(true)-logit(false) at each answer slot, per sequence."""
        out = []
        for h, pos in zip(hs, positions):
            x = self.norm(h[0, pos])
            logits = x @ self.out_head.T
            out.append((logits[:, self._true] - logits[:, self._false]).float())
        return out


def decide(keys, margins, n_rules):
    """parse_match's rule over slot decisions (margin > 0 == "true")."""
    v = {k: float(m) > 0 for k, m in zip(keys, margins)}
    if any(v.get(f"r{i}") for i in range(1, n_rules + 1)):
        return True
    if v.get("junk"):
        return False
    return bool(v.get("job") or v.get("todo"))


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["extract"]:
        extract()
