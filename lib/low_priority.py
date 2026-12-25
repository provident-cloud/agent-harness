"""Start a program below the CPU priority of the full gate. Standard library only.

Measured on macOS (Darwin 27) with a 12 s spin loop on a busy machine (`ps -o pri`, CPU seconds):

  launchd job, ProcessType unset        pri 20   2.9 s    (every child, also with `taskpolicy -a`)
  launchd job, ProcessType Interactive  pri 31  11.8 s    (as in a terminal)
  the same, under `taskpolicy -c utility`  pri 20   6.6 s

So a child cannot raise itself above its job: the job must be Interactive, and all
that is not the gate steps down to the priority that it had before.
"""
import os
import shutil


def low_priority() -> list[str]:
    """The words to put before a command, or [] where there is no taskpolicy (Linux).

    taskpolicy replaces itself with the program, so the pid stays the program's, and the
    children inherit the clamp. A program that does not exist is an exit code of taskpolicy,
    not a FileNotFoundError: look the program up first."""
    # A job's PATH can lack /usr/sbin.
    tool = shutil.which("taskpolicy", path=f"{os.environ.get('PATH', os.defpath)}:/usr/sbin")
    return [tool, "-c", "utility"] if tool else []
