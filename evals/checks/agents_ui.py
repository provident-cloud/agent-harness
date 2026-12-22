#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=8.2,<9"]
# ///
"""bin/agents: the screen shows the right rows, and every key does its job.

Drives the real app without a terminal (Textual's pilot) on made-up agents, at
120x30 and 80x24, then runs the plain modes as a script would. Asserts on text,
not on screenshots, which change with Textual's version.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail.
"""
from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_sessions as fx  # noqa: E402  (the check: its made-up machine)

del sys.modules["agent_sessions"]  # bin/agents imports lib/agent_sessions.py by this name
sys.path.remove(str(HERE))
TARGET = fx.TARGET
expect = fx.expect
loader = importlib.machinery.SourceFileLoader("agents_bin", str(TARGET / "bin/agents"))
spec = importlib.util.spec_from_loader("agents_bin", loader)
ui = importlib.util.module_from_spec(spec)
sys.modules["agents_bin"] = ui
sys.dont_write_bytecode = True
loader.exec_module(ui)


class Fake:
    """A Collector whose agents the test sets."""

    def __init__(self, agents: list):
        self.agents, self.broken = agents, False

    def snapshot(self) -> list:
        if self.broken:
            raise RuntimeError("ps returned no processes")
        return list(self.agents)


def machine(tmp: Path) -> Fake:
    log = tmp / "log.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in (
        fx.asked("Fix the anvil"), fx.ran("make test"), fx.said("[red]not markup[/red] \x1b]52;c;eA==\x07end"))))
    now = time.time()

    def agent(pid: int, repo: str, ago: int, state: str, step: str, headless: bool, **kw: object):
        return ui.s.Agent(pid, kw.pop("kind", "claude"), now - ago, kw.pop("by", "manual"), headless, repo=repo,
                          state=state, step=step, last_write=now - 5, **kw)

    return Fake([
        agent(101, "anvil", 1860, "busy", "⚙ Bash: make test", True, by="watch lane 1", transcript=log,
              task="Fix the anvil"),
        ui.s.Agent(102, "-", now - 2640, "watch lane 0", True, repo="anvil", state="gate",
                   step="runs the final gate", issue=42, phase="gate", phase_since=now - 725),
        agent(103, "rocket", 60, "waiting", "» Which option [bold]do you want? " + "x" * 300, False)])


def table(app: object, name: str) -> list[list[str]]:
    t = app.query_one(f"#{name}")
    return [[str(c) for c in t.get_row_at(i)] for i in range(t.row_count)]


def line(app: object, name: str) -> str:
    return str(app.query_one(f"#{name}").render())


def log_text(app: object) -> str:
    return "\n".join(strip.text for strip in app.query_one("#log").lines)


async def until(pilot: object, ok) -> bool:
    for _ in range(100):
        await pilot.pause(0.05)
        if ok():
            return True
    return False


