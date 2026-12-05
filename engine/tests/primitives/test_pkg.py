from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.errors import InstallError, UnsupportedOS
from devboost.core.osinfo import OsInfo, OsMap
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import pkg
from devboost.model import AptRepo, Ctx, DnfRepo
from tests.scripted import APT_SIM, Scripted, apt_sim

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UBUNTU = OsInfo("ubuntu", "debian", "x86_64")
ARCH = OsInfo("arch", "arch", "x86_64")
OMARCHY = OsInfo("omarchy", "arch", "x86_64", id_like=("arch",))
UNKNOWN = OsInfo("plan9", "plan9", "x86_64")


@pytest.fixture(autouse=True)
def _workstation(monkeypatch: pytest.MonkeyPatch) -> None:
    """`devboost install` on a workstation: the keep-services switch is off."""
    monkeypatch.delenv(pkg.KEEP_SERVICES_VAR, raising=False)


# ---------------------------------------------------------------------------
# Fedora / Dnf paths
# ---------------------------------------------------------------------------


def test_install_uses_dnf_on_fedora() -> None:
    ex = FakeExecutor()
    pkg.install(Ctx(os=FEDORA, ex=ex), "git", "curl")
    assert ["sudo", "dnf", "install", "-y", "git", "curl"] in ex.calls


def test_install_with_source_adds_repo_then_installs_refresh() -> None:
    ex = FakeExecutor()
    src: pkg.Source = OsMap(
        fedora=DnfRepo("ddev", "https://pkg.ddev.com/yum/", gpgcheck=False)
    )
    pkg.install(Ctx(os=FEDORA, ex=ex), "ddev", source=src, refresh=True)
    assert ["sudo", "tee", "/etc/yum.repos.d/ddev.repo"] in ex.calls
    assert ["sudo", "dnf", "install", "--refresh", "-y", "ddev"] in ex.calls


def test_install_resolves_per_os_name() -> None:
    ex = FakeExecutor()
    name: OsMap[str] = OsMap(fedora="fd-find", default="fd")
    pkg.install(Ctx(os=FEDORA, ex=ex), name)
    assert ["sudo", "dnf", "install", "-y", "fd-find"] in ex.calls


def test_dnf_install_failure_raises_install_error() -> None:
    ex = FakeExecutor(scripts={"dnf": Result(1, stderr="no such package")})
    with pytest.raises(InstallError) as exc_info:
        pkg.install(Ctx(os=FEDORA, ex=ex), "nonexistent-pkg")
    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# refresh_index — one-time package-index refresh before the install loop
# ---------------------------------------------------------------------------


def test_refresh_index_runs_apt_update_on_debian() -> None:
    ex = FakeExecutor()
    pkg.refresh_index(Ctx(os=UBUNTU, ex=ex))
    assert ["sudo", "apt-get", "update"] in ex.calls


def test_refresh_index_noop_on_fedora() -> None:
    ex = FakeExecutor()
    pkg.refresh_index(Ctx(os=FEDORA, ex=ex))
    assert ex.calls == []


def test_refresh_index_best_effort_never_raises() -> None:
    """A failing apt-get update must not abort the run — installs still attempt."""
    ex = FakeExecutor(scripts={"apt-get": Result(1, stderr="mirror down")})
    pkg.refresh_index(Ctx(os=UBUNTU, ex=ex))  # must not raise
    assert ["sudo", "apt-get", "update"] in ex.calls


def test_refresh_index_writes_apt_lock_timeout_dropin_on_debian() -> None:
    """apt should WAIT for a held lock (cloud-init/unattended-upgrades) instead of failing
    with exit 100 — a DPkg::Lock::Timeout drop-in applies to every apt call."""
    ex = FakeExecutor()
    pkg.refresh_index(Ctx(os=UBUNTU, ex=ex))
    flat = [" ".join(c) for c in ex.calls]
    assert any("/etc/apt/apt.conf.d/" in s and "lock-timeout" in s for s in flat)
    assert ["sudo", "apt-get", "update"] in ex.calls  # update still runs
    assert pkg._APT_LOCK_TIMEOUT >= 60  # waits a meaningful duration


def test_dnf_add_repo_failure_raises_install_error() -> None:
    ex = FakeExecutor(scripts={"tee": Result(1, stderr="permission denied")})
    repo = DnfRepo("test-repo", "https://example.com/repo/", gpgcheck=False)
    with pytest.raises(InstallError) as exc_info:
        pkg.manager_for(FEDORA).add_repo(Ctx(os=FEDORA, ex=ex), repo)
    assert exc_info.value.code == 1


