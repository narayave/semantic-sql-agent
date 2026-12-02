"""
Streamlit chat interface.

  BACKEND=duckdb streamlit run app.py   # local, no credentials needed
  streamlit run app.py                  # Snowflake, reads env vars

Deliberately thin. The agent loop, tools and traces are unchanged; this is a
view onto them. Under each answer, "How this was answered" shows the definitions
used and the SQL behind the number, because the reader should be able to see the
answer is grounded in the data. Schema lookups and repaired attempts are internal
and stay in the trace.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid

import streamlit as st

from agent.guard import Guard
from agent.llm import AnthropicLLM
from agent.loop import TIME_LIMIT_S, run
from agent.trace import TRACE_DIR, Trace

BACKEND = os.environ.get("BACKEND", "snowflake").lower()
TITLE = "Ask the warehouse"
INTRO = ("Ask about **merchants, transaction volume, chargebacks and payouts**. "
         "The agent looks up business terms in a semantic layer before writing "
         "SQL, and repairs its own failed queries.")
# Shown as pills under the intro; one click asks it exactly as if typed.
EXAMPLES = [
    "What is the chargeback rate for high risk merchants?",
    "How many active merchants are there?",
    "Break down settled volume by card brand",
    "What was our total refund amount last quarter?",
]

st.set_page_config(page_title=TITLE, page_icon="🔎", layout="centered")
st.title(f"🔎 {TITLE}")


def pick_example() -> None:
    """Queue the clicked pill as if the user typed it, and clear the pill so
    it can be clicked again later."""
    st.session_state.pending = st.session_state.example
    st.session_state.example = None


@st.cache_resource(show_spinner="Connecting...")
def get_toolbox():
    if BACKEND == "duckdb":
        from agent.tools import Toolbox
        return Toolbox()
    from agent.snowflake_tools import SnowflakeToolbox
    return SnowflakeToolbox()


@st.cache_resource(show_spinner=False)
def get_guard(scope: str):
    # Fails open: without a guard the agent's own scope rules still apply.
    try:
        return Guard(scope) if scope else None
    except Exception:
        return None


def md(text: str) -> None:
    """Markdown without LaTeX: Streamlit reads text between two "$" signs as
    math, so "$82,384 ... $46,858" rendered as a formula. Escape every "$"."""
    st.markdown(text.replace("$", "\\$"))


def friendly_error(err: str, ref: str) -> str:
    """A plain sentence plus a short reference code, never a stack trace.
    The full error is in the trace (and the container log) under `ref`."""
    sf = re.search(r"\b(\d{6}) \(", err)          # Snowflake: "250001 (08001): ..."
    api = re.search(r"Error code: (\d{3})", err)    # Anthropic: "Error code: 429 - ..."
    if sf or "snowflake" in err.lower():
        code = f"snowflake-{sf.group(1)}" if sf else "snowflake"
        return (f"I'm having trouble connecting to the data right now. "
                f"Please try again in a minute. (ref: {code}, {ref})")
    if api or any(k in err for k in ("APIConnectionError", "APITimeoutError", "RateLimitError", "Overloaded")):
        code = f"model-{api.group(1)}" if api else "model"
        busy = api and api.group(1) in ("429", "529")
        return ("The AI model is busy right now. " if busy else "I'm having trouble reaching the AI model. ") + \
               f"Please try again in a minute. (ref: {code}, {ref})"
    return f"Something went wrong, so I couldn't answer. Please try again. (ref: {ref})"


def show_table(steps: list[dict]) -> None:
    """A ranking or comparison as a table, straight from the query's rows, so
    no number in it passed through the model. Uses the last query with 2+
    rows: the answer's query comes after any exploring."""
    import pandas as pd
    from agent.tools import parse_rows
    tables = [(t, s["args"].get("sql", "")) for s in steps if s["name"] == "run_sql" and s["ok"]
              if (t := parse_rows(s["output"]))]
    if not tables:
        return
    (cols, rows), sql = tables[-1]
    labels = [label(c) for c in cols]
    df = pd.DataFrame(rows, columns=labels)
    config = {}
    for raw, col in zip(cols, labels):
        if not pd.api.types.is_numeric_dtype(df[col]):
            continue
        name = raw.upper()
        if re.search(r"SHARE|RATE|PCT|PERCENT", name):
            vals = df[col].dropna()
            # A share comes back as 0.1205 or, if the model multiplied by 100
            # in SQL, as 12.05. Values over 1 settle it; under 1, only a
            # pct-named column from SQL that multiplies by 100 is already %.
            # ponytail: a query mixing both kinds under 1 is read as fractions.
            already = (vals > 1).any() or (
                re.search(r"PCT|PERCENT", name) and re.search(r"100\s*\*|\*\s*100", sql))
            if not already:
                df[col] = df[col] * 100
            config[col] = st.column_config.NumberColumn(format="%.2f%%")
        else:
            config[col] = st.column_config.NumberColumn(format="localized")
    st.dataframe(df, hide_index=True, column_config=config)


ACRONYMS = {"ID", "MCC", "USD", "CNP"}


def label(col: str) -> str:
    """Snowflake upper-cases unquoted aliases: PCT_OF_TOTAL -> "% of total",
    TOTAL_VOLUME -> "Total volume". Mixed-case and lower-case names are left
    alone."""
    if not col.isupper():
        return col
    words = ["%" if w in ("PCT", "PERCENT") else w if w in ACRONYMS else w.lower()
             for w in col.split("_")]
    return " ".join(words)[:1].upper() + " ".join(words)[1:]


