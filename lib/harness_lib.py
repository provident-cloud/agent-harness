"""Shared runtime library for the agent harness.

Every ``bin/`` script and the MCP offload server imports this module. It owns:

* locating the harness root and the generated ``config/`` directory
* hardware tier detection and the tier -> model mapping (with overrides)
* a dependency-light OpenAI-compatible client pointed at LiteLLM
* the usage journal that ``bin/usage-report`` reads

Only stdlib plus PyYAML. Scripts that import it are ``uv`` PEP-723 scripts and
declare ``pyyaml`` themselves; see ``bin/local`` for the canonical shebang.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - surfaced as a friendly error
    yaml = None  # type: ignore[assignment]

__all__ = [
    "ALIASES",
    "REMOTE_ALIAS",
    "DEFAULT_MODELS",
    "TIERS",
    "HarnessError",
    "Completion",
    "Config",
    "harness_root",
    "config_dir",
    "var_dir",
    "detect_ram_gb",
    "detect_tier",
    "resolve_tier",
    "tier_models",
    "remote_aliases",
    "runtime_profile",
    "load_config",
    "load_repos",
    "managed_repos_path",
    "OrgWatchSettings",
    "OrgWatchLimits",
    "parse_org_watch",
    "org_watch_settings",
    "EnablementPolicy",
    "parse_enablement",
    "worker_of",
    "save_yaml",
    "yaml_indent",
    "yaml_quiet",
    "yaml_value_end",
    "load_yaml",
    "chat",
    "embed",
    "litellm_up",
    "log_usage",
    "read_usage",
    "otel_enabled",
    "otel_status",
    "otel_flush",
    "delegate_span",
    "DELEGATE_ADAPTERS",
    "DELEGATE_MODELS",
    "delegate_models",
    "delegate_settings",
    "delegate_combo_problem",
    "delegate_cli_problem",
    "read_input",
    "chunk_text",
    "info",
    "warn",
    "error",
    "ok",
    "step",
    "die",
    "bold",
    "dim",
]

# --------------------------------------------------------------------------
# Alias contract. Nothing downstream of this file may name a concrete model.
# --------------------------------------------------------------------------

ALIASES = ("local-big", "local-fast", "local-embed")
REMOTE_ALIAS = "local-big-remote"

TIERS = ("128gb", "64gb", "32gb")

# Model picks are pinned in exactly two places: here (defaults) and
# config/tier-overrides.yaml (per-team pins). Verify tags with `ollama list` /
# `ollama show <tag>`; setup.sh warns rather than fails on a missing tag,
# because these move every quarter.
#
# Avoid reasoning/thinking models for these roles. Measured on qwen3.6:35b: a
# one-sentence summary cost 4,249 characters of hidden thinking, and at any
# sane max_tokens the budget is exhausted before a single content token is
# emitted -- the caller gets an empty string. Compression and drafting are
# high-volume, low-judgment jobs; they want a model that answers immediately.
DEFAULT_MODELS: dict[str, dict[str, str]] = {
    "128gb": {
        "local-big": "ollama/llama3.3:70b",
        "local-fast": "ollama/qwen2.5-coder:14b",
        "local-embed": "ollama/nomic-embed-text",
        "local-big-remote": "openai/qwen2.5-72b-instruct",
        "keep_alive": "30m",
    },
    "64gb": {
        "local-big": "ollama/qwen2.5:32b",
        "local-fast": "ollama/qwen2.5-coder:14b",
        "local-embed": "ollama/nomic-embed-text",
        "local-big-remote": "openai/qwen2.5-72b-instruct",
        "keep_alive": "15m",
    },
    "32gb": {
        # local-big is hosted on this tier: a weak local summarizer that drops
        # details costs more than it saves. The local tag below is the degraded
        # no-key path -- setup.sh warns loudly when it is what you get.
        "local-big": "openai/qwen2.5-72b-instruct",
        "local-big-degraded": "ollama/qwen2.5-coder:14b",
        "local-fast": "ollama/qwen2.5-coder:7b",
        "local-embed": "ollama/nomic-embed-text",
        "local-big-remote": "openai/qwen2.5-72b-instruct",
        # 10m, not the obvious 2m: Ollama's KV prefix cache only survives while
        # the model stays loaded, and the static system prompts in compress/
        # draft are exactly the prefixes worth keeping warm. Costs ~14GB
        # resident (14B degraded + 7B sprinter) for the duration; drop it back
        # via keep_alive in config/tier-overrides.yaml if the machine swaps.
        "keep_alive": "10m",
    },
}

# --------------------------------------------------------------------------
# Delegation: which agent CLI runs a delegated task, on which model alias.
#
# Same contract as the local aliases: nothing outside this file (and
# config/tier-overrides.yaml) names a concrete model. A delegate model alias
# maps, per adapter, to the value passed to that CLI's --model flag; None means
# "pass no --model": the CLI's own configured default. An alias with no entry
# for an adapter cannot run on it, and delegate_combo_problem() says so.
# --------------------------------------------------------------------------

DELEGATE_ADAPTERS = ("codex", "claude")

# Which executable each adapter drives. The server checks it is on PATH.
DELEGATE_CLIS: dict[str, str] = {"codex": "codex", "claude": "claude"}

DELEGATE_MODELS: dict[str, dict[str, str | None]] = {
    # The CLI's own default model -- whatever `codex` / `claude` is set to use.
    "frontier-default": {"codex": None, "claude": None},
    # Claude Code accepts these short names and resolves them to the latest
    # model in that family itself. Codex has no equivalent stable short names,
    # so these aliases are claude-only until a team maps them in
    # config/tier-overrides.yaml under `delegate_models:`.
    "frontier-deep": {"claude": "opus"},
    "frontier-fast": {"claude": "sonnet"},
}

# Oldest CLI version whose flags the adapter uses (claude: --permission-prompts
# arrived in 2.1.259). Checked by delegate-check, health and before each call.
DELEGATE_CLI_MIN: dict[str, tuple[int, ...]] = {"claude": (2, 1, 259)}

DEFAULT_DELEGATE_ADAPTER = "codex"
DEFAULT_DELEGATE_MODEL = "frontier-default"


def delegate_models(overrides_path: Path | None = None) -> dict[str, dict[str, str | None]]:
    """DELEGATE_MODELS with ``delegate_models:`` from config/tier-overrides.yaml merged in."""
    models = {alias: dict(per) for alias, per in DELEGATE_MODELS.items()}
    path = overrides_path or (config_dir() / "tier-overrides.yaml")
    if path.exists():
        data = load_yaml(path, default={}) or {}
        extra = data.get("delegate_models") or {}
        if not isinstance(extra, dict):
            raise HarnessError(f"{path}: `delegate_models:` must be a mapping of alias -> adapter -> model")
        for alias, per in extra.items():
            if not isinstance(per, dict):
                raise HarnessError(f"{path}: delegate_models.{alias} must map adapter -> model")
            for a, m in per.items():
                if m is not None and not isinstance(m, str):
                    raise HarnessError(f"{path}: delegate_models.{alias}.{a} must be a model "
                                       f"string or null (the CLI default), not {type(m).__name__}")
            models.setdefault(str(alias), {}).update(
                {str(a): (None if m in (None, "", "default") else m) for a, m in per.items()}
            )
    return models


def delegate_combo_problem(adapter: str, alias: str,
                           models: dict[str, dict[str, str | None]] | None = None) -> str:
    """Why ``adapter`` cannot run ``alias``, or "" when the pair works."""
    models = models if models is not None else delegate_models()
    if adapter not in DELEGATE_ADAPTERS:
        return f"unknown delegate adapter {adapter!r}; expected one of {', '.join(DELEGATE_ADAPTERS)}"
    if alias in ALIASES or alias == REMOTE_ALIAS:
        return (f"{alias!r} is a local harness alias; delegation is the frontier rung and "
                f"never runs on local models. Use one of: {', '.join(sorted(models))}")
    if alias not in models:
        return (f"{alias!r} is not a delegate model alias. Use one of: {', '.join(sorted(models))} "
                "(concrete model names are mapped in lib/harness_lib.py or "
                "config/tier-overrides.yaml `delegate_models:`, never passed directly)")
    if adapter not in models[alias]:
        works = sorted(a for a in models if adapter in models[a])
        return (f"adapter {adapter!r} has no model mapped for {alias!r}. With {adapter} use: "
                f"{', '.join(works)}; or map one in config/tier-overrides.yaml "
                f"`delegate_models: {{{alias}: {{{adapter}: <model>}}}}`")
    return ""


def delegate_settings(cfg: "Config | None" = None) -> tuple[str, str]:
    """(adapter, model alias) configured in config/harness.yaml ``delegate:``."""
    cfg = cfg or load_config(required=False)
    section = cfg.raw.get("delegate")
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise HarnessError("config/harness.yaml: `delegate:` must be a mapping")
    out = []
    for key, default in (("adapter", DEFAULT_DELEGATE_ADAPTER), ("model", DEFAULT_DELEGATE_MODEL)):
        if key not in section or section[key] is None:
            out.append(default)
        elif isinstance(section[key], str) and section[key].strip():
            out.append(section[key].strip())
        else:
            raise HarnessError(f"config/harness.yaml: delegate.{key} must be a non-empty string, "
                               f"not {section[key]!r}")
    return out[0], out[1]


def delegate_cli_problem(adapter: str) -> str:
    """Why the adapter's CLI cannot run here (missing, too old), or ""."""
    import shutil as _shutil

    cli = DELEGATE_CLIS.get(adapter, "")
    if not cli or _shutil.which(cli) is None:
        return f"`{cli or adapter}` is not on PATH"
    need = DELEGATE_CLI_MIN.get(adapter)
    if not need:
        return ""
    try:
        out = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return f"`{cli} --version` failed: {exc}"
    import re as _re

    m = _re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
    if not m:
        return f"could not read a version from `{cli} --version` ({(out or '').strip()[:60]!r})"
    have = tuple(int(x) for x in m.groups())
    if have < need:
        return (f"{cli} {'.'.join(map(str, have))} is older than {'.'.join(map(str, need))}, "
                f"the oldest the {adapter} adapter supports -- update it")
    return ""


