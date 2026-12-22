# agent-harness — contributor context

This repo is the **generic core**: the local aliases, the `offload` / `delegate`
MCP servers, the cross-repo index, and the `bin/` tooling around them.

**Nothing team-specific belongs in it** — no repo names, no org names, no product
detail, not in code, docs, commit messages, or PR bodies. A team's own
instantiation lives in one gitignored place, `config/`: the files `bin/init`
generates, plus `config/answers.yaml` (the answers file that reproduces them on
another machine) and, optionally, `config/name-denylist.txt` (extra names the
name check must reject). It stays on disk and travels out of band, never through
this repository. The only worked example here is fictional (`examples/acme/`).

`bin/eval --checks-only` runs the `no-org-names` self-check: it fails on any
denylisted name in a tracked file's path or content. The tracked denylist is
hashed (`evals/checks/name-denylist.sha256`) so it does not publish the names
in plain text -- that is not secrecy, a guess can be confirmed against a hash, so
a name that must stay confidential goes only in `config/name-denylist.txt`. Run
it before every PR.

Owner is still tweaking — prefer small commits over sweeping refactors.

## State

Built and live-verified on two machines, a 32GB Mac and a 128GB laptop. `git log`
is the changelog. Beyond the original design:

- **Frontier delegation** (`mcp/delegate-server/`): hands scoped tasks to an
  agent CLI through an adapter (`codex` or `claude`; same task in, same result
  out). Model is a delegate alias from `DELEGATE_MODELS` in `lib/harness_lib.py`;
  `bin/local delegate-check` refuses a pair that cannot work. Each task runs in
  its own git worktree (`mcp/delegate-server/worktrees.py`) and returns edits on
  a `delegate/<task-id>` branch. `otel_traces: true` exports one OTLP span per
  task from its journal row (`lib/harness_lib.py`, stdlib only; off by default). Every call
  journaled as `route=frontier` with `adapter`, `model_alias`, and `cost_usd`
  when the CLI reports it.
- **Response caching**: LiteLLM disk cache (24h TTL, `var/litellm-cache`) plus
  cache-hit labeling in `bin/usage-report`.
- **Unattended workers** (`bin/org-watch` → `bin/watch-tick` → `bin/agent-worker`):
  the standard worker claims one labeled issue, fixes it in a temporary worktree,
  runs the repo's gate, and opens a PR. The agent never merges. Harness code merges
  green PRs only in repos named in `worker.auto_merge` (off by default). Extra workers per repo
  run in lanes (`limits.max_parallel_workers_per_repo`), each its own launchd job.
  `limits.max_concurrent_gates` caps the workers' final gate runs across repos.
  The agent's own gate runs during its turn take no slot, on purpose: a wait there
  uses the agent's time and looks like a gate failure. Each run reserves budget with
  a `started` row under `budget.lock`. Details: `docs/ORG-WATCH.md`.
- **Model choice per job** (`bin/bench`): scores candidates for each offload job on
  the team's own cases. Details: `docs/BENCH.md`.
- **Plugin** (`plugin/`): the slash commands. Skills wrap `bin/*` and add judgement;
  the deterministic part stays in `bin/*`.
- **Upstream version pins**: `fastapi<0.140` in `setup.sh` (a ceiling, not a
  fix), and `mcp>=2.4,<3` in both `mcp/*/server.py` PEP-723 headers. The servers
  use `mcp.server.mcpserver.MCPServer`. The `mcp-replay` self-check pins their
  observable behaviour to a recording first made on mcp 1.x; run it after any
  SDK bump.

Hard-won facts live in code comments where they matter (reasoning models return
empty strings; Codex/Claude CLI notes in `mcp/delegate-server/adapters.py`; the cache-hit
discriminator in `lib/harness_lib.py`). Trust those comments — each one was
measured, not assumed.

## Picking up on a new machine

`config/` and `var/` are gitignored and do **not** travel. (An older checkout may
also have `instantiation/`; still ignored, but move its answers file to
`config/answers.yaml`.)

### Prerequisites

- **`brew install uv` first.** `setup.sh --check` and `--dry-run` both hard-exit
  without it, so the script cannot even diagnose itself. Everything else in the
  Brewfile it installs for you.
