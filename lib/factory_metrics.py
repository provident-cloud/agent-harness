"""Incremental history of the worker journal and dashboard gauges."""
from __future__ import annotations

import json
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone, tzinfo
from pathlib import Path

import run_record

UTC = timezone.utc
HOUR = 3_600_000_000  # integer microseconds keep the two window edges exact
DAY = HOUR * 24
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ATTEMPTS = ("merged", "pr_open", "gate_red", "base_red", "needs_person",
            "agent_error", "infra_error", "killed", "no_slot")
REASONS = {why for result in ATTEMPTS if result != "merged" for why in run_record.RESULTS[result]}
TOKENS = ("input", "output", "cache_read", "cache_write")
PHASES = ("agent", "gate_wait", "gate")


def stamp(dt):
    delta = dt.astimezone(UTC) - EPOCH
    return delta.days * DAY + delta.seconds * 1_000_000 + delta.microseconds


def instant(ts):
    return EPOCH + timedelta(microseconds=ts)


def obj(value):
    return value if isinstance(value, dict) else {}


def number(value):
    if type(value) in (float, int) and 0 <= value <= sys.float_info.max:
        return float(value)
    return None


def blocked_code(reason):
    if isinstance(reason, str):
        if reason.startswith(("global daily budget", "daily budget", "daily runs spent",
                              "a run today reported no cost")) or (
                reason.startswith("cannot read ") and "the budget is unknown" in reason):
            return "budget"
        if reason.startswith("load too high for an extra slot") or (
                reason.startswith("all ") and "slot(s) busy" in reason):
            return "slots"
        if reason.startswith(("not trusted", "suspended:", "key 1 does not hold",
                              "standard worker, but no base branch", "cannot compare the poll",
                              "the poll or enablement file", "unprotected branch")):
            return "trust"
        if reason.startswith("cannot get the worker's App token"):
            return "credential"
    return "other"


class Hour:
    """Whole hours use totals. Only a window edge needs the finer counts."""
    def __init__(self):
        self.last = None
        self.totals = Counter()
        self.times = defaultdict(Counter)

    def add(self, ts, key, amount=1):
        self.totals[key] += amount
        if self.times is not None:
            self.times[key][ts] += amount

    def collect(self, start, end):
        if start % HOUR == 0 and end - start == HOUR - 1:
            return self.totals
        result = Counter()
        for key, times in self.times.items():
            for ts, amount in times.items():
                if start <= ts <= end:
                    result[key] += amount
        return result


