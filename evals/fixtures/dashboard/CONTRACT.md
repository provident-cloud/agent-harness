# Dashboard data contract

Three parts of the dashboard are built apart and meet here: the worker journal, the
metrics library and the page. Change this file and the fixtures in the same commit as
the code. All names in the fixtures are fictional.

| File | What it is |
|---|---|
| `runs.jsonl` | a small journal, with one bad line and a half-written last line |
| `expected.json` | the exact `history()` result for it, at `NOW` below |
| `snapshot.json` | a full sample of `bin/dashboard --json`, for the page |

`NOW` is `2031-01-15T19:02:31+00:00`, and the local zone is `America/New_York`.

## 1. `work` on a `ran` row

`bin/agent-worker` writes it, `bin/watch-tick` validates it and stores it in
`var/org-watch/runs.jsonl`. It is absent on old rows and for a repo's own poll script.
The budget never reads it. It holds numbers, fixed words and the names of log folders only.

```json
{"v": 1, "job": "issue", "result": "pr_open", "reason": "opened", "issue": 21, "pr": 32,
 "agents": 2, "models": ["example-model"], "first_gate": "fail", "gate_kind": "gate", "asked": false,
 "tokens": {"input": 200, "output": 2000, "cache_read": 70000, "cache_write": 3000},
 "phases": {"setup": 5, "agent": 900, "gate_wait": 60, "gate": 300, "push": 4}}
```

- `job`: `issue`, `conflict`, `round`, `merge`, or null when the run ended before it had one.
- `result`: see the table. `reason` is a finer fixed word.
- `issue`, `pr`: a positive integer or null. A round has no issue.
- `agents`: how many agents the run launched.
- `tokens`: the sum over those agents. Null when one of them gave no token data. All 0 with no agent.
- `phases`: seconds in each phase of `agent_sessions.PHASES`. A phase that did not run is absent.
- `first_gate`: `pass`, `fail` or null (no gate gave a result). Only the first gate or check of the run.
- `gate_kind`: `gate`, `check` or null.
- `gate_logs`: the folders under the harness root with the logs of full gates that were not green
  (`var/gate-logs/<time>-<job>-<pid>-<n>`). Absent when there is none.
- `asked`: true when this run put the needs-human label on its issue or PR. A run that was
  KILLed cannot do it; a later tick adds that label, and no row says so.
- `no_gate_time`: no time was left to run the gate, so it did not run.
- `gate_timeout`: the gate was stopped with no result. Older rows have it under
  `gate_red`.
- `unknown_exit`: the worker gave no result. It died, or its code has a way out that sets none.
- `killed`: watch-tick ended the run. It wins over the worker's own result, also when the PR was
  already merged: `merged` on the row says so.
- A field that is absent was not valid. Read it as null, never as 0. A row whose record has a bad
  `result` or `reason` has no `work`.

| `result` | Attempt | `reason` |
|---|---|---|
| `merged` | yes | `merged` |
| `pr_open` | yes | `opened`, `recovered`, `conflicts_resolved`, `merge_waits`, `person_must_merge` |
| `gate_red` | yes | `gate_failed` |
| `base_red` | yes | `base_failed` |
| `needs_person` | yes | `no_change`, `gate_edited`, `gate_changed_tree`, `merge_unfinished`, `merge_rejected`, `round_conflict`, `history_changed`, `time_too_short`, `checks_failed`, `checks_late`, `pr_closed` |
| `agent_error` | yes | `agent_failed`, `agent_timeout`, `unreadable_result` |
| `infra_error` | yes | `setup`, `push_failed`, `pr_failed`, `merge_call_failed`, `github_refused`, `no_gate_time`, `gate_timeout`, `unknown_exit`, `error` |
| `killed` | yes | `timeout`, `stopped` |
| `no_slot` | yes | `no_gate_slot` |
| `deferred` | no | `usage_limit`, `base_moved`, `pr_changed`, `merge_busy`, `person_took_it`, `checks_pending` |
| `no_work` | no | `idle`, `lane_busy`, `paused`, `held`, `misconfigured` |

An **attempt** is a row whose `result` has "yes". An **unrecorded** row is a `ran` row with
no `work` that did something: `exit` is not 0, or `cost_usd` is not 0 (null counts), or it has
`merged`, `timed_out`, `terminated` or `direct_push`. A `deferred` row had work, so it is neither.
All other `ran` rows are **polls**.

## 2. `lib/factory_metrics.py`

Python 3.11+, standard library only.

```python
class Journal:
    def __init__(self, path: Path): ...
    def poll(self) -> None: ...
    def history(self, now: datetime, tz: tzinfo, finished: dict | None = None) -> dict: ...
        # expected.json, with no `finished`

def prometheus(snapshot: dict) -> str: ...
```

- `poll()` reads only new whole lines after the first call. It starts again when the file is
  replaced or gets shorter. A bad line is counted in `bad_lines`, never fatal. A missing file is
  an empty journal. Memory must not grow with the number of polls.
- `history()` covers the local day of `now` and the 6 days before it, oldest first. A row belongs
  to the local day and hour of its `ts`. Rows from after `now` are left out.

