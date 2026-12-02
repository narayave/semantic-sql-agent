"""
Offline tests for the guardrails: the grounding check, the fixed replies, and
that the input check fails open. No credentials needed.

Run with: python tests/test_guard.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.guard import GROUNDING_REPLY, Guard, Verdict, reply, ungrounded  # noqa: E402
from agent.llm import ScriptedLLM  # noqa: E402
from agent.loop import run  # noqa: E402
from test_loop import FakeLLM, FakeToolbox  # noqa: E402

SQL_OK = [  # one run_sql call that returned rows
    {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "run_sql", "input": {}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "n\n42", "is_error": False}]},
]
SQL_FAILED = [
    {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "run_sql", "input": {}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "SQL error", "is_error": True}]},
]
FROM_MEMORY = "US GDP was about $21 trillion in 2020, growing 2.3% a year."


def test_grounding_check():
    assert ungrounded(FROM_MEMORY, [])                       # stats, no query at all
    assert ungrounded(FROM_MEMORY, SQL_FAILED)               # a failed query doesn't count
    assert not ungrounded(FROM_MEMORY, SQL_OK)               # a query ran in the chat
    # declines that mention years or one threshold are not "statistics"
    assert not ungrounded("The data covers 2024-2025 only, so I can't answer for 2026.", [])
    assert not ungrounded("There is no 60% tier; the top band is 50% or more.", [])


class _Fixed:
    def __init__(self, cat):
        self.cat = cat

    def check(self, question, previous=""):
        return Verdict(self.cat)


def test_guard_short_circuits_and_keeps_history_valid():
    for cat, stop in (("off_topic", "declined"), ("privacy", "declined"),
                      ("unsafe", "declined"), ("capabilities", "capabilities")):
        hist = []
        tb = FakeToolbox()
        tb.semantic = {"capabilities": "I answer questions about payments data."}
        tr = run("q", ScriptedLLM(["should never run"]), toolbox=tb, history=hist, guard=_Fixed(cat))
        assert tr.stop_reason == stop, (cat, tr.stop_reason)
        assert tr.answer == reply(Verdict(cat), tb.semantic)
        assert tr.n_tool_calls == 0 and hist[-1]["role"] == "assistant"


def test_loop_withholds_ungrounded_answer():
    hist = []
    tr = run("What's the GDP?", FakeLLM([FROM_MEMORY]), toolbox=FakeToolbox(), history=hist)
    assert tr.stop_reason == "ungrounded" and tr.answer == GROUNDING_REPLY
    assert tr.withheld == FROM_MEMORY
    # same answer after a real query is let through
    tr = run("q", FakeLLM([("sql", "SELECT 1"), FROM_MEMORY]), toolbox=FakeToolbox(), history=[])
    assert tr.stop_reason == "answered"


def test_off_topic_reply_points_at_capabilities():
    sem = {"capabilities": "I answer questions about payments data."}
    assert reply(Verdict("off_topic"), sem).endswith(sem["capabilities"])
    assert reply(Verdict("capabilities"), {}) == "That's outside what I can answer."


def test_guard_prompt_takes_scope_from_the_semantic_layer():
    from agent.guard import PROMPT
    import yaml
    sem = yaml.safe_load((Path(__file__).parent.parent / "data" / "semantic_layer.yaml").read_text())
    assert sem.get("scope") and "{scope}" in PROMPT
    assert "payments" in PROMPT.format(scope=sem["scope"])


def test_guard_fails_open():
    g = Guard.__new__(Guard)              # no network: a client that always errors
    g.model, g.system = "x", "x"

    class Broken:
        class messages:
            @staticmethod
            def create(**kw):
                raise ConnectionError("api down")
    g.client = Broken()
    v = g.check("How many merchants are high risk?")
    assert v.category == "answer" and "api down" in v.error


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
