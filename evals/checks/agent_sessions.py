#!/usr/bin/env python3
"""The agent session list: right transcript, right repo, no side effects.

Runs the real `bin/local watch-sessions` against a made-up machine: fake `ps`
and `lsof` on PATH, and a temporary home with Claude and Codex transcripts.

1. golden    text and --json output of `watch-sessions` on ordinary sessions.
2. clear     after /clear, a session's row follows the transcript that Claude's
             own session file names, not the older id in argv. A session file
             that is corrupt, or is from an earlier process, is ignored.
3. hostile   escape sequences in a transcript do not reach the terminal.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
OLD = "11111111-1111-4111-8111-111111111111"
NEW = "22222222-2222-4222-8222-222222222222"
THREAD = "33333333-3333-4333-8333-333333333333"
FMT = "%a %b %d %H:%M:%S %Y"
# Above any real pid on macOS or Linux, so /proc never answers for them.
WATCHED, DELEGATED, TYPED, TICK, SERVER = 99000001, 99000002, 99000003, 99000010, 99000011
failures: list[str] = []


def expect(ok: bool, what: str, detail: object = "") -> None:
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)
        if detail != "":
            print("      " + str(detail).replace("\n", "\n      "))


def said(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def ran(command: str) -> dict:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}


def asked(text: str) -> dict:
    return {"type": "user", "message": {"content": text}}


class Machine:
    """A home folder, a process table and the repos the processes work in."""

    def __init__(self, tmp: Path):
        self.tmp = tmp.resolve()
        self.home = self.tmp / "home"
        self.bin = self.tmp / "bin"
        self.bin.mkdir(parents=True)
        self.now = int(time.time())
        self.procs: dict[int, tuple[int, int, str]] = {}
        self.cwds: dict[int, Path] = {}
        for name in ("ps", "lsof"):
            exe = self.bin / name
            exe.write_text(f'#!/bin/sh\ncat "{self.tmp}/{name}.out"\n')
            exe.chmod(0o755)

    def proc(self, pid: int, ppid: int, ago: int, cmd: str, cwd: Path | None = None) -> None:
        self.procs[pid] = (ppid, self.now - ago, cmd)
        if cwd:
            cwd.mkdir(parents=True, exist_ok=True)
            self.cwds[pid] = cwd
        self.flush()

    def flush(self) -> None:
        (self.tmp / "ps.out").write_text("".join(
            f"{pid} {ppid} {datetime.fromtimestamp(t).strftime(FMT)} {cmd}\n"
            for pid, (ppid, t, cmd) in self.procs.items()))
        (self.tmp / "lsof.out").write_text("".join(
            f"p{pid}\nfcwd\nn{cwd}\n" for pid, cwd in self.cwds.items()))

    def claude_log(self, cwd: Path, sid: str, rows: list[dict]) -> Path:
        d = self.home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{sid}.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return f

    def codex_log(self, cwd: Path, rows: list[dict]) -> Path:
        d = self.home / ".codex/sessions/2030/01/02"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"rollout-2030-01-02T03-04-05-{THREAD}.jsonl"
        meta = {"type": "session_meta", "payload": {"cwd": str(cwd)}}
        f.write_text("".join(json.dumps(r) + "\n" for r in [meta, *rows]))
        return f

    def session_file(self, pid: int, sid: str, *, started: int | None = None, **extra: object) -> Path:
        d = self.home / ".claude/sessions"
        d.mkdir(parents=True, exist_ok=True)
        t = started if started is not None else self.procs[pid][1]
        f = d / f"{pid}.json"
        f.write_text(json.dumps({
            "pid": pid, "sessionId": sid,
            "procStart": datetime.fromtimestamp(t, timezone.utc).strftime(FMT), **extra}))
        return f

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "HARNESS_ROOT")}
        return {**env, "HOME": str(self.home), "NO_COLOR": "1",
                "PATH": f"{self.bin}:{os.environ['PATH']}"}

    def watch(self, *args: str) -> str:
        p = subprocess.run([sys.executable, str(TARGET / "bin/local"), "watch-sessions", *args],
                           env=self.env(), capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise RuntimeError(f"watch-sessions {args}: exit {p.returncode}\n{p.stderr}")
        return p.stdout


def ordinary(tmp: Path) -> Machine:
    m = Machine(tmp)
    m.proc(TICK, 1, 1900, "python bin/watch-tick /w/anvil")
    m.proc(SERVER, 1, 9000, "python mcp/delegate-server/server.py")
    m.proc(WATCHED, TICK, 1860, "claude -p Fix the anvil", m.tmp / "anvil")
    m.proc(DELEGATED, SERVER, 240, "codex exec --json -", m.tmp / "magnet")
    m.proc(TYPED, 1, 90, f"/opt/claude --session-id {OLD}", m.tmp / "rocket")
    m.claude_log(m.tmp / "anvil", "44444444-4444-4444-8444-444444444444", [
        asked("<preamble>skip me</preamble>"), asked("Fix the anvil"), ran("make test"),
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": "2 failed"}]}},
        said("The timeout  is not\nreset.")])
    m.codex_log(m.tmp / "magnet", [
        {"type": "response_item", "payload": {"type": "message", "role": "user",
                                              "content": [{"text": "Review the magnet"}]}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec",
                                              "arguments": json.dumps({"cmd": "rg retry"})}},
        {"type": "event_msg", "payload": {"type": "task_complete"}}])
    m.claude_log(m.tmp / "rocket", OLD, [asked("Old rocket task"), said("Old rocket step")])
    return m


GOLDEN = """\
[claude 99000001 anvil]  watch  up AGE  last write AGE ago
  task: Fix the anvil
  cwd:  TMP/anvil
  log:  TMP/home/.claude/projects/SLUG-anvil/44444444-4444-4444-8444-444444444444.jsonl
    ▶ Fix the anvil
    ⚙ Bash: make test
    ✗ 2 failed
    » The timeout is not reset.