- **Ollama**: the Mac app and the brew formula fight over the same port. Pick one.
  `setup.sh` detects an app-provided CLI and skips the formula.
- **A toolchain your product repos actually build with.** Nothing here needs one,
  but a poll script that shells out to a compiler does, and a half-configured
  toolchain fails in ways that look like the harness misbehaving.

### The sequence

[`docs/SETUP.md`](docs/SETUP.md) is the only setup guide: new user, new repo, new
machine. Change setup steps there, not here. `/agent-harness:harness-init` does the
same steps; keep the two in step.

`tier: auto` re-detects RAM, so nothing else changes per machine.

> **`workspace_root` must point at the tree Claude Code actually opens.** If it
> names a different checkout, `bin/sync-workspace` clones there and the index
> describes code that is not the code you are editing — silently, with no error.
> Check `~/.claude.json`'s project list against `config/harness.yaml` before
> trusting a search result.

### Optional: use a shared inference server

A bigger machine on the same tailnet can run Ollama for this one. The harness
needs no code change: point an alias at the server in the gitignored
`config/tier-overrides.yaml`. The fallback ladder still applies, so when the
server is off, `local-big` falls back to `local-big-remote`, then to
`local-big-degraded`.

Ask the user for the server's Tailscale IP. Do not guess it, and do not write it
into a tracked file. Then:

```sh
# 1. Reachable? Lists the models on the server. Use the IP, not the MagicDNS
#    name: Ollama answers 403 to a non-local host name.
curl -s -m 10 http://<server-ip>:11434/api/tags | jq -r '.models[].name'
```

```yaml
# 2. config/tier-overrides.yaml -- merge into what is there, do not overwrite.
#    Pick the tag from step 1.
models:
  local-big: ollama/<tag-on-server>
litellm_params:
  local-big:
    api_base: http://<server-ip>:11434
    think: false      # thinking models otherwise return an empty answer
    num_ctx: 32768
```

```sh
# 3. Restart the proxy and check.
bin/litellm-agent restart   # or ./setup.sh --restart without the agent
bin/local health            # local-big must answer
```

- `setup.sh` does not pull an alias whose `api_base` names another machine
  (it prints `remote api_base, no pull`). Local aliases still pull.
- Keep `local-fast` and `local-embed` local: short calls, and they work offline.
- A server that is off costs one connection timeout before the fallback. Add
  `timeout: 60` under `litellm_params.local-big` if that wait hurts. Go no lower:
  a cold load of a large model takes seconds.
- The server only needs its Ollama port open to this machine over the tailnet.
  The proxy (`:4000`) stays per machine and loopback only.
- Undo: delete those keys from `config/tier-overrides.yaml` and restart.

## If it breaks

- **"What is the harness doing right now?"** — it runs headless `claude -p`
  (watch ticks, `delegate` adapter `claude`) and `codex exec --json` (`delegate`
  adapter `codex`). They print nothing until they exit. `bin/agents` is the live
  screen (repos, agents, log); `bin/local watch-sessions -f` streams the same as text. The full guide is in
  `docs/USING.md`, *Watching the agents work*.
- **`No module named 'proxy_server'`** — not a missing module. litellm swallows the
  real `ImportError` and retries a bare import, so the traceback names the wrong
  thing. It is the fastapi pin. Get the true cause with
  `~/.local/share/uv/tools/litellm/bin/python -c "import litellm.proxy.proxy_server"`.
- **`No module named 'mcp.server.fastmcp'`** — you are running a pre-port copy of
  a server against mcp 2.x. Pull; both servers now target `MCPServer`.
- **`mcp-replay` drifts after an SDK bump** — read the diff before re-recording.
  Re-record (`evals/checks/mcp_replay.py --record evals/fixtures/mcp-replay.json`)
  only when every changed line is a deliberate behaviour change.
- **`bin/local health` showing `0.00s`** — the LiteLLM disk cache replayed an
  identical probe. It does not mean the model is fast. Cold `local-big` is ~9s, and
  generation is ~11 tok/s.
