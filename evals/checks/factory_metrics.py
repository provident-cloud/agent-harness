#!/usr/bin/env python3
"""Dashboard history, exposition and usage accounting against offline inputs."""
from __future__ import annotations

import json
import os
import random
import re
import runpy
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
FIX = Path(__file__).resolve().parents[1] / "fixtures/dashboard"
sys.path.insert(0, str(ROOT / "lib"))
from factory_metrics import Journal, prometheus

NOW = datetime.fromisoformat("2031-01-15T19:02:31+00:00")
TZ = ZoneInfo("America/New_York")


def ran(at=NOW, **fields):
    return dict({"ts": at.isoformat(), "repo": "store", "outcome": "ran", "cost_usd": 0,
                 "exit": 0}, **fields)


def encode(rows):
    return "".join(json.dumps(r) + "\n" for r in rows).encode()


def fixture(path):
    expected = json.loads((FIX / "expected.json").read_text())
    differences = []

    def compare(mode, actual):
        for key in sorted(expected.keys() | actual.keys()):
            if expected.get(key) != actual.get(key) or key not in expected or key not in actual:
                differences.append(f"{mode} {key}: expected {expected.get(key)}, got {actual.get(key)}")

    j = Journal(FIX / "runs.jsonl")
    j.poll()
    compare("whole file", j.history(NOW, TZ))
    j = Journal(path)
    j.poll()
    assert j.history(NOW, TZ)["last_row_at"] is None
    data = (FIX / "runs.jsonl").read_bytes()
    rng = random.Random(17)
    with path.open("wb", buffering=0) as f:
        while data:
            n = rng.randint(1, 95)
            f.write(data[:n])
            j.poll()
            data = data[n:]
        history = j.history(NOW, TZ)
        compare("byte chunks", history)
        f.write(b'n","cost_usd":0,"ts":"2031-01-15T19:02:31+00:00"}\n')
        j.poll()
        assert j.history(NOW, TZ)["polls"]["count"] == history["polls"]["count"] + 1
    # Shorter on the same inode, then a larger file on a new inode.
    path.write_bytes(encode([ran()]))
    j.poll()
    assert j.history(NOW, TZ)["bad_lines"] == 0
    other = path.with_suffix(".new")
    other.write_bytes(encode([ran()] * 3))
    other.replace(path)
    j.poll()
    assert j.history(NOW, TZ)["polls"]["count"] == 3
    path.unlink()
    j.poll()
    assert j.history(NOW, TZ)["last_row_at"] is None

    assert not differences, "\n".join(differences)


def bad_fields(path):
    bad = [42, "item", [], {}, {"ts": None}, {"ts": True}, {"ts": []}, {"ts": "bad"},
           {"ts": "2031-01-15T00:00:00"}]
    rows = [ran(cost_usd=c, work="text", merged=[]) for c in
            (True, float("nan"), float("inf"), -1, "money", None)]
    rows += [ran(work={"job": "issue", "result": "agent_error", "reason": reason,
                       "tokens": [], "phases": {"agent": sec, "gate": 5}, "first_gate": {}})
             for sec, reason in [(-1, []), (float("inf"), "private text")]]
    rows += [ran(outcome=[], repo=[]), ran(work={"result": [], "job": {}, "phases": []}),
             ran(work={"result": "new_result"}, merged={"pr": True}, cost_usd=0),
             ran(work={"result": "deferred", "tokens": {"input": True, "output": {}}}),
             ran(cost_usd=0, exit=[], merged=[1], direct_push="yes", terminated=1)]
    reasons = [("daily runs spent (3/3)", "budget"), ("all 4 slot(s) busy", "slots"),
               ("load too high for an extra slot (load/core 6 > 2)", "slots"),
               ("not trusted (state new)", "trust"), ("key 1 does not hold", "trust"),
               ("cannot get the worker's App token (https://private.invalid)", "credential"),
               ("unknown word and $123", "other"), (["secret"], "other")]
    rows += [ran(outcome="skipped", reason=r) for r, _ in reasons]
    path.write_bytes(b'{"ts":"\xff"}\n' + encode(bad + rows))
    j = Journal(path)
    j.poll()
    h = j.history(NOW, TZ)
    assert h["bad_lines"] == len(bad) + 1
    assert h["spend"]["unknown_cost_runs_7d"] == 6
    assert h["flow"]["days"][-1]["recorded"] == "partial"
    assert h["quality"]["reasons"] == [dict(code="other", count=2)]
    assert h["quality"]["unrecorded"] == 6
    assert h["bottlenecks"]["mean_7d"] == dict(runs=2, agent_s=0, gate_s=5, gate_wait_s=0)
    assert h["spend"]["tokens_7d"]["unknown_runs"] == 3
    assert h["blocked"] == [dict(code=k, count=v) for k, v in
                            [("other", 2), ("slots", 2), ("trust", 2), ("budget", 1), ("credential", 1)]]
    assert "private" not in json.dumps(h, allow_nan=False)