def test_install_refresh_failure_raises_install_error() -> None:
    ex = FakeExecutor(scripts={"dnf": Result(1, stderr="GPG check failed")})
    src: pkg.Source = OsMap(
        fedora=DnfRepo("myrepo", "https://example.com/", gpgcheck=False)
    )
    with pytest.raises(InstallError):
        pkg.install(Ctx(os=FEDORA, ex=ex), "mypkg", source=src, refresh=True)


# ---------------------------------------------------------------------------
# Ubuntu / Apt paths
# ---------------------------------------------------------------------------


def test_manager_for_debian_family_returns_apt() -> None:
    mgr = pkg.manager_for(UBUNTU)
    assert isinstance(mgr, pkg.Apt)


def test_install_uses_apt_get_on_ubuntu() -> None:
    ex = FakeExecutor()
    pkg.install(Ctx(os=UBUNTU, ex=ex), "git", "curl")
    assert ["sudo", "apt-get", "install", "-y", "git", "curl"] in ex.calls


def test_apt_installed_uses_dpkg() -> None:
    ex = FakeExecutor(scripts={"dpkg": Result(0)})
    assert pkg.installed(Ctx(os=UBUNTU, ex=ex), "git") is True
    assert ["dpkg", "-s", "git"] in ex.calls


def test_apt_install_failure_raises_install_error() -> None:
    ex = FakeExecutor(scripts={"apt-get": Result(1, stderr="unable to fetch")})
    with pytest.raises(InstallError) as exc_info:
        pkg.install(Ctx(os=UBUNTU, ex=ex), "nonexistent-pkg")
    assert exc_info.value.code == 1


def test_apt_add_repo_writes_list_and_updates() -> None:
    ex = FakeExecutor()
    repo = AptRepo(
        list_line="deb https://download.example.com/linux/ubuntu focal stable",
        key_url="https://download.example.com/linux/ubuntu/gpg",
    )
    pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), repo)
    flat = [" ".join(c) for c in ex.calls]
    assert any("keyrings/download-example-com" in s for s in flat)
    assert any("sources.list.d/download-example-com" in s for s in flat)
    assert any("apt-get update" in s for s in flat)


def test_apt_add_repo_dearmors_key_to_binary_keyring() -> None:
    """Vendor keys (armored .asc from ddev/Microsoft/Docker) must be dearmored into the
    binary .gpg keyring named in signed-by — writing armored text to .gpg trips NO_PUBKEY."""
    ex = FakeExecutor()
    repo = AptRepo(
        list_line="deb https://pkg.ddev.example/apt/ * *",
        key_url="https://pkg.ddev.example/apt/gpg.key",
    )
    pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), repo)
    flat = [" ".join(c) for c in ex.calls]
    assert any(
        "gpg --dearmor" in s and "keyrings/pkg-ddev-example.gpg" in s for s in flat
    )
    assert any("pkg.ddev.example/apt/gpg.key" in s for s in flat)


def test_apt_add_repo_no_key_skips_keyring() -> None:
    ex = FakeExecutor()
    repo = AptRepo(
        list_line="deb https://ppa.example.com/ubuntu focal main",
        key_url="",
    )
    pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), repo)
    assert not any("keyrings" in " ".join(c) for c in ex.calls)
    assert any("sources.list.d" in " ".join(c) for c in ex.calls)


def test_apt_add_repo_failure_raises_install_error() -> None:
    ex = FakeExecutor(scripts={"tee": Result(1, stderr="permission denied")})
    repo = AptRepo(
        list_line="deb https://pkg.example.com/ubuntu focal stable",
        key_url="",
    )
    with pytest.raises(InstallError) as exc_info:
        pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), repo)
    assert exc_info.value.code == 1


def test_install_per_os_name_resolves_on_ubuntu() -> None:
    ex = FakeExecutor()
    name: OsMap[str] = OsMap(fedora="fd-find", debian="fd", default="fd")
    pkg.install(Ctx(os=UBUNTU, ex=ex), name)
    assert ["sudo", "apt-get", "install", "-y", "fd"] in ex.calls


# ---------------------------------------------------------------------------
# Unsupported OS
# ---------------------------------------------------------------------------


def test_unsupported_os_raises() -> None:
    ex = FakeExecutor()
    with pytest.raises(UnsupportedOS):
        pkg.install(Ctx(os=UNKNOWN, ex=ex), "git")


# ---------------------------------------------------------------------------
# Arch / Omarchy / Pacman paths
# ---------------------------------------------------------------------------


