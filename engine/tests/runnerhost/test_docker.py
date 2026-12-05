from __future__ import annotations

import os
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import pkg
from devboost.model import Ctx
from devboost.runnerhost import docker
from tests.scripted import APT_SIM, Scripted, Sequenced, apt_sim

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UBUNTU = OsInfo("ubuntu", "debian", "aarch64", version_id="24.04", codename="noble")
DEBIAN = OsInfo("debian", "debian", "x86_64", version_id="12", codename="bookworm")
ARCH = OsInfo("arch", "arch", "x86_64")

ACTIVE = ("systemctl", "is-active")
DOWN = Result(3, stdout="inactive\n")
FAILED = Result(3, stdout="failed\n")
#: Is a daemon of root's running? Asked of the process table, never of the socket.
DOCKERD = ["pgrep", "-x", "-u", "0", "dockerd"]
DOCKERD_KEY = ("pgrep",)
NO = Result(1)

# Every command the step may run on a machine that has something, in full.
IS_SERVICE = ["systemctl", "is-active", "docker.service"]
IS_SOCKET = ["systemctl", "is-active", "docker.socket"]
IS_SNAP = ["systemctl", "is-active", docker.SNAP_UNIT]
ENABLE = ["sudo", "systemctl", "enable", "--now", "docker.service"]
KEEP = ["DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_SUSPEND=1", "NEEDRESTART_MODE=l"]
CE = ["docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin",
      "docker-compose-plugin"]
#: apt's simulation of an install that only adds packages.
ADDS: dict[tuple[str, ...], list[Result]] = {APT_SIM: [apt_sim(new=CE)]}
ARCH_PKGS = ["docker", "docker-buildx", "docker-compose"]
ARCH_ABSENT: dict[tuple[str, ...], list[Result]] = {("pacman", "-Q"): [NO]}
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
    monkeypatch.setattr(os, "geteuid", lambda: 0)  # `devboost runner` runs as root
    monkeypatch.setattr(pkg, "_NEEDRESTART_CONF", f"{tmp_path}/99-devboost.conf")
    monkeypatch.setattr(pkg, "_keyrings_there", lambda: False)
    for name in (
        "ENGINE_BINS", "CLI_BINS", "UNIT_DIRS", "SNAP_DIRS", "STATE_PATHS", "CONTAINERD_BINS",
        "RUNC_BINS",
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


def test_stopped_docker_without_its_unit_file_gets_no_enable_command(machine: Path) -> None:
    """`systemctl enable --now docker.service` cannot work where that unit does not exist."""
    where = _put(machine, "/usr/bin/dockerd")
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "")
    assert where in step.detail and "not started" in step.detail
    assert ex.calls == [IS_SERVICE, IS_SOCKET]


@pytest.mark.parametrize("dirs", [["/var/lib/docker"], ["/etc/docker"],
                                  ["/var/lib/docker", "/etc/docker"]])
@pytest.mark.parametrize("dry_run", [False, True])
def test_the_leftovers_of_an_earlier_docker_are_named_and_left(
    machine: Path, dirs: list[str], dry_run: bool
) -> None:
    """Only a state directory: no binary, no unit, no socket. The owner is told what it
    is and what lets this command install; moving data away is theirs to decide."""
    found = [_put(machine, d) for d in dirs]
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", "")
    assert "leftovers of an earlier install" in step.detail
    assert "Nothing was installed over" in step.detail
    assert all(f"move {path} away" in step.detail for path in found)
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
    assert step.state == "ready" and "docker.sock" in step.detail and "dockerd" in step.detail
    assert ex.calls == [IS_SERVICE, IS_SOCKET, DOCKERD]  # asked, never connected to


def _bound(machine: Path, monkeypatch: pytest.MonkeyPatch) -> socket.socket:
    """A real socket at Docker's path (what a daemon that is gone leaves on disk)."""
    run = machine / "run"
    run.mkdir()
    monkeypatch.chdir(run)
    sock = socket.socket(socket.AF_UNIX)
    sock.bind("docker.sock")
    return sock


