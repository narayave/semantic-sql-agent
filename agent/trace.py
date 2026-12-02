"""
Trace recording.

One JSONL file per run (or per chat), one line per step. You cannot debug an agent without
traces, and the eval set gets built out of them later. This is a deliberately
small stand in for OpenTelemetry spans.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path

TRACE_DIR = Path(__file__).parent.parent / "traces"


@dataclass
class Step:
    n: int
    kind: str              # "model" | "tool"
    name: str = ""
    args: dict = field(default_factory=dict)
    output: str = ""
    ok: bool = True
    ms: int = 0


@dataclass
class Trace:
    question: str
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    steps: list[Step] = field(default_factory=list)
    answer: str | None = None
    # "answered" | "gave_up" | "declined" | "capabilities" | "ungrounded"
    # | "max_steps" | "timeout" | "error"
    stop_reason: str = ""
    error: str = ""
    model: str = ""
    guard: str = ""            # input check verdict, "" when no guard ran
    guard_reason: str = ""
    withheld: str = ""         # an answer the grounding check blocked
    input_tokens: int = 0
    output_tokens: int = 0
    started: float = field(default_factory=time.time)

    def add(self, step: Step) -> None:
        self.steps.append(step)

    @property
    def n_tool_calls(self) -> int:
        return sum(1 for s in self.steps if s.kind == "tool")

    @property
    def n_sql_errors(self) -> int:
        return sum(1 for s in self.steps
                   if s.kind == "tool" and s.name == "run_sql" and not s.ok)

    @property
    def looked_up_terms(self) -> list[str]:
        return [s.args.get("term", "") for s in self.steps
                if s.kind == "tool" and s.name == "lookup_term"]

    def write(self, label: str = "run", path: Path | None = None) -> Path:
        """Own file per run, or pass `path` to append: a chat writes every
        turn to one file, each turn starting with its own header line."""
        TRACE_DIR.mkdir(exist_ok=True)
        mode = "a" if path else "w"
        path = path or TRACE_DIR / f"{label}-{self.trace_id}.jsonl"
        with path.open(mode) as fh:
            fh.write(json.dumps(self.header()) + "\n")
            for s in self.steps:
                fh.write(json.dumps(asdict(s)) + "\n")
        return path

    def header(self) -> dict:
        return {
            "trace_id": self.trace_id,
            "question": self.question,
            "answer": self.answer,
            "stop_reason": self.stop_reason,
            "error": self.error,
            "model": self.model,
            "guard": self.guard,
            "guard_reason": self.guard_reason,
            "withheld": self.withheld,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "tool_calls": self.n_tool_calls,
            "sql_errors": self.n_sql_errors,
            "elapsed_ms": int((time.time() - self.started) * 1000),
        }

    def to_json(self, max_output: int = 600) -> str:
        """The whole turn as one line, for stdout. In a container, stdout is
        what the log service keeps after the container's disk is gone. Log
        lines split past ~16KB, which would break the JSON, so each tool's
        output is trimmed here (the SQL, answer and header stay whole; the
        local trace file keeps everything)."""
        steps = []
        for st in self.steps:
            d = asdict(st)
            if len(d["output"]) > max_output:
                d["output"] = d["output"][:max_output] + f"... [{len(d['output'])} chars]"
            steps.append(d)
        return json.dumps({**self.header(), "steps": steps})
