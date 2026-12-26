#!/usr/bin/env python3
"""lib/run_record.py: the `work` record of a run, read from a file the agent can write.

1. words     the contract, the phase list of bin/agents and bin/agent-worker agree
2. good      a whole record, a run that died, a killed run
3. fields    one bad optional field is left out; a bad result refuses the record
4. files     a link, a pipe, a folder, a large or nested file: refused, and never a wait
5. worker    the write is safe against the agent, and never costs a cost, a merge or a try
Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
sys.path.insert(0, str(TARGET / "lib"))
import agent_sessions  # noqa: E402
import run_record as rr  # noqa: E402

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp()).resolve()
FILE = TMP / "status.json"
NOW = 1_900_000_000.0
FIXTURES = TARGET / "evals/fixtures/dashboard"


def check(name: str, cond: object, detail: object = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {str(detail)[:400]}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


WORK = {"v": 1, "job": "issue", "result": "pr_open", "reason": "opened", "issue": 21, "pr": 32,
        "agents": 2, "models": ["acme-large-1", "acme.small-1:0", "acme-2@20310101", "acme-3[1m]"],
        "first_gate": "fail", "gate_kind": "gate", "asked": True,
        "tokens": {"input": 200, "output": 2000, "cache_read": 70000, "cache_write": 3000},
        "phases": {"setup": 5, "agent": 900.5, "gate_wait": 60, "gate": 300, "push": 4},
        "gate_logs": ["var/gate-logs/20310115T190231Z-issue-4242-1"]}


def load(work: object = None, killed: str = "", duration: float = 2000, **top: object):
    """load() of a status file, or the text of its refusal."""
    if work is not None:
        FILE.write_text(json.dumps({"v": 1, "phase": "finish", "since": NOW - 1, "work": work, **top}))
    try:
        return rr.load(FILE, NOW, duration, killed)
    except (OSError, rr.BadRecord) as exc:
        return f"{type(exc).__name__}: {exc}"


def without(*keys: str) -> dict:
    return {k: v for k, v in WORK.items() if k not in keys}


try:
    # ------------------------------------------------------------ 1. words
    table = {}
    for line in (FIXTURES / "CONTRACT.md").read_text().splitlines():
        m = re.match(r"\| `(\w+)` \| (?:yes|no) \| (.*) \|$", line)
        if m:
            table[m[1]] = set(re.findall(r"`(\w+)`", m[2]))
    check("contract-table", table == {k: set(v) for k, v in rr.RESULTS.items()},
          {k: table.get(k, set()) ^ set(rr.RESULTS.get(k, ())) for k in {*table, *rr.RESULTS}})
    check("phases-as-in-agents", rr.PHASES == tuple(agent_sessions.PHASES))
    source = (TARGET / "bin/agent-worker").read_text()
    pairs = set(re.findall(r'did\.end\("(\w+)", "(\w+)"\)', source)
                + re.findall(r'on_error = \("(\w+)", "(\w+)"\)', source)
                + re.findall(r'Stop\([^\n]*, "(\w+)", "(\w+)"\)', source))
    check("worker-pairs", len(pairs) > 25 and all(b in rr.RESULTS.get(a, ()) for a, b in pairs),
          [p for p in pairs if p[1] not in rr.RESULTS.get(p[0], ())])
    check("worker-phases", set(re.findall(r'(?:\.local|report_phase)\("(\w+)"', source)) == set(rr.PHASES))
    seen = 0
    for line in (FIXTURES / "runs.jsonl").read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if "work" in row:
            seen += 1
            got = load(row["work"])
            check(f"fixture-row-{seen}", got == (row["work"], []), got)
    check("fixture-rows", seen > 5, seen)

    # ------------------------------------------------------------ 2. good
    check("whole", load(WORK) == (WORK, []), load(WORK))
    check("no-logs-is-normal", load(without("gate_logs")) == (without("gate_logs"), []))
    nulls = {**WORK, "job": None, "issue": None, "pr": None, "tokens": None, "first_gate": None,
             "gate_kind": None, "models": [], "agents": 0, "phases": {}}
    check("nulls", load(nulls) == (nulls, []), load(nulls))
    open_ = {**WORK, "result": None, "reason": None}
    got = load(open_, phase="gate", since=NOW - 30)
    check("died", got == ({**WORK, "result": "infra_error", "reason": "unknown_exit",
                           "phases": {**WORK["phases"], "gate": 330}},
                          ["the worker ended without a result"]), got)
    for why in ("timeout", "stopped"):
        got = load(open_, why, phase="agent", since=NOW - 100)
        check(f"killed-{why}", got == ({**WORK, "result": "killed", "reason": why,
                                        "phases": {**WORK["phases"], "agent": 1000.5}}, []), got)
        got = load(WORK, why)
        check(f"killed-{why}-wins", got == ({**WORK, "result": "killed", "reason": why}, []), got)
    for label, since in {"future": NOW + 50, "before-the-run": NOW - 9000, "nan": float("nan"),
                         "inf": float("-inf"), "text": "1", "bool": True, "none": None,
                         "huge": 10 ** 400}.items():
        got = load(open_, "timeout", phase="agent", since=since)
        check(f"since-{label}-not-added", got[0]["phases"] == WORK["phases"], got)
    for label, phase in {"word": "lunch", "list": ["gate"], "none": None}.items():
        got = load(open_, "timeout", phase=phase)
        check(f"phase-{label}-not-added", got[0]["phases"] == WORK["phases"], got)

    # ------------------------------------------------------------ 3. fields
    nan, inf = float("nan"), float("inf")
    deep: object = 1
    for _ in range(300):
        deep = [deep]
    bad = {
        "job": ["lunch", 1, True, ["issue"], {}],
        "issue": [0, -1, True, 1.0, "21", nan, 10 ** 10, [1], deep],
        "pr": [0, -1, False, 2.5, "32", inf, 10 ** 400],
        "agents": [-1, True, 1.0, "2", None, nan, 101],
        "models": [None, "acme", {"a": 1}, [1], [None], ["acme one"], ["acme\n"], ["../acme"], ["a/b"],
                   ["arn:acme:model"], ["acme@example.com"], ["\u202eacme"], ["\u00e4cme"], [""], ["a" * 65],
                   ["-acme"], ["acme-1"] * 9, [["acme"]]],
        "first_gate": ["green", True, 1, ["pass"], {}],
        "gate_kind": ["lunch", False, ["gate"]],
        "asked": [None, 0, 1, "true", [True]],
        "tokens": [0, [], {}, {"input": 1}, {**WORK["tokens"], "acme": 1}, {**WORK["tokens"], "input": True},
                   {**WORK["tokens"], "input": 1.5}, {**WORK["tokens"], "input": -1},
                   {**WORK["tokens"], "input": nan}, {**WORK["tokens"], "input": 10 ** 13},
                   {**WORK["tokens"], "input": None}, {**WORK["tokens"], "input": "1"}],
        "gate_logs": [None, "var/gate-logs/20310115T190231Z-issue-4242-1", [1], ["acme text"], ["/etc/acme"],
                      ["var/gate-logs/../acme"], [WORK["gate_logs"][0] + "/.."], [WORK["gate_logs"][0] + "\n"],
                      WORK["gate_logs"] * 5],
        "phases": [None, [], 5, {"lunch": 5}, {"agent": True}, {"agent": "5"}, {"agent": -1}, {"agent": nan},
                   {"agent": inf}, {"agent": 10 ** 400}, {"agent": 8 * 86400}, {"agent": None}, {"agent": [5]}],
    }
    check("fields-covered", set(bad) == set(rr.FIELDS))
    for key, values in bad.items():
        for i, value in enumerate(values):
            got = load({**WORK, key: value})
            check(f"field-{key}-{i}", got == (without(key), [f"bad or missing field: {key}"]), got)
    got = load(without("pr"))
    check("field-missing", got == (without("pr"), ["bad or missing field: pr"]), got)
    got = load({**WORK, "note": "acme text", "cost_usd": 0})
    check("unknown-key-not-stored", got[0] == WORK, got)
    for i, (result, reason) in enumerate([
            ("pr_open", "merged"), ("won", "opened"), ("pr_open", "lunch"), ("pr_open", None),
            (None, "opened"), (1, "opened"), (True, True), (["pr_open"], "opened"), ("pr_open", ["opened"]),
            ({}, {}), ("", ""), (nan, nan)]):
        for killed in ("", "timeout"):
            got = load({**WORK, "result": result, "reason": reason}, killed)
            check(f"bad-result-{i}-{killed or 'ended'}", isinstance(got, str)
                  and "unknown result or reason" in got, got)
    for label, work in {"list": [], "text": "acme", "number": 5, "v2": {**WORK, "v": 2},
                        "v-bool": {**WORK, "v": True}, "no-v": without("v")}.items():
        got = load(work)
        check(f"no-record-{label}", isinstance(got, str) and "no version 1 record" in got, got)

    # ------------------------------------------------------------ 4. files
    def refuses(name: str, needle: str) -> None:
        began = time.monotonic()
        got = load()
        check(f"file-{name}", isinstance(got, str) and needle in got and time.monotonic() - began < 2, got)

    real = TMP / "real.json"
    FILE.replace(real)
    real.write_text(json.dumps({"v": 1, "phase": "finish", "since": NOW, "work": WORK}))
    refuses("missing", "FileNotFoundError")
    FILE.symlink_to(real)
    refuses("symlink", "OSError")
    FILE.unlink()
    os.mkfifo(FILE)
    refuses("fifo", "not a regular file")
    FILE.unlink()
    FILE.mkdir()
    refuses("folder", "not a regular file")
    FILE.rmdir()
    good = real.read_text()
    for name, text, needle in (
            ("1mb", good + " " * 1_000_000, "larger than"), ("empty", "", "not JSON"),
            ("half", good[:80], "not JSON"), ("nested", "[" * 4000, "not JSON"),
            ("nested-closed", "[" * 2000 + "]" * 2000, "not "), ("list", "[]", "not an object"),
            ("null", "null", "not an object"), ("digits", "1" * 4090, "not an object")):
        FILE.write_text(text)
        refuses(name, needle)
    FILE.write_bytes(b"\xff\xfe\x00")
    refuses("not-text", "not JSON")
    FILE.write_text(good + " " * (rr.MAX_BYTES - len(good)))
    check("file-4kb-is-read", load() == (WORK, []), load())
    full = {**WORK, "issue": rr.MAX_ID, "pr": rr.MAX_ID, "models": ["a" * 64 + "@20310101"] * rr.MAX_MODELS,
            "tokens": dict.fromkeys(rr.TOKENS, rr.MAX_TOKENS), "phases": dict.fromkeys(rr.PHASES, rr.MAX_SECONDS),
            "gate_logs": ["var/gate-logs/20310115T190231Z-conflict-4194304000-999"] * rr.MAX_LOGS}
    check("largest-record-fits", load(full, issue=rr.MAX_ID, pr=rr.MAX_ID) == (full, []), load(full))

    # ------------------------------------------------------------ 5. worker
    loader = importlib.machinery.SourceFileLoader("agent_worker", str(TARGET / "bin/agent-worker"))
    w = importlib.util.module_from_spec(importlib.util.spec_from_loader("agent_worker", loader))
    loader.exec_module(w)
    w.run_status_file, tmp, other = TMP / "live.json", TMP / "live.tmp", TMP / "other"
    other.write_text("keep")
    w.report_phase("gate", issue=21)
    for label, make in {"symlink": lambda: tmp.symlink_to(other), "fifo": lambda: os.mkfifo(tmp),
                        "file": lambda: tmp.write_text("x")}.items():
        make()
        w.run_status_file.write_text("old")
        writer = threading.Thread(target=w.write_run_status, daemon=True)
        writer.start()
        writer.join(5)
        check(f"worker-write-{label}", not writer.is_alive() and other.read_text() == "keep"
              and json.loads(w.run_status_file.read_text())["issue"] == 21 and not tmp.exists())
        tmp.unlink(missing_ok=True)

    # Lane A listed issue 5 before lane B stopped it, labelled it and parked it.
    tries_file = TMP / "agent-tries.json"
    tries_file.write_text('{"5": 3}')
    mine = w.Tries(tries_file)
    w.park("5", w.Tries(tries_file))
    w.note_needs_human([{"number": 5, "labels": []}], set(), mine)
    w.unpark("5", mine, 3)
    now = json.loads(tries_file.read_text())
    check("worker-other-lane-stays-parked", now == {"5": 3, "_parked": ["5"], "_needs_human": []}, now)

    tries_file.write_text("{")  # unreadable at this moment: the tick goes on
    w.note_needs_human([], set(), mine)
    check("worker-unreadable-tries-go-on", tries_file.read_text() == "{")
    loader = importlib.machinery.SourceFileLoader("watch_tick", str(TARGET / "bin/watch-tick"))
    t = importlib.util.module_from_spec(importlib.util.spec_from_loader("watch_tick", loader))
    loader.exec_module(t)
    with patch.object(t.h, "warn", side_effect=BrokenPipeError):
        check("tick-closed-stderr", t.read_work(TMP / "absent.json", "acme", 1) == {})

    # The record never comes between a fact and the place that keeps it.
    source = (TARGET / "bin/agent-worker").read_text()
    for name, first, then in (("cost", "job.cost = None if spent is None", "did.usage(result)"),
                              ("launch", "did.agent()", "job.cost = None\n"),
                              ("merge", "job.merged = {", 'did.end("merged", "merged")')):
        check(f"worker-order-{name}", 0 < source.find(first) < source.find(then), name)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("run-record: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