DEFAULT_PORT = 4000
DEFAULT_HOST = "127.0.0.1"
DEFAULT_MASTER_KEY = "sk-harness-local"
OLLAMA_BASE = "http://127.0.0.1:11434"


class HarnessError(RuntimeError):
    """Raised for user-facing failures; callers print and exit non-zero."""


class Completion(str):
    """The assistant text, plus how it was actually produced.

    This subclasses ``str`` on purpose: every caller can keep treating a
    completion as plain text, while the ones that care can ask which model
    really answered. That matters because of the fallback ladder -- asking for
    ``local-big`` on a keyless 32GB box gets you the small local model, and a
    caller with no way to notice cannot be honest about it. ``bin/local
    health`` and the MCP tools use these fields to say so out loud.
    """

    __slots__ = (
        "alias",
        "model_resolved",
        "route",
        "fallback",
        "cached",
        "prompt_tokens",
        "completion_tokens",
        "duration_ms",
    )

    def __new__(cls, text: str, **meta: Any) -> "Completion":
        obj = super().__new__(cls, text)
        obj.alias = meta.get("alias", "")
        obj.model_resolved = meta.get("model_resolved", "")
        obj.route = meta.get("route", "local")
        obj.fallback = bool(meta.get("fallback", False))
        obj.cached = bool(meta.get("cached", False))
        obj.prompt_tokens = int(meta.get("prompt_tokens") or 0)
        obj.completion_tokens = int(meta.get("completion_tokens") or 0)
        obj.duration_ms = int(meta.get("duration_ms") or 0)
        return obj

    @property
    def degraded_note(self) -> str:
        """One line a tool can surface when the answer came from a fallback."""
        if not self.fallback:
            return ""
        return (
            f"answered by {self.model_resolved}, not {self.alias} "
            f"-- a fallback rung was used, so treat this output as degraded"
        )


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def harness_root() -> Path:
    """Root of the harness checkout.

    ``HARNESS_ROOT`` wins so the MCP server can be launched from anywhere;
    otherwise walk up from this file (``lib/harness_lib.py`` -> root).
    """
    env = os.environ.get("HARNESS_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def config_dir() -> Path:
    return harness_root() / "config"


def var_dir() -> Path:
    d = harness_root() / "var"
    d.mkdir(parents=True, exist_ok=True)
    return d


def bootstrap_path() -> None:
    """Convenience for scripts: put ``lib/`` on sys.path. Idempotent."""
    lib = str(harness_root() / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)


# --------------------------------------------------------------------------
# YAML helpers
# --------------------------------------------------------------------------


def _require_yaml():
    if yaml is None:
        raise HarnessError(
            "PyYAML is not available. Run this script via `uv run --script` "
            "(the shebang does this) or `pip install pyyaml`."
        )
    return yaml


def load_yaml(path: Path, default: Any = None) -> Any:
    y = _require_yaml()
    if not path.exists():
        if default is not None:
            return default
        raise HarnessError(f"missing file: {path}")
    with path.open() as fh:
        loaded = y.safe_load(fh)
    if loaded is None:
        return default if default is not None else {}
    return loaded


def save_yaml(path: Path, data: Any, header: str | None = None) -> None:
    y = _require_yaml()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = y.safe_dump(data, sort_keys=False, default_flow_style=False, width=100)
    if header:
        text = "".join(f"# {line}\n" for line in header.strip().splitlines()) + text
    path.write_text(text)


# --------------------------------------------------------------------------
# Comment-safe YAML edits
# --------------------------------------------------------------------------
#
# config/*.yaml hold comments people wrote, and save_yaml drops them. A command
# that changes one key edits the text instead, using these to find a value's
# lines, then parses the result again to prove nothing else changed.

_YAML_ITEM = re.compile(r"-(\s|$)")


def yaml_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def yaml_quiet(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def yaml_value_end(lines: list[str], start: int, key_indent: int) -> int:
    """End (exclusive) of the value of the key on lines[start]: deeper lines, and
    `- ` items at the key's own indent (PyYAML writes them there). Blank and
    comment lines after the last of them stay with what follows."""
    end = start + 1
    i = start + 1
    while i < len(lines):
        line = lines[i]
        if yaml_quiet(line):
            i += 1
            continue
        ind = yaml_indent(line)
        if ind > key_indent or (ind == key_indent and _YAML_ITEM.match(line.lstrip(" "))):
            i += 1
            end = i
            continue
        break
    return end


# --------------------------------------------------------------------------
# Hardware tier
# --------------------------------------------------------------------------


def detect_ram_gb() -> int:
    """Physical RAM in GB. macOS via sysctl, Linux via /proc/meminfo."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=True
            )
            return round(int(out.stdout.strip()) / (1024**3))
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text().splitlines():
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / (1024**2))
    except Exception:
        pass
    return 16


def detect_tier(ram_gb: int | None = None) -> str:
    """Map RAM to a profile name. Anything under 48GB gets the hosted rung."""
    ram = detect_ram_gb() if ram_gb is None else ram_gb
    if ram >= 96:
        return "128gb"
    if ram >= 48:
        return "64gb"
    return "32gb"


def resolve_tier(value: str | None) -> str:
    """Turn a configured tier value into a concrete tier.

    ``None`` / ``"auto"`` re-detect from hardware, which is what makes a
    ``config/`` directory portable between machines.
    """
    if not value or str(value).lower() == "auto":
        return detect_tier()
    tier = str(value).lower()
    if tier not in DEFAULT_MODELS:
        raise HarnessError(f"unknown tier {value!r}; expected auto or one of {', '.join(TIERS)}")
    return tier


def tier_models(tier: str, overrides_path: Path | None = None) -> dict[str, str]:
    """Defaults for ``tier``, with ``config/tier-overrides.yaml`` applied."""
    tier = resolve_tier(tier)
    models = dict(DEFAULT_MODELS[tier])
    path = overrides_path or (config_dir() / "tier-overrides.yaml")
    if path.exists():
        data = load_yaml(path, default={}) or {}
        models.update({k: v for k, v in (data.get("models") or {}).items() if v})
        if data.get("keep_alive"):
            models["keep_alive"] = data["keep_alive"]
    return models


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def remote_aliases(overrides_path: Path | None = None) -> set[str]:
    """Aliases whose ``litellm_params.api_base`` override names another machine.

    Their model lives on that server, so ``setup.sh`` must not pull it here.
    """
    from urllib.parse import urlparse

    path = overrides_path or (config_dir() / "tier-overrides.yaml")
    data = load_yaml(path, default={}) if path.exists() else {}
    parameters = (data or {}).get("litellm_params") or {}
    if not isinstance(parameters, dict):
        return set()
    remote = set()
    for alias, extra in parameters.items():
        base = extra.get("api_base") if isinstance(extra, dict) else None
        if base and urlparse(str(base)).hostname not in LOOPBACK_HOSTS:
            remote.add(alias)
    return remote


def runtime_profile(tier: str) -> Path:
    """Apply private model pins to the proxy, without modifying tracked profiles.

    Both proxy launch paths must use this: resolving pins only in tier_models()
    changes downloads and diagnostics while silently serving the old model.
    """
    tier = resolve_tier(tier)
    source = harness_root() / "litellm" / "profiles" / f"{tier}.yaml"
    overrides = load_yaml(config_dir() / "tier-overrides.yaml", default={}) or {}
    if not isinstance(overrides, dict):
        raise HarnessError("tier-overrides.yaml must contain a mapping")
    models = overrides.get("models") or {}
    parameters = overrides.get("litellm_params") or {}
    if not isinstance(models, dict) or not isinstance(parameters, dict):
        raise HarnessError("models and litellm_params overrides must be mappings")
    keep_alive = overrides.get("keep_alive")
    if not (models or parameters or keep_alive):
        return source

    profile = load_yaml(source)
    entries = {entry["model_name"]: entry for entry in profile["model_list"]}
    unknown = (models.keys() | parameters.keys()) - entries.keys()
    if unknown:
        raise HarnessError(f"unknown aliases in tier overrides: {', '.join(sorted(unknown))}")
    for alias, entry in entries.items():
        params = entry["litellm_params"]
        if models.get(alias):
            params["model"] = models[alias]
        extra = parameters.get(alias, {})
        if not isinstance(extra, dict) or "model" in extra:
            raise HarnessError(
                f"litellm_params.{alias} must be a mapping; set model tags under models"
            )
        if keep_alive and str(params["model"]).startswith(("ollama/", "ollama_chat/")):
            params["keep_alive"] = keep_alive
        params.update(extra)

    destination = var_dir() / f"litellm-{tier}.yaml"
    # A restart must never observe a partially written YAML file.
    with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, delete=False) as fh:
        temporary = Path(fh.name)
        try:
            _require_yaml().safe_dump(profile, fh, sort_keys=False)
            fh.flush()
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


@dataclass
class Config:
    """Parsed ``config/harness.yaml`` -- everything bin/init generates."""

    team: str = "workspace"
    workspace_root: Path = field(default_factory=lambda: Path.home() / "workspace")
    tier_setting: str = "auto"
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    oss_enabled: bool = False
    frontier_enabled: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def tier(self) -> str:
        """Concrete tier: re-detected when ``tier_setting`` is ``auto``."""
        return resolve_tier(self.tier_setting)

    @property
    def tier_is_pinned(self) -> bool:
        return bool(self.tier_setting) and str(self.tier_setting).lower() != "auto"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    @property
    def profile_path(self) -> Path:
        return harness_root() / "litellm" / "profiles" / f"{self.tier}.yaml"

    @property
    def models(self) -> dict[str, str]:
        return tier_models(self.tier_setting)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "team": self.team,
            "workspace_root": str(self.workspace_root),
            # "auto" keeps config/ portable across machines; pin a tier to override.
            "tier": self.tier_setting,
            "litellm": {"host": self.host, "port": self.port},
            "oss": {
                "enabled": self.oss_enabled,
                "api_base_env": "OSS_API_BASE",
                "api_key_env": "OSS_API_KEY",
            },
            "frontier": {"enabled": self.frontier_enabled, "api_key_env": "ANTHROPIC_API_KEY"},
        }


def load_config(required: bool = True) -> Config:
    """Load ``config/harness.yaml``; fall back to detected defaults if absent."""
    path = config_dir() / "harness.yaml"
    if not path.exists():
        if required:
            raise HarnessError(
                "no config/harness.yaml -- run `bin/init` first "
                "(or `/harness-init` inside Claude Code)."
            )
        return Config()
    data = load_yaml(path, default={}) or {}
    litellm = data.get("litellm") or {}
    default_ws = str(Path.home() / "workspace")
    return Config(
        team=data.get("team", "workspace"),
        workspace_root=Path(str(data.get("workspace_root") or default_ws)).expanduser(),
        tier_setting=str(data.get("tier") or "auto"),
        host=litellm.get("host", DEFAULT_HOST),
        port=int(litellm.get("port", DEFAULT_PORT)),
        oss_enabled=bool((data.get("oss") or {}).get("enabled")),
        frontier_enabled=bool((data.get("frontier") or {}).get("enabled")),
        raw=data,
    )


def _repo_entries(data: Any) -> list[dict[str, Any]]:
    repos = (data.get("repos") or []) if isinstance(data, dict) else []
    out: list[dict[str, Any]] = []
    for r in repos:
        if isinstance(r, str):
            r = {"remote": r, "name": r.rstrip("/").split("/")[-1].removesuffix(".git")}
        if not isinstance(r, dict):
            continue
        if not r.get("name") and r.get("remote"):
            r["name"] = str(r["remote"]).rstrip("/").split("/")[-1].removesuffix(".git")
        out.append(r)
    return out


def managed_repos_path() -> Path:
    """Repos org watch registered. Machine-owned: never hand-edit, never in config/.

    Kept apart from ``config/repos.yaml`` because ``save_yaml`` drops comments,
    and that file is hand-commented. Not under ``var_dir()``: reading must not
    create the directory.
    """
    return harness_root() / "var" / "org-watch" / "repos.yaml"


def load_repos() -> list[dict[str, Any]]:
    """Entries from ``config/repos.yaml``, then those org watch registered.

    A hand-written entry wins on a name collision. A managed entry carries
    ``managed_by: org-watch``. A broken managed file is reported and skipped:
    it must never take the hand-written repos down with it.
    """
    out = _repo_entries(load_yaml(config_dir() / "repos.yaml", default={}))
    path = managed_repos_path()
    if not path.exists():
        return out
    try:
        managed = _repo_entries(load_yaml(path, default={}))
    except Exception as exc:  # noqa: BLE001 -- a corrupt machine file, any parse error
        warn(f"org watch: ignoring unreadable {path}: {exc}")
        return out
    by_name = {str(r.get("name")): r for r in out}
    for r in managed:
        name = str(r.get("name") or "")
        if not name:
            continue
        hand = by_name.get(name)
        if hand is not None:
            if hand.get("remote") and r.get("remote") and hand["remote"] != r["remote"]:
                warn(f"org watch: repo {name!r} is in config/repos.yaml with another remote; "
                     "the hand-written entry wins")
            continue
        r["managed_by"] = "org-watch"
        out.append(r)
    return out


# --------------------------------------------------------------------------
# Org watch settings
# --------------------------------------------------------------------------

# A GitHub user or org login: alphanumerics and single inner hyphens, at most 39.
_GH_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
_GH_REPO = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
ORG_WATCH_CREDENTIALS = ("github_app",)
ORG_WATCH_MIN_INTERVAL = 60


MAX_WORKER_LANES = 8  # bin/agent-worker takes HARNESS_WORKER_LANE 0-7.


@dataclass(frozen=True)
class OrgWatchLimits:
    max_new_repos_per_tick: int = 2
    max_managed_watches: int = 1
    max_concurrent_ticks: int = 1
    max_concurrent_gates: int = 1
    admit_load_per_core: float = 0.0
    max_tries_per_issue: int = 3
    # False: no daily cap (runs, dollars, unknown cost) stops a run.
    daily_budget: bool = True
    daily_usd_per_repo: float = 10.0
    daily_usd_global: float = 40.0
    daily_runs_per_repo: int = 12
    # Workers at once in one repo, one launchd job (lane) each. 1 = one worker.
    max_parallel_workers_per_repo: int = 1


@dataclass(frozen=True)
class OrgWatchSettings:
    """``org_watch:`` in config/harness.yaml. Off unless the block says otherwise.

    Deliberately NOT settings: signed enablement by an approver, branch
    protection, and no merge by the agent. They are fixed in code so that no
    config edit can turn them off. (worker.auto_merge lets harness code merge.)
    """

    enabled: bool = False
    owners: tuple[str, ...] = ()
    # Named repos, "owner/name". Each is watched whether or not it existed at
    # the baseline: naming it is the opt-in. An owner that appears only here is
    # never listed in full -- only the named repos are looked at.
    repos: tuple[str, ...] = ()
    approvers: tuple[str, ...] = ()
    credential: str = "github_app"
    remote_template: str = "git@github.com:{owner}/{repo}.git"
    interval: int = 900
    allow: tuple[str, ...] = ("*",)
    deny: tuple[str, ...] = (".github",)
    skip_archived: bool = True
    skip_forks: bool = True
    enablement_file: str = ".agent/autonomy.yaml"
    # Where repos wait for approval. Must be outside workspace_root, so an
    # unapproved repo's CLAUDE.md and files never reach an agent working there.
    quarantine_dir: str = "~/.local/state/agent-harness/org-watch/quarantine"
    # For orgs whose plan offers no branch rules on private repos. Off: `trust`
    # refuses a default branch that does not require a reviewed pull request.
    # On: it accepts one, records it as unprotected, and every unattended run
    # on it is checked for direct pushes to the default branch (trust revoked).
    allow_unprotected_branches: bool = False
    worker_script: str = ".claude/dev-loop/poll"
    worker_interval: int = 1800
    worker_timeout: int = 3600
    worker_shared_build_cache: bool = False
    # Off: a worker PR that conflicts with its base waits for a person.
    worker_resolve_conflicts: bool = False
    # Repos ("owner/name") whose green worker PRs the worker merges into the
    # worker's base branch. Empty: a person merges every PR.
    worker_auto_merge: tuple[str, ...] = ()
    post_register: tuple[str, ...] = ()
    limits: OrgWatchLimits = field(default_factory=OrgWatchLimits)
    # The worker's GitHub App (`bin/org-watch app setup`). Not secrets: the
    # private key is in the macOS keychain, never in config/. 0 means not set.
    app_id: int = 0
    app_installation_id: int = 0
    worker_round_size: int = 8
    worker_round_lines: int = 5000
    worker_round_hours: float = 4
    worker_land_hours: float = 0  # Hours between two landings of all complete rounds; 0: one by one.
    worker_max_active_rounds: int = 1  # Rounds of one repo that can take work together.
    # GitHub logins that a stopped build round mentions, so that GitHub tells them.
    worker_notify: tuple[str, ...] = ()

    def is_approver(self, login: str) -> bool:
        return login.lower() in {a.lower() for a in self.approvers}

    def auto_merges(self, full_name: str) -> bool:
        return full_name.lower() in {r.lower() for r in self.worker_auto_merge}


_ORG_WATCH_KEYS = {"enabled", "owners", "repos", "approvers", "credential", "remote_template", "interval",
                   "allow", "deny", "skip_archived", "skip_forks", "enablement_file", "worker",
                   "quarantine_dir", "allow_unprotected_branches",
                   "post_register", "limits", "app"}


def finite_number(value: Any) -> float | None:
    """The value as a float, or None if it is not a finite number >= 0 (a bool is not one).
    Every cost and cap goes through this: a comparison with NaN is false, so one NaN in
    a sum or in a cap would switch the dollar caps off."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _ow_fail(key: str, msg: str) -> HarnessError:
    return HarnessError(f"config/harness.yaml: org_watch.{key} {msg}")


def _ow_bool(section: dict, key: str, default: bool, where: str | None = None) -> bool:
    v = section.get(key, default)
    if not isinstance(v, bool):
        raise _ow_fail(where or key, f"must be true or false, not {v!r}")
    return v


def _ow_int(section: dict, key: str, default: int, minimum: int, where: str | None = None) -> int:
    v = section.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
        raise _ow_fail(where or key, f"must be an integer >= {minimum}, not {v!r}")
    return v


def _ow_usd(section: dict, key: str, default: float, where: str) -> float:
    v = section.get(key, default)
    number = finite_number(v)
    if number is None:
        raise _ow_fail(where, f"must be a finite number >= 0, not {v!r}")
    return number


def _ow_strs(section: dict, key: str, default: tuple[str, ...],
             where: str | None = None) -> tuple[str, ...]:
    v = section.get(key, list(default))
    if not isinstance(v, list) or not all(isinstance(s, str) and s.strip() for s in v):
        raise _ow_fail(where or key, f"must be a list of non-empty strings, not {v!r}")
    return tuple(s.strip() for s in v)


def _ow_relpath(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _ow_fail(key, f"must be a non-empty path, not {value!r}")
    p = Path(value.strip())
    if p.is_absolute() or ".." in p.parts:
        raise _ow_fail(key, f"must be a path inside the repo, not {value!r}")
    return value.strip()


def parse_org_watch(section: Any) -> OrgWatchSettings:
    """Validate an ``org_watch:`` block. ``None`` (absent) means off.

    Strict on purpose: an unknown key is refused, so a typo such as
    ``enabeld: false`` cannot leave the watch on while looking off.
    """
    if section is None:
        return OrgWatchSettings()
    if not isinstance(section, dict):
        raise HarnessError("config/harness.yaml: `org_watch:` must be a mapping")
    unknown = sorted(set(section) - _ORG_WATCH_KEYS)
    if unknown:
        raise HarnessError(f"config/harness.yaml: unknown org_watch key(s): {', '.join(unknown)} "
                           f"(known: {', '.join(sorted(_ORG_WATCH_KEYS))})")

    enabled = _ow_bool(section, "enabled", False)
    owners = _ow_strs(section, "owners", ())
    approvers = _ow_strs(section, "approvers", ())
    for key, logins in (("owners", owners), ("approvers", approvers)):
        bad = [s for s in logins if not _GH_LOGIN.match(s)]
        if bad:
            raise _ow_fail(key, f"has entries that are not GitHub logins: {', '.join(bad)}")
    repos = _ow_strs(section, "repos", ())
    bad = [r for r in repos if not _GH_REPO.match(r) or r.split("/")[1] in (".", "..")]
    if bad:
        raise _ow_fail("repos", f"entries must be owner/name: {', '.join(bad)}")
    if len({r.lower() for r in repos}) != len(repos):
        raise _ow_fail("repos", "lists a repo twice")
    if enabled and not owners and not repos:
        raise _ow_fail("owners", "and org_watch.repos are both empty: name the org(s) or "
                       "the repos to watch before enabling")
    if enabled and not approvers:
        raise _ow_fail("approvers", "is empty: with no approver no repo could ever be "
                       "trusted, so enabling would do nothing")

    credential = section.get("credential", "github_app")
    if credential not in ORG_WATCH_CREDENTIALS:
        raise _ow_fail("credential", f"must be one of {', '.join(ORG_WATCH_CREDENTIALS)}, "
                       f"not {credential!r}")

    template = section.get("remote_template", OrgWatchSettings.remote_template)
    if not isinstance(template, str) or "{owner}" not in template or "{repo}" not in template:
        raise _ow_fail("remote_template", f"must contain {{owner}} and {{repo}}, not {template!r}")

    quarantine = section.get("quarantine_dir", OrgWatchSettings.quarantine_dir)
    if not isinstance(quarantine, str) or not quarantine.strip():
        raise _ow_fail("quarantine_dir", f"must be a non-empty path, not {quarantine!r}")

    worker = section.get("worker") or {}
    if not isinstance(worker, dict):
        raise _ow_fail("worker", "must be a mapping")
    unknown = sorted(set(worker) - {"script", "interval", "timeout", "shared_build_cache",
                                    "resolve_conflicts", "auto_merge", "round_size",
                                    "round_lines", "round_hours", "notify",
                                    "max_active_rounds", "land_hours"})
    if unknown:
        raise _ow_fail("worker", f"has unknown key(s): {', '.join(unknown)}")
    auto_merge = _ow_strs(worker, "auto_merge", (), "worker.auto_merge")
    bad = [r for r in auto_merge if not _GH_REPO.match(r)]
    if bad:
        raise _ow_fail("worker.auto_merge", f"entries must be owner/name: {', '.join(bad)}")
    notify = _ow_strs(worker, "notify", (), "worker.notify")
    if bad := [n for n in notify if not re.fullmatch(r"[A-Za-z0-9](?:-?[A-Za-z0-9])*", n)]:
        raise _ow_fail("worker.notify", f"entries must be GitHub logins: {', '.join(bad)}")
    hours = worker.get("round_hours", OrgWatchSettings.worker_round_hours)
    if finite_number(hours) is None:
        raise _ow_fail("worker.round_hours", "must be a finite number >= 0")
    land_hours = worker.get("land_hours", OrgWatchSettings.worker_land_hours)
    if finite_number(land_hours) is None:
        raise _ow_fail("worker.land_hours", "must be a finite number >= 0")

    limits = section.get("limits") or {}
    if not isinstance(limits, dict):
        raise _ow_fail("limits", "must be a mapping")
    d = OrgWatchLimits()
    unknown = sorted(set(limits) - set(d.__dataclass_fields__))
    if unknown:
        raise _ow_fail("limits", f"has unknown key(s): {', '.join(unknown)}")
    lanes = _ow_int(limits, "max_parallel_workers_per_repo", d.max_parallel_workers_per_repo, 1,
                    "limits.max_parallel_workers_per_repo")
    if lanes > MAX_WORKER_LANES:
        raise _ow_fail("limits.max_parallel_workers_per_repo",
                       f"must be at most {MAX_WORKER_LANES}, not {lanes}")
    gates = _ow_int(limits, "max_concurrent_gates", d.max_concurrent_gates, 1,
                    "limits.max_concurrent_gates")
    if gates > 8:
        raise _ow_fail("limits.max_concurrent_gates", "must be at most 8")
    load = limits.get("admit_load_per_core", d.admit_load_per_core)
    if isinstance(load, bool) or not isinstance(load, (float, int)) or not 0 <= load <= 4:
        raise _ow_fail("limits.admit_load_per_core", "must be a number from 0 to 4")
    lim = OrgWatchLimits(
        max_parallel_workers_per_repo=lanes,
        max_concurrent_gates=gates, admit_load_per_core=float(load),
        daily_budget=_ow_bool(limits, "daily_budget", d.daily_budget, "limits.daily_budget"),
        **{k: _ow_int(limits, k, getattr(d, k), 1, f"limits.{k}")
           for k in ("max_new_repos_per_tick", "max_managed_watches", "max_concurrent_ticks",
                     "max_tries_per_issue", "daily_runs_per_repo")},
        **{k: _ow_usd(limits, k, getattr(d, k), f"limits.{k}")
           for k in ("daily_usd_per_repo", "daily_usd_global")},
    )

    app = section.get("app") or {}
    if not isinstance(app, dict):
        raise _ow_fail("app", "must be a mapping")
    unknown = sorted(set(app) - {"id", "installation_id"})
    if unknown:
        raise _ow_fail("app", f"has unknown key(s): {', '.join(unknown)}")
    app_ids = {k: _ow_int(app, k, 0, 1, f"app.{k}") if k in app else 0
               for k in ("id", "installation_id")}

    return OrgWatchSettings(
        enabled=enabled,
        owners=owners,
        repos=repos,
        approvers=approvers,
        credential=credential,
        remote_template=template,
        interval=_ow_int(section, "interval", 900, ORG_WATCH_MIN_INTERVAL),
        allow=_ow_strs(section, "allow", ("*",)),
        deny=_ow_strs(section, "deny", (".github",)),
        skip_archived=_ow_bool(section, "skip_archived", True),
        skip_forks=_ow_bool(section, "skip_forks", True),
        quarantine_dir=quarantine.strip(),
        allow_unprotected_branches=_ow_bool(section, "allow_unprotected_branches", False),
        enablement_file=_ow_relpath(section.get("enablement_file", ".agent/autonomy.yaml"),
                                    "enablement_file"),
        worker_script=_ow_relpath(worker.get("script", ".claude/dev-loop/poll"), "worker.script"),
        worker_interval=_ow_int(worker, "interval", 1800, ORG_WATCH_MIN_INTERVAL,
                                "worker.interval"),
        worker_timeout=_ow_int(worker, "timeout", 3600, 60, "worker.timeout"),
        worker_shared_build_cache=_ow_bool(worker, "shared_build_cache", False,
                                          "worker.shared_build_cache"),
        worker_resolve_conflicts=_ow_bool(worker, "resolve_conflicts", False,
                                         "worker.resolve_conflicts"),
        worker_auto_merge=auto_merge,
        worker_round_size=_ow_int(worker, "round_size", OrgWatchSettings.worker_round_size, 0,
                                  "worker.round_size"),
        worker_round_lines=_ow_int(worker, "round_lines", OrgWatchSettings.worker_round_lines, 0,
                                   "worker.round_lines"),
        worker_round_hours=hours,
        worker_land_hours=land_hours,
        worker_max_active_rounds=_ow_int(worker, "max_active_rounds",
                                         OrgWatchSettings.worker_max_active_rounds, 1,
                                         "worker.max_active_rounds"),
        worker_notify=notify,
        post_register=_ow_strs(section, "post_register", ()),
        limits=lim,
        app_id=app_ids["id"],
        app_installation_id=app_ids["installation_id"],
    )


def org_watch_settings(cfg: "Config | None" = None) -> OrgWatchSettings:
    """Org watch settings from config/harness.yaml; off when the block is absent."""
    cfg = cfg or load_config(required=False)
    return parse_org_watch(cfg.raw.get("org_watch"))


@dataclass(frozen=True)
class EnablementPolicy:
    """A repo's enablement file (org_watch.enablement_file), as the repo states it.

    The repo can only narrow what the harness allows: whose issues, which
    label, and limits at or below the harness caps. It can never add an
    approver or raise a cap.
    """

    issue_authors: tuple[str, ...]
    label: str
    max_tries_per_issue: int
    daily_usd: float
    daily_runs: int
    worker_kind: str = "script"
    base_branch: str = ""
    gate: str = ""
    # Only what the repo states: absent follows the harness cap, even a raised one.
    max_parallel_workers: int | None = None
    check: str = ""
    rounds: str = ""

    def to_dict(self) -> dict[str, Any]:
        worker = {"kind": self.worker_kind, "base_branch": self.base_branch, "gate": self.gate}
        if self.check:
            worker["check"] = self.check
        if self.rounds:
            worker["rounds"] = self.rounds
        return {"issue_authors": list(self.issue_authors), "label": self.label,
                "max_tries_per_issue": self.max_tries_per_issue, "daily_usd": self.daily_usd,
                "daily_runs": self.daily_runs,
                **({} if self.max_parallel_workers is None
                   else {"max_parallel_workers": self.max_parallel_workers}),
                "worker": worker}


_ENABLEMENT_KEYS = {"version", "enabled", "issue_authors", "label", "limits", "worker"}
_ENABLEMENT_LIMITS = {  # repo key -> (harness cap attribute, integer?)
    "max_tries_per_issue": ("max_tries_per_issue", True),
    "daily_usd": ("daily_usd_per_repo", False),
    "daily_runs": ("daily_runs_per_repo", True),
    "max_parallel_workers": ("max_parallel_workers_per_repo", True),
}
_LABEL = re.compile(r"^[^\s,][^,]{0,49}$")


def worker_lanes(settings: OrgWatchSettings, policy: dict) -> int:
    """Workers at once in one repo: the harness cap, lowered by the repo's
    limits.max_parallel_workers. A policy stored before that key existed gets
    the cap. Never less than 1."""
    cap = settings.limits.max_parallel_workers_per_repo
    v = policy.get("max_parallel_workers", cap)
    if isinstance(v, bool) or not isinstance(v, int):
        return 1
    return max(1, min(cap, v))


def worker_of(policy: dict) -> dict:
    """Read a stored policy. Old records use the repo script; malformed ones refuse."""
    worker = policy.get("worker", {"kind": "script"})
    if not isinstance(worker, dict) or worker.get("kind") not in ("standard", "script"):
        raise HarnessError("worker must be a mapping with kind standard or script")
    out = {"kind": worker["kind"]}
    for key in ("base_branch", "gate", "check", "rounds"):
        out[key] = worker.get(key, "")
        if not isinstance(out[key], str):
            raise HarnessError(f"worker.{key} must be a string")
    if "check" in worker and out["kind"] != "standard":
        raise HarnessError("worker.check requires kind standard")
    if "rounds" in worker:
        if out["rounds"] != "required":
            raise HarnessError("worker.rounds must be 'required'")
        if out["kind"] != "standard" or not out["check"] or not out["gate"]:
            raise HarnessError("worker.rounds requires kind standard with worker.check and worker.gate")
    return out


def parse_enablement(data: Any, settings: OrgWatchSettings) -> EnablementPolicy:
    """Validate an enablement file's content. Raises HarnessError naming the problem."""
    def fail(msg: str) -> HarnessError:
        return HarnessError(f"{settings.enablement_file}: {msg}")

    if not isinstance(data, dict):
        raise fail("must be a YAML mapping")
    unknown = sorted(set(data) - _ENABLEMENT_KEYS)
    if unknown:
        raise fail(f"unknown key(s): {', '.join(map(str, unknown))}")
    if data.get("version", 1) != 1:
        raise fail(f"version {data.get('version')!r} is not supported (expected 1)")
    if data.get("enabled") is not True:
        raise fail("`enabled: true` is required; anything else means not enabled")

    authors = data.get("issue_authors")
    if (not isinstance(authors, list) or not authors
            or not all(isinstance(a, str) and _GH_LOGIN.match(a) for a in authors)):
        raise fail("issue_authors must be a non-empty list of GitHub logins: only their "
                   "issues are worked on")
    label = data.get("label")
    if not isinstance(label, str) or not _LABEL.match(label):
        raise fail("label must name the GitHub label that marks an issue as ready "
                   "(only people with triage access can set labels)")

    limits = data.get("limits") or {}
    if not isinstance(limits, dict):
        raise fail("limits must be a mapping")
    unknown = sorted(set(limits) - set(_ENABLEMENT_LIMITS))
    if unknown:
        raise fail(f"limits has unknown key(s): {', '.join(map(str, unknown))}")
    out: dict[str, Any] = {}
    for key, (cap_attr, integer) in _ENABLEMENT_LIMITS.items():
        cap = getattr(settings.limits, cap_attr)
        v = limits.get(key, cap)
        if finite_number(v) is None or (integer and not isinstance(v, int)):
            raise fail(f"limits.{key} must be a {'whole' if integer else 'finite'} number >= 0, "
                       f"not {v!r}")
        if v > cap:
            raise fail(f"limits.{key} is {v}, above the harness cap of {cap}: a repo can "
                       "only lower a limit")
        if key == "max_parallel_workers" and key not in limits:
            continue  # stays None: see EnablementPolicy.max_parallel_workers
        out[key] = v if integer else float(v)
    try:
        worker = worker_of(data)
    except HarnessError as exc:
        raise fail(str(exc)) from exc
    if "worker" in data:
        unknown = set(data["worker"]) - worker.keys()
        if unknown:
            raise fail(f"worker has unknown key(s): {', '.join(sorted(map(str, unknown)))}")
        if worker["kind"] == "script" and {"base_branch", "gate"} & data["worker"].keys():
            raise fail("worker.base_branch and worker.gate require kind standard")
    base = worker["base_branch"]
    if base and (len(base) > 100 or base.startswith(("-", "/")) or base.endswith(("/", "."))
                 or base in ("@", "HEAD") or ".." in base or "@{" in base
                 or re.search(r"[\s\x00-\x1f\x7f:~^?*\[\\]", base)
                 or any(not p or p.startswith(".") or p.endswith(".lock")
                        for p in base.split("/"))):
        raise fail("worker.base_branch must be a valid git branch name, at most 100 characters")
    for key in ("gate", "check"):
        path = worker[key]
        if len(path) > 200 or path.startswith(("-", "/")) or ".." in path or re.search(r"[\s\x00]", path):
            raise fail(f"worker.{key} must be a relative path without '..' or whitespace, "
                       "not starting with '-', at most 200 characters")
    return EnablementPolicy(issue_authors=tuple(authors), label=label, **out,
                            worker_kind=worker["kind"], base_branch=base, gate=worker["gate"],
                            check=worker["check"], rounds=worker["rounds"])


# --------------------------------------------------------------------------
# LiteLLM / OpenAI-compatible client
# --------------------------------------------------------------------------


def _api_key() -> str:
    return os.environ.get("LITELLM_MASTER_KEY") or DEFAULT_MASTER_KEY


def _post(
    url: str, payload: dict[str, Any], timeout: float
) -> tuple[dict[str, Any], dict[str, str]]:
    """POST and return (json body, lower-cased response headers).

    Headers matter because the proxy signals a response-cache hit there
    (``x-litellm-cache-key`` plus a zero-ish overhead duration) -- the body of
    a replayed response is indistinguishable from a fresh one by design.
    """
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {_api_key()}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return json.loads(resp.read().decode()), headers


def _cache_hit(headers: dict[str, str]) -> bool:
    """True when the proxy answered from its response cache.

    Verified against LiteLLM 1.93.0 by diffing a miss/hit pair: the
    ``x-litellm-cache-key`` header is sent ONLY on a replay (the miss that
    stores the entry does not carry it), so its presence is the discriminator.
    The same pair showed 4800ms vs 0.4ms response duration. If a future
    LiteLLM starts sending the key on misses too, cache hits will overcount
    -- re-verify this pair after upgrades.
    """
    return bool(headers.get("x-litellm-cache-key"))


def litellm_up(cfg: Config | None = None, timeout: float = 2.0) -> bool:
    """True if the LiteLLM proxy answers on its liveness endpoint."""
    cfg = cfg or load_config(required=False)
    url = f"http://{cfg.host}:{cfg.port}/health/liveliness"
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True  # answering at all means the proxy is up
    except Exception:
        return False


def chat(
    prompt: str | None = None,
    *,
    model: str = "local-big",
    system: str | None = None,
    messages: Sequence[dict[str, str]] | None = None,
    temperature: float = 0.2,
    max_tokens: int = 2048,
    timeout: float = 600.0,
    cfg: Config | None = None,
    tool: str = "chat",
) -> str:
    """One completion against a harness alias. Returns the assistant text.

    ``model`` must be an alias (``local-big`` / ``local-fast``), never a
    concrete model name -- that mapping lives in the LiteLLM profile.
    """
    cfg = cfg or load_config(required=False)
    if messages is None:
        if prompt is None:
            raise HarnessError("chat() needs either prompt or messages")
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
    payload = {
        "model": model,
        "messages": list(messages),
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    started = time.time()
    try:
        data, resp_headers = _post(f"{cfg.base_url}/chat/completions", payload, timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        log_usage(
            tool=tool,
            alias=model,
            ok=False,
            duration_ms=int((time.time() - started) * 1000),
            detail=detail[:200],
        )
        raise HarnessError(f"{model}: HTTP {exc.code} from LiteLLM -- {detail}") from exc
    except urllib.error.URLError as exc:
        log_usage(
            tool=tool,
            alias=model,
            ok=False,
            duration_ms=int((time.time() - started) * 1000),
            detail=str(exc.reason)[:200],
        )
        raise HarnessError(
            f"cannot reach LiteLLM at {cfg.base_url} ({exc.reason}). "
            "Start it with `./setup.sh --start`."
        ) from exc

    usage = data.get("usage") or {}
    resolved = str(data.get("model") or model)
    duration_ms = int((time.time() - started) * 1000)
    fell_back = _is_fallback(resolved, model)
    cached = _cache_hit(resp_headers)
    log_usage(
        tool=tool,
        alias=model,
        model_resolved=resolved,
        route=_route_of(resolved, model),
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
        duration_ms=duration_ms,
        fallback=fell_back,
        cached=cached,
        ok=True,
    )
    choices = data.get("choices") or []
    if not choices:
        raise HarnessError(f"{model}: empty response from LiteLLM")
    text = (choices[0].get("message") or {}).get("content") or ""
    if not text.strip():
        # Reasoning models burn the whole budget thinking and return nothing.
        # Failing loudly beats handing a caller an empty brief it will treat
        # as a real answer. See the note above DEFAULT_MODELS.
        raise HarnessError(
            f"{model}: {resolved} returned no content ({usage.get('completion_tokens', 0)} "
            "completion tokens used). This is what a reasoning/thinking model does when "
            "its budget is spent before it emits an answer -- pin a non-reasoning model "
            "for this alias in config/tier-overrides.yaml, or raise max_tokens."
        )
    if fell_back:
        _warn_fallback_once(model, resolved)
    return Completion(
        text,
        alias=model,
        model_resolved=resolved,
        route=_route_of(resolved, model),
        fallback=fell_back,
        cached=cached,
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
        duration_ms=duration_ms,
    )


def embed(
    texts: Sequence[str],
    *,
    model: str = "local-embed",
    timeout: float = 300.0,
    cfg: Config | None = None,
    tool: str = "embed",
) -> list[list[float]]:
    """Embedding vectors for ``texts``, in order."""
    cfg = cfg or load_config(required=False)
    started = time.time()
    try:
        data, resp_headers = _post(
            f"{cfg.base_url}/embeddings", {"model": model, "input": list(texts)}, timeout
        )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise HarnessError(f"{model}: HTTP {exc.code} from LiteLLM -- {detail}") from exc
    except urllib.error.URLError as exc:
        raise HarnessError(
            f"cannot reach LiteLLM at {cfg.base_url} ({exc.reason}). Is the proxy running?"
        ) from exc
    usage = data.get("usage") or {}
    log_usage(
        tool=tool,
        alias=model,
        model_resolved=str(data.get("model") or model),
        route="local",
        prompt_tokens=usage.get("prompt_tokens", 0),
        duration_ms=int((time.time() - started) * 1000),
        # Known undercount: LiteLLM 1.93.0 attaches the cache-key header on
        # chat replays but not on embedding replays (measured: an 86ms -> 6ms
        # embed pair carried no header either time). Embedding hits therefore
        # log cached=false. Honest direction -- never claim a hit unproven.
        cached=_cache_hit(resp_headers),
        ok=True,
    )
    rows = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
    return [r["embedding"] for r in rows]


def _route_of(resolved: str, alias: str) -> str:
    low = resolved.lower()
    if "claude" in low or low.startswith("gpt-") or "gpt-4" in low or "gpt-5" in low:
        return "frontier"
    if "ollama" in low:
        return "local"
    if alias.endswith("-remote") or "remote" in low:
        return "remote"
    return "local"


def _is_fallback(resolved: str, alias: str) -> bool:
    """A fallback fired when LiteLLM answered with something other than the alias."""
    return bool(resolved) and resolved != alias and not resolved.startswith(alias)


_WARNED_FALLBACKS: set[tuple[str, str]] = set()


def _warn_fallback_once(alias: str, resolved: str) -> None:
    """Say it out loud the first time an alias degrades, then stay quiet.

    Silent degradation is the failure mode this whole harness is meant to make
    visible: a machine quietly falling back all day shows up in the numbers,
    not the invoice. Warned once per alias->model pair per process so a long
    session does not turn into a wall of repeats. Goes to stderr, which is
    safe for the MCP server (stdout is the protocol).
    """
    if os.environ.get("HARNESS_QUIET_FALLBACK"):
        return
    key = (alias, resolved)
    if key in _WARNED_FALLBACKS:
        return
    _WARNED_FALLBACKS.add(key)
    warn(f"{alias} answered by {resolved} (fallback rung) -- output quality is degraded")


# --------------------------------------------------------------------------
# Usage journal -- the input to bin/usage-report
# --------------------------------------------------------------------------

USAGE_LOG = "usage.jsonl"


def log_usage(**record: Any) -> None:
    """Append one JSONL row to ``var/usage.jsonl``. Never raises.

    A delegated-task row is also exported as an OpenTelemetry span when
    ``otel_traces: true`` is set in config/harness.yaml (off by default).
    """
    if os.environ.get("HARNESS_NO_USAGE_LOG"):
        return
    try:
        record.setdefault("ts", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        record.setdefault("session", os.environ.get("HARNESS_SESSION", ""))
        with (var_dir() / USAGE_LOG).open("a") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        pass
    if record.get("route") == "frontier" and record.get("tool") in OTEL_SPAN_TOOLS:
        try:
            if otel_enabled():
                _otel_enqueue(record)
        except Exception as exc:  # noqa: BLE001 -- telemetry must never break a call
            _otel_failed(f"internal error ({type(exc).__name__})")


# --------------------------------------------------------------------------
# OpenTelemetry: one span per delegated-task invocation, built from its journal
# row. A delegate call and its delegate_reply follow-ups share one trace (the
# trace id is derived from the task id), each as its own span.
#
# Off by default; `otel_traces: true` in config/harness.yaml turns it on. Spans
# go out as OTLP/HTTP JSON (stdlib only, no SDK) to the standard endpoint
# variables: OTEL_EXPORTER_OTLP_TRACES_ENDPOINT (used as-is), else
# OTEL_EXPORTER_OTLP_ENDPOINT + /v1/traces, else http://127.0.0.1:4318/v1/traces;
# headers from OTEL_EXPORTER_OTLP_TRACES_HEADERS / OTEL_EXPORTER_OTLP_HEADERS;
# service.name from OTEL_SERVICE_NAME (default agent-harness). Encoding per the
# OTLP spec: hex trace/span ids, int64 as decimal strings, enums as integers.
#
# Export runs on one background thread, so a slow collector never blocks a
# delegated call or the MCP server's event loop; pending spans get a short
# grace period at exit. Redirects are refused (they would carry the headers to
# another host) and headers are only ever sent over https or to loopback. A
# failure -- unreachable, HTTP error, spans rejected in partialSuccess -- is
# loud: one stderr line per process plus an otel-export journal row, with a
# fixed category and the endpoint's scheme://host:port only.
# --------------------------------------------------------------------------

OTEL_CONFIG_KEY = "otel_traces"
OTEL_SPAN_TOOLS = ("delegate", "delegate_reply")
OTEL_DEFAULT_ENDPOINT = "http://127.0.0.1:4318"
OTEL_TIMEOUT_S = 3.0
OTEL_EXIT_GRACE_S = 2.0
_OTEL_WARNED = False
_OTEL_QUEUE: Any = None
_OTEL_LOCK = __import__("threading").Lock()


def otel_status(cfg: "Config | None" = None) -> tuple[bool, str]:
    """(enabled, problem). An explicit null or a non-boolean is a problem, not a silent off."""
    cfg = cfg or load_config(required=False)
    if OTEL_CONFIG_KEY not in cfg.raw:
        return False, ""
    value = cfg.raw.get(OTEL_CONFIG_KEY)
    if not isinstance(value, bool):
        return False, f"{OTEL_CONFIG_KEY} must be true or false, not {value!r}; treating it as off"
    return value, ""


def otel_enabled(cfg: "Config | None" = None) -> bool:
    enabled, problem = otel_status(cfg)
    if problem:
        _otel_failed(problem)
    return enabled


def otel_traces_url() -> str:
    explicit = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if explicit:
        return explicit
    base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or OTEL_DEFAULT_ENDPOINT
    return base.rstrip("/") + "/v1/traces"


def otel_endpoint_label(url: str | None = None) -> str:
    """scheme://host:port only -- never a path, query or userinfo, which can hold secrets."""
    from urllib.parse import urlsplit

    parts = urlsplit(url or otel_traces_url())
    host = parts.hostname or "?"
    return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")


def _otel_headers() -> dict[str, str]:
    from urllib.parse import unquote

    raw = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS") or os.environ.get(
        "OTEL_EXPORTER_OTLP_HEADERS") or ""
    out = {}
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[unquote(k.strip())] = unquote(v.strip())
    return out


def _attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def delegate_span(record: dict[str, Any], end_ns: int | None = None) -> dict[str, Any]:
    """The OTLP/JSON ExportTraceServiceRequest for one delegated-task row."""
    import hashlib

    end_ns = end_ns or time.time_ns()
    start_ns = end_ns - int(record.get("duration_ms") or 0) * 1_000_000
    ok = bool(record.get("ok"))
    task_id = str(record.get("task_id") or "")
    attrs = [
        _attr("delegate.role", record.get("role") or ""),
        _attr("delegate.adapter", record.get("adapter") or record.get("alias") or ""),
        _attr("delegate.model_alias", record.get("model_alias") or ""),
        _attr("delegate.outcome", "ok" if ok else "error"),
        _attr("delegate.duration_ms", int(record.get("duration_ms") or 0)),
        _attr("delegate.tokens_reported", record.get("prompt_tokens") is not None),
    ]
    if task_id:
        attrs.append(_attr("delegate.task_id", task_id))
    if record.get("prompt_tokens") is not None:
        attrs.append(_attr("gen_ai.usage.input_tokens", int(record["prompt_tokens"])))
        attrs.append(_attr("gen_ai.usage.output_tokens", int(record.get("completion_tokens") or 0)))
    if record.get("cost_usd") is not None:
        attrs.append(_attr("delegate.cost_usd", float(record["cost_usd"])))
    if not ok and record.get("detail"):
        attrs.append(_attr("delegate.error_reason", record["detail"]))
    status = {"code": 1} if ok else {"code": 2, "message": str(record.get("detail") or "error")}
    # One trace per task: the first call and every follow-up land together.
    trace_id = (hashlib.sha256(task_id.encode()).hexdigest()[:32] if task_id
                else os.urandom(16).hex())
    span = {
        "traceId": trace_id,
        "spanId": os.urandom(8).hex(),
        "name": str(record.get("tool")),
        "kind": 1,  # SPAN_KIND_INTERNAL
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": attrs,
        "status": status,
    }
    service = os.environ.get("OTEL_SERVICE_NAME") or "agent-harness"
    return {"resourceSpans": [{
        "resource": {"attributes": [_attr("service.name", service)]},
        "scopeSpans": [{"scope": {"name": "agent-harness.delegate"}, "spans": [span]}],
    }]}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: D102
        return None  # a 3xx becomes an HTTPError instead of resending headers elsewhere


def export_delegate_span(record: dict[str, Any], end_ns: int | None = None) -> None:
    """Send one span now (the worker thread calls this). Raises HarnessError with
    a fixed category and the sanitized endpoint; never echoes a header value."""
    from urllib.parse import urlsplit

    url = otel_traces_url()
    label = otel_endpoint_label(url)
    headers = _otel_headers()
    host = urlsplit(url).hostname or ""
    if headers and urlsplit(url).scheme != "https" and host not in ("127.0.0.1", "localhost", "::1"):
        raise HarnessError(f"refusing to send OTLP headers over plain http to {label}; use https")
    body = json.dumps(delegate_span(record, end_ns)).encode()
    try:
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", **headers})
    except ValueError as exc:
        raise HarnessError(f"invalid OTLP endpoint or headers for {label}") from exc
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=OTEL_TIMEOUT_S) as resp:
            reply = resp.read(65536)
    except urllib.error.HTTPError as exc:
        raise HarnessError(f"collector at {label} answered HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise HarnessError(f"cannot reach collector at {label}") from exc
    except (OSError, ValueError) as exc:
        raise HarnessError(f"export to {label} failed ({type(exc).__name__})") from exc
    try:
        partial = (json.loads(reply or b"{}") or {}).get("partialSuccess") or {}
    except (ValueError, AttributeError):
        partial = {}
    rejected = int(partial.get("rejectedSpans") or 0) if isinstance(partial, dict) else 0
    if rejected:
        raise HarnessError(f"collector at {label} rejected {rejected} span(s)")


def _otel_worker() -> None:
    while True:
        item = _OTEL_QUEUE.get()
        if item is None:
            return
        record, end_ns = item
        try:
            export_delegate_span(record, end_ns)
        except HarnessError as exc:
            _otel_failed(str(exc))
        except Exception as exc:  # noqa: BLE001
            _otel_failed(f"internal error ({type(exc).__name__})")
        finally:
            _OTEL_QUEUE.task_done()


def _otel_enqueue(record: dict[str, Any]) -> None:
    global _OTEL_QUEUE
    import atexit
    import queue
    import threading

    with _OTEL_LOCK:
        if _OTEL_QUEUE is None:
            _OTEL_QUEUE = queue.Queue()
            threading.Thread(target=_otel_worker, name="otel-export", daemon=True).start()
            atexit.register(otel_flush)
    _OTEL_QUEUE.put((dict(record), time.time_ns()))


def otel_flush(timeout: float = OTEL_EXIT_GRACE_S) -> None:
    """Wait up to ``timeout`` for queued spans to go out (exit path, tests)."""
    if _OTEL_QUEUE is None:
        return
    deadline = time.time() + timeout
    while _OTEL_QUEUE.unfinished_tasks and time.time() < deadline:
        time.sleep(0.05)


def _otel_failed(message: str) -> None:
    global _OTEL_WARNED
    if not _OTEL_WARNED:
        _OTEL_WARNED = True
        try:
            warn(f"otel: span export failed -- {message}. The journal row was written; "
                 f"set {OTEL_CONFIG_KEY}: false in config/harness.yaml to stop exporting.")
        except Exception:  # noqa: BLE001 -- a broken stderr must not break the call
            pass
    log_usage(tool="otel-export", route="local", ok=False, detail=message[:200])


def read_usage(since: datetime | None = None) -> list[dict[str, Any]]:
    """All journal rows, optionally filtered to those newer than ``since``."""
    path = var_dir() / USAGE_LOG
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if since is not None:
            try:
                ts = datetime.fromisoformat(str(row.get("ts")))
            except ValueError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts < since:
                continue
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# CLI ergonomics
# --------------------------------------------------------------------------


def read_input(source: str | None) -> str:
    """Read a file, ``-`` for stdin, or stdin when ``source`` is None."""
    if source in (None, "-"):
        if sys.stdin.isatty():
            raise HarnessError("no input: pass a file path or pipe text on stdin")
        return sys.stdin.read()
    path = Path(str(source)).expanduser()
    if not path.exists():
        raise HarnessError(f"no such file: {source}")
    return path.read_text(errors="replace")


def chunk_text(text: str, size: int = 6000, overlap: int = 400) -> Iterator[str]:
    """Split long text into overlapping windows for map-reduce summarization."""
    if len(text) <= size:
        yield text
        return
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        yield text[start:end]
        if end == len(text):
            return
        start = max(end - overlap, start + 1)


_COLOR = sys.stderr.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(t: str) -> str:
    return _c("1", t)


def dim(t: str) -> str:
    return _c("2", t)


def info(msg: str) -> None:
    print(msg, file=sys.stderr)


def step(msg: str) -> None:
    print(_c("1;36", "==>") + " " + msg, file=sys.stderr)


def ok(msg: str) -> None:
    print(_c("32", "  ok ") + msg, file=sys.stderr)


def warn(msg: str) -> None:
    print(_c("33", "warn ") + msg, file=sys.stderr)


def error(msg: str) -> None:
    print(_c("31", "error ") + msg, file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    error(msg)
    raise SystemExit(code)
