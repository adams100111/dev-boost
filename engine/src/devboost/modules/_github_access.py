"""GitHub access for this machine: gh's login, its SSH key, the key's registration, the proof.

Shared by `devboost github` and `ssh-setup`, so both report the same thing. Every check
says what it found; nothing here passes silently ("already done" is reported too).
"""

from __future__ import annotations

import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from devboost.core import log
from devboost.core.errors import GithubError, InstallError
from devboost.exec.primitives import github, pkg
from devboost.exec.primitives.github import HttpFn, KeyInUse
from devboost.model import Ctx
from devboost.modules import _ssh_agent
from devboost.modules.secrets import home

#: The machine key: dev-boost's managed ~/.ssh/config block pins it (ssh_setup._BLOCK).
_KEY_NAME = "id_ed25519"
#: Printed before an interactive ssh-keygen, which then asks the passphrase itself (spec 4.3).
_PASSPHRASE_HINT = (
    "Passphrase for this machine's GitHub key (Enter for none: best for a machine agents "
    "use unattended):"
)
#: OpenSSH's text for SSH_ERR_KEY_WRONG_PASSPHRASE (ssherr.c), as `ssh-keygen -y` prints it:
#: `Load key "<file>": incorrect passphrase supplied to decrypt private key`.
_WRONG_PASSPHRASE = "incorrect passphrase supplied to decrypt private key"
#: GitHub's greeting; ssh exits 1 even on success (no shell is given).
_HI = re.compile(r"Hi (\S+)! You've successfully authenticated")
#: Seconds the proof may take: a dead network must not hang `devboost github status`.
_SSH_TIMEOUT = 30.0
#: The same for gh's network calls (`gh auth status`, `gh auth token`).
GH_TIMEOUT = 30.0
#: What the executor answers for a command it stopped at its timeout (coreutils' code).
_TIMED_OUT = 124


def _key_path() -> Path:
    return home() / ".ssh" / _KEY_NAME


def _title() -> str:
    return f"devboost:{socket.gethostname()}"


@dataclass(frozen=True)
class KeyInfo:
    path: Path
    fingerprint: str
    encrypted: bool


def _probe(ctx: Ctx, key: Path) -> KeyInfo:
    pub = key.with_name(key.name + ".pub")
    # Without its .pub, ssh-keygen reads the public half from the private key file.
    res = ctx.ex.run(["ssh-keygen", "-lf", str(pub if pub.exists() else key)])
    fields = res.stdout.split()
    fingerprint = fields[1] if res.ok and len(fields) > 1 else ""
    # An empty passphrase that does not open the key means it has one; any other failure
    # (bad permissions, unreadable file, no ssh-keygen) is not a locked key.
    opened = ctx.ex.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)])
    if not opened.ok and _WRONG_PASSPHRASE not in opened.stderr:
        shown = log.printable(opened.stderr or f"exit {opened.code}", limit=300, one_line=True)
        raise GithubError(f"cannot read the machine key {key}: {shown}")
    return KeyInfo(key, fingerprint, not opened.ok)


def key_info(ctx: Ctx) -> KeyInfo | None:
    """The machine key's fingerprint and whether it has a passphrase; None when absent.
    Raises GithubError when the key cannot be read at all."""
    key = _key_path()
    return _probe(ctx, key) if key.exists() else None


def ensure_key(ctx: Ctx, *, interactive: bool) -> KeyInfo:
    """The machine key, made when there is none. An existing key is never touched.

    *interactive*: ssh-keygen gets the terminal and asks the passphrase itself;
    otherwise the key gets an empty passphrase (unattended, as ssh-setup always did).
    Raises InstallError when ssh-keygen fails, GithubError when the key (existing or just
    made) cannot be read.
    """
    existing = key_info(ctx)
    if existing is not None:
        return existing
    key = _key_path()
    key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    argv = ["ssh-keygen", "-t", "ed25519", "-C", _title(), "-f", str(key)]
    if interactive:
        log.info(_PASSPHRASE_HINT)
    else:
        argv += ["-N", ""]
    res = ctx.ex.run(argv, interactive=interactive)
    if not res.ok:
        raise InstallError("github", " ".join(argv), res.code)
    return _probe(ctx, key)


