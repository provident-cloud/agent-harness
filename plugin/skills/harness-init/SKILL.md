---
description: Set up this harness from any state, for a new user or a new machine. Checks what is done, then installs, configures, clones, indexes and checks health, asking before each install. Then scans the actual repos and drafts the workspace context file for review.
argument-hint: [workspace root path, if you already know it]
disable-model-invocation: true
---

Set up the harness. The `bin/` scripts do the mechanical work. You are here for
the parts a script cannot do: finding where a setup stopped, and reading the
repos so a human edits a draft of the context file, not a blank page.

The harness checkout is the folder above this plugin:

    H="${CLAUDE_PLUGIN_ROOT}/.."

Every `bin/` command, `./setup.sh` and `config/` path below is in that checkout:
run them from `"$H"`. `"$H/docs/SETUP.md"` has the same steps for a person; if
this file and that one differ, tell the user.

## Limits

- **Ask before** `setup.sh` (it installs software and downloads models) and before
  `bin/litellm-agent install` (it adds a login job). One question for each.
- **Never read, print or write a key.** The user edits `.envrc` in their own editor.
  Check only whether a variable is set, not its value.
- **Never pass `--force`** to `bin/init` without a clear yes: it replaces files.
- Do not change `org_watch` settings and do not run `bin/org-watch`. To add one repo
  to a finished setup, use `/agent-harness:add-repo`, not this.

## 0. Find what is done

These change nothing:

    ./setup.sh --check
    bin/litellm-agent status
    ls config

If `uv` is missing, `setup.sh` stops at once: ask to run `brew install uv`, then
check again. Show one short table (step, done or missing), then start at the first
missing step and skip those that are done:

| Step | Done when |
|---|---|
| Keys (section 1) | `.envrc` exists; on the 32gb tier `OSS_API_KEY` is set |
| Machine (section 1) | `--check` shows the models present and the proxy up |
| Config (sections 2, 3) | `config/harness.yaml` and `config/repos.yaml` exist |
| Repos, index (section 3) | each repo is cloned; `bin/local search` answers |
| Login job (section 3) | `bin/litellm-agent status` shows it loaded, or an older label it can migrate, or the user said no |
| Context file (sections 4 to 6) | `config/workspace-context.md` has no generated marker |

## 1. Prepare the machine

1. If `.envrc` is missing, run `cp .envrc.template .envrc`. Say which keys this tier
   needs (`--check` prints the tier) and wait while the user edits it.
2. Show `./setup.sh --dry-run`, ask, then run setup. Downloads can take many
   minutes, so run it in the background and report when it ends:

       bash -c '[ -f .envrc ] && source .envrc; ./setup.sh'

If the smoke test fails for an alias, stop and report it. See *If it breaks* in
`"$H/AGENTS.md"`.

## 2. Ask the six questions

If the user has an answers file from a teammate, skip the questions: show them the
file's `workspace_root`, ask whether it is right for this machine, and use the file.

Ask them in one message, with your best-guess default for each, and let the
human correct rather than dictate. Do not ask them one at a time.

1. **Workspace root** — where the sibling checkouts live (e.g. `~/workspace/<team>`).
   Use `$ARGUMENTS` if it looks like a path.
2. **Repos** — git remotes to include, or an existing directory of checkouts to
   infer them from. If they point you at a directory, run
   `git -C <dir> remote get-url origin` per subdirectory and show what you found.
3. **Hardware tier** — run `bin/init --help` and the harness's own detection
   rather than guessing; present the detected tier and ask for confirmation.
   Leaving it on `auto` is the right default: a copied `config/` then
   re-detects on the next machine.
4. **Hosted OSS provider** — base URL and key env var for the OpenAI-compatible
   fallback rung. Skipping it means local-only with no fallback; on the smallest
   tier it also means no usable local-big, so say so plainly if that applies.
5. **Frontier key** — present or not. Optional at every tier.
6. **Team name, and a one-line description per repo.** These seed the context
   file; a vague answer here costs you in step 4.

## 3. Run the wizard non-interactively

