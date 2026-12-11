"""ssh-setup — generate an ed25519 key and register it with GitHub (non-blocking)."""

from __future__ import annotations

import os
import socket
from pathlib import Path

from devboost.core import log
from devboost.core.errors import GithubError
from devboost.core.registry import register
from devboost.exec.primitives import github
from devboost.model import Ctx, Module
from devboost.modules import _credentials as creds_src
from devboost.modules import _github_access as gha
from devboost.modules.secrets import Secrets, home

_BEGIN = "# BEGIN devboost-managed"
_END = "# END devboost-managed"
_BLOCK = (
    f"{_BEGIN}\n"
    "Host *\n"
    "  IdentityFile ~/.ssh/id_ed25519\n"
    "  IdentitiesOnly yes\n"
    "  AddKeysToAgent yes\n"
    "{keychain}"
    "  HashKnownHosts yes\n"
    # Long-lived SSH sessions that go quiet get dropped by NAT and stateful firewalls.
    # The case that bites is a remote container build: `docker buildx` reaches a remote
    # builder by shelling out to `ssh … docker system dial-stdio`, and that stream is
    # idle for as long as a compile takes. A 25-minute build survives; an 80-minute one
    # dies with "client_loop: send disconnect: Broken pipe" AFTER the work is done, and
    # the build is lost. Keepalive costs one packet every 30s and removes the class.
    "  ServerAliveInterval 30\n"
    "  ServerAliveCountMax 10\n"
    "  TCPKeepAlive yes\n"
    f"{_END}"
)
#: macOS only (spec 4.5, F8): keep the key's passphrase in the login Keychain. IgnoreUnknown
#: first, so an OpenSSH without Apple's patch (e.g. Homebrew's) skips the option.
_KEYCHAIN = "  IgnoreUnknown UseKeychain\n  UseKeychain yes\n"


def _block(mac: bool) -> str:
    return _BLOCK.replace("{keychain}", _KEYCHAIN if mac else "")


#: The host every dev-boost install clones from, and the one a fresh machine has never
#: seen. Without its key in known_hosts, `git clone git@github.com:…` fails with "Host key
#: verification failed" — which reads like a credentials problem and is not one.
_GITHUB_HOST = "github.com"


def _known_hosts() -> Path:
    return home() / ".ssh" / "known_hosts"


def github_known(text: str) -> bool:
    """Whether *text* already carries a github.com entry (hashed entries included)."""
    return any(
        line.strip() and not line.lstrip().startswith("#") and _GITHUB_HOST in line
        for line in text.splitlines()
    )


def seed_github_host_keys(ctx: Ctx) -> None:
    """Add GitHub's published SSH host keys to known_hosts, once.

    Best-effort: with no network the install carries on and the next run retries. An
    existing github.com entry is never touched — a pinned or hashed entry the user already
    trusts stays exactly as it is.
    """
    path = _known_hosts()
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if github_known(existing):
        return
    keys = github.host_keys()
    if not keys:
        log.warn("ssh-setup: could not fetch GitHub's host keys — SSH clones may prompt; "
                 "the next run retries")
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = "".join(f"{_GITHUB_HOST} {k}\n" for k in keys)
    with path.open("a", encoding="utf-8") as fh:
        if existing and not existing.endswith("\n"):
            fh.write("\n")
        fh.write(body)
    path.chmod(0o600)
    log.ok(f"ssh-setup: trusted {len(keys)} GitHub host key(s)")


def _state_marker() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(home() / ".local" / "state")
    return Path(state) / "devboost" / "ssh-key-registered"


def _ensure_block(text: str, *, mac: bool = False) -> str:
    block = _block(mac)
    if _BEGIN not in text:
        return (text + "\n" if text and not text.endswith("\n") else text) + block + "\n"
    out: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line.strip() == _BEGIN:
            out.extend(block.splitlines())
            skipping = True
            continue
        if skipping:
            if line.strip() == _END:
                skipping = False
            continue
        out.append(line)
    return "\n".join(out) + "\n"


