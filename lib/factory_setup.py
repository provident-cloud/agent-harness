"""Read the setup checklist without starting any harness service."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import sys
from datetime import datetime
from functools import cached_property
from pathlib import Path

STATUS = "bin/org-watch status"
TICK = "bin/org-watch tick"
CLI_COMMAND = "command -v claude || command -v codex"
TOOLS = ("brew", "uv", "git", "jq", "rg", "gh", "ollama", "litellm", "direnv", "mise")


def row(status, text, detail, command):
    return dict(status=status, text=text, detail=detail, command=command)


def checked(text, command, probe, *args):
    try:
        return probe(*args)
    except ImportError:
        return row("unknown", text, "Reading this configuration requires PyYAML.", command)
    except Exception:
        # Config errors can contain credentials or whole lines of .envrc.
        return row("unknown", text, "Local files could not confirm this check.", command)


def metadata(path):
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def read(path):
    target = path.resolve(strict=True)
    if target.name.endswith(".lock") or not stat.S_ISREG(target.stat().st_mode):
        raise ValueError
    return target.read_text(encoding="utf-8")


def mapping(value):
    if not isinstance(value, dict):
        raise ValueError
    return value


def yaml_file(path):
    import yaml

    return mapping(yaml.safe_load(read(path)))


def repo_name(value):
    # Never copy paths, URLs, or terminal controls into text or commands.
    if (not isinstance(value, str) or not value.strip() or not value.isprintable()
            or value in (".", "..") or any(c in value for c in "/\\@:")):
        raise ValueError
    return value


def watch_slug(remote):
    # Discard the entire authority, including any credentials.
    match = re.fullmatch(r"(?:https?://[^/]+/|ssh://[^/]+/|git@[^:]+:)"
                         r"([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?", remote)
    return match[1] if match and match[1].split("/")[1] not in (".", "..") else None


def registry(path):
    entries = yaml_file(path)["repos"]
    if not isinstance(entries, list):
        raise ValueError
    result = {}
    for entry in entries:
        entry = {"remote": entry} if isinstance(entry, str) else mapping(entry)
        remote = entry.get("remote", "")
        name = entry.get("name")
        if not name:
            # A URL query or fragment can carry an access token.
            if "?" in remote or "#" in remote:
                raise ValueError
            name = remote.rstrip("/").split("/")[-1].removesuffix(".git")
        result[repo_name(name)] = remote
    return result


def present(path, text, command):
    info = metadata(path)
    if info is None:
        return row("fix", text, "The file is missing.", command)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    return row("done", text, None, command)


def age(path, now, limit, text, command):
    info = metadata(path)
    if info is None:
        return row("fix", text, "No file has been recorded.", command)
    seconds = now.timestamp() - info.st_mtime
    if seconds < 0 or not stat.S_ISREG(info.st_mode):
        raise ValueError
    unit, scale = ("day", 86400) if seconds >= 86400 else ("min", 60)
    count = int(seconds / scale)
    unit += "s" if unit == "day" and count != 1 else ""
    return row("fix" if seconds > limit else "done", text, f"Updated {count} {unit} ago.", command)


class Checklist:
    def __init__(self, root, now, home):
        self.root = root
        self.now = now
        self._home = home
        self.config = root / "config"
        self.state = root / "var/org-watch"

    @cached_property
    def home(self):
        return self._home if self._home is not None else Path.home()

    @cached_property
    def agents(self):
        override = os.environ.get("HARNESS_LAUNCH_AGENTS_DIR")
        return self.root / override if override else self.home / "Library/LaunchAgents"

    @cached_property
    def cfg(self):
        return yaml_file(self.config / "harness.yaml")

    @cached_property
    def harness(self):
        # Only the pure parser: load_config and var_dir use the process root.
        if __package__:
            from . import harness_lib
        else:
            import harness_lib
        return harness_lib

    @cached_property
    def watch(self):
        return mapping(self.cfg.get("org_watch", {}))

    @cached_property
    def enabled(self):
        value = self.watch.get("enabled", False)
        if type(value) is not bool:
            raise ValueError
        return value

    def options(self, *fields):
        # Validate the fields this row uses, so a bad budget cannot hide STOP.
        return self.harness.parse_org_watch({k: self.watch[k] for k in fields if k in self.watch})

    @cached_property
    def hand(self):
        return registry(self.config / "repos.yaml")

    @cached_property
    def managed(self):
        path = self.state / "repos.yaml"
        return registry(path) if metadata(path) else {}

    def key_for(self, tier, overrides):
        profile = yaml_file(self.root / "litellm/profiles" / (tier + ".yaml"))
        params = next(e["litellm_params"] for e in profile["model_list"]
                      if e["model_name"] == "local-big")
        model = overrides.get("models", {}).get("local-big") or params["model"]
        if model.startswith(("ollama/", "ollama_chat/")):
            return None
        key = overrides.get("litellm_params", {}).get("local-big", {}).get("api_key", params.get("api_key"))
        if not key:
            return "OSS_API_KEY"
        if key.startswith("os.environ/"):
            name = key.removeprefix("os.environ/")
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError
            return name
        return None  # A literal in the profile must never reach the dashboard.

    def keys(self):
        path = self.root / ".envrc"
        if metadata(path) is None:
            return row("fix", ".envrc is missing", None, "cp .envrc.template .envrc")
        lines = read(path).splitlines()
        tier = self.cfg.get("tier", "auto").lower()
        tiers = ("32gb", "64gb", "128gb")
        if tier != "auto" and tier not in tiers:
            raise ValueError
        pins = self.config / "tier-overrides.yaml"
        overrides = yaml_file(pins) if metadata(pins) else {}
        # auto normally probes hardware with a subprocess. Compare possible tiers.
        required = {self.key_for(t, overrides) for t in (tiers if tier == "auto" else (tier,))}
        for key in sorted(required - {None}):
            value = ""
            for line in lines:
                match = re.fullmatch(r"\s*(?:export\s+)?" + key + r"=(.*)", line)
                if match:
                    rhs = match[1]
                    words = shlex.split(rhs, comments=True)
                    if (len(words) > 1 or (words and rhs[:1].isspace())
                            or any(char in rhs for char in "$`;|&<>")):
                        return row("unknown", ".envrc is present",
                                   "The assignment needs a shell to interpret it.", "./setup.sh --check")
                    value = words[0] if words else ""
            if not value:
                if len(required) > 1:
                    return row("unknown", ".envrc is present",
                               "The required key depends on the detected tier.", "./setup.sh --check")
                return row("fix", ".envrc is present", f"{key} needs a non-empty assignment.", "source .envrc")
        detail = "Required key assignments are present." if required - {None} else None
        return row("done", ".envrc is present", detail, "source .envrc")

    def tools(self):
        missing = [name for name in TOOLS if not shutil.which(name)]
        if "litellm" in missing:
            binary = self.home / ".local/bin/litellm"
            if binary.is_file() and os.access(binary, os.X_OK):
                missing.remove("litellm")
        if missing:
            return row("fix", "Setup tools", "Missing " + ", ".join(missing) + ".", "./setup.sh")
        return row("done", "Setup tools", None, "./setup.sh")

    def cli(self):
        found = any(shutil.which(name) for name in ("claude", "codex"))
        detail = None if found else "Install Claude Code or Codex."
        return row("done" if found else "fix", "Agent CLI on PATH", detail, CLI_COMMAND)

    def team(self):
        if any(metadata(self.config / file) is None for file in ("harness.yaml", "repos.yaml")):
            return row("fix", "Team config", "Run init to create the configuration.", "bin/init")
        _ = self.cfg, self.hand
        return row("done", "Team config", None, "bin/init")

    def clones(self):
        workspace = self.cfg.get("workspace_root") or "~/workspace"
        if workspace == "~" or workspace.startswith("~/"):
            workspace = self.home / workspace[1:].lstrip("/")
        workspace = self.root / workspace
        names = self.hand.keys() | self.managed.keys()
        missing = sorted(n for n in names if metadata(workspace / n / ".git") is None)
        detail = f"{len(names) - len(missing)} of {len(names)}"
        if missing:
            detail += " (missing " + ", ".join(missing) + ")"
        return row("fix" if missing else "done", "Repos cloned", detail, "bin/sync-workspace")

    def machine(self):
        proxy = "bin/litellm-agent install"
        return [
            checked(".envrc", "source .envrc", self.keys),
            checked("Setup tools", "./setup.sh", self.tools),
            checked("Agent CLI on PATH", CLI_COMMAND, self.cli),
            checked("Team config", "bin/init", self.team),
            checked("Repos cloned", "bin/sync-workspace", self.clones),
            checked("Search index", "bin/local index", age, self.root / "var/index.db", self.now,
                    7 * 86400, "Search index", "bin/local index"),
            checked("Proxy LaunchAgent installed", proxy, lambda: present(
                self.home / "Library/LaunchAgents/local.agent-harness.litellm.plist",
                "Proxy LaunchAgent installed", proxy)) if sys.platform == "darwin" else
            row("optional", "The proxy does not start by itself", "The start job uses launchd, on macOS only.",
                "./setup.sh --restart"),
            row("unknown", "Health check", "Run it to test the models.", "bin/local health"),
        ]

    def stop(self):
        stopped = metadata(self.state / "STOP") is not None
        return row("fix" if stopped else "done", "Manual stop",
                   "STOP is set." if stopped else "No STOP file.", "bin/org-watch on")

    def tick(self):
        return age(self.state / "last-tick", self.now, 3 * self.options("interval").interval,
                   "Last org watch tick", "bin/org-watch install")

    def identity(self):
        settings = self.options("app")
        if not (settings.app_id or settings.app_installation_id):
            return row("unknown", "Workers use the machine user",
                       "Checking access requires GitHub.", "gh auth status")
        if settings.app_id and settings.app_installation_id:
            return row("unknown", "GitHub App for the workers",
                       "Checking access requires GitHub.", "bin/org-watch app check")
        return row("fix", "GitHub App for the workers", "Both App IDs are required.", "bin/org-watch app check")

    def budget(self):
        if self.options("limits").limits.daily_budget:
            return row("done", "Daily budget", "Daily caps are on.", STATUS)
        return row("optional", "Daily budget", "Spending has no daily limit.", STATUS)

    def unattended(self):
        if not self.enabled:
            return [row("optional", "Org watch is off", None, STATUS)]
        result = []
        install = "bin/org-watch install"
        if sys.platform == "darwin":
            result.append(checked("Org watch job installed", install, lambda: present(
                self.agents / "local.agent-harness.org-watch.plist", "Org watch job installed", install)))
            result.append(checked("Last org watch tick", install, self.tick))
        else:
            result.append(row("optional", "Unattended work needs macOS", "The scheduler uses launchd.", STATUS))
        result.append(checked("Manual stop", "bin/org-watch on", self.stop))
        result.append(checked("Worker identity", "bin/org-watch app check", self.identity))
        result.append(checked("Daily budget", STATUS, self.budget))
        return result

    def repo(self, name, record, watched, managed, remote):
        arg = "--repo" + ("=" if name.startswith("-") else " ") + shlex.quote(name)
        verify = "bin/org-watch verify " + arg
        if not self.enabled:
            return row("optional", name + ": org watch is off", None, STATUS)
        if record is None:
            if watched or managed:
                return row("fix", name + ": no watch state", "Run a tick to check this repo.", TICK)
            # Only carry the owner/name to the command, never the raw remote.
            slug = watch_slug(remote)
            command = "bin/org-watch watch add " + shlex.quote(slug) if slug else "bin/org-watch watch list"
            return row("optional", name + ": not watched", "Add it if you want unattended work.", command)
        state = record["state"]
        for field in ("suspended", "revoked"):
            if record.get(field) is not None:
                mapping(record[field])
        if record.get("suspended"):
            return row("fix", name + ": suspended", "A tick checks trust again.", TICK)
        if state in ("blocked", "conflict"):
            return row("fix", name + ": " + state, "Resolve the checkout problem before retrying.",
                       "bin/org-watch unblock " + arg)
        if state == "failed":
            return row("fix", name + ": clone failed", "A tick retries the checkout.", TICK)
        key1 = mapping(record.get("key1", {}))
        ok = key1.get("ok", False)
        if type(ok) is not bool:
            raise ValueError
        if state == "pending-approval":
            if record.get("revoked"):
                reason = "trust revoked"
            else:
                reason = "awaiting approval"
            return row("fix", name + ": " + reason, None, "bin/org-watch trust " + arg if ok else verify)
        if state != "trusted" or record.get("revoked"):
            raise ValueError
        fingerprint = mapping(record.get("key2", {})).get("fingerprint", "")
        if not isinstance(fingerprint, str):
            raise ValueError
        if not ok or not fingerprint:
            return row("fix", name + ": trust is incomplete", None, verify)
        policy = mapping(key1.get("policy", {}))
        if sys.platform != "darwin":
            return row("optional", name + ": both keys recorded", "Installing lanes requires macOS.", verify)
        lanes = 1
        if self.harness.worker_of(policy)["kind"] == "standard":
            lanes = self.harness.worker_lanes(self.options("limits"), policy)
        installed = set()
        for lane in range(self.harness.MAX_WORKER_LANES):
            suffix = f"+lane{lane}" if lane else ""
            path = self.agents / f"local.agent-harness.watch.{name}{suffix}.plist"
            if metadata(path) and "watch-tick" in read(path):
                installed.add(lane)
        expected = set(range(lanes))
        if expected - installed:
            return row("fix", name + ": missing watch",
                       f"{len(installed & expected)} of {lanes} lanes installed.", TICK)
        if installed - expected:
            return row("fix", name + ": extra watch", "A tick removes the extra lanes.", TICK)
        unit = "lane" if lanes == 1 else "lanes"
        return row("done", name + ": both keys recorded", f"{lanes} {unit} installed.", verify)

    def repos(self):
        result = []
        names = set()
        records = {}
        sources_ok = True

        def collect(label, fn):
            nonlocal sources_ok
            try:
                return fn()
            except Exception:
                sources_ok = False
                result.append(row("unknown", label, "Local files could not confirm the repo list.", STATUS))
                return {}

        hand = collect("Configured repos", lambda: self.hand)
        managed = collect("Managed repos", lambda: self.managed)
        watched = collect("Watched repos", lambda: self.options("repos").repos)
        # A short name is the CLI selector. Never aim trust at an ambiguous repo.
        owners = {}
        for slug in watched:
            owner, name = slug.split("/")
            owners.setdefault(name, set()).add(owner)
        for name, remote in {**managed, **hand}.items():
            slug = watch_slug(remote) if isinstance(remote, str) else None
            if slug and slug.split("/")[1] == name:
                owners.setdefault(name, set()).add(slug.split("/")[0])
        watched_names = {slug.split("/")[1] for slug in watched}
        names.update(hand, managed, watched_names)

        def read_state():
            path = self.state / "state.json"
            return mapping(json.loads(read(path))["repos"]) if metadata(path) else {}

        for rec in collect("Repo watch state", read_state).values():
            try:
                name = repo_name(mapping(rec)["name"])
            except (ValueError, KeyError):
                result.append(row("unknown", "Repo watch state", "A record has no readable repo name.", STATUS))
                continue
            names.add(name)
            records[name] = rec if name not in records else {}
            owner = rec.get("owner")
            if isinstance(owner, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner):
                owners.setdefault(name, set()).add(owner)
        for name in sorted(names):
            if len({o.lower() for o in owners.get(name, ())}) > 1:
                for owner in sorted(owners[name]):
                    result.append(row("unknown", f"{owner}/{name}",
                                      "Several repos share this watch name.", STATUS))
            elif name not in records and not sources_ok:
                result.append(row("unknown", name, "The repo list is incomplete.", STATUS))
            else:
                result.append(checked("Repo watch state", STATUS, self.repo, name, records.get(name),
                                      name in watched_names, name in managed, hand.get(name, "")))
        return result


def setup(root: Path, now: datetime, *, home: Path | None = None) -> dict:
    checks = Checklist(root, now, home)
    groups = []
    for name, probe in (("This machine", checks.machine), ("Unattended work", checks.unattended),
                        ("Repos", checks.repos)):
        try:
            rows = probe()
        except ImportError:
            rows = [row("unknown", name, "Reading this configuration requires PyYAML.", "bin/init")]
        except Exception:
            rows = [row("unknown", name, "Local files could not confirm this check.", STATUS)]
        groups.append({"name": name, "checks": rows})
    return {"groups": groups}
