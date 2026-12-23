"""Find the agent CLI sessions that run on this machine, and read their steps.

Two things start headless agent sessions: a repo's poll script under a watch
(`claude -p`), and the delegate server (`codex exec --json` or `claude -p
--output-format json`). Neither shows anything while it runs: the JSON result
goes to a pipe its parent holds, and arrives only at exit. Both CLIs write a
transcript as they go, so that is what this reads:

  claude  ~/.claude/projects/<cwd, every non-alphanumeric -> '-'>/<session>.jsonl
  codex   $CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<thread>.jsonl
          (first line is session_meta, with the cwd)

Claude also keeps ~/.claude/sessions/<pid>.json, which names the session a
process is on NOW. It wins over argv: after /clear, a `--session-id` in argv
still names the old session. That file is not a documented interface, so it is
optional. Without it, a process is matched by an explicit --session-id /
--resume / thread id in argv, else by cwd and start time: the first file created
after the process started. Two sessions started in the same directory in the
same second can then swap.

Read-only: nothing here signals a process, takes a lock or writes a file.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

CLOCK_SLACK_SECS = 3.0       # ps start time has 1s resolution; files lag a little
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Codex rollouts and Claude transcripts carry an injected preamble as the first
# "user" message; it is not the task. Skip text that opens like markup.
PREAMBLE_RE = re.compile(r"^\s*<")


# Transcript text is untrusted: a file an agent read can hold terminal commands.
_ESCAPES = re.compile(
    r"(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x9c]{0,4096}(?:\x07|\x1b\\|\x9c)"  # OSC, DCS, ...
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b[ -/]*[0-~]")
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e"
                       "\u2066-\u2069\ud800-\udfff]")


def clean(text: object) -> str:
    """Text that is safe to print: no escape sequences, control or bidi characters.
    Keeps newline and tab."""
    text = _ESCAPES.sub("", str(text)).replace("\r", "\n")
    return _CONTROLS.sub("", text)


def _claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _claude_projects_dir() -> Path:
    return _claude_dir() / "projects"


def claude_session_file(pid: int, started: float) -> dict:
    """What Claude says process ``pid`` is doing, or {}. The recorded start time
    must match, so a file left by an earlier process with this pid is ignored."""
    try:
        rec = json.loads((_claude_dir() / "sessions" / f"{pid}.json").read_text())
        born = datetime.strptime(rec["procStart"], "%a %b %d %H:%M:%S %Y")
        if (rec["pid"] == pid and UUID_RE.fullmatch(rec["sessionId"])
                and abs(born.replace(tzinfo=timezone.utc).timestamp() - started) <= CLOCK_SLACK_SECS):
            return rec
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _codex_sessions_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def ps_table() -> dict[int, tuple[int, float, str]]:
    """pid -> (ppid, start epoch, command) for every process."""
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,lstart=,command="],
        capture_output=True, text=True, check=False, timeout=20,
    ).stdout
    table: dict[int, tuple[int, float, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        try:
            started = datetime.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y").timestamp()
            table[int(parts[0])] = (int(parts[1]), started, parts[7])
        except ValueError:
            continue
    return table


def _proc_cwds(pids: list[int]) -> dict[int, str]:
    cwds: dict[int, str] = {}
    for pid in pids:  # Linux: free and exact
        try:
            cwds[pid] = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            pass
    rest = [p for p in pids if p not in cwds]
    if rest and shutil.which("lsof"):
        try:
            out = subprocess.run(
                ["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, rest))],
                capture_output=True, text=True, check=False, timeout=20,
            ).stdout
        except subprocess.TimeoutExpired:  # a dead network mount; the next snapshot tries again
            return cwds
        pid = 0
        for line in out.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and pid:
                cwds[pid] = line[1:]
    return cwds


def _classify(command: str, include_interactive: bool) -> tuple[str, bool] | None:
    """(kind, headless) for an agent CLI process, else None."""
    tokens = command.split()
    if tokens and Path(tokens[0]).name in ("node", "bun") and len(tokens) > 1:
        tokens = tokens[1:]
    if not tokens:
        return None
    name = Path(tokens[0]).name
    if name == "claude":
        headless = "-p" in tokens or "--print" in tokens
        if headless or (include_interactive and (len(tokens) == 1 or tokens[1].startswith("-"))):
            return "claude", headless
    elif name == "codex" and len(tokens) > 1:
        if tokens[1] == "exec":
            return "codex", True
        if include_interactive and (tokens[1].startswith("-") or tokens[1] == "resume"):
            return "codex", False
    elif name == "codex" and include_interactive:
        return "codex", False
    return None


def _launched_by(pid: int, table: dict[int, tuple[int, float, str]]) -> str:
    """What started this session: a watch tick, the delegate server, or a person."""
    seen = 0
    while pid in table and seen < 8:
        pid = table[pid][0]
        cmd = table.get(pid, (0, 0.0, ""))[2]
        if "watch-tick" in cmd or "dev-loop" in cmd:
            return "watch"
        if "delegate-server" in cmd:
            return "delegate"
        seen += 1
    return "manual"


def _birth(path: Path) -> float:
    st = path.stat()
    return getattr(st, "st_birthtime", st.st_mtime)


def _claude_transcript(pid: int, argv: str, cwd: str, started: float, taken: set[Path]) -> Path | None:
    root = _claude_projects_dir()
    now_on = claude_session_file(pid, started).get("sessionId")
    if now_on:  # None until its first message; an older transcript would be wrong
        return next(root.glob(f"*/{now_on}.jsonl"), None)
    tokens = argv.split()
    for flag in ("--session-id", "--resume", "-r"):
        if flag in tokens and tokens.index(flag) + 1 < len(tokens):
            sid = tokens[tokens.index(flag) + 1]
            for hit in root.glob(f"*/{sid}.jsonl"):
                if hit.stat().st_mtime >= started - CLOCK_SLACK_SECS:
                    return hit
    variants = {cwd, cwd.removeprefix("/private")}
    candidates: list[Path] = []
    for v in variants:
        d = root / re.sub(r"[^A-Za-z0-9]", "-", v)
        if d.is_dir():
            candidates += [f for f in d.glob("*.jsonl")
                           if f not in taken and _birth(f) >= started - CLOCK_SLACK_SECS]
    return min(candidates, key=_birth, default=None)


def _codex_meta_cwd(path: Path) -> str:
    try:
        with path.open() as fh:
            meta = json.loads(fh.readline())
        return str(meta.get("payload", {}).get("cwd", ""))
    except (OSError, ValueError):
        return ""


def _codex_transcript(pid: int, argv: str, cwd: str, started: float, taken: set[Path]) -> Path | None:
    root = _codex_sessions_dir()
    if not root.is_dir():
        return None
    recent = [f for f in root.glob("*/*/*/rollout-*.jsonl")
              if f.stat().st_mtime >= started - CLOCK_SLACK_SECS and f not in taken]
    ids = set(UUID_RE.findall(argv))
    for f in recent:  # `codex exec resume <thread>` appends to the old rollout
        if any(i in f.name for i in ids):
            return f
    real = os.path.realpath(cwd)
    fresh = [f for f in recent
             if _birth(f) >= started - CLOCK_SLACK_SECS
             and os.path.realpath(_codex_meta_cwd(f) or "/nonexistent") == real]
    return min(fresh, key=_birth, default=None)


def find_agent_sessions(include_interactive: bool = False) -> list[dict]:
    table = ps_table()
    procs = []
    for pid, (ppid, started, cmd) in table.items():
        hit = _classify(cmd, include_interactive)
        if hit:
            procs.append({"pid": pid, "kind": hit[0], "headless": hit[1],
                          "started": started, "argv": cmd})
    cwds = _proc_cwds([p["pid"] for p in procs])
    taken: set[Path] = set()
    for p in sorted(procs, key=lambda p: p["started"]):
        p["cwd"] = cwds.get(p["pid"], "")
        p["launched_by"] = _launched_by(p["pid"], table)
        finder = _claude_transcript if p["kind"] == "claude" else _codex_transcript
        t = finder(p["pid"], p["argv"], p["cwd"], p["started"], taken) if p["cwd"] else None
        if t:
            taken.add(t)
        p["transcript"] = t
    return sorted(procs, key=lambda p: p["started"])


def one_line(text: str, width: int) -> str:
    text = " ".join(clean(text).split())
    return text if len(text) <= width else text[: max(width - 1, 1)] + "…"


def _tool_summary(name: str, args: object) -> str:
    if isinstance(args, str):
        m = re.search(r'\bcmd\s*:\s*"((?:[^"\\]|\\.)*)"', args)  # codex `exec` JS tool
        if m:
            return m.group(1)
        try:
            args = json.loads(args)
        except ValueError:
            return args
    if isinstance(args, dict):
        for key in ("command", "cmd", "file_path", "path", "pattern", "url", "description", "prompt"):
            if args.get(key):
                return str(args[key])
    return json.dumps(args)


def render_event(kind: str, row: dict) -> list[str]:
    """Readable lines for one transcript row; [] for rows that carry nothing."""
    out: list[str] = []
    if kind == "claude":
        msg = row.get("message") or {}
        content = msg.get("content")
        if row.get("type") == "assistant" and isinstance(content, list):
            for c in content:
                if c.get("type") == "text" and c.get("text", "").strip():
                    out.append("» " + c["text"])
                elif c.get("type") == "tool_use":
                    out.append(f"⚙ {c.get('name')}: {_tool_summary(c.get('name', ''), c.get('input'))}")
        elif row.get("type") == "user":
            if isinstance(content, str) and not PREAMBLE_RE.match(content):
                out.append("▶ " + content)
            elif isinstance(content, list):
                for c in content:
                    if c.get("type") == "tool_result" and c.get("is_error"):
                        body = c.get("content")
                        if isinstance(body, list):
                            body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                        out.append("✗ " + str(body))
                    elif c.get("type") == "text" and not PREAMBLE_RE.match(c.get("text", "")):
                        out.append("▶ " + c["text"])
        return out
    p = row.get("payload") or {}
    ptype = p.get("type")
    if row.get("type") == "response_item" and ptype == "message":
        text = " ".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict))
        if text.strip() and p.get("role") == "assistant":
            out.append("» " + text)
        elif text.strip() and p.get("role") == "user" and not PREAMBLE_RE.match(text):
            out.append("▶ " + text)
    elif row.get("type") == "response_item" and ptype in ("function_call", "custom_tool_call"):
        out.append(f"⚙ {p.get('name')}: {_tool_summary(p.get('name', ''), p.get('arguments') or p.get('input'))}")
    elif row.get("type") == "event_msg" and ptype == "task_complete":
        out.append("✓ task complete")
    return out


def read_rows(path: Path, offset: int) -> tuple[list[dict], int]:
    """Whole JSON lines from ``offset``; a half-written last line waits for next time."""
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1
    rows = []
    for line in data[:end].splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows, offset + end


def session_task(s: dict) -> str:
    """The task: first real user message in the transcript, else argv."""
    if s["transcript"]:
        rows, _ = read_rows(s["transcript"], 0)
        for row in rows[:200]:
            for line in render_event(s["kind"], row):
                if line.startswith("▶ "):
                    return line[2:]
    return s["argv"]


def age(secs: float) -> str:
    secs = max(int(secs), 0)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m{secs % 60:02d}s"
    return f"{secs // 3600}h{secs % 3600 // 60:02d}m"


def tag(s: dict) -> str:
    return f"[{s['kind']} {s['pid']} {one_line(Path(s['cwd']).name, 200) or '?'}]"


# --------------------------------------------------------------------------
# Collector: the same sessions as a repeated, cheap snapshot (bin/agents)
# --------------------------------------------------------------------------

ACTIVE_SECS = 120            # no `status` from the CLI: written this recently = "active"
STEP_WINDOW = 64 * 1024      # read this much of a transcript's end to find the last step
MAX_WINDOW = 8 * 1024 * 1024
NO_AGENT = "no agent"
# bin/agent-worker's phases: (state, step) for a run with no agent process.
PHASES = {
    "select": ("select", "looks for an issue"),
    "setup": ("setup", "prepares the worktree"),
    "agent": ("agent", "starts the agent, or reads its result"),
    "gate_wait": ("gate wait", "waits for a gate slot"),
    "gate": ("gate", "runs the final gate"),
    "push": ("push", "pushes, opens the PR"),
    "merge": ("merge", "merges the PR"),
    "finish": ("finish", "reports the result"),
}


@dataclass
class Agent:
    pid: int
    kind: str                # claude, codex, or "-": a worker run with no agent process
    started: float
    started_by: str          # "watch lane N", "watch", "delegate" or "manual"
    headless: bool
    repo: str = "?"
    cwd: str = ""
    state: str = "starting"  # busy / idle / waiting (Claude says), active / quiet (guessed)
    task: str = ""
    step: str = ""           # the last logged step
    last_write: float | None = None
    transcript: Path | None = None
    argv: str = ""
    issue: int | None = None     # a standard worker's issue
    pr: int | None = None        # the PR whose merge conflicts it resolves
    phase: str = ""              # a key of PHASES
    phase_since: float | None = None
    # Only for a worker run. An agent process starts later than its run.
    run_id: str = ""
    lane: int | None = None
    run_started: float | None = None
    phases: dict[str, float] = field(default_factory=dict)  # seconds in each phase that ended


@dataclass
class Tail:
    """New rendered steps of one transcript at each poll()."""
    path: Path
    kind: str
    window: int = STEP_WINDOW
    offset: int | None = None
    inode: int = 0
    restarted: bool = False  # this poll began again: the file was replaced or got shorter

    def _render(self, rows: list[dict]) -> list[str]:
        out: list[str] = []
        for row in rows:
            try:
                out += [clean(line) for line in render_event(self.kind, row)]
            except (AttributeError, KeyError, TypeError):
                continue  # a row shape this code does not know
        return out

    def poll(self) -> list[str]:
        try:
            st = self.path.stat()
        except OSError:
            return []
        self.restarted = self.offset is not None and (st.st_ino != self.inode or st.st_size < self.offset)
        self.inode = st.st_ino
        if self.offset is not None and not self.restarted:
            if st.st_size == self.offset:
                return []
            rows, self.offset = read_rows(self.path, self.offset)
            return self._render(rows)
        window = self.window
        while True:  # one row can be larger than the window: look further back
            start = max(0, st.st_size - window)
            rows, self.offset = read_rows(self.path, start)
            lines = self._render(rows)
            if lines or start == 0 or window >= MAX_WINDOW:
                return lines
            window *= 4


@dataclass
class _Known:
    """What does not change for one process, and its open transcript."""
    cwd: str = ""
    repo: str = ""
    task: str = ""
    step: str = ""
    tail: Tail | None = None


def _repo_name(cwd: str) -> str:
    """The main checkout's folder name, also from inside a linked worktree; for a
    folder outside git, its own name."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        p = subprocess.run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, timeout=5, env=env, check=False)
        if p.returncode == 0 and p.stdout.strip():
            common = Path(p.stdout.strip())
            return common.parent.name if common.name == ".git" else common.name.removesuffix(".git")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "~" if Path(cwd) == Path.home() else Path(cwd).name or cwd


