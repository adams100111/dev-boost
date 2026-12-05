"""Docker for a runner: installed only where the machine has none.

A Docker that is already there may be running someone's services, so it is only looked
at: never enabled, started, restarted or upgraded. Unlike the `docker` module, nobody is
added to the docker group here (the runner account's own rights are the caller's step).
"""

from __future__ import annotations

from pathlib import Path

from devboost.core.errors import InstallError
from devboost.exec.primitives import systemd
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

_UNIT = "docker.service"
_SOCKET = "docker.socket"


def _exists(paths: tuple[str, ...]) -> bool:
    return any(Path(p).exists() for p in paths)


def _unit_file(name: str) -> bool:
    return _exists(tuple(f"{d}/{name}" for d in UNIT_DIRS))


def ensure(ctx: Ctx) -> Step:
    engine = _exists(ENGINE_BINS) or ctx.ex.which("dockerd") or _unit_file(_UNIT)
    snap = _exists(SNAP_DIRS) or _unit_file(SNAP_UNIT)
    if engine or snap:
        units = ([_UNIT, _SOCKET] if engine else []) + ([SNAP_UNIT] if snap else [])
        for unit in units:
            if systemd.is_active(ctx, unit):
                on_demand = " (started on first use)" if unit == _SOCKET else ""
                return Step("docker", "ready", f"{unit} is active{on_demand}")
        return Step(
            "docker", "needed", "Docker is installed but not running; left as it is",
            f"sudo systemctl enable --now {_UNIT}" if engine else "sudo snap start --enable docker",
        )
    if _exists(CLI_BINS) or ctx.ex.which("docker"):
        # Installing the engine on Fedora removes a podman-docker shim: the owner's call.
        return Step(
            "docker", "needed",
            "a `docker` command without a Docker engine (a podman-docker shim, or a client "
            "alone); installing the engine would replace it, so it was left as it is. "
            "Install Docker yourself, then run this again",
            "devboost install docker",
        )
    if ctx.dry_run:
        return Step("docker", "would-install", "Docker engine, enabled and started")
    install_linux_engine(ctx)
    systemd.enable_system_unit(ctx, _UNIT, now=True)  # this run installed it
    if not systemd.is_active(ctx, _UNIT):
        raise InstallError("docker", f"systemctl enable --now {_UNIT}", 1)
    return Step("docker", "installed", f"{_UNIT} enabled and started")
