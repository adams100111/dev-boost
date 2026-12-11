"""GitHub access for this machine: its SSH key, the key's registration, the SSH proof.

Shared by `devboost github` and `ssh-setup`, so both report the same thing. Every check
says what it found; nothing here passes silently ("already done" is reported too).
"""

from __future__ import annotations

import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from devboost.core import log
from devboost.core.errors import GithubError, InstallError
from devboost.exec.primitives import github
from devboost.exec.primitives.github import HttpFn, KeyInUse
from devboost.model import Ctx
from devboost.modules.secrets import home

#: The machine key: dev-boost's managed ~/.ssh/config block pins it (ssh_setup._BLOCK).
_KEY_NAME = "id_ed25519"
#: Printed before an interactive ssh-keygen, which then asks the passphrase itself (spec 4.3).
_PASSPHRASE_HINT = (
    "Passphrase for this machine's GitHub key (Enter for none: best for a machine agents "
    "use unattended):"
)
_SSH_PROOF = ["ssh", "-T", "-o", "BatchMode=yes", "git@github.com"]
#: GitHub's greeting; ssh exits 1 even on success (no shell is given).
_HI = re.compile(r"Hi (\S+)! You've successfully authenticated")
#: Seconds the proof may take: a dead network must not hang `devboost github status`.
_SSH_TIMEOUT = 30.0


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
    # An empty passphrase that does not open the key means it has one.
    encrypted = not ctx.ex.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)]).ok
    return KeyInfo(key, fingerprint, encrypted)


def key_info(ctx: Ctx) -> KeyInfo | None:
    """The machine key's fingerprint and whether it has a passphrase; None when absent."""
    key = _key_path()
    return _probe(ctx, key) if key.exists() else None


def ensure_key(ctx: Ctx, *, interactive: bool) -> KeyInfo:
    """The machine key, made when there is none. An existing key is never touched.

    *interactive*: ssh-keygen gets the terminal and asks the passphrase itself;
    otherwise the key gets an empty passphrase (unattended, as ssh-setup always did).
    Raises InstallError when ssh-keygen fails.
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
    if not ssh.is_dir():
        return []
    return sorted(
        p.name for p in ssh.iterdir()
        if p.name != _KEY_NAME and p.is_file() and _is_private_key(p)
    )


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
    body = github.key_body(pub.read_text(encoding="utf-8"))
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


def _agent_empty(ctx: Ctx) -> bool:
    # ssh-add(1): exit 1 = the agent holds no identities, 2 = no agent to ask. Either way
    # an encrypted key cannot have been offered.
    return ctx.ex.run(["ssh-add", "-l"]).code in (1, 2)


def ssh_proof(ctx: Ctx) -> SshProof:
    """`ssh -T git@github.com`: who GitHub says this machine is, or why it would not say."""
    res = ctx.ex.run(_SSH_PROOF, timeout=_SSH_TIMEOUT)
    out = res.stdout + res.stderr
    hi = _HI.search(out)
    if hi:
        return SshProof(True, hi.group(1))
    if "Permission denied (publickey)" in out:
        info = key_info(ctx)
        if info is not None and info.encrypted and _agent_empty(ctx):
            return SshProof(False, reason="locked")
        return SshProof(False, reason="denied")
    if "Host key verification failed" in out:
        return SshProof(False, reason="hostkey")
    return SshProof(False, reason="other")