def test_install_uses_pacman_on_arch() -> None:
    ex = FakeExecutor()
    pkg.install(Ctx(os=ARCH, ex=ex), "git", "curl")
    assert ["sudo", "pacman", "-S", "--needed", "--noconfirm", "git", "curl"] in ex.calls


def test_install_prefers_omarchy_helper_when_present() -> None:
    """On Omarchy, delegate to the platform's own idempotent, root-aware helper."""
    ex = FakeExecutor(present={"omarchy-pkg-add"})
    pkg.install(Ctx(os=OMARCHY, ex=ex), "git")
    assert ["omarchy-pkg-add", "git"] in ex.calls
    # Never wrapped in sudo — the helper elevates itself; nesting would double-prompt.
    assert not any(c[:2] == ["sudo", "omarchy-pkg-add"] for c in ex.calls)
    assert not any("pacman" in c for c in ex.calls)


def test_pacman_install_failure_raises_install_error() -> None:
    ex = FakeExecutor(scripts={"pacman": Result(1, stderr="target not found")})
    with pytest.raises(InstallError) as exc_info:
        pkg.install(Ctx(os=ARCH, ex=ex), "nonexistent-pkg")
    assert exc_info.value.code == 1


def test_installed_uses_pacman_query() -> None:
    ex = FakeExecutor()
    assert pkg.installed(Ctx(os=ARCH, ex=ex), "git") is True
    assert ["pacman", "-Q", "git"] in ex.calls


def test_arch_resolves_per_os_package_name() -> None:
    ex = FakeExecutor()
    name: OsMap[str] = OsMap(fedora="fd-find", arch="fd", default="fd-find")
    pkg.install(Ctx(os=OMARCHY, ex=ex), name)
    assert ["sudo", "pacman", "-S", "--needed", "--noconfirm", "fd"] in ex.calls


def test_add_repo_on_arch_raises_rather_than_no_op() -> None:
    """A per-OS Source that does not apply to Arch must fail loudly, not silently pass."""
    ex = FakeExecutor()
    src: pkg.Source = OsMap(
        fedora=DnfRepo("ddev", "https://pkg.ddev.com/yum/", gpgcheck=False),
        default=DnfRepo("ddev", "https://pkg.ddev.com/yum/", gpgcheck=False),
    )
    with pytest.raises(UnsupportedOS):
        pkg.install(Ctx(os=ARCH, ex=ex), "ddev", source=src)


# --- AUR --------------------------------------------------------------------


def test_install_aur_prefers_omarchy_helper() -> None:
    ex = FakeExecutor(present={"omarchy-pkg-aur-add", "yay"})
    pkg.install_aur(Ctx(os=OMARCHY, ex=ex), "ddev-bin")
    assert ["omarchy-pkg-aur-add", "ddev-bin"] in ex.calls


def test_install_aur_falls_back_to_yay_never_as_root() -> None:
    ex = FakeExecutor(present={"yay"})
    pkg.install_aur(Ctx(os=ARCH, ex=ex), "ddev-bin")
    assert ["yay", "-S", "--needed", "--noconfirm", "ddev-bin"] in ex.calls
    # yay refuses to run as root; a sudo-wrapped call would abort the install.
    assert not any(c and c[0] == "sudo" for c in ex.calls)


def test_install_aur_without_a_helper_raises() -> None:
    ex = FakeExecutor()
    with pytest.raises(UnsupportedOS):
        pkg.install_aur(Ctx(os=ARCH, ex=ex), "ddev-bin")


def test_install_aur_off_arch_raises() -> None:
    ex = FakeExecutor()
    with pytest.raises(UnsupportedOS):
        pkg.install_aur(Ctx(os=FEDORA, ex=ex), "ddev-bin")


def test_refresh_index_never_partial_syncs_on_arch() -> None:
    """`pacman -Sy` without -u is a partial upgrade — the classic way to break Arch."""
    ex = FakeExecutor()
    pkg.refresh_index(Ctx(os=OMARCHY, ex=ex))
    assert ex.calls == []


# ---------------------------------------------------------------------------
# install_deb_from_url — root downloads into its own directory, root installs
# ---------------------------------------------------------------------------

DEB_URL = "https://packages.example.invalid/config/ubuntu/24.04/repo-config.deb"
ROOT_TMP = "/tmp/tmp.Kq3xV9"
MKTEMP = Result(0, stdout=f"{ROOT_TMP}\n")
FETCH = ["sudo", "curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o",
         f"{ROOT_TMP}/package.deb", DEB_URL]