def _config() -> Path:
    return home() / ".ssh" / "config"


def ensure_config(ctx: Ctx) -> None:
    """Write dev-boost's managed block in ~/.ssh/config for this OS (macOS: UseKeychain),
    keeping every other line. Idempotent: an unchanged file is not rewritten. Raises
    OSError when the file cannot be read or written."""
    cfg = _config()
    cfg.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    old = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    new = _ensure_block(old, mac=ctx.os.family == "macos")
    if new != old:
        cfg.write_text(new, encoding="utf-8")


def keychain_configured() -> bool:
    """The managed block carries `UseKeychain yes` (macOS keeps the passphrase)."""
    try:
        text = _config().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    begin, end = text.find(_BEGIN), text.find(_END)
    return 0 <= begin < end and "UseKeychain yes" in text[begin:end]


@register
class SshSetup(Module):
    name = "ssh-setup"
    category = "base"
    description = "Generate ed25519 key and register it with GitHub (non-blocking)."
    requires = (Secrets,)
    profiles = ("base",)
    # ssh-keygen ships with macOS; the upload is a urllib call and the token comes from
    # _credentials.github_credentials — nothing Linux-only on this path.
    portable = True

    def verify(self, ctx: Ctx) -> bool:
        # Deliberately NOT including the known_hosts entry: seeding it needs a network
        # fetch, so a machine that cannot reach api.github.com would verify as broken for
        # something that is hygiene, not a broken install. install() seeds it and is
        # idempotent, so a re-run repairs a machine that predates this.
        return (home() / ".ssh" / "id_ed25519.pub").exists() and _state_marker().exists()

    def install(self, ctx: Ctx) -> None:
        ssh = home() / ".ssh"
        ssh.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = ssh / "id_ed25519"
        title = f"devboost:{socket.gethostname()}"
        if not key.exists():
            ctx.ex.run(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", title, "-f", str(key)]
            )

        # Before anything that clones: a fresh machine has never seen github.com.
        seed_github_host_keys(ctx)

        ensure_config(ctx)

        pub = ssh / "id_ed25519.pub"
        if not pub.exists():
            return  # keygen deferred to a real run; nothing to upload yet
        data = creds_src.github_credentials(ctx)
        if data is None:
            log.warn(
                "ssh-setup: no GitHub credentials found (bundle, gh, git credentials) "
                "— key not uploaded yet"
            )
            return  # non-blocking; retried next run
        try:
            info = gha.key_info(ctx)
            if info is None:
                return  # keygen deferred to a real run; nothing to register yet
            on_account = _report(ctx, gha.registration(ctx, data["GITHUB_PAT"], info))
        except GithubError as exc:
            log.warn(f"ssh-setup: GitHub key check failed ({exc}) — will retry on next run")
            return  # non-blocking
        if on_account:
            marker = _state_marker()
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()


def _report(ctx: Ctx, reg: gha.Registration) -> bool:
    """Say what GitHub has for the key (never silent); True when it is on this account."""
    if reg.state == "registered":
        added = f" (added {reg.created_at[:10]})" if reg.created_at else ""
        log.ok(f'ssh-setup: key already on GitHub as "{reg.title}"{added}')
        return True
    if reg.state == "added":
        log.ok(f'ssh-setup: added to GitHub as "{reg.title}"')
        return True
    if reg.state == "elsewhere":
        log.warn("ssh-setup: key is already on another GitHub account; nothing changed "
                 "(`devboost github status` shows which)")
        return False
    # unlisted: the token may not list keys (spec 4.4) — the SSH proof is all there is.
    log.warn(f"ssh-setup: this token cannot list GitHub keys ({reg.reason}); checking over SSH")
    proof = gha.ssh_proof(ctx)
    if proof.ok:
        log.ok(f"ssh-setup: SSH to GitHub works (as {proof.user})")
    else:
        log.warn(f"ssh-setup: SSH to GitHub does not work yet ({proof.reason}) — "
                 "run `devboost github`")
    return False
