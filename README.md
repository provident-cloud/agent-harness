# agent-harness

![agent-harness demo: init, search, summarize, draft, usage report](demo/demo.gif)

A hardware-aware harness for multi-repo agentic development. It offloads high-volume,
low-judgment work — summarizing test output, searching across repos, drafting commit
messages — to local and open-source models, so your frontier sessions spend their tokens
on planning, hard debugging, and cross-repo reasoning.

## What this is / isn't

- **Explicit offload, not a router.** Nothing is intercepted or silently redirected. Local
  models are named jobs invoked through MCP tools, hooks, and slash commands.
- **It conserves frontier tokens; it does not replace frontier models.** Local models
  compress, search, and draft. Frontier models reason and implement. If a task needs
  judgment, it goes to the frontier model.
- **It is a template, not a product.** Fork it, run the wizard, keep your team's config
  private. There is nothing to sign up for, and no data leaves your machine. An optional
  local page (`bin/dashboard`) shows what the workers do.

## Quickstart

**[`docs/SETUP.md`](docs/SETUP.md) is the setup guide**: a new user, a new repo, or a
new machine. The short version, on a Mac with Homebrew and Claude Code:

```bash
# Click "Use this template" on GitHub, then clone your copy.
git clone git@github.com:<you>/agent-harness.git ~/workspace/<team>/agent-harness
cd ~/workspace/<team>/agent-harness
brew install uv
claude plugin marketplace add "$PWD"
claude plugin install agent-harness@agent-harness-local
claude          # then run: /agent-harness:harness-init
```

`harness-init` asks before it installs anything. It sets up the models, the proxy, your
config, your repos and the search index, and it drafts the workspace context file. You
can run the same steps by hand; the guide lists them.

To add a repo later: `/agent-harness:add-repo owner/name`.

For daily work, open Claude Code at the **workspace root** (`~/workspace/<team>`, not this
directory) and try `/agent-harness:fix-issue <number>`. Agents run from the workspace root so
cross-repo discovery is plain directory traversal. [`docs/USING.md`](docs/USING.md) is
the day-to-day guide: the operating loop, which directory to open for which tools, and
the handful of things that look like success and are not.

LiteLLM has no Homebrew formula. `setup.sh` installs it with
`uv tool install "litellm[proxy]"` — do not `brew install litellm`.

## Hardware tiers

`setup.sh` reads installed RAM (`sysctl hw.memsize`) and picks a profile: **≥96GB →
`128gb`**, **≥48GB → `64gb`**, **everything else → `32gb`**. Three aliases exist on every
tier and mean the same thing on every tier; the models behind them change.

| Alias | 128GB | 64GB | 32GB |
|---|---|---|---|
| `local-big` — compression, first-pass review | `llama3.3:70b` (local) | `qwen2.5:32b` (local) | `qwen2.5-72b-instruct` (**hosted**) |
| `local-fast` — commit messages, drafts, classification | `qwen2.5-coder:14b` (local) | `qwen2.5-coder:14b` (local) | `qwen2.5-coder:7b` (local) |
| `local-embed` — semantic search | `nomic-embed-text` (local) | `nomic-embed-text` (local) | `nomic-embed-text` (local) |
| `local-big-remote` — fallback target | `qwen2.5-72b-instruct` (hosted) | `qwen2.5-72b-instruct` (hosted) | `qwen2.5-72b-instruct` (hosted) |
| `local-big-degraded` — no-key offline path | — | — | `qwen2.5-coder:14b` (local) |
| `OLLAMA_KEEP_ALIVE` | 30m | 15m | 10m |
| Hosted OSS key | optional | optional | **required** |
| Frontier key | optional | optional | optional |

These are the only concrete model names in the repo outside
`lib/harness_lib.py` and `litellm/profiles/`. Everything else says `local-big`.