def test_deb_from_url_is_fetched_and_installed_by_root_in_a_root_only_dir() -> None:
    ex = FakeExecutor(scripts={"mktemp": MKTEMP})
    pkg.install_deb_from_url(Ctx(os=UBUNTU, ex=ex), DEB_URL)
    assert ex.calls == [
        ["sudo", "mktemp", "-d"],
        FETCH,
        ["sudo", "test", "-s", f"{ROOT_TMP}/package.deb"],
        ["sudo", "dpkg", "-i", f"{ROOT_TMP}/package.deb"],
        ["sudo", "rm", "-rf", "--", ROOT_TMP],
    ]


def test_deb_from_url_under_an_account_bootstrap_never_involves_the_account() -> None:
    from devboost.exec.executor import AccountFakeExecutor, DemotingExecutor

    inner = AccountFakeExecutor(scripts={"mktemp": MKTEMP})
    pkg.install_deb_from_url(Ctx(os=UBUNTU, ex=DemotingExecutor(inner, "dev")), DEB_URL)
    assert not [c for c in inner.calls if c[0] == "sudo"]  # no demoted step at all
    assert ["dpkg", "-i", f"{ROOT_TMP}/package.deb"] in inner.calls
    assert not [c for c in inner.calls if any("/home/" in a for a in c)]


@pytest.mark.parametrize(
    ("failing", "named"),
    [("curl", "curl"), ("test", "test -s"), ("dpkg", "dpkg -i")],
    ids=["download fails", "download is empty", "install fails"],
)
def test_deb_from_url_fails_closed_and_removes_its_dir(failing: str, named: str) -> None:
    ex = FakeExecutor(scripts={"mktemp": MKTEMP, failing: Result(22)})
    with pytest.raises(InstallError, match=named):
        pkg.install_deb_from_url(Ctx(os=UBUNTU, ex=ex), DEB_URL)
    ran = [c[1] for c in ex.calls]
    assert ran[-1] == "rm" and ex.calls[-1] == ["sudo", "rm", "-rf", "--", ROOT_TMP]
    if failing != "dpkg":
        assert "dpkg" not in ran  # nothing is installed from a failed or empty download


@pytest.mark.parametrize(
    "answer",
    [Result(1), Result(0, stdout=""), Result(0, stdout="relative/dir\n"),
     Result(0, stdout="/tmp/a\n/tmp/b\n"), Result(0, stdout="/\n")],
)
def test_deb_from_url_without_a_private_dir_runs_nothing_else(answer: Result) -> None:
    ex = FakeExecutor(scripts={"mktemp": answer})
    with pytest.raises(InstallError, match="mktemp"):
        pkg.install_deb_from_url(Ctx(os=UBUNTU, ex=ex), DEB_URL)
    assert ex.calls == [["sudo", "mktemp", "-d"]]


@pytest.mark.parametrize("url", ["http://packages.example.invalid/x.deb", "file:///tmp/x.deb",
                                 "/tmp/x.deb", "-o/etc/x"])
def test_deb_from_url_refuses_anything_but_https(url: str) -> None:
    ex = FakeExecutor(scripts={"mktemp": MKTEMP})
    with pytest.raises(ValueError, match="https"):
        pkg.install_deb_from_url(Ctx(os=UBUNTU, ex=ex), url)
    assert ex.calls == []


# ---------------------------------------------------------------------------
# refresh_index_once — one refresh per run, whoever asks
# ---------------------------------------------------------------------------


def test_refresh_index_once_refreshes_the_first_time_only() -> None:
    first, second = FakeExecutor(), FakeExecutor()
    pkg.refresh_index_once(Ctx(os=UBUNTU, ex=first))
    pkg.refresh_index_once(Ctx(os=UBUNTU, ex=second))  # e.g. the account bootstrap, later
    assert ["sudo", "apt-get", "update"] in first.calls
    assert second.calls == []


# --- which names this release's archive really has ----------------------------------

_POLICY = (
    "libasound2t64:\n  Installed: 1.2.11-1\n  Candidate: 1.2.11-1build2\n  Version table:\n"
    " *** 1.2.11-1 500\n        500 http://archive.example/ubuntu noble/main amd64 Packages\n"
    "libasound2:\n  Installed: (none)\n  Candidate: (none)\n  Version table:\n"
    "libcups2:amd64:\n  Installed: (none)\n  Candidate: 2.4.7-1\n"
)


