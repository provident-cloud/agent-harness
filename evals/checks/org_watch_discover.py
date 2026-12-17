#!/usr/bin/env python3
"""`bin/org-watch discover` against a fake gh: filters, baseline, fail-closed.

1. preview   --dry-run works while org watch is off and writes nothing; a real
             run while off is refused.
2. baseline  the first real run records every repo id (archived ones too) and
             yields zero candidates; it is journaled.
3. later     a new repo is a candidate; an empty one waits; one already in
             config/repos.yaml is registered; a repo deleted and re-created
             under an old name is new; an unarchived baseline repo stays
             baseline; candidates over the cap are deferred, oldest first.
4. named     org_watch.repos: a named repo is a candidate even if it existed at
             the baseline; an owner named only there is never listed, its
             named repos are fetched one by one; a named repo gh cannot see
             fails loud; one registered by hand under another name is held.
5. closed    gh failing, a list at the page limit, or a corrupt baseline
             records nothing; the failure is loud and journaled.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv is unavailable.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if shutil.which("uv") is None:
    print("org-watch-discover: uv not on PATH")
    sys.exit(77)

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp())
ROOT = TMP / "root"
FAKEBIN = TMP / "fakebin"
FIXTURE = TMP / "gh.json"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def repo(i: str, name: str, created: str = "2026-01-01T00:00:00Z", **flags: bool) -> dict:
    return {"id": i, "name": name, "nameWithOwner": f"acme/{name}", "createdAt": created,
            "isArchived": flags.get("archived", False), "isFork": flags.get("fork", False),
            "isMirror": flags.get("mirror", False), "isEmpty": flags.get("empty", False)}


def serve(owners: dict) -> None:
    FIXTURE.write_text(json.dumps(owners))


def config(enabled: bool, owners: str = "[acme]", cap: int = 2, repos: str = "[]") -> None:
    (ROOT / "config" / "harness.yaml").write_text(
        f"version: 1\ntier: 32gb\norg_watch:\n  enabled: {str(enabled).lower()}\n"
        f"  owners: {owners}\n  repos: {repos}\n  approvers: [alice]\n"
        "  deny: ['.github', '*-archive']\n"
        f"  limits:\n    max_new_repos_per_tick: {cap}\n")


def run(*args: str) -> tuple[int, str, dict]:
    env = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1",
           "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "FAKE_GH_FIXTURE": str(FIXTURE)}
    env.pop("HARNESS_NO_USAGE_LOG", None)
    p = subprocess.run([str(ROOT / "bin" / "org-watch"), "discover", "--json", *args],
                       env=env, capture_output=True, text=True, timeout=120)
    try:
        data = json.loads(p.stdout) if p.stdout.strip() else {}
    except ValueError:
        data = {}
    return p.returncode, p.stderr, data


def status(data: dict) -> dict[str, str]:
    return {r["name"]: r["status"] for r in data.get("repos", [])}


def journal() -> list[dict]:
    path = ROOT / "var" / "usage.jsonl"
    if not path.exists():
        return []
    return [r for r in map(json.loads, path.read_text().splitlines()) if r.get("tool") == "org-watch"]


try:
    (ROOT / "config").mkdir(parents=True)
    (ROOT / "bin").mkdir()
    (ROOT / "lib").symlink_to(TARGET / "lib")
    (ROOT / "bin" / "org-watch").symlink_to(TARGET / "bin" / "org-watch")
    (ROOT / "config" / "repos.yaml").write_text(
        "repos:\n- name: handmade\n  remote: git@github.com:acme/handmade.git\n")
    FAKEBIN.mkdir()
    (FAKEBIN / "gh").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "a = sys.argv[1:]\n"
        "open(os.environ['FAKE_GH_FIXTURE'] + '.log', 'a').write(' '.join(a[:3]) + '\\n')\n"
        "data = json.load(open(os.environ['FAKE_GH_FIXTURE']))\n"
        "if a[:2] == ['repo', 'view']:\n"
        "    row = data.get('_view', {}).get(a[2])\n"
        "    if row is None: print('GraphQL: Could not resolve to a Repository', file=sys.stderr); sys.exit(1)\n"
        "    print(json.dumps(row)); sys.exit(0)\n"
        "assert a[:2] == ['repo', 'list'], a\n"
        "owner = a[2]\n"
        "if owner not in data: print('GraphQL: Could not resolve to an owner', file=sys.stderr); sys.exit(1)\n"
        "rows = data[owner]\n"
        "if rows == 'AT_LIMIT':\n"
        "    lim = int(a[a.index('--limit') + 1])\n"
        "    rows = [{'id': f'R{i}', 'name': f'r{i}'} for i in range(lim)]\n"
        "print(json.dumps(rows))\n")
    (FAKEBIN / "gh").chmod(0o755)
    baseline = ROOT / "var" / "org-watch" / "baseline.json"

    # ------------------------------------------------------------ 1. preview
    serve({"acme": [repo("A1", "alpha"), repo("A2", "old", archived=True),
                    repo("A3", "forked", fork=True), repo("A4", "mirrored", mirror=True),
                    repo("A5", "notes-archive"), repo("A6", ".github"),
                    repo("A7", "handmade")]})
    config(enabled=False)
    code, err, data = run("--dry-run")
    st = status(data)
    check("preview-while-off", code == 0, err[-300:])
    check("preview-filters", st.get("old") == "ignored" and st.get("forked") == "ignored"
          and st.get("mirrored") == "ignored" and st.get("notes-archive") == "ignored"
          and st.get(".github") == "ignored", str(st))
    check("preview-no-candidates-before-baseline", st.get("alpha") == "baseline"
          and "candidate" not in st.values(), str(st))
    check("preview-writes-nothing", not (ROOT / "var").exists())
    code, err, _ = run()
    check("real-run-refused-while-off", code != 0 and "org watch is off" in err, err[-300:])

    # ------------------------------------------------------------ 2. baseline
    config(enabled=True)
    code, err, data = run()
    saved = json.loads(baseline.read_text()) if baseline.exists() else {}
    ids = set(saved.get("owners", {}).get("acme", {}).get("ids", []))
    check("baseline-recorded", code == 0 and ids == {"A1", "A2", "A3", "A4", "A5", "A6", "A7"},
          f"exit {code}, ids {sorted(ids)}, {err[-300:]}")
    check("baseline-no-candidates", "candidate" not in status(data).values(), str(status(data)))
    rows = journal()
    check("baseline-journaled", len(rows) == 1 and rows[0]["ok"] is True
          and rows[0]["baseline_recorded"] is True, str(rows))

    # ------------------------------------------------------------ 3. later
    serve({"acme": [repo("A1", "alpha"), repo("A2", "old"),  # unarchived since baseline
                    repo("B9", "alpha-new", "2026-03-01T00:00:00Z"),
                    repo("B1", "first", "2026-02-01T00:00:00Z"),
                    repo("B2", "second", "2026-02-02T00:00:00Z"),
                    repo("B3", "third", "2026-02-03T00:00:00Z"),
                    repo("B4", "blank", empty=True),
                    repo("B5", "handmade"),          # new id, but registered by hand
                    repo("B6", "forked", "2026-02-04T00:00:00Z")]})  # re-created, no longer a fork
    before = baseline.read_text()
    code, err, data = run()
    st = status(data)
    check("later-ok", code == 0, err[-300:])
    check("unarchived-stays-baseline", st.get("old") == "baseline", str(st))
    check("empty-waits", st.get("blank") == "waiting", str(st))
    check("hand-registered", st.get("handmade") == "registered", str(st))
    check("cap-oldest-first", st.get("first") == "candidate" and st.get("second") == "candidate"
          and st.get("third") == "deferred" and st.get("forked") == "deferred"
          and st.get("alpha-new") == "deferred", str(st))
    check("baseline-not-rewritten", baseline.read_text() == before)

    serve({"acme": [repo("C1", "first", "2026-02-01T00:00:00Z")]})
    config(enabled=True, cap=5)
    code, err, data = run("--dry-run")
    check("recreated-name-is-new", status(data).get("first") == "candidate", str(status(data)))

    # ------------------------------------------------------------ 4. named
    (ROOT / "config" / "repos.yaml").write_text(
        "repos:\n- name: handmade\n  remote: git@github.com:acme/handmade.git\n"
        "- name: oldname\n  remote: git@github.com:acme/renamed.git\n")
    log = Path(str(FIXTURE) + ".log")
    one = {**repo("O1", "one"), "nameWithOwner": "other/one"}
    serve({"acme": [repo("A1", "alpha"), repo("A2", "old"), repo("A7", "handmade"),
                    repo("A8", "renamed")],
           "other": [one, {**repo("O2", "secret"), "nameWithOwner": "other/secret"}],
           "_view": {"other/one": one}})
    config(enabled=True, cap=5,
           repos="[acme/alpha, other/one, acme/handmade, acme/renamed]")
    log.unlink(missing_ok=True)
    code, err, data = run("--dry-run")
    full = {r["full_name"]: (r["status"], r["reason"]) for r in data.get("repos", [])}
    calls = log.read_text().splitlines() if log.exists() else []
    check("named-beats-baseline", full.get("acme/alpha", ("",))[0] == "candidate"
          and "named" in full["acme/alpha"][1], str(full))
    check("unnamed-stays-baseline", full.get("acme/old", ("",))[0] == "baseline", str(full))
    check("named-hand-same-name-is-candidate", full.get("acme/handmade", ("",))[0] == "candidate",
          str(full))
    check("named-hand-other-name-held", full.get("acme/renamed", ("",))[0] == "blocked"
          and "'oldname'" in full["acme/renamed"][1], str(full))
    check("list-only-owner-viewed-not-listed", full.get("other/one", ("",))[0] == "candidate"
          and "repo list other" not in calls and "repo view other/one" in calls
          and "other/secret" not in full, f"{calls} {sorted(full)}")
    check("named-ok", code == 0, err[-300:])

    config(enabled=True, repos="[acme/typo, other/nope]")
    code, err, data = run("--dry-run")
    check("named-missing-loud", code == 1 and "acme/typo" in err and "other/nope" in err
          and "cannot see" in err, err[-400:])

    config(enabled=True, owners="[]", repos="[other/one]")
    log.unlink(missing_ok=True)
    code, err, data = run("--dry-run")
    calls = log.read_text().splitlines() if log.exists() else []
    check("repos-only-config", code == 0 and calls == ["repo view other/one"]
          and status(data) == {"one": "candidate"}, f"{calls} {status(data)} {err[-300:]}")
    (ROOT / "config" / "repos.yaml").write_text(
        "repos:\n- name: handmade\n  remote: git@github.com:acme/handmade.git\n")

    # ------------------------------------------------------------ 5. closed
    config(enabled=True, owners="[acme, ghost]")
    n_before = len(journal())
    code, err, data = run()
    saved = json.loads(baseline.read_text())
    check("gh-failure-loud", code == 1 and "gh repo list ghost failed" in err, err[-300:])
    check("gh-failure-no-baseline", "ghost" not in saved["owners"])
    new = journal()[n_before:]
    check("gh-failure-journaled", any(r.get("owner") == "ghost" and r["ok"] is False for r in new),
          str(new))

    serve({"acme": [], "big": "AT_LIMIT"})
    config(enabled=True, owners="[big]")
    code, err, _ = run()
    saved = json.loads(baseline.read_text())
    check("page-limit-fails-closed", code == 1 and "may be incomplete" in err
          and "big" not in saved["owners"], err[-300:])

    baseline.write_text("{not json")
    config(enabled=True)
    code, err, _ = run()
    check("corrupt-baseline-refused", code == 1 and "cannot read" in err
          and baseline.read_text() == "{not json", err[-300:])
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-discover: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