**No reasoning models in these slots.** Compression and drafting are high-volume,
low-judgment jobs that want an immediate answer, not deliberation. Measured on a 32GB
machine while building this: a thinking model spent 4,249 characters of hidden reasoning
to produce a one-sentence summary, and at any sane `max_tokens` the budget is gone before
a single content token is emitted — the caller gets an empty string back. If you pin your
own model in `config/tier-overrides.yaml`, pick one that answers straight away.

**Why `local-big` is hosted on 32GB.** A 32GB machine can run a mid-size model, but it
runs it alongside Docker, your IDE, and a browser, and the model that fits is one that
quietly drops details when summarizing. You pay for that later — in re-reads, in wrong
frontier decisions made from a lossy brief — and that costs more than fractions of a cent
per compression. So on this tier the workhorse is a hosted open model from the same family
the higher tiers run locally, and search, embeddings, commit messages, and drafts stay
free and local.

**32GB with no OSS key** degrades loudly rather than quietly. `setup.sh` warns during
setup; a `local-big` call then fails with an auth error from the hosted endpoint *and*
reports that it tried the `local-big-remote` fallback, so you learn about it from the
error rather than from bad output. If you truly must stay off the network, point
`local-big` at `local-big-degraded` in `config/tier-overrides.yaml`. Compression quality
drops — it loses detail on long inputs. Treat it as a stopgap, not a configuration.

**Fallback ladder, all tiers:** local Ollama → hosted OSS → frontier only where you have
explicitly configured it. LiteLLM handles the first hop natively
(`fallbacks: [{local-big: [local-big-remote]}]`), so an unloaded model or a crashed Ollama
degrades instead of killing your session. The hosted rung is any OpenAI-compatible
endpoint — Mixlayer, Together, Fireworks, OpenRouter. Set `OSS_API_BASE` and `OSS_API_KEY`;
the docs use Mixlayer (`https://models.mixlayer.ai/v1`) as the worked example. There is no
frontier rung unless you put one there.

## What you customize vs. what you don't

| Generic core (this repo, public) | Workspace instantiation (per team, private) |
|---|---|
| Alias contract (`local-big` / `local-fast` / `local-embed`) | Which models sit behind the aliases (`config/tier-overrides.yaml`) |
| Tier profiles + hardware detection | Hosted-OSS provider choice + API keys |
| MCP offload server (`compress_context`, `workspace_search`, `draft`) | `config/repos.yaml` — the team's actual repos |
| Hooks, commands (`/agent-harness:fix-issue`, `/agent-harness:review-pr`), eval runner | `config/workspace-context.md` — ecosystem map, contracts |
| `bin/` tooling, `setup.sh`, init wizard | `evals/cases.yaml` — the team's replay cases |
| Kill rules, measurement, docs | PR template wording, team conventions |

Everything in the right column is generated into `config/` by `bin/init`. `config/` and
`var/` are gitignored here, so a solo engineer needs to do nothing further.

**Sharing a harness with a team:** create a private repo, add this one as `upstream`, and
un-ignore `config/`.

```bash
git remote add upstream git@github.com:<you>/agent-harness.git
sed -i '' '/^config\/$/d' .gitignore     # commit config/ in your private fork only
git fetch upstream && git merge upstream/main   # pull core improvements later
```

Improvements to the core — wizard friction, tool design, tier tuning — flow back upstream
as pull requests. Repo names, internal contracts, and eval cases never leave the private
fork. **Nothing team-specific ever lands in the public repo.** The only worked example
here is fictional.

## Worked example

[`examples/acme/`](examples/acme/) is a complete, fictional two-repo workspace: `acme-api`
(Go REST API + Postgres) and `acme-web` (TypeScript/React), sharing an OpenAPI schema. The
shared schema is the point — it is what makes cross-repo blast radius real.

- [`answers.yaml`](examples/acme/answers.yaml) — a working `bin/init --answers` input
- [`config/`](examples/acme/config/) — what `bin/init` generates from it, with
  [`workspace-context.md`](examples/acme/config/workspace-context.md) filled in the way
  `/agent-harness:harness-init` does (the raw generated version is deliberately a stub). That file is
  the one to steal.
