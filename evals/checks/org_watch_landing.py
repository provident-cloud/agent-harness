#!/usr/bin/env python3
"""`bin/agent-worker` with worker.land_hours: the build rounds land together (class Landing).

Its own check, because org_watch_worker.py is slow already. The fake remote, gh, claude and
gate are the ones in that file: started here, it runs that file, which then runs the cases below.
Exit 0 pass, 1 fail, 77 when uv or git is unavailable.
"""
if "filled" not in globals():
    import os
    import runpy
    import sys
    from pathlib import Path

    os.environ["WORKER_CHECK_EXTRA"] = str(Path(__file__).resolve())
    runpy.run_path(str(Path(__file__).resolve().with_name("org_watch_worker.py")), run_name="__main__")
    sys.exit(1)  # That file ends with its own sys.exit.

NAMES = ("one", "two", "three", "four")


def some(name: str, n: int = 2, issues: list | None = None, path: str = "", **kw: object) -> list[str]:
    """n complete rounds, each with one change. path: they all change this file."""
    setup(name, issues=issues or [], **kw)
    return [change(f"round/{k}", "origin/next", path or f"{k}.txt", text=f"acme {k}\n",
                   when=f"2026-01-0{i + 1}T00:00:00Z") for i, k in enumerate(NAMES[:n])]


def green_trees() -> set[str]:
    path = OUT / "gate-green.txt"
    return set(path.read_text().split()) if path.exists() else set()


def exact_trees() -> bool:
    """THE rule: each merge into next has a tree that a full gate passed."""
    found = git(BARE, "log", "--first-parent", "--format=%T %s", "next").splitlines()
    made = [line.split(" ", 1)[0] for line in found if "acme/landing/" in line]
    return set(made) <= green_trees()


def land(mode: str = "commit", now: bool = False, limits: dict | None = None, later: bool = False,
         **extra: str) -> subprocess.CompletedProcess:
    """One tick. now: the time for the next landing has come. later: the pause after a fault is over."""
    if later:
        state = tries()
        for rec in (state.get("_land", {}), *state.get("_rounds", {}).values()):
            rec.pop("retry", None)
        TRIES.write_text(json.dumps(state))
    if now:
        state = tries()
        state.setdefault("_land", {}).pop("at", None)
        TRIES.write_text(json.dumps(state))
        for name in ("merged.json", "created.json"):
            (OUT / name).unlink(missing_ok=True)
    p = rounds(mode, {"land": 4, **(limits or {})}, **{"HARNESS_WORKER_RESOLVE_CONFLICTS": "1", **extra})
    check("land-exact-tree", exact_trees(), p.stdout + p.stderr)
    return p


def land_patched(line: str, look_later: bool = False) -> subprocess.CompletedProcess:
    """One tick, with this change to the worker. look_later: the pause after a failed look is over."""
    if look_later:
        state = tries()
        state["_land"]["look"][1] = 0
        TRIES.write_text(json.dumps(state))
    (OUT / "token").write_text("acme-app-token")
    p = run_patched(line, tick_env("commit", **{
        "HARNESS_POLICY": json.dumps({**POLICY, "worker": {"kind": "standard", "gate": "scripts/gate.sh",
                                                           "check": "scripts/check.sh", "rounds": "required"}}),
        "HARNESS_ROUND_LIMITS": '{"size": 0, "lines": 0, "hours": 0, "land": 4}',
        "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"}))
    take_works()
    return p


def in_next(*names: str) -> bool:
    """These rounds' files are in next, and no other round's."""
    files = git(BARE, "ls-tree", "--name-only", "next").split()
    return [k for k in NAMES if f"{k}.txt" in files] == list(names)


def alerts() -> list[str]:
    return [option(a, "--body") for a in calls("issue", "create")]


def record(name: str) -> dict:
    return tries().get("_rounds", {}).get(name, {})


def own_pr(head: str, **fields: object) -> dict:
    """PR #9 of round one into the base."""
    return {"number": 9, "state": "OPEN", "headRefName": "round/one", "baseRefName": "next", "isDraft": False,
            "isCrossRepository": False, "mergeable": "MERGEABLE", "headRefOid": head, "labels": [], **fields}


def edit_fixture(**fields: object) -> None:
    path = OUT / "fixture.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


with case("land-together"):
    heads = some("land-together")
    base = git(BARE, "rev-parse", "next")
    p = land(limits={"active": 2})
    created = calls("pr", "create")
    parents = next_parents()
    check("land-together", p.returncode == 0 and len(rows("gate")) == 1 and len(merges()) == len(created) == 1
          and parents == [base, rows("gate")[0]["head"]] and in_next("one", "two")
          and not has_round() and not has_round("two") and not rows("claude"), p.stdout + p.stderr)
    check("land-pr", option(created[0], "--title") == "Build rounds: one, two"
          and option(created[0], "--head").startswith("landing/") and not rows("gate")[0]["pr_open"]
          and "- `round/two`: #7" in option(created[0], "--body")
          and "landing/" not in git(BARE, "for-each-ref"), str(created))
    check("land-status", [s["sha"] for s in commit_statuses()] == merges())
    check("land-record", set(tries()["_land"]) <= {"at", "seen", "snap", "target", "gates", "moved"}
          and tries()["_land"]["snap"] == [], str(tries()))
    change("round/three", "origin/next", "three.txt")
    p = land()
    check("land-too-early", len(rows("gate")) == 1 and has_round("three"), p.stdout + p.stderr)
    p = land(now=True)
    check("land-again", len(rows("gate")) == 2 and in_next("one", "two", "three"), p.stdout + p.stderr)

with case("land-off"):  # without the setting, one round lands alone, in its own PR
    some("land-off")
    p = rounds(limits={"active": 2})
    check("land-off", len(merges()) == 1 and option(calls("pr", "create")[0], "--head") == "round/one"
          and has_round("two") and "_land" not in tries(), p.stdout + p.stderr)

with case("land-incomplete"):  # round two has an issue that can start: it waits, and work goes on
    some("land-incomplete", issues=[of(2, "two")])
    p = land()
    check("land-incomplete", in_next("one") and has_round("two") and len(rows("gate")) == 1, p.stdout + p.stderr)
    p = land()
    check("land-work-goes-on", agent_branches() == ["agent/issue-2"], p.stdout + p.stderr)

with case("land-due-by-size"):  # round one still has an issue: what is merged lands
    some("land-due-by-size", 1, issues=[of(1)])
    p = land(limits={"size": 1})
    check("land-due-by-size", in_next("one") and not rows("claude"), p.stdout + p.stderr)

with case("land-free-place"):  # a round that only waits for the landing holds no place
    some("land-free-place", 1, issues=[of(2, "two")])
    TRIES.write_text(json.dumps({"_land": {"at": time.time()}}))
    p = land(limits={"active": 1})
    check("land-free-place", agent_branches() == ["agent/issue-2"] and has_round("two") and has_round(),
          p.stdout + p.stderr)

with case("land-other-lane"):  # another lane lands now: this one works
    some("land-other-lane", 1, issues=[of(2, "two")])
    with (TRIES.parent / "agent-landing.lock").open("a") as held_lock:
        fcntl.flock(held_lock, fcntl.LOCK_EX)
        p = land(limits={"active": 1})
    check("land-other-lane", agent_branches() == ["agent/issue-2"] and not rows("gate"), p.stdout + p.stderr)

