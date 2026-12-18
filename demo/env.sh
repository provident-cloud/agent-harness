# Sourced by demo/demo.tape (hidden). Points the harness at the sandbox that
# demo/setup.sh built. HOME moves too, so usage-report cannot read the real
# ~/.claude or ~/.codex transcripts.
export DEMO_ROOT="${DEMO_ROOT:-/tmp/agent-harness-demo}"
export REAL_HOME="${REAL_HOME:-$HOME}"
export UV_CACHE_DIR="${UV_CACHE_DIR:-$REAL_HOME/.cache/uv}"
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$REAL_HOME/.local/share/uv/python}"
export HARNESS_ROOT="$DEMO_ROOT/harness"
export HOME="$DEMO_ROOT/home"
export LITELLM_MASTER_KEY="sk-demo-not-a-secret"
unset OSS_API_KEY OSS_API_BASE ANTHROPIC_API_KEY OPENAI_API_KEY
cd "$HARNESS_ROOT"
