from __future__ import annotations

import os
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from devboost.core.errors import InstallError, UnsupportedOS
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.media.catalog import nix_installer_pin
from devboost.model import Ctx
from devboost.runnerhost import Step, nix
from tests.scripted import Scripted

FEDORA = OsInfo(distro="fedora", family="fedora", arch="x86_64", headless=True)
SOCKET = "var/nix/daemon-socket/socket"
TMP = "/tmp/tmp.devboost"
BINARY = f"{TMP}/nix-installer"
INSTALL = ["env", "DETSYS_IDS_TELEMETRY=disabled", BINARY, "install", "linux", "--no-confirm"]
ENABLE = "sudo systemctl enable --now"


def _bind(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real socket at the daemon's path. Bound by a relative name: macOS caps a socket
    path at about 104 bytes and a pytest tmp path is longer."""
    target = root / SOCKET
    target.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(target.parent)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(target.name)


@dataclass
class Machine(Scripted):
    """A machine with no Nix. ``installs`` says whether the installer leaves a daemon;
    ``leaves`` are the files under /nix a failed installer leaves behind."""

    root: Path = Path("unset")
    monkeypatch: pytest.MonkeyPatch | None = None
    installs: bool = True
    leaves: tuple[str, ...] = ()
    whiches: list[str] = field(default_factory=list)
    stdins: list[str | None] = field(default_factory=list)

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        res = super().run(argv, **kw)
        self.stdins.append(kw.get("stdin"))
        if argv[0] == "env":
            for name in self.leaves:
                self.root.mkdir(exist_ok=True)
                (self.root / name).write_text("")
            if self.installs and self.monkeypatch is not None:
                _bind(self.root, self.monkeypatch)
        return res

    def which(self, cmd: str) -> bool:
        self.whiches.append(cmd)
        return False


def _machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: object) -> Machine:
    for name in [n for n in os.environ if n.startswith("NIX_INSTALLER")]:
        monkeypatch.delenv(name)
    answers: Mapping[tuple[str, ...], Result] = {("mktemp", "-d"): Result(0, stdout=TMP + "\n")}
    return Machine(
        answers=dict(answers), root=tmp_path / "nix", monkeypatch=monkeypatch, **kw  # type: ignore[arg-type]
    )


def _ensure(
    ex: Machine, tmp_path: Path, *, dry_run: bool = False, os_info: OsInfo = FEDORA,
    systemd: bool = True,
) -> Step:
    """`ensure` on a machine rooted at *tmp_path*; systemd is its init unless told not."""
    units = (tmp_path / "etc-systemd", tmp_path / "usr-lib-systemd")
    for d in units:
        d.mkdir(exist_ok=True)
    if systemd:
        (tmp_path / "run/systemd/system").mkdir(parents=True, exist_ok=True)
    return nix.ensure(
        Ctx(os=os_info, ex=ex, dry_run=dry_run),
        nix_root=tmp_path / "nix", unit_dirs=units, fs_root=tmp_path,
    )


def _put(tmp_path: Path, rel: str) -> None:
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_text("")


def test_the_production_paths() -> None:
    assert nix.NIX_ROOT == Path("/nix")
    assert nix.ETC_NIX == Path("/etc/nix")
    assert nix.FS_ROOT == Path("/")
    assert [str(d) for d in nix.UNIT_DIRS] == [
        "/etc/systemd/system", "/run/systemd/system", "/usr/local/lib/systemd/system",
        "/usr/lib/systemd/system", "/lib/systemd/system",
    ]
    assert nix.SIGNS == (
        "usr/bin/nix", "usr/bin/nix-env", "usr/bin/nix-daemon", "usr/local/bin/nix",
        "usr/local/bin/determinate-nixd", "run/current-system/sw/bin/nix", "etc/nix",
        "etc/NIXOS",
    )
    assert nix.SYSTEMD_RUNNING == "run/systemd/system"


# --- presence: any one signal blocks the install ----------------------------------------


@pytest.mark.parametrize(
    "signal",
    [
        "nix/receipt.json",
        "nix/store/x",
        "nix/var/nix/profiles/x",  # the store is not mounted, the state is
        "nix/nix-installer",  # left by an installer run
        "etc-systemd/nix-daemon.service",
        "etc-systemd/nix-daemon.socket",
        "usr-lib-systemd/nix-daemon.service",
        "etc-systemd/determinate-nixd.service",
        "usr-lib-systemd/determinate-nixd.socket",
        "usr/bin/nix",  # Fedora's nix-core alone
        "usr/bin/nix-env",
        "usr/bin/nix-daemon",  # Debian's nix-bin alone: no unit
        "usr/local/bin/nix",
        "usr/local/bin/determinate-nixd",
        "run/current-system/sw/bin/nix",
        "etc/nix/nix.conf",
        "etc/NIXOS",
    ],
)
def test_one_presence_signal_alone_blocks_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signal: str
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, signal)

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.name, step.state) == ("nix", "needed")  # present, but no daemon socket
    assert _ensure(ex, tmp_path, dry_run=True) == step  # a dry run finds the same
    assert ex.calls == []


@pytest.mark.parametrize("kind", ["empty-dir", "dangling-link", "link-to-dir", "etc-nix-dir"])
def test_a_nix_root_or_config_dir_of_any_kind_blocks_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """An empty /nix may be a mount point whose volume is not mounted: left alone."""
    ex = _machine(tmp_path, monkeypatch)
    if kind == "empty-dir":
        (tmp_path / "nix").mkdir()
    elif kind == "dangling-link":
        (tmp_path / "nix").symlink_to(tmp_path / "gone")
    elif kind == "link-to-dir":
        (tmp_path / "elsewhere").mkdir()
        (tmp_path / "nix").symlink_to(tmp_path / "elsewhere")
    else:
        (tmp_path / "etc/nix").mkdir(parents=True)

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", "")


def test_a_unit_that_is_a_dangling_link_still_means_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The installer links its units out of /nix; a link whose target is gone is still Nix."""
    ex = _machine(tmp_path, monkeypatch)
    (tmp_path / "etc-systemd").mkdir()
    (tmp_path / "etc-systemd/nix-daemon.service").symlink_to(tmp_path / "nix/gone.service")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert step.state == "needed"
    assert step.fix == f"{ENABLE} nix-daemon.service"


@pytest.mark.parametrize(
    ("units", "fix"),
    [
        (["nix-daemon.service"], f"{ENABLE} nix-daemon.service"),
        (["nix-daemon.service", "nix-daemon.socket"], f"{ENABLE} nix-daemon.socket"),
        (
            ["nix-daemon.socket", "determinate-nixd.socket", "determinate-nixd.service"],
            f"{ENABLE} determinate-nixd.socket nix-daemon.socket",
        ),
        (["determinate-nixd.service"], f"{ENABLE} determinate-nixd.service"),
    ],
)
def test_units_without_a_socket_name_the_units_that_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, units: list[str], fix: str
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    for unit in units:
        _put(tmp_path, f"usr-lib-systemd/{unit}")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", fix)


@pytest.mark.parametrize("masked", ["nix-daemon.socket", "nix-daemon.service"])
def test_a_masked_unit_is_said_to_be_masked_and_gets_no_enable_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, masked: str
) -> None:
    """Enabling the socket cannot bring up a daemon whose service is masked."""
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "usr-lib-systemd/nix-daemon.socket")
    _put(tmp_path, "usr-lib-systemd/nix-daemon.service")
    (tmp_path / "etc-systemd").mkdir()
    (tmp_path / "etc-systemd" / masked).symlink_to("/dev/null")  # /etc wins

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", "")
    assert f"{masked} is masked" in step.detail


