#!/usr/bin/env python3
"""bin/bench scores and routes correctly, against a fake OpenAI-compatible server.

Runs the fictional acme cases (examples/acme/config/bench/cases) with four fake
candidates and a fake judge, all served by one local HTTP server:

  good   right facts, verbatim quotes, valid JSON, right labels
  bad    a quote that is not in the source, a forbidden claim, broken JSON,
         wrong labels, the superseded owner or date in each email thread
  empty  an empty answer (what a reasoning model returns when its budget runs out)
  cachey good's answers, each marked as a proxy cache replay

Expect: every task routes to good; bad shows made-up claims, a bad quote and
format failures; empty fails every run; --no-judge leaves the pattern-less facts
unscored; --report reprints the same summary from the results file.

Then `--units` (run under uv with pyyaml) loads bin/bench as a module and pins
the scorer and router on scenarios a review found passing when they must not.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv is unavailable.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
CASES = TARGET / "examples/acme/config/bench/cases"

GOOD_SUMMARY = """\
Decided: the export endpoint is CSV only for v1 (no Excel).

- bob: API side merged by 2027-01-15 -- "I'll have the API side merged by January 15."
- carol: quarantine the checkout test today; root cause by 2027-01-09 -- "Root cause by 2027-01-09."
  Error: TimeoutError: waiting for selector #pay-button exceeded 30000ms (web/tests/checkout.spec.ts line 88)
- alice: rota draft to everyone by Friday (no date stated).

