"""The small local email filter model: same decisions as the AI filter, no AI request, AI filter as fallback."""
import importlib.util
import time
from pathlib import Path

import pytest

from app.config import ROOT
from app.core.email_student import StudentFilter, decide
from app.core.email_watch import state
from app.core.tasks_util import drain
from tests.test_email_watch import ALERT_REPLY, filter_calls, make, rows, wait_for

TH = {"job": 0.5, "todo": 0.5, "junk": 0.5, "rule": 0.5}
CKPT = ROOT / "research" / "email_filter" / "runs" / "enc_minilm_gt"


def test_decide_follows_the_ai_filters_order():
    p = lambda **kw: {"job": 0, "todo": 0, "junk": 0, "rules": [], **kw}  # noqa: E731
    assert decide(p(rules=[0.1, 0.9], junk=0.9), TH, 2) == (True, 4)  # their own rule wins, even over junk
    assert decide(p(job=0.9, junk=0.9), TH, 2) == (False, 0)           # junk vetoes job / to-do
    assert decide(p(job=0.9), TH, 2) == (True, 1)
    assert decide(p(todo=0.9), TH, 2) == (True, 2)
    assert decide(p(job=0.4, todo=0.4), TH, 2) == (False, 0)


class FakeStudent:
    def __init__(self, answer):
        self.answer, self.seen = answer, []

    def check(self, email, wants, n_builtin):
        self.seen.append((email["subject"], list(wants)))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer(email) if callable(self.answer) else self.answer


async def check_mail(s, owner):
    await s.tools.get("email_watch").run(s.context(owner), action="add", want="mails from Prof. Rao")
    s.registry.update_settings(owner.id, {"email_watch": {**state(s, owner.id), "last_check": time.time() - 3600}})
    await s.email_watch.tick()
    await drain()


async def test_local_model_filters_without_ai_calls(tmp_path):
    s, owner, _ = await make(tmp_path)
    try:
        s.email_watch.student = FakeStudent(lambda e: (True, 1) if "Infosys" in e["subject"] else (False, 0))
        await check_mail(s, owner)
        assert await wait_for(lambda: ALERT_REPLY in rows(s, owner, "assistant"))
        assert filter_calls(s) == []  # no AI filter requests at all
        assert ("Infosys drive: register by tonight", ["mails from Prof. Rao"]) in s.email_watch.student.seen
        note = next(r for r in rows(s, owner, "user") if r.startswith("[Email alert"))
        assert "Infosys drive" in note and "50% off" not in note
    finally:
        await s.stop()


@pytest.mark.parametrize("answer", [None, RuntimeError("model broke")])
async def test_falls_back_to_the_ai_filter(tmp_path, answer):
    s, owner, _ = await make(tmp_path)
    try:
        s.email_watch.student = FakeStudent(answer)  # None = model unavailable
        await check_mail(s, owner)
        assert await wait_for(lambda: ALERT_REPLY in rows(s, owner, "assistant"))
        assert len(filter_calls(s)) == 2
    finally:
        await s.stop()


async def test_setting_turns_it_on(tmp_path):
    s, _, _ = await make(tmp_path, email_filter_model="research/email_filter/runs/enc_minilm_gt")
    try:
        assert s.email_watch.student.path == CKPT  # relative paths are relative to the project
    finally:
        await s.stop()
    s, _, _ = await make(tmp_path / "off")
    try:
        assert s.email_watch.student is None
    finally:
        await s.stop()


def test_missing_checkpoint_means_ai_filter(tmp_path):
    f = StudentFilter(tmp_path / "nope")
    assert f.check({"from_raw": "a", "subject": "b", "body": "c"}, [], 2) is None


@pytest.mark.slow
@pytest.mark.skipif(not (CKPT / "config.json").exists() or importlib.util.find_spec("transformers") is None,
                    reason="checkpoint only exists on the machine it was trained on")
def test_real_checkpoint():
    f = StudentFilter(CKPT)
    assert f.load()
    mail = lambda frm, subj, body: {"from_raw": frm, "subject": subj, "body": body}  # noqa: E731
    assert f.check(mail("Placement Cell <tpo@college.edu>", "Infosys drive: register by tonight",
                        "All eligible students must register on the portal by 11:59 PM today."), [], 2)[0]
    assert not f.check(mail("Shop <deals@shop.com>", "50% off everything", "Big sale, ends soon!"), [], 2)[0]
    assert f.check(mail("Prof. Rao <rao@college.edu>", "Lab notes", "Notes from today's lab attached."),
                   ["mails from Prof. Rao"], 2) == (True, 3)
