#!/usr/bin/env python3
"""bin/litellm-agent install, against stand-ins for launchctl, lsof, curl and sleep.

The older plist (sh.<name>.harness.litellm) must survive until the new job
answers, and the older job must be loaded again when the new one does not.
Touches no real job: HOME, the checkout and PATH are all temporary.
Exit 0 pass, 1 fail.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
OLD, NEW = "sh.acme.harness.litellm", "local.agent-harness.litellm"
FAILS: list[str] = []

# $S/loaded/<label> exists while a job is loaded. $S/fail names the step to break.
FAKES = {
    "launchctl": r'''
label=${2##*/}
case "$1" in
  print) [ -e "$S/loaded/$label" ] ;;
  bootout) [ "$(cat "$S/fail")" = stuck ] || rm -f "$S/loaded/$label" ;;
  bootstrap)
    label=$(basename "$3" .plist)
    [ -f "$3" ] || exit 5
    [ "$(cat "$S/fail")" = bootstrap ] && [ "$label" = "$NEW" ] && exit 5
    touch "$S/loaded/$label" ;;
esac''',
    "lsof": r'''
[ "$(cat "$S/fail")" = port ] && { echo 4242; exit 0; }
[ -n "$(ls "$S/loaded")" ] && echo 4242''',
    "curl": r'''
[ "$(cat "$S/fail")" = unhealthy ] && [ -e "$S/loaded/$NEW" ] && exit 7
[ -n "$(ls "$S/loaded")" ]''',
    "plutil": '[ "$(cat "$S/fail")" != lint ]',
    "sleep": ":",
}


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def install(tmp: Path, fail: str = "", old: str = "loaded"):
    root, home, state, fake = tmp / "root", tmp / "home", tmp / "state", tmp / "fake"
    agents = home / "Library" / "LaunchAgents"
    for d in (root / "bin", root / "launchd", root / "config", agents, state / "loaded", fake):
        d.mkdir(parents=True)
    shutil.copy(TARGET / "bin" / "litellm-agent", root / "bin")
    shutil.copy(TARGET / "launchd" / f"{NEW}.plist.template", root / "launchd")
    (root / "config" / "harness.yaml").write_text("litellm:\n  port: 4999\n")
    (state / "fail").write_text(fail)
    fakes = dict(FAKES, uv=":")
    if fail == "uv":
        del fakes["uv"]
    for name, body in fakes.items():
        (fake / name).write_text(f"#!/bin/sh\n{body.strip()}\n")
        (fake / name).chmod(0o755)
    (root / "setup.sh").write_text("#!/bin/sh\nexit 0\n")
    (root / "setup.sh").chmod(0o755)
    if old:
        (agents / f"{OLD}.plist").write_text("old plist")
    if old == "loaded":
        (state / "loaded" / OLD).touch()
    p = subprocess.run(["/bin/bash", str(root / "bin" / "litellm-agent"), "install"],
                       env={"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin", "S": str(state), "NEW": NEW},
                       capture_output=True, text=True, timeout=30)
    return (p, sorted(f.stem for f in agents.glob("*.plist")),
            sorted(f.name for f in (state / "loaded").iterdir()))


CASES = [  # name, step to break, older install, exit ok, plists left, jobs loaded
    ("migrates", "", "loaded", True, [NEW], [NEW]),
    ("older-plist-not-loaded", "", "on disk", True, [NEW], [NEW]),
    ("fresh-install", "", "", True, [NEW], [NEW]),
    ("no-uv-changes-nothing", "uv", "loaded", False, [OLD], [OLD]),
    ("bad-plist-changes-nothing", "lint", "loaded", False, [OLD], [OLD]),
    ("old-job-stuck", "stuck", "loaded", False, [OLD], [OLD]),
    ("bootstrap-fails-restores", "bootstrap", "loaded", False, [OLD], [OLD]),
    ("unhealthy-restores", "unhealthy", "loaded", False, [OLD], [OLD]),
    ("port-held-restores", "port", "loaded", False, [OLD], [OLD]),
    ("fresh-unhealthy-keeps-new", "unhealthy", "", False, [NEW], [NEW]),
]
for name, fail, old, good, plists, jobs in CASES:
    if fail == "uv" and any(Path(d, "uv").exists() for d in ("/usr/bin", "/bin")):
        print(f"ok   {name}: not testable here, uv is in a system folder")
        continue
    with tempfile.TemporaryDirectory() as t:
        p, got_plists, got_jobs = install(Path(t).resolve(), fail, old)
    check(name, (p.returncode == 0) == good and got_plists == plists and got_jobs == jobs,
          f"exit {p.returncode}, plists {got_plists}, loaded {got_jobs}\n{p.stdout}{p.stderr}")

sys.exit(1 if FAILS else 0)
