#!/usr/bin/env python3
"""bin/dashboard: the numbers, the states and the locks on the door.

A temporary harness root with the fixture journal, a fake session collector (no `ps`)
and the real HTTP server on a free loopback port.
"""
from __future__ import annotations

import http.client
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or Path(__file__).resolve().parents[2]).resolve()
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dashboard"
NOW = datetime(2031, 1, 15, 19, 2, 31, tzinfo=timezone.utc)
FAILS: list[str] = []


def expect(ok: object, what: str, seen: object = "") -> None:
    print(("ok   " if ok else "FAIL ") + what + ("" if ok else f": {str(seen)[:500]}"))
    if not ok:
        FAILS.append(what)


def load(path: Path):
    sys.path.insert(0, str(TARGET / "lib"))
    loader = importlib.machinery.SourceFileLoader("dashboard_cli", str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("dashboard_cli", loader))
    sys.modules["dashboard_cli"] = mod
    loader.exec_module(mod)
    return mod


CONFIG = """team: acme
workspace_root: {ws}
org_watch:
  enabled: true
  owners: [example]
  approvers: [someone]
  worker: {{interval: 300, timeout: 3600}}
  limits: {{max_concurrent_ticks: 5, max_concurrent_gates: 2, max_parallel_workers_per_repo: 2, daily_budget: {budget}}}
"""


def make_root(tmp: Path) -> Path:
    root = tmp / "harness"
    org = root / "var" / "org-watch"
    org.mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "harness.yaml").write_text(CONFIG.format(ws=tmp, budget="false"))
    shutil.copy(FIXTURES / "runs.jsonl", org / "runs.jsonl")
    repos = {}
    for n, name in enumerate(("orders-api", "web-store", "docs-site")):
        git = tmp / name / ".git"
        git.mkdir(parents=True)
        worker = {"kind": "standard", "base_branch": "main", "gate": "gate.sh"}
        if name == "web-store":
            worker.update(check="check.sh", rounds="required")
        repos[str(n)] = {"name": name, "state": "trusted", "path": str(git.parent),
                         "key1": {"ok": True, "policy": {"worker": worker}}}
    repos["9"] = {"name": "not-approved", "state": "pending-approval", "path": str(tmp)}
    (org / "state.json").write_text(json.dumps({"version": 1, "repos": repos}))
    (tmp / "orders-api/.git/agent-tries.json").write_text(json.dumps(
        {"_parked": ["22", "99"], "_needs_human": [22, "x", True, -1], "22": 3}))
    (tmp / "orders-api/.git/agent-finished.json").write_text(json.dumps({
        "v": 1, "asked": {}, "closed": {"8": "2031-01-14T12:00:00Z", "9": None},
        "merged": {"30": [20, "2031-01-14T15:00:00Z"], "33": [25, "2031-01-15T15:30:00Z"],
                   "0": [1, "2031-01-15T15:30:00Z"], "x": 5, "34": [26, "soon"], "35": [27, "2031-01-15T15:30:00"]}}))
    (tmp / "web-store/.git/agent-tries.json").write_text(json.dumps({"_needs_human": [], "_held": {"north": 77}}))
    return root


class Sessions:
    def __init__(self, agents: list):
        self.agents, self.error = agents, None

    def snapshot(self) -> list:
        if self.error:
            raise self.error
        return self.agents


def sessions(d) -> list:
    at, A = NOW.timestamp(), d.agent_sessions.Agent

    def run(lane, phase, ago, kind="-", repo="orders-api", **kw):
        return A(100 + lane, kind, at - 60, f"watch lane {lane}", True, repo=repo, lane=lane, phase=phase,
                 phase_since=at - ago, run_started=at - 900, run_id="0" * 32, **kw)
    return [
        run(0, "agent", 600, "claude", issue=231, phases={"setup": 20.0},
            task="Fix GitHub issue #231 (Page <b>(two)</b> of the list). Read it with `gh issue view 231`."),
        run(1, "gate", 30, issue=234, phases={"agent": 500.0, "gate": 100.0}),
        run(0, "gate", 40, repo="web-store", issue=87),            # rounds: the check, no gate slot
        run(1, "select", 2, repo="web-store"),                     # only a poll
        A(300, "codex", at - 50, "delegate", True, repo="orders-api"),
        A(301, "claude", at - 50, "manual", False, repo="web-store")]