@pytest.mark.parametrize(
    ("os_info", "fix"),
    [
        (FEDORA, f"sudo dnf install nix-daemon && {ENABLE} nix-daemon.socket"),
        (
            OsInfo(distro="ubuntu", family="debian", arch="x86_64", headless=True),
            f"sudo apt-get install nix-setup-systemd && {ENABLE} nix-daemon.socket",
        ),
        (OsInfo(distro="arch", family="arch", arch="x86_64", headless=True), ""),
    ],
)
def test_a_packaged_nix_without_its_unit_names_the_package_that_ships_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, os_info: OsInfo, fix: str
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "usr/bin/nix")

    step = _ensure(ex, tmp_path, os_info=os_info)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", fix)


def test_a_nix_outside_the_package_paths_gets_no_package_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "usr/local/bin/nix")

    assert _ensure(ex, tmp_path).fix == ""


def test_daemon_socket_alone_is_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _bind(tmp_path / "nix", monkeypatch)

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.name, step.state, step.fix) == ("nix", "ready", "")
    assert "Determinate" not in step.detail
    assert _ensure(ex, tmp_path, dry_run=True) == step
    assert _ensure(ex, tmp_path, systemd=False) == step  # found, so nothing else is asked
    assert ex.calls == []


@pytest.mark.parametrize("mark", ["usr/local/bin/determinate-nixd", "nix/receipt.json"])
def test_a_ready_determinate_install_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mark: str
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _bind(tmp_path / "nix", monkeypatch)
    _put(tmp_path, mark)

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert step.state == "ready" and step.detail.startswith("Determinate Nix")


