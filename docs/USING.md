# Using the harness day to day

[`README.md`](../README.md) says what this is and how to install it once.
[`AGENTS.md`](../AGENTS.md) says how to stand it up on a new machine and what to do
when it breaks. This file is the missing third one: **it is Tuesday, you sat down,
what do you type.**

Every script takes `--help`, and that help text is the reference. This is the map.

## The three layers

**1. Background — you touch it only when `health` fails.** Ollama and a LiteLLM
proxy on `127.0.0.1:4000`, both LaunchAgents, so they come back at login and after
a crash. They expose three aliases that mean the same thing on every machine:
`local-big` (compress, first-pass review), `local-fast` (drafts, classification),
`local-embed` (semantic search). Nothing routes to them by itself — you invoke
them by name.

**2. Your session — the working directory decides your tools.** Claude Code
resolves skills, commands and `.mcp.json` from the directory you open, and never
from subdirectories. This is not configurable, and it is the single thing most
likely to leave you wondering where a command went.

| Open Claude Code at | Slash commands | Offload / delegate MCP tools |
|---|---|---|
| the workspace root | `/fix-issue`, `/review-pr`, `/delegate`, `/harness-init` | yes |
| `acme-api/` | that repo's own skills, and only those | yes — it has its own `.mcp.json` |
| `acme-web/` | its own skills, which may share names with the other repo's and still differ | **no** — none there yet |

Rule of thumb: **cross-repo work → the workspace root; building or shipping one
repo → that repo's root.** The harness commands and a repo's own skills never
appear together, by design.

Two repos can define the same skill name and mean different things by it. Which
repo you opened decides which policy you get; that is load-bearing, not cosmetic.

**3. Unattended — `bin/issue-watch`.** It runs `<repo>/.claude/dev-loop/poll` on a
launchd interval, in a sane environment, and reports the exit code. That sentence
is the entire seam: the harness supplies the schedule, the repo supplies every
judgement about which issues matter. See [§ The unattended watch](#the-unattended-watch).

## The daily loop

Four commands. Run them from the harness checkout.

```sh
bin/local health                     # is anything actually broken
bin/local index                      # after pulling code
bin/usage-report --days 7 --by-tool  # weekly
bin/issue-watch status --name <w>    # is the unattended loop doing work
```

**`bin/local health`** is the one that matters. It prints tier, proxy, ollama,
credentials, then makes one live call per alias — and **exits non-zero when
something is genuinely broken**, so you can put it in a script. A healthy tail
looks like this:

```
==> live completions
  ok local-big              4.29s  ok
  ok local-fast             2.17s  Ok
  ok local-embed            0.28s  768-dim vector
==> summary
  ok harness is healthy
```

A `warn` about unset `OSS_*` above a clean live-completions block is not a
failure on this tier — `local-big` is local here, and the hosted rung is only a
fallback. The live calls are the real test.

**`bin/local index`** rebuilds the semantic index behind `workspace_search`.
It is incremental; a full build is ~76s for this workspace. **Run it after
pulling code.** Nothing warns you when it is stale — `workspace_search` will
answer confidently about code that has since changed, which is worse than an
error. `--repo NAME` narrows it; `--force` rebuilds from scratch.

**`bin/usage-report`** is how "free and local" stays true. It reports three rungs — the
local offload journal, your Claude Code transcripts, and your Codex rollouts — so no route
is invisible; `--by-repo` breaks Codex out per working directory. The number to watch is
FALLBACK INVOCATIONS:

```
  FALLBACK INVOCATIONS: 0 of 162 calls (0.0%)
    Clean: every call was served by the alias that was asked for.
```

A crashed Ollama, an evicted model, or a tier boundary you crossed by adding a VM
all route `local-big` to the hosted endpoint — and it keeps working, which is the
problem. It shows up here before it shows up on an invoice. `--by-tool` breaks it
down per tool and alias; `--days N` or `--since DATE` sets the window.

## Before you open a PR on the harness itself

```sh
bin/eval --checks-only --strict      # deterministic self-checks, no proxy needed
```

These are `evals/checks.yaml`: no agent, no judge, under a minute. `mcp-replay`
drives both MCP servers through a fixed session against a fake proxy and a fake
`codex`, and fails if a tool, schema, error message or progress line changed.
One of them,
`no-org-names`, fails if a team, org, product or person name appears in a
tracked file's path or content (read from git's index, so a staged name counts).
Under `--strict` a self-check that skips or is disabled also fails. Your own team's names go in
`config/name-denylist.txt` (gitignored, one per line) and are checked too.
`--rev <ref>` runs today's checks against an older tree, which is how a new
check proves it fails without its change.