def show_evidence(steps: list[dict]) -> None:
    """How the answer was produced, for the reader: the definitions it used
    and the query behind the number. Schema lookups and failed attempts are
    internal and stay in the trace."""
    terms = [s for s in steps if s["name"] == "lookup_term" and s["ok"]]
    queries = [s for s in steps if s["name"] == "run_sql" and s["ok"]]
    if not (terms or queries):
        return
    with st.expander("How this was answered"):
        for t in terms:
            st.markdown("**Definition used:** " + t["output"].split("\nsql hint:")[0]
                        .split("\nsource:")[0].split("\nclaim:")[0].strip())
        for i, q in enumerate(queries, 1):
            st.markdown(f"**Query {i} of {len(queries)}**" if len(queries) > 1 else "**Query**")
            st.code(q["args"].get("sql", ""), language="sql")


if "history" not in st.session_state:
    st.session_state.history = []      # what the page shows
    st.session_state.messages = []     # what the model sees, tool calls included
if not st.session_state.get("trace_path"):
    # One trace file per conversation; every turn appends to it.
    st.session_state.trace_path = TRACE_DIR / f"chat-{uuid.uuid4().hex[:12]}.jsonl"

# Intro renders before the sidebar's connection check, so a cold warehouse
# doesn't leave the page blank.
# chat_input is pinned to the bottom wherever it's called; calling it first
# lets the intro hide on the same run a question arrives.
typed = st.chat_input("e.g. what is the chargeback rate for high risk merchants?")
prompt = typed or st.session_state.pop("pending", None)

if not st.session_state.history and not prompt:
    st.caption(INTRO)
    st.pills("Try one", EXAMPLES, key="example", on_change=pick_example,
             label_visibility="collapsed")

with st.sidebar:
    try:
        tb_probe = get_toolbox()
        st.success(f"Connected ({BACKEND})")
        with st.expander("Under the hood: defined terms"):
            st.text("\n".join(sorted((tb_probe.semantic.get("terms") or {}))))
    except (SystemExit, Exception) as exc:
        ref = uuid.uuid4().hex[:8]
        print(f'{{"connection_error": "{ref}", "error": {str(exc)!r}}}', flush=True)
        err = f"{type(exc).__name__}: {exc}"
        st.error(friendly_error(("snowflake " if BACKEND != "duckdb" else "") + err, ref))
        st.stop()
    if st.button("Clear conversation"):
        st.session_state.history = []
        st.session_state.messages = []
        st.session_state.trace_path = None
        st.rerun()


for turn in st.session_state.history:
    with st.chat_message(turn["role"]):
        md(turn["content"])
        if turn.get("steps"):
            show_table(turn["steps"])
            show_evidence(turn["steps"])
        if turn.get("caption"):
            st.caption(turn["caption"])


if prompt:
    st.session_state.history.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        md(prompt)

    with st.chat_message("assistant"):
        # Reset per-run counters; the conversation lives in `messages`.
        tb = get_toolbox()
        tb.terms_looked_up, tb.sql_attempts, tb.sql_errors = [], [], []
        msgs = st.session_state.messages
        box: dict = {}

        def work():
            # run() records timeouts and errors in the trace rather than
            # raising; this guard only catches failures before the loop starts.
            try:
                box["tr"] = run(prompt, AnthropicLLM(), toolbox=tb, history=msgs,
                                guard=get_guard(tb.semantic.get("scope") or ""))
            except BaseException as exc:
                box["exc"] = exc

        # The agent runs in a thread so the page can show a live timer. The
        # thread never touches Streamlit; run() enforces the time limit itself.
        timer = st.empty()
        worker = threading.Thread(target=work, daemon=True)
        t0 = time.time()
        worker.start()
        while worker.is_alive():
            timer.caption(f"Working... {time.time() - t0:.0f}s")
            worker.join(0.5)
        elapsed = time.time() - t0
        timer.empty()

        if "exc" in box:
            tr = Trace(question=prompt, stop_reason="error",
                       error=f"{type(box['exc']).__name__}: {box['exc']}")
        else:
            tr = box["tr"]

        answer = tr.answer or {
            "timeout": (f"This question hit the {TIME_LIMIT_S}-second limit, so I "
                        "stopped. It was likely too complex to answer in one pass. "
                        "Try narrowing it, for example one merchant group or one "
                        "measure at a time."),
            "error": friendly_error(tr.error, tr.trace_id),
        }.get(tr.stop_reason, "I couldn't finish this one within my step limit. "
              "Try a narrower question, for example one measure at a time.")
        md(answer)

        steps = [
            {"name": s.name, "args": s.args, "output": s.output, "ok": s.ok}
            for s in tr.steps if s.kind == "tool"
        ]
        show_table(steps)
        show_evidence(steps)

        queries = sum(1 for st_ in steps if st_["name"] == "run_sql" and st_["ok"])
        bits = [f"{elapsed:.1f}s"]
        if queries:
            bits.append(f"{queries} {'query' if queries == 1 else 'queries'} against the data")
        caption = " · ".join(bits)
        st.caption(caption)
        tr.write(path=st.session_state.trace_path)
        print(tr.to_json(), flush=True)  # in a container, stdout is the log

    st.session_state.history.append(
        {"role": "assistant", "content": answer, "steps": steps, "caption": caption}
    )
