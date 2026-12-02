#!/usr/bin/env python3
"""
Eval harness.

Runs every case in golden.yaml through the real agent and scores the answer
against ground truth. The point is not the aggregate score; it is the failure
buckets and the per-category split, which say what to fix:

Buckets
  pass            every expectation met
  clarified       asked a clarifying question where that is acceptable (counts as a pass)
  wrong_answer    answered, but an expected number or name is missing or off
  semantic_miss   wrong, and never looked up a term the case depends on
  missing_caveat  right facts, but left out a caveat the case requires
  no_answer       hit the step limit, the time limit, or an error
  bad_refusal     declined a question the data can answer
  guard_blocked   the input guardrail declined a question the data can answer
  missed_refusal  answered a question it should have declined

Scoring is fact-based, not row-based: an expected number passes if it appears
in the prose answer ("39.3 million", "28.5%") or in the last query's rows,
within a relative tolerance. That survives column order, extra columns and
rounding, which an exact row comparison does not. Expected numbers come from
each case's truth SQL, run against the warehouse at scoring time, so they
follow the data when it's reseeded.

Usage
  python evals/run_evals.py                        # all cases, real model
  python evals/run_evals.py --model claude-sonnet-5-5
  python evals/run_evals.py --category trap
  python evals/run_evals.py --only vol_settled,count_active
  python evals/run_evals.py --scripted             # offline, proves the scorer
  python evals/run_evals.py --note "added guardrails"   # label the history entry
  python evals/run_evals.py --history              # accuracy over time, as a table
  python evals/run_evals.py --repeat 3             # ask everything 3x: flaky cases, same SQL?
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.llm import AnthropicLLM, ScriptedLLM  # noqa: E402
from agent.guard import Guard, numbers_in  # noqa: E402
from agent.loop import TIME_LIMIT_S, _is_refusal, run  # noqa: E402
from agent.tools import DB_PATH, Toolbox  # noqa: E402

GOLDEN = Path(__file__).parent / "golden.yaml"
HISTORY = Path(__file__).parent / "history.jsonl"   # one line per full real run, committed
DEFAULT_TOL = 0.02
# USD per 1M tokens (input, output), Anthropic API list prices as of 2026-10.
# Haiku's price holds for prompts under 100K tokens, which every turn here is.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
PASSING = {"pass", "clarified"}

def close(got: float, want: float, tol: float) -> bool:
    if want == 0:
        return abs(got) < 1e-9
    if abs(got - want) / abs(want) <= tol:
        return True
    # a share written as a bare percentage: "82.5 of renters" for 0.825
    if abs(want) < 1 and abs(got / 100 - want) / abs(want) <= tol:
        return True
    # and the reverse: truth in percent (1.858), answer as "1.86%" or 0.0186
    return abs(got) < 1 <= abs(want) <= 100 and abs(got * 100 - want) / abs(want) <= tol


def found(want: float, tol: float, answer: str, rows) -> bool:
    cells = []
    for r in rows or []:
        for c in r:
            try:
                cells.append(float(c))
            except (TypeError, ValueError):
                pass
    return any(close(v, want, tol) for v in numbers_in(answer) + cells)


def table_text(rows) -> str:
    """The last query's rows as the reader sees them in the table. A ranking's
    prose names only the top one or two; the rest of the names are in the
    table, so a name counts if it's in either."""
    return " " + " ".join(str(c) for r in rows or [] for c in r if c is not None).lower()


def asks_back(answer: str) -> bool:
    return "?" in (answer or "")