def test_a_plain_file_at_the_socket_path_is_not_a_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`runners add` tests the socket with `[ -S … ]`; a file there is not ready."""
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, f"nix/{SOCKET}")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert step.state == "needed"


def test_a_dangling_link_at_the_socket_path_is_not_a_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    (tmp_path / "nix" / SOCKET).parent.mkdir(parents=True)
    (tmp_path / "nix" / SOCKET).symlink_to(tmp_path / "gone")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert step.state == "needed"


def test_nix_off_path_with_a_store_never_runs_the_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under sudo's secure_path `nix` is not found; the store says it is there."""
    monkeypatch.setenv("PATH", "")
    ex = _machine(tmp_path, monkeypatch)
    (tmp_path / "nix/store").mkdir(parents=True)

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert ex.whiches == []  # PATH is never asked
    assert step.state == "needed"
    assert step.fix == ""  # single-user: no one command turns it multi-user
    assert "single-user" in step.detail


def test_an_install_that_did_not_finish_names_its_uninstaller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "nix/nix-installer")
    _put(tmp_path, "nix/receipt.json")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []  # the uninstaller is the owner's to run
    assert step.state == "needed"
    assert "did not finish" in step.detail
    assert step.fix == f"sudo {tmp_path}/nix/nix-installer uninstall"


# --- absent: install --------------------------------------------------------------------


def test_absent_runs_the_pinned_verified_binary_with_the_exact_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    pin = nix_installer_pin()
    url = (
        "https://github.com/DeterminateSystems/nix-installer/releases/download/"
        f"v{pin.version}/nix-installer-x86_64-linux"
    )

    step = _ensure(ex, tmp_path)

    assert ex.calls == [
        ["mktemp", "-d"],
        ["curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", BINARY, url],
        ["sha256sum", "-c", "-"],
        ["chmod", "700", BINARY],
        INSTALL,
        ["rm", "-rf", TMP],
    ]
    assert ex.stdins[2] == f"{pin.sha256['x86_64']}  {BINARY}\n"
    assert ex.whiches == []
    assert (step.name, step.state) == ("nix", "installed")
    assert step.detail.startswith("Determinate Nix")


def test_arm64_gets_its_own_binary_and_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    arm = OsInfo(distro="debian", family="debian", arch="aarch64", headless=True)

    _ensure(ex, tmp_path, os_info=arm)

    assert ex.calls[1][-1].endswith("/nix-installer-aarch64-linux")
    assert ex.stdins[2] == f"{nix_installer_pin().sha256['aarch64']}  {BINARY}\n"


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_architecture_with_no_pinned_binary_downloads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    riscv = OsInfo(distro="fedora", family="fedora", arch="riscv64", headless=True)

    with pytest.raises(UnsupportedOS, match="riscv64"):
        _ensure(ex, tmp_path, os_info=riscv, dry_run=dry_run)

    assert ex.calls == []


