"""Feeling reactions come from a local embedding picker: no LLM requests, never in the way of a reply."""
import importlib.util

import numpy as np
import pytest

from app.channels.base import IncomingMessage
from app.core.reaction_picker import ReactionPicker, feeling_budget_ok, should_skip
from app.core.tasks_util import drain
from app.main import build_services
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, call, text
from tests.test_work_reactions import FakeSearch

YAML = """emojis: {funny: "😂", thanks: "🙏", celebrate: "🎉", greet: "👋", serious: null}
examples:
  funny: [haha, haha lol, lol]
  thanks: [thanks, thanks yaar, thank thanks]
  celebrate: [yay won, won, yay]
  greet: [hi, hello, hi there]
  serious: [hospital, hospital died, died]
"""
KEYS = {"haha": 0, "lol": 0, "thanks": 1, "thank": 1, "yay": 2, "won": 2, "hi": 3, "hello": 3,
        "hospital": 4, "died": 4}


def fake_embed(texts):
    """Deterministic 'embedding': one dimension per keyword group plus a small shared one."""
    out = np.zeros((len(texts), 6), dtype=np.float32)
    for i, t in enumerate(texts):
        out[i, 5] = 0.3
        for w in t.lower().split():
            if w in KEYS:
                out[i, KEYS[w]] += 1
    return out / np.linalg.norm(out, axis=1, keepdims=True)


def make_picker(tmp_path, embedder=fake_embed, **kw):
    path = tmp_path / "examples.yaml"
    if not path.exists():
        path.write_text(YAML, encoding="utf-8")
    return ReactionPicker("fake-model", examples_path=path, cache_dir=tmp_path / "cache", embedder=embedder, **kw)


def test_decide_threshold_margin_and_serious(tmp_path):
    p = make_picker(tmp_path, threshold=0.65, margin=0.05)
    assert p.decide({"funny": 0.9, "thanks": 0.5}) == ("funny", "ok")
    assert p.decide({"funny": 0.6, "thanks": 0.1})[0] is None                 # below threshold
    assert p.decide({"funny": 0.80, "thanks": 0.78})[0] is None               # too close to call
    assert p.decide({"serious": 0.9, "funny": 0.7}) == (None, "serious")      # blocks, never reacts
    assert p.decide({"funny": 0.7, "thanks": 0.2}, threshold=0.75)[0] is None  # overrides for tuning


def test_pick_with_fake_embedder(tmp_path):
    p = make_picker(tmp_path)
    assert p.pick_reaction("haha")[0] == "😂"
    assert p.pick_reaction("thanks yaar")[0] == "🙏"
    emoji, info = p.pick_reaction("hospital")
    assert emoji is None and info["reason"] == "serious"
    assert p.pick_reaction("haha hospital hospital")[0] is None   # serious outweighs the joke
    assert p.pick_reaction("book a ticket to delhi")[0] is None   # matches nothing
    assert p.pick_reaction("haha yay")[0] is None                 # two classes tie: no guess
    assert set(info["scores"]) == {"funny", "thanks", "celebrate", "greet", "serious"}


def test_never_raises(tmp_path, caplog):
    def broken(texts):
        raise RuntimeError("model download failed")
    p = make_picker(tmp_path, embedder=broken)
    assert p.pick_reaction("haha")[0] is None
    assert p.pick_reaction("haha")[0] is None
    assert caplog.text.count("Reaction picker disabled") == 1  # logged once

    calls = {"n": 0}

    def flaky(texts):
        calls["n"] += 1
        if calls["n"] > 2:  # loads fine (examples + warm-up), then breaks on a real message
            raise ValueError("boom")
        return fake_embed(texts)
    (tmp_path / "b").mkdir()
    p2 = make_picker(tmp_path / "b", embedder=flaky)
    emoji, info = p2.pick_reaction("haha")
    assert emoji is None and info["reason"].startswith("error")


def test_examples_are_cached_and_rebuilt_when_the_yaml_changes(tmp_path):
    seen = []

    def counting(texts):
        if len(texts) > 1:  # embedding the examples (single texts are the model warm-up)
            seen.append(len(texts))
        return fake_embed(texts)
    make_picker(tmp_path, embedder=counting).load()
    assert (tmp_path / "cache" / "reaction_examples.npz").exists() and seen == [15]
    make_picker(tmp_path, embedder=counting).load()
    assert seen == [15]                                     # cache hit: examples not embedded again
    (tmp_path / "examples.yaml").write_text(YAML.replace("[hi, hello, hi there]", "[hi, hello]"), encoding="utf-8")
    make_picker(tmp_path, embedder=counting).load()
    assert seen == [15, 14]                                 # YAML edited -> rebuilt


def test_skip_rules():
    yn = {"yes", "no", "ok"}
    assert should_skip("", has_media=True) == "media only"
    assert should_skip("haha", button_id="appr:1:yes") == "button tap"
    assert should_skip("Yes!", yes_no_words=yn) == "yes/no"
    assert should_skip("123 456") == "only digits"
    assert should_skip("k") == "too short"
    assert should_skip("haha lol") is None


async def started(tmp_path, script, **kw):
    s = build_services(make_settings(tmp_path / "s", **{"reactions": "off", "feeling_reactions": True,
                                                        "batch_window_seconds": 0.3, **kw}),
                       llm=FakeLLM(script), tools=[FakeSearch()])
    s.reaction_picker = make_picker(tmp_path)
    await s.start()
    return s


