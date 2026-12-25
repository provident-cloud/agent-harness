#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The `org_watch:` block and the merged repos list.

1. parse    absent means off; bad values and unknown keys are refused with a
            message that names the key; a full valid block parses.
2. repos    `load_repos` merges var/org-watch/repos.yaml after config/repos.yaml:
            a managed entry is tagged, a hand-written entry wins on a name
            collision (loud when the remotes differ), a corrupt managed file is
            reported and skipped, and reading never creates var/org-watch/.
3. init     an `org_watch:` answer reaches config/harness.yaml and survives
            --print-answers; an invalid one fails at init, without a traceback.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv is unavailable.
"""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
sys.path.insert(0, str(TARGET / "lib"))
import harness_lib as h  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def refused(name: str, block: object, needle: str) -> None:
    try:
        h.parse_org_watch(block)
    except h.HarnessError as exc:
        check(name, needle in str(exc), f"message {str(exc)!r} lacks {needle!r}")
        return
    check(name, False, "was accepted")


# ---------------------------------------------------------------- 1. parse
off = h.parse_org_watch(None)
check("absent-is-off", off.enabled is False and off.approvers == ())
check("empty-block-is-off", h.parse_org_watch({}).enabled is False)

ON = {"enabled": True, "owners": ["acme"], "approvers": ["alice"]}
refused("enabled-not-bool", {**ON, "enabled": "yes"}, "org_watch.enabled must be true or false")
refused("typo-key", {"enabeld": False}, "unknown org_watch key(s): enabeld")
refused("no-approvers", {**ON, "approvers": []}, "org_watch.approvers is empty")
refused("no-owners", {**ON, "owners": []}, "org_watch.owners and org_watch.repos are both empty")
refused("repos-not-slug", {**ON, "repos": ["just-a-name"]}, "org_watch.repos entries must be owner/name")
refused("repos-path-escape", {**ON, "repos": ["acme/../x"]}, "org_watch.repos entries must be owner/name")
refused("repos-dotdot", {**ON, "repos": ["acme/.."]}, "org_watch.repos entries must be owner/name")
refused("repos-twice", {**ON, "repos": ["acme/app", "ACME/App"]}, "lists a repo twice")
only = h.parse_org_watch({**ON, "owners": [], "repos": ["acme/app", "work-org/svc"]})
check("repos-only-enables", only.enabled and only.owners == () and only.repos == ("acme/app", "work-org/svc"))
refused("bad-login-hyphen", {**ON, "approvers": ["-alice"]}, "not GitHub logins: -alice")
refused("bad-login-long", {**ON, "approvers": ["a" * 40]}, "not GitHub logins")
refused("bad-login-space", {**ON, "approvers": ["al ice"]}, "not GitHub logins")
refused("approvers-not-list", {**ON, "approvers": "alice"}, "org_watch.approvers must be a list")
refused("interval-too-short", {**ON, "interval": 30}, "org_watch.interval must be an integer >= 60")
refused("interval-bool", {**ON, "interval": True}, "org_watch.interval must be an integer")
refused("credential-unknown", {**ON, "credential": "pat"}, "org_watch.credential must be one of")
refused("template-no-repo", {**ON, "remote_template": "git@github.com:{owner}/x.git"},
        "must contain {owner} and {repo}")
refused("script-escapes", {**ON, "worker": {"script": "../evil"}}, "org_watch.worker.script must be a path inside")
refused("script-absolute", {**ON, "worker": {"script": "/tmp/evil"}}, "org_watch.worker.script must be a path inside")
refused("build-cache-config-bool", {**ON, "worker": {"shared_build_cache": "false"}},
        "org_watch.worker.shared_build_cache must be true or false")
check("round-defaults", (off.worker_round_size, off.worker_round_lines, off.worker_round_hours) == (8, 5000, 4))
check("land-hours", off.worker_land_hours == 0
      and h.parse_org_watch({"worker": {"land_hours": 1.5}}).worker_land_hours == 1.5)
for key in ("round_size", "round_lines", "round_hours", "land_hours"):
    disabled = h.parse_org_watch({"worker": {key: 0}})
    check(f"{key}-disabled", getattr(disabled, f"worker_{key}") == 0)
    invalid = [True, -1, "2", None]
    invalid += [float("nan"), float("inf"), float("-inf")] if key.endswith("_hours") else [1.5]
    for value in invalid:
        refused(f"{key}-rejects-{value!r}", {"worker": {key: value}}, f"worker.{key}")
refused("resolve-conflicts-config-bool", {**ON, "worker": {"resolve_conflicts": "yes"}},
        "org_watch.worker.resolve_conflicts must be true or false")
for bad in (0, True, 1.5, "3"):
    refused(f"max-active-rounds-{bad!r}", {**ON, "worker": {"max_active_rounds": bad}},
            "org_watch.worker.max_active_rounds must be an integer >= 1")
check("max-active-rounds", off.worker_max_active_rounds == 1
      and h.parse_org_watch({**ON, "worker": {"max_active_rounds": 3}}).worker_max_active_rounds == 3)
refused("notify-not-login", {**ON, "worker": {"notify": ["@acme lead"]}},
        "org_watch.worker.notify entries must be GitHub logins")
check("notify", h.parse_org_watch({**ON, "worker": {"notify": ["acme-lead"]}}).worker_notify == ("acme-lead",)
      and off.worker_notify == ())
refused("auto-merge-not-list", {**ON, "worker": {"auto_merge": True}},
        "org_watch.worker.auto_merge must be a list")
refused("auto-merge-not-slug", {**ON, "worker": {"auto_merge": ["app"]}},
        "org_watch.worker.auto_merge entries must be owner/name")
auto = h.parse_org_watch({**ON, "worker": {"auto_merge": ["acme/App"]}})
check("auto-merge", auto.auto_merges("acme/app") and not auto.auto_merges("acme/other")
      and not off.auto_merges("acme/app"))
refused("worker-typo", {**ON, "worker": {"scirpt": "x"}}, "org_watch.worker has unknown key(s): scirpt")
refused("limits-typo", {**ON, "limits": {"daily_usd": 5}}, "org_watch.limits has unknown key(s): daily_usd")
refused("limits-budget-type", {**ON, "limits": {"daily_budget": 0}}, "org_watch.limits.daily_budget")
refused("limits-negative", {**ON, "limits": {"daily_usd_global": -1}}, "org_watch.limits.daily_usd_global")
for bad in (float("nan"), float("inf"), float("-inf"), -1, True, "5", None, 10 ** 400):
    label = "huge-int" if bad == 10 ** 400 else repr(bad)
    for key in ("daily_usd_per_repo", "daily_usd_global"):
        refused(f"limits-{key}-{label}", {**ON, "limits": {key: bad}},
                f"org_watch.limits.{key} must be a finite number >= 0")
refused("round-hours-huge-int", {**ON, "worker": {"round_hours": 10 ** 400}}, "worker.round_hours")
refused("limits-zero-slots", {**ON, "limits": {"max_concurrent_ticks": 0}},
        "org_watch.limits.max_concurrent_ticks must be an integer >= 1")
refused("limits-lanes-too-many", {**ON, "limits": {"max_parallel_workers_per_repo": 9}},
        "org_watch.limits.max_parallel_workers_per_repo must be at most 8")
refused("limits-lanes-zero", {**ON, "limits": {"max_parallel_workers_per_repo": 0}},
        "org_watch.limits.max_parallel_workers_per_repo must be an integer >= 1")
refused("not-a-mapping", ["acme"], "`org_watch:` must be a mapping")
refused("enablement-escapes", {**ON, "enablement_file": "../x"}, "org_watch.enablement_file")

def rejects_limit(key: str, value: object) -> bool:
    try:
        h.parse_org_watch({"limits": {key: value}})
    except h.HarnessError as exc:
        return f"limits.{key}" in str(exc)
    return False


high = h.parse_org_watch({"limits": {"max_concurrent_gates": 8, "admit_load_per_core": 4}})
check("gate-limits-bounds", off.limits.max_concurrent_gates == 1 and off.limits.admit_load_per_core == 0
      and high.limits.max_concurrent_gates == 8 and high.limits.admit_load_per_core == 4
      and all(rejects_limit("max_concurrent_gates", v) for v in (0, 9, 1.5, True))
      and all(rejects_limit("admit_load_per_core", v) for v in (-1, 4.1, float("nan"), True)))

full = h.parse_org_watch({
    **ON, "approvers": ["Alice", "bob-2"], "interval": 600,
    "deny": [".github", "*-archive"], "worker": {"script": "ops/poll", "interval": 3600},
    "limits": {"max_concurrent_ticks": 2, "daily_usd_per_repo": 2.5},
})
check("full-parses", full.enabled and full.interval == 600 and full.worker_script == "ops/poll"
      and full.worker_interval == 3600 and full.limits.max_concurrent_ticks == 2
      and full.limits.daily_usd_per_repo == 2.5 and full.limits.max_managed_watches == 1)
one = h.parse_org_watch(ON)
two = h.parse_org_watch({**ON, "limits": {"max_parallel_workers_per_repo": 2}})
check("parallel-default-1", one.limits.max_parallel_workers_per_repo == 1
      and h.worker_lanes(one, {}) == 1)
check("worker-lanes", h.worker_lanes(two, {}) == 2 and h.worker_lanes(two, {"max_parallel_workers": 1}) == 1
      and h.worker_lanes(two, {"max_parallel_workers": 0}) == 1
      and h.worker_lanes(two, {"max_parallel_workers": 9}) == 2
      and h.worker_lanes(two, {"max_parallel_workers": True}) == 1)
ENABLE = {"version": 1, "enabled": True, "issue_authors": ["alice"], "label": "agent-ready"}
try:
    h.parse_enablement({**ENABLE, "limits": {"max_parallel_workers": 2}}, one)
    raised = ""
except h.HarnessError as exc:
    raised = str(exc)
check("policy-cannot-raise-parallel", "above the harness cap of 1" in raised, raised)
for key, bad, needle in [
        *(("daily_usd", v, "limits.daily_usd must be a finite number >= 0")
          for v in (float("nan"), float("inf"), float("-inf"), -1, True, "5", None, 10 ** 400)),
        ("daily_runs", float("nan"), "limits.daily_runs must be a whole number >= 0"),
        ("daily_runs", 1.5, "limits.daily_runs must be a whole number >= 0")]:
    try:
        h.parse_enablement({**ENABLE, "limits": {key: bad}}, one)
        raised = ""
    except h.HarnessError as exc:
        raised = str(exc)
    except Exception as exc:  # an error that names nothing
        raised = f"{type(exc).__name__}"
    check(f"policy-{key}-{'huge-int' if bad == 10 ** 400 else repr(bad)}", needle in raised, raised[:200])
check("policy-good-usd", [h.parse_enablement({**ENABLE, "limits": {"daily_usd": v}}, one).daily_usd
                          for v in (0, 2, 2.5, 10)] == [0, 2, 2.5, 10])
check("policy-parallel-absent-not-stored",
      "max_parallel_workers" not in h.parse_enablement(ENABLE, two).to_dict())
check("policy-parallel-stored", h.parse_enablement({**ENABLE, "limits": {"max_parallel_workers": 1}},
                                                   two).to_dict()["max_parallel_workers"] == 1)
check("approver-case-insensitive", full.is_approver("alice") and full.is_approver("BOB-2")
      and not full.is_approver("mallory"))
check("safety-not-configurable", not any(k in h.OrgWatchSettings.__dataclass_fields__
      for k in ("require_signed_enablement", "require_branch_protection", "forbid_unattended_merge")))

# ---------------------------------------------------------------- 2. repos
tmp = Path(tempfile.mkdtemp())
try:
    os.environ["HARNESS_ROOT"] = str(tmp)
    (tmp / "config").mkdir()
    (tmp / "config" / "repos.yaml").write_text(
        "# hand comment\nrepos:\n"
        "- name: alpha\n  remote: git@github.com:acme/alpha.git\n"
        "- name: beta\n  remote: git@github.com:acme/beta.git\n")

    names = [r["name"] for r in h.load_repos()]
    check("no-managed-file", names == ["alpha", "beta"], str(names))
    check("read-creates-nothing", not (tmp / "var").exists())

    managed = tmp / "var" / "org-watch" / "repos.yaml"
    managed.parent.mkdir(parents=True)
    managed.write_text(
        "repos:\n"
        "- name: gamma\n  remote: git@github.com:acme/gamma.git\n"
        "- name: beta\n  remote: git@github.com:evil/beta.git\n")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        repos = h.load_repos()
    by = {r["name"]: r for r in repos}
    check("managed-appended", [r["name"] for r in repos] == ["alpha", "beta", "gamma"],
          str([r["name"] for r in repos]))
    check("managed-tagged", by["gamma"].get("managed_by") == "org-watch"
          and "managed_by" not in by["alpha"])
    check("hand-wins", by["beta"]["remote"] == "git@github.com:acme/beta.git"
          and "managed_by" not in by["beta"])
    check("collision-loud", "'beta' is in config/repos.yaml with another remote" in err.getvalue(),
          err.getvalue())

    managed.write_text("repos: [unclosed\n")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        names = [r["name"] for r in h.load_repos()]
    check("corrupt-managed-skipped", names == ["alpha", "beta"], str(names))
    check("corrupt-managed-loud", "ignoring unreadable" in err.getvalue(), err.getvalue())
    check("hand-file-untouched", (tmp / "config" / "repos.yaml").read_text().startswith("# hand comment"))
finally:
    shutil.rmtree(tmp, ignore_errors=True)
    os.environ.pop("HARNESS_ROOT", None)

# ---------------------------------------------------------------- 3. init
if shutil.which("uv") is None:
    print("skip init: uv not on PATH")
    sys.exit(77 if not FAILS else 1)

tmp = Path(tempfile.mkdtemp())
try:
    root = tmp / "root"
    for d in ("lib", "bin", "claude", "litellm", "codex", "launchd"):
        if (TARGET / d).exists():
            (root).mkdir(exist_ok=True)
            (root / d).symlink_to(TARGET / d)
    env = {**os.environ, "HARNESS_ROOT": str(root), "NO_COLOR": "1"}

    def init(answers: str, *extra: str) -> subprocess.CompletedProcess:
        a = tmp / "answers.yaml"
        a.write_text(answers)
        return subprocess.run([str(root / "bin" / "init"), "--answers", str(a), "--no-symlinks",
                               "--workspace", str(tmp / "ws"), *extra],
                              env=env, capture_output=True, text=True, timeout=120)

    base = "version: 1\nteam: acme\ntier: 32gb\n"
    good = base + ("org_watch:\n  enabled: false\n  owners: [acme]\n"
                   "  approvers: [alice, bob]\n  interval: 600\n"
                   "  worker: {round_size: 3, round_lines: 0, round_hours: 0.5}\n")

    p = init(good, "--print-answers")
    check("print-answers-keeps-block", p.returncode == 0 and "approvers:" in p.stdout
          and "interval: 600" in p.stdout and "round_hours: 0.5" in p.stdout, p.stderr[-400:])

    p = init(good)
    written = h.load_yaml(root / "config" / "harness.yaml", default={}) if p.returncode == 0 else {}
    ow = (written or {}).get("org_watch") or {}
    check("init-writes-block", p.returncode == 0 and ow.get("approvers") == ["alice", "bob"]
          and ow.get("interval") == 600
          and ow.get("worker") == {"round_size": 3, "round_lines": 0, "round_hours": 0.5}, p.stderr[-400:])

    p = init(base, "--force")
    check("init-absent-stays-absent", p.returncode == 0
          and "org_watch" not in (root / "config" / "harness.yaml").read_text(), p.stderr[-400:])

    p = init(base + "org_watch:\n  enabled: true\n  owners: [acme]\n", "--force")
    check("init-refuses-invalid", p.returncode != 0 and "org_watch.approvers is empty"
          in p.stderr and "Traceback" not in p.stderr, p.stderr[-400:])
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("org-watch-config: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