with case("land-late-work"):  # a PR merges into round one during the gate
    old, _ = some("land-late-work")
    late = change("late", old, "late.txt")
    p = land(TEST_GATE_PERSON="late", TEST_LATE_TREE=git(BARE, "rev-parse", f"{late}^{{tree}}"))
    files = git(BARE, "ls-tree", "--name-only", "next").split()
    check("land-late-work", in_next("one", "two") and "late.txt" not in files and has_round()
          and not has_round("two"), p.stdout + p.stderr)
    p = land(now=True)
    check("land-late-work-next", "late.txt" in git(BARE, "ls-tree", "--name-only", "next").split()
          and not has_round(), p.stdout + p.stderr)

with case("land-live-agent"):  # a run works on the landed round: its branch stays
    some("land-live-agent", 1, issues=[of(1)])
    claims = TRIES.parent / "agent-claims"
    claims.mkdir()
    with (claims / "issue-1.lock").open("a") as held_lock:
        fcntl.flock(held_lock, fcntl.LOCK_EX)
        p = land(limits={"size": 1})
    check("land-live-agent", in_next("one") and has_round(), p.stdout + p.stderr)

# The gates for one bad round: all; then without the newest, and so on, until one is green.
for bad, gates, good in (("three", 2, ("one", "two")), ("one", 4, ("two", "three"))):
    with case(f"land-bad-{bad}"):
        some(f"land-bad-{bad}", 3)
        p = land(TEST_GATE_BAD=f"{bad}.txt")
        check(f"land-bad-{bad}", in_next(*good) and len(rows("gate")) == gates and len(merges()) == 1
              and has_round(bad) and record(bad)["tries"] == 1 and "bad" in record(bad)
              and not alerts() and not rows("claude"), p.stdout + p.stderr)

with case("land-bad-only"):  # one round: the rest is the base
    some("land-bad-only", 1)
    p = land(TEST_GATE_BAD="one.txt")
    check("land-bad-only", in_next() and len(rows("gate")) == 2 and record("one")["tries"] == 1
          and "rounds" not in tries()["_land"], p.stdout + p.stderr)
    p = land(TEST_GATE_BAD="one.txt")
    prompt = option(rows("claude")[0]["argv"], "-p")
    check("land-repair", len(rows("claude")) == 1 and len(rows("check")) == 1 and "gate line 49" in prompt
          and "are not here" in prompt and "a person reads" not in prompt and record("one") == {"tries": 1}
          and git(BARE, "show", "round/one:work.txt") == "fixed the acme issue", p.stdout + p.stderr)
    p = land(now=True)
    check("land-repaired", in_next("one") and len(rows("gate")) == 3 and "one" not in tries()["_rounds"],
          p.stdout + p.stderr)

with case("land-bad-together"):  # each is good alone
    some("land-bad-together")
    p = land(TEST_GATE_BAD="one.txt+two.txt")
    check("land-bad-together", in_next("one") and len(rows("gate")) == 2 and record("two")["tries"] == 1,
          p.stdout + p.stderr)

with case("land-two-bad"):  # no single cause: then half, and no tree is gated again
    some("land-two-bad")
    p = land(TEST_GATE_BAD="one.txt two.txt")
    first = (in_next(), len(rows("gate")), tries().get("_rounds", {}), tries()["_land"].get("take"))
    p = land(TEST_GATE_BAD="one.txt two.txt")
    check("land-two-bad", first == (True, 4, {}, 1) and len(rows("gate")) == 4
          and record("one")["tries"] == 1 and record("two") == {} and not alerts(), f"{first} {p.stdout + p.stderr}")

with case("land-base-red"):
    some("land-base-red")
    p = land(TEST_GATE_FAIL="1", HARNESS_NOTIFY='["acme-lead"]')
    check("land-base-red", in_next() and len(rows("gate")) == 4 and not tries().get("_rounds"),
          p.stdout + p.stderr)
    check("land-base-red-alert", len(alerts()) == 1 and alerts()[0].startswith("@acme-lead ")
          and "fails its own full gate" in alerts()[0] and "gate line 49" in alerts()[0], str(alerts()))
    p = land()
    check("land-alert-waits", len(rows("gate")) == 4 and "#77 waits" in p.stdout and len(alerts()) == 1,
          p.stdout + p.stderr)
    change("next", "origin/next", "fix.txt", merge=False)
    p = land()
    check("land-alert-base-moved", in_next("one", "two") and len(rows("gate")) == 5
          and [a[2] for a in calls("issue", "close")] == ["77"], p.stdout + p.stderr)

with case("land-third-blame"):  # the agent finds no cause: no new gate, and in the end a person
    some("land-third-blame", 1)
    for k in range(3):
        p = land(now=True, TEST_GATE_BAD="one.txt") if k else land(TEST_GATE_BAD="one.txt")
        early = human_label()
        p = land("nothing", TEST_GATE_BAD="one.txt")
    check("land-third-blame", not early and human_label() and len(rows("gate")) == 2 and len(rows("claude")) == 2
          and record("one") == {"tries": 0} and "red" not in tries()["_land"]["seen"].values()
          and "red gate with it" in posts()[-1], p.stdout + p.stderr)

with case("land-held"):
    head, _ = some("land-held")
    edit_fixture(prs=[own_pr(head, labels=[{"name": "agent:needs-human"}])])
    p = land()
    check("land-held", in_next("two") and has_round(), p.stdout + p.stderr)

with case("land-testing-label"):  # GitHub closes PR #9 in the end; the fake one does not
    head, _ = some("land-testing-label")
    edit_fixture(prs=[own_pr(head)])
    p = land()
    check("land-testing-label", in_next("one", "two") and testing_label() == ["+9", "-9"]
          and has_round() and not has_round("two"), p.stdout + p.stderr)

with case("land-conflict"):  # two rounds change one file: the first lands, an agent repairs the other
    some("land-conflict", path="work.txt")
    p = land()
    check("land-conflict", git(BARE, "show", "next:work.txt") == "acme one" and has_round("two")
          and len(rows("gate")) == 1, p.stdout + p.stderr)
    p = land("resolve")
    check("land-conflict-repair", len(rows("claude")) == 1 and len(rows("check")) == 1 and len(rows("gate")) == 1
          and git(BARE, "show", "round/two:work.txt") == "acme base and PR"
          and "bad" not in record("two") and "repairs" not in record("two"), p.stdout + p.stderr)
    p = land(now=True)
    check("land-conflict-lands", git(BARE, "show", "next:work.txt") == "acme base and PR"
          and not has_round("two"), p.stdout + p.stderr)

with case("land-conflict-off"):
    some("land-conflict-off", 1, path="work.txt")
    change("next", "origin/next", "work.txt", merge=False)
    p = land(HARNESS_WORKER_RESOLVE_CONFLICTS="0")
    check("land-conflict-off", human_label() and not rows("claude") and not rows("gate"), p.stdout + p.stderr)

with case("land-conflict-tries"):
    head, = some("land-conflict-tries", 1, path="work.txt")
    change("next", "origin/next", "work.txt", merge=False)
    seen = []
    for _ in range(3):
        p = land("resolve-markers", later=bool(seen))
        seen.append(human_label())
    check("land-conflict-tries", seen == [False, False, True] and len(rows("claude")) == 3
          and git(BARE, "rev-parse", "round/one") == head and "repairs" not in record("one"), p.stdout + p.stderr)

