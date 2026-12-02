"""
Offline tests for the agent loop's stop paths: answer, timeout, error.

No credentials needed. Run with: python tests/test_loop.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.llm import ModelTurn, ToolCall  # noqa: E402
from agent.loop import run  # noqa: E402
from agent.tools import ToolResult  # noqa: E402


class FakeLLM:
    """Shaped like AnthropicLLM: appends tool_use blocks to history, so the
    history-repair path is exercised the way the real API would see it."""

    def __init__(self, turns):
        # each turn is ("sql", "SELECT ...") to call run_sql, or a str answer
        self.turns = list(turns)

    def turn(self, system, messages, tools, timeout=None):
        item = self.turns.pop(0)
        if isinstance(item, str):
            messages.append({"role": "assistant", "content": [{"type": "text", "text": item}]})
            return ModelTurn(text=item)
        sql, call_id = item[1], f"t{len(self.turns)}"
        messages.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": call_id, "name": "run_sql", "input": {"sql": sql}}]})
        return ModelTurn(tool_calls=[ToolCall(call_id, "run_sql", {"sql": sql})])


class FakeToolbox:
    def __init__(self, delay=0.0, boom=False):
        self.delay, self.boom = delay, boom

    def run_sql(self, sql):
        if self.boom:
            raise ConnectionError("warehouse unreachable")
        time.sleep(self.delay)
        return ToolResult("n\n42")


def assert_history_valid(msgs):
    """Every tool_use is answered, and the turn ends on the assistant."""
    assert msgs[-1]["role"] == "assistant", msgs[-1]
    used = {b["id"] for m in msgs if m["role"] == "assistant" and isinstance(m["content"], list)
            for b in m["content"] if b.get("type") == "tool_use"}
    answered = {b["tool_use_id"] for m in msgs if m["role"] == "user" and isinstance(m["content"], list)
                for b in m["content"]}
    assert used <= answered, used - answered


def test_answers():
    hist = []
    tr = run("q", FakeLLM([("sql", "SELECT 42"), "It is 42."]), toolbox=FakeToolbox(), history=hist)
    assert tr.stop_reason == "answered" and tr.answer == "It is 42."
    assert all(s.ms >= 0 for s in tr.steps)
    assert_history_valid(hist)


def test_timeout_stops_and_keeps_history_valid():
    hist = []
    # each query takes 0.2s; the budget is 0.3s, so the second step times out
    tr = run("q", FakeLLM([("sql", "SELECT 1"), ("sql", "SELECT 2"), ("sql", "SELECT 3"), "done"]),
             toolbox=FakeToolbox(delay=0.2), history=hist, time_limit=0.3)
    assert tr.stop_reason == "timeout", tr.stop_reason
    assert tr.answer is None
    assert any(s.args.get("sql") == "SELECT 1" for s in tr.steps)  # query kept for later tuning
    assert_history_valid(hist)
    # the next question in the same chat still works
    tr2 = run("q2", FakeLLM(["fine"]), toolbox=FakeToolbox(), history=hist)
    assert tr2.stop_reason == "answered"


def test_error_is_recorded_not_raised():
    hist = []
    tr = run("q", FakeLLM([("sql", "SELECT 1")]), toolbox=FakeToolbox(boom=True), history=hist)
    assert tr.stop_reason == "error"
    assert "warehouse unreachable" in tr.error
    assert '"stop_reason": "error"' in tr.to_json()
    tr.steps[0].output = "x" * 5000            # a huge tool result stays loggable
    assert len(tr.to_json()) < 2000 and "[5000 chars]" in tr.to_json()
    assert_history_valid(hist)


def test_query_result_parses_back_to_a_table():
    from agent.tools import parse_rows
    text = ("MCC | MRCH_ID | VOLUME | SHARE\n"
            "0742 | 1113 | 41960 | 0.1234\n"
            "5812 | 1002 | 124442 | NULL\n"
            "...truncated at 50 rows")
    cols, rows = parse_rows(text)
    assert cols == ["MCC", "MRCH_ID", "VOLUME", "SHARE"]
    assert rows[0] == ["0742", 1113, 41960, 0.1234]          # a padded code keeps its zero
    assert rows[1][3] is None
    _, rows = parse_rows("CODE | AMT\n05 | 1.5\n38 | 2")
    assert [r[0] for r in rows] == ["05", "38"]             # one code makes the column text
    assert [r[1] for r in rows] == [1.5, 2.0]               # one float makes it all floats
    assert parse_rows("VOLUME\n696570.28") is None         # one row: a sentence, not a table
    assert parse_rows("0 rows. The query ran but matched nothing.") is None

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