def finished(path):
    """Merges by a person come from the worker's list; a PR in both counts once, as the
    worker's, on the day of its merge."""
    day = timedelta(days=1)
    path.write_bytes(encode([ran(NOW - day, merged={"pr": 1}, cost_usd=6), ran(cost_usd=2),
                             ran(merged={"pr": 5}, work={"job": "round", "result": "merged"}),
                             ran(merged={"pr": 7}),  # an old row, not on the list: a round
                             ran(merged={"pr": 8}, work={"job": "merge", "result": "merged"})]))  # not listed yet
    j = Journal(path)
    j.poll()
    known = {"store": {"merged": {1: NOW - 2 * day, 2: NOW, 3: NOW - day, 4: NOW - 9 * day, 6: NOW + day},
                       "closed": [NOW - day, NOW - 30 * day]}, "new-store": None,
             "other": {"merged": {2: NOW}, "closed": []}}
    h = j.history(NOW, TZ, known)
    assert h["flow"]["finished_7d"] == dict(worker=2, person=3, closed=1, unknown_repos=["new-store"])
    assert [d["merged"] for d in h["flow"]["days"]] == [0, 0, 0, 0, 1, 1, 3], h["flow"]["days"]
    assert [d["cost_per_merged"] for d in h["spend"]["days"]][-2:] == [6, .6667]
    assert {r["repo"]: r["merged"] for r in h["flow"]["repos"]} == {"store": 2, "other": 1}
    assert sum(x["merged"] for x in h["flow"]["hours"]) == 3 and h["flow"]["days"][-1]["rounds_landed"] == 2
    bare = j.history(NOW, TZ)
    assert bare["flow"]["finished_7d"] is None and sum(d["merged"] for d in bare["flow"]["days"]) == 3
    # The same through the path that reads old rows again.
    j.history(NOW + 20 * day, TZ, known)
    assert j.history(NOW, TZ, known) == h
    text = prometheus(h)
    assert 'agent_factory_finished_7d{result="person"} 3' in text


def windows(path):
    us = timedelta(microseconds=1)
    day = timedelta(days=1)
    times = [NOW - day - us, NOW - day, NOW - day + us, NOW, NOW + us]
    rows = [ran(at, exit=1, work={"result": "no_work"}) for at in times]
    rows.extend(ran(at, outcome="skipped", reason="key 1 does not hold") for at in times)
    first = ran(NOW - 40 * day, merged={"pr": 9})
    path.write_bytes(encode([first, *rows, ran(merged=first["merged"])]))
    j = Journal(path)
    j.poll()
    for at, count in [(NOW, 3), (NOW + us, 3), (NOW + 2 * us, 2), (NOW + 10 * day, 0)]:
        h = j.history(at, TZ)
        assert h["polls"] == {"count": count, "errors": count}
        assert h["blocked"] == ([dict(code="trust", count=count)] if count else [])
        assert sum(d["merged"] for d in h["flow"]["days"]) == 0
        assert h["last_row_at"] == min(at, NOW + us).isoformat()
    assert j.history(NOW, TZ)["polls"]["count"] == 3
    # A deferred run had work: no idle poll, but its exit still counts.
    path.write_bytes(encode([ran(exit=1, work={"result": "deferred"})]))
    j = Journal(path)
    j.poll()
    assert j.history(NOW, TZ)["polls"] == {"count": 0, "errors": 1}


def legacy(path):
    path.write_bytes(encode([ran(merged={"pr": 4}), ran(cost_usd=.25), ran()]))
    j = Journal(path)
    j.poll()
    h = j.history(NOW, TZ)
    assert h["flow"]["days"][-1]["recorded"] == "no"
    for row in h["flow"]["hours"] + h["flow"]["repos"]:
        assert row["worked"] is None and row["opened"] is None
    assert h["spend"]["tokens_7d"] is None
    assert h["spend"]["days"][-1]["cost_per_merged"] == .25
    assert h["polls"] == dict(count=1, errors=0)


def daylight(path):
    for month, day, length in [(3, 9, 23), (11, 2, 25)]:
        start = datetime(2031, month, day, tzinfo=TZ).astimezone(timezone.utc)
        end = start + timedelta(hours=length)
        rows = [ran(start + timedelta(hours=i), cost_usd=1,
                    work={"result": "merged", "job": "issue"}) for i in range(-1, length+1)]
        path.write_bytes(encode(rows))
        j = Journal(path)
        j.poll()
        h = j.history(end - timedelta(microseconds=1), TZ)
        assert h["spend"]["days"][-1]["cost_usd"] == length
        assert h["flow"]["days"][-1]["worked"] == length
        counts = [row["worked"] for row in h["flow"]["hours"]]
        assert counts[1:3] == ([1, 0] if length == 23 else [2, 1])
        assert j.history(end, TZ)["flow"]["days"][-1]["worked"] == 1