**Launchd labels were renamed** to `local.agent-harness.litellm` and
`local.agent-harness.watch.<name>`. A machine that installed either agent under
the previous label gets a `warn` from `bin/litellm-agent status` and
`bin/issue-watch list`. Re-run `bin/litellm-agent install`, and `bin/issue-watch
install` per watch **with the same `--name`, `--script` and `--interval`**
(`plutil -p` on the old plist shows them; a different name would leave the old
watch running beside the new one). Install unloads the old job, waits until
launchd confirms it is gone, then deletes its plist; if it will not unload,
install stops and changes nothing.

**The MCP servers run on mcp 2.x** (`mcp>=2.3,<3`). Nothing you call changed:
same tools, same schemas, same messages, checked by `mcp-replay`. The first
session after you pull is a few seconds slower while `uv` resolves the new
SDK. On the classic `initialize` handshake (what every client used with the
old servers) the only differences are display-only: no empty `experimental`
capability, and an empty `serverInfo.version` (mcp 1.x put its own package
version there).

One real difference for **clients on the 2026-07-28 protocol**: the spec makes
log messages a per-request opt-in, so the index-progress lines
`workspace_search` prints while building the index reach such a client only if
it sends `io.modelcontextprotocol/logLevel` (e.g. `info`) in the request's
`_meta`. The result is the same either way; only the progress is silent.
`mcp-modern` pins this.

