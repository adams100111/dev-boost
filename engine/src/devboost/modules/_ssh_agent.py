"""The machine's own ssh-agent, for a key with a passphrase (spec 4.5).

Linux: one agent per user on ``$XDG_RUNTIME_DIR/openssh_agent``, kept by the systemd user
manager, which linger keeps running after the SSH session ends. ``environment.d`` gives the
path to systemd user services, ``agent_env()`` to the shell fragments. macOS: launchd runs
the agent already; ``ssh-add --apple-use-keychain`` keeps the passphrase in the Keychain.

Which distros ship a usable ``ssh-agent.socket`` user unit (checked 2026-12-11):

- Ubuntu 26.04: ``ListenStream=%t/openssh_agent`` and ``ExecStartPost=... set-environment
  SSH_AUTH_SOCK=%t/openssh_agent`` (/usr/lib/systemd/user/ssh-agent.socket on hp-ubts).
- Fedora ``openssh-clients`` 10.6p2-1.fc46 and 10.0p1-14.fc43: ships ssh-agent.{socket,service}
  but ``ListenStream=%t/ssh-agent.socket`` and sets no SSH_AUTH_SOCK (unit files read from
  dl.fedoraproject.org .../rawhide/Everything/x86_64/os/Packages/o/openssh-clients-10.6p2-1
  .fc46.x86_64.rpm and .../updates/43/.../openssh-clients-10.0p1-14.fc43.x86_64.rpm).
- Arch ``openssh`` 10.6p2-1: same, ``ListenStream=%t/ssh-agent.socket`` (from
  geo.mirror.pkgbuild.com/core/os/x86_64/openssh-10.6p2-1-x86_64.pkg.tar.zst; file list at
  archlinux.org/packages/core/x86_64/openssh/files/).

So the distro socket is used only when it listens on our path; anywhere else dev-boost runs
its own unit on ``%t/openssh_agent``, leaving the distro's socket as it is, and every
consumer names one path.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Literal

from devboost.core import log
from devboost.core.errors import InstallError
from devboost.exec import invoker
from devboost.exec.primitives import systemd, usermgmt
from devboost.model import Ctx

AgentState = Literal["not-needed", "unlocked", "locked", "not-set-up"]

_NAME = "ssh-agent"
DISTRO_UNIT = "ssh-agent.socket"
OWN_UNIT = "devboost-ssh-agent.service"
_LISTEN = "ListenStream=%t/openssh_agent"
_OWN_UNIT_TEXT = """\
[Unit]
Description=OpenSSH key agent (devboost, the machine's own)
Documentation=man:ssh-agent(1)

[Service]
Type=simple
# A socket left by a crashed agent makes `ssh-agent -a` fail with "Address already in use".
ExecStartPre=-/usr/bin/rm -f %t/openssh_agent
ExecStart=/usr/bin/ssh-agent -D -a %t/openssh_agent
# As Ubuntu's unit does: services started from now on see the agent without a re-login.
ExecStartPost=/usr/bin/systemctl --user set-environment SSH_AUTH_SOCK=%t/openssh_agent
SuccessExitStatus=2
Restart=on-failure

[Install]
WantedBy=default.target
"""
_ENVIRONMENT_D = "SSH_AUTH_SOCK=${XDG_RUNTIME_DIR}/openssh_agent\n"
_AGENT_ENV = 'export SSH_AUTH_SOCK="$XDG_RUNTIME_DIR/openssh_agent"\n'


def _config() -> Path:
    return Path(os.environ["HOME"]) / ".config"


def agent_env() -> Path:
    """The file the shell fragments source to reach the machine's agent."""
    return _config() / "devboost" / "ssh-agent.env"


def _environment_d() -> Path:
    return _config() / "environment.d" / "50-devboost-ssh-agent.conf"


def machine_socket() -> str:
    """The Linux machine agent's socket; never a forwarded one."""
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return f"{run}/openssh_agent"


def _write_if_changed(path: Path, text: str) -> bool:
    """Write *text* when it differs; True when it did. Atomic (a temp file beside it, then
    os.replace), so a reader (a login shell, systemd) never sees half a file; mode 0644,
    set explicitly rather than left to the umask."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except (OSError, UnicodeDecodeError):  # absent, unreadable or garbled: write it anew
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def _must(ctx: Ctx, argv: list[str]) -> str:
    """Run a step whose failure stops the setup; its stdout. A failure names the step and
    what it printed (e.g. "Failed to connect to bus" when there is no user manager)."""
    res = ctx.ex.run(argv)
    if not res.ok:
        said = log.quoted(res.stderr or res.stdout)
        raise InstallError(_NAME, f"{' '.join(argv)}: {said}".rstrip(": "), res.code)
    return res.stdout


def _uses_distro_unit(ctx: Ctx) -> bool:
    """The distro's socket unit listens on our path. Absent only when systemd says so: a
    failed query (no user bus under `su`, or before the user manager runs) is an error,
    never "absent", or the own unit would be set up beside the distro's socket."""
    state = _must(ctx, ["systemctl", "--user", "show", "-p", "LoadState", "--value",
                        DISTRO_UNIT]).strip()
    if state == "not-found":
        return False
    return _LISTEN in _must(ctx, ["systemctl", "--user", "cat", DISTRO_UNIT])


def _write_own_unit(ctx: Ctx) -> None:
    # Not systemd.write_user_unit: its daemon-reload result is not checked.
    changed = not systemd.unit_current(OWN_UNIT, _OWN_UNIT_TEXT)
    if changed:
        _write_if_changed(_config() / "systemd" / "user" / OWN_UNIT, _OWN_UNIT_TEXT)
    # A reload that failed last run leaves the file current but systemd's copy stale.
    stale = ctx.ex.run(["systemctl", "--user", "show", "-p", "NeedDaemonReload", "--value",
                        OWN_UNIT])
    if changed or (stale.ok and stale.stdout.strip() == "yes"):
        _must(ctx, ["systemctl", "--user", "daemon-reload"])


def linger_enabled(ctx: Ctx) -> bool:
    """The invoking user's systemd manager outlives their sessions (`Linger=yes`), so the
    agent serves background jobs after logout. False when it is off or cannot be read."""
    user = invoker.run_user_name()
    if not user:
        return False
    res = ctx.ex.run(["loginctl", "show-user", user, "-p", "Linger", "--value"])
    return res.ok and res.stdout.strip() == "yes"


def _ensure_linger(ctx: Ctx) -> None:
    user = invoker.run_user_name()
    if user and not linger_enabled(ctx):
        # Its result is read back by linger_enabled (the summary's linger row).
        usermgmt.enable_linger(ctx, user)


def ensure_agent(ctx: Ctx) -> None:
    """Set up the machine's agent on Linux; idempotent (unchanged files are not rewritten).
    On macOS launchd's agent is already there: nothing to do. Raises InstallError when a
    systemd step fails."""
    if ctx.os.family == "macos":
        return
    if _uses_distro_unit(ctx):
        unit = DISTRO_UNIT
    else:
        _write_own_unit(ctx)
        unit = OWN_UNIT
    _must(ctx, ["systemctl", "--user", "enable", "--now", unit])
    _ensure_linger(ctx)
    _write_if_changed(_environment_d(), _ENVIRONMENT_D)
    _write_if_changed(agent_env(), _AGENT_ENV)


def socket_env(ctx: Ctx) -> dict[str, str] | None:
    """SSH_AUTH_SOCK of the machine's own agent, never an inherited (forwarded) one: on
    macOS launchd's, as `launchctl getenv` reports it. None when the Mac has none."""
    if ctx.os.family != "macos":
        return {"SSH_AUTH_SOCK": machine_socket()}
    res = ctx.ex.run(["launchctl", "getenv", "SSH_AUTH_SOCK"])
    sock = res.stdout.strip() if res.ok else ""
    return {"SSH_AUTH_SOCK": sock} if sock else None


def agent_state(ctx: Ctx, *, encrypted: bool, fingerprint: str) -> AgentState:
    if not encrypted:
        return "not-needed"
    if ctx.os.family != "macos" and not Path(machine_socket()).exists():
        return "not-set-up"
    env = socket_env(ctx)
    if env is None:
        return "not-set-up"
    if ctx.os.family == "macos":
        # A key whose passphrase the Keychain holds is loaded without a prompt (ruling R4),
        # so after a reboot it reads unlocked, not locked. Nothing to load is no error.
        ctx.ex.run(["ssh-add", "--apple-load-keychain"], env=env)
    res = ctx.ex.run(["ssh-add", "-l"], env=env)
    if res.code == 2:  # ssh-add(1): 2 = could not reach the agent
        return "not-set-up"
    # `ssh-add -l` lines: "<bits> <fingerprint> <comment> (<type>)"; exit 1 = no identities.
    listed = res.ok and any(fingerprint in line.split() for line in res.stdout.splitlines())
    return "unlocked" if listed else "locked"


def unlock(ctx: Ctx, key: Path) -> bool:
    """Add *key* to the machine's agent; ssh-add asks for the passphrase itself."""
    if ctx.os.family != "macos" and not Path(machine_socket()).exists():
        log.warn("ssh-agent: the agent isn't set up: run devboost github")
        return False
    env = socket_env(ctx)
    if env is None:
        log.warn("ssh-agent: launchd runs no ssh-agent for this account "
                 "(`launchctl getenv SSH_AUTH_SOCK` is empty); key not added")
        return False
    argv = ["ssh-add", "--apple-use-keychain", str(key)] if ctx.os.family == "macos" else [
        "ssh-add", str(key)
    ]
    return ctx.ex.run(argv, env=env, interactive=True).ok