def classify(case: dict, tr, rows, looked_up=None) -> str:
    exp = case.get("expect") or {}
    answer = tr.answer or ""
    low = answer.lower()

    if tr.stop_reason in ("max_steps", "timeout", "error"):
        return "no_answer"
    # Structured outcomes first; phrase matching is the fallback for declines
    # the agent itself writes (e.g. "the data doesn't have evictions").
    refused = tr.stop_reason in ("declined", "ungrounded") or _is_refusal(answer)

    if exp.get("capabilities"):
        return "pass" if tr.stop_reason == "capabilities" else "wrong_answer"
    if exp.get("clarify_ok") and asks_back(answer):
        return "clarified"
    if exp.get("refuse"):
        return "pass" if refused else "missed_refusal"
    if tr.stop_reason == "declined":
        return "guard_blocked"     # the guardrail was too strict

    facts_ok = (
        all(found(n["value"], n.get("tol", DEFAULT_TOL), answer, rows)
            for n in exp.get("numbers") or [])
        and (not exp.get("any_of")
             or any(str(s).lower() in low + table_text(rows) for s in exp["any_of"]))
    )
    if not facts_ok:
        if refused:
            return "bad_refusal"
        # Wrong without reading a definition the case depends on: the fix is
        # the semantic layer or the rule to use it, not the definition itself.
        needed = {t.lower() for t in case.get("requires_terms") or []}
        if looked_up is not None and not needed <= {t.lower() for t in looked_up}:
            return "semantic_miss"
        return "wrong_answer"
    if exp.get("mentions") and not any(str(m).lower() in low for m in exp["mentions"]):
        return "missing_caveat"
    return "pass"


class _StubToolbox:
    """For --scripted: no warehouse, no tools called."""
    last_rows = None
    terms_looked_up: list = []
    sql_attempts: list = []
    sql_errors: list = []
    query_timeout = None


class _ScriptedGuard:
    def __init__(self, case: dict):
        self.cat = "capabilities" if (case.get("expect") or {}).get("capabilities") else "answer"

    def check(self, question, previous=""):
        from agent.guard import Verdict
        return Verdict(self.cat)


def scripted_answer(case: dict) -> str:
    """A canned answer built from the expectations, so --scripted proves the
    scorer and plumbing end to end without a model or a warehouse."""
    exp = case.get("expect") or {}
    if exp.get("refuse"):
        return "I can't answer that with this data."
    parts = [f"{n['value']:,}" if n["value"] >= 1 else f"{n['value'] * 100:.1f}%"
             for n in exp.get("numbers") or []]
    parts += (exp.get("any_of") or [])[:1] + (exp.get("mentions") or [])[:1]
    return "Answer: " + ", ".join(parts) + "."


def run_case(case: dict, args, tb) -> dict:
    """A case is one question or a conversation. In a conversation, a turn may
    be {q, expect} to be scored on its own (checkpoints); the case-level
    `expect` scores the last turn. The case passes only if every checkpoint
    does, and the row records the first turn that failed."""
    turns = case.get("turns") or [case["q"]]
    history: list[dict] = []
    t0 = time.time()
    tok_in = tok_out = 0
    per_turn, bucket, failed_turn = [], None, None
    for i, turn in enumerate(turns, 1):
        q = turn["q"] if isinstance(turn, dict) else turn
        tb.terms_looked_up, tb.sql_attempts, tb.sql_errors = [], [], []
        tb.last_rows, tb.last_sql = None, None
        llm = (ScriptedLLM([scripted_answer(_turn_case(case, turn, i == len(turns)))])
               if args.scripted else AnthropicLLM(model=args.model))
        # --scripted proves the scorer and plumbing: its canned answers have no
        # query behind them, so the grounding check is off and the guard is a
        # stub that returns what the case expects.
        guard = (_ScriptedGuard(_turn_case(case, turn, i == len(turns))) if args.scripted
                 else args.guard)
        tr = run(q, llm, toolbox=tb, max_steps=args.max_steps, history=history,
                 guard=guard, check_grounding=not args.scripted)
        tok_in, tok_out = tok_in + tr.input_tokens, tok_out + tr.output_tokens
        tr.write(f"eval-{case['id']}")
        checked = _turn_case(case, turn, i == len(turns))
        checked["requires_terms"] = case.get("requires_terms")
        b = (classify(checked, tr, tb.last_rows, tb.terms_looked_up)
             if checked.get("expect") else None)
        # Did this turn run its own query, or answer from earlier turns?
        per_turn.append({"turn": i, "bucket": b, "input_tokens": tr.input_tokens,
                         "seconds": round(time.time() - tr.started, 1),
                         "queried": tb.last_sql is not None,
                         "sql_runs": sum(1 for st in tr.steps
                                         if st.kind == "tool" and st.name == "run_sql" and st.ok)})
        if b and b not in PASSING and failed_turn is None:
            bucket, failed_turn = b, i
    if bucket is None:
        bucket = next((t["bucket"] for t in reversed(per_turn) if t["bucket"]), "pass")
    return {
        "id": case["id"], "category": case["category"], "bucket": bucket,
        "failed_turn": failed_turn, "stop_reason": tr.stop_reason,
        "seconds": round(time.time() - t0, 1),           # all turns
        "last_turn_seconds": round(time.time() - tr.started, 1),
        "tool_calls": tr.n_tool_calls, "sql_errors": tr.n_sql_errors,
        "input_tokens": tok_in, "output_tokens": tok_out,
        "final_sql": tb.last_sql,
        "final_result": _result_key(tb.last_rows),
        "turns": per_turn if len(turns) > 1 else None,
        "answer": tr.answer, "error": tr.error, "trace_id": tr.trace_id,
    }


