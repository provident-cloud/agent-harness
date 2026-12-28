#!/usr/bin/env python3
"""The agent-harness plugin, and bin/init's cleanup of the old command links.

1. layout   .claude-plugin/marketplace.json names a plugin whose source folder
            exists and whose plugin.json carries the same name.
2. skills   every plugin/skills/*/SKILL.md has a description and
            `disable-model-invocation: true` (a person starts each one: some are
            metered, some edit config); one that runs bin/ or reads config/ finds
            the checkout through ${CLAUDE_PLUGIN_ROOT}, not the session's folder.
3. moved    claude/commands/ holds no command: a second copy would drift.
4. cleanup  bin/init removes a workspace link into the old claude/commands/, and
            leaves the user's own commands and links to anywhere else alone.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib

import yaml
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# ------------------------------------------------------------ 1. layout
market = json.loads((TARGET / ".claude-plugin" / "marketplace.json").read_text())
check("marketplace-fields", bool(market.get("name")) and bool((market.get("owner") or {}).get("name"))
      and isinstance(market.get("plugins"), list) and len(market["plugins"]) == 1, str(market)[:200])
entry = market["plugins"][0]
src = TARGET / entry.get("source", "")
check("source-relative", str(entry.get("source", "")).startswith("./"), entry.get("source", ""))
manifest = src / ".claude-plugin" / "plugin.json"
check("plugin-json", manifest.exists() and json.loads(manifest.read_text()).get("name") == entry.get("name"))

# ------------------------------------------------------------ 2. skills
skills = sorted((src / "skills").glob("*/SKILL.md"))
check("has-skills", len(skills) >= 6, str([s.parent.name for s in skills]))
for s in skills:
    text = s.read_text()
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    front = m.group(1) if m else ""
    name = s.parent.name
    check(f"{name}-description", bool(re.search(r"^description: \S", front, re.M)))
    check(f"{name}-user-only", bool(re.search(r"^disable-model-invocation: true$", front, re.M)))
    if re.search(r"(?<![\w/])bin/(init|org-watch|sync-workspace|add-repo)\b", text):
        check(f"{name}-finds-checkout", "${CLAUDE_PLUGIN_ROOT}/.." in text)

# ------------------------------------------------------------ 3. moved
old = TARGET / "claude" / "commands"
check("no-old-commands", not list(old.glob("*.md")) if old.exists() else True)

# ------------------------------------------------------------ 4. cleanup
loader = importlib.machinery.SourceFileLoader("harness_init", str(TARGET / "bin" / "init"))
spec = importlib.util.spec_from_loader("harness_init", loader)
init = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(TARGET / "lib"))
sys.modules["harness_init"] = init  # dataclasses look the module up
loader.exec_module(init)

tmp = Path(tempfile.mkdtemp())
try:
    root, ws = tmp / "harness", tmp / "ws"
    cmds = ws / ".claude" / "commands"
    cmds.mkdir(parents=True)
    (root / "claude" / "commands").mkdir(parents=True)
    (tmp / "elsewhere.md").write_text("x")
    (cmds / "fix-issue.md").symlink_to(root / "claude" / "commands" / "fix-issue.md")  # dangling: moved
    (cmds / "mine.md").write_text("the user's own command")
    (cmds / "other.md").symlink_to(tmp / "elsewhere.md")
    wiring = init.Wiring()
    init.unlink_old_commands(root, ws, wiring)
    check("cleanup-removes-old-link", not (cmds / "fix-issue.md").is_symlink())
    check("cleanup-keeps-own-file", (cmds / "mine.md").read_text() == "the user's own command")
    check("cleanup-keeps-other-link", (cmds / "other.md").is_symlink())
    check("cleanup-reported", any("/agent-harness:fix-issue" in l for l in wiring.links), str(wiring.links))
    init.unlink_old_commands(root, tmp / "no-workspace", init.Wiring())
    check("cleanup-no-folder-ok", True)

    # Codex's project layer is additive; do not alter unrelated settings,
    # the default model, or the user's own skill, even during an init --force.
    codex_root = tmp / 'harness "with spaces"'
    (codex_root / "codex").mkdir(parents=True)
    shutil.copy(TARGET / "codex" / "fix-issue.SKILL.md.template", codex_root / "codex")
    codex_ws = (tmp / "codex workspace").resolve()
    wiring = init.Wiring()
    init.wire_codex(codex_root, codex_ws, wiring)
    config = codex_ws / ".codex" / "config.toml"
    skill = codex_ws / ".agents" / "skills" / "harness-fix-issue" / "SKILL.md"
    cfg = tomllib.loads(config.read_text())
    policy = skill.parent / "agents" / "openai.yaml"
    check("codex-explicit-only", yaml.safe_load(policy.read_text())["policy"]["allow_implicit_invocation"] is False)
    check("codex-only-mcp", set(cfg) == {"mcp_servers"})
    check("codex-server-names", set(cfg["mcp_servers"]) == {"offload", "delegate"})
    for server, entry in cfg["mcp_servers"].items():
        check(f"codex-{server}-wiring", entry == {
            "command": "uv",
            "args": ["run", "--quiet", "--script", str(codex_root / "mcp" / f"{server}-server" / "server.py")],
            "env": {"HARNESS_ROOT": str(codex_root)},
        })
    check("codex-skill-shared-workflow",
          str(codex_root / "plugin" / "skills" / "fix-issue" / "workflow.md") in skill.read_text()
          and (TARGET / "plugin" / "skills" / "fix-issue" / "workflow.md").is_file()
          and "workflow.md" in (TARGET / "plugin" / "skills" / "fix-issue" / "SKILL.md").read_text())
    wiring = init.Wiring()
    init.wire_codex(codex_root, codex_ws, wiring)
    check("codex-idempotent", len(wiring.links) == 3 and not wiring.skipped)
    config.write_text('model = "my-model"\n')
    skill.write_text("user-owned skill")
    wiring = init.Wiring()
    init.wire_codex(codex_root, codex_ws, wiring)
    check("codex-preserves-existing", len(wiring.skipped) == 2
          and config.read_text() == 'model = "my-model"\n'
          and skill.read_text() == "user-owned skill")
    conflict_ws = (tmp / "policy-conflict").resolve()
    conflict_skill = conflict_ws / ".agents" / "skills" / "harness-fix-issue"
    conflict_policy = conflict_skill / "agents" / "openai.yaml"
    conflict_policy.parent.mkdir(parents=True)
    conflict_policy.write_text("user policy")
    wiring = init.Wiring()
    init.wire_codex(codex_root, conflict_ws, wiring)
    check("codex-policy-conflict-no-skill", not (conflict_skill / "SKILL.md").exists()
          and conflict_policy.read_text() == "user policy")
    other_ws = (tmp / "symlink-workspace").resolve()
    other_ws.mkdir()
    external = tmp / "external"
    external.mkdir()
    (other_ws / ".codex").symlink_to(external, target_is_directory=True)
    wiring = init.Wiring()
    init.wire_codex(codex_root, other_ws, wiring)
    check("codex-symlink-safe", not (external / "config.toml").exists()
          and str(other_ws / ".codex" / "config.toml") in wiring.skipped)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