def test_apt_candidates_are_the_names_with_a_real_candidate_version() -> None:
    ex = FakeExecutor(scripts={"apt-cache": Result(0, stdout=_POLICY)})
    ctx = Ctx(os=UBUNTU, ex=ex)
    found = pkg.apt_candidates(ctx, "libasound2t64", "libasound2", "libcups2", "libgone")
    assert found == {"libasound2t64", "libcups2"}  # virtual and unknown names are not
    # asked by root (the system PATH under a demoting executor), never of an account
    assert ex.calls == [
        ["sudo", "apt-cache", "policy", "libasound2t64", "libasound2", "libcups2", "libgone"]
    ]


def test_apt_candidates_reports_a_failed_query() -> None:
    ex = FakeExecutor(scripts={"apt-cache": Result(100)})
    with pytest.raises(InstallError, match="apt-cache policy"):
        pkg.apt_candidates(Ctx(os=UBUNTU, ex=ex), "libasound2")


# ---------------------------------------------------------------------------
# DEVBOOST_KEEP_SERVICES: apt installs that never restart what is running
# ---------------------------------------------------------------------------

_KEPT_INSTALL = [
    "sudo", "env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_SUSPEND=1",
    "NEEDRESTART_MODE=l", "apt-get", "install", "-y", "--no-remove",
]
_SIMULATE = ["sudo", *APT_SIM]


def test_apt_install_without_the_switch_is_what_it_always_was() -> None:
    ex = Scripted()
    pkg.install(Ctx(os=UBUNTU, ex=ex), "git")
    assert ex.calls == [
        ["sudo", "mkdir", "-p", "/etc/needrestart/conf.d"],
        ["sudo", "tee", "/etc/needrestart/conf.d/99-devboost.conf"],
        ["sudo", "apt-get", "install", "-y", "git"],
    ]
    assert ex.envs[-1] == {"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"}


def test_apt_install_keeping_services_writes_no_drop_in_and_suspends_the_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The variables are arguments of `env`: sudo's env_reset drops a process variable.
    The simulation comes first; the install itself may remove nothing."""
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(answers={APT_SIM: apt_sim(new=["git", "curl", "liberror-perl"])})
    pkg.install(Ctx(os=UBUNTU, ex=ex), "git", "curl")
    assert ex.calls == [[*_SIMULATE, "git", "curl"], [*_KEPT_INSTALL, "git", "curl"]]


@pytest.mark.parametrize(
    ("sim", "reason"),
    [
        (apt_sim(new=["docker-ce"], upgraded=["libseccomp2", "iptables"]),
         "would upgrade: libseccomp2, iptables"),
        (apt_sim(new=["containerd.io"], removed=["runc"]), "would remove: runc"),
        (apt_sim(new=["a"], upgraded=["b"], removed=["c:i386"]),
         "would upgrade: b and would remove: c:i386"),
    ],
)
def test_a_keep_mode_apt_install_that_would_touch_an_installed_package_is_not_run(
    monkeypatch: pytest.MonkeyPatch, sim: Result, reason: str
) -> None:
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(answers={APT_SIM: sim})
    with pytest.raises(pkg.WouldChangeInstalled) as err:
        pkg.install(Ctx(os=UBUNTU, ex=ex), "docker-ce")
    assert err.value.reason == reason
    assert "nothing was installed" in str(err.value)
    assert ex.calls == [[*_SIMULATE, "docker-ce"]]


@pytest.mark.parametrize(
    "stdout",
    [
        "",  # a fake, or an apt that prints nothing
        "Inst git (1:2.43 Ubuntu:24.04/noble [arm64])\n",  # no totals to check against
        "0 upgraded, 2 newly installed, 0 to remove and 0 not upgraded.\n"
        "Inst git (1:2.43 Ubuntu:24.04/noble [arm64])\n",  # the lines do not add up
        "0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n"
        "Inst git 1:2.43\n",  # not the form apt's source prints
        "0 aktualisiert, 1 neu installiert, 0 zu entfernen und 0 nicht aktualisiert.\n"
        "Inst git (1:2.43 Ubuntu:24.04/noble [arm64])\n",  # not the C locale
    ],
)
def test_a_simulation_that_cannot_be_read_installs_nothing(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(answers={APT_SIM: Result(0, stdout=stdout)})
    with pytest.raises(pkg.WouldChangeInstalled, match="cannot read"):
        pkg.install(Ctx(os=UBUNTU, ex=ex), "git")
    assert ex.calls == [[*_SIMULATE, "git"]]


def test_the_simulation_parser_reads_what_apts_source_prints() -> None:
    out = (
        "2 upgraded, 1 newly installed, 1 reinstalled, 1 downgraded, 2 to remove and 0 not"
        " upgraded.\n"
        "Remv runc [1.1.12-0ubuntu3]\n"
        "Purg old-thing:i386 [2.0]\n"
        "Inst libc6 [2.39-0ubuntu8] (2.39-0ubuntu8.4 Ubuntu:24.04/noble-updates [arm64])"
        " [libc-bin:arm64 ]\n"  # brackets after the parenthesis: broken packages
        "Inst iptables [1.8.10-3] (1.8.10-3ubuntu2 Ubuntu:24.04/noble [arm64]) []\n"
        "Inst tzdata [2024a] (2024a Ubuntu:24.04/noble [all])\n"
        "Inst newer [3.0] (2.0 Ubuntu:24.04/noble [arm64])\n"
        "Inst docker-ce (5:27.0.3-1~ubuntu.24.04~noble Docker CE:noble [arm64])\n"
        "Conf docker-ce (5:27.0.3-1~ubuntu.24.04~noble Docker CE:noble [arm64])\n"
    )
    assert pkg.apt_simulated(out) == (
        ["libc6", "iptables", "tzdata", "newer"], ["runc", "old-thing:i386"], 1, [],
    )
    newer_apt = (
        "Summary:\n  Upgrading: 0, Installing: 1, Removing: 0, Not Upgrading: 4\n"
        "Inst git (1:2.47 Debian:13/trixie [arm64])\n"
    )
    assert pkg.apt_simulated(newer_apt) == ([], [], 1, [])


# apt's own expectations of `aptget install … -s`, verbatim from its test suite
# (test/integration/test-bug-612099-multiarch-conflicts and test-multiarch-foreign).
_APT_UPGRADES = """Reading package lists...
Building dependency tree...
Reading state information...
Selected version '1.0' (stable [i386]) for 'foobar'
The following NEW packages will be installed:
  foobar