def _is_private_key(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
    except OSError:
        return False
    return first.startswith("-----BEGIN") and "PRIVATE KEY-----" in first


def other_keys() -> list[str]:
    """Names of the private keys in ~/.ssh other than the machine key (information only)."""
    ssh = home() / ".ssh"
    try:
        return sorted(
            p.name for p in ssh.iterdir()
            if p.name != _KEY_NAME and p.is_file() and _is_private_key(p)
        )
    except OSError:  # absent or unreadable ~/.ssh: nothing to list
        return []


@dataclass(frozen=True)
class Registration:
    state: Literal["registered", "added", "elsewhere", "unlisted"]
    title: str = ""
    created_at: str = ""
    reason: str = ""


def registration(
    ctx: Ctx, pat: str, info: KeyInfo, *, http: HttpFn | None = None
) -> Registration:
    """Whether the machine key is on the token's GitHub account, adding it when not.

    Matched by key body, never by title: an old key under this machine's title is another
    key. ``registered``: already there; ``added``: uploaded now; ``elsewhere``: GitHub says
    the body is on another account (nothing changed); ``unlisted``: the token may not list
    keys, or there is no public key file to compare. A failed upload for any other reason
    raises GithubError.
    """
    transport = http or github.urllib_http
    pub = info.path.with_name(info.path.name + ".pub")
    if not pub.exists():
        return Registration("unlisted", reason=f"no public key file {pub}")
    try:
        body = github.key_body(pub.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise GithubError(f"cannot read {pub}: {exc}") from exc
    try:
        keys = github.list_ssh_keys(pat, http=transport)
    except GithubError as exc:
        return Registration("unlisted", reason=str(exc))
    for k in keys:
        if k.key == body:
            return Registration("registered", k.title, k.created_at)
    title = _title()
    try:
        github.add_ssh_key(pat, body, title, http=transport)
    except KeyInUse:
        return Registration("elsewhere")
    return Registration("added", title)


@dataclass(frozen=True)
class SshProof:
    ok: bool
    user: str = ""
    reason: Literal["", "locked", "denied", "hostkey", "other"] = ""


def _agent_holds(ctx: Ctx, fingerprint: str, env: dict[str, str] | None) -> bool:
    # `ssh-add -l` lines: "<bits> <fingerprint> <comment> (<type>)"; exit 1 = no identities,
    # 2 = no agent. Other keys do not count: IdentitiesOnly offers only the machine key.
    res = ctx.ex.run(["ssh-add", "-l"], env=env)
    return res.ok and any(fingerprint in line.split() for line in res.stdout.splitlines())


def ssh_proof(ctx: Ctx) -> SshProof:
    """`ssh -T git@github.com`: who GitHub says this machine is, or why it would not say.
    The key is offered from the machine's own agent, never an inherited (forwarded) one:
    where `devboost github unlock` put it (spec 4.5)."""
    env = _ssh_agent.socket_env(ctx)
    # Only the machine key may answer: another account's key in the agent must not.
    # StrictHostKeyChecking=yes: an unknown github.com is refused, never written to
    # known_hosts (setup seeds GitHub's published keys first; status writes nothing).
    # AddKeysToAgent=no, UpdateHostKeys=no: the proof never changes the agent or
    # known_hosts either, whatever ~/.ssh/config says.
    argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "AddKeysToAgent=no",
            "-o", "UpdateHostKeys=no", "-i", str(_key_path()), "git@github.com"]
    res = ctx.ex.run(argv, env=env, timeout=_SSH_TIMEOUT)
    out = res.stdout + res.stderr
    hi = _HI.search(out)
    if hi:
        return SshProof(True, hi.group(1))
    if "Permission denied (publickey)" in out:
        info = key_info(ctx)
        if info is not None and info.encrypted and not _agent_holds(ctx, info.fingerprint, env):
            return SshProof(False, reason="locked")
        return SshProof(False, reason="denied")
    if "Host key verification failed" in out:
        return SshProof(False, reason="hostkey")
    return SshProof(False, reason="other")


# --- gh: status, login, scope ----------------------------------------------------------

#: The scope that lets gh's token list and add the account's SSH keys.
KEY_SCOPE = "admin:public_key"
_HOST = ["--hostname", "github.com"]
#: Printed instead of gh's browser launch on a machine with no display (spec 4.2).
_DEVICE_LINE = "Open https://github.com/login/device on any device and enter the code below"
#: `gh help environment`: "GH_BROWSER, BROWSER (in order of precedence): the web browser to
#: use for opening links." `true` takes the URL and does nothing, so a headless login never
#: prints gh's failing `xdg-open` noise.
_HEADLESS_ENV = {"GH_BROWSER": "true"}


@dataclass(frozen=True)
class GhStatus:
    user: str
    scopes: tuple[str, ...]
    protocol: str
    #: Where gh keeps the token: "keyring", a hosts.yml path (plain text), "GH_TOKEN", …
    storage: str = ""
    #: gh is signed in but could not reach GitHub to check the token (offline).
    unreachable: bool = False


def _blocks(text: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    for line in text.splitlines():
        # A block starts at an account line: "✓ Logged in to …", "X Failed to log in to …",
        # "X Timeout trying to log in to …" (gh's auth status, per account).
        if "Logged in to" in line or "log in to" in line:
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    return blocks


def _failed_active(text: str) -> list[str] | None:
    """The active account's block when gh could not check it (a timeout or an error)."""
    for block in _blocks(text):
        if "log in to" in block[0] and any("Active account: true" in ln for ln in block):
            return block
    return None


def _github_answers() -> bool:
    """api.github.com answers at all (any HTTP status): told apart from offline."""
    try:
        github.urllib_http("GET", github.API, {}, None)
    except GithubError:
        return False
    return True


def active_block(text: str) -> list[str] | None:
    """The lines of gh's active, logged-in account (gh prints one block per account)."""
    blocks = _blocks(text)
    for block in blocks:
        if "Logged in to" in block[0] and any("Active account: true" in ln for ln in block):
            return block
    # gh before multi-account support printed no "Active account" line: one block only.
    # When the active account's block is unreadable (its line is a timeout), the one block
    # left is another account's, so the fallback needs no "Active account" anywhere.
    if len(blocks) == 1 and "Logged in to" in blocks[0][0] and "Active account:" not in text:
        return blocks[0]
    return None


def _field(block: list[str], name: str) -> str:
    for line in block:
        _, sep, value = line.partition(f"{name}:")
        if sep:
            return value.strip()
    return ""


def gh_status(ctx: Ctx) -> GhStatus | None:
    """Who gh is signed in as on github.com, its token scopes and git protocol; None when
    gh is missing or not signed in."""
    if not ctx.ex.which("gh"):
        return None
    res = ctx.ex.run(["gh", "auth", "status", *_HOST], timeout=GH_TIMEOUT)
    if res.code == _TIMED_OUT:
        return GhStatus("", (), "", unreachable=True)
    text = res.stdout + "\n" + res.stderr
    block = active_block(text)
    if block is None:
        # gh prints "the token is invalid" for any error but a timeout, a DNS failure
        # included (cli/cli pkg/cmd/auth/status/status.go), so GitHub is asked directly:
        # offline is not "signed out", and must never start a fresh login.
        failed = _failed_active(text)
        if failed is None or ("Timeout trying" not in failed[0] and _github_answers()):
            return None
        who = re.search(r"account (\S+)", failed[0])
        stored = re.search(r"\(([^()]*)\)\s*$", failed[0])
        return GhStatus(who.group(1) if who else "", (), "",
                        stored.group(1) if stored else "", unreachable=True)
    # gh >= 2.40: "Logged in to github.com account <user>"; older: "… as <user>".
    user = re.search(r"(?:account|as) (\S+)", block[0])
    if user is None:
        return None
    scopes = tuple(
        s.strip().strip("'\"") for s in _field(block, "Token scopes").split(",") if s.strip()
    )
    # The account line ends in "(keyring)", "(/home/u/.config/gh/hosts.yml)", "(GH_TOKEN)".
    stored = re.search(r"\(([^()]*)\)\s*$", block[0])
    return GhStatus(user.group(1), scopes, _field(block, "Git operations protocol"),
                    stored.group(1) if stored else "")


def has_key_scope(st: GhStatus) -> bool:
    return KEY_SCOPE in st.scopes


def session_has_browser(family: str, env: Mapping[str, str]) -> bool:
    """Whether gh can open a browser for *this* session, which the machine's systemd target
    does not tell: a desktop box reached over SSH or mosh has none. Linux: a display
    (X11 or Wayland) in the environment; macOS: not an SSH session."""
    if family == "macos":
        return not (env.get("SSH_CONNECTION") or env.get("SSH_TTY"))
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def _web_flow(ctx: Ctx, argv: list[str]) -> bool:
    """Run gh's web flow with the terminal. A browser here: gh opens it and copies the code
    (`--clipboard`). None: no browser launch, dev-boost's own line instead."""
    if session_has_browser(ctx.os.family, os.environ):
        return ctx.ex.run([*argv, "--clipboard"], interactive=True).ok
    log.info(_DEVICE_LINE)
    return ctx.ex.run(argv, env=_HEADLESS_ENV, interactive=True).ok


LoginResult = Literal["ok", "login-failed", "setup-git-failed"]


def ensure_gh(ctx: Ctx) -> bool:
    """Install gh when missing (needs no terminal); True when it is on PATH afterwards.
    Raises InstallError when the package install fails."""
    if ctx.ex.which("gh"):
        return True
    log.info("gh is not installed yet — installing it first")
    pkg.install(ctx, "github-cli" if ctx.os.family == "arch" else "gh")
    if ctx.ex.which("gh"):
        return True
    log.error("gh is still not on PATH after installing it")
    return False


def setup_git(ctx: Ctx) -> bool:
    """`gh auth setup-git` (idempotent): git over HTTPS asks gh, so no token is stored."""
    if ctx.ex.run(["gh", "auth", "setup-git"]).ok:
        return True
    log.warn("gh auth setup-git failed — git over HTTPS will ask for credentials")
    return False


def login(ctx: Ctx, *, protocol: Literal["ssh", "https"]) -> LoginResult:
    """Install gh when missing, sign it in through the web flow (gh gets the terminal), then
    point git at it. ``--skip-ssh-key``: dev-boost owns the machine key, so gh never adds a
    second one. ``setup-git-failed``: signed in, but git over HTTPS will ask (warned)."""
    if not ensure_gh(ctx):
        return "login-failed"
    argv = ["gh", "auth", "login", *_HOST, "--git-protocol", protocol, "--web",
            "--skip-ssh-key"]
    if not _web_flow(ctx, argv):
        log.warn("gh auth login did not complete")
        return "login-failed"
    return "ok" if setup_git(ctx) else "setup-git-failed"


def refresh_key_scope(ctx: Ctx) -> bool:
    """Ask GitHub to add the key scope to gh's token (the same web flow as login)."""
    argv = ["gh", "auth", "refresh", *_HOST, "--scopes", KEY_SCOPE]
    return _web_flow(ctx, argv)
