---
description: Register one GitHub repo in the harness workspace from any session. Picks its integration branch and a one-line description from the repo's own docs, adds it to config/repos.yaml and config/answers.yaml, clones and indexes it, and proposes its row for the workspace context file. Does not opt the repo in to org watch.
argument-hint: owner/name
disable-model-invocation: true
---

Register a repo in the workspace: in the repos list, cloned, indexed. The
harness checkout is the folder above this plugin:

```sh
H="${CLAUDE_PLUGIN_ROOT}/.."
```

## Limits

- Change the repos list only with `"$H/bin/add-repo"`. Do not edit other
  entries in `config/repos.yaml` or `config/answers.yaml`.
- This does not opt the repo in to org watch. If the user wants unattended work
  in it, that is `/agent-harness:watch-repo`, a separate step with two keys.
- Write `config/workspace-context.md` only after the user approves the text.

## 1. Find the repo

`$ARGUMENTS` holds `owner/name`. If it is empty, use the current folder's
`git remote get-url origin`. If that is not a GitHub repo, ask.

## 2. Read its rules on GitHub

Before cloning, read the repo's `CLAUDE.md`, `AGENTS.md` and `README.md` on the
GitHub default branch:

```sh
gh api repos/owner/name/contents/CLAUDE.md -H "Accept: application/vnd.github.raw"
```

A missing file is fine. Find:

- **The integration branch**: the branch work starts from and pull requests go
  to. It is not always the default branch (for example: "branch off
  `origin/next`, open a PR against `next`"). Quote the line. If the docs say
  nothing, use the default branch.
- **One line on what the repo is**, for its `description`. Take it from the docs.
  Do not invent it.

## 3. Match the remote

Look at the `remote:` of the other entries in `"$H/config/repos.yaml"` for the
same owner. If they use an SSH host alias (for example `git@github-work:`), pass
the same form with `--remote`. Otherwise leave `--remote` out.

## 4. Preview, then add

```sh
"$H/bin/add-repo" owner/name --branch <integration> --description "<one line>" [--remote ...] --dry-run
```

Show the entry. Then run the same command without `--dry-run`. It refuses a
repo that is already registered or that org watch tracks; report its reason
and stop. It clones with `bin/sync-workspace` and indexes with `bin/local
index`. Show what each step did. An index failure (the proxy is down, for
example) leaves the repo registered; give the command to run again.

## 5. Propose its row in the workspace context

Read `"$H/config/workspace-context.md"`. Draft only what this repo adds: its
row in the repos table (language and real test command, from the clone), and
any contract it shares with a repo already listed. Show the draft and ask for
approval. Keep it short: every line loads in every session.

## 6. Report

- The entry that was added, and the two files it went into.
- Clone and index results.
- Whether the context file changed.
- If the integration branch is not GitHub's default, say so once.