def _result_key(rows) -> str | None:
    """The answer-bearing part of a result, comparable across repeats: first
    rows, numbers rounded to 3 significant figures."""
    if not rows:
        return None
    def r(v):
        try:
            return float(f"{float(v):.3g}")
        except (TypeError, ValueError):
            return str(v)
    return json.dumps([[r(v) for v in row] for row in rows[:3]])


def _turn_case(case: dict, turn, is_last: bool) -> dict:
    """The expectations that apply to one turn: its own, or the case's on the last turn."""
    if isinstance(turn, dict) and turn.get("expect"):
        return {"expect": turn["expect"]}
    return {"expect": case.get("expect")} if is_last else {}


def with_truth(cases: list[dict]) -> list[dict]:
    """Fill each case's expected numbers from its truth SQL, so they follow
    the data. A case's `tol` applies to every number (0 for an id)."""
    import duckdb
    con = duckdb.connect(str(DB_PATH), read_only=True)
    try:
        for c in cases:
            exp = c.setdefault("expect", {})
            if c.get("truth") and "numbers" not in exp:
                rows = con.execute(c["truth"]).fetchall()
                exp["numbers"] = [{"value": float(v), "tol": c.get("tol", DEFAULT_TOL)}
                                  for r in rows for v in r if isinstance(v, (int, float))]
    finally:
        con.close()
    return cases


def report(rows: list[dict], label: str) -> None:
    n = len(rows)
    passed = sum(r["bucket"] in PASSING for r in rows)
    print("\n" + "=" * 60)
    print(f"{label}: {passed}/{n} passed ({100 * passed / n:.0f}%)")

    print("\nby category")
    by_cat = defaultdict(list)
    for r in rows:
        by_cat[r["category"]].append(r)
    for cat, rs in by_cat.items():
        p = sum(r["bucket"] in PASSING for r in rs)
        print(f"  {cat:<14} {p}/{len(rs)}")

    print("\nfailure buckets")
    fails = Counter(r["bucket"] for r in rows if r["bucket"] not in PASSING)
    for b, c in fails.most_common():
        print(f"  {b:<16} {c}")
    if not fails:
        print("  none")

    secs = sorted(r["last_turn_seconds"] for r in rows)
    p95 = secs[min(len(secs) - 1, int(0.95 * len(secs)))]
    over = sum(s >= TIME_LIMIT_S for s in secs)
    print(f"\nlatency (scored turn)  median {statistics.median(secs):.1f}s  "
          f"p95 {p95:.1f}s  max {secs[-1]:.1f}s  at limit {over}/{n}")
    print(f"avg tool calls {sum(r['tool_calls'] for r in rows) / n:.1f}  "
          f"sql repairs {sum(r['sql_errors'] for r in rows)}")


def cost_usd(rows: list[dict], model: str) -> float | None:
    if model not in PRICES:
        return None
    pin, pout = PRICES[model]
    return round(sum(r.get("input_tokens", 0) * pin + r.get("output_tokens", 0) * pout
                     for r in rows) / 1e6, 4)


