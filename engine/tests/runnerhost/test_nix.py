from __future__ import annotations

import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.media.catalog import nix_installer_pin
from devboost.model import Ctx
from devboost.runnerhost import Step, nix
from tests.scripted import Scripted

FEDORA = OsInfo(distro="fedora", family="fedora", arch="x86_64", headless=True)
SOCKET = "var/nix/daemon-socket/socket"
TMP = "/tmp/tmp.devboost"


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
    """A machine with no Nix. ``installs`` says whether the installer leaves a daemon."""

    root: Path = Path("unset")
    monkeypatch: pytest.MonkeyPatch | None = None
    installs: bool = True
    whiches: list[str] = field(default_factory=list)

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        res = super().run(argv, **kw)
        if argv[0] == "sh" and self.installs and self.monkeypatch is not None:
            _bind(self.root, self.monkeypatch)
        return res

    def which(self, cmd: str) -> bool:
        self.whiches.append(cmd)
        return False


def _machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: object) -> Machine:
    answers: Mapping[tuple[str, ...], Result] = {("mktemp", "-d"): Result(0, stdout=TMP + "\n")}
    return Machine(
        answers=dict(answers), root=tmp_path / "nix", monkeypatch=monkeypatch, **kw  # type: ignore[arg-type]
    )


def _ensure(ex: Machine, tmp_path: Path, *, dry_run: bool = False) -> Step:
    units = (tmp_path / "etc-systemd", tmp_path / "usr-lib-systemd")
    for d in units:
        d.mkdir(exist_ok=True)
    return nix.ensure(
        Ctx(os=FEDORA, ex=ex, dry_run=dry_run), nix_root=tmp_path / "nix", unit_dirs=units
    )


# --- presence: any one signal blocks the install ----------------------------------------


@pytest.mark.parametrize(
    "signal",
    [
        "nix/receipt.json",
        "nix/store",
        "etc-systemd/nix-daemon.service",
        "etc-systemd/nix-daemon.socket",
        "usr-lib-systemd/nix-daemon.service",
        "etc-systemd/determinate-nixd.service",
        "usr-lib-systemd/determinate-nixd.socket",
    ],
)
def test_one_presence_signal_alone_blocks_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signal: str
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    for d in ("nix", "etc-systemd", "usr-lib-systemd"):
        (tmp_path / d).mkdir()
    (tmp_path / signal).write_text("")

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.name, step.state) == ("nix", "needed")  # present, but no daemon socket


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
    assert step.fix == "sudo systemctl enable --now nix-daemon.socket"


def test_daemon_socket_alone_is_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ex = _machine(tmp_path, monkeypatch)
    _bind(tmp_path / "nix", monkeypatch)

    step = _ensure(ex, tmp_path)

    assert ex.calls == []
    assert (step.name, step.state, step.fix) == ("nix", "ready", "")


def test_a_plain_file_at_the_socket_path_is_not_a_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`runners add` tests the socket with `[ -S … ]`; a file there is not ready."""
    ex = _machine(tmp_path, monkeypatch)
    (tmp_path / "nix" / SOCKET).parent.mkdir(parents=True)
    (tmp_path / "nix" / SOCKET).write_text("")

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


# --- absent: install --------------------------------------------------------------------


def test_absent_runs_the_pinned_installer_with_the_exact_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)
    url = f"https://install.determinate.systems/nix/tag/v{nix_installer_pin()}"

    step = _ensure(ex, tmp_path)

    script = f"{TMP}/install.sh"
    assert ex.calls == [
        ["mktemp", "-d"],
        ["curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", script, url],
        ["test", "-s", script],
        ["sh", script, "install", "linux", "--no-confirm", "--diagnostic-endpoint="],
        ["rm", "-rf", TMP],
    ]
    assert ex.whiches == []
    assert (step.name, step.state) == ("nix", "installed")


def test_installer_that_leaves_no_daemon_socket_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch, installs=False)

    with pytest.raises(InstallError, match="daemon-socket"):
        _ensure(ex, tmp_path)


def test_installer_that_exits_non_zero_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch, installs=False)
    ex.answers[("sh",)] = Result(1)

    with pytest.raises(InstallError):
        _ensure(ex, tmp_path)


def test_dry_run_on_a_machine_without_nix_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _machine(tmp_path, monkeypatch)

    step = _ensure(ex, tmp_path, dry_run=True)

    assert ex.calls == []
    assert (step.name, step.state) == ("nix", "would-install")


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
