from __future__ import annotations

import errno
import json
import os
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from devboost.core.errors import InstallError, UnsupportedOS
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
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
UNIT = "[Unit]\n"


def _receipt(init: str = "Systemd", last: str = "Completed") -> str:
    """The installer's receipt (v3.24.5 `InstallPlan`): its planner's settings and one
    `state` per action. *last* is the state of the action that places the units."""
    return json.dumps({
        "version": "3.24.5",
        "actions": [
            {"action": {"action_name": "provision_nix"}, "state": "Completed"},
            {"action": {"action_name": "provision_selinux"}, "state": "Skipped"},
            {"action": {"action_name": "configure_init_service"}, "state": last},
        ],
        "planner": {
            "planner": "linux",
            "settings": {"modify_profile": True},
            "init": {"init": init, "start_daemon": True},
        },
    })


@dataclass
class Unscoped(FakeExecutor):
    """The executor `ensure` is handed. It must run nothing itself: root's commands go
    to the system-scoped one it hands out."""

    scoped: FakeExecutor = field(default_factory=FakeExecutor)

    def system_scoped(self) -> FakeExecutor:
        return self.scoped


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
    ``leaves`` are the files (path under the filesystem root -> text) an installer run
    leaves behind; ``interrupted`` is Ctrl-C while the installer runs."""

    root: Path = Path("unset")
    monkeypatch: pytest.MonkeyPatch | None = None
    installs: bool = True
    leaves: Mapping[str, str] = field(default_factory=dict)
    interrupted: bool = False
    whiches: list[str] = field(default_factory=list)
    stdins: list[str | None] = field(default_factory=list)

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        res = super().run(argv, **kw)
        self.stdins.append(kw.get("stdin"))
        if argv[0] == "env":
            for name, text in self.leaves.items():
                _put(self.root.parent, name, text)
            if self.interrupted:
                raise KeyboardInterrupt
            if self.installs and self.monkeypatch is not None:
                _bind(self.root, self.monkeypatch)
        return res

    def which(self, cmd: str) -> bool:
        self.whiches.append(cmd)
        return False


def _machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: object) -> Machine:
    for name in [n for n in os.environ if n.startswith("NIX_INSTALLER")]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(os, "geteuid", lambda: 0)  # the install path is root's
    monkeypatch.setattr(nix, "RECEIPT_OWNER", os.getuid())  # a test's files are not root's
    answers: Mapping[tuple[str, ...], Result] = {("mktemp", "-d"): Result(0, stdout=TMP + "\n")}
    return Machine(
        answers=dict(answers), root=tmp_path / "nix", monkeypatch=monkeypatch, **kw  # type: ignore[arg-type]
    )


def _ensure(
    ex: Machine, tmp_path: Path, *, dry_run: bool = False, os_info: OsInfo = FEDORA,
    systemd: bool = True, sudo: bool = False,
) -> Step:
    """`ensure` on a machine rooted at *tmp_path*; systemd is its init unless told not."""
    units = (tmp_path / "etc-systemd", tmp_path / "usr-lib-systemd")
    for d in units:
        d.mkdir(exist_ok=True)
    if systemd:
        (tmp_path / "run/systemd/system").mkdir(parents=True, exist_ok=True)
    outer = Unscoped(scoped=ex)
    try:
        return nix.ensure(
            Ctx(os=os_info, ex=outer, dry_run=dry_run),
            nix_root=tmp_path / "nix", unit_dirs=units, fs_root=tmp_path, sudo=sudo,
        )
    finally:
        assert outer.calls == []  # mktemp and rm included: all on the system-scoped one


def _put(tmp_path: Path, rel: str, text: str | None = None) -> None:
    """A file under the machine's root; a unit file gets a body (an empty one is masked)."""
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    body = UNIT if rel.endswith((".service", ".socket")) else ""
    (tmp_path / rel).write_text(body if text is None else text)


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
    assert step.failed is False  # found and left alone: nothing was tried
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
    _put(tmp_path, "nix/receipt.json", _receipt(last="Progress"))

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
        [
            "curl", "--connect-timeout", "30", "--max-time", "600",
            "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", BINARY, url,
        ],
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
    """Every step is recorded as done and the units are placed: the install finished, so
    the first run and the next one both name the enable command, never the uninstaller."""
    ex = _machine(
        tmp_path, monkeypatch, installs=False,
        leaves={
            "nix/nix-installer": "x", "nix/receipt.json": _receipt(),
            "etc-systemd/nix-daemon.socket": UNIT,
        },
    )

    with pytest.raises(InstallError) as caught:
        _ensure(ex, tmp_path)

    assert caught.value.command == " ".join(INSTALL)
    message = str(caught.value)
    assert "no daemon socket" in message
    assert f"{ENABLE} nix-daemon.socket" in message
    assert "uninstall" not in message
    assert ex.calls[-1] == ["rm", "-rf", TMP]

    ex.calls.clear()
    step = _ensure(ex, tmp_path)
    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", f"{ENABLE} nix-daemon.socket")
    assert step.detail in message


