#!/usr/bin/env python3
"""Exercise the foreground launcher in a temporary checkout with execv intercepted."""
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd())
MARKER = "fake-provider-value"
ENVRC = """\
echo "$MARKER"
echo "$MARKER" >&2
use_fixture
export OSS_API_KEY="$MARKER"
export OSS_API_BASE="$PWD/endpoint"
export PROFILE_KEY="$MARKER profile"
export CONFIG_KEY="$MARKER config"
export LITELLM_MASTER_KEY="$MARKER password"
export UNUSED_KEY="$MARKER other"
export PATH=/wrong HARNESS_ROOT=/wrong
"""


def intercept(root, case):
    original_path = os.environ["PATH"]

    def fake_exec(binary, argv):
        env = os.environ
        assert binary == str(root / "bin/litellm")
        assert MARKER not in repr(argv)
        assert env["PATH"] == original_path and env["HARNESS_ROOT"] == str(root)
        assert "UNUSED_KEY" not in env
        import harness_lib as h
        if case == "inherited":
            assert env["LITELLM_MASTER_KEY"] == MARKER + " inherited"
            assert env["OSS_API_KEY"] == MARKER + " inherited"
        else:
            assert env["LITELLM_MASTER_KEY"] == h.DEFAULT_MASTER_KEY
        if case in ("loaded", "inherited"):
            assert env["OSS_API_BASE"] == str(root / "endpoint")
            assert env["CONFIG_KEY"] == MARKER + " config"
            assert env["PROFILE_KEY"] == MARKER + " profile"
            if case == "loaded":
                assert env["OSS_API_KEY"] == MARKER
        else:
            assert not env.get("OSS_API_KEY")
        print("reached exec")

    with patch("os.execv", fake_exec):
        runpy.run_path(str(root / "bin/litellm-serve"), run_name="__main__")


def check(root):
    (root / "bin").mkdir()
    (root / "config").mkdir()
    (root / "lib").symlink_to(TARGET.resolve() / "lib")
    (root / "litellm").symlink_to(TARGET.resolve() / "litellm")
    shutil.copy(TARGET / "bin/litellm-serve", root / "bin")
    (root / "config/harness.yaml").write_text("tier: 32gb\noss: {enabled: true, api_key_env: CONFIG_KEY}\n")
    overrides = root / "config/tier-overrides.yaml"
    overrides.write_text("litellm_params:\n  local-big: {api_key: os.environ/PROFILE_KEY}\n")
    stub = root / "bin/direnv"
    stub.write_text("#!/bin/sh\n[ \"$1\" = stdlib ] && echo 'use_fixture() { :; }'\n")
    stub.chmod(0o755)
    (root / "bin/litellm").touch(mode=0o755)
    for case, script in [
        ("loaded", ENVRC), ("inherited", ENVRC.replace("use_fixture", ":")), ("broken", 'export OSS_API_KEY="$MARKER"\necho "$OSS_API_KEY" >&2\nfalse\n'),
        ("slow", 'echo "$MARKER" >&2\n/bin/sleep 20\n'), ("missing", None), ("local", None),
    ]:
        envrc = root / ".envrc"
        if script is None:
            envrc.unlink(missing_ok=True)
        else:
            envrc.write_text(script)
        if case == "inherited":
            stub.unlink()
        if case == "missing":
            overrides.unlink()
        if case == "local":
            overrides.write_text("models: {local-big: ollama/fixture}\n")
        env = dict(HOME=str(root), PATH=str(root / "bin"), HARNESS_ROOT=str(root),
                   OSS_API_KEY="", LITELLM_MASTER_KEY="", MARKER=MARKER)
        if case == "inherited":
            env.update(OSS_API_KEY=MARKER + " inherited", LITELLM_MASTER_KEY=MARKER + " inherited")
        result = subprocess.run([sys.executable, "-I", __file__, str(root), case],
                                env=env, capture_output=True, text=True, timeout=10)
        assert MARKER not in result.stdout + result.stderr, f"{case}: exposed a value"
        assert result.returncode == 0 and "reached exec" in result.stdout, f"{case}: failed to start"
        failed = case not in ("loaded", "inherited")
        assert (".envrc" in result.stderr) == failed, f"{case}: .envrc warning"
        assert ("local-big" in result.stderr) == (failed and case != "local"), f"{case}: hosted warning"
        if failed and case != "local":
            key = "OSS_API_KEY" if case == "missing" else "PROFILE_KEY"
            assert key in result.stderr, f"{case}: missing key name"
        print("ok  " + case)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        intercept(Path(sys.argv[1]), sys.argv[2])
    else:
        with tempfile.TemporaryDirectory() as tmp:
            check(Path(tmp).resolve())
