#!/usr/bin/env python3
"""`bin/agent-worker`: pick, isolate, commit, gate, publish and clean up.

Real local git remotes, fake gh and claude: no network or agent required.
Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv or git is unavailable.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
sys.path.insert(0, str(TARGET / "lib"))
import run_record  # noqa: E402
REAL_GIT = shutil.which("git")
if any(shutil.which(t) is None for t in ("uv", "git")):
    print("org-watch-worker: uv or git not on PATH")
    sys.exit(77)

FAILS: list[str] = []
# "K/N" runs only every Nth case, from K (0 to N-1). evals/checks.yaml has one check for each K,
# because all cases together are too slow for one check. worker_shards.py looks for a missing K.
# WORKER_CHECK_ONLY: a regular expression; runs only the cases whose name matches.
ONLY = os.environ.get("WORKER_CHECK_ONLY", "")
# A file with more cases, named land-*: then only those run. See org_watch_landing.py.
EXTRA = os.environ.get("WORKER_CHECK_EXTRA", "")
SHARD, SHARDS = (int(x) for x in os.environ.get("WORKER_CHECK_SHARD", "0/1").split("/"))
if not 0 <= SHARD < SHARDS:
    sys.exit("org-watch-worker: bad WORKER_CHECK_SHARD")
CASES: list[str] = []  # all of them, also those of another shard
RAN = 0
TMP = Path(tempfile.mkdtemp()).resolve()
FAKEBIN, SEED = TMP / "fakebin", TMP / "seed"
OUT = TMP  # setup() sets it for each case; a case with no setup() has no records.
GENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
GENV.pop("CARGO_TARGET_DIR", None)
GENV.pop("HARNESS_BUILD_CACHE_DIR", None)
GENV.pop("HARNESS_WORKER_RESOLVE_CONFLICTS", None)
GENV.pop("HARNESS_AUTO_MERGE", None)
GENV.pop("HARNESS_ROUND_LIMITS", None)
GENV.pop("HARNESS_GATE_SLOTS", None)
GENV.pop("HARNESS_GATE_SLOTS_DIR", None)
GENV.pop("HARNESS_WORKER_DEADLINE", None)
GENV.pop("AGENT_WORKER_CLAUDE_TIMEOUT", None)
GENV.pop("AGENT_WORKER_GATE_TIMEOUT", None)
GENV.pop("AGENT_WORKER_ROUND_CHECK", None)
GENV.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
            UV_CACHE_DIR=str(TMP / "uv-cache"),
            GIT_AUTHOR_NAME="acme", GIT_AUTHOR_EMAIL="acme@example.com",
            GIT_COMMITTER_NAME="acme", GIT_COMMITTER_EMAIL="acme@example.com")
WORKER_PYTHON = subprocess.run(["uv", "python", "find", ">=3.11"], env=GENV,
                               check=True, capture_output=True, text=True, timeout=30).stdout.strip()
POLICY = {"label": "agent-ready", "issue_authors": ["acme-maintainer"],
          "max_tries_per_issue": 2}

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
def phase_seen(tool):
    if os.environ.get("TEST_RUN_STATUS"):
        seen = json.loads(Path(os.environ["TEST_RUN_STATUS"]).read_text())
        with (Path(os.environ["OUT"]) / "phases.jsonl").open("a") as f:
            f.write(json.dumps({"tool": tool, **seen, "leak": "HARNESS_RUN_STATUS_FILE" in os.environ,
                                "cost_leak": "HARNESS_COST_FILE" in os.environ}) + "\n")
a = sys.argv[1:]
phase_seen("gh " + " ".join(a[:2]))
out = Path(os.environ["OUT"])
def opt(flag): return a[a.index(flag) + 1]
stdin = sys.stdin.read() if (not sys.stdin.isatty() or any(
    flag in a and opt(flag) == "-" for flag in ("--input", "--body-file"))) else ""
row = {"argv": a, "cwd": os.getcwd(), "stdin": stdin}
with (out / "gh.jsonl").open("a") as f:
    f.write(json.dumps(row) + "\n")
with (out / "events.jsonl").open("a") as f:
    f.write(json.dumps({"tool": "gh", **row}) + "\n")
fixture = json.loads((out / "fixture.json").read_text())
fresh = a[:2] == ["pr", "list"] and opt("--limit") == "5000" and "labels" not in opt("--json")  # the look before a decision to land
if fresh:
    (out / "fresh").write_text("")
# PRs that open after the tick's first list, or during a gate.
fixture["prs"] += fixture.get("late_prs", []) if (out / "fresh").exists() else []
fixture["prs"] += fixture.get("gate_prs", []) if (out / "gate.jsonl").exists() else []
fixture["prs"] += fixture.get("wait_prs", []) if fixture.get("checks_steps") == [] else []  # after the last step
if fresh and os.environ.get("TEST_FRESH") == "fail":
    print("net/http: TLS handshake timeout", file=sys.stderr)
    sys.exit(1)
if fresh and os.environ.get("TEST_FRESH") == "empty":
    sys.exit(0)
if a[:3] == ["api", "-X", "PUT"]:  # the merge: a real one, in the bare remote
    import re, subprocess
    assert os.environ.get("GH_TOKEN") == "acme-app-token"
    number = re.fullmatch(r"repos/\{owner\}/\{repo\}/pulls/(\d+)/merge", a[3])[1]
    assert "merge_method=merge" in a
    fail = os.environ.get("TEST_MERGE_FAIL")  # an HTTP code, for each call
    if fail:
        print(f"gh: no (HTTP {fail})", file=sys.stderr)
        sys.exit(1)
    head = next(x for x in a if x.startswith("sha=")).removeprefix("sha=")
    def g(*args):
        return subprocess.run([os.environ["TEST_REAL_GIT"], *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    made = json.loads((out / "created.json").read_text()) if (out / "created.json").exists() else {}
    known = next((p for p in fixture["prs"] if str(p["number"]) == number), made)
    into = known.get("baseRefName", "next")
    g("fetch", "-q", "origin", into)
    base = g("rev-parse", "FETCH_HEAD")
    sha = g("commit-tree", head + "^{tree}", "-p", base, "-p", head, "-m",
            f"Merge pull request #{number} from acme/{known.get('headRefName', 'agent/issue-1')}")
    g("push", "-q", "origin", f"{sha}:refs/heads/{into}")
    (out / "merged.json").write_text(json.dumps({"number": int(number), "sha": sha}))
    if os.environ.get("TEST_MERGE_LOST_ANSWER"):
        print("gh: bad gateway (HTTP 502)", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"sha": sha, "merged": True}))
    sys.exit(0)
if a[:1] == ["api"] and a[1].endswith("/pulls") and "/commits/" in a[1]:
    print(json.dumps([{"number": 1}]))
    sys.exit(0)
if a[:3] == ["api", "--paginate", "--slurp"]:  # the rules of a branch, the checks of a commit
    path = a[3].removeprefix("repos/{owner}/{repo}/")
    kind = "checks" if path.startswith("commits/") else "rules"
    code = os.environ.get(f"TEST_{kind.upper()}_FAIL", "")
    if code and not ("Upgrade" in code and path.startswith("branches/")):
        print(f"gh: {code}", file=sys.stderr)
        sys.exit(1)
    if path.split("/")[0] == os.environ.get("TEST_ONE_READ_FAIL"):  # "rules" or "branches": only that one
        print("gh: Server Error (HTTP 502)", file=sys.stderr)
        sys.exit(1)
    if path.startswith("commits/"):
        sha, what = path.split("/")[1:]
        mine = fixture.get("checks_sha") in (None, sha)
        if what.startswith("check-runs") and fixture.get("checks_steps"):  # one for each read
            fixture["checks"] = fixture["checks_steps"].pop(0)
            (out / "fixture.json").write_text(json.dumps(fixture))
            if fixture["checks"] == "502":
                print("gh: Server Error (HTTP 502)", file=sys.stderr)
                sys.exit(1)
        page = ({"check_runs": [{"id": -k, "name": n, "app": {"id": by}, "conclusion": end or None,
                                 "status": "completed" if end else "in_progress"}  # newest first
                                for k, (n, by, end) in enumerate(fixture.get("checks_of", {}).get(
                                    sha, fixture.get("checks", []))) if mine]}
                if what == "check-runs?per_page=100" else
                {"statuses": [{"context": n, "state": state} for n, state in fixture.get("posted", [])]})
    elif path == "rules/branches/next?per_page=100":
        page = [{"type": "deletion"}] + [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": n, **({"integration_id": by} if by else {})}
                                       for n, by in fixture.get("required", [])]}}] * bool(fixture.get("required"))
    else:
        assert path == "branches/next", path
        page = {"name": "next", "protection": {"enabled": False, "required_status_checks": {
            "enforcement_level": "off", "contexts": fixture.get("classic", []), "checks": []}}}
    print(json.dumps([page]))
    sys.exit(0)
if a[:1] == ["api"] and "--method" not in a and "-X" not in a:  # reads
    import re
    who = re.fullmatch(r"repos/\{owner\}/\{repo\}/collaborators/([\w-]+)/permission", a[1])
    if who:
        answer = fixture.get("access", {}).get(who[1], "none")
        if answer == "error":
            print("gh: Server Error (HTTP 502)", file=sys.stderr)
            sys.exit(1)
        print(json.dumps({"permission": answer}))
    elif a[1] == "user":
        print("acme-user")
    else:
        m = re.fullmatch(r"repos/\{owner\}/\{repo\}/issues/(\d+)/comments\?per_page=100", a[2])
        assert a[1] == "--paginate" and m and opt("--jq").startswith(".[] | {login: .user.login")
        if os.environ.get("TEST_COMMENTS_FAIL"):
            print("net/http: TLS handshake timeout", file=sys.stderr)
            sys.exit(1)
        for c in fixture.get("comments", {}).get(m[1], []):
            print(json.dumps(c, ensure_ascii=False))  # as jq does
    sys.exit(0)
if a[:3] == ["api", "--method", "POST"] and a[3].endswith("/labels"):
    sys.exit(0)
status = a[:1] in (["label"], ["api"]) or a[:2] == ["issue", "edit"]
if status and os.environ.get("TEST_STATUS_HANG") == "1":
    time.sleep(30)
if status and os.environ.get("TEST_STATUS_FAIL") == "1":
    sys.exit(1)
if a[:1] == ["api"] and os.environ.get("TEST_API_FAIL") == "1":
    sys.exit(1)
statuses = a[:3] == ["api", "-X", "POST"] and a[3].startswith("repos/{owner}/{repo}/statuses/")
if statuses and os.environ.get("TEST_COMMIT_STATUS_FAIL"):
    print("gh: Resource not accessible by integration (HTTP 403)", file=sys.stderr)
    sys.exit(1)
if a[:2] == ["issue", "edit"] and "--remove-label" in a and "agent:running" in opt("--remove-label"):
    time.sleep(float(os.environ.get("TEST_SLOW_FINAL_LABEL", "0")))
    fail = os.environ.get("TEST_FINAL_LABEL_FAIL")
    marker = out / "final-label-failed"
    if fail == "always" or (fail == "once" and not marker.exists()):
        marker.touch()
        sys.exit(1)
    if os.environ.get("TEST_TERM_FINISH"):
        import signal
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(0.1)
        os.kill(os.getppid(), signal.SIGTERM)
select = os.environ.get("TEST_SELECT", "")  # "<fail|hang>-<issue|pr>", while it picks an issue
if select and a[:2] == [select.split("-")[1], "list"] and "agent:running" not in a:
    if select.startswith("hang"):
        time.sleep(30)
    print("net/http: TLS handshake timeout", file=sys.stderr)
    sys.exit(1)
if a[:2] in (["issue", "list"], ["pr", "list"]):
    limit = "1" if "--head" in a else "1000"
    if "--head" in a and opt("--state") == "all" and "isCrossRepository" in opt("--json"):
        limit = "100"
    if "--state" in a and opt("--state") == "merged":
        limit = "10" if "--head" in a else "100"
    if a[:2] == ["issue", "list"] and opt("--label") == "agent:running":
        limit = "100"
    if a[:2] == ["pr", "list"] and "--base" in a and opt("--state") == "open":
        limit = "100" if "--head" in a else "1"
    if a[:2] == ["pr", "list"] and "--head" not in a and "--base" not in a and opt("--state") == "open" and (
            fresh or opt("--limit") == "5000"):
        limit = "5000"  # with rounds on
    if "--limit" not in a or opt("--limit") != limit:
        sys.exit(2)
if a[:2] == ["label", "list"]:
    assert opt("--limit") == "200" and opt("--json") == "name"
    print(json.dumps(fixture.get("labels", [])))
elif a[:2] in (["label", "create"], ["issue", "edit"]):
    pass
elif statuses:
    print(json.dumps({"state": "success"}))
elif a[:1] == ["api"]:
    assert opt("--input") == "-"
    method = opt("--method")
    import re
    pattern = (r"repos/\{owner\}/\{repo\}/issues/\d+/comments" if method == "POST"
               else r"repos/\{owner\}/\{repo\}/issues/comments/\d+")
    assert method in ("POST", "PATCH") and any(re.fullmatch(pattern, arg) for arg in a)
    assert isinstance(json.loads(stdin)["body"], str)
    body = json.loads(stdin)["body"]
    if os.environ.get("TEST_QUEUED_FAIL") and body.startswith("**Agent worker** — queued"):
        sys.exit(1)
    if method == "PATCH" and "agent working" in body and "1 commits" in body and "worker terminated" not in body:
        time.sleep(float(os.environ.get("TEST_SLOW_PATCH", "0")))
    if os.environ.get("TEST_COMMENT_FAIL") and "a person must" in body:
        if os.environ["TEST_COMMENT_FAIL"] == "lost":  # it is made, but the answer does not come
            n = re.search(r"issues/(\d+)/", a[3])[1]
            said = {"login": "acme-worker[bot]", "type": "Bot", "at": "2026-02-01T00:00:00Z", "body": body}
            fixture["comments"] = {**fixture.get("comments", {}), n: [*fixture.get("comments", {}).get(n, []), said]}
            (out / "fixture.json").write_text(json.dumps(fixture))
        sys.exit(1)
    print(json.dumps({"id": 99} if method == "POST" else {}))
elif a[:2] == ["issue", "list"] and opt("--label") == "agent:running":
    assert opt("--state") == "all" and opt("--json") == "number"
    print(json.dumps(fixture.get("running", [])))
elif a[:2] == ["issue", "list"]:
    assert opt("--state") == "open" and opt("--label") == "agent-ready"
    print(json.dumps([i for i in fixture["issues"] if i["author"] == opt("--author")]))
elif a[:2] == ["pr", "list"] and opt("--state") == "merged":
    if os.environ.get("TEST_MERGED_FAIL"):
        sys.exit(1)
    race = os.environ.get("TEST_RACE_PUSH")
    if race and "--head" in a and opt("--head") == race and not (out / "raced").exists():
        # Another lane pushes the branch after this run's snapshot, before its claim.
        (out / "raced").write_text("")
        import subprocess
        subprocess.run([os.environ["TEST_REAL_GIT"], "push", "-q", "origin",
                        f"origin/next:refs/heads/{race}"], check=True, capture_output=True)
    found = [p for p in fixture.get("merged", []) + (fixture.get("old_merged", []) if "--head" in a else [])
             if ("--head" not in a or p["headRefName"] == opt("--head"))
             and ("--base" not in a or p["baseRefName"] == opt("--base"))]
    print(json.dumps(found))
elif a[:2] == ["issue", "view"]:
    if opt("--json") == "state":  # the issue of an alert
        if os.environ.get("TEST_ALERT_VIEW_FAIL"):
            print(os.environ["TEST_ALERT_VIEW_FAIL"], file=sys.stderr)
            sys.exit(1)
        print(json.dumps(fixture.get("states", {}).get(a[2], {"state": "OPEN"})))
        sys.exit(0)
    if opt("--json") == "state,labels":
        now = next(i for i in fixture["issues"] if str(i["number"]) == a[2])
        print(json.dumps({"state": "OPEN", "labels": now["labels"], **fixture.get("issue_view", {})}))
        sys.exit(0)
    assert opt("--json") in ("state,stateReason", "state,closedAt")
    state = fixture.get("states", {}).get(a[2])
    if state is None:
        sys.exit(1)
    print(json.dumps(state))
elif a[:2] == ["issue", "close"]:
    assert opt("--reason") == "completed"
    if os.environ.get("TEST_CLOSE_FAIL"):
        sys.exit(1)
elif a[:2] == ["pr", "list"] and opt("--state") == "all" and "isCrossRepository" in opt("--json"):
    if os.environ.get("TEST_STALE_PR") == "error":
        sys.exit(1)
    found = [p for p in fixture["prs"] + fixture["closed"] + fixture["merged"]
             if p["headRefName"] == opt("--head")
             and ("--base" not in a or p["baseRefName"] == opt("--base"))]
    print("?" if os.environ.get("TEST_STALE_PR") == "bad-json" else json.dumps(found))
elif a[:2] == ["pr", "list"] and "--head" in a:
    assert opt("--state") in ("all", "open")
    found = fixture["prs"] + (fixture.get("closed", []) if opt("--state") == "all" else [])
    if (opt("--head").startswith("landing/") and (out / "created.json").exists()
            and fixture.get("view", {}).get("state") != "CLOSED"):
        found = [{"number": fixture.get("new_pr", 1), "labels": [], "isCrossRepository": False,
                  **json.loads((out / "created.json").read_text())}]
    print(json.dumps([p for p in found if p["headRefName"] == opt("--head")
                      and ("--base" not in a or p["baseRefName"] == opt("--base"))]))
elif a[:2] == ["pr", "list"] and "--base" in a:
    print(json.dumps([p for p in fixture["prs"] if p["baseRefName"] == opt("--base")]))
elif a[:2] == ["pr", "list"]:
    assert opt("--state") == "open"
    print(json.dumps(fixture["prs"][:int(opt("--limit"))]))
elif a[:2] == ["pr", "view"]:
    # The head is the real one; a view of a pushed branch must not be a stale fixture.
    import subprocess
    if os.environ.get("TEST_VIEW_FAIL"):
        sys.exit(1)
    new = {"number": 1, "state": "OPEN", "isDraft": False, "mergeable": "UNKNOWN",  # just created
           "baseRefName": "next", "headRefName": "agent/issue-1", "isCrossRepository": False}
    if (out / "created.json").exists():
        new.update(json.loads((out / "created.json").read_text()))
    gone = [{"state": "CLOSED", **p} for p in fixture.get("closed", [])]
    pr = dict(next((p for p in fixture["prs"] + gone if str(p["number"]) == a[2]), new))
    pr = {**pr, "labels": pr.get("labels", []), "latestReviews": pr.get("latestReviews", [])}
    ref = "refs/heads/" + pr["headRefName"]
    real = os.environ["TEST_REAL_GIT"]
    pr["headRefOid"] = subprocess.run([real, "ls-remote", "origin", ref], check=True,
                                      capture_output=True, text=True).stdout.split()[0]
    pr["headRefOid"] = pr.pop("merged_head", pr["headRefOid"])  # The branch can have newer work.
    pr.update(fixture.get("view", {}))
    if (out / "gate.jsonl").exists():
        pr.update(fixture.get("view_after_gate", {}))
    ran = (out / "claude.jsonl").exists()
    if ran and os.environ.get("TEST_PR_MERGED"):
        pr["state"] = "MERGED"
    if (out / "merged.json").exists():
        pr.update(state="MERGED", mergeCommit={"oid": json.loads((out / "merged.json").read_text())["sha"]})
    print(json.dumps(pr))
    sys.stdout.flush()
    if ran and os.environ.get("TEST_RACE_VIEW") and not (out / "raced").exists():
        # A person pushes after the worker's last look and before its push.
        (out / "raced").write_text("")
        subprocess.run([real, "push", "-q", "origin", f"origin/person:{ref}"],
                       check=True, capture_output=True)
elif a[:2] == ["issue", "create"]:  # an alert
    print("https://example.com/acme/app/issues/77")
elif a[:2] == ["issue", "comment"]:
    print("commented")
elif a[:2] == ["pr", "create"]:
    if os.environ.get("TEST_PR_FAIL"):
        print("PR creation failed", file=sys.stderr)
        sys.exit(1)
    (out / "created.json").write_text(json.dumps({"baseRefName": opt("--base"), "headRefName": opt("--head")}))
    print(f"https://example.com/acme/app/pull/{fixture.get('new_pr', 1)}")
else:
    sys.exit(2)
with (out / "events.jsonl").open("a") as f:
    f.write(json.dumps({"tool": "gh-done", **row}) + "\n")
'''

FAKE_GIT = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
a = sys.argv[1:]
race = os.environ.get("TEST_RACE_DELETE")  # a person deletes this branch just before a push to it
if race and a[:1] == ["push"] and a[-1].endswith(f":refs/heads/{race}") and not a[-1].startswith(":"):
    import subprocess
    subprocess.run([os.environ["TEST_REAL_GIT"], "push", "-q", "origin", f":refs/heads/{race}"], check=True)
if a[:2] == ["worktree", "remove"]:
    out = Path(os.environ["OUT"])
    with (out / "events.jsonl").open("a") as f:
        f.write(json.dumps({"tool": "git-remove", "argv": a}) + "\n")
    time.sleep(float(os.environ.get("TEST_SLOW_REMOVE", "0")))
if a[:1] == ["fetch"] and os.environ.get("TEST_FETCH_FAIL"):  # before the last look at the checks
    if len(json.loads((Path(os.environ["OUT"]) / "fixture.json").read_text()).get("checks_steps", [])) == 1:
        sys.exit(1)
os.execv(os.environ["TEST_REAL_GIT"], [os.environ["TEST_REAL_GIT"], *a])
'''

# macOS's taskpolicy, also on Linux: writes down what it starts, then becomes that program.
FAKE_TASKPOLICY = r'''#!/bin/sh
[ "$1 $2" = "-c utility" ] || exit 64
shift 2
echo "$$ ${1##*/}" >> "$OUT/taskpolicy.txt"
exec "$@"
'''

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path
def phase_seen(tool):
    if os.environ.get("TEST_RUN_STATUS"):
        seen = json.loads(Path(os.environ["TEST_RUN_STATUS"]).read_text())
        with (Path(os.environ["OUT"]) / "phases.jsonl").open("a") as f:
            f.write(json.dumps({"tool": tool, **seen, "leak": "HARNESS_RUN_STATUS_FILE" in os.environ,
                                "cost_leak": "HARNESS_COST_FILE" in os.environ}) + "\n")
phase_seen("claude")
def git(*a):
    return subprocess.run(["git", *a], check=True, capture_output=True,
                          text=True, timeout=120).stdout.strip()
common = Path(git("rev-parse", "--git-common-dir")).resolve()
link = os.readlink("target") if os.path.islink("target") else None
if link:
    Path("target/claude-built").write_text("acme")
with (Path(os.environ["OUT"]) / "events.jsonl").open("a") as f:
    f.write(json.dumps({"tool": "claude", "branch": git("branch", "--show-current")}) + "\n")
with (Path(os.environ["OUT"]) / "claude.jsonl").open("a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                        "target_dir": os.environ.get("CARGO_TARGET_DIR"), "link": link,
                        "path": os.environ["PATH"],
                        "branch": git("branch", "--show-current"),
                        "start": git("rev-parse", "HEAD"),
                        "tries": json.loads((common / "agent-tries.json").read_text())}) + "\n")
mode = os.environ.get("TEST_MODE", "commit")
if mode == "usage-limit":
    print(json.dumps({"is_error": True, "total_cost_usd": 0,
                      "result": "You've hit your session limit · resets 3pm"}))
    sys.exit(1)
if mode == "usage-limit-text":
    print("Claude AI usage limit reached")
    sys.exit(1)
if mode == "hang-child":
    import time
    child = subprocess.Popen(["sleep", "300"])
    (Path(os.environ["OUT"]) / "grandchild.pid").write_text(str(child.pid))
    time.sleep(300)
if mode in ("badjson", "crash"):
    print("not JSON")
    print("acme claude failed", file=sys.stderr)
    sys.exit(3 if mode == "crash" else 0)
count = len((Path(os.environ["OUT"]) / "claude.jsonl").read_text().splitlines())
second = count > 1
if os.environ.get("TEST_CLAUDE_DELETES"):  # a person deletes this branch while the agent works
    git("push", "-q", "origin", ":refs/heads/" + os.environ["TEST_CLAUDE_DELETES"])
if mode in ("edit-gate", "edit-gate-dirty"):
    g = Path("scripts/gate.sh")
    g.write_text(g.read_text() + "# loosened\n")
    if mode == "edit-gate":
        git("add", "scripts/gate.sh")
        git("commit", "-qm", "Loosen the acme gate")
if mode in ("commit", "commit-dirty", "edit-gate-dirty", "leak-commit", "slow-commit",
            "slower-commit", "red-fix"):
    Path("work.txt").write_text("acme red work\n" if mode == "red-fix" else "fixed the acme issue\n")
    if mode == "red-fix" and second:
        Path("work.txt").write_text("acme work, fixed\n")
    elif mode == "commit" and second:  # each fix is a real change
        Path("work.txt").write_text(f"fixed the acme issue\nagent {count}\n")
    git("add", "work.txt")
    git("commit", "-qm", "Fix the acme issue", "--allow-empty")
if mode == "empty-fix":
    git("commit", "-qm", "Acme says it is fixed", "--allow-empty")
if mode == "amend":
    git("commit", "--amend", "-qm", "Acme history, changed")
if mode == "own-gate-hang":  # as Claude Code: a shell in its own process group
    gate = subprocess.Popen(["/bin/sh", "-c", f"eval {os.environ.get('TEST_OWN', 'scripts/gate.sh')}; exit $?"], start_new_session=True)
    code = gate.wait(timeout=60)
    (Path(os.environ["OUT"]) / "own-gate.json").write_text(json.dumps(code))
if mode.startswith("resolve") and second:  # after a red gate
    if mode == "resolve-fix-crash":
        print("not JSON")
        sys.exit(3)
    if mode == "resolve-fix":
        Path("work.txt").write_text("acme base and PR, fixed\n")
        git("commit", "-qam", "Fix the acme merge")
elif mode.startswith("resolve"):
    text = Path("work.txt").read_text()
    assert "<<<<<<< HEAD" in text and git("rev-parse", "MERGE_HEAD")
    if mode == "resolve-drop":
        git("merge", "--abort")
    if mode != "resolve-markers":
        Path("work.txt").write_text("acme base and PR\n")
    if mode.startswith("resolve-fix"):
        Path("work.txt").write_text("acme red merge\n")
    if mode == "resolve-edit-gate":
        g = Path("scripts/gate.sh")
        g.write_text(g.read_text() + "# loosened\n")
    git("add", "-A")
    git("commit", "-qm", "Drop") if mode == "resolve-drop" else git("commit", "-q", "--no-edit")
if mode == "resolve-race":
    git("push", "-q", "origin", "origin/person:refs/heads/agent/issue-1")
if mode in ("resolve-slow", "resolve-slower"):
    time.sleep(4 if mode == "resolve-slow" else 20)
if mode == "commit-dirty":
    Path("extra.txt").write_text("acme uncommitted file\n")
if mode in ("slow-commit", "slower-commit"):
    time.sleep(4 if mode == "slow-commit" else 20)
with (Path(os.environ["OUT"]) / "events.jsonl").open("a") as f:
    f.write(json.dumps({"tool": "claude-finished"}) + "\n")
message = "Fixed the acme issue." if mode in ("commit", "slow-commit") else "Cannot fix the acme issue."
if mode in ("leak", "leak-commit"):
    message = ("ghs_" + "A" * 36 + " "
               + os.environ["TEST_SECRET"]
               + " @acme-maintainer")
# modelUsage has every model, the subagents' too. usage has only the last part of the session.
def used(n):
    return {"inputTokens": n, "outputTokens": 10 * n, "cacheReadInputTokens": 100 * n,
            "cacheCreationInputTokens": 1000 * n, "costUSD": 0.1}
usage = {"none": {}, "bad": {"modelUsage": {"acme-large-1": {**used(1), "outputTokens": "many"}}}}.get(
    os.environ.get("TEST_USAGE"), {"modelUsage": {"acme-large-1": used(1), "acme-small-1": used(2)}})
print(json.dumps({"is_error": mode == "is_error", "total_cost_usd": 0.25,
                  "usage": {"input_tokens": 7, "output_tokens": 7}, **usage, "result": message}))
'''

GATE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
def phase_seen(tool):
    if os.environ.get("TEST_RUN_STATUS"):
        seen = json.loads(Path(os.environ["TEST_RUN_STATUS"]).read_text())
        with (Path(os.environ["OUT"]) / "phases.jsonl").open("a") as f:
            f.write(json.dumps({"tool": tool, **seen, "leak": "HARNESS_RUN_STATUS_FILE" in os.environ,
                                "cost_leak": "HARNESS_COST_FILE" in os.environ}) + "\n")
phase_seen("gate")
def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=120)
link = os.readlink("target") if os.path.islink("target") else None
if link:
    Path("target/gate-built").write_text("acme")
with (Path(os.environ["OUT"]) / f"{Path(sys.argv[0]).stem}.jsonl").open("a") as f:
    f.write(json.dumps({"argv": sys.argv, "cwd": os.getcwd(), "env_keys": list(os.environ),
                        "target_dir": os.environ.get("CARGO_TARGET_DIR"), "link": link,
                        "env": {k: v for k, v in os.environ.items()
                                if k.startswith("GIT_CONFIG_") or k == "PATH"},
                        "helpers": git("config", "--get-all", "credential.helper").stdout,
                        "status": git("status", "--porcelain").stdout,
                        "pr_open": (Path(os.environ["OUT"]) / "created.json").exists(),
                        "head": git("rev-parse", "HEAD").stdout.strip()}) + "\n")
runs = len((Path(os.environ["OUT"]) / f"{Path(sys.argv[0]).stem}.jsonl").read_text().splitlines())
first = runs == 1
person = os.environ.get("TEST_GATE_PERSON")  # what a person does to round/one during the gate
if person == "merge":
    git("push", "-q", "origin", "origin/round/one:refs/heads/next").check_returncode()
elif person == "squash":  # and the branch is deleted
    new = git("commit-tree", "origin/round/one^{tree}", "-p", "origin/next", "-m", "Squashed").stdout.strip()
    git("push", "-q", "origin", f"{new}:refs/heads/next", ":refs/heads/round/one").check_returncode()
elif person == "land":  # another change lands in the base
    new = git("commit-tree", "origin/next^{tree}", "-p", "origin/next", "-m", "Acme base fix").stdout.strip()
    git("push", "-q", "origin", f"{new}:refs/heads/next").check_returncode()
elif person == "late":  # a worker PR merges into round/one
    side = ["-p", os.environ["TEST_LATE_SIDE"]] if os.environ.get("TEST_LATE_SIDE") else []  # the PR's head
    new = git("commit-tree", os.environ["TEST_LATE_TREE"], "-p", "origin/round/one", *side, "-m",
              "Merge pull request #8 from acme/agent/issue-8").stdout.strip()
    if os.environ.get("TEST_LATE_THEN") and first:  # and a person puts one file back
        new = git("commit-tree", os.environ["TEST_LATE_THEN"], "-p", new, "-m", "Put a file back").stdout.strip()
    git("push", "-q", "origin", f"{new}:refs/heads/round/one").check_returncode()
elif person == "reset" and first:  # other history on round/one
    new = git("commit-tree", "origin/round/one^{tree}", "-p", "origin/next", "-m",
              "Merge pull request #7 from acme/agent/issue-7").stdout.strip()
    git("push", "-q", "--force", "origin", f"{new}:refs/heads/round/one").check_returncode()
elif person == "hold" and first:  # a person opens the round's PR, and holds it
    fixture = Path(os.environ["OUT"]) / "fixture.json"
    fixture.write_text(json.dumps({**json.loads(fixture.read_text()), "prs": [{
        "number": 9, "state": "OPEN", "headRefName": "round/one", "baseRefName": "next", "isDraft": False,
        "isCrossRepository": False, "mergeable": "MERGEABLE", "labels": [{"name": "agent:needs-human"}]}]}))
elif person == "change" or person == "change-once" and first:  # the base gets a new file
    git("fetch", "-q", "origin")
    blob = git("rev-parse", "origin/next:work.txt").stdout.strip()
    files = git("ls-tree", "origin/next").stdout + f"100644 blob {blob}\tperson{runs}.txt\n"
    tree = subprocess.run(["git", "mktree"], input=files, capture_output=True, text=True).stdout.strip()
    new = git("commit-tree", tree, "-p", "origin/next", "-m", "Acme person").stdout.strip()
    git("push", "-q", "origin", f"{new}:refs/heads/next").check_returncode()
elif person == "close":
    fixture = Path(os.environ["OUT"]) / "fixture.json"
    fixture.write_text(json.dumps({**json.loads(fixture.read_text()), "view": {"state": "CLOSED"}}))
if os.environ.get("TEST_GATE_LOG"):  # as a real gate: its tests' output, and what a bad PR could add
    Path("out").mkdir(exist_ok=True)
    Path("out/gate-test.log").write_text("x" * 1_100_000 + "\nacme test 7 failed ghp_" + "A" * 36 + "\n")
    Path("out/evil.log").symlink_to(Path(os.environ["OUT"]) / "token")
    print("gate starts", flush=True)
if os.environ.get("TEST_GATE_HANG") == "1" or os.environ.get("TEST_GATE_HANG") and first:
    import time
    child = subprocess.Popen(["sleep", "300"])
    (Path(os.environ["OUT"]) / "grandchild.pid").write_text(str(child.pid))
    time.sleep(300)
if os.environ.get("TEST_GATE_DIRTY"):
    Path("work.txt").write_text("acme gate changed the tree\n")
    if os.environ["TEST_GATE_DIRTY"] == "commit":
        git("add", "work.txt").check_returncode()
        git("commit", "-qm", "Acme gate commit").check_returncode()
for n in range(0 if os.environ.get("TEST_GATE_SILENT") else 50):
    print(f"gate line {n}", file=sys.stderr)
bad = os.environ.get("TEST_GATE_FAIL_FILE", "").split("=")  # "file=text": fail on that content
if len(bad) == 2 and Path(bad[0]).exists() and bad[1] in Path(bad[0]).read_text():
    sys.exit(1)
for files in os.environ.get("TEST_GATE_BAD", "").split():  # "a.txt+b.txt": red with all of these
    if Path(sys.argv[0]).stem == "gate" and all(Path(f).exists() for f in files.split("+")):
        print(f"cause: {files}")
        sys.exit(1)
if not os.environ.get("TEST_GATE_FAIL"):
    with (Path(os.environ["OUT"]) / f"{Path(sys.argv[0]).stem}-green.txt").open("a") as f:
        f.write(git("rev-parse", "HEAD^{tree}").stdout)
sys.exit(1 if os.environ.get("TEST_GATE_FAIL") else 0)
'''


# "job: result/reason" -> the cases that end so. A case that runs the worker more than once
# is in MORE_ENDS. Each other case still needs a result: see case().
ENDS = {name: [end] for end, names in {
    "None: no_work/idle": "nothing-to-do open-pr unlisted-author dep-cycle round-empty-no-gate",
    "None: no_work/lane_busy": "lock-busy",
    "None: no_work/misconfigured": "round-needs-auto-merge",
    "None: no_work/held": "round-held-alone",
    "None: infra_error/setup": "select-fails-issue select-fails-pr cost-file-missing gate-parent "
                               "check-parent lane-invalid error-not-expected",
    "None: infra_error/unknown_exit": "exit-not-recorded",
    "None: killed/stopped": "term-before-agent",
    "issue: pr_open/opened": "happy-path gate-passes check-red-then-fixed merge-off usage-none usage-bad",
    "issue: pr_open/recovered": "recover-pr-False",
    "issue: pr_open/merge_waits": "merge-new-pr-refused",
    "issue: pr_open/person_must_merge": "merge-new-pr-trusted",
    "issue: merged/merged": "merge-new-pr merge-lost-answer round-first-issue",
    "issue: gate_red/gate_failed": "gate-fails check-red-twice check-red-short-time round-check-red",
    "issue: needs_person/no_change": "no-commit",
    "issue: needs_person/gate_edited": "gate-edit-gate",
    "issue: needs_person/gate_changed_tree": "gate-changes-1 gate-changes-commit",
    "issue: needs_person/time_too_short": "deadline-too-short",
    "issue: agent_error/agent_failed": "claude-is_error merge-lock-busy",
    "issue: agent_error/agent_timeout": "claude-timeout",
    "issue: agent_error/unreadable_result": "claude-badjson claude-crash",
    "issue: infra_error/setup": "comments-fetch-fails",
    "issue: infra_error/error": "launch-fails",
    "issue: infra_error/push_failed": "push-fails",
    "issue: infra_error/pr_failed": "pr-fails recover-pr-True",
    "issue: infra_error/no_gate_time": "gate-no-time",
    "issue: no_slot/no_gate_slot": "gate-slot-starved-no-try",
    "issue: killed/stopped": "sigterm heartbeat-term-in-flight",
    "conflict: pr_open/conflicts_resolved": "conflict-resolved conflict-check merge-resolved-person",
    "conflict: merged/merged": "merge-resolved-recorded",
    "conflict: gate_red/gate_failed": "conflict-gate-fails conflict-red-short-time",
    "conflict: infra_error/gate_timeout": "conflict-gate-hangs",
    "conflict: needs_person/merge_unfinished": "conflict-no-commit",
    "conflict: needs_person/merge_rejected": "conflict-markers conflict-drop",
    "conflict: deferred/pr_changed": "conflict-merged-during conflict-race-agent conflict-race-push",
    "conflict: agent_error/unreadable_result": "conflict-no-cost conflict-fix-no-cost",
    "conflict: infra_error/push_failed": "conflict-push-refused",
    "merge: merged/merged": "merge-later-same-base merge-base-moved",
    "merge: pr_open/person_must_merge": "merge-trusted-path merge-workflow-path",
    "merge: gate_red/gate_failed": "merge-pr-broken",
    "merge: infra_error/merge_call_failed": "merge-no-answer",
    "merge: deferred/base_moved": "merge-base-moves-in-gate",
    "merge: deferred/pr_changed": "merge-in-gate-draft",
    "merge: deferred/person_took_it": "merge-in-gate-label merge-in-gate-review",
    "round: merged/merged": "round-fixed round-base-moved round-due-size",
    "round: gate_red/gate_failed": "round-pr-after-red-gates round-fix-nothing round-fix-empty-commit",
    "round: needs_person/round_conflict": "round-base-conflict",
    "round: needs_person/history_changed": "round-history-changed",
    "round: deferred/person_took_it": "round-person-merge-green round-person-squash-red round-person-close-red "
                                      "round-person-merge-stops-gate round-person-squash-stops-gate "
                                      "round-person-close-stops-gate",
    "round: deferred/merge_busy": "round-land-busy",
    "round: killed/stopped": "round-testing-label-term",
}.items() for name in names.split()}
MORE_ENDS = {
    "round-trusted-path": ["round: pr_open/person_must_merge"] + ["None: no_work/held"] * 2,
    "usage-limit": ["issue: deferred/usage_limit", "None: no_work/paused", "issue: pr_open/opened"],
    "merge-base-broken": ["merge: base_red/base_failed", "issue: agent_error/agent_failed"],
    "merge-tries-used": ["merge: infra_error/github_refused"] * 3,
    "round-merge-refused": ["round: infra_error/github_refused"] * 3,
    "round-push-refused": ["round: infra_error/push_failed"] * 3,
    "round-red": ["round: gate_red/gate_failed", "None: no_work/held", "round: merged/merged"],
    "round-gate-timeouts": ["round: infra_error/gate_timeout"] * 3,
    "round-red-on-old-base": ["round: deferred/base_moved", "round: merged/merged"],
    "merge-checks-new-pr": ["issue: pr_open/merge_waits", "merge: merged/merged"],
    "merge-checks-pending": ["merge: deferred/checks_pending", "issue: agent_error/agent_failed", "merge: merged/merged"],
    "merge-checks-failed": ["merge: needs_person/checks_failed"],
    "merge-checks-late": ["merge: deferred/checks_pending", "merge: needs_person/checks_late"],
    "round-checks-pending": ["round: deferred/checks_pending", "None: no_work/idle", "round: merged/merged"],
    "round-checks-failed": ["round: needs_person/checks_failed", "round: merged/merged"],
    "round-checks-never-start": ["round: deferred/checks_pending", "round: needs_person/checks_late"],
    "round-checks-base-moved": ["round: deferred/checks_pending"] * 2 + ["round: merged/merged"],
    "round-checks-moved-in-wait": ["round: deferred/base_moved"],
    "round-checks-blocked-in-wait": ["round: deferred/person_took_it"],
    "round-checks-closed": ["round: deferred/checks_pending", "round: needs_person/pr_closed"],
    "rounds-base-moves-in-gate": ["round: deferred/base_moved", "round: merged/merged"],
}


def check(name: str, cond: object, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class OtherShard(Exception):
    pass


# The records of this case's runs (class Did), in order.
WORKS: list[dict] = []
BAD_WORKS: list[str] = []


# How many runs of a case put the needs-human label on their issue or PR.
ASKED = {"needs-human-gate-last-try": 1, "needs-human-no-change": 1, "no-needs-human-first-try": 0,
         "merge-tries-used": 1, "round-red": 1, "round-gate-timeouts": 1, "round-trusted-path": 1, "round-fixed": 0}


def take_works() -> None:
    """Read the status file of each run that ended. No run may leave without a result."""
    for path in sorted(OUT.glob("status-*.json")):
        work, problems = run_record.load(path, time.time(), 1e6)
        path.unlink()
        WORKS.append(work)
        BAD_WORKS.extend(problems)


def ends() -> list[str]:
    return [f"{w.get('job')}: {w['result']}/{w['reason']}" for w in WORKS]


@contextmanager
def case(name: str):
    """An unexpected result fails this case, without hiding later cases."""
    CASES.append(name)
    WORKS.clear()
    BAD_WORKS.clear()
    try:
        yield
        take_works()
        if WORKS or name in ENDS or name in MORE_ENDS:
            good = not BAD_WORKS and ends() == (MORE_ENDS.get(name) or ENDS.get(name, ends()))
            check(f"{name}-record", good, f"{ends()} {BAD_WORKS}")
        if name in ASKED:
            check(f"{name}-asked", sum(w["asked"] for w in WORKS) == ASKED[name], str(WORKS))
    except OtherShard:
        pass
    except Exception as exc:
        check(name, False, f"{type(exc).__name__}: {exc}")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GENV, check=True,
                          capture_output=True, text=True, timeout=120).stdout.strip()


def issue(n: int = 1, author: str = "acme-maintainer", labels: tuple = (),
          body: str = "") -> dict:
    return {"number": n, "title": f"Fix acme issue {n}", "author": author,
            "createdAt": f"2026-01-{n:02d}T00:00:00Z", "body": body,
            "labels": [{"name": label} for label in labels]}


def setup(name: str, issues: list | None = None, prs: list | None = None,
          closed: list | None = None, labels: list | None = None,
          running: list | None = None, merged: list | None = None,
          states: dict | None = None) -> None:
    global REPO, BARE, OUT, COST, TRIES, BEFORE, BASES, WORKTREES, RAN
    if ((len(CASES) - 1) % SHARDS != SHARD or not re.search(ONLY, name)
            or name.startswith("land-") != bool(EXTRA)):
        raise OtherShard  # case() ends the case here, before it does any work
    RAN += 1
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
                                                "prs": prs or [], "closed": closed or [],
                                                "labels": labels or [], "running": running or [],
                                                "merged": merged or [], "states": states or {}}))


def tick_env(mode: str = "commit", gate: str = "", quick: str = "", **extra: str) -> dict:
    """quick: the policy's worker.check."""
    policy = dict(POLICY)
    if gate or quick:
        policy["worker"] = {"kind": "standard", "gate": gate, **({"check": quick} if quick else {})}
    return {**GENV, "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "OUT": str(OUT),
           "HARNESS_UNATTENDED": "1", "HARNESS_POLICY": json.dumps(policy),
           "HARNESS_COST_FILE": str(COST), "HARNESS_BASE_BRANCH": "next",
           "HARNESS_RUN_STATUS_FILE": str(OUT / f"status-{extra.get('HARNESS_WORKER_LANE', '0')}.json"),
           "HARNESS_WORKER_AUTH_FILE": str(OUT / "token"), "GH_TOKEN": "acme-token",
           "GITHUB_TOKEN": "acme-token", "GH_CONFIG_DIR": str(OUT / "gh-config"),
           "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "credential.helper",
           "GIT_CONFIG_VALUE_0": "", "GIT_CONFIG_KEY_1": "credential.helper",
           "GIT_CONFIG_VALUE_1": "harness-worker", "GIT_CONFIG_KEY_2": "core.askPass",
           "GIT_CONFIG_VALUE_2": "/usr/bin/false",
           "TEST_MODE": mode, "TEST_REAL_GIT": REAL_GIT, **extra}


