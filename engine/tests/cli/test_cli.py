from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from devboost import __version__
from devboost.cli.app import app

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.stdout


def test_list_resolves_order(profiles_file: Path) -> None:
    result = runner.invoke(app, ["list", "laravel", "--root", str(profiles_file.parent)])
    assert result.exit_code == 0
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    assert lines.index("docker") < lines.index("ddev")


def test_install_dry_run_no_side_effects(profiles_file: Path) -> None:
    result = runner.invoke(
        app, ["install", "cli", "--root", str(profiles_file.parent), "--dry-run"]
    )
    assert result.exit_code == 0


def test_unknown_profile_exits_nonzero(profiles_file: Path) -> None:
    result = runner.invoke(app, ["list", "nope", "--root", str(profiles_file.parent)])
    assert result.exit_code != 0


def test_offline_filter_marks_network_modules_not_package_modules() -> None:
    """Offline rewrite: network-only modules get needs-network; PackageModule ones do not."""
    from devboost.cli.app import _apply_offline_filter, _order
    from devboost.core.osinfo import OsInfo
    from devboost.core.plan import build_plan
    from devboost.core.settings import settings

    order, modules = _order(["full"], settings.root)
    os_info = OsInfo("fedora", "fedora", "x86_64")
    plan = build_plan(order, modules, os_info)
    filtered = _apply_offline_filter(plan, modules)

    by_name = {pm.name: pm.skip_reason for pm in filtered}
    # Network-only modules (plain Module, install via curl/mise) must be marked
    assert by_name["uv"] == "needs-network"
    assert by_name["web-runtimes"] == "needs-network"
    # PackageModule-based modules must NOT be marked
    assert by_name.get("bat") is None
    assert by_name.get("git") is None


def test_install_under_sudo_for_a_uid_nobody_has_stops_in_one_line(
    profiles_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its modules act for the user of the run (the docker group, code-server@<user>):
    with nobody behind SUDO_UID they must not act for root, nor end in a traceback."""
    import pwd

    def nobody(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", nobody)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", "4242")
    result = runner.invoke(
        app, ["install", "cli", "--root", str(profiles_file.parent), "--dry-run"]
    )
    assert result.exit_code == 1 and "4242" in result.output
    assert "Traceback" not in result.output and result.exception.__class__ is SystemExit


def _stale_sudo_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    import pwd

    def nobody(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", nobody)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", "4242")


@pytest.mark.parametrize("command", ["doctor", "verify", "diff"])
def test_any_command_under_sudo_for_a_uid_nobody_has_ends_in_one_line(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """verify, doctor, diff and update ask a module who the run is for (docker,
    code-server, voxtype, orca). That question is answered once, where the CLI starts."""
    from devboost.cli import app as cli
    from devboost.exec import invoker

    def asks(*args: object, **kwargs: object) -> None:
        invoker.sudo_invoker()  # what run_user_name and host.admin_home do first

    _stale_sudo_uid(monkeypatch)
    for where, step in ((cli, "run_checks"), (cli, "_order"), (cli.lc, "diff_drift")):
        monkeypatch.setattr(where, step, asks)
    monkeypatch.setattr("sys.argv", ["devboost", command])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 1
    said = capsys.readouterr().err
    assert "4242" in said and "Traceback" not in said
    assert len(said.strip().splitlines()) == 1