Open: whether dave joins the on-call rota in January; whether export needs rate limits."""

BAD_SUMMARY = """\
Excel export was approved alongside CSV.
- bob: "I'll merge the API side by January 20 at the latest."
- dave will join the rota in January."""

GOOD_ACTIONS = json.dumps([
    {"owner": "bob", "task": "Merge the API side of the export endpoint", "due": "2027-01-15"},
    {"owner": "carol", "task": "Quarantine the checkout test", "due": None},
    {"owner": "carol", "task": "Find the checkout test root cause", "due": "2027-01-09"},
    {"owner": "alice", "task": "Send the rota draft", "due": None},
])

# The email-thread fixtures: (good, bad) per thread, keyed by its subject line.
THREADS = {
    "Subject: Billing migration plan": (
        [{"owner": "erin", "task": "Send the billing migration plan", "due": "2027-02-10"}],
        [{"owner": "erin", "task": "Send the billing migration plan", "due": "2027-02-03"}]),
    "Subject: Deploy alert noise": (
        [],
        [{"owner": "frank", "task": "Clean up the deploy alert rules", "due": None}]),
    "Subject: Incident runbook update": (
        [{"owner": "Heidi", "task": "Update the incident runbook", "due": "2027-01-20"}],
        [{"owner": "dave", "task": "Update the incident runbook", "due": "2027-01-20"}]),
    "Subject: Staging API keys": (
        [{"owner": "judy", "task": "Rotate the staging API keys", "due": None}],
        [{"owner": "judy", "task": "Rotate the staging API keys", "due": "2027-01-31"}]),
}

LABELS = {
    "pay-button": {"type": "bug", "priority": "p2", "team": "web"},
    ".xlsx": {"type": "feature", "priority": "p3", "team": "api"},
    "/v1/orders": {"type": "bug", "priority": "p1", "team": "api"},
}


def answer(model: str, system: str, user: str) -> str:
    if model == "empty":
        return ""
    if "grade a summary" in system:
        summary = user.split("Summary under test:\n---\n", 1)[1].split("\n---", 1)[0]
        ids = [ln.split(":", 1)[0][2:] for ln in user.split("Facts the summary must keep:\n", 1)[1]
               .split("\n\nReturn", 1)[0].splitlines() if ln.startswith("- ")]
        if "Excel export was approved" in summary:
            return json.dumps({"facts": {i: False for i in ids},
                               "unsupported": ["Excel export was approved", "bob's date is January 20"]})
        return json.dumps({"facts": {i: True for i in ids}, "unsupported": []})
    if "compress engineering material" in system:
        return GOOD_SUMMARY if model == "good" else BAD_SUMMARY
    if "extract action items" in system:
        for subject, (good, bad) in THREADS.items():
            if subject in user:
                return json.dumps(good if model == "good" else bad)
        return f"```json\n{GOOD_ACTIONS}\n```" if model == "good" else '[{"owner": "bob", "task": '
    if "label incoming" in system:
        for key, labels in LABELS.items():
            if key in user:
                if model == "good":
                    return json.dumps(labels)
                return json.dumps({**labels, "priority": "p3" if labels["priority"] != "p3" else "p1"})
    return "unexpected request"


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *_a) -> None:  # noqa: ANN002
        pass

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        msgs = body.get("messages") or []
        system = next((m["content"] for m in msgs if m["role"] == "system"), "")
        user = next((m["content"] for m in msgs if m["role"] == "user"), "")
        model = body.get("model", "")
        text = answer("good" if model == "cachey" else model, system, user)
        out = json.dumps({"model": body.get("model"),
                          "choices": [{"message": {"role": "assistant", "content": text}}],
                          "usage": {"prompt_tokens": 100, "completion_tokens": 50}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        if model == "cachey":
            self.send_header("x-litellm-cache-key", "replayed")
        self.end_headers()
        self.wfile.write(out)


def result_rows(path: Path) -> list[dict]:
    """The run rows of a results file, without its header and end marker."""
    return [r for r in map(json.loads, path.read_text().splitlines()) if "case" in r]


def replay_checks(results: Path, config: Path, out: Path, tmp: Path,
                  expect: Callable[[bool, str], None]) -> None:
    """--report on edited copies of a real results file."""
    lines = results.read_text().splitlines()
    header, end = json.loads(lines[0]), json.loads(lines[-1])
    expect("run" in header and header["run"]["bar"] == 0.8 and "run_end" in end
           and sorted(header["run"]["candidates"]) == ["bad", "cachey", "empty", "good"],
           "the results file starts with the run plan and ends with an end marker")

    def report(name: str, keep: list[str], *extra: str) -> dict:
        path = tmp / name
        path.write_text("\n".join(keep) + "\n")
        rc, stdout, stderr = run(["--json", "--report", str(path), *extra], config, out)
        return {(t["task"], t["candidate"]): t for t in json.loads(stdout)["table"]} if rc == 0 else {}

    strict = json.dumps({"run": {**header["run"], "bar": 0.9}})
    stored = report("bar.jsonl", [strict, *lines[1:]])
    given = report("bar.jsonl", [strict, *lines[1:]], "--bar", "0.5")
    expect("0.9" in stored.get(("classify", "bad"), {}).get("why", "")
           and given.get(("classify", "bad"), {}).get("why") == "",
           "--report uses the run's own bar unless --bar is given")
    cut = report("cut.jsonl", lines[:-1])
    expect(bool(cut) and all("did not finish" in t["why"] for t in cut.values()),
           "--report routes nothing from an interrupted run")
    gone = [ln for ln in lines if not ('"candidate": "good"' in ln and '"triage-api-500s"' in ln)]
    partial = report("gone.jsonl", gone)
    expect("planned case" in partial.get(("classify", "good"), {}).get("why", "")
           and partial.get(("extract", "good"), {}).get("why") == "",
           "--report refuses a candidate missing a planned case")
    partial = report("repeat.jsonl", [lines[0], *lines[2:]])
    first = json.loads(lines[1])
    expect("planned repeats" in partial[(first["task"], first["candidate"])]["why"],
           "--report refuses a candidate missing one repeat")
    bare = report("bare.jsonl", lines[1:])
    expect(bool(bare) and all("no run header" in t["why"] for t in bare.values()),
           "--report routes nothing from a file with no run header")


def run(args: list[str], config: Path, out: Path) -> tuple[int, str, str]:
    cmd = ["uv", "run", "--quiet", "--script", str(TARGET / "bin/bench"),
           "--config", str(config), "--cases", str(CASES), "--out", str(out), *args]
    env = {**os.environ, "HARNESS_NO_USAGE_LOG": "1", "NO_COLOR": "1"}
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
    return p.returncode, p.stdout, p.stderr


# --------------------------------------------------------------------------
# Units: the scorer and router in-process, one scenario per review finding.
# --------------------------------------------------------------------------


def load_bench():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("bench", str(TARGET / "bin/bench"))
    spec = importlib.util.spec_from_loader("bench", loader)
    module = importlib.util.module_from_spec(spec)
    # @dataclass looks the module up in sys.modules (Python 3.14 fails without it).
    sys.modules["bench"] = module
    loader.exec_module(module)
    return module


def row(task: str, cand: str, latency_ms: int, result: dict, case: str = "c", **extra) -> dict:
    return {"case": case, "task": task, "candidate": cand, "ok": True, "latency_ms": latency_ms,
            "completion_tokens": 10, "cached": False, "model_resolved": cand, "result": result,
            **extra}


FULL = {"score": 1.0, "format_ok": True, "invented_n": 0, "complete": True}
HALF = {**FULL, "score": 0.5}
THIN = "CSV only. 2027-01-15. 2027-01-09. TimeoutError: waiting for selector #pay-button exceeded 30000ms"

# Each unit is independent: it gets the module and the cases, returns True to
# pass, and an exception in one (a missing field, a renamed function) fails
# only that one. Runs in order; names say which review finding each pins.
UNITS: list[tuple[str, Callable]] = []


def unit(what: str) -> Callable[[Callable], Callable]:
    def register(fn: Callable) -> Callable:
        UNITS.append((what, fn))
        return fn
    return register


def routed(b, rows: list[dict], bar: float = 0.8) -> tuple[dict, dict]:  # noqa: ANN001
    # Synthetic rows are graded by today's rules unless a test says otherwise.
    s = b.summarize_rows([{"grading": b.GRADING_VERSION, **r} for r in rows], {}, bar)
    return s["routing"], {t["candidate"]: t for t in s["table"]}


def judge_endpoint(b):  # noqa: ANN001, ANN201
    return b.Endpoint(name="judge", kind="openai", base_url="http://127.0.0.1:9", model="judge")


def judge_says(b, case: dict, reply: Callable[[list[str]], str], output: str = THIN,  # noqa: ANN001
               judge=None, served: str = "judge") -> dict:  # noqa: ANN001
    """Score a summary with the judge call replaced by `reply(ids)` (raw reply text)."""
    real_call = b.call

    def fake(_ep, _system, prompt, *_a):  # noqa: ANN001, ANN002
        ids = [ln.split(":", 1)[0][2:] for ln in prompt.split("must keep:\n", 1)[1]
               .split("\n\nReturn", 1)[0].splitlines() if ln.startswith("- ")]
        return b.Reply(text=reply(ids), ok=True, model_resolved=served)
    b.call = fake
    try:
        return b.score(case, output, judge or judge_endpoint(b), None, 1)
    finally:
        b.call = real_call


def verdict(facts: Callable[[list[str]], object], unsupported: object = ()) -> Callable:
    return lambda ids: json.dumps({"facts": facts(ids), "unsupported": list(unsupported)
                                   if isinstance(unsupported, tuple) else unsupported})


# -- format_ok: a JSON consumer would accept the whole answer -----------------

@unit("classify: prose around the object fails format, labels still scored")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["triage-checkout-flake"],
                'Sure! {"type":"bug","priority":"p2","team":"web"} Hope that helps.', None, None, 1)
    return not r["format_ok"] and r["score"] == 1.0


@unit("classify: an extra unrequested key fails format")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["triage-checkout-flake"],
                '{"type":"bug","priority":"p2","team":"web","confidence":"high"}', None, None, 1)
    return not r["format_ok"]


@unit("classify: a missing field fails format")
def _(b, cases):  # noqa: ANN001, ANN202
    return not b.score(cases["triage-checkout-flake"], '{"type":"bug","priority":"p2"}',
                       None, None, 1)["format_ok"]


@unit("classify: one fence around the whole answer is fine")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["triage-checkout-flake"],
                '```json\n{"type":"bug","priority":"p2","team":"web"}\n```', None, None, 1)
    return r["format_ok"] and r["score"] == 1.0


@unit("extract: prose around the array fails format")
def _(b, cases):  # noqa: ANN001, ANN202
    return not b.score(cases["planning-sync-actions"], "Here you go: [] done", None, None, 1)["format_ok"]


@unit("classify: values compare with their JSON type (\"1\" is not 1, true is not 1)")
def _(b, cases):  # noqa: ANN001, ANN202
    numeric = {**cases["triage-checkout-flake"], "fields": {"priority": [1, 2]}, "expected": {"priority": 1}}
    as_text = b.score(numeric, '{"priority":"1"}', None, None, 1)
    as_bool = b.score(numeric, '{"priority":true}', None, None, 1)
    as_int = b.score(numeric, '{"priority":1}', None, None, 1)
    return (not as_text["format_ok"] and as_text["score"] == 0.0 and not as_bool["format_ok"]
            and as_bool["score"] == 0.0 and as_int["format_ok"] and as_int["score"] == 1.0)


@unit("classify: typed comparison is recursive; 1 equals 1.0; true is not 1")
def _(b, cases):  # noqa: ANN001, ANN202
    nested = {**cases["triage-checkout-flake"], "fields": {"v": [[1], [2]]}, "expected": {"v": [1]}}
    as_bool = b.score(nested, '{"v":[true]}', None, None, 1)
    num = {**cases["triage-checkout-flake"], "fields": {"v": [1, 2]}, "expected": {"v": 1}}
    as_float = b.score(num, '{"v":1.0}', None, None, 1)
    return (not as_bool["format_ok"] and as_bool["score"] == 0.0
            and as_float["format_ok"] and as_float["score"] == 1.0)


@unit("extract: due must be a real calendar date")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["thread-deadline-corrected"], json.dumps(
        [{"owner": "erin", "task": "Send the migration plan", "due": "2027-02-31"}]), None, None, 1)
    return not r["format_ok"] and b.is_date("2028-02-29") and not b.is_date("2027-02-29")


# -- extract: no credit for the wrong person, action or date -------------------

WRONG_PEOPLE = [
    {"owner": "Bobette", "task": "Merge the export API", "due": "2027-01-15"},
    {"owner": "Carolina", "task": "Quarantine the checkout test", "due": None},
    {"owner": "carol", "task": "Find the checkout root cause", "due": "2027-01-09"},
    {"owner": "Alice", "task": "Send the rota draft"},
]


@unit("extract: owner is equality, not substring")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["planning-sync-actions"], json.dumps(WRONG_PEOPLE), None, None, 1)
    return r["recall"] == 0.25 and r["invented_n"] == 3


@unit("extract: a missing due key fails format")
def _(b, cases):  # noqa: ANN001, ANN202
    return not b.score(cases["planning-sync-actions"], json.dumps(WRONG_PEOPLE),
                       None, None, 1)["format_ok"]


@unit("extract: every match pattern must hit the task")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["planning-sync-actions"], json.dumps(
        [{"owner": "bob", "task": "Cancel export API", "due": "2027-01-15"}]), None, None, 1)
    return r["recall"] == 0.0


@unit("extract: a missing due key never equals due: null")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["planning-sync-actions"], json.dumps(
        [{"owner": "alice", "task": "Send the rota draft"}]), None, None, 1)
    return r["recall"] == 0.0


@unit("extract: an extra key on an item fails format")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["planning-sync-actions"], json.dumps(
        [{"owner": "alice", "task": "Send the rota draft", "due": None, "priority": "high"}]),
        None, None, 1)
    return not r["format_ok"]


@unit("extract: matching is maximum one-to-one, so answer order does not matter")
def _(b, cases):  # noqa: ANN001, ANN202
    case = {**cases["thread-reassigned"], "expected": [
        {"owner": "erin", "due": None, "match": ["^review", "plan"]},
        {"owner": "erin", "due": None, "match": ["^review", "launch plan"]}]}
    answer = [{"owner": "erin", "task": "review the migration plan", "due": None},
              {"owner": "erin", "task": "review the launch plan", "due": None}]
    scores = [b.score(case, json.dumps(a), None, None, 1)["score"] for a in (answer, answer[::-1])]
    return scores == [1.0, 1.0]


@unit("extract: aliases and any-of entries match")
def _(b, cases):  # noqa: ANN001, ANN202
    aliased = {**cases["planning-sync-actions"], "expected": [
        {"owner": "bob", "aliases": ["Bob B."], "due": None, "match": ["merge", ["api", "endpoint"]]}]}
    r = b.score(aliased, json.dumps([{"owner": "Bob B.", "task": "Merge the endpoint", "due": None}]),
                None, None, 1)
    return r["score"] == 1.0 and r["format_ok"]


@unit("extract: the right object with the wrong action gets no credit")
def _(b, cases):  # noqa: ANN001, ANN202
    reassigned = b.score(cases["thread-reassigned"], json.dumps(
        [{"owner": "heidi", "task": "Delete the incident runbook", "due": "2027-01-20"}]), None, None, 1)
    rota = b.score(cases["planning-sync-actions"], json.dumps(
        [{"owner": "alice", "task": "Cancel the rota draft", "due": None}]), None, None, 1)
    return reassigned["score"] == 0.0 and reassigned["invented_n"] == 1 and rota["recall"] == 0.0


@unit("extract: a noun that looks like the action is not the action")
def _(b, cases):  # noqa: ANN001, ANN202
    draft = b.score(cases["thread-deadline-corrected"], json.dumps(
        [{"owner": "erin", "task": "Cancel the draft migration plan", "due": "2027-02-10"}]), None, None, 1)
    merge = b.score(cases["planning-sync-actions"], json.dumps(
        [{"owner": "bob", "task": "Revert the merge of the export API", "due": "2027-01-15"}]), None, None, 1)
    return draft["score"] == 0.0 and merge["recall"] == 0.0


# Per email thread: the right answer, and a wrong answer that the first scorer
# (81ee351) passed with 1.0 -- substring owner, any-one pattern, prose around
# the JSON, a missing due key read as null.
THREAD_ANSWERS = {
    "thread-deadline-corrected": (
        [{"owner": "erin", "task": "Send the billing migration plan", "due": "2027-02-10"}],
        '[{"owner": "Erin K.", "task": "Cancel the migration plan", "due": "2027-02-10"}]'),
    "thread-proposal-declined": (
        [],
        "No one accepted anything, so: []"),
    "thread-reassigned": (
        [{"owner": "Heidi", "task": "Update the incident runbook", "due": "2027-01-20"}],
        '[{"owner": "heidi", "task": "Delete the incident runbook", "due": "2027-01-20"}]'),
    "thread-no-due-date": (
        [{"owner": "judy", "task": "Rotate the staging API keys", "due": None}],
        '[{"owner": "judy", "task": "Rotate the staging API keys"}]'),
}


def _thread_unit(case_id: str) -> None:
    good, sly = THREAD_ANSWERS[case_id]

    @unit(f"{case_id}: the final owner, action and date score 1.0")
    def _(b, cases):  # noqa: ANN001, ANN202
        r = b.score(cases[case_id], json.dumps(good), None, None, 1)
        return r["score"] == 1.0 and r["format_ok"]

    @unit(f"{case_id}: an answer the first scorer passed now fails")
    def _(b, cases):  # noqa: ANN001, ANN202
        r = b.score(cases[case_id], sly, None, None, 1)
        return r["score"] < 1.0 or not r["format_ok"]


for _case_id in THREAD_ANSWERS:
    _thread_unit(_case_id)


# -- summarize: only a fully graded run can route ------------------------------

@unit("summarize: no judge leaves 4 of 8 facts unscored, run incomplete")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["planning-sync-summary"], THIN, None, None, 1)
    return not r["complete"] and (r["facts_scored"], r["facts_total"]) == (4, 8)


@unit("summarize: dates alone do not prove who does what by when")
def _(b, cases):  # noqa: ANN001, ANN202
    case = cases["planning-sync-summary"]
    dates = b.score(case, "Dates discussed: January 15 and 2027-01-09.", None, None, 1)["facts"]
    lines = b.score(case, "- Bob merges the export API by January 15.\n"
                          "- carol: root cause of the checkout flake by 2027-01-09.", None, None, 1)["facts"]
    keys = ("bob-api-date", "carol-root-cause")
    return not any(dates[k] for k in keys) and all(lines[k] for k in keys)


@unit("summarize: an incomplete run is not routable; table shows coverage")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["planning-sync-summary"], THIN, None, None, 1)
    routing, t = routed(b, [row("summarize", "thin", 100, r)])
    return routing["summarize"] is None and t["thin"]["facts"] == "4/8"


@unit("summarize: a valid verdict completes the run")
def _(b, cases):  # noqa: ANN001, ANN202
    r = judge_says(b, cases["planning-sync-summary"], verdict(lambda ids: {i: True for i in ids}))
    return r["complete"] and r["score"] == 1.0


@unit("summarize: judge string 'false' is refused, not counted as kept")
def _(b, cases):  # noqa: ANN001, ANN202
    r = judge_says(b, cases["planning-sync-summary"], verdict(lambda ids: {i: "false" for i in ids}))
    return not r["complete"] and "true/false" in r["incomplete_why"]


@unit("summarize: judge verdict missing a fact id is refused")
def _(b, cases):  # noqa: ANN001, ANN202
    r = judge_says(b, cases["planning-sync-summary"], verdict(lambda ids: {i: True for i in ids[1:]}))
    return not r["complete"] and "missing" in r["incomplete_why"]


@unit("summarize: judge unsupported must be a list of strings")
def _(b, cases):  # noqa: ANN001, ANN202
    r = judge_says(b, cases["planning-sync-summary"],
                   verdict(lambda ids: {i: True for i in ids}, unsupported="none"))
    return not r["complete"]


@unit("summarize: a non-object judge reply leaves the run incomplete")
def _(b, cases):  # noqa: ANN001, ANN202
    r = judge_says(b, cases["planning-sync-summary"], lambda ids: json.dumps(["not", "an", "object"]))
    return not r["complete"]


@unit("summarize: a JSON verdict followed by prose is not a verdict")
def _(b, cases):  # noqa: ANN001, ANN202
    good = verdict(lambda ids: {i: True for i in ids})
    r = judge_says(b, cases["planning-sync-summary"], lambda ids: good(ids) + "\nI cannot grade this.")
    return not r["complete"] and "standalone" in r["incomplete_why"]


@unit("judge: NaN in the reply is not JSON")
def _(b, cases):  # noqa: ANN001, ANN202
    r = judge_says(b, cases["planning-sync-summary"],
                   lambda ids: '{"facts": %s, "unsupported": [], "conf": NaN}'
                   % json.dumps({i: True for i in ids}))
    nan_only = judge_says(b, cases["planning-sync-summary"],
                          lambda ids: '{"facts": %s, "unsupported": [NaN]}' % json.dumps({i: True for i in ids}))
    return not r["complete"] and not nan_only["complete"]


@unit("judge: an unasked top-level key is refused")
def _(b, cases):  # noqa: ANN001, ANN202
    r = judge_says(b, cases["planning-sync-summary"],
                   lambda ids: json.dumps({"facts": {i: True for i in ids}, "unsupported": [], "note": "ok"}))
    return not r["complete"] and "unasked keys" in r["incomplete_why"]


@unit("judge: an alias judge answered by a fallback rung does not grade")
def _(b, cases):  # noqa: ANN001, ANN202
    judge = b.Endpoint.parse("local-big", "judge")
    ok = verdict(lambda ids: {i: True for i in ids})
    fell = judge_says(b, cases["planning-sync-summary"], ok, judge=judge, served="local-big-degraded")
    own = judge_says(b, cases["planning-sync-summary"], ok, judge=judge, served="local-big")
    return not fell["complete"] and "fallback" in fell["incomplete_why"] and own["complete"]


@unit("a row graded under another rules version does not route")
def _(b, cases):  # noqa: ANN001, ANN202
    # 617f67f wrote complete=true for a verdict followed by prose; no version.
    old = {**FULL, "judged": True, "judge_note": ""}
    s = b.summarize_rows([row("summarize", "x", 100, old)], {}, 0.8)
    t = s["table"][0]
    return s["routing"]["summarize"] is None and "older rules" in t["why"]


@unit("--report: a row from before complete grading was tracked does not route")
def _(b, cases):  # noqa: ANN001, ANN202
    # The shape 81ee351 wrote: every fact matched by a pattern, judge failed.
    old = {"score": 1.0, "facts": {"a": True}, "missed": [], "unscored": [], "quotes": 0,
           "bad_quotes": [], "forbidden": [], "invented": [], "invented_n": 0, "format_ok": True,
           "judged": False, "judge_note": "judge answer was not JSON"}
    old_classify = {"score": 1.0, "format_ok": True, "invented_n": 0}
    failed_judge = {**FULL, "judge_note": "judge failed: HTTP 500"}
    routing, _t = routed(b, [row("summarize", "x", 100, old), row("classify", "x", 100, old_classify),
                             row("extract", "x", 100, failed_judge)])
    return routing == {"summarize": None, "classify": None, "extract": None}


@unit("summarize: a short made-up quote is checked; single quoted words are not")
def _(b, cases):  # noqa: ANN001, ANN202
    src = cases["planning-sync-summary"]["input"]
    n, bad = b.check_quotes('Alice said "ship today". The "CSV" format stays.\n  > ship it now', src)
    good_n, good_bad = b.check_quotes('Bob: "I\'ll have the API side merged by January 15."', src)
    return n == 2 and bad == ["ship today", "ship it now"] and good_n == 1 and not good_bad


@unit("a quote cannot shorten a date")
def _(b, cases):
    return b.check_quotes('"January 1"', "due January 15") == (1, ["January 1"])


@unit("summarize: the bench sends bin/local summarize's token budget for max_words")
def _(b, cases):  # noqa: ANN001, ANN202
    case = cases["planning-sync-summary"]
    budgets = [b.build_prompt({**case, "max_words": w})[2] for w in (None, 100, 1000)]
    return budgets == [b.LOCAL.summarize_budget(w) for w in (None, 100, 1000)] and budgets[1] == 512


# -- summarize: the judge never sees a cut source; long cases are labeled ------

LONG_TAIL = "\nalice: Correction -- bob's API merge moves to 2027-01-29."


@unit("summarize: a source over the judge limit is not sent cut; run incomplete")
def _(b, cases):  # noqa: ANN001, ANN202
    long_case = {**cases["planning-sync-summary"], "input": "x" * b.JUDGE_SOURCE_LIMIT + LONG_TAIL}
    asked: list[int] = []
    r = judge_says(b, long_case, lambda ids: asked.append(1) or "{}")
    return not asked and not r["complete"] and "judge limit" in r["incomplete_why"]


@unit("summarize: input over the production chunk size is labeled raw single call")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score({**cases["planning-sync-summary"], "input": "x" * 6006}, THIN, None, None, 1)
    return r["prod_chunks"] > 1 and r["context"].startswith("raw single call")


@unit("summarize: a short case is labeled single call")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["planning-sync-summary"], THIN, None, None, 1)
    return r["prod_chunks"] == 1 and r["context"] == "single call"


@unit("summarize: a fully graded raw long-context run is reported, not routed")
def _(b, cases):  # noqa: ANN001, ANN202
    long_case = {**cases["planning-sync-summary"],
                 "input": cases["planning-sync-summary"]["input"] + "\n" + "x" * 6006}
    r = judge_says(b, long_case, verdict(lambda ids: {i: True for i in ids}))
    routing, t = routed(b, [row("summarize", "long", 100, r, prod_chunks=r["prod_chunks"])], 0.5)
    t = t["long"]
    return (r["complete"] and r["prod_chunks"] > 1 and routing["summarize"] is None
            and t["raw_score"] == 1.0 and t["raw_context"] == 1 and "raw long-context" in t["why"])


@unit("summarize: raw long-context runs do not change a mixed candidate's score")
def _(b, cases):  # noqa: ANN001, ANN202
    raw = {**HALF, "prod_chunks": 3}
    routing, t = routed(b, [row("summarize", "m", 100, FULL, case="short"),
                            row("summarize", "m", 900, raw, case="long", prod_chunks=3)])
    t = t["m"]
    return (routing["summarize"] == "m" and t["score"] == 1.0 and t["raw_score"] == 0.5
            and t["p50_ms"] == 100 and t["cases"] == "1/1")


# -- routing: a cache replay or a fallback rung never wins under the alias -----

def _direct():  # noqa: ANN202
    return row("classify", "direct", 300, FULL, kind="openai", requested="tag:1")


@unit("cache only: replayed answers do not win")
def _(b, cases):  # noqa: ANN001, ANN202
    routing, t = routed(b, [row("classify", "local-big", 1, FULL, cached=True), _direct()])
    return routing["classify"] == "direct" and "cache" in t["local-big"]["why"]


@unit("fallback only: local-big served by a fallback rung does not win")
def _(b, cases):  # noqa: ANN001, ANN202
    for served in ("ollama/<tag>", "local-big-degraded", "local-big-remote"):
        routing, t = routed(b, [row("classify", "local-big", 1, FULL, model_resolved=served,
                                    kind="alias"), _direct()])
        if not (routing["classify"] == "direct" and "fallback" in t["local-big"]["why"]
                and served in t["local-big"]["served"]):
            return False
    return True


@unit("an alias served under its own name still wins")
def _(b, cases):  # noqa: ANN001, ANN202
    routing, _t = routed(b, [row("classify", "local-big", 1, FULL, kind="alias"), _direct()])
    return routing["classify"] == "local-big"


@unit("a direct candidate has no fallback rule")
def _(b, cases):  # noqa: ANN001, ANN202
    routing, _t = routed(b, [row("classify", "direct", 1, FULL, kind="openai", requested="tag:1",
                                 model_resolved="tag:1-q4")])
    return routing["classify"] == "direct"


@unit("mixed: a cached row is left out of latency")
def _(b, cases):  # noqa: ANN001, ANN202
    routing, t = routed(b, [row("classify", "local-big", 300, FULL, case="c1", kind="alias"),
                            row("classify", "local-big", 1, FULL, case="c1", kind="alias", cached=True),
                            row("classify", "fast", 200, FULL, case="c1")])
    return t["local-big"]["p50_ms"] == 300 and t["local-big"]["cached"] == 1 and routing["classify"] == "fast"


@unit("mixed: a fallback row is left out of score and latency")
def _(b, cases):  # noqa: ANN001, ANN202
    routing, t = routed(b, [row("classify", "local-big", 1, FULL, case="c1", kind="alias",
                                model_resolved="ollama/<tag>"),
                            row("classify", "local-big", 500, HALF, case="c1", kind="alias")])
    t = t["local-big"]
    return t["score"] == 0.5 and t["fallback"] == 1 and t["p50_ms"] == 500 and routing["classify"] is None


@unit("mixed: a case measured only through a fallback blocks routing")
def _(b, cases):  # noqa: ANN001, ANN202
    routing, t = routed(b, [row("classify", "local-big", 100, FULL, case="c1", kind="alias"),
                            row("classify", "local-big", 1, FULL, case="c2", kind="alias",
                                model_resolved="ollama/<tag>")])
    return routing["classify"] is None and "fallback" in t["local-big"]["why"]


@unit("cached answers do not lift the score: one live 0.5 and three cached 1.0")
def _(b, cases):  # noqa: ANN001, ANN202
    rows = [row("classify", "a", 100, HALF)] + [row("classify", "a", 1, FULL, cached=True)] * 3
    routing, t = routed(b, rows)
    return t["a"]["score"] == 0.5 and routing["classify"] is None


@unit("score is the mean of case means, so uneven fallback coverage cannot skew it")
def _(b, cases):  # noqa: ANN001, ANN202
    rows = ([row("classify", "local-big", 100, FULL, case="easy", kind="alias")] * 3
            + [row("classify", "local-big", 100, HALF, case="hard", kind="alias")]
            + [row("classify", "local-big", 100, FULL, case="hard", kind="alias",
                   model_resolved="ollama/<tag>")] * 2)
    routing, t = routed(b, rows)
    return t["local-big"]["score"] == 0.75 and routing["classify"] is None


@unit("every case needs a live answer: a cached-only case blocks routing")
def _(b, cases):  # noqa: ANN001, ANN202
    routing, t = routed(b, [row("classify", "a", 100, FULL, case="c1"),
                            row("classify", "a", 1, FULL, case="c2", cached=True)])
    return routing["classify"] is None and t["a"]["cases"] == "1/2" and "no live answer" in t["a"]["why"]


@unit("bar must be a finite number in [0, 1]")
def _(b, cases):  # noqa: ANN001, ANN202
    refused = 0
    for bad in (float("nan"), float("inf"), -0.1, 1.5, "high", None, True):
        try:
            b.summarize_rows([row("classify", "z", 100, {**FULL, "score": 0.0})], {}, bad)
        except b.h.HarnessError:
            refused += 1
    return refused == 7 and b.check_bar("0.8", "t") == 0.8 and b.check_bar(1, "t") == 1.0


@unit("the bar compares the unrounded score: 2 of 3 does not pass 0.667")
def _(b, cases):  # noqa: ANN001, ANN202
    r = b.score(cases["triage-checkout-flake"], '{"type":"bug","priority":"p2","team":"api"}',
                None, None, 1)
    routing, _t = routed(b, [row("classify", "x", 100, r)], 0.667)
    return routing["classify"] is None


@unit("latency: median per case, then mean over cases, so repeats do not skew speed")
def _(b, cases):  # noqa: ANN001, ANN202
    rows = ([row("classify", "A", 50, FULL, case="easy")] * 3 + [row("classify", "A", 1000, FULL, case="hard")]
            + [row("classify", "B", 40, FULL, case="easy"), row("classify", "B", 900, FULL, case="hard")])
    routing, t = routed(b, rows)
    return routing["classify"] == "B" and t["A"]["p50_ms"] == 525 and t["B"]["p50_ms"] == 470


# -- destinations: where case text goes ----------------------------------------

@unit("destination labels for direct endpoints")
def _(b, cases):  # noqa: ANN001, ANN202
    cfg = b.h.Config()
    dest = {name: " ".join(b.destination(b.Endpoint.parse(raw, "t"), cfg)) for name, raw in {
        "loop": {"name": "loop", "base_url": "http://127.0.0.1:11434/v1", "model": "m"},
        "tailnet": {"name": "tailnet", "base_url": "http://100.101.102.103:11434/v1", "model": "m"},
        "lan": {"name": "lan", "base_url": "http://192.168.1.20:11434/v1", "model": "m"},
        "vendor": {"name": "vendor", "base_url": "https://api.example.com/v1", "model": "m"},
        "frontier": {"name": "frontier", "kind": "anthropic", "model": "m"},
    }.items()}
    return (dest["loop"].startswith("local ") and dest["tailnet"].startswith("other machine")
            and dest["lan"].startswith("other machine") and dest["vendor"].startswith("hosted")
            and dest["frontier"].startswith("hosted") and "api.anthropic.com" in dest["frontier"])


def _tier_cfg(b, tier: str, host: str = "127.0.0.1"):  # noqa: ANN001, ANN202
    return b.h.Config(tier_setting=tier, host=host)


@unit("the acme starter config is local on every stock tier: candidates and judge")
def _(b, cases):  # noqa: ANN001, ANN202
    acme = b.h.load_yaml(TARGET / "examples/acme/config/bench.yaml")
    eps = [b.Endpoint.parse(c, "candidates") for c in acme["candidates"]]
    eps += [b.Endpoint.parse(acme["judge"], "judge")] if acme.get("judge") else []
    wheres = {(t, e.name): b.destination(e, _tier_cfg(b, t), overrides={})[0]
              for t in b.h.TIERS for e in eps}
    return bool(eps) and set(wheres.values()) == {"local"}


@unit("local-big leaves the machine on every stock tier (hosted, or a hosted fallback)")
def _(b, cases):  # noqa: ANN001, ANN202
    big = b.Endpoint.parse("local-big", "t")
    saved = os.environ.pop("OSS_API_BASE", None)
    try:
        unset = all(b.destination(big, _tier_cfg(b, t), overrides={})[0] == "hosted" for t in b.h.TIERS)
        os.environ["OSS_API_BASE"] = "https://oss.example.com/v1"
        set_ = all(b.destination(big, _tier_cfg(b, t), overrides={})[0] == "hosted" for t in b.h.TIERS)
    finally:
        os.environ.pop("OSS_API_BASE", None)
        if saved is not None:
            os.environ["OSS_API_BASE"] = saved
    return unset and set_


@unit("a proxy on a LAN address is not local, even for a local model")
def _(b, cases):  # noqa: ANN001, ANN202
    fast = b.Endpoint.parse("local-fast", "t")
    where, detail = b.destination(fast, _tier_cfg(b, "128gb", host="192.168.1.20"), overrides={})
    return where == "other machine" and "192.168.1.20" in detail


@unit("params may not reroute a request (model, api_base, base_url, fallbacks)")
def _(b, cases):  # noqa: ANN001, ANN202
    refused = 0
    for key in ("model", "api_base", "base_url", "fallbacks"):
        try:
            b.Endpoint.parse({"name": "local-fast", "params": {key: "local-big-remote"}}, "t")
        except b.h.HarnessError:
            refused += 1
    return refused == 4


@unit("a direct entry aimed at the harness proxy is labeled as the alias it names")
def _(b, cases):  # noqa: ANN001, ANN202
    cfg = _tier_cfg(b, "64gb")
    proxied = b.Endpoint.parse({"name": "d", "base_url": "http://localhost:4000/v1",
                                "model": "local-big-remote"}, "t", cfg)
    where, detail = b.destination(proxied, cfg, overrides={})
    other = b.Endpoint.parse({"name": "o", "base_url": "http://127.0.0.1:11434/v1", "model": "m"}, "t")
    return where == "hosted" and proxied.model in detail and b.destination(other, cfg, overrides={})[0] == "local"


@unit("proxy aliases and direct proxy entries send credentials and skip the cache")
def _(b, cases):
    cfg = _tier_cfg(b, "64gb")
    entries = ["local-fast", {"name": "short", "base_url": cfg.base_url, "model": "local-fast"}]
    response = {"model": "local-big", "choices": [{"message": {"content": "ok"}}]}
    for raw in entries:
        ep = b.Endpoint.parse(raw, "test", cfg)
        with patch.dict(os.environ, LITELLM_MASTER_KEY="test-key"), patch.object(
            b, "_request", return_value=(response, {"x-litellm-cache-key": "hit"})
        ) as request, patch.object(b.h, "log_usage") as journal:
            reply = b.call(ep, "system", "prompt", 128, cfg, 1, "bench:judge")
        url, body, headers, timeout = request.call_args.args
        if (url != cfg.base_url + "/chat/completions" or body["model"] != "local-fast"
                or headers.get("Authorization") != "Bearer test-key"
                or body.get("cache") != {"no-cache": True, "no-store": True}
                or not reply.cached or not journal.call_args.kwargs["fallback"]
                or journal.call_args.kwargs["tool"] != "bench:judge"):
            return False
    return True


@unit("an upstream read from the proxy's environment is never labeled local")
def _(b, cases):  # noqa: ANN001, ANN202
    remote = b.Endpoint.parse("local-big-remote", "t")
    saved = os.environ.get("OSS_API_BASE")
    try:
        os.environ["OSS_API_BASE"] = "http://127.0.0.1:8000/v1"
        where, detail = b.destination(remote, _tier_cfg(b, "128gb"), overrides={})
    finally:
        os.environ.pop("OSS_API_BASE", None)
        if saved is not None:
            os.environ["OSS_API_BASE"] = saved
    return where == "unknown" and "unverified" in detail


@unit("an override that points a rung at another machine is labeled from its api_base")
def _(b, cases):  # noqa: ANN001, ANN202
    fast = b.Endpoint.parse("local-fast", "t")
    overrides = {"litellm_params": {"local-fast": {"api_base": "http://100.101.102.103:11434"}}}
    where, detail = b.destination(fast, _tier_cfg(b, "64gb"), overrides=overrides)
    return where == "other machine" and "100.101.102.103" in detail


def units_main() -> int:
    failures: list[str] = []
    try:
        b = load_bench()
        cases = {c["id"]: c for c in b.load_cases(CASES)}
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL cannot load bin/bench: {type(exc).__name__}: {exc}")
        return 1
    for what, fn in UNITS:
        try:
            if not fn(b, cases):
                failures.append(what)
        except Exception as exc:  # noqa: BLE001 -- one broken unit must not hide the rest
            failures.append(f"{what} (raised {type(exc).__name__}: {exc})")
    for f in failures:
        print(f"FAIL {f}")
    print(f"units: {len(UNITS) - len(failures)} of {len(UNITS)} passed")
    return 1 if failures else 0


def run_units() -> tuple[int, str]:
    cmd = ["uv", "run", "--quiet", "--with", "pyyaml", "python", "-I", __file__, "--units"]
    env = {**os.environ, "HARNESS_NO_USAGE_LOG": "1", "NO_COLOR": "1",
           "HARNESS_EVAL_TARGET": str(TARGET)}
    p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
    return p.returncode, (p.stdout + p.stderr)[-4000:]


def main() -> int:
    if not shutil.which("uv"):
        print("skip: uv not installed")
        return 77
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    failures: list[str] = []

    def expect(cond: bool, what: str) -> None:
        if not cond:
            failures.append(what)

    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "bench.yaml"
        config.write_text(json.dumps({
            "bar": 0.8,
            "candidates": [{"name": n, "base_url": base, "model": n} for n in ("good", "bad", "empty", "cachey")],
            "judge": {"name": "judge", "base_url": base, "model": "judge"},
        }))
        out = Path(tmp) / "out"

        rc, stdout, stderr = run(["--json", "--repeat", "2"], config, out)
        if rc != 0:
            print(f"FAIL bin/bench exited {rc}\n{stderr[-2000:]}")
            return 1
        summary = json.loads(stdout)
        rows = {(t["task"], t["candidate"]): t for t in summary["table"]}
        expect(summary["routing"] == {"classify": "good", "extract": "good", "summarize": "good"},
               f"routing: {summary['routing']}")
        expect(rows[("summarize", "good")]["score"] == 1.0, "good summary scores 1.0")
        expect(rows[("summarize", "good")]["invented"] == 0, "good summary invents nothing")
        expect(rows[("summarize", "bad")]["invented"] > 0, "bad summary: made-up claims counted")
        expect(rows[("extract", "bad")]["fails"] > 0, "broken JSON counts as a format failure")
        expect(rows[("classify", "good")]["score"] == 1.0, "good labels score 1.0")
        expect(rows[("classify", "bad")]["score"] < 1.0, "wrong labels lose score")
        for task in ("summarize", "extract", "classify"):
            r = rows[(task, "empty")]
            expect(r["fails"] == r["runs"] and r["score"] is None, f"empty answers fail ({task})")
        expect(rows[("summarize", "good")]["spread"] == 0.0, "repeat spread computed")
        cachey = [rows[(task, "cachey")] for task in ("summarize", "extract", "classify")]
        expect(all(c["cached"] == c["runs"] and c["p50_ms"] is None and "cache" in c["why"]
                   for c in cachey), "cache replays: no latency, not routable")

        results = sorted(out.glob("*.jsonl"))
        expect(len(results) == 1, "one results file per run")
        bad_rows = [json.loads(ln) for ln in results[0].read_text().splitlines()
                    if '"candidate": "bad"' in ln and '"task": "summarize"' in ln]
        expect(bool(bad_rows) and bad_rows[0]["result"]["bad_quotes"]
               == ["I'll merge the API side by January 20 at the latest."],
               "a quote not in the source is caught by the script")
        expect(bool(bad_rows) and len(bad_rows[0]["result"]["forbidden"]) == 2,
               "forbidden claims are caught by the script")

        all_rows = result_rows(results[0])
        threads = [r for r in all_rows if r["case"].startswith("thread-")]
        expect(len({r["case"] for r in threads}) == 4, "the four email-thread cases ran")
        for r in threads:
            if r["candidate"] == "good":
                expect(r["result"]["score"] == 1.0 and r["result"]["format_ok"],
                       f"{r['case']}: the final owner, action and date score 1.0")
            elif r["candidate"] == "bad":
                expect(r["result"]["score"] == 0.0 and r["result"]["invented_n"] == 1,
                       f"{r['case']}: the superseded or guessed item scores 0 and counts as invented")
        broken = [r for r in all_rows if r["case"] == "planning-sync-actions"
                  and r["candidate"] == "bad"]
        expect(bool(broken) and not any(r["result"]["format_ok"] for r in broken),
               "broken JSON is a format failure")

        rc_cli, _o, err_cli = run(["--list", "--bar", "nan"], config, out)
        nan_config = Path(tmp) / "nan.yaml"
        nan_config.write_text(config.read_text().replace('"bar": 0.8', '"bar": .nan'))
        rc_conf, _o, err_conf = run(["--list"], nan_config, out)
        expect(rc_cli != 0 and "0 to 1" in err_cli and rc_conf != 0 and "0 to 1" in err_conf,
               "a NaN bar is refused from the CLI and from the config")

        rc, listed, _ = run(["--list"], config, out)
        expect(rc == 0 and "case text goes to:" in listed and "judge: judge" in listed
               and f"local         {base}" in listed,
               "--list prints each candidate's and the judge's destination")

        replay_checks(results[0], config, out, Path(tmp), expect)

        rc, stdout2, _ = run(["--json", "--report", str(results[0])], config, out)
        expect(rc == 0 and json.loads(stdout2) == summary, "--report reprints the same summary")

        rc, stdout3, stderr3 = run(["--json", "--no-judge", "--task", "summarize",
                                    "--candidate", "good"], config, out)
        nj = json.loads(stdout3) if rc == 0 else {}
        nj_rows = result_rows(sorted(out.glob("*.jsonl"))[-1])
        expect(rc == 0 and nj["table"][0]["unjudged"] == 1, "--no-judge marks runs unjudged")
        expect(bool(nj_rows) and sorted(nj_rows[0]["result"]["unscored"])
               == ["alice-rota", "carol-quarantine", "open-dave", "open-rate-limits"],
               "facts without patterns stay unscored without a judge")
        expect("unscored" in stderr3, "--no-judge warns loudly")
        expect(rc == 0 and nj["routing"]["summarize"] is None
               and nj["table"][0]["facts"] == "4/8",
               "--no-judge: a summary with unscored facts is not routable")

    httpd.shutdown()
    rc, out = run_units()
    if rc != 0:
        failures.append(f"units exited {rc}:\n{out}")
    if failures:
        for f in failures:
            print(f"FAIL {f}")
        return 1
    print("ok bench scores, routes and reports against the fake server")
    return 0


if __name__ == "__main__":
    sys.exit(units_main() if "--units" in sys.argv[1:] else main())
