#!/usr/bin/env python3
"""bin/bench scores and routes correctly, against a fake OpenAI-compatible server.

Runs the fictional acme cases (examples/acme/config/bench/cases) with three fake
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
    loader.exec_module(module)
    return module


def row(task: str, cand: str, latency_ms: int, result: dict, case: str = "c", **extra) -> dict:
    return {"case": case, "task": task, "candidate": cand, "ok": True, "latency_ms": latency_ms,
            "completion_tokens": 10, "cached": False, "model_resolved": cand, "result": result,
            **extra}


def units(expect: Callable[[bool, str], None]) -> None:
    b = load_bench()
    cases = {c["id"]: c for c in b.load_cases(CASES)}
    flake = cases["triage-checkout-flake"]

    # Finding 6: format_ok means a JSON consumer would accept the whole answer.
    r = b.score(flake, 'Sure! {"type":"bug","priority":"p2","team":"web"} Hope that helps.',
                None, None, 1)
    expect(not r["format_ok"] and r["score"] == 1.0,
           "classify: prose around the object fails format, labels still scored")
    r = b.score(flake, '{"type":"bug","priority":"p2","team":"web","confidence":"high"}',
                None, None, 1)
    expect(not r["format_ok"], "classify: an extra unrequested key fails format")
    r = b.score(flake, '{"type":"bug","priority":"p2"}', None, None, 1)
    expect(not r["format_ok"], "classify: a missing field fails format")
    r = b.score(flake, '```json\n{"type":"bug","priority":"p2","team":"web"}\n```', None, None, 1)
    expect(r["format_ok"] and r["score"] == 1.0, "classify: one fence around the whole answer is fine")
    r = b.score(cases["planning-sync-actions"], 'Here you go: [] done', None, None, 1)
    expect(not r["format_ok"], "extract: prose around the array fails format")

    # Finding 1: extract gives no credit for the wrong person, action or date.
    actions = cases["planning-sync-actions"]
    wrong = [
        {"owner": "Bobette", "task": "Merge the export API", "due": "2027-01-15"},
        {"owner": "Carolina", "task": "Quarantine the checkout test", "due": None},
        {"owner": "carol", "task": "Find the checkout root cause", "due": "2027-01-09"},
        {"owner": "Alice", "task": "Send the rota draft"},
    ]
    r = b.score(actions, json.dumps(wrong), None, None, 1)
    expect(r["recall"] == 0.25 and r["invented_n"] == 3,
           f"extract: owner is equality, not substring (recall {r['recall']})")
    expect(not r["format_ok"], "extract: a missing due key fails format")
    r = b.score(actions, json.dumps([{"owner": "bob", "task": "Cancel export API",
                                      "due": "2027-01-15"}]), None, None, 1)
    expect(r["recall"] == 0.0, "extract: every match pattern must hit the task")
    r = b.score(actions, json.dumps([{"owner": "alice", "task": "Send the rota draft"}]),
                None, None, 1)
    expect(r["recall"] == 0.0, "extract: a missing due key never equals due: null")
    r = b.score(actions, json.dumps([{"owner": "alice", "task": "Send the rota draft",
                                      "due": None, "priority": "high"}]), None, None, 1)
    expect(not r["format_ok"], "extract: an extra key on an item fails format")
    aliased = {**actions, "expected": [{"owner": "bob", "aliases": ["Bob B."], "due": None,
                                        "match": ["merge", ["api", "endpoint"]]}]}
    r = b.score(aliased, json.dumps([{"owner": "Bob B.", "task": "Merge the endpoint",
                                      "due": None}]), None, None, 1)
    expect(r["score"] == 1.0 and r["format_ok"], "extract: aliases and any-of entries match")

    # Finding 2: a run that was not fully graded cannot win routing.
    summary_case = cases["planning-sync-summary"]
    thin = "CSV only. 2027-01-15. 2027-01-09. TimeoutError: waiting for selector #pay-button exceeded 30000ms"
    r = b.score(summary_case, thin, None, None, 1)
    expect(not r["complete"] and (r["facts_scored"], r["facts_total"]) == (4, 8),
           "summarize: no judge leaves 4 of 8 facts unscored, run incomplete")
    s = b.summarize_rows([row("summarize", "thin", 100, r)], {}, 0.8)
    expect(s["routing"]["summarize"] is None and s["table"][0]["facts"] == "4/8",
           f"summarize: incomplete run is not routable ({s['routing']})")

    judge = b.Endpoint(name="judge", kind="openai", base_url="http://127.0.0.1:9", model="judge")
    real_call = b.call

    def judge_says(fn: Callable[[list[str]], object]) -> dict:
        def fake(_ep, _system, prompt, *_a):  # noqa: ANN001, ANN002
            ids = [ln.split(":", 1)[0][2:] for ln in prompt.split("must keep:\n", 1)[1]
                   .split("\n\nReturn", 1)[0].splitlines() if ln.startswith("- ")]
            return b.Reply(text=json.dumps(fn(ids)), ok=True)
        b.call = fake
        try:
            return b.score(summary_case, thin, judge, None, 1)
        finally:
            b.call = real_call

    r = judge_says(lambda ids: {"facts": {i: True for i in ids}, "unsupported": []})
    expect(r["complete"] and r["score"] == 1.0, "summarize: a valid verdict completes the run")
    r = judge_says(lambda ids: {"facts": {i: "false" for i in ids}, "unsupported": []})
    expect(not r["complete"] and "true/false" in r["incomplete_why"],
           "summarize: judge string 'false' is refused, not counted as kept")
    r = judge_says(lambda ids: {"facts": {i: True for i in ids[1:]}, "unsupported": []})
    expect(not r["complete"] and "missing" in r["incomplete_why"],
           "summarize: judge verdict missing a fact id is refused")
    r = judge_says(lambda ids: {"facts": {i: True for i in ids}, "unsupported": "none"})
    expect(not r["complete"], "summarize: judge unsupported must be a list of strings")
    r = judge_says(lambda ids: ["not", "an", "object"])
    expect(not r["complete"], "summarize: a non-object judge reply leaves the run incomplete")

    # Finding 5: never judge a cut source; say when a case is not the production path.
    tail = "\nalice: Correction -- bob's API merge moves to 2027-01-29."
    long_case = {**summary_case, "input": "x" * b.JUDGE_SOURCE_LIMIT + tail}
    asked: list[int] = []
    b.call = lambda *_a: asked.append(1) or b.Reply(text="{}", ok=True)  # noqa: E731
    try:
        r = b.score(long_case, thin, judge, None, 1)
    finally:
        b.call = real_call
    expect(not asked and not r["complete"] and "judge limit" in r["incomplete_why"],
           "summarize: a source over the judge limit is not sent cut; run incomplete")
    expect(r["prod_chunks"] > 1 and r["context"].startswith("raw single call"),
           "summarize: input over the production chunk size is labeled raw single call")
    s = b.summarize_rows([row("summarize", "long", 100, r)], {}, 0.8)
    expect(s["table"][0]["raw_context"] == 1 and s["routing"]["summarize"] is None,
           "summarize: report counts raw-context runs; ungradable case not routable")
    r = b.score(summary_case, thin, None, None, 1)
    expect(r["prod_chunks"] == 1 and r["context"] == "single call",
           "summarize: a short case is labeled single call")

    # Finding 3: a cache replay or a fallback rung never wins under the alias's name.
    full = {"score": 1.0, "format_ok": True, "invented_n": 0, "complete": True}
    half = {**full, "score": 0.5}
    direct = row("classify", "direct", 300, full, kind="openai", requested="tag:1")

    s = b.summarize_rows([row("classify", "local-big", 1, full, cached=True), direct], {}, 0.8)
    t = {x["candidate"]: x for x in s["table"]}
    expect(s["routing"]["classify"] == "direct" and "cache" in t["local-big"]["why"],
           f"cache only: replayed answers do not win ({s['routing']})")

    for served in ("ollama/small:7b", "local-big-degraded", "local-big-remote"):
        s = b.summarize_rows([row("classify", "local-big", 1, full, model_resolved=served,
                                  kind="alias"), direct], {}, 0.8)
        t = {x["candidate"]: x for x in s["table"]}
        expect(s["routing"]["classify"] == "direct" and "fallback" in t["local-big"]["why"]
               and served in t["local-big"]["served"],
               f"fallback only: local-big served by {served} does not win")
    s = b.summarize_rows([row("classify", "local-big", 1, full, kind="alias"), direct], {}, 0.8)
    expect(s["routing"]["classify"] == "local-big", "an alias served under its own name still wins")
    s = b.summarize_rows([row("classify", "direct", 1, full, kind="openai", requested="tag:1",
                              model_resolved="tag:1-q4")], {}, 0.8)
    expect(s["routing"]["classify"] == "direct", "a direct candidate has no fallback rule")

    mixed = [row("classify", "local-big", 300, full, case="c1", kind="alias"),
             row("classify", "local-big", 1, full, case="c1", kind="alias", cached=True),
             row("classify", "fast", 200, full, case="c1")]
    s = b.summarize_rows(mixed, {}, 0.8)
    t = {x["candidate"]: x for x in s["table"]}
    expect(t["local-big"]["p50_ms"] == 300 and t["local-big"]["cached"] == 1
           and s["routing"]["classify"] == "fast",
           "mixed: a cached row is left out of latency")
    mixed = [row("classify", "local-big", 1, full, case="c1", kind="alias",
                 model_resolved="ollama/small:7b"),
             row("classify", "local-big", 500, half, case="c1", kind="alias")]
    s = b.summarize_rows(mixed, {}, 0.8)
    t = s["table"][0]
    expect(t["score"] == 0.5 and t["fallback"] == 1 and t["p50_ms"] == 500
           and s["routing"]["classify"] is None,
           "mixed: a fallback row is left out of score and latency")
    mixed = [row("classify", "local-big", 100, full, case="c1", kind="alias"),
             row("classify", "local-big", 1, full, case="c2", kind="alias",
                 model_resolved="ollama/small:7b")]
    s = b.summarize_rows(mixed, {}, 0.8)
    expect(s["routing"]["classify"] is None and "only by a fallback" in s["table"][0]["why"],
           "mixed: a case measured only through a fallback blocks routing")

    # Finding 4: --list says where case text goes, for every candidate and the judge.
    cfg = b.h.Config()
    dest = {name: b.destination(b.Endpoint.parse(raw, "t"), cfg) for name, raw in {
        "loop": {"name": "loop", "base_url": "http://127.0.0.1:11434/v1", "model": "m"},
        "tailnet": {"name": "tailnet", "base_url": "http://100.101.102.103:11434/v1", "model": "m"},
        "lan": {"name": "lan", "base_url": "http://192.168.1.20:11434/v1", "model": "m"},
        "vendor": {"name": "vendor", "base_url": "https://api.example.com/v1", "model": "m"},
        "frontier": {"name": "frontier", "kind": "anthropic", "model": "m"},
    }.items()}
    expect(dest["loop"].startswith("local ") and dest["tailnet"].startswith("other machine")
           and dest["lan"].startswith("other machine") and dest["vendor"].startswith("hosted")
           and dest["frontier"].startswith("hosted") and "api.anthropic.com" in dest["frontier"],
           f"destination labels: {dest}")
    acme = b.h.load_yaml(TARGET / "examples/acme/config/bench.yaml")
    eps = [b.Endpoint.parse(c, "candidates") for c in acme["candidates"]]
    expect(not acme.get("judge") and all(e.kind == "alias" for e in eps),
           "the acme starter config is local only: no judge, no direct or hosted candidate")


def units_main() -> int:
    failures: list[str] = []
    units(lambda cond, what: None if cond else failures.append(what))
    for f in failures:
        print(f"FAIL {f}")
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

        all_rows = [json.loads(ln) for ln in results[0].read_text().splitlines()]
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

        rc, listed, _ = run(["--list"], config, out)
        expect(rc == 0 and "case text goes to:" in listed and "judge: judge" in listed
               and f"local         {base}" in listed,
               "--list prints each candidate's and the judge's destination")

        rc, stdout2, _ = run(["--json", "--report", str(results[0])], config, out)
        expect(rc == 0 and json.loads(stdout2) == summary, "--report reprints the same summary")

        rc, stdout3, stderr3 = run(["--json", "--no-judge", "--task", "summarize",
                                    "--candidate", "good"], config, out)
        nj = json.loads(stdout3) if rc == 0 else {}
        nj_rows = [json.loads(ln) for ln in sorted(out.glob("*.jsonl"))[-1].read_text().splitlines()]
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