What the numbers mean:

- `flow.worked`: attempts with `job` `issue`. `opened`: those with `merged` or `pr_open`.
- `flow.merged`: different (`repo`, `merged.pr`) pairs, without rows whose `job` is `round`. Those
  count in `rounds_landed`. A pair belongs to its merge time in `finished`, else to the time of its first row. An old row has no `job`
  and counts as `merged`, or as a round when the repo has a list in `finished` without that PR. The merged PRs in `finished` that are in no row count too, at their merge
  time: a person merged them, or another machine did.
- `flow.finished_7d`: `worker` and `person` split those merges; `closed` counts issues that a worker
  tried and that were closed with no merged worker PR. `unknown_repos` have no list. Null without
  `finished`. These are counts and no success rate: open issues are not in them.
- `quality.first_gate.repaired`: attempts whose first gate failed and that ended `merged` or `pr_open`.
- `quality.stops`: attempts of any job with `asked`, by reason, most first.
- `recorded` of a day: `no` when it has unrecorded rows and no attempt, `partial` with both, else
  `yes`. On a `no` day, `worked`, `opened` and the phase means are null. `merged` and cost are real.
- `bottlenecks`: over attempts, of any job, with more than 0 s of agent or gate. Means divide by
  `runs`. A missing phase is 0. Percentiles are nearest rank. No runs: null.
- `quality.attempts`, `opened`, `reasons`: `issue` attempts of the 7 days. `errors` and
  `all_attempts` cover every job: `agent_error`, `infra_error` and `killed`.
- `quality.reasons`: most first, then by name. A `merged` or `pr_open` attempt is `opened` here.
- `spend`: the `cost_usd` of all `ran` rows. A null, negative, non-finite or non-number cost is
  `unknown_cost_runs`, also per repo, and is never shown as 0. `cost_per_merged` is null with no merged PR.
- `spend.tokens_7d`: the sum over rows with `work`. `unknown_runs` counts attempts and deferred
  rows with null tokens. Null when no row in the 7 days has `work`.
- `blocked`: `skipped` and `deferred` ticks of the last 24 hours by code, most first, then by name:
  `budget`, `slots`, `trust`, `credential`, `other`. The raw reason never leaves the library.
- `polls`: the last 24 hours. `errors`: `ran` rows in that time with an exit that is not 0.
- Money is rounded to 4 places and seconds to 1, at the end only.

`prometheus()` gives text format 0.0.4: `# HELP` and `# TYPE` once for each name, escaped labels.
Labels are only `repo`, `result`, `reason`, `phase` and `class`. Never a title, team or path.
Values that change down as well as up are gauges. A null value has no line.

## 3. `bin/dashboard --json`

`snapshot.json` is the sample. `history()` gives `flow`, `bottlenecks`, `quality`, `spend`,
`blocked`, `polls`, `recorded_from`, `last_row_at` and `bad_lines`. The rest comes from the live
collector and the settings. Times are ISO 8601 with an offset.

- `attention`: in order of importance. `kind` is `config_error`, `stopped`, `needs_person`,
  `state_error`, `repo_held`, `people_unknown`, `stale_watch`, `usage_pause`, `unknown_cost` or
  `budget_off`. `unknown_cost` is for the 7 days. Something that is not known gets an item: with no
  item the page says that all is well.
- `needs_person` comes from three keys of a repo's `agent-tries.json`, which the worker writes at each
  tick: `_needs_human` (numbers of the open issues with the label), `_held` (round -> its own PR) and
  `_blocked` (round -> the open PRs into it that change protected files). Without
  the first key the repo is in `people_unknown`.
- `finished` comes from `agent-finished.json` next to it, which the worker's housekeeping keeps:
  `{"v": 1, "merged": {"<pr>": [<issue>, "<merged at>"]}, "closed": {"<issue>": "<closed at>"},
  "asked": {"<issue>": <epoch>}}`. `asked` is when it last asked GitHub about an issue that left the list.
  It covers the worker's branches (`agent/issue-N`). No decision reads it.
- `run_limit_s` and the slot totals are null when the settings cannot be read.
- `now.agents`: worker runs that work on something. Polls are only in `now.polling`. `title` can be
  null. `phases` holds the seconds so far, with the phase that runs now.
- `now.others`: agent sessions on this machine that no worker started.
- `stale`: true when the server cannot read new data. Then all the rest, also `generated_at`, is the
  last good data. The page also decides this itself when its own requests fail.
- On a day with `recorded` `no`, `worked` and `opened` are null in `hours` and `repos` too.

## 4. `lib/factory_setup.py`

```python
def setup(root: Path, now: datetime, *, home: Path | None = None) -> dict: ...   # snapshot["setup"]
```

Local files and `PATH` only: no network, no lock, no subprocess, no write. `status` is `done`,
`fix`, `optional` or `unknown`. `unknown` means that it cannot tell from local files; `detail` says
so. It never returns a key, a token, or the content of `.envrc`. One check that raises gives one
`unknown` row, not an error.