async def drive(size: tuple[int, int], tmp: Path) -> None:
    fake, at = machine(tmp), f"{size[0]}x{size[1]}: "
    ui.REFRESH_SECS = 0.1
    app = ui.build_app(fake)
    async with app.run_test(size=size) as pilot:
        await until(pilot, lambda: len(table(app, "repos")) == 3)
        rows = table(app, "repos")
        expect([r[:4] for r in rows] == [["all", "3", "2", "1"], ["anvil", "2", "2", "0"],
                                         ["rocket", "1", "0", "1"]], at + "repos and counts", rows)
        expect([app.query_one(f"#{i}").region.y for i in ("top", "where")] == [0, 1],
               at + "the header is on screen")
        expect("repos 2   agents 3   updated" in line(app, "top"), at + "header text", line(app, "top"))
        wide = app.query_one("#repos").virtual_size.width
        expect(wide <= size[0], at + "rows fit the width", wide)

        await pilot.press("j", "enter")
        await pilot.pause()
        rows = table(app, "agents")
        expect(app.view == "agents" and app.repo == "anvil" and len(rows) == 2, at + "enter opens a repo", rows)
        expect(any("101" in r for r in rows) == (size[0] >= 100), at + "PID shows only when wide", rows)
        expect(any(r[-5:] == ["#42", "44m", "gate", "12m", "runs the final gate"] for r in rows),
               at + "a run with no agent shows its issue, phase and time in it", rows)
        await pilot.press("enter")
        await pilot.pause()
        expect(app.view == "agents", at + "a run with no agent has no log to open")
        await pilot.press("j", "enter")
        await until(pilot, lambda: "make test" in log_text(app))
        text = log_text(app)
        expect(app.view == "log" and "▶ Fix the anvil" in text and "⚙ Bash: make test" in text,
               at + "enter opens the log", text)
        expect("[red]not markup[/red] end" in text and "\x1b" not in text, at + "log text is plain", text)
        with fake.agents[0].transcript.open("a") as fh:
            fh.write(json.dumps(fx.said("A later step")) + "\n")
        expect(await until(pilot, lambda: "A later step" in log_text(app)), at + "the log follows")
        await pilot.press("f")
        expect(not app.query_one("#log").auto_scroll and "follow off" in line(app, "where"),
               at + "f stops following", line(app, "where"))
        gone = fake.agents.pop(0)
        expect(await until(pilot, lambda: "■ exited" in log_text(app)), at + "the log says the agent exited")
        fake.agents.insert(0, gone)

        await pilot.press("escape")
        expect(app.view == "agents", at + "esc: log to agents")
        await pilot.press("escape")
        expect(app.view == "repos", at + "esc: agents to repos")
        await pilot.press("0")
        await until(pilot, lambda: len(table(app, "agents")) == 3)
        expect(app.repo == "all" and len(table(app, "agents")) == 3, at + "0 shows all repos")
        await pilot.press("slash", *"rock")
        await pilot.pause()
        rows = table(app, "agents")
        expect(len(rows) == 1 and rows[0][0] == "rocket", at + "/ filters", rows)
        expect("[bold]do" in rows[0][-1], at + "a step is not read as markup", rows)
        await pilot.press("enter")
        expect(app.view == "agents" and len(table(app, "agents")) == 1, at + "enter keeps the filter")
        await pilot.press("escape")
        await pilot.pause()
        expect(app.view == "agents" and len(table(app, "agents")) == 3, at + "esc clears the filter first")
        await pilot.press("h")
        await pilot.pause()
        expect(len(table(app, "agents")) == 2 and "headless only" in line(app, "top"),
               at + "h hides interactive sessions", line(app, "top"))
        await pilot.press("h")

        await pilot.press("j", "j")
        await pilot.pause()
        fake.agents.pop(1)  # the first row goes; the cursor stays on its agent
        await until(pilot, lambda: len(table(app, "agents")) == 2)
        expect(app.query_one("#agents").cursor_row == 1, at + "the cursor stays on its agent",
               app.query_one("#agents").cursor_row)

        await pilot.press("question_mark")
        await pilot.pause()
        expect(len(app.screen_stack) == 2, at + "? opens help")
        await pilot.press("x")
        await pilot.pause()
        expect(len(app.screen_stack) == 1, at + "a key closes help")

        fake.broken = True
        expect(await until(pilot, lambda: "STALE" in line(app, "top")) and len(table(app, "agents")) == 2,
               at + "a failed read keeps the rows and says STALE", line(app, "top"))
        await pilot.press("q")
    expect(app.return_code == 0, at + "q quits")


def plain(tmp: Path) -> None:
    m = fx.ordinary(tmp)
    m.claude_log(m.tmp / "rocket", fx.OLD, [fx.said(fx.HOSTILE)])
    env = {**m.env(), "HARNESS_ROOT": str(tmp / "root"), "COLUMNS": "160"}

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(TARGET / "bin/agents"), *args], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    p = run()
    expect(p.returncode == 0 and "\x1b" not in p.stdout and "\x07" not in p.stdout,
           "plain: piped output has no escape codes", p.stdout + p.stderr)
    expect([ln.split()[0] for ln in p.stdout.splitlines()] == ["REPO", "anvil", "magnet", "rocket"],
           "plain: one line per agent", p.stdout)
    expect("anvil" in run("--once").stdout, "plain: --once")
    rows = json.loads(run("--json").stdout)
    expect([r["repo"] for r in rows] == ["anvil", "magnet", "rocket"], "plain: --json", rows)


def main() -> int:
    for size in ((120, 30), (80, 24)):
        with tempfile.TemporaryDirectory(prefix="agents-ui-") as tmp:
            asyncio.run(drive(size, Path(tmp)))
    with tempfile.TemporaryDirectory(prefix="agents-ui-") as tmp:
        plain(Path(tmp))
    print(f"{len(fx.failures)} failure(s)" if fx.failures else "all passed")
    return 1 if fx.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
