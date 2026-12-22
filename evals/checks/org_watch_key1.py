#!/usr/bin/env python3
"""Key 1: an approver's signed commit of the enablement file, against a fake gh.

1. pass      verified commit by an approver (any case), committed by them or by
             GitHub's web UI; the file is a valid policy.
2. refuse    unsigned; a non-approver; an approver's name on someone else's
             signed commit (GitHub verifies the committer, not the author); an
             author with no GitHub account; no file; the newest commit deleted
             it; `enabled` not true; a limit above the harness cap; a key the
             repo may not set (approvers); YAML that does not parse.
3. closed    a GitHub API error is "could not check", never enabled, and it
             replaces an earlier ok.
4. record    the result lives in state.json and is journaled only when it
             changes; tick checks pending repos only; --dry-run writes nothing.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv is unavailable.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if shutil.which("uv") is None:
    print("org-watch-key1: uv not on PATH")
    sys.exit(77)

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp()).resolve()
# Never the real ~/Library/LaunchAgents or launchctl: a tick reconciles managed
# watches, and on a machine with a live one it would try to remove it.
(TMP / "agents").mkdir()
(TMP / "launchctl").write_text("#!/bin/sh\nexit 0\n")
(TMP / "launchctl").chmod(0o755)
os.environ["HARNESS_LAUNCH_AGENTS_DIR"] = str(TMP / "agents")
os.environ["HARNESS_LAUNCHCTL"] = str(TMP / "launchctl")
ROOT, FAKEBIN, FIXTURE = TMP / "root", TMP / "fakebin", TMP / "gh.json"
STATE = ROOT / "var" / "org-watch" / "state.json"
FILE = ".agent/autonomy.yaml"
GOOD = "version: 1\nenabled: true\nissue_authors: [alice]\nlabel: agent-ready\nlimits:\n  daily_usd: 2\n"

# A fake gh: `repo list` from FIXTURE["list"], `api PATH` from FIXTURE["api"][PATH].
# {"__status": N} answers like gh does for an HTTP error.
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
data = json.load(open(os.environ["FAKE_GH_FIXTURE"]))
a = sys.argv[1:]
if a[:2] == ["repo", "list"]:
    print(json.dumps(data["list"].get(a[2], []))); sys.exit(0)
if a[0] == "api":
    r = data["api"].get(a[1], {"__status": 404})
    if isinstance(r, dict) and "__status" in r:
        msg = "Not Found" if r["__status"] == 404 else "Server Error"
        print(f"gh: {msg} (HTTP {r['__status']})", file=sys.stderr); sys.exit(1)
    print(json.dumps(r)); sys.exit(0)
sys.exit(2)
'''


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def commit(sha: str, author: str | None, committer: str | None, verified: bool = True,
           reason: str = "valid") -> list:
    return [{"sha": sha,
             "author": {"login": author} if author else None,
             "committer": {"login": committer} if committer else None,
             "commit": {"verification": {"verified": verified,
                                         "reason": reason if verified else "unsigned"}}}]


def content(text: str) -> dict:
    return {"type": "file", "content": base64.b64encode(text.encode()).decode()}


API: dict = {}


def scenario(name: str, commits: object, text: object = None, sha: str | None = None) -> None:
    """Register the API answers for repo acme/<name>."""
    API[f"repos/acme/{name}/commits?path={FILE}&per_page=1&sha=main"] = commits
    sha = sha or (commits[0]["sha"] if isinstance(commits, list) and commits else "")
    if sha:
        API[f"repos/acme/{name}/contents/{FILE}?ref={sha}"] = (
            content(text) if isinstance(text, str) else (text or {"__status": 404}))


def serve() -> None:
    names = sorted({k.split("/")[2] for k in API})
    rows = [{"id": f"ID-{n}", "name": n, "nameWithOwner": f"acme/{n}",
             "createdAt": "2026-02-01T00:00:00Z", "isArchived": False, "isFork": False,
             "isMirror": False, "isEmpty": False, "defaultBranchRef": {"name": "main"}}
            for n in names]
    FIXTURE.write_text(json.dumps({"list": {"acme": rows}, "api": API}))


def run(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1",
           "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(FIXTURE)}
    env.pop("HARNESS_NO_USAGE_LOG", None)
    return subprocess.run([str(ROOT / "bin" / "org-watch"), *args], env=env,
                          capture_output=True, text=True, timeout=120)


def verify(name: str) -> tuple[int, dict, str]:
    p = run("verify", "--repo", name, "--json")
    try:
        return p.returncode, json.loads(p.stdout or "{}"), p.stderr
    except ValueError:
        return p.returncode, {}, p.stderr


def key1_rows(repo: str) -> list[dict]:
    path = ROOT / "var" / "usage.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    return [r for r in rows if r.get("event") == "key1" and r.get("repo") == repo]


try:
    (ROOT / "config").mkdir(parents=True)
    (ROOT / "bin").mkdir()
    FAKEBIN.mkdir()
    (ROOT / "lib").symlink_to(TARGET / "lib")
    (ROOT / "bin" / "org-watch").symlink_to(TARGET / "bin" / "org-watch")
    (FAKEBIN / "gh").write_text(FAKE_GH)
    (FAKEBIN / "gh").chmod(0o755)
    (ROOT / "config" / "harness.yaml").write_text(
        f"version: 1\ntier: 32gb\nworkspace_root: {TMP / 'ws'}\norg_watch:\n  enabled: true\n"
        f"  owners: [acme]\n  approvers: [alice, bob]\n  quarantine_dir: '{TMP / 'q'}'\n"
        "  limits:\n    daily_usd_per_repo: 5\n")

    scenario("signed", commit("a1", "alice", "alice"), GOOD)
    rounds = "worker: {kind: standard, check: scripts/check, gate: scripts/gate, rounds: required}\n"
    scenario("upper", commit("a2", "Alice", "Alice"), GOOD + rounds)
    scenario("webui", commit("a3", "bob", "web-flow"), GOOD)
    scenario("unsigned", commit("b1", "alice", "alice", verified=False), GOOD)
    scenario("outsider", commit("b2", "mallory", "mallory"), GOOD)
    scenario("spoofed", commit("b3", "alice", "mallory"), GOOD)
    scenario("noaccount", commit("b4", None, None), GOOD)
    scenario("nofile", [])
    scenario("deleted", commit("b5", "alice", "alice"), {"__status": 404})
    scenario("disabled", commit("b6", "alice", "alice"), GOOD.replace("enabled: true", "enabled: false"))
    scenario("greedy", commit("b7", "alice", "alice"), GOOD.replace("daily_usd: 2", "daily_usd: 99"))
    scenario("selfapprove", commit("b8", "alice", "alice"), GOOD + "approvers: [mallory]\n")
    scenario("garbled", commit("b9", "alice", "alice"), "enabled: [unclosed\n")
    scenario("apidown", {"__status": 500})
    serve()

    # Pending records, as step 3 leaves them; plus one held repo tick must skip.
    names = sorted({k.split("/")[2] for k in API})
    repos = {f"ID-{n}": {"name": n, "owner": "acme", "full_name": f"acme/{n}", "branch": "main",
                         "state": "pending-approval", "path": str(TMP / "q" / n)} for n in names}
    repos["ID-held"] = {"name": "held", "owner": "acme", "full_name": "acme/held",
                        "branch": "main", "state": "conflict"}
    STATE.parent.mkdir(parents=True)
    STATE.write_text(json.dumps({"version": 1, "repos": repos}))
    (STATE.parent / "baseline.json").write_text(json.dumps({"version": 1, "owners": {"acme": {"ids": []}}}))

    # ------------------------------------------------------------ 1. pass
    code, k, err = verify("signed")
    check("approver-signed-passes", code == 0 and k.get("ok") is True
          and k.get("policy", {}).get("label") == "agent-ready"
          and k.get("policy", {}).get("daily_usd") == 2.0, f"{k} {err[-200:]}")
    check("policy-defaults-to-cap", k.get("policy", {}).get("max_tries_per_issue") == 3, str(k))
    code, k, _ = verify("upper")
    check("approver-any-case", code == 0 and k.get("ok") is True, str(k))
    check("round-policy", k.get("policy", {}).get("worker") == {
        "kind": "standard", "base_branch": "", "check": "scripts/check",
        "gate": "scripts/gate", "rounds": "required"}, str(k))
    code, k, _ = verify("webui")
    check("web-ui-commit-passes", code == 0 and k.get("ok") is True, str(k))

    # ------------------------------------------------------------ 2. refuse
    for repo, needle in [("unsigned", "signature not verified"),
                         ("outsider", "mallory is not an approver"),
                         ("spoofed", "committed by mallory, not by its author alice"),
                         ("noaccount", "author is not a GitHub account"),
                         ("nofile", f"no {FILE} on main"),
                         ("deleted", f"removed {FILE}"),
                         ("disabled", "`enabled: true` is required"),
                         ("greedy", "above the harness cap of 5"),
                         ("selfapprove", "unknown key(s): approvers"),
                         ("garbled", "is not valid YAML")]:
        code, k, err = verify(repo)
        check(f"refuse-{repo}", code == 1 and k.get("ok") is False and needle in k.get("reason", ""),
              f"{k.get('reason')!r} {err[-200:]}")

    # ------------------------------------------------------------ 3. closed
    code, k, _ = verify("apidown")
    check("api-error-not-enabled", code == 1 and k.get("ok") is False
          and "could not check" in k.get("reason", ""), str(k))
    API[f"repos/acme/signed/commits?path={FILE}&per_page=1&sha=main"] = {"__status": 500}
    serve()
    code, k, _ = verify("signed")
    st = json.loads(STATE.read_text())["repos"]["ID-signed"]["key1"]
    check("api-error-replaces-ok", code == 1 and st["ok"] is False, str(st))

    # ------------------------------------------------------------ 4. record
    n = len(key1_rows("signed"))
    verify("signed")
    check("unchanged-not-journaled", len(key1_rows("signed")) == n, str(key1_rows("signed")))
    scenario("signed", commit("a1", "alice", "alice"), GOOD)
    serve()
    verify("signed")
    rows = key1_rows("signed")
    check("change-journaled", len(rows) == n + 1 and rows[-1]["ok"] is True, str(rows[-1:]))

    before = STATE.read_bytes()
    p = run("tick", "--json")
    data = json.loads(p.stdout or "{}")
    checked = set(data.get("key1", {}))
    check("tick-checks-pending-only", "signed" in checked and "held" not in checked
          and len(checked) == len(names), f"{sorted(checked)} {p.stderr[-300:]}")
    check("quiet-tick-writes-nothing", STATE.read_bytes() == before)

    scenario("webui", commit("a4", "mallory", "mallory"), GOOD)  # a later change by an outsider
    serve()
    before = STATE.read_bytes()
    p = run("tick", "--dry-run", "--json")
    data = json.loads(p.stdout or "{}")
    check("dry-run-reports", data.get("key1", {}).get("webui", {}).get("ok") is False, str(data)[:300])
    check("dry-run-writes-nothing", STATE.read_bytes() == before)
    run("tick")
    st = json.loads(STATE.read_text())["repos"]["ID-webui"]["key1"]
    check("later-outsider-change-revokes", st["ok"] is False and "mallory" in st["reason"], str(st))
    code, _, _ = verify("nosuch")
    check("verify-unknown-refused", code != 0)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-key1: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