with case("land-usage-limit"):  # not the round's fault: it uses no try
    some("land-usage-limit", 1, path="work.txt")
    change("next", "origin/next", "work.txt", merge=False)
    p = land("usage-limit")
    check("land-usage-limit", record("one")["repairs"] == 0 and not human_label(), p.stdout + p.stderr)

with case("land-base-moves-same-tree"):
    some("land-base-moves-same-tree")
    p = land(TEST_GATE_PERSON="land")
    check("land-base-moves-same-tree", in_next("one", "two") and len(rows("gate")) == 1
          and git(BARE, "log", "-1", "--format=%s", "next^") == "Acme base fix", p.stdout + p.stderr)

with case("land-person-merges-one"):  # by hand, during the gate: no new gate for the same tree
    some("land-person-merges-one")
    p = land(TEST_GATE_PERSON="merge")
    check("land-person-merges-one", in_next("one", "two") and len(rows("gate")) == 1 and not has_round()
          and not has_round("two"), p.stdout + p.stderr)

with case("land-base-moves"):
    some("land-base-moves")
    p = land(TEST_GATE_PERSON="change-once")
    check("land-base-moves", in_next("one", "two") and len(rows("gate")) == 2 and len(merges()) == 1,
          p.stdout + p.stderr)

with case("land-base-always-moves"):
    some("land-base-always-moves")
    p = land(TEST_GATE_PERSON="change")
    check("land-base-always-moves", in_next() and len(rows("gate")) == 5 and not merges()
          and len(alerts()) == 1 and "moved during" in alerts()[0], p.stdout + p.stderr)

with case("land-stops-gate"):  # the base moved: the result is of no use
    some("land-stops-gate")
    p = land(TEST_GATE_PERSON="change-once", TEST_GATE_HANG="once", AGENT_WORKER_ROUND_CHECK="1")
    check("land-stops-gate", in_next("one", "two") and len(rows("gate")) == 2 and grandchild_dead(),
          p.stdout + p.stderr)