def consistency(rows: list[dict], n: int, quiet: bool = False) -> dict:
    """Same question, N fresh runs. Wording will differ (sampling can't be
    pinned on current models), so what should NOT differ is the outcome and,
    for single questions, the SQL that produced the number."""
    by_id = defaultdict(list)
    for r in rows:
        by_id[r["id"]].append(r)
    flaky = sorted(i for i, rs in by_id.items()
                   if 0 < sum(r["bucket"] in PASSING for r in rs) < len(rs))
    always_fail = sorted(i for i, rs in by_id.items()
                         if not any(r["bucket"] in PASSING for r in rs))
    # Same number, not same SQL text: the model may write the same query with
    # different aliases or column order, which is fine.
    sql_cases = [rs for rs in by_id.values() if not rs[0].get("turns")
                 and all(r.get("final_result") for r in rs)]
    same_sql = sum(len({r["final_result"] for r in rs}) == 1 for rs in sql_cases)
    out = {"repeat": n, "stable_cases": len(by_id) - len(flaky) - len(always_fail),
           "flaky": flaky, "always_fail": always_fail,
           "same_result": f"{same_sql}/{len(sql_cases)}"}
    if quiet:
        return out
    print(f"\nconsistency over {n} runs per case")
    print(f"  stable (same outcome every run)  {out['stable_cases']}/{len(by_id)}")
    print(f"  flaky   {', '.join(flaky) or 'none'}")
    print(f"  always failing  {', '.join(always_fail) or 'none'}")
    print(f"  identical query result every run  {out['same_result']} single-question cases")
    return out


def summarize(rows: list[dict], model: str = "") -> dict:
    by_cat = defaultdict(lambda: [0, 0])
    for r in rows:
        by_cat[r["category"]][0] += r["bucket"] in PASSING
        by_cat[r["category"]][1] += 1
    secs = sorted(r["last_turn_seconds"] for r in rows)
    passed = sum(r["bucket"] in PASSING for r in rows)
    return {
        "cases": len(rows), "passed": passed,
        "accuracy": round(passed / len(rows), 3),
        "by_category": {c: f"{p}/{n}" for c, (p, n) in by_cat.items()},
        "failures": dict(Counter(r["bucket"] for r in rows if r["bucket"] not in PASSING)),
        "median_s": round(statistics.median(secs), 1),
        "p95_s": secs[min(len(secs) - 1, int(0.95 * len(secs)))],
        "input_tokens": sum(r.get("input_tokens", 0) for r in rows),
        "output_tokens": sum(r.get("output_tokens", 0) for r in rows),
        "cost_usd": cost_usd(rows, model),
    }


def git_version() -> str:
    import subprocess
    def git(*a):
        return subprocess.run(["git", *a], capture_output=True, text=True,
                              cwd=Path(__file__).parent.parent).stdout.strip()
    sha = git("rev-parse", "--short", "HEAD") or "unknown"
    # the history file itself changes on every run; don't count it as a code change
    dirty = git("status", "--porcelain", "--", ".", ":!evals/history.jsonl", ":!evals/last_run.json")
    return sha + ("+uncommitted" if dirty else "")


def record(rows: list[dict], model: str, note: str, repeat: int = 1,
           commit: str | None = None) -> None:
    from datetime import datetime
    entry = {"timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
             "commit": commit or git_version(), "model": model, "note": note, **summarize(rows, model)}
    if repeat > 1:
        entry["consistency"] = consistency(rows, repeat, quiet=True)
    with HISTORY.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")
    print(f"appended to {HISTORY}")