- [`walkthrough.md`](examples/acme/walkthrough.md) — one `/agent-harness:fix-issue` run against a schema
  change that has to land in both repos, showing which local tool fires when, what the
  frontier model never sees, and the resulting usage report

Reproduce it in about a minute:

```bash
bin/init --answers examples/acme/answers.yaml
```

## Moving between machines

`config/harness.yaml` ships with `tier: auto`, so the tier is re-detected from installed
RAM on every run rather than baked in. Moving from a 32GB laptop to a 128GB desktop is:

```bash
./setup.sh      # re-detects, pulls that tier's models, rewrites the LiteLLM profile
```

That's the whole migration. Your `config/` directory copies over untouched — commands,
hooks, the MCP server, and `codex/config.toml` all reference `local-big` / `local-fast` /
`local-embed` and cannot tell which tier they are on. The alias-to-model mapping exists in
exactly two places you might edit: the `DEFAULT_MODELS` table in
[`lib/harness_lib.py`](lib/harness_lib.py) (mirrored into `litellm/profiles/<tier>.yaml`)
and `config/tier-overrides.yaml`, which is the one you should touch. Pin a tier by setting
`tier: 64gb` in `config/harness.yaml` if you need to force a profile.

Private overrides are applied when the proxy starts. Both `setup.sh` and the
LaunchAgent render them into `var/litellm-<tier>.yaml`, leaving the tracked tier
profiles untouched. After changing pins, restart with `bin/litellm-agent restart`
when the agent is installed, or `./setup.sh --restart` otherwise. Per-alias provider
options can also be set under `litellm_params` in `config/tier-overrides.yaml`:

```yaml
litellm_params:
  local-big:
    think: false
    num_ctx: 32768
```

Use these options only with a backend that supports them. For thinking-capable
models used for compression, verify that disabling thinking produces a nonempty
answer within the tool's response budget before adopting the model.

### A shared inference server

The same overrides can send an alias to Ollama on another machine, for example a
large-memory Mac on your tailnet, so a small laptop runs big models without
loading them:

```yaml
models:
  local-big: ollama/<tag-on-server>
litellm_params:
  local-big:
    api_base: http://<server-ip>:11434
    think: false
```

