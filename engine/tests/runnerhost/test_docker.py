from __future__ import annotations

import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.exec.primitives import pkg
from devboost.model import Ctx
from devboost.runnerhost import docker
from tests.scripted import Scripted, Sequenced

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UBUNTU = OsInfo("ubuntu", "debian", "aarch64", version_id="24.04", codename="noble")
DEBIAN = OsInfo("debian", "debian", "x86_64", version_id="12", codename="bookworm")
ARCH = OsInfo("arch", "arch", "x86_64")

ACTIVE = ("systemctl", "is-active")
DOWN = Result(3, stdout="inactive\n")
NO = Result(1)

# Every command the step may run on a machine that has something, in full.
IS_SERVICE = ["systemctl", "is-active", "docker.service"]
IS_SOCKET = ["systemctl", "is-active", "docker.socket"]
IS_SNAP = ["systemctl", "is-active", docker.SNAP_UNIT]
ENABLE = ["sudo", "systemctl", "enable", "--now", "docker.service"]
KEEP = ["DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_SUSPEND=1", "NEEDRESTART_MODE=l"]
CE = ["docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin",
      "docker-compose-plugin"]
SHIM_QUERY = {
    "fedora": ["rpm", "-q", "podman-docker"],
    "debian": ["dpkg", "-s", "podman-docker"],
    "arch": ["pacman", "-Q", "podman-docker"],
}
SHIM_FIX = {
    "fedora": "sudo dnf remove podman-docker",
    "debian": "sudo apt-get remove podman-docker",
    "arch": "sudo pacman -R podman-docker",
}


@pytest.fixture(autouse=True)
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty machine under tmp_path: the real one's Docker never leaks into a test."""
    monkeypatch.delenv(pkg.KEEP_SERVICES_VAR, raising=False)  # the caller did not set it
    for name in (
        "ENGINE_BINS", "CLI_BINS", "UNIT_DIRS", "SNAP_DIRS", "STATE_PATHS", "CONTAINERD_BINS",
    ):
        rooted = tuple(f"{tmp_path}{p}" for p in getattr(docker, name))
        monkeypatch.setattr(docker, name, rooted)
    monkeypatch.setattr(docker, "SOCKET", f"{tmp_path}{docker.SOCKET}")
    return tmp_path


def _put(root: Path, path: str) -> str:
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    if path in ("/var/lib/docker", "/etc/docker"):
        target.mkdir()
    else:
        target.write_text("", encoding="utf-8")
    return str(target)


@dataclass
class WithStdin(Sequenced):
    """Also records what each call was given on stdin (the apt source line)."""

    stdins: list[str | None] = field(default_factory=list)

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        self.stdins.append(stdin)
        return super().run(
            argv, sudo=sudo, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
            timeout=timeout,
        )


# ── present: reported, never changed ─────────────────────────────────────────
@pytest.mark.parametrize(
    "signal",
    [
        "/usr/bin/dockerd", "/usr/lib/systemd/system/docker.service",
        "/var/lib/docker", "/etc/docker", "/run/docker.sock",
    ],
)
def test_present_and_active_is_ready(machine: Path, signal: str) -> None:
    _put(machine, signal)
    ex = Scripted()  # PATH is empty (sudo's secure_path): presence is not decided by it
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert (step.name, step.state) == ("docker", "ready")
    assert ex.calls == [IS_SERVICE]


def test_dockerd_on_path_alone_is_present() -> None:
    ex = Scripted(present={"dockerd"})
    assert docker.ensure(Ctx(os=FEDORA, ex=ex)).state == "ready"
    assert ex.calls == [IS_SERVICE]


@pytest.mark.parametrize("dry_run", [False, True])
def test_present_but_stopped_is_reported_with_the_command(machine: Path, dry_run: bool) -> None:
    _put(machine, "/usr/bin/dockerd")
    _put(machine, "/usr/lib/systemd/system/docker.service")
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=FEDORA, ex=ex, dry_run=dry_run))
    assert step.state == "needed"
    assert step.fix == "sudo systemctl enable --now docker.service"
    assert ex.calls == [IS_SERVICE, IS_SOCKET]  # not enabled, not started, nothing installed


