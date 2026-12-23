#!/usr/bin/env python3
"""Exercise the read-only checklist on a fictional machine."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
sys.path.insert(0, str(TARGET / "lib"))
sys.dont_write_bytecode = True
import factory_setup as dashboard
import harness_lib  # noqa: F401 -- before the tests patch sys.platform: urllib loads a Mac module by it

NOW = datetime(2031, 1, 15, tzinfo=timezone.utc)
SECRET = "secret-sentinel-399"
ODD = "we're busy; wait"
TOOLS = "brew uv git jq rg gh ollama litellm direnv mise".split()


def tree(base):
    return {p.relative_to(base): (s.st_size, s.st_mtime_ns)
            for p in [base, *base.rglob("*")] for s in [p.lstat()]}


class Setup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "harness"
        self.home = self.base / "home"
        self.path = self.base / "bin"
        self.path.mkdir()
        self.agents = self.home / "Library/LaunchAgents"
        self.state = self.root / "var/org-watch"
        self.cfg = {"tier": "32gb", "workspace_root": "~/work", "private_key_path": SECRET,
                    "org_watch": {"enabled": True, "repos": ["acme/api"], "approvers": ["alice"],
                                  "interval": 60, "app": {"id": 1, "installation_id": 2},
                                  "limits": {"max_parallel_workers_per_repo": 2}}}
        self.rec = {"name": "api", "state": "trusted", "key1": {"ok": True, "policy": {
            "worker": {"kind": "standard"}}}, "key2": {"fingerprint": SECRET}}
        self.env = patch.dict(os.environ, HOME=str(self.home), PATH=str(self.path),
                              HARNESS_ROOT=str(self.base / "wrong"), HARNESS_LAUNCH_AGENTS_DIR="")
        self.env.start()
        self.addCleanup(self.env.stop)
        mac = patch.object(sys, "platform", "darwin")
        mac.start()
        self.addCleanup(mac.stop)
        for name in [*TOOLS, "claude"]:
            self.write(self.path / name).chmod(0o700)
        self.write(".envrc", f'export OSS_API_KEY="{SECRET}"\n')
        self.config()
        self.hand = [{"remote": f"https://x:{SECRET}@github.com/acme/{n}.git"} for n in ("ui", "docs", "app")]
        self.write("config/repos.yaml", yaml.safe_dump({"repos": self.hand}))
        self.write(self.state / "repos.yaml", "repos: [{name: api}]")
        for name in ("ui", "docs", "app", "api"):
            self.write(self.home / "work" / name / ".git")
        for tier in ("32gb", "64gb", "128gb"):
            profile = TARGET / "litellm/profiles" / (tier + ".yaml")
            self.write(self.root / profile.relative_to(TARGET), profile.read_text())
        self.write("var/index.db")
        self.write(self.state / "last-tick", NOW.isoformat())
        self.records()
        for suffix in ("litellm", "org-watch", "watch.api", "watch.api+lane1"):
            self.write(self.plist(suffix), "/bin/watch-tick")
        self.write(self.root / "var/watch-slots/slot-0.lock")

    def write(self, path, content=""):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        self.mtime(path, 0)
        return path

    def mtime(self, path, age):
        t = NOW.timestamp() - age
        os.utime(path, (t, t))

    def plist(self, suffix):
        return self.agents / f"local.agent-harness.{suffix}.plist"

    def config(self):
        self.write("config/harness.yaml", yaml.safe_dump(self.cfg))

    def records(self, **extra):
        self.write(self.state / "state.json", json.dumps({"repos": {"1": self.rec, **extra}}))

    def snapshot(self, root=None):
        before = tree(self.base)
        env, cwd = os.environ.copy(), os.getcwd()
        stderr = io.StringIO()
        opened_locks = []
        real_open = io.open

        def open_file(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and str(path).endswith(".lock"):
                opened_locks.append(path)
                raise AssertionError
            return real_open(path, *args, **kwargs)
        with contextlib.ExitStack() as stack:
            forbidden = [stack.enter_context(patch.object(obj, name, side_effect=AssertionError))
                         for obj, name in ((subprocess, "Popen"), (socket, "socket"),
                                           (fcntl, "flock"), (fcntl, "lockf"), (os, "system"))]
            stack.enter_context(contextlib.redirect_stderr(stderr))
            stack.enter_context(patch.object(io, "open", open_file))
            result = dashboard.setup(root or self.root, NOW, home=self.home)
            for mock in forbidden:
                mock.assert_not_called()
        self.assertEqual(before, tree(self.base))
        self.assertEqual(env, dict(os.environ))
        self.assertEqual(cwd, os.getcwd())
        self.assertEqual("", stderr.getvalue())
        self.assertEqual([], opened_locks)
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertEqual(set(result), {"groups"})
        groups = result["groups"]
        self.assertEqual([g["name"] for g in groups], ["This machine", "Unattended work", "Repos"])
        for group in groups:
            self.assertEqual(set(group), {"name", "checks"})
            for r in group["checks"]:
                self.assertEqual(set(r), {"status", "text", "detail", "command"})
                self.assertIn(r["status"], ("done", "fix", "optional", "unknown"))
                self.assertEqual(r["command"].splitlines(), [r["command"]])
                if r["status"] == "unknown":
                    self.assertTrue(r["detail"])
        return [r for g in groups for r in g["checks"]]

    def test_healthy(self):
        rows = self.snapshot()
        self.assertEqual({r["text"] for r in rows if r["status"] != "done"},
                         {"Health check", "GitHub App for the workers", "ui: not watched",
                          "docs: not watched", "app: not watched"})
        self.assertIn("4 of 4", [r["detail"] for r in rows])
        self.assertIn("2 lanes installed.", [r["detail"] for r in rows])
        self.assertIn("bin/org-watch watch add acme/docs", [r["command"] for r in rows])

    def test_one_missing_file(self):
        for path, text in [
            (self.root / ".envrc", ".envrc is missing"),
            (self.path / "claude", "Agent CLI on PATH"),
            (self.root / "config/repos.yaml", "Team config"),
            (self.root / "config/harness.yaml", "Team config"),
            (self.root / "var/index.db", "Search index"),
            (self.plist("litellm"), "Proxy LaunchAgent installed"),
            (self.plist("org-watch"), "Org watch job installed"),
            (self.state / "last-tick", "Last org watch tick"),
            (self.plist("watch.api+lane1"), "api: missing watch"),
            (self.plist("watch.api"), "api: missing watch"),
            *((self.path / n, "Setup tools") for n in TOOLS),
        ]:
            with self.subTest(path=path):
                saved = path.with_suffix(".save")
                path.rename(saved)
                rows = self.snapshot()
                self.assertIn(text, [r["text"] for r in rows if r["status"] == "fix"])
                saved.rename(path)
        (self.home / "work/ui/.git").unlink()
        self.assertIn("3 of 4 (missing ui)", [r["detail"] for r in self.snapshot()])

    def test_ages(self):
        for path, limit, text in [(self.root / "var/index.db", 7 * 86400, "Search index"),
                                  (self.state / "last-tick", 180, "Last org watch tick")]:
            for age, status in [(limit, "done"), (limit + 1, "fix")]:
                self.mtime(path, age)
                self.assertEqual(next(r["status"] for r in self.snapshot() if r["text"] == text), status)
            self.mtime(path, 0)

    def test_keys(self):
        self.write(".envrc", 'export OSS_API_KEY="" # empty\n')
        for tier, status in [("32gb", "fix"), ("128gb", "done"), ("auto", "unknown")]:
            self.cfg["tier"] = tier
            self.config()
            self.assertEqual(self.snapshot()[0]["status"], status)
        self.write("config/tier-overrides.yaml", "models: {local-big: ollama/example}")
        self.assertEqual(self.snapshot()[0]["status"], "done")

    def test_stop_and_options(self):
        self.write(self.state / "STOP", SECRET)
        self.assertIn("Manual stop", [r["text"] for r in self.snapshot() if r["status"] == "fix"])
        self.cfg["org_watch"]["limits"]["daily_budget"] = False
        del self.cfg["org_watch"]["app"]
        self.config()
        rows = self.snapshot()
        self.assertIn("Workers use the machine user", [r["text"] for r in rows if r["status"] == "unknown"])
        self.assertIn("Daily budget", [r["text"] for r in rows if r["status"] == "optional"])
        with patch.object(sys, "platform", "linux"):
            self.assertIn("Unattended work needs macOS", [r["text"] for r in self.snapshot()])
        self.cfg["org_watch"] = {"enabled": False}
        self.config()
        rows = self.snapshot()
        self.assertTrue(all(r["status"] == "optional" for r in rows[8:]))

    def test_lifecycle(self):
        self.rec.update(name=ODD, state="pending-approval", revoked={"why": SECRET})
        self.rec.pop("key2")
        self.records()
        r = next(r for r in self.snapshot() if ODD in r["text"])
        self.assertEqual(r["status"], "fix")
        self.assertIn("revoked", r["text"])
        self.assertEqual(shlex.split(r["command"]), ["bin/org-watch", "trust", "--repo", ODD])
        for state, cmd in [("blocked", "unblock"), ("conflict", "unblock"), ("failed", "tick")]:
            self.rec.update(state=state)
            self.records()
            r = next(r for r in self.snapshot() if ODD in r["text"])
            self.assertEqual(shlex.split(r["command"])[1], cmd)

    def test_empty_and_invalid(self):
        self.assertTrue(self.snapshot(self.base / "empty"))
        for path in ("config/repos.yaml", "config/harness.yaml", "var/org-watch/repos.yaml"):
            with self.subTest(path=path):
                saved = (self.root / path).read_text()
                self.write(path, "[" + SECRET)
                self.assertIn("unknown", [r["status"] for r in self.snapshot() if r["text"] != "Health check"
                                          and r["command"] != "bin/org-watch app check"])
                self.write(path, saved)

    def test_bad_state(self):
        path = self.state / "state.json"
        for value in ([], {"repos": []}, {"repos": {"2": []}}, {"repos": {"2": {"name": []}}}):
            self.write(path, json.dumps(value))
            self.assertTrue(any(r["status"] == "unknown" and r["command"] == dashboard.STATUS
                                for r in self.snapshot()))
        for bad in ({"state": []}, {"key1": []}, {"key2": []}, {"key1": {"ok": "yes"}},
                    {"key2": {"fingerprint": []}}, {"suspended": 1},
                    {"key1": {"ok": True, "policy": []}},
                    {"key1": {"ok": True, "policy": {"worker": []}}}):
            self.records(other={**self.rec, "name": "bad", **bad})
            rows = self.snapshot()
            self.assertIn("Repo watch state", [r["text"] for r in rows if r["status"] == "unknown"])
            self.assertIn("api: both keys recorded", [r["text"] for r in rows if r["status"] == "done"])

    def test_shared_short_name(self):
        self.cfg["org_watch"]["repos"].append("example/api")
        self.config()
        rows = self.snapshot()
        for owner in ("acme", "example"):
            self.assertIn(owner + "/api", [r["text"] for r in rows if r["status"] == "unknown"])

    def test_state_read_error(self):
        path = self.state / "state.json"
        self.write(path, "[" + SECRET)
        self.assertIn("Repo watch state", [r["text"] for r in self.snapshot() if r["status"] == "unknown"])
        path.unlink()
        path.symlink_to(self.root / "var/watch-slots/slot-0.lock")
        self.assertIn("Repo watch state", [r["text"] for r in self.snapshot() if r["status"] == "unknown"])

    def test_lane_and_identity_evidence(self):
        self.write(self.plist("watch.api"), "hand-installed poll")
        self.assertIn("1 of 2 lanes installed.", [r["detail"] for r in self.snapshot()])
        self.write(self.plist("watch.api"), "bin/watch-tick")
        self.rec["key1"]["policy"]["max_parallel_workers"] = 1
        self.records()
        self.assertIn("api: extra watch", [r["text"] for r in self.snapshot()])
        self.plist("watch.api+lane1").unlink()
        self.assertIn("1 lane installed.", [r["detail"] for r in self.snapshot()])
        self.rec["suspended"] = {"why": SECRET}
        self.records()
        self.assertIn("api: suspended", [r["text"] for r in self.snapshot()])
        self.cfg["org_watch"]["app"].pop("id")
        self.config()
        self.assertIn("GitHub App for the workers", [r["text"] for r in self.snapshot() if r["status"] == "fix"])

    def test_bad_config_fields(self):
        for key, text in [("limits", "Daily budget"), ("app", "Worker identity"),
                          ("interval", "Last org watch tick")]:
            old = self.cfg["org_watch"][key]
            self.cfg["org_watch"][key] = SECRET
            self.config()
            rows = self.snapshot()
            self.assertIn(text, [r["text"] for r in rows if r["status"] == "unknown"])
            self.assertIn("Manual stop", [r["text"] for r in rows if r["status"] == "done"])
            self.cfg["org_watch"][key] = old

    def test_cli_alternatives(self):
        (self.path / "claude").rename(self.path / "codex")
        target = self.home / ".local/bin/litellm"
        target.parent.mkdir(parents=True)
        (self.path / "litellm").rename(target)
        self.assertFalse(any(r["status"] == "fix" for r in self.snapshot()))

    def test_unsafe_name(self):
        self.records(other={"name": "https://user:" + SECRET + "@invalid", "state": "failed"})
        self.assertIn("Repo watch state", [r["text"] for r in self.snapshot() if r["status"] == "unknown"])
        self.records(other={"name": "bad\ncommand", "state": "failed"})
        self.snapshot()

    def test_failed_check(self):
        before = self.snapshot()
        with patch.object(dashboard.Checklist, "tools", side_effect=PermissionError(SECRET)):
            after = self.snapshot()
        self.assertEqual([i for i, pair in enumerate(zip(before, after)) if pair[0] != pair[1]], [1])
        self.assertEqual(after[1]["status"], "unknown")

    def test_no_yaml(self):
        with patch.dict(sys.modules, {"yaml": None}):
            self.assertTrue(any("PyYAML" in (r["detail"] or "") for r in self.snapshot()))


if __name__ == "__main__":
    unittest.main()
