"""Docker for a runner: installed only where the machine has none.

A Docker that is already there may be running someone's services, so it is only looked
at: never enabled, started, restarted or upgraded. Unlike the `docker` module, nobody is
added to the docker group here (the runner account's own rights are the caller's step).

"Already there" is decided by more than a binary: a unit file, a state directory
(`/var/lib/docker`, `/etc/docker`) or the socket is enough, because any of them means an
install here could touch something that exists. A containerd without Docker (a
Kubernetes or nerdctl node) also stops the install: Docker's packages replace it.

Not detected: a rootless engine that one user runs for themself (`dockerd-rootless.sh`,
its binaries, unit and socket under that user's home and `/run/user/<uid>`). Seeing it
would mean root reading users' home directories, which a runner's root never does (an
account's home is that account's to control). Such an engine is not touched by the
system-wide install either: it has its own binaries, data root and socket.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from devboost.core.errors import InstallError
from devboost.exec.executor import system_scoped
from devboost.exec.primitives import pkg, systemd
from devboost.model import Ctx
from devboost.modules.docker import install_linux_engine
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


def _found(ctx: Ctx, engine: str, snap: str) -> Step:
    """Docker is on the machine: say whether it runs. Reads only."""
    units = ([_UNIT, _SOCKET_UNIT] if engine else []) + ([SNAP_UNIT] if snap else [])
    for unit in units:
        if systemd.is_active(ctx, unit):
            on_demand = " (started on first use)" if unit == _SOCKET_UNIT else ""
            return Step("docker", "ready", f"{unit} is active{on_demand}")
    if Path(SOCKET).is_socket():  # an engine somebody started without systemd
        return Step("docker", "ready", f"{SOCKET} is live")
    if engine and _unit_file(_UNIT):
        return Step(
            "docker", "needed", "Docker is installed but not running; left as it is",
            f"sudo systemctl enable --now {_UNIT}",
        )
    if snap and not engine:
        return Step(
            "docker", "needed", "Docker is installed but not running; left as it is",
            "sudo snap start --enable docker",
        )
    return Step(
        "docker", "needed",
        f"Docker was found ({engine}) but is not running; it was not started",
    )


def ensure(ctx: Ctx) -> Step:
    # Lookups on the system PATH only: never a `docker` in a home's ~/.local/bin.
    look = replace(ctx, ex=system_scoped(ctx.ex))
    engine = (
        _first(ENGINE_BINS) or _on_path(look, "dockerd") or _unit_file(_UNIT)
        or _first((SOCKET, *STATE_PATHS))
    )
    snap = _first(SNAP_DIRS) or _unit_file(SNAP_UNIT)
    if engine or snap:
        return _found(look, engine, snap)
    containerd = (
        _first(CONTAINERD_BINS) or _on_path(look, "containerd") or _unit_file(_CONTAINERD_UNIT)
    )
    if containerd:
        # Docker's repo: containerd.io Conflicts/Replaces containerd and runc.
        return Step(
            "docker", "needed",
            f"this machine runs containerd without Docker ({containerd}). Installing Docker "
            "would replace or upgrade that containerd, so nothing was installed",
        )
    client = _first(CLI_BINS) or _on_path(look, "docker")
    if client:
        if pkg.installed(look, _SHIM):
            return Step(
                "docker", "needed",
                f"`docker` on this machine is Podman's shim (the {_SHIM} package), not a "
                "Docker engine. Installing Docker removes that shim, so nothing was "
                "installed. Remove it yourself, then run this command again",
                _REMOVE_SHIM.get(ctx.os.family, ""),
            )
        return Step(
            "docker", "needed",
            f"a Docker client without an engine was found ({client}). The engine was not "
            "installed, because that would upgrade the existing client",
        )
    if ctx.dry_run:
        return Step("docker", "would-install", "Docker engine, enabled and started")
    with pkg.keeping_services():  # whoever called: no service restarts on this path
        install_linux_engine(ctx)
    systemd.enable_system_unit(ctx, _UNIT, now=True)  # this run installed it
    if not systemd.is_active(ctx, _UNIT):
        raise InstallError("docker", f"systemctl enable --now {_UNIT}", 1)
    return Step("docker", "installed", f"{_UNIT} enabled and started")
