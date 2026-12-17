#!/usr/bin/env python3
"""`bin/org-watch tick`: clone candidates into quarantine, against local bare repos.

1. first     the first tick only records the baseline: nothing is cloned.
2. onboard   a new repo is cloned into the quarantine, OUTSIDE the workspace,
             and set to pending-approval and journaled. It is not in the repos
             list (so sync, index and delegate never see it) and not indexed.
             No hook runs during the clone, a global one included.
3. idempotent a second tick changes nothing.
4. untouched a folder holding something else is a conflict: left byte-for-byte,
             held, not retried; `unblock` clears it. A checkout of the same repo,
             in the workspace or left in quarantine, is adopted, not re-cloned.
5. failure   a clone that fails leaves no folder; three failures block the repo.
6. guards    tick while off is refused; --dry-run writes nothing; the
             hand-written config/repos.yaml is never rewritten; a quarantine
             inside the workspace is refused.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv or git is unavailable.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if shutil.which("uv") is None or shutil.which("git") is None:
    print("org-watch-register: uv or git not on PATH")
    sys.exit(77)

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp()).resolve()  # /var -> /private/var on macOS
# Never the real ~/Library/LaunchAgents or launchctl: a tick reconciles managed
# watches, and on a machine with a live one it would try to remove it.
(TMP / "agents").mkdir()
(TMP / "launchctl").write_text("#!/bin/sh\nexit 0\n")
(TMP / "launchctl").chmod(0o755)
os.environ["HARNESS_LAUNCH_AGENTS_DIR"] = str(TMP / "agents")
os.environ["HARNESS_LAUNCHCTL"] = str(TMP / "launchctl")
ROOT, WS, REMOTES, FAKEBIN = TMP / "root", TMP / "ws", TMP / "remotes", TMP / "fakebin"
Q = TMP / "quarantine"
FIXTURE, MARKERS = TMP / "gh.json", TMP / "markers"
HOOK_FIRED = TMP / "hook-fired"
GITCFG = TMP / "gitconfig"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def sh(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"})


def make_remote(name: str) -> None:
    """A bare repo at remotes/acme/<name>.git with one commit on main."""
    src = TMP / "src" / name
    src.mkdir(parents=True)
    (src / "README.md").write_text(f"# {name}\n")
    sh("git", "init", "-q", "-b", "main", str(src))
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
       "-m", "init", cwd=src)
    sh("git", "add", ".", cwd=src)
    sh("git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "readme", cwd=src)
    sh("git", "clone", "-q", "--bare", str(src), str(REMOTES / "acme" / f"{name}.git"))


def repo(i: str, name: str, created: str = "2026-02-01T00:00:00Z", empty: bool = False) -> dict:
    return {"id": i, "name": name, "nameWithOwner": f"acme/{name}", "createdAt": created,
            "isArchived": False, "isFork": False, "isMirror": False, "isEmpty": empty,
            "defaultBranchRef": {"name": "main"}}


def serve(rows: list) -> None:
    FIXTURE.write_text(json.dumps({"acme": rows}))


def config(enabled: bool = True, quarantine: Path = Q) -> None:
    (ROOT / "config" / "harness.yaml").write_text(
        f"version: 1\ntier: 32gb\nworkspace_root: {WS}\norg_watch:\n"
        f"  enabled: {str(enabled).lower()}\n  owners: [acme]\n  approvers: [alice]\n"
        f"  remote_template: 'file://{REMOTES}/{{owner}}/{{repo}}.git'\n"
        f"  quarantine_dir: '{quarantine}'\n"
        f"  post_register: [\"fake-index {{name}}\"]\n  limits:\n    max_new_repos_per_tick: 5\n")


def tick(*args: str) -> tuple[int, str, dict]:
    env = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1", "MARKERS": str(MARKERS),
           "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(FIXTURE),
           "GIT_CONFIG_GLOBAL": str(GITCFG)}
    env.pop("HARNESS_NO_USAGE_LOG", None)
    p = subprocess.run([str(ROOT / "bin" / "org-watch"), "tick", "--json", *args],
                       env=env, capture_output=True, text=True, timeout=300)
    try:
        data = json.loads(p.stdout) if p.stdout.strip() else {}
    except ValueError:
        data = {}
    return p.returncode, p.stderr, data


def unblock(name: str) -> int:
    env = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1"}
    return subprocess.run([str(ROOT / "bin" / "org-watch"), "unblock", "--repo", name],
                          env=env, capture_output=True, text=True, timeout=60).returncode


def actions(data: dict) -> dict[str, str]:
    return {o["name"]: o["action"] for o in data.get("onboard", [])}


def state() -> dict:
    p = ROOT / "var" / "org-watch" / "state.json"
    return json.loads(p.read_text())["repos"] if p.exists() else {}


def snapshot() -> dict[str, bytes]:
    out = {}
    for base in (ROOT / "var" / "org-watch", WS, Q):
        for f in sorted(base.rglob("*")) if base.exists() else []:
            if f.is_file() and ".git/" not in str(f) and f.name not in ("tick.lock", "last-tick"):
                out[str(f)] = f.read_bytes()
    return out


try:
    for d in (ROOT / "config", ROOT / "bin", WS, REMOTES / "acme", FAKEBIN, MARKERS):
        d.mkdir(parents=True)
    (ROOT / "lib").symlink_to(TARGET / "lib")
    (ROOT / "bin" / "org-watch").symlink_to(TARGET / "bin" / "org-watch")
    hand = "# hand comment\nrepos:\n- name: handmade\n  remote: git@github.com:acme/handmade.git\n"
    (ROOT / "config" / "repos.yaml").write_text(hand)
    (FAKEBIN / "gh").write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        "print(json.dumps(json.load(open(os.environ['FAKE_GH_FIXTURE']))[sys.argv[3]]))\n")
    (FAKEBIN / "fake-index").write_text("#!/bin/sh\ntouch \"$MARKERS/indexed-$1\"\n")
    for f in FAKEBIN.iterdir():
        f.chmod(0o755)
    # A global hook that must not fire while untrusted code is cloned.
    hooks = TMP / "global-hooks"
    hooks.mkdir()
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {HOOK_FIRED}\n")
    (hooks / "post-checkout").chmod(0o755)
    GITCFG.write_text(f"[core]\n\thooksPath = {hooks}\n")
    for name in ("old", "fresh", "taken", "same", "second"):
        make_remote(name)

    # ------------------------------------------------------------ 6a. off
    serve([repo("A1", "old")])
    config(enabled=False)
    code, err, _ = tick()
    check("tick-refused-while-off", code != 0 and "org watch is off" in err, err[-300:])

    # ------------------------------------------------------------ 1. first
    config()
    code, err, data = tick()
    check("first-tick-ok", code == 0, err[-300:])
    check("first-tick-clones-nothing", actions(data) == {} and not (WS / "old").exists())

    # ------------------------------------------------------------ 6b. dry run
    serve([repo("A1", "old"), repo("B1", "fresh")])
    before = snapshot()
    code, err, data = tick("--dry-run")
    check("dry-run-plans", actions(data) == {"fresh": "would-clone"}, str(data))
    check("dry-run-writes-nothing", snapshot() == before and not (Q / "fresh").exists())

    # ------------------------------------------------------------ 2. onboard
    (WS / "taken").mkdir()
    (WS / "taken" / "mine.txt").write_text("human work\n")
    sh("git", "clone", "-q", f"file://{REMOTES}/acme/same.git", str(WS / "same"))
    serve([repo("A1", "old"), repo("B1", "fresh"), repo("B2", "taken"), repo("B3", "same"),
           repo("B4", "blank", empty=True)])
    code, err, data = tick()
    acts = actions(data)
    check("fresh-in-quarantine", acts.get("fresh") == "cloned" and (Q / "fresh" / "README.md").exists()
          and not (WS / "fresh").exists(), f"{acts} {err[-300:]}")
    check("no-hook-ran", not HOOK_FIRED.exists())
    check("hooks-not-persisted", "hooksPath" not in (Q / "fresh" / ".git" / "config").read_text())
    check("same-adopted-in-place", acts.get("same") == "adopted" and not (Q / "same").exists(), str(acts))
    check("taken-conflict", acts.get("taken") == "conflict" and code == 1, f"{acts} exit {code}")
    check("taken-untouched", (WS / "taken" / "mine.txt").read_text() == "human work\n"
          and sorted(p.name for p in (WS / "taken").iterdir()) == ["mine.txt"])
    check("empty-not-cloned", "blank" not in acts and not (Q / "blank").exists())
    st = state()
    check("state-pending-approval", st.get("B1", {}).get("state") == "pending-approval"
          and st.get("B1", {}).get("path") == str(Q / "fresh")
          and st.get("B3", {}).get("state") == "pending-approval"
          and st.get("B2", {}).get("state") == "conflict", json.dumps(st)[:400])
    check("not-registered", not (ROOT / "var" / "org-watch" / "repos.yaml").exists())
    check("hand-file-untouched", (ROOT / "config" / "repos.yaml").read_text() == hand)
    sys.path.insert(0, str(TARGET / "lib"))
    os.environ["HARNESS_ROOT"] = str(ROOT)
    import harness_lib as h  # noqa: E402
    seen = {r["name"] for r in h.load_repos()}
    os.environ.pop("HARNESS_ROOT")
    check("load-repos-blind-to-pending", seen == {"handmade"}, str(seen))
    check("not-indexed", not any(MARKERS.iterdir()), str(list(MARKERS.iterdir())))
    log = [json.loads(x) for x in (ROOT / "var" / "usage.jsonl").read_text().splitlines()]
    check("onboard-journaled", any(r.get("event") == "onboard" and r.get("repo") == "fresh"
          and r.get("action") == "cloned" for r in log)
          and any(r.get("event") == "onboard" and r.get("repo") == "taken" and r["ok"] is False
                  for r in log))

    # ------------------------------------------------------------ 3. idempotent
    before = snapshot()
    code, err, data = tick()
    check("second-tick-changes-nothing", actions(data) == {} and snapshot() == before,
          f"{actions(data)} {err[-300:]}")
    d = subprocess.run([str(ROOT / "bin" / "org-watch"), "discover", "--dry-run", "--json"],
                       env={**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1",
                            "PATH": f"{FAKEBIN}:{os.environ['PATH']}",
                            "FAKE_GH_FIXTURE": str(FIXTURE)},
                       capture_output=True, text=True, timeout=120)
    st = {r["name"]: r["status"] for r in json.loads(d.stdout or "{}").get("repos", [])}
    check("discover-shows-pending", st.get("fresh") == "pending" and st.get("taken") == "blocked",
          str(st))

    # ------------------------------------------------------------ 4. unblock
    check("unblock-clears", unblock("taken") == 0 and "B2" not in state())
    check("unblock-unknown-refused", unblock("nope") != 0)
    shutil.rmtree(WS / "taken")
    code, err, data = tick()
    check("unblocked-retried", actions(data).get("taken") == "cloned" and (Q / "taken").exists(),
          f"{actions(data)} {err[-300:]}")

    # ------------------------------------------------------------ 5. failure
    serve([repo("A1", "old"), repo("C1", "ghost")])  # no remote for ghost
    results = []
    for _ in range(3):
        code, err, data = tick()
        results.append(actions(data).get("ghost"))
    leftovers = [p.name for p in Q.iterdir() if p.name.startswith(".org-watch-")]
    check("failure-leaves-nothing", not (Q / "ghost").exists() and not leftovers, str(leftovers))
    check("three-failures-block", results == ["failed", "failed", "blocked"]
          and state().get("C1", {}).get("state") == "blocked", str(results))
    code, err, data = tick()
    check("blocked-not-retried", "ghost" not in actions(data), str(actions(data)))

    # ------------------------------------------------------------ 6c. leftover + placement
    sh("git", "clone", "-q", f"file://{REMOTES}/acme/second.git", str(Q / "second"))
    serve([repo("A1", "old"), repo("D1", "second")])
    code, err, data = tick()
    check("quarantine-leftover-adopted", actions(data).get("second") == "adopted"
          and state().get("D1", {}).get("path") == str(Q / "second"), f"{actions(data)} {err[-300:]}")

    for bad in (WS / "q", ROOT / "var" / "q"):
        config(quarantine=bad)
        serve([repo("A1", "old"), repo("E1", "later")])
        code, err, _ = tick()
        check(f"quarantine-inside-refused-{bad.parent.name}", code != 0
              and "is inside" in err and not bad.exists(), err[-300:])
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-register: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