@dataclass
class Collector:
    """snapshot() lists every agent now. It raises when `ps` gives nothing; the
    caller then keeps its last snapshot. It never opens a slot or claim lock: a
    probe takes the lock for a moment, and a real tick can then find none free."""
    root: Path                                      # the harness checkout, for run markers
    _known: dict[tuple[int, float], _Known] = field(default_factory=dict)
    _markers: dict[Path, dict] = field(default_factory=dict)

    def _runs(self, table: dict[int, tuple[int, float, str]]) -> dict[int, dict]:
        """pid -> marker for each live run that bin/watch-tick recorded. A marker
        whose start time does not match the process is stale: ignored, not removed."""
        seen: dict[Path, dict] = {}
        for f in sorted((self.root / "var/org-watch/running").glob("*.json")):
            try:
                rec = json.loads(f.read_text())
                born = datetime.strptime(rec["lstart"], "%a %b %d %H:%M:%S %Y").timestamp()
                seen[f] = {"pid": int(rec["pid"]), "repo": str(rec["repo"]),
                           "lane": int(rec.get("lane") or 0), "born": born,
                           "run_id": str(rec.get("run_id") or "")}
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError):
                if f in self._markers:  # read while it was being written
                    seen[f] = self._markers[f]
        self._markers = seen
        return {r["pid"]: r for r in seen.values()
                if r["pid"] in table and table[r["pid"]][1] == r["born"]}

    def _phase(self, a: Agent, run: dict) -> None:
        """Fill in the run, and the issue and phase that bin/agent-worker wrote. Those are
        absent for a repo's own poll script, and for a run that an older tick started."""
        run_id = run["run_id"]
        a.run_id, a.lane, a.run_started = run_id, run["lane"], run["born"]
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            return
        try:
            rec = json.loads((self.root / "var/org-watch/run-status" / f"{run_id}.json").read_text())
            if rec["phase"] not in PHASES:
                return
            since = float(rec["since"])
            if not 0 <= since < 1e11:  # also NaN: a time that no caller can show
                return
            issue, pr = (int(rec[k]) if rec.get(k) is not None else None for k in ("issue", "pr"))
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            return
        a.phase, a.phase_since, a.issue, a.pr = rec["phase"], since, issue, pr
        work = rec.get("work")
        ended = work.get("phases") if isinstance(work, dict) else None
        a.phases = {k: float(v) for k, v in (ended.items() if isinstance(ended, dict) else ())
                    if k in PHASES and type(v) in (int, float) and 0 <= v < 1e7}

    def _processes(self, table: dict[int, tuple[int, float, str]]) -> list[tuple[Agent, dict]]:
        """(agent, Claude's session record) for each agent CLI process."""
        found = []
        with_file = {int(f.stem) for f in (_claude_dir() / "sessions").glob("*.json") if f.stem.isdigit()}
        codex = {pid for pid, (_, _, cmd) in table.items() if (_classify(cmd, True) or ("",))[0] == "codex"}
        for pid, (ppid, started, cmd) in table.items():
            rec = claude_session_file(pid, started) if pid in with_file else {}
            hit = _classify(cmd, True)
            if not hit and rec:  # argv does not say it, e.g. the desktop app's sessions
                hit = "claude", False
            if not hit or (pid in codex and ppid in codex):  # codex's launcher and its child
                continue
            found.append((Agent(pid, hit[0], started, _launched_by(pid, table), hit[1],
                                argv=cmd), rec))
        return sorted(found, key=lambda f: f[0].started)

    def snapshot(self) -> list[Agent]:
        table = ps_table()
        if not table:
            raise RuntimeError("ps returned no processes")
        runs = self._runs(table)
        found = self._processes(table)
        known = {(a.pid, a.started): self._known.get((a.pid, a.started)) or _Known() for a, _ in found}
        self._known = known
        cwds = _proc_cwds([a.pid for a, _ in found if not known[a.pid, a.started].cwd])
        taken = {k.tail.path for k in known.values() if k.tail}
        with_agent = set()
        for a, rec in found:
            k = known[a.pid, a.started]
            if not k.cwd:
                k.cwd = cwds.get(a.pid, "") or str(rec.get("cwd") or "")
                k.repo = clean(_repo_name(k.cwd)) if k.cwd else "?"
            a.cwd, a.repo = k.cwd, k.repo
            pid = a.pid
            for _ in range(12):  # up the process tree to a recorded run
                if pid in runs:
                    with_agent.add(pid)
                    a.repo = clean(runs[pid]["repo"])
                    a.started_by = f"watch lane {runs[pid]['lane']}"
                    self._phase(a, runs[pid])
                    break
                if pid not in table:
                    break
                pid = table[pid][0]
            self._read(a, rec, k, taken)
        for pid, run in runs.items():
            if pid not in with_agent:
                a = Agent(pid, "-", run["born"], f"watch lane {run['lane']}", True,
                          repo=clean(run["repo"]), state=NO_AGENT, step="setup, or the final gate")
                self._phase(a, run)
                if a.phase:
                    a.state, a.step = PHASES[a.phase]
                    if a.pr:
                        a.step += f" (conflicts in PR #{a.pr})"
                found.append((a, {}))
        return [a for a, _ in found]

    def _read(self, a: Agent, rec: dict, k: _Known, taken: set[Path]) -> None:
        """Fill in the agent's transcript, last step and state."""
        sid = rec.get("sessionId")
        if k.tail and sid and k.tail.path.stem != sid:  # /clear or /resume in the session
            k.tail, k.task, k.step = None, "", ""
        if not k.tail and k.cwd:
            finder = _claude_transcript if a.kind == "claude" else _codex_transcript
            path = finder(a.pid, a.argv, k.cwd, a.started, taken)
            if path:
                taken.add(path)
                k.tail = Tail(path, a.kind)
        if k.tail:
            a.transcript = k.tail.path
            lines = k.tail.poll()
            if lines:
                k.step = one_line(lines[-1], 500)
            if not k.task:
                k.task = self._task(k.tail)
            try:
                a.last_write = k.tail.path.stat().st_mtime
            except OSError:
                pass
        a.task, a.step = k.task, k.step
        if rec.get("status"):
            a.state = one_line(str(rec["status"]), 12)
        elif a.last_write:
            a.state = "active" if time.time() - a.last_write < ACTIVE_SECS else "quiet"

    @staticmethod
    def _task(tail: Tail) -> str:
        """The first real user message, looked for in the first 256 KB."""
        try:
            with tail.path.open("rb") as fh:
                head = fh.read(256 * 1024)
        except OSError:
            return ""
        rows = []
        for line in head.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        lines = tail._render([r for r in rows if isinstance(r, dict)])
        return next((one_line(ln[2:], 500) for ln in lines if ln.startswith("▶ ")), "")
