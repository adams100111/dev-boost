from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from devboost.cli.app import app

runner = CliRunner()


def _spies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"run": [], "save": [], "apply": []}
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(tmp_path / "users.toml"))
    monkeypatch.delenv("SUDO_UID", raising=False)

    def fake_run(tokens: Any, root: Any, dry_run: Any, force: Any, *a: Any, **k: Any) -> list[Any]:
        calls["run"].append((tokens, dry_run))
        return []

    monkeypatch.setattr("devboost.cli.app._run", fake_run)
    monkeypatch.setattr(
        "devboost.accounts.reconcile.save",
        lambda ctx, users: calls["save"].append(dict(users)),
    )
    monkeypatch.setattr(
        "devboost.accounts.reconcile.apply_user",
        lambda ctx, user, **k: calls["apply"].append(user),
    )
    return calls


def test_brain_no_apply_saves_but_does_not_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spies(monkeypatch, tmp_path)
    result = runner.invoke(app, ["brain", "--no-apply", "--ssh-key", "ssh-ed25519 K me"])
    assert result.exit_code == 0, result.stdout
    assert calls["run"] and calls["run"][0][0] == ["brain-host"]
    assert len(calls["save"]) == 1
    saved = calls["save"][0]["devbrain"]
    assert saved.privilege == "none"
    assert saved.bootstrap_profiles == ("brain-tools",)
    assert saved.linger is True
    assert saved.ssh_authorized_keys == ("ssh-ed25519 K me",)
    assert calls["apply"] == []  # --no-apply skips apply


def test_brain_default_saves_and_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spies(monkeypatch, tmp_path)
    result = runner.invoke(app, ["brain", "--ssh-key", "ssh-ed25519 K me"])
    assert result.exit_code == 0, result.stdout
    assert len(calls["save"]) == 1
    assert len(calls["apply"]) == 1  # default applies


def test_brain_dry_run_is_pure_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spies(monkeypatch, tmp_path)
    result = runner.invoke(app, ["brain", "--dry-run"])
    assert result.exit_code == 0, result.stdout
    assert calls["run"] and calls["run"][0][1] is True  # _run received dry_run=True
    assert calls["save"] == []  # dry-run: no persistence
    assert calls["apply"] == []  # dry-run: no apply


def test_brain_help_lists_it() -> None:
    result = runner.invoke(app, ["brain", "--help"])
    assert result.exit_code == 0


def test_brain_bootstraps_the_account_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """devbrain runs other people's agents: its module phase must run as the account, in
    a child, never in root's process."""
    _spies(monkeypatch, tmp_path)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "devboost.accounts.reconcile.apply_user",
        lambda ctx, user, *, bootstrap, **kw: bootstrap(ctx, user),
    )
    monkeypatch.setattr(
        "devboost.accounts.bootstrap.bootstrap_user",
        lambda ctx, user, **kw: seen.append(kw),
    )
    result = runner.invoke(app, ["brain", "--ssh-key", "ssh-ed25519 K me"])
    assert result.exit_code == 0, result.stdout
    assert len(seen) == 1 and seen[0]["isolated"] is True


def test_brain_no_apply_and_dry_run_need_no_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spies(monkeypatch, tmp_path)
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    assert runner.invoke(app, ["brain", "--dry-run"]).exit_code == 0
    assert runner.invoke(app, ["brain", "--no-apply", "--ssh-key", "k"]).exit_code == 0


def test_brain_runs_as_the_admin_and_needs_no_root_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host step is the admin's own (their home, their Caddyfile); root's steps go
    through sudo and the profile through one root process (bootstrap_user, isolated)."""
    calls = _spies(monkeypatch, tmp_path)
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    result = runner.invoke(app, ["brain", "--ssh-key", "ssh-ed25519 K me"])
    assert result.exit_code == 0, result.output
    assert calls["run"] == [(["brain-host"], False)] and len(calls["apply"]) == 1


def test_brain_under_sudo_starts_again_as_the_admin_who_ran_sudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd
    from types import SimpleNamespace

    calls = _spies(monkeypatch, tmp_path)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setenv("DEVBOOST_HERDR_TELEGRAM_TOKEN", "t0ken")
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="faisal", pw_dir="/h"))
    execs: list[list[str]] = []

    steps: list[str] = []

    def execvp(file: str, argv: list[str]) -> None:
        execs.append(argv)
        steps.append("exec")
        raise SystemExit(0)

    monkeypatch.setattr("os.execvp", execvp)
    monkeypatch.setattr("os.chdir", lambda path: steps.append(f"chdir {path}"))
    monkeypatch.setattr("sys.argv", ["devboost", "brain", "--ram", "4G"])
    runner.invoke(app, ["brain", "--ram", "4G"])
    assert len(execs) == 1
    # Started from a directory only root controls, never from the caller's.
    assert steps == ["chdir /", "exec"]
    argv = execs[0]
    assert argv[:3] == ["sudo", "--user=faisal", "-H"]
    assert "--preserve-env=DEVBOOST_HERDR_TELEGRAM_TOKEN,DEVBOOST_USERS_PATH" in argv
    assert "t0ken" not in " ".join(argv)  # a value is never an argument
    assert argv[-3:] == ["brain", "--ram", "4G"]
    # sudo sets SUDO_* itself, naming root as the invoker: the admin's process drops them.
    after = argv[argv.index("--") + 1:]
    assert after[:9] == [
        "/usr/bin/env", "-u", "SUDO_USER", "-u", "SUDO_UID", "-u", "SUDO_GID",
        "-u", "SUDO_COMMAND",
    ]
    assert calls["run"] == [] and calls["save"] == []  # root did nothing itself


def test_brain_rerun_without_a_key_keeps_the_stored_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spies(monkeypatch, tmp_path)
    from devboost.accounts.config import dump_users_toml
    from devboost.cli.brain import devbrain_user

    stored = devbrain_user(ssh_keys=("ssh-ed25519 MINE me",), ram="8G", cpu="200%", disk="50G",
                           tasks=4096)
    (tmp_path / "users.toml").write_text(dump_users_toml({"devbrain": stored}), encoding="utf-8")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 OTHER x\n", encoding="utf-8")
    assert runner.invoke(app, ["brain"]).exit_code == 0
    assert calls["save"][0]["devbrain"].ssh_authorized_keys == ("ssh-ed25519 MINE me",)


def test_brain_under_sudo_keeps_a_relative_root_pointing_at_the_same_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command starts again from `/`: a --root given relative to the caller's
    directory is passed on as the absolute path it meant."""
    import os
    import pwd
    from types import SimpleNamespace

    _spies(monkeypatch, tmp_path)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="faisal", pw_dir="/h"))
    execs: list[list[str]] = []

    def execvp(file: str, argv: list[str]) -> None:
        execs.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr("os.execvp", execvp)
    monkeypatch.setattr("os.chdir", lambda path: None)
    monkeypatch.setattr("sys.argv", ["devboost", "brain", "--root", "checkout"])
    runner.invoke(app, ["brain", "--root", "checkout"])
    assert execs[0][-2:] == ["--root", os.path.abspath("checkout")]
