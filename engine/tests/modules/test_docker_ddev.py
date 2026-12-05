from __future__ import annotations

import json
from pathlib import Path

import pytest

from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules.ddev import Ddev, DdevRemote
from devboost.modules.docker import Docker, DockerBuildCacheGc

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UBUNTU = OsInfo("ubuntu", "debian", "x86_64", version_id="24.04", codename="noble")
UBUNTU_HEADLESS = OsInfo("ubuntu", "debian", "x86_64", headless=True)


def test_ddev_debian_uses_canonical_apt_repo() -> None:
    """On Debian, set up ddev's OWN repo (ddev.sources + ddev.asc, per ddev docs) and remove
    the old conflicting file, then install via the Apt primitive — no Signed-By clash."""
    ex = FakeExecutor(present={"mkcert"})
    Ddev().install(Ctx(os=UBUNTU, ex=ex))
    calls = ex.calls
    repo = next(c for c in calls if c[:3] == ["sudo", "sh", "-c"])
    script = repo[3]
    assert "/etc/apt/sources.list.d/ddev.sources" in script
    assert "/etc/apt/keyrings/ddev.asc" in script
    assert "pkg-ddev-com.list" in script  # the conflicting third-party file is removed
    assert ["sudo", "apt-get", "install", "-y", "ddev"] in calls  # install via Apt primitive


def test_ddev_remote_binds_all_interfaces_on_a_server() -> None:
    ex = FakeExecutor()
    DdevRemote().install(Ctx(os=UBUNTU_HEADLESS, ex=ex))
    assert ["ddev", "config", "global", "--router-bind-all-interfaces"] in ex.calls


def test_ddev_remote_is_a_noop_on_a_gui_laptop() -> None:
    ex = FakeExecutor()
    ctx = Ctx(os=FEDORA, ex=ex)  # headless=False → keep ddev on localhost
    DdevRemote().install(ctx)
    assert ex.calls == []
    assert DdevRemote().verify(ctx) is True


def _ctx(**kw: object) -> Ctx:
    return Ctx(os=FEDORA, ex=FakeExecutor(**kw))  # type: ignore[arg-type]


# ── docker ──────────────────────────────────────────────────────────────────


def test_docker_installs_ce_on_fedora(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fedora: docker-ce from Docker's OFFICIAL Fedora repo (docs.docker.com/engine/install/
    fedora), removing the conflicting podman-docker shim — consistent with the Ubuntu VPS,
    not moby-engine, not podman."""
    monkeypatch.setenv("USER", "alice")
    ctx = _ctx()  # FEDORA, no dockerd yet
    Docker().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    script = next(c for c in calls if c[:3] == ["sudo", "sh", "-c"])[3]
    assert "download.docker.com/linux/fedora/docker-ce.repo" in script  # official repo
    assert "docker-ce docker-ce-cli containerd.io" in script  # official package set
    assert "remove podman-docker" in script  # the conflicting shim is removed
    assert "moby-engine" not in script
    assert ["sudo", "systemctl", "enable", "--now", "docker.service"] in calls
    assert ["sudo", "usermod", "-aG", "docker", "alice"] in calls


def test_docker_skips_repo_setup_when_dockerd_present_on_fedora(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """docker-ce already installed (dockerd present) → don't re-run the repo/install script,
    just (re)enable the daemon and fix the group."""
    monkeypatch.setenv("USER", "alice")
    ctx = _ctx(present={"dockerd", "docker"})  # FEDORA + docker-ce already installed
    Docker().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert not any(c[:3] == ["sudo", "sh", "-c"] for c in calls)  # no repo/install script re-run
    assert ["sudo", "systemctl", "enable", "--now", "docker.service"] in calls
    assert ["sudo", "usermod", "-aG", "docker", "alice"] in calls


def test_docker_install_uses_official_ce_repo_on_ubuntu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Ubuntu, install Docker's official docker-ce set — never docker.io (which
    conflicts with docker-ce) nor the Fedora-only moby-engine."""
    monkeypatch.setenv("USER", "alice")
    ctx = Ctx(os=UBUNTU, ex=FakeExecutor())
    Docker().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert [
        "sudo", "apt-get", "install", "-y",
        "docker-ce", "docker-ce-cli", "containerd.io",
        "docker-buildx-plugin", "docker-compose-plugin",
    ] in calls
    assert not any("docker.io" in " ".join(c) for c in calls)
    assert not any("moby-engine" in " ".join(c) for c in calls)
    assert ["sudo", "systemctl", "enable", "--now", "docker.service"] in calls
    assert ["sudo", "usermod", "-aG", "docker", "alice"] in calls