[codex 99000002 magnet]  delegate  up AGE  last write AGE ago
  task: Review the magnet
  cwd:  TMP/magnet
  log:  TMP/home/.codex/sessions/2030/01/02/rollout-2030-01-02T03-04-05-33333333-3333-4333-8333-333333333333.jsonl
    ▶ Review the magnet
    ⚙ exec: rg retry
    ✓ task complete

[claude 99000003 rocket]  manual  up AGE  last write AGE ago
  task: Old rocket task
  cwd:  TMP/rocket
  log:  TMP/home/.claude/projects/SLUG-rocket/11111111-1111-4111-8111-111111111111.jsonl
    ▶ Old rocket task
    » Old rocket step

follow them live: bin/local watch-sessions -f
"""


def check_golden(tmp: Path) -> None:
    m = ordinary(tmp)

    def plain(text: str) -> str:
        text = text.replace(re.sub(r"[^A-Za-z0-9]", "-", str(m.tmp)), "SLUG").replace(str(m.tmp), "TMP")
        return re.sub(r"(up|last write) (\d+h)?(\d+m)?(\d+s)?(?= )", r"\1 AGE", text)

    out = plain(m.watch("--all", "--width", "200"))
    expect(out == GOLDEN, "golden: text output with --all", out)
    head = m.watch("--width", "200")
    expect("99000001" in head and "99000002" in head and "99000003" not in head,
           "golden: interactive sessions need --all", head)
    rows = json.loads(m.watch("--all", "--json"))
    keys = ["pid", "kind", "headless", "started", "argv", "cwd", "launched_by", "transcript", "task"]
    expect([list(r) for r in rows] == [keys] * 3, "golden: --json fields", rows)
    expect([(r["pid"], r["kind"], r["headless"], r["launched_by"], r["task"]) for r in rows] == [
        (WATCHED, "claude", True, "watch", "Fix the anvil"),
        (DELEGATED, "codex", True, "delegate", "Review the magnet"),
        (TYPED, "claude", False, "manual", "Old rocket task")], "golden: --json values", rows)


def check_clear(tmp: Path) -> None:
    m = ordinary(tmp)
    new = m.claude_log(m.tmp / "rocket", NEW, [asked("New rocket task")])

    def typed() -> dict:
        return next(r for r in json.loads(m.watch("--all", "--json")) if r["pid"] == TYPED)

    m.session_file(TYPED, NEW)
    expect(typed()["task"] == "New rocket task", "clear: follows the session file, not argv", typed())
    new.unlink()
    expect(typed()["transcript"] == "", "clear: no transcript yet shows none, not the old one", typed())
    m.session_file(TYPED, NEW, started=m.now - 5000)
    expect(typed()["task"] == "Old rocket task", "clear: another process's file is ignored", typed())
    for bad in ("{", "[]", "null", '{"pid": %d}' % TYPED):
        m.session_file(TYPED, NEW).write_text(bad)
        expect(typed()["task"] == "Old rocket task", f"clear: bad session file {bad!r} is ignored")
    m.session_file(TYPED, "../../../etc/passwd")
    expect(typed()["task"] == "Old rocket task", "clear: a session id must be a UUID")


def check_follow_clear(tmp: Path) -> None:
    m = ordinary(tmp)
    m.session_file(TYPED, OLD)
    m.claude_log(m.tmp / "rocket", NEW, [said("Step after clear")])
    p = subprocess.Popen([sys.executable, "-u", str(TARGET / "bin/local"), "watch-sessions", "-f",
                          "--all", "--interval", "0.2", "--width", "200"],
                         env=m.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    seen: list[str] = []
    timer = threading.Timer(30, p.kill)
    timer.start()
    try:
        for line in p.stdout:
            seen.append(line)
            if "Old rocket step" in line:
                m.session_file(TYPED, NEW)
            if "Step after clear" in line:
                break
    finally:
        timer.cancel()
        p.kill()
        p.wait()
    expect(any("Step after clear" in s for s in seen), "clear: -f moves to the new transcript",
           "".join(seen))


HOSTILE = ("a\x1b[31mred\x1b[0m \x1b]52;c;ZXZpbA==\x07b \x9b2Jc \x1bPq\x1b\\d "
           "\u202eevil \x1b]0;open \ud800 [red]e\rf\x00\x08")


def check_hostile(tmp: Path) -> None:
    m = ordinary(tmp)
    m.claude_log(m.tmp / "rocket", OLD, [asked(HOSTILE), ran(HOSTILE)])
    out = m.watch("--all", "--width", "200")
    bad = sorted({hex(ord(c)) for c in out
                  if (ord(c) < 32 and c != "\n") or 127 <= ord(c) < 160 or c in "\u202e\ud800"})
    expect(not bad, "hostile: no control character is printed", bad)
    expect("ared b c d evil" in out and "[red]e f" in out, "hostile: the readable text stays", out)


def main() -> int:
    for check in CHECKS:
        with tempfile.TemporaryDirectory(prefix="agent-sessions-") as tmp:
            check(Path(tmp))
    print(f"{len(failures)} failure(s)" if failures else "all passed")
    return 1 if failures else 0


CHECKS = [check_golden, check_clear, check_follow_clear, check_hostile]

if __name__ == "__main__":
    raise SystemExit(main())