Read `bin/init --help` first and use the answers-file schema it documents. Do
not invent keys — if a question has no corresponding field, run `bin/init`
interactively instead and let the human answer it directly.

    bin/init --answers <answers-file>

Keep the answers file: `bin/init --print-answers` emits the same shape, and
handing it to a teammate is how they reproduce this workspace. `bin/init` never
replaces an existing file without `--force`, so a re-run reports skips rather
than overwriting someone's edits — read that output instead of assuming.

Then get the code on disk so you have something to scan:

    bin/sync-workspace

Then build the search index:

    bin/local index

Then offer the login job, which keeps the proxy up after a reboot:

    bin/litellm-agent install

**Do not offer it when `local-big` is hosted** (the 32gb tier, unless overridden).
The job does not read `.envrc`, so its proxy has no `OSS_API_KEY`. Say that the user
runs `./setup.sh --start` after a reboot instead.

Report exactly what was written or changed. `bin/init` is idempotent; a re-run
on an existing workspace should be visibly boring.

## 4. Scan the repos — the part that earns this command its cost

`workspace_search` and `compress_context` exist only in a session at the workspace
root, after `bin/init` has written its `.mcp.json`. Without them, use
`bin/local search` and `bin/local summarize`, which do the same work.

Work from the workspace root, one repo at a time. For each, establish:

- **Language and runtime**, from the manifests that actually exist
  (`package.json`, `pyproject.toml`, `go.mod`, `Cargo.toml`, `Gemfile`).
- **How to build, test, and lint it** — the real commands, taken from scripts,
  Makefile targets, `justfile`, or CI config. Read `.github/workflows/*` for
  these: CI is the only place these commands are guaranteed current.
- **Entry points** — the handful of files a newcomer would open first.
- **What it publishes and what it consumes** — HTTP routes, event or topic names,
  shared schema files, generated clients, shared env vars.

Then find the seams between repos. Use **workspace_search** for symbols that
appear in more than one repo, and **compress_context** on anything long
(a large OpenAPI spec, a migrations directory, a CI config) before you reason
about it. The seams are what a per-repo `CLAUDE.md` can never capture, and they
are the reason this file exists.

## 5. Draft `config/workspace-context.md`

`bin/init` has already written a scaffold there — a repo table from the answers
and empty sections it explicitly labels as placeholders for you. Read it, keep
its section structure, and replace it. Drop the generated marker comment at the
top when you do; the file is no longer generated once you have written it.

The file covers the workspace, not the repos. Per-repo conventions belong in
each repo's own `CLAUDE.md` / `AGENTS.md`, where they load only when that repo
is in play.

- **Layout** — one paragraph on what this system is and why the repos are
  siblings.
- **Repos** — the scaffold's table, with the language and the real test command
  added per row.
- **Cross-repo contracts** — who produces what, who consumes it, which pairs
  must change together. This is the section that justifies the whole file.
- **Conventions** — workspace-wide only: release order, shared tooling
  versions, what never changes without review.
- **Traps** — only ones you actually hit while scanning. No hypotheticals.

**Keep it tight. Target well under 100 lines.** Every line is a token tax on
every future session in this workspace, forever. Before you include a line, be
able to say which future mistake it prevents; if you cannot, cut it. Do not
restate anything an agent can discover in one `ls` or one `cat package.json`,
and never pad with generic advice about writing good code.

## 6. Present, then write

Show the full draft and, beneath it, a one-line justification per section:
the mistake that section prevents. Ask for explicit approval. Do not write the
file first and offer to revise it — write only what has been approved.

`bin/init` symlinks `config/workspace-context.md` to `CLAUDE.md` and
`AGENTS.md` at the workspace root, so writing the file is all that is needed.
Confirm those symlinks resolve once it exists.

## 7. Hand off

Run `bin/local health`. Finish with its result for each alias (local-big, local-fast,
local-embed), the reminder to open Claude Code at the workspace root, and a short
"try this first" list: `/agent-harness:fix-issue`, `/agent-harness:review-pr`,
`bin/local`, and `bin/usage-report` for the baseline week. If any alias failed
its smoke test, lead with that instead — a harness that reports success while
local-big is unreachable is worse than one that fails loudly.