def test_docker_apt_source_targets_official_ce_repo() -> None:
    from devboost.model import AptRepo
    from devboost.modules.docker import _docker_apt_source

    ctx = Ctx(os=UBUNTU, ex=FakeExecutor())
    repo = _docker_apt_source(ctx).get(UBUNTU)
    assert isinstance(repo, AptRepo)
    assert "download.docker.com/linux/ubuntu noble stable" in repo.list_line
    assert repo.key_url == "https://download.docker.com/linux/ubuntu/gpg"


def test_docker_apt_source_on_debian_proper_is_dockers_debian_repo() -> None:
    """Docker publishes Debian suites under linux/debian only; linux/ubuntu 404s."""
    from devboost.model import AptRepo
    from devboost.modules.docker import _docker_apt_source

    debian = OsInfo("debian", "debian", "x86_64", version_id="12", codename="bookworm")
    repo = _docker_apt_source(Ctx(os=debian, ex=FakeExecutor())).get(debian)
    assert isinstance(repo, AptRepo)
    assert repo.list_line == (
        "deb [arch=amd64,arm64 signed-by=/etc/apt/keyrings/download-docker-com.gpg]"
        " https://download.docker.com/linux/debian bookworm stable"
    )
    assert repo.key_url == "https://download.docker.com/linux/debian/gpg"


def test_docker_apt_source_on_an_ubuntu_derivative_uses_the_ubuntu_codename() -> None:
    from devboost.model import AptRepo
    from devboost.modules.docker import _docker_apt_source

    mint = OsInfo(
        "linuxmint", "debian", "x86_64", version_id="22", codename="wilma",
        ubuntu_codename="noble",
    )
    repo = _docker_apt_source(Ctx(os=mint, ex=FakeExecutor())).get(mint)
    assert isinstance(repo, AptRepo)
    assert "download.docker.com/linux/ubuntu noble stable" in repo.list_line


def test_a_failed_fedora_engine_install_is_an_install_error() -> None:
    from devboost.core.errors import InstallError
    from devboost.modules.docker import install_linux_engine

    ctx = _ctx(scripts={"sh": Result(1)})
    with pytest.raises(InstallError) as err:
        install_linux_engine(ctx)
    assert "docker-ce" in err.value.command and err.value.code == 1


_FEDORA_SCRIPT = (
    "set -e\n"
    "dnf -y install dnf-plugins-core\n"
    "dnf config-manager addrepo --from-repofile"
    " https://download.docker.com/linux/fedora/docker-ce.repo 2>/dev/null"
    " || dnf config-manager --add-repo"
    " https://download.docker.com/linux/fedora/docker-ce.repo\n"
    "dnf -y remove podman-docker || true\n"
    "dnf -y install docker-ce docker-ce-cli containerd.io"
    " docker-buildx-plugin docker-compose-plugin\n"
)


def test_the_fedora_engine_script_of_devboost_install_is_what_it_always_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from devboost.exec.primitives import pkg
    from devboost.modules.docker import install_linux_engine

    monkeypatch.delenv(pkg.KEEP_SERVICES_VAR, raising=False)
    ctx = _ctx()
    install_linux_engine(ctx)
    assert ctx.ex.calls == [["sudo", "sh", "-c", _FEDORA_SCRIPT]]  # type: ignore[attr-defined]