The following packages will be upgraded:
  libc6
1 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.
Inst libc6 [1.0] (2.0 testing [all])
Inst foobar (1.0 stable [i386])
Conf libc6 (2.0 testing [all])
Conf foobar (1.0 stable [i386])
"""
_APT_REMOVES = """Reading package lists...
Building dependency tree...
Reading state information...
The following additional packages will be installed:
  libc6:amd64
The following packages will be REMOVED:
  libc6
The following NEW packages will be installed:
  foobar:amd64 libc6:amd64
0 upgraded, 2 newly installed, 1 to remove and 0 not upgraded.
Remv libc6 [1.0]
Inst libc6:amd64 (1.0 stable [amd64])
Inst foobar:amd64 (1.0 stable [amd64])
Conf libc6:amd64 (1.0 stable [amd64])
Conf foobar:amd64 (1.0 stable [amd64])
"""
_APT_ADDS = """Reading package lists...
Building dependency tree...
Reading state information...
The following NEW packages will be installed:
  foobar
0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.
Inst foobar (1.0 stable [i386])
Conf foobar (1.0 stable [i386])
"""


def test_the_simulation_parser_reads_apts_own_expected_output() -> None:
    assert pkg.apt_simulated(_APT_UPGRADES) == (["libc6"], [], 1, [])
    assert pkg.apt_simulated(_APT_REMOVES) == ([], ["libc6"], 2, [])
    assert pkg.apt_simulated(_APT_ADDS) == ([], [], 1, [])


def test_a_keep_mode_apt_install_with_nothing_to_install_runs_no_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(answers={APT_SIM: apt_sim()})
    pkg.install(Ctx(os=UBUNTU, ex=ex), "git")
    assert ex.calls == [[*_SIMULATE, "git"]]


def test_a_failed_simulation_is_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(answers={APT_SIM: Result(100)})  # e.g. "Unable to locate package"
    with pytest.raises(InstallError) as err:
        pkg.install(Ctx(os=UBUNTU, ex=ex), "nope")
    assert (err.value.command, err.value.code) == ("apt-get install -s nope", 100)
    assert ex.calls == [[*_SIMULATE, "nope"]]


def test_a_failed_apt_install_keeping_services_names_the_apt_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(answers={
        APT_SIM: apt_sim(new=["git"]), ("env", "DEBIAN_FRONTEND=noninteractive"): Result(100),
    })
    with pytest.raises(InstallError) as err:
        pkg.install(Ctx(os=UBUNTU, ex=ex), "git")
    assert (err.value.command, err.value.code) == ("apt-get install -y git", 100)


def test_a_refused_keep_mode_install_takes_back_the_source_it_added(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    repo = AptRepo(
        list_line="deb https://example.com/apt stable main", key_url="https://example.com/key"
    )
    ex = Scripted(answers={APT_SIM: apt_sim(new=["x"], removed=["runc"])})
    with pytest.raises(pkg.WouldChangeInstalled):
        pkg.install(Ctx(os=UBUNTU, ex=ex), "x", source=OsMap(debian=repo))
    assert ex.calls[-1] == [
        "sudo", "rm", "-f", "/etc/apt/keyrings/example-com.gpg",
        "/etc/apt/sources.list.d/example-com.list",
    ]


def test_needrestart_auto_restart_left_reads_the_drop_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "99-devboost.conf"
    monkeypatch.setattr(pkg, "_NEEDRESTART_CONF", str(conf))
    assert pkg.needrestart_auto_restart_left() is False
    conf.write_text("$nrconf{restart} = 'a';\n", encoding="utf-8")
    assert pkg.needrestart_auto_restart_left() is True


def test_keep_mode_pacman_asks_for_absent_targets_only_and_not_through_the_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--needed` would still upgrade an installed target that is out of date; the
    omarchy helper is found on PATH and calls sudo itself."""
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(
        present={"omarchy-pkg-add"},
        answers={("pacman", "-Q"): Result(1), ("pacman", "-Q", "docker-buildx"): Result(0)},
    )
    pkg.install(Ctx(os=OMARCHY, ex=ex), "docker", "docker-buildx")
    assert ex.calls == [
        ["pacman", "-Q", "docker"], ["pacman", "-Q", "docker-buildx"],
        ["sudo", "pacman", "-S", "--needed", "--noconfirm", "docker"],
    ]


