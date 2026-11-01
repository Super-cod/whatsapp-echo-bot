"""Make a layer-pruned copy of a GGUF without re-quantising: the kept blocks' tensors are copied byte for byte
(still the original Q4_K / Q6_K data), blocks are renumbered and llama.block_count is updated. The source file
is opened read-only. The result can be loaded by Ollama with `ollama create` (see deploy/).

    .venv/Scripts/python.exe prune_gguf.py --drop 20 22 25 --out runs/gguf/llama3b_drop3.gguf
"""
import argparse
from pathlib import Path

from gguf import GGUFReader, GGUFValueType, GGUFWriter

from llama_engine import ollama_blob


def prune(src: Path, out: Path, drop: set[int]):
    rd = GGUFReader(str(src), "r")
    arch = bytes(rd.fields["general.architecture"].parts[-1]).decode()
    n = int(rd.fields[f"{arch}.block_count"].parts[-1][0])
    keep = [i for i in range(n) if i not in drop]
    remap = {old: new for new, old in enumerate(keep)}
    out.parent.mkdir(parents=True, exist_ok=True)
    w = GGUFWriter(str(out), arch=arch)
    for f in rd.fields.values():
        if f.name.startswith("GGUF.") or f.name == "general.architecture":
            continue
        vtype = f.types[0]
        val = f.contents()
        if f.name == f"{arch}.block_count":
            val = len(keep)
        elif vtype == GGUFValueType.ARRAY and f.name.startswith(f"{arch}.") and isinstance(val, list) and len(val) == n:
            val = [val[i] for i in keep]  # per-layer hyper-parameter arrays, if any
        sub = f.types[-1] if vtype == GGUFValueType.ARRAY else None
        w.add_key_value(f.name, val, vtype, sub_type=sub)
    tensors = []
    for t in rd.tensors:
        name = t.name
        if name.startswith("blk."):
            i = int(name.split(".")[1])
            if i in drop:
                continue
            name = f"blk.{remap[i]}." + name.split(".", 2)[2]
        tensors.append((name, t))
    for name, t in tensors:
        w.add_tensor_info(name, t.data.shape, t.data.dtype, t.data.nbytes, t.tensor_type)
    w.write_header_to_file()
    w.write_kv_data_to_file()
    w.write_ti_data_to_file()
    for _, t in tensors:
        w.write_tensor_data(t.data)
    w.close()
    print(f"wrote {out} with {len(keep)}/{n} blocks ({out.stat().st_size / 2**20:.0f} MB)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="llama3.2:3b")
    ap.add_argument("--drop", type=int, nargs="+", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    prune(ollama_blob(a.model), Path(a.out), set(a.drop))
