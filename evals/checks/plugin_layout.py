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

5. adapters Both clients use the same server definitions. Project files retain
            their per-client conflict policies and contain no proxy secret.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail.
"""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path
from unittest.mock import patch

import yaml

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

tmp = Path(tempfile.mkdtemp()).resolve()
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
    (codex_root / "claude").mkdir(parents=True)
    for template in ("mcp.json.template", "settings.template.json"):
        shutil.copy(TARGET / "claude" / template, codex_root / "claude")
    (codex_root / "codex").mkdir(parents=True)
    shutil.copy(TARGET / "codex" / "fix-issue.SKILL.md.template", codex_root / "codex")
    codex_ws = (tmp / "codex workspace").resolve()
    wiring = init.Wiring()
    def install_codex(workspace, result):
        init.wire_agents(codex_root, workspace, result, adapters=[init.AGENT_ADAPTERS["codex"]])

    with patch.dict(os.environ, {"LITELLM_MASTER_KEY": "test-only-credential"}):
        install_codex(codex_ws, wiring)
    check("codex-only-no-claude-files", not (codex_ws / ".mcp.json").exists()
          and not (codex_ws / ".claude").exists())
    config = codex_ws / ".codex" / "config.toml"
    skill = codex_ws / ".agents" / "skills" / "harness-fix-issue" / "SKILL.md"
    cfg = tomllib.loads(config.read_text())
    policy = skill.parent / "agents" / "openai.yaml"
    check("codex-explicit-only", yaml.safe_load(policy.read_text())["policy"]["allow_implicit_invocation"] is False)
    check("codex-no-key-on-disk", "test-only-credential" not in config.read_text())
    check("codex-only-mcp", set(cfg) == {"mcp_servers"})
    check("codex-server-names", set(cfg["mcp_servers"]) == {"offload", "delegate"})
    for server, entry in cfg["mcp_servers"].items():
        extra = {k: entry.pop(k, None) for k in ("env_vars", "tool_timeout_sec")}
        check(f"codex-{server}-wiring", entry == {
            "command": "uv",
            "args": ["run", "--quiet", "--script", str(codex_root / "mcp" / f"{server}-server" / "server.py")],
            "env": {"HARNESS_ROOT": str(codex_root)},
        })
        check(f"codex-{server}-forwards-key", "LITELLM_MASTER_KEY" in (extra["env_vars"] or []))
        # Codex stops waiting at its own default otherwise, long before the server does.
        source = (TARGET / "mcp" / f"{server}-server" / "server.py").read_text()
        limit = max(float(v.replace("_", "")) for v in
                    re.findall(r"^(?:MAX_TIMEOUT_S|BIG_TIMEOUT) = ([\d_.]+)", source, re.M))
        check(f"codex-{server}-outlasts-server", (extra["tool_timeout_sec"] or 0) > limit, str(extra))
        if server == "delegate":
            # What the delegate path reads from the environment, at its source.
            text = (TARGET / "lib" / "harness_lib.py").read_text()
            needed = {"CODEX_HOME", "CLAUDE_CONFIG_DIR", *re.findall(r'"(OTEL_(?:EXPORTER|SERVICE)_\w+)"', text)}
            check("codex-delegate-env", len(needed) == 7 and needed <= set(extra["env_vars"]), str(needed))
    check("codex-skill-shared-workflow",
          str(codex_root / "plugin" / "skills" / "fix-issue" / "workflow.md") in skill.read_text()
          and (TARGET / "plugin" / "skills" / "fix-issue" / "workflow.md").is_file()
          and "workflow.md" in (TARGET / "plugin" / "skills" / "fix-issue" / "SKILL.md").read_text())
    wiring = init.Wiring()
    install_codex(codex_ws, wiring)
    check("codex-idempotent", len(wiring.links) == 3 and not wiring.skipped)
    config.write_text('model = "my-model"\n')
    skill.write_text("user-owned skill")
    wiring = init.Wiring()
    install_codex(codex_ws, wiring)
    check("codex-preserves-existing", len(wiring.skipped) == 2
          and config.read_text() == 'model = "my-model"\n'
          and skill.read_text() == "user-owned skill")
    # A third client can consume the same definitions without initializer changes.
    def sample_client(root, servers):
        return [(init.WorkspaceFile(Path(".sample/servers.json"), json.dumps(servers)),)]

    sample_ws = tmp / "sample-client"
    init.wire_agents(codex_root, sample_ws, init.Wiring(), adapters=[sample_client])
    check("inject-client", json.loads((sample_ws / ".sample/servers.json").read_text())
          == init.mcp_servers(codex_root) and not (sample_ws / ".codex").exists()
          and not (sample_ws / ".mcp.json").exists())

    # Both adapters see a third server with non-default arguments. Neither
    # renderer should have its own copy of the server list.
    mcp = codex_root / "claude" / "mcp.json.template"
    specs = json.loads(mcp.read_text())
    specs["mcpServers"]["sample"] = {
        "command": "sample", "args": ["--root", "__HARNESS_ROOT__", "two words"],
        "env": {"EXAMPLE": "sample value"},
    }
    mcp.write_text(json.dumps(specs))
    dual = tmp / "dual"
    init.wire_workspace(codex_root, dual, tmp / "context.md", False)
    claude = json.loads((dual / ".mcp.json").read_text())["mcpServers"]
    codex = tomllib.loads((dual / ".codex/config.toml").read_text())["mcp_servers"]
    check("shared-server-definitions", set(claude) == set(codex) == {"offload", "delegate", "sample"}
          and all({k: v for k, v in data.items() if k not in ("env_vars", "tool_timeout_sec")} == claude[name]
                  for name, data in codex.items())
          and claude["sample"]["args"][1] == str(codex_root))
    check("no-credential-for-unrelated-server", "env_vars" not in codex["sample"])
    check("shared-servers-quoted-path", json.loads((dual / ".claude/settings.json").read_text())
          ["env"]["HARNESS_ROOT"] == str(codex_root))
    (dual / ".mcp.json").write_text("custom Claude")
    (dual / ".codex/config.toml").write_text("custom Codex")
    init.wire_workspace(codex_root, dual, tmp / "context.md", True)
    check("adapters-force-policy", (dual / ".mcp.json.bak").read_text() == "custom Claude"
          and json.loads((dual / ".mcp.json").read_text())["mcpServers"] == claude
          and (dual / ".codex/config.toml").read_text() == "custom Codex")
    conflict_ws = (tmp / "policy-conflict").resolve()
    conflict_skill = conflict_ws / ".agents" / "skills" / "harness-fix-issue"
    conflict_policy = conflict_skill / "agents" / "openai.yaml"
    conflict_policy.parent.mkdir(parents=True)
    conflict_policy.write_text("user policy")
    wiring = init.Wiring()
    install_codex(conflict_ws, wiring)
    check("codex-policy-conflict-no-skill", not (conflict_skill / "SKILL.md").exists()
          and conflict_policy.read_text() == "user policy")
    with patch.dict(os.environ, {"CODEX_HOME": str(tmp / "local" / ".codex")}):
        wiring = init.Wiring()
        install_codex(tmp / "local", wiring)
        check("protect-custom-codex-home", not (tmp / "local/.codex/config.toml").exists()
              and bool(wiring.skipped))
    with patch.dict(os.environ, {"HOME": str(tmp / "home")}):
        try:
            install_codex(tmp / "home", wiring)
        except init.h.HarnessError:
            check("protect-home", not (tmp / "home").exists())
        else:
            check("protect-home", False)
    other_ws = (tmp / "symlink-workspace").resolve()
    other_ws.mkdir()
    external = tmp / "external"
    external.mkdir()
    (other_ws / ".codex").symlink_to(external, target_is_directory=True)
    wiring = init.Wiring()
    install_codex(other_ws, wiring)
    check("codex-symlink-safe", not (external / "config.toml").exists()
          and str(other_ws / ".codex" / "config.toml") in wiring.skipped)

    # A symlink above the workspace (another disk, macOS /tmp), or at its root, is
    # the user's layout. Deliberately not resolved: resolving it hides the bug.
    (tmp / "disk" / "real-ws").mkdir(parents=True)
    (tmp / "link").symlink_to(tmp / "disk", target_is_directory=True)
    (tmp / "ws-link").symlink_to(tmp / "disk" / "real-ws", target_is_directory=True)
    for label, linked in (("parent", tmp / "link" / "ws"), ("root", tmp / "ws-link")):
        wiring = init.wire_workspace(codex_root, linked, tmp / "context.md", False)
        check(f"symlinked-{label}-wired", not wiring.skipped and all((linked / f).is_file() for f in (
            ".mcp.json", ".claude/settings.json", ".codex/config.toml",
            ".agents/skills/harness-fix-issue/SKILL.md")), str(wiring.skipped))

    # The checkout moves: --force refreshes what init wrote and nobody edited since.
    moved = tmp / "moved harness"
    shutil.copytree(codex_root, moved)
    move_ws = tmp / "move-ws"
    codex_only = [init.AGENT_ADAPTERS["codex"]]
    init.wire_agents(codex_root, move_ws, init.Wiring(), adapters=codex_only)
    m_config = move_ws / ".codex" / "config.toml"
    m_skill = move_ws / ".agents" / "skills" / "harness-fix-issue" / "SKILL.md"
    first = m_config.read_text()
    init.wire_agents(moved, move_ws, init.Wiring(), adapters=codex_only)
    check("refresh-needs-force", m_config.read_text() == first)
    m_skill.write_text(m_skill.read_text().replace("Do not run", "Never run"))  # edited, stamp kept
    edited = m_skill.read_text()
    wiring = init.Wiring()
    init.wire_agents(moved, move_ws, wiring, adapters=codex_only, force=True)
    check("force-refreshes-unedited", str(moved) in m_config.read_text()
          and (m_config.parent / "config.toml.bak").read_text() == first)
    check("force-keeps-edited", m_skill.read_text() == edited and str(m_skill) in wiring.skipped)

    # Definitions Codex can and cannot run. Neither kind may stop the wiring.
    base = init.mcp_servers(codex_root)
    toml = init.AGENT_ADAPTERS["codex"](codex_root, {
        **base,
        "remote": {"type": "http", "url": "https://example.test/mcp", "headers": {"X-Team": "a b"}},
        "bare": {"command": "x"},
        "team.docs": {"command": "x", "args": ["y"], "env": {"A.B": "c"}},
        "stream": {"type": "sse", "url": "https://example.test/sse"},
        "expands": {"command": "x", "env": {"TOKEN": "${TOKEN}"}},
        "bad name": {"command": "x"},
    })[0][0].text
    got = tomllib.loads(toml)["mcp_servers"]
    check("codex-http-server", got.get("remote") == {
        "url": "https://example.test/mcp", "http_headers": {"X-Team": "a b"}}, str(got.get("remote")))
    check("codex-no-args-server", got.get("bare") == {"command": "x", "args": []})
    check("codex-dotted-name", got.get("team.docs") == {"command": "x", "args": ["y"], "env": {"A.B": "c"}})
    check("codex-leaves-out-unsupported", set(got) == {*base, "remote", "bare", "team.docs"}, str(set(got)))

    def broken_client(root, servers):
        raise KeyError("command")

    half = tmp / "half"
    with contextlib.suppress(KeyError):
        init.wire_agents(codex_root, half, init.Wiring(), adapters=[init.AGENT_ADAPTERS["claude"], broken_client])
    check("render-all-before-writing", not half.exists())

    # The hand-merge block in SETUP.md is the same config init writes.
    setup = (TARGET / "docs" / "SETUP.md").read_text()
    block = next(b for b in re.findall(r"```toml\n(.*?)```", setup, re.S) if "[mcp_servers.offload]" in b)
    doc_root = Path("/path/to/harness")
    doc_servers = json.loads((TARGET / "claude" / "mcp.json.template").read_text()
                             .replace("__HARNESS_ROOT__", str(doc_root)))["mcpServers"]
    check("setup-doc-matches", tomllib.loads(block) == tomllib.loads(
        init.AGENT_ADAPTERS["codex"](TARGET, doc_servers)[0][0].text))

    # A home-directory workspace is refused before config/ records it; config-only
    # runs do not touch the workspace, so they still work.
    home = tmp / "home-ws"
    home.mkdir()
    answers = tmp / "answers.yaml"
    answers.write_text(yaml.safe_dump({"version": 1, "team": "acme", "workspace_root": str(home)}))
    with patch.dict(os.environ, {"HOME": str(home), "HARNESS_ROOT": str(moved)}):
        try:
            init.main(["--answers", str(answers)])
        except init.h.HarnessError:
            check("home-refused-before-config", not (moved / "config").exists())
        else:
            check("home-refused-before-config", False)
        check("home-ok-config-only", init.main(["--answers", str(answers), "--no-symlinks"]) == 0
              and (moved / "config" / "harness.yaml").is_file() and not any(home.iterdir()))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
