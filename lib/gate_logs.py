"""Keep the logs of a full gate that was not green, under var/gate-logs/<name>/.

The worktree is removed at the end of a run, and a GitHub comment holds only the last lines.
One folder for each gate: output.log (what the gate printed), and the last part of each new
`*.log` file in the worktree, because a gate often writes its tests' output there. The gate
runs code of a PR: never follow a link, and redact each file. Standard library only.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

KEEP = 30  # folders; the oldest go first
MAX_FILES = 8  # with output.log
MAX_BYTES = 1_000_000  # the end of each file: so at most 8 MB a gate, 240 MB in all
NO_LINE = b"(Too long, and no line break near the end: not kept, because it can have a part of a secret.)\n"
FOLDER = "var/gate-logs"
NAME = re.compile(r"\d{8}T\d{6}Z-[a-z]{1,10}-\d{1,10}-\d{1,3}", re.ASCII)


def _end(raw: bytes, cut: bool = False) -> bytes:
    """The end of raw. cut: its start is already gone. Without its first part a secret is not
    known as one, so a cut also drops the rest of that line, and of a private key. When nothing
    is left, a note says so."""
    if not cut and len(raw) <= MAX_BYTES:
        return raw
    raw = raw[-MAX_BYTES:].partition(b"\n")[2]
    key = re.match(rb"(?:(?!-----BEGIN )[\s\S])*?-----END [A-Z ]*-----", raw)
    return (raw[key.end():] if key else raw) or NO_LINE


def _tail(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(fd, "rb") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        fh.seek(max(0, info.st_size - MAX_BYTES))
        return _end(fh.read(MAX_BYTES), cut=info.st_size > MAX_BYTES)


def _found(wt: Path, timeout: float) -> list[Path]:
    """The newest `*.log` files that git does not track, ignored ones too. git follows no link."""
    p = subprocess.run(["git", "ls-files", "--others", "-z", "--", "*.log"], cwd=wt, timeout=timeout,
                       stdin=subprocess.DEVNULL, capture_output=True, check=True)
    root, files = wt.resolve(), []
    for name in p.stdout.split(b"\0"):
        path = root / os.fsdecode(name)
        try:
            info = path.lstat()
        except OSError:
            continue
        if name and stat.S_ISREG(info.st_mode) and info.st_size and path.resolve() == path:
            files.append((info.st_mtime, path))
    return [path for _, path in sorted(files, reverse=True)[:MAX_FILES - 1]]


def prune(folder: Path) -> None:
    for old in sorted(d for d in folder.iterdir() if NAME.fullmatch(d.name))[:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)  # another worker can be first


def save(folder: Path, job: str, count: int, wt: Path, output: str, redact: Callable[[str], str],
         timeout: float = 30) -> str:
    """The name of the new folder. count: which gate of this process it is. Raises OSError."""
    name = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{job}-{os.getpid()}-{count}"
    target = folder / name
    target.mkdir(parents=True)

    def write(to: str, raw: bytes) -> None:
        text = redact(raw.decode("utf-8", errors="replace"))
        while (target / to).exists():  # as an `output.log` in the worktree
            to = "_" + to
        (target / to).write_bytes(text.encode("utf-8", errors="replace")[-MAX_BYTES:])
    write("output.log", _end(output.encode("utf-8", errors="replace")))
    try:
        for path in _found(wt, timeout):
            write("__".join(path.relative_to(wt.resolve()).parts)[-200:], _tail(path))
    except (OSError, subprocess.SubprocessError):
        pass  # what is there is better than nothing
    prune(folder)
    return name
