---
description: Fix a GitHub issue across every repo in the workspace, using the local offload tools for search, compression, and drafting.
argument-hint: <issue number, URL, or a description of the problem>
disable-model-invocation: true
---

Read and follow the shared workflow in `${CLAUDE_PLUGIN_ROOT}/skills/fix-issue/workflow.md`.
If the harness tools are missing, direct the user to open Claude Code at the workspace root.

Issue: $ARGUMENTS