def test_installer_that_exits_non_zero_fails_with_the_remedy_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(
        tmp_path, monkeypatch, installs=False,
        leaves={"nix/nix-installer": "x", "nix/receipt.json": _receipt(last="Progress")},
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
    assert step.detail in str(caught.value)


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


# --- re-review: scope, root, receipt, masks, errors ---------------------------------------


def test_a_caller_that_is_not_root_downloads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a user the installer would re-run itself through sudo from a user-owned dir."""
    ex = _machine(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    step = _ensure(ex, tmp_path)
    assert (step.state, step.fix) == ("needed", "")
    assert "root" in step.detail
    # A dry run needs no root: it says what the real run would do.
    assert _ensure(ex, tmp_path, dry_run=True).state == "would-install"
    assert ex.calls == []


def test_a_finished_daemonless_install_is_never_told_to_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--init none` (a container, WSL without systemd): a working root-only Nix."""
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "nix/nix-installer")
    _put(tmp_path, "nix/receipt.json", _receipt(init="None"))

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", "")
    assert "root-only Nix" in step.detail and "without a daemon" in step.detail
    assert "left as it is" in step.detail
    assert "uninstall" not in step.detail


def test_a_failed_install_that_wrote_its_units_says_uninstall_both_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt records the step that places the units as not completed: the units on
    disk do not turn the next run's answer into an enable command."""
    uninstall = f"sudo {tmp_path}/nix/nix-installer uninstall"
    ex = _machine(
        tmp_path, monkeypatch, installs=False,
        leaves={
            "nix/nix-installer": "x", "nix/receipt.json": _receipt(last="Progress"),
            "etc-systemd/nix-daemon.socket": UNIT, "etc-systemd/nix-daemon.service": UNIT,
        },
    )
    ex.answers[("env",)] = Result(1, stderr="error: systemctl enable failed")

    with pytest.raises(InstallError) as caught:
        _ensure(ex, tmp_path)
    ex.calls.clear()
    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert uninstall in str(caught.value) and ENABLE not in str(caught.value)
    assert (step.state, step.fix) == ("needed", uninstall)
    assert step.detail in str(caught.value)


@pytest.mark.parametrize(
    "text",
    [
        "", "not json", "[]", '{"actions": [], "planner": {}}',
        json.dumps({"actions": [{"state": "Done"}], "planner": {"init": {"init": "None"}}}),
        json.dumps({"actions": {"state": "Completed"}, "planner": {"init": {"init": "None"}}}),
        json.dumps({"actions": [], "planner": {"init": {"init": "Systemd"}}}),
        "[" * 100_000,
        None,  # a good receipt that is not root's
        "too-large",
        "link",
    ],
)
@pytest.mark.parametrize("units", [False, True])
def test_a_receipt_that_cannot_be_read_never_suggests_uninstalling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None, units: bool
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "nix/nix-installer")
    _put(tmp_path, "nix/receipt.json", _receipt(last="Progress") if text is None else text)
    if text is None:
        monkeypatch.setattr(nix, "RECEIPT_OWNER", os.getuid() + 1)
    elif text == "too-large":
        monkeypatch.setattr(nix, "MAX_RECEIPT_BYTES", 16)
        _put(tmp_path, "nix/receipt.json", _receipt(last="Progress"))
    elif text == "link":
        _put(tmp_path, "elsewhere.json", _receipt(last="Progress"))
        (tmp_path / "nix/receipt.json").unlink()
        (tmp_path / "nix/receipt.json").symlink_to(tmp_path / "elsewhere.json")
    if units:
        _put(tmp_path, "etc-systemd/nix-daemon.socket")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", "")
    assert "cannot be told" in step.detail
    assert "uninstall" not in step.detail
    assert (f"{ENABLE} nix-daemon.socket" in step.detail) is units