with case("land-base-moves-before-merge"):  # after the green gate, while this run waits to merge
    some("land-base-moves-before-merge")
    (OUT / "token").write_text("acme-app-token")
    env = tick_env("commit", **{
        "HARNESS_POLICY": json.dumps({**POLICY, "worker": {"kind": "standard", "gate": "scripts/gate.sh",
                                                           "check": "scripts/check.sh", "rounds": "required"}}),
        "HARNESS_ROUND_LIMITS": '{"size": 0, "lines": 0, "hours": 0, "land": 4}',
        "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"})
    with (TRIES.parent / "agent-merge.lock").open("a") as held_lock:
        fcntl.flock(held_lock, fcntl.LOCK_EX)
        run_now = subprocess.Popen([WORKER_PYTHON, str(TARGET / "bin/agent-worker")], cwd=REPO, env=env,
                                   text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        wait_for(lambda: TRIES.exists() and "green" in tries().get("_land", {}).get("seen", {}).values(), 60)
        change("next", "origin/next", "other.txt", merge=False)
    text = run_now.communicate(timeout=90)[0]
    take_works()
    check("land-base-moves-before-merge", len(rows("gate")) == 2 and len(merges()) == 1 and in_next("one", "two")
          and exact_trees(), text)

with case("land-timeouts"):
    some("land-timeouts", 1)
    for _ in range(3):
        before = alerts()
        p = land(TEST_GATE_HANG="1", AGENT_WORKER_GATE_TIMEOUT="4")
    check("land-timeouts", not before and len(alerts()) == 1 and "timed out 3 times" in alerts()[0]
          and "do not merge it by hand" in alerts()[0] and len(rows("gate")) == 3
          and "_rounds" not in tries() and grandchild_dead(), p.stdout + p.stderr)
    p = land(now=True)
    check("land-timeouts-wait", len(rows("gate")) == 3, p.stdout + p.stderr)
    edit_fixture(states={"77": {"state": "CLOSED"}})
    p = land()
    check("land-timeouts-released", in_next("one") and len(rows("gate")) == 4, p.stdout + p.stderr)

with case("land-trusted-path"):  # it lands as without the setting: alone, by a person
    some("land-trusted-path", 1)
    change("round/two", "origin/next", ".github/workflows/ci.yml")
    p = land()
    (OUT / "merged.json").unlink()  # the next PR has the same number here
    q = land()
    check("land-trusted-path", in_next("one") and has_round("two") and len(rows("gate")) == 2
          and len(merges()) == 1 and human_label(), p.stdout + p.stderr + q.stdout + q.stderr)

with case("land-blocked"):  # round one waits for its protected PR: the other one lands
    some("land-blocked")
    edit_fixture(prs=[pr_into("one")])
    p = land()
    check("land-blocked", in_next("two") and has_round() and len(rows("gate")) == 1 and len(asks(20)[0]) == 1,
          p.stdout + p.stderr)
    p = land(now=True)
    check("land-blocked-waits", in_next("two") and len(rows("gate")) == 1, p.stdout + p.stderr)
    edit_fixture(prs=[])
    p = land(now=True)
    check("land-blocked-ends", in_next("one", "two"), p.stdout + p.stderr)

with case("land-blocked-in-gate"):  # it opens during the gate: the rest is gated again
    some("land-blocked-in-gate")
    edit_fixture(gate_prs=[pr_into("one")])
    p = land()
    check("land-blocked-in-gate", in_next("two") and has_round() and len(rows("gate")) == 2, p.stdout + p.stderr)

with case("land-blocked-merged-in-gate"):  # a person merges it during the gate: round one without it must not land
    old, _ = some("land-blocked-merged-in-gate")
    late = change("late", old, ".github/workflows/ci.yml")
    p = land(TEST_GATE_PERSON="late", TEST_LATE_TREE=git(BARE, "rev-parse", f"{late}^{{tree}}"))
    check("land-blocked-merged-in-gate", in_next("two") and has_round() and len(rows("gate")) == 2, p.stdout + p.stderr)
    (OUT / "merged.json").unlink()
    p = land()  # its changes are a person's: it has its own gate and PR
    check("land-blocked-merged-alone", in_next("two") and len(rows("gate")) == 3 and human_label(), p.stdout + p.stderr)

with case("land-blocked-put-back"):  # the same, and then only the protected file is put back
    old, _ = some("land-blocked-put-back")
    change("late", old, ".github/workflows/ci.yml", merge=False)
    late = change("late", "origin/late", "source.txt", merge=False)
    then = change("then", old, "source.txt", merge=False)
    p = land(TEST_GATE_PERSON="late", TEST_LATE_TREE=git(BARE, "rev-parse", f"{late}^{{tree}}"),
             TEST_LATE_THEN=git(BARE, "rev-parse", f"{then}^{{tree}}"))
    check("land-blocked-put-back", in_next("two") and has_round(), p.stdout + p.stderr)

with case("land-blocked-from-base"):  # the PR has its protected change from the base branch
    old, _ = some("land-blocked-from-base")
    change("next", "origin/next", "Makefile", merge=False)
    git(REPO, "fetch", "-q", "origin")
    git(REPO, "checkout", "-q", "--detach", old)
    git(REPO, "merge", "-q", "--no-ff", "-m", "Merge next", "origin/next")
    git(REPO, "push", "-q", "origin", "HEAD:refs/heads/late")
    git(REPO, "checkout", "-q", "main")
    late = change("late", "origin/late", "source.txt", merge=False)
    p = land(TEST_GATE_PERSON="late", TEST_LATE_TREE=git(BARE, "rev-parse", f"{late}^{{tree}}"), TEST_LATE_SIDE=late)
    check("land-blocked-from-base", in_next("two") and has_round(), p.stdout + p.stderr)

with case("land-late-file-name"):  # a name that is not UTF-8 comes and goes in round one: the other one lands
    old, _ = some("land-late-file-name")
    blob = git(BARE, "rev-parse", "next:work.txt")
    tree = subprocess.run([REAL_GIT, "mktree", "-z"], cwd=REPO, env=GENV, check=True, capture_output=True,
                          input=f"100644 blob {blob}\t".encode() + b"bad\xff.txt\0").stdout.decode().strip()
    p = land(TEST_GATE_PERSON="late", TEST_LATE_TREE=tree, TEST_LATE_THEN=git(BARE, "rev-parse", f"{old}^{{tree}}"))
    check("land-late-file-name", in_next("two") and has_round(), p.stdout + p.stderr)

for name in ("fail", "empty"):
    with case(f"land-look-{name}"):  # no complete list of PRs: nothing lands, and the lanes work on
        some(f"land-look-{name}", issues=[of(3, "three")])
        p = land(TEST_FRESH=name)
        check(f"land-look-{name}", p.returncode == 0 and in_next() and not rows("gate") and tries()["_land"]["look"][0] == 1
              and agent_branches() == ["agent/issue-3"], p.stdout + p.stderr)

with case("land-gate-edited"):  # a round that changes the gate must not stop the others
    some("land-gate-edited", 1)
    change("round/two", "origin/next", "scripts/gate.sh", text=GATE + "# loosened\n")
    p = land()
    check("land-gate-edited", in_next("one") and has_round("two"), p.stdout + p.stderr)

with case("land-refused"):
    some("land-refused")
    for _ in range(3):
        p = land(TEST_MERGE_FAIL="403")
    check("land-refused", len(rows("gate")) == 1 and len(merges()) == 3 and len(set(merges())) == 1
          and len(calls("pr", "create")) == 1 and len(alerts()) == 1 and "PR #1" in alerts()[0]
          and "landing/" in git(BARE, "for-each-ref"), p.stdout + p.stderr)
    edit_fixture(states={"77": {"state": "CLOSED"}})
    (OUT / "created.json").unlink()
    p = land()
    check("land-refused-released", in_next("one", "two") and len(rows("gate")) == 1
          and "landing/" not in git(BARE, "for-each-ref"), p.stdout + p.stderr)

with case("land-killed-in-gate"):  # the next run takes the same rounds at the same commits
    heads = some("land-killed-in-gate")
    (OUT / "token").write_text("acme-app-token")
    with worker(HARNESS_POLICY=json.dumps({**POLICY, "worker": {
            "kind": "standard", "gate": "scripts/gate.sh", "check": "scripts/check.sh", "rounds": "required"}}),
            HARNESS_ROUND_LIMITS='{"size": 0, "lines": 0, "hours": 0, "land": 4}', HARNESS_AUTO_MERGE=AUTO,
            TEST_GATE_HANG="1") as proc:
        wait_for(lambda: (OUT / "grandchild.pid").exists(), 60)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
    take_works()
    change("round/three", "origin/next", "three.txt")
    kept = tries()["_land"]["rounds"]
    p = land()
    check("land-killed-in-gate", kept == [["one", heads[0]], ["two", heads[1]]] and grandchild_dead()
          and in_next("one", "two") and len(rows("gate")) == 2
          and rows("gate")[0]["head"] == rows("gate")[1]["head"], p.stdout + p.stderr)

with case("land-stopped-before-pr"):  # after the push: the same commit, and no new gate
    some("land-stopped-before-pr")
    p = land(TEST_PR_FAIL="1")
    failed = p.returncode
    p = land(later=True)
    check("land-stopped-before-pr", failed == 1 and in_next("one", "two") and len(rows("gate")) == 1
          and "landing/" not in git(BARE, "for-each-ref"), p.stdout + p.stderr)

with case("land-stopped-after-merge"):  # before its own records: the next run cleans up
    some("land-stopped-after-merge")
    (OUT / "token").write_text("acme-app-token")
    env = tick_env("commit", **{
        "HARNESS_POLICY": json.dumps({**POLICY, "worker": {"kind": "standard", "gate": "scripts/gate.sh",
                                                           "check": "scripts/check.sh", "rounds": "required"}}),
        "HARNESS_ROUND_LIMITS": '{"size": 0, "lines": 0, "hours": 0, "land": 4}',
        "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"})
    p = run_patched("w.Landing.end = boom", env)
    take_works()
    merged_now = in_next("one", "two") and has_round() and has_round("two")
    p = land(later=True)
    check("land-stopped-after-merge", merged_now and len(merges()) == 1 and len(rows("gate")) == 1
          and not has_round() and not has_round("two") and "rounds" not in tries()["_land"], p.stdout + p.stderr)

with case("land-exact-tree-guard"):  # a tree that is not recorded green is never merged
    some("land-exact-tree-guard", 1)
    p = land(TEST_GATE_DIRTY="1")
    check("land-exact-tree-guard", not merges() and in_next() and len(alerts()) == 1, p.stdout + p.stderr)

for name, extra in (("in-repair", {"TEST_CLAUDE_DELETES": "round/one"}), ("before-push", {"TEST_RACE_DELETE": "round/one"})):
    with case(f"land-deleted-{name}"):  # a person deletes the round: the repair must not make it again
        some(f"land-deleted-{name}", 1)
        land(TEST_GATE_BAD="one.txt")
        p = land(**extra)
        check(f"land-deleted-{name}", p.returncode == 0 and len(rows("claude")) == 1 and not has_round()
              and "nothing pushed" in p.stdout and not human_label() and not calls("pr", "create"),
              p.stdout + p.stderr)

for name in ("push", "pr"):
    with case(f"land-fault-{name}"):  # the lanes go on with other work, and in the end a person hears of it
        some(f"land-fault-{name}", issues=[of(3, "three")])
        extra = {"TEST_PR_FAIL": "1"} if name == "pr" else {}
        if name == "push":
            hook = BARE / "hooks/pre-receive"
            hook.parent.mkdir(exist_ok=True)
            hook.write_text("#!/bin/sh\nwhile read a b c; do case $c in refs/heads/landing/*) echo acme rule; "
                            "exit 1;; esac; done\n")
            hook.chmod(0o755)
        first = land(**extra)
        early = len(rows("claude"))
        p = land()  # in the pause
        check(f"land-fault-{name}-work", first.returncode == 1 and early == 0 and len(rows("claude")) == 1
              and p.returncode == 0, first.stdout + first.stderr + p.stdout + p.stderr)
        for _ in range(2):
            before = alerts()
            p = land(later=True, **extra)
        check(f"land-fault-{name}-alert", not before and len(alerts()) == 1 and "failed 3 times" in alerts()[0]
              and len(rows("gate")) == 1 and "rounds" not in tries()["_land"], p.stdout + p.stderr)
        p = land("is_error", later=True)
        check(f"land-fault-{name}-waits", "#77 waits" in p.stdout and len(alerts()) == 1, p.stdout + p.stderr)

with case("land-fault-look"):  # a fault before the landing: the run does its other work
    some("land-fault-look", 1, issues=[of(2, "two")])
    p = land_patched("w.Landing.__init__ = boom")
    check("land-fault-look", p.returncode == 0 and agent_branches() == ["agent/issue-2"]
          and "could not look for work" in p.stderr, p.stdout + p.stderr)

with case("land-fault-look-alert"):  # nothing lands while it goes on: in the end a person hears of it
    some("land-fault-look-alert")
    for wait, count in ((False, 1), (False, 1), (True, 2)):  # the lanes look all the time: one for each pause
        p = land_patched("w.Landing.settle = boom", look_later=wait)
        check("land-fault-look-counts", tries()["_land"]["look"][0] == count and not alerts(), p.stdout + p.stderr)
    p = land_patched("w.Landing.settle = boom", look_later=True)
    check("land-fault-look-alert", len(alerts()) == 1 and "could not look for work 3 times" in alerts()[0]
          and "acme" in alerts()[0] and tries()["_land"]["alert"][0] == 77 and "look" not in tries()["_land"],
          p.stdout + p.stderr)
    p = land_patched("w.Landing.__init__ = boom")
    check("land-fault-look-once", len(alerts()) == 1 and "look" not in tries()["_land"], p.stdout + p.stderr)

with case("land-fault-look-ends"):  # a look without a fault: the count starts again
    some("land-fault-look-ends", 1)
    TRIES.write_text(json.dumps({"_land": {"look": [2, 1]}}))
    p = land()
    check("land-fault-look-ends", in_next("one") and "look" not in tries()["_land"], p.stdout + p.stderr)

with case("land-snap-gone"):  # git no longer has a commit of the last landing
    some("land-snap-gone")
    TRIES.write_text(json.dumps({"_land": {"at": 1, "snap": [["gone", "1" * 40]]}}))
    p = land()
    check("land-snap-gone", p.returncode == 0 and in_next("one", "two"), p.stdout + p.stderr)

with case("land-alert-fetch"):  # the base cannot be read for the alert: no issue, so no second one later
    some("land-alert-fetch")
    TRIES.write_text(json.dumps({"_land": {"at": 1, "look": [2, 1]}}))
    p = land_patched("w.Landing.settle = w.base_commit = boom")
    check("land-alert-fetch", not alerts() and "no alert" in p.stderr, p.stdout + p.stderr)
    p = land_patched("w.Landing.settle = boom", look_later=True)
    check("land-alert-fetch-later", len(alerts()) == 1, p.stdout + p.stderr)

for name, error, lands in (
        ("gone", "GraphQL: Could not resolve to an issue or pull request with the number of 77.", True),
        ("no-answer", "net/http: TLS handshake timeout", False)):
    with case(f"land-alert-{name}"):
        some(f"land-alert-{name}", 1, issues=[of(2, "two")])
        TRIES.write_text(json.dumps({"_land": {"at": 1, "alert": [77, git(BARE, "rev-parse", "next")]}}))
        p = land(TEST_ALERT_VIEW_FAIL=error)
        check(f"land-alert-{name}", p.returncode == 0 and in_next(*(("one",) if lands else ()))
              and len(rows("claude")) == (not lands) and ("alert" in tries()["_land"]) != lands, p.stdout + p.stderr)

with case("land-log-of-its-round"):  # the last red gate was for round two, but round one is blamed
    some("land-log-of-its-round")
    land(TEST_GATE_BAD="one.txt two.txt")
    p = land(TEST_GATE_BAD="one.txt two.txt")
    check("land-log-of-its-round", "cause: one.txt" in record("one")["bad"][0]
          and "cause: two.txt" not in record("one")["bad"][0], str(record("one")))
    p = land("nothing", TEST_GATE_BAD="one.txt two.txt")
    prompt = option(rows("claude")[0]["argv"], "-p")
    check("land-repair-prompt", "The gate `scripts/gate.sh` fails" in prompt and "Do not run the gate" in prompt
          and "cause: one.txt" in prompt, prompt)

with case("land-old-log"):  # an alert about something else does not show an old red gate
    some("land-old-log")
    land(TEST_GATE_BAD="two.txt")
    git(BARE, "update-ref", "-d", "refs/heads/round/two")
    change("round/three", "origin/next", "three.txt")
    for k in range(3):
        p = land(now=k == 0, TEST_MERGE_FAIL="403")
    check("land-old-log", len(alerts()) == 1 and "was not merged" in alerts()[0] and "cause:" not in alerts()[0],
          str(alerts()))

for name, held in (("draft", {"isDraft": True}),
                   ("review", {"latestReviews": [{"state": "CHANGES_REQUESTED"}]})):
    with case(f"land-own-pr-{name}"):  # as without the setting: a person holds this round
        head, _ = some(f"land-own-pr-{name}")
        edit_fixture(prs=[own_pr(head, **held)])
        p = land()
        check(f"land-own-pr-{name}", in_next("two") and has_round() and len(rows("gate")) == 1, p.stdout + p.stderr)

for person in ("hold", "reset"):
    with case(f"land-taken-out-{person}"):  # during the gate: the other round is gated again, alone
        some(f"land-taken-out-{person}")
        p = land(TEST_GATE_PERSON=person)
        check(f"land-taken-out-{person}", in_next("two") and has_round() and len(rows("gate")) == 2
              and len(merges()) == 1, p.stdout + p.stderr)

with case("land-trusted-guard"):  # the first look misses the file: merge() still refuses
    some("land-trusted-guard", 1)
    change("round/two", "origin/next", ".github/workflows/ci.yml")
    (OUT / "token").write_text("acme-app-token")
    p = run_patched("w.Landing.needs_person = lambda *a: []", tick_env("commit", **{
        "HARNESS_POLICY": json.dumps({**POLICY, "worker": {"kind": "standard", "gate": "scripts/gate.sh",
                                                           "check": "scripts/check.sh", "rounds": "required"}}),
        "HARNESS_ROUND_LIMITS": '{"size": 0, "lines": 0, "hours": 0, "land": 4}',
        "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0"}))
    take_works()
    check("land-trusted-guard", not merges() and in_next() and len(alerts()) == 1
          and "a person must merge PR #1" in alerts()[0], p.stdout + p.stderr)

with case("land-time-for-one-gate"):  # the second gate would have too little time: a later run has it
    some("land-time-for-one-gate")
    p = land(TEST_GATE_BAD="two.txt", AGENT_WORKER_GATE_TIMEOUT="60",
             HARNESS_WORKER_DEADLINE=str(time.time() + 300 + 50))
    one = (len(rows("gate")), "slow" in tries()["_land"], ends()[-1])
    p = land(TEST_GATE_BAD="two.txt")
    check("land-time-for-one-gate", one == (1, False, "round: infra_error/no_gate_time") and in_next("one")
          and len(rows("gate")) == 2, f"{one} {p.stdout + p.stderr}")

# -------------------------------------------------------- required checks of the base branch
CI = 15368
RUNS, GREEN, RED = [["ci", CI, ""]], [["ci", CI, "success"]], [["ci", CI, "failure"]]


def needs_checks(name: str, checks: list = RUNS, **kw: object) -> list[str]:
    """Two complete rounds, and a base branch that requires the check `ci`."""
    heads = some(name, **kw)
    edit_fixture(required=[["ci", CI]], checks=checks)
    return heads


def land_waits(p: subprocess.CompletedProcess) -> bool:
    """The landing goes on in a later run: nothing merged, no failure counted and nobody asked."""
    rec = tries()["_land"]
    return (p.returncode == 0 and "waits for required checks" in p.stdout and in_next() and not alerts()
            and "refused" not in rec and "retry" not in rec and len(rec["rounds"]) == 2)


def start_land(**extra: str) -> subprocess.Popen:
    """One tick that goes on while the case does something, and waits long for the checks."""
    (OUT / "token").write_text("acme-app-token")
    return subprocess.Popen([WORKER_PYTHON, str(TARGET / "bin/agent-worker")], cwd=REPO, text=True, env=tick_env(
        "commit", **{
            "HARNESS_POLICY": json.dumps({**POLICY, "worker": {"kind": "standard", "gate": "scripts/gate.sh",
                                                               "check": "scripts/check.sh", "rounds": "required"}}),
            "HARNESS_ROUND_LIMITS": '{"size": 0, "lines": 0, "hours": 0, "land": 4}',
            "HARNESS_AUTO_MERGE": AUTO, "AGENT_WORKER_MERGE_WAIT": "0",
            "AGENT_WORKER_CHECKS_STAY": "60", "AGENT_WORKER_CHECKS_POLL": "0.2", **extra}),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def looks() -> int:
    """How often the runs read the check runs of a commit."""
    return sum("/check-runs" in a[-1] for a in calls("api", "--paginate", "--slurp"))


def age_wait() -> None:
    state = tries()
    state["_land"]["checks"]["since"] = time.time() - 3601
    TRIES.write_text(json.dumps(state))


with case("land-checks-pending"):  # while they run, the lanes do other work
    needs_checks("land-checks-pending", issues=[of(3, "three"), of(4, "four")])
    p = land()
    head = tries()["_land"]["checks"]["head"]
    check("land-checks-pending", land_waits(p) and not merges() and len(calls("pr", "create")) == 1
          and "when the required checks pass" in option(calls("pr", "create")[0], "--body")
          and ends() == ["round: deferred/checks_pending"], p.stdout + p.stderr)
    landing_pr = (OUT / "created.json").read_text()
    p = land(limits={"active": 3})
    check("land-checks-other-work", land_waits(p) and agent_branches() == ["agent/issue-3"]
          and len(calls("pr", "create", "--base", "next")) == 1 and len(rows("gate")) == 1, p.stdout + p.stderr)
    edit_fixture(checks=GREEN)
    (OUT / "merged.json").unlink()  # PR #1 is the landing's again, not that of issue 3
    (OUT / "created.json").write_text(landing_pr)
    p = land(limits={"active": 3})
    check("land-checks-green", in_next("one", "two") and head in merges() and len(rows("gate")) == 1
          and not alerts() and not {"checks", "branch", "rounds"} & set(tries()["_land"]), p.stdout + p.stderr)

for name, last in (("green", GREEN), ("failed", RED)):
    with case(f"land-checks-stay-{name}"):  # one run waits itself; the base lock and the PR lock are free
        needs_checks(f"land-checks-stay-{name}")
        edit_fixture(checks_steps=[RUNS, "502", RUNS, last])
        p = land(AGENT_WORKER_CHECKS_STAY="60")
        check(f"land-checks-stay-{name}", p.returncode == 0 and len(rows("gate")) == 1
              and in_next(*(("one", "two") if name == "green" else ())) and len(alerts()) == (name == "failed"),
              p.stdout + p.stderr)

with case("land-checks-locks"):  # during the wait other runs can open PRs into rounds
    needs_checks("land-checks-locks")
    run_now = start_land()
    wait_for(lambda: TRIES.exists() and "checks" in tries().get("_land", {}), 60)
    free = []
    for lock_name in ("agent-merge", "agent-open-pr"):
        with (TRIES.parent / f"{lock_name}.lock").open("a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)  # It raises when the run holds it.
            free.append(lock_name)
    base = change("next", "origin/next", "person.txt", merge=False)  # The base moves in the wait.
    edit_fixture(checks=GREEN)
    text = run_now.communicate(timeout=90)[0]
    take_works()
    check("land-checks-locks", len(free) == 2 and in_next("one", "two") and len(rows("gate")) == 2
          and len(merges()) == 1 and next_parents() == [base, merges()[0]] and exact_trees(), text)

with case("land-checks-base-moved"):  # green checks of the old commit do not merge the new one
    needs_checks("land-checks-base-moved")
    first = land_waits(land())
    old = tries()["_land"]["checks"]["head"]
    base = change("next", "origin/next", "person.txt", merge=False)
    edit_fixture(checks=GREEN, checks_sha=old)
    p = land()
    new = tries()["_land"]["checks"]["head"]
    check("land-checks-base-moved", first and land_waits(p) and not merges() and len(rows("gate")) == 2 and new != old
          and git(BARE, "for-each-ref", "--format=%(objectname)", "refs/heads/landing/") == new, p.stdout + p.stderr)
    edit_fixture(checks_sha=new)
    p = land()
    check("land-checks-new-head", merges() == [new] and next_parents() == [base, new] and in_next("one", "two"),
          p.stdout + p.stderr)

with case("land-checks-no-time"):  # the base moves in the wait: a later run has the time for the gate
    needs_checks("land-checks-no-time")
    land()
    before = looks()
    edit_fixture(checks_steps=["502", RUNS, RUNS])  # not known: so the run takes the landing, and then it waits
    run_now = start_land(AGENT_WORKER_GATE_TIMEOUT="60", HARNESS_WORKER_DEADLINE=str(time.time() + 300 + 50))
    wait_for(lambda: looks() >= before + 3, 60)
    change("next", "origin/next", "person.txt", merge=False)
    text = run_now.communicate(timeout=90)[0]
    take_works()
    check("land-checks-no-time", len(rows("gate")) == 1 and ends()[-1] == "round: infra_error/no_gate_time"
          and "slow" not in tries()["_land"], text)
    edit_fixture(checks=GREEN)
    p = land()
    check("land-checks-time-later", in_next("one", "two") and len(rows("gate")) == 2, p.stdout + p.stderr)

with case("land-checks-failed"):  # a person hears of it, and no round is blamed
    needs_checks("land-checks-failed", checks=RED)
    p = land(HARNESS_NOTIFY='["acme-lead"]')
    check("land-checks-failed", in_next() and not merges() and len(alerts()) == 1 and alerts()[0].startswith("@acme-lead ")
          and "PR #1 is not merged" in alerts()[0] and "`ci` ended with failure" in alerts()[0]
          and not tries().get("_rounds") and ends() == ["round: needs_person/checks_failed"]
          and "landing/" in git(BARE, "for-each-ref") and "checks" not in tries()["_land"], p.stdout + p.stderr)
    p = land()
    check("land-checks-failed-waits", "#77 waits" in p.stdout and len(alerts()) == 1 and not merges(), p.stdout + p.stderr)
    edit_fixture(states={"77": {"state": "CLOSED"}}, checks=GREEN)
    (OUT / "created.json").unlink()
    p = land()
    check("land-checks-released", in_next("one", "two") and len(rows("gate")) == 1
          and "landing/" not in git(BARE, "for-each-ref"), p.stdout + p.stderr)

with case("land-checks-late"):  # it never starts
    needs_checks("land-checks-late", checks=[])
    first = land_waits(land())
    age_wait()
    p = land()
    check("land-checks-late", first and in_next() and len(alerts()) == 1 and "`ci` has not started" in alerts()[0]
          and "after 60 minutes" in alerts()[0] and ends()[-1] == "round: needs_person/checks_late", p.stdout + p.stderr)

with case("land-checks-closed"):  # a person closed the PR: green checks do not merge it, and no new PR opens
    needs_checks("land-checks-closed")
    land()
    edit_fixture(checks=GREEN, view={"state": "CLOSED"})
    p = land()
    check("land-checks-closed", in_next() and not merges() and len(calls("pr", "create")) == 1 and len(alerts()) == 1
          and "PR #1 was closed" in alerts()[0] and ends()[-1] == "round: needs_person/pr_closed", p.stdout + p.stderr)

with case("land-checks-closed-base-moved"):  # the same when the base moves: before the next look, and again later
    needs_checks("land-checks-closed-base-moved")
    land()
    edit_fixture(checks=GREEN, view={"state": "CLOSED"})
    seen = []
    for k in range(2):
        change("next", "origin/next", f"person{k}.txt", merge=False)
        p = land(now=k == 1)
        seen.append((in_next(), merges(), len(calls("pr", "create")), len(alerts()), len(calls("issue", "close"))))
    check("land-checks-closed-base-moved", seen == [(True, [], 1, 1, 0)] * 2 and "PR #1 was closed" in alerts()[0]
          and "The worker closes it" not in alerts()[0] and len(rows("gate")) == 1, f"{seen} {p.stdout + p.stderr}")
    edit_fixture(view={}, states={"77": {"state": "CLOSED"}})
    p = land()
    check("land-checks-closed-released", in_next("one", "two") and len(merges()) == 1, p.stdout + p.stderr)

with case("land-checks-own-close"):  # killed when it had closed its own PR: no person did that
    needs_checks("land-checks-own-close")
    land()
    change("next", "origin/next", "person.txt", merge=False)
    p = land_patched("old = w.delete_branch\nw.delete_branch = lambda *a: (old(*a), boom())")
    gone = "landing/" not in git(BARE, "for-each-ref")
    check("land-checks-own-close", gone and "checks" not in tries()["_land"] and not alerts(), p.stdout + p.stderr)
    edit_fixture(checks=GREEN)
    p = land(later=True)
    check("land-checks-own-close-lands", in_next("one", "two") and not alerts(), p.stdout + p.stderr)

with case("land-checks-person-merged"):  # a person merged it in the wait
    needs_checks("land-checks-person-merged")
    land()
    head = tries()["_land"]["checks"]["head"]
    git(BARE, "update-ref", "refs/heads/next", head)
    edit_fixture(checks=GREEN)
    p = land()
    check("land-checks-person-merged", p.returncode == 0 and not merges() and in_next("one", "two") and not alerts()
          and not has_round() and not has_round("two") and "checks" not in tries()["_land"], p.stdout + p.stderr)

def person_merges(how: str) -> None:
    """A person merges the waiting landing PR, but not with a merge commit."""
    wait = tries()["_land"]["checks"]
    git(BARE, "update-ref", f"refs/pull/{wait['pr']}/head", wait["head"])
    new = wait["base"]
    for part in ((wait["head"],) if how == "squash" else (f"{wait['head']}^1", wait["head"])):
        new = git(REPO, "commit-tree", f"{part}^{{tree}}", "-p", new, "-m", "acme")
    git(REPO, "push", "-q", "origin", f"{new}:refs/heads/next")
    edit_fixture(checks=GREEN, view={"state": "MERGED"})


def revert_all() -> None:
    """A person takes the work of the rounds out of next again, and leaves other work there."""
    git(REPO, "fetch", "-q", "origin")
    git(REPO, "checkout", "-q", "--detach", "origin/next")
    git(REPO, "rm", "-q", "one.txt", "two.txt")
    git(REPO, "commit", "-qm", "Revert")
    git(REPO, "push", "-q", "origin", "HEAD:refs/heads/next")


def paste_steps() -> subprocess.CompletedProcess:
    """The commands of the last alert, as in a terminal: a failure does not stop the next line."""
    steps = re.search(r"```sh\n(.*?)```", alerts()[-1], re.S)[1]
    return subprocess.run(["bash", "-c", steps], cwd=REPO, env=GENV, capture_output=True, text=True, timeout=60)


def follow_steps() -> None:
    """Do what the alert says: its commands as they are, a PR that is merged with a merge commit, then close it."""
    branch = f"rounds-landed-{re.search(r'PR #([0-9]+) was merged', alerts()[-1])[1]}"
    paste_steps().check_returncode()
    before = git(BARE, "rev-parse", "next^{tree}")
    git(REPO, "checkout", "-q", "--detach", "origin/next")
    git(REPO, "merge", "-q", "--no-ff", "-m", "Merge the record", f"origin/{branch}")
    git(REPO, "push", "-q", "origin", "HEAD:refs/heads/next")
    check("land-checks-steps-no-changes", git(BARE, "rev-parse", "next^{tree}") == before)
    edit_fixture(view={}, states={"77": {"state": "CLOSED"}})


NOT_THERE = "PR #1 was merged, but `next` does not contain the commits of its rounds"

for how, then in (("squash", ""), ("rebase", ""), ("squash", "moved"), ("squash", "reverted"), ("rebase", "reverted")):
    name = f"land-checks-person-{how}{then and '-'}{then}"
    with case(name):  # nobody but a person can tell what landed: no merge, and after the steps nothing lands again
        needs_checks(name)
        land()
        person_merges(how)
        if then == "moved":
            change("next", "origin/next", "person.txt", merge=False)
        if then == "reverted":
            revert_all()
        there = () if then == "reverted" else ("one", "two")
        p = land()
        check(name, len(alerts()) == 1 and NOT_THERE in alerts()[0] and not merges() and in_next(*there)
              and len(calls("pr", "create")) == 1 and len(rows("gate")) == 1
              and ends()[-1] == "round: needs_person/pr_closed", p.stdout + p.stderr)
        change("next", "origin/next", "later.txt", merge=False)
        p = land(now=True)  # A base that moves releases nothing.
        check(f"{name}-stays", len(alerts()) == 1 and not merges() and in_next(*there)
              and not calls("issue", "close"), p.stdout + p.stderr)
        follow_steps()
        for _ in range(2):
            p = land(now=True)
            check(f"{name}-steps", len(alerts()) == 1 and not merges() and in_next(*there)
                  and len(calls("pr", "create")) == 1 and not tries()["_land"].get("rounds")
                  and not tries()["_land"].get("alert"), p.stdout + p.stderr)

with case("land-checks-person-newer"):  # a round got newer work: after the steps only that lands
    needs_checks("land-checks-person-newer")
    land()
    person_merges("squash")
    revert_all()
    change("round/one", "origin/round/one", "three.txt", when="2026-01-04T00:00:00Z")
    land()
    follow_steps()
    first = land(now=True)
    p = land(now=True)
    check("land-checks-person-newer", in_next("three") and len(merges()) == 1 and len(alerts()) == 1
          and not has_round(), first.stdout + p.stdout + p.stderr)

with case("land-checks-person-second"):  # a second alert, with the branch of the first one still checked out
    needs_checks("land-checks-person-second")
    land()
    person_merges("squash")
    land()
    follow_steps()
    land(now=True)
    change("next", "origin/next", "other-work.txt", merge=False)
    change("round/three", "origin/next", "three.txt", when="2026-01-05T00:00:00Z")
    edit_fixture(checks=RUNS, states={}, new_pr=2)
    land(now=True)
    person_merges("squash")
    p = land()
    second = len(alerts()) == 2 and "PR #2 was merged" in alerts()[1] and "must show no changed files" in alerts()[1]
    git(REPO, "checkout", "-q", "rounds-landed-1")
    follow_steps()
    there = git(BARE, "ls-tree", "--name-only", "next").split()
    check("land-checks-person-second", second and in_next("one", "two", "three") and "other-work.txt" in there,
          p.stdout + p.stderr)
    git(REPO, "checkout", "-q", "rounds-landed-1")
    refs = git(BARE, "for-each-ref"), git(REPO, "rev-parse", "HEAD")
    p = paste_steps()  # Again: the branch is there, so the first failure stops all of it.
    check("land-checks-steps-stop", p.returncode and (git(BARE, "for-each-ref"), git(REPO, "rev-parse", "HEAD")) == refs,
          p.stdout + p.stderr)
    p = land(now=True)
    check("land-checks-person-second-over", len(alerts()) == 2 and not merges() and not tries()["_land"].get("rounds"),
          p.stdout + p.stderr)

with case("land-checks-person-hotfix"):  # each round conflicts with the base now: that hides nothing
    needs_checks("land-checks-person-hotfix")
    land()
    person_merges("squash")
    for k in ("one", "two"):
        change("next", "origin/next", f"{k}.txt", text="hotfix\n", merge=False)
    seen = []
    for _ in range(2):  # The second tick starts no repair agent.
        p = land(now=bool(seen))
        seen.append((len(alerts()), merges(), rows("claude"), ends()[-1]))
    check("land-checks-person-hotfix", seen[0] == (1, [], [], "round: needs_person/pr_closed")
          and seen[1][:3] == (1, [], []) and NOT_THERE in alerts()[0], f"{seen} {p.stdout + p.stderr}")
    follow_steps()
    p = land(now=True)
    check("land-checks-person-hotfix-over", git(BARE, "show", "next:one.txt") == "hotfix" and not merges()
          and not rows("claude") and len(alerts()) == 1, p.stdout + p.stderr)

with case("land-checks-person-deleted"):  # it was squashed and the round branches are gone: nothing to ask
    needs_checks("land-checks-person-deleted")
    land()
    person_merges("squash")
    git(REPO, "push", "-q", "origin", ":refs/heads/round/one", ":refs/heads/round/two")
    p = land()
    check("land-checks-person-deleted", not alerts() and not merges() and in_next("one", "two")
          and ends()[-1] == "round: deferred/person_took_it", p.stdout + p.stderr)

with case("land-checks-person-again"):  # only closed: that person wants the rounds again
    needs_checks("land-checks-person-again")
    land()
    person_merges("squash")
    revert_all()
    land()
    edit_fixture(view={}, states={"77": {"state": "CLOSED"}})
    p = land(now=True)
    check("land-checks-person-again", in_next("one", "two") and len(merges()) == 1 and len(alerts()) == 1,
          p.stdout + p.stderr)

for name in ("other-base", "reset", "moved-back"):
    with case(f"land-checks-merged-{name}"):  # merged, and the base does not have it: a person must look
        old = needs_checks(f"land-checks-merged-{name}") and git(BARE, "rev-parse", "next")
        if name == "moved-back":  # to an older commit than the one the landing started on
            change("next", "origin/next", "person.txt", merge=False)
        land()
        if name == "other-base":
            change("next", "origin/next", "person.txt", merge=False)
        if name == "moved-back":
            git(BARE, "update-ref", "refs/heads/next", old)
        edit_fixture(checks=GREEN, view={"state": "MERGED", **(
            {"baseRefName": "main"} if name == "other-base" else {})})
        p = land()
        check(f"land-checks-merged-{name}", in_next() and not merges() and len(calls("pr", "create")) == 1
              and len(alerts()) == 1 and NOT_THERE in alerts()[0] and len(rows("gate")) == 1, p.stdout + p.stderr)

with case("land-checks-blocked"):  # a protected PR into round one opens in the wait: that round is taken out
    needs_checks("land-checks-blocked")
    land()
    edit_fixture(checks=GREEN, prs=[pr_into("one")])
    p = land()
    check("land-checks-blocked", in_next("two") and has_round() and len(rows("gate")) == 2, p.stdout + p.stderr)

with case("land-checks-refused"):  # GitHub says no although they are green: no failure is counted
    needs_checks("land-checks-refused", checks=GREEN)
    for _ in range(4):
        p = land(TEST_MERGE_FAIL="405")
    check("land-checks-refused", land_waits(p) and len(rows("gate")) == 1, p.stdout + p.stderr)
    age_wait()
    p = land(TEST_MERGE_FAIL="405")
    check("land-checks-refused-late", len(alerts()) == 1 and "HTTP 405" in alerts()[0]
          and "the required checks passed" in alerts()[0] and "not green" not in alerts()[0], p.stdout + p.stderr)

with case("land-checks-no-permission"):  # one merge call, and GitHub decides
    needs_checks("land-checks-no-permission")
    extra = {"TEST_CHECKS_FAIL": "Resource not accessible by integration (HTTP 403)"}
    p = land(TEST_MERGE_FAIL="405", **extra)
    first = land_waits(p) and len(merges()) == 1
    p = land(**extra)
    check("land-checks-no-permission", first and in_next("one", "two") and len(rows("gate")) == 1, p.stdout + p.stderr)

for name, checks, extra in (("green", GREEN, {}), ("unknown", RUNS, {
        "TEST_CHECKS_FAIL": "Resource not accessible by integration (HTTP 403)"})):
    with case(f"land-checks-refused-{name}-other-work"):  # each second tick does other work
        needs_checks(f"land-checks-refused-{name}-other-work", checks=checks, issues=[of(3, "three")])
        seen = []
        for _ in range(4):
            p = land("is_error", limits={"active": 3}, TEST_MERGE_FAIL="405", **extra)
            seen.append((len(rows("claude")), len(merges()) // (4 if name == "green" else 1)))
        check(f"land-checks-refused-{name}-other-work", seen == [(0, 1), (1, 1), (1, 2), (2, 2)]
              and not alerts() and len(rows("gate")) == 1 and "refused" not in tries()["_land"],
              f"{seen} {p.stdout + p.stderr}")

with case("land-checks-none"):  # nothing is required: a refused merge counts, as before
    some("land-checks-none")
    p = land(TEST_MERGE_FAIL="405")
    check("land-checks-none", tries()["_land"]["refused"] == 1 and "checks" not in tries()["_land"]
          and len(merges()) == 4 and "merges them now." in option(calls("pr", "create")[0], "--body"), p.stdout + p.stderr)

with case("land-checks-alone"):  # a round that lands alone starts no gate while a landing waits
    needs_checks("land-checks-alone")
    land()
    change("round/three", "origin/next", ".github/workflows/ci.yml")
    p = land()
    check("land-checks-alone", land_waits(p) and len(rows("gate")) == 1 and not human_label(), p.stdout + p.stderr)