def test_a_socket_left_by_a_service_that_failed_is_not_a_running_docker(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run installed Docker and its daemon could not start: the socket file
    stays on disk, docker.service and docker.socket are both failed."""
    _put(machine, "/usr/bin/dockerd")
    _put(machine, "/usr/lib/systemd/system/docker.service")
    with _bound(machine, monkeypatch):
        ex = Scripted(answers={ACTIVE: FAILED, DOCKERD_KEY: NO})
        step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "sudo systemctl start docker")
    assert "its service failed to start" in step.detail
    assert "journalctl -u docker.service -n 50" in step.detail
    assert ex.calls == [IS_SERVICE]  # read only: nothing started, enabled or connected to


def test_a_failed_service_is_not_ready_through_a_socket_unit_that_listens(machine: Path) -> None:
    _put(machine, "/usr/bin/dockerd")
    ex = Scripted(answers={ACTIVE: FAILED, (*ACTIVE, "docker.socket"): Result(0)})
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert (step.state, step.fix) == ("needed", "sudo systemctl start docker")


def test_a_socket_without_a_dockerd_process_is_not_a_running_docker(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No systemd unit answers and no daemon runs: the socket file proves nothing."""
    with _bound(machine, monkeypatch):
        ex = Scripted(answers={ACTIVE: DOWN, DOCKERD_KEY: NO})
        step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert step.state == "needed" and "not running" in step.detail
    assert ex.calls == [IS_SERVICE, IS_SOCKET, DOCKERD]


def test_a_failed_snap_docker_gets_the_snap_commands(machine: Path) -> None:
    (machine / "snap" / "docker").mkdir(parents=True)
    step = docker.ensure(Ctx(os=UBUNTU, ex=Scripted(answers={ACTIVE: FAILED})))
    assert (step.state, step.fix) == ("needed", "sudo snap start docker")
    assert f"journalctl -u {docker.SNAP_UNIT} -n 50" in step.detail


def test_socket_activated_docker_is_ready(machine: Path) -> None:
    """docker.service idle but docker.socket listening: Docker starts on first use."""
    _put(machine, "/usr/bin/dockerd")
    ex = Scripted(answers={ACTIVE: DOWN, (*ACTIVE, "docker.socket"): Result(0)})
    step = docker.ensure(Ctx(os=ARCH, ex=ex))
    assert step.state == "ready" and "docker.socket" in step.detail
    assert ex.calls == [IS_SERVICE, IS_SOCKET]


@pytest.mark.parametrize("state", ["activating", "deactivating", "maintenance"])
def test_a_service_between_two_states_is_not_idle_behind_its_socket(
    machine: Path, state: str
) -> None:
    """Starts on first use only where the service is at rest (`inactive`). One that is
    being restarted after a crash, with its socket still listening, is not ready."""
    _put(machine, "/usr/bin/dockerd")
    _put(machine, "/usr/lib/systemd/system/docker.service")
    ex = Scripted(answers={
        ACTIVE: Result(3, stdout=f"{state}\n"), (*ACTIVE, "docker.socket"): Result(0),
    })
    step = docker.ensure(Ctx(os=FEDORA, ex=ex))
    assert (step.state, step.fix) == ("needed", "sudo systemctl enable --now docker.service")
    assert state in step.detail


def test_a_stopped_snap_docker_beside_a_state_directory_is_not_called_leftovers(
    machine: Path,
) -> None:
    (machine / "snap" / "docker").mkdir(parents=True)
    _put(machine, "/etc/docker")
    step = docker.ensure(Ctx(os=UBUNTU, ex=Scripted(answers={ACTIVE: DOWN})))
    assert (step.state, step.fix) == ("needed", "sudo snap start --enable docker")
    assert "leftovers" not in step.detail


def test_a_dead_socket_file_beside_a_state_directory_is_not_called_leftovers(
    machine: Path,
) -> None:
    where = _put(machine, "/var/lib/docker")
    _put(machine, "/run/docker.sock")
    step = docker.ensure(Ctx(os=UBUNTU, ex=Scripted(answers={ACTIVE: DOWN})))
    assert (step.state, step.fix) == ("needed", "")
    assert "leftovers" not in step.detail and where in step.detail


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
@pytest.mark.parametrize("os_info", [UBUNTU, DEBIAN, FEDORA])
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


@pytest.mark.parametrize("signal", [
    "/usr/bin/runc", "/usr/sbin/runc", "/usr/local/sbin/runc", "/usr/local/bin/runc",
])
@pytest.mark.parametrize("os_info", [UBUNTU, DEBIAN, FEDORA])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_machine_with_its_own_runc_gets_no_docker(
    machine: Path, signal: str, os_info: OsInfo, dry_run: bool
) -> None:
    """containerd.io Conflicts/Replaces runc (deb) and Obsoletes/Conflicts it (rpm)."""
    where = _put(machine, signal)
    ex = Scripted()
    step = docker.ensure(Ctx(os=os_info, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", "")
    assert "would replace this machine's runc" in step.detail and where in step.detail
    assert "nothing was installed" in step.detail
    assert ex.calls == []


@pytest.mark.parametrize("signal", ["/usr/bin/containerd", "/usr/bin/runc"])
def test_arch_is_not_stopped_by_its_own_containerd_or_runc(machine: Path, signal: str) -> None:
    """Arch's docker package depends on the distro's containerd and runc: nothing of
    theirs is replaced."""
    _put(machine, signal)
    ex = Sequenced(seq=dict(ARCH_ABSENT))
    assert docker.ensure(Ctx(os=ARCH, ex=ex)).state == "installed"


@pytest.mark.parametrize("signal", [
    "/usr/bin/containerd", "/usr/lib/systemd/system/containerd.service",
])
@pytest.mark.parametrize("dry_run", [False, True])
def test_arch_with_a_stopped_containerd_gets_no_docker(
    machine: Path, signal: str, dry_run: bool
) -> None:
    """docker.service has Wants=containerd.service: enabling Docker would start it."""
    where = _put(machine, signal)
    ex = Scripted(answers={ACTIVE: DOWN})
    step = docker.ensure(Ctx(os=ARCH, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", "")
    assert where in step.detail and "would start" in step.detail
    assert "nothing was installed" in step.detail
    assert ex.calls == [["systemctl", "is-active", "containerd.service"]]


# ── a `docker` command without an engine ─────────────────────────────────────
@pytest.mark.parametrize("os_info", [FEDORA, UBUNTU])
def test_podmans_linked_socket_is_not_a_docker_engine(machine: Path, os_info: OsInfo) -> None:
    """podman-docker's tmpfiles entry links /run/docker.sock to Podman's socket, which
    is live while podman.socket is active."""
    _put(machine, "/usr/bin/docker")
    run = machine / "run"
    (run / "podman").mkdir(parents=True)
    cwd = os.getcwd()
    os.chdir(run / "podman")  # AF_UNIX names are short: bind by a relative name
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind("podman.sock")
            (run / "docker.sock").symlink_to(run / "podman" / "podman.sock")
            ex = Scripted(answers={ACTIVE: DOWN})
            step = docker.ensure(Ctx(os=os_info, ex=ex))
    finally:
        os.chdir(cwd)
    assert (step.state, step.fix) == ("needed", SHIM_FIX[os_info.family])
    assert "Podman's shim" in step.detail
    assert ex.calls == [SHIM_QUERY[os_info.family]]


def test_a_linked_socket_alone_does_not_count_as_docker(machine: Path) -> None:
    (machine / "run").mkdir()
    (machine / "run" / "docker.sock").symlink_to(machine / "run" / "elsewhere.sock")
    ex = Scripted()
    assert docker.ensure(Ctx(os=FEDORA, ex=ex, dry_run=True)).state == "would-install"
    assert ex.calls == []


def test_a_client_on_a_system_without_a_package_manager_gets_its_own_message(
    machine: Path,
) -> None:
    where = _put(machine, "/usr/local/bin/docker")
    ex = Scripted()
    step = docker.ensure(Ctx(os=OsInfo("plan9", "plan9", "x86_64"), ex=ex))
    assert step.state == "needed" and where in step.detail
    assert "upgrade the existing client" in step.detail
    assert ex.calls == []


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


def test_the_whole_install_runs_on_the_system_path() -> None:
    """Never a helper from a home's ~/.local/bin: every command of the install goes
    through the system-scoped executor, as the lookups do."""

    class Homes(FakeExecutor):
        def __init__(self) -> None:
            super().__init__(present={"omarchy-pkg-add"})  # one in a home's ~/.local/bin
            self.system = Sequenced(seq=dict(ARCH_ABSENT))

        def system_scoped(self) -> Sequenced:
            return self.system

    ex = Homes()
    assert docker.ensure(Ctx(os=ARCH, ex=ex)).state == "installed"
    assert ex.calls == []
    assert ex.system.calls[3:] == [
        ["sudo", "pacman", "-S", "--needed", "--noconfirm", *ARCH_PKGS], ENABLE, IS_SERVICE,
    ]


def test_arch_never_installs_through_the_omarchy_helper() -> None:
    """It calls `sudo` itself: a root login without sudo could not use it."""
    ex = Sequenced(present={"omarchy-pkg-add"}, seq=dict(ARCH_ABSENT))
    assert docker.ensure(Ctx(os=ARCH, ex=ex)).state == "installed"
    assert not any(c[0] == "omarchy-pkg-add" for c in ex.calls)


def _apt_calls(base: str) -> list[list[str]]:
    key = "/etc/apt/keyrings/download-docker-com.asc"
    return [
        # As Docker's install page does it: the armored key as it is served, no gpg.
        ["sudo", "install", "-m", "0755", "-d", "/etc/apt/keyrings"],
        ["sudo", "curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", key,
         f"https://download.docker.com/linux/{base}/gpg"],
        ["sudo", "chmod", "a+r", key],
        ["sudo", "tee", "/etc/apt/sources.list.d/download-docker-com.list"],
        ["sudo", "apt-get", "update"],
        ["sudo", *APT_SIM, *CE],  # first asked what it would do
        # No needrestart drop-in, and the hook is told not to run: nothing is restarted.
        ["sudo", "env", *KEEP, "apt-get", "install", "-y", "--no-remove", *CE],
        ENABLE,
        IS_SERVICE,
    ]


def test_absent_on_ubuntu_installs_the_ce_packages_without_restarting_services() -> None:
    ex = WithStdin(seq=dict(ADDS))
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "installed"
    assert ex.calls == _apt_calls("ubuntu")
    assert ex.stdins[3] == (
        "deb [arch=amd64,arm64 signed-by=/etc/apt/keyrings/download-docker-com.asc]"
        " https://download.docker.com/linux/ubuntu noble stable\n"
    )
    assert pkg.keep_services() is False  # the switch was this call's only


def test_absent_on_debian_proper_uses_dockers_debian_repo() -> None:
    ex = WithStdin(seq=dict(ADDS))
    assert docker.ensure(Ctx(os=DEBIAN, ex=ex)).state == "installed"
    assert ex.calls == _apt_calls("debian")
    assert ex.stdins[3] == (
        "deb [arch=amd64,arm64 signed-by=/etc/apt/keyrings/download-docker-com.asc]"
        " https://download.docker.com/linux/debian bookworm stable\n"
    )


@pytest.mark.parametrize(
    ("sim", "why"),
    [
        (apt_sim(new=CE, upgraded=["libseccomp2"]), "would upgrade: libseccomp2"),
        (apt_sim(new=CE, removed=["runc"]), "would remove: runc"),
        (Result(0, stdout="something else\n"), "could not be checked"),
    ],
)
def test_an_install_that_would_touch_an_installed_package_is_not_run(
    monkeypatch: pytest.MonkeyPatch, sim: Result, why: str
) -> None:
    added = ["/etc/apt/keyrings/download-docker-com.asc",
             "/etc/apt/sources.list.d/download-docker-com.list"]
    # Whatever the machine running this test has: Docker's source is not on it yet.
    monkeypatch.setattr(pkg.Apt, "repo_files_absent", lambda self, repo: list(added))
    ex = Sequenced(seq={APT_SIM: [sim]})
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "")
    assert step.detail.startswith("installing Docker ") and why in step.detail
    assert step.detail.endswith("nothing was installed")
    assert step.failed is False  # refused before it was tried: not a failure of the run
    assert not any("--no-remove" in c for c in ex.calls)  # the install itself never ran
    assert ENABLE not in ex.calls
    assert ex.calls[-1] == ["sudo", "rm", "-f", *added]  # the source it added is taken back


def test_absent_on_arch_installs_from_extra() -> None:
    ex = Sequenced(seq=dict(ARCH_ABSENT))
    assert docker.ensure(Ctx(os=ARCH, ex=ex)).state == "installed"
    assert ex.calls == [
        *(["pacman", "-Q", name] for name in ARCH_PKGS),  # only what is absent is asked for
        ["sudo", "pacman", "-S", "--needed", "--noconfirm", "docker", "docker-buildx",
         "docker-compose"],
        ENABLE,
        IS_SERVICE,
    ]


def test_a_second_run_after_an_install_changes_nothing(machine: Path) -> None:
    assert docker.ensure(Ctx(os=UBUNTU, ex=Sequenced(seq=dict(ADDS)))).state == "installed"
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
    # Where the real run asks apt first, the dry run does not promise an install the
    # real run may refuse.
    asks_first = os_info.family == "debian"
    assert step.detail.endswith(
        "unless that would upgrade or remove an installed package"
    ) == asks_first


# ── who runs it, and where ───────────────────────────────────────────────────
def test_without_root_nothing_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never through a nested sudo: the step says it needs root."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    ex = Scripted()
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "")
    assert "must run as root" in step.detail
    assert ex.calls == []


def test_a_dry_run_without_root_says_what_the_real_run_would_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run needs no root: its row is the real run's, not "needs root"."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    ex = Scripted()
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=True))
    assert step.state == "would-install" and ex.calls == []


def test_without_root_a_docker_that_is_there_is_still_reported(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    _put(machine, "/usr/bin/dockerd")
    ex = Scripted()
    assert docker.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert ex.calls == [IS_SERVICE]


@pytest.mark.parametrize(
    "os_info",
    [
        OsInfo("plan9", "plan9", "x86_64"),
        OsInfo("scientific", "fedora", "x86_64", id_like=("rhel", "centos", "fedora")),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_system_docker_has_no_install_for_is_said_also_by_a_dry_run(
    os_info: OsInfo, dry_run: bool
) -> None:
    ex = Scripted()
    step = docker.ensure(Ctx(os=os_info, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", "")
    assert os_info.distro in step.detail and "no Docker engine install" in step.detail
    assert ex.calls == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_needrestart_drop_in_left_by_devboost_install_is_made_visible(
    machine: Path, dry_run: bool
) -> None:
    """Not removed (not this command's call), but said."""
    conf = machine / "99-devboost.conf"
    conf.write_text("$nrconf{restart} = 'a';\n", encoding="utf-8")
    _put(machine, "/usr/bin/dockerd")
    ex = Scripted()
    step = docker.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=dry_run))
    assert step.state == "ready"
    assert step.detail.endswith(
        f". An earlier devboost install left apt set to restart services automatically: {conf}"
    )
    assert conf.exists() and ex.calls == [IS_SERVICE]
