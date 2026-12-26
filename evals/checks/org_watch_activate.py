#!/usr/bin/env python3
"""Step 8: managed watches follow trust, and the org-watch LaunchAgent installs.

1. issue-watch  `install --managed-by org-watch` writes a plist that runs
                bin/watch-tick <repo> <script>, never the script directly; a
                plain install is unchanged; any other --managed-by is refused.
2. reconcile    a tick installs a watch for each trusted repo, up to
                max_managed_watches; a second tick changes nothing; a revoked
                repo loses its watch on the next tick.
3. agent        `org-watch install` writes a valid plist that runs `tick` every
                org_watch.interval and loads it; `uninstall` removes it and
                every managed watch.

4. scaffold     default selects the standard worker; --custom-poll writes a script
                policy and an executable example that idles without cost. It
                writes the issue skill, template and CONTRIBUTING.md when missing and keeps
                tuned copies (and a CONTRIBUTING.md in .github/ or docs/);
                with nothing to write it does not switch branches; an existing
                branch is refused.

The fake binaries live under the harness's var/ (gitignored): issue-watch
refuses a claude under the system temp dir, as it must for a real install.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv or git is unavailable. Without macOS plutil
(a Linux runner), a plistlib stand-in takes its place for issue-watch's lint
and -extract.
"""
from __future__ import annotations

import base64
import importlib.machinery
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if not all(shutil.which(b) for b in ("uv", "git")):
    print("org-watch-activate: uv or git not on PATH")
    sys.exit(77)

FAILS: list[str] = []
(TARGET / "var").mkdir(exist_ok=True)
TMP = Path(tempfile.mkdtemp(prefix="eval-activate-", dir=TARGET / "var")).resolve()
ROOT, WS, HOME = TMP / "root", TMP / "ws", TMP / "home"
AGENTS, LOADED, FAKEBIN, FIXTURE = TMP / "agents", TMP / "loaded", TMP / "fakebin", TMP / "gh.json"
ORG = ROOT / "var" / "org-watch"
FILE = ".agent/autonomy.yaml"
POLICY = "version: 1\nenabled: true\nissue_authors: [alice]\nlabel: agent-ready\n"
GENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

FAKE_LAUNCHCTL = r'''#!/bin/sh
case "$1" in
  print) [ -e "$LOADED/${2##*/}" ] && exit 0 || exit 113 ;;
  bootout) rm -f "$LOADED/${2##*/}"; exit 0 ;;
  bootstrap) case "$3" in *"${FAIL_BOOTSTRAP:-/none/}"*) exit 5 ;; esac
    touch "$LOADED/$(basename "$3" .plist)"; exit 0 ;;
esac
exit 0
'''
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["auth", "status"]: sys.exit(0)
data = json.load(open(os.environ["FAKE_GH_FIXTURE"]))
if a[:2] == ["repo", "list"]: print(json.dumps(data["list"])); sys.exit(0)
r = data["api"].get(a[1], {"__status": 404})
if isinstance(r, dict) and "__status" in r:
    print(f"gh: error (HTTP {r['__status']})", file=sys.stderr); sys.exit(1)
print(json.dumps(r))
'''
FAKE_PLUTIL = r'''#!/usr/bin/env python3
import plistlib, sys
a = sys.argv[1:]
if a[:1] == ["-lint"]:
    try: plistlib.load(open(a[1], "rb"))
    except Exception as e: print(e); sys.exit(1)
elif a[:1] == ["-extract"] and a[2:5] == ["raw", "-o", "-"]:
    v = plistlib.load(open(a[5], "rb")).get(a[1])
    if v is None: sys.exit(1)
    print(v)
