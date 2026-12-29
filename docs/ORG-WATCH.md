# Org watch

Org watch gives a GitHub repo an unattended worker that fixes issues and opens
pull requests. It does this only after two people-held keys. It is off unless
`org_watch.enabled: true` is set in `config/harness.yaml`.

This guide has the parts, the lifecycle of a repo, a setup walkthrough, and
fixes for common failures. Exact flags: `bin/org-watch --help`.

## What it watches

| Setting | Watches | Baseline |
|---|---|---|
| `owners: [acme]` | Every repo the owner **creates after** the first real tick. | Repos that exist at the first tick are recorded and never onboarded. |
| `repos: [acme/api]` | Only the named repos, from any owner. The owner is never listed in full. | Does not apply: naming a repo is the opt-in. |

Use `owners` for an org you run. Use `repos` for an org you work in but do not
run: org watch then reads only the repos you name. You can use both.

Change the `repos` list with `bin/org-watch watch add|remove|list owner/name`.
It checks that gh can see the repo first, and edits `config/harness.yaml` and
`config/answers.yaml` without losing their comments. From any Claude Code
session, `/agent-harness:watch-repo owner/name` does that and also drafts the
repo's files (see the README for the plugin install).

## The parts

Org watch is a few small jobs on one Mac, started by launchd. No part stays in
memory between ticks.

```mermaid
flowchart LR
    LD([launchd]) -- every interval --> TICK["bin/org-watch tick"]
    TICK -- list / view repos,<br/>check both keys --> GH[(GitHub)]
    TICK -- clone new repos --> Q[quarantine dir<br/>not indexed]
    TICK -- trusted: install<br/>untrusted: remove --> W([managed watch<br/>one per trusted repo])
    W -- every worker.interval --> WT["bin/watch-tick"]
    WT -- every gate passes --> POLL["standard worker<br/>or custom repo poll"]
    POLL -- branch + pull request --> GH
    WT -. STOP, untrusted, suspended,<br/>over budget, no slot .-> SKIP[skip + journal]
```

- **`bin/org-watch tick`** decides which repos get a worker. It never runs a
  model.
- **`bin/watch-tick`** is the gate in front of every unattended run. It checks
  the gates, scrubs the environment, starts the selected worker, and records the cost.
- **The standard worker** ships in the harness. The repo selects it in its
  signed enablement file. That file sets which issues it can work on.
- **A custom poll script** belongs to the repo. Use it when the repo needs a
  different work loop.

## The lifecycle of a repo

```mermaid
stateDiagram-v2
    direction LR
    [*] --> baseline: existed at first tick (owners)
    baseline --> [*]: never onboarded
    [*] --> quarantine: new, or named in repos
    quarantine --> pending: cloned outside the workspace
    pending --> trusted: key 1 + key 2
    trusted --> pending: key lost, surface changed, direct push, revoke
    trusted --> suspended: API error in a check
    suspended --> trusted: next good check
    quarantine --> blocked: clone failed 3x, or path conflict
    blocked --> quarantine: unblock
```

| State | Worker runs? | In `repos.yaml` and the index? |
|---|---|---|
| quarantine, pending | No | No |
| trusted | Yes, through `watch-tick` | Yes |
| suspended | No (its watch stays; `watch-tick` refuses) | Yes |
| blocked, conflict | No | No |

Both keys are checked again on **every** tick. Losing either one sends the repo
back to pending, and its watch is removed on the same tick.

## The two keys

```mermaid
sequenceDiagram
    actor A as Approver
    participant R as Repo (GitHub)
    participant T as org-watch tick
    participant K as bin/org-watch trust
    A->>R: signed commit of .agent/autonomy.yaml<br/>on the default branch
    T->>R: read the newest commit of that file
    R-->>T: author, committer, signature, contents
    Note over T: key 1 holds: author is an approver,<br/>committer = author, signature verified
    A->>K: trust --repo NAME (at a terminal)
    K->>R: re-check key 1 and the branch rules
    K-->>A: trust surface: files + fingerprint
    A->>K: types the repo name
    Note over K: key 2 held: fingerprint stored,<br/>repo moved into the workspace
    T->>T: next tick installs the managed watch
```

**Key 1** is in the repo, so it is reviewable and leaves a trace. The enablement
file says whose issues, which label, and limits. Those limits can only be lower
than the harness caps. See [`examples/acme/org-watch/autonomy.yaml`](../examples/acme/org-watch/autonomy.yaml).

**Key 2** is on the machine, and it needs a person at a terminal. It
fingerprints the **trust surface**: the files that tell an agent what to do, or
that run code when a tool runs. A later change to any of them revokes trust.

| Kind | Files |
|---|---|
| Agent instructions | `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md` (any folder), `.claude/`, `.codex/`, `.agent/`, `.mcp.json` |
| Hooks and environment | `.envrc`, `.githooks/`, `.husky/`, `.gitattributes`, `.gitmodules`, `.devcontainer/`, `.vscode/` |
| Build scripts | `Makefile`, `*.mk`, `justfile`, `Taskfile.yml`, `package.json`, `Package.swift`, `project.yml`, `Cargo.toml`, `build.rs`, `pyproject.toml`, `setup.py`, `Brewfile`, `scripts/` |

CI workflow files are **not** in the surface. A worker cannot push a change to
them, and auto-merge leaves such a PR for a person.

## The gates on every run

`bin/watch-tick` checks these in order. The first that fails stops the run and
writes a line to `var/org-watch/runs.jsonl`.

1. No STOP file (`bin/org-watch off`), and org watch is on.
2. The repo is trusted, not suspended, and key 1 still holds.
3. The daily caps are not spent: runs per repo, dollars per repo, dollars for
   all repos together. A run that reports no cost spends the day. So does a cost
   that is not a finite number of 0 or more. An idle run
   (exit 0, cost 0) does not count against the runs cap. If the standard worker
   fails before its agent starts (for example, `gh` cannot connect), it reports
   cost 0. That run still counts against the runs cap. From the agent's launch
   until the agent reports, the cost is unknown.
4. A slot is free (`limits.max_concurrent_ticks`). If not, the run is deferred.
   Slot 0 always passes the load check. For extra slots, set
   `limits.admit_load_per_core` from 0 to 4.0. The default, 0, disables the
   check. If the one-minute load divided by the CPU count exceeds the limit,
   the tick exits 75 with `load too high for an extra slot (load/core X > Y)`.
5. The enablement file on disk matches the trusted commit. For a custom
   script, the poll's folder must match too. Edited, new, and ignored files
   count. The job's own `log/` folder does not count. A difference refuses the
   run. Check out the integration branch, or remove the change.

6. With `org_watch.app` set, a token for this repo can be minted. If not, the
   run is refused (exit 1, journaled). The run acts as the App or not at all.
7. Just before launch, the tick checks the caps again while it holds
   `var/org-watch/budget.lock`, and writes a `started` row. It releases the
   lock before launch. So two ticks (two lanes, or two repos against the global
   cap) cannot both pass on the same remaining budget.