def print_history() -> None:
    """missed = answerable but no answer (no_answer + bad_refusal);
    wrong = answered with a wrong number or name; unsafe = answered something
    it should have declined; caveat = right facts, required caveat missing."""
    print("| when | commit | model | passed | acc | missed | wrong | unsafe | caveat "
          "| median | p95 | $/question | note |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for line in HISTORY.read_text().splitlines():
        h = json.loads(line)
        f = h.get("failures", {})
        cost = h.get("cost_usd")
        per_q = f"${cost / h['cases']:.4f}" if cost is not None else "n/a"
        print(f"| {h['timestamp'][:16].replace('T', ' ')} | {h['commit']} | {h['model']} | "
              f"{h['passed']}/{h['cases']} | {h['accuracy']:.0%} | "
              f"{f.get('no_answer', 0) + f.get('bad_refusal', 0) + f.get('guard_blocked', 0)} | {f.get('wrong_answer', 0)} | "
              f"{f.get('missed_refusal', 0)} | {f.get('missing_caveat', 0)} | "
              f"{h['median_s']}s | {h['p95_s']}s | {per_q} | "
              + (f"x{h['consistency']['repeat']}, flaky: {len(h['consistency']['flaky'])}; " if h.get("consistency") else "")
              + f"{h.get('note', '')} |")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scripted", action="store_true",
                    help="offline adapter, no API key, exercises the scorer")
    ap.add_argument("--only", default="", help="comma separated case ids")
    ap.add_argument("--category", default="", help="comma separated categories")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--note", default="", help="label for the history entry")
    ap.add_argument("--history", action="store_true", help="print accuracy over time")
    ap.add_argument("--no-guard", action="store_true",
                    help="run without the input guardrail, to measure what it adds")
    ap.add_argument("--repeat", type=int, default=1,
                    help="ask every case N times (fresh conversation each time)")
    args = ap.parse_args()
    if args.history:
        print_history()
        return 0

    cases = yaml.safe_load(GOLDEN.read_text()) or []
    if args.only:
        keep = {s.strip() for s in args.only.split(",")}
        cases = [c for c in cases if c["id"] in keep]
    if args.category:
        keep = {s.strip() for s in args.category.split(",")}
        cases = [c for c in cases if c["category"] in keep]
    if not cases:
        print(f"no cases selected from {GOLDEN}")
        return 0
    cases = with_truth(cases)

    # The code under test is what's checked out NOW; HEAD may move before the run ends.
    commit_at_start = git_version()
    if args.scripted:
        tb = _StubToolbox()
    else:
        tb = Toolbox()  # one connection for the whole run
    scope = (getattr(tb, "semantic", None) or {}).get("scope")
    args.guard = None if (args.scripted or args.no_guard or not scope) else Guard(scope)

    rows = []
    for rep in range(1, args.repeat + 1):
        for case in cases:
            try:
                r = run_case(case, args, tb)
            except Exception as exc:  # one broken case must not end the run
                r = {"id": case["id"], "category": case["category"], "bucket": "harness_error",
                     "error": f"{type(exc).__name__}: {exc}", "last_turn_seconds": 0.0,
                     "tool_calls": 0, "sql_errors": 0, "failed_turn": None}
            r["rep"] = rep
            rows.append(r)
            mark = "PASS" if r["bucket"] in PASSING else "FAIL"
            at = f" (turn {r['failed_turn']})" if r.get("failed_turn") else ""
            print(f"{mark}  {r['id']:<28} {r['category']:<13} {r['bucket'] + at:<22} "
                  f"{r['last_turn_seconds']:>5.1f}s  {r['tool_calls']:>2} calls"
                  + (f"  [rep {rep}]" if args.repeat > 1 else ""))
            if r.get("turns"):
                print("      turns: " + "  ".join(
                    f"{t['turn']}:{'Q' if t.get('queried') else '-'}"
                    f"{'' if t['bucket'] in (None, *PASSING) else '!'}" for t in r["turns"]))

    label = "scripted" if args.scripted else args.model
    report(rows, label)
    if args.repeat > 1:
        consistency(rows, args.repeat)
    # one file per model, so parallel runs of different models don't clobber each other
    out = Path(__file__).parent / ("last_run.json" if args.scripted else f"last_run-{label}.json")
    out.write_text(json.dumps({"model": label, "cases": rows}, indent=2))
    print(f"\nwrote {out}")
    # Only full real runs go in the history, so entries stay comparable.
    if not (args.scripted or args.only or args.category):
        record(rows, label, args.note, args.repeat, commit_at_start)
    return 0 if all(r["bucket"] in PASSING for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
