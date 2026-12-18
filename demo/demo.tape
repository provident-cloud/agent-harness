# Engineer demo for agent-harness. Render from the repo root:
#
#   make demo-video        (or: vhs demo/demo.tape)
#
# Runs in a sandbox (demo/setup.sh): HARNESS_ROOT and HOME point under
# /tmp/agent-harness-demo, and demo/stub_proxy.py stands in for the LiteLLM
# proxy on :4999. No model runs, no key is used, nothing leaves the machine.
# The commands and their output are real; the model replies are canned.

Output demo/demo.gif
Output demo/demo.mp4

Require vhs
Require python3
Require uv
Require git

Set Shell "bash"
Set FontSize 18
Set Width 1280
Set Height 820
Set Padding 24
Set Theme "Catppuccin Mocha"
Set TypingSpeed 30ms
Set CursorBlink false

Hide
Type "demo/setup.sh >/dev/null && source demo/env.sh && export WS=$HOME/workspace/acme PS1='\[\e[1;34m\]$\[\e[0m\] ' && clear"
Enter
Sleep 4s
Show

# ---------------------------------------------------------------- intro
Type "# agent-harness: offload low-judgment work to local models,"
Enter
Type "# so frontier tokens go to planning and hard debugging."
Enter
Sleep 1s
Type "# Sandbox: a stub proxy stands in for the models. Replies are canned."
Enter
Sleep 3s

# ---------------------------------------------------------------- 1. init
Type "clear"
Enter
Type "# 1. Configure a fictional two-repo team from an answers file"
Enter
Type "bin/init --answers examples/acme/answers.yaml --no-symlinks"
Sleep 500ms
Enter
Sleep 9s
Type "clear"
Enter
Type "# Point it at the demo stub proxy instead of a real LiteLLM"
Enter
Type "sed -i '' 's/port: 4000/port: 4999/' config/harness.yaml"
Enter
Sleep 1s

# ---------------------------------------------------------------- 2. models
Type "# 2. Three aliases. Same names on every tier; RAM picks the models."
Enter
Type "bin/local models"
Sleep 500ms
Enter
Sleep 9s

# ---------------------------------------------------------------- 3. search
Type "clear"
Enter
Type "# 3. Index both repos, then find the blast radius in one call"
Enter
Type "bin/local index"
Enter
Sleep 3s
Type `bin/local search "order response serialization" --limit 7 | grep -E "^[0-9]"`
Sleep 500ms
Enter
Sleep 10s

# ---------------------------------------------------------------- 4. summarize
Type "clear"
Enter
Type "# 4. Compress a long CI log before the frontier model reads it"
Enter
Type "wc -l build.log"
Enter
Sleep 1500ms
Type `bin/local summarize build.log --focus "why the build failed"`
Sleep 500ms
Enter
Sleep 12s

# ---------------------------------------------------------------- 5. draft
Type "clear"
Enter
Type "# 5. Commit message from the staged diff, on local-fast"
Enter
Type "git -C $WS/acme-web diff --cached --stat"
Enter
Sleep 2s
Type "git -C $WS/acme-web diff --cached | bin/local draft commit"
Sleep 500ms
Enter
Sleep 10s

# ---------------------------------------------------------------- 6. usage
Type "clear"
Enter
Type "# 6. Every call is journaled. Fallbacks are counted, not hidden."
Enter
Type "bin/usage-report --days 1 --by-tool | head -34"
Sleep 500ms
Enter
Sleep 13s

# ---------------------------------------------------------------- 7. architecture
Type "clear"
Enter
Type "# How it fits together"
Enter
Type "cat demo/architecture.txt"
Enter
Sleep 14s

Hide
Type "demo/teardown.sh"
Enter
Sleep 500ms
