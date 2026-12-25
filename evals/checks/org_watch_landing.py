#!/usr/bin/env python3
"""`bin/agent-worker` with worker.land_hours: the build rounds land together (class Landing).

Its own check, because org_watch_worker.py is near its time limit. The fake remote, gh, claude and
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


def land(mode: str = "commit", now: bool = False, limits: dict | None = None,
         **extra: str) -> subprocess.CompletedProcess:
    """One tick. now: the time for the next landing has come."""
    if now:
        state = tries()
        state.setdefault("_land", {}).pop("at", None)
        TRIES.write_text(json.dumps(state))
        for name in ("merged.json", "created.json"):
            (OUT / name).unlink(missing_ok=True)
    p = rounds(mode, {"land": 4, **(limits or {})}, **{"HARNESS_WORKER_RESOLVE_CONFLICTS": "1", **extra})
    check("land-exact-tree", exact_trees(), p.stdout + p.stderr)
    return p


def in_next(*names: str) -> bool:
    """These rounds' files are in next, and no other round's."""
    files = git(BARE, "ls-tree", "--name-only", "next").split()
    return [k for k in NAMES if f"{k}.txt" in files] == list(names)


def alerts() -> list[str]:
    return [option(a, "--body") for a in calls("issue", "create")]


def record(name: str) -> dict:
    return tries().get("_rounds", {}).get(name, {})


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
    edit_fixture(prs=[{"number": 9, "state": "OPEN", "headRefName": "round/one", "baseRefName": "next",
                       "isDraft": False, "isCrossRepository": False, "mergeable": "MERGEABLE", "headRefOid": head,
                       "labels": [{"name": "agent:needs-human"}]}])
    p = land()
    check("land-held", in_next("two") and has_round(), p.stdout + p.stderr)

with case("land-testing-label"):  # GitHub closes PR #9 in the end; the fake one does not
    head, _ = some("land-testing-label")
    edit_fixture(prs=[{"number": 9, "state": "OPEN", "headRefName": "round/one", "baseRefName": "next",
                       "isDraft": False, "isCrossRepository": False, "mergeable": "MERGEABLE", "headRefOid": head,
                       "labels": []}])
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
        p = land("resolve-markers")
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
    q = land()
    check("land-trusted-path", in_next("one") and has_round("two") and len(rows("gate")) == 2
          and len(merges()) == 1 and human_label(), p.stdout + p.stderr + q.stdout + q.stderr)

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
    p = land()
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
    p = land()
    check("land-stopped-after-merge", merged_now and len(merges()) == 1 and len(rows("gate")) == 1
          and not has_round() and not has_round("two") and "rounds" not in tries()["_land"], p.stdout + p.stderr)

with case("land-exact-tree-guard"):  # a tree that is not recorded green is never merged
    some("land-exact-tree-guard", 1)
    p = land(TEST_GATE_DIRTY="1")
    check("land-exact-tree-guard", not merges() and in_next() and len(alerts()) == 1, p.stdout + p.stderr)
