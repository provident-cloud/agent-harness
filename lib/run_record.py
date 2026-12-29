"""The `work` record of a run: what bin/agent-worker did, in numbers and fixed words.

The worker writes it into its run-status file. bin/watch-tick reads that file with
load() and stores the checked record on the `ran` row. The agent runs as the same user
and can write the file too, so nothing here trusts it, and the budget never reads it.
The words are in evals/fixtures/dashboard/CONTRACT.md: change both in one commit.
Standard library only.
"""
from __future__ import annotations

import json
import math
import os
import re
import stat
from pathlib import Path
from typing import Any, Callable

import gate_logs

RESULTS = {
    "merged": ("merged",),
    "pr_open": ("opened", "recovered", "conflicts_resolved", "merge_waits", "person_must_merge"),
    "gate_red": ("gate_failed",),
    "base_red": ("base_failed",),
    "needs_person": ("no_change", "gate_edited", "gate_changed_tree", "merge_unfinished",
                     "merge_rejected", "round_conflict", "history_changed", "time_too_short",
                     "checks_failed", "checks_late", "pr_closed"),
    "agent_error": ("agent_failed", "agent_timeout", "unreadable_result"),
    "infra_error": ("setup", "push_failed", "pr_failed", "merge_call_failed", "github_refused",
                    "no_gate_time", "gate_timeout", "unknown_exit", "error"),
    "killed": ("timeout", "stopped"),
    "no_slot": ("no_gate_slot",),
    "deferred": ("usage_limit", "base_moved", "pr_changed", "merge_busy", "person_took_it",
                 "checks_pending"),
    "no_work": ("idle", "lane_busy", "paused", "held", "misconfigured"),
}
JOBS = ("issue", "conflict", "round", "merge")
PHASES = ("select", "setup", "agent", "gate_wait", "gate", "push", "merge", "finish")
TOKENS = ("input", "output", "cache_read", "cache_write")
# A plain model name, with a `:0`, `@20250101` or `[1m]` end. No path and no account number.
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:@\d{8}|:\d{1,3})?(?:\[\w{1,8}\])?", re.ASCII)
LOGS = re.compile(re.escape(gate_logs.FOLDER + "/") + gate_logs.NAME.pattern, re.ASCII)
MAX_BYTES = 4096
MAX_MODELS = 8
MAX_LOGS = 4  # A run has two or three gates that are not green, at most.
MAX_ID = 10 ** 9
MAX_AGENTS = 100
MAX_TOKENS = 10 ** 12
MAX_SECONDS = 7 * 86400.0


class BadRecord(ValueError):
    pass


def is_int(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _seconds(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= MAX_SECONDS)  # false for NaN too


def _word(words: tuple) -> Callable[[Any], bool]:
    return lambda v: v is None or (isinstance(v, str) and v in words)


def _id(value: Any) -> bool:
    return value is None or is_int(value, 1, MAX_ID)


FIELDS: dict[str, Callable[[Any], bool]] = {
    "job": _word(JOBS),
    "issue": _id,
    "pr": _id,
    "agents": lambda v: is_int(v, 0, MAX_AGENTS),
    "models": lambda v: (isinstance(v, list) and len(v) <= MAX_MODELS
                         and all(isinstance(m, str) and MODEL.fullmatch(m) for m in v)),
    "first_gate": _word(("pass", "fail")),
    "gate_kind": _word(("gate", "check")),
    "asked": lambda v: isinstance(v, bool),
    "tokens": lambda v: v is None or (isinstance(v, dict) and set(v) == set(TOKENS)
                                      and all(is_int(n, 0, MAX_TOKENS) for n in v.values())),
    "gate_logs": lambda v: (isinstance(v, list) and len(v) <= MAX_LOGS
                            and all(isinstance(p, str) and LOGS.fullmatch(p) for p in v)),
    "phases": lambda v: (isinstance(v, dict) and set(v) <= set(PHASES)
                         and all(_seconds(s) for s in v.values())),
}
OPTIONAL = {"gate_logs"}  # Absent is normal: the run had no gate that was not green.


def read(path: Path) -> dict:
    """The JSON object in path. Raises OSError or BadRecord. Never waits, never follows a link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise BadRecord("not a regular file")
    with open(fd, "rb") as fh:
        raw = fh.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise BadRecord(f"larger than {MAX_BYTES} bytes")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise BadRecord(f"not JSON ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise BadRecord("not an object")
    return data


def load(path: Path, now: float, duration: float, killed: str = "") -> tuple[dict, list[str]]:
    """(the checked record, the problems in it) of a run that ended at `now`.

    killed: "timeout" or "stopped" when watch-tick ended the run; it wins over the file.
    A file with no result is a worker that died: its last phase ran until `now`, and the
    result is infra_error/unknown_exit. A bad optional field is left out. Raises OSError
    or BadRecord when there is no record to keep."""
    data = read(path)
    work = data.get("work")
    if not isinstance(work, dict) or not is_int(work.get("v"), 1, 1):
        raise BadRecord("no version 1 record")
    problems = []
    result, reason = work.get("result"), work.get("reason")
    ended = result is not None or reason is not None
    if ended and not (isinstance(result, str) and isinstance(reason, str)
                      and reason in RESULTS.get(result, ())):
        raise BadRecord("unknown result or reason")
    if killed:
        result, reason = "killed", killed
    elif not ended:
        result, reason = "infra_error", "unknown_exit"
        problems.append("the worker ended without a result")
    out: dict[str, Any] = {"v": 1, "result": result, "reason": reason}
    for key, good in FIELDS.items():
        if key in OPTIONAL and key not in work:
            continue
        if key in work and good(work[key]):
            out[key] = work[key]
        else:
            problems.append(f"bad or missing field: {key}")
    phase, since = data.get("phase"), data.get("since")
    if not ended and "phases" in out and isinstance(phase, str) and phase in PHASES:
        spent = out["phases"].get(phase, 0)
        last = now - since if _number(since) else -1.0
        if 0 <= last <= duration + 5:  # the clock can jump; then the last phase stays short
            out["phases"] = {**out["phases"], phase: round(min(spent + last, MAX_SECONDS), 1)}
    return out, problems


def _number(value: Any) -> bool:
    try:
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value))
    except OverflowError:
        return False