def test_keeping_services_holds_for_the_block_only(monkeypatch: pytest.MonkeyPatch) -> None:
    assert pkg.keep_services() is False
    with pkg.keeping_services():
        assert pkg.keep_services() is True
        ex = Scripted(answers={APT_SIM: apt_sim(new=["git"])})
        pkg.install(Ctx(os=UBUNTU, ex=ex), "git")
        assert ex.calls == [[*_SIMULATE, "git"], [*_KEPT_INSTALL, "git"]]
    assert pkg.keep_services() is False
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")  # set by the caller: left as it was
    with pkg.keeping_services():
        pass
    assert pkg.keep_services() is True


# ---------------------------------------------------------------------------
# add_repo: a source whose index cannot be read is not left behind
# ---------------------------------------------------------------------------

_BAD_REPO = AptRepo(
    list_line="deb https://download.example.com/linux/ubuntu bookworm stable",
    key_url="https://download.example.com/linux/ubuntu/gpg",
)
_BAD_LIST = "/etc/apt/sources.list.d/download-example-com.list"
_BAD_KEY = "/etc/apt/keyrings/download-example-com.gpg"


def test_apt_add_repo_removes_what_it_created_when_the_update_fails() -> None:
    ex = FakeExecutor(scripts={"apt-get": Result(100)})
    with pytest.raises(InstallError) as err:
        pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), _BAD_REPO)
    assert err.value.command == "apt-get update"
    assert ex.calls[-2:] == [
        ["sudo", "apt-get", "update"], ["sudo", "rm", "-f", _BAD_KEY, _BAD_LIST],
    ]


def test_apt_add_repo_keeps_files_that_were_there_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed update has many causes (the network, another source): a list and key
    that were on the machine before this call are the owner's working setup."""
    monkeypatch.setattr("pathlib.Path.exists", lambda self: True)
    ex = FakeExecutor(scripts={"apt-get": Result(100)})
    with pytest.raises(InstallError):
        pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), _BAD_REPO)
    assert ex.calls[-1] == ["sudo", "apt-get", "update"]


# ---------------------------------------------------------------------------
# Final review: an armored key needs no gpg; a half-configured package; pacman's 404
# ---------------------------------------------------------------------------

_ASC_REPO = AptRepo(
    list_line="deb [signed-by=/etc/apt/keyrings/example-com.asc] https://example.com/apt s main",
    key_url="https://example.com/gpg",
)


def test_a_keyrings_directory_that_is_there_is_not_given_a_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`install -m 0755 -d` sets the mode of a directory that exists: its owner's."""
    monkeypatch.setattr(pkg, "_keyrings_there", lambda: True)
    ex = FakeExecutor()
    pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), _ASC_REPO)
    assert not [c for c in ex.calls if "install" in c]
    assert ex.calls[0][:2] == ["sudo", "curl"]


