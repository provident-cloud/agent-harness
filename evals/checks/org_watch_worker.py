#!/usr/bin/env python3
"""`bin/agent-worker`: pick, isolate, commit, gate, publish and clean up.

Real local git remotes, fake gh and claude: no network or agent required.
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
import time
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if any(shutil.which(t) is None for t in ("uv", "git")):
    print("org-watch-worker: uv or git not on PATH")
    sys.exit(77)

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp()).resolve()
FAKEBIN, SEED = TMP / "fakebin", TMP / "seed"
GENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
GENV.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
            UV_CACHE_DIR=str(TMP / "uv-cache"),
            GIT_AUTHOR_NAME="acme", GIT_AUTHOR_EMAIL="acme@example.com",
            GIT_COMMITTER_NAME="acme", GIT_COMMITTER_EMAIL="acme@example.com")
POLICY = {"label": "agent-ready", "issue_authors": ["acme-maintainer"],
          "max_tries_per_issue": 2}

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
out = Path(os.environ["OUT"])
with (out / "gh.jsonl").open("a") as f:
    f.write(json.dumps({"argv": a, "cwd": os.getcwd()}) + "\n")
def opt(flag): return a[a.index(flag) + 1]
fixture = json.loads((out / "fixture.json").read_text())
if a[:2] == ["issue", "list"]:
    assert opt("--state") == "open" and opt("--label") == "agent-ready"
    print(json.dumps([i for i in fixture["issues"] if i["author"] == opt("--author")]))
elif a[:2] == ["pr", "list"]:
    assert opt("--state") == "open"
    print(json.dumps(fixture["prs"]))
elif a[:2] == ["issue", "comment"]:
    print("commented")
elif a[:2] == ["pr", "create"]:
    if os.environ.get("TEST_PR_FAIL"):
        print("PR creation failed", file=sys.stderr)
        sys.exit(1)
    print("https://example.com/acme/app/pull/1")
else:
    sys.exit(2)
'''

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
def git(*a):
    return subprocess.run(["git", *a], check=True, capture_output=True,
                          text=True, timeout=120).stdout.strip()
common = Path(git("rev-parse", "--git-common-dir")).resolve()
with (Path(os.environ["OUT"]) / "claude.jsonl").open("a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                        "branch": git("branch", "--show-current"),
                        "start": git("rev-parse", "HEAD"),
                        "tries": json.loads((common / "agent-tries.json").read_text())}) + "\n")
mode = os.environ.get("TEST_MODE", "commit")
if mode == "hang":
    import time
    time.sleep(120)
if mode in ("badjson", "crash"):
    print("not JSON")
    print("acme claude failed", file=sys.stderr)
    sys.exit(3 if mode == "crash" else 0)
if mode in ("edit-gate", "edit-gate-dirty"):
    g = Path("scripts/gate.sh")
    g.write_text(g.read_text() + "# loosened\n")
    if mode == "edit-gate":
        git("add", "scripts/gate.sh")
        git("commit", "-qm", "Loosen the acme gate")
if mode in ("commit", "edit-gate-dirty"):
    Path("work.txt").write_text("fixed the acme issue\n")
    git("add", "work.txt")
    git("commit", "-qm", "Fix the acme issue")
print(json.dumps({"is_error": mode == "is_error", "total_cost_usd": 0.25,
                  "result": "Fixed the acme issue." if mode == "commit" else "Cannot fix the acme issue."}))
'''

GATE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with (Path(os.environ["OUT"]) / "gate.jsonl").open("a") as f:
    f.write(json.dumps({"argv": sys.argv, "cwd": os.getcwd()}) + "\n")
for n in range(50):
    print(f"gate line {n}", file=sys.stderr)
sys.exit(1 if os.environ.get("TEST_GATE_FAIL") else 0)
'''


def check(name: str, cond: object, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GENV, check=True,
                          capture_output=True, text=True, timeout=120).stdout.strip()


def issue(n: int = 1, author: str = "acme-maintainer") -> dict:
    return {"number": n, "title": f"Fix acme issue {n}", "author": author,
            "createdAt": f"2026-01-{n:02d}T00:00:00Z"}


def setup(name: str, issues: list | None = None, prs: list | None = None) -> None:
    global REPO, BARE, OUT, COST, TRIES, BEFORE, BASES, WORKTREES
    case = TMP / name
    case.mkdir()
    REPO, BARE, OUT = case / "checkout", case / "origin.git", case / "out"
    OUT.mkdir()
    git(case, "clone", "-q", "--bare", str(SEED), str(BARE))
    git(case, "clone", "-q", str(BARE), str(REPO))
    COST = OUT / "cost.json"
    common = Path(git(REPO, "rev-parse", "--git-common-dir"))
    TRIES = (REPO / common).resolve() / "agent-tries.json"
    BEFORE = (git(REPO, "rev-parse", "HEAD"), git(REPO, "branch", "--show-current"))
    WORKTREES = git(REPO, "worktree", "list", "--porcelain")
    BASES = git(BARE, "show-ref", "--heads", "main", "next")
    (OUT / "fixture.json").write_text(json.dumps({"issues": [issue()] if issues is None else issues,
                                                "prs": prs or []}))


def tick_env(mode: str = "commit", gate: str = "", **extra: str) -> dict:
    policy = dict(POLICY)
    if gate:
        policy["worker"] = {"kind": "standard", "gate": gate}
    return {**GENV, "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "OUT": str(OUT),
           "HARNESS_UNATTENDED": "1", "HARNESS_POLICY": json.dumps(policy),
           "HARNESS_COST_FILE": str(COST), "HARNESS_BASE_BRANCH": "next",
           "TEST_MODE": mode, **extra}


def tick(mode: str = "commit", gate: str = "", **extra: str) -> subprocess.CompletedProcess:
    env = tick_env(mode, gate, **extra)
    return subprocess.run(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")],
                          cwd=REPO, env=env, capture_output=True, text=True, timeout=120)


def rows(tool: str) -> list[dict]:
    path = OUT / f"{tool}.jsonl"
    return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []


def calls(*args: str) -> list[list[str]]:
    return [r["argv"] for r in rows("gh") if r["argv"][:len(args)] == list(args)]


def cost() -> float | None:
    return json.loads(COST.read_text())["cost_usd"] if COST.exists() else None


def pushed(n: int = 1) -> bool:
    return f"refs/heads/agent/issue-{n}" in git(BARE, "for-each-ref", "--format=%(refname)")


def clean() -> bool:
    unchanged = BEFORE == (git(REPO, "rev-parse", "HEAD"), git(REPO, "branch", "--show-current"))
    worktrees = git(REPO, "worktree", "list", "--porcelain")
    return (unchanged and not git(REPO, "status", "--porcelain")
            and BASES == git(BARE, "show-ref", "--heads", "main", "next")
            and worktrees == WORKTREES
            and all(not Path(r["cwd"]).parent.exists() for r in rows("claude")))


try:
    FAKEBIN.mkdir()
    for name, body in (("gh", FAKE_GH), ("claude", FAKE_CLAUDE)):
        path = FAKEBIN / name
        path.write_text(body)
        path.chmod(0o755)
    git(TMP, "init", "-q", "-b", "main", str(SEED))
    (SEED / "work.txt").write_text("acme baseline\n")
    git(SEED, "add", ".")
    git(SEED, "commit", "-qm", "Acme baseline")
    git(SEED, "checkout", "-qb", "next")
    (SEED / "scripts").mkdir()
    gate = SEED / "scripts/gate.sh"
    gate.write_text(GATE)
    gate.chmod(0o755)
    git(SEED, "add", ".")
    git(SEED, "commit", "-qm", "Acme gate on next")
    git(SEED, "checkout", "-q", "main")

    setup("nothing-to-do", issues=[])
    p = tick()
    check("nothing-to-do", p.returncode == 0 and "nothing to do" in p.stdout
          and cost() == 0 and not rows("claude") and not TRIES.exists() and clean(), p.stderr)

    setup("happy-path", issues=[issue(2), issue(1)])
    p = tick()
    agents, prs = rows("claude"), calls("pr", "create")
    check("happy-path", p.returncode == 0 and len(agents) == 1 and len(prs) == 1
          and Path(agents[0]["cwd"]) != REPO and not Path(agents[0]["cwd"]).is_relative_to(REPO)
          and agents[0]["branch"] == "agent/issue-1"
          and agents[0]["start"] == git(BARE, "rev-parse", "next")
          and agents[0]["tries"] == {"1": 1} and pushed() and not pushed(2)
          and prs[0][prs[0].index("--base") + 1] == "next"
          and prs[0][prs[0].index("--head") + 1] == "agent/issue-1"
          and prs[0][prs[0].index("--title") + 1] == "Fix acme issue 1"
          and prs[0][prs[0].index("--body") + 1] == "Fixes #1\n\nFixed the acme issue."
          and BEFORE[1] == "main" and clean() and cost() == 0.25, p.stderr)

    setup("gate-fails")
    p = tick(gate="scripts/gate.sh", TEST_GATE_FAIL="1")
    comments = calls("issue", "comment")
    check("gate-fails", p.returncode == 0 and len(comments) == 1 and rows("gate")
          and "gate line 49" in comments[0][-1] and "gate line 9\n" not in comments[0][-1]
          and not pushed() and not calls("pr", "create") and clean() and cost() == 0.25, p.stderr)

    setup("gate-passes")
    p = tick(gate="scripts/gate.sh")
    agents, gates = rows("claude"), rows("gate")
    check("gate-passes", p.returncode == 0 and len(gates) == 1 and len(agents) == 1
          and gates[0]["cwd"] == agents[0]["cwd"]
          and len(gates[0]["argv"]) == 1
          and Path(gates[0]["argv"][0]).resolve() == Path(agents[0]["cwd"]) / "scripts/gate.sh"
          and pushed() and calls("pr", "create") and clean() and cost() == 0.25, p.stderr)
    allowed = agents[0]["argv"][agents[0]["argv"].index("--allowedTools") + 1] if agents else ""
    check("agent-tools", "Bash(scripts/gate.sh:*)" in allowed
          and "Bash(git push" not in allowed and "Bash(gh pr" not in allowed
          and "Bash(git:*)" not in allowed and "Bash(gh:*)" not in allowed, allowed)

    for mode in ("edit-gate", "edit-gate-dirty"):
        setup(f"gate-{mode}")
        p = tick(mode=mode, gate="scripts/gate.sh")
        comments = calls("issue", "comment")
        check(f"gate-{mode}-refused", p.returncode == 0 and len(comments) == 1
              and "edits the gate" in comments[0][-1] and not rows("gate") and not pushed()
              and not calls("pr", "create") and clean() and cost() == 0.25, p.stderr)

    setup("no-commit")
    p = tick(mode="nothing", gate="scripts/gate.sh")
    comments = calls("issue", "comment")
    check("no-commit", p.returncode == 0 and len(comments) == 1
          and comments[0][-1].startswith("The worker made no change for this issue.")
          and "Cannot fix the acme issue." in comments[0][-1] and not pushed()
          and not calls("pr", "create") and not rows("gate") and clean() and cost() == 0.25, p.stderr)

    setup("tries-cap", issues=[issue(1), issue(2)])
    TRIES.write_text(json.dumps({"1": 2, "2": 1}))
    p = tick(mode="nothing")
    check("tries-updated-in-common-dir", p.returncode == 0
          and json.loads(TRIES.read_text()) == {"1": 2, "2": 2}
          and rows("claude")[0]["tries"] == {"1": 2, "2": 2}
          and rows("claude")[0]["branch"] == "agent/issue-2" and clean(), p.stderr)
    count = len(rows("claude"))
    p = tick()
    check("tries-cap-respected", p.returncode == 0 and cost() == 0 and len(rows("claude")) == count
          and json.loads(TRIES.read_text()) == {"1": 2, "2": 2} and clean(), p.stderr)

    setup("linked-checkout")
    linked = REPO.parent / "linked"
    git(REPO, "worktree", "add", "-b", "acme-checkout", str(linked), "main")
    REPO = linked
    BEFORE = (git(REPO, "rev-parse", "HEAD"), git(REPO, "branch", "--show-current"))
    WORKTREES = git(REPO, "worktree", "list", "--porcelain")
    p = tick(mode="nothing")
    check("linked-checkout-common-dir", p.returncode == 0 and (REPO / ".git").is_file()
          and json.loads(TRIES.read_text()) == {"1": 1} and clean(), p.stderr)

    setup("unlisted-author", issues=[issue(author="acme-outsider")])
    p = tick()
    check("unlisted-author-ignored", p.returncode == 0 and cost() == 0 and not rows("claude")
          and not pushed() and clean(), p.stderr)

    setup("open-pr", prs=[{"headRefName": "agent/issue-1", "body": "Fixes #1"}])
    p = tick()
    check("open-pr-skipped", p.returncode == 0 and cost() == 0 and not rows("claude")
          and not pushed() and clean(), p.stderr)

    for mode in ("badjson", "crash", "is_error"):
        setup(f"claude-{mode}")
        p = tick(mode=mode)
        check(f"claude-{mode}", p.returncode == 1 and bool(rows("claude")) and clean()
              and not pushed() and not calls("pr", "create")
              and (cost() == 0.25 if mode == "is_error" else not COST.exists())
              and (mode == "is_error" or "acme claude failed" in p.stderr), p.stderr)

    for name, value in (("missing", None), ("empty", "")):
        setup(f"base-{name}")
        env = {**GENV, "HARNESS_POLICY": json.dumps(POLICY), "HARNESS_COST_FILE": str(COST)}
        env.pop("HARNESS_BASE_BRANCH", None)
        if value is not None:
            env["HARNESS_BASE_BRANCH"] = value
        p = subprocess.run(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")],
                           cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
        check(f"base-{name}-refused", p.returncode == 1 and "HARNESS_BASE_BRANCH" in p.stderr
              and not COST.exists() and not TRIES.exists() and clean(), p.stderr)

    for name, gate in (("absolute", "/tmp/gate"), ("parent", "scripts/../gate"),
                       ("option", "-gate"), ("space", "scripts/my gate")):
        setup(f"gate-{name}")
        p = tick(gate=gate)
        check(f"gate-{name}-refused", p.returncode == 1 and "gate" in p.stderr
              and not rows("claude") and not TRIES.exists() and clean(), p.stderr)

    # watch-tick's timeout: TERM to the whole process group, as kill_group does.
    setup("sigterm")
    proc = subprocess.Popen(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")],
                            cwd=REPO, env=tick_env("hang"), start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 60
    while not rows("claude") and time.monotonic() < deadline:
        time.sleep(0.2)
    os.killpg(proc.pid, 15)
    try:
        code = proc.wait(timeout=10)  # watch-tick's grace before KILL
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, 9)
        code = None
    check("sigterm-cleanup", bool(rows("claude")) and code not in (0, None)
          and not COST.exists() and not pushed() and clean(), f"exit {code}")

    setup("push-fails")
    hook = BARE / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho 'acme push refused' >&2\nexit 1\n")
    hook.chmod(0o755)
    p = tick()
    check("push-fails", p.returncode == 1 and not pushed() and not calls("pr", "create")
          and cost() == 0.25 and clean(), p.stderr)

    setup("pr-fails")
    p = tick(TEST_PR_FAIL="1")
    check("pr-fails", p.returncode == 1 and pushed() and calls("pr", "create")
          and cost() == 0.25 and clean(), p.stderr)
except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
    check("fixture-or-worker", False, str(exc))
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-worker: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