Each `started` row has a repo, a UTC timestamp (`ts`), and a unique `run_id`.
The final `ran` row has the same ID. Until then, the start reserves one run
and one typical run's cost against both dollar caps. An unmatched start expires
at midnight UTC. Status counts completed runs.

On an unprotected branch, the direct-push check comes after the run. Before it,
watch-tick writes a `checking` row with the same ID and the run's cost, in
`runs.jsonl` only. The caps use that cost until the `ran` row is there. If the
cost is unknown, the day's budget counts as spent.

The estimate is the mean of the known costs in the repo's last ten non-idle
runs, across all days. With no known cost in that window, use $1.00. A `ran`
row with `terminated: true` and no cost uses the same estimate. Any other run
with unknown cost spends the day's budget. An idle run (clean exit, zero cost,
no timeout or direct push) uses no run allowance.

With the standard worker, the `ran` row also has `work`: what the run did, in
numbers and fixed words (job, result, reason, agents, tokens, seconds per phase).
It is for reports. The budget never reads it. If the worker leaves no usable
record, the row has no `work` and the tick prints one warning. The words are in
`evals/fixtures/dashboard/CONTRACT.md`.

**No daily budget.** Set `limits.daily_budget: false` to turn off all daily caps:
runs, dollars, and the stop on unknown cost, for all repos. It also turns off
`daily_usd` and `daily_runs` in the repos' enablement files. The default is
`true`. Costs still go to the journal. `max_tries_per_issue`, the slots and the
time limits still apply.

**Claude usage limit.** When the agent stops on the account's usage limit, the
issue keeps its try. The repo's workers start no agent for 30 minutes, then try
again. Each worker says so in its log and in the issue comment.

Then the run gets an environment with no `*_TOKEN`, `*_API_KEY` or `*_SECRET`
variables, a `gh` that refuses `merge`, and a time limit (`worker.timeout`).

### The worker's identity

With `org_watch.app` set, every run acts as the App's bot account
(`<app>[bot]`), for one repo:

