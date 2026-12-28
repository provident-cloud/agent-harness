# Set up the harness

This is the one place for setup. Pick your case:

| You are | Go to |
|---|---|
| New: nothing is installed | [A. New user](#a-new-user-from-scratch) |
| Set up, and want to add a repo | [B. New repo](#b-add-a-repo) |
| Set up, and moving to another Mac | [C. New machine](#c-new-machine-same-team) |

After setup, [`USING.md`](USING.md) is the daily guide. If a step fails, see
*If it breaks* in [`AGENTS.md`](../AGENTS.md#if-it-breaks).

## Before you start

- A Mac with [Homebrew](https://brew.sh) and git access to your repos.
- [Claude Code](https://claude.com/claude-code), signed in for the Claude-specific wizard and workflows.
- Optional: Codex CLI, signed in for interactive Codex sessions or Codex delegation.
- `uv`: run `brew install uv` first. `setup.sh` stops without it.
- Ollama: the Mac app **or** the brew formula, not both. They use the same port.
  With neither, `setup.sh` installs the formula.
- Time and disk for model downloads. `./setup.sh --dry-run` shows which models.
- On a Mac with less than 48GB of RAM: a key for a hosted open-model provider
  (`OSS_API_KEY`). `local-big` is hosted on that tier.

## A. New user, from scratch

Click **Use this template** on GitHub, or use your team's copy. Then:

```sh
git clone <your-copy> ~/workspace/<team>/agent-harness
cd ~/workspace/<team>/agent-harness
brew install uv
```

### Fast path: let Claude Code do it

```sh
claude plugin marketplace add "$PWD"
claude plugin install agent-harness@agent-harness-local
claude
```

In that session, run:

```
/agent-harness:harness-init
```

It checks what is done, asks before it installs or downloads, and does the steps
below. It also reads your repos and drafts the workspace context file. If it
stops, run it again: it continues from the first step that is not done.

### The same steps by hand

```sh
# 1. Keys. Edit the file, then load it.
cp .envrc.template .envrc
$EDITOR .envrc
source .envrc                  # or: direnv allow, if direnv is hooked into your shell

# 2. Dependencies, models for this Mac's RAM, proxy, smoke test.
./setup.sh

# 3. Your team's config. Use the second form if a teammate gave you an answers file.
bin/init
bin/init --answers <answers.yaml>

# 4. Clone the repos, then build the search index.
bin/sync-workspace
bin/local index

# 5. Keep the proxy running after a reboot. Read the note below first.
bin/litellm-agent install

# 6. The slash commands. Once per machine.
claude plugin marketplace add "$PWD"
claude plugin install agent-harness@agent-harness-local

# 7. Check.
bin/local health
bin/dashboard                  # then open the Setup page: http://127.0.0.1:4180/setup
```

> **Step 5 and hosted models.** The launcher reads provider keys from `.envrc`.
> The job uses the default proxy master key unless it inherits `LITELLM_MASTER_KEY`.
> If hosted `local-big` lacks its key, check `var/litellm.log` for the variable name.
> After editing `.envrc`, run `bin/litellm-agent restart`.

Every step is safe to run again. `bin/init` does not replace a file unless you
pass `--force`. If you skipped `harness-init`, write
`config/workspace-context.md` yourself; `bin/init` makes only an outline.

### Done when

- `bin/local health` ends with `harness is healthy`.
- `bin/local search "<something in your code>"` finds the right files.
- Claude Code opened at the **workspace root** (the folder that holds your repos)
  lists the `offload` and `delegate` servers under `/mcp`.

First task: open Claude Code at the workspace root and run
`/agent-harness:fix-issue <number>`.

### Optional: use interactive Codex alongside Claude Code

A normal `bin/init` now also writes workspace-local `.codex/config.toml` and
`.agents/skills/harness-fix-issue/` (explicit-invocation skill and policy). Already initialized? Run:

```sh
bin/init --wire-codex
```

This uses the existing workspace configuration without rewriting it or touching
Claude settings. It never replaces a Codex file you wrote or edited, even with
`--force`. A file `bin/init` wrote and nobody has edited since carries a digest of
its own text; after you move or update the checkout, refresh those (old copies go
to `.bak`) with `bin/init --wire-codex --force`.
If the project has a custom Codex config, manually merge
the two MCP server sections below (replace the path with the actual checkout).
Preserve other settings and avoid duplicate server sections.

```toml
[mcp_servers.offload]
command = "uv"
args = ["run", "--quiet", "--script", "/path/to/harness/mcp/offload-server/server.py"]
env_vars = ["LITELLM_MASTER_KEY"]
tool_timeout_sec = 7200
[mcp_servers.offload.env]
HARNESS_ROOT = "/path/to/harness"

[mcp_servers.delegate]
command = "uv"
args = ["run", "--quiet", "--script", "/path/to/harness/mcp/delegate-server/server.py"]
env_vars = [
  "LITELLM_MASTER_KEY", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
  "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
  "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
  "OTEL_SERVICE_NAME",
]
tool_timeout_sec = 3900
[mcp_servers.delegate.env]
HARNESS_ROOT = "/path/to/harness"
```

If the proxy uses a custom key, export `LITELLM_MASTER_KEY` in the environment
that launches Codex. The `env_vars` entries forward variables by name; Codex
passes the servers nothing else beyond basics like `PATH` and `HOME`. Keep values
out of the TOML file. `ANTHROPIC_API_KEY` is not forwarded: if you set
`delegate: {allow_api_key: true}`, add it to delegate's list yourself.
`tool_timeout_sec` matters too: without it Codex drops a long `delegate` or
`compress_context` call after its default limit. For an existing project
configuration, add these lines under each server before its `.env` table.

Review the generated configuration, then open the configured workspace root
on the same machine as the proxy. Trust the project only if appropriate.
In a fresh interactive session, check that the two harness MCP servers are
available and explicitly invoke `$harness-fix-issue <issue number>`. For a
read-only smoke test first, ask Codex to call `workspace_search` against the
index and verify a returned path before asking it to edit anything.

The new project configuration does **not** set a model, provider, approvals,
sandbox or API key. Use your signed-in frontier Codex model; the MCP servers
do the bounded offload jobs. Do not copy the legacy
`codex/config.toml.template` over your global configuration: it is for
experimental direct proxy text calls, not ordinary interactive Codex agent
use. Local MCP processes on your Mac are not automatically available to a
remote cloud workspace. Test the tool calls on the machine you intend to use.

### Give it to a teammate

Send them `config/answers.yaml` out of band, not through this repo. If you do not
have that file, `bin/init --print-answers > answers.yaml` asks the questions and
writes one. It holds no keys. Each person makes their own `.envrc`.

## B. Add a repo

From any Claude Code session:

```
/agent-harness:add-repo owner/name
```

Or from the harness checkout:

```sh
bin/add-repo owner/name --dry-run    # preview
bin/add-repo owner/name              # register, clone, index
```

Pass `--branch` if pull requests do not go to the GitHub default branch. The
skill finds that branch in the repo's docs.

**Done when** `bin/local search` finds code in the new repo.

### Optional: let it work on issues unattended

This is a separate opt-in, off by default. If org watch is not set up on this
machine, do [*Set it up*](ORG-WATCH.md#set-it-up) first.

> **One machine per repo.** A worker claims an issue with a file lock on its own machine.
> Two machines that watch the same repo can take the same issue, and one can report the
> other's live run as stopped. Agree in your team who runs which repo.
>
> **Keep the daily budget on**, and start with the default limits. Do not copy another
> team's limits. The workers use your own Claude subscription or key. They need macOS.

For each repo:

1. Run `/agent-harness:watch-repo owner/name`. It drafts the files. It does not
   commit them.
2. **Key 1:** an approver reads the files, commits them signed, and merges them
   to the default branch.
3. **Key 2:** an approver runs `bin/org-watch trust --repo <name>` at a terminal.

Do not run `bin/add-repo` for a repo that org watch tracks. Trust registers it.

## C. New machine, same team

`config/` and `var/` are not in git. Copy your `config/answers.yaml` to the new
Mac, then do part A with `bin/init --answers`. If you have a
`config/tier-overrides.yaml` or a written `config/workspace-context.md`, copy
them too, before `bin/init`: it keeps files that exist.

`tier: auto` finds the RAM of the new Mac, so the models change by themselves.

> **Check `workspace_root`.** It must be the folder that you open in Claude Code.
> If it names another folder, the index describes code that you are not editing,
> and nothing gives an error.