def test_a_source_that_names_an_armored_key_fetches_it_as_it_is_without_gpg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pkg, "_keyrings_there", lambda: False)  # whatever this machine has
    ex = FakeExecutor()
    pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), _ASC_REPO)
    assert ex.calls == [
        ["sudo", "install", "-m", "0755", "-d", "/etc/apt/keyrings"],
        ["sudo", "curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o",
         "/etc/apt/keyrings/example-com.asc", "https://example.com/gpg"],
        ["sudo", "chmod", "a+r", "/etc/apt/keyrings/example-com.asc"],
        ["sudo", "tee", "/etc/apt/sources.list.d/example-com.list"],
        ["sudo", "apt-get", "update"],
    ]
    assert pkg.Apt().repo_files_absent(_ASC_REPO) == [
        "/etc/apt/keyrings/example-com.asc", "/etc/apt/sources.list.d/example-com.list",
    ]


def test_keep_mode_leaves_a_source_that_is_already_there_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What an earlier `devboost install` wrote (a .gpg key and its list) is not written
    again by `devboost runner`."""
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    monkeypatch.setattr("pathlib.Path.exists", lambda self: str(self).endswith(".list"))
    ex = FakeExecutor()
    pkg.manager_for(UBUNTU).add_repo(Ctx(os=UBUNTU, ex=ex), _ASC_REPO)
    assert ex.calls == [["sudo", "apt-get", "update"]]


def test_dockers_source_names_the_armored_key_only_in_keep_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from devboost.modules.docker import _docker_apt_source

    ctx = Ctx(os=UBUNTU, ex=FakeExecutor())
    line = _docker_apt_source(ctx).get(UBUNTU).list_line  # type: ignore[union-attr]
    assert "signed-by=/etc/apt/keyrings/download-docker-com.gpg]" in line  # devboost install
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    line = _docker_apt_source(ctx).get(UBUNTU).list_line  # type: ignore[union-attr]
    assert "signed-by=/etc/apt/keyrings/download-docker-com.asc]" in line


_HALF = (
    "1 not fully installed or removed.\n"
    "0 upgraded, 1 newly installed, 0 to remove and 2 not upgraded.\n"
    "Inst git (1:2.43 Ubuntu:24.04/noble [arm64])\n"
    "Conf nginx-core (1.24.0-2ubuntu7 Ubuntu:24.04/noble [arm64])\n"
    "Conf git (1:2.43 Ubuntu:24.04/noble [arm64])\n"
)


def test_the_simulation_names_a_package_it_would_only_configure() -> None:
    """Left half-configured by an earlier install: the real run would configure it,
    which can start its service."""
    assert pkg.apt_simulated(_HALF) == ([], [], 1, ["nginx-core"])


def test_a_keep_mode_install_that_would_configure_a_half_installed_package_is_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    ex = Scripted(answers={APT_SIM: Result(0, stdout=_HALF)})
    with pytest.raises(pkg.WouldChangeInstalled) as err:
        pkg.install(Ctx(os=UBUNTU, ex=ex), "git")
    assert err.value.reason == (
        "would configure: nginx-core (installed, but left unconfigured by an earlier "
        "install)"
    )
    assert not any("--no-remove" in c for c in ex.calls)


def test_a_half_configured_package_is_not_a_reason_when_no_install_would_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything asked for is there: no real apt run follows, so nothing is configured."""
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "1")
    sim = (
        "0 upgraded, 0 newly installed, 0 to remove and 2 not upgraded.\n"
        "Conf nginx-core (1.24.0-2ubuntu7 Ubuntu:24.04/noble [arm64])\n"
    )
    ex = Scripted(answers={APT_SIM: Result(0, stdout=sim)})
    pkg.install(Ctx(os=UBUNTU, ex=ex), "git")
    assert not any("--no-remove" in c for c in ex.calls)


def test_a_failed_pacman_install_names_the_stale_database_and_the_owners_step() -> None:
    ex = FakeExecutor(scripts={"pacman": Result(1, stderr="error: failed retrieving file (404)")})
    with pytest.raises(InstallError) as err:
        pkg.install(Ctx(os=ARCH, ex=ex), "git")
    text = str(err.value)
    assert "404" in text and "`sudo pacman -Syu`" in text
    assert "upgrades the whole system" in text and "never runs it" in text
    assert not any("-Sy" in arg for c in ex.calls for arg in c)