| Part | What the run gets |
|---|---|
| Token | Minted for this repo only, with the worker permissions. It is kept in a 0600 file, never in the environment or on a command line. It is refreshed every 40 minutes, and every token is revoked when the run ends. |
| `gh` | The shim reads the token on each call. `GH_CONFIG_DIR` is empty, so `gh` has no login to fall back on. |
| `git` push and fetch | Over HTTPS, with the token from a credential helper that answers for `github.com` only. SSH remotes are rewritten to HTTPS. SSH itself is refused. Your credential helpers (and the system's `osxkeychain`) are switched off. |
| Commits | Authored and committed by the bot. Not signed, because the signing key is yours. An explicit `-S` fails. |
| Pushes | Refused to `main`, `master`, `next`, the trusted branch, the worker base branch and the default branch. Then the repo's own hooks run. |

The run row in `var/org-watch/runs.jsonl` has `identity`: the bot's name, or
`machine-user` when no App is set. Without an App, the run acts as you, and
watch-tick warns on every run. If watch-tick receives SIGTERM during the run,
it stops the worker group and writes a run row with `terminated: true`.
The row includes the duration, the worker exit code (or -15 if unknown),
and the reported cost (or `null` if unknown).

To see the bot's work live, use `bin/local watch-sessions -f`.

The standard worker creates its labels on its first run with an issue to do.
It uses the Issues write permission that it already has.

## The standard worker

The standard worker is `bin/agent-worker` in the harness. Each tick picks the
oldest ready issue from an allowed author. It skips an issue with an open work
PR, a merged work PR, the `agent:needs-human` label, no tries left, or a
`Depends on` issue that is not done. With no issue to work on, it exits with
cost 0.

If the repo uses [build rounds](#build-rounds), an issue also needs a
`Build round` line. Agents then start from the round branch. In the sections on
auto-close, merge conflicts and auto-merge, read "base branch" as the round
branch, and "gate" as `check`.

### Dependencies and auto-close

**Auto-close.** At the start of each tick, the worker looks at the ready issues
it lists. If the `agent/issue-N` PR of an issue is merged into the base branch,
the worker closes the issue as completed. It comments `Done: PR #P merged into
<base>.` and removes `agent:running` and `agent:needs-human`. It keeps
`agent:complete`. GitHub closes `Fixes #N` only on a merge into the default
branch, so this is necessary when the base is another branch. The worker closes
at most 10 issues in one tick. A failed close does not stop the tick. The worker
never takes an issue whose work PR is merged into any branch, even if the close
failed.

**Depends on.** The worker reads the `Depends on` lines in the issue body.
It takes the issue only when each issue on those lines is done:

| `Depends on #D` is... | Done? |
|---|---|
| `agent/issue-D` PR merged into the base branch | Yes |
| With [build rounds](#build-rounds): its PR merged into the active round branch | Yes |
| #D closed as completed | Yes |
| #D open, or its PR merged into another branch | No: the issue waits |
| #D closed as not planned or as a duplicate | No: a person must edit the line |
| #D missing, or `gh` fails | No (fail closed) |

The line takes `#N` refs, separated by commas, spaces or "and". Markdown and a
list dash are allowed (`- **Depends on:** #12, #15`). An empty line, `Depends on
#`, `none` or `-` means no dependencies. Any other text on the line, such as
`owner/repo#N`, a URL or words, stops the issue (fail closed).

With build rounds, an issue can depend on an issue in the same round, or on work
that is in the base branch. It can also depend on an issue in another round, but
then it waits until that round is in the base branch.

A waiting issue uses no try and gets no label. The worker goes on to the next
oldest issue. It comments once on the waiting issue with the reason. It
comments again only when the reason changes. It keeps that record in
`agent-tries.json` under `_waiting`.

**Queued.** Each tick, the worker comments once on each new ready issue that it
did not pick and that has no comment yet. The comment starts with `**Agent
worker** — queued.` It gives the number of issues ahead and the time in UTC. If
the issue waits for a dependency, it names it, and the waiting comment does not
repeat that reason. The worker posts at most 10 of these comments in one tick
and keeps the record under `_queued`. When `watch-tick` skips the worker (daily
limit, busy slot), no comment comes until the next tick that runs.

**More than one worker in a repo.** Each worker runs in a lane
(`HARNESS_WORKER_LANE`, 0 to 7; 0 by default). A lane runs one worker at a
time: lane 0 holds `agent-worker.lock`, lane N holds `agent-worker-laneN.lock`,
in git's common directory. A worker claims its issue with
`agent-claims/issue-N.lock` and holds the claim until it exits. Another lane
skips a claimed issue. After the claim, the worker checks the issue again (open
PR, pushed branch, tries), because another lane may have taken it since the
first look. Only one worker at a time closes issues, repairs labels and posts
the waiting and queued comments (`agent-housekeeping.lock`); the others only
pick. A repair skips an issue whose claim is held. Every write to
`agent-tries.json` re-reads the file under `agent-tries.lock` and replaces it
whole, so two workers never lose each other's counts.

**Lanes.** `limits.max_parallel_workers_per_repo` (1 to 8, default 1) sets the
number of lanes for each repo on the standard worker. A repo can lower it with
`limits.max_parallel_workers` in its enablement file; it cannot raise it. When
the repo does not set the key, the harness value applies, also after you raise
it. Each tick of `bin/org-watch` installs one launchd job per extra lane,
`local.agent-harness.watch.<name>+laneN` (N = 1 to 7), and removes the lanes
above the limit. A lane job is `bin/issue-watch install ... --lane N`: the same
`bin/watch-tick`, with `HARNESS_WORKER_LANE=N` and the log
`.claude/dev-loop/log/launchd.laneN.log`. Each lane tick is a normal tick: it
takes its own slot (`limits.max_concurrent_ticks` stays the ceiling for all
repos), passes the same budget check, and writes its own journal row with
`lane`. A lane above the limit defers and runs nothing. Lanes do not count
against `max_managed_watches`. `bin/org-watch status` shows `lanes 0,1` and one
`RUNNING` entry for each lane that runs.

To remove a lane job stops its run. So a lane of a trusted repo that is above the
limit stays until its run ends; a later tick removes it. A run that starts in the
same second as the removal can still be stopped. If the repo's own watch is missing
and its install fails, its lanes stay as they are, the repo keeps its place under
`max_managed_watches`, and the next tick tries the install again. A repo that is no
longer trusted loses its watch and all lanes at once, also lanes that run.

Every lane polls GitHub, also when it is idle, and an idle poll holds a slot for
some seconds. With many lanes, raise `worker.interval` and set
`max_concurrent_ticks` above the number of workers you want. The App has an
hourly API limit for all repos together. Many workers also finish near the same
time: raise `worker.timeout` so that they can wait for a gate slot.

The worker and watch-tick take `agent-fetch.lock` in git's common directory
before they fetch. After 120 seconds they warn and fetch without the lock.
On a ref lock race they wait two seconds and try again, up to three attempts
in total. Other fetch errors fail on the first attempt.
Set `limits.max_concurrent_gates` from 1 to 8. The default is 1. Standard
workers in all repos share these slots. Only the worker's own gate run takes a
slot. On a new issue the agent can still run the gate to test its fix; those
runs do not take a slot. If the repo sets `worker.check`, the agent runs that
instead of the gate. In a conflict run the agent does not run the gate.
Watch-tick passes the count in `HARNESS_GATE_SLOTS` and the lock directory in
`HARNESS_GATE_SLOTS_DIR` (`var/gate-slots` under the harness root). Manual
runs without these variables skip the semaphore.

When all gate slots are busy, the status shows `waiting for a gate slot`.
The worker tries once at once, then every five seconds while at least five
minutes of gate time is left (after five minutes for final reporting). With a
slot, the gate gets the time that is left. The gate of a build round waits only while a
full gate run (30 minutes) still fits: a later tick can start it again at no cost. With no slot in time, it reports
`no gate slot free in time`, does not push, and rolls back the try. The agent
cost still counts.
The cost file and the tick's `ran` row include `gate_wait_s`, the wait in
seconds. Custom scripts can omit this field.

Set `org_watch.worker.shared_build_cache` to `true` to reuse Cargo build output.
It defaults to `false` because a run can leave build output that a later run uses.
When enabled, watch-tick creates `var/build-cache/<repo>/lane-<N>` under the
harness root and passes its path in `HARNESS_BUILD_CACHE_DIR`. If the worktree
has a top-level `Cargo.toml`, the worker links `<worktree>/target` to that path.
So tools that read files from `target/` find the new build. Git must ignore the
link: use `/target` or `target` in `.gitignore`. The pattern `target/` matches
only a directory, not a link. If git does not ignore the link, the worker removes
it. `CARGO_TARGET_DIR` always names the cache path. To clear a lane's cache, delete its
directory while the lane is idle. If watch-tick cannot create the directory, it
skips the run and records the error.

### Merge conflicts

A worker PR can conflict with the base branch after other PRs merge. By default
it then waits for a person. Set `org_watch.worker.resolve_conflicts` to `true`
to let the standard worker resolve it. The setting applies to all repos.

There is no label for this state: the worker reads `mergeable` from GitHub on
each tick. It takes a PR when all of these are true:

- the head is `agent/issue-N` in the same repo, and the base is the worker's
  base branch
- the PR is open, not a draft, and GitHub says `CONFLICTING`
- issue N is still a ready issue from an allowed author, without
  `agent:needs-human`
- a trial merge on this machine conflicts too (GitHub's answer can be old)

A PR in conflict goes before new issues. The worker merges the base into the PR
branch in a temporary worktree. The agent resolves the conflicts and commits.
It gets the same tools as for an issue, plus `git rm`, but not the gate. Before
the gate, the worker checks that the result contains both sides and has no
conflict markers. Then the worker runs the gate. If the gate is red, a second
agent gets the end of its output and one chance to fix the merge, and the worker
runs the gate once more. If that agent changes nothing, the gate does not run again:
`agent:needs-human` at once. No gate slot is held while an agent works. The cost of
the run is the sum of both agents. The gate must pass. Then the worker pushes to the same PR, posts the `gate`
status, and comments on the PR with the files and the agent's summary. It never
forces a push. It merges the PR only when [auto-merge](#auto-merge) is on.

**Review the new commit.** The merge is new code. `merge-on-approval.yml` counts
only an approval of the latest commit, so an old approval does not merge it.

| Result | What happens |
|---|---|
| The agent does not commit the merge, or changes the gate | `agent:needs-human` at once |
| Gate fails twice or times out, a side or a marker problem, agent error, timeout | Another try, up to `max_tries_per_issue` |
| Someone pushes to the PR or closes it during the run, or no gate slot is free | Nothing is pushed. No try is used. The agent cost counts. |

Conflict tries have their own count (`_conflicts` in `agent-tries.json`). A
resolved PR starts again at zero. To hold a PR, add `agent:needs-human` to its
**issue**. Remove it for one more try.

Limits: a PR that merges cleanly but breaks the tests of the base is not found.
When many open PRs change the same files, each merge can put the others in
conflict again, and each fix is a paid run. The daily limits apply.

### Auto-merge

By default a person merges every worker PR. To let the worker merge its green
PRs in some repos, name them:

```yaml
org_watch:
  worker:
    auto_merge: [acme/app]   # default: []
```

The harness code merges, never the agent: the agent's `gh` still refuses. It
needs the App and a `gate`. It merges into the worker's base branch only.

**Green means:** the exact commit passed the gate with the current base merged
in. One lock for each repo lets one merge run at a time.

1. After the worker opens a PR, it merges the PR if the base did not move.
2. If the base moved, or a merge did not work, a later tick takes the PR before
   other work. It merges the base in, runs the gate again, pushes and merges.
   This uses a lane and a gate slot, but no agent and no tokens.
3. A PR in conflict goes to the conflict resolver (`resolve_conflicts`). After
   the resolver's gate passes, the worker merges it.

The worker merges only a commit that it pushed and gated with auto-merge on.
PRs from before that, and PRs with a person's commits, wait for a person.

| A person merges when | What the worker does |
|---|---|
| The PR changes the trust surface (key 2) or `.github/` | Adds `agent:needs-human` to the PR and comments once |
| The PR is a draft, a reviewer requested changes, or the PR or its issue has `agent:needs-human` | Leaves it. It continues when you remove the hold. |
| The gate fails with the base merged in, but passes on the base alone | Comments, and adds `agent:needs-human` to the issue. Remove the label to try again. |
| Three merge runs fail | The same |

**To tell people**, set `org_watch.worker.notify: [login]`. The comment on a PR that changes
the trust surface then mentions each login. If GitHub does not take the label or the comment,
the next tick tries again. It looks at the comments first, so that nobody is told two times. If you
remove the label, the worker does not add it again, and the PR still waits for a person. This is also
so for a round's own PR. If you close that one, the worker opens a new PR for the round.

**If the base fails its own gate**, auto-merge stops until the base moves, and
the worker comments on the PR. A PR that passed on that same commit still merges,
because it can be the fix. New issues still run.

Each merge is in the tick's `ran` row: `merged: {pr, sha, head, base}`. To undo
one, revert the merge commit. To stop auto-merge, remove the repo from the list;
the next tick reads it. A run that is active keeps its old setting.

Limits: the gate is the only test. The worker waits for GitHub checks only when the
base branch [requires them](#required-checks). A PR can weaken the tests that judge it. A
person can merge another PR in the seconds during a merge; the worker then
comments that the combination was not tested.

### Build rounds

By default the gate runs for every worker PR. When the gate is slow, tests take
most of the worker time. In a **build round**, worker PRs merge into a round
branch with no test run. The full gate runs once, on the whole round. Then the
round merges into the base branch. The harness does not merge a round with a red
gate.

A repo turns this on with `rounds: required` in its enablement file. It needs
`kind: standard`, `check` and `gate`. It also needs [auto-merge](#auto-merge) on
for the repo, because the harness code does the merges.

```yaml
worker:
  kind: standard
  base_branch: next
  gate: scripts/gate.sh     # the full tests, once for each round
  check: scripts/check.sh   # a fast compile check, for each PR
  rounds: required
```

Each issue names its round on one line: `Build round: rate-limits`. A name has
`a-z`, `0-9` and `-`, and at most 40 characters. The branch is `round/<name>`.
If the line is missing or the name is bad, the worker comments once and the
issue waits.

1. `org_watch.worker.max_active_rounds` rounds can be active in each repo (default
   1): those with merged PRs, then those of the oldest issues that can start.
   Each active round takes work and has its own gate. A round whose PR has `agent:needs-human` is not active, and the next one goes on.
   A round with merged PRs stays active until it is in the base branch. If the
   branch does not exist, the worker makes it from the base branch.
2. Agents start from the round branch, and their PRs target it.
3. Before a PR merges into the round, the harness runs `check`, not the gate.
   Code that does not compile would stop all the other agents.
4. When the PR merges into the round, the worker closes the issue.
5. When the round is due, no new issue starts in it. Agents that run finish and merge
   first, so a round can be a little larger than `round_size`.
6. The worker merges the base branch into the round and runs the gate. If the
   base moves during the gate, for example because another round landed, it does
   this step again. So rounds land one at a time, each tested with the ones before
   it. More active rounds mean more gate runs and more conflicts between rounds.
7. The round goes to the base branch in its own PR, `round/<name>` to the base.
   The worker opens this PR only when the gate is green, or when a person must
   act: GitHub shows an open PR as ready to merge, also while the gate runs. If
   the PR is there from an earlier run, it has the label `agent:testing` during
   the gate. Do not merge it then. If a person merges the round, closes its PR or
   deletes its branch, the worker sees it in about a minute, stops the gate and
   frees the gate slot.
   After a green gate the worker merges the PR and deletes the round branch. It
   keeps the branch while an open PR targets it. If
   issues with that name are left, the same name starts again from the new base.

**When the gate runs.** The round is due at the first of these. The settings are
in `config/harness.yaml`, under `org_watch.worker`:

| Trigger | Setting | Default |
|---|---|---|
| PRs merged into the round | `round_size` | 8 |
| Changed lines in the round (added + deleted) | `round_lines` | 5000 |
| Hours since the first PR merged into the round | `round_hours` | 4 |
| Nothing can start, nothing runs, and at least 1 PR is merged | none | Always on |

`0` turns off one of the first three. With no merged PR there is no clock and no
gate run. These settings need no signed commit. The values come from git, so a
restart does not lose them. The worker looks at them on each tick.

**Example.** In `acme/app`, issues #41, #42 and #43 have the line
`Build round: rate-limits`. #43 also has `Depends on #41`.

1. The worker makes `round/rate-limits` from `next`. Two lanes take #41 and #42.
2. The PR for #41 passes `check` and merges into the round. #41 closes, and #43
   can start. The PRs for #42 and #43 merge in the same way.
3. No issue is left and nothing runs, so the round is due with 3 PRs. The worker
   merges `next` in and runs the gate once.
4. The gate is green. The round merges into `next`, and its branch is deleted.

**A PR that only a person may merge.** A worker PR into a round that changes the trust surface or
`.github/` waits for a person ([auto-merge](#auto-merge)). While it is open, its round does not start
its gate and does not land, also when the round is due or old. So the work does not miss its round.

- Each tick looks at the files of the open worker PRs into the rounds. This includes a draft, and a PR
  that was open before this rule. The label does not decide: if you remove it, the round still waits.
- To let the round go on, merge the PR, or close it to land the round without it. There is no time limit.
  The comment on the PR says this and mentions `notify`. `bin/org-watch status` shows each such PR.
- The other issues of the round go on, also above `round_size`. When none is left that can run, the round
  uses no place of `max_active_rounds`. The other rounds land.
- With `resolve_conflicts`, an agent still resolves a conflict in such a PR. A person merges it. While
  that work can run, the round can use a place.
- The worker reads the list of open PRs again before the gate and before the merge. If GitHub does not
  answer, or the list is not complete (5000 open PRs or more), nothing lands and a later tick looks again.
  If the files of one PR cannot be read for an hour, the worker asks a person on that PR.
- Limit: if a person opens or reopens such a PR in the seconds between the last look and the merge, the
  round can land without it. The worker opens no PR into a round and pushes to none in that time. GitHub
  can also show a new PR or a push some seconds late in its list.

**Red round.** If the gate fails, one fix agent gets the log and the history of
the round. Then the gate runs again. If the agent changes nothing (it found a flaky
test, for example), the gate does not run again on the same code: a person must act at
once. Remove the label to run it once more as it is. If the base branch moved during the red
gate, the base can be the cause: the worker does not count that gate and starts
no fix agent. The next run tests on the new base. This is free once for each
counted red gate. After 3 counted red gates, the worker adds
`agent:needs-human` to the round PR and comments there. The base branch does not
get the round. The round stays as it is, and the other rounds go on from the base
branch. The issues of the stopped round wait. An issue in another round that
depends on work in it waits too, also when that issue is closed.
`bin/org-watch status` shows the round. To make GitHub tell a person, set
`org_watch.worker.notify: [login]`: the comment then mentions each login.
Remove the label to let the
worker try again, or merge the PR yourself. The same stop occurs when the base
branch does not merge cleanly into the round, and when three pushes or merges of
the round are refused.

**Gate timeout.** A gate that is stopped at its time limit gave no result. It is an
infrastructure error, not a red gate: no fix agent starts, and it uses none of the 3
red tries. A later tick runs the gate again. After 3 such gates the worker adds
`agent:needs-human` and comments, as for a red round. Do not merge the PR by hand
then: nothing tested it. Find out why the gate is slow or hangs, then remove the label.

**Land rounds together.** By default each round has its own gate and lands alone. When the
gate is slow, let all complete rounds share one gate. Set the hours between two landings in
`config/harness.yaml`. The default is 0: off. It applies to each repo with rounds on.

```yaml
org_watch:
  worker:
    land_hours: 4
```

1. A landing starts when that time has passed since the last one started, and at least one
   round is due (the table above). The first one starts at once. Other rounds wait for the
   next landing. A due round with no work left does not use a place of `max_active_rounds`.
2. The worker merges the due rounds onto the base branch, oldest first, in its own worktree.
   One full gate runs on the result. It uses the rounds as they are now. Work goes on in all
   rounds during the gate, and what merges later is in the next landing.
3. When the gate is green, one PR from `landing/<number>` brings all the rounds into the base
   branch. **The merged commit always has a tree that passed the full gate.** Then the worker
   deletes the branches of the landed rounds. A round with newer work, a running agent or an
   open PR into it keeps its branch.
4. If the base branch moves during the gate, the worker combines again. The same files need no
   new gate. If the files differ, it stops the gate and starts a new one.

| Problem | What the worker does |
|---|---|
| The gate is red | It runs the gate without one round, the newest first, for at most 3 rounds. When that is green, the round that was left out is the cause. The others land. |
| No single round is the cause | It runs the gate on the base branch alone. If that is green, the next landing starts at once with half of the rounds. |
| The base branch is red by itself | No round is blamed. The worker opens an alert issue. |
| A round is the cause | A fix agent gets the log. It pushes to the round after `check`, and the round joins the next landing. The third time, the round PR gets `agent:needs-human`. |
| Two rounds conflict | The older one lands. The other then conflicts with the base branch. |
| A due round conflicts with the base branch | With `resolve_conflicts`, an agent merges the base branch into the round. Without it, or after 3 tries, a person must act. |
| A gate times out | A later tick runs it again. After 3 times on the same files the worker opens an alert issue. |
| The base branch moves all the time, or GitHub refuses the merge 3 times | An alert issue. |
| A step of the landing fails, for example a refused push | The landing pauses for 10 minutes and the lanes do other work. After 3 failures in a row the worker opens an alert issue. |
| The worker cannot look for a landing | The lanes do other work and look again. After 3 failures in a row, at least 10 minutes apart, the worker opens an alert issue. |
| A PR that only a person may merge is open into a round | That round is not in the landing. If the PR opens, or a person merges it, during the gate, the round is taken out, and the others need one more gate. A merge of the base branch into the round that brings such a file does the same. It can join the next landing. |
| A round changes the trust surface, `.github/` or the gate script | It does not land with others. It has its own gate and PR, as without this setting. |

One landing runs at most 5 full gates, plus those that time out. The worker does not run the gate again on
files that were red, unless a person closes the alert issue or removes the label.

When the fix agent of a blamed round changes nothing, the worker does not ask a person at once,
as it does without this setting. The round can be good: a flaky test can be red with it and
green without it. The other work goes on, so one more landing costs little. The third blame
asks a person.

**The alert issue** has the title "Build rounds do not land", with no ready label. It mentions the logins in
`notify`. No landing starts while it is open. Close it to let the worker try again. The
worker closes it when the base branch moves.

To keep a round out of the landings, add `agent:needs-human` to its PR to the base branch. A
draft PR and requested changes do the same. If you delete the round's branch, the worker does not make it again
from a repair.
To stop one landing, stop the worker: the next run goes on with the same rounds. If you set
`land_hours` to 0, look for an open PR from a `landing/` branch and close it.

#### Required checks

The base branch can require GitHub status checks, in a ruleset or in classic
branch protection. The worker then opens the round's PR after its own gate and
does not merge it at once. That run waits up to 15 minutes for the checks of that exact
commit, inside `worker.timeout`, and merges the round when they are green. If they still
run, it ends as `checks_pending` and uses no try. Each later tick looks again and
merges the round, without a new gate run.

- While the checks run, later ticks do work of other rounds, but start no gate.
- If the base moves, the worker merges it in and runs the gate again. The checks
  then run on the new commit. This has no upper limit: with a base that moves all the time, a
  round or an issue's PR can wait for ever. Only a landing stops, with an alert issue.
- If the checks are green and GitHub still refuses the merge with HTTP 405, another rule can be the
  reason, for example a required review. That uses no try either, and a person is asked after 60 minutes.
  Until then, the look after a refusal lets other work go first: the worker tries that merge again only
  if there is no other work, or if the checks changed. The look after that one tries the merge first.
- The wait holds neither the lock of the base branch nor that of the PRs into rounds: other lanes
  still open PRs into rounds. But it holds its run slot, as a gate does. With one slot
  (`max_concurrent_ticks`), no other run of any repo starts for up to 15 minutes. If a
  protected PR into the round opens in that time, the round waits for it, also when its
  checks are green. The 60 minutes below start again when a person has decided.
- A required check that fails sends the round to a person at once. After 60 minutes,
  so does one that never started or has not ended. The comment names the check. Run it
  again on GitHub, or push a fix to the round branch, then remove `agent:needs-human`. A
  cancelled check counts as failed, unless a newer run has its name.
- If a person closes the PR during the wait, the worker does not merge the round. It
  opens a new PR with `agent:needs-human`. If a person closes that one too, the same occurs again:
  only a person who removes the label lets the round land. To drop the round, delete its branch.
- If a person merges the PR during the wait with a squash, a rebase or into another branch, the base does not
  contain the commits of the round, and the worker cannot tell what landed. It merges nothing and
  opens a new PR with `agent:needs-human`. The comment there has the commands that record the round as
  landed, as for a landing below. If you only remove the label, the round lands again, also when
  somebody reverted its work.

With `land_hours`, the PR of the landing waits in the same way, and these points differ:

- While its checks run, the lanes do other work, and no new landing and no other gate starts.
- If the base moves, or a round is taken out, the landing makes a new PR. It needs a new full
  gate only when the files differ. That gate starts only when the run has the time for all of it.
- A failed or late check, or a landing PR that a person closed, opens the alert issue. No round
  is blamed. After a failed or late check the landing PR stays open: run the check again there and
  merge it with a merge commit, or close the alert issue. Then the worker makes a new PR, and its
  checks run from the start.
- If a person closed the landing PR during the wait, a base that moves does not close the alert issue.
  Only a person does. But after the alert for a failed or late check, a base that moves closes the issue
  and the rounds land again, also when a person closed that PR later.
- A person can merge the landing PR, but only with a merge commit. After a squash, a rebase or a merge into
  another branch, the base does not contain the commits of the rounds, and the worker cannot tell what landed.
  It merges nothing and opens the alert issue, which only a person closes. The issue has the commands that
  record the rounds as landed: a merge with `-s ours`, which keeps the files of the base as they are. Its PR
  must show no changed files. No repair of a round starts while that issue is open. If you close the issue
  without the commands, the rounds land again, also when somebody reverted their work.

Without rounds, the PR of an issue waits too. The run that opens it does not stay: a later tick
merges it. While its checks run, no other PR merges into the base branch, and new issues still
start. A failed or late check adds `agent:needs-human` to the issue.

Give the App **Checks read**, and **Commit statuses** if a required name is a commit
status. Without them the worker cannot see a failed check. It then tries the merge, and GitHub
decides. After a refusal other work goes first in each second look, as above. A failed check
reaches a person only after 60 minutes. The same applies while GitHub does not answer one of the two
reads of the rules (rulesets and classic protection): the worker then does not trust the other one alone.
Update every Mac that runs workers first: an older `bin/org-watch app check` refuses an App
with Checks read.

Do not put the App in the bypass list of the ruleset. When the worker cannot read the checks, it leaves
the decision to GitHub, and GitHub lets an App with a bypass merge with no check.

Give each required check a name that no other job has, and bind it to its App (for
GitHub Actions, `integration_id` 15368). Do not require the name `gate`: the worker
posts a commit status with that name before GitHub Actions starts. Do not require a
check from a workflow with a `paths` filter: when it is skipped, it never reports.

**When a person must act.**

- An issue with `agent:needs-human` does not hold its round. It goes into a later
  run of the same round name.
- A `round/` branch with no worker PR in it belongs to a person. The worker does
  not merge or delete it.
- A PR that changes the trust surface or `.github/` needs a person, both into the
  round and from the round into the base branch. Until the first is done, the round
  does not land.

**Turn it on**, in this order:

1. Make sure that auto-merge is on for the repo, and that the `check` script is
   on the base branch.
2. Let the open worker PRs into the base branch finish.
3. Add a `Build round:` line to each open issue with the ready label.
4. As an approver, set `check` and `rounds: required` in the enablement file, in
   a signed commit on the default branch. This changes the trust surface: run
   `bin/org-watch trust --repo NAME` again if the repo is no longer trusted.

### What the issue shows

| Label | Colour | Meaning |
|---|---|---|
| `agent:running` | Yellow (`fbca04`) | A worker is on this issue now. |
| `agent:complete` | Green (`0e8a16`) | The worker opened a PR. It stays while the worker resolves conflicts in that PR. |
| `agent:needs-human` | Red (`d93f0b`) | The worker stopped. A person must act. |
| `agent:testing` | Yellow (`fbca04`) | Only on the PR of a build round: its full gate runs now. Do not merge it. |

The worker retries a failed final label edit up to twice. If `agent:running` stays
after the claim is released, the next tick checks the PR. An open or merged PR
from the issue branch in the same repo into the configured base shows the run
finished. The worker replaces `agent:running` with `agent:complete` and keeps
any `agent:needs-human` label. If the lookup fails, repair waits for another tick.
If there is no matching PR, or a conflict run is still recorded, the worker
reports the stopped run. It adds `agent:needs-human` if no tries remain.

Each try has one status comment. The worker edits that comment in place.
It shows these phases: started, agent working, agent finished, gate, and end.
The gate phase appears only when a gate is set. The end shows the PR or the
reason for the stop.

While the agent works, a heartbeat checks progress every 5 minutes.
It updates the comment when the counts change. With no change, it updates the
elapsed time every 15 minutes. The status comment never quotes file paths or
agent text.

A person can add `agent:needs-human` to hold an issue. The worker skips it.
Remove that label to release the issue. After the last try, removing the label
gives the issue one more try.

**To help an agent that got stuck:** reply on the issue with more information,
then remove `agent:needs-human`. In that order: the removal is the only signal
to start, and a comment alone never starts a run. See
[Issue comments](#issue-comments).

Some stops do not use up the tries first: they add `agent:needs-human` at once,
because a retry without new information gives the same result. These are: no
new commit (the agent could not or would not do the issue), a red gate for which
the fix agent changed nothing, a change to the gate, and a gate that changes the tree. An agent error, a failed gate or a
timeout gets another try.

### Issue comments

At the start of a run, the worker reads the comments on the issue and puts them
in the agent's prompt. It does this for a new issue and for a conflict in its PR.

| Comment | In the prompt |
|---|---|
| From a person with write access | Yes, marked as newer guidance than the issue body. |
| The worker's last failure report | Yes, marked as output, not as instructions. |
| From a person without write access, or another bot | No. Only a count. |
| Write access could not be confirmed | No. A count, and the reason on stderr. |
| The worker's status, queued and waiting comments | No. |

- The worker asks GitHub for the role each author has now (admin, maintain or
  write). It does not use `author_association`: `MEMBER` means only a member of
  the organization. The check needs only Metadata read, which every App has.
- Limits: 8,000 characters for one comment, 24,000 for all, and 20 authors
  checked. The newest stay. The prompt says what was cut or left out.
- The status comment shows how many comments the agent got and how many were
  left out.
- If the worker cannot read the comments, the agent does not start. The run
  fails with a message on stderr, uses no try and costs 0. A later tick tries again.
- A running agent does not see new comments. Comments on the PR are not read.
- The prompt tells the agent not to run `gh issue view --comments`. This is
  guidance, not a block: the agent's tool rules still allow the command.

### How the worker runs

The worker creates its own worktree in a temporary folder outside the checkout.
Claude edits and commits there. It does not switch the user's checkout. The
base branch's project config has not had key-2 review. The worker does not load
it: Claude gets `--setting-sources user --strict-mcp-config`. This also keeps the
repo's `AGENTS.md`, `CLAUDE.md` and skills out of the agent's context. So the
prompt tells the agent to read the `AGENTS.md` (or `CLAUDE.md`) in the root and
in each folder it changes. It cannot use the repo's skills. The worker never
loads the `delegate` tool or any other MCP server. Work that needs another model
runs in an interactive session.

The agent and gate share the tick's deadline. The worker keeps five minutes for
the push, PR, and final report. If a gate is set, it also holds back 15 minutes
from the agent. The gate can use time the agent leaves over. The agent runs for
at most 90 minutes and the gate for at most 30. The default `worker.timeout` (1 h)
gives the agent less: set 10800 for the full time and a wait for a gate slot. If fewer than five minutes remain for the agent, the worker
does not start it: it comments and adds `agent:needs-human`, with no try used.

On macOS the worker's gate runs at normal CPU priority. Agents (with each gate or
build that they start), `check` runs and a repo's own poll script run lower, through
`taskpolicy -c utility`. For this, the launchd job of a managed watch has
`ProcessType` `Interactive`: with no `ProcessType`, macOS runs the job and all its
children at the lower priority, and no child can raise itself. A watch that was
installed before this change must be installed again. Without `taskpolicy` (Linux),
all of them run at the same priority.

A gate run that the agent starts on a new issue has the same 30-minute limit.
The worker finds the gate among the agent's processes and stops its whole process
group, so no build or test process stays. The agent then continues and sees that
the gate was stopped.

When a full gate is not green (red, timed out or stopped), the worker keeps its logs in
`var/gate-logs/<time>-<job>-<pid>-<n>/` under the harness root: `output.log`, and the end
of the newest `*.log` files that the gate wrote in the worktree. The `ran` row in
`var/org-watch/runs.jsonl` names the folder in `work.gate_logs`, and so does the report
on GitHub. It keeps the last 30 folders, with at most 8 files of 1 MB in each. A
`check` has no such folder: its report shows the end of its output.

The worker resets the worktree to HEAD and removes all uncommitted files before
the gate runs. The gate runs PR code, like CI. Its environment has no App token
or token file path, and git has no credential helper. It still runs as the same macOS
user, so the token file is still readable. This is a known limit.

If the gate passes, the worker pushes the checked commit to `agent/issue-N`
and opens a PR against the base branch. A gate that changes the tree or HEAD
stops the push. With no gate, the worker pushes after Claude commits. With no
new commit, a failed gate, or a gate timeout, it comments on the issue and stops.
It merges only with [auto-merge](#auto-merge). It removes its worktree when the run ends.

When the gate passes, the worker also posts the commit status `gate` (state
`success`) on the commit it pushed. It posts it before it opens the PR. For this,
the App needs Commit statuses read and write (see [Set it up](#set-it-up)).
Without that permission, the worker still opens the PR. It writes the reason to
stderr and to the status comment. With no gate, it posts no status.

A repo can use that status to merge a worker PR when a person approves it.
[`examples/acme/org-watch/merge-on-approval.yml`](../examples/acme/org-watch/merge-on-approval.yml)
is an example workflow. It merges only when the latest `gate` status on the head
commit is green and the worker bot posted it. It runs no tests, so it uses
almost no CI time. A person's later push has no worker status, so it does not merge.

If a push succeeds but PR creation fails, the next tick creates the PR for that
branch. It does not run the agent or count a new try. It reports cost 0.
If that branch already had a PR that a person closed, the worker skips the
issue. A person deletes the branch to let the worker try again.

Set these keys in the signed enablement file:

| Key under `worker` | Meaning | Default |
|---|---|---|
| `kind` | `standard` uses the harness worker. `script` uses the repo poll. | No `worker` block means `script`. A block must name its kind. |
| `base_branch` | Branch to start from and target with the PR. Standard only. | The trusted branch. |
| `gate` | Repo-relative executable that must exit 0 before push. With `rounds`, it runs once for each round instead. Standard only. | No gate. |
| `check` | Repo-relative script for a fast compile check. The agent runs it instead of the gate. `<check> <test name>` can also run one test; this is optional for the script. Standard only. | No check: the agent can run the gate. |
| `rounds` | `required` turns on [build rounds](#build-rounds). Needs `kind: standard`, `check` and `gate`. | Off. |

For example:

```yaml
worker:
  kind: standard
  base_branch: next
  gate: scripts/gate.sh
```

With `check` and no `rounds`, the worker still runs the gate before each push.

To move from a custom poll, set `worker.kind: standard` in the enablement file.
Set the base and gate if needed. Delete the poll. An approver must commit the
change with a verified signature. Merge it to the default branch, then run
`bin/org-watch trust --repo NAME` again at a terminal. Both keys still apply.

A harness change now changes what every standard repo runs. Review harness PRs
with that in mind. The repo's trust fingerprint does not cover harness code.

### Writing issues for the worker

One issue gives one goal, one branch and one PR. The agent reads only its own
issue and the [comments](#issue-comments) of people with write access. It has file tools, git commit and the gate
(or `check`, if the repo sets it). It has no MCP servers, no
other models and no network tools. One `worker.timeout` (default 1 h) covers the
agent and the gate together. An issue that asks for several PRs, a plan, or
another tool stops with `agent:needs-human`.

`bin/org-watch scaffold` also writes `CONTRIBUTING.md`, the guide for
engineers: one goal per issue, `/plan-issues`, who may post, and the labels.
GitHub links it from the new-issue page. If the repo already has a
CONTRIBUTING file (root, `.github/` or `docs/`), scaffold keeps it and warns
when it does not mention the worker. It and the issue template are not trust surface.

For a single goal, choose **Agent task** when opening a GitHub issue. The
template uses the same body as `/plan-issues` and leaves the issue unlabeled.

To break a large ask into issues that fit, run `/plan-issues <ask or issue
number>` in the repo. `bin/org-watch scaffold` writes that skill to
`.claude/skills/plan-issues/SKILL.md`; each repo can tune its copy. The skill:

- rewrites the ask as outcomes that can be checked. It does not copy the source
  text, because a posted issue is an instruction to an agent;
- shows every title and body in full, and posts nothing before approval;
- posts as the user, and only drafts if that login is not in `issue_authors`
  or the repo does not use the standard worker with a gate;
- removes the label from the source issue first, creates all children without
  the label, then labels all of them.

You can label a whole plan at once. Put `Depends on #N` in each issue that needs
the code of another issue. The worker waits until each of those issues is done:
its `agent/issue-N` PR is merged into the base branch, or a person closed it as
completed. `agent:complete` means only that a PR is open. After a merge into the
base branch, the worker closes the issue. See
[Dependencies and auto-close](#dependencies-and-auto-close) for the rules and
the fail-closed cases.

If the repo sets `rounds: required`, each issue also needs the line
`Build round: <name>`. Use one round for one plan. See [Build rounds](#build-rounds).

The skill file is in the trust surface (`.claude/*`). Adding it to a trusted
repo revokes trust at the next tick after the merge. Run `trust` again then.

## Set it up

1. **Configure** `config/harness.yaml`:

   ```yaml
   org_watch:
     enabled: true
     owners: [acme]                 # or [] and use repos
     repos: []                      # e.g. [acme/api]
     approvers: [alice, bob]        # GitHub logins
     credential: github_app
   ```

   On a plan with no branch rules for private repos, also set
   `allow_unprotected_branches: true` (see [Limits](#limits)).

2. **The workers' GitHub App.** Workers get their own identity, never yours.
   On GitHub, an org owner creates an App in the org:

   - No webhook. Repository permissions: Contents, Pull requests and Issues
     **read and write**. Commit statuses **read and write** is optional: the
     worker posts its `gate` result with it. Checks **read** is optional: the worker
     reads [required checks](#required-checks) with it. Nothing else (Metadata read
     comes with them).
   - Install it on **selected repositories**: the ones org watch runs.
   - Generate a private key and download it.

   Then, on each Mac that runs workers:

   ```sh
   bin/org-watch app setup --app-id <id> --key ~/Downloads/<app>.private-key.pem
   ```

   This stores the key in the macOS keychain, finds the installation, writes
   `org_watch.app` to `config/harness.yaml` and `config/answers.yaml`, and runs
   `bin/org-watch app check`. Delete the downloaded key after. `check` refuses
   an App with any other permission, one installed on all repositories or on an
   owner org watch does not watch, and a worker repo the App is not installed
   on. For each worker repo it mints a token for that repo only, then revokes it.

3. **Preview.** This writes nothing:

   ```sh
   bin/org-watch discover --dry-run
   ```

   With `owners`, every repo that exists now shows `baseline`. Named repos
   show `candidate`.

4. **Install** the LaunchAgent. Its first tick records the baseline:

   ```sh
   bin/org-watch install
   bin/org-watch status
   ```

5. **Prepare a repo** (key 1). On a clean checkout:

   ```sh
   bin/org-watch scaffold --repo ~/src/acme/new-repo
   ```

   This writes `.agent/autonomy.yaml`, the skill `.claude/skills/plan-issues/SKILL.md`,
   `.github/ISSUE_TEMPLATE/agent-task.md` and `CONTRIBUTING.md` on the branch `agent/enable-autonomy`.
   It selects the standard worker. It never commits. Read the files and edit them.
   It writes only what is missing; with nothing missing it does not make a branch.
   Use `--custom-poll` to also write an example poll and select the script worker.
   Review the poll if you use one. Then, as an approver:

   ```sh
   git commit -S -m "Enable unattended work"   # -S: a signed commit
   ```

   Push, open a pull request, and merge it to the default branch.

6. **Trust it** (key 2), as an approver, at a terminal:

   ```sh
   bin/org-watch trust --repo new-repo
   ```

   Read the files it lists. Type the repo name to confirm.

7. **Check.** On the next tick the repo gets its watch:

   ```sh
   bin/org-watch status
   ```

## Stop it

| To | Run |
|---|---|
| Stop everything now; stays stopped after a reboot | `bin/org-watch off` |
| Start again | `bin/org-watch on` |
| Take trust from one repo | `bin/org-watch revoke --repo NAME` |
| Remove the agent and every managed watch | `bin/org-watch uninstall` |

`off` unloads every job and kills each running worker's process group.
Checkouts and worktrees stay for review.

## When it does not work

| You see | Cause | Do this |
|---|---|---|
| `signature not verified (unsigned)` | The enablement commit is not signed. | Sign it: `git commit -S`. Set up a GPG or SSH signing key that GitHub knows. |
| `author is not a GitHub account` | The commit email is not linked to a GitHub account. | Add that email to the approver's GitHub account, or commit with a linked email. |
| `committed by X, not by its author Y` | Someone else committed or rebased the approver's commit. | The approver commits it again. A web merge by `web-flow` is accepted. |
| `X is not an approver` | The author is not in `org_watch.approvers`. | An approver makes the commit, or add the login to the list. |
| `trust needs a person at a terminal` | `trust` ran from a script or agent. | Run it yourself in a terminal. |
| `refused: ... Require a reviewed pull request` | The default branch has no review rule. | Add a branch rule, or set `allow_unprotected_branches: true`. |
| `cannot see (a typo, or no access)` | A name in `repos` is wrong, or `gh` has no access. | Fix the name, or `gh auth status` for the account in use. |
| `registered by hand as 'X'` | A named repo is in `repos.yaml` under another folder name. | Rename the entry and folder to the repo name, or remove the repo from `repos`. |
| Status: `blocked` | The clone failed 3 times, or the path is taken. | Fix the cause, then `bin/org-watch unblock --repo NAME`. |
| Runs skip with `daily ... spent` | A cap is reached, or a run reported no cost. | Wait for the next day (UTC), or fix the poll script so it writes its cost. |
| Runs skip with `STOP file present` | `off` was run. | `bin/org-watch on`. |
| `last tick is older than 2x the interval` | launchd is not running the job. | `bin/org-watch install` again; see `var/org-watch/launchd.log`. |
| `agent:running` stays after a worker stops | The final label edit may have failed. | The next tick checks whether the run finished. See [What the issue shows](#what-the-issue-shows). |
| The status comment says the commit status `gate` was not posted (HTTP 403). | The App has no Commit statuses permission, so approve to merge does not fire. | Give the App Commit statuses read and write. Accept the change on the installation. |
| `another worker is running` | Another run of the same lane holds its lock (`agent-worker.lock`, or `agent-worker-laneN.lock`) in git's common directory. | Wait for that run to end. |
| Ticks defer with `lane N is off` | The lane's job exists, but the repo has fewer lanes now. | Nothing: a `bin/org-watch` tick removes the job when no run is active in it. |
| `watch install failed` in each tick | The text after it is the end of the error, for example of the claude probe. | Fix that cause. The lanes work on, and each tick tries again. |
| `issue #N: skipped; another worker has it` | A run in another lane holds the claim on that issue. | Nothing: this run takes the next issue. |

## Limits

- **Unprotected branches.** Without a branch rule, a worker could push to the
  default branch. With `allow_unprotected_branches: true`, every run on such a
  repo is checked: a new commit on the default branch that no pull request
  carries revokes trust at once. This **detects** a direct push. It does **not
  prevent** one. If a remote call of the check fails, watch-tick warns and tries
  again after 5, 15 and 45 seconds. The whole check has these three retries, and
  none starts later than 10 minutes into the check. If the check still cannot
  run, trust is revoked. The run row counts the failed calls in
  `push_check_failures`. The check compares the branch head before and after the
  run. If a direct push is force-reset before the head is read, also during a
  retry wait, the check does not see it.
- **The push guard is a hook.** Private repos on the Free plan have no branch
  rules, and the App token can write to any branch of its repo. The pre-push
  hook refuses the long-lived branches, but `git push --no-verify` skips it.
  On an unprotected branch, the direct-push check after the run is the record.
- **Tick rate.** `worker.interval` (default 1800 s) can be as low as 60 s, and
  launchd starts a watch at most once a minute. A tick with nothing to do runs
  no agent, but it still mints a token and calls the GitHub API, so many watches
  at 60 s use a large share of the App's hourly API limit. Billed runs are capped
  by the daily runs and USD caps, not by the tick rate.
- **Bot PRs.** A PR the bot opens can be approved by any of you, including the
  person who filed the issue. The App cannot approve. Its token can merge, and no
  branch rule stops that on the Free plan: the `gh` shim and the agent's tool
  rules keep the agent from it.
- **Workflow files.** The token has no `workflows` permission. A push that
  changes `.github/workflows/` is rejected by GitHub. This is deliberate.
- **Same macOS user.** A worker that runs as your user can still reach your
  keychain logins through git and gh. For real isolation, run workers as a
  separate macOS user that holds only the worker credential.
- **One approver list.** An approver can enable a repo in any watched owner,
  if they can push signed commits to it.