def tick(mode: str = "commit", gate: str = "", **extra: str) -> subprocess.CompletedProcess:
    env = tick_env(mode, gate, **extra)
    p = subprocess.run(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    take_works()
    return p


def agent_tools() -> list[tuple[bool, bool]]:
    """(may run the gate, may run the check) for each agent of the case."""
    allowed = [option(r["argv"], "--allowedTools") for r in rows("claude")]
    return [("Bash(scripts/gate.sh:*)" in a, "Bash(scripts/check.sh:*)" in a) for a in allowed]


def rows(tool: str) -> list[dict]:
    path = OUT / f"{tool}.jsonl"
    return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []


def calls(*args: str) -> list[list[str]]:
    return [r["argv"] for r in rows("gh") if r["argv"][:len(args)] == list(args)]


def api_writes() -> list[list[str]]:
    return [a for a in calls("api") if "--method" in a or "-X" in a]


def option(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def api_rows(method: str) -> list[dict]:
    return [r for r in rows("gh") if r["argv"][:1] == ["api"]
            and option(r["argv"], "--method") == method]


def posts() -> list[str]:
    return [json.loads(r["stdin"])["body"] for r in api_rows("POST")
            if not r["argv"][3].endswith("/labels")]


def patches() -> list[str]:
    return [json.loads(r["stdin"])["body"] for r in api_rows("PATCH")]


def commit_statuses() -> list[dict]:
    """Commit status POSTs, as {"sha": ..., field: value, ...}."""
    found = []
    for r in rows("gh"):
        a = r["argv"]
        if a[:3] == ["api", "-X", "POST"] and "/statuses/" in a[3]:
            fields = dict(a[i + 1].split("=", 1) for i, arg in enumerate(a) if arg == "-f")
            found.append({"sha": a[3].rsplit("/", 1)[1], "path": a[3], "cwd": r["cwd"], **fields})
    return found


def status_before_pr() -> bool:
    tools = [("status" if r["argv"][:3] == ["api", "-X", "POST"] else r["argv"][1])
             for r in rows("events") if r["tool"] == "gh"
             and (r["argv"][:3] == ["api", "-X", "POST"] or r["argv"][:2] == ["pr", "create"])]
    return tools == ["status", "create"]


def failure_comments() -> list[str]:
    return [body for body in posts() if not body.startswith("**Agent worker**")]


def edits() -> list[list[str]]:
    return calls("issue", "edit")


def labels(argv: list[str], flag: str) -> set[str]:
    return {label for i, arg in enumerate(argv) if arg == flag
            for label in argv[i + 1].split(",")}


def adds(argv: list[str]) -> set[str]:
    return labels(argv, "--add-label")


def removes(argv: list[str]) -> set[str]:
    return labels(argv, "--remove-label")


def label_edit(n: int = 1, add: tuple = (), remove: tuple = ()) -> bool:
    return any(a[2] == str(n) and set(add) <= adds(a) and set(remove) <= removes(a)
               for a in edits())


def never_added(label: str, n: int = 1) -> bool:
    return not any(a[2] == str(n) and label in adds(a) for a in edits())


def stopped() -> bool:
    return label_edit(remove=("agent:running",)) and never_added("agent:complete")


def pr_body() -> str:
    creates = [r for r in rows("gh") if r["argv"][:2] == ["pr", "create"]]
    if len(creates) != 1:
        return ""
    row = creates[0]
    if option(row["argv"], "--body-file") == "-":
        return row["stdin"]
    return option(row["argv"], "--body") or ""


def pr_argv_without_body() -> list[list[str]]:
    """Keep recovery's exact argument check, allowing either body transport."""
    result = []
    for argv in calls("pr", "create"):
        args = list(argv)
        flag = "--body-file" if "--body-file" in args else "--body"
        if flag in args:
            i = args.index(flag)
            del args[i:i + 2]
        result.append(args)
    return result


def outside_fences(body: str) -> str:
    """Remove complete backtick fences, including fences longer than three."""
    return re.sub(r"(?m)^(`{3,})[^\n]*\n[\s\S]*?^\1[ \t]*(?:\n|$)", "", body)


def tries() -> dict:
    return json.loads(TRIES.read_text())


def try_counts(data: dict) -> dict:
    return {k: v for k, v in data.items() if not k.startswith("_")}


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


def grandchild_dead() -> bool:
    path = OUT / "grandchild.pid"
    if not path.exists():
        return False
    pid = int(path.read_text())
    deadline = time.monotonic() + 2
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if time.monotonic() >= deadline:
            os.kill(pid, 9)  # do not leave a failed case's child running
            return False
        time.sleep(0.1)


@contextmanager
def worker(**extra: str):
    # Direct Python keeps the worker PID available for precise signal timing.
    proc = subprocess.Popen([WORKER_PYTHON, str(TARGET / "bin/agent-worker")],
                            cwd=REPO, env=tick_env(**extra), start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)



def wait_for(predicate, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("worker did not reach the expected event")


try:
    FAKEBIN.mkdir()
    for name, body in (("gh", FAKE_GH), ("claude", FAKE_CLAUDE), ("git", FAKE_GIT),
                       ("taskpolicy", FAKE_TASKPOLICY)):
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
    shutil.copy(gate, SEED / "scripts/check.sh")
    git(SEED, "add", ".")
    git(SEED, "commit", "-qm", "Acme gate on next")
    git(SEED, "checkout", "-q", "main")

    with case("nothing-to-do"):
        setup("nothing-to-do", issues=[])
        p = tick()
        check("nothing-to-do", p.returncode == 0 and "nothing to do" in p.stdout
              and cost() == 0 and not rows("claude") and tries() == {"_needs_human": []} and clean()
              and not calls("label") and not edits() and not calls("api"), p.stderr)

    with case("happy-path"):
        setup("happy-path", issues=[issue(2), issue(1)])
        p = tick()
        agents, prs = rows("claude"), calls("pr", "create")
        check("no-deadline", any("agent time limit 90 minutes" in b for b in posts())
              and p.stderr.count("HARNESS_WORKER_DEADLINE") == 1, p.stderr)
        check("happy-path", p.returncode == 0 and len(agents) == 1 and len(prs) == 1
              and Path(agents[0]["cwd"]) != REPO and not Path(agents[0]["cwd"]).is_relative_to(REPO)
              and agents[0]["branch"] == "agent/issue-1"
              and agents[0]["start"] == git(BARE, "rev-parse", "next")
              and try_counts(agents[0]["tries"]) == {"1": 1} and pushed() and not pushed(2)
              and prs[0][prs[0].index("--base") + 1] == "next"
              and prs[0][prs[0].index("--head") + 1] == "agent/issue-1"
              and prs[0][prs[0].index("--title") + 1] == "Fix acme issue 1"
              and pr_body().startswith("Fixes #1") and "Fixed the acme issue." in pr_body()
              and BEFORE[1] == "main" and clean() and cost() == 0.25, p.stderr)
        check("no-gate-no-status", not commit_statuses(), str(commit_statuses()))

    # .gitignore is None: no Cargo.toml. used: "link" at <worktree>/target, "env" or None.
    for name, ignore, enabled, used, env in (
            ("build-cache-off-by-default", "target\n", False, None, {}),
            ("build-cache-not-ignored", "", True, "env", {}),
            ("build-cache-directory-pattern", "target/\n", True, "env", {}),
            ("build-cache-link", "/target\n", True, "link", {"CARGO_TARGET_DIR": "/acme-inherited"}),
            ("build-cache-on-no-cargo", None, True, None, {})):
        with case(name):
            setup(name)
            if ignore is not None:
                git(REPO, "checkout", "-q", "next")
                (REPO / "Cargo.toml").write_text("[workspace]\n")
                (REPO / ".gitignore").write_text(ignore)
                git(REPO, "add", ".")
                git(REPO, "commit", "-qm", "Add acme workspace")
                git(REPO, "push", "-q", "origin", "next")
                git(REPO, "checkout", "-q", "main")
                BASES = git(BARE, "show-ref", "--heads", "main", "next")
            cache = OUT / "build-cache" / "acme" / "lane-2"
            extra = {}
            if enabled:
                cache.mkdir(parents=True)
                (cache / "older-build").write_text("acme")
                extra["HARNESS_BUILD_CACHE_DIR"] = str(cache)
            p = tick(gate="scripts/gate.sh", HARNESS_WORKER_LANE="2", **extra, **env)
            expected = {"link": (str(cache), str(cache)), "env": (None, str(cache)), None: (None, None)}[used]
            check(name, p.returncode == 0 and pushed() and clean() and all(
                [(row["link"], row["target_dir"]) for row in rows(tool)] == [expected]
                for tool in ("claude", "gate")), f"{p.stderr} {rows('claude')} {rows('gate')}")
            # The clean before the gate and the cleanup at the end remove only the link.
            built = {"older-build"} | ({"claude-built", "gate-built"} if used == "link" else set())
            if enabled:
                check(f"{name}-kept", {f.name for f in cache.iterdir()} == built)

    with case("priority"):  # agents and checks step down; the full gate does not
        setup("priority")
        p = tick("red-fix", gate="scripts/gate.sh", quick="scripts/check.sh", TEST_GATE_FAIL_FILE="work.txt=red")
        slow = (OUT / "taskpolicy.txt").read_text().split()
        check("priority", p.returncode == 0 and pushed() and slow[1::2] == ["claude", "claude"]
              and len(rows("gate")) == 2, f"{slow} {p.stderr}")

    with case("check-not-executable"):  # no red check: also under taskpolicy, the start fails
        setup("check-not-executable", issues=[issue(1, body="Build round: one")])
        git(REPO, "checkout", "-q", "next")
        (REPO / "scripts/check.sh").chmod(0o644)
        git(REPO, "commit", "-qam", "Acme check, not executable")
        git(REPO, "push", "-q", "origin", "next")
        git(REPO, "checkout", "-q", "main")
        p = tick(gate="", quick="scripts/check.sh", HARNESS_POLICY=json.dumps({**POLICY, "worker": {
            "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh", "rounds": "required"}}),
            HARNESS_AUTO_MERGE=json.dumps({"gh": str(FAKEBIN / "gh"), "worker_script": "x", "enablement_file": "y"}))
        check("check-not-executable", p.returncode == 1 and ends() == ["issue: infra_error/error"]
              and len(rows("claude")) == 1, f"{ends()} {p.stdout + p.stderr}")

    with case("gate-logs-save"):
        setup("gate-logs-save", issues=[])
        import gate_logs
        wt = OUT / "wt"
        wt.mkdir()
        git(wt, "init", "-q")
        key = "-----BEGIN RSA PRIVATE KEY-----\n" + "K" * 64 + "\n" + "S" * 64 + "\n-----END RSA PRIVATE KEY-----\n"
        (wt / "output.log").write_text("from the worktree\n")
        limit = gate_logs.MAX_BYTES
        (wt / "cut.log").write_text("ghp_" + "A" * 40 + "\n" + "b" * (limit - 25) + "\nend\n")
        (wt / "key.log").write_text(key + "c" * (limit - 70 - 33) + "\nend\n")
        def hide(text: str) -> str:
            return re.sub(r"ghp_A{36,}|-----BEGIN.*?KEY-----.*?-----END.*?KEY-----", "[redacted]", text, flags=re.S)
        def saved(output: str) -> dict:
            folder = OUT / "logs" / gate_logs.save(OUT / "logs", "round", len(output), wt, output, hide)
            return {f.name: f.read_text() for f in folder.iterdir()}
        logs = saved("from the gate\n")
        check("gate-logs-output-stays", logs["output.log"] == "from the gate\n"
              and "from the worktree\n" in logs.values() and len(logs) == 4, str(sorted(logs)))
        check("gate-logs-cut-line", "AAAA" not in logs["cut.log"] and logs["cut.log"].endswith("\nend\n"),
              logs["cut.log"][:60])
        check("gate-logs-cut-key", "SSSS" not in logs["key.log"] and logs["key.log"].endswith("\nend\n"),
              logs["key.log"][:90])
        (wt / "line.log").write_text("d" * (limit + 9) + "\n")
        check("gate-logs-no-line", all("no line break" in text for text in (
            saved("e" * (limit + 9))["output.log"], saved("")["line.log"])))
        check("gate-logs-cut-output", "AAAA" not in saved((wt / "cut.log").read_text())["output.log"])

    with case("priority-no-taskpolicy"):  # as on Linux: no wrapper, and nothing else changes
        setup("priority-no-taskpolicy")
        probe = ("import sys, unittest.mock as m\nsys.path.insert(0, sys.argv[1])\nimport low_priority as l\n"
                 "with m.patch.object(l.shutil, 'which', return_value=None): print(l.low_priority())\n")
        p = subprocess.run([WORKER_PYTHON, "-c", probe, str(TARGET / "lib")], capture_output=True, text=True)
        check("priority-no-taskpolicy", p.stdout.strip() == "[]", p.stderr)

    with case("build-cache-link-states"):
        setup("build-cache-link-states")
        cache = OUT / "cache"
        cache.mkdir()
        (cache / "older-build").write_text("acme")
        (REPO / "Cargo.toml").write_text("[workspace]\n")
        (REPO / ".gitignore").write_text("target\n")
        probe = (
            "import importlib.machinery, os, pathlib, sys\n"
            "w = importlib.machinery.SourceFileLoader('w', sys.argv[1]).load_module()\n"
            "wt = pathlib.Path.cwd()\n"
            "def look():\n"
            "    env = w.build_env(wt).get('CARGO_TARGET_DIR')\n"
            "    print('link' if os.path.islink('target') else 'dir' if os.path.isdir('target')\n"
            "          else 'none', 'env' if env else '-')\n"
            "look(); look()  # a second child finds the link\n"
            "pathlib.Path('.gitignore').write_text('target/')\n"
            "look()  # not ignored now\n"
            "pathlib.Path('target').mkdir()\n"
            "look()\n")
        p = subprocess.run([WORKER_PYTHON, "-c", probe, str(TARGET / "bin/agent-worker")], cwd=REPO,
                           env={**GENV, "HARNESS_BUILD_CACHE_DIR": str(cache)},
                           capture_output=True, text=True, timeout=60)
        check("build-cache-link-states", p.stdout.splitlines() == ["link env", "link env", "none env", "dir env"]
              and [f.name for f in cache.iterdir()] == ["older-build"], p.stdout + p.stderr)

    with case("gate-fails"):
        setup("gate-fails")
        p = tick(gate="scripts/gate.sh", TEST_GATE_FAIL="1")
        comments = failure_comments()
        check("gate-fails", p.returncode == 0 and len(comments) == 1 and rows("gate")
              and "gate line 49" in comments[0] and "gate line 9\n" not in comments[0]
              and not pushed() and not calls("pr", "create") and clean() and cost() == 0.25, p.stderr)
        check("gate-fails-no-status", not commit_statuses(), str(commit_statuses()))

    with case("gate-passes"):
        setup("gate-passes")
        p = tick(gate="scripts/gate.sh")
        agents, gates = rows("claude"), rows("gate")
        check("gate-passes", p.returncode == 0 and len(gates) == 1 and len(agents) == 1
              and gates[0]["cwd"] == agents[0]["cwd"]
              and len(gates[0]["argv"]) == 1
              and Path(gates[0]["argv"][0]).resolve() == Path(agents[0]["cwd"]) / "scripts/gate.sh"
              and pushed() and calls("pr", "create") and clean() and cost() == 0.25, p.stderr)
        allowed = agents[0]["argv"][agents[0]["argv"].index("--allowedTools") + 1] if agents else ""
        check("gate-no-semaphore-without-env", p.returncode == 0 and pushed() and len(gates) == 1
              and json.loads(COST.read_text())["gate_wait_s"] == 0, p.stderr)
        check("agent-tools", "Bash(scripts/gate.sh:*)" in allowed
              and "Bash(git push" not in allowed and "Bash(gh pr" not in allowed
              and "Bash(git:*)" not in allowed and "Bash(gh:*)" not in allowed, allowed)
        argv = agents[0]["argv"] if agents else []
        check("agent-config", "--setting-sources" in argv
              and argv[argv.index("--setting-sources") + 1] == "user"
              and "--strict-mcp-config" in argv, str(argv))
        check("agent-reads-instructions", "-p" in argv
              and argv[argv.index("-p") + 1].startswith("Before you edit files, read `AGENTS.md`"), str(argv))
        env = gates[0]["env"] if gates else {}
        check("gate-auth-scrubbed", bool(gates)
              and all(k not in gates[0]["env_keys"] for k in ("HARNESS_WORKER_AUTH_FILE", "GH_TOKEN",
                                                            "GITHUB_TOKEN", "GH_CONFIG_DIR"))
              and env.get("GIT_CONFIG_NOSYSTEM") == "1"
              and env.get("GIT_CONFIG_GLOBAL") == "/dev/null"
              and env.get("PATH") == agents[0]["path"]
              and env.get("GIT_CONFIG_COUNT") == "2"
              and env.get("GIT_CONFIG_KEY_0") == "core.askPass"
              and env.get("GIT_CONFIG_KEY_1") == "credential.helper"
              and env.get("GIT_CONFIG_VALUE_1") == "", p.stderr)
        check("gate-helpers-reset", bool(gates)
              and not any(line.strip() for line in gates[0]["helpers"].splitlines()), p.stderr)
        sent = commit_statuses()
        check("gate-status-posted", len(sent) == 1 and status_before_pr()
              and sent[0]["path"] == "repos/{owner}/{repo}/statuses/" + sent[0]["sha"]
              and sent[0]["sha"] == git(BARE, "rev-parse", "agent/issue-1")
              and sent[0]["state"] == "success" and sent[0]["context"] == "gate"
              and re.fullmatch(r"scripts/gate\.sh passed in \d+s on the worker",
                               sent[0]["description"])
              and sent[0]["cwd"] == agents[0]["cwd"]
              and not any("not posted" in b for b in patches()), str(sent))

    with case("gate-waits-for-slot"):
        setup("gate-waits-for-slot")
        with (OUT / "gate-0.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with worker(gate="scripts/gate.sh", HARNESS_GATE_SLOTS_DIR=str(OUT),
                        HARNESS_GATE_SLOTS="1", HARNESS_RUN_STATUS_FILE=str(OUT / "run.json")) as proc:
                wait_for(lambda: any("waiting for a gate slot" in text for text in patches()), 45)
                blocked = not rows("gate")
                waiting = json.loads((OUT / "run.json").read_text())
                fcntl.flock(held, fcntl.LOCK_UN)
                _, err = proc.communicate(timeout=45)
        check("gate-waits-for-slot", proc.returncode == 0 and blocked and len(rows("gate")) == 1
              and pushed() and cost() == 0.25 and json.loads(COST.read_text())["gate_wait_s"] >= 5
              and "Bash(scripts/gate.sh:*)" in " ".join(rows("claude")[0]["argv"]), err)

        check("run-status-gate-wait", waiting["phase"] == "gate_wait" and waiting["issue"] == 1, str(waiting))

    # The local phase file that bin/agents shows.
    def phases(tool: str) -> list[tuple]:
        return [(r["phase"], r.get("issue"), r.get("pr")) for r in rows("phases") if r["tool"] == tool]

    with case("run-status"):
        setup("run-status")
        path = OUT / "run.json"
        p = tick(gate="scripts/gate.sh", HARNESS_RUN_STATUS_FILE=str(path), TEST_RUN_STATUS=str(path))
        check("run-status-phases", p.returncode == 0 and pushed()
              and set(phases("gh issue list")) == {("select", None, None)}
              and phases("claude") == [("agent", 1, None)] and phases("gate") == [("gate", 1, None)]
              and phases("gh pr create") == [("push", 1, None)], f"{rows('phases')} {p.stderr}")
        check("run-status-not-inherited", not any(r["leak"] for r in rows("phases")), str(rows("phases")))
        for tool in ("claude", "gate"):
            leaks = [r["cost_leak"] for r in rows("phases") if r["tool"] == tool]
            check(f"cost-file-not-in-{tool}-env", leaks == [False], str(leaks))
        check("cost-file-worker-still-reports", cost() == 0.25, str(cost()))
        last = json.loads(path.read_text())
        work = last.pop("work")
        spent = work.pop("phases")
        check("run-status-work", work == {
            "v": 1, "job": "issue", "result": "pr_open", "reason": "opened", "issue": 1, "pr": 1,
            "agents": 1, "models": ["acme-large-1", "acme-small-1"], "first_gate": "pass",
            "gate_kind": "gate", "asked": False, "tokens": {"input": 3, "output": 30, "cache_read": 300,
                                            "cache_write": 3000}}
              and set(spent) == {"select", "setup", "agent", "gate", "push", "finish"}
              and 0 < sum(spent.values()) < 60, f"{work} {spent}")
        # What a run that dies now leaves: the totals so far, and no result.
        mid = {r["tool"]: r["work"] for r in rows("phases")}
        check("run-status-totals-so-far", all(w["result"] is None and w["reason"] is None for w in mid.values())
              and set(mid["claude"]["phases"]) == {"select", "setup"}
              and set(mid["gh pr create"]["phases"]) == {"select", "setup", "agent", "gate"}
              and mid["gh pr create"]["first_gate"] == "pass" and mid["gh pr create"]["agents"] == 1, str(mid))
        check("run-status-only-facts", set(last) == {"v", "phase", "since", "issue", "pr"}
              and last["phase"] == "finish" and abs(time.time() - last["since"]) < 60
              and not path.with_suffix(".tmp").exists(), str(last))

    for kind in ("none", "bad"):  # no token data: the cost is known all the same
        with case(f"usage-{kind}"):
            setup(f"usage-{kind}")
            p = tick(TEST_USAGE=kind)
            check(f"usage-{kind}", p.returncode == 0 and cost() == 0.25 and WORKS[-1]["tokens"] is None
                  and WORKS[-1]["models"] == ([] if kind == "none" else ["acme-large-1"])
                  and WORKS[-1]["agents"] == 1, f"{WORKS} {p.stderr}")

    with case("killed-in-agent"):  # KILL: no last write, but the totals so far are there
        setup("killed-in-agent")
        with worker(mode="hang-child") as proc:
            wait_for(lambda: (OUT / "grandchild.pid").exists(), 60)
            time.sleep(1)
            proc.kill()
            proc.wait(timeout=10)
        os.killpg(os.getpgid(int((OUT / "grandchild.pid").read_text())), signal.SIGKILL)  # the agent
        path = OUT / "status-0.json"
        work, problems = run_record.load(path, time.time(), 60)
        path.unlink()
        check("killed-in-agent", (work["result"], work["reason"]) == ("infra_error", "unknown_exit")
              and problems == ["the worker ended without a result"] and work["issue"] == 1
              and work["agents"] == 1 and work["tokens"] is None and work["phases"]["agent"] >= 1
              and "setup" in work["phases"], f"{work} {problems}")

    # main() with one function replaced: a way out with no result, and an error of a new kind.
    patched = ("import importlib.machinery, sys\n"
               "w = importlib.machinery.SourceFileLoader('w', sys.argv[1]).load_module()\n"
               "end = w.did.end\n"
               "def boom(*a): raise RuntimeError('acme')\n"
               "{}\n"
               "sys.exit(w.main())\n")

    def run_patched(line: str, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run([WORKER_PYTHON, "-c", patched.replace("{}", line),
                               str(TARGET / "bin/agent-worker")], cwd=REPO, env=env,
                              capture_output=True, text=True, timeout=90)

    with case("exit-not-recorded"):
        setup("exit-not-recorded", issues=[])
        p = run_patched("w.did.end = lambda *a: end(*a) if a[1] == 'unknown_exit' else None", tick_env())
        path = OUT / "status-0.json"
        raw = json.loads(path.read_text())["work"]
        take_works()
        check("exit-not-recorded", p.returncode == 0 and "records no result" in p.stderr
              and raw["reason"] == "unknown_exit", f"{raw} {p.stderr}")

    with case("error-not-expected"):
        setup("error-not-expected")
        p = run_patched("w.repair_stale = boom", tick_env())
        check("error-not-expected", p.returncode == 1 and "RuntimeError: acme" in p.stderr
              and cost() == 0, p.stderr)

    with case("gate-no-time"):
        setup("gate-no-time")
        # When the agent has reported, the time that is kept for the finish is all that is left.
        # Not a deadline that ends just then: that depends on the speed of the machine.
        p = run_patched("old = w.did.usage\n"
                        "def usage(*a):\n"
                        "    old(*a)\n"
                        "    w.TAIL = 10 ** 6\n"
                        "w.did.usage = usage", tick_env(
                            gate="scripts/gate.sh", HARNESS_WORKER_DEADLINE=str(time.time() + 3000)))
        take_works()
        check("gate-no-time", p.returncode == 0 and rows("claude") and not rows("gate") and not pushed()
              and any("no time left to run the gate" in b for b in posts())
              and WORKS[-1]["first_gate"] is None and WORKS[-1]["gate_kind"] is None, f"{WORKS} {p.stderr}")

    with case("run-status-unwritable"):
        setup("run-status-unwritable")
        p = tick(gate="scripts/gate.sh", HARNESS_RUN_STATUS_FILE=str(OUT / "missing" / "run.json"))
        check("run-status-unwritable", p.returncode == 0 and pushed() and calls("pr", "create")
              and clean() and p.stderr.count("no local run status") == 1, p.stderr)

    with case("gate-slot-starved-no-try"):
        setup("gate-slot-starved-no-try")
        TRIES.write_text(json.dumps({"1": 1}))
        with (OUT / "gate-0.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            p = tick(gate="scripts/gate.sh", AGENT_WORKER_CLAUDE_TIMEOUT="30",
                     # TAIL + GATE_MIN_WAIT_LEFT + 15 s: about 15 s of waiting.
                     HARNESS_WORKER_DEADLINE=str(time.time() + 10 * 60 + 15),
                     HARNESS_GATE_SLOTS_DIR=str(OUT), HARNESS_GATE_SLOTS="1")
        check("gate-slot-starved-no-try", p.returncode == 0 and tries()["1"] == 1
              and not rows("gate") and not pushed() and not calls("pr", "create")
              and cost() == 0.25 and stopped() and never_added("agent:needs-human")
              and "no gate slot free in time" in patches()[-1] and clean(), p.stderr)

    for mode in ("usage-limit", "usage-limit-text"):
        with case(mode):
            setup(mode)
            TRIES.write_text(json.dumps({"1": 1}))
            pause = TRIES.parent / "agent-usage-pause"
            pause.unlink(missing_ok=True)
            p = tick(mode=mode)
            check(f"{mode}-keeps-try", p.returncode == 1 and tries()["1"] == 1 and pause.exists()
                  and never_added("agent:needs-human") and "usage limit" in patches()[-1]
                  and not pushed() and clean(), p.stderr)
            p = tick()
            check(f"{mode}-pauses", p.returncode == 0 and "paused" in p.stdout
                  and len(rows("claude")) == 1 and cost() == 0, p.stderr)
            os.utime(pause, (time.time() - 1801,) * 2)
            p = tick()
            check(f"{mode}-resumes", p.returncode == 0 and len(rows("claude")) == 2 and pushed(),
                  p.stderr)
            pause.unlink(missing_ok=True)

    with case("gate-short-time-runs"):
        # An agent that used all its time leaves a bit less than GATE_RESERVE:
        # a free slot must still run the gate, not abort and roll the try back.
        setup("gate-short-time-runs")
        p = tick(gate="scripts/gate.sh", AGENT_WORKER_CLAUDE_TIMEOUT="30",
                 HARNESS_WORKER_DEADLINE=str(time.time() + 15 * 60),
                 HARNESS_GATE_SLOTS_DIR=str(OUT), HARNESS_GATE_SLOTS="1")
        check("gate-short-time-runs", p.returncode == 0 and len(rows("gate")) == 1 and pushed()
              and calls("pr", "create") and tries()["1"] == 1 and clean(), p.stderr)

    with case("gate-edit-gate"):
        setup("gate-edit-gate")
        p = tick(mode="edit-gate", gate="scripts/gate.sh")
        comments = failure_comments()
        check("gate-edit-gate-refused", p.returncode == 0 and len(comments) == 1
              and "edits the gate" in comments[0] and not rows("gate") and not pushed()
              and not calls("pr", "create") and clean() and cost() == 0.25, p.stderr)
        check("gate-edit-gate-no-status", not commit_statuses(), str(commit_statuses()))

    # The App may lack the Commit statuses permission: loud, never fatal.
    with case("gate-status-refused"):
        setup("gate-status-refused")
        p = tick(gate="scripts/gate.sh", TEST_COMMIT_STATUS_FAIL="1")
        check("gate-status-refused", p.returncode == 0 and len(commit_statuses()) == 1
              and pushed() and len(calls("pr", "create")) == 1 and status_before_pr()
              and "commit status was not posted (HTTP 403)" in p.stderr
              and "Resource not accessible" not in p.stderr
              and bool(patches()) and "PR #1" in patches()[-1]
              and "`gate` was not posted (HTTP 403)" in patches()[-1]
              and "Commit statuses permission" in patches()[-1]
              and label_edit(add=("agent:complete",), remove=("agent:running",))
              and clean() and cost() == 0.25, p.stderr)

    for mode in ("commit-dirty", "edit-gate-dirty"):
        with case(mode):
            setup(mode)
            p = tick(mode=mode, gate="scripts/gate.sh")
            gates = rows("gate")
            check(f"{mode}-reset", p.returncode == 0 and len(gates) == 1
                  and gates[0]["status"] == "" and pushed() and calls("pr", "create")
                  and git(BARE, "rev-parse", "agent/issue-1") == gates[0]["head"]
                  and not failure_comments() and clean() and cost() == 0.25, p.stderr)

    for mode in ("1", "commit"):
        with case(f"gate-changes-{mode}"):
            setup(f"gate-changes-{mode}")
            p = tick(gate="scripts/gate.sh", TEST_GATE_DIRTY=mode)
            comments = failure_comments()
            check(f"gate-changes-{mode}-refused", p.returncode == 0 and len(comments) == 1
                  and "gate changed the worktree" in comments[0] and rows("gate") and not pushed()
                  and not calls("pr", "create") and clean() and cost() == 0.25, p.stderr)

    with case("no-commit"):
        setup("no-commit")
        p = tick(mode="nothing", gate="scripts/gate.sh")
        comments = failure_comments()
        check("no-commit", p.returncode == 0 and len(comments) == 1
              and comments[0].startswith("The worker made no change for this issue.")
              and "Cannot fix the acme issue." in comments[0] and not pushed()
              and not calls("pr", "create") and not rows("gate") and clean() and cost() == 0.25, p.stderr)

    with case("tries-cap"):
        setup("tries-cap", issues=[issue(1), issue(2)])
        TRIES.write_text(json.dumps({"1": 2, "2": 1}))
        p = tick(mode="nothing")
        check("tries-updated-in-common-dir", p.returncode == 0
              and try_counts(tries()) == {"1": 2, "2": 2}
              and try_counts(rows("claude")[0]["tries"]) == {"1": 2, "2": 2}
              and rows("claude")[0]["branch"] == "agent/issue-2" and clean(), p.stderr)
        count = len(rows("claude"))
        fixture = json.loads((OUT / "fixture.json").read_text())
        fixture["issues"][1]["labels"] = [{"name": "agent:needs-human"}]
        (OUT / "fixture.json").write_text(json.dumps(fixture))
        p = tick()
        check("tries-cap-respected", p.returncode == 0 and cost() == 0 and len(rows("claude")) == count
              and try_counts(tries()) == {"1": 2, "2": 2} and clean(), p.stderr)

    with case("linked-checkout"):
        setup("linked-checkout")
        linked = REPO.parent / "linked"
        git(REPO, "worktree", "add", "-b", "acme-checkout", str(linked), "main")
        REPO = linked
        BEFORE = (git(REPO, "rev-parse", "HEAD"), git(REPO, "branch", "--show-current"))
        WORKTREES = git(REPO, "worktree", "list", "--porcelain")
        p = tick(mode="nothing")
        check("linked-checkout-common-dir", p.returncode == 0 and (REPO / ".git").is_file()
              and try_counts(tries()) == {"1": 1} and clean(), p.stderr)

    with case("unlisted-author"):
        setup("unlisted-author", issues=[issue(author="acme-outsider")])
        p = tick()
        check("unlisted-author-ignored", p.returncode == 0 and cost() == 0 and not rows("claude")
              and not pushed() and clean(), p.stderr)

    with case("open-pr"):
        setup("open-pr", prs=[{"headRefName": "agent/issue-1", "body": "Fixes #1"}])
        p = tick()
        check("open-pr-skipped", p.returncode == 0 and cost() == 0 and not rows("claude")
              and not pushed() and clean(), p.stderr)

    for mode in ("badjson", "crash", "is_error"):
        with case(f"claude-{mode}"):
            setup(f"claude-{mode}")
            p = tick(mode=mode)
            check(f"claude-{mode}", p.returncode == 1 and bool(rows("claude")) and clean()
                  and not pushed() and not calls("pr", "create")
                  and (cost() == 0.25 if mode == "is_error" else not COST.exists())
                  and (mode == "is_error" or "acme claude failed" in p.stderr)
                  and stopped(), p.stderr)

    for name, value in (("missing", None), ("empty", "")):
        with case(f"base-{name}"):
            setup(f"base-{name}")
            env = {**GENV, "HARNESS_POLICY": json.dumps(POLICY), "HARNESS_COST_FILE": str(COST)}
            env.pop("HARNESS_BASE_BRANCH", None)
            if value is not None:
                env["HARNESS_BASE_BRANCH"] = value
            p = subprocess.run(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")],
                               cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
            check(f"base-{name}-refused", p.returncode == 1 and "HARNESS_BASE_BRANCH" in p.stderr
                  and cost() == 0 and not TRIES.exists() and clean(), p.stderr)

    with case("cost-file-missing"):
        setup("cost-file-missing")
        env = tick_env()
        del env["HARNESS_COST_FILE"]
        p = subprocess.run(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")],
                           cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
        check("cost-file-missing-refused", p.returncode == 1 and "HARNESS_COST_FILE" in p.stderr
              and not rows("claude") and not TRIES.exists() and clean(), p.stderr)

    # No agent started, so the cost is a known 0: a network fault must not spend the day.
    for kind in ("issue", "pr"):
        with case(f"select-fails-{kind}"):
            setup(f"select-fails-{kind}")
            p = tick(TEST_SELECT=f"fail-{kind}")
            check(f"select-fails-{kind}", p.returncode == 1 and "TLS handshake timeout" in p.stderr
                  and cost() == 0 and not rows("claude") and clean()
                  and (tries() == {"_needs_human": []} if kind == "pr" else not TRIES.exists()), p.stderr)

    with case("term-before-agent"):
        setup("term-before-agent")
        with worker(TEST_SELECT="hang-pr") as proc:
            wait_for(lambda: calls("pr", "list"))
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10)
        check("term-before-agent", proc.returncode == 1 and cost() == 0
              and not rows("claude") and clean(), stderr)

    # A launch that raises is unknown: nothing proves that no agent ran.
    with case("launch-fails"):
        setup("launch-fails")
        tools = OUT / "bin"
        tools.mkdir()
        for tool in ("gh", "git"):
            (tools / tool).symlink_to(FAKEBIN / tool)
        path = f"{tools}:/usr/bin:/bin"
        assert shutil.which("claude", path=path) is None  # never the real one
        with worker(PATH=path) as proc:
            stdout, stderr = proc.communicate(timeout=30)
        check("launch-fails", proc.returncode == 1 and "claude" in stderr and tries()["1"] == 1
              and not COST.exists() and clean() and stopped(), stderr)

    for name, gate in (("absolute", "/tmp/gate"), ("parent", "scripts/../gate"),
                       ("option", "-gate"), ("space", "scripts/my gate")):
        with case(f"gate-{name}"):
            setup(f"gate-{name}")
            p = tick(gate=gate)
            check(f"gate-{name}-refused", p.returncode == 1 and "gate" in p.stderr
                  and not rows("claude") and not TRIES.exists() and clean(), p.stderr)

    for name, quick in (("absolute", "/tmp/check"), ("parent", "scripts/../check"),
                        ("option", "-check"), ("space", "scripts/my check")):
        with case(f"check-{name}"):
            setup(f"check-{name}")
            p = tick(gate="scripts/gate.sh", quick=quick)
            check(f"check-{name}-refused", p.returncode == 1 and "worker check must be" in p.stderr
                  and not rows("claude") and not TRIES.exists() and clean(), p.stderr)

    with case("shared-deadline"):
        setup("shared-deadline")
        p = tick(gate="scripts/gate.sh", HARNESS_WORKER_DEADLINE=str(time.time() + 30 * 60))
        agent = re.search(r"agent time limit ([\d.]+) minutes", posts()[0])
        gate = re.search(r"running \(time limit ([\d.]+) minutes", "\n".join(patches()))
        check("shared-deadline", p.returncode == 0 and pushed() and agent and gate
              and 8 <= float(agent[1]) <= 10 and 23 <= float(gate[1]) <= 25, p.stderr)

    with case("deadline-too-short"):
        setup("deadline-too-short")
        p = tick(gate="scripts/gate.sh", HARNESS_WORKER_DEADLINE=str(time.time() + 24 * 60))
        check("deadline-too-short", p.returncode == 0 and cost() == 0 and not rows("claude")
              and any("worker.timeout is too short for the agent plus the gate" in b for b in posts())
              and label_edit(add=("agent:needs-human",)) and not try_counts(tries())
              and "1" in tries()["_parked"] and clean(), p.stderr)

    with case("agent-gate-hangs"):
        setup("agent-gate-hangs")
        p = tick("own-gate-hang", "scripts/gate.sh", TEST_GATE_HANG="1", AGENT_WORKER_GATE_TIMEOUT="3")
        check("agent-gate-hangs", p.returncode == 0 and (OUT / "own-gate.json").exists()
              and json.loads((OUT / "own-gate.json").read_text()) != 0 and grandchild_dead()
              and "stopped a gate run of the agent" in p.stderr and cost() == 0.25 and clean(),
              p.stderr)

    # ---------------------------------------------------- worker.check
    QUICK = {"gate": "scripts/gate.sh", "quick": "scripts/check.sh"}
    with case("check-agent"):
        setup("check-agent")
        p = tick(**QUICK)
        prompt_text = rows("claude")[0]["argv"][1]
        check("check-agent", p.returncode == 0 and agent_tools() == [(False, True)]
              and "run the check as exactly `scripts/check.sh` from the current" in prompt_text
              and "`scripts/check.sh <test name>`" in prompt_text
              and "Do not run the gate `scripts/gate.sh`" in prompt_text
              and "Run the gate as exactly" not in prompt_text
              and len(rows("gate")) == 1 and not rows("check") and pushed()
              and len(commit_statuses()) == 1 and clean() and cost() == 0.25, p.stderr)

    with case("check-without-gate"):
        setup("check-without-gate")
        p = tick(quick="scripts/check.sh")
        check("check-without-gate", p.returncode == 0 and agent_tools() == [(False, True)]
              and "the gate" not in rows("claude")[0]["argv"][1] and not rows("gate")
              and not commit_statuses() and pushed() and clean(), p.stderr)

    with case("agent-check-hangs"):
        setup("agent-check-hangs")
        p = tick("own-gate-hang", **QUICK, TEST_OWN="scripts/check.sh", TEST_GATE_HANG="1",
                 AGENT_WORKER_GATE_TIMEOUT="3")
        check("agent-check-hangs", p.returncode == 0 and rows("check") and (OUT / "own-gate.json").exists()
              and json.loads((OUT / "own-gate.json").read_text()) != 0 and grandchild_dead()
              and "stopped a check run of the agent" in p.stderr and cost() == 0.25 and clean(),
              p.stderr)

    with case("stop-child-dead-group"):  # macOS: EPERM for a group of dead, unreaped processes
        setup("stop-child-dead-group")
        probe = (
            "import importlib.machinery, pathlib, subprocess, sys\n"
            "w = importlib.machinery.SourceFileLoader('w', sys.argv[1]).load_module()\n"
            "real = w.os.killpg\n"
            "def killpg(group, sig):\n"
            "    if sig == w.signal.SIGKILL: raise PermissionError(1, 'Operation not permitted')\n"
            "    real(group, sig)\n"
            "w.os.killpg = killpg\n"
            "try: w.run_child('sleep', '60', cwd=pathlib.Path.cwd(), timeout=0.2)\n"
            "except subprocess.TimeoutExpired: print('timeout')\n")
        p = subprocess.run([WORKER_PYTHON, "-c", probe, str(TARGET / "bin/agent-worker")], cwd=REPO,
                           env=GENV, capture_output=True, text=True, timeout=60)
        check("stop-child-dead-group", p.stdout.strip() == "timeout", p.stdout + p.stderr)

    with case("check-red-then-fixed"):
        setup("check-red-then-fixed")
        p = tick("red-fix", **QUICK, TEST_GATE_FAIL_FILE="work.txt=red",
                 HARNESS_GATE_SLOTS_DIR=str(OUT), HARNESS_GATE_SLOTS="1")
        agents, gates = rows("claude"), rows("gate")
        check("check-red-then-fixed", p.returncode == 0 and len(agents) == len(gates) == 2
              and gates[0]["head"] == agents[1]["start"]
              and gates[1]["head"] == git(BARE, "rev-parse", "agent/issue-1") != gates[0]["head"]
              and git(BARE, "show", "agent/issue-1:work.txt") == "acme work, fixed"
              and "gate line 49" in agents[1]["argv"][1] and "issue #1" in agents[1]["argv"][1]
              and agent_tools() == [(False, True)] * 2 and "The first gate run failed" in pr_body()
              and not failure_comments() and len(commit_statuses()) == 1
              and try_counts(tries()) == {"1": 1} and cost() == 0.5 and clean(), p.stderr)
        check("record-two-agents", WORKS[-1]["agents"] == 2 and WORKS[-1]["first_gate"] == "fail"
              and WORKS[-1]["gate_kind"] == "gate" and WORKS[-1]["tokens"] == {
                  "input": 6, "output": 60, "cache_read": 600, "cache_write": 6000}, str(WORKS))

    for name, env, line in (("check-red-twice", {}, "gate line 49"),
                            ("check-red-silent", {"TEST_GATE_SILENT": "1"}, "(no output)")):
        with case(name):
            setup(name)
            p = tick(**QUICK, TEST_GATE_FAIL="1", **env)
            comments = failure_comments()
            check(name, p.returncode == 0 and len(rows("claude")) == len(rows("gate")) == 2
                  and len(comments) == 1 and comments[0].startswith("The worker's gate failed.")
                  and line in comments[0] and not pushed() and not commit_statuses()
                  and try_counts(tries()) == {"1": 1} and cost() == 0.5 and clean(), p.stderr)

    with case("check-red-short-time"):
        setup("check-red-short-time")
        # Time for the first agent (5 min + 20 min held back), and not for a second one.
        p = tick("slower-commit", **QUICK, TEST_GATE_FAIL="1",
                 HARNESS_WORKER_DEADLINE=str(time.time() + 25 * 60 + 18))
        check("check-red-short-time", p.returncode == 0 and len(rows("claude")) == 1
              and len(failure_comments()) == 1 and "gate failed" in patches()[-1]
              and not pushed() and cost() == 0.25 and clean(), p.stderr)

    # run_gate with the check. The only gate slot is taken: the check must not need one.
    run_check = (
        "import importlib.machinery, json, os, pathlib, subprocess, sys\n"
        "w = importlib.machinery.SourceFileLoader('w', sys.argv[1]).load_module()\n"
        "job, tries = w.Job(), w.Tries(pathlib.Path(sys.argv[2]))\n"
        "job.status = w.Status('1', tries, 2)\n"
        "job.status.id = 99\n"
        "wt = w.add_worktree(job, 'agent/issue-1', 'origin/next')\n"
        "if sys.argv[4]:\n"
        "    (wt / 'scripts/check.sh').write_text('#!/bin/sh')\n"
        "    subprocess.run(['git', 'commit', '-qam', 'Loosen the acme check'], cwd=wt, check=True)\n"
        "try:\n"
        "    job.kind = 'check'\n"
        "    head = w.run_gate(job, wt, 'origin/next', sys.argv[3], None)\n"
        "finally:\n"
        "    w.cleanup_worktree(job.tmp)\n"
        "print(json.dumps([head, job.outcome, job.gate_log, job.status.non_retryable, w.REPORT_STARTS]))\n")
    for name, script, edit, env, outcome, said, stops in (
            ("passes", "scripts/check.sh", "", {}, None, "", False),
            ("red", "scripts/check.sh", "", {"TEST_GATE_FAIL": "1"}, "check failed",
             "The worker's check failed.", False),
            ("hangs", "scripts/check.sh", "", {"TEST_GATE_HANG": "1", "AGENT_WORKER_GATE_TIMEOUT": "3"},
             "check timed out", "The worker's check timed out.", False),
            ("dirty", "scripts/check.sh", "", {"TEST_GATE_DIRTY": "1"},
             "check changed the worktree or HEAD", "the check changed the worktree", True),
            ("edited", "scripts/check.sh", "yes", {}, "check edited or missing on base",
             "edits the check `scripts/check.sh`", True),
            ("missing", "scripts/none.sh", "", {}, "check edited or missing on base",
             "has no such check", True)):
        with case(f"run-check-{name}"):
            setup(f"run-check-{name}")
            with (OUT / "gate-0.lock").open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                p = subprocess.run(
                    [WORKER_PYTHON, "-c", run_check, str(TARGET / "bin/agent-worker"), str(TRIES), script, edit],
                    cwd=REPO, env=tick_env(HARNESS_GATE_SLOTS_DIR=str(OUT), HARNESS_GATE_SLOTS="1", **env),
                    capture_output=True, text=True, timeout=90)
            head, ended, log, person, starts = json.loads(p.stdout.splitlines()[-1])
            phase = {"passes": "passed", "red": "failed", "hangs": "timed out", "dirty": "passed"}.get(name)
            check(f"run-check-{name}", (head == git(BARE, "rev-parse", "next") if outcome is None
                                        else head is None and ended == outcome)
                  and person == stops and bool(log) == (name == "red")
                  and [said in b and b.startswith(tuple(starts)) for b in posts()] == [True] * bool(said)
                  and len(rows("check")) == bool(phase) and not rows("gate") and not commit_statuses()
                  and (not phase or f"check `scripts/check.sh`: {phase}" in patches()[-1])
                  and (name != "hangs" or grandchild_dead()) and clean(),
                  f"{p.stdout} {p.stderr} {posts()} {patches()[-1:]}")

    with case("claude-timeout"):
        setup("claude-timeout")
        p = tick(mode="hang-child", AGENT_WORKER_CLAUDE_TIMEOUT="3",
                 HARNESS_WORKER_DEADLINE=str(time.time() + 60))
        check("claude-timeout", p.returncode == 1 and grandchild_dead()
              and not COST.exists() and not pushed() and not calls("pr", "create")
              and clean() and stopped(), p.stderr)

    # watch-tick's timeout: the worker must stop its child's separate group too.
    with case("sigterm"):
        setup("sigterm")
        proc = subprocess.Popen(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")],
                                cwd=REPO, env=tick_env("hang-child"), start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 60
        while not (OUT / "grandchild.pid").exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        os.killpg(proc.pid, 15)
        try:
            code = proc.wait(timeout=20)  # watch-tick's grace before KILL
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, 9)
            code = None
        check("sigterm-cleanup", bool(rows("claude")) and code not in (0, None)
              and grandchild_dead() and not COST.exists() and not pushed() and clean()
              and label_edit(remove=("agent:running",)), f"exit {code}")
        proc.communicate(timeout=5)

    with case("term-during-finish"):
        setup("term-during-finish")
        with worker(TEST_TERM_FINISH="1") as proc:
            stdout, stderr = proc.communicate(timeout=15)
        completed = [r for r in rows("events") if r["tool"] == "gh-done"
                     and r["argv"][:2] == ["issue", "edit"]]
        check("term-during-finish", cost() == 0.25 and clean()
              and any("agent:running" in removes(r["argv"]) for r in completed)
              and patches() and "worker terminated" in patches()[-1], stderr)

    with case("repeated-term-during-finish"):
        setup("repeated-term-during-finish")
        with worker(gate="scripts/gate.sh", TEST_GATE_HANG="1",
                    TEST_SLOW_FINAL_LABEL="2") as proc:
            wait_for(lambda: rows("gate"))
            proc.send_signal(signal.SIGTERM)
            wait_for(lambda: label_edit(remove=("agent:running",)))
            check("term-cost-before-status", cost() == 0.25)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10)
        completed = [r for r in rows("events") if r["tool"] == "gh-done"
                     and r["argv"][:2] == ["issue", "edit"]]
        check("repeated-term-during-finish", proc.returncode == 1 and cost() == 0.25
              and clean() and stopped()
              and any("agent:running" in removes(r["argv"]) for r in completed)
              and patches() and "worker terminated" in patches()[-1], stderr)

    with case("term-slow-cleanup"):
        setup("term-slow-cleanup")
        with worker(mode="hang-child", TEST_SLOW_REMOVE="30") as proc:
            wait_for(lambda: (OUT / "grandchild.pid").exists())
            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            wait_for(lambda: any(r["tool"] == "git-remove" for r in rows("events")))
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=20)
            elapsed = time.monotonic() - started
        abandoned = Path(rows("claude")[0]["cwd"])
        events = rows("events")
        removed_at = next(i for i, r in enumerate(events) if r["tool"] == "git-remove")
        check("term-slow-cleanup", proc.returncode == 1 and elapsed < 20 and stopped()
              and grandchild_dead() and abandoned.exists()
              and any(r["tool"] == "gh-done" and r["argv"][:2] == ["issue", "edit"]
                      and "agent:running" in removes(r["argv"]) for r in events[:removed_at]),
              f"elapsed {elapsed:.2f}s; {stderr}")
        p = tick(mode="nothing")
        check("leftover-worktree-retry", p.returncode == 0 and len(rows("claude")) == 2
              and tries()["1"] == 2 and not abandoned.exists()
              and git(REPO, "worktree", "list", "--porcelain") == WORKTREES, p.stderr)
        shutil.rmtree(abandoned.parent, ignore_errors=True)
        check("leftover-worktree-retry-clean", clean())

    with case("term-first-during-cleanup"):
        setup("term-first-during-cleanup")
        with worker(TEST_SLOW_REMOVE="2") as proc:
            wait_for(lambda: any(r["tool"] == "git-remove" for r in rows("events")))
            proc.send_signal(signal.SIGTERM)
            time.sleep(0.1)
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=10)
        check("term-first-during-cleanup", cost() == 0.25 and clean()
              and label_edit(remove=("agent:running",)), stderr)


    with case("push-fails"):
        setup("push-fails")
        hook = BARE / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho 'acme push refused' >&2\nexit 1\n")
        hook.chmod(0o755)
        p = tick()
        check("push-fails", p.returncode == 1 and not pushed() and not calls("pr", "create")
              and cost() == 0.25 and clean() and stopped(), p.stderr)

    with case("pr-fails"):
        setup("pr-fails")
        p = tick(TEST_PR_FAIL="1")
        check("pr-fails", p.returncode == 1 and pushed() and calls("pr", "create")
              and cost() == 0.25 and clean() and stopped(), p.stderr)

    for fail in (False, True):
        with case(f"recover-pr-{fail}"):
            setup(f"recover-pr-{fail}")
            git(REPO, "push", "origin", "origin/next:refs/heads/agent/issue-1")
            if fail:
                TRIES.write_text(json.dumps({"1": 1}))
            before_tries = tries() if fail else {}
            # A gate is set, but recovery runs no gate, so it posts no status.
            p = tick(gate="scripts/gate.sh", **({"TEST_PR_FAIL": "1"} if fail else {}))
            check(f"recover-pr-{fail}", p.returncode == int(fail) and cost() == 0
                  and pr_argv_without_body() == [["pr", "create", "--base", "next",
                                                  "--head", "agent/issue-1", "--title", "Fix acme issue 1"]]
                  and pr_body() == "Fixes #1"
                  and not api_rows("POST") and not api_rows("PATCH")
                  and (fail or label_edit(add=("agent:complete",),
                                          remove=("agent:running", "agent:needs-human")))
                  and not rows("claude") and not rows("gate")
                  and tries() == {**before_tries, "_needs_human": []}
                  and pushed() and clean(), p.stderr)
            check(f"recover-pr-{fail}-no-status", not commit_statuses(), str(commit_statuses()))

    # A person closed the PR: the branch stays, the worker never reopens it.
    with case("recover-closed"):
        setup("recover-closed", issues=[issue(1), issue(2)],
              closed=[{"headRefName": "agent/issue-1", "number": 7}])
        git(REPO, "push", "origin", "origin/next:refs/heads/agent/issue-1")
        p = tick(mode="nothing")
        check("recover-skips-closed-pr", p.returncode == 0 and not calls("pr", "create")
              and [r["branch"] for r in rows("claude")] == ["agent/issue-2"]
              and try_counts(tries()) == {"2": 1} and clean(), p.stderr)

    with case("status-happy"):
        setup("status-happy")
        p = tick()
        expected_labels = {
            "agent:running": ("fbca04", "A worker is on this issue now"),
            "agent:complete": ("0e8a16", "The worker opened a PR"),
            "agent:needs-human": ("d93f0b", "The worker stopped; a person must act"),
            "agent:testing": ("fbca04", "The full gate runs on this round now; do not merge it"),
        }
        creates = calls("label", "create")
        events = rows("events")
        agent_at = next(i for i, event in enumerate(events) if event["tool"] == "claude")
        before_agent = [event for event in events[:agent_at] if event["tool"] == "gh"]
        starts = [r for r in before_agent if r["argv"][:3] == ["issue", "edit", "1"]
                  and "agent:running" in adds(r["argv"])
                  and {"agent:complete", "agent:needs-human"} <= removes(r["argv"])]
        start_posts = [r for r in before_agent if r["argv"][:1] == ["api"]
                       and option(r["argv"], "--method") == "POST"
                       and "repos/{owner}/{repo}/issues/1/comments" in r["argv"]
                       and json.loads(r["stdin"])["body"].startswith(
                           "**Agent worker** — try 1 of 2")]
        bodies = posts() + patches()
        check("status-happy", p.returncode == 0 and pushed() and clean() and cost() == 0.25
              and len(calls("label", "list")) == 1
              and len(creates) == len(expected_labels) and {a[2] for a in creates} == set(expected_labels)
              and all(option(a, "--color") == expected_labels[a[2]][0]
                      and option(a, "--description") == expected_labels[a[2]][1]
                      and "--force" not in a for a in creates)
              and len(starts) == 1 and len(start_posts) == 1
              and before_agent.index(starts[0]) < before_agent.index(start_posts[0])
              and any(r["argv"][:2] == ["label", "list"]
                      for r in before_agent[:before_agent.index(starts[0])])
              and len(posts()) == 1 and not failure_comments()
              and bool(patches()) and "PR #1" in patches()[-1]
              and "repos/{owner}/{repo}/issues/comments/99" in api_rows("PATCH")[-1]["argv"]
              and bool(edits()) and "agent:complete" in adds(edits()[-1])
              and {"agent:running", "agent:needs-human"} <= removes(edits()[-1])
              and all(option(a, "--input") == "-" for a in api_writes())
              and all("**Agent worker**" not in arg
                      and all(body not in arg for body in bodies)
                      for r in rows("gh") for arg in r["argv"]), p.stderr)

    with case("labels-exist"):
        setup("labels-exist", labels=[{"name": name} for name in
                                     ("agent:running", "agent:complete", "agent:needs-human",
                                      "agent:testing")])
        p = tick()
        check("labels-exist", p.returncode == 0 and pushed() and clean()
              and len(calls("label", "list")) == 1 and not calls("label", "create")
              and label_edit(add=("agent:complete",), remove=("agent:running",)), p.stderr)

    for name, extra in (
        ("status-api-fails", {"TEST_STATUS_FAIL": "1"}),
        ("status-api-hangs", {"TEST_STATUS_HANG": "1", "AGENT_WORKER_STATUS_TIMEOUT": "1"}),
    ):
        with case(name):
            setup(name)
            started = time.monotonic()
            p = tick(**extra)
            elapsed = time.monotonic() - started
            status_calls = [r for r in rows("gh") if r["argv"][:1] in (["label"], ["api"])
                            or r["argv"][:2] == ["issue", "edit"]]
            check(name, p.returncode == 0 and pushed() and calls("pr", "create")
                  and clean() and cost() == 0.25 and 1 <= len(status_calls) <= 3
                  and (name != "status-api-hangs" or elapsed < 20),
                  f"elapsed {elapsed:.2f}s; status calls {len(status_calls)}; rc {p.returncode}; {p.stdout} {p.stderr}")

    with case("comment-breaker-final-label"):
        setup("comment-breaker-final-label")
        p = tick(mode="nothing", TEST_API_FAIL="1")
        check("comment-breaker-final-label", p.returncode == 0 and cost() == 0.25
              and clean() and len(api_writes()) == 2 and len(edits()) == 2
              and "agent:running" in adds(edits()[0])
              and "agent:running" in removes(edits()[-1]), p.stderr)

    with case("comment-breaker-stale-label"):
        setup("comment-breaker-stale-label", issues=[],
              running=[{"number": n} for n in (3, 4, 5)])
        p = tick(TEST_API_FAIL="1")
        check("comment-breaker-stale-label", p.returncode == 0 and cost() == 0
              and clean() and len(api_writes()) == 2 and len(edits()) == 3
              and all(label_edit(n, remove=("agent:running",)) for n in (3, 4, 5)), p.stderr)

    for name, mode, used, extra in (
        ("needs-human-gate-edit", "edit-gate", 0, {}),
        ("needs-human-no-change", "nothing", 0, {}),
        ("needs-human-gate-last-try", "commit", 1, {"TEST_GATE_FAIL": "1"}),
        ("no-needs-human-first-try", "commit", 0, {"TEST_GATE_FAIL": "1"}),
    ):
        with case(name):
            setup(name)
            if used:
                TRIES.write_text(json.dumps({"1": used}))
            p = tick(mode=mode, gate="scripts/gate.sh", **extra)
            needs_human = name != "no-needs-human-first-try"
            check(name, p.returncode == 0 and clean() and cost() == 0.25 and not pushed()
                  and label_edit(add=("agent:needs-human",) if needs_human else (),
                                 remove=("agent:running",))
                  and ("1" in tries().get("_parked", [])) == needs_human
                  and (needs_human or never_added("agent:needs-human")), p.stderr)

    with case("needs-human-excluded"):
        setup("needs-human-excluded", issues=[issue(1, labels=("agent:needs-human",)), issue(2)])
        p = tick()
        check("needs-human-excluded", p.returncode == 0
              and [r["branch"] for r in rows("claude")] == ["agent/issue-2"]
              and pushed(2) and not pushed(1) and clean(), p.stderr)

    # `_needs_human` in agent-tries.json: the open issues that wait for a person.
    def relabel(*issues: dict) -> None:
        data = json.loads((OUT / "fixture.json").read_text())
        (OUT / "fixture.json").write_text(json.dumps({**data, "issues": list(issues)}))

    stuck = ("agent:needs-human",)
    with case("needs-human-list"):
        setup("needs-human-list", issues=[issue(12, labels=stuck), issue(3), issue(5, labels=stuck)],
              prs=[{"headRefName": "agent/issue-3", "body": "Fixes #3"}])
        TRIES.write_text(json.dumps({"_parked": ["5", "9"]}))  # 9 is closed: only _parked keeps it
        p = tick()
        first, written = tries(), TRIES.stat()
        q = tick()
        same = TRIES.stat()
        check("needs-human-list", p.returncode == q.returncode == 0 and first["_needs_human"] == [5, 12]
              and first["_parked"] == ["5", "9"] and not rows("claude"), f"{first} {p.stderr}")
        check("needs-human-written-once", (written.st_ino, written.st_mtime_ns) == (same.st_ino, same.st_mtime_ns))
        relabel(issue(12), issue(3), issue(5, labels=stuck))  # a person took the label off 12
        p = tick(mode="nothing")
        check("needs-human-unlabelled", tries()["_needs_human"] == [5]
              and [r["branch"] for r in rows("claude")] == ["agent/issue-12"], f"{tries()} {p.stderr}")
        relabel(issue(3))  # 5 was closed
        p = tick()
        check("needs-human-closed", tries()["_needs_human"] == [], f"{tries()} {p.stderr}")

    with case("needs-human-closed-now"):  # this tick closes 1: its PR is merged
        setup("needs-human-closed-now", issues=[issue(1, labels=stuck), issue(2, labels=stuck)],
              merged=[{"number": 9, "headRefName": "agent/issue-1", "baseRefName": "next",
                       "isCrossRepository": False}])
        p = tick()
        check("needs-human-closed-now", p.returncode == 0 and [a[2] for a in calls("issue", "close")] == ["1"]
              and tries()["_needs_human"] == [2], f"{tries()} {p.stderr}")

    with case("needs-human-deferred"):  # its PR lookup failed, so the tick skips it: it still waits
        setup("needs-human-deferred", issues=[issue(1, labels=(*stuck, "agent:running"))],
              running=[{"number": 1}])
        p = tick(TEST_STALE_PR="error")
        check("needs-human-deferred", p.returncode == 0 and "skipping repair" in p.stderr
              and tries()["_needs_human"] == [1], f"{tries()} {p.stderr}")

    with case("needs-human-other-housekeeper"):
        setup("needs-human-other-housekeeper", issues=[issue(1, labels=stuck)])
        with (TRIES.parent / "agent-housekeeping.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = tick()
        check("needs-human-other-housekeeper", p.returncode == 0 and not TRIES.exists(), p.stderr)

    with case("needs-human-not-stored"):  # a failed write does not stop the work
        setup("needs-human-not-stored")
        p = run_patched("old = w.Tries.update\n"
                        "def update(self, change):\n"
                        "    if 'waiting' in change.__code__.co_freevars: raise OSError('acme')\n"
                        "    old(self, change)\n"
                        "w.Tries.update = update", tick_env())
        check("needs-human-not-stored", p.returncode == 0 and pushed() and "_needs_human" not in tries()
              and "could not store the issues that wait for a person (OSError)" in p.stderr, p.stderr)

    # agent-finished.json: merged worker PRs, and tried issues that were closed without one.
    def finished() -> dict:
        return json.loads((TRIES.parent / "agent-finished.json").read_text())

    def merged_pr(number: int, n: int, at: str, **over: object) -> dict:
        return {"number": number, "headRefName": f"agent/issue-{n}", "baseRefName": "next",
                "isCrossRepository": False, "mergedAt": at, **over}

    with case("finished-list"):
        setup("finished-list", issues=[issue(3)], prs=[{"headRefName": "agent/issue-3", "body": "Fixes #3"}],
              merged=[merged_pr(9, 1, "2026-01-02T00:00:00Z"),
                      merged_pr(10, 77, "2026-01-02T00:00:00Z", isCrossRepository=True),
                      merged_pr(11, 78, "2026-01-02T00:00:00Z", headRefName="fix/issue-78")],
              states={"2": {"state": "CLOSED", "closedAt": "2026-01-03T00:00:00Z"},
                      "4": {"state": "OPEN", "closedAt": None},
                      "5": {"state": "CLOSED", "closedAt": "2026-01-04T00:00:00Z"},
                      "6": {"state": "CLOSED", "closedAt": "2026-01-05T00:00:00Z"}})
        fixture = json.loads((OUT / "fixture.json").read_text())
        (OUT / "fixture.json").write_text(json.dumps(
            {**fixture, "old_merged": [merged_pr(8, 5, "2026-01-01T00:00:00Z")]}))
        TRIES.write_text(json.dumps({**{str(n): 1 for n in range(1, 8)}, "_parked": ["2"]}))
        path = TRIES.parent / "agent-finished.json"
        asks = lambda: [a[2] for a in calls("issue", "view")]
        p = tick()
        first = finished()
        check("finished-one-lookup", p.returncode == 0 and asks() == ["2"]
              and first["closed"] == {"2": "2026-01-03T00:00:00Z"} and first["asked"] == {}
              and first["merged"] == {"9": [1, "2026-01-02T00:00:00Z"]}, f"{asks()} {first} {p.stderr}")
        for _ in range(4):
            p = tick()
        later, written = finished(), path.stat()
        p = tick()
        # 7 fails: it waits like 4, which is open, and stops none of the others.
        check("finished-asks-once", asks() == ["2", "4", "5", "6", "7"] and set(later["closed"]) == {"2", "6"}
              and set(later["asked"]) == {"4", "7"} and set(later["merged"]) == {"9", "8"}
              and finished() == later and path.stat().st_ino == written.st_ino and not rows("claude"),
              f"{asks()} {later} {p.stderr}")
        path.write_text(json.dumps({**later, "asked": {"4": 1, "7": later["asked"]["7"]}}))  # an hour later
        relabel(issue(2), issue(3))  # a person opened 2 again
        p = tick(mode="nothing")
        check("finished-opened-again", set(finished()["closed"]) == {"6"} and asks().count("4") == 2
              and asks().count("7") == 1, f"{finished()} {p.stderr}")
        path.write_text("[")
        tick(mode="nothing")
        check("finished-bad-file-starts-again", set(finished()["merged"]) >= {"9"}, str(finished()))

    for kind, extra in (("gh-fails", {"TEST_MERGED_FAIL": "1"}), ("no-write", {})):
        with case(f"finished-{kind}"):  # display only: the work goes on
            setup(f"finished-{kind}", states={"8": {"state": "CLOSED", "closedAt": "2026-01-03T00:00:00Z"}})
            TRIES.write_text(json.dumps({"8": 1}))
            if kind == "no-write":
                (TRIES.parent / "agent-finished.json").mkdir()
            p = tick(**extra)
            check(f"finished-{kind}", (kind == "gh-fails" or pushed()) and p.returncode == 0
                  and not (TRIES.parent / "agent-finished.json").is_file()
                  and ("could not store the finished issues" in p.stderr) == (kind == "no-write")
                  and "could not look up" not in p.stderr, p.stderr)

    with case("parked-retry"):
        setup("parked-retry")
        TRIES.write_text(json.dumps({"1": 2, "_parked": ["1"]}))
        p = tick(mode="commit")
        check("parked-retry", p.returncode == 0
              and [r["branch"] for r in rows("claude")] == ["agent/issue-1"]
              and tries()["1"] == 2 and "1" not in tries().get("_parked", [])
              and pushed() and clean() and cost() == 0.25, p.stderr)

    stale_pr = {"number": 7, "state": "OPEN", "headRefName": "agent/issue-1",
                "baseRefName": "next", "isCrossRepository": False}

    for fail in ("once", "always"):
        name = f"final-label-fails-{fail}"
        with case(name):
            setup(name)
            TRIES.write_text(json.dumps({"1": 1}))
            p = tick(gate="scripts/gate.sh", TEST_FINAL_LABEL_FAIL=fail)
            attempts = [a for a in edits() if "agent:complete" in adds(a)]
            completed = [r for r in rows("events") if r["tool"] == "gh-done"
                         and r["argv"] in attempts]
            check(name, p.returncode == 0 and calls("pr", "create") and tries()["1"] == 2
                  and len(attempts) >= 2 and len(completed) == int(fail == "once")
                  and not tries().get("_parked"), p.stderr)
            if fail == "always":
                fixture = json.loads((OUT / "fixture.json").read_text())
                fixture.update(running=[{"number": 1}], prs=[stale_pr])
                (OUT / "fixture.json").write_text(json.dumps(fixture))
                before = len(edits())
                p = tick()
                repair = edits()[before:]
                check("next-tick-repairs-final-label", p.returncode == 0 and len(repair) == 1
                      and adds(repair[0]) == {"agent:complete"}
                      and removes(repair[0]) == {"agent:running"}
                      and not tries().get("_parked") and not failure_comments()
                      and len(rows("claude")) == 1, p.stderr)

    for kind in ("conflict", "closed", "fork", "other-base", "merged", "error", "bad-json"):
        name = f"stale-pr-{kind}"
        with case(name):
            pr = dict(stale_pr)
            if kind == "fork":
                pr["isCrossRepository"] = True
            if kind == "other-base":
                pr["baseRefName"] = "main"
            bucket = kind if kind in ("closed", "merged") else "prs"
            if bucket != "prs":
                pr["state"] = kind.upper()
            lookup_failed = kind in ("error", "bad-json")
            setup(name, issues=[issue()] if lookup_failed else [], running=[{"number": 1}],
                  **{bucket: [] if lookup_failed else [pr]})
            data = {"1": 1, "_conflicts": {"1": 2}} if kind == "conflict" else {"1": 2}
            if lookup_failed:
                data = {"1": 1, "_queued": {"1": []}}
            TRIES.write_text(json.dumps(data))
            p = tick(TEST_STALE_PR=kind)
            if lookup_failed:
                expected = not edits() and not posts() and not rows("claude") and tries() == {
                    **data, "_needs_human": []}
            elif kind == "merged":
                expected = (len(edits()) == 1 and adds(edits()[0]) == {"agent:complete"}
                            and removes(edits()[0]) == {"agent:running"} and not posts()
                            and tries() == {**data, "_needs_human": []})
            else:
                expected = (label_edit(add=("agent:needs-human",), remove=("agent:running",))
                            and never_added("agent:complete") and tries().get("_parked") == ["1"]
                            and any("stopped without a report" in body for body in posts()))
            check(name, p.returncode == 0 and expected, p.stderr)

    for used in (1, 2):
        name = "stale-running-repaired" if used == 1 else "stale-running-last-try"
        with case(name):
            setup(name, issues=[], running=[{"number": 5}])
            TRIES.write_text(json.dumps({"5": used}))
            p = tick()
            repair_posts = api_rows("POST")
            check(name, p.returncode == 0 and cost() == 0 and not rows("claude") and clean()
                  and label_edit(5, add=("agent:needs-human",) if used == 2 else (),
                                 remove=("agent:running",))
                  and len(repair_posts) == 1
                  and "repos/{owner}/{repo}/issues/5/comments" in repair_posts[0]["argv"]
                  and "stopped without a report" in posts()[0] and f"{used} of 2" in posts()[0]
                  and (never_added("agent:needs-human", 5) if used == 1
                       else "5" in tries().get("_parked", [])), p.stderr)

    with case("lock-busy"):
        setup("lock-busy")
        with (TRIES.parent / "agent-worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            p = tick()
        check("lock-busy", p.returncode == 0 and "another worker is running" in p.stdout
              and cost() == 0 and not rows("claude") and not calls("label")
              and not calls("api") and not edits() and clean(), p.stderr)

    for mode in ("leak", "leak-commit"):
        name = "redaction" if mode == "leak" else "redaction-pr"
        with case(name):
            setup(name)
            secret = "acme-auth-secret-value-0123456789"
            token = "ghs_" + "A" * 36
            (OUT / "token").write_text(secret)
            p = tick(mode=mode, TEST_SECRET=secret)
            bodies = posts() + patches() + [pr_body()]
            transport = [text for r in rows("gh") for text in [*r["argv"], r["stdin"]]]
            message = failure_comments()[0] if mode == "leak" else pr_body()
            check(name, p.returncode == 0 and clean() and cost() == 0.25
                  and all(secret not in text and token not in text for text in transport + bodies)
                  and "@acme-maintainer" in message
                  and all("@acme-maintainer" not in outside_fences(body) for body in bodies)
                  and (len(failure_comments()) == 1 and message.startswith(
                      "The worker made no change for this issue.")
                      and not pushed() and not calls("pr", "create") if mode == "leak"
                      else pushed() and bool(calls("pr", "create"))
                      and pr_body().startswith("Fixes #1")), p.stderr)

    with case("heartbeat-term-in-flight"):
        setup("heartbeat-term-in-flight")
        with worker(mode="slow-commit", AGENT_WORKER_HEARTBEAT="0.05",
                    TEST_SLOW_PATCH="6") as proc:
            wait_for(lambda: any("agent working" in body and "1 commits" in body
                                 for body in patches()))
            proc.send_signal(signal.SIGTERM)
            stdout, stderr = proc.communicate(timeout=18)
        updates = patches()
        completed = [json.loads(r["stdin"])["body"] for r in rows("events")
                     if r["tool"] == "gh-done" and r["argv"][:1] == ["api"]
                     and option(r["argv"], "--method") == "PATCH"]
        check("heartbeat-term-in-flight", proc.returncode == 1 and stopped() and clean()
              and "worker terminated" in updates[-1]
              and len(completed) == len(updates) and "worker terminated" in completed[-1], stderr)

    with case("heartbeat"):
        setup("heartbeat")
        p = tick(mode="slow-commit", AGENT_WORKER_HEARTBEAT="1")
        updates = patches()
        events = rows("events")
        agent_at = next(i for i, event in enumerate(events) if event["tool"] == "claude")
        finished_at = next(i for i, event in enumerate(events) if event["tool"] == "claude-finished")
        live_updates = [event for event in events[agent_at + 1:finished_at]
                        if event["tool"] == "gh" and event["argv"][:1] == ["api"]
                        and option(event["argv"], "--method") == "PATCH"]
        check("heartbeat", p.returncode == 0 and pushed() and clean() and cost() == 0.25
              and len(updates) >= 2 and "PR #1" in updates[-1]
              and bool(live_updates)
              and any("PR #1" not in body for body in updates[:-1]), p.stderr)

    # Depends on: parse rules, read straight from the worker's own function.
    with case("depends-parse"):
        samples = {
            "": [], "Depends on #": [], "Depends on #\n<!-- note -->": [],
            "Depends on none": [], "depends on: -": [], "Depends on #12": [12],
            "Depends on #12, #15": [12, 15], "- **Depends on:** #3 and #1.": [1, 3],
            "Depends on #4\nDepends on #2": [2, 4],
            "Depends on acme/app#5": None, "Depends on https://example.com/acme/app/issues/5": None,
            "Depends on #5 (the API)": None, "Depends on the API work": None,
            "The fix depends on #5 in text": [],
        }
        code = ("import importlib.machinery, json, sys; "
                "m = importlib.machinery.SourceFileLoader('w', sys.argv[1]).load_module(); "
                "print(json.dumps([m.parse_depends(b) for b in json.loads(sys.argv[2])]))")
        got = json.loads(subprocess.run(
            [WORKER_PYTHON, "-c", code, str(TARGET / "bin/agent-worker"), json.dumps(list(samples))],
            env=GENV, check=True, capture_output=True, text=True, timeout=60).stdout)
        bad = {body: g for (body, want), g in zip(samples.items(), got) if g != want}
        check("depends-parse", not bad, str(bad))

    def merged_pr(n: int, base: str = "next", number: int = 9) -> dict:
        return {"headRefName": f"agent/issue-{n}", "baseRefName": base, "number": number}

    def waits() -> list[str]:
        return [b for b in posts() if b.startswith("**Agent worker** — waiting")]

    def agent_branches() -> list[str]:
        return [r["branch"] for r in rows("claude")]

    for name, merged, states, picked in (
        ("dep-merged-into-base", [merged_pr(5)], {}, True),
        ("dep-merged-other-base", [merged_pr(5, base="main")], {"5": {"state": "OPEN"}}, False),
        ("dep-closed-completed", [], {"5": {"state": "CLOSED", "stateReason": "COMPLETED"}}, True),
        ("dep-closed-not-planned", [], {"5": {"state": "CLOSED", "stateReason": "NOT_PLANNED"}}, False),
        ("dep-missing", [], {}, False),
        ("dep-cross-repo", [merged_pr(5)], {}, False),
    ):
        with case(name):
            body = "Depends on acme/app#5" if name == "dep-cross-repo" else "Depends on #5"
            setup(name, issues=[issue(2, body=body)], merged=merged, states=states)
            p = tick()
            if picked:
                check(name, p.returncode == 0 and agent_branches() == ["agent/issue-2"]
                      and pushed(2) and not waits() and "2" not in tries().get("_waiting", {})
                      and clean(), p.stderr)
            else:
                text = waits()[0] if waits() else ""
                reason = ("not an issue in this repo" if name == "dep-cross-repo"
                          else "not as completed" if name == "dep-closed-not-planned"
                          else "#5 is not done yet (needs its `agent/issue-5` PR merged into `next`")
                check(name, p.returncode == 0 and not rows("claude") and cost() == 0
                      and len(waits()) == 1 and reason in text
                      and "repos/{owner}/{repo}/issues/2/comments" in api_rows("POST")[0]["argv"]
                      and not try_counts(tries()) and not edits() and not pushed(2)
                      and not calls("issue", "close") and clean(), f"{text!r} {p.stderr}")

    with case("dep-open-next-picked"):
        setup("dep-open-next-picked", issues=[issue(1, body="Depends on #5"), issue(2)],
              states={"5": {"state": "OPEN"}})
        p = tick()
        check("dep-open-next-picked", p.returncode == 0 and agent_branches() == ["agent/issue-2"]
              and len(waits()) == 1 and try_counts(tries()) == {"2": 1}
              and "1" in tries()["_waiting"] and clean(), p.stderr)

    with case("dep-cycle"):
        setup("dep-cycle", issues=[issue(1, body="Depends on #2"), issue(2, body="Depends on #1")],
              states={"1": {"state": "OPEN"}, "2": {"state": "OPEN"}})
        p = tick()
        check("dep-cycle", p.returncode == 0 and not rows("claude") and len(waits()) == 2
              and not try_counts(tries()) and clean(), p.stderr)

    with case("dep-empty-line"):
        setup("dep-empty-line", issues=[issue(1, body=(
            "## Goal\nFix it.\n\nDepends on #\n<!-- Add the number. -->\n"))])
        p = tick()
        check("dep-empty-line", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and not waits() and clean(), p.stderr)

    with case("dep-wait-once"):
        setup("dep-wait-once", issues=[issue(1, body="Depends on #5")],
              states={"5": {"state": "OPEN"}, "6": {"state": "OPEN"}})
        first = tick()
        second = tick()
        once = len(waits()) == 1 and tries()["_waiting"] == {"1": ["#5 open"]}
        fixture = json.loads((OUT / "fixture.json").read_text())
        fixture["issues"][0]["body"] = "Depends on #5, #6"
        (OUT / "fixture.json").write_text(json.dumps(fixture))
        third = tick()
        check("dep-wait-once", all(p.returncode == 0 for p in (first, second, third))
              and once and len(waits()) == 2 and "#5, #6 are not done yet" in waits()[1]
              and tries()["_waiting"] == {"1": ["#5 open", "#6 open"]}
              and not rows("claude") and not try_counts(tries()) and clean(), third.stderr)
        fixture["states"]["5"] = fixture["states"]["6"] = {"state": "CLOSED",
                                                           "stateReason": "COMPLETED"}
        (OUT / "fixture.json").write_text(json.dumps(fixture))
        p = tick()
        check("dep-wait-cleared-on-pick", p.returncode == 0
              and agent_branches() == ["agent/issue-1"] and len(waits()) == 2
              and tries()["_waiting"] == {} and clean(), p.stderr)

    with case("dep-wait-comment-fails"):
        setup("dep-wait-comment-fails", issues=[issue(1, body="Depends on #5"), issue(2)],
              states={"5": {"state": "OPEN"}})
        p = tick(TEST_API_FAIL="1")
        check("dep-wait-comment-fails", p.returncode == 0 and agent_branches() == ["agent/issue-2"]
              and "1" not in tries().get("_waiting", {}) and clean(), p.stderr)

    # Queued: one comment on each new issue that the walk did not reach.
    def queued() -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for r in api_rows("POST"):
            body = json.loads(r["stdin"])["body"]
            if body.startswith("**Agent worker** — queued."):
                n = next(re.fullmatch(r"repos/\{owner\}/\{repo\}/issues/(\d+)/comments", a)[1]
                         for a in r["argv"] if a.startswith("repos/"))
                found.setdefault(n, []).append(body)
        return found

    def set_issues(issues: list) -> None:
        fixture = json.loads((OUT / "fixture.json").read_text())
        fixture["issues"] = issues
        (OUT / "fixture.json").write_text(json.dumps(fixture))

    with case("queued"):
        setup("queued", issues=[issue(3), issue(1), issue(2)])
        p = tick(mode="nothing")
        q = queued()
        check("queued", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and sorted(q) == ["2", "3"] and all(len(v) == 1 for v in q.values())
              and "1 issue is ahead of this one" in q["2"][0]
              and "2 issues are ahead of this one" in q["3"][0]
              and "one at a time, oldest first" in q["2"][0]
              and re.search(r"At \d{4}-\d\d-\d\d \d\d:\d\d UTC", q["2"][0])
              and "cannot start" not in q["2"][0]
              and tries()["_queued"] == {"2": [], "3": []}
              and "_waiting" not in tries() and clean(), f"{q} {p.stderr}")
        before = len(rows("gh"))
        p = tick(mode="nothing")
        check("queued-once", p.returncode == 0 and len(queued()["2"]) == 1
              and len(queued()["3"]) == 1 and not any(
                  r["argv"][:2] in (["issue", "view"],) or "--head" in r["argv"]
                  and option(r["argv"], "--head") in ("agent/issue-2", "agent/issue-3")
                  for r in rows("gh")[before:]), p.stderr)
        set_issues([issue(1), issue(3)])
        p = tick(mode="nothing")
        check("queued-pruned", p.returncode == 0 and tries()["_queued"] == {"3": []}, p.stderr)
        set_issues([issue(1), issue(2), issue(3)])
        p = tick(mode="nothing")
        check("queued-relabeled", p.returncode == 0 and len(queued()["2"]) == 2
              and len(queued()["3"]) == 1, p.stderr)

    with case("queued-dep"):
        setup("queued-dep", issues=[issue(1), issue(2, body="Depends on #5")],
              states={"5": {"state": "OPEN"}, "6": {"state": "OPEN"}})
        p = tick()
        text = queued().get("2", [""])[0]
        check("queued-dep", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and "1 issue is ahead" in text
              and "It cannot start yet: #5 is not done yet (needs its `agent/issue-5` PR "
                  "merged into `next`, or the issue closed as completed)." in text
              and tries()["_queued"] == {"2": ["#5 open"]}
              and tries()["_waiting"] == {"2": ["#5 open"]} and not waits(), f"{text!r} {p.stderr}")
        fixture = json.loads((OUT / "fixture.json").read_text())
        fixture["prs"] = [{"headRefName": "agent/issue-1", "body": "Fixes #1"}]
        (OUT / "fixture.json").write_text(json.dumps(fixture))
        p = tick()
        check("queued-dep-no-repeat", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and not waits() and len(queued()["2"]) == 1, p.stderr)
        fixture["issues"][1]["body"] = "Depends on #5, #6"
        (OUT / "fixture.json").write_text(json.dumps(fixture))
        p = tick()
        check("queued-dep-changed", p.returncode == 0 and len(waits()) == 1
              and "#5, #6 are not done yet" in waits()[0] and len(queued()["2"]) == 1
              and tries()["_waiting"] == {"2": ["#5 open", "#6 open"]}, p.stderr)

    with case("queued-dep-invalid"):
        setup("queued-dep-invalid", issues=[issue(1), issue(2, body="Depends on acme/app#5 @acme-maintainer")])
        p = tick()
        text = queued().get("2", [""])[0]
        check("queued-dep-invalid", p.returncode == 0 and "It cannot start yet: the `Depends on` "
              "line names something that is not an issue in this repo" in text
              and "@acme" not in text and tries()["_queued"] == {"2": ["invalid"]}
              and tries()["_waiting"] == {"2": ["invalid"]}, f"{text!r} {p.stderr}")

    with case("queued-skips"):
        setup("queued-skips", issues=[issue(1), issue(2, labels=("agent:needs-human",)),
                                      issue(3), issue(4), issue(5)],
              prs=[{"headRefName": "agent/issue-3", "body": "Fixes #3"}],
              merged=[merged_pr(4, base="main")])
        TRIES.write_text(json.dumps({"5": 2}))
        p = tick(mode="nothing")
        check("queued-skips", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and not queued() and "_queued" not in tries(), f"{queued()} {p.stderr}")

    with case("queued-cap"):
        setup("queued-cap", issues=[issue(n) for n in range(1, 14)])
        p = tick(mode="nothing")
        first = sorted(queued(), key=int)
        p2 = tick(mode="nothing")
        q = queued()
        check("queued-cap", p.returncode == 0 and p2.returncode == 0
              and first == [str(n) for n in range(2, 12)]
              and sorted(q, key=int) == [str(n) for n in range(2, 14)]
              and all(len(v) == 1 for v in q.values())
              and "11 issues are ahead" in q["12"][0] and "12 issues are ahead" in q["13"][0],
              f"{first} {sorted(q)}")

    with case("queued-comment-fails"):
        setup("queued-comment-fails", issues=[issue(1), issue(2), issue(3)])
        p = tick(mode="nothing", TEST_QUEUED_FAIL="1")
        status = [b for b in posts() if b.startswith("**Agent worker** — try 1 of 2")]
        check("queued-comment-fails", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and len([r for r in api_rows("POST") if "queued" in r["stdin"]]) == 1
              and "_queued" not in tries() and len(status) == 1
              and any("agent made no change" in b for b in patches())
              and label_edit(add=("agent:running",)) and label_edit(remove=("agent:running",))
              and clean(), p.stderr)
        p = tick(mode="nothing")
        check("queued-comment-retried", p.returncode == 0 and sorted(queued()) == ["2", "3"]
              and tries()["_queued"] == {"2": [], "3": []}, p.stderr)

    # Auto-close: a merged worker PR closes its issue, and the issue is not picked again.
    with case("close-merged"):
        setup("close-merged", issues=[issue(1, labels=("agent:complete", "agent:needs-human")),
                                      issue(2)], merged=[merged_pr(1, number=7)])
        TRIES.write_text(json.dumps({"1": 1, "_waiting": {"1": ["#5 open"]}}))
        p = tick()
        closes = calls("issue", "close")
        check("close-merged", p.returncode == 0 and closes == [["issue", "close", "1",
                                                              "--reason", "completed"]]
              and "Done: PR #7 merged into `next`." in posts()
              and label_edit(1, remove=("agent:needs-human",))
              and not any("agent:complete" in removes(a) for a in edits() if a[2] == "1")
              and agent_branches() == ["agent/issue-2"] and tries()["_waiting"] == {}
              and try_counts(tries()) == {"1": 1, "2": 1} and clean(), p.stderr)

    with case("merged-other-base"):
        setup("merged-other-base", issues=[issue(1)], merged=[merged_pr(1, base="main")])
        TRIES.write_text(json.dumps({"1": 1}))
        p = tick()
        check("merged-other-base-not-closed-not-repicked", p.returncode == 0
              and not calls("issue", "close") and not rows("claude") and cost() == 0
              and try_counts(tries()) == {"1": 1} and clean(), p.stderr)

    with case("close-fails"):
        setup("close-fails", issues=[issue(1), issue(2)], merged=[merged_pr(1)])
        TRIES.write_text(json.dumps({"1": 1}))
        p = tick(TEST_CLOSE_FAIL="1")
        check("close-fails-tick-goes-on", p.returncode == 0 and len(calls("issue", "close")) == 1
              and agent_branches() == ["agent/issue-2"] and pushed(2) and clean(), p.stderr)

    with case("close-cap"):
        setup("close-cap", issues=[issue(n) for n in range(1, 13)],
              merged=[merged_pr(n, number=100 + n) for n in range(1, 13)])
        p = tick()
        check("close-cap", p.returncode == 0 and len(calls("issue", "close")) == 10
              and not rows("claude") and clean(), p.stderr)

    with case("merged-list-fails"):
        setup("merged-list-fails", issues=[issue(1)])
        p = tick(TEST_MERGED_FAIL="1")
        check("merged-list-fails-closed", p.returncode == 0 and not calls("issue", "close")
              and not rows("claude") and cost() == 0 and clean(), p.stderr)
    def hold(path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.open("a")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh

    def claim_file(n: int) -> Path:
        return TRIES.parent / "agent-claims" / f"issue-{n}.lock"

    with case("claim-held-skipped"):
        setup("claim-held-skipped", issues=[issue(1), issue(2)])
        with hold(claim_file(1)):
            p = tick()
        check("claim-held-skipped", p.returncode == 0 and agent_branches() == ["agent/issue-2"]
              and "issue #1: skipped; another worker has it" in p.stdout
              and try_counts(tries()) == {"2": 1} and pushed(2) and clean(), p.stderr)

    with case("claim-recheck"):
        setup("claim-recheck", issues=[issue(1), issue(2)])
        p = tick(TEST_RACE_PUSH="agent/issue-1")
        check("claim-recheck", p.returncode == 0 and (OUT / "raced").exists()
              and agent_branches() == ["agent/issue-2"]
              and "issue #1: skipped after the claim; its branch was pushed" in p.stdout
              and try_counts(tries()) == {"2": 1}
              and clean(), p.stdout + p.stderr)

    with case("repair-skips-live"):
        setup("repair-skips-live", issues=[], running=[{"number": 1}])
        TRIES.write_text(json.dumps({"1": 1}))
        with hold(claim_file(1)):
            p = tick()
        check("repair-skips-live", p.returncode == 0 and not edits() and not posts()
              and "nothing to do" in p.stdout and clean(), p.stderr)

    with case("housekeeping-once"):
        setup("housekeeping-once", issues=[issue(1), issue(2), issue(4)],
              merged=[merged_pr(1)], running=[{"number": 3}])
        with hold(TRIES.parent / "agent-housekeeping.lock"):
            p = tick()
        check("housekeeping-once", p.returncode == 0
              and "housekeeping: another worker is doing it" in p.stdout
              and not calls("issue", "close") and not calls("issue", "list", "--label", "agent:running")
              and not any(b.startswith("**Agent worker** — queued") for b in posts())
              and agent_branches() == ["agent/issue-2"] and pushed(2) and clean(), p.stderr)

    with case("lane-invalid"):
        setup("lane-invalid")
        p = tick(HARNESS_WORKER_LANE="8")
        check("lane-invalid", p.returncode == 1 and "HARNESS_WORKER_LANE" in p.stderr
              and not rows("claude") and clean(), p.stderr)

    with case("lane-own-lock"):
        setup("lane-own-lock")
        with hold(TRIES.parent / "agent-worker.lock"):
            p = tick(HARNESS_WORKER_LANE="1")
        check("lane-own-lock", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and pushed(1) and clean(), p.stderr)

    with case("parallel-distinct-issues"):
        setup("parallel-distinct-issues", issues=[issue(1), issue(2)])
        with worker(mode="slow-commit") as first:
            wait_for(lambda: len(rows("claude")) == 1)
            with worker(mode="slow-commit", HARNESS_WORKER_LANE="1") as second:
                out2, err2 = second.communicate(timeout=90)
            out1, err1 = first.communicate(timeout=90)
        check("parallel-distinct-issues", first.returncode == 0 and second.returncode == 0
              and sorted(agent_branches()) == ["agent/issue-1", "agent/issue-2"]
              and "issue #1: skipped; another worker has it" in out2
              and pushed(1) and pushed(2) and try_counts(tries()) == {"1": 1, "2": 1}
              and clean(), err1 + err2)

    # ---------------------------------------------------- merge conflicts
    def conflict(name: str, issues: list | None = None, clean_merge: bool = False,
                 view: dict | None = None, **fields: object) -> str:
        """Issue 1 has an open PR #9 that conflicts with next. Returns the PR's head.

        A person's later commit on the PR waits in the remote branch `person`."""
        setup(name, issues=issues or [issue(1), issue(2)])
        def commit(text: str, path: str = "work.txt") -> None:
            (REPO / path).write_text(text)
            git(REPO, "add", path)
            git(REPO, "commit", "-qm", text.strip())
        git(REPO, "checkout", "-q", "-b", "agent/issue-1", "origin/next")
        commit("acme PR side\n")
        head = git(REPO, "rev-parse", "HEAD")
        git(REPO, "push", "-q", "origin", "agent/issue-1")
        commit("a person\n", "person.txt")
        git(REPO, "push", "-q", "origin", "HEAD:person")
        git(REPO, "checkout", "-q", "-B", "next", "origin/next")
        commit("acme base side\n", "other.txt" if clean_merge else "work.txt")
        git(REPO, "push", "-q", "origin", "next")
        git(REPO, "checkout", "-q", "main")
        git(REPO, "branch", "-qD", "agent/issue-1", "next")
        global BASES
        BASES = git(BARE, "show-ref", "--heads", "main", "next")
        data = json.loads((OUT / "fixture.json").read_text())
        data["prs"] = [{"number": 9, "state": "OPEN", "isDraft": False, "mergeable": "CONFLICTING",
                        "baseRefName": "next", "headRefName": "agent/issue-1",
                        "isCrossRepository": False, **fields}]
        data["view"] = view or {}
        (OUT / "fixture.json").write_text(json.dumps(data))
        return head

    def resolve(mode: str = "resolve", gate: str = "scripts/gate.sh",
                **extra: str) -> subprocess.CompletedProcess:
        return tick(mode, gate, HARNESS_WORKER_RESOLVE_CONFLICTS="1", **extra)

    def remote() -> str:
        return git(BARE, "rev-parse", "agent/issue-1")

    def pr_comments() -> list[str]:
        return [json.loads(r["stdin"])["body"] for r in api_rows("POST")
                if "repos/{owner}/{repo}/issues/9/comments" in r["argv"]]

    with case("conflict-off"):
        old = conflict("conflict-off")
        p = tick(gate="scripts/gate.sh")
        check("conflict-off", p.returncode == 0 and agent_branches() == ["agent/issue-2"]
              and remote() == old and not calls("pr", "view") and clean(), p.stderr)

    with case("conflict-resolved"):
        old = conflict("conflict-resolved")
        TRIES.write_text(json.dumps({"1": 1}))
        p = resolve()
        agents = rows("claude")
        parents = git(BARE, "log", "-1", "--format=%P", "agent/issue-1").split()
        check("conflict-resolved", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and agents[0]["start"] == old and parents == [old, git(BARE, "rev-parse", "next")]
              and git(BARE, "show", "agent/issue-1:work.txt") == "acme base and PR"
              and "`work.txt`" in agents[0]["argv"][1] and "Bash(git rm:*)" in str(agents[0]["argv"])
              and [r["head"] for r in rows("gate")] == [remote()]
              and not calls("pr", "create") and not pushed(2) and clean() and cost() == 0.25, p.stderr)
        check("conflict-reported", len(pr_comments()) == 1 and "`work.txt`" in pr_comments()[0]
              and remote() in pr_comments()[0] and len(commit_statuses()) == 1
              and any("resolving conflicts in PR #9" in b for b in posts())
              and "PR #9: conflicts resolved" in patches()[-1], str(posts()))
        check("conflict-labels", label_edit(add=("agent:running",), remove=("agent:needs-human",))
              and label_edit(add=("agent:complete",), remove=("agent:running", "agent:needs-human")),
              str(edits()))
        check("conflict-tries", agents[0]["tries"]["_conflicts"] == {"1": 1}
              and tries()["1"] == 1 and tries()["_conflicts"] == {}, str(tries()))

    human = [issue(1, labels=("agent:needs-human",)), issue(2)]
    for name, kw, env in (
            ("unknown", {"mergeable": "UNKNOWN"}, {}), ("mergeable", {"mergeable": "MERGEABLE"}, {}),
            ("draft", {"isDraft": True}, {}), ("fork", {"isCrossRepository": True}, {}),
            ("other-base", {"baseRefName": "main"}, {}), ("needs-human", {"issues": human}, {}),
            ("unlisted", {"issues": [issue(1, author="acme-stranger"), issue(2)]}, {}),
            ("changed", {"view": {"mergeable": "MERGEABLE"}}, {}),
            ("clean-probe", {"clean_merge": True}, {}), ("view-fails", {}, {"TEST_VIEW_FAIL": "1"})):
        with case(f"conflict-skip-{name}"):
            old = conflict(f"conflict-skip-{name}", **kw)
            p = resolve(mode="commit", **env)
            check(f"conflict-skip-{name}", p.returncode == 0 and remote() == old
                  and agent_branches() == ["agent/issue-2"] and pushed(2)
                  and not tries().get("_conflicts") and clean(), p.stdout + p.stderr)

    # mode, extra env, outcome text, needs a person at once, tries left on the count
    for name, mode, env, said, person, used in (
            ("markers", "resolve-markers", {}, "conflict markers are left", False, 1),
            ("drop", "resolve-drop", {}, "does not contain the base branch", False, 1),
            ("no-commit", "nothing", {}, "agent did not finish the merge", True, 1),
            ("edit-gate", "resolve-edit-gate", {}, "gate edited", True, 1),
            ("gate-fails", "resolve", {"TEST_GATE_FAIL": "1"}, "the fix agent changed nothing", True, 1),
            ("gate-hangs", "resolve", {"TEST_GATE_HANG": "1", "AGENT_WORKER_GATE_TIMEOUT": "3"},
             "gate timed out", False, 1),
            ("agent-error", "is_error", {}, "agent failed", False, 1),
            ("merged-during", "resolve", {"TEST_PR_MERGED": "1"}, "is not open now", False, 0)):
        with case(f"conflict-{name}"):
            old = conflict(f"conflict-{name}")
            p = resolve(mode, **env)
            check(f"conflict-{name}", p.returncode == int(name == "agent-error") and remote() == old
                  and said in patches()[-1] and not pr_comments() and not commit_statuses()
                  and tries()["_conflicts"] == {"1": used} and "1" not in try_counts(tries())
                  and (tries().get("_parked", []) == (["1"] if person else []))
                  and label_edit(add=("agent:needs-human",) if person else (),
                                 remove=("agent:running",)) and clean()
                  and cost() == (0.5 if name == "gate-fails" else 0.25)
                  and len(rows("claude")) == len(rows("gate")) + (name not in (
                      "gate-hangs", "merged-during"))
                  and (name != "gate-hangs" or grandchild_dead()),
                  f"{p.stderr} {patches()[-1:]} {tries()}")

    for name, mode, env in (("race-agent", "resolve-race", {}),
                            ("race-push", "resolve", {"TEST_RACE_VIEW": "1"})):
        with case(f"conflict-{name}"):
            conflict(f"conflict-{name}")
            p = resolve(mode, **env)
            check(f"conflict-{name}", p.returncode == 0 and remote() == git(BARE, "rev-parse", "person")
                  and "got a new commit" in patches()[-1] and tries()["_conflicts"] == {"1": 0}
                  and not pr_comments() and never_added("agent:needs-human") and clean(), p.stderr)

    with case("conflict-push-refused"):
        old = conflict("conflict-push-refused")
        hook = BARE / "hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        p = resolve()
        check("conflict-push-refused", p.returncode == 1 and remote() == old
              and "push failed" in patches()[-1] and clean(), p.stderr)

    red = {"TEST_GATE_FAIL_FILE": "work.txt=red"}
    with case("conflict-red-then-fixed"):
        old = conflict("conflict-red-then-fixed")
        path = OUT / "run.json"
        p = resolve("resolve-fix", HARNESS_RUN_STATUS_FILE=str(path), TEST_RUN_STATUS=str(path),
                    HARNESS_GATE_SLOTS_DIR=str(OUT), HARNESS_GATE_SLOTS="1", **red)
        agents, gates = rows("claude"), rows("gate")
        check("conflict-red-then-fixed", p.returncode == 0 and len(agents) == len(gates) == 2
              and gates[0]["head"] == agents[1]["start"] and gates[1]["head"] == remote() != old
              and git(BARE, "show", "agent/issue-1:work.txt") == "acme base and PR, fixed"
              and "gate line 49" in agents[1]["argv"][1] and "gate line 5\n" not in agents[1]["argv"][1]
              and cost() == 0.5 and tries()["_conflicts"] == {} and len(commit_statuses()) == 1
              and not any("gate failed" in b for b in posts())
              and "The first gate run failed" in pr_comments()[0] and clean(), p.stderr)
        check("conflict-agent-has-no-gate", not any(
            "Bash(scripts/gate.sh" in arg for a in agents for arg in a["argv"]), str(agents))

    with case("conflict-check"):
        conflict("conflict-check")
        p = resolve("resolve-fix", quick="scripts/check.sh", **red)
        prompts = [a["argv"][1] for a in rows("claude")]
        check("conflict-check", p.returncode == 0 and agent_tools() == [(False, True)] * 2
              and all("run the check as exactly `scripts/check.sh`" in text for text in prompts)
              and all("Do not run the gate" in text for text in prompts)
              and all(text.startswith("Before you edit files, read `AGENTS.md`") for text in prompts)
              and len(rows("gate")) == 2 and len(pr_comments()) == 1 and cost() == 0.5
              and clean(), p.stderr)

    with case("conflict-red-short-time"):
        old = conflict("conflict-red-short-time")
        # Time for the first agent (5 min + 20 min held back), and not for a second one.
        p = resolve("resolve-slower", TEST_GATE_FAIL="1",
                    HARNESS_WORKER_DEADLINE=str(time.time() + 25 * 60 + 18))
        check("conflict-red-short-time", p.returncode == 0 and len(rows("claude")) == 1
              and remote() == old and cost() == 0.25 and "gate failed" in patches()[-1]
              and any("The worker's gate failed" in b for b in posts()) and clean(), p.stderr)

    with case("conflict-fix-no-cost"):
        old = conflict("conflict-fix-no-cost")
        p = resolve("resolve-fix-crash", **red)
        check("conflict-fix-no-cost", p.returncode == 1 and len(rows("claude")) == 2
              and not COST.exists() and remote() == old and clean(), p.stderr)

    with case("conflict-no-cost"):
        old = conflict("conflict-no-cost")
        p = resolve("crash")
        check("conflict-no-cost", p.returncode == 1 and len(rows("claude")) == 1
              and not COST.exists() and remote() == old and clean(), p.stderr)

    with case("conflict-last-try"):
        old = conflict("conflict-last-try")
        TRIES.write_text(json.dumps({"_conflicts": {"1": 1}}))
        p = resolve(TEST_GATE_FAIL="1")
        check("conflict-last-try", p.returncode == 0 and remote() == old
              and tries()["_conflicts"] == {"1": 2} and tries()["_parked"] == ["1"]
              and label_edit(add=("agent:needs-human",), remove=("agent:running",)), p.stderr)

    with case("conflict-tries-used"):
        old = conflict("conflict-tries-used")
        TRIES.write_text(json.dumps({"_conflicts": {"1": 2}}))
        p = resolve(mode="commit")
        check("conflict-tries-used", p.returncode == 0 and remote() == old
              and agent_branches() == ["agent/issue-2"] and "tries are used" in p.stdout, p.stderr)

    with case("conflict-unparked"):
        old = conflict("conflict-unparked")
        TRIES.write_text(json.dumps({"1": 1, "_conflicts": {"1": 2}, "_parked": ["1"]}))
        p = resolve()
        check("conflict-unparked", p.returncode == 0 and remote() != old and pr_comments()
              and tries() == {**tries(), "1": 1, "_conflicts": {}, "_parked": []}, p.stderr)

    with case("conflict-count-pruned"):
        setup("conflict-count-pruned", issues=[])
        TRIES.write_text(json.dumps({"_conflicts": {"1": 1}}))
        p = resolve()
        check("conflict-count-pruned", p.returncode == 0 and tries()["_conflicts"] == {}, p.stderr)

    with case("conflict-killed-repaired"):
        setup("conflict-killed-repaired", issues=[], running=[{"number": 1}])
        TRIES.write_text(json.dumps({"1": 1, "_conflicts": {"1": 2}}))
        p = resolve()
        check("conflict-killed-repaired", p.returncode == 0 and "2 of 2" in posts()[0]
              and label_edit(add=("agent:needs-human",), remove=("agent:running",)), p.stderr)

    with case("conflict-run-status"):
        conflict("conflict-run-status")
        path = OUT / "run.json"
        p = resolve(HARNESS_RUN_STATUS_FILE=str(path), TEST_RUN_STATUS=str(path))
        check("conflict-run-status", p.returncode == 0 and phases("claude") == [("agent", 1, 9)]
              and phases("gate") == [("gate", 1, 9)] and phases("gh pr view")[-1:] == [("push", 1, 9)],
              f"{rows('phases')} {p.stderr}")

    with case("conflict-two-lanes"):
        conflict("conflict-two-lanes")
        with worker(mode="resolve-slow", HARNESS_WORKER_RESOLVE_CONFLICTS="1") as first:
            wait_for(lambda: len(rows("claude")) == 1)
            with worker(mode="commit", HARNESS_WORKER_LANE="1",
                        HARNESS_WORKER_RESOLVE_CONFLICTS="1") as second:
                out2, err2 = second.communicate(timeout=90)
            out1, err1 = first.communicate(timeout=90)
        check("conflict-two-lanes", first.returncode == 0 and second.returncode == 0
              and sorted(agent_branches()) == ["agent/issue-1", "agent/issue-2"]
              and "PR #9: skipped; another worker has issue #1" in out2
              and pushed(2) and len(pr_comments()) == 1 and clean(), err1 + err2)

    # ---------------------------------------------------- auto-merge
    AUTO = json.dumps({"gh": str(FAKEBIN / "gh"), "worker_script": ".claude/dev-loop/poll",
                       "enablement_file": ".agent/autonomy.yaml"})

    def merging(mode: str = "commit", gate: str = "scripts/gate.sh",
                **extra: str) -> subprocess.CompletedProcess:
        (OUT / "token").write_text("acme-app-token")
        return tick(mode, gate, **{"HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0", **extra})

    def merges() -> list[str]:
        return [next(x for x in a if x.startswith("sha=")).removeprefix("sha=")
                for a in calls("api", "-X", "PUT")]

    def next_parents() -> list[str]:
        return git(BARE, "log", "-1", "--format=%P", "next").split()

    def green(name: str, moved: bool = True, path: str = "", **kw: object) -> tuple[str, str]:
        """PR #9 of issue 1, recorded green. moved: next has a later commit that merges
        cleanly. path: the PR also changes this file. Returns the PR's head and next."""
        kw.setdefault("mergeable", "MERGEABLE")
        head = conflict(name, clean_merge=True, **kw)
        if path:
            git(REPO, "checkout", "-q", "-b", "tmp", head)
            (REPO / path).parent.mkdir(parents=True, exist_ok=True)
            (REPO / path).write_text("acme\n")
            git(REPO, "add", path)
            git(REPO, "commit", "-qm", "path")
            git(REPO, "push", "-q", "origin", "HEAD:agent/issue-1")
            head = git(REPO, "rev-parse", "HEAD")
            git(REPO, "checkout", "-q", "main")
            git(REPO, "branch", "-qD", "tmp")
        old = git(BARE, "rev-parse", "next^")
        if not moved:
            git(BARE, "update-ref", "refs/heads/next", old)
        TRIES.write_text(json.dumps({"_merge": {"1": {"head": head, "base": old, "tries": 0}}}))
        return head, git(BARE, "rev-parse", "next")

    with case("merge-new-pr"):
        setup("merge-new-pr")
        base = git(BARE, "rev-parse", "next")
        p = merging()
        head = git(BARE, "rev-parse", "agent/issue-1")
        check("merge-new-pr", p.returncode == 0 and merges() == [head] and next_parents() == [base, head]
              and len(rows("gate")) == 1 and "merged into `next`" in patches()[-1]
              and label_edit(add=("agent:complete",)), p.stderr + str(patches()[-1:]))
        check("merge-journal", json.loads(COST.read_text()).get("merged") == {
            "pr": 1, "sha": git(BARE, "rev-parse", "next"), "head": head, "base": base},
            COST.read_text())
        seen = rows("claude")[0]["argv"] + rows("gate")[0]["env_keys"]
        check("merge-env-hidden", not any("HARNESS_AUTO_MERGE" in x for x in seen))

    with case("merge-off"):
        setup("merge-off")
        p = tick(gate="scripts/gate.sh")
        check("merge-off", p.returncode == 0 and pushed() and not merges() and "_merge" not in tries()
              and clean(), p.stderr)

    with case("merge-needs-gate"):
        setup("merge-needs-gate")
        p = merging(gate="")
        check("merge-needs-gate", p.returncode == 0 and pushed() and not merges()
              and "auto-merge is off" in p.stderr, p.stderr)

    with case("merge-new-pr-refused"):  # the run still succeeds; a later tick tries again
        setup("merge-new-pr-refused")
        p = merging(TEST_MERGE_FAIL="403")
        check("merge-new-pr-refused", p.returncode == 0 and len(merges()) == 1
              and "not merged yet: GitHub refused the merge (HTTP 403)" in patches()[-1]
              and "1" in tries()["_merge"] and label_edit(add=("agent:complete",)), p.stderr)

    with case("merge-lost-answer"):
        setup("merge-lost-answer")
        p = merging(TEST_MERGE_LOST_ANSWER="1")
        check("merge-lost-answer", p.returncode == 0 and len(merges()) == 1
              and "merged into `next`" in patches()[-1], p.stderr)

    with case("merge-new-pr-trusted"):
        setup("merge-new-pr-trusted")
        p = merging(HARNESS_AUTO_MERGE=json.dumps({**json.loads(AUTO), "enablement_file": "work.txt"}))
        check("merge-new-pr-trusted", p.returncode == 0 and pushed() and not merges()
              and "a person must merge it" in patches()[-1], p.stderr)

    def asks(n: int = 1) -> tuple[list[str], int]:
        """The comments on PR n that ask for a person, and how often it got the label."""
        where = f"repos/{{owner}}/{{repo}}/issues/{n}/"
        return ([json.loads(r["stdin"])["body"].removeprefix("<!-- agent-worker: a person must act -->\n")
                 for r in api_rows("POST")
                 if r["argv"][3] == where + "comments" and "a person must" in r["stdin"]],
                sum(a[3] == where + "labels" and "labels[]=agent:needs-human" in a
                    for a in calls("api", "--method", "POST")))

    TRUSTED = json.dumps({**json.loads(AUTO), "enablement_file": "work.txt"})
    with case("ask-notify"):  # a new PR into the base: the label and the mention, one time
        setup("ask-notify")
        p = merging(HARNESS_AUTO_MERGE=TRUSTED, HARNESS_NOTIFY='["acme-lead"]')
        found, labeled = asks()
        check("ask-notify", len(found) == labeled == 1 and found[0].startswith("@acme-lead ") and "`work.txt`" in found[0]
              and "done" in tries()["_asks"]["1"], p.stdout + p.stderr)
        p = merging("is_error", HARNESS_AUTO_MERGE=TRUSTED, HARNESS_NOTIFY='["acme-lead"]')
        check("ask-once", asks() == (found, 1), p.stdout + p.stderr)

    for name, sends in (("fails", 2), ("lost", 1)):  # not made; made, but with no answer
        with case(f"ask-{name}"):
            setup(f"ask-{name}")
            p = merging(HARNESS_AUTO_MERGE=TRUSTED, TEST_COMMENT_FAIL=name)
            first = len(asks()[0])
            p = merging("is_error", HARNESS_AUTO_MERGE=TRUSTED, HARNESS_WORKER_IDENTITY="acme-worker[bot]")
            check(f"ask-{name}", first == 1 and len(asks()[0]) == sends and asks()[1] == 1
                  and "done" in tries()["_asks"]["1"], p.stdout + p.stderr)

    with case("ask-reopened"):  # not told before a person closed it: told when it opens again
        setup("ask-reopened")
        merging(HARNESS_AUTO_MERGE=TRUSTED, TEST_COMMENT_FAIL="1")
        path = OUT / "fixture.json"
        data = json.loads(path.read_text())
        early = []
        for view in ({"state": "CLOSED"}, {}):
            path.write_text(json.dumps({**data, "issues": [], "view": view}))
            p = merging(HARNESS_AUTO_MERGE=TRUSTED)
            early.append(len(asks()[0]))
        check("ask-reopened", early == [1, 2] and "done" in tries()["_asks"]["1"], f"{early} {p.stdout + p.stderr}")

    with case("ask-quoted"):  # the first try failed, and a person's comment has the same text
        setup("ask-quoted")
        merging(HARNESS_AUTO_MERGE=TRUSTED, TEST_COMMENT_FAIL="1")
        sent = [json.loads(r["stdin"])["body"] for r in api_rows("POST") if "a person must merge this" in r["stdin"]]
        data = json.loads((OUT / "fixture.json").read_text())
        data["comments"] = {"1": [{"login": "acme-dev", "type": "User", "at": "2026-02-01T00:00:00Z", "body": sent[0]}]}
        (OUT / "fixture.json").write_text(json.dumps(data))
        p = merging("is_error", HARNESS_AUTO_MERGE=TRUSTED)
        check("ask-quoted", len(asks()[0]) == 2 and "done" in tries()["_asks"]["1"], p.stdout + p.stderr)

    with case("ask-merge-lock-busy"):  # another merge runs when the PR opens: people are told at once
        setup("ask-merge-lock-busy")
        with (TRIES.parent / "agent-merge.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = merging(HARNESS_AUTO_MERGE=TRUSTED)
        check("ask-merge-lock-busy", len(asks()[0]) == 1 and not merges(), p.stdout + p.stderr)

    with case("ask-recovered"):  # the PR opens in a later run
        setup("ask-recovered")
        merging(HARNESS_AUTO_MERGE=TRUSTED, TEST_PR_FAIL="1")
        early = asks()
        p = merging(HARNESS_AUTO_MERGE=TRUSTED)
        check("ask-recovered", early == ([], 0) and len(asks()[0]) == asks()[1] == 1 and len(rows("claude")) == 1,
              p.stdout + p.stderr)

    with case("merge-no-answer"):
        green("merge-no-answer", moved=False)
        p = merging(TEST_MERGE_FAIL="none")
        check("merge-no-answer", p.returncode == 0 and len(merges()) == 1 and "(no answer)" in p.stdout,
              p.stdout + p.stderr)

    with case("merge-base-moves-in-gate"):
        green("merge-base-moves-in-gate")
        p = merging(TEST_GATE_PERSON="land")
        check("merge-base-moves-in-gate", p.returncode == 0 and len(rows("gate")) == 1 and not merges()
              and "next moved" in p.stdout and tries()["_merge"]["1"]["tries"] == 0, p.stdout + p.stderr)

    # A person acts on the PR during the gate.
    for name, view in (("draft", {"isDraft": True}), ("label", {"labels": [{"name": "agent:needs-human"}]}),
                       ("review", {"latestReviews": [{"state": "CHANGES_REQUESTED"}]})):
        with case(f"merge-in-gate-{name}"):
            head, _ = green(f"merge-in-gate-{name}")
            data = json.loads((OUT / "fixture.json").read_text())
            (OUT / "fixture.json").write_text(json.dumps({**data, "view_after_gate": view}))
            p = merging()
            check(f"merge-in-gate-{name}", p.returncode == 0 and len(rows("gate")) == 1 and not merges()
                  and remote() == head and "not merged: " in p.stdout, p.stdout + p.stderr)

    with case("merge-later-same-base"):
        head, base = green("merge-later-same-base", moved=False)
        p = merging()
        check("merge-later-same-base", p.returncode == 0 and merges() == [head]
              and next_parents() == [base, head] and not rows("gate") and not rows("claude")
              and cost() == 0, p.stdout + p.stderr)

    with case("merge-base-moved"):
        head, base = green("merge-base-moved")
        p = merging()
        new = git(BARE, "rev-parse", "agent/issue-1")
        check("merge-base-moved", p.returncode == 0 and merges() == [new] and new != head
              and git(BARE, "log", "-1", "--format=%P", new).split() == [head, base]
              and [r["head"] for r in rows("gate")] == [new] and next_parents() == [base, new]
              and not rows("claude") and cost() == 0, p.stdout + p.stderr)

    # A person holds the PR, or its head is not the recorded one: other work goes on.
    red = {"latestReviews": [{"state": "CHANGES_REQUESTED"}]}
    for name, kw in (("draft", {"view": {"isDraft": True}}), ("changes-requested", {"view": red}),
                     ("needs-human", {"issues": human}),
                     ("pr-label", {"view": {"labels": [{"name": "agent:needs-human"}]}}),
                     ("other-head", {"view": {"headRefOid": "0" * 40}}),
                     ("conflicting", {"mergeable": "CONFLICTING"})):
        with case(f"merge-hold-{name}"):
            green(f"merge-hold-{name}", **kw)
            p = merging("is_error")
            check(f"merge-hold-{name}", not merges() and not rows("gate")
                  and agent_branches() == ["agent/issue-2"] and clean(), p.stdout + p.stderr)

    for name, path in (("trusted", "scripts/helper.sh"), ("workflow", ".github/workflows/ci.yml")):
        with case(f"merge-{name}-path"):
            green(f"merge-{name}-path", path=path)
            p = merging()
            check(f"merge-{name}-path", p.returncode == 0 and not merges() and not rows("gate")
                  and len(pr_comments()) == 1 and f"`{path}`" in pr_comments()[0]
                  and tries()["_merge"] == {} and clean(), p.stdout + p.stderr)

    with case("merge-pr-broken"):  # the gate passes on next alone
        head, base = green("merge-pr-broken")
        p = merging(TEST_GATE_FAIL_FILE="work.txt=acme PR side")
        check("merge-pr-broken", p.returncode == 0 and not merges() and remote() == head
              and [r["head"] for r in rows("gate")][1:] == [base] and len(pr_comments()) == 1
              and "passes on next alone" in pr_comments()[0] and "gate line 49" in pr_comments()[0]
              and label_edit(add=("agent:needs-human",)) and "_broken_base" not in tries()
              and tries()["_merge"]["1"]["tries"] == 0 and clean(), p.stdout + p.stderr)

    with case("merge-base-broken"):
        head, base = green("merge-base-broken")
        p = merging(TEST_GATE_FAIL="1")
        first = len(rows("gate"))
        check("merge-base-broken", p.returncode == 0 and not merges() and first == 2
              and tries()["_broken_base"] == {"next": base} and len(pr_comments()) == 1
              and "auto-merge stopped" in pr_comments()[0] and never_added("agent:needs-human")
              and clean(), p.stdout + p.stderr)
        p = merging("is_error")  # the next tick does other work, and says nothing again
        check("merge-base-broken-stops", len(rows("gate")) == first and len(pr_comments()) == 1
              and agent_branches() == ["agent/issue-2"], p.stdout + p.stderr)

    with case("merge-tries-used"):
        head, base = green("merge-tries-used", moved=False)
        for _ in range(3):
            p = merging(TEST_MERGE_FAIL="403")
        check("merge-tries-used", len(merges()) == 3 and len(pr_comments()) == 1
              and label_edit(add=("agent:needs-human",)) and tries()["_merge"]["1"]["tries"] == 0,
              p.stdout + p.stderr)

    with case("merge-lock-busy"):
        green("merge-lock-busy")
        with (TRIES.parent / "agent-merge.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            p = merging("is_error")
        check("merge-lock-busy", not merges() and agent_branches() == ["agent/issue-2"]
              and "another worker is doing it" in p.stdout, p.stdout + p.stderr)

    for name, known in (("recorded", True), ("person", False)):
        with case(f"merge-resolved-{name}"):
            old = conflict(f"merge-resolved-{name}")
            if known:
                TRIES.write_text(json.dumps({"_merge": {"1": {
                    "head": old, "base": git(BARE, "rev-parse", "next^"), "tries": 0}}}))
            p = merging("resolve", HARNESS_WORKER_RESOLVE_CONFLICTS="1")
            check(f"merge-resolved-{name}", p.returncode == 0 and remote() != old
                  and merges() == ([remote()] if known else []), p.stdout + p.stderr)

    # ---------------------------------------------------- build rounds
    def rounds(mode: str = "commit", limits: dict | None = None, policy: dict | None = None,
               **extra: str) -> subprocess.CompletedProcess:
        (OUT / "token").write_text("acme-app-token")
        worker_policy = policy or {"kind": "standard", "gate": "scripts/gate.sh",
                                   "check": "scripts/check.sh", "rounds": "required"}
        off = {"size": 0, "lines": 0, "hours": 0}
        return tick(mode, **{"HARNESS_POLICY": json.dumps({**POLICY, "worker": worker_policy}),
                             "HARNESS_ROUND_LIMITS": json.dumps({**off, **(limits or {})}),
                             "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0",
                             "AGENT_WORKER_CHECKS_STAY": "0", "AGENT_WORKER_CHECKS_POLL": "0.1", **extra})

    def of(n: int, name: str = "one", more: str = "", **kw: object) -> dict:
        return issue(n, body=f"Do it.\n\nBuild round: {name}\n{more}", **kw)

    def change(ref: str, start: str, path: str, text: str = "acme\n", merge: bool = True,
               when: str = "") -> str:
        """Put a change to path on branch ref, as a merged PR or a direct commit."""
        env = {**GENV, **({"GIT_COMMITTER_DATE": when} if when else {})}
        def g(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=REPO, env=env, check=True, capture_output=True,
                                  text=True).stdout.strip()
        g("fetch", "-q", "origin")
        g("checkout", "-q", "--detach", start)
        tip = g("rev-parse", "HEAD")
        (REPO / path).parent.mkdir(parents=True, exist_ok=True)
        (REPO / path).write_text(text)
        g("add", path)
        g("commit", "-qm", f"Change {path}")
        if merge:
            side = g("rev-parse", "HEAD")
            g("checkout", "-q", "--detach", tip)
            g("merge", "-q", "--no-ff", "-m", f"Merge pull request #7 from acme/agent/issue-7 ({path})", side)
        g("push", "-q", "origin", f"HEAD:refs/heads/{ref}")
        g("checkout", "-q", "main")
        return git(BARE, "rev-parse", ref)

    def has_round(name: str = "one") -> bool:
        return f"refs/heads/round/{name}" in git(BARE, "for-each-ref", "--format=%(refname)").split("\n")

    def human_label() -> bool:
        return any(a[3].endswith("/issues/1/labels") and "labels[]=agent:needs-human" in a
                   for a in calls("api", "--method", "POST"))

    def testing_label() -> list[str]:
        """What the runs did with agent:testing, in order: the PR numbers, added (+) or removed (-)."""
        return [("+" if a[2] == "POST" else "-") + a[3].split("/")[4] for a in calls("api", "--method")
                if "labels[]=agent:testing" in a or a[3].endswith("/labels/agent:testing")]


    def fixture(**fields: object) -> None:
        path = OUT / "fixture.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))

    def pr_into(name: str, n: int = 2, number: int = 20, path: str = ".github/workflows/ci.yml",
                **fields: object) -> dict:
        """An open PR of issue n into this round. It changes path."""
        head = change(f"agent/issue-{n}", f"origin/round/{name}", path, merge=False)
        return {"number": number, "state": "OPEN", "headRefName": f"agent/issue-{n}", "baseRefName": f"round/{name}",
                "headRefOid": head, "mergeable": "MERGEABLE", "isDraft": False, "isCrossRepository": False, **fields}

    def filled(name: str, issues: list | None = None, n: int = 1, when: str = "", **kw: object) -> str:
        """round/one with n merged changes. Returns its head."""
        setup(name, issues=issues or [], **kw)
        head = "origin/next"
        for k in range(n):
            head = change("round/one", head, f"part{k}.txt", when=when)
        return head

    with case("round-first-issue"):
        setup("round-first-issue", issues=[of(1), of(2, "two")])
        base = git(BARE, "rev-parse", "next")
        p = rounds()
        head = git(BARE, "rev-parse", "agent/issue-1")
        check("round-first-issue", p.returncode == 0 and agent_branches() == ["agent/issue-1"]
              and option(calls("pr", "create")[0], "--base") == "round/one" and merges() == [head]
              and git(BARE, "log", "-1", "--format=%P", "round/one").split() == [base, head]
              and git(BARE, "rev-parse", "next") == base and not has_round("two"), p.stdout + p.stderr)
        check("round-check-priority", (OUT / "taskpolicy.txt").read_text().split()[1::2] == ["claude", "check.sh"])
        check("round-no-gate", not rows("gate") and len(rows("check")) == 1 and not commit_statuses()
              and agent_tools() == [(False, True)], str(agent_tools()))
        check("round-prompt", "Do not run the gate" not in option(rows("claude")[0]["argv"], "-p"))

    with case("round-check-red"):
        setup("round-check-red", issues=[of(1)])
        p = rounds(TEST_GATE_FAIL="1")
        check("round-check-red", not merges() and not pushed() and not rows("gate")
              and len(rows("check")) == 2 and len(rows("claude")) == 2
              and "The worker's check failed" in failure_comments()[0], p.stdout + p.stderr)

    for name, body in (("missing", "Do it."), ("empty", "Build round:\n<!-- Build round: x -->"),
                       ("bad", "Build round: Not Good"), ("two", "Build round: a\nBuild round: b")):
        with case(f"round-line-{name}"):
            setup(f"round-line-{name}", issues=[issue(1, body=body)])
            p = rounds()
            again = rounds()
            check(f"round-line-{name}", p.returncode == 0 and not rows("claude") and len(posts()) == 1
                  and "Build round: <name>" in posts()[0] and again.returncode == 0, p.stdout + p.stderr)

    with case("round-line-forms"):
        setup("round-line-forms", issues=[issue(1, body="- **Build round:** `one`\nDepends on #")])
        p = rounds()
        check("round-line-forms", p.returncode == 0 and has_round() and len(merges()) == 1, p.stderr)

    with case("round-needs-human-list"):  # no round has work: the tick ends early
        setup("round-needs-human-list", issues=[of(4, labels=("agent:needs-human",))])
        p = rounds()
        check("round-needs-human-list", p.returncode == 0 and "no build round has work" in p.stdout
              and tries()["_needs_human"] == [4], f"{tries()} {p.stdout + p.stderr}")

    with case("round-needs-auto-merge"):
        setup("round-needs-auto-merge", issues=[of(1)])
        p = rounds(HARNESS_AUTO_MERGE="")
        check("round-needs-auto-merge", p.returncode == 0 and not rows("claude") and not has_round()
              and "auto-merge" in p.stderr, p.stderr)

    with case("round-off-ignores-line"):
        setup("round-off-ignores-line", issues=[of(1)])
        p = tick(gate="scripts/gate.sh")
        check("round-off-ignores-line", p.returncode == 0 and len(rows("gate")) == 1 and not has_round()
              and option(calls("pr", "create")[0], "--base") == "next", p.stderr)

    with case("round-stays-active"):  # an older issue of another round waits
        filled("round-stays-active", issues=[of(1, "two"), of(2)])
        p = rounds()
        check("round-stays-active", agent_branches() == ["agent/issue-2"] and not rows("gate")
              and not has_round("two"), p.stdout + p.stderr)

    with case("round-skips-blocked"):  # the oldest issue waits for a later round
        setup("round-skips-blocked", issues=[of(1, "two", "Depends on #2"), of(2)],
              states={"2": {"state": "OPEN", "stateReason": None}})
        p = rounds()
        check("round-skips-blocked", agent_branches() == ["agent/issue-2"], p.stdout + p.stderr)

    with case("round-dependency"):
        filled("round-dependency", issues=[of(3, more="Depends on #1, #2")],
               merged=[{**merged_pr(1), "baseRefName": "round/one"}],
               states={"2": {"state": "CLOSED", "stateReason": "COMPLETED"}})
        p = rounds()
        check("round-dependency", agent_branches() == ["agent/issue-3"], p.stdout + p.stderr)

    with case("round-closes-issue"):
        filled("round-closes-issue", issues=[of(1), of(2)],
               merged=[{**merged_pr(1), "baseRefName": "round/one"}])
        p = rounds()
        check("round-closes-issue", [a[2] for a in calls("issue", "close")] == ["1"]
              and "merged into `round/one`" in posts()[0], p.stdout + p.stderr)

    # Each trigger, and just below it. Issue 9 can start, so "no work left" is not the reason.
    OLD, NOW = "2026-01-01T00:00:00Z", ""
    for name, n, limits, when, fires in (
            ("size", 2, {"size": 2}, NOW, True), ("size-below", 1, {"size": 2}, NOW, False),
            ("lines", 2, {"lines": 2}, NOW, True), ("lines-below", 1, {"lines": 2}, NOW, False),
            ("hours", 1, {"hours": 4}, OLD, True), ("hours-below", 1, {"hours": 4}, NOW, False),
            ("off", 3, {}, OLD, False)):
        with case(f"round-due-{name}"):
            head = filled(f"round-due-{name}", issues=[of(9)], n=n, when=when)
            base = git(BARE, "rev-parse", "next")
            p = rounds(limits=limits)
            if fires:
                good = (len(rows("gate")) == 1 and not rows("claude") and merges() == [head]
                        and next_parents() == [base, head] and not has_round() and "_landing" not in tries())
            else:
                good = agent_branches() == ["agent/issue-9"] and not rows("gate")
            check(f"round-due-{name}", p.returncode == 0 and good, p.stdout + p.stderr)

    with case("round-due-no-work"):
        head = filled("round-due-no-work", issues=[of(1, labels=("agent:needs-human",)), of(2, "two")])
        p = rounds()
        check("round-due-no-work", merges() == [head] and len(rows("gate")) == 1 and not rows("claude"),
              p.stdout + p.stderr)
        p = rounds()
        check("round-next-round", agent_branches() == ["agent/issue-2"] and has_round("two"),
              p.stdout + p.stderr)

    with case("round-empty-no-gate"):
        setup("round-empty-no-gate", issues=[])
        p = rounds(limits={"size": 1, "lines": 1, "hours": 1})
        check("round-empty-no-gate", p.returncode == 0 and not rows("gate") and not merges()
              and not calls("pr", "create"), p.stdout + p.stderr)

    with case("round-waits-for-live"):
        filled("round-waits-for-live", issues=[of(1), of(2)])
        claims = TRIES.parent / "agent-claims"
        claims.mkdir()
        with (claims / "issue-1.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            p = rounds(limits={"size": 1})
        check("round-waits-for-live", p.returncode == 0 and "waits for #1" in p.stdout and not rows("gate")
              and not rows("claude") and tries()["_landing"] == ["one"], p.stdout + p.stderr)
        p = rounds()  # still due, with the trigger off
        check("round-lands-after-live", len(rows("gate")) == 1 and len(merges()) == 1, p.stdout + p.stderr)

    with case("round-base-moved"):
        old = filled("round-base-moved")
        base = change("next", "origin/next", "person.txt", merge=False)
        p = rounds()
        head = merges()[0]
        check("round-base-moved", git(BARE, "log", "-1", "--format=%P", head).split() == [old, base]
              and [g["head"] for g in rows("gate")] == [head] and next_parents() == [base, head],
              p.stdout + p.stderr)

    with case("round-base-conflict"):
        filled("round-base-conflict")
        base = change("next", "origin/next", "part0.txt", "other\n", merge=False)
        p = rounds()
        check("round-base-conflict", p.returncode == 0 and not merges() and not rows("gate") and human_label()
              and "does not merge cleanly" in posts()[-1] and git(BARE, "rev-parse", "next") == base,
              p.stdout + p.stderr)

    with case("round-fixed"):
        old = filled("round-fixed")
        p = rounds(TEST_GATE_FAIL_FILE="work.txt=acme baseline")  # the fake agent changes work.txt
        new = merges()[0] if merges() else ""
        check("round-fixed", p.returncode == 0 and len(rows("gate")) == 2 and len(rows("claude")) == 1
              and new not in ("", old) and git(BARE, "rev-parse", "next^2") == new
              and agent_tools() == [(False, True)] and not human_label(), p.stdout + p.stderr)
        check("round-fix-prompt", "build round one" in option(rows("claude")[0]["argv"], "-p"))

    with case("round-red"):
        filled("round-red", issues=[of(2)])
        base = git(BARE, "rev-parse", "next")
        p = rounds(limits={"size": 1}, TEST_GATE_FAIL="1")
        check("round-red", p.returncode == 0 and len(rows("gate")) == 3 and len(rows("claude")) == 2
              and not merges() and git(BARE, "rev-parse", "next") == base and human_label()
              and "was not merged" in posts()[-1] and "gate line 49" in posts()[-1]
              and tries()["_rounds"]["one"]["tries"] == 0, p.stdout + p.stderr)
        data = json.loads((OUT / "fixture.json").read_text())
        data["prs"] = [{**json.loads((OUT / "created.json").read_text()), "number": 1, "state": "OPEN",
                        "mergeable": "MERGEABLE", "isDraft": False, "isCrossRepository": False,
                        "labels": [{"name": "agent:needs-human"}]}]
        (OUT / "fixture.json").write_text(json.dumps(data))
        p = rounds()
        check("round-held", p.returncode == 0 and len(rows("gate")) == 3 and len(rows("claude")) == 2
              and "waits for a person" in p.stdout, p.stdout + p.stderr)
        data["prs"][0]["labels"] = []
        (OUT / "fixture.json").write_text(json.dumps(data))
        p = rounds()
        check("round-released", len(rows("gate")) == 4 and len(merges()) == 1
              and len(calls("pr", "create")) == 1, p.stdout + p.stderr)

    for name, mode in (("nothing", "nothing"), ("empty-commit", "empty-fix")):
        with case(f"round-fix-{name}"):  # the same tree: no second gate, and a person at once
            head = filled(f"round-fix-{name}")
            p = rounds(mode, TEST_GATE_FAIL="1")
            check(f"round-fix-{name}", p.returncode == 0 and len(rows("gate")) == len(rows("claude")) == 1
                  and human_label() and not merges() and git(BARE, "rev-parse", "round/one") == head
                  and "the fix agent changed nothing" in posts()[-1] and "gate line 49" in posts()[-1]
                  and "Cannot fix the acme issue." in posts()[-1] and len(posts()) == 1, p.stdout + p.stderr)

    def held(name: str, issues: list, **kw: object) -> str:
        """round/one is red and its PR waits for a person. Returns its head."""
        head = filled(name, issues=issues, prs=[{
            "number": 9, "state": "OPEN", "headRefName": "round/one", "baseRefName": "next",
            "headRefOid": "", "mergeable": "MERGEABLE", "isDraft": False, "isCrossRepository": False,
            "labels": [{"name": "agent:needs-human"}]}], **kw)
        TRIES.write_text(json.dumps({"_landing": "one", "_rounds": {"one": {"tries": 0}}}))
        return head

    def reopened(name: str, **kw: object) -> str:
        """round/one, with its PR #9 open from an earlier run. Returns its head."""
        head = held(name, [], **kw)
        data = json.loads((OUT / "fixture.json").read_text())
        data["prs"][0]["labels"] = []
        (OUT / "fixture.json").write_text(json.dumps(data))
        return head

    with case("round-pr-after-gate"):  # GitHub shows an open PR as ready to merge
        filled("round-pr-after-gate")
        p = rounds()
        check("round-pr-after-gate", [g["pr_open"] for g in rows("gate")] == [False] and len(merges()) == 1
              and "full gate passed" in option(calls("pr", "create")[0], "--body")
              and not testing_label(), p.stdout + p.stderr)

    with case("round-pr-after-red-gates"):
        filled("round-pr-after-red-gates")
        p = rounds(TEST_GATE_FAIL="1")
        check("round-pr-after-red-gates", [g["pr_open"] for g in rows("gate")] == [False] * 3
              and "A person must act: gate failed" in option(calls("pr", "create")[0], "--body")
              and human_label(), p.stdout + p.stderr)

    with case("round-testing-label"):
        reopened("round-testing-label")
        p = rounds()
        check("round-testing-label", len(merges()) == 1 and testing_label() == ["+9", "-9"]
              and not calls("pr", "create"), p.stdout + p.stderr)

    with case("round-testing-label-red"):
        reopened("round-testing-label-red")
        p = rounds(TEST_GATE_FAIL="1")
        added = [a[3].split("/")[4] for a in calls("api", "--method", "POST") if "labels[]=agent:needs-human" in a]
        check("round-testing-label-red", testing_label() == ["+9", "-9"] and added == ["9"], p.stdout + p.stderr)

    with case("round-testing-label-term"):
        reopened("round-testing-label-term")
        (OUT / "token").write_text("acme-app-token")
        env = tick_env("commit", **{
            "HARNESS_POLICY": json.dumps({**POLICY, "worker": {
                "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh",
                "rounds": "required"}}),
            "HARNESS_AUTO_MERGE": AUTO, "TEST_GATE_HANG": "1"})
        proc = subprocess.Popen([WORKER_PYTHON, str(TARGET / "bin/agent-worker")], cwd=REPO, env=env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        end = time.monotonic() + 60
        while not (OUT / "grandchild.pid").exists() and time.monotonic() < end:
            time.sleep(0.1)
        proc.terminate()
        said = proc.communicate(timeout=60)[0]
        check("round-testing-label-term", testing_label() == ["+9", "-9"] and not merges()
              and not human_label(), said)

    with case("round-gate-timeouts"):  # no result: no red try, no fix agent, and not for ever
        filled("round-gate-timeouts")
        TRIES.write_text(json.dumps({"_rounds": {"one": {"tries": 1}}}))
        seen = []
        for _ in range(3):
            p = rounds(TEST_GATE_HANG="1", AGENT_WORKER_GATE_TIMEOUT="6")
            seen.append((tries()["_rounds"]["one"], human_label(), len(posts())))
        check("round-gate-timeouts", p.returncode == 0 and len(rows("gate")) == 3 and not rows("claude")
              and seen == [({"tries": 1, "timeouts": 1}, False, 0), ({"tries": 1, "timeouts": 2}, False, 0),
                           ({"tries": 0}, True, 1)] and grandchild_dead() and not merges(),
              f"{seen} {p.stdout + p.stderr}")
        check("round-timeout-comment", "do not merge it by hand" in posts()[0]
              and "merge this PR yourself" not in posts()[0] and "remove `agent:needs-human`" in posts()[0]
              and "do not merge it by hand" in option(calls("pr", "create")[0], "--body"), str(posts()))

    for name, env, count in (("red", {"TEST_GATE_FAIL": "1"}, 3),
                             ("timeout", {"TEST_GATE_HANG": "1", "AGENT_WORKER_GATE_TIMEOUT": "8"}, 1),
                             ("green", {}, 0)):
        with case(f"round-logs-{name}"):
            filled(f"round-logs-{name}")
            logs = OUT / "var/gate-logs"
            old = [logs / f"20200101T0000{k:02d}Z-round-1-1" for k in range(30)] + [logs / "acme"]
            for folder in old:
                folder.mkdir(parents=True)
            p = rounds(HARNESS_GATE_LOGS_DIR=str(logs), **({"TEST_GATE_LOG": "1"} if count else {}), **env)
            new = sorted(set(logs.iterdir()) - set(old))
            said = [f"var/gate-logs/{folder.name}" for folder in new]
            check(f"round-logs-{name}", p.returncode == 0 and len(new) == count
                  and WORKS[-1].get("gate_logs", []) == said and len(list(logs.iterdir())) == 31
                  and (logs / "acme").exists(), f"{WORKS} {new} {p.stdout + p.stderr}")
            for folder in new:
                text = (folder / "out__gate-test.log").read_text()
                check(f"round-logs-{name}-files", sorted(f.name for f in folder.iterdir())
                      == ["out__gate-test.log", "output.log"] and "gate starts" in (folder / "output.log").read_text()
                      and len(text) <= 1_000_000 and "acme test 7 failed [redacted]" in text, text[-200:])
            if name == "red":
                check("round-logs-comment", said and said[-1] in posts()[-1], str(posts()))

    with case("round-red-on-old-base"):  # the base moved: no fix agent and no try, then a new gate
        filled("round-red-on-old-base")
        p = rounds(TEST_GATE_PERSON="land", TEST_GATE_FAIL="1")
        check("round-red-on-old-base", "tests on the new next" in p.stdout and len(rows("gate")) == 1
              and not rows("claude") and not posts() and not merges() and not human_label()
              and tries()["_landing"] == ["one"] and tries()["_rounds"]["one"].get("tries", 0) == 0,
              p.stdout + p.stderr)
        p = rounds()
        check("round-old-base-then-green", len(rows("gate")) == 2 and len(merges()) == 1
              and not rows("claude"), p.stdout + p.stderr)

    with case("round-red-base-always-moves"):  # each free gate needs a counted one before it
        filled("round-red-base-always-moves")
        seen = []
        for _ in range(6):
            p = rounds(TEST_GATE_PERSON="land", TEST_GATE_FAIL="1")
            seen.append((len(rows("gate")), len(rows("claude"))))
            if human_label():
                break
        check("round-red-base-always-moves", human_label() and not merges()
              and seen == [(1, 0), (3, 1), (5, 2), (6, 2)], f"{seen}\n" + p.stdout + p.stderr)

    for person in ("merge", "squash", "close"):
        for gate in ("green", "red"):
            name = f"round-person-{person}-{gate}"
            with case(name):  # during the gate: no fix agent, push, comment or label
                (reopened if person == "close" else filled)(name)
                p = rounds(TEST_GATE_PERSON=person, **({"TEST_GATE_FAIL": "1"} if gate == "red" else {}))
                check(name, p.returncode == 0 and "a person merged or closed it" in p.stdout
                      and len(rows("gate")) == 1 and not rows("claude") and not merges() and not posts()
                      and not calls("pr", "create") and has_round() == (person != "squash")
                      and not any("labels[]=agent:needs-human" in a for a in calls("api", "--method", "POST"))
                      and tries().get("_rounds", {}).get("one", {}).get("tries", 0) == 0,
                      p.stdout + p.stderr)

    for person in ("merge", "squash", "close"):
        with case(f"round-person-{person}-stops-gate"):  # the gate would hang: only the look ends it
            (reopened if person == "close" else filled)(f"round-person-{person}-stops-gate")
            p = rounds(TEST_GATE_PERSON=person, TEST_GATE_HANG="1", AGENT_WORKER_ROUND_CHECK="0.5",
                       AGENT_WORKER_GATE_TIMEOUT="80", HARNESS_GATE_SLOTS_DIR=str(OUT), HARNESS_GATE_SLOTS="1")
            with (OUT / "gate-0.lock").open("a") as slot:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises when it is not free
            check(f"round-person-{person}-stops-gate", p.returncode == 0 and grandchild_dead()
                  and "a person merged or closed it during the run (gate stopped)" in p.stdout
                  and len(rows("gate")) == 1 and not rows("claude") and not merges() and not posts()
                  and not human_label() and tries().get("_rounds", {}).get("one", {}) in ({}, {"tries": 0}), p.stdout + p.stderr)

    with case("round-look-fails"):  # GitHub does not answer: the gate goes on, and says so
        setup("round-look-fails")
        probe = (
            "import importlib.machinery, sys, threading\n"
            "w = importlib.machinery.SourceFileLoader('w', sys.argv[1]).load_module()\n"
            "w.ROUND_CHECK = 0.01\n"
            "gone, done, looks = threading.Event(), threading.Event(), []\n"
            "def over():\n"
            "    looks.append(1)\n"
            "    if len(looks) < 3: raise w.subprocess.CalledProcessError(1, 'gh')\n"
            "    return len(looks) == 5\n"
            "w.watch_round(over, gone, done, 0)\n"
            "print(len(looks), gone.is_set())\n")
        p = subprocess.run([WORKER_PYTHON, "-c", probe, str(TARGET / "bin/agent-worker")], cwd=REPO,
                           env=GENV, capture_output=True, text=True, timeout=60)
        check("round-look-fails", p.stdout.split() == ["5", "True"]
              and p.stderr.count("could not look if the round is still open") == 2, p.stdout + p.stderr)

    with case("round-held-others-go-on"):
        head = held("round-held-others-go-on", [of(1), of(2, "two")])
        p = rounds()
        check("round-held-others-go-on", p.returncode == 0 and agent_branches() == ["agent/issue-2"]
              and has_round("two") and git(BARE, "rev-parse", "round/one") == head
              and not rows("gate") and "_landing" not in tries() and tries()["_held"] == {"one": 9},
              p.stdout + p.stderr)
        data = json.loads((OUT / "fixture.json").read_text())
        data["issues"] = [of(1)]
        (OUT / "fixture.json").write_text(json.dumps(data))
        (OUT / "merged.json").unlink()
        p = rounds()  # A new process: round two lands, round one stays as it is.
        check("round-held-other-lands", len(rows("gate")) == 1 and len(merges()) == 2
              and git(BARE, "rev-parse", "round/one") == head and not has_round("two"), p.stdout + p.stderr)

    with case("round-held-keeps-other-landing"):  # only the stopped round loses its claim
        held("round-held-keeps-other-landing", [])
        change("round/two", "origin/next", "two.txt")
        TRIES.write_text(json.dumps({"_landing": "two"}))
        p = rounds()
        check("round-held-keeps-other-landing", len(rows("gate")) == 1 and len(merges()) == 1
              and not has_round("two") and has_round("one"), p.stdout + p.stderr)

    with case("round-held-dependency"):  # #7 is closed, but its work is only in round one
        held("round-held-dependency", [of(2, "two", "Depends on #7"), of(3, "two")],
             states={"7": {"state": "CLOSED", "stateReason": "COMPLETED"}})
        p = rounds()
        check("round-held-dependency", agent_branches() == ["agent/issue-3"]
              and any("#7 is only in `round/one`" in t for t in posts()), p.stdout + p.stderr)

    with case("round-held-alone"):
        held("round-held-alone", [of(1)])
        p = rounds()
        check("round-held-alone", p.returncode == 0 and not rows("claude") and not rows("gate")
              and "waits for a person" in p.stdout, p.stdout + p.stderr)

    with case("round-merged-by-a-person"):  # its record must not make the next round of that name due
        filled("round-merged-by-a-person", issues=[of(1), of(2)])
        git(BARE, "update-ref", "refs/heads/next", "round/one")
        TRIES.write_text(json.dumps({"_landing": "one", "_rounds": {"one": {"tries": 0}}}))
        p = rounds()
        check("round-merged-by-a-person", agent_branches() == ["agent/issue-1"] and not rows("gate")
              and not tries()["_rounds"] and "_landing" not in tries(), p.stdout + p.stderr)

    def claimed(n: int):
        """The claim of issue n, held as if another lane works on it."""
        path = TRIES.parent / "agent-claims" / f"issue-{n}.lock"
        path.parent.mkdir(exist_ok=True)
        fh = path.open("a")
        fcntl.flock(fh, fcntl.LOCK_EX)
        return fh

    with case("rounds-limit"):  # one is full of running work: two starts only when there is a place
        filled("rounds-limit", issues=[of(1), of(2, "two")])
        with claimed(1):
            p = rounds()
            check("rounds-limit-1", not rows("claude") and not has_round("two"), p.stdout + p.stderr)
            p = rounds(limits={"active": 2})
            check("rounds-limit-2", agent_branches() == ["agent/issue-2"] and has_round("two")
                  and option(calls("pr", "create")[0], "--base") == "round/two", p.stdout + p.stderr)

    with case("rounds-no-place"):  # two rounds have changes, so a third must wait
        filled("rounds-no-place", issues=[of(1), of(2, "two"), of(3, "three")])
        change("round/two", "origin/next", "two.txt")
        with claimed(1), claimed(2):
            p = rounds(limits={"active": 2})
            check("rounds-no-place", not rows("claude") and not has_round("three"), p.stdout + p.stderr)
            p = rounds(limits={"active": 3})
            check("rounds-third-place", agent_branches() == ["agent/issue-3"], p.stdout + p.stderr)

    with case("rounds-gate-stops-only-its-round"):  # another lane gates round one
        filled("rounds-gate-stops-only-its-round", issues=[of(1), of(2, "two")])
        TRIES.write_text(json.dumps({"_landing": "one"}))  # as an older version wrote it
        with (TRIES.parent / "agent-merge-one.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = rounds(limits={"active": 3})
        check("rounds-gate-stops-only-its-round", agent_branches() == ["agent/issue-2"]
              and not rows("gate") and len(merges()) == 1, p.stdout + p.stderr)

    with case("rounds-gate-with-live-other"):  # work in round two does not hold back round one
        head = filled("rounds-gate-with-live-other", issues=[of(2, "two")])
        with claimed(2):
            p = rounds(limits={"active": 3})
        check("rounds-gate-with-live-other", merges() == [head] and len(rows("gate")) == 1,
              p.stdout + p.stderr)

    with case("rounds-land-in-turn"):  # the second round is gated with the first one merged in
        head = filled("rounds-land-in-turn")
        two = change("round/two", "origin/next", "two.txt")
        p = rounds(limits={"active": 3})
        first = git(BARE, "rev-parse", "next")
        (OUT / "merged.json").unlink()
        (OUT / "created.json").unlink()
        q = rounds(limits={"active": 3})
        landed = {head, two} & set(merges())
        check("rounds-land-in-turn", len(rows("gate")) == 2 and len(merges()) == 2 and len(landed) == 1
              and git(BARE, "log", "-1", "--format=%P", merges()[1]).split()[1] == first
              and rows("gate")[1]["head"] == merges()[1] and next_parents() == [first, merges()[1]]
              and "_landing" not in tries(), p.stdout + p.stderr + q.stdout + q.stderr)

    with case("rounds-base-moves-in-gate"):  # another round landed during the gate: no merge
        filled("rounds-base-moves-in-gate")
        with (TRIES.parent / "agent-merge.lock").open("a") as held_lock:  # it merges now
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            env = tick_env("commit", **{
                "HARNESS_POLICY": json.dumps({**POLICY, "worker": {
                    "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh",
                    "rounds": "required"}}),
                "HARNESS_ROUND_LIMITS": '{"size": 0, "lines": 0, "hours": 0, "active": 3}',
                "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"})
            (OUT / "token").write_text("acme-app-token")
            run_now = subprocess.Popen(["uv", "run", "--quiet", "--script", str(TARGET / "bin/agent-worker")], cwd=REPO, env=env, text=True,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            end = time.monotonic() + 60
            while not rows("gate") and time.monotonic() < end:
                time.sleep(0.1)
            change("next", "origin/next", "other.txt", merge=False)
        text = run_now.communicate(timeout=60)[0]
        take_works()
        check("rounds-base-moves-in-gate", not merges() and "next moved" in text
              and tries()["_landing"] == ["one"] and not human_label(), text)
        p = rounds()
        check("rounds-gates-again", len(rows("gate")) == 2 and len(merges()) == 1, p.stdout + p.stderr)

    if EXTRA:
        exec(compile(Path(EXTRA).read_text(), EXTRA, "exec"))  # It uses the helpers above.

    with case("rounds-old-start"):  # #7 is in next, but round two started before that
        setup("rounds-old-start", issues=[of(2, "two", "Depends on #7"), of(3, "two")],
              states={"7": {"state": "CLOSED", "stateReason": "COMPLETED"}})
        side = change("round/two", "origin/next", "two.txt").strip()
        change("next", "origin/next", "seven.txt")
        # The test's own merge into round two must not carry #7's name.
        tree = git(BARE, "rev-parse", f"{side}^{{tree}}")
        p1, p2 = git(BARE, "log", "-1", "--format=%P", side).split()
        plain = subprocess.run(["git", "commit-tree", tree, "-p", p1, "-p", p2, "-m",
                                "Merge pull request #8 from acme/agent/issue-8"], cwd=BARE, env=GENV,
                               check=True, capture_output=True, text=True).stdout.strip()
        git(BARE, "update-ref", "refs/heads/round/two", plain)
        p = rounds(limits={"active": 3})
        check("rounds-old-start", agent_branches() == ["agent/issue-3"]
              and any("which must land first" in t for t in posts()), p.stdout + p.stderr)

    with case("round-notify"):
        filled("round-notify")
        p = rounds(limits={"size": 1}, TEST_GATE_FAIL="1", HARNESS_NOTIFY='["acme-lead"]')
        check("round-notify", posts()[-1].startswith("@acme-lead ") and "Other rounds go on" in posts()[-1]
              and "`round/one`" in posts()[-1],
              p.stdout + p.stderr)

    with case("round-merge-refused"):
        filled("round-merge-refused")
        for _ in range(3):
            p = rounds(TEST_MERGE_FAIL="403")
        check("round-merge-refused", len(rows("gate")) == 1 and len(merges()) == 3 and human_label()
              and has_round(), p.stdout + p.stderr)

    with case("round-history-changed"):
        filled("round-history-changed")
        p = rounds("amend", TEST_GATE_FAIL="1")
        check("round-history-changed", len(rows("gate")) == 1 and not merges() and human_label()
              and "changed the history" in posts()[-1], p.stdout + p.stderr)

    with case("round-land-busy"):  # another round merges for longer than LAND_WAIT
        filled("round-land-busy")
        (OUT / "token").write_text("acme-app-token")
        env = tick_env(**{"HARNESS_POLICY": json.dumps({**POLICY, "worker": {
            "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh",
            "rounds": "required"}}), "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"})
        with (TRIES.parent / "agent-merge.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = run_patched("w.LAND_WAIT = 1", env)
        check("round-land-busy", p.returncode == 0 and len(rows("gate")) == 1 and not merges()
              and "another round merges now" in p.stdout, p.stdout + p.stderr)

    with case("round-trusted-path"):
        setup("round-trusted-path", issues=[])
        change("round/one", "origin/next", ".github/workflows/ci.yml")
        p = rounds(HARNESS_NOTIFY='["acme-lead"]', TEST_COMMENT_FAIL="1")  # the label is there, but nobody is told
        check("round-trusted-path", len(rows("gate")) == 1 and not merges() and human_label()
              and asks()[0][0].startswith("@acme-lead "), p.stdout + p.stderr)
        data = json.loads((OUT / "fixture.json").read_text())
        data["prs"] = [{"number": 1, "state": "OPEN", "headRefName": "round/one", "baseRefName": "next",
                        "headRefOid": "", "mergeable": "MERGEABLE", "isDraft": False, "isCrossRepository": False,
                        "labels": [{"name": "agent:needs-human"}]}]
        (OUT / "fixture.json").write_text(json.dumps(data))
        p = rounds(HARNESS_NOTIFY='["acme-lead"]')
        check("round-trusted-path-told", len(asks()[0]) == 2 and asks()[1] == 1 and "done" in tries()["_asks"]["1"],
              p.stdout + p.stderr)
        fixture(prs=[{**data["prs"][0], "labels": []}])  # a person removed the label
        p = rounds(HARNESS_NOTIFY='["acme-lead"]')
        check("round-trusted-path-label-removed", len(asks()[0]) == 2 and asks()[1] == 1 and len(rows("gate")) == 1,
              p.stdout + p.stderr)

    # ---- a worker PR into a round that only a person may merge: the round does not land
    for name, limits, state in (("no-work", {}, {}), ("size", {"size": 1}, {}), ("lines", {"lines": 1}, {}),
                                ("hours", {"hours": 1}, {}), ("claim", {}, {"_landing": ["one"]}),
                                ("red", {}, {"_rounds": {"one": {"tries": 1}}})):
        with case(f"blocked-{name}"):
            filled(f"blocked-{name}", when="2026-01-01T00:00:00Z")
            fixture(prs=[pr_into("one")])
            TRIES.write_text(json.dumps(state))
            for _ in range(3 if name == "no-work" else 1):
                p = rounds(limits=limits, HARNESS_NOTIFY='["acme-lead"]')
            found, labeled = asks(20)
            check(f"blocked-{name}", p.returncode == 0 and not rows("gate") and not merges() and has_round()
                  and not tries().get("_landing") and tries()["_blocked"] == {"one": [20]}, p.stdout + p.stderr)
            check(f"blocked-{name}-ask", len(found) == labeled == 1 and found[0].startswith("@acme-lead ")
                  and "`round/one` does not land while" in found[0], str(found))
            fixture(prs=[])  # a person closed it
            p = rounds(limits=limits)
            check(f"blocked-{name}-ends", len(rows("gate")) == 1 and len(merges()) == 1 and tries()["_blocked"] == {},
                  p.stdout + p.stderr)

    with case("blocked-merged"):  # its work is in the round now, so a person must also merge the round
        filled("blocked-merged")
        fixture(prs=[pr_into("one")])
        p = rounds()
        early = len(rows("gate"))
        change("round/one", "origin/round/one", ".github/workflows/ci.yml")
        fixture(prs=[])
        p = rounds()
        check("blocked-merged", early == 0 and len(rows("gate")) == 1 and not merges() and len(asks()[0]) == 1,
              p.stdout + p.stderr)

    with case("blocked-other-lands"):  # it holds no place, also with a limit of 1
        filled("blocked-other-lands", when="2026-01-01T00:00:00Z")
        change("round/two", "origin/next", "two.txt")
        fixture(prs=[pr_into("one")])
        p = rounds(limits={"active": 1})
        check("blocked-other-lands", len(merges()) == 1 and has_round() and not has_round("two"), p.stdout + p.stderr)

    with case("blocked-work-goes-on"):  # its other issues go on, also above round_size
        filled("blocked-work-goes-on", issues=[of(3), of(4, "two")])
        fixture(prs=[pr_into("one")])
        p = rounds(limits={"size": 1, "active": 1})
        check("blocked-work-goes-on", agent_branches() == ["agent/issue-3"] and len(merges()) == 1
              and not rows("gate"), p.stdout + p.stderr)

    with case("blocked-only-that-pr"):  # nothing to land yet, but people are told
        setup("blocked-only-that-pr", issues=[of(2), of(4, "two")])
        git(BARE, "update-ref", "refs/heads/round/one", "next")
        fixture(prs=[pr_into("one")])
        p = rounds(limits={"active": 1})
        check("blocked-only-that-pr", agent_branches() == ["agent/issue-4"] and len(asks(20)[0]) == 1
              and tries()["_blocked"] == {"one": [20]}, p.stdout + p.stderr)

    with case("blocked-two"):
        filled("blocked-two")
        both = [pr_into("one"), pr_into("one", 3, 21, "scripts/helper.sh")]
        fixture(prs=both)
        p = rounds()
        first = tries()["_blocked"]
        fixture(prs=both[1:])
        p = rounds()
        check("blocked-two", first == {"one": [20, 21]} and tries()["_blocked"] == {"one": [21]} and not rows("gate"),
              p.stdout + p.stderr)

    def conflict_into_round(name: str) -> str:
        """round/one waits for the protected PR #20, which conflicts with it. Returns the PR's head."""
        filled(name, issues=[of(2), of(4, "two")])
        pr = pr_into("one", mergeable="CONFLICTING")
        head = change("agent/issue-2", "origin/agent/issue-2", "work.txt", text="acme PR side\n", merge=False)
        fixture(prs=[{**pr, "headRefOid": head}])
        change("round/one", "origin/round/one", "work.txt", text="acme base side\n")
        return head

    with case("blocked-conflict"):  # an agent resolves it, and a person still merges it
        head = conflict_into_round("blocked-conflict")
        p = rounds("resolve", limits={"active": 1}, HARNESS_WORKER_RESOLVE_CONFLICTS="1")
        new = git(BARE, "rev-parse", "agent/issue-2")
        check("blocked-conflict", agent_branches() == ["agent/issue-2"] and new != head and not merges()
              and not rows("gate") and len(asks(20)[0]) == 1, p.stdout + p.stderr)
        data = json.loads((OUT / "fixture.json").read_text())
        fixture(prs=[{**data["prs"][0], "headRefOid": new, "mergeable": "MERGEABLE"}])
        p = rounds(limits={"active": 1}, HARNESS_WORKER_RESOLVE_CONFLICTS="1")
        check("blocked-conflict-resolved", agent_branches()[1:] == ["agent/issue-4"] and not rows("gate")
              and tries()["_blocked"] == {"one": [20]}, p.stdout + p.stderr)

    with case("blocked-conflict-off"):  # nothing can run in the round: it holds no place
        conflict_into_round("blocked-conflict-off")
        p = rounds(limits={"active": 1})
        check("blocked-conflict-off", agent_branches() == ["agent/issue-4"] and not rows("gate"), p.stdout + p.stderr)

    with case("blocked-push-lock"):  # a run merges a round now: no push to a PR into a round
        head = conflict_into_round("blocked-push-lock")
        (OUT / "token").write_text("acme-app-token")
        env = tick_env("resolve", **{"HARNESS_POLICY": json.dumps({**POLICY, "worker": {
            "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh",
            "rounds": "required"}}), "HARNESS_AUTO_MERGE": AUTO, "HARNESS_WORKER_RESOLVE_CONFLICTS": "1"})
        with (TRIES.parent / "agent-open-pr.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = run_patched("w.LAND_WAIT = 1", env)
        take_works()
        check("blocked-push-lock", len(rows("claude")) == 1 and git(BARE, "rev-parse", "agent/issue-2") == head
              and ends() == ["conflict: deferred/merge_busy"] and tries()["_conflicts"].get("2", 0) == 0, p.stdout + p.stderr)

    with case("blocked-merge-push-lock"):  # the same for a green PR that needs the new round: no try is used
        head = filled("blocked-merge-push-lock", issues=[of(2)])
        pr = pr_into("one", path="plain.txt")
        fixture(prs=[pr])
        change("round/one", "origin/round/one", "later.txt")
        TRIES.write_text(json.dumps({"_merge": {"2": {"head": pr["headRefOid"], "base": head, "kind": "check", "tries": 0}}}))
        (OUT / "token").write_text("acme-app-token")
        env = tick_env(**{"HARNESS_POLICY": json.dumps({**POLICY, "worker": {
            "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh",
            "rounds": "required"}}), "HARNESS_AUTO_MERGE": AUTO})
        with (TRIES.parent / "agent-open-pr.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = run_patched("w.LAND_WAIT = 1", env)
        take_works()
        check("blocked-merge-push-lock", ends() == ["merge: deferred/merge_busy"] and len(rows("check")) == 1
              and tries()["_merge"]["2"]["tries"] == 0 and git(BARE, "rev-parse", "agent/issue-2") == pr["headRefOid"],
              p.stdout + p.stderr)

    with case("blocked-file-name"):  # a name that is not UTF-8: only its round waits
        filled("blocked-file-name", when="2026-01-01T00:00:00Z")
        change("round/two", "origin/next", "two.txt")
        blob = git(BARE, "rev-parse", "next:work.txt")
        tree = subprocess.run([REAL_GIT, "mktree", "-z"], cwd=BARE, env=GENV, check=True, capture_output=True,
                              input=f"100644 blob {blob}\t".encode() + b"bad\xff.txt\0").stdout.decode().strip()
        head = git(BARE, "commit-tree", tree, "-p", "round/one", "-m", "Acme name")
        git(BARE, "update-ref", "refs/heads/agent/issue-2", head)
        fixture(prs=[pr_into("one", 3, 21, "plain.txt"),
                     {"number": 20, "state": "OPEN", "headRefName": "agent/issue-2", "baseRefName": "round/one",
                      "headRefOid": head, "mergeable": "MERGEABLE", "isDraft": False, "isCrossRepository": False}])
        p = rounds(limits={"active": 2})
        check("blocked-file-name", p.returncode == 0 and tries()["_blocked"] == {"one": [20]} and has_round()
              and not has_round("two") and list(tries()["_unread"]) == ["20"], p.stdout + p.stderr)

    with case("blocked-long-list"):  # the PR is not in the first 1000: its round takes no other round's place
        filled("blocked-long-list", when="2026-01-01T00:00:00Z")
        change("round/two", "origin/next", "two.txt")
        other = {"state": "OPEN", "headRefName": "acme", "baseRefName": "main", "headRefOid": "", "mergeable": "UNKNOWN",
                 "isDraft": False, "isCrossRepository": False}
        fixture(prs=[*({**other, "number": 100 + k} for k in range(1000)), pr_into("one")])
        p = rounds(limits={"active": 1})
        check("blocked-long-list", has_round() and not has_round("two") and len(merges()) == 1, p.stdout + p.stderr)

    with case("blocked-opens-late"):  # after the tick's list of PRs, before the gate
        filled("blocked-opens-late")
        fixture(late_prs=[pr_into("one")])
        p = rounds()
        check("blocked-opens-late", p.returncode == 0 and not rows("gate") and not tries().get("_landing")
              and len(asks(20)[0]) == 1, p.stdout + p.stderr)

    with case("blocked-opens-in-gate"):  # the green gate counts for later
        filled("blocked-opens-in-gate")
        fixture(gate_prs=[pr_into("one")])
        p = rounds()
        early = (len(rows("gate")), len(merges()), len(calls("pr", "create")))
        fixture(gate_prs=[])
        p = rounds()
        check("blocked-opens-in-gate", early == (1, 0, 0) and len(rows("gate")) == 1 and len(merges()) == 1,
              f"{early} {p.stdout + p.stderr}")

    with case("blocked-merged-in-gate"):  # the round without that work must not land
        filled("blocked-merged-in-gate")
        late = change("late", "origin/round/one", ".github/workflows/ci.yml")
        p = rounds(TEST_GATE_PERSON="late", TEST_LATE_TREE=git(BARE, "rev-parse", f"{late}^{{tree}}"))
        check("blocked-merged-in-gate", not merges() and has_round(), p.stdout + p.stderr)

    for name in ("fail", "empty"):  # no complete list: nothing lands, and other work goes on
        with case(f"blocked-look-{name}"):
            filled(f"blocked-look-{name}", issues=[of(4, "two")])
            p = rounds(limits={"active": 2}, TEST_FRESH=name)
            check(f"blocked-look-{name}", p.returncode == 0 and not rows("gate") and "could not read the open PRs" in p.stderr
                  and agent_branches() == ["agent/issue-4"] and not tries().get("_landing"), p.stdout + p.stderr)

    with case("blocked-unread"):  # the files of one PR cannot be read
        filled("blocked-unread")
        fixture(prs=[pr_into("one", headRefOid="1" * 40)])
        p = rounds()
        early = (asks(20), list(tries()["_unread"]))
        TRIES.write_text(json.dumps({**tries(), "_unread": {"20": time.time() - 3700}}))
        for _ in range(2):
            p = rounds()
        check("blocked-unread", early == (([], 0), ["20"]) and not rows("gate") and len(asks(20)[0]) == 1
              and "cannot read" in asks(20)[0][0], f"{early} {p.stdout + p.stderr}")

    with case("blocked-open-lock"):  # a run merges a round now: the PR opens in a later tick
        setup("blocked-open-lock", issues=[of(1)])
        (OUT / "token").write_text("acme-app-token")
        env = tick_env(**{"HARNESS_POLICY": json.dumps({**POLICY, "worker": {
            "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh",
            "rounds": "required"}}), "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"})
        with (TRIES.parent / "agent-open-pr.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = run_patched("w.LAND_WAIT = 1", env)
            take_works()
        early = (pushed(), calls("pr", "create"))
        p = rounds()
        check("blocked-open-lock", early == (True, []) and len(calls("pr", "create")) == 1, p.stdout + p.stderr)

    with case("blocked-land-lock"):  # a lane opens a PR now: the round does not land in that time
        filled("blocked-land-lock")
        (OUT / "token").write_text("acme-app-token")
        env = tick_env(**{"HARNESS_POLICY": json.dumps({**POLICY, "worker": {
            "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh",
            "rounds": "required"}}), "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"})
        with (TRIES.parent / "agent-open-pr.lock").open("a") as held_lock:
            fcntl.flock(held_lock, fcntl.LOCK_EX)
            p = run_patched("w.LAND_WAIT = 1", env)
        check("blocked-land-lock", len(rows("gate")) == 1 and not merges(), p.stdout + p.stderr)

    with case("round-name-again"):  # a landed branch that was kept moves up to the base
        setup("round-name-again", issues=[of(1)])
        git(BARE, "update-ref", "refs/heads/round/one", "next")
        base = change("next", "origin/next", "person.txt", merge=False)
        p = rounds()
        check("round-name-again", rows("claude")[0]["start"] == base and len(merges()) == 1,
              p.stdout + p.stderr)

    with case("round-base-name"):
        setup("round-base-name", issues=[of(1)])
        p = rounds(HARNESS_BASE_BRANCH="round/one")
        check("round-base-name", p.returncode == 1 and not rows("claude"), p.stdout + p.stderr)

    with case("round-off-check-is-no-proof"):  # rounds were turned off, the PR retargeted
        head, base = green("round-off-check-is-no-proof", moved=False)
        rec = tries()
        rec["_merge"]["1"]["kind"] = "check"
        TRIES.write_text(json.dumps(rec))
        p = merging("is_error")
        check("round-off-check-is-no-proof", not merges() and "only the check" in p.stdout, p.stdout)

    with case("round-of-a-person"):  # no worker PR in it: it is not ours
        setup("round-of-a-person", issues=[])
        change("round/mine", "origin/next", "mine.txt", merge=False)
        p = rounds(limits={"size": 1, "hours": 1})
        check("round-of-a-person", p.returncode == 0 and not rows("gate") and has_round("mine"),
              p.stdout + p.stderr)

    with case("round-person-worktree"):
        filled("round-person-worktree")
        mine = OUT / "mine"
        git(REPO, "fetch", "-q", "origin")
        git(REPO, "worktree", "add", "-q", "-b", "round/one", str(mine), "origin/round/one")
        (mine / "work.txt").write_text("not committed\n")
        p = rounds()
        check("round-person-worktree", len(merges()) == 1
              and (mine / "work.txt").read_text() == "not committed\n", p.stdout + p.stderr)

    with case("round-unlisted-claim"):  # another lane has an issue that this tick does not list
        filled("round-unlisted-claim")
        claims = TRIES.parent / "agent-claims"
        claims.mkdir()
        with (claims / "issue-5.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            p = rounds(limits={"size": 1})
        check("round-unlisted-claim", not rows("gate") and "waits for #5" in p.stdout, p.stdout + p.stderr)

    with case("round-recovers-first-branch"):  # killed after the push, before the PR
        setup("round-recovers-first-branch", issues=[of(1)])
        p = rounds(TEST_PR_FAIL="1")
        made = pushed() and not merges()
        p = rounds()
        check("round-recovers-first-branch", made and len(rows("claude")) == 1 and "1" in tries()["_merge"]
              and option(calls("pr", "create")[-1], "--base") == "round/one", p.stdout + p.stderr)

    with case("round-push-refused"):
        filled("round-push-refused")
        change("next", "origin/next", "person.txt", merge=False)
        hook = BARE / "hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        for _ in range(3):
            p = rounds()
        check("round-push-refused", len(rows("gate")) == 3 and not merges() and human_label()
              and "could not push" in posts()[-1], p.stdout + p.stderr)

    with case("round-fork-pr"):
        filled("round-fork-pr", prs=[{"number": 8, "headRefName": "round/one", "baseRefName": "next",
                                      "labels": [], "state": "OPEN", "mergeable": "MERGEABLE",
                                      "isDraft": False, "isCrossRepository": True}])
        p = rounds()
        check("round-fork-pr", len(calls("pr", "create")) == 1 and len(merges()) == 1, p.stdout + p.stderr)

    with case("round-gate-status"):
        head = filled("round-gate-status")
        p = rounds()
        check("round-gate-status", [s["sha"] for s in commit_statuses()] == [head], p.stderr)

    # ---------------------------------------------------- required checks of the base branch
    CI = 15368

    def on_github(**facts: object) -> None:
        """Change what the fake GitHub says. The PR that a run opened is in its list, if open."""
        data = {**json.loads((OUT / "fixture.json").read_text()), **facts}
        if (OUT / "created.json").exists() and not facts.get("closed"):
            data["prs"] = [{**json.loads((OUT / "created.json").read_text()), "number": 1, "state": "OPEN",
                            "mergeable": "MERGEABLE", "isDraft": False, "isCrossRepository": False,
                            "labels": facts.get("pr_labels", [])}]
        (OUT / "fixture.json").write_text(json.dumps(data))

    def round_tries() -> dict:
        return tries().get("_rounds", {}).get("one", {})

    def waits(p: subprocess.CompletedProcess) -> bool:
        """The run ended well: it merged nothing, used no try and asked nobody."""
        return (p.returncode == 0 and "waits for required checks" in p.stdout and not human_label()
                and not posts() and round_tries().get("tries", 0) == 0 and has_round())

    def waits_again(p: subprocess.CompletedProcess) -> bool:
        """As waits(), but a person was asked about another PR before."""
        return p.returncode == 0 and "waits for required checks" in p.stdout and not merges() and has_round()

    def needing(name: str, required: tuple = (("mcp-gate", CI),), checks: tuple = (("mcp-gate", CI, ""),),
                **kw: object) -> str:
        """round/one with a change, into a base that requires checks. Returns its head."""
        head = filled(name, **kw)
        on_github(required=required, checks=checks)
        return head

    with case("round-checks-none"):  # nothing is required: the checks are not even read
        filled("round-checks-none")
        on_github(checks=[["other", CI, "failure"]])
        p = rounds()
        check("round-checks-none", len(merges()) == 1 and "into `next` now." in option(
            calls("pr", "create")[0], "--body") and not any("/check-runs" in x for a in calls("api") for x in a),
            p.stdout + p.stderr)

    with case("round-checks-pending"):
        head = needing("round-checks-pending")
        p = rounds()
        check("round-checks-pending", waits(p) and not merges() and len(calls("pr", "create")) == 1
              and "when the required checks pass" in option(calls("pr", "create")[0], "--body")
              and tries()["_landing"] == ["one"], p.stdout + p.stderr)
        on_github()
        p = rounds()
        check("round-checks-still-pending", waits(p) and not merges() and not testing_label(),
              p.stdout + p.stderr)
        on_github(checks=[["mcp-gate", CI, "success"]])
        p = rounds()
        check("round-checks-green", merges() == [head] and len(rows("gate")) == 1 and not rows("claude")
              and not has_round() and "_landing" not in tries() and not human_label(), p.stdout + p.stderr)

    for name, end in (("green", "success"), ("failed", "failure")):
        with case(f"round-checks-stay-{name}"):  # the run that opened the PR waits some minutes itself
            head = needing(f"round-checks-stay-{name}")
            on_github(checks_steps=[[["mcp-gate", CI, ""]], "502", [["mcp-gate", CI, end]]])
            p = rounds(AGENT_WORKER_CHECKS_STAY="60")
            check(f"round-checks-stay-{name}", p.returncode == 0 and len(rows("gate")) == 1
                  and merges() == ([head] if name == "green" else [])
                  and human_label() == (name == "failed"), p.stdout + p.stderr)

    with case("round-checks-stay-deadline"):  # it stops in time for watch-tick's limit
        needing("round-checks-stay-deadline")
        p = rounds(AGENT_WORKER_CHECKS_STAY="60", HARNESS_WORKER_DEADLINE=str(time.time() + 303))
        check("round-checks-stay-deadline", p.returncode == 0 and "HARNESS_WORKER_DEADLINE" not in p.stderr
              and not merges() and not human_label(), p.stdout + p.stderr)

    with case("round-checks-other-work"):  # a tick that finds them pending does other work, but no gate
        needing("round-checks-other-work", issues=[of(2, "two")])
        change("round/two", "origin/next", "two.txt")
        change("round/three", "origin/next", "three.txt")
        p = rounds(limits={"active": 3})
        first = waits(p)
        on_github()
        q = rounds(limits={"active": 3})
        check("round-checks-other-work", first and agent_branches() == ["agent/issue-2"]
              and len(rows("gate")) == 1 and git(BARE, "rev-parse", "next") not in merges(),
              p.stdout + p.stderr + q.stdout + q.stderr)

    with case("round-checks-failed"):
        head = needing("round-checks-failed", required=[["mcp-gate", CI], ["data-gate", CI]],
                       checks=[["mcp-gate", CI, "failure"], ["data-gate", CI, ""]])
        p = rounds()
        check("round-checks-failed", p.returncode == 0 and not merges() and human_label()
              and "`mcp-gate` ended with failure" in posts()[-1] and round_tries()["tries"] == 0
              and time.time() - round_tries()["checks"]["since"] < 60 and not rows("claude"), p.stdout + p.stderr)
        on_github(checks=[["mcp-gate", CI, "success"], ["data-gate", CI, "skipped"]])
        p = rounds()  # A person ran it again and removed the label.
        check("round-checks-released", merges() == [head] and len(rows("gate")) == 1, p.stdout + p.stderr)

    with case("round-checks-never-start"):
        needing("round-checks-never-start", checks=())
        p = rounds()
        first = waits(p)
        on_github()
        TRIES.write_text(json.dumps({**tries(), "_rounds": {"one": {**round_tries(), "checks": {
            **round_tries()["checks"], "since": time.time() - 3601}}}}))
        p = rounds()
        check("round-checks-never-start", first and not merges() and human_label() and len(rows("gate")) == 1
              and "`mcp-gate` has not started" in posts()[-1], p.stdout + p.stderr)

    with case("round-checks-base-moved"):  # green checks on the old head do not merge the new one
        old = needing("round-checks-base-moved")
        first = waits(rounds())
        base = change("next", "origin/next", "person.txt", merge=False)
        on_github(checks=[["mcp-gate", CI, "success"]], checks_sha=old)
        p = rounds()
        head = git(BARE, "rev-parse", "round/one")
        check("round-checks-base-moved", first and waits(p) and not merges() and len(rows("gate")) == 2
              and git(BARE, "log", "-1", "--format=%P", head).split() == [old, base]
              and [round_tries()["checks"][k] for k in ("head", "base")] == [head, base], p.stdout + p.stderr)
        on_github(checks_sha=head)
        p = rounds()
        check("round-checks-new-head-green", merges() == [head] and len(rows("gate")) == 2
              and next_parents() == [base, head], p.stdout + p.stderr)

    with case("round-checks-moved-in-wait"):  # the run that waits sees it, and leaves the gate to a later one
        needing("round-checks-moved-in-wait")
        (OUT / "token").write_text("acme-app-token")
        env = tick_env("commit", **{
            "HARNESS_POLICY": json.dumps({**POLICY, "worker": {"kind": "standard", "gate": "scripts/gate.sh",
                                                               "check": "scripts/check.sh", "rounds": "required"}}),
            "HARNESS_ROUND_LIMITS": '{"size": 0, "lines": 0, "hours": 0}', "HARNESS_AUTO_MERGE": AUTO,
            "AGENT_WORKER_MERGE_WAIT": "0", "AGENT_WORKER_CHECKS_STAY": "60", "AGENT_WORKER_CHECKS_POLL": "0.2"})
        run_now = subprocess.Popen([WORKER_PYTHON, str(TARGET / "bin/agent-worker")], cwd=REPO, env=env,
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        wait_for(lambda: TRIES.exists() and "checks" in round_tries(), 60)
        for lock_name in ("agent-merge", "agent-open-pr"):
            with (TRIES.parent / f"{lock_name}.lock").open("a") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)  # It raises when the run holds it.
        change("next", "origin/next", "person.txt", merge=False)
        text = run_now.communicate(timeout=90)[0]
        check("round-checks-moved-in-wait", run_now.returncode == 0 and not merges() and "next moved" in text
              and not human_label() and round_tries().get("tries", 0) == 0, text)

    with case("round-checks-blocked"):  # a protected PR into the round opens in the wait: green is not enough
        needing("round-checks-blocked")
        first = waits(rounds())
        TRIES.write_text(json.dumps({**tries(), "_rounds": {"one": {**round_tries(), "checks": {
            **round_tries()["checks"], "since": time.time() - 3601}}}}))
        on_github(checks=[["mcp-gate", CI, "success"]])
        data = json.loads((OUT / "fixture.json").read_text())
        (OUT / "fixture.json").write_text(json.dumps({**data, "prs": [*data["prs"], pr_into("one")]}))
        p = rounds()
        held = not merges() and has_round()
        (OUT / "fixture.json").write_text(json.dumps({**data, "checks": [["mcp-gate", CI, ""]]}))
        p = rounds()  # It is closed: the 60 minutes did not run in that time.
        check("round-checks-blocked", first and held and waits_again(p), p.stdout + p.stderr)

    with case("round-checks-blocked-in-wait"):  # the same, seen by the run that waits
        needing("round-checks-blocked-in-wait")
        on_github(checks_steps=[[["mcp-gate", CI, ""]], [["mcp-gate", CI, ""]], [["mcp-gate", CI, "success"]]],
                  wait_prs=[pr_into("one")])
        p = rounds(AGENT_WORKER_CHECKS_STAY="60")
        check("round-checks-blocked-in-wait", p.returncode == 0 and not merges() and has_round()
              and "a person must first merge or close PR #20" in p.stdout, p.stdout + p.stderr)

    with case("round-checks-closed"):  # a person closed the PR: green checks do not merge it
        needing("round-checks-closed")
        rounds()
        on_github(checks=[["mcp-gate", CI, "success"]])
        on_github(prs=[], closed=[{"number": 1, "headRefName": "round/one", "baseRefName": "next"}])
        p = rounds()
        check("round-checks-closed", not merges() and human_label() and "PR #1 was closed" in posts()[-1],
              p.stdout + p.stderr)

    with case("round-checks-closed-no-label"):  # a new PR that got no label does not hide that
        needing("round-checks-closed-no-label")
        rounds()
        on_github(checks=[["mcp-gate", CI, "success"]])
        (OUT / "created.json").write_text(json.dumps(
            {**json.loads((OUT / "created.json").read_text()), "number": 2}))
        data = json.loads((OUT / "fixture.json").read_text())
        data["prs"] = [{**json.loads((OUT / "created.json").read_text()), "state": "OPEN", "isDraft": False,
                        "mergeable": "MERGEABLE", "isCrossRepository": False, "labels": []}]
        data["closed"] = [{"number": 1, "headRefName": "round/one", "baseRefName": "next"}]
        (OUT / "fixture.json").write_text(json.dumps(data))
        p = rounds()
        check("round-checks-closed-no-label", not merges() and any(
            a[3].endswith("/issues/2/labels") and "labels[]=agent:needs-human" in a
            for a in calls("api", "--method", "POST"))
              and "PR #1 was closed" in posts()[-1], p.stdout + p.stderr)

    def round_pr_is(state: str, n: int = 1, **facts: object) -> None:
        """PR n of round/one has this state now, and the next PR gets the number n + 1."""
        shown = [] if state == "GONE" else [{"number": n, "headRefName": "round/one", "baseRefName": "next",
                                             "state": state, **facts}]
        fixture(prs=[], closed=shown, new_pr=n + 1, checks=[["mcp-gate", CI, "success"]])

    with case("round-checks-closed-twice"):  # a person closes the worker's new PR too: that is a no again
        needing("round-checks-closed-twice")
        rounds()
        asked = []
        for n in (1, 2, 3):
            round_pr_is("CLOSED", n)
            p = rounds()
            asked.append((len(calls("pr", "create")), len(merges()), f"PR #{n} was closed" in posts()[-1]))
        check("round-checks-closed-twice", asked == [(2, 0, True), (3, 0, True), (4, 0, True)]
              and "delete the branch `round/one`" in posts()[-1] and has_round(), f"{asked} {p.stdout + p.stderr}")
        fixture(closed=[], prs=[{"number": 4, "headRefName": "round/one", "baseRefName": "next", "state": "OPEN",
                                 "labels": [], "isDraft": False, "mergeable": "MERGEABLE",
                                 "isCrossRepository": False}])
        p = rounds()  # The label is off: now that person wants it.
        check("round-checks-closed-released", len(merges()) == 1 and len(rows("gate")) == 1 and not has_round(),
              p.stdout + p.stderr)

    with case("round-checks-late-again"):  # the 60 minutes start again when a person takes the label off
        needing("round-checks-late-again")
        rounds()
        TRIES.write_text(json.dumps({**tries(), "_rounds": {"one": {**round_tries(), "checks": {
            **round_tries()["checks"], "since": time.time() - 3601}}}}))
        on_github()
        rounds()
        asked = len(posts())
        p = rounds()
        check("round-checks-late-again", asked == 1 and waits_again(p) and len(posts()) == 1, p.stdout + p.stderr)

    for how in ("squashed", "reverted", "again", "newer", "fixed"):
        with case(f"round-checks-{how}"):  # a person squashed the PR in the wait: nobody else knows what landed
            head = needing(f"round-checks-{how}", checks=[["mcp-gate", CI, "failure" if how == "fixed" else ""]])
            rounds()
            if how == "fixed":  # The check failed. That person pushes a fix to the round, and squashes that.
                head = change("round/one", "origin/round/one", "fix.txt", merge=False)
            asked = len(posts())
            git(BARE, "update-ref", "refs/pull/1/head", head)
            git(REPO, "push", "-q", "origin", git(REPO, "commit-tree", f"{head}^{{tree}}", "-p", "origin/next", "-m",
                                                  "acme") + ":refs/heads/next")
            if how != "squashed":
                git(REPO, "fetch", "-q", "origin")
                git(REPO, "checkout", "-q", "--detach", "origin/next")
                git(REPO, "rm", "-q", "part0.txt")
                git(REPO, "commit", "-qm", "Revert")
                git(REPO, "push", "-q", "origin", "HEAD:refs/heads/next")
            if how == "newer":
                change("round/one", "origin/round/one", "newer.txt")
            round_pr_is("MERGED", merged_head=head)
            p = rounds()
            text = posts()[-1]
            check(f"round-checks-{how}", not merges() and len(posts()) == asked + 1 and len(rows("gate")) == 1
                  and "PR #1 was merged, but `next` does not contain the commits of this round" in text
                  and f"' {head} &&" in text and "was closed" not in text and "merge this PR yourself" not in text,
                  p.stdout + p.stderr)
            if how != "again":  # Do what the comment says.
                subprocess.run(["bash", "-c", re.search(r"```sh\n(.*?)```", text, re.S)[1]], cwd=REPO, env=GENV,
                               capture_output=True, check=True, timeout=60)
                before = git(BARE, "rev-parse", "next^{tree}")
                git(REPO, "checkout", "-q", "--detach", "origin/next")
                git(REPO, "merge", "-q", "--no-ff", "-m", "Merge the record", "origin/rounds-landed-1")
                git(REPO, "push", "-q", "origin", "HEAD:refs/heads/next")
                check(f"round-checks-{how}-no-changes", git(BARE, "rev-parse", "next^{tree}") == before)
            (OUT / "created.json").unlink()
            open_now = {"number": 2, "headRefName": "round/one", "baseRefName": "next", "state": "OPEN", "labels": [],
                        "isDraft": False, "mergeable": "MERGEABLE", "isCrossRepository": False}
            fixture(closed=[], prs=[open_now] if how in ("again", "newer") else [])
            p = rounds()
            files = set(git(BARE, "ls-tree", "--name-only", "next").split()) & {"part0.txt", "newer.txt"}
            check(f"round-checks-{how}-after", files == {"squashed": {"part0.txt"}, "reverted": set(),
                                                         "again": {"part0.txt"}, "newer": {"newer.txt"}, "fixed": set()}[how]
                  and len(merges()) == (how in ("again", "newer")) and len(posts()) == asked + 1,
                  f"{files} {p.stdout + p.stderr}")

    with case("round-checks-merged-newer"):  # merged with a merge commit, then newer work: nobody closed anything
        head = needing("round-checks-merged-newer")
        rounds()
        git(BARE, "update-ref", "refs/heads/next", head)
        change("round/one", "origin/round/one", "newer.txt")
        round_pr_is("MERGED", merged_head=head)
        p = rounds()
        check("round-checks-merged-newer", len(merges()) == 1 and not posts() and not has_round()
              and "newer.txt" in git(BARE, "ls-tree", "--name-only", "next"), p.stdout + p.stderr)

    with case("round-checks-not-listed"):  # GitHub's list lags: the PR is open, so nobody closed it
        needing("round-checks-not-listed")
        rounds()
        round_pr_is("OPEN")
        p = rounds()
        check("round-checks-not-listed", p.returncode == 0 and not merges() and not posts()
              and len(calls("pr", "create")) == 1, p.stdout + p.stderr)

    # GitHub refuses the merge, and the worker cannot tell why: each second tick does other work.
    REFUSALS = (("green", [["mcp-gate", CI, "success"]], {}), ("unknown", [["mcp-gate", CI, ""]], {
        "TEST_CHECKS_FAIL": "Resource not accessible by integration (HTTP 403)"}))
    for name, checks, extra in REFUSALS:
        with case(f"round-checks-refused-{name}-other-work"):
            needing(f"round-checks-refused-{name}-other-work", checks=checks, issues=[of(2, "two")])
            change("round/two", "origin/next", "two.txt")
            seen = []
            for _ in range(4):
                p = rounds("is_error", limits={"active": 3}, TEST_MERGE_FAIL="405", **extra)
                on_github()
                seen.append((len(rows("claude")), len(merges()) // (4 if name == "green" else 1)))
            check(f"round-checks-refused-{name}-other-work", seen == [(0, 1), (1, 1), (1, 2), (2, 2)]
                  and len(rows("gate")) == 1 and not human_label(), f"{seen} {p.stdout + p.stderr}")

    with case("round-checks-cancelled"):  # nothing newer runs: a person must look
        needing("round-checks-cancelled", checks=[["mcp-gate", CI, "cancelled"], ["mcp-gate", 99, ""]])
        p = rounds()
        check("round-checks-cancelled", not merges() and human_label()
              and "`mcp-gate` ended with cancelled" in posts()[-1], p.stdout + p.stderr)

    with case("round-checks-paused"):  # the 60 minutes do not run while a person holds the PR
        needing("round-checks-paused")
        rounds()
        TRIES.write_text(json.dumps({**tries(), "_rounds": {"one": {**round_tries(), "checks": {
            **round_tries()["checks"], "since": time.time() - 3601}}}}))
        on_github(pr_labels=[{"name": "agent:needs-human"}])
        rounds()
        on_github()
        p = rounds()
        check("round-checks-paused", waits(p) and not merges(), p.stdout + p.stderr)

    with case("round-checks-refused-late"):  # green, and GitHub refuses: the person does not read "not green"
        needing("round-checks-refused-late")
        rounds()
        TRIES.write_text(json.dumps({**tries(), "_rounds": {"one": {**round_tries(), "checks": {
            **round_tries()["checks"], "since": time.time() - 3601}}}}))
        on_github(checks=[["mcp-gate", CI, "success"]])
        p = rounds(TEST_MERGE_FAIL="405")
        check("round-checks-refused-late", human_label() and "the required checks passed" in posts()[-1]
              and "not green" not in posts()[-1], p.stdout + p.stderr + str(posts()))

    with case("round-checks-stay-fetch"):  # one failed fetch does not end the wait
        head = needing("round-checks-stay-fetch")
        on_github(checks_steps=[[["mcp-gate", CI, ""]]] * 2 + [[["mcp-gate", CI, "success"]]])
        p = rounds(AGENT_WORKER_CHECKS_STAY="60", TEST_FETCH_FAIL="1")
        check("round-checks-stay-fetch", p.returncode == 0 and "cannot fetch next" in p.stderr
              and merges() == [head], p.stdout + p.stderr)

    # Each kind of answer, and the merge call that it gives: GitHub refuses it with 405, and that
    # uses no try. "merge": the call goes through.
    for name, facts, extra, calls_made in (
            ("no-permission", {}, {"TEST_CHECKS_FAIL": "Resource not accessible by integration (HTTP 403)"}, 1),
            ("rules-unreadable", {"required": []}, {"TEST_RULES_FAIL": "Server Error (HTTP 502)"}, 1),
            ("rulesets-unreadable", {"required": []}, {"TEST_ONE_READ_FAIL": "rules"}, 1),
            ("only-classic-read", {"classic": ["old"], "checks": [["old", CI, "success"], ["mcp-gate", CI, "failure"]]},
             {"TEST_ONE_READ_FAIL": "rules"}, 1),
            ("only-rulesets-read", {"classic": ["old"], "checks": [["mcp-gate", CI, "success"], ["old", CI, "failure"]]},
             {"TEST_ONE_READ_FAIL": "branches"}, 1),
            ("same-name", {"required": [["gate", CI]], "checks": [["gate", CI, "success"], ["gate", CI, ""]],
                           "posted": [["gate", "success"]]}, {}, 0),
            ("worker-status", {"required": [["gate", CI]], "checks": [], "posted": [["gate", "success"]]}, {}, 1),
            ("cancelled-then-new", {"checks": [["mcp-gate", CI, ""], ["mcp-gate", CI, "cancelled"]]}, {}, 0),
            ("other-app", {"checks": [["mcp-gate", 99, "success"]]}, {}, 0),
            ("classic", {"required": [], "classic": ["mcp-gate"], "posted": [["mcp-gate", "pending"]]}, {}, 0),
            ("green-but-refused", {"checks": [["mcp-gate", CI, "success"]]}, {}, 4)):
        with case(f"round-checks-{name}"):
            needing(f"round-checks-{name}")
            on_github(**facts)
            p = rounds(TEST_MERGE_FAIL="405", **extra)
            check(f"round-checks-{name}", waits(p) and len(merges()) == calls_made
                  and "checks" in round_tries(), p.stdout + p.stderr)
            if name == "no-permission":
                on_github()
                p = rounds(**extra)
                check("round-checks-github-decides", len(merges()) == 2 and not has_round()
                      and len(rows("gate")) == 1, p.stdout + p.stderr)

    with case("round-checks-no-plan"):  # no branch rules on this plan: a refused merge counts, as before
        filled("round-checks-no-plan")
        p = rounds(TEST_MERGE_FAIL="405", TEST_RULES_FAIL="Upgrade to GitHub Pro or make this repository "
                   "public to enable this feature. (HTTP 403)")
        check("round-checks-no-plan", round_tries()["tries"] == 1 and len(merges()) == 4
              and "checks" not in round_tries(), p.stdout + p.stderr)

    # Without rounds an issue's own PR goes into the base branch, so it waits too.
    PENDING, PASSED = [["mcp-gate", CI, ""]], [["mcp-gate", CI, "success"]]

    def merge_record() -> dict:
        return tries()["_merge"]["1"]

    def merge_waits(p: subprocess.CompletedProcess) -> bool:
        return (p.returncode == 0 and "waits for required checks" in p.stdout and "checks" in merge_record()
                and merge_record()["tries"] == 0 and not pr_comments() and never_added("agent:needs-human"))

    def green_waits(name: str, checks: list = PENDING, **kw: object) -> tuple[str, str]:
        found = green(name, **kw)
        fixture(required=[["mcp-gate", CI]], checks=checks)
        return found

    with case("merge-checks-new-pr"):  # the run that opens the PR leaves the merge to a later one
        setup("merge-checks-new-pr")
        fixture(required=[["mcp-gate", CI]], checks=PENDING)
        p = merging()
        check("merge-checks-new-pr", p.returncode == 0 and not merges() and "waits for required checks" in patches()[-1]
              and label_edit(add=("agent:complete",)), p.stdout + p.stderr)
        on_github(checks=PASSED)
        p = merging()
        check("merge-checks-new-pr-later", len(merges()) == 1 and len(rows("gate")) == 1, p.stdout + p.stderr)

    with case("merge-checks-pending"):  # no try is used, and the next tick does other work
        head, base = green_waits("merge-checks-pending", moved=False)
        p = merging()
        first = merge_waits(p) and not merges()
        p = merging("is_error")
        check("merge-checks-pending", first and "PR #9 waits for required checks" in p.stdout and not merges()
              and merge_record()["tries"] == 0 and agent_branches() == ["agent/issue-2"], p.stdout + p.stderr)
        fixture(checks=PASSED)
        p = merging()
        check("merge-checks-green", merges() == [head] and next_parents() == [base, head] and not rows("gate"),
              p.stdout + p.stderr)

    with case("merge-checks-base-moved"):  # green checks of the old commit do not merge the new one
        old, base = green_waits("merge-checks-base-moved", checks=PASSED)
        fixture(checks_sha=old)
        p = merging()
        new = remote()
        check("merge-checks-base-moved", merge_waits(p) and not merges() and len(rows("gate")) == 1 and new != old
              and [merge_record()[k] for k in ("head", "base")] == [new, base], p.stdout + p.stderr)
        fixture(checks_sha=new)
        p = merging()
        check("merge-checks-new-head", merges() == [new] and len(rows("gate")) == 1, p.stdout + p.stderr)

    with case("merge-checks-one-at-a-time"):  # PR #10 is green, but it would move the base under PR #9
        head, base = green_waits("merge-checks-one-at-a-time", moved=False)
        other = change("agent/issue-2", base, "two.txt", merge=False)
        data = json.loads((OUT / "fixture.json").read_text())
        fixture(prs=[*data["prs"], {**data["prs"][0], "number": 10, "headRefName": "agent/issue-2",
                                    "headRefOid": other}],
                checks_of={head: PENDING, other: PASSED})
        TRIES.write_text(json.dumps({"_merge": {n: {"head": sha, "base": base, "tries": 0}
                                                for n, sha in (("1", head), ("2", other))}}))
        for _ in range(3):
            p = merging()
        first = merges()
        fixture(checks_of={head: PASSED, other: PASSED})
        merging()
        check("merge-checks-one-at-a-time", first == [] and merges() == [head], f"{first} {p.stdout + p.stderr}")

    for name, checks, extra in REFUSALS:
        with case(f"merge-checks-refused-{name}-other-work"):  # as for a round
            green_waits(f"merge-checks-refused-{name}-other-work", moved=False, checks=checks)
            seen = []
            for _ in range(4):
                p = merging("is_error", TEST_MERGE_FAIL="405", **extra)
                seen.append((len(rows("claude")), len(merges()) // (4 if name == "green" else 1)))
            check(f"merge-checks-refused-{name}-other-work", seen == [(0, 1), (1, 1), (1, 2), (2, 2)]
                  and merge_record()["tries"] == 0, f"{seen} {p.stdout + p.stderr}")

    with case("merge-checks-refused-then-green"):  # the state changed: the next tick merges, before other work
        head, _ = green_waits("merge-checks-refused-then-green", moved=False)
        merging(TEST_MERGE_FAIL="405", TEST_CHECKS_FAIL="Resource not accessible by integration (HTTP 403)")
        fixture(checks=PASSED)
        p = merging()
        check("merge-checks-refused-then-green", merges() == [head, head] and not rows("claude"), p.stdout + p.stderr)

    for name, checks, text in (("failed", [["mcp-gate", CI, "failure"]], "`mcp-gate` ended with failure"),
                               ("late", [], "`mcp-gate` has not started")):
        with case(f"merge-checks-{name}"):
            green_waits(f"merge-checks-{name}", moved=False, checks=checks)
            if name == "late":
                merging()
                TRIES.write_text(json.dumps({**tries(), "_merge": {"1": {**merge_record(), "checks": time.time() - 3601}}}))
            p = merging()
            check(f"merge-checks-{name}", p.returncode == 0 and not merges() and len(pr_comments()) == 1
                  and text in pr_comments()[0] and label_edit(add=("agent:needs-human",))
                  and "checks" not in merge_record() and merge_record()["tries"] == 0, p.stdout + p.stderr)

    with case("merge-checks-paused"):  # the 60 minutes do not run while a person holds the issue
        green_waits("merge-checks-paused", moved=False, issues=[issue(1)])
        merging()
        TRIES.write_text(json.dumps({**tries(), "_merge": {"1": {**merge_record(), "checks": time.time() - 3601}}}))
        fixture(issues=[issue(1, labels=("agent:needs-human",))])
        merging()
        fixture(issues=[issue(1)])
        p = merging()
        check("merge-checks-paused", merge_waits(p) and not merges(), p.stdout + p.stderr)

    for name, view in (("label", {"labels": [{"name": "agent:needs-human"}]}), ("draft", {"isDraft": True}),
                       ("review", {"latestReviews": [{"state": "CHANGES_REQUESTED"}]})):
        with case(f"merge-checks-paused-{name}"):  # the same for a hold on the PR
            green_waits(f"merge-checks-paused-{name}", moved=False, issues=[issue(1)])
            TRIES.write_text(json.dumps({"_merge": {"1": {**merge_record(), "checks": time.time() - 3601}}}))
            fixture(view=view)
            merging()
            fixture(view={})
            p = merging()
            check(f"merge-checks-paused-{name}", merge_waits(p) and not merges(), p.stdout + p.stderr)

    with case("merge-checks-refused"):  # a refusal by a rule uses no try; without a rule it does, as before
        green_waits("merge-checks-refused", moved=False, checks=PASSED)
        p = merging(TEST_MERGE_FAIL="405")
        first = merge_waits(p) and len(merges()) == 4
        fixture(required=[])
        p = merging(TEST_MERGE_FAIL="405")
        check("merge-checks-refused", first and merge_record()["tries"] == 1, p.stdout + p.stderr)

    for name, extra, text in (("green", {}, "the required checks passed"),
                              ("unknown", {"TEST_CHECKS_FAIL": "Resource not accessible by integration (HTTP 403)"},
                               "cannot tell if the required checks are green")):
        with case(f"merge-checks-refused-late-{name}"):  # the person reads what is known, not "not green"
            green_waits(f"merge-checks-refused-late-{name}", moved=False, checks=PASSED)
            TRIES.write_text(json.dumps({"_merge": {"1": {**merge_record(), "checks": time.time() - 3601}}}))
            p = merging(TEST_MERGE_FAIL="405", **extra)
            check(f"merge-checks-refused-late-{name}", len(pr_comments()) == 1 and text in pr_comments()[0]
                  and "not green" not in pr_comments()[0], p.stdout + p.stderr + str(pr_comments()))

    with case("round-keeps-branch-of-open-pr"):
        filled("round-keeps-branch-of-open-pr", issues=[of(1, labels=("agent:needs-human",))])
        fixture(prs=[pr_into("one", 1, 9, "plain.txt")])
        p = rounds()
        check("round-keeps-branch-of-open-pr", len(merges()) == 1 and has_round(), p.stdout + p.stderr)

    # ---------------------------------------------------- issue comments
    BOT = "acme-worker[bot]"

    def said(login: str, body: str, day: int) -> dict:
        return {"login": login, "type": "Bot" if login.endswith("[bot]") else "User",
                "at": f"2026-02-{day:02d}T00:00:00Z", "body": body}

    def talk(comments: list, **access: str) -> None:
        data = json.loads((OUT / "fixture.json").read_text())
        data.update(comments={"1": comments}, access=access)
        (OUT / "fixture.json").write_text(json.dumps(data))

    def prompt() -> str:
        return option(rows("claude")[0]["argv"], "-p") or ""

    thread = [said("acme-dev", "OLD-CLUE\u2028more", 1), said("acme-stranger", "STRANGER-TEXT", 2),
              said(BOT, "The worker's gate failed.\n\n```\nOLD-REPORT\n```", 3),
              said(BOT, "**Agent worker** — queued. QUEUED-TEXT", 4),
              said("acme-reader", "The worker made no change FAKE-REPORT", 5),
              said(BOT, "The worker made no change for this issue.\n\n```\nLAST-REPORT\n```", 6),
              said("acme-boss", "NEW-CLUE ``` now", 7), said("acme-flaky", "FLAKY-TEXT", 8),
              said("other[bot]", "OTHER-BOT", 9), said(BOT, "**Agent worker** — try 1 STATUS-TEXT", 10)]
    roles = {"acme-dev": "write", "acme-boss": "admin", "acme-reader": "read", "acme-flaky": "error"}
    hidden = ("STRANGER-TEXT", "OLD-REPORT", "QUEUED-TEXT", "FAKE-REPORT", "FLAKY-TEXT",
              "OTHER-BOT", "STATUS-TEXT")

    def told(p: subprocess.CompletedProcess) -> bool:
        text = prompt()
        left = "3 from an author without write access, 1 with write access not confirmed"
        return (p.returncode == 0 and not any(word in text for word in hidden)
                and 0 < text.index("Do NOT push") < text.index("newer guidance than the issue body")
                < text.index("OLD-CLUE") < text.index("````\nNEW-CLUE ``` now\n````")
                < text.index(f"Comments left out: {left}.") < text.index("LAST-REPORT")
                and left in p.stderr and "HTTP 502" in p.stderr and "FLAKY" not in p.stderr
                and any("issue comments: 2 given to the agent, left out: 3 from" in b for b in posts()))

    with case("comments-in-prompt"):
        setup("comments-in-prompt")
        talk(thread, **roles)
        p = tick(gate="scripts/gate.sh", HARNESS_WORKER_IDENTITY=BOT)
        check("comments-in-prompt", told(p) and pushed() and clean(), p.stderr)

    with case("comments-in-conflict-prompt"):
        conflict("comments-in-conflict-prompt")
        talk(thread, **roles)
        p = resolve(HARNESS_WORKER_IDENTITY=BOT)
        check("comments-in-conflict-prompt", told(p) and "not to start other work" in prompt()
              and len(pr_comments()) == 1 and clean(), p.stderr)

    with case("comments-no-app"):
        # The worker posts as the user here: the text tells a report from a person's comment.
        setup("comments-no-app")
        talk([said("acme-dev", "The worker made no change. LAST-REPORT", 1),
              said("acme-dev", "NEW-CLUE", 2),
              said("acme-stranger", "The worker made no change. FAKE-REPORT", 3)], **roles)
        p = tick()
        text = prompt()
        check("comments-no-app", p.returncode == 0 and "FAKE-REPORT" not in text
              and 0 < text.index("NEW-CLUE") < text.index("last failure report")
              < text.index("LAST-REPORT"), p.stderr)

    with case("comments-size-limit"):
        setup("comments-size-limit")
        talk([said("acme-dev", f"C{i}-" + "x" * (9000 if i == 5 else 6000), i)
              for i in range(1, 6)], **roles)
        p = tick()
        text = prompt()
        check("comments-size-limit", p.returncode == 0 and "C1-" not in text and "C2-" not in text
              and 0 < text.index("C3-") < text.index("C4-")
              < text.index("(cut: only the start is here)") < text.index("C5-")
              and "Comments left out: 2 older, over the size or lookup limit." in text
              and len(text) < 26000, p.stderr)

    with case("comments-fetch-fails"):
        setup("comments-fetch-fails")
        p = tick(TEST_COMMENTS_FAIL="1")
        check("comments-fetch-fails", p.returncode == 1 and not rows("claude") and cost() == 0
              and "could not read the comments on issue #1; the agent does not start" in p.stderr
              and not posts() and not edits() and not (TRIES.exists() and try_counts(tries())), p.stderr)

    with case("comments-none"):
        setup("comments-none")
        p = tick()
        check("comments-none", p.returncode == 0
              and "There are no comments from people that you may use." in prompt()
              and "issue comments:" not in posts()[0] and "left out" not in p.stderr, p.stderr)

    with case("comment-starts-no-run"):
        setup("comment-starts-no-run", issues=[issue(1, labels=("agent:needs-human",))])
        TRIES.write_text(json.dumps({"1": 2, "_parked": ["1"]}))
        talk([said("acme-dev", "NEW-CLUE", 1)], **roles)
        p = tick()
        held = p.returncode == 0 and not rows("claude") and tries()["1"] == 2
        data = json.loads((OUT / "fixture.json").read_text())
        data["issues"][0]["labels"] = []
        (OUT / "fixture.json").write_text(json.dumps(data))
        p = tick()
        check("comment-starts-no-run", held and "NEW-CLUE" in prompt() and pushed(), p.stderr)

    for name, mode, used, wanted, extra in (
        ("clue-no-change", "nothing", 0, True, {}),
        ("clue-gate-edit", "edit-gate", 0, True, {}),
        ("clue-gate-last-try", "commit", 1, True, {"TEST_GATE_FAIL": "1"}),
        ("clue-not-on-first-try", "commit", 0, False, {"TEST_GATE_FAIL": "1"}),
        ("clue-not-for-dirty-gate", "commit", 0, False, {"TEST_GATE_DIRTY": "1"}),
        ("clue-agent-error-last-try", "is_error", 1, True, {}),
    ):
        with case(name):
            setup(name)
            if used:
                TRIES.write_text(json.dumps({"1": used}))
            p = tick(mode=mode, gate="scripts/gate.sh", **extra)
            text = "\n".join(posts() + patches()[-1:])
            check(name, text.count("then removes the `agent:needs-human` label") == wanted
                  and clean(), p.stderr + text)

    with case("tries-no-lost-update"):
        setup("tries-no-lost-update", issues=[])
        TRIES.write_text(json.dumps({"_parked": ["9"]}))
        hammer = (
            "import importlib.machinery, sys\n"
            "w = importlib.machinery.SourceFileLoader('w', sys.argv[1]).load_module()\n"
            "t = w.Tries(__import__('pathlib').Path(sys.argv[2]))\n"
            "for _ in range(60):\n"
            "    t.update(lambda d: d.__setitem__(sys.argv[3], d.get(sys.argv[3], 0) + 1))\n")
        procs = [subprocess.Popen([WORKER_PYTHON, "-c", hammer, str(TARGET / "bin/agent-worker"),
                                   str(TRIES), f"w{i}"], env=GENV) for i in range(4)]
        codes = [p.wait(timeout=60) for p in procs]
        data = tries()
        check("tries-no-lost-update", codes == [0] * 4
              and data == {"_parked": ["9"], "w0": 60, "w1": 60, "w2": 60, "w3": 60}
              and not list(TRIES.parent.glob(".agent-tries.*.tmp")), str(data))
    # case() compares each case in ENDS and MORE_ENDS with its results. So this needs no other shard.
    listed = {**ENDS, **MORE_ENDS}
    check("listed-cases-exist", bool(EXTRA) or set(listed) <= set(CASES), str(sorted(set(listed) - set(CASES))))
    # killed/timeout is watch-tick's word: org_watch_tick.py
    every = {f"{result}/{reason}" for result, reasons in run_record.RESULTS.items() for reason in reasons}
    every -= {end.split(": ")[1] for found in listed.values() for end in found}
    check("every-reason-is-reached", every == {"killed/timeout"}, str(sorted(every)))
except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
    check("fixture-or-worker", False, str(exc))
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print(f"org-watch-worker: ran {RAN} of {len(CASES)} cases: "
      + ("FAIL " + ", ".join(FAILS) if FAILS else "all judged correctly"))
sys.exit(1 if FAILS else 0)
