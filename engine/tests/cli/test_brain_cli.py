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
    monkeypatch.setattr("os.geteuid", lambda: 1000)  # the admin; a test for root says so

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


# --- who the host part is for, when root runs it ------------------------------------------


def _as_root(monkeypatch: pytest.MonkeyPatch, sudo_uid: str | None = None) -> list[list[str]]:
    """Root, with a passwd database of root, faisal and devbrain; returns what gets
    exec'd."""
    import pwd
    from types import SimpleNamespace

    people = {
        0: SimpleNamespace(pw_name="root", pw_uid=0, pw_dir="/root"),
        1000: SimpleNamespace(pw_name="faisal", pw_uid=1000, pw_dir="/home/faisal"),
        1001: SimpleNamespace(pw_name="devbrain", pw_uid=1001, pw_dir="/home/devbrain"),
    }
    names = {p.pw_name: p for p in people.values()}
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: people[uid])
    monkeypatch.setattr(pwd, "getpwnam", lambda name: names[name])
    monkeypatch.setattr("os.geteuid", lambda: 0)
    # None of them is a system account; the machine's own passwd is not asked.
    monkeypatch.setattr(
        "devboost.exec.primitives.usermgmt.system_account_reason", lambda ctx, name: None
    )
    if sudo_uid is not None:
        monkeypatch.setenv("SUDO_UID", sudo_uid)
    execs: list[list[str]] = []

    def execvp(file: str, argv: list[str]) -> None:
        execs.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr("os.execvp", execvp)
    monkeypatch.setattr("os.chdir", lambda path: None)
    return execs


def test_brain_under_sudo_for_a_uid_nobody_has_stops_and_names_the_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin was deleted, or the directory is down: never root instead."""
    calls = _spies(monkeypatch, tmp_path)
    execs = _as_root(monkeypatch, sudo_uid="4242")
    result = runner.invoke(app, ["brain", "--ssh-key", "k"])
    assert result.exit_code == 1 and "4242" in result.output
    assert "Traceback" not in result.output
    assert execs == [] and calls["run"] == [] and calls["save"] == []


@pytest.mark.parametrize("extra", [[], ["--dry-run"], ["--no-apply"]])
def test_brain_in_a_root_login_stops_and_says_what_to_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    """Root in its own right has no admin to set the host tools up for: it must not
    quietly enable code-server@root and take root's keys."""
    calls = _spies(monkeypatch, tmp_path)
    execs = _as_root(monkeypatch)
    result = runner.invoke(app, ["brain", "--ssh-key", "k", *extra])
    assert result.exit_code == 1 and "devboost brain --admin <login>" in result.output
    assert execs == [] and calls["run"] == [] and calls["save"] == []


def test_brain_in_a_root_login_starts_again_as_the_admin_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spies(monkeypatch, tmp_path)
    execs = _as_root(monkeypatch)
    monkeypatch.setattr("sys.argv", ["devboost", "brain", "--admin", "faisal"])
    runner.invoke(app, ["brain", "--admin", "faisal"])
    assert len(execs) == 1 and execs[0][:3] == ["sudo", "--user=faisal", "-H"]
    assert execs[0][-3:] == ["brain", "--admin", "faisal"]
    assert calls["run"] == [] and calls["save"] == []  # root did nothing itself


def test_brain_admin_wins_over_the_user_who_ran_sudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spies(monkeypatch, tmp_path)
    execs = _as_root(monkeypatch, sudo_uid="0")
    runner.invoke(app, ["brain", "--admin", "faisal"])
    assert execs[0][:2] == ["sudo", "--user=faisal"]


@pytest.mark.parametrize(
    ("admin", "said"),
    [("root", "root"), ("nobody-here", "no user"), ("devbrain", "manages")],
)
def test_brain_refuses_an_admin_that_cannot_be_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admin: str, said: str
) -> None:
    from devboost.accounts.config import dump_users_toml
    from devboost.cli.brain import devbrain_user

    calls = _spies(monkeypatch, tmp_path)
    stored = devbrain_user(ssh_keys=("k",), ram="8G", cpu="200%", disk="50G", tasks=4096)
    (tmp_path / "users.toml").write_text(dump_users_toml({"devbrain": stored}), encoding="utf-8")
    execs = _as_root(monkeypatch)
    result = runner.invoke(app, ["brain", "--admin", admin])
    assert result.exit_code == 1 and said in result.output
    assert execs == [] and calls["run"] == []


def test_the_admins_own_process_takes_its_own_name_as_admin_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the hand-over `--admin <login>` is still on the command line."""
    calls = _spies(monkeypatch, tmp_path)
    monkeypatch.setenv("USER", "faisal")  # the root conftest reads run_user_name from it
    assert runner.invoke(app, ["brain", "--admin", "faisal", "--ssh-key", "k"]).exit_code == 0
    assert calls["run"] == [(["brain-host"], False)]
    result = runner.invoke(app, ["brain", "--admin", "noura", "--ssh-key", "k"])
    assert result.exit_code == 1 and "sudo" in result.output
    assert len(calls["run"]) == 1


@pytest.mark.parametrize(
    ("admin", "said"),
    [("daemon", "system account"), ("faisal", "manages"), ("#1000", "letters, digits")],
)
def test_brain_refuses_a_system_account_a_bad_row_and_a_name_sudo_reads_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admin: str, said: str
) -> None:
    """`--admin` is handed to `sudo --user=`: never a system account (www-data), never
    an account dev-boost manages whose users.toml row cannot be read, never a `#uid`."""
    import pwd
    from types import SimpleNamespace

    calls = _spies(monkeypatch, tmp_path)
    (tmp_path / "users.toml").write_text('[users.faisal]\ncpu = "fast"\n', encoding="utf-8")
    execs = _as_root(monkeypatch)
    known = pwd.getpwnam
    daemon = SimpleNamespace(pw_name="daemon", pw_uid=1, pw_dir="/")
    monkeypatch.setattr(pwd, "getpwnam", lambda name: daemon if name == "daemon" else known(name))
    monkeypatch.setattr(
        "devboost.exec.primitives.usermgmt.system_account_reason",
        lambda ctx, name: "its uid 1 is below this system's UID_MIN (1000)"
        if name == "daemon" else None,
    )
    result = runner.invoke(app, ["brain", "--admin", admin])
    assert result.exit_code == 1 and said in result.output
    assert "Traceback" not in result.output
    assert execs == [] and calls["run"] == []


def test_brain_rerun_leaves_a_disabled_devbrain_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Built again with enabled=True, the apply would unlock an account that was
    disabled, with a kill still pending."""
    from dataclasses import replace

    from devboost.accounts.config import dump_users_toml
    from devboost.cli.brain import devbrain_user

    calls = _spies(monkeypatch, tmp_path)
    stored = devbrain_user(ssh_keys=("k",), ram="8G", cpu="200%", disk="50G", tasks=4096)
    (tmp_path / "users.toml").write_text(
        dump_users_toml({"devbrain": replace(stored, enabled=False)}), encoding="utf-8"
    )
    assert runner.invoke(app, ["brain", "--ssh-key", "k"]).exit_code == 0
    assert calls["save"][0]["devbrain"].enabled is False
    assert calls["apply"][0].enabled is False
