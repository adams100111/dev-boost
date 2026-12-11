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
from pathlib import Path
from typing import Literal

from devboost.exec import invoker
from devboost.exec.primitives import systemd, usermgmt
from devboost.model import Ctx

AgentState = Literal["not-needed", "unlocked", "locked", "not-set-up"]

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


def _write_if_changed(path: Path, text: str) -> None:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ensure_linger(ctx: Ctx) -> None:
    user = invoker.run_user_name()
    if not user:
        return
    res = ctx.ex.run(["loginctl", "show-user", user, "-p", "Linger", "--value"])
    if res.ok and res.stdout.strip() == "yes":
        return
    usermgmt.enable_linger(ctx, user)


def ensure_agent(ctx: Ctx) -> None:
    """Set up the machine's agent on Linux; idempotent (unchanged files are not rewritten).
    On macOS launchd's agent is already there: nothing to do."""
    if ctx.os.family == "macos":
        return
    distro = ctx.ex.run(["systemctl", "--user", "cat", DISTRO_UNIT])
    if distro.ok and _LISTEN in distro.stdout:
        systemd.enable_user_unit(ctx, DISTRO_UNIT, now=True)
    else:
        systemd.write_user_unit(ctx, OWN_UNIT, _OWN_UNIT_TEXT)
        systemd.enable_user_unit(ctx, OWN_UNIT, now=True)
    _ensure_linger(ctx)
    _write_if_changed(_environment_d(), _ENVIRONMENT_D)
    _write_if_changed(agent_env(), _AGENT_ENV)


def _socket_env(ctx: Ctx) -> dict[str, str] | None:
    return None if ctx.os.family == "macos" else {"SSH_AUTH_SOCK": machine_socket()}


def agent_state(ctx: Ctx, *, encrypted: bool, fingerprint: str) -> AgentState:
    if not encrypted:
        return "not-needed"
    if ctx.os.family != "macos" and not Path(machine_socket()).exists():
        return "not-set-up"
    res = ctx.ex.run(["ssh-add", "-l"], env=_socket_env(ctx))
    # `ssh-add -l` lines: "<bits> <fingerprint> <comment> (<type>)"; exit 1 = no identities.
    listed = res.ok and any(fingerprint in line.split() for line in res.stdout.splitlines())
    return "unlocked" if listed else "locked"


def unlock(ctx: Ctx, key: Path) -> bool:
    """Add *key* to the machine's agent; ssh-add asks for the passphrase itself."""
    argv = ["ssh-add", "--apple-use-keychain", str(key)] if ctx.os.family == "macos" else [
        "ssh-add", str(key)
    ]
    return ctx.ex.run(argv, env=_socket_env(ctx), interactive=True).ok
