---
description: Opt one GitHub repo in to org watch from any session. Adds it to org_watch.repos, drafts its enablement file and poll script for the repo's real branch and gate, checks commit signing, and says what a person must do next. Never commits the enablement file and never runs trust.
argument-hint: owner/name [path to a local checkout]
disable-model-invocation: true
---

Opt a repo in to org watch. The harness checkout is the folder above this
plugin:

```sh
H="${CLAUDE_PLUGIN_ROOT}/.."
```

Use `"$H/bin/org-watch"` for every org-watch command. Read
`"$H/docs/ORG-WATCH.md"` if a step below is not clear.

## Hard limits

These are the two keys of org watch. They belong to people. Do not do them, and
do not do them another way (a script, a subagent, a different tool):

- **Never commit, stage or push the enablement file** (`org_watch.enablement_file`,
  default `.agent/autonomy.yaml`) or the poll script. Key 1 is an approver's own
  signed commit.
- **Never run `bin/org-watch trust`.** Key 2 is a person at a terminal.
- Do not change `org_watch.enabled`, `approvers`, `owners` or any other key. Do
  not run `install`, `on` or `tick`. Change only the repos list, and only with
  `bin/org-watch watch`.

If the user asks for one of these, say that it is theirs to do and give the
command.

## 1. Find the repo

`$ARGUMENTS` holds `owner/name`, and maybe a path to a checkout. If there is no
`owner/name`, use the current folder's `git remote get-url origin`. If that is
not a GitHub repo, ask.

Find a local checkout: the path given, else the current folder if its origin
is that repo, else `<workspace_root>/<name>` (`workspace_root` is in
`"$H/config/harness.yaml"`). No checkout is fine: do steps 2 and 6 only.

## 2. Add it to the list

```sh
"$H/bin/org-watch" watch add owner/name
```

This asks gh whether the repo exists before it writes anything, and edits
`config/harness.yaml` and `config/answers.yaml`. Show its output. If it fails,
stop and report the reason.

## 3. Read the repo's rules

In the checkout, read `CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md` and the CI
workflows. Find:

- **The integration branch**: the branch pull requests go to. It is not always
  the GitHub default: compare with
  `gh repo view owner/name --json defaultBranchRef`.
- **The gate**: the command a change must pass (for example `scripts/gate.sh`,
  `make check`, the CI test step).

Quote the lines you found each one in. If you cannot find one, say so. Do not
guess.

## 4. Draft the two files

If the enablement file and poll script are both there already, skip to step 5.

The scaffold needs a clean working tree. If the tree is not clean, stop and
tell the user. Do not stash their work.

```sh
"$H/bin/org-watch" scaffold --repo <checkout>
```

It makes the branch `agent/enable-autonomy` and writes the example files.
Adapt the poll script (`.claude/dev-loop/poll`) to step 3:

- Start each run from the integration branch (`git fetch` and branch from
  `origin/<integration>`).
- Tell the agent to run the gate, not "the repo's tests".
- Open the pull request with `--base <integration>`.

Keep every "never merge" and "never push to the default branch" rule. Do not
widen `--allowedTools`. Show `git -C <checkout> diff` and leave the files
uncommitted.

## 5. Check signing

Key 1 counts only when an approver's commit is signed, GitHub shows it as
verified, and its email is linked to their GitHub account. In the checkout,
report:

- `git config user.email`
- `git config gpg.format`, `git config user.signingkey`, `git config commit.gpgsign`
- `git log -1 --format='%G? %ae' <integration>`: a recent commit, as a sample

If no signing key is set, say so and point to GitHub's docs on SSH commit
signing. Do not make a key and do not change git config.

## 6. Report next steps

Give a short list:

1. An approver reads both files, then commits them with `git commit -S`.
2. They push the branch and open a pull request to the integration branch.
3. Key 1 counts only on the GitHub **default** branch. If the integration
   branch is not the default, the change must reach the default branch too.
   Say this plainly when the two differ.
4. The next tick clones the repo into quarantine. Then a person runs
   `bin/org-watch trust --repo <name>` at a terminal.

If org watch is off (`bin/org-watch watch list` shows it), say that nothing
runs until it is on.