def tree(root: Path) -> dict:
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(root.rglob("*"))}


def numbers(d, factory, root: Path, tmp: Path) -> None:
    before = tree(tmp)
    snap = factory.build(NOW)
    expect(tree(tmp) == before, "building the data changes no file")
    want = json.loads((FIXTURES / "expected.json").read_text())
    # On top of the journal: PR 33, which a person merged today. PR 30 is in both.
    expect(snap["flow"]["finished_7d"]["person"] == 1 and snap["flow"]["finished_7d"]["closed"] == 1
           and snap["flow"]["finished_7d"]["unknown_repos"] == ["docs-site", "web-store"],
           "a merge by a person counts once, and bad entries do not", snap["flow"]["finished_7d"])
    expect(snap["flow"]["days"][-1]["merged"] == want["flow"]["days"][-1]["merged"] + 1, "and it is in the flow")
    got = {k: factory.journal.history(NOW, factory.zone).get(k) for k in want}
    expect(got == want, "history is the fixture's exact numbers", [k for k in want if got[k] != want[k]])

    now = snap["now"]
    rows = [(a["repo"], a["issue"], a["lane"], a["phase"]) for a in now["agents"]]
    expect(sorted(rows) == [("orders-api", 231, 0, "agent"), ("orders-api", 234, 1, "gate"),
                            ("web-store", 87, 0, "gate")], "runs that work are agents", rows)
    expect(now["polling"] == 1, "a poll is not an agent", now["polling"])
    expect(now["others"] == {"delegated": 1, "interactive": 1, "other": 0}, "other sessions are apart", now["others"])
    expect(now["run_slots"] == {"used": 4, "total": 5}, "run slots", now["run_slots"])
    expect(now["gate_slots"] == {"used": 1, "total": 2}, "a round's check takes no gate slot", now["gate_slots"])
    by = {(a["repo"], a["lane"]): a for a in now["agents"]}
    expect(by["orders-api", 0]["title"] == "Page <b>(two)</b> of the list", "the title comes from the worker's prompt",
           by["orders-api", 0]["title"])
    expect(by["orders-api", 1]["phases"] == {"agent": 500.0, "gate": 130.0}, "a phase that runs again adds up",
           by["orders-api", 1]["phases"])
    expect(by["orders-api", 0]["started"] == "2031-01-15T13:47:31-05:00", "the run's start, not the agent's",
           by["orders-api", 0]["started"])
    states = {x["repo"]: (x["used"], x["total"], x["state"]) for x in now["lanes"]}
    expect(states == {"orders-api": (2, 2, "ok"), "web-store": (2, 2, "ok"), "docs-site": (0, 2, "stale")},
           "lanes of trusted repos only", states)
    expect((now["last_run"] or {}).get("pr") == 40, "the last run", now["last_run"])

    kinds = [a["kind"] for a in snap["attention"]]
    expect(kinds == ["needs_person", "repo_held", "people_unknown", "stale_watch", "unknown_cost", "budget_off"],
           "attention, in order", kinds)
    expect(snap["attention"][1]["state"] == "pending-approval" and snap["attention"][2]["repos"] == ["docs-site"],
           "a repo that waits for approval, and one with no record of who waits", snap["attention"][1:3])
    items = snap["attention"][0]["items"]
    expect(items == [dict(repo="orders-api", issue=22, pr=None, reason="gate_failed"),
                     dict(repo="web-store", issue=None, pr=77, reason="person_must_merge")],
           "what needs a person, with the reason, and no closed issue", items)

    # The page and the server agree on the shape.
    sample = json.loads((FIXTURES / "snapshot.json").read_text())
    expect(set(sample) == set(snap), "the sample has the same keys", set(sample) ^ set(snap))
    expect(set(sample["now"]) == set(now), "the same keys in `now`", set(sample["now"]) ^ set(now))
    expect(set(sample["now"]["agents"][0]) == set(now["agents"][0]), "the same keys in an agent")

    # The title stays while the run lives, also when no agent process shows it.
    factory.sessions.agents[0].task = ""
    expect(factory.build(NOW)["now"]["agents"][0]["title"], "the title stays during the gate")
    factory.sessions.agents = []
    idle = factory.build(NOW)["now"]
    expect(idle["agents"] == [] and not factory.titles, "no agents, and the titles are dropped", idle)

    pause = tmp / "web-store/.git/agent-usage-pause"
    pause.touch()
    os.utime(pause, (NOW.timestamp() - 600,) * 2)
    (root / "var/org-watch/STOP").write_text("test")
    snap = factory.build(NOW)
    expect(snap["attention"][0]["kind"] == "stopped" and {x["state"] for x in snap["now"]["lanes"]} == {"off"},
           "STOP comes first", snap["attention"])
    (root / "var/org-watch/STOP").unlink()
    snap = factory.build(NOW)
    until = [a["until"] for a in snap["attention"] if a["kind"] == "usage_pause"]
    expect(until == ["2031-01-15T14:22:31-05:00"], "the usage pause and its end", snap["attention"])
    os.utime(pause, (NOW.timestamp() - 3600,) * 2)
    expect("usage_pause" not in [a["kind"] for a in factory.build(NOW)["attention"]], "an old pause is over")

    config = root / "config/harness.yaml"
    config.write_text(CONFIG.format(ws=tmp, budget="true"))
    expect("budget_off" not in [a["kind"] for a in factory.build(NOW)["attention"]], "a budget that is on")
    for bad in ("org_watch: [", "org_watch: {enabled: 7}\n"):
        config.write_text(bad)
        snap = factory.build(NOW)
        expect(snap["now"]["run_slots"]["total"] is None and snap["now"]["run_limit_s"] is None,
               "default limits are not shown as this machine's")
        expect(snap["attention"][0]["kind"] == "config_error" and snap["spend"]["total_usd_7d"] == 12.0,
               f"a broken config is loud, and the history stays ({bad.strip()})", snap["attention"][:1])
    config.write_text(CONFIG.format(ws=tmp, budget="false"))
    broken_state(d, factory, root, tmp)

    empty = tmp / "empty"
    empty.mkdir()
    fresh = d.Factory(empty)
    fresh.sessions, os.environ["HARNESS_ROOT"] = Sessions([]), str(empty)
    snap = fresh.build(NOW)
    expect(snap["now"]["agents"] == [] and snap["last_row_at"] is None and not any(empty.iterdir()),
           "a new clone with no config works, and nothing is created")
    os.environ["HARNESS_ROOT"] = str(root)