def test_the_keep_mode_fedora_script_removes_and_reinstalls_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No `dnf remove`, no install of a dnf-plugins-core that is there, and a repo file
    that is there is not written again."""
    from devboost.exec.primitives import pkg
    from devboost.modules.docker import install_linux_engine

    ctx = _ctx()
    with pkg.keeping_services():
        install_linux_engine(ctx)
    [[*head, script]] = ctx.ex.calls  # type: ignore[attr-defined]
    assert head == ["sudo", "sh", "-c"]
    assert "remove" not in script
    assert "rpm -q dnf-plugins-core >/dev/null 2>&1 || dnf -y install dnf-plugins-core\n" in script
    assert "[ -e /etc/yum.repos.d/docker-ce.repo ] || " in script
    assert script.endswith(
        "dnf -y install docker-ce docker-ce-cli containerd.io"
        " docker-buildx-plugin docker-compose-plugin\n"
    )


@pytest.mark.parametrize(
    ("distro", "base"),
    [("fedora", "fedora"), ("centos", "centos"), ("rhel", "rhel"), ("rocky", "rocky"),
     ("almalinux", "alma"), ("ol", "oracle"), ("nobara", "fedora")],
)
def test_the_engine_repo_is_the_one_docker_publishes_for_the_distro(
    distro: str, base: str
) -> None:
    from devboost.modules.docker import install_linux_engine

    ex = FakeExecutor()
    install_linux_engine(Ctx(os=OsInfo(distro, "fedora", "x86_64", id_like=("fedora",)), ex=ex))
    script = ex.calls[0][3]
    assert script.count(f"https://download.docker.com/linux/{base}/docker-ce.repo") == 2
    assert script.count("download.docker.com") == 2


def test_a_rhel_like_distro_docker_publishes_nothing_for_is_unsupported() -> None:
    from devboost.core.errors import UnsupportedOS
    from devboost.modules.docker import engine_unsupported, install_linux_engine

    sci = OsInfo("scientific", "fedora", "x86_64", id_like=("rhel", "centos", "fedora"))
    ex = FakeExecutor()
    with pytest.raises(UnsupportedOS, match="scientific"):
        install_linux_engine(Ctx(os=sci, ex=ex))
    assert ex.calls == []  # not Fedora's repo, whose release numbers are not this distro's
    assert "scientific" in engine_unsupported(sci)
    assert engine_unsupported(FEDORA) == "" and engine_unsupported(UBUNTU) == ""
    assert "plan9" in engine_unsupported(OsInfo("plan9", "plan9", "x86_64"))


@pytest.mark.parametrize("was_there", [False, True])
def test_a_failed_fedora_engine_install_leaves_no_repo_file_it_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, was_there: bool
) -> None:
    from devboost.core.errors import InstallError
    from devboost.modules import docker
    from devboost.modules.docker import install_linux_engine

    repo = tmp_path / "docker-ce.repo"
    if was_there:
        repo.write_text("[docker-ce-stable]\n", encoding="utf-8")
    monkeypatch.setattr(docker, "_REPO_FILE", str(repo))
    ctx = _ctx(scripts={"sh": Result(1)})
    with pytest.raises(InstallError):
        install_linux_engine(ctx)
    removed = ["sudo", "rm", "-f", str(repo)] in ctx.ex.calls  # type: ignore[attr-defined]
    assert removed is not was_there


@pytest.mark.parametrize(
    ("os_info", "line"),
    [
        # Raspberry Pi OS 64-bit says ID=debian; Kali is its own id, like Debian.
        (OsInfo("kali", "debian", "x86_64", codename="kali-rolling", id_like=("debian",)),
         "linux/debian kali-rolling stable"),
        # Linux Mint Debian Edition names the Debian release it is built on.
        (OsInfo("linuxmint", "debian", "x86_64", codename="faye", id_like=("debian",),
                debian_codename="bookworm"),
         "linux/debian bookworm stable"),
        (OsInfo("pop", "debian", "x86_64", codename="noble", id_like=("ubuntu", "debian")),
         "linux/ubuntu noble stable"),
        (OsInfo("zorin", "debian", "x86_64", codename="core", ubuntu_codename="jammy"),
         "linux/ubuntu jammy stable"),
    ],
)
def test_docker_apt_source_base_follows_what_the_release_is_built_on(
    os_info: OsInfo, line: str
) -> None:
    from devboost.model import AptRepo
    from devboost.modules.docker import _docker_apt_source

    repo = _docker_apt_source(Ctx(os=os_info, ex=FakeExecutor())).get(os_info)
    assert isinstance(repo, AptRepo)
    assert f"https://download.docker.com/{line}" in repo.list_line
    assert repo.key_url == f"https://download.docker.com/{line.split()[0]}/gpg"


def test_engine_install_on_an_unknown_family_is_unsupported() -> None:
    from devboost.core.errors import UnsupportedOS
    from devboost.modules.docker import install_linux_engine

    ex = FakeExecutor()
    with pytest.raises(UnsupportedOS):
        install_linux_engine(Ctx(os=OsInfo("plan9", "plan9", "x86_64"), ex=ex))
    assert ex.calls == []  # not the Fedora script


def test_docker_install_skips_repo_when_already_present_on_ubuntu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If Docker is already installed (e.g. set up out-of-band), don't re-add the repo
    — that avoids a conflicting Signed-By against an existing docker.asc entry. Still
    (re)enable the daemon and add the user to the docker group."""
    monkeypatch.setenv("USER", "alice")
    ctx = Ctx(os=UBUNTU, ex=FakeExecutor(present={"docker", "dockerd"}))
    Docker().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert not any("docker-ce" in " ".join(c) for c in calls)
    assert not any("apt-get" in " ".join(c) for c in calls)
    assert ["sudo", "systemctl", "enable", "--now", "docker.service"] in calls
    assert ["sudo", "usermod", "-aG", "docker", "alice"] in calls


