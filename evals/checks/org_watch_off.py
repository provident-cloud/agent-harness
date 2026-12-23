#!/usr/bin/env python3
"""`bin/org-watch off | on | status`, against a fake launchctl.

1. off      writes STOP; unloads the org-watch job and every MANAGED watch
            (a hand-made watch is left alone), waiting until each is gone;
            kills a running worker's whole process group; ignores a stale
            record whose pid now names another process; journals it.
2. stays    while STOP exists, watch-tick and tick do nothing.
3. on       removes STOP and loads the installed jobs again; refused while
            org_watch.enabled is false.
4. status   shows STOP, repo states, today's runs and spend, and slots.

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
import time
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if shutil.which("uv") is None:
    print("org-watch-off: uv not on PATH")
    sys.exit(77)

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp()).resolve()
ROOT, AGENTS, LOADED, FAKEBIN = TMP / "root", TMP / "agents", TMP / "loaded", TMP / "fakebin"
ORG = ROOT / "var" / "org-watch"

# Loaded labels are files in LOADED. bootout removes the file after a short delay,
# like the real one returns before the label is free.
FAKE_LAUNCHCTL = r'''#!/bin/sh
echo "$*" >> "$LOADED/../launchctl.log"
case "$1" in
  print) [ -e "$LOADED/${2##*/}" ] && exit 0 || exit 113 ;;
  bootout) l="${2##*/}"; ( sleep 1; rm -f "$LOADED/$l" ) & exit 0 ;;
  bootstrap) b="$(basename "$3" .plist)"; touch "$LOADED/$b"; exit 0 ;;
esac
exit 0
'''


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def config(enabled: bool = True) -> None:
    (ROOT / "config" / "harness.yaml").write_text(
        f"version: 1\ntier: 32gb\nworkspace_root: {TMP / 'ws'}\norg_watch:\n"
        f"  enabled: {str(enabled).lower()}\n  owners: [acme]\n  approvers: [alice]\n"
        f"  quarantine_dir: '{TMP / 'q'}'\n")


def ow(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1",
           "HARNESS_LAUNCH_AGENTS_DIR": str(AGENTS), "HARNESS_LAUNCHCTL": str(FAKEBIN / "launchctl"),
           "LOADED": str(LOADED)}
    env.pop("HARNESS_NO_USAGE_LOG", None)
    return subprocess.run([str(ROOT / "bin" / "org-watch"), *args], env=env,
                          capture_output=True, text=True, timeout=180)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def lstart(pid: int) -> str:
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                          text=True).stdout.strip()


try:
    for d in (ROOT / "config", ROOT / "bin", AGENTS, LOADED, FAKEBIN, ORG / "running"):
        d.mkdir(parents=True, exist_ok=True)
    (ROOT / "lib").symlink_to(TARGET / "lib")
    for b in ("org-watch", "watch-tick"):
        (ROOT / "bin" / b).symlink_to(TARGET / "bin" / b)
    (FAKEBIN / "launchctl").write_text(FAKE_LAUNCHCTL)
    (FAKEBIN / "launchctl").chmod(0o755)
    config()
    for label, body in [("local.agent-harness.org-watch", "bin/org-watch tick"),
                        ("local.agent-harness.watch.app", "bin/watch-tick /ws/app"),
                        ("local.agent-harness.watch.handmade", "/ws/handmade/.claude/dev-loop/poll")]:
        (AGENTS / f"{label}.plist").write_text(f"<plist>{body}</plist>\n")
        (LOADED / label).touch()
    (ORG / "state.json").write_text(json.dumps({"version": 1, "repos": {"ID-app": {
        "name": "app", "owner": "acme", "full_name": "acme/app", "state": "trusted",
        "path": str(TMP / "ws" / "app"), "key1": {"ok": True}, "key2": {"unprotected": True}}}}))
    day = time.strftime("%Y-%m-%d", time.gmtime())
    (ORG / "runs.jsonl").write_text(json.dumps({"ts": f"{day}T01:00:00+00:00", "repo": "app",
                                                "outcome": "ran", "cost_usd": 1.25}) + "\n")

    # A running worker: its own session, with a child, as watch-tick starts it.
    worker = subprocess.Popen(["/bin/sh", "-c", "sleep 300 & sleep 300"], start_new_session=True)
    time.sleep(0.5)
    child = int(subprocess.run(["pgrep", "-g", str(worker.pid), "-n", "sleep"],
                               capture_output=True, text=True).stdout.split()[0])
    (ORG / "running" / "app.json").write_text(json.dumps(
        {"pid": worker.pid, "repo": "app", "lstart": lstart(worker.pid)}))
    # A stale record: the pid is a live process, but not the one recorded.
    bystander = subprocess.Popen(["sleep", "300"], start_new_session=True)
    (ORG / "running" / "old.json").write_text(json.dumps(
        {"pid": bystander.pid, "repo": "old", "lstart": "Mon Jan  1 00:00:00 2001"}))

    # ------------------------------------------------------------ 4. status (before)
    p = ow("status", "--json")
    data = json.loads(p.stdout or "{}")
    check("status-shows-run-and-spend", data.get("running") == ["app"]
          and data.get("today", {}).get("app", {}).get("usd") == 1.25
          and "RUNNING" in p.stderr and "unprotected" in p.stderr, p.stderr[-500:])

    journal = (ORG / "runs.jsonl").read_text()
    for label, bad in {"nan": "NaN", "infinity": "Infinity", "negative": "-1", "true": "true",
                       "string": '"abc"', "list": "[1]", "huge-int": "1" + "0" * 400}.items():
        (ORG / "runs.jsonl").write_text(journal + '{"ts": "%sT02:00:00+00:00", "repo": "app", '
                                        '"outcome": "ran", "cost_usd": %s}\n' % (day, bad))
        p = ow("status", "--json")
        today = json.loads(p.stdout or "{}").get("today", {}).get("app", {})
        check(f"status-bad-cost-{label}-unknown", p.returncode == 0 and "$1.25 +unknown" in p.stderr
              and today == {"runs": 2, "usd": 1.25, "unknown": True}, f"{today} {p.stderr[-300:]}")
    (ORG / "runs.jsonl").write_text(journal + "5\n")
    p = ow("status", "--json")
    check("status-non-object-line", p.returncode == 0 and "unreadable lines" in p.stderr, p.stderr[-300:])
    (ORG / "runs.jsonl").write_text(journal)

    # ------------------------------------------------------------ 1. off
    t0 = time.time()
    p = ow("off", "--why", "test stop")
    worker.wait(timeout=20)
    check("off-ok", p.returncode == 0, p.stderr[-400:])
    check("off-writes-stop", (ORG / "STOP").exists() and "test stop" in (ORG / "STOP").read_text())
    check("off-unloads-managed", not (LOADED / "local.agent-harness.org-watch").exists()
          and not (LOADED / "local.agent-harness.watch.app").exists())
    check("off-leaves-handmade", (LOADED / "local.agent-harness.watch.handmade").exists())
    check("off-kills-group", not alive(worker.pid) and not alive(child), f"child {child}")
    check("off-spares-reused-pid", alive(bystander.pid) and not (ORG / "running" / "old.json").exists())
    check("off-is-fast", time.time() - t0 < 30)
    log = [json.loads(x) for x in (ROOT / "var" / "usage.jsonl").read_text().splitlines()]
    check("off-journaled", any(r.get("event") == "off" and r.get("why") == "test stop" for r in log))

    # ------------------------------------------------------------ 2. stays
    p = subprocess.run([str(ROOT / "bin" / "watch-tick"), str(TMP / "ws" / "app")],
                       env={**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1"},
                       capture_output=True, text=True, timeout=60)
    last = json.loads((ORG / "runs.jsonl").read_text().splitlines()[-1])
    check("watch-tick-stopped", "STOP file present" in last.get("reason", ""), str(last))
    p = ow("tick")
    check("tick-stopped", p.returncode == 0 and "STOP is set" in p.stderr, p.stderr[-300:])
    p = ow("status")
    check("status-shows-stop", "STOPPED" in p.stderr and "test stop" in p.stderr, p.stderr[-300:])

    # ------------------------------------------------------------ 3. on
    config(enabled=False)
    p = ow("on")
    check("on-refused-when-disabled", p.returncode != 0 and (ORG / "STOP").exists(), p.stderr[-300:])
    config()
    p = ow("on")
    check("on-resumes", p.returncode == 0 and not (ORG / "STOP").exists()
          and (LOADED / "local.agent-harness.org-watch").exists()
          and (LOADED / "local.agent-harness.watch.app").exists(), p.stderr[-300:])
finally:
    for proc in ("worker", "bystander"):
        if proc in dir():
            try:
                os.killpg(globals()[proc].pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-off: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
