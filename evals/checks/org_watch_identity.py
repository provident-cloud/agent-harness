#!/usr/bin/env python3
"""`bin/watch-tick` with org_watch.app set: the run acts as the App's bot.

Against a fake GitHub (HARNESS_GITHUB_API) and a fake keychain (`security`).

1. app        the poll env has HARNESS_WORKER_AUTH_FILE and no token itself;
              git commits as the bot, unsigned; the user's credential helpers
              (global, and per-URL) are reset to harness-worker only; gh gets
              the minted token, and refuses (exit 4) when the file is gone; SSH
              remotes go to HTTPS and SSH itself is refused; GH_CONFIG_DIR is
              empty; the token file is 0600 and gone after the run; every token
              is revoked; the run row has identity "<slug>[bot]".
2. mint       one mint, for exactly one repo and the worker permissions, JWT
              signed by the App's key.
3. mint-fail  403 or no installation: the poll does not run, exit 1, a skipped
              row naming the App token. A bot lookup that fails after the mint
              still revokes the minted token.
4. no-app     the poll runs as before; the row says identity "machine-user".
5. pre-push   a push to next, main (trusted) or the remote's default branch is
              refused with the watch-tick message; a push to agent/x goes
              through, and the repo's own pre-push hook (core.hooksPath set
              locally) still runs for it.
6. creds      `git credential fill` gives the token for github.com only; for
              another host it gives nothing, and never the user's helper's.
7. refresh    not tested: TOKEN_REFRESH_SECS (40 min) is a module constant with
              no override, and a subprocess cannot be monkeypatched. Skipped.

Target tree: $HARNESS_EVAL_TARGET (bin/eval sets it), else the cwd.
Exit 0 pass, 1 fail, 77 when uv, git or openssl is unavailable.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

TARGET = Path(os.environ.get("HARNESS_EVAL_TARGET") or os.getcwd()).resolve()
if any(shutil.which(t) is None for t in ("uv", "git", "openssl")):
    print("org-watch-identity: uv, git or openssl not on PATH")
    sys.exit(77)

FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp()).resolve()
ROOT, WS, FAKEBIN, OUT = TMP / "root", TMP / "ws", TMP / "fakebin", TMP / "out"
REPO, BARE = WS / "app", TMP / "remotes" / "app.git"
ORG = ROOT / "var" / "org-watch"
RUNS, STATE = ORG / "runs.jsonl", ORG / "state.json"
KEYCHAIN, GITGLOBAL = TMP / "keychain.json", TMP / "gitconfig-global"
APP_ID, INST_ID, BOT_UID, SLUG = 4242, 777, 9001, "acme-worker"
BOT = f"{SLUG}[bot]"
BOT_EMAIL = f"{BOT_UID}+{BOT}@users.noreply.github.com"
WORKER_PERMS = {"contents": "write", "pull_requests": "write", "issues": "write",
                "metadata": "read"}
GENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

# The user's own git config, as the poll would inherit it: a signing default and
# credential helpers (global and per-URL) that must never answer in an App run.
GLOBAL_GITCONFIG = """\
[commit]
\tgpgsign = true
[credential]
\thelper = "!f() { cat >/dev/null; echo username=u; echo password=LEAKED_GLOBAL; }; f"
[credential "https://github.com"]
\thelper = "!f() { cat >/dev/null; echo username=u; echo password=LEAKED_URL; }; f"
"""

POLL = r'''#!/bin/sh
env > "$OUT/env.txt"
if [ "$TEST_MODE" = app ]; then
  git config commit.gpgsign > "$OUT/gpgsign.txt" 2>&1
  git config --get-all credential.helper > "$OUT/helpers.txt" 2>&1
  git config --get-all credential.https://github.com.helper > "$OUT/helpers-url.txt" 2>&1
  gh token > "$OUT/gh-token.txt" 2>&1
  printf 'protocol=https\nhost=github.com\n\n' | git credential fill > "$OUT/cred-gh.txt" 2>&1
  echo $? > "$OUT/cred-gh-exit.txt"
  printf 'protocol=https\nhost=example.com\n\n' | GIT_TERMINAL_PROMPT=0 git credential fill > "$OUT/cred-ex.txt" 2>&1
  echo $? > "$OUT/cred-ex-exit.txt"
  printf 'protocol=http\nhost=github.com\n\n' | git credential fill > "$OUT/cred-http.txt" 2>&1
  echo $? > "$OUT/cred-http-exit.txt"
  gh auth token > "$OUT/gh-auth-token.txt" 2>&1; echo $? > "$OUT/gh-auth-token-exit.txt"
  for f in --show-token=true -ht -t; do
    gh auth status "$f" > /dev/null 2>&1; echo "$f $?" >> "$OUT/gh-showtoken.txt"
  done
  git config --get-all http.extraHeader > "$OUT/extraheader.txt" 2>&1
  git ls-remote --get-url git@github.com:acme/app.git > "$OUT/ssh-url.txt" 2>&1
  "$GIT_SSH_COMMAND" git@github.com true > /dev/null 2>&1; echo $? > "$OUT/ssh-exit.txt"
  ls -A "$GH_CONFIG_DIR" > "$OUT/ghcfg.txt" 2>&1; echo $? >> "$OUT/ghcfg.txt"
  ls -l "$HARNESS_WORKER_AUTH_FILE" | cut -c1-10 > "$OUT/perm.txt"
  mv "$HARNESS_WORKER_AUTH_FILE" "$HARNESS_WORKER_AUTH_FILE.aside"
  gh token > /dev/null 2>&1; echo $? > "$OUT/gh-gone-exit.txt"
  mv "$HARNESS_WORKER_AUTH_FILE.aside" "$HARNESS_WORKER_AUTH_FILE"
  git checkout -qB agent/x
  echo "$$" > work.txt && git add work.txt && git commit -qm work > "$OUT/commit-out.txt" 2>&1
  echo $? > "$OUT/commit-exit.txt"
  git log -1 --format='%an|%ae|%cn|%ce' > "$OUT/commit.txt"
  for b in next main trunk refs/heads/agent/x; do
    n="$(echo "$b" | tr / _)"
    git push origin "HEAD:$b" > "$OUT/push-$n.txt" 2>&1; echo $? > "$OUT/push-$n-exit.txt"
  done
  git checkout -q main
fi
printf '{"cost_usd": 0}' > "$HARNESS_COST_FILE"
touch "$OUT/ran"
exit 0
'''

REPO_HOOK = r'''#!/bin/sh
cat >> "$OUT/repo-hook.txt"
exit 0
'''

FAKE_GH = r'''#!/bin/sh
[ "$1" = token ] && { printf '%s\n' "$GH_TOKEN"; exit 0; }
[ "$1" = api ] && { echo "[]"; exit 0; }
exit 0
'''

FAKE_SECURITY = r'''#!/usr/bin/env python3
import json, os, sys
kc = json.load(open(os.environ["FAKE_KEYCHAIN"]))
a = sys.argv[1:]
def opt(f): return a[a.index(f) + 1] if f in a else ""
if a and a[0] == "find-generic-password":
    v = kc.get(opt("-s") + "/" + opt("-a"))
    if v is None:
        print("security: The specified item could not be found.", file=sys.stderr); sys.exit(44)
    print(v); sys.exit(0)
sys.exit(2)
'''

SCENARIO: dict = {}
SEEN: list[dict] = []
MINTED: list[str] = []
LOCK = threading.Lock()


def check(name: str, cond: object, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f": {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def b64d(x: str) -> bytes:
    return base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))


def jwt_ok(auth: str) -> bool:
    try:
        head, claims, sig = auth.split(".")
        d = Path(tempfile.mkdtemp(dir=TMP))
        (d / "sig").write_bytes(b64d(sig))
        (d / "in").write_bytes(f"{head}.{claims}".encode())
        p = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(TMP / "pub.pem"),
                            "-signature", str(d / "sig"), str(d / "in")],
                           capture_output=True, text=True)
        return p.returncode == 0 and json.loads(b64d(claims)).get("iss") == str(APP_ID)
    except ValueError:
        return False


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a: object) -> None:
        pass

    def reply(self, code: int, body: object = None) -> None:
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_any(self, method: str) -> None:
        auth = self.headers.get("Authorization", "").removeprefix("Bearer ")
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        path = self.path
        with LOCK:
            SEEN.append({"method": method, "path": path, "body": body, "auth": auth})
        if path.startswith("/app"):
            if not jwt_ok(auth):
                return self.reply(401, {"message": "bad JWT"})
            if path == "/app":
                return self.reply(200, {"slug": SLUG, "id": APP_ID})
            if path == f"/app/installations/{INST_ID}/access_tokens" and method == "POST":
                if SCENARIO.get("mint"):
                    code, msg = SCENARIO["mint"]
                    return self.reply(code, {"message": msg})
                repos = (body or {}).get("repositories") or []
                with LOCK:
                    tok = f"ghs_FAKE_{len(MINTED) + 1}_worker"
                    MINTED.append(tok)
                return self.reply(201, {"token": tok, "expires_at": "2099-01-01T00:00:00Z",
                                        "permissions": (body or {}).get("permissions"),
                                        "repositories": [{"full_name": f"acme/{r}"}
                                                         for r in repos]})
            return self.reply(404, {"message": "Not Found"})
        if auth not in MINTED:
            return self.reply(401, {"message": "bad token"})
        if method == "GET" and path == f"/users/{SLUG}%5Bbot%5D":
            if SCENARIO.get("no_user"):
                return self.reply(404, {"message": "Not Found"})
            return self.reply(200, {"login": BOT, "id": BOT_UID})
        if method == "GET" and path == "/repos/acme/app":
            if SCENARIO.get("no_repo"):
                return self.reply(404, {"message": "Not Found"})
            return self.reply(200, {"full_name": "acme/app", "default_branch": "trunk"})
        if method == "DELETE" and path == "/installation/token":
            return self.reply(204)
        return self.reply(404, {"message": "Not Found"})

    def do_GET(self) -> None:
        self.handle_any("GET")

    def do_POST(self) -> None:
        self.handle_any("POST")

    def do_DELETE(self) -> None:
        self.handle_any("DELETE")


def config(app: bool = True, merge: str = "") -> None:
    block = f"  app:\n    id: {APP_ID}\n    installation_id: {INST_ID}\n" if app else ""
    (ROOT / "config" / "harness.yaml").write_text(
        f"version: 1\ntier: 32gb\nworkspace_root: {WS}\norg_watch:\n"
        f"  enabled: true\n  owners: [acme]\n  approvers: [alice]\n"
        f"  quarantine_dir: '{TMP / 'q'}'\n  limits:\n    max_concurrent_ticks: 1\n"
        "    daily_usd_per_repo: 10\n    daily_usd_global: 20\n    daily_runs_per_repo: 50\n"
        + block + (f"  worker:\n    auto_merge: [{merge}]\n" if merge else ""))


def state(**policy: object) -> None:
    rec = {"name": "app", "owner": "acme", "full_name": "acme/app", "branch": "main",
           "state": "trusted", "path": str(REPO),
           "key1": {"ok": True, "policy": {"issue_authors": ["alice"], "label": "agent-ready",
                                           "max_tries_per_issue": 3, "daily_usd": 5.0,
                                           "daily_runs": 50, **policy}},
           "key2": {"fingerprint": "f", "unprotected": False, "commit": TRUSTED}}
    STATE.write_text(json.dumps({"version": 1, "repos": {"ID-app": rec}}))


def reset(**kw: object) -> None:
    RUNS.unlink(missing_ok=True)
    for f in OUT.iterdir():
        f.unlink()
    SCENARIO.clear()
    SCENARIO.update(kw)
    with LOCK:
        SEEN.clear()
        MINTED.clear()


def tick(**env_extra: str) -> tuple[int, str]:
    env = {**os.environ, "HARNESS_ROOT": str(ROOT), "NO_COLOR": "1", "OUT": str(OUT),
           "PATH": f"{FAKEBIN}:{os.environ['PATH']}", "GIT_CONFIG_GLOBAL": str(GITGLOBAL),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GH_TOKEN": "ghp_user_secret",
           "FAKE_KEYCHAIN": str(KEYCHAIN), "HARNESS_GITHUB_API": API, **env_extra}
    env.pop("HARNESS_NO_USAGE_LOG", None)
    p = subprocess.run([str(ROOT / "bin" / "watch-tick"), str(REPO)], env=env,
                       capture_output=True, text=True, timeout=300)
    return p.returncode, p.stderr


def rows() -> list[dict]:
    return [json.loads(x) for x in RUNS.read_text().splitlines()] if RUNS.exists() else []


def out(name: str) -> str:
    f = OUT / name
    return f.read_text() if f.exists() else ""


def ran() -> bool:
    return (OUT / "ran").exists()


def remote_sha(ref: str) -> str:
    p = subprocess.run(["git", "rev-parse", "--verify", "-q", ref], cwd=BARE, env=GENV,
                       capture_output=True, text=True)
    return p.stdout.strip()


server = HTTPServer(("127.0.0.1", 0), Fake)
API = f"http://127.0.0.1:{server.server_port}"
threading.Thread(target=server.serve_forever, daemon=True).start()

try:
    for d in (ROOT / "config", ROOT / "bin", WS, FAKEBIN, OUT, ORG, BARE.parent):
        d.mkdir(parents=True, exist_ok=True)
    (ROOT / "lib").symlink_to(TARGET / "lib")
    for b in ("watch-tick", "org-watch"):
        (ROOT / "bin" / b).symlink_to(TARGET / "bin" / b)
    for name, body in (("gh", FAKE_GH), ("security", FAKE_SECURITY)):
        (FAKEBIN / name).write_text(body)
        (FAKEBIN / name).chmod(0o755)
    GITGLOBAL.write_text(GLOBAL_GITCONFIG)
    subprocess.run(["openssl", "genrsa", "-out", str(TMP / "key.pem"), "2048"],
                   capture_output=True, check=True)
    subprocess.run(["openssl", "rsa", "-in", str(TMP / "key.pem"), "-pubout", "-out",
                    str(TMP / "pub.pem")], capture_output=True, check=True)
    KEYCHAIN.write_text(json.dumps({f"agent-harness.org-watch.app/{APP_ID}":
                                    base64.b64encode((TMP / "key.pem").read_bytes()).decode()}))

    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(BARE)], check=True, env=GENV)
    subprocess.run(["git", "init", "-q", "-b", "main", str(REPO)], check=True, env=GENV)
    poll = REPO / ".claude" / "dev-loop" / "poll"
    poll.parent.mkdir(parents=True)
    poll.write_text(POLL)
    poll.chmod(0o755)
    hook = REPO / ".githooks" / "pre-push"
    hook.parent.mkdir()
    hook.write_text(REPO_HOOK)
    hook.chmod(0o755)
    for args in (["remote", "add", "origin", f"file://{BARE}"], ["add", "."],
                 ["commit", "-qm", "init"], ["push", "-q", "origin", "main", "main:trunk"],
                 ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
                 ["config", "core.hooksPath", ".githooks"]):
        subprocess.run(["git", *args], cwd=REPO, check=True, env=GENV, capture_output=True)
    subprocess.run(["git", "fetch", "-q", "origin"], cwd=REPO, check=True, env=GENV)
    TRUSTED = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, check=True, env=GENV,
                             capture_output=True, text=True).stdout.strip()
    config()
    state()

    # ------------------------------------------------------------ 1. app
    reset()
    code, err = tick(TEST_MODE="app")
    r = rows()[-1] if rows() else {}
    tok = MINTED[0] if MINTED else "<none minted>"
    env = out("env.txt")
    envd = dict(line.split("=", 1) for line in env.splitlines() if "=" in line)
    check("app-runs", ran() and code == 0 and r.get("outcome") == "ran", f"exit {code} {r} {err[-400:]}")
    auth_file = envd.get("HARNESS_WORKER_AUTH_FILE", "")
    check("app-env-auth-file", auth_file.endswith("/worker-auth"), auth_file)
    tok_vars = [k for k in envd if k.endswith("_TOKEN") or k == "GH_TOKEN"]
    check("app-env-no-token", not tok_vars and tok not in env and "ghp_user_secret" not in env,
          str(tok_vars))
    check("app-env-author", envd.get("GIT_AUTHOR_NAME") == BOT
          and envd.get("GIT_AUTHOR_EMAIL") == BOT_EMAIL
          and envd.get("GIT_COMMITTER_NAME") == BOT and envd.get("GIT_COMMITTER_EMAIL") == BOT_EMAIL,
          f"{envd.get('GIT_AUTHOR_NAME')} <{envd.get('GIT_AUTHOR_EMAIL')}>")
    check("app-env-isolation", envd.get("GIT_CONFIG_NOSYSTEM") == "1"
          and envd.get("SSH_AUTH_SOCK", "x") == "" and envd.get("HARNESS_WORKER_IDENTITY") == BOT,
          str({k: envd.get(k) for k in ("GIT_CONFIG_NOSYSTEM", "SSH_AUTH_SOCK")}))
    check("app-commit-as-bot-unsigned", out("commit-exit.txt").strip() == "0"
          and out("commit.txt").strip() == f"{BOT}|{BOT_EMAIL}|{BOT}|{BOT_EMAIL}",
          out("commit.txt") + out("commit-out.txt"))
    check("app-gpgsign-false", out("gpgsign.txt").strip() == "false", out("gpgsign.txt"))

    def effective(listing: str) -> list[str]:
        vals = listing.split("\n")[:-1] if listing.endswith("\n") else listing.split("\n")
        last_reset = max((i for i, v in enumerate(vals) if v == ""), default=-1)
        return vals[last_reset + 1:]
    check("app-helpers-only-worker", effective(out("helpers.txt")) == ["harness-worker"]
          and effective(out("helpers-url.txt")) == [], repr(out("helpers.txt")))
    check("app-gh-gets-token", out("gh-token.txt").strip() == tok, out("gh-token.txt")[:200])
    check("app-gh-refuses-without-file", out("gh-gone-exit.txt").strip() == "4",
          out("gh-gone-exit.txt"))
    check("app-ssh-rewritten", out("ssh-url.txt").strip() == "https://github.com/acme/app.git",
          out("ssh-url.txt"))
    check("app-ssh-refused", out("ssh-exit.txt").strip() == "128", out("ssh-exit.txt"))
    check("app-gh-config-empty", out("ghcfg.txt").strip() == "0", out("ghcfg.txt"))
    check("app-token-file-0600", out("perm.txt").strip() == "-rw-------", out("perm.txt"))
    check("app-token-file-gone", auth_file and not Path(auth_file).exists()
          and not Path(auth_file).parent.exists(), auth_file)
    deletes = [s["auth"] for s in SEEN if s["method"] == "DELETE"
               and s["path"] == "/installation/token"]
    check("app-every-token-revoked", MINTED and sorted(deletes) == sorted(MINTED),
          f"minted {len(MINTED)} revoked {len(deletes)}")
    # Zero counts are written as null, like direct_push: absent or null both mean 0.
    check("app-row-identity", r.get("identity") == BOT and not r.get("tokens_unrevoked")
          and not r.get("token_refresh_errors"), str(r))
    check("app-no-secret-in-output", tok not in err, err[-200:])

    # ------------------------------------------------------------ 2. mint
    mints = [s for s in SEEN if s["path"].endswith("/access_tokens")]
    check("mint-one-repo-worker-perms", len(mints) == 1 and mints[0]["body"] == {
        "repositories": ["app"], "permissions": WORKER_PERMS}, str([m["body"] for m in mints]))
    users = [s for s in SEEN if s["path"].startswith("/users/")]
    check("mint-bot-lookup-uses-token", len(users) == 1 and users[0]["auth"] == tok, str(users))

    # ------------------------------------------------------------ 6. creds
    cred_gh = out("cred-gh.txt")
    check("creds-github-token", out("cred-gh-exit.txt").strip() == "0"
          and f"password={tok}" in cred_gh and "username=x-access-token" in cred_gh
          and "LEAKED" not in cred_gh, cred_gh[:300])
    cred_ex = out("cred-ex.txt")
    check("creds-other-host-nothing", out("cred-ex-exit.txt").strip() != "0"
          and "password=" not in cred_ex and "LEAKED" not in cred_ex,
          f"exit {out('cred-ex-exit.txt').strip()} {cred_ex[:300]}")

    # ------------------------------------------------------------ 5. pre-push
    work = subprocess.run(["git", "rev-parse", "agent/x"], cwd=REPO, env=GENV,
                          capture_output=True, text=True).stdout.strip()
    for b, ref in (("next", "refs/heads/next"), ("main", "refs/heads/main"),
                   ("trunk", "refs/heads/trunk")):
        txt = out(f"push-{b}.txt")
        check(f"prepush-refuses-{b}", out(f"push-{b}-exit.txt").strip() not in ("", "0")
              and f"watch-tick: an unattended run may not push to {ref}" in txt
              and remote_sha(ref) != work, txt[-300:])
    n = "refs_heads_agent_x"
    check("prepush-allows-work-branch", out(f"push-{n}-exit.txt").strip() == "0"
          and remote_sha("refs/heads/agent/x") == work and work, out(f"push-{n}.txt")[-300:])
    cred_http = out("cred-http.txt")
    check("creds-plain-http-nothing", "password=" not in cred_http, cred_http[:300])
    check("gh-auth-token-refused", out("gh-auth-token-exit.txt").strip() == "3"
          and "refused" in out("gh-auth-token.txt"), out("gh-auth-token.txt")[:300])
    st = out("gh-showtoken.txt").split("\n")
    check("gh-show-token-forms-refused", len([l for l in st if l.endswith(" 3")]) == 3, str(st))
    hook_in = out("repo-hook.txt")
    check("prepush-repo-hook-runs", "refs/heads/agent/x" in hook_in
          and "refs/heads/next" not in hook_in and "refs/heads/main" not in hook_in, hook_in)
    subprocess.run(["git", "checkout", "-q", "main"], cwd=REPO, env=GENV, capture_output=True)

    # ------------------------------------------------------------ 3. mint-fail
    for label, kw in (("403", {"mint": (403, "Resource not accessible by integration")}),
                      ("no-installation", {"mint": (404, "Not Found")})):
        reset(**kw)
        code, err = tick(TEST_MODE="app")
        r = rows()[-1] if rows() else {}
        check(f"mint-fail-{label}", not ran() and code == 1 and r.get("outcome") == "skipped"
              and "App token" in r.get("reason", ""), f"exit {code} {r} {err[-300:]}")
    reset(no_user=True)
    code, err = tick(TEST_MODE="app")
    r = rows()[-1] if rows() else {}
    deletes = [s["auth"] for s in SEEN if s["method"] == "DELETE"]
    check("mint-fail-bot-lookup", not ran() and code == 1 and "App token" in r.get("reason", "")
          and MINTED and sorted(deletes) == sorted(MINTED),
          f"exit {code} {r} minted {len(MINTED)} revoked {len(deletes)}")
    reset(no_repo=True)
    code, err = tick(TEST_MODE="app")
    r = rows()[-1] if rows() else {}
    deletes = [s["auth"] for s in SEEN if s["method"] == "DELETE"]
    check("mint-fail-default-branch", not ran() and code == 1
          and "App token" in r.get("reason", "") and MINTED and sorted(deletes) == sorted(MINTED),
          f"exit {code} {r} minted {len(MINTED)} revoked {len(deletes)}")
    reset()
    KEYCHAIN.write_text("{}")
    code, err = tick(TEST_MODE="app")
    r = rows()[-1] if rows() else {}
    check("mint-fail-no-key", not ran() and code == 1 and "App token" in r.get("reason", "")
          and "Traceback" not in err, f"exit {code} {r} {err[-300:]}")

    # ------------------------------------------------------------ 4. no-app
    config(app=False)
    reset()
    code, err = tick()
    r = rows()[-1] if rows() else {}
    env = out("env.txt")
    check("no-app-runs", ran() and code == 0 and r.get("identity") == "machine-user"
          and not SEEN, f"exit {code} {r} calls {len(SEEN)}")
    check("no-app-no-worker-env", "HARNESS_WORKER_AUTH_FILE" not in env
          and "GIT_CONFIG_COUNT" not in env, "")

    # ------------------------------------------------------------ auto-merge
    # Only a standard worker, as the App, in a listed repo gets the real gh's path.
    worker = ROOT / "bin" / "agent-worker"
    worker.write_text("""#!/bin/sh
