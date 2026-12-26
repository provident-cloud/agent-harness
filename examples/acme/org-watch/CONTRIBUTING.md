# Contributing

## Getting the agent worker to do an issue

This repo has an unattended agent worker. It takes one labeled issue at a time,
makes one branch, changes the code, runs the gate, and opens one pull request.
A person reviews and merges every PR, unless the harness has `auto_merge` on for
this repo. Then the worker merges its own PR when the gate passes. With
[build rounds](#build-rounds), the gate runs once for a group of PRs.

The rules for this repo (who may post, the label, the base branch, the gate, the
check, build rounds and the daily limits) are in `.agent/autonomy.yaml`.

### Write one goal per issue

The worker reads only the issue's title and body. It can edit files, commit and
run the gate (or the faster `check` script, if `worker.check` is set). It cannot use other tools or models, or open more than one PR. One run (agent and gate together) has a time
limit, so keep an issue to about 30 minutes of work.

- **Small ask:** open a new issue and choose **Agent task**. Fill in every
  section. Make the acceptance criteria something the gate or a reviewer can
  check.
- **Large ask:** run `/plan-issues <your ask, or an issue number>` in Claude
  Code in this repo. It splits the ask into single-goal issues, shows you every
  issue in full, and posts nothing until you approve.

Do not tell the agent which tools or models to use, how many PRs to open, or
when to stop. The worker sets those. An issue that asks for them stops with
`agent:needs-human`.

### Build rounds

This applies only if `.agent/autonomy.yaml` sets `rounds: required`. Then each
issue needs this line, or the worker comments once and the issue waits:

```
Build round: rate-limits
```

- Use one name for all issues of one plan. A name has `a-z`, `0-9` and `-`, and at
  most 40 characters.
- PRs merge into the branch `round/<name>` after the `check` script passes. No
  tests run then.
- The full gate runs once on the round. When it is green, the round merges into
  the base branch.
- One round is active at a time: the round of the oldest ready issue.
- If the harness sets `land_hours`, all complete rounds merge together, in one PR
  from a `landing/` branch, after one full gate on all of them.
- An issue with `agent:needs-human` does not hold its round. It goes into a later
  run of the same round name.

### Who may post

The worker takes only issues opened by a login in `issue_authors` in
`.agent/autonomy.yaml`. An issue from anyone else is ignored, whatever its
label. If you are not in that list, write the issue and ask someone who is to
post it.

### Labels

| Label | Who adds it | Meaning |
|---|---|---|
| ready label (`label` in `.agent/autonomy.yaml`) | a person | The worker may take this issue. |
| `agent:running` | the worker | A worker is on it now. |
| `agent:complete` | the worker | A PR is open. Review it. |
| `agent:needs-human` | the worker, or a person | Stopped. A person must act. |

- The worker takes the **oldest** labeled issue first.
- After you label an issue, expect a "queued" comment within a tick or two.
- **Depends on.** If an issue needs the code of #N, write `Depends on #N`.
  You can label it now. The worker waits until the PR for #N is **merged into
  the base branch**, or #N is closed as completed. Use only `#N` refs on that
  line: other text stops the issue. With build rounds, a merge into the round is
  enough. Do not depend on an issue in a later round.
- After a worker PR merges into the base branch (or into its round), the worker
  closes its issue.
- If a worker PR conflicts with the base branch, the worker can merge the base in
  and push the result to the same PR (when the harness has `resolve_conflicts`
  on). Review the new commit. To stop it, hold the issue. A hold also stops an
  auto-merge.
- **Hold an issue:** add `agent:needs-human`. **Release it:** remove that label.
  After the last try, removing it gives one more try.

### When it stops

The worker comments on the issue with the reason. A run with no commit, or a
change to the gate, goes to `agent:needs-human` at once. A failed gate or an
error gets another try. Fix the issue text, or reply with more information (write
access needed), then remove `agent:needs-human`. A comment alone starts nothing.