def broken_state(d, factory, root: Path, tmp: Path) -> None:
    """Local files that an unattended agent can also write."""
    path = root / "var/org-watch/state.json"
    good = path.read_text()

    def kinds() -> list:
        return [a["kind"] for a in factory.build(NOW)["attention"]]
    for text in ("[", "[]", '{"repos": [1]}', '{"repos": {"0": 7}}', '{"repos": {"0": {"name": [], "state": "trusted"}}}'):
        path.write_text(text)
        expect("state_error" in kinds(), f"a broken state.json is loud ({text})", kinds())
    path.unlink()
    expect("state_error" not in kinds(), "no state.json yet is no error", kinds())
    for change, want in (({"suspended": {"why": "x"}}, "suspended"),
                         ({"state": "pending-approval", "revoked": {"why": "x"}}, "revoked"),
                         ({"state": "blocked"}, "blocked")):
        state = json.loads(good)
        state["repos"]["0"].update(change)
        path.write_text(json.dumps(state))
        snap = factory.build(NOW)
        held = [a["state"] for a in snap["attention"] if a["kind"] == "repo_held" and a["repo"] == "orders-api"]
        lane = [x["state"] for x in snap["now"]["lanes"] if x["repo"] == "orders-api"]
        expect(held == [want] and lane in ([], ["held"]), f"a {want} repo does not look fine", (held, lane))
    path.write_text(good)

    done = tmp / "orders-api/.git/agent-finished.json"
    keep = done.read_text()
    for text in ("[", "{}", '{"merged": [], "closed": {}}', '{"merged": {}, "closed": 5}'):
        done.write_text(text)
        expect("orders-api" in factory.build(NOW)["flow"]["finished_7d"]["unknown_repos"],
               f"a bad finished list is not known, not 0 ({text})")
    done.write_text(keep)
    tries = tmp / "orders-api/.git/agent-tries.json"
    keep = tries.read_text()
    for text in ("[", '{"_needs_human": 7}', '{"_needs_human": {"a": 1}}', "[" * 100000):
        tries.write_text(text)
        expect("people_unknown" in kinds(), f"bad tries are not known, not empty ({text[:24]})")
    tries.write_text('{"_needs_human": [], "_blocked": {"north": [5, 6], "south": 7}}')
    expect([i["pr"] for a in factory.build(NOW)["attention"] if a["kind"] == "needs_person" for i in a["items"]
            if i["repo"] == "orders-api"] == [5, 6], "each protected pull request into a round is shown")
    tries.write_text('{"_needs_human": [], "_held": [5]}')
    expect(kinds().count("needs_person") == 1, "an odd _held breaks nothing", kinds())
    tries.unlink()
    os.mkfifo(tries)
    done = threading.Thread(target=kinds, daemon=True)
    done.start()
    done.join(10)
    expect(not done.is_alive(), "a pipe in place of a file blocks nothing")
    tries.unlink()
    tries.write_text(keep)

    # A tick limit of three intervals, and a row from a wrong clock.
    runs = root / "var/org-watch/runs.jsonl"
    rows = runs.read_bytes()

    def lane(ago: float, future: bool = False) -> tuple:
        out = [json.dumps({"repo": r, "outcome": "ran", "exit": 0, "cost_usd": 0,
                           "ts": datetime.fromtimestamp(NOW.timestamp() - a, timezone.utc).isoformat()})
               for r, a in ([("docs-site", -40 * 86400)] if future else []) + [("docs-site", ago), ("web-store", 100)]]
        new = runs.with_suffix(".new")
        new.write_text("\n".join(out) + "\n")
        new.replace(runs)
        snap = factory.build(NOW)
        return next(x["state"] for x in snap["now"]["lanes"] if x["repo"] == "docs-site"), snap["now"]["next_tick_at"]
    expect(lane(890)[0] == "ok" and lane(910)[0] == "stale", "stale after three intervals")
    expect(lane(200)[1] == "2031-01-15T14:04:11-05:00", "the next tick is the first of all repos", lane(200))
    expect(lane(910, future=True)[0] == "stale", "a row from a wrong clock does not hide a dead watch")
    expect(lane(-86400)[0] == "stale", "a last row in the future proves nothing")
    new = runs.with_suffix(".new")
    new.write_bytes(rows)
    new.replace(runs)