class Journal:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._reset()

    def _reset(self):
        self.identity = None
        self.offset = self.size = self.bad_lines = 0
        self.hours = defaultdict(Hour)
        self.merges = {}
        # The last line wins, not the latest time: one row from a wrong clock must
        # not hide all rows after it.
        self.last_tick = {}    # repo -> time of its newest row
        self.last_issue = {}   # (repo, issue) -> its newest attempt
        self.last_run = None   # the newest attempt of all
        self.recorded = self.last = self.old_last = self.floor = None
        self.compacted_at = self.zone = None

    def _expire(self, floor):
        if self.floor is not None and floor <= self.floor:
            return
        self.floor = floor
        for h in list(self.hours):
            if h < floor:
                last = self.hours.pop(h).last
                self.old_last = max(last, self.old_last) if self.old_last is not None else last

    def poll(self) -> None:
        try:
            with self.path.open("rb") as f:
                stat = os.fstat(f.fileno())
                identity = stat.st_dev, stat.st_ino
                if self.identity != identity or stat.st_size < self.size:
                    self._reset()
                self.identity = identity
                if stat.st_size == self.size:
                    return
                f.seek(self.offset)
                for line in f:
                    if not line.endswith(b"\n"):
                        break
                    self.offset += len(line)
                    self._line(line)
                self.size = max(stat.st_size, f.tell())
        except FileNotFoundError:
            self._reset()

    def _line(self, line, until=None):
        # Invalid UTF-8, JSON, object or offset timestamp is a bad line.
        # Mistyped optional fields and unknown words are missing measurements.
        try:
            row = json.loads(line.decode("utf-8"))
            dt = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
            if dt.tzinfo is None:
                raise ValueError
            ts = stamp(dt)
        except (AttributeError, KeyError, ValueError, TypeError, OverflowError, RecursionError):
            self.bad_lines += 1
            return
        if until is not None and ts > until:
            return
        if self.last is None or ts > self.last:
            self.last = ts
            # Eight UTC days cover seven local dates across either clock change.
            self._expire(ts // HOUR - 8 * 24)
        h = ts // HOUR
        outcome = row.get("outcome")
        work = obj(row.get("work")) if outcome == "ran" else {}
        repo = row.get("repo")
        repo = repo if isinstance(repo, str) and repo else None
        if repo:
            self.last_tick[repo] = ts
        if repo and work.get("result") in ATTEMPTS:
            self._attempt(repo, ts, work)
        pr = obj(row.get("merged")).get("pr")
        merged = repo and type(pr) is int and pr > 0 and outcome == "ran"
        if merged:
            self.merges.setdefault((repo, pr), (ts, work.get("job")))
        if work and (self.recorded is None or ts < self.recorded):
            self.recorded = ts
        if h < self.floor:
            self.old_last = max(ts, self.old_last) if self.old_last is not None else ts
            return

        bucket = self.hours[h]
        if bucket.last is None or ts > bucket.last:
            bucket.last = ts
        add = bucket.add
        add(ts, "seen")
        if outcome in ("deferred", "skipped"):
            add(ts, ("blocked", blocked_code(row.get("reason"))))
        if outcome != "ran":
            return
        cost = number(row.get("cost_usd"))
        if repo:
            add(ts, ("cost", repo), cost or 0)
            if cost is None:
                add(ts, ("unknown_cost", repo))
        if cost is None:
            add(ts, "unknown_cost")
        elif cost:
            add(ts, "cost", cost)
        failed = type(row.get("exit")) is int and row["exit"] != 0
        if failed:
            add(ts, "exit_error")
        if not work:
            if (failed or cost != 0 or merged or row.get("timed_out") is True
                    or row.get("terminated") is True
                    or isinstance(row.get("direct_push"), list) and row["direct_push"]):
                add(ts, "unrecorded")
            else:
                add(ts, "poll")
            return

        add(ts, "work")
        result = work.get("result")
        reason = work.get("reason")
        tokens = work.get("tokens")
        if isinstance(tokens, dict) and all(type(tokens.get(k)) is int and tokens[k] >= 0
                                            for k in TOKENS):
            for k in TOKENS:
                if tokens[k]:
                    add(ts, ("tokens", k), tokens[k])
        elif result in (*ATTEMPTS, "deferred"):
            add(ts, "unknown_tokens")
        if result == "deferred" and reason == "usage_limit":
            add(ts, "usage_limited")
        if result not in ATTEMPTS:
            if result != "deferred":  # it had work, so it is no idle poll
                add(ts, "poll")
            return
        add(ts, "attempt")
        if result in ("infra_error", "agent_error", "killed"):
            add(ts, "error")
        gate = work.get("first_gate")
        if gate in ("pass", "fail"):
            add(ts, ("first_gate", gate))
            if gate == "fail" and result in ("merged", "pr_open"):
                add(ts, "repaired")
        if work.get("asked") is True:
            add(ts, ("stop", reason if isinstance(reason, str) and reason in REASONS else "other"))
        if work.get("job") == "issue":
            add(ts, ("worked", repo))
            if result in ("merged", "pr_open"):
                add(ts, ("opened", repo))
                reason = "opened"
            add(ts, ("reason", reason if isinstance(reason, str) and reason in REASONS else "other"))
        phases = obj(work.get("phases"))
        durations = [number(phases.get(k)) or 0 for k in PHASES]
        if durations[0] or durations[2]:
            add(ts, "runs")
            for k, n in zip(PHASES, durations):
                add(ts, ("seconds", k), n)
            add(ts, ("wait", durations[1]))

    def _attempt(self, repo, ts, work):
        issue, pr = (n if type(n) is int and n > 0 else None for n in (work.get("issue"), work.get("pr")))
        reason = work.get("reason")
        reason = reason if isinstance(reason, str) and reason in REASONS | {"merged"} else None
        run = dict(repo=repo, issue=issue, pr=pr, result=work["result"], reason=reason, at=ts)
        self.last_run = run
        if issue:
            self.last_issue[repo, issue] = run

    def history(self, now: datetime, tz: tzinfo, finished: dict | None = None) -> dict:
        """finished: repo -> {"merged": {pr: datetime}, "closed": [datetime]} from the workers'
        own lists, or None for a repo with no list. Without it, only merges in the journal count."""
        end = stamp(now)
        today = now.astimezone(tz).date()
        dates = [today - timedelta(days=i) for i in reversed(range(7))]
        start = stamp(datetime.combine(dates[0], time(), tz))
        needs_detail = self.compacted_at is not None and (end < self.compacted_at or tz != self.zone)
        if self.floor is not None and self.offset and (start // HOUR < self.floor or needs_detail):
            # A historical query (or a far-future journal row) needs expired hours.
            past = Journal(self.path)
            try:
                source = self.path.open("rb")
            except FileNotFoundError:
                self._reset()
                return self._history(end, tz, dates, finished)
            with source as f:
                stat = os.fstat(f.fileno())
                if (stat.st_dev, stat.st_ino) != self.identity or stat.st_size < self.size:
                    self.poll()
                    return self.history(now, tz, finished)
                remaining = self.offset
                for line in f:
                    if len(line) > remaining:
                        break
                    past._line(line, until=end)
                    remaining -= len(line)
                    if not remaining:
                        break
            past.merges = self.merges
            past.bad_lines = self.bad_lines
            return past._history(end, tz, dates, finished)
        self._expire(start // HOUR)
        result = self._history(end, tz, dates, finished)
        # Later windows can use just the total for an expired, whole civil hour.
        for h, bucket in self.hours.items():
            hi = (h + 1) * HOUR - 1
            if hi < end - DAY and bucket.times is not None:
                local = instant(h * HOUR).astimezone(tz)
                if not (local.minute or local.second or local.microsecond):
                    bucket.times = None
                    self.compacted_at, self.zone = end, tz
        return result

    def _history(self, end, tz, dates, finished):
        days = [Counter() for _ in dates]
        hours = [Counter() for _ in range(24)]
        recent = Counter()
        last = self.old_last
        for h, bucket in self.hours.items():
            lo, hi = h * HOUR, min((h + 1) * HOUR - 1, end)
            if lo > hi:
                continue
            if self.last > end:
                latest = bucket.last
                if latest > end:
                    latest = max((s for s in bucket.times["seen"] if s <= end), default=None)
                if latest is not None and (last is None or latest > last):
                    last = latest
            if hi < end - 8 * DAY:
                continue
            # A UTC hour may straddle two civil hours in a fractional-offset zone.
            while lo <= hi:
                local = instant(lo).astimezone(tz)
                remaining = HOUR - ((local.minute * 60 + local.second) * 1_000_000 + local.microsecond)
                stop = min(lo + remaining - 1, hi)
                counts = bucket.collect(lo, stop)
                i = (local.date() - dates[0]).days
                if 0 <= i < 7:
                    days[i].update(counts)
                    if i == 6:
                        hours[local.hour].update(counts)
                if stop >= end - DAY:
                    recent.update(counts if lo >= end - DAY else bucket.collect(end - DAY, stop))
                lo = stop + 1

        def place(ts, *keys):
            if ts > end or ts < end - 8 * DAY:
                return
            local = instant(ts).astimezone(tz)
            i = (local.date() - dates[0]).days
            if 0 <= i < 7:
                for key in keys:
                    days[i][key] += 1
                    if i == 6:
                        hours[local.hour][key] += 1

        for (repo, pr), (ts, job) in self.merges.items():
            known = (finished or {}).get(repo)
            # An old row has no job. A PR that is not on the worker's list was a round.
            is_round = job == "round" or (not job and known and pr not in known["merged"])
            if known and pr in known["merged"]:
                ts = stamp(known["merged"][pr])  # the row comes later, perhaps the next day
            place(ts, *([("round", repo)] if is_round else [("merged", repo), "by_worker"]))
        for repo, known in (finished or {}).items():
            for pr, at in (known or {}).get("merged", {}).items():
                if (repo, pr) not in self.merges:
                    place(stamp(at), ("merged", repo), "by_person")
            for at in (known or {}).get("closed", ()):
                place(stamp(at), "closed")

        last = self.last if self.last is not None and self.last <= end else last
        result = summarize(dates, days, hours, recent)
        result["flow"]["finished_7d"] = None if finished is None else dict(
            worker=sum(d["by_worker"] for d in days), person=sum(d["by_person"] for d in days),
            closed=sum(d["closed"] for d in days),
            unknown_repos=sorted(repo for repo, known in finished.items() if known is None))
        result.update(bad_lines=self.bad_lines,
                      last_row_at=instant(last).isoformat() if last is not None else None,
                      recorded_from=instant(self.recorded).isoformat()
                      if self.recorded is not None and self.recorded <= end else None)
        return result


def group(counts, kind):
    return {k[1]: v for k, v in counts.items() if isinstance(k, tuple) and k[0] == kind}


def flow(counts, recorded, repo=None):
    values = {}
    for key in ("worked", "opened", "merged"):
        if key != "merged" and recorded == "no":
            values[key] = None
        elif repo is None:
            values[key] = sum(group(counts, key).values())
        else:
            values[key] = counts[key, repo]
    return values


def means(counts):
    runs = counts["runs"]
    result = {"runs": runs}
    for phase in PHASES:
        result[phase + "_s"] = round(counts["seconds", phase] / runs, 1) if runs else None
    return result


def ranked(counts):
    return [{"code": k, "count": v} for k, v in sorted(counts.items(), key=lambda p: (-p[1], p[0]))]


def percentile(histogram, fraction):
    rank = math.ceil(sum(histogram.values()) * fraction)
    for seconds, count in sorted(histogram.items()):
        rank -= count
        if rank <= 0:
            return round(seconds, 1)
    return None


def summarize(dates, days, hours, recent):
    week = Counter()
    flow_days, phase_days, spend_days = [], [], []
    for date, counts in zip(dates, days):
        week.update(counts)
        status = "yes"
        if counts["unrecorded"]:
            status = "partial" if counts["attempt"] else "no"
        daily = flow(counts, status)
        merged = daily["merged"]
        cost = counts["cost"]
        flow_days.append(dict(date=str(date), recorded=status, **daily,
                              rounds_landed=sum(group(counts, "round").values())))
        phase_days.append(dict(date=str(date), recorded=status, **means(counts)))
        spend_days.append(dict(date=str(date), cost_usd=round(cost, 4),
                               unknown_cost_runs=counts["unknown_cost"], merged=merged,
                               cost_per_merged=round(cost / merged, 4) if merged else None))

    costs = group(week, "cost")
    repos = []
    today_status = flow_days[-1]["recorded"]
    for repo in sorted({*costs, *group(week, "merged")}):
        today = flow(days[-1], today_status, repo)
        repos.append(dict(repo=repo, **today, merged_days=[d["merged", repo] for d in days]))
    first_gate = dict(passed=week["first_gate", "pass"], repaired=week["repaired"], ran=sum(group(week, "first_gate").values()))
    waits = group(week, "wait")
    tokens = {k: week["tokens", k] for k in TOKENS}
    tokens["unknown_runs"] = week["unknown_tokens"]
    return {
        "flow": dict(days=flow_days, hours=[dict(hour=i, **flow(c, today_status)) for i, c in enumerate(hours)],
                     repos=repos),
        "bottlenecks": dict(days=phase_days, mean_7d=means(week), gate_wait=dict(
            today_mean_s=phase_days[-1]["gate_wait_s"], median_s_7d=percentile(waits, .5),
            p95_s_7d=percentile(waits, .95))),
        "quality": dict(attempts=sum(group(week, "worked").values()),
                        opened=sum(group(week, "opened").values()), all_attempts=week["attempt"],
                        errors=week["error"], first_gate=first_gate, usage_limited=week["usage_limited"],
                        unrecorded=week["unrecorded"], reasons=ranked(group(week, "reason")),
                        stops=ranked(group(week, "stop"))),
        "spend": dict(days=spend_days, total_usd_7d=round(week["cost"], 4),
                      unknown_cost_runs_7d=week["unknown_cost"], tokens_7d=tokens if week["work"] else None,
                      repos=[dict(repo=k, cost_usd=round(costs[k], 4),
                                  unknown_cost_runs=week["unknown_cost", k]) for k in sorted(costs)]),
        "blocked": ranked(group(recent, "blocked")),
        "polls": dict(count=recent["poll"], errors=recent["exit_error"]),
    }


def prometheus(snapshot: dict) -> str:
    """Render the numeric snapshot fields as Prometheus text format 0.0.4."""
    lines = []
    names = set()

    def emit(name, help_text, value, **labels):
        if value is None:
            return
        name = "agent_factory_" + name
        if name not in names:
            lines.extend([f"# HELP {name} {help_text}", f"# TYPE {name} gauge"])
            names.add(name)
        suffix = ""
        if labels:
            def escape(s):
                return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            suffix = "{" + ",".join(f'{k}="{escape(v)}"' for k, v in labels.items()) + "}"
        lines.append(f"{name}{suffix} {int(value) if isinstance(value, bool) else value}")

    def today(section):
        days = obj(snapshot.get(section)).get("days")
        return obj(days[-1]) if days else {}

    live = obj(snapshot.get("now"))
    agents = Counter()
    for a in live.get("agents") or []:
        repo, phase = obj(a).get("repo"), obj(a).get("phase")
        if repo is not None and phase is not None:
            agents[repo, phase] += 1
    for (repo, phase), count in sorted(agents.items()):
        emit("agents", "Active agents by repository and phase.", count, repo=repo, phase=phase)
    emit("polling", "Workers currently polling.", live.get("polling"))
    for slots in ("run_slots", "gate_slots"):
        for key in ("used", "total"):
            emit(slots + "_" + key, f"{slots.split('_')[0].title()} slots {key}.",
                 obj(live.get(slots)).get(key))
    d = today("flow")
    for field, name in (("worked", "attempts"), ("opened", "opened"), ("merged", "merged"),
                        ("rounds_landed", "rounds")):
        emit(name + "_today", f"Today's {name}.", d.get(field))

    quality = obj(snapshot.get("quality"))
    emit("errors_7d", "Attempt errors in seven days.", quality.get("errors"))
    for key in ("passed", "repaired", "ran"):
        emit("first_gate_7d", "First gate counts in seven days.", obj(quality.get("first_gate")).get(key),
             result=key)
    for row in quality.get("stops") or []:
        emit("stops_7d", "Runs that asked for a person in seven days.", row.get("count"), reason=row["code"])
    finished = obj(obj(snapshot.get("flow")).get("finished_7d"))
    for key in ("worker", "person", "closed"):
        emit("finished_7d", "Merged by the worker or a person, or closed with no merged PR, in seven days.",
             finished.get(key), result=key)
    spend = obj(snapshot.get("spend"))
    emit("cost_usd_today", "Known cost today in USD.", today("spend").get("cost_usd"))
    emit("cost_usd_7d", "Known cost in seven days in USD.", spend.get("total_usd_7d"))
    emit("unknown_cost_runs_7d", "Runs with unknown cost in seven days.", spend.get("unknown_cost_runs_7d"))
    for k in TOKENS:
        emit("tokens_7d", "Reported tokens in seven days.", obj(spend.get("tokens_7d")).get(k), **{"class": k})
    mean = obj(obj(snapshot.get("bottlenecks")).get("mean_7d"))
    for k in PHASES:
        emit("mean_phase_seconds_7d", "Mean phase duration in seconds in seven days.", mean.get(k + "_s"), phase=k)
    for row in snapshot.get("blocked") or []:
        if obj(row).get("code") in ("budget", "slots", "trust", "credential", "other"):
            emit("blocked_24h", "Blocked ticks in 24 hours.", row.get("count"), reason=row["code"])
    polls = obj(snapshot.get("polls"))
    emit("polls_24h", "Idle polls in 24 hours.", polls.get("count"))
    emit("exit_errors_24h", "Runs with nonzero exit in 24 hours.", polls.get("errors"))
    emit("stale", "Whether the dashboard data is stale.", snapshot.get("stale"))
    attention = snapshot.get("attention")
    if attention is not None:
        groups = [a.get("items") for a in attention if obj(a).get("kind") == "needs_person"]
        if all(isinstance(items, list) for items in groups):
            emit("needs_person", "Items needing a person.", sum(map(len, groups)))
    return "\n".join(lines) + ("\n" if lines else "")