def test_a_finished_install_whose_units_are_gone_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "nix/nix-installer")
    _put(tmp_path, "nix/receipt.json", _receipt())

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", "")
    assert "finished" in step.detail and "uninstall" not in step.detail


def test_an_unfinished_install_without_its_uninstaller_names_no_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "nix/receipt.json", _receipt(last="Uncompleted"))

    step = _ensure(ex, tmp_path)

    assert (step.state, step.fix) == ("needed", "")
    assert "did not finish" in step.detail


@pytest.mark.parametrize(
    ("distro", "family"),
    [("rhel", "fedora"), ("centos", "fedora"), ("rocky", "fedora"), ("almalinux", "fedora")],
)
def test_a_fedora_relative_gets_no_fedora_package_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, distro: str, family: str
) -> None:
    """`nix-daemon` is a Fedora package; the others' repositories do not carry it."""
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "usr/bin/nix")

    step = _ensure(
        ex, tmp_path, os_info=OsInfo(distro=distro, family=family, arch="x86_64", headless=True)
    )

    assert (step.state, step.fix) == ("needed", "")
    assert f"{tmp_path}/usr/bin/nix comes with no daemon unit" in step.detail


@pytest.mark.parametrize("dangling", [False, True])
def test_a_usr_bin_nix_that_links_into_the_nix_root_is_not_a_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dangling: bool
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    if not dangling:
        _put(tmp_path, "nix/var/nix/profiles/default/bin/nix")
    (tmp_path / "usr/bin").mkdir(parents=True)
    (tmp_path / "usr/bin/nix").symlink_to(tmp_path / "nix/var/nix/profiles/default/bin/nix")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", "")
    assert "comes with no daemon unit" not in step.detail


@pytest.mark.parametrize("masked", ["nix-daemon.socket", "nix-daemon.service"])
def test_an_empty_unit_file_is_masked_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, masked: str
) -> None:
    """systemd.unit(5): an empty unit file masks like a link to /dev/null."""
    ex = _machine(tmp_path, monkeypatch)
    _put(tmp_path, "usr-lib-systemd/nix-daemon.socket")
    _put(tmp_path, "usr-lib-systemd/nix-daemon.service")
    _put(tmp_path, f"etc-systemd/{masked}", "")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.state, step.fix) == ("needed", "")
    assert f"{masked} is masked" in step.detail and "is empty" in step.detail


@pytest.mark.parametrize(
    "code", [errno.ENOTCONN, errno.ESTALE, errno.EIO, errno.EACCES, errno.ELOOP]
)
@pytest.mark.parametrize(
    "rel", ["nix", "etc/nix", "usr/bin/nix", "etc-systemd/nix-daemon.socket", "nix/receipt.json"]
)
def test_a_path_that_cannot_be_examined_counts_as_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, rel: str
) -> None:
    """A dead FUSE or network mount at /nix is not "no Nix": only not-found is absent."""
    ex = _machine(tmp_path, monkeypatch)
    real = os.lstat

    def lstat(path: Any, *a: Any, **kw: Any) -> os.stat_result:
        if Path(os.fspath(path)) == tmp_path / rel:
            raise OSError(code, os.strerror(code))
        return real(path, *a, **kw)

    def stat(path: Any, *a: Any, **kw: Any) -> os.stat_result:  # pathlib's way in
        return lstat(path) if kw.get("follow_symlinks") is False else real_stat(path, *a, **kw)

    real_stat = os.stat
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "stat", stat)

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert step.state == "needed"
    assert "nix-installer uninstall" not in step.detail + step.fix


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENOTDIR])
def test_only_not_found_counts_as_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    real = os.lstat

    def lstat(path: Any, *a: Any, **kw: Any) -> os.stat_result:
        if Path(os.fspath(path)) == tmp_path / "nix":
            raise OSError(code, os.strerror(code))
        return real(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", lstat)

    assert _ensure(ex, tmp_path, dry_run=True).state == "would-install"


def test_a_nix_root_with_no_receipt_may_be_an_interrupted_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    (tmp_path / "nix/store").mkdir(parents=True)

    step = _ensure(ex, tmp_path)

    assert (step.state, step.fix) == ("needed", "")
    assert "an install that was interrupted" in step.detail

    other = tmp_path / "other"
    _put(other, "etc/nix/nix.conf")  # no /nix at all: nothing was interrupted
    assert "interrupted" not in _ensure(ex, other).detail


def test_a_temp_dir_that_cannot_run_programs_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch, installs=False)
    ex.answers[("env",)] = Result(126, stderr=f"env: '{BINARY}': Permission denied")

    with pytest.raises(InstallError) as caught:
        _ensure(ex, tmp_path)

    assert caught.value.code == 126
    assert "the temporary directory /tmp does not allow running programs" in str(caught.value)
    assert "`sudo env TMPDIR=<directory> devboost runner`" in str(caught.value)
    assert ex.calls[-1] == ["rm", "-rf", TMP]