@pytest.mark.parametrize("signal", ["/usr/bin/dockerd", "/var/lib/docker", "/etc/docker"])
def test_stopped_docker_without_its_unit_file_gets_no_enable_command(
    machine: Path, signal: str
) -> None:
    """`systemctl enable --now docker.service` cannot work where that unit does not exist."""
    where = _put(machine, signal)
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "")
    assert where in step.detail and "not started" in step.detail
    assert ex.calls == [IS_SERVICE, IS_SOCKET]


def test_a_live_socket_is_a_running_docker(machine: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An engine started without systemd: no unit is active, the socket is there."""
    run = machine / "run"
    run.mkdir()
    monkeypatch.chdir(run)  # AF_UNIX names are short: bind by a relative name
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("docker.sock")
        ex = Scripted(answers={ACTIVE: DOWN})
        step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert step.state == "ready" and "docker.sock" in step.detail
    assert ex.calls == [IS_SERVICE, IS_SOCKET]


def test_socket_activated_docker_is_ready(machine: Path) -> None:
    """docker.service idle but docker.socket listening: Docker starts on first use."""
    _put(machine, "/usr/bin/dockerd")
    ex = Scripted(answers={ACTIVE: DOWN, (*ACTIVE, "docker.socket"): Result(0)})
    step = docker.ensure(Ctx(os=ARCH, ex=ex))
    assert step.state == "ready" and "docker.socket" in step.detail
    assert ex.calls == [IS_SERVICE, IS_SOCKET]


def test_snap_docker_is_judged_by_its_own_unit(machine: Path) -> None:
    (machine / "snap" / "docker").mkdir(parents=True)
    ex = Scripted(answers={ACTIVE: DOWN, (*ACTIVE, docker.SNAP_UNIT): Result(0)})
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert ex.calls == [IS_SNAP]


@pytest.mark.parametrize("dry_run", [False, True])
def test_stopped_snap_docker_is_reported_with_the_snap_command(
    machine: Path, dry_run: bool
) -> None:
    _put(machine, f"/etc/systemd/system/{docker.SNAP_UNIT}")
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", "sudo snap start --enable docker")
    assert ex.calls == [IS_SNAP]


# ── containerd without Docker: Docker's packages would replace it ────────────
@pytest.mark.parametrize(
    "signal",
    [
        "/usr/bin/containerd",  # the distro's containerd package, and Docker's containerd.io
        "/usr/local/bin/containerd",  # containerd's own release tarball
        "/usr/lib/systemd/system/containerd.service",
        "/etc/systemd/system/containerd.service",
    ],
)
@pytest.mark.parametrize("os_info", [UBUNTU, DEBIAN, FEDORA, ARCH])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_containerd_only_machine_gets_no_docker(
    machine: Path, signal: str, os_info: OsInfo, dry_run: bool
) -> None:
    where = _put(machine, signal)
    ex = Scripted()
    step = docker.ensure(Ctx(os=os_info, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", "")
    assert "replace or upgrade" in step.detail and where in step.detail
    assert "nothing was installed" in step.detail
    assert ex.calls == []


def test_containerd_on_path_alone_blocks_the_install() -> None:
    ex = Scripted(present={"containerd"})
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "needed"
    assert ex.calls == []


# ── a `docker` command without an engine ─────────────────────────────────────
@pytest.mark.parametrize("os_info", [FEDORA, UBUNTU, ARCH])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_podman_shim_is_left_and_the_owner_gets_the_remove_command(
    machine: Path, os_info: OsInfo, dry_run: bool
) -> None:
    _put(machine, "/usr/bin/docker")
    ex = Scripted()  # the package query answers 0: podman-docker is installed
    step = docker.ensure(Ctx(os=os_info, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", SHIM_FIX[os_info.family])
    assert step.detail == (
        "`docker` on this machine is Podman's shim (the podman-docker package), not a "
        "Docker engine. Installing Docker removes that shim, so nothing was installed. "
        "Remove it yourself, then run this command again"
    )
    assert ex.calls == [SHIM_QUERY[os_info.family]]


@pytest.mark.parametrize("on_path", [True, False])
def test_a_docker_client_alone_is_left_and_nothing_is_installed(
    machine: Path, on_path: bool
) -> None:
    where = "`docker` on PATH" if on_path else _put(machine, "/usr/local/bin/docker")
    ex = Scripted(present={"docker"} if on_path else set(), answers={("rpm", "-q"): NO})
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert (step.state, step.fix) == ("needed", "")  # never `devboost install docker`
    assert where in step.detail and "upgrade the existing client" in step.detail
    assert ex.calls == [SHIM_QUERY["fedora"]]


# ── absent: installed, enabled, started ──────────────────────────────────────
def test_absent_on_fedora_installs_enables_and_starts() -> None:
    ex = Sequenced()  # every command answers 0: is-active after the install says active
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert step.state == "installed"
    [script, *rest] = ex.calls
    assert script[:3] == ["sudo", "sh", "-c"] and len(script) == 4
    assert "download.docker.com/linux/fedora/docker-ce.repo" in script[3]
    assert rest == [ENABLE, IS_SERVICE]


def _apt_calls(base: str) -> list[list[str]]:
    key = (
        "mkdir -p /etc/apt/keyrings && "
        f"curl -fsSL https://download.docker.com/linux/{base}/gpg "
        "| gpg --dearmor --yes -o /etc/apt/keyrings/download-docker-com.gpg"
    )
    return [
        ["sudo", "sh", "-c", key],
        ["sudo", "tee", "/etc/apt/sources.list.d/download-docker-com.list"],
        ["sudo", "apt-get", "update"],
        # No needrestart drop-in, and the hook is told not to run: nothing is restarted.
        ["sudo", "env", *KEEP, "apt-get", "install", "-y", *CE],
        ENABLE,
        IS_SERVICE,
    ]


def test_absent_on_ubuntu_installs_the_ce_packages_without_restarting_services() -> None:
    ex = WithStdin()
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "installed"
    assert ex.calls == _apt_calls("ubuntu")
    assert ex.stdins[1] == (
        "deb [arch=amd64,arm64 signed-by=/etc/apt/keyrings/download-docker-com.gpg]"
        " https://download.docker.com/linux/ubuntu noble stable\n"
    )
    assert pkg.keep_services() is False  # the switch was this call's only


def test_absent_on_debian_proper_uses_dockers_debian_repo() -> None:
    ex = WithStdin()
    assert docker.ensure(Ctx(os=DEBIAN, ex=ex)).state == "installed"
    assert ex.calls == _apt_calls("debian")
    assert ex.stdins[1] == (
        "deb [arch=amd64,arm64 signed-by=/etc/apt/keyrings/download-docker-com.gpg]"
        " https://download.docker.com/linux/debian bookworm stable\n"
    )


def test_absent_on_arch_installs_from_extra() -> None:
    ex = Sequenced()
    assert docker.ensure(Ctx(os=ARCH, ex=ex)).state == "installed"
    assert ex.calls == [
        ["sudo", "pacman", "-S", "--needed", "--noconfirm", "docker", "docker-buildx",
         "docker-compose"],
        ENABLE,
        IS_SERVICE,
    ]


def test_a_second_run_after_an_install_changes_nothing(machine: Path) -> None:
    assert docker.ensure(Ctx(os=UBUNTU, ex=Sequenced())).state == "installed"
    for left in ("/usr/bin/dockerd", "/usr/bin/docker", "/usr/lib/systemd/system/docker.service"):
        _put(machine, left)  # what the packages put on the machine
    ex = Scripted()
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert ex.calls == [IS_SERVICE]


def test_an_install_that_leaves_docker_down_fails() -> None:
    ex = Sequenced(seq={ACTIVE: [DOWN]})
    with pytest.raises(InstallError):
        docker.ensure(Ctx(os=FEDORA, ex=ex))


def test_a_failed_package_install_is_the_error_and_nothing_is_enabled() -> None:
    ex = Sequenced(seq={("sh", "-c"): [Result(1)]})
    with pytest.raises(InstallError) as err:
        docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert "docker-ce" in err.value.command
    assert ENABLE not in ex.calls


@pytest.mark.parametrize("os_info", [FEDORA, UBUNTU, DEBIAN, ARCH])
def test_dry_run_installs_nothing(os_info: OsInfo) -> None:
    ex = Scripted()
    step = docker.ensure(Ctx(os=os_info, ex=ex, dry_run=True))
    assert step.state == "would-install"
    assert ex.calls == []