async def say(s, mid, msg):
    await s.gateway.receive(IncomingMessage("local", OWNER, mid, msg))
    await drain()
    await s.queue.run_until_idle()


def reactions(s):
    return [(e["emoji"], e["message_id"]) for e in s.channels["local"].sent if e["type"] == "reaction"]


async def test_feeling_reaction_is_instant_and_costs_no_llm_call(tmp_path):
    s = await started(tmp_path, lambda m, t: text("haha nice one"))
    try:
        await say(s, "m1", "haha lol")
        assert reactions(s) == [("😂", "m1")]
        assert len(s.llm.calls) == 1  # just the reply; the reaction cost nothing
        ctx = s.context(s.registry.by_phone(OWNER))
        assert ctx.db.one("SELECT reaction FROM messages WHERE role='user'")["reaction"] == "😂"
        assert s.llm.calls[0]["messages"][-1]["content"].endswith("[You reacted 😂 to this]")
        assert all(t is None or "react_to_message" not in str(t) for t in [c["tools"] for c in s.llm.calls])
    finally:
        await s.stop()


async def test_budget_one_feeling_reaction_per_four_messages(tmp_path):
    s = await started(tmp_path, lambda m, t: text("😄"))
    try:
        for i in range(1, 10):
            await say(s, f"m{i}", "haha")
        assert [mid for _, mid in reactions(s)] == ["m1", "m5", "m9"]
    finally:
        await s.stop()


async def test_feeling_reaction_means_no_work_reaction(tmp_path):
    s = await started(tmp_path, [call("web_search", query="memes"), text("here you go")], work_reactions=True)
    try:
        await say(s, "m1", "haha lol")
        assert reactions(s) == [("😂", "m1")]   # 👀 skipped: one reaction per message
    finally:
        await s.stop()
    s = await started(tmp_path / "x", [call("web_search", query="ipl"), text("CSK won")], work_reactions=True)
    try:
        await say(s, "m1", "search the ipl score")
        assert reactions(s) == [("👀", "m1")]   # no feeling -> the work reaction as before
    finally:
        await s.stop()


async def test_reaction_can_be_the_whole_reply(tmp_path):
    s = await started(tmp_path, [text("")])
    try:
        await say(s, "m1", "thanks yaar")
        assert reactions(s) == [("🙏", "m1")]
        assert not [e for e in s.channels["local"].sent if e["type"] == "text"]  # no "🤔", no text
        ctx = s.context(s.registry.by_phone(OWNER))
        assert ctx.db.one("SELECT content FROM messages WHERE role='assistant'")["content"] == "(reacted 🙏)"
    finally:
        await s.stop()


async def test_no_feeling_reaction_on_skipped_or_serious_messages(tmp_path):
    s = await started(tmp_path, lambda m, t: text("ok"))
    try:
        for mid, msg in [("m1", "hospital died"), ("m2", "123456"), ("m3", "yes"), ("m4", "k")]:
            await say(s, mid, msg)
        await s.gateway.receive(IncomingMessage("local", OWNER, "m5", "", media=[{"type": "image", "id": "x"}]))
        await drain()
        assert reactions(s) == []
    finally:
        await s.stop()


async def test_switch_off_and_budget_helper(tmp_path):
    s = await started(tmp_path, lambda m, t: text("ok"), feeling_reactions=False)
    try:
        await say(s, "m1", "haha lol")
        assert reactions(s) == []
        db = s.context(s.registry.by_phone(OWNER)).db
        assert feeling_budget_ok(db, 4, {"😂"})
        db.execute("UPDATE messages SET reaction = '👀' WHERE role = 'user'")
        assert feeling_budget_ok(db, 4, {"😂"})       # work reactions don't use up the budget
        db.execute("UPDATE messages SET reaction = '😂' WHERE role = 'user'")
        assert not feeling_budget_ok(db, 4, {"😂"})
    finally:
        await s.stop()


@pytest.mark.slow
@pytest.mark.skipif(importlib.util.find_spec("sentence_transformers") is None, reason="pip install sentence-transformers")
def test_real_model(tmp_path):
    from app.config import Settings
    s = Settings()
    p = ReactionPicker(s.reaction_model, s.reaction_threshold, s.reaction_margin, cache_dir=tmp_path)
    if not p.load():
        pytest.skip("couldn't load the embedding model (offline?)")
    cases = {"haha bhai kya joke tha": "😂", "finally got the offer letter!!": "🎉", "thank you so much yaar": "🙏",
             "papa hospital mein admit hain": None, "book a train ticket to Delhi": None, "ok": None,
             # Hinglish phrasings that aren't in the examples
             "bhai mera selection ho gaya!!": "🎉", "thanks yaar": "🙏", "internship nahi mili": "😢",
             "papa ki tabiyat kharab hai": None, "mera email check karo": None, "kya kar rahe ho": None}
    got = {t: p.pick_reaction(t) for t in cases}
    wrong = {t: (got[t][0], got[t][1].get("reason"), list(got[t][1].get("scores", {}).items())[:2])
             for t, want in cases.items() if got[t][0] != want}
    assert not wrong, wrong


def test_per_class_minimum_score(tmp_path):
    p = make_picker(tmp_path)
    p.min_score = {"greet": 0.9}
    assert p.decide({"greet": 0.8, "funny": 0.1})[0] is None   # clears 0.65, not greet's own 0.9
    assert p.decide({"greet": 0.95, "funny": 0.1})[0] == "greet"