@pytest.mark.parametrize(
    ("tool", "code"),
    [("curl", 22), ("curl", 28), ("sha256sum", 127), ("chmod", 1)],
)
def test_a_step_before_the_installer_that_fails_never_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, code: int
) -> None:
    """A failed or timed-out download, no `sha256sum` on the machine, a failed chmod."""
    ex = _machine(tmp_path, monkeypatch, installs=False)
    ex.answers[(tool,)] = Result(code)

    with pytest.raises(InstallError) as caught:
        _ensure(ex, tmp_path)

    assert caught.value.code == code and caught.value.command.startswith(tool)
    assert ex.calls[-2][0] == tool and ex.calls[-1] == ["rm", "-rf", TMP]
    assert not any(call[0] == "env" for call in ex.calls)


def test_an_interrupt_while_the_installer_runs_still_removes_the_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch, installs=False, interrupted=True)

    with pytest.raises(KeyboardInterrupt):
        _ensure(ex, tmp_path)

    assert ex.calls[-2:] == [INSTALL, ["rm", "-rf", TMP]]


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


# --- a workstation: the owner's account installs through sudo ---------------------------


def test_sudo_as_a_user_runs_every_step_as_root_in_roots_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user's own temp dir would let them swap the binary root runs: the directory,
    the download, the digest check and the run are all root's."""
    ex = _machine(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    step = _ensure(ex, tmp_path, sudo=True)

    assert [c[0] for c in ex.calls] == ["sudo"] * len(ex.calls)
    assert [c[1] for c in ex.calls] == ["mktemp", "curl", "sha256sum", "chmod", "env", "rm"]
    assert (step.name, step.state) == ("nix", "installed")


def test_without_sudo_a_user_is_still_told_to_run_as_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    step = _ensure(ex, tmp_path)

    assert ex.calls == [] and step.state == "needed"


def test_macos_runs_the_darwin_binary_with_its_digest_and_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    mac = OsInfo(distro="macos", family="macos", arch="aarch64")

    step = _ensure(ex, tmp_path, os_info=mac, systemd=False, sudo=True)

    pin = nix_installer_pin()
    assert ex.calls[1][-1] == (
        "https://github.com/DeterminateSystems/nix-installer/releases/download/"
        f"v{pin.version}/nix-installer-aarch64-darwin"
    )
    assert ex.stdins[2] == f"{pin.sha256['aarch64-darwin']}  {BINARY}\n"
    assert ex.calls[4] == [
        "sudo", "env", "DETSYS_IDS_TELEMETRY=disabled", BINARY, "install", "macos",
        "--no-confirm",
    ]
    assert step.state == "installed"


def test_an_intel_mac_has_no_pinned_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    intel = OsInfo(distro="macos", family="macos", arch="x86_64")

    with pytest.raises(UnsupportedOS):
        _ensure(ex, tmp_path, os_info=intel, systemd=False, sudo=True)
    assert ex.calls == []
