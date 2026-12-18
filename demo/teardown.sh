#!/usr/bin/env bash
# Stop the stub proxy that demo/setup.sh started. Leaves the sandbox files.
DEMO_ROOT="${DEMO_ROOT:-/tmp/agent-harness-demo}"
if [ -f "$DEMO_ROOT/stub.pid" ]; then
  kill "$(cat "$DEMO_ROOT/stub.pid")" 2>/dev/null || true
  rm -f "$DEMO_ROOT/stub.pid"
fi