def staleness(d, root: Path) -> None:
    f = d.Factory(root)
    f.sessions = Sessions([])
    f.sessions.error = RuntimeError("ps returned no processes")
    expect(f.snapshot() is None, "no data at all is None, not an empty page")
    f.sessions.error, f.built = None, float("-inf")
    good = f.snapshot()
    expect(good and good["stale"] is False, "then good data")
    f.sessions.error, f.built = RuntimeError("again"), float("-inf")
    late = f.snapshot()
    expect(late["stale"] is True and late["generated_at"] == good["generated_at"], "stale data keeps its own time")
    calls = []
    f.sessions.snapshot = lambda: calls.append(1) or []
    f.built = float("-inf")
    threads = [threading.Thread(target=f.snapshot) for _ in range(20)]
    [t.start() for t in threads], [t.join() for t in threads]
    expect(len(calls) == 1, "20 open pages cause one read", len(calls))


def door(d, factory) -> None:
    server = d.make_server(factory, 0)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def ask(method="GET", path="/", host=f"127.0.0.1:{port}", body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        for one in ([host] if isinstance(host, str) else host):
            c.putheader("Host", one)
        for k, v in headers.items():
            c.putheader(k.replace("_", "-"), v)
        if body:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        out = r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        c.close()
        return out

    try:
        expect(server.server_address[0] == "127.0.0.1", "listens on loopback only", server.server_address)
        other = next((i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                      if not i[4][0].startswith("127.")), None) if socket.gethostname() else None
        if other:
            with socket.socket() as s:
                s.settimeout(2)
                expect(s.connect_ex((other, port)) != 0, "closed on the network address")
        for path, kind in (("/", "text/html"), ("/setup", "text/html"), ("/app.js", "text/javascript"),
                           ("/app.css", "text/css"), ("/api/snapshot", "application/json"), ("/metrics", "text/plain")):
            code, head, body = ask(path=path)
            expect(code == 200 and head["content-type"].startswith(kind) and body, f"GET {path}", (code, head))
            expect("default-src 'none'" in head["content-security-policy"] and "unsafe" not in head["content-security-policy"]
                   and head["x-content-type-options"] == "nosniff" and head["cache-control"] == "no-store"
                   and not [k for k in head if k.startswith("access-control")], f"headers of {path}", head)
        expect(ask(host=f"localhost:{port}")[0] == 200, "localhost is fine")
        for host in ("evil.example", f"evil.example:{port}", "127.0.0.1", f"127.0.0.1:{port + 1}", "", [],
                     [f"127.0.0.1:{port}", "evil.example"], f"127.0.0.1:{port}.evil.example"):
            for path in ("/api/snapshot", "/metrics", "/"):
                code, _, body = ask(path=path, host=host)
                expect(code == 403 and b"orders" not in body, f"Host {host!r} is refused on {path}", code)
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            expect(ask(method, "/api/snapshot", body=b"{}")[0] == 405, f"{method} is refused")
        expect(ask("BREW")[0] == 501, "an unknown method is refused")
        code, head, body = ask("HEAD", "/api/snapshot")
        expect(code == 200 and not body and int(head["content-length"]) > 100, "HEAD has no body")
        for path in ("/../config/harness.yaml", "/%2e%2e/config/harness.yaml", "/dashboard/app.js", "/.envrc",
                     "//etc/passwd", "/app.js/", "/api/snapshot/x"):
            expect(ask(path=path)[0] == 404, f"{path} is not served")
        data = json.loads(ask(path="/api/snapshot?x=1")[2])
        expect(data["v"] == 1 and data["quality"]["attempts"] is not None, "the page gets JSON")
        metrics = ask(path="/metrics")[2].decode()
        expect("agent_factory_" in metrics and "acme" not in metrics and "two" not in metrics,
               "metrics have no team and no title")
        with socket.create_connection(("127.0.0.1", port)) as s:  # a client that says nothing
            s.sendall(b"GET / HT")
            start = time.monotonic()
            expect(ask()[0] == 200 and time.monotonic() - start < 5, "a silent client blocks nobody")
        expect(0 < d.Handler.timeout <= 60, "a silent client is dropped in the end")
        factory.last, factory.built = None, time.monotonic() + 1e6
        expect(ask(path="/api/snapshot")[0] == 503, "no data is a 503, so the page shows it")
    finally:
        server.shutdown()
        server.server_close()


def page() -> None:
    html, js, css = ((TARGET / "dashboard" / n).read_text() for n in ("index.html", "app.js", "app.css"))
    import run_record  # the library path is set in load()
    words = {w for result, reasons in run_record.RESULTS.items() for w in (result, *reasons)} | set(run_record.PHASES)
    missing = sorted(w for w in words if not re.search(rf"\b{w}: [\[\"]", js))
    expect(not missing, "the page has words for each result, reason and phase", missing)
    bad = re.findall(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function", js)
    expect(not bad, "the page never makes HTML from text", bad)
    expect(not re.findall(r"<style|\sstyle=|\son\w+=|<script(?![^>]*\ssrc=)", html), "no inline code: the policy blocks it")
    urls = [u for u in re.findall(r"(?:https?:)?//[\w.-]+\.\w+[^\s\"')]*", html + js + css) if "www.w3.org/2000/svg" not in u]
    expect(not urls and "@import" not in css, "nothing is loaded from another host", urls)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="dashboard-check-")).resolve()
    try:
        root = make_root(tmp)
        os.environ["HARNESS_ROOT"] = str(root)
        os.environ["HARNESS_NO_USAGE_LOG"] = "1"
        d = load(TARGET / "bin" / "dashboard")
        d.local_zone = lambda: ("America/New_York", ZoneInfo("America/New_York"))
        factory = d.Factory(root)
        factory.sessions = Sessions(sessions(d))
        door_state = (root / "var/org-watch/state.json").read_text()
        numbers(d, factory, root, tmp)
        (root / "var/org-watch/state.json").write_text(door_state)
        staleness(d, root)
        factory.sessions = Sessions(sessions(d))
        factory.built = float("-inf")
        door(d, factory)
        page()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("dashboard: " + ("all checks held" if not FAILS else f"FAIL ({len(FAILS)})"))
    return bool(FAILS)


if __name__ == "__main__":
    sys.exit(main())
