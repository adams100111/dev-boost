"""Docker for a runner: installed only where the machine has none.

A Docker that is already there may be running someone's services, so it is only looked
at: never enabled, started, restarted or upgraded. Unlike the `docker` module, nobody is
added to the docker group here (the runner account's own rights are the caller's step).

"Already there" is decided by more than a binary: a unit file, a state directory
(`/var/lib/docker`, `/etc/docker`) or the socket is enough, because any of them means an
install here could touch something that exists. A containerd or a runc without Docker
(a Kubernetes or nerdctl node) also stops the install where Docker's own packages would
replace them (Debian, Ubuntu, Fedora). Arch's docker package depends on the distro's, so
there only a containerd that is stopped stops it: docker.service would start it.
On Debian and Ubuntu apt is asked first what the install would do, and an install that
would upgrade or remove any installed package is not run (``pkg.Apt``). dnf has no
documented way to refuse that, so on Fedora the containerd and runc checks are the
protection.

Not detected: a rootless engine that one user runs for themself (`dockerd-rootless.sh`,
its binaries, unit and socket under that user's home and `/run/user/<uid>`). Seeing it
would mean root reading users' home directories, which a runner's root never does (an
account's home is that account's to control). Such an engine is not touched by the
system-wide install either: it has its own binaries, data root and socket.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from devboost.core.errors import InstallError, UnsupportedOS
from devboost.exec.executor import system_scoped
from devboost.exec.primitives import pkg, systemd
from devboost.model import Ctx
from devboost.modules.docker import engine_unsupported, install_linux_engine
from devboost.runnerhost import Step

#: Fixed places, because under sudo's secure_path a present tool can be missing from PATH.
ENGINE_BINS: tuple[str, ...] = ("/usr/bin/dockerd", "/usr/sbin/dockerd", "/usr/local/bin/dockerd")
CLI_BINS: tuple[str, ...] = ("/usr/bin/docker", "/usr/local/bin/docker")
UNIT_DIRS: tuple[str, ...] = (
    "/etc/systemd/system", "/run/systemd/system", "/usr/local/lib/systemd/system",
    "/usr/lib/systemd/system", "/lib/systemd/system",
)
SNAP_DIRS: tuple[str, ...] = ("/snap/docker", "/var/lib/snapd/snap/docker")
SNAP_UNIT = "snap.docker.dockerd.service"
#: What an engine leaves on a machine even where its binary is not at a fixed place.
STATE_PATHS: tuple[str, ...] = ("/var/lib/docker", "/etc/docker")
SOCKET = "/run/docker.sock"
CONTAINERD_BINS: tuple[str, ...] = ("/usr/bin/containerd", "/usr/local/bin/containerd")
RUNC_BINS: tuple[str, ...] = (
    "/usr/bin/runc", "/usr/sbin/runc", "/usr/local/sbin/runc", "/usr/local/bin/runc",
)

_UNIT = "docker.service"
_SOCKET_UNIT = "docker.socket"
_CONTAINERD_UNIT = "containerd.service"
_SHIM = "podman-docker"
_REMOVE_SHIM = {
    "fedora": f"sudo dnf remove {_SHIM}",
    "debian": f"sudo apt-get remove {_SHIM}",
    "arch": f"sudo pacman -R {_SHIM}",
}


def _first(paths: tuple[str, ...]) -> str:
    """The first of *paths* that exists, or ""."""
    return next((p for p in paths if Path(p).exists()), "")


def _unit_file(name: str) -> str:
    return _first(tuple(f"{d}/{name}" for d in UNIT_DIRS))


def _on_path(ctx: Ctx, cmd: str) -> str:
    return f"`{cmd}` on PATH" if ctx.ex.which(cmd) else ""


def _socket() -> str:
    """Docker's socket path when something is there that is not a link. podman-docker
    links it to Podman's socket (its tmpfiles entry): that is not a Docker engine."""
    path = Path(SOCKET)
    return SOCKET if path.exists() and not path.is_symlink() else ""