else: sys.exit(2)
'''
FAKE_CLAUDE = '#!/bin/sh\necho \'{"is_error": false, "result": "PROBE-OK", "total_cost_usd": 0}\'\n'


def program_args(f: Path) -> list:
    try:
        with f.open("rb") as fh:
            return plistlib.load(fh).get("ProgramArguments", [])
    except (OSError, plistlib.InvalidFileException, ValueError):
        return []


def plist(f: Path) -> dict:
    try:
        with f.open("rb") as fh:
            return plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def env() -> dict:
    e = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1", "HOME": str(HOME),
         "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(FIXTURE),
         "HARNESS_LAUNCH_AGENTS_DIR": str(AGENTS), "HARNESS_LAUNCHCTL": str(FAKEBIN / "launchctl"),
         "LOADED": str(LOADED), "GIT_CONFIG_GLOBAL": "/dev/null"}
    e.pop("HARNESS_NO_USAGE_LOG", None)
    return e


def run(*argv: str, **extra: str) -> subprocess.CompletedProcess:
    # Text on stdin: a program that the scripts start must not read it.
    return subprocess.run(list(argv), env={**env(), **extra}, input="acme input\n", capture_output=True,
                          text=True, timeout=300)


def g(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, env=GENV, check=True, capture_output=True,
                          text=True).stdout.strip()


API: dict = {}
ROWS: list = []


def make_repo(name: str, standard: bool = False) -> dict:
    """A remote with a poll script and an enablement commit, cloned into the workspace."""
    bare, src = TMP / "remotes" / f"{name}.git", TMP / "src" / name
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True, env=GENV)
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True, env=GENV)
    poll = src / ".claude" / "dev-loop" / "poll"
    if not standard:
        poll.parent.mkdir(parents=True)
        poll.write_text("#!/bin/sh\nexit 0\n")
        poll.chmod(0o755)
    policy = POLICY + ("worker:\n  kind: standard\n" if standard else "")
    (src / ".agent").mkdir()
    (src / FILE).write_text(policy)
    g(src, "remote", "add", "origin", f"file://{bare}")
    g(src, "add", ".")
    g(src, "commit", "-qm", "enable")
    g(src, "push", "-q", "origin", "main")
    sha = g(src, "rev-parse", "HEAD")
    subprocess.run(["git", "clone", "-q", f"file://{bare}", str(WS / name)], check=True, env=GENV)
    API[f"repos/acme/{name}/commits?path={FILE}&per_page=1&sha=main"] = [
        {"sha": sha, "author": {"login": "alice"}, "committer": {"login": "alice"},
         "commit": {"verification": {"verified": True, "reason": "valid"}}}]
    API[f"repos/acme/{name}/contents/{FILE}?ref={sha}"] = {
        "type": "file", "content": base64.b64encode(policy.encode()).decode()}
    ROWS.append({"id": f"ID-{name}", "name": name, "nameWithOwner": f"acme/{name}",
                 "createdAt": "2026-02-01", "isArchived": False, "isFork": False,
                 "isMirror": False, "isEmpty": False, "defaultBranchRef": {"name": "main"}})
    FIXTURE.write_text(json.dumps({"list": ROWS, "api": API}))
    ow = load_org_watch()
    ref = ow.fetch(WS / name, "main")
    digest, _ = ow.surface(ow.h.org_watch_settings(), WS / name, ref)
    return {"name": name, "owner": "acme", "full_name": f"acme/{name}", "branch": "main",
            "remote": f"file://{bare}", "state": "trusted", "path": str(WS / name),
            "key1": {"ok": True, "sha": sha, "reason": f"enabled by alice in signed commit {sha[:8]}",
                     "login": "alice",
                     "policy": ow.h.parse_enablement(ow.yaml.safe_load(policy),
                                                      ow.h.org_watch_settings()).to_dict()},
            "key2": {"fingerprint": digest, "unprotected": False}}


_OW = None


def load_org_watch():
    global _OW
    if _OW is None:
        os.environ["HARNESS_ROOT"] = str(ROOT)
        _OW = importlib.machinery.SourceFileLoader(
            "org_watch", str(TARGET / "bin" / "org-watch")).load_module()
    return _OW


def write_state(recs: list[dict]) -> None:
    (ORG / "state.json").write_text(json.dumps(
        {"version": 1, "repos": {f"ID-{r['name']}": r for r in recs}}))


try:
    for d in (ROOT / "config", ROOT / "bin", ROOT / "launchd", WS, HOME / ".local" / "bin",
              AGENTS, LOADED, FAKEBIN, ORG):
        d.mkdir(parents=True, exist_ok=True)
    (ROOT / "lib").symlink_to(TARGET / "lib")
    for b in ("org-watch", "watch-tick", "issue-watch"):
        (ROOT / "bin" / b).symlink_to(TARGET / "bin" / b)
    for t in TARGET.joinpath("launchd").glob("*.template"):
        (ROOT / "launchd" / t.name).symlink_to(t)
    (FAKEBIN / "launchctl").write_text(FAKE_LAUNCHCTL)
    (FAKEBIN / "gh").write_text(FAKE_GH)
    if shutil.which("plutil") is None:
        (FAKEBIN / "plutil").write_text(FAKE_PLUTIL)
        (FAKEBIN / "plutil").chmod(0o755)
    (HOME / ".local" / "bin" / "claude").write_text(FAKE_CLAUDE)
    for f in (FAKEBIN / "launchctl", FAKEBIN / "gh", HOME / ".local" / "bin" / "claude"):
        f.chmod(0o755)
    (ROOT / "config" / "harness.yaml").write_text(
        f"version: 1\ntier: 32gb\nworkspace_root: {WS}\norg_watch:\n  enabled: true\n"
        f"  owners: [acme]\n  approvers: [alice]\n  quarantine_dir: '{TMP / 'q'}'\n"
        "  interval: 600\n  limits:\n    max_managed_watches: 1\n")
    (ORG / "baseline.json").write_text(json.dumps({"version": 1, "owners": {"acme": {"ids": []}}}))
    FIXTURE.write_text(json.dumps({"list": [], "api": {}}))

    # ------------------------------------------------------------ 1. issue-watch
    plain = WS / "plain"
    (plain / ".claude" / "dev-loop").mkdir(parents=True)
    (plain / ".claude" / "dev-loop" / "poll").write_text("#!/bin/sh\nexit 0\n")
    (plain / ".claude" / "dev-loop" / "poll").chmod(0o755)
    p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(plain))
    f = AGENTS / "local.agent-harness.watch.plain.plist"
    args = program_args(f)
    check("plain-install-unchanged", p.returncode == 0
          and args == [str(plain / ".claude/dev-loop/poll")] and "ProcessType" not in plist(f),
          f"{args} {p.stderr[-300:]}")
    p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(plain),
            "--managed-by", "someone")
    check("managed-by-other-refused", p.returncode != 0 and "only: org-watch" in p.stderr)
    p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(plain),
            "--managed-by", "org-watch")
    args = program_args(f)
    check("managed-install-runs-watch-tick", p.returncode == 0
          and args == [str(ROOT / "bin" / "watch-tick"), str(plain), ".claude/dev-loop/poll"]
          and plist(f).get("ProcessType") == "Interactive",
          f"{args} {p.stderr[-300:]}")
    run(str(ROOT / "bin" / "issue-watch"), "uninstall", "--name", "plain")

    # The claude probe: only stdout is the answer, and all of it must be good.
    claude = HOME / ".local" / "bin" / "claude"
    plain_plist = AGENTS / "local.agent-harness.watch.plain.plist"
    good = '{"is_error": false, "result": "PROBE-OK"}'
    login = '{"is_error": true, "result": "Not logged in", "total_cost_usd": 0}'
    for name, body, works, needle in (
            ("warning", f"echo 'acme warning' >&2; echo '{good}'", True, ""),
            ("stdin", f"[ -z \"$(cat)\" ] && echo '{good}'", True, ""),
            ("login", f"echo 'acme warning' >&2; echo '{login}'", False, "claude reports 'Not logged in'"),
            ("broken", "echo 'acme reason' >&2; echo oops", False, "acme reason"),
            ("exit", f"echo '{good}'; exit 3", False, "exit 3"),
            ("empty", "echo '{}'", False, "claude probe failed")):
        claude.write_text(f"#!/bin/sh\n{body}\n")
        p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(plain))
        check(f"probe-{name}", (p.returncode == 0) == works and plain_plist.exists() == works
              and needle in p.stderr, p.stderr[-300:])
        run(str(ROOT / "bin" / "issue-watch"), "uninstall", "--name", "plain")
    claude.write_text(FAKE_CLAUDE)
    p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(plain), FAIL_BOOTSTRAP="watch.plain.")
    check("failed-bootstrap-leaves-no-plist", p.returncode != 0 and not plain_plist.exists(), p.stderr[-300:])

    standard_repo = WS / "standard"
    standard_repo.mkdir()
    p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(standard_repo),
            "--script", "@standard")
    check("standard-unmanaged-refused", p.returncode != 0
          and "requires --managed-by org-watch" in p.stderr)
    p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(standard_repo),
            "--script", "@standard", "--managed-by", "org-watch")
    f = AGENTS / "local.agent-harness.watch.standard.plist"
    check("standard-install-without-poll", p.returncode == 0
          and program_args(f) == [str(ROOT / "bin/watch-tick"), str(standard_repo)]
          and "script @standard (bin/agent-worker)" in p.stdout, p.stderr[-300:])
    p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(standard_repo),
            "--script", "@standard", "--managed-by", "org-watch", "--lane", "2")
    lane = AGENTS / "local.agent-harness.watch.standard+lane2.plist"
    data = plist(lane)
    check("lane-install", p.returncode == 0 and data.get("Label") == "local.agent-harness.watch.standard+lane2"
          and data.get("EnvironmentVariables", {}).get("HARNESS_WORKER_LANE") == "2"
          and data.get("StandardOutPath", "").endswith("/log/launchd.lane2.log")
          and data.get("ProcessType") == "Interactive"
          and program_args(lane) == [str(ROOT / "bin/watch-tick"), str(standard_repo)]
          and "HARNESS_WORKER_LANE" not in plist(f).get("EnvironmentVariables", {}),
          f"{data} {p.stderr[-300:]}")
    run(str(ROOT / "bin" / "issue-watch"), "uninstall", "--name", "standard+lane2")
    for bad, args, needle in (("lane-needs-standard", ("--managed-by", "org-watch"), "--lane requires"),
                              ("lane-range", ("--script", "@standard", "--managed-by", "org-watch",
                                              "--lane", "8"), "--lane takes 1 to 7"),
                              ("lane-plus-name", ("--script", "@standard", "--managed-by", "org-watch",
                                                  "--name", "a+b"), "cannot hold '+'")):
        extra = () if "--lane" in args else ("--lane", "1") if bad == "lane-needs-standard" else ()
        p = run(str(ROOT / "bin" / "issue-watch"), "install", "--repo", str(standard_repo), *args, *extra)
        check(bad, p.returncode != 0 and needle in p.stderr, p.stderr[-300:])
    p = run(str(ROOT / "bin" / "issue-watch"), "run", "--repo", str(standard_repo))
    check("standard-run-guidance", p.returncode != 0 and "bin/watch-tick <repo>" in p.stderr)
    # A standard worker writes no watch.log: logs shows launchd.log and its tick rows.
    p = run(str(ROOT / "bin" / "issue-watch"), "logs", "--name", "standard")
    check("logs-empty", p.returncode == 0 and "no log yet" in p.stdout + p.stderr,
          p.stdout[-300:])
    log_dir = standard_repo / ".claude" / "dev-loop" / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "launchd.log").write_text("issue #7: try 1, error=False\n")
    (ROOT / "var").mkdir(exist_ok=True)
    with open(ROOT / "var" / "usage.jsonl", "a") as f:
        for row in ({"tool": "watch-tick", "repo": "standard", "outcome": "ran", "exit": 0,
                     "duration_s": 61.0, "cost_usd": 0.5, "ts": "2026-01-02T03:04:05+00:00"},
                    {"tool": "watch-tick", "repo": "other", "outcome": "ran", "exit": 0,
                     "ts": "2026-01-02T03:05:00+00:00"}):
            f.write(json.dumps(row) + "\n")
    p = run(str(ROOT / "bin" / "issue-watch"), "logs", "--name", "standard")
    check("logs-standard-worker", p.returncode == 0
          and "issue #7: try 1" in p.stdout
          and "2026-01-02 03:04  ran  exit=0  61s  $0.50" in p.stdout
          and "03:05" not in p.stdout and "no log yet" not in p.stdout, p.stdout[-500:])
    run(str(ROOT / "bin" / "issue-watch"), "uninstall", "--name", "standard")

    # ------------------------------------------------------------ 2. reconcile
    alpha, beta = make_repo("alpha", standard=True), make_repo("beta")
    write_state([alpha, beta])
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    data = json.loads(p.stdout or "{}")
    w = data.get("watches", {})
    check("tick-installs-watch", w.get("alpha") == "installed"
          and (AGENTS / "local.agent-harness.watch.alpha.plist").exists()
          and (LOADED / "local.agent-harness.watch.alpha").exists(), f"{w} {p.stderr[-400:]}")
    check("reconcile-standard-without-poll",
          program_args(AGENTS / "local.agent-harness.watch.alpha.plist")
          == [str(ROOT / "bin/watch-tick"), str(WS / "alpha")]
          and not (WS / "alpha/.claude/dev-loop/poll").exists(), str(w))
    check("cap-holds", w.get("beta") == "capped"
          and not (AGENTS / "local.agent-harness.watch.beta.plist").exists(), str(w))
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    check("second-tick-quiet", json.loads(p.stdout or "{}").get("watches") == {"beta": "capped"},
          p.stdout[-300:])
    check("parallel-default-1", not any("+lane" in x.name for x in AGENTS.iterdir()),
          str(sorted(x.name for x in AGENTS.iterdir())))
    cfg = ROOT / "config" / "harness.yaml"
    plain_cfg = cfg.read_text()
    cfg.write_text(plain_cfg + "    max_parallel_workers_per_repo: 2\n")
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    w = json.loads(p.stdout or "{}").get("watches", {})
    lane = AGENTS / "local.agent-harness.watch.alpha+lane1.plist"
    check("lanes-installed", w.get("alpha+lane1") == "installed" and lane.exists()
          and (LOADED / "local.agent-harness.watch.alpha+lane1").exists()
          and plist(lane).get("EnvironmentVariables", {}).get("HARNESS_WORKER_LANE") == "1"
          and program_args(lane) == [str(ROOT / "bin/watch-tick"), str(WS / "alpha")]
          and not any(k.startswith("beta+") for k in w), f"{w} {p.stderr[-400:]}")
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    check("lanes-second-tick-quiet", json.loads(p.stdout or "{}").get("watches") == {"beta": "capped"},
          p.stdout[-300:])
    p = run(str(ROOT / "bin" / "org-watch"), "status")
    tries_file = WS / "alpha" / ".git" / "agent-tries.json"
    tries_file.write_text(json.dumps({"_held": {"north": 5}, "_blocked": {"south": [6, 7]}}))
    q = run(str(ROOT / "bin" / "org-watch"), "status")
    tries_file.unlink()
    check("status-shows-rounds", all(f"build round {name} waits for a person (PR #{pr})" in q.stdout + q.stderr
                                     for name, pr in (("north", 5), ("south", 6), ("south", 7))), q.stderr[-400:])
    check("status-shows-lanes", "lanes 0,1" in p.stdout + p.stderr, (p.stdout + p.stderr)[-400:])
    # The main watch is gone and its install fails: the lanes stay, and they keep the repo's place.
    alpha_watch = AGENTS / "local.agent-harness.watch.alpha.plist"
    run(str(ROOT / "bin" / "issue-watch"), "uninstall", "--name", "alpha")
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json", FAIL_BOOTSTRAP="watch.alpha.plist")
    w = json.loads(p.stdout or "{}").get("watches", {})
    check("failed-install-keeps-lanes", w == {"alpha": "install-failed", "beta": "capped"} and lane.exists()
          and (LOADED / "local.agent-harness.watch.alpha+lane1").exists() and not alpha_watch.exists(),
          f"{w} {p.stderr[-400:]}")
    aaa = {**beta, "name": "aaa"}  # its name comes first: it must not take the place of alpha
    write_state([alpha, aaa])
    from unittest.mock import patch
    ow = load_org_watch()
    with patch.dict(os.environ, {**env(), "FAIL_BOOTSTRAP": "watch.alpha.plist"}):
        w = ow.reconcile_watches(ow.h.org_watch_settings(), {"repos": {"1": alpha, "2": aaa}}, False)
    check("failed-install-keeps-place", w == {"aaa": "capped", "alpha": "install-failed"} and lane.exists(), str(w))
    write_state([alpha, beta])
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    w = json.loads(p.stdout or "{}").get("watches", {})
    check("failed-install-tried-again", w == {"alpha": "installed", "beta": "capped"} and alpha_watch.exists()
          and lane.exists(), f"{w} {p.stderr[-300:]}")
    # A busy lane above the limit stays until its run ends.
    cfg.write_text(plain_cfg)
    record = ORG / "running" / "alpha+lane1.json"
    record.parent.mkdir(exist_ok=True)
    record.write_text(json.dumps({"pid": os.getpid(), "repo": "alpha", "lane": 1,
                                  "lstart": ow.process_start(os.getpid())}))
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    w = json.loads(p.stdout or "{}").get("watches", {})
    check("busy-lane-stays", w.get("alpha+lane1") == "busy" and lane.exists(), f"{w} {p.stderr[-300:]}")
    with patch.dict(os.environ, env()):  # no longer trusted: all watches go, also a busy lane
        w = ow.reconcile_watches(ow.h.org_watch_settings(), {"repos": {"1": {**alpha, "state": "pending"}}}, True)
    check("untrusted-loses-busy-lane", w == {"alpha": "would-remove", "alpha+lane1": "would-remove"}, str(w))
    # An install that does not answer: the watches of an untrusted repo are gone before it, and the
    # next repo gets its turn. The plist goes only if this install made it and it is not loaded.
    real, order = subprocess.run, []
    left = {k: AGENTS / f"local.agent-harness.watch.new{k}.plist" for k in (1, 2, 3)}
    left[2].write_text("made by hand")
    def slow(argv, **kw):
        if "issue-watch" in str(argv[0]):
            order.append((argv[1], argv[argv.index("--name") + 1]))
            if order[-1] in (("install", "new1"), ("install", "new2"), ("install", "new3")):
                if order[-1][1] != "new2":
                    (AGENTS / f"local.agent-harness.watch.{order[-1][1]}.plist").write_text("watch-tick")
                raise subprocess.TimeoutExpired(argv, 300)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1:2] == ["print"] and argv[-1].endswith("watch.new3"):
            raise subprocess.TimeoutExpired(argv, 60)
        return real(argv, **kw)
    cfg.write_text(plain_cfg.replace("max_managed_watches: 1", "max_managed_watches: 5"))
    with patch.dict(os.environ, env()), patch.object(ow.subprocess, "run", slow):
        w = ow.reconcile_watches(ow.h.org_watch_settings(), {"repos": {
            "0": {**alpha, "state": "pending"}, **{k: {**alpha, "name": f"new{k}"} for k in (1, 2, 3, 4)}}}, False)
    cfg.write_text(plain_cfg)
    check("install-timeout", order == [("uninstall", "alpha"), ("uninstall", "alpha+lane1"),
                                       *(("install", f"new{k}") for k in (1, 2, 3, 4))]
          and [w.get(f"new{k}") for k in (1, 2, 3, 4)] == ["install-failed"] * 3 + ["installed"], f"{order} {w}")
    check("install-timeout-plist", [k for k in left if left[k].exists()] == [2, 3])
    for path in left.values():
        path.unlink(missing_ok=True)
    record.unlink()
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    w = json.loads(p.stdout or "{}").get("watches", {})
    check("lanes-removed-when-cap-drops", w.get("alpha+lane1") == "removed" and not lane.exists()
          and (AGENTS / "local.agent-harness.watch.alpha.plist").exists(), f"{w} {p.stderr[-300:]}")
    run(str(ROOT / "bin" / "org-watch"), "revoke", "--repo", "alpha", "--why", "test")
    p = run(str(ROOT / "bin" / "org-watch"), "tick", "--json")
    w = json.loads(p.stdout or "{}").get("watches", {})
    check("revoked-loses-watch", w.get("alpha") == "removed" and w.get("beta") == "installed"
          and not (AGENTS / "local.agent-harness.watch.alpha.plist").exists(), f"{w} {p.stderr[-300:]}")

    bad = {**alpha, "name": "bad", "key1": {"ok": True, "policy": {"worker": []}}}
    with patch.dict(os.environ, env()):
        w = ow.reconcile_watches(ow.h.org_watch_settings(), {"repos": {"bad": bad}}, True)
    check("reconcile-malformed-worker-refused", w.get("bad") == "bad-policy", str(w))

    # ------------------------------------------------------------ 3. agent
    p = run(str(ROOT / "bin" / "org-watch"), "install")
    agent = AGENTS / "local.agent-harness.org-watch.plist"
    lint = 0 if program_args(agent) else 1
    text = agent.read_text() if agent.exists() else ""
    check("agent-installed", p.returncode == 0 and lint == 0
          and (LOADED / "local.agent-harness.org-watch").exists(), p.stderr[-300:])
    check("agent-runs-tick", f"<string>{ROOT}/bin/org-watch</string>" in text
          and "<string>tick</string>" in text and "<integer>600</integer>" in text
          and "__" not in text.split("-->", 1)[1], text[-400:])
    check("agent-has-user", "<key>USER</key>" in text and "KeepAlive" not in text.split("-->", 1)[1])
    # ------------------------------------------------------------ 4. scaffold
    sc = WS / "newrepo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(sc)], check=True, env=GENV)
    (sc / "README").write_text("x\n")
    g(sc, "add", ".")
    g(sc, "commit", "-qm", "init")
    (ROOT / "examples").symlink_to(TARGET / "examples")
    (sc / "dirty").write_text("x\n")
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc))
    check("scaffold-refuses-dirty", p.returncode != 0 and "uncommitted" in p.stderr)
    (sc / "dirty").unlink()
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc))
    yaml_text = (sc / FILE).read_text() if (sc / FILE).exists() else ""
    ow = load_org_watch()
    try:
        pol = ow.h.parse_enablement(ow.yaml.safe_load(yaml_text), ow.h.org_watch_settings())
    except Exception as exc:  # noqa: BLE001 -- reported as the failure
        pol = exc
    check("scaffold-writes-valid-policy", p.returncode == 0
          and g(sc, "branch", "--show-current") == "agent/enable-autonomy"
          and list(getattr(pol, "issue_authors", ())) == ["alice"]
          and getattr(pol, "worker_kind", "") == "standard", f"{pol} {p.stderr[-300:]}")
    check("scaffold-never-commits", g(sc, "rev-list", "--count", "HEAD") == "1"
          and "commit -S" in p.stderr)
    check("scaffold-default-no-poll", not (sc / ".claude/dev-loop/poll").exists()
          and "Read the enablement file." in p.stderr)
    sc = WS / "custom"
    subprocess.run(["git", "init", "-q", "-b", "main", str(sc)], check=True, env=GENV)
    (sc / "README").write_text("x\n")
    g(sc, "add", "."); g(sc, "commit", "-qm", "init")
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc), "--custom-poll")
    pol = ow.h.parse_enablement(ow.yaml.safe_load((sc / FILE).read_text()), ow.h.org_watch_settings())
    poll = sc / ".claude" / "dev-loop" / "poll"
    check("scaffold-custom-poll", p.returncode == 0 and os.access(poll, os.X_OK)
          and pol.worker_kind == "script" and "Read the enablement file and poll." in p.stderr,
          p.stderr[-300:])
    # Both issue files are written when missing and kept when present.
    skill = sc / ".claude" / "skills" / "plan-issues" / "SKILL.md"
    template = (TARGET / "examples/acme/org-watch/plan-issues/SKILL.md").read_text()
    check("scaffold-writes-issue-skill", skill.exists() and "plan-issues" in skill.read_text()
          and "disable-model-invocation: true" in template
          and "revokes trust" in p.stderr, p.stderr[-300:])
    issue_template = sc / ".github/ISSUE_TEMPLATE/agent-task.md"
    source = TARGET / "examples/acme/org-watch/agent-task.md"
    check("scaffold-writes-issue-template", issue_template.is_file()
          and issue_template.read_bytes() == source.read_bytes())
    contrib = sc / "CONTRIBUTING.md"
    check("scaffold-writes-contributing", contrib.is_file()
          and "agent worker" in contrib.read_text().lower()
          and ".agent/autonomy.yaml" in contrib.read_text())
    issue_template.write_text("custom issue body\n")
    g(sc, "add", "."); g(sc, "commit", "-qm", "enable")
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc),
            "--custom-poll", "--branch", "agent/noop")
    check("scaffold-noop-stays-on-branch", p.returncode == 0 and "nothing written" in p.stderr
          and g(sc, "branch", "--show-current") == "agent/enable-autonomy"
          and not g(sc, "branch", "--list", "agent/noop"), p.stderr[-300:])
    g(sc, "switch", "-q", "main"); g(sc, "merge", "-q", "agent/enable-autonomy")
    g(sc, "rm", "-q", str(skill.relative_to(sc)))
    g(sc, "commit", "-qm", "drop skill")
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc))
    check("scaffold-existing-branch-refused", p.returncode != 0 and "already exists" in p.stderr
          and g(sc, "branch", "--show-current") == "main", p.stderr[-300:])
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc), "--branch", "agent/skill")
    check("scaffold-skill-only", p.returncode == 0 and skill.exists()
          and g(sc, "status", "--porcelain") == "?? .claude/skills/"
          and "Read .claude/skills/plan-issues/SKILL.md." in p.stderr, p.stderr[-300:])
    check("scaffold-keeps-tuned-template", issue_template.read_text() == "custom issue body\n")
    g(sc, "rm", "-q", str(issue_template.relative_to(sc)))
    skill.write_text("tuned\n"); g(sc, "add", "."); g(sc, "commit", "-qm", "tuned")
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc), "--branch", "agent/x")
    check("scaffold-template-only", p.returncode == 0 and issue_template.is_file()
          and issue_template.read_bytes() == source.read_bytes()
          and g(sc, "status", "--porcelain", "-uall") == "?? .github/ISSUE_TEMPLATE/agent-task.md"
          and "revokes trust" not in p.stderr, p.stderr[-300:])
    check("scaffold-keeps-tuned-skill", p.returncode == 0 and skill.read_text() == "tuned\n"
          and g(sc, "branch", "--show-current") == "agent/x", p.stderr[-300:])
    sc2 = WS / "hascontrib"
    subprocess.run(["git", "init", "-q", "-b", "main", str(sc2)], check=True, env=GENV)
    (sc2 / "docs").mkdir()
    (sc2 / "docs" / "CONTRIBUTING.md").write_text("Our own rules.\n")
    g(sc2, "add", "."); g(sc2, "commit", "-qm", "init")
    p = run(str(ROOT / "bin" / "org-watch"), "scaffold", "--repo", str(sc2))
    check("scaffold-keeps-own-contributing", p.returncode == 0
          and not (sc2 / "CONTRIBUTING.md").exists()
          and (sc2 / "docs" / "CONTRIBUTING.md").read_text() == "Our own rules.\n"
          and "does not mention the agent worker" in p.stderr, p.stderr[-300:])
    cost = TMP / "cost.json"
    (FAKEBIN / "gh-empty").mkdir()
    (FAKEBIN / "gh-empty" / "gh").write_text("#!/bin/sh\necho '[]'\n")
    (FAKEBIN / "gh-empty" / "gh").chmod(0o755)
    q = subprocess.run([str(poll)], cwd=sc, capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PATH": f"{FAKEBIN / 'gh-empty'}:{os.environ['PATH']}",
                            "HARNESS_POLICY": json.dumps(pol.to_dict() if hasattr(pol, "to_dict")
                                                         else {}),
                            "HARNESS_COST_FILE": str(cost)})
    check("example-poll-idles", q.returncode == 0 and "nothing to do" in q.stdout
          and json.loads(cost.read_text()) == {"cost_usd": 0}, q.stderr[-300:])

    p = run(str(ROOT / "bin" / "org-watch"), "uninstall")
    check("uninstall-removes-all", p.returncode == 0 and not agent.exists()
          and not list(AGENTS.glob("local.agent-harness.watch.*.plist"))
          and not list(LOADED.iterdir()), p.stderr[-300:])
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-activate: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