Use the server's IP address: Ollama rejects requests that carry a non-local host
name. The fallback ladder is unchanged, so a server that is off falls through to
`local-big-remote`. The full steps, for a person or an agent, are in
[`AGENTS.md`](AGENTS.md#optional-use-a-shared-inference-server).

## Costs & honesty

The fallback ladder can turn "local" into metered without telling you. A crashed Ollama, a
model that keeps getting evicted, a tier boundary you crossed by adding a VM — any of these
route `local-big` to the hosted endpoint, and it will keep working, which is exactly the
problem. It shows up in numbers before it shows up on the invoice.

`bin/usage-report` counts fallback invocations alongside token totals, because that number
is the tell. Every `h.chat()` and `h.embed()` call writes one row to `var/usage.jsonl` with
its resolved model and a `fallback` flag; nothing is sampled or estimated.

**Baseline before you optimize.** Run a week of normal work with the harness installed and
the offload tools switched off, so you have a number to compare against.

**Kill rule: any offload path with zero invocations in two weeks gets deleted.** Not
disabled — deleted. An offload tool nobody reaches for is a tool that costs context in
every prompt describing it and returns nothing.

### Frontier delegation (the opposite trade, made explicit)

The delegate MCP server (`mcp/delegate-server/`) is the one deliberate exception to
"conserve frontier tokens": it hands a scoped task to an agent CLI, Codex or Claude Code
(`adapter: codex` or `claude`), on your own subscription. It exists for three cases —
parallel multi-repo work (your main agent keeps repo A, the delegate takes repo B), a second frontier model's opinion on a cross-repo
contract, and overflow when you are context- or rate-limited.

The same honesty rules apply, harder: each task is pinned to one configured repo and runs in
its own git worktree, so your checkout is not touched. Edits come back on a
`delegate/<task-id>` branch with a diff summary, and every call is logged to the usage
journal as `route="frontier"` with the CLI's own token counts. Measured while
building it: a trivial delegated review costs ~36k input tokens. Delegation is never
routed automatically and never free — `usage-report` shows exactly what it cost, and the
kill rule applies to it like everything else.

**Codex driven from the CLI is a second path, and it does not touch the journal.** A
`codex exec` run started by hand or by a skill never goes through the `delegate` server, so
no `route="frontier"` row is written for it. `usage-report` reads those sessions straight
from `~/.codex/sessions/**/*.jsonl` instead — same best-effort, read-only terms as the
Claude transcripts. Without that section the cheapest thing to believe about delegated
work is that it was free.

### Caching (what repeats is free)

Three layers, two of them automatic. Frontier caching is the vendors' problem —
`usage-report` just shows you the cache read/write tokens from your transcripts. Ollama's
KV prefix cache makes the offload tools' static system prompts nearly free to re-send, as
long as the model stays loaded — which is why `keep_alive` is 10m on the 32GB tier, not
2m (the trade: ~14GB stays resident between calls; drop it in `config/tier-overrides.yaml`
if the machine swaps). The harness adds the third layer itself: a disk response cache in
the LiteLLM proxy (24h TTL, lives in `var/litellm-cache`, delete the directory to clear).
An identical request — re-compressing an unchanged log, repeating a search query — replays
instantly and free, which matters most on the 32GB hosted rung where repeats otherwise
cost real money. Cache hits stay visible: `usage-report` labels them and counts the tokens
that were never re-computed.

### What NOT to build

- **No automatic router.** Explicit invocation only. Revisit in 3 months if the explicit
  version proves itself.
- **No local model as primary coding agent.** They compress, search, and draft; frontier
  models reason and implement. Measured, not dogma: on this class of hardware a local
  agentic loop means 12–18s per warm call on a 14B model, and reasoning-tuned local models
  return empty strings once their token budget goes to thinking. Revisit on a 128GB
  machine with a resident 70B, a task that has repeated three times, and a deterministic
  verifier — not before. (Frontier delegation via the delegate server is a different
  trade and exists today.)
- **No more than two chat models + one embedding model** resident.
- **No hosted dashboard, and no page that changes settings.** `bin/dashboard` is local and
  read-only. An agent on the machine can reach a local port, so a page that edits limits or
  trust would let it raise its own. For a team's Grafana there is `/metrics`.
- **No mandatory context updates on every PR.** Friction-triggered only.
- **No leaderboard.** Use [`bin/bench`](docs/BENCH.md) to choose a model for each offload job on your own cases.
- **No plugin/config framework.** One `config/` dir and one overrides file. If genericity
  starts demanding a templating engine, the abstraction line is in the wrong place.

## Org watch (optional, off by default)

Org watch gives a GitHub repo an unattended worker that fixes issues and opens
pull requests, and nothing starts without two separate approvals by a person (the two keys). It watches
every **new** repo of an owner (`org_watch.owners`), or only the repos you name
(`org_watch.repos`).

```mermaid
flowchart LR
    NEW([new or named repo]) --> Q[quarantine<br/>cloned, not indexed]
    Q -- "key 1: approver's signed<br/>.agent/autonomy.yaml" --> P[pending]
    P -- "key 2: bin/org-watch trust<br/>at a terminal" --> T[trusted]
    T --> W["watch-tick gates every run<br/>STOP, trust, budget, slots"]
    W --> PR([branch + pull request])
    T -. "key lost, trust files changed,<br/>direct push" .-> P
```

Workers never merge. `bin/org-watch off` stops every job and worker at once,
and stays stopped across reboots. Setup, diagrams and troubleshooting:
[`docs/ORG-WATCH.md`](docs/ORG-WATCH.md).

## Repo map

```
agent-harness/
├── README.md
├── Brewfile                    ollama, gh, mise, direnv, jq, uv, ripgrep (no litellm -- see above)
├── setup.sh                    idempotent: detect -> install -> pull models -> start -> smoke test
├── .envrc.template             OSS_API_BASE, OSS_API_KEY, ANTHROPIC_API_KEY, LITELLM_MASTER_KEY
├── docs/                       SETUP (start here), USING (daily), ORG-WATCH, BENCH, dev-loop-baseline
├── lib/
│   ├── harness_lib.py          shared runtime: tiers, config, LiteLLM client, usage journal
│   ├── workspace_index.py      the semantic index behind workspace_search
│   ├── git_fetch.py            fetch lock and retry for the watches
│   └── github_app.py           the workers' GitHub App identity
├── bin/
│   ├── init                    Q&A wizard; generates all of config/
│   ├── sync-workspace          clone/pull everything in config/repos.yaml as siblings
│   ├── local                   direct CLI access to the aliases outside agent sessions
│   ├── usage-report            tokens per rung: local, Claude transcripts, Codex rollouts
│   ├── eval                    replay evals/cases.yaml; local-big judges the transcripts
│   ├── add-repo                register, clone and index one repo
│   ├── bench                   score models for each offload job on your own cases
│   ├── litellm-agent           the proxy as a LaunchAgent (litellm-serve is what it runs)
│   ├── issue-watch             run a repo's poll script on an interval
│   └── org-watch               unattended workers, two keys (runs watch-tick, agent-worker)
├── config/                     GENERATED by bin/init; gitignored
│   ├── harness.yaml            team, workspace root, tier, provider toggles
│   ├── repos.yaml              the team's repos
│   ├── workspace-context.md    symlinked to the workspace root as CLAUDE.md / AGENTS.md
│   └── tier-overrides.yaml     optional per-team model pins
├── var/                        RUNTIME state; gitignored: usage.jsonl, litellm.log, pid file
├── litellm/profiles/           128gb.yaml / 64gb.yaml / 32gb.yaml -- chosen by detected RAM
├── mcp/offload-server/         compress_context, workspace_search, draft (local, free)
├── mcp/delegate-server/        delegate, delegate_reply -- frontier handoff, Codex or Claude Code (metered)
├── claude/
│   ├── hooks/                  post-edit-lint.sh, commit-msg-local.sh
│   ├── mcp.json.template       rendered by bin/init into <workspace>/.mcp.json
│   └── settings.template.json  rendered by bin/init into <workspace>/.claude/settings.json
├── plugin/skills/              the agent-harness plugin's slash commands (any folder)
├── codex/config.toml.template  Codex CLI pointed at the same proxy and aliases
├── evals/cases.yaml            empty in the template; populated per team
└── examples/acme/              the fictional worked example
```

`lib/` and `var/` are the two directories the design sketch omitted: `lib/harness_lib.py`
is the shared module every script imports, and `var/` holds the usage journal and
proxy state.

### Commands

| Command | What it does |
|---|---|
| `./setup.sh` | Detect tier, install missing dependencies, pull models, start LiteLLM, smoke-test each alias. Safe to re-run; that is also the update path. `--check` to diagnose only, `--start` / `--stop` / `--restart` for the proxy, `--tier <t>` to force a profile, `--dry-run` to see the plan. |
| `bin/init` | Q&A wizard. Generates `config/harness.yaml`, `repos.yaml`, `tier-overrides.yaml`, `workspace-context.md`, then symlinks the workspace at them. `--answers FILE` for non-interactive runs, `--print-answers` to capture an interactive session, `--force` to replace existing files. |
| `bin/sync-workspace` | Clone or pull every repo in `config/repos.yaml` as a sibling of this checkout. `--dry-run`, `--jobs N`, `--json`. |
| `bin/add-repo` | Register one repo: append it to `config/repos.yaml` and `config/answers.yaml` (comments kept), then clone and index it. Branch and description from GitHub unless given. Refuses a repo org watch tracks. `--dry-run`, `--no-sync`. |
| `bin/agents` | The live screen of every agent on this machine: repos, their agents (time running, state, last step), and one agent's log. Read-only. See [`docs/USING.md`](docs/USING.md#watching-the-agents-work). |
| `bin/dashboard` | A local, read-only page: running agents, work done, results, cost, what needs a person, and a setup checklist. `--json` and `/metrics` for tools. See [`docs/USING.md`](docs/USING.md#watching-the-agents-work). |
| `bin/local` | The aliases from your shell, outside any agent session: `summarize`, `draft`, `ask`, `search`, `index`, `models`, `health`, `delegate-check`. Plus `watch-sessions [-f]`: the live view of every headless `claude -p` / `codex exec` session a watch or `delegate` started (they print nothing until they exit). See [`docs/USING.md`](docs/USING.md#watching-the-agents-work). |
| `bin/usage-report` | Token totals for all three rungs: per-route and per-tool breakdown plus the fallback invocation count from `var/usage.jsonl`, frontier usage read from your Claude Code transcripts, and delegated spend read from your Codex rollouts. `--days N`, `--since DATE`, `--by-tool`, `--by-repo`, `--no-codex`, `--json`. |
| `bin/bench` | Score summaries, action items and labels on cases in `config/bench/cases/`. A judge is optional for summaries. Print a routing recommendation for each job. See [`docs/BENCH.md`](docs/BENCH.md). |
| `bin/eval` | Replay `evals/cases.yaml`; `local-big` judges whether the trap was avoided. `--case ID`, `--filter PATTERN`, `--list`. Run before/after context changes, not in CI. |
| `bin/litellm-agent` | Install the proxy as a LaunchAgent so it survives reboots and crashes: `install`, `uninstall`, `start`, `stop`, `restart`, `status`. Once installed it **owns** the proxy — `setup.sh --stop` becomes a no-op, so use `restart` here to pick up an edited profile. |
| `bin/litellm-serve` | Foreground proxy for launchd; takes no arguments and is not meant to be run by hand. `bin/litellm-agent` invokes it. |
| `bin/issue-watch` | Run a repo's own poll script on an interval, unattended: `install --repo <path>`, `status`, `list`, `logs`, `run`, `start`/`stop`/`restart`, `uninstall`. Refuses to install a job whose environment would fail every tick. `--lane N` adds an extra lane of the standard worker; org watch installs those itself. See [`docs/USING.md`](docs/USING.md). |
| `bin/org-watch` | Watch GitHub owners for **new** repos and onboard each one only after two keys: an approver's signed enablement commit, then `trust` at a terminal. `discover`, `tick`, `trust`, `revoke`, `status`, `off`/`on`, `install`/`uninstall`, `scaffold`, `watch add\|remove\|list`, `app setup\|check`. Off unless `org_watch.enabled`. See [`docs/ORG-WATCH.md`](docs/ORG-WATCH.md). |
| `bin/watch-tick` | The gate in front of every run org watch starts: STOP, trust, budget, slots, a scrubbed environment. Run by launchd, not by hand. |
| `bin/agent-worker` | The standard worker that `watch-tick` starts: claims one labeled issue, fixes it in a temporary worktree, runs the repo's gate, opens a pull request. Never merges. Not run by hand. See [`docs/ORG-WATCH.md`](docs/ORG-WATCH.md#the-standard-worker). |

Every script you run by hand takes `--help`, and the help text is the reference.
(`bin/litellm-serve` ignores it and starts a proxy.)

The slash commands are the `agent-harness` plugin (`plugin/`). Install it once
per machine, from this checkout. A plugin from a local folder loads in place, so
a `git pull` here updates it:

```sh
claude plugin marketplace add <path-to-this-checkout>
claude plugin install agent-harness@agent-harness-local
```

| Slash command | What it does |
|---|---|
| `/agent-harness:harness-init` | Full setup from any state: checks what is done, then installs, configures, clones, indexes and checks health, and asks before each install. Then it **scans your actual repos** and drafts `workspace-context.md` for you to edit. |
| `/agent-harness:fix-issue <issue>` | Fix an issue across every repo in the workspace: search for blast radius, compress logs, state the cross-repo plan, implement, test, per-repo PRs. Needs the MCP tools, so open the session at the workspace root. |
| `/agent-harness:review-pr <pr>` | `local-big` does the first pass (style, obvious bugs, missing tests); you and the frontier model read only the distilled findings. Needs the MCP tools, so open the session at the workspace root. |
| `/agent-harness:delegate <repo> <task>` | Hand a scoped task to a frontier session (Codex or Claude Code) in one repo — parallel multi-repo work, second opinions, overflow. Metered and journaled. Needs the MCP tools, so open the session at the workspace root. |
| `/agent-harness:add-repo <owner/name>` | Register one repo in the workspace, from any folder: pick its integration branch and description from its own docs, run `bin/add-repo` (list, clone, index), and propose its row in `workspace-context.md`. Does not opt it in to org watch. |
| `/agent-harness:watch-repo <owner/name>` | Opt one repo in to org watch, from any folder: add it to `org_watch.repos`, draft its enablement file and poll script for the repo's own branch and gate, check commit signing, list what a person must do next. It never commits the enablement file and never runs `trust`. |

| MCP tool | Alias | Job |
|---|---|---|
| `compress_context` | `local-big` | Summarize logs, test output, large diffs, and long docs into a tight brief *before* the frontier model reads them |
| `workspace_search` | `local-embed` | Semantic search across every repo; returns file paths plus relevant snippets |
| `draft` | `local-fast` | Commit messages, PR descriptions, changelog entries, test boilerplate |
| `delegate` / `delegate_reply` | frontier (Codex or Claude Code) | Hand a scoped task to an agent CLI in one repo, in its own worktree; metered, journaled, diff-summarized |

Three offload tools. Adding a fourth needs a reason stronger than "it seemed useful."

| Hook | Wired by | What it does |
|---|---|---|
| `commit-msg-local.sh` | you, per repo: `ln -sf .../commit-msg-local.sh .git/hooks/prepare-commit-msg` | Prefills the commit message from the staged diff using `local-fast`, so commit messages never cost frontier tokens. It is a prefill — your editor still opens. It can never fail a commit. |
| `post-edit-lint.sh` | `bin/init`, via `claude/settings.template.json` (`PostToolUse` on `Edit`/`Write`) | Runs the repo's lint/typecheck after an agent edits a file. Deterministic, no model, free. |

## Videos

- [`demo/demo.mp4`](demo/demo.mp4) — for engineers, about 2 minutes. Real
  commands and their real output: `bin/init`, `bin/local models`, `index`,
  `search`, `summarize`, `draft commit`, then `bin/usage-report`.
- [`video/out/explainer.mp4`](video/out/explainer.mp4) — for non-technical
  viewers, 79 seconds. The problem, what the harness does, and the result. On-screen
  captions, no voice.

**The demo runs in a sandbox.** `demo/setup.sh` sets `HARNESS_ROOT` and `HOME`
under `/tmp/agent-harness-demo` and starts `demo/stub_proxy.py`, a stub for the
LiteLLM proxy on port 4999. No model runs, no key is used, and your `config/`,
`var/`, `~/.claude` and `~/.codex` are not read or changed. The model replies are
canned text written for the fictional fixtures in `demo/fixtures/`.

Render them again:

```sh
brew install vhs            # also installs ttyd and ffmpeg
make demo-video             # demo/demo.gif + demo/demo.mp4, from demo/demo.tape

cd video && npm install
npm run render              # video/out/explainer.mp4, 1920x1080, 30 fps
npm run studio              # preview and edit the scenes in a browser
```

## License

MIT. See [LICENSE](LICENSE).