def test_a_digest_mismatch_never_runs_the_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch, installs=False)
    ex.answers[("sha256sum",)] = Result(1)

    with pytest.raises(InstallError, match="sha256sum"):
        _ensure(ex, tmp_path)

    assert ex.calls[-2:] == [["sha256sum", "-c", "-"], ["rm", "-rf", TMP]]


def test_the_installer_does_not_inherit_the_callers_installer_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    monkeypatch.setenv("NIX_INSTALLER_NIX_PACKAGE_URL", "https://example.invalid/nix.tar")
    monkeypatch.setenv("NIX_INSTALLER_FORCE", "1")

    _ensure(ex, tmp_path)

    assert ex.calls[4] == [
        "env", "-u", "NIX_INSTALLER_FORCE", "-u", "NIX_INSTALLER_NIX_PACKAGE_URL", *INSTALL[1:],
    ]


def test_without_systemd_as_init_nothing_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)

    for dry_run in (False, True):
        step = _ensure(ex, tmp_path, systemd=False, dry_run=dry_run)
        assert (step.state, step.fix) == ("needed", "")
        assert step.detail == (
            "multi-user Nix needs systemd, which is not running on this machine"
        )
    assert ex.calls == []


def test_installer_that_leaves_no_daemon_socket_fails_naming_the_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch, installs=False, leaves=("nix-installer",))

    with pytest.raises(InstallError) as caught:
        _ensure(ex, tmp_path)

    assert caught.value.command == " ".join(INSTALL)
    message = str(caught.value)
    assert "no daemon socket" in message
    assert f"sudo {tmp_path}/nix/nix-installer uninstall" in message
    assert ex.calls[-1] == ["rm", "-rf", TMP]


def test_installer_that_exits_non_zero_fails_with_the_remedy_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(
        tmp_path, monkeypatch, installs=False, leaves=("nix-installer", "receipt.json")
    )
    ex.answers[("env",)] = Result(3, stderr="info: planning\nerror: \x1b[31mgroup nixbld exists\n")

    with pytest.raises(InstallError) as caught:
        _ensure(ex, tmp_path)

    assert "group nixbld exists" in str(caught.value)  # its output is captured: quote it
    assert "\x1b" not in str(caught.value)

    assert (caught.value.command, caught.value.code) == (" ".join(INSTALL), 3)
    assert f"sudo {tmp_path}/nix/nix-installer uninstall" in str(caught.value)
    assert "run this again" in str(caught.value)
    assert ex.calls[-1] == ["rm", "-rf", TMP]  # the temp dir goes after a failure too

    ex.calls.clear()
    step = _ensure(ex, tmp_path)  # the next run reports it and runs nothing
    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", f"sudo {tmp_path}/nix/nix-installer uninstall")


def test_installer_that_fails_before_it_leaves_an_uninstaller_names_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch, installs=False)
    ex.answers[("env",)] = Result(1)

    with pytest.raises(InstallError) as caught:
        _ensure(ex, tmp_path)

    assert "nix-installer uninstall" not in str(caught.value)
    assert "nothing to uninstall" in str(caught.value)


def test_dry_run_on_a_machine_without_nix_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)

    step = _ensure(ex, tmp_path, dry_run=True)

    assert ex.calls == []
    assert (step.name, step.state) == ("nix", "would-install")
    assert "Determinate Nix" in step.detail


def test_second_run_after_an_install_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _ensure(ex, tmp_path)
    ex.calls.clear()

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert step.state == "ready"


# --- trusted_problem --------------------------------------------------------------------


def _trusted(etc: Path, groups: Sequence[str] = ("runner",)) -> str | None:
    ex = Scripted()
    problem = nix.trusted_problem(Ctx(os=FEDORA, ex=ex), "runner", groups, etc_nix=etc)
    assert ex.calls == []  # it only reads
    return problem


