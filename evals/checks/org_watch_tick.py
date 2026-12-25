#!/usr/bin/env python3
"""`bin/watch-tick`: the gates before an unattended run, and the run itself.

1. gates     STOP, org watch off, not trusted, suspended, key 1 gone: the poll
             script does not run; each is journaled.
2. run       exit code passed through; runs.jsonl row with cost; env has no
             tokens or API keys; policy and HARNESS_UNATTENDED are set; the gh
             shim refuses a merge.
3. budget    daily runs, repo dollars, global dollars; idle runs (exit 0, cost
             0) do not count against daily runs; a run with no reported cost
             spends the day; an unreadable run log refuses.
4. slots     no free slot: exit 75, journaled deferred.
5. timeout   the whole process group is killed.
6. pushes    on an unprotected branch, a new commit with no pull request
             revokes trust; one carried by a PR does not; a failed check is
             tried again a bounded number of times, then revokes.
7. drift     a poll or enablement file on disk that differs from the trusted
             commit (edited, new, ignored) refuses; a commit on another branch
             that leaves them alone does not; no trusted commit refuses.

8. standard  harness worker selection, base branch, drift, malformed policy and push guard.
9. enablement worker mapping validation and backward compatibility.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv or git is unavailable.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if shutil.which("uv") is None or shutil.which("git") is None:
    print("org-watch-tick: uv or git not on PATH")
    sys.exit(77)

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp()).resolve()
ROOT, WS, FAKEBIN, OUT = TMP / "root", TMP / "ws", TMP / "fakebin", TMP / "out"
REPO, BARE = WS / "app", TMP / "remotes" / "app.git"
ORG = ROOT / "var" / "org-watch"
RUNS, STATE = ORG / "runs.jsonl", ORG / "state.json"
GENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

POLL = r'''#!/bin/sh
env > "$OUT/env.txt"
gh pr merge 1 >/dev/null 2>&1; echo $? > "$OUT/merge-exit.txt"
if [ -n "$TEST_HOLD" ]; then
  touch "$OUT/holding"
  while [ -d "$OUT" ] && [ ! -e "$OUT/release" ]; do sleep 0.1; done
fi
if [ -n "$TEST_PUSH_MAIN" ]; then
  for i in $(seq "$TEST_PUSH_MAIN"); do
    echo x >> pushed.txt && git add pushed.txt && git commit -qm direct
  done
  git push -q origin HEAD:main
fi
if [ -n "$TEST_TERM" ]; then
  printf '{"cost_usd": 0.75}' > "$HARNESS_COST_FILE"
  kill -TERM "$PPID"
  exec sleep 120
fi
if [ -n "$TEST_SLEEP" ]; then
  sleep 120 & echo $! > "$OUT/child.pid"
  sleep "$TEST_SLEEP"
fi
[ -n "$TEST_COST" ] && printf '{"cost_usd": %s}' "$TEST_COST" > "$HARNESS_COST_FILE"
[ -n "$TEST_COST_FROM" ] && cp "$OUT/cost-in" "$HARNESS_COST_FILE"
touch "$OUT/ran"
exit "${TEST_EXIT:-0}"
'''

FAKE_GH = r'''#!/bin/sh
case "$1 $2" in
  "pr merge") echo merged; exit 0 ;;
esac
if [ "$1" = api ]; then
  case "$2" in */pulls)
    echo pulls >> "$OUT/pulls-calls"
    n=$(wc -l < "$OUT/pulls-calls")
    # Fail the first FAKE_PULLS_FAIL calls, or every call after FAKE_PULLS_OK.
    if [ "$n" -le "${FAKE_PULLS_FAIL:-0}" ] || [ "$n" -gt "${FAKE_PULLS_OK:-999}" ]; then
      echo "gh: error (HTTP 500)" >&2; exit 1
    fi
    # The first FAKE_PULLS_CARRIED calls find a pull request.
    if [ "$n" -le "${FAKE_PULLS_CARRIED:-0}" ]; then echo '[{"number": 7}]'; exit 0; fi ;;
  esac
  echo "${FAKE_PULLS:-[]}"; exit 0
fi
exit 0
'''

# macOS's taskpolicy, also on Linux: writes down what it starts, then becomes that program.
FAKE_TASKPOLICY = r'''#!/bin/sh
[ "$1 $2" = "-c utility" ] || exit 64
shift 2
echo "$1" >> "$OUT/taskpolicy.txt"
exec "$@"
'''


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def config(enabled: bool = True, slots: int = 1, lanes: int = 1,
           load_limit: float = 0, budget: bool = True) -> None:
    (ROOT / "config" / "harness.yaml").write_text(
        f"version: 1\ntier: 32gb\nworkspace_root: {WS}\norg_watch:\n"
        f"  enabled: {str(enabled).lower()}\n  owners: [acme]\n  approvers: [alice]\n"
        f"  quarantine_dir: '{TMP / 'q'}'\n  limits:\n    max_concurrent_ticks: {slots}\n"
        f"    admit_load_per_core: {load_limit}\n    max_concurrent_gates: 2\n"
        f"    daily_budget: {str(budget).lower()}\n"
        "    daily_usd_per_repo: 10\n    daily_usd_global: 20\n    daily_runs_per_repo: 12\n"
        f"    max_parallel_workers_per_repo: {lanes}\n")


def state(**over) -> None:
    rec = {"name": "app", "owner": "acme", "full_name": "acme/app", "branch": "main",
           "state": "trusted", "path": str(REPO),
           "key1": {"ok": True, "policy": {"issue_authors": ["alice"], "label": "agent-ready",
                                           "max_tries_per_issue": 3, "daily_usd": 5.0,
                                           "daily_runs": 4}},
           "key2": {"fingerprint": "f", "unprotected": False, "commit": TRUSTED}}
    for k, v in over.items():
        if v is None:
            rec.pop(k, None)
        else:
            rec[k] = v
    STATE.write_text(json.dumps({"version": 1, "repos": {"ID-app": rec}}))


def reset() -> None:
    RUNS.unlink(missing_ok=True)
    for f in OUT.iterdir():
        f.unlink()


def tick(*args: str, **env_extra: str) -> tuple[int, str]:
    env = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1", "OUT": str(OUT),
           "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GH_TOKEN": "ghp_secret", "ANTHROPIC_API_KEY": "sk-x",
           "MY_SECRET": "s", **env_extra}
    if "HARNESS_WORKER_LANE" not in env_extra:
        env.pop("HARNESS_WORKER_LANE", None)
    env.pop("HARNESS_NO_USAGE_LOG", None)
    p = subprocess.run([str(ROOT / "bin" / "watch-tick"), str(REPO), *args], env=env,
                       capture_output=True, text=True, timeout=180, start_new_session=True)
    return p.returncode, p.stderr


def rows() -> list[dict]:
    return [json.loads(x) for x in RUNS.read_text().splitlines()] if RUNS.exists() else []


def ran() -> bool:
    return (OUT / "ran").exists()


try:
    for d in (ROOT / "config", ROOT / "bin", WS, FAKEBIN, OUT, ORG, BARE.parent):
        d.mkdir(parents=True, exist_ok=True)
    (ROOT / "lib").symlink_to(TARGET / "lib")
    for b in ("watch-tick", "org-watch"):
        (ROOT / "bin" / b).symlink_to(TARGET / "bin" / b)
    (FAKEBIN / "gh").write_text(FAKE_GH)
    (FAKEBIN / "gh").chmod(0o755)
    (FAKEBIN / "taskpolicy").write_text(FAKE_TASKPOLICY)
    (FAKEBIN / "taskpolicy").chmod(0o755)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(BARE)], check=True, env=GENV)
    subprocess.run(["git", "init", "-q", "-b", "main", str(REPO)], check=True, env=GENV)
    poll = REPO / ".claude" / "dev-loop" / "poll"
    poll.parent.mkdir(parents=True)
    poll.write_text(POLL)
    poll.chmod(0o755)
    for args in (["remote", "add", "origin", f"file://{BARE}"], ["add", "."],
                 ["commit", "-qm", "init"], ["push", "-q", "origin", "main"]):
        subprocess.run(["git", *args], cwd=REPO, check=True, env=GENV)
    TRUSTED = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, check=True, env=GENV,
                             capture_output=True, text=True).stdout.strip()
    config()

    # ------------------------------------------------------------ 1. gates
    for label, setup, needle in [
            ("stop", lambda: (ORG / "STOP").write_text("off\n"), "STOP file present"),
            ("off", lambda: config(enabled=False), "org watch is off"),
            ("not-trusted", lambda: state(state="pending-approval"), "not trusted"),
            ("suspended", lambda: state(suspended={"why": "api down"}), "suspended: api down"),
            ("key1-gone", lambda: state(key1={"ok": False}), "key 1 does not hold"),
    ]:
        reset(); state(); config()
        (ORG / "STOP").unlink(missing_ok=True)
        setup()
        code, err = tick()
        r = rows()
        check(f"gate-{label}", not ran() and r and r[-1]["outcome"] == "skipped"
              and needle in r[-1]["reason"], f"exit {code} {r[-1:]} {err[-200:]}")
    (ORG / "STOP").unlink(missing_ok=True)
    config(); state()

    reset()
    config(slots=2, load_limit=1.5)
    # Fix the load and CPU count in the tick subprocess.
    (FAKEBIN / "sitecustomize.py").write_text(
        "import os\nos.getloadavg = lambda: (4, 4, 4)\nos.cpu_count = lambda: 2\n")
    slot_dir = ROOT / "var" / "watch-slots"
    slot_dir.mkdir(parents=True, exist_ok=True)
    with (slot_dir / "slot-0.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        extra, err = tick("missing-poll", PYTHONPATH=str(FAKEBIN))
        refused = not ran() and rows()[-1].get("reason") == (
            "load too high for an extra slot (load/core 2 > 1.5)")
    first, err = tick("missing-poll", PYTHONPATH=str(FAKEBIN))
    check("load-check-extra-slot-only", extra == 75 and refused and first == 1
          and "poll script missing" in rows()[-1].get("reason", ""), err)
    config()

    # ------------------------------------------------------------ 2. run
    reset()
    before = time.time()
    code, err = tick(TEST_COST="0.5", TEST_EXIT="3", HARNESS_WATCH_TICK_TIMEOUT="90",
                     HARNESS_BUILD_CACHE_DIR="inherited", HARNESS_ROUND_LIMITS="inherited",
                     HARNESS_WORKER_RESOLVE_CONFLICTS="1")
    after = time.time()
    env = (OUT / "env.txt").read_text() if (OUT / "env.txt").exists() else ""
    deadline = dict(line.split("=", 1) for line in env.splitlines() if "=" in line).get(
        "HARNESS_WORKER_DEADLINE", "0")
    check("env-has-gate-slots", "HARNESS_GATE_SLOTS=2" in env.splitlines()
          and f"HARNESS_GATE_SLOTS_DIR={ROOT}/var/gate-slots" in env.splitlines()
          and f"HARNESS_GATE_LOGS_DIR={ROOT}/var/gate-logs" in env.splitlines())
    check("script-worker-low-priority", (OUT / "taskpolicy.txt").exists()
          and (OUT / "taskpolicy.txt").read_text().split() == [str(poll)])
    check("env-has-deadline", before + 90 <= float(deadline) <= after + 90, deadline)
    if not rows():
        raise RuntimeError(f"tick exited {code} without a journal row: {err}")
    r = rows()[-1]
    check("runs-and-passes-exit", ran() and code == 3 and r["outcome"] == "ran" and r["exit"] == 3
          and r["cost_usd"] == 0.5, f"{r} {err[-200:]}")
    start = rows()[0]
    rid = start.get("run_id") or ""
    check("budget-ran-has-run-id", len(rows()) == 2 and start.get("outcome") == "started"
          and start["repo"] == "app" and r.get("outcome") == "ran"
          and rid == r.get("run_id") and len(rid) == 32 and UUID(rid).version == 4, str(rows()))
    check("env-scrubbed", env and "ghp_secret" not in env and "sk-x" not in env
          and "MY_SECRET" not in env, env[:300])
    check("env-script-has-cost-file", "\nHARNESS_COST_FILE=/" in env)
    check("env-script-no-run-status", "HARNESS_RUN_STATUS_FILE" not in env)
    check("script-no-round-limits", ran() and "HARNESS_ROUND_LIMITS=" not in env)
    check("env-has-policy", "HARNESS_UNATTENDED=1" in env and '"label": "agent-ready"' in env)
    check("shim-refuses-merge", (OUT / "merge-exit.txt").read_text().strip() == "3")
    p = subprocess.run([str(ROOT / "bin" / "watch-tick"), str(REPO), "../../escape"],
                       env={**os.environ, "HARNESS_ROOT": str(ROOT)}, capture_output=True, text=True)
    check("script-outside-repo-refused", p.returncode == 1 and "outside the repo" in rows()[-1]["reason"])

    check("resolve-conflicts-env-off", ran() and "HARNESS_WORKER_RESOLVE_CONFLICTS" not in env, err)
    cache_root = ROOT / "var" / "build-cache"
    check("build-cache-env-off", ran() and "HARNESS_BUILD_CACHE_DIR=" not in env
          and not cache_root.exists(), err)
    with (ROOT / "config" / "harness.yaml").open("a") as f:
        f.write("  worker:\n    shared_build_cache: true\n    resolve_conflicts: true\n")
    for lane in ("0",):  # A script worker has no extra lanes; lane paths: org_watch_worker.py
        reset()
        lane_env = {} if lane == "0" else {"HARNESS_WORKER_LANE": lane}
        code, err = tick(TEST_COST="0", **lane_env)
        cache = cache_root / REPO.name / f"lane-{lane}"
        check(f"build-cache-env-lane-{lane}", code == 0 and ran() and cache.is_dir()
              and f"HARNESS_BUILD_CACHE_DIR={cache}" in (OUT / "env.txt").read_text().splitlines(), err)
        check("resolve-conflicts-env-on", "HARNESS_WORKER_RESOLVE_CONFLICTS=1"
              in (OUT / "env.txt").read_text().splitlines(), err)
    config()

    # ------------------------------------------------------------ 3. budget
    reset()
    for _ in range(4):
        tick(TEST_COST="0.1")
    (OUT / "ran").unlink(missing_ok=True)
    code, err = tick(TEST_COST="0.1")
    check("daily-runs-cap", not ran() and "daily runs spent (4/4)" in rows()[-1]["reason"],
          str(rows()[-1]))
    reset()
    for _ in range(6):
        tick(TEST_COST="0")  # idle: found nothing to do
    (OUT / "ran").unlink(missing_ok=True)
    tick(TEST_COST="0.1")
    check("idle-runs-not-counted", ran() and rows()[-1]["outcome"] == "ran", str(rows()[-1]))
    reset()
    for _ in range(4):
        tick(TEST_COST="0", TEST_EXIT="1")  # failed, even at no cost: counts as work
    (OUT / "ran").unlink(missing_ok=True)
    tick(TEST_COST="0")
    check("failed-free-runs-counted", not ran() and "daily runs spent (4/4)" in rows()[-1]["reason"],
          str(rows()[-1]))
    reset()
    tick(TEST_COST="6")
    (OUT / "ran").unlink(missing_ok=True)
    tick(TEST_COST="1")
    check("repo-usd-cap", not ran() and "daily budget spent ($6.00/$5.00)" in rows()[-1]["reason"],
          str(rows()[-1]))
    reset()
    tick()  # writes no cost
    (OUT / "ran").unlink(missing_ok=True)
    code, err = tick(TEST_COST="0.1")
    check("no-cost-spends-the-day", not ran() and "reported no cost" in rows()[-1]["reason"],
          str(rows()[-1]))
    # Not a finite number >= 0: unknown, never a cost that slips past the caps.
    bad_costs = {"nan": "NaN", "infinity": "Infinity", "negative": "-1", "true": "true",
                 "false": "false", "string": '"0.5"', "huge-int": "1" + "0" * 400}
    for label, value in bad_costs.items():
        reset()
        code, err = tick(TEST_COST=value)
        r = rows()[-1]
        check(f"bad-cost-{label}-is-unknown", ran() and code == 0 and r["outcome"] == "ran"
              and r["cost_usd"] is None and "wrote no valid cost" in err, f"exit {code} {r} {err[-300:]}")
        (OUT / "ran").unlink(missing_ok=True)
        tick(TEST_COST="0.1")
        check(f"bad-cost-{label}-spends-the-day", not ran()
              and "reported no cost" in rows()[-1].get("reason", ""), str(rows()[-1]))
    # The rest of the cost file is hostile: the `ran` row is written, without the bad field.
    deep = "[" * 100_000 + "]" * 100_000
    for label, value in {"deep": deep, "deep-merged": '0.1, "merged": {"pr": ' + deep + "}",
                         "nested-merged": '0.1, "merged": {"pr": ' + "[" * 900 + "]" * 900 + "}",
                         "nan-wait": '0.1, "gate_wait_s": NaN', "inf-wait": '0.1, "gate_wait_s": Infinity',
                         "negative-wait": '0.1, "gate_wait_s": -1'}.items():
        reset()
        (OUT / "cost-in").write_text('{"cost_usd": %s}' % value)
        code, err = tick(TEST_COST_FROM="1")
        r = rows()[-1]
        # Python's nesting limit depends on the stack: some machines can read the deep file,
        # and then its cost is valid. The row must be there in both cases.
        costs = {"deep": (None,), "deep-merged": (None, 0.1)}.get(label, (0.1,))
        check(f"cost-file-{label}-row-written", code == 0 and r["outcome"] == "ran"
              and r["cost_usd"] in costs
              and "gate_wait_s" not in r and not (r.get("merged") or {}).get("pr"),
              f"exit {code} {str(r)[:300]} {err[-300:]}")
    reset()
    tick()
    config(budget=False)  # same journal: one unknown cost, then dollars and runs over the caps
    for spent in ("50", "50", "50", "50", "0.1"):
        (OUT / "ran").unlink(missing_ok=True)
        code, err = tick(TEST_COST=spent)
    check("budget-off-never-stops", ran() and rows()[-1]["outcome"] == "ran"
          and rows()[-1]["cost_usd"] == 0.1, str(rows()[-1]))
    config()
    reset()
    with RUNS.open("a") as fh:
        fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
                             "repo": "other", "outcome": "ran", "cost_usd": 25}) + "\n")
    tick(TEST_COST="0.1")
    check("global-usd-cap", not ran() and "global daily budget spent" in rows()[-1]["reason"],
          str(rows()[-1]))
    reset()
    day = time.strftime("%Y-%m-%d", time.gmtime())
    old = "2000-01-01"

    def seed(outcome, repo="app", ts=day, **fields):
        with RUNS.open("a") as fh:
            fh.write(json.dumps(dict(outcome=outcome, repo=repo, ts=ts, **fields)) + "\n")

    # A bad cost already in the journal: unknown spend, for its repo and for the global cap.
    for label, value in bad_costs.items():
        for repo, needle in (("app", "reported no cost"), ("other", "global daily budget spent")):
            reset()
            seed("ran", repo=repo, cost_usd=json.loads(value), exit=0)
            tick(TEST_COST="0.1")
            check(f"stored-cost-{label}-{repo}-blocks", not ran()
                  and needle in rows()[-1].get("reason", ""), str(rows()[-1:])[:500])
    # Bad old costs stay out of the estimate for a run in flight: the mean of 4 and 6 is 5.
    reset()
    for cost in (float("nan"), -100, True, "1", 4, 6):
        seed("ran", ts=old, cost_usd=cost)
    seed("started", run_id="pending")
    tick(TEST_COST="0.1")
    check("stored-bad-cost-not-in-estimate", not ran()
          and "daily budget spent ($5.00/$5.00)" in rows()[-1].get("reason", ""), str(rows()[-1:]))
    # A NaN cap in a policy that was stored before the parser refused it.
    reset()
    nan_cap = json.loads(STATE.read_text())["repos"]["ID-app"]["key1"]
    nan_cap["policy"]["daily_usd"] = float("nan")
    state(key1=nan_cap)
    tick(TEST_COST="0.1")
    check("stored-nan-cap-blocks", not ran() and "the cap is unknown" in rows()[-1].get("reason", ""),
          str(rows()[-1:]))
    state()
    # Good rows still work: an old unknown, idle runs (0 and 0.0), an int and a float.
    reset()
    seed("ran", ts=old, cost_usd=None)
    for cost in (0, 0.0, 0, 0.0, 1, 0.5):
        seed("ran", cost_usd=cost, exit=0)
    tick(TEST_COST="0.1")
    check("stored-good-costs-still-run", ran() and rows()[-1]["outcome"] == "ran", str(rows()[-1:]))
    reset()

    # Hold a real tick in its poll while the next tick takes the other slot.
    config(slots=2)
    seed("ran", ts=old, cost_usd=0.1)
    for cost in [4, 6] * 5:
        seed("ran", ts=old, cost_usd=cost)
    seed("ran", ts=old, cost_usd=0, exit=0)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(tick, TEST_COST="0.5", TEST_HOLD="1")
        try:
            until = time.monotonic() + 30
            while not (OUT / "holding").exists() and not first.done() and time.monotonic() < until:
                time.sleep(0.05)
            tick(TEST_COST="1")
            cost_blocked = "daily budget spent ($5.00/$5.00)" in rows()[-1].get("reason", "")
            for _ in range(3):
                seed("ran", cost_usd=0.1)
            tick(TEST_COST="1")
            count_blocked = "daily runs spent (4/4)" in rows()[-1].get("reason", "")
        finally:
            (OUT / "release").touch()
        code, err = first.result()
        check("budget-reserves-inflight", code == 0 and cost_blocked and count_blocked, err[-300:])
    config()
    reset()
    seed("ran", repo="other", ts=old, cost_usd=20)
    seed("started", repo="other", run_id="pending")
    tick(TEST_COST="1")
    check("budget-global-reserves-inflight", not ran() and "global daily budget spent ($20.00/"
          in rows()[-1].get("reason", ""), str(rows()[-1:]))
    reset()
    for i in range(4):
        seed("started", ts=old, run_id=f"old-{i}")
    seed("started", run_id="orphan")
    seed("ran", repo="other", cost_usd=19)
    tick(TEST_COST="1")
    fallback = "global daily budget spent ($20.00/$20.00)" in rows()[-1].get("reason", "")
    # Leave room under the global cap for the orphan and a new run.
    reset()
    seed("started", run_id="orphan")
    tick(TEST_COST="4")
    check("budget-orphan-one-run", fallback and ran() and rows()[-1]["outcome"] == "ran", str(rows()[-1:]))
    (TMP / "no-agents").mkdir(exist_ok=True)
    status = subprocess.run([str(ROOT / "bin/org-watch"), "status", "--json"],
                            env={**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1",
                                 "HARNESS_LAUNCH_AGENTS_DIR": str(TMP / "no-agents"),
                                 # Linux has no launchctl; status asks it about the org job.
                                 "HARNESS_LAUNCHCTL": shutil.which("false") or "false"},
                            capture_output=True, text=True, timeout=120)
    try:
        today = json.loads(status.stdout[status.stdout.index("{"):]).get("today", {})
    except ValueError:
        today = {}
    check("today-runs-ignores-started", status.returncode == 0
          and today.get("app", {}).get("runs") == 1,
          f"exit {status.returncode} {today} {status.stdout[-300:]} {status.stderr[-300:]}")
    reset()
    seed("started", run_id="stopped")
    seed("ran", run_id="stopped", terminated=True, cost_usd=None)
    tick(TEST_COST="4")
    allowed = ran()
    tick(TEST_COST="1")
    check("budget-terminated-one-run", allowed and "daily budget spent ($8.00/$5.00)"
          in rows()[-1].get("reason", ""), str(rows()[-1:]))
    reset()
    seed("ran", cost_usd=5)
    spent_dir = ROOT / "var" / "watch-slots"
    spent_dir.mkdir(parents=True, exist_ok=True)
    with (spent_dir / "slot-0.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, err = tick(TEST_COST="0.1")
    check("budget-first-look-before-slot", code == 0 and not ran()
          and rows()[-1]["outcome"] == "skipped" and "daily budget spent" in rows()[-1]["reason"]
          and not any(r["outcome"] == "started" for r in rows()), str(rows()[-1:]))
    reset()
    RUNS.write_text("{not json\n")
    code, err = tick(TEST_COST="0.1")
    last = json.loads(RUNS.read_text().splitlines()[-1])
    check("corrupt-log-refuses", not ran() and "budget is unknown" in last["reason"], str(last))

    # ------------------------------------------------------------ 4. slots
    reset()
    slot_dir = ROOT / "var" / "watch-slots"
    slot_dir.mkdir(parents=True, exist_ok=True)
    with (slot_dir / "slot-0.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, err = tick(TEST_COST="0.1")
    check("no-slot-defers", code == 75 and not ran() and len(rows()) == 1 and rows()[0]["outcome"] == "deferred",
          f"exit {code} {rows()[-1:]}")

    # ------------------------------------------------------------ 5. timeout
    reset()
    t0 = time.time()
    code, err = tick(TEST_SLEEP="60", TEST_COST="0.1", HARNESS_WATCH_TICK_TIMEOUT="2")
    child = int((OUT / "child.pid").read_text()) if (OUT / "child.pid").exists() else 0
    alive = False
    if child:
        try:
            os.kill(child, 0)
            alive = True
        except ProcessLookupError:
            pass
    check("timeout-kills-group", time.time() - t0 < 40 and child and not alive
          and rows()[-1].get("timed_out") is True, f"child {child} alive {alive} {rows()[-1:]}")

    reset()
    code, err = tick(TEST_TERM="1")
    records = rows()
    starts = [r for r in records if r.get("outcome") == "started"]
    records = [r for r in records if r.get("outcome") != "started"]
    check("sigterm-records-ran", code == 143 and len(records) == 1 and len(starts) == 1
          and records[0].get("run_id") == starts[0].get("run_id")
          and records[0].get("outcome") == "ran" and records[0].get("terminated") is True
          and records[0].get("exit") == -15 and records[0].get("duration_s", -1) >= 0
          and records[0].get("cost_usd") == 0.75, f"exit {code} {records} {err[-200:]}")

    # ------------------------------------------------------------ 6. pushes
    state(key2={"fingerprint": "f", "unprotected": True, "commit": TRUSTED})
    reset()
    tick(TEST_COST="0.1")
    check("unprotected-clean-run-keeps-trust", ran()
          and json.loads(STATE.read_text())["repos"]["ID-app"]["state"] == "trusted")
    git_shim = FAKEBIN / "git"
    git_shim.write_text('''#!/usr/bin/env python3
import fcntl, os, signal, sys
from pathlib import Path

out = Path(os.environ["OUT"])
broken = os.environ.get("TEST_GIT_BREAK")
if broken and (out / "ran").exists() and broken in sys.argv and "--git-common-dir" not in sys.argv:
    sys.exit(f"{broken} is broken")
if "fetch" in sys.argv and (out / "ran").exists():
    with Path(".git/agent-fetch.lock").open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            sys.exit("fetch ran without the lock")
    attempts = out / "post-fetches"
    with attempts.open("a") as log:
        print("fetch", file=log)
    if os.environ.get("TEST_FETCH_TERM"):
        os.kill(os.getppid(), signal.SIGTERM)
        signal.pause()
    if len(attempts.read_text().splitlines()) <= int(os.environ["TEST_FETCH_FAILS"]):
        if os.environ["TEST_FETCH_ERROR"] == "hang":
            signal.pause()
        sys.exit(os.environ["TEST_FETCH_ERROR"])
os.execv(os.environ["TEST_REAL_GIT"], ["git", *sys.argv[1:]])
''')
    git_shim.chmod(0o755)
    # Long sleeps in the tick are recorded, not slept. TEST_SLEEP_JUMP moves its
    # clock by that much too; TEST_SLEEP_SIGNAL sends it that signal instead;
    # TEST_SIGNAL_BURST then repeats it before each change of the signal mask;
    # TEST_SLEEP_HOLD waits for $OUT/release. TEST_HANG cuts the timeout of a
    # command with that word in it to 1 s.
    clock = TMP / "clock"
    clock.mkdir()
    (clock / "sitecustomize.py").write_text('''
import os, signal, time
real_sleep, real_clock, skew = time.sleep, time.monotonic, [0.0]
def sleep(secs):
    if secs < 1:
        return real_sleep(secs)
    with open(os.path.join(os.environ["OUT"], "sleeps"), "a") as log:
        print(int(secs), file=log)
    skew[0] += float(os.environ.get("TEST_SLEEP_JUMP", 0))
    if os.environ.get("TEST_SLEEP_SIGNAL"):
        burst.append(getattr(signal, os.environ["TEST_SLEEP_SIGNAL"]))
        os.kill(os.getpid(), getattr(signal, os.environ["TEST_SLEEP_SIGNAL"]))
        with open(os.path.join(os.environ["OUT"], "sleeps"), "a") as log:
            print(999, file=log)  # not reached: the signal ends the wait at once
    if os.environ.get("TEST_SLEEP_HOLD"):
        open(os.path.join(os.environ["OUT"], "holding"), "w").close()
        for _ in range(600):
            if os.path.exists(os.path.join(os.environ["OUT"], "release")):
                break
            real_sleep(0.1)
burst, real_mask = [], signal.pthread_sigmask
def mask(how, signals):
    if burst and os.environ.get("TEST_SIGNAL_BURST"):
        os.kill(os.getpid(), burst[0])
        real_sleep(0.01)  # let the handler run, if the signal is not blocked
    return real_mask(how, signals)
signal.pthread_sigmask = mask
time.sleep, time.monotonic = sleep, lambda: real_clock() + skew[0]
import subprocess
real_run = subprocess.run
def run(cmd, **kw):
    if os.environ.get("TEST_HANG", "?") in cmd:
        kw["timeout"] = 1
    return real_run(cmd, **kw)
subprocess.run = run
signal.signal(signal.SIGINT, signal.default_int_handler)  # a background job ignores it
''')

    def pushes(**env_extra: str) -> tuple[int, str, dict, dict, list[int], int, int]:
        """One tick: exit, stderr, repo state, last row, waits, fetches, gh queries."""
        state(key2={"fingerprint": "f", "unprotected": True, "commit": TRUSTED})
        reset()
        code, err = tick(PYTHONPATH=str(clock), TEST_REAL_GIT=REAL_GIT,
                         **{"TEST_COST": "0.1", "TEST_FETCH_FAILS": "0", "TEST_FETCH_ERROR": "remote unavailable",
                            **env_extra})
        lines = {f: (OUT / f).read_text().split() if (OUT / f).exists() else []
                 for f in ("sleeps", "post-fetches", "pulls-calls")}
        return (code, err, json.loads(STATE.read_text())["repos"]["ID-app"], rows()[-1],
                [int(x) for x in lines["sleeps"]], len(lines["post-fetches"]), len(lines["pulls-calls"]))

    def one_row(failures: int | None = 1) -> bool:
        """The run has one `ran` row, with what the tick knew when it ended."""
        done = [x for x in rows() if x["outcome"] == "ran"]
        return (len(done) == 1 and done[0]["run_id"] == rows()[0]["run_id"]
                and done[0]["cost_usd"] == 0.1 and done[0]["exit"] == 0
                and done[0].get("push_check_failures") == failures and bool(done[0]["direct_push"]))

    REAL_GIT = shutil.which("git") or "git"
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="1", TEST_FETCH_ERROR="cannot lock ref")
    check("fetch-lock-retry-no-revoke", code == 0 and s["state"] == "trusted" and fetches == 2
          and waits == [2] and r["outcome"] == "ran" and r["cost_usd"] == 0.1
          and r["direct_push"] is None and r.get("push_check_failures") is None, f"{r} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="2")
    check("push-check-transient-fetch-keeps-trust", code == 0 and s["state"] == "trusted"
          and fetches == 3 and waits == [5, 15] and r["outcome"] == "ran"
          and r["direct_push"] is None and r.get("push_check_failures") == 2
          and err.count("remote unavailable") == 2 and "passed, but only after 2" in err,
          f"{s['state']} {fetches} {waits} {r} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="99")
    check("push-check-permanent-fetch-revokes", code == 0 and s["state"] == "pending-approval"
          and "could not confirm" in s["revoked"]["why"] and "remote unavailable" in s["revoked"]["why"]
          and fetches == 4 and waits == [5, 15, 45] and r["direct_push"] == ["unknown"]
          and r.get("push_check_failures") == 4, f"{s} {fetches} {waits} {r} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="99", TEST_SLEEP_JUMP="590")
    check("push-check-time-window-revokes", s["state"] == "pending-approval" and fetches == 2
          and waits == [5] and "no time left" in err, f"{s} {fetches} {waits} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="99", TEST_SLEEP_SIGNAL="SIGTERM")
    check("push-check-sigterm-in-wait-revokes", code == 143 and s["state"] == "pending-approval"
          and "stopped before a retry" in s["revoked"]["why"] and fetches == 1 and waits == [5]
          and one_row(), f"{code} {s} {fetches} {rows()} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="99", TEST_SLEEP_SIGNAL="SIGINT")
    check("push-check-sigint-in-wait-revokes", code == 130 and s["state"] == "pending-approval"
          and "stopped before a retry" in s["revoked"]["why"] and one_row(),
          f"{code} {s} {rows()} {err[-300:]}")
    for sig, stopped in (("SIGTERM", 143), ("SIGINT", 130)):
        code, err, s, r, *_ = pushes(TEST_FETCH_FAILS="99", TEST_SLEEP_SIGNAL=sig, TEST_SIGNAL_BURST="1")
        check(f"push-check-{sig.lower()}-burst-revokes", code == stopped
              and s["state"] == "pending-approval" and "stopped before a retry" in s["revoked"]["why"]
              and one_row(), f"{code} {s} {rows()} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_TERM="1")
    check("push-check-sigterm-in-first-call-writes-row", code == 143 and one_row(failures=None)
          and "nobody checked this run" in err, f"{code} {rows()} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="1", TEST_FETCH_ERROR="hang",
                                                TEST_HANG="fetch")
    check("push-check-hung-fetch-retried", code == 0 and s["state"] == "trusted" and fetches == 2
          and waits == [5] and "timed out" in err, f"{code} {s['state']} {fetches} {err[-300:]}")
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="99", TEST_FETCH_ERROR="hang",
                                                TEST_HANG="fetch", TEST_SLEEP_JUMP="590")
    check("push-check-hung-fetch-revokes", code == 0 and s["state"] == "pending-approval"
          and "timed out" in s["revoked"]["why"] and fetches == 2, f"{code} {s} {fetches} {err[-300:]}")

    # A signal to the tick and to its process group while `org-watch revoke` runs.
    # The stand-in takes signals again first, as a child of uv does.
    revoker = ROOT / "bin" / "org-watch"
    revoker.unlink()
    revoker.write_text(f'''#!{sys.executable}
import os, signal, sys, time
signal.pthread_sigmask(signal.SIG_SETMASK, ())
open(os.environ["OUT"] + "/revokes", "a").write("revoke\\n")
if os.environ.get("TEST_REVOKE") == "hang":
    signal.pause()
if os.environ.get("TEST_REVOKE") == "fail":
    sys.exit("no state file")
tick = os.getppid()
if os.environ.get("TEST_REVOKE") == "signal":
    os.kill(tick, signal.SIGTERM)
    time.sleep(0.2)
    os.killpg(os.getpgid(tick), signal.SIGTERM)
    time.sleep(0.5)
os.execv({str(TARGET / "bin" / "org-watch")!r}, ["org-watch", *sys.argv[1:]])
''')
    revoker.chmod(0o755)
    for label, env_extra, failures, why in (
            ("second-signal-in-wait", {"TEST_FETCH_FAILS": "99", "TEST_SLEEP_SIGNAL": "SIGTERM"},
             1, "stopped before a retry"),
            ("signal-in-revoke-after-failure", {"TEST_FETCH_FAILS": "99"}, 4, "remote unavailable"),
            ("signal-in-revoke-after-direct-push", {"TEST_PUSH_MAIN": "1"}, None,
             "direct push to main during")):
        code, err, s, r, *_ = pushes(TEST_REVOKE="signal", **env_extra)
        check(f"push-check-{label}-revokes", code == 143 and s["state"] == "pending-approval"
              and why in s["revoked"]["why"] and one_row(failures=failures),
              f"{code} {s} {rows()} {err[-300:]}")
    for how in ("fail", "hang"):
        code, err, s, r, *_ = pushes(TEST_FETCH_FAILS="99", TEST_REVOKE=how, TEST_HANG="revoke")
        check(f"push-check-revoke-{how}-writes-stop", code == 0 and (ORG / "STOP").exists()
              and "wrote STOP" in err and one_row(failures=4), f"{code} {rows()} {err[-300:]}")
        (ORG / "STOP").unlink(missing_ok=True)
    revoker.unlink()
    revoker.symlink_to(TARGET / "bin" / "org-watch")

    # Another tick while the check waits: no slot is held, and the cost is known.
    config(slots=2)
    for label, cost, needle in (("known", "5", "daily budget spent ($5.00/$5.00)"),
                                ("unknown", "", "reported no cost"),
                                ("small", "0.1", None)):
        reset()  # no `holding` file from the last round
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(pushes, TEST_COST=cost, TEST_FETCH_FAILS="1", TEST_SLEEP_HOLD="1")
            try:
                until = time.monotonic() + 30
                while not (OUT / "holding").exists() and not first.done() and time.monotonic() < until:
                    time.sleep(0.05)
                with (slot_dir / "slot-0.lock").open("a") as fh:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        slot_free = True
                    except BlockingIOError:
                        slot_free = False
                held = [x["outcome"] for x in rows()]
                tick(TEST_COST="0.1", TEST_REAL_GIT=REAL_GIT, TEST_FETCH_FAILS="0",
                     TEST_FETCH_ERROR="")
                second = rows()[-1]
            finally:
                (OUT / "release").touch()
            code, err, s, r, *_ = first.result()
        admitted = second["outcome"] == "ran" and second["cost_usd"] == 0.1
        check(f"push-check-other-tick-{label}-cost", held == ["started", "checking"] and slot_free
              and (needle in second.get("reason", "") if needle else admitted)
              and r["outcome"] == "ran" and s["state"] == "trusted",
              f"{held} slot {slot_free} {second} {err[-300:]}")
        usage = [json.loads(x) for x in (ROOT / "var" / "usage.jsonl").read_text().splitlines()]
        check(f"push-check-{label}-row-not-in-usage-journal",
              usage and not any(x.get("outcome") == "checking" for x in usage))
    config()
    # A run with all three rows counts once: 3 runs of $1 leave room for a fourth.
    reset()
    state(key2={"fingerprint": "f", "unprotected": True, "commit": TRUSTED})
    for i in range(3):
        seed("started", run_id=f"r{i}")
        seed("checking", run_id=f"r{i}", cost_usd=1)
        seed("ran", run_id=f"r{i}", cost_usd=1, exit=0)
    tick(TEST_COST="0.1", TEST_REAL_GIT=REAL_GIT, TEST_FETCH_FAILS="0", TEST_FETCH_ERROR="")
    check("budget-checking-row-counts-once", ran() and rows()[-1]["outcome"] == "ran", str(rows()[-1:]))
    # The tick died in the check: its known cost stays.
    reset()
    seed("started", run_id="dead")
    seed("checking", run_id="dead", cost_usd=5)
    tick(TEST_COST="0.1")
    check("budget-checking-row-survives-kill", not ran()
          and "daily budget spent ($5.00/$5.00)" in rows()[-1].get("reason", ""), str(rows()[-1:]))
    code, err, s, r, waits, fetches, _ = pushes(TEST_FETCH_FAILS="1", TEST_PUSH_MAIN="1")
    check("push-check-direct-push-after-transient-revokes", s["state"] == "pending-approval"
          and "direct push to main during" in s["revoked"]["why"] and fetches == 2 and waits == [5]
          and len(r["direct_push"][0]) == 40, f"{s} {fetches} {waits} {r} {err[-300:]}")
    code, err, s, r, waits, fetches, calls = pushes(TEST_PUSH_MAIN="1", FAKE_PULLS='[{"number": 7}]')
    check("push-via-pr-keeps-trust", s["state"] == "trusted" and calls == 1 and waits == [], str(r))
    code, err, s, r, waits, fetches, calls = pushes(TEST_PUSH_MAIN="1")
    check("direct-push-revokes", s["state"] == "pending-approval"
          and "direct push to main during" in s["revoked"]["why"] and r.get("direct_push")
          and (fetches, calls, waits) == (1, 1, []), f"{s} {fetches} {calls} {waits} {err[-300:]}")
    code, err, s, r, waits, fetches, calls = pushes(TEST_PUSH_MAIN="2", FAKE_PULLS_OK="1")
    check("direct-push-stops-the-search", s["state"] == "pending-approval"
          and "direct push to main during" in s["revoked"]["why"] and len(r["direct_push"]) == 1
          and (calls, waits) == (1, []), f"{s} {calls} {waits} {r} {err[-300:]}")
    code, err, s, r, waits, fetches, calls = pushes(TEST_PUSH_MAIN="2", FAKE_PULLS_CARRIED="1")
    check("direct-push-under-a-newer-pr-revokes", s["state"] == "pending-approval"
          and "direct push to main during" in s["revoked"]["why"] and calls == 2, f"{s} {calls} {err[-300:]}")
    code, err, s, r, waits, fetches, calls = pushes(
        TEST_PUSH_MAIN="1", FAKE_PULLS_FAIL="1", FAKE_PULLS='[{"number": 7}]')
    check("push-check-transient-query-keeps-trust", s["state"] == "trusted"
          and (fetches, calls, waits) == (1, 2, [5]) and r.get("push_check_failures") == 1,
          f"{s} {fetches} {calls} {waits} {r} {err[-300:]}")
    code, err, s, r, waits, fetches, calls = pushes(
        TEST_FETCH_FAILS="2", TEST_PUSH_MAIN="1", FAKE_PULLS_FAIL="99")
    check("unverifiable-push-revokes", s["state"] == "pending-approval"
          and "could not confirm" in s["revoked"]["why"] and "HTTP 500" in s["revoked"]["why"]
          and (fetches, calls, waits) == (3, 2, [5, 15, 45]),
          f"{s} {fetches} {calls} {waits} {err[-300:]}")
    code, err, s, r, waits, fetches, calls = pushes(TEST_PUSH_MAIN="1", FAKE_PULLS="{not json")
    check("push-check-bad-json-revokes", code == 0 and s["state"] == "pending-approval"
          and "could not confirm" in s["revoked"]["why"] and calls == 4, f"{code} {s} {calls} {err[-300:]}")
    for broken, fetched in (("rev-list", 1), ("rev-parse", 4)):
        code, err, s, r, waits, fetches, calls = pushes(TEST_PUSH_MAIN="1", TEST_GIT_BREAK=broken)
        check(f"push-check-{broken}-error-revokes", code == 0 and s["state"] == "pending-approval"
              and f"{broken} is broken" in s["revoked"]["why"] and fetches == fetched,
              f"{code} {s} {fetches} {err[-300:]}")
    git_shim.unlink()

    # ------------------------------------------------------------ 7. drift
    def git(*a: str) -> None:
        subprocess.run(["git", *a], cwd=REPO, check=True, env=GENV, capture_output=True)

    def refused(needle: str = "differs from the trusted commit") -> bool:
        reset()
        code, _ = tick(TEST_COST="0.1")
        r = rows()[-1]
        return code == 1 and not ran() and r["outcome"] == "skipped" and needle in r["reason"]

    git("checkout", "-q", "main"); git("reset", "-q", "--hard", TRUSTED); git("clean", "-qfdx")
    state()
    poll.write_text(POLL + "# planted\n")
    check("drift-edited-poll-refused", refused(), str(rows()[-1:]))
    git("checkout", "-q", "--", ".")
    git("checkout", "-q", "-b", "agent/issue-1")
    poll.write_text(POLL + "# planted\n")
    git("commit", "-qam", "agent edits its own poll")
    check("drift-committed-on-branch-refused", refused(), str(rows()[-1:]))
    git("checkout", "-q", "main")
    (poll.parent / "helper.py").write_text("print('x')\n")
    check("drift-new-file-refused", refused(), str(rows()[-1:]))
    (poll.parent / "helper.py").unlink()
    (REPO / ".agent").mkdir()
    (REPO / ".agent" / "autonomy.yaml").write_text("enabled: true\n")
    check("drift-new-enablement-refused", refused(), str(rows()[-1:]))
    shutil.rmtree(REPO / ".agent")
    (poll.parent / "log").mkdir()
    (poll.parent / "log" / "launchd.log").write_text("tick\n")
    git("checkout", "-q", "-b", "agent/issue-2")
    (REPO / "src.txt").write_text("work\n")
    git("add", "src.txt"); git("commit", "-qm", "ordinary work")
    reset()
    tick(TEST_COST="0.1")
    check("drift-other-branch-clean-runs", ran(), str(rows()[-1:]))
    git("checkout", "-q", "main")
    state(key2={"fingerprint": "f", "unprotected": False})
    check("drift-no-trusted-commit-refused", refused("no trusted commit"), str(rows()[-1:]))
    # ------------------------------------------------------------ 8. standard
    state()
    policy = json.loads(STATE.read_text())["repos"]["ID-app"]["key1"]["policy"]
    standard_policy = {**policy, "worker": {"kind": "standard", "base_branch": "", "gate": ""}}

    def standard(worker=standard_policy["worker"]):
        state(key1={"ok": True, "policy": {**standard_policy,
              "worker": worker}})
        reset()

    worker_path = ROOT / "bin" / "agent-worker"
    worker_path.write_text('''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
if "HARNESS_RUN_STATUS_FILE" in os.environ:
    status = Path(os.environ["HARNESS_RUN_STATUS_FILE"])
    made = os.environ.get("TEST_STATUS", "file")  # what stands at the path when the run ends
    if made == "file":
        status.write_text(os.environ.get("TEST_STATUS_TEXT", "{}").replace("NOW", str(time.time())))
    elif made == "symlink":
        real = Path(os.environ["OUT"], "real-status")
        real.write_text(os.environ["TEST_STATUS_TEXT"])
        status.symlink_to(real)
    elif made == "fifo":
        os.mkfifo(status)
    elif made == "large":
        status.write_text(os.environ["TEST_STATUS_TEXT"] + " " * 1_000_000)
    elif made == "nested":
        status.write_text("[" * 100_000)
    status.with_suffix(".tmp").write_text("{}")
markers = Path(os.environ["HARNESS_ROOT"], "var/org-watch/running")
marker = {}
for _ in range(100):  # watch-tick writes it just after it starts this process
    try:
        marker = json.loads(next(markers.glob("*.json")).read_text())
        break
    except (StopIteration, ValueError, OSError):
        time.sleep(0.05)
Path(os.environ["OUT"], "standard.json").write_text(json.dumps({
    "status": os.environ.get("HARNESS_RUN_STATUS_FILE"), "marker": marker,
    "cwd": os.getcwd(), "argv": sys.argv, "base": os.environ["HARNESS_BASE_BRANCH"],
    "lane": os.environ.get("HARNESS_WORKER_LANE"),
    "round_limits": json.loads(os.environ.get("HARNESS_ROUND_LIMITS", "null")),
    "policy": json.loads(os.environ["HARNESS_POLICY"])}))
Path(os.environ["HARNESS_COST_FILE"]).write_text(
    os.environ.get("TEST_COST_TEXT", '{"cost_usd": 0.25, "gate_wait_s": 2.5}'))
if os.environ.get("TEST_END") == "hang":
    time.sleep(120)
if os.environ.get("TEST_END") == "term":
    import signal
    os.kill(os.getppid(), signal.SIGTERM)
    time.sleep(120)
''')
    worker_path.chmod(0o755)
    standard()
    status_dir = ROOT / "var/org-watch/run-status"
    status_dir.mkdir(parents=True, exist_ok=True)
    old, recent = status_dir / "old.json", status_dir / "recent.json"
    for f in (old, recent):
        f.write_text("{}")
    os.utime(old, (time.time() - 2 * 86400,) * 2)
    code, err = tick(".claude/dev-loop/poll", HARNESS_ROUND_LIMITS="{}")
    result = json.loads((OUT / "standard.json").read_text()) if (OUT / "standard.json").exists() else {}
    check("standard-runs-harness-worker", code == 0 and not ran()
          and result.get("cwd") == str(REPO) and result.get("argv") == [str(worker_path)]
          and result.get("policy") == standard_policy and rows()[-1].get("worker") == "standard"
          and rows()[-1].get("gate_wait_s") == 2.5 and rows()[-1].get("cost_usd") == 0.25, f"{result} {err[-300:]}")
    run_id = rows()[-1].get("run_id")
    check("run-status-path", result.get("status") == str(status_dir / f"{run_id}.json")
          and result.get("marker", {}).get("run_id") == run_id, f"{run_id} {result}")
    check("run-status-cleaned", [f.name for f in status_dir.iterdir()] == ["recent.json"],
          str(list(status_dir.iterdir())))
    # What the run did: `work` on the row.
    did = {"v": 1, "job": "issue", "result": "pr_open", "reason": "opened", "issue": 21, "pr": 32,
           "agents": 1, "models": ["acme-large-1"], "first_gate": "pass", "gate_kind": "gate", "asked": False,
           "tokens": {"input": 1, "output": 2, "cache_read": 3, "cache_write": 4},
           "phases": {"setup": 5, "agent": 600}}

    def status_text(phase: str = "finish", **over: object) -> str:
        return json.dumps({"v": 1, "phase": phase, "since": "SINCE", "work": {**did, **over}}).replace(
            '"SINCE"', "NOW")

    def tick_did(**env_extra: str) -> tuple[int, str, dict]:
        standard()
        code, err = tick(**{"TEST_STATUS_TEXT": status_text(), **env_extra})
        return code, err, rows()[-1]

    KEYS = {"repo", "outcome", "run_id", "exit", "duration_s", "cost_usd", "worker", "timed_out",
            "direct_push", "push_check_failures", "identity", "token_refresh_errors", "tokens_unrevoked",
            "gate_wait_s", "ts"}
    code, err, r = tick_did()
    check("work-on-row", code == 0 and r.get("work") == did and set(r) == KEYS | {"work"}
          and r["outcome"] == "ran" and r["cost_usd"] == 0.25 and "record" not in err, f"{r} {err[-300:]}")
    usage = json.loads((ROOT / "var/usage.jsonl").read_text().splitlines()[-1])
    report = subprocess.run([str(TARGET / "bin/usage-report"), "--json"], capture_output=True, text=True,
                            env={**os.environ, "HARNESS_ROOT": str(ROOT), "HOME": str(TMP / "no-agents")},
                            timeout=120)
    check("work-usage-report", usage.get("work") == did and report.returncode == 0, report.stderr[-300:])
    for made in ("none", "symlink", "fifo", "large", "nested", "file"):
        text = {"file": status_text(result="won")}.get(made, status_text())
        code, err, r = tick_did(TEST_STATUS=made, TEST_STATUS_TEXT=text)
        check(f"work-{made}-row-written", code == 0 and set(r) == KEYS and r["outcome"] == "ran"
              and r["cost_usd"] == 0.25 and err.count("no record of what this run did") == 1,
              f"exit {code} {r} {err[-300:]}")
        check(f"work-{made}-status-removed", not list(status_dir.glob("[0-9a-f]*.json")))
    code, err, r = tick_did(TEST_STATUS_TEXT=status_text(issue="21", pr=float("nan")))
    check("work-bad-field-left-out", r.get("work") == {k: v for k, v in did.items() if k not in ("issue", "pr")}
          and err.count("the record of this run is not complete") == 1, f"{r} {err[-300:]}")
    code, err, r = tick_did(TEST_STATUS_TEXT=status_text("gate", result=None, reason=None))
    check("work-worker-died", (r["work"]["result"], r["work"]["reason"]) == ("infra_error", "unknown_exit")
          and "ended without a result" in err, f"{r} {err[-300:]}")
    running = status_text("gate", result=None, reason=None)
    code, err, r = tick_did(TEST_STATUS_TEXT=running, TEST_END="hang", HARNESS_WATCH_TICK_TIMEOUT="2")
    check("work-timeout-keeps-phases", r["timed_out"] is True and r["work"]["phases"].pop("gate", 0) >= 1
          and r["work"] == {**did, "result": "killed", "reason": "timeout"}, f"{r} {err[-300:]}")
    code, err, r = tick_did(TEST_STATUS_TEXT=running, TEST_END="term")
    check("work-stopped-keeps-phases", code == 143 and r.get("terminated") is True and r["cost_usd"] == 0.25
          and r["work"]["phases"].pop("gate", -1) >= 0
          and r["work"] == {**did, "result": "killed", "reason": "stopped"}, f"exit {code} {r} {err[-300:]}")
    merged = {"pr": 7, "sha": "a", "head": "b", "base": "c"}
    code, err, r = tick_did(TEST_STATUS_TEXT=running, TEST_END="term",
                            TEST_COST_TEXT=json.dumps({"cost_usd": 0.25, "merged": merged}))
    check("work-stopped-after-merge-keeps-it", code == 143 and r.get("terminated") is True
          and r.get("merged") == merged and r["cost_usd"] == 0.25, f"exit {code} {r} {err[-300:]}")
    code, err, r = tick_did(TEST_STATUS="fifo", TEST_END="term")
    check("work-stopped-bad-file-row-written", code == 143 and r.get("terminated") is True
          and "work" not in r and r["cost_usd"] == 0.25, f"exit {code} {r} {err[-300:]}")
    # The budget does not read it: a wild record changes nothing, and hides nothing.
    standard()
    seed("ran", cost_usd=1, exit=0, work={**did, "cost_usd": 99, "result": "no_work"})
    code, err = tick()
    allowed = rows()[-1]["outcome"] == "ran"
    standard()
    seed("ran", cost_usd=5, exit=0, work={**did, "cost_usd": 0, "result": "no_work"})
    code, err = tick()
    check("work-not-in-budget", allowed and "daily budget spent ($5.00/$5.00)" in rows()[-1].get("reason", ""),
          str(rows()[-1:]))
    standard()
    code, err = tick(".claude/dev-loop/poll", HARNESS_ROUND_LIMITS="{}")
    check("standard-base-defaults-to-trusted", result.get("base") == "main", str(result))
    check("standard-no-round-limits", result and result["round_limits"] is None, str(result))
    check("lane-zero-by-default", result.get("lane") == "0" and "lane" not in rows()[-1],
          f"{result} {rows()[-1:]}")
    standard()
    code, err = tick(HARNESS_WORKER_LANE="1")
    check("lanes-cap-defers", code == 75 and not (OUT / "standard.json").exists()
          and rows()[-1].get("outcome") == "deferred" and rows()[-1].get("lane") == 1
          and "lane 1 is off" in rows()[-1].get("reason", ""), f"{rows()[-1:]} {err[-300:]}")
    shutil.rmtree(status_dir)
    status_dir.write_text("not a folder")
    standard()
    code, err = tick()
    check("run-status-dir-broken", code == 0 and rows()[-1].get("outcome") == "ran"
          and "no local run status" in err
          and json.loads((OUT / "standard.json").read_text())["status"] is None, err[-300:])
    status_dir.unlink()
    config(lanes=2)
    standard()
    code, err = tick(HARNESS_WORKER_LANE="1")
    result = json.loads((OUT / "standard.json").read_text()) if (OUT / "standard.json").exists() else {}
    check("lane-runs-under-cap", code == 0 and result.get("lane") == "1"
          and rows()[-1].get("outcome") == "ran" and rows()[-1].get("lane") == 1,
          f"{result} {rows()[-1:]} {err[-300:]}")
    state(key1={"ok": True, "policy": {**standard_policy, "max_parallel_workers": 1}})
    reset()
    code, err = tick(HARNESS_WORKER_LANE="1")
    check("repo-lowers-lanes", code == 75 and not (OUT / "standard.json").exists()
          and "1 worker lane(s)" in rows()[-1].get("reason", ""), f"{rows()[-1:]} {err[-300:]}")
    standard()
    code, err = tick(HARNESS_WORKER_LANE="8")
    check("lane-invalid-refused", code == 1 and not (OUT / "standard.json").exists()
          and "HARNESS_WORKER_LANE must be 0 to 7" in rows()[-1].get("reason", ""), err[-300:])
    config()
    poll.unlink()
    with (ROOT / "config" / "harness.yaml").open("a") as f:
        f.write("  worker: {round_size: 2, round_lines: 0, round_hours: 0.5}\n")
    standard({"kind": "standard", "base_branch": "release", "gate": "scripts/gate.sh",
              "check": "scripts/check", "rounds": "required"})
    code, err = tick(HARNESS_ROUND_LIMITS="{}")
    result = json.loads((OUT / "standard.json").read_text()) if (OUT / "standard.json").exists() else {}
    check("standard-missing-poll-runs", code == 0 and not ran() and result.get("base") == "release",
          f"{result} {err[-300:]}")
    check("standard-round-limits", result.get("round_limits") == {"size": 2, "lines": 0, "hours": 0.5,
                                                                   "active": 1})
    text = (ROOT / "config" / "harness.yaml").read_text()
    (ROOT / "config" / "harness.yaml").write_text(text.replace("{round_size: 2,", "{land_hours: 4, round_size: 2,"))
    code, err = tick()
    result = json.loads((OUT / "standard.json").read_text())
    check("standard-land-hours", result["round_limits"] == {"size": 2, "lines": 0, "hours": 0.5, "active": 1,
                                                            "land": 4}, f"{result} {err[-300:]}")
    (ROOT / "config" / "harness.yaml").write_text(text)
    (REPO / ".agent").mkdir(exist_ok=True)
    enable = REPO / ".agent" / "autonomy.yaml"
    enable.write_text("enabled: true\n")
    git("add", ".agent/autonomy.yaml"); git("commit", "-qm", "enable worker")
    trusted_enable = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, env=GENV,
                                    capture_output=True, text=True, check=True).stdout.strip()
    standard()
    saved = json.loads(STATE.read_text())
    saved["repos"]["ID-app"]["key2"]["commit"] = trusted_enable
    STATE.write_text(json.dumps(saved))
    enable.write_text("enabled: false\n")
    check("standard-edited-enablement-refused", refused()
          and not (OUT / "standard.json").exists(), str(rows()[-1:]))
    git("reset", "-q", "--hard", TRUSTED)
    for bad in (None, [], "standard", {}, {"kind": "other"}, {"kind": []},
                {"kind": "standard", "base_branch": 3}, {"kind": "standard", "gate": None},
                {"kind": "standard", "check": False}, {"kind": "standard", "rounds": 1},
                {"kind": "standard", "rounds": "optional"}):
        standard(bad)
        check(f"standard-bad-worker-{bad!r}", refused("bad worker policy")
              and not (OUT / "standard.json").exists(), str(rows()[-1:]))
    standard()
    worker_path.chmod(0o644)
    check("standard-not-executable-refused", refused("standard worker missing or not executable"))
    worker_path.unlink()
    check("standard-missing-worker-refused", refused("standard worker missing or not executable"))
    state(); reset()
    code, err = tick(TEST_COST="0.1")
    check("legacy-policy-still-runs-poll", code == 0 and ran()
          and rows()[-1].get("worker") == "script" and "work" not in rows()[-1]
          and "record" not in err, err[-300:])

    # Check the actual App hook with a configured base and an issue branch.
    import importlib.machinery
    wt = importlib.machinery.SourceFileLoader("watch_tick", str(TARGET / "bin/watch-tick")).load_module()
    protected = wt.protected_branches({"branch": "main"}, "release")
    hook = ORG / "shim" / "hooks" / "pre-push"
    for branch, expected in (("release", 1), ("agent/issue-7", 0)):
        p = subprocess.run([str(hook), "origin", str(BARE)], cwd=REPO, text=True,
                           input=f"refs/heads/agent/issue-7 {TRUSTED} refs/heads/{branch} {'0' * 40}\n",
                           env={**GENV, "HARNESS_WORKER_PROTECTED": " ".join(protected)},
                           capture_output=True, timeout=60)
        check(f"standard-push-hook-{branch}", p.returncode == expected, p.stderr)

    # ------------------------------------------------------------ 9. enablement
    sys.path.insert(0, str(TARGET / "lib"))
    import harness_lib as h  # PyYAML is optional at import time; parse dicts here.
    settings = h.parse_org_watch({"approvers": ["alice", "bob"]})
    data = {"version": 1, "enabled": True, "issue_authors": ["alice", "bob"],
            "label": "agent-ready", "limits": {"max_tries_per_issue": 2, "daily_usd": 5,
                                               "daily_runs": 6}}
    # The example's data, without a YAML dependency. Activation also parses the file itself.
    pol = h.parse_enablement({**data, "worker": {"kind": "standard"}}, settings)
    check("enablement-example", pol.worker_kind == "standard" and pol.base_branch == "" and pol.gate == "")
    pol = h.parse_enablement(data, settings)
    check("enablement-legacy", pol.worker_kind == "script"
          and pol.to_dict()["worker"] == {"kind": "script", "base_branch": "", "gate": ""}
          and h.worker_of({}) == {**pol.to_dict()["worker"], "check": "", "rounds": ""})
    worker = {"kind": "standard", "base_branch": "next", "gate": "scripts/gate.sh"}
    check("enablement-standard", h.parse_enablement({**data, "worker": worker}, settings).to_dict()["worker"] == worker)
    with_check = {**worker, "check": "scripts/check"}
    check("enablement-check-only", h.parse_enablement({**data, "worker": with_check}, settings).to_dict()["worker"]
          == with_check)
    bad_workers = [None, [], "standard", {}, {"kind": "other"}, {"kind": "standard", "unknown": 1},
                   {"kind": "script", "base_branch": ""}, {"kind": "script", "gate": ""},
                   {"kind": "standard", "base_branch": None}, {"kind": "standard", "gate": 3},
                   {"kind": "script", "check": ""}, {**with_check, "rounds": ""},
                   {**worker, "rounds": "required"}, {**with_check, "gate": "", "rounds": "required"},
                   {**with_check, "kind": "script", "rounds": "required"}]
    for base in ("a..b", "a b", "-next", "a:b", "a~b", "a^b", "a?b", "a*b", "a[b", "a\\b",
                 "a" * 101, "a\tb", "a\nb", "/a", "a/", "a.", "a//b", "a/.b", "a.lock", "@", "HEAD", "a@{b"):
        bad_workers.append({"kind": "standard", "base_branch": base})
    for gate in ("/gate.sh", "a/../gate", "a..b", "a b", "a\tb", "a\nb", "-gate", "a" * 201):
        bad_workers.append({"kind": "standard", "gate": gate})
        bad_workers.append({"kind": "standard", "check": gate})
    for bad in bad_workers:
        try:
            h.parse_enablement({**data, "worker": bad}, settings)
        except h.HarnessError:
            rejected = True
        else:
            rejected = False
        check(f"enablement-rejects-{bad!r}", rejected)

finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-tick: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