def _state(ctx: Ctx, unit: str) -> str:
    """The unit's state from `systemctl is-active` alone, which reads it and starts
    nothing: "active", or the word systemd prints for a unit that is not ("inactive",
    "failed", "activating", ...). systemctl(1), is-active: "Returns an exit code 0 if at
    least one is active, or non-zero otherwise. Unless --quiet is specified, this will
    also print the current unit state to standard output." No answer at all (no
    systemd) reads as "inactive"."""
    res = ctx.ex.run(["systemctl", "is-active", unit])
    return "active" if res.ok else (res.stdout.strip() or "inactive")


def _daemon_runs(ctx: Ctx) -> bool:
    """Does a `dockerd` of root's run? Asked of the process table, on the system PATH.
    An account can name a process of its own dockerd, so only root's counts."""
    return ctx.ex.run(["pgrep", "-x", "-u", "0", "dockerd"]).ok


def _found(ctx: Ctx, engine: str, snap: str) -> Step:
    """Docker is on the machine: say whether it runs. Reads only.

    Running is what the service manager says, or a daemon in the process table. The
    socket is never connected to (that would start a socket-activated engine), and its
    file alone proves nothing: a daemon that could not start leaves it on disk.

    - a service unit is active: ready;
    - else a service unit failed: needed, with where to read why and the start command;
    - else docker.service is at rest (``inactive``) and docker.socket is active: ready,
      Docker starts on first use. A service in any other state (being started again
      after a crash) is not at rest, whatever its socket says;
    - else a real socket and a `dockerd` of root's running (no systemd): ready;
    - else: needed, not running, with the enable command where there is a unit.
    """
    failed, odd = "", ""
    for unit in ([_UNIT] if engine else []) + ([SNAP_UNIT] if snap else []):
        state = _state(ctx, unit)
        if state == "active":
            return Step("docker", "ready", f"{unit} is active")
        if state == "failed":
            failed = failed or unit
        elif state != "inactive":
            odd = odd or f" ({unit} is {state})"
    if failed:
        start = "sudo snap start docker" if failed == SNAP_UNIT else "sudo systemctl start docker"
        return Step(
            "docker", "needed",
            f"Docker is installed but its service failed to start ({failed}); it was "
            f"left as it is. `journalctl -u {failed} -n 50` shows why",
            start,
        )
    if engine and not odd and _state(ctx, _SOCKET_UNIT) == "active":
        return Step("docker", "ready", f"{_SOCKET_UNIT} is active (starts on first use)")
    # An engine somebody started without systemd.
    if _socket() and Path(SOCKET).is_socket() and _daemon_runs(ctx):
        return Step("docker", "ready", f"dockerd is running, with its socket at {SOCKET}")
    # Nothing of an engine but a state directory: what an uninstall leaves behind.
    leftovers = engine in STATE_PATHS and not _socket()
    if engine and _unit_file(_UNIT):
        return Step(
            "docker", "needed", f"Docker is installed but not running{odd}; left as it is",
            f"sudo systemctl enable --now {_UNIT}",
        )
    if snap and (not engine or leftovers):
        return Step(
            "docker", "needed", f"Docker is installed but not running{odd}; left as it is",
            "sudo snap start --enable docker",
        )
    if leftovers:
        left = [p for p in STATE_PATHS if Path(p).exists()]
        return Step(
            "docker", "needed",
            f"{' and '.join(left)} found, with no Docker engine, unit or socket: this looks "
            "like the leftovers of an earlier install. Nothing was installed over "
            f"{'them' if len(left) > 1 else 'it'}. This command installs a fresh Docker "
            f"once you {' and '.join(f'move {p} away' for p in left)}",
        )
    return Step(
        "docker", "needed",
        f"Docker was found ({engine}) but is not running; it was not started",
    )


def _is_shim(ctx: Ctx) -> bool:
    try:
        return pkg.installed(ctx, _SHIM)
    except UnsupportedOS:  # no package manager known here: nothing to ask
        return False


def ensure(ctx: Ctx) -> Step:
    step = _ensure(ctx)
    if pkg.needrestart_auto_restart_left():
        # Not removed (not this command's call), but the owner should know.
        note = (
            "An earlier devboost install left apt set to restart services automatically: "
            f"{pkg._NEEDRESTART_CONF}"
        )
        step = replace(step, detail=f"{step.detail}. {note}")
    return step


