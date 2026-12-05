from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.model import Ctx
from devboost.runnerhost import docker
from tests.scripted import Scripted, Sequenced

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UBUNTU = OsInfo("ubuntu", "debian", "aarch64", version_id="24.04", codename="noble")
ARCH = OsInfo("arch", "arch", "x86_64")

ACTIVE = ("systemctl", "is-active")
DOWN = Result(3, stdout="inactive\n")
#: Anything that changes the machine. `systemctl is-active` is the only systemctl allowed.
CHANGING = {"enable", "start", "restart", "usermod", "dnf", "apt-get", "pacman", "sh", "snap"}


@pytest.fixture(autouse=True)
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty machine under tmp_path: the real one's Docker never leaks into a test."""
    monkeypatch.setenv("USER", "alice")  # the invoker the module would add to the group
    for name in ("ENGINE_BINS", "CLI_BINS", "UNIT_DIRS", "SNAP_DIRS"):
        rooted = tuple(f"{tmp_path}{p}" for p in getattr(docker, name))
        monkeypatch.setattr(docker, name, rooted)
    return tmp_path


def _put(root: Path, path: str) -> None:
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("", encoding="utf-8")


def _changes(ex: Scripted | Sequenced) -> list[list[str]]:
    return [c for c in ex.calls if CHANGING & set(c)]


# ── present: reported, never changed ─────────────────────────────────────────
@pytest.mark.parametrize(
    "signal", ["/usr/bin/dockerd", "/usr/lib/systemd/system/docker.service"]
)
def test_present_and_active_is_ready(machine: Path, signal: str) -> None:
    _put(machine, signal)
    ex = Scripted()  # PATH is empty (sudo's secure_path): presence is not decided by it
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert (step.name, step.state) == ("docker", "ready")
    assert _changes(ex) == []


def test_dockerd_on_path_alone_is_present() -> None:
    ex = Scripted(present={"dockerd"})
    assert docker.ensure(Ctx(os=FEDORA, ex=ex)).state == "ready"
    assert _changes(ex) == []


def test_present_but_stopped_is_reported_with_the_command(machine: Path) -> None:
    _put(machine, "/usr/bin/dockerd")
    _put(machine, "/usr/lib/systemd/system/docker.service")
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert step.state == "needed"
    assert step.fix == "sudo systemctl enable --now docker.service"
    assert _changes(ex) == []  # not enabled, not started, nothing installed


def test_socket_activated_docker_is_ready(machine: Path) -> None:
    """docker.service idle but docker.socket listening: Docker starts on first use."""
    _put(machine, "/usr/bin/dockerd")
    ex = Scripted(answers={ACTIVE: DOWN, (*ACTIVE, "docker.socket"): Result(0)})
    step = docker.ensure(Ctx(os=ARCH, ex=ex))
    assert step.state == "ready" and "docker.socket" in step.detail
    assert _changes(ex) == []


def test_snap_docker_is_judged_by_its_own_unit(machine: Path) -> None:
    (machine / "snap" / "docker").mkdir(parents=True)
    ex = Scripted(answers={ACTIVE: DOWN, (*ACTIVE, docker.SNAP_UNIT): Result(0)})
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert _changes(ex) == []


def test_stopped_snap_docker_is_reported_with_the_snap_command(machine: Path) -> None:
    _put(machine, f"/etc/systemd/system/{docker.SNAP_UNIT}")
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "sudo snap start --enable docker")
    assert _changes(ex) == []


@pytest.mark.parametrize("on_path", [True, False])
def test_a_docker_command_without_an_engine_is_never_installed_over(
    machine: Path, on_path: bool
) -> None:
    """A podman-docker shim (or a client alone): the Fedora install would remove the shim."""
    if not on_path:
        _put(machine, "/usr/bin/docker")
    ex = Scripted(present={"docker"} if on_path else set())
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert step.state == "needed" and step.fix
    assert "podman-docker" in step.detail
    assert ex.calls == []


# ── absent: installed, enabled, started ──────────────────────────────────────
def _fresh() -> Sequenced:
    return Sequenced()  # every command answers 0: is-active after the install says active


def test_absent_on_fedora_installs_enables_and_starts() -> None:
    ex = _fresh()
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert step.state == "installed"
    script = next(c for c in ex.calls if c[:3] == ["sudo", "sh", "-c"])[3]
    assert "download.docker.com/linux/fedora/docker-ce.repo" in script
    assert ["sudo", "systemctl", "enable", "--now", "docker.service"] in ex.calls


def test_absent_on_debian_installs_the_ce_packages() -> None:
    ex = _fresh()
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "installed"
    install = next(c for c in ex.calls if c[:4] == ["sudo", "apt-get", "install", "-y"])
    assert {"docker-ce", "docker-ce-cli", "containerd.io"} <= set(install)
    assert ["sudo", "systemctl", "enable", "--now", "docker.service"] in ex.calls


def test_absent_on_arch_installs_from_extra() -> None:
    ex = _fresh()
    assert docker.ensure(Ctx(os=ARCH, ex=ex)).state == "installed"
    assert any(c[:2] == ["sudo", "pacman"] and "docker" in c for c in ex.calls)
    assert ["sudo", "systemctl", "enable", "--now", "docker.service"] in ex.calls


@pytest.mark.parametrize("os_info", [FEDORA, UBUNTU, ARCH])
def test_the_invoker_is_never_added_to_the_docker_group(os_info: OsInfo) -> None:
    ex = _fresh()
    docker.ensure(Ctx(os=os_info, ex=ex))
    assert not [c for c in ex.calls if "usermod" in c or "gpasswd" in c]


def test_an_install_that_leaves_docker_down_fails() -> None:
    ex = Sequenced(seq={ACTIVE: [DOWN]})
    with pytest.raises(InstallError):
        docker.ensure(Ctx(os=FEDORA, ex=ex))


def test_dry_run_installs_nothing() -> None:
    ex = Scripted()
    step = docker.ensure(Ctx(os=FEDORA, ex=ex, dry_run=True))
    assert step.state == "would-install"
    assert ex.calls == []


def test_dry_run_reports_what_is_there(machine: Path) -> None:
    _put(machine, "/usr/bin/dockerd")
    ex = Scripted(answers={ACTIVE: DOWN})
    assert docker.ensure(Ctx(os=FEDORA, ex=ex, dry_run=True)).state == "needed"
    assert _changes(ex) == []