printf '%s' "$HARNESS_AUTO_MERGE" > "$OUT/auto.txt"
gh api -X PUT repos/acme/app/pulls/1/merge 2> /dev/null; echo $? > "$OUT/merge-exit.txt"
echo '{"cost_usd": 0, "merged": {"pr": 1, "sha": "a", "head": "b", "base": "c", "x": "y"}}' > "$HARNESS_COST_FILE"
""")
    worker.chmod(0o755)
    KEYCHAIN.write_text(json.dumps({f"agent-harness.org-watch.app/{APP_ID}":
                                    base64.b64encode((TMP / "key.pem").read_bytes()).decode()}))
    state(worker={"kind": "standard", "base_branch": "trunk", "gate": "scripts/gate.sh"})
    for name, app, listed, on in (("on", True, "Acme/App", True), ("other-repo", True, "acme/x", False),
                                  ("no-app", False, "acme/app", False)):
        config(app=app, merge=listed)
        reset()
        code, err = tick(HARNESS_AUTO_MERGE="inherited")
        got = json.loads(out("auto.txt") or "{}")
        r = rows()[-1] if rows() else {}
        check(f"auto-merge-{name}", code == 0 and got == ({
            "gh": str(FAKEBIN / "gh"), "worker_script": ".claude/dev-loop/poll",
            "enablement_file": ".agent/autonomy.yaml"} if on else {})
            and out("merge-exit.txt").strip() == "3"  # the gh on PATH still refuses
            and r.get("merged") == {"pr": 1, "sha": "a", "head": "b", "base": "c"}
            and ("needs org_watch.app" in err) == (name == "no-app"), f"{got} {r} {err[-300:]}")

    # ------------------------------------------------------------ 7. refresh
    print("skip refresh: TOKEN_REFRESH_SECS has no override; not testable across a subprocess")
finally:
    server.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)

print("org-watch-identity: " + ("FAIL " + ", ".join(FAILS) if FAILS else "all cases judged correctly"))
sys.exit(1 if FAILS else 0)
