"""Serialize fetches that update refs in a shared checkout."""
import fcntl
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

REF_RACE = re.compile(
    r"cannot lock ref|unable to update local ref|unable to create '[^\n]*\.lock': file exists",
    re.IGNORECASE,
)


def locked_fetch(
    common: Path, fetch: Callable[[], subprocess.CompletedProcess],
) -> subprocess.CompletedProcess:
    with (common / "agent-fetch.lock").open("a") as lock:
        deadline = time.monotonic() + 120
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    print("agent-fetch.lock timed out. Fetching without the lock.", file=sys.stderr)
                    break
                time.sleep(0.1)
        result = fetch()
        for _ in range(2):
            if result.returncode == 0 or not REF_RACE.search(result.stderr):
                break
            time.sleep(2)
            result = fetch()
        return result