def large(path):
    with path.open("wb") as f:
        for i in range(90_000):
            f.write(encode([ran(NOW - timedelta(seconds=3*i), run_id="a"*32,
                                duration_s=5, worker="standard", work={"result": "no_work"})]))
    j = Journal(path)
    t = perf_counter()
    j.poll()
    read = perf_counter() - t
    t = perf_counter()
    for _ in range(100):
        j.poll()
    idle = (perf_counter() - t) / 100
    t = perf_counter()
    h = j.history(NOW, TZ)
    history = perf_counter() - t
    assert h["polls"]["count"] == 28_801
    print(f"90,000 rows: read {read:.3f}s, unchanged {idle*1e6:.1f}us, history {history:.3f}s")
    assert read < 6 and idle < .01 and history < .5


def parse(text):
    """Accept only the metric names, labels and sample grammar used here."""
    samples, helps, types = {}, set(), set()
    name = r"agent_factory_[a-z][a-z0-9_]*"
    label = r'(repo|result|reason|phase|class)="((?:[^"\\\n]|\\["\\n])*)"'
    value = r'-?(?:[0-9]+(?:\.[0-9]*)?)(?:[eE][+-]?[0-9]+)?'
    assert text.endswith("\n")
    for line in text[:-1].split("\n"):
        help_line = re.fullmatch(r"# HELP (" + name + r") (.+)", line)
        type_line = re.fullmatch(r"# TYPE (" + name + r") gauge", line)
        if help_line:
            key = help_line[1]
            assert key not in helps
            helps.add(key)
        elif type_line:
            key = type_line[1]
            assert key in helps and key not in types
            types.add(key)
        else:
            m = re.fullmatch(f"({name})(?:\\{{({label}(?:,{label})*)\\}})? ({value})", line)
            assert m and m[1] in types, line
            labels = [(k, re.sub(r'\\(.)', lambda m: "\n" if m[1] == "n" else m[1], v))
                      for k, v in re.findall(label, m[2] or "")]
            assert len(dict(labels)) == len(labels)
            key = (m[1][len("agent_factory_"):], tuple(sorted(labels)))
            assert key not in samples
            samples[key] = float(m.groups()[-1])
    assert helps == types == {"agent_factory_" + k for k, _ in samples}
    return samples


def exposition():
    snap = json.loads((FIX / "snapshot.json").read_text())
    hostile = 'we\\st",phase="new\nline'
    snap["now"]["agents"][0]["repo"] = hostile
    text = prometheus(snap)
    gauges = parse(text)
    assert gauges["agents", (("phase", "gate"), ("repo", hostile))] == 1
    for field in ("team", "title"):
        secret = "private field"
        if field == "team":
            snap[field] = secret
        else:
            snap["now"]["agents"][0][field] = secret
    snap["setup"] = {"path": "/private field"}
    assert text == prometheus(snap)
    for name, value in dict(polling=1, run_slots_used=4, run_slots_total=5, gate_slots_used=1,
                            gate_slots_total=1, attempts_today=18, opened_today=11, merged_today=9,
                            rounds_today=0, cost_usd_today=38.4, cost_usd_7d=157.5,
                            errors_7d=snap["quality"]["errors"], unknown_cost_runs_7d=2,
                            polls_24h=1130, exit_errors_24h=2, stale=0, needs_person=2).items():
        assert gauges[name, ()] == value, name
    for k, v in snap["quality"]["first_gate"].items():
        assert gauges["first_gate_7d", (("result", k),)] == v
    for row in snap["blocked"]:
        assert gauges["blocked_24h", (("reason", row["code"]),)] == row["count"]
    for k, v in snap["spend"]["tokens_7d"].items():
        if k != "unknown_runs":
            assert gauges["tokens_7d", (("class", k),)] == v
    for phase in ("agent", "gate", "gate_wait"):
        assert gauges["mean_phase_seconds_7d", (("phase", phase),)] == snap["bottlenecks"]["mean_7d"][phase+"_s"]
    assert prometheus({}) == prometheus(dict.fromkeys(snap)) == ""
    assert prometheus({"flow": {"days": [None]}, "now": {"run_slots": None}}) == ""


def usage():
    summarize = runpy.run_path(str(ROOT / "bin/usage-report"))["summarize_offload"]
    calls = [dict(tool="query", alias="local-fast", ok=True, route=route)
             for route in ("local", "remote", "frontier")]
    calls.append(dict(tool="query", alias="local-fast", ok=False))
    events = [dict(tool="watch-tick", outcome="ran"), dict(tool="org-watch", event="on", ok=True),
              dict(tool="otel-export", route="local", ok=False)]
    summary = summarize(events + calls)
    assert summary == summarize(calls)
    assert summary["rows"] == 4 and summary["overall"]["failed"] == 1
    assert len(summary["by_route"]) == 4


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "runs.jsonl"
        for check in (finished, bad_fields, windows, legacy, daylight, large):
            check(path)
        exposition()
        usage()
        print("Bad inputs, windows, DST, performance, exposition and usage accounting passed.")
        fixture(path.with_name("fixture.jsonl"))
    print("factory-metrics: passed")