def test_no_config_or_nothing_listed_is_no_problem(tmp_path: Path) -> None:
    assert _trusted(tmp_path) is None
    (tmp_path / "nix.conf").write_text(
        "# trusted-users = runner\n"
        "experimental-features = nix-command flakes\n"
        "trusted-users = root admin  # not runner\n"
        "trusted-substituters = runner\n"
    )
    assert _trusted(tmp_path) is None


@pytest.mark.parametrize(
    "line",
    [
        "trusted-users = root runner",
        "trusted-users=runner",
        "extra-trusted-users = runner",
        "trusted-users = root @docker",
        "extra-trusted-users = @wheel @docker",
        "trusted-users = *",
    ],
)
def test_account_group_or_star_listed_is_a_problem(tmp_path: Path, line: str) -> None:
    conf = tmp_path / "nix.conf"
    conf.write_text(f"max-jobs = auto\n{line}\n")
    before = conf.read_text()

    problem = _trusted(tmp_path, groups=("runner", "docker"))

    assert problem is not None and str(conf) in problem and "runner" in problem
    assert conf.read_text() == before


def test_a_group_the_account_is_not_in_is_no_problem(tmp_path: Path) -> None:
    (tmp_path / "nix.conf").write_text("trusted-users = root @wheel\n")
    assert _trusted(tmp_path, groups=("runner", "docker")) is None


def test_custom_conf_is_read_even_when_nothing_includes_it(tmp_path: Path) -> None:
    (tmp_path / "nix.conf").write_text("max-jobs = auto\n")
    custom = tmp_path / "nix.custom.conf"
    custom.write_text("extra-trusted-users = runner\n")

    problem = _trusted(tmp_path)

    assert problem is not None and str(custom) in problem


@pytest.mark.parametrize("keyword", ["include", "!include"])
def test_included_files_are_followed_relative_and_absolute(tmp_path: Path, keyword: str) -> None:
    sub = tmp_path / "conf.d"
    sub.mkdir()
    deep = tmp_path / "elsewhere.conf"
    deep.write_text("trusted-users = *\n")
    (sub / "more.conf").write_text(f"{keyword} {deep}\n")
    (tmp_path / "nix.conf").write_text(f"{keyword} conf.d/more.conf\n")

    problem = _trusted(tmp_path)

    assert problem is not None and str(deep) in problem


def test_missing_include_and_include_cycle_are_survived(tmp_path: Path) -> None:
    (tmp_path / "nix.conf").write_text(
        "!include not-there.conf\ninclude nix.custom.conf\ntrusted-users = root\n"
    )
    (tmp_path / "nix.custom.conf").write_text("include nix.conf\n")
    assert _trusted(tmp_path) is None

    (tmp_path / "nix.custom.conf").write_text("include nix.conf\nextra-trusted-users = runner\n")
    assert _trusted(tmp_path) is not None


def test_a_listing_counts_even_when_a_later_line_overrides_it(tmp_path: Path) -> None:
    (tmp_path / "nix.conf").write_text("trusted-users = runner\ntrusted-users = root\n")
    assert _trusted(tmp_path) is not None


def test_an_include_cycle_through_another_spelling_of_the_path_ends(tmp_path: Path) -> None:
    etc = tmp_path / "nix"
    etc.mkdir()
    (etc / "nix.conf").write_text("include ../nix/nix.conf\ntrusted-users = root\n")
    assert _trusted(etc) is None


def test_an_include_that_is_not_a_regular_file_is_not_read(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")  # reading it would block for ever
    (tmp_path / "conf.d").mkdir()
    (tmp_path / "nix.conf").write_text("include pipe\ninclude conf.d\ntrusted-users = root\n")
    assert _trusted(tmp_path) is None


def test_a_config_file_over_the_size_cap_is_reported_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nix, "MAX_CONF_BYTES", 64)
    conf = tmp_path / "nix.conf"
    conf.write_text("max-jobs = auto\n")
    assert _trusted(tmp_path) is None
    conf.write_text("# " + "x" * 100 + "\ntrusted-users = runner\n")

    problem = _trusted(tmp_path)

    assert problem is not None and str(conf) in problem and "too large" in problem