def test_docker_install_skips_usermod_when_no_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.delenv("USER", raising=False)
    ctx = _ctx()
    Docker().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert not any("usermod" in " ".join(c) for c in calls)


def _ubuntu_ctx(**kw: object) -> Ctx:
    return Ctx(os=UBUNTU, ex=FakeExecutor(**kw))  # type: ignore[arg-type]


def test_docker_verify_checks_daemon_enabled_and_group_on_ubuntu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USER", "alice")
    ctx = _ubuntu_ctx(
        present={"docker"},
        scripts={"systemctl": Result(0), "id": Result(0, stdout="alice docker wheel")},
    )
    assert Docker().verify(ctx) is True


def test_docker_verify_false_when_daemon_disabled_on_ubuntu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USER", "alice")
    ctx = _ubuntu_ctx(
        present={"docker"},
        scripts={"systemctl": Result(1), "id": Result(0, stdout="alice docker")},
    )
    assert Docker().verify(ctx) is False


def test_docker_verify_false_when_user_not_in_group_on_ubuntu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USER", "alice")
    ctx = _ubuntu_ctx(
        present={"docker"},
        scripts={"systemctl": Result(0), "id": Result(0, stdout="alice wheel")},
    )
    assert Docker().verify(ctx) is False


def test_docker_verify_on_fedora_checks_daemon_and_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify is unified across OSes: docker present + docker.service enabled + user in group.
    A shim-only Fedora box (docker command but no daemon) verifies False → docker-ce installs."""
    monkeypatch.setenv("USER", "alice")
    grp = {"id": Result(0, stdout="alice docker")}
    ok = _ctx(present={"docker"}, scripts={"systemctl": Result(0), **grp})
    assert Docker().verify(ok) is True
    shim_only = _ctx(present={"docker"}, scripts={"systemctl": Result(1), **grp})
    assert Docker().verify(shim_only) is False


# ── docker build-cache gc ─────────────────────────────────────────────────────


def test_docker_build_gc_writes_cap_and_restarts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Merges builder.gc into daemon.json and restarts the daemon so the cap takes effect."""
    daemon = tmp_path / "daemon.json"
    monkeypatch.setenv("DEVBOOST_DOCKER_DAEMON_JSON", str(daemon))
    ctx = _ctx()
    DockerBuildCacheGc().install(ctx)
    data = json.loads(daemon.read_text())
    assert data["builder"]["gc"] == {"enabled": True, "defaultKeepStorage": "20GB"}
    assert ["sudo", "systemctl", "restart", "docker.service"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_docker_build_gc_preserves_nvidia_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The cap must compose with the NVIDIA runtime `nvidia-ctk` writes, not clobber it."""
    daemon = tmp_path / "daemon.json"
    daemon.write_text(
        '{"runtimes": {"nvidia": {"path": "nvidia-container-runtime"}}}\n', encoding="utf-8"
    )
    monkeypatch.setenv("DEVBOOST_DOCKER_DAEMON_JSON", str(daemon))
    DockerBuildCacheGc().install(_ctx())
    data = json.loads(daemon.read_text())
    assert data["runtimes"]["nvidia"]["path"] == "nvidia-container-runtime"
    assert data["builder"]["gc"]["enabled"] is True


def test_docker_build_gc_idempotent_no_restart_second_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    daemon = tmp_path / "daemon.json"
    monkeypatch.setenv("DEVBOOST_DOCKER_DAEMON_JSON", str(daemon))
    DockerBuildCacheGc().install(_ctx())          # first run writes + restarts
    second = _ctx()
    DockerBuildCacheGc().install(second)           # unchanged → no restart
    assert not any("restart" in " ".join(c) for c in second.ex.calls)  # type: ignore[attr-defined]


def test_docker_build_gc_deep_merges_other_builder_keys_under_force(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A shallow `{**current, **patch}` merge on the top-level "builder" key would replace
    the user's whole builder object with just ours — losing sibling keys under "builder"
    (e.g. entitlements) and sibling keys under "builder.gc" (e.g. a policy array) other
    than "enabled". A deep merge keeps them, even under --force (parity with the macOS
    _MacBuildGc, which never overrides the user's cap under force either)."""
    daemon = tmp_path / "daemon.json"
    daemon.write_text(
        json.dumps({
            "builder": {
                "entitlements": ["network.host"],
                "gc": {"enabled": True, "policy": [{"keepStorage": "10GB"}]},
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("DEVBOOST_DOCKER_DAEMON_JSON", str(daemon))
    DockerBuildCacheGc().install(Ctx(os=FEDORA, ex=FakeExecutor(), force=True))
    data = json.loads(daemon.read_text())
    assert data["builder"]["entitlements"] == ["network.host"]
    assert data["builder"]["gc"]["policy"] == [{"keepStorage": "10GB"}]
    assert data["builder"]["gc"]["enabled"] is True


def test_docker_build_gc_verify_reflects_cap_presence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    daemon = tmp_path / "daemon.json"
    monkeypatch.setenv("DEVBOOST_DOCKER_DAEMON_JSON", str(daemon))
    ctx = _ctx()
    assert DockerBuildCacheGc().verify(ctx) is False   # no daemon.json yet
    DockerBuildCacheGc().install(ctx)
    assert DockerBuildCacheGc().verify(ctx) is True     # cap now present


# ── ddev ────────────────────────────────────────────────────────────────────


def test_ddev_install_installs_mkcert_if_missing() -> None:
    ctx = _ctx()  # mkcert not in present → which("mkcert") is False
    Ddev().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "dnf", "install", "-y", "mkcert"] in calls
    assert ["mkcert", "-install"] in calls


def test_ddev_install_skips_mkcert_pkg_when_already_present() -> None:
    ctx = _ctx(present={"mkcert"})
    Ddev().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert not any(c == ["sudo", "dnf", "install", "-y", "mkcert"] for c in calls)
    assert ["mkcert", "-install"] in calls
