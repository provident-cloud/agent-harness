"""The files that decide what an agent or a build does in a repo. Stdlib only.

bin/org-watch fingerprints them for key 2. bin/agent-worker leaves a pull
request that changes one of them for a person to merge.
"""
from __future__ import annotations

import fnmatch
from pathlib import PurePosixPath

# Files that decide what an agent or a build does in the repo. Their git blob
# ids (and modes) at the default branch's head make the trust fingerprint: any
# change to any of them revokes trust until an approver looks again. fnmatch
# `*` also matches `/`, so `*/CLAUDE.md` is any depth and `.claude/*` the tree.
TRUST_SURFACE = (
    "CLAUDE.md", "*/CLAUDE.md", "CLAUDE.local.md", "*/CLAUDE.local.md",
    "AGENTS.md", "*/AGENTS.md",
    ".claude/*", ".codex/*", ".agent/*", ".mcp.json", ".envrc",
    ".githooks/*", ".husky/*", ".gitattributes", ".gitmodules",
    ".devcontainer/*", ".vscode/*",
    "Makefile", "*/Makefile", "*.mk", "justfile", "Taskfile.yml",
    "package.json", "*/package.json", "Package.swift", "*/Package.swift", "project.yml",
    "Cargo.toml", "*/Cargo.toml", "build.rs", "*/build.rs",
    "pyproject.toml", "setup.py", "Brewfile", "scripts/*",
)


def trusted_path(path: str, worker_script: str, enablement_file: str) -> bool:
    """Whether path is in the trust surface. The poll script's folder and the
    enablement file count too."""
    folder = str(PurePosixPath(worker_script).parent)
    return (path in (worker_script, enablement_file)
            or (folder != "." and path.startswith(folder + "/"))
            or any(fnmatch.fnmatchcase(path, pat) for pat in TRUST_SURFACE))
