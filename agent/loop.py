"""
The agent loop.

Model picks a tool, reads the result, decides what is next, repeats until it
answers or until it is stopped. Three things in here matter more than the
rest of the repo combined:

  1. the repair path   - a SQL error comes back as a tool result, not an
                         exception, so the model can read it and fix the query
  2. the stop condition - max steps, plus an explicit "say you cannot" rule, so
                         the loop cannot run away
  3. the trace          - every step is recorded, which is what makes failures
                         diagnosable afterwards
"""

from __future__ import annotations

import re
import time

from . import guard as guards
from .llm import ModelTurn, ToolCall
from .tools import TOOL_SCHEMAS, Toolbox
from .trace import Step, Trace

# A runaway guard only; the time limit below is the real budget. 8 was too
# tight: two quoting repairs could leave no step for the final answer.
MAX_STEPS = 12
# Hard per-question budget, so a chat never hangs. Checked between steps and
# passed down as per-call timeouts so one slow LLM call can't overrun it.
TIME_LIMIT_S = 60

# Generic rules for the tool loop. The domain knowledge (units, data quirks,
# definitions, caveats, scope) lives in the semantic layer's `guide`, which
# system_prompt() appends, so it is versioned and reviewed with the terms.
SYSTEM = """You answer questions about a dataset by querying it. This is a
conversation: use earlier turns to resolve follow-ups like "and by month?",
but query again rather than reusing an old number for a changed question.

Rules, in order of importance:

1. Any term that is not literally a column name must be resolved with
   lookup_term BEFORE you write SQL for it. Business terms have exact
   definitions that you will otherwise get wrong. Guessing is the single most
   common failure here.
2. Inspect the schema with get_schema before writing SQL against a table.
   The column notes carry warnings that change how a column must be queried.
   Never conclude the data lacks something until you've looked.
3. If run_sql returns an error, read the error and fix the query. Do not repeat
   the same statement.
4. When you have the number, state it in one or two sentences and stop. Give
   the figure, and name any definition you applied that a reader might assume
   differently. When your final query returns several rows (a ranking, a
   comparison, a breakdown), the reader sees them as a table below your
   answer: do NOT list the rows. Give the takeaway, name the top one or two
   with their figures, and point out anything the table won't make obvious.
   A runner-up you mention is context, not your answer: when the user later
   says "your answer" or "those two", they mean the one you answered with.
   Give percentages to 2 decimal places (38.62%) and counts as whole numbers
   (124,442). Round shares in SQL to no fewer than 4 decimals (0.3862), or 2
   as a percent, so the prose and the table agree.
5. If you cannot answer with these tools, say so plainly and say what is
   missing. A wrong answer is worse than no answer."""


def system_prompt(tb) -> str:
    sem = getattr(tb, "semantic", None) or {}
    parts = [SYSTEM]
    if sem.get("guide"):
        parts.append(sem["guide"].strip())
    if sem.get("terms"):
        parts.append("Defined terms (use lookup_term): " + ", ".join(sorted(sem["terms"])))
    return "\n\n".join(parts)


def run(question: str, llm, toolbox: Toolbox | None = None,
        max_steps: int = MAX_STEPS, verbose: bool = False,
        history: list[dict] | None = None,
        time_limit: float | None = TIME_LIMIT_S,
        guard: "guards.Guard | None" = None,
        check_grounding: bool = True) -> Trace:
    """Pass the same `history` list on every turn of a chat. It is extended in
    place with this turn's messages, tool calls included, so a follow-up can
    see the SQL behind the previous answer.

    Never raises once the loop starts: a timeout or an exception becomes the
    trace's stop_reason ("timeout" / "error"), and `history` is closed so the
    next question still works."""
    tb = toolbox or Toolbox()
    tr = Trace(question=question, model=getattr(llm, "model", ""))
    # ponytail: full history grows every turn; trim old tool results if long
    # chats hit the context limit.
    messages = history if history is not None else []
    previous = next((m["content"] for m in reversed(messages)
                     if m["role"] == "user" and isinstance(m["content"], str)), "")
    messages.append({"role": "user", "content": question})
    deadline = tr.started + time_limit if time_limit else None

    # Input guardrail: out-of-scope questions get a fixed reply, fast, without
    # running the agent. The reply joins the history so the chat continues.
    if guard is not None:
        verdict = guard.check(question, previous)
        tr.guard, tr.guard_reason = verdict.category, verdict.reason or verdict.error
        if verdict.category != "answer":
            tr.answer = guards.reply(verdict, getattr(tb, "semantic", {}) or {})
            tr.stop_reason = "capabilities" if verdict.category == "capabilities" else "declined"
            messages.append({"role": "assistant", "content": tr.answer})
            return tr

    def left() -> float | None:
        return None if deadline is None else deadline - time.time()

    try:
        return _loop(tr, llm, tb, messages, max_steps, verbose, left,
                     system_prompt(tb), check_grounding)
    except Exception as exc:
        timed_out = deadline is not None and left() <= 0
        tr.stop_reason = "timeout" if timed_out else "error"
        tr.error = "" if timed_out else f"{type(exc).__name__}: {exc}"
        tr.answer = None
        _close(messages, "(Stopped: time limit reached.)" if timed_out
               else "(Stopped: an error interrupted this answer.)")
        return tr