- **An unauthenticated probe of `:4000/health` returns 500, not 401** — litellm's
  auth-failure path crashes on a missing `prisma` module. Use `/health/liveliness`,
  or send `Authorization: Bearer <master key>`.
- **`local-big` lost its hosted model after `bin/litellm-agent install`** — check
  `var/litellm.log` for the missing key name. The launcher reads provider keys
  from `.envrc`. After editing it, run `bin/litellm-agent restart`.
- **`bin/litellm-serve --help` hangs** — it takes no arguments, so it starts a
  proxy in the foreground. Do not include it in a loop over `bin/*`.
- **Connection refused on port 4000 after a reboot** — nothing restarted the proxy.
  `bin/litellm-agent install`, once per machine, makes it a LaunchAgent that comes
  back at login and after a crash. Without the agent it is `./setup.sh --restart`,
  and note `var/litellm.pid` keeps naming the dead pid, so the file's existence
  proves nothing. **Once the agent is installed it owns the proxy**: `setup.sh
  --stop` becomes a no-op and `--restart` only adopts it into a pidfile, so use
  `bin/litellm-agent restart`. That script's header has the measured details.
- **Delegation suddenly runs on a local model, or dies with a context error** —
  something copied `codex/config.toml.template` over `~/.codex/config.toml`.
  **Never do that.** The two configs pull in opposite directions: the template
  points Codex CLI *at this harness's local proxy*, while `delegate` is the
  frontier rung by definition and rejects harness aliases outright
  (`harness_lib.delegate_combo_problem`). For delegation, `~/.codex/config.toml` wants
  nothing from that template — trust entries and a `codex login` are the whole
  requirement. Only use the template if you separately want to drive Codex itself
  off local models, and then merge the blocks rather than overwrite.
- **`bin/sync-workspace` fails to clone with "Repository not found"** — check the
  org spelling before the SSH alias. A stale clone can carry a dead remote
  indefinitely, because git only resolves it on fetch.

## Two layers, deliberately separate

This harness is the **capability layer**: local aliases, the `offload` / `delegate`
MCP servers, the cross-repo index. A product repo's own skills are the **policy
layer**, living in that repo's `.claude/skills/`, encoding which issues matter,
who may merge, and what a release means. That knowledge is team-specific and has
no place in a generic core.

They meet at exactly one seam, and it is deliberately one sentence wide:

> `bin/issue-watch` runs `<repo>/<script>` every N seconds, in a sane environment,
> and reports its exit code.

The harness supplies the schedule and a working environment; the repo supplies
every judgement. `bin/issue-watch install --repo <path>`, once per machine;
`status` and `logs` from here, everything else in the product repo.

Two traps it enforces at install time rather than documenting, because both fail
silently: a job environment with no `USER` makes `claude -p` answer
`{"is_error":true,"result":"Not logged in","total_cost_usd":0}` — a $0 no-op
indistinguishable from "nothing to do" — and `command -v claude` can resolve to a
`$TMPDIR` shim that will not exist when launchd runs. `install` probes for both and
refuses rather than writing a job that fails every tick.

Org watch (`bin/org-watch`, off by default) does not widen this seam. It
decides only *whether* a repo gets a watch, from two keys held by people, and
puts `bin/watch-tick` in front of the repo's script. The script, and every
judgement in it, still belongs to the repo. Its safety rules (baseline,
quarantine, fail closed, two keys) are code, not settings: do not add a
setting that relaxes one without the owner asking.

Poll loops are CPU-bound, not RAM-bound. Measured in **`docs/dev-loop-baseline.md`**;
read it before adding concurrency there or wiring local compute in.

## Working agreements

- Aliases only (`local-big` / `local-fast` / `local-embed`) outside
  `lib/harness_lib.py` and `litellm/profiles/`.
- Degradation is always loud: journal + stderr, never silent.
- Nothing team-identifying in a tracked file, a commit message, or a PR body.
  `bin/eval --checks-only` catches the tracked-file half; messages are on you.
- Owner prefers autonomous end-to-end execution: decide, build, verify, report —
  don't stop to ask mid-run unless the call is genuinely theirs.
