"""The org-watch worker's GitHub App: keychain, JWT, installation tokens.

Stdlib only. The JWT (RS256) is signed by `openssl`, which macOS ships, so no
crypto package is needed.

THE PRIVATE KEY never reaches a command line, where `ps` would show it: it
goes into the keychain through `security -i` on stdin, and comes out on
stdout. While a JWT is signed it sits for milliseconds in a 0600 file in a
0700 directory, then is deleted. A worker running as the same macOS user can
still read the keychain on purpose; that is the known gap a separate worker
user closes (docs/ORG-WATCH.md, Limits).

WHAT A WORKER MAY HOLD is fixed here, not in config: the permissions below and
no more. `check_installation` refuses an App granted anything else, and every
token is minted for one repo with exactly these permissions, plus each optional
one that the installation has.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The most a worker token may hold. Metadata read is implied by any other.
WORKER_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "metadata": "read",
}
# Allowed, not required: a token asks for one only when the installation has
# it, so an App without it still works. Commit statuses: the standard worker
# posts its gate result on the commit it pushes (bin/agent-worker). Checks: it
# reads the checks that a base branch requires before it merges a round.
OPTIONAL_PERMISSIONS: dict[str, str] = {
    "statuses": "write",
    "checks": "read",
}
_LEVEL = {"read": 1, "write": 2, "admin": 3}

KEYCHAIN_SERVICE = "agent-harness.org-watch.app"


class AppError(Exception):
    """Anything that stops an App call. The message is safe to print: it never
    holds a key or a token."""


def api_base() -> str:
    # Overridable for the self-check's fake GitHub only.
    return os.environ.get("HARNESS_GITHUB_API", "https://api.github.com").rstrip("/")


# --------------------------------------------------------------------------
# Keychain
# --------------------------------------------------------------------------


def _security() -> str:
    path = shutil.which("security")
    if not path:
        raise AppError("the macOS `security` tool is not on PATH")
    return path


def store_key(app_id: int, pem: str) -> None:
    """Put the private key in the login keychain (replacing an older one)."""
    blob = base64.b64encode(pem.encode()).decode()  # one line, no quoting issues
    cmd = (f'add-generic-password -U -s "{KEYCHAIN_SERVICE}" -a "{app_id}" '
           f'-l "agent-harness org-watch App {app_id}" -w "{blob}"\n')
    p = subprocess.run([_security(), "-i"], input=cmd, capture_output=True, text=True,
                       timeout=60)
    if p.returncode != 0 or (p.stderr or "").strip():
        raise AppError("could not store the key in the keychain: "
                       + ((p.stderr or "").strip().splitlines() or ["unknown error"])[-1])
    if load_key(app_id) != pem:
        raise AppError("the keychain did not return the key that was stored")


def load_key(app_id: int) -> str:
    p = subprocess.run([_security(), "find-generic-password", "-s", KEYCHAIN_SERVICE,
                        "-a", str(app_id), "-w"], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise AppError(f"no private key for App {app_id} in the keychain "
                       "(run `bin/org-watch app setup`)")
    try:
        return base64.b64decode(p.stdout.strip(), validate=True).decode()
    except (ValueError, UnicodeDecodeError) as exc:
        raise AppError(f"the keychain item for App {app_id} is not a stored key") from exc


def check_pem(pem: str) -> None:
    """A private key openssl can read, and nothing else."""
    if "PRIVATE KEY-----" not in pem:
        raise AppError("that file is not a PEM private key")
    with _key_file(pem) as path:
        p = subprocess.run(["openssl", "pkey", "-in", path, "-noout"],
                           capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise AppError("openssl cannot read that private key")


# --------------------------------------------------------------------------
# JWT
# --------------------------------------------------------------------------


class _key_file:
    """The key in a private file for the one openssl call that needs it."""

    def __init__(self, pem: str) -> None:
        self.pem = pem

    def __enter__(self) -> str:
        self.dir = tempfile.mkdtemp(prefix="org-watch-key-")
        os.chmod(self.dir, 0o700)
        self.path = os.path.join(self.dir, "key.pem")
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(self.pem)
        return self.path

    def __exit__(self, *exc: Any) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_jwt(app_id: int, pem: str, now: float | None = None) -> str:
    """A 9-minute JWT for the App (GitHub allows at most 10, and clocks drift)."""
    t = int(now if now is not None else time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = _b64url(json.dumps({"iat": t - 60, "exp": t + 540, "iss": str(app_id)},
                                separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode()
    with _key_file(pem) as path:
        p = subprocess.run(["openssl", "dgst", "-sha256", "-sign", path], input=signing_input,
                           capture_output=True, timeout=60)
    if p.returncode != 0 or not p.stdout:
        raise AppError("openssl could not sign the App JWT")
    return f"{header}.{claims}.{_b64url(p.stdout)}"


# --------------------------------------------------------------------------
# GitHub API
# --------------------------------------------------------------------------


def call(method: str, path: str, auth: str, body: dict[str, Any] | None = None) -> Any:
    """One API call. `auth` is a JWT or a token; it never appears in an error."""
    req = urllib.request.Request(
        api_base() + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {auth}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agent-harness-org-watch"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read() or b"{}").get("message") or ""
        except ValueError:
            msg = ""
        raise AppError(f"GitHub {method} {path}: HTTP {exc.code} {msg}".rstrip()) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AppError(f"GitHub {method} {path}: {exc}") from None
    return json.loads(raw) if raw else None


@dataclass
class Token:
    value: str
    expires_at: str
    repo: str

    def __repr__(self) -> str:  # never print the value
        return f"Token(repo={self.repo!r}, expires_at={self.expires_at!r})"


def token_permissions(installation_id: int, jwt: str) -> dict[str, str]:
    """WORKER_PERMISSIONS plus each optional one the installation has.

    GitHub refuses a token request that names a permission the installation
    lacks. If the lookup fails, ask for no optional one: the worker reports
    the missing ability itself."""
    perms = dict(WORKER_PERMISSIONS)
    try:
        have = (call("GET", f"/app/installations/{installation_id}", jwt) or {}).get(
            "permissions") or {}
    except AppError:
        return perms
    for name, level in OPTIONAL_PERMISSIONS.items():
        if _LEVEL.get(str(have.get(name)), 0) >= _LEVEL[level]:
            perms[name] = level
    return perms


def mint_token(app_id: int, installation_id: int, repo: str) -> Token:
    """An installation token for ONE repo ("owner/name") with token_permissions."""
    name = repo.split("/")[-1]
    jwt = make_jwt(app_id, load_key(app_id))
    data = call("POST", f"/app/installations/{installation_id}/access_tokens", jwt,
                {"repositories": [name], "permissions": token_permissions(installation_id, jwt)})
    if not isinstance(data, dict) or not data.get("token"):
        raise AppError("GitHub returned no installation token")
    granted = data.get("permissions") or {}
    over = excess(granted)
    if over:
        revoke_token(data["token"])
        raise AppError(f"the token came back with more than a worker may hold: {over}")
    reached = [str(r.get("full_name") or "").lower() for r in data.get("repositories") or []]
    if reached and reached != [repo.lower()]:
        revoke_token(data["token"])
        raise AppError(f"the token reaches {reached}, not only {repo}")
    return Token(str(data["token"]), str(data.get("expires_at") or ""), repo)


def revoke_token(token: str) -> None:
    call("DELETE", "/installation/token", token)


def excess(perms: dict[str, Any]) -> list[str]:
    """Permissions beyond WORKER_PERMISSIONS and OPTIONAL_PERMISSIONS, as
    `name:level`, sorted."""
    out = []
    for name, level in sorted((perms or {}).items()):
        allowed = WORKER_PERMISSIONS.get(name) or OPTIONAL_PERMISSIONS.get(name)
        if allowed is None or _LEVEL.get(str(level), 99) > _LEVEL[allowed]:
            out.append(f"{name}:{level}")
    return out


@dataclass
class InstallationReport:
    app_slug: str
    owner: str
    selection: str
    permissions: dict[str, str]
    repos: list[str]
    problems: list[str]


def check_installation(app_id: int, installation_id: int, owners: set[str]) -> InstallationReport:
    """What the App may do, and every reason a worker must not use it."""
    jwt = make_jwt(app_id, load_key(app_id))
    app = call("GET", "/app", jwt) or {}
    inst = call("GET", f"/app/installations/{installation_id}", jwt) or {}
    owner = str((inst.get("account") or {}).get("login") or "")
    perms = {str(k): str(v) for k, v in (inst.get("permissions") or {}).items()}
    selection = str(inst.get("repository_selection") or "")
    problems = []
    over = excess(perms)
    if over:
        problems.append("the App has permissions a worker must not hold: " + ", ".join(over)
                        + ". Remove them in the App's settings, then accept the change "
                        "in the installation.")
    if selection != "selected":
        problems.append(f"the installation reaches {selection or 'unknown'} repositories; "
                        "install it on selected repositories only")
    if owners and owner.lower() not in {o.lower() for o in owners}:
        problems.append(f"the installation is on {owner or 'an unknown account'}, which org "
                        "watch does not watch")
    repos: list[str] = []
    data = call("POST", f"/app/installations/{installation_id}/access_tokens", jwt,
                {"permissions": {"metadata": "read"}})
    token = str((data or {}).get("token") or "")
    if not token:
        raise AppError("GitHub returned no token to list the installation's repos")
    try:
        listed = call("GET", "/installation/repositories?per_page=100", token) or {}
        repos = sorted(str(r.get("full_name")) for r in listed.get("repositories") or [])
    finally:
        revoke_token(token)
    return InstallationReport(str(app.get("slug") or ""), owner, selection, perms, repos,
                              problems)


def find_installation(app_id: int, owner: str) -> int:
    """The App's installation id on `owner`; one must exist."""
    jwt = make_jwt(app_id, load_key(app_id))
    for inst in call("GET", "/app/installations?per_page=100", jwt) or []:
        if str((inst.get("account") or {}).get("login") or "").lower() == owner.lower():
            return int(inst["id"])
    raise AppError(f"App {app_id} is not installed on {owner}; install it there first")


def bot_identity(app_slug: str, user_id: int) -> tuple[str, str]:
    """The commit name and email GitHub links to the App's bot account."""
    return f"{app_slug}[bot]", f"{user_id}+{app_slug}[bot]@users.noreply.github.com"


def worker_identity(app_id: int, token: str) -> tuple[str, str]:
    """(name, email) for the App's bot account, looked up from GitHub.

    The email needs the bot's *user* id, not the App id: with the wrong one,
    GitHub shows the commits as an unknown author."""
    slug = str((call("GET", "/app", make_jwt(app_id, load_key(app_id))) or {}).get("slug") or "")
    if not slug:
        raise AppError("GitHub returned no slug for the App")
    user = call("GET", f"/users/{slug}%5Bbot%5D", token) or {}
    if not user.get("id"):
        raise AppError(f"GitHub returned no user id for {slug}[bot]")
    return bot_identity(slug, int(user["id"]))