def _loop(tr: Trace, llm, tb: Toolbox, messages: list[dict], max_steps: int,
          verbose: bool, left, system: str, check_grounding: bool = True) -> Trace:
    for step_n in range(1, max_steps + 1):
        if left() is not None and left() <= 0:
            return _timed_out(tr, messages)
        t0 = time.time()
        turn: ModelTurn = llm.turn(system, messages, TOOL_SCHEMAS, timeout=left())
        tr.input_tokens += turn.input_tokens
        tr.output_tokens += turn.output_tokens
        tr.add(Step(n=step_n, kind="model", output=turn.text,
                    ms=int((time.time() - t0) * 1000)))

        if not turn.wants_tools:
            tr.answer = turn.text.strip()
            # The model saying it cannot answer is a legitimate outcome, not a
            # crash. Bucket it separately so evals can tell the two apart.
            tr.stop_reason = ("gave_up" if _is_refusal(tr.answer) else "answered")
            # Output guardrail: statistics with no query behind them anywhere
            # in the chat came from the model's memory. Withhold them.
            if check_grounding and guards.ungrounded(tr.answer, messages):
                tr.withheld, tr.answer = tr.answer, guards.GROUNDING_REPLY
                tr.stop_reason = "ungrounded"
                messages.append({"role": "assistant", "content":
                                 "(That answer was withheld: no query backed its figures.)"})
            if verbose:
                print(f"[{step_n}] answer: {tr.answer}")
            return tr

        results = []
        for call in turn.tool_calls:
            if left() is not None and left() <= 0:
                return _timed_out(tr, messages)
            tb.query_timeout = None if left() is None else max(1, int(left()))
            t0 = time.time()
            res = _dispatch(tb, call)
            tr.add(Step(n=step_n, kind="tool", name=call.name, args=call.input,
                        output=res.text, ok=res.ok,
                        ms=int((time.time() - t0) * 1000)))
            if verbose:
                flag = "ok" if res.ok else "ERR"
                print(f"[{step_n}] {call.name}({_brief(call.input)}) -> {flag}")
                print("    " + res.text.replace("\n", "\n    ")[:600])
            results.append({
                "type": "tool_result",
                "tool_use_id": call.id,
                "content": res.text,
                "is_error": not res.ok,
            })
        messages.append({"role": "user", "content": results})

    tr.stop_reason = "max_steps"
    tr.answer = None
    _close(messages, "(Stopped: step limit reached, no answer.)")
    return tr


def _timed_out(tr: Trace, messages: list[dict]) -> Trace:
    tr.stop_reason = "timeout"
    tr.answer = None
    _close(messages, "(Stopped: time limit reached.)")
    return tr


def _close(messages: list[dict], note: str) -> None:
    """Leave history valid for the next question: every tool_use needs a
    tool_result, and the turn must end on an assistant message."""
    last = messages[-1]
    content = last.get("content")
    if last["role"] == "assistant" and isinstance(content, list):
        pending = [b["id"] for b in content
                   if isinstance(b, dict) and b.get("type") == "tool_use"]
        if pending:
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": i, "content": note,
                 "is_error": True} for i in pending]})
    if messages[-1]["role"] == "user":
        messages.append({"role": "assistant", "content": note})


def _dispatch(tb: Toolbox, call: ToolCall):
    fn = {
        "list_tables": lambda a: tb.list_tables(),
        "get_schema": lambda a: tb.get_schema(a.get("table", "")),
        "lookup_term": lambda a: tb.lookup_term(a.get("term", "")),
        "run_sql": lambda a: tb.run_sql(a.get("sql", "")),
    }.get(call.name)
    if fn is None:
        from .tools import ToolResult
        return ToolResult(f"No tool named '{call.name}'.", ok=False)
    return fn(call.input or {})


# ponytail: phrase matching; a structured "can't answer" from the model (a
# tool or a JSON field) would be sturdier than relying on wording.
_REFUSAL_MARKERS = (
    "cannot answer", "can't answer", "not able to answer", "unable to answer",
    "can't help", "cannot help", "can't provide", "cannot provide",
    "won't be able", "will not", "i won't", "not something i can",
    "do not have", "don't have", "doesn't include", "does not include",
    "doesn't contain", "does not contain", "isn't available", "not available",
    "no data on", "outside the scope", "outside what this", "not in this data",
    "i can't", "i cannot", "i can not", "i'm not able", "i am not able",
    "outside what i cover", "doesn't have", "does not have", "can't tell",
    "cannot tell", "can't be answered", "cannot be answered",
    "isn't something", "is not something", "doesn't cover", "does not cover",
    "no measure of", "data has no", "dataset has no",
)


def _is_refusal(text: str) -> bool:
    """A decline leads with it ("I can't...", "The data doesn't have...").
    Only the opening is checked: a full answer that adds a caveat later ("I
    can't say the same households are both...") is not a refusal. Scanning
    the whole text mislabeled good answers as gave_up in a real chat."""
    opening = re.split(r"(?<=[.!?])\s", (text or "").strip(), maxsplit=1)[0]
    low = opening[:300].lower()
    return any(m in low for m in _REFUSAL_MARKERS)


def _brief(args: dict) -> str:
    out = []
    for k, v in (args or {}).items():
        s = str(v).replace("\n", " ")
        out.append(f"{k}={s[:70]}{'...' if len(s) > 70 else ''}")
    return ", ".join(out)