**Delegation has adapters now.** `delegate` takes `adapter` (`codex` or
`claude`) and `model`, which is a **delegate alias** such as `frontier-default`
(the CLI's own default). A concrete model id is refused, so is a local alias,
so is an alias with no mapping for that adapter -- the error lists the ones that
work. `bin/local delegate-check` shows the configured pair and which alias runs
where; `bin/local health` runs the same check, including that the CLI is new
enough (Claude Code 2.1.259+). Map more aliases per team in
`config/tier-overrides.yaml` under `delegate_models:`. The `claude` adapter
bills your subscription login: it drops `ANTHROPIC_API_KEY` from the child
unless `delegate: {allow_api_key: true}`. It runs `--restricted`, so it edits
but never runs commands -- pick `codex` when the task needs tests run.

**Delegated tasks never touch your checkout.** Each one runs in a fresh git
worktree of the repo at `HEAD`, so you can keep working (dirty tree and all)
and run two delegated tasks on the same repo at once. An edit task's changes
come back on a `delegate/<task-id>` branch, named in the result:

```sh
git diff <base>..delegate/<task-id>                 # review
git switch --detach delegate/<task-id> && <checks>  # test: no hooks ran on it
git merge --ff-only delegate/<task-id>              # take it (or cherry-pick)
git branch -D delegate/<task-id>                    # or drop it
```

No repo hooks run on the harness's checkout or commit, and a fast-forward runs
none either -- run the repo's checks on the branch before you take it. If the
branch cannot be written, the call fails and the edits are saved to
`var/delegate-patches/<task-id>.patch` (`git apply` it). The delegate sees
committed code only -- commit first if it needs your latest change. The worktree is removed however the task ends; if the server was
SIGKILLed, the next start removes it and says so on stderr.

**Delegated tasks can emit OpenTelemetry spans.** Off by default. One key turns
it on:

```yaml
# config/harness.yaml
otel_traces: true
```

Each delegated task (`delegate`, `delegate_reply`) then sends one span, built
from its usage-journal row, as OTLP/HTTP JSON to
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, else `$OTEL_EXPORTER_OTLP_ENDPOINT/v1/traces`,
else `http://127.0.0.1:4318/v1/traces` (headers from `OTEL_EXPORTER_OTLP_HEADERS`).
Set those in the environment the MCP server starts in. Attributes:
`delegate.role` (the optional `role` argument, default the mode),
`delegate.adapter`, `delegate.model_alias` (never the concrete model),
`gen_ai.usage.input_tokens` / `output_tokens`, `delegate.cost_usd` when the CLI
reports it, `delegate.duration_ms`, `delegate.outcome` and, on failure,
`delegate.error_reason` with span status ERROR, and `delegate.task_id`. A
`delegate_reply` follow-up is its own span in the same trace as its task. A
cancelled call is recorded too (`cancelled`).

Export runs on a background thread, so a slow or dead collector never holds up
a task: you get one `warn otel: span export failed` on stderr and an
`otel-export` row in the journal (also when the collector answers 200 but
rejects the span). Redirects are refused, and OTLP headers are only sent over
https or to loopback. The agent CLIs never see the OTLP header variables.
`bin/local delegate-check` (and `--json`) shows whether export is on and where
it sends; `otel_traces: null` or any non-boolean is reported as a problem.

## Choosing a tool

A decision list, not a feature tour.

| You want to | Do this |
|---|---|
| Fix something that touches more than one repo | Workspace root → `/fix-issue <n>`. It searches for blast radius, compresses logs, states a per-repo plan, opens a PR per repo. |
| Drive one repo's issue → PR pipeline, merge a round, cut a release | That repo's root → whichever of its own skills covers it. The harness deliberately knows nothing about those; a skill that merges should take its scope from a human who is present. |
| Read something large before spending frontier tokens on it | `compress_context` (MCP), or `bin/local summarize <file>` from a shell. |
| Ask "where is this handled?" across repos | `workspace_search` (MCP), or `bin/local search <query>`. Needs a fresh index. |
| Write a commit message, PR body, or changelog | `draft` (MCP), or `bin/local draft commit`. Better: install the git hook once per repo and never think about it again — `ln -sf <harness>/claude/hooks/commit-msg-local.sh .git/hooks/prepare-commit-msg`. It prefills from the staged diff and can never fail a commit. |
| Get a first pass over a PR without reading it yourself | Workspace root → `/review-pr <n>`. `local-big` reads; you read the findings. |
| Work two repos at once, or get a second frontier opinion | Workspace root → `/delegate <repo> <task>`. Runs on Codex or Claude Code (`adapter:`; default from `config/harness.yaml` `delegate:`). **Metered** on that CLI's subscription, journaled as `route=frontier` with adapter, model alias and cost. A trivial delegated review measured ~36k input tokens. |

**One honest note.** In the journal's whole life, `compress_context` and `draft`
have **zero MCP invocations** — the work went through `bin/local summarize` and
the commit hook instead. The documented kill rule is two weeks at zero. Either
start reaching for them in sessions or delete them; a tool nobody invokes still
costs context in every prompt that describes it.

## Things that look like success and are not

This section is why the file exists.

- **`bin/local health` reporting `0.00s` is not speed.** It is the 24h LiteLLM
  disk cache replaying an identical probe. Cold `local-big` is ~9s and generates
  around 11 tok/s. Clear it by deleting `var/litellm-cache/`.

- **An unauthenticated health probe returns a 500, not a 401.** `curl
  localhost:4000/health` answers `{"error":{"message":"Internal server error"}}`
  even when the proxy is perfectly healthy — its auth-failure path crashes on
  `ModuleNotFoundError: No module named 'prisma'` (visible in `var/litellm.log`).
  Do not read that as "the proxy is down". Reliable probes:

  ```sh
  curl -s localhost:4000/health/liveliness              # -> "I'm alive!"
  curl -s -H "Authorization: Bearer sk-harness-local" localhost:4000/health
  ```

- **Once `bin/litellm-agent install` has run, the LaunchAgent owns the proxy.**
  `setup.sh --stop` silently becomes a no-op and `--restart` only adopts the pid
  into a pidfile. Use `bin/litellm-agent restart` — that is also how you pick up
  an edited `litellm/profiles/<tier>.yaml`. And `var/litellm.pid` can keep naming
  a dead process, so the file existing proves nothing.

- **A paused watch exits 0 forever.** launchd reports a green job, `bin/issue-watch
  status` with no arguments prints a reassuring `loaded`, and nothing is happening.
  Only `status --name <w>` prints the warning. Ask for the name.

- **`claude -p` with no `USER` in its environment returns `{"is_error":true,
  "result":"Not logged in","total_cost_usd":0}`** — a $0 no-op that is
  indistinguishable from "nothing to do". `issue-watch install` probes for this
  and refuses rather than writing a job that fails every tick. Do not work around
  the refusal.

## The unattended watch

Nothing else documents this for a human, so here is the whole surface.

```sh
bin/issue-watch install --repo <path> [--script .claude/dev-loop/poll] [--interval 1800] [--name <w>]
bin/issue-watch status [--name <w>]     # launchd state, last exit, recent ticks, staleness
bin/issue-watch list                    # every installed watch
bin/issue-watch logs --name <w> [-n 40] # tail that watch's tick log
bin/issue-watch run --repo <path>       # one tick, foreground, now -- the way to debug
bin/issue-watch start|stop|restart --name <w>
bin/issue-watch uninstall (--repo <path> | --name <w>)
```

The watch name defaults to the repo directory name. Minimum interval is 300s.

**Pause and resume** with a sentinel file, not launchd:

```sh
touch  <repo>/.claude/dev-loop/pause     # ticks log "skip: paused" and exit 0
rm     <repo>/.claude/dev-loop/pause     # resumes billed runs on the next tick
```

`install` refuses rather than writing a job that would fail every tick. It checks
the interval floor, that the poll script exists and is executable, that `gh` /
`uv` / `claude` are on PATH — **rejecting a `$TMPDIR` shim for `claude`**, because
that path will not exist when launchd runs — and then probes `gh auth status` and
a real `claude -p` call inside `env -i`. Both failure modes are silent, which is
why they are install-time errors instead of documentation.

`status` warns when the last tick is older than 2× the interval. That is the one
failure that leaves no log line at all.

**A watch can point anywhere**, including a worktree outside `workspace_root`.
Nothing stops you, and nothing warns you: such a repo is not in `config/repos.yaml`
and `bin/local index` has never indexed it, so `workspace_search` cannot see the
code the loop is working on. Check the `repo` line in `status --name <w>` against
`config/harness.yaml` before assuming the two agree.

## Org watch: new repos, onboarded with two keys

Off unless `org_watch.enabled: true` in `config/harness.yaml`. It watches one or
more GitHub owners. A repo **created after** the first run can get an unattended
worker, but only after two people-held keys. Repos that existed at the first run
(the baseline) are never onboarded.

```text
new repo --tick--> quarantine --key 1--> pending --key 2--> trusted --tick--> watch
                   (cloned,              (signed            (trust at   (bin/watch-tick
                    not indexed)          enablement)        a terminal)  runs the poll)
```

**Watch a whole owner, named repos, or both.** `owners` watches every repo an
owner creates after the baseline. `repos` names single repos as `owner/name`.
A named repo is watched even if it existed at the baseline: naming it is the
opt-in. An owner that appears only in `repos` is never listed in full, so the
rest of that org is never looked at. This is the safe choice for an org you
work in but do not run:

```yaml
org_watch:
  enabled: true
  owners: []                          # no whole-org watch
  repos: [acme/acme-api, acme/acme-web]
  approvers: [alice, bob]
```

A named repo that gh cannot see fails the tick loudly; a typo never passes in
silence. A named repo already in `config/repos.yaml` under another folder name
is held as a conflict: org watch never clones a second copy or moves your
checkout. Both keys are still required for every repo.

- **Key 1.** An approver (`org_watch.approvers`) commits `.agent/autonomy.yaml`
  to the default branch in a **signed, verified** commit. The file says whose
  issues, which label, and limits that can only be lower than the harness caps.
  Example: [`examples/acme/org-watch/`](../examples/acme/org-watch/).
  `bin/org-watch scaffold --repo <path>` puts that file and an example
  PR-only poll script on a new branch. It never commits: the signed commit is
  the approver's own.
- **Key 2.** `bin/org-watch trust --repo <name>`, by an approver, at a terminal.
  It shows the trust surface (poll script, hooks, `.claude/`, CI files),
  fingerprints it, and asks for a typed confirmation. A later change to any
  of those files revokes trust.

Both keys are checked again on every tick. Losing either one revokes trust, and
the managed watch is removed on the same tick. An API error suspends the repo;
it does not revoke.

```sh
bin/org-watch discover --dry-run      # what the org holds, and what would happen
bin/org-watch install                 # LaunchAgent: a tick every org_watch.interval
bin/org-watch status                  # state, slots, runs and spend today
bin/org-watch trust --repo <name>     # key 2 (an approver, at a terminal)
bin/org-watch revoke --repo <name>    # take trust away now; needs no terminal
bin/org-watch off                     # STOP: unload every job, kill running workers
bin/org-watch on                      # resume
bin/org-watch uninstall               # remove the agent and every managed watch
```

**`off` is the kill switch.** It writes `var/org-watch/STOP`, which outlives a
reboot. It unloads the org-watch job and every managed watch, and kills each
running worker's process group. Worktrees and checkouts stay for review.

**Every unattended run goes through `bin/watch-tick`.** It refuses to run under
STOP, without trust, while suspended, over a daily cap, or with no free slot.
The worker gets an environment with no tokens or API keys, and a `gh` that
refuses to merge. A run that reports no cost spends the day's budget. Spend is
in `var/org-watch/runs.jsonl`.

**Unprotected default branches.** The safe setup has a branch rule that requires
a reviewed pull request, and `trust` checks for one. Some GitHub plans offer no
branch rules on private repos. For those, `org_watch.allow_unprotected_branches:
true` lets `trust` accept the branch. The branch is then recorded as unprotected,
and every run on it is checked: a new commit on the default branch that no pull
request carries revokes trust. This catches a direct push. It does not prevent
one, so it is weaker than a branch rule.

**Known gap.** Scrubbing the environment does not isolate a worker that runs as
your macOS user: git and gh can still reach your keychain logins. For real
isolation, run workers as a separate macOS user that holds only the worker
credential.

## Where to go next

| Question | File |
|---|---|
| Why is it built this way? Tiers, costs, kill rules | [`README.md`](../README.md) |
| Setting it up on a new machine; something is broken | [`AGENTS.md`](../AGENTS.md) — *Picking up on a new machine*, *If it breaks* |
| What an unattended poll loop costs, and why concurrency is not the win | [`dev-loop-baseline.md`](dev-loop-baseline.md) |
| What a clean two-repo instantiation looks like | [`examples/acme/`](../examples/acme/) |
| Exact flags for any script | `bin/<script> --help` |