def _ensure(ctx: Ctx) -> Step:
    # The system PATH only, for the lookups and the install alike: never a `docker` or a
    # package helper in a home's ~/.local/bin.
    ctx = replace(ctx, ex=system_scoped(ctx.ex))
    engine = (
        _first(ENGINE_BINS) or _on_path(ctx, "dockerd") or _unit_file(_UNIT)
        or _first(STATE_PATHS)
    )
    snap = _first(SNAP_DIRS) or _unit_file(SNAP_UNIT)
    if engine or snap:
        return _found(ctx, engine, snap)
    client = _first(CLI_BINS) or _on_path(ctx, "docker")
    if client and _is_shim(ctx):  # before the socket: the shim's own is a link to Podman's
        return Step(
            "docker", "needed",
            f"`docker` on this machine is Podman's shim (the {_SHIM} package), not a "
            "Docker engine. Installing Docker removes that shim, so nothing was "
            "installed. Remove it yourself, then run this command again",
            _REMOVE_SHIM.get(ctx.os.family, ""),
        )
    if _socket():
        return _found(ctx, SOCKET, "")
    containerd = (
        _first(CONTAINERD_BINS) or _on_path(ctx, "containerd") or _unit_file(_CONTAINERD_UNIT)
    )
    if ctx.os.family == "arch":
        # Arch's docker depends on the distro's containerd and runc: nothing of theirs is
        # replaced. Its unit has `Wants=containerd.service`, so starting Docker starts a
        # containerd that is stopped.
        if containerd and not systemd.is_active(ctx, _CONTAINERD_UNIT):
            return Step(
                "docker", "needed",
                f"this machine has a containerd that is not running ({containerd}). "
                "Starting Docker would start it, so nothing was installed",
            )
    else:
        if containerd:
            # Docker's repo: containerd.io Conflicts/Replaces containerd and runc.
            return Step(
                "docker", "needed",
                f"this machine runs containerd without Docker ({containerd}). Installing "
                "Docker would replace or upgrade that containerd, so nothing was installed",
            )
        runc = _first(RUNC_BINS)
        if runc:
            return Step(
                "docker", "needed",
                f"this machine has runc without Docker ({runc}). Installing Docker would "
                "replace this machine's runc, so nothing was installed",
            )
    if client:
        return Step(
            "docker", "needed",
            f"a Docker client without an engine was found ({client}). The engine was not "
            "installed, because that would upgrade the existing client",
        )
    unsupported = engine_unsupported(ctx.os)
    if unsupported:  # what the install itself would say, also on a dry run
        return Step("docker", "needed", f"Docker is not installed, and there is {unsupported}")
    if ctx.dry_run:  # before the root check: a dry run says what the real run would do
        # What the real run may still refuse is said: on Debian and Ubuntu it asks apt
        # first (``pkg.Apt``, keep mode) and installs nothing that would touch a package.
        unless = (
            ", unless that would upgrade or remove an installed package"
            if ctx.os.family == "debian" else ""
        )
        return Step("docker", "would-install", f"Docker engine, enabled and started{unless}")
    if os.geteuid() != 0:  # never through a nested sudo
        return Step(
            "docker", "needed",
            "Docker is not installed, and installing it must run as root (this command "
            "was started without root)",
        )
    try:
        with pkg.keeping_services():  # whoever called: nothing that exists is touched
            install_linux_engine(ctx)
    except pkg.WouldChangeInstalled as exc:
        # Refused before anything was tried: not a failure of the run (``Step.failed``).
        return Step("docker", "needed", f"installing Docker {exc.reason}; nothing was installed")
    systemd.enable_system_unit(ctx, _UNIT, now=True)  # this run installed it
    if not systemd.is_active(ctx, _UNIT):
        raise InstallError("docker", f"systemctl enable --now {_UNIT}", 1)
    return Step("docker", "installed", f"{_UNIT} enabled and started")
