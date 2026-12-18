#!/usr/bin/env bash
# Build the demo sandbox and start the stub proxy. Touches nothing in the
# real checkout's config/ or var/, nor the real ~/.claude or ~/.codex.
set -euo pipefail
DEMO_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$DEMO_DIR")"
DEMO_ROOT="${DEMO_ROOT:-/tmp/agent-harness-demo}"
PORT="${DEMO_PORT:-4999}"

"$DEMO_DIR/teardown.sh" >/dev/null 2>&1 || true
rm -rf "$DEMO_ROOT"
mkdir -p "$DEMO_ROOT/harness" "$DEMO_ROOT/home/workspace"

# Harness root: the real code, through symlinks; its own config/ and var/.
for d in bin lib litellm examples claude codex mcp plugin evals demo; do
  ln -s "$REPO/$d" "$DEMO_ROOT/harness/$d"
done

# Fictional workspace: two git repos, one staged change in acme-web.
export GIT_AUTHOR_NAME=demo GIT_AUTHOR_EMAIL=demo@example.invalid
export GIT_COMMITTER_NAME=demo GIT_COMMITTER_EMAIL=demo@example.invalid
cp -R "$DEMO_DIR/fixtures/workspace" "$DEMO_ROOT/home/workspace/acme"
for r in acme-api acme-web; do
  git -C "$DEMO_ROOT/home/workspace/acme/$r" init -q -b main
  git -C "$DEMO_ROOT/home/workspace/acme/$r" add -A
  git -C "$DEMO_ROOT/home/workspace/acme/$r" commit -q -m "initial"
done
git -C "$DEMO_ROOT/home/workspace/acme/acme-web" apply --index "$DEMO_DIR/fixtures/acme-web-change.patch"

python3 "$DEMO_DIR/make_build_log.py" > "$DEMO_ROOT/harness/build.log"

nohup python3 "$DEMO_DIR/stub_proxy.py" "$PORT" >/dev/null 2>&1 &
echo $! > "$DEMO_ROOT/stub.pid"
for _ in $(seq 50); do
  curl -sf "http://127.0.0.1:$PORT/health/liveliness" >/dev/null && break
  sleep 0.1
done
echo "sandbox ready: $DEMO_ROOT (stub proxy on :$PORT)"
