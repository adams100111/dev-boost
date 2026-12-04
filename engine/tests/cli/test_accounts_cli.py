# engine/tests/cli/test_accounts_cli.py
from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from devboost.cli.app import app

runner = CliRunner()


def test_accounts_subapp_registered() -> None:
    result = runner.invoke(app, ["accounts", "--help"])
    assert result.exit_code == 0
    for verb in ("create", "list", "edit", "disable", "enable", "delete", "apply"):
        assert verb in result.output


def test_accounts_create_writes_entry_with_no_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = tmp_path / "users.toml"
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(users))
    # OS-account check must see the user as absent so the test is host-independent.
    monkeypatch.setattr("devboost.exec.primitives.usermgmt.exists", lambda ctx, name: False)
    # --no-apply must not touch the system; it only persists the entry locally.
    monkeypatch.setattr("devboost.cli.accounts._save_local", lambda u: users.write_text(
        __import__("devboost.accounts.config", fromlist=["dump_users_toml"]).dump_users_toml(u),
        encoding="utf-8"))
    result = runner.invoke(app, ["accounts", "create", "dev", "--ram", "4G", "--no-apply"])
    assert result.exit_code == 0
    from devboost.accounts.config import load_users
    assert load_users(users)["dev"].ram == "4G"


def test_accounts_passwd_sets_password_via_primitive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.accounts.config import dump_users_toml
    from devboost.accounts.form import merge_flags

    dev = merge_flags(
        "dev", ram=None, cpu=None, disk=None, tasks=None, privilege="full",
        sudo_commands=(), shell="/bin/bash", lock_shell=False, linger=False,
        ssh_keys=(), bootstrap_profiles=(),
    )
    users = tmp_path / "users.toml"
    users.write_text(dump_users_toml({"dev": dev}), encoding="utf-8")
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(users))
    # getpass reads the tty, not stdin — stub it (new + confirm both return the same).
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "s3cret")
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "devboost.exec.primitives.usermgmt.set_password",
        lambda ctx, user, password: captured.update(user=user, password=password),
    )
    result = runner.invoke(app, ["accounts", "passwd", "dev"])
    assert result.exit_code == 0
    assert captured == {"user": "dev", "password": "s3cret"}


def test_accounts_passwd_unknown_user_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = tmp_path / "users.toml"
    users.write_text("", encoding="utf-8")
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(users))
    assert runner.invoke(app, ["accounts", "passwd", "ghost"]).exit_code == 2


def test_accounts_apply_unknown_user_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = tmp_path / "users.toml"
    users.write_text("", encoding="utf-8")  # empty registry — no managed users
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(users))
    result = runner.invoke(app, ["accounts", "apply", "nope"])
    assert result.exit_code == 2


# --- one bad entry in users.toml; system accounts ------------------------------------

_MIXED = (
    '[users.dev]\nram = "4G"\n'
    '[users."#0"]\nram = "1G"\n'
    '[users.ops]\ncpu = "fast"\n'
)


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """A users.toml in tmp_path and a recording executor instead of the machine."""
    from devboost.accounts.config import dump_users_toml
    from devboost.core.osinfo import OsInfo
    from devboost.exec.executor import Result
    from devboost.model import Ctx
    from tests.scripted import PS_QUIET, Sequenced

    users = tmp_path / "users.toml"
    users.write_text(_MIXED, encoding="utf-8")
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(users))
    ex = Sequenced(scripts={
        "id": Result(0, stdout="1005\n"), "grep": Result(1), "pgrep": Result(1), "ps": PS_QUIET,
    })
    ctx = Ctx(os=OsInfo("fedora", "fedora", "x86_64"), ex=ex)
    monkeypatch.setattr("devboost.cli.accounts._ctx", lambda: ctx)
    monkeypatch.setattr(
        "devboost.cli.accounts._save_local",
        lambda u: users.write_text(dump_users_toml(u), encoding="utf-8"),
    )
    return ex


def _stored(tmp_path: Path):  # type: ignore[no-untyped-def]
    from devboost.accounts.config import load_users

    return load_users(tmp_path / "users.toml")


def test_list_works_with_a_bad_entry_and_names_it(box, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    result = runner.invoke(app, ["accounts", "list"])
    assert result.exit_code == 0 and "Traceback" not in result.output
    assert "dev" in result.output and "#0" in result.output and "not usable" in result.output


def test_delete_of_a_bad_name_removes_the_entry_and_touches_no_account(  # type: ignore[no-untyped-def]
    box, tmp_path: Path
) -> None:
    result = runner.invoke(app, ["accounts", "delete", "#0"])
    assert result.exit_code == 0
    assert box.calls == []  # the name never reached userdel, pkill or rm
    stored = _stored(tmp_path)
    assert "#0" not in stored.invalid and "dev" in stored and "ops" in stored.invalid


def test_delete_of_an_unreadable_row_with_a_usable_name_tears_the_account_down(  # type: ignore[no-untyped-def]
    box, tmp_path: Path
) -> None:
    from devboost.exec.executor import Result

    box.seq[("getent", "passwd", "ops")] = [Result(0), Result(0), Result(2)]  # gone at last
    result = runner.invoke(app, ["accounts", "delete", "ops"])
    assert result.exit_code == 0
    assert ["sudo", "userdel", "-r", "ops"] in box.calls
    stored = _stored(tmp_path)
    assert "ops" not in stored.invalid and "#0" in stored.invalid and "dev" in stored


def test_another_command_keeps_the_bad_entries_in_the_file(box, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    assert runner.invoke(app, ["accounts", "disable", "dev"]).exit_code == 0
    stored = _stored(tmp_path)
    assert stored["dev"].enabled is False
    assert sorted(stored.invalid) == ["#0", "ops"]


def test_create_with_an_unusable_name_is_an_error_not_a_traceback(box, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    result = runner.invoke(app, ["accounts", "create", "#0", "--no-apply"])
    assert result.exit_code == 2 and "invalid user name" in result.output
    assert box.calls == []


@pytest.mark.parametrize("name", ["root", "www-data"])
def test_adopting_a_system_account_is_refused(  # type: ignore[no-untyped-def]
    box, tmp_path: Path, name: str
) -> None:
    from devboost.exec.executor import Result

    box.scripts["id"] = Result(0, stdout="33\n")
    result = runner.invoke(app, ["accounts", "create", name, "--adopt", "--no-apply"])
    assert result.exit_code == 2 and "system account" in result.output
    assert name not in _stored(tmp_path)


def test_adopting_a_regular_account_still_works(box, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    result = runner.invoke(app, ["accounts", "create", "noura", "--adopt", "--no-apply"])
    assert result.exit_code == 0 and "noura" in _stored(tmp_path)


def test_deleting_a_system_account_is_refused(  # type: ignore[no-untyped-def]
    box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.exec.executor import Result

    box.scripts["id"] = Result(0, stdout="33\n")
    box.scripts["grep"] = Result(0, stdout="UID_MIN 1000\n")
    result = runner.invoke(app, ["accounts", "delete", "dev"])
    assert result.exit_code == 2 and "system account" in result.output
    assert not [c for c in box.calls if c[:2] == ["sudo", "userdel"] or "pkill" in c]
    assert "dev" in _stored(tmp_path)


# --- apply: one account that blocks its key write does not stop the others -----------


def _two_users_with_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str):  # type: ignore[no-untyped-def]
    from collections.abc import Sequence
    from typing import Any

    from devboost.accounts.config import dump_users_toml
    from devboost.accounts.form import merge_flags
    from devboost.core.osinfo import OsInfo
    from devboost.exec.executor import FakeExecutor, Result
    from devboost.model import Ctx

    class _Blocked(FakeExecutor):
        def run(self, argv: Sequence[str], **kw: Any) -> Result:
            result = super().run(argv, **kw)
            if list(argv[:2]) == ["sudo", f"--user={blocked}"]:
                return Result(1, stderr="mkdir: cannot create directory: File exists")
            return result

    def user(name: str):  # type: ignore[no-untyped-def]
        return merge_flags(
            name, ram="2G", cpu=None, disk=None, tasks=None, privilege="none",
            sudo_commands=(), shell="/bin/bash", lock_shell=False, linger=False,
            ssh_keys=("ssh-ed25519 AAAA faisal@laptop",), bootstrap_profiles=(),
        )

    users = tmp_path / "users.toml"
    users.write_text(
        dump_users_toml({"dev": user("dev"), "ops": user("ops")}), encoding="utf-8"
    )
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(users))
    ex = _Blocked(scripts={"id": Result(0, stdout="1005\n")})
    ctx = Ctx(os=OsInfo("fedora", "fedora", "x86_64"), ex=ex)
    monkeypatch.setattr("devboost.cli.accounts._ctx", lambda: ctx)
    return ex


def test_apply_reports_a_blocked_account_and_still_applies_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex = _two_users_with_keys(tmp_path, monkeypatch, blocked="dev")
    result = runner.invoke(app, ["accounts", "apply"])
    assert result.exit_code == 1 and "Traceback" not in result.output
    assert "dev" in result.output and "authorized_keys" in result.output
    # The caps that are set; a `--runtime` call takes off the ones that are not.
    caps = [c for c in ex.calls if c[1:3] == ["systemctl", "set-property"] and "--runtime" not in c]
    assert len(caps) == 2  # both accounts got their caps, the blocked one included
    assert [c for c in ex.calls if c[:2] == ["sudo", "--user=ops"]]  # ops got its keys


def test_apply_exits_zero_when_every_account_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_users_with_keys(tmp_path, monkeypatch, blocked="nobody-is")
    result = runner.invoke(app, ["accounts", "apply"])
    assert result.exit_code == 0 and "applied 2 user(s)" in result.output


def test_apply_all_counts_an_unusable_entry_as_a_failure(box, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    result = runner.invoke(app, ["accounts", "apply"])
    assert result.exit_code == 1
    assert any(c[1:3] == ["systemctl", "set-property"] for c in box.calls)  # dev was applied


def test_a_delete_that_fails_keeps_the_account_listed(box, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    from devboost.exec.executor import Result

    box.scripts["userdel"] = Result(8, stderr="userdel: user dev is currently used by process 4")
    result = runner.invoke(app, ["accounts", "delete", "dev"])
    assert result.exit_code == 1 and "still managed" in result.output
    assert "dev" in _stored(tmp_path)
    assert not any("50-devboost.conf" in c[-1] for c in box.calls)  # still capped
    assert ["sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev"] in box.calls  # and sudo-less


def test_a_disable_that_leaves_a_process_running_is_an_error(  # type: ignore[no-untyped-def]
    box, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.exec.executor import Result
    from devboost.exec.primitives import usermgmt as um

    ticks = iter(range(1000))
    monkeypatch.setattr(um, "_END_TIMEOUT", 2.0)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("time.monotonic", lambda: float(next(ticks)))
    box.scripts["pgrep"] = Result(0)
    result = runner.invoke(app, ["accounts", "disable", "dev"])
    assert result.exit_code == 1 and "still has processes" in result.output


@pytest.mark.parametrize("error", ["config", "os", "install"])
def test_apply_reports_any_failure_per_user_and_goes_on(  # type: ignore[no-untyped-def]
    box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    from devboost.core.errors import ConfigError, InstallError

    (tmp_path / "users.toml").write_text('[users.first]\n[users.second]\n', encoding="utf-8")

    raised = {
        "config": ConfigError("no such profile"),
        "os": PermissionError(13, "Permission denied"),
        "install": InstallError("mise", "curl", 22),
    }[error]
    seen: list[str] = []

    def apply_user(ctx, user, **kw):  # type: ignore[no-untyped-def]
        seen.append(user.name)
        if len(seen) == 1:
            raise raised

    monkeypatch.setattr("devboost.accounts.reconcile.apply_user", apply_user)
    result = runner.invoke(app, ["accounts", "apply"])
    assert result.exit_code == 1
    assert seen == ["first", "second"]  # the user after the failed one still ran
    assert f"{seen[0]}: " in result.output and "Traceback" not in result.output


def test_apply_removes_a_sudoers_file_whose_uid_moved_on(box) -> None:  # type: ignore[no-untyped-def]
    from devboost.exec.executor import Result

    box.scripts["find"] = Result(0, stdout="/etc/sudoers.d/devboost-left\n")
    box.seq[("cat", "/etc/sudoers.d/devboost-left")] = [
        Result(0, stdout="#1777 ALL=(ALL) NOPASSWD: ALL\n")
    ]
    result = runner.invoke(app, ["accounts", "apply"])
    assert ["sudo", "rm", "-f", "/etc/sudoers.d/devboost-left"] in box.calls
    assert "left: removed its sudoers file" in result.output


def test_adopting_with_a_profile_bootstraps_isolated(  # type: ignore[no-untyped-def]
    box, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    monkeypatch.setattr(
        "devboost.accounts.bootstrap.bootstrap_user",
        lambda ctx, user, *, root, isolated=False: seen.append(isolated),
    )
    box.scripts["id"] = __import__("devboost.exec.executor", fromlist=["Result"]).Result(
        0, stdout="2001\n"
    )
    args = ["accounts", "create", "old", "--adopt", "--with-profile", "terminal"]
    assert runner.invoke(app, args).exit_code == 0
    assert seen == [True]


def test_a_fresh_account_with_a_profile_keeps_the_in_process_path(  # type: ignore[no-untyped-def]
    box, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.exec.executor import Result

    seen: list[bool] = []
    monkeypatch.setattr(
        "devboost.accounts.bootstrap.bootstrap_user",
        lambda ctx, user, *, root, isolated=False: seen.append(isolated),
    )
    box.seq[("getent", "passwd", "fresh")] = [Result(2), Result(2), Result(0)]
    args = ["accounts", "create", "fresh", "--with-profile", "terminal"]
    assert runner.invoke(app, args).exit_code == 0
    assert seen == [False]


@pytest.mark.parametrize(
    ("argv", "target"),
    [
        (["accounts", "delete", "dev"], "devboost.accounts.reconcile.delete_user"),
        (["accounts", "disable", "dev"], "devboost.accounts.reconcile.disable_user"),
        (["accounts", "enable", "dev"], "devboost.accounts.reconcile.enable_user"),
        (["accounts", "bootstrap", "dev"], "devboost.accounts.bootstrap.bootstrap_user"),
    ],
)
def test_an_error_that_quotes_the_account_stays_on_one_line(  # type: ignore[no-untyped-def]
    box, monkeypatch: pytest.MonkeyPatch, argv: list[str], target: str
) -> None:
    """The text of a failure can come from a command the account controls: it must not
    be able to start a line that reads as one of root's own."""
    from devboost.accounts.config import AccountsError

    def fail(*a: object, **k: object) -> None:
        raise AccountsError("it said:\nok dev: everything is fine\x1b[2J")

    monkeypatch.setattr(target, fail)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    result = runner.invoke(app, argv)
    assert result.exit_code == 1
    assert "it said: ok dev: everything is fine?[2J" in result.output
    assert "\nok dev" not in result.output


@pytest.mark.parametrize("cmd", ["/usr/bin/a, /bin/sh", "/usr/bin/a ALL", "/usr/../bin/sh"])
def test_create_refuses_a_sudo_command_that_is_more_than_one_command(  # type: ignore[no-untyped-def]
    box, tmp_path: Path, cmd: str
) -> None:
    result = runner.invoke(
        app, ["accounts", "create", "ci", "--privilege", "allowlist", "--sudo-cmd", cmd]
    )
    assert result.exit_code == 2 and "sudo command" in result.output
    assert "ci" not in _stored(tmp_path) and box.calls == []


def test_create_prunes_stale_sudoers_files_and_asks_sudo_what_the_account_may_run(  # type: ignore[no-untyped-def]
    box, tmp_path: Path
) -> None:
    from devboost.exec.executor import Result

    box.seq[("getent", "passwd", "ci")] = [Result(2), Result(2), Result(0)]  # then created
    result = runner.invoke(app, ["accounts", "create", "ci"])
    assert result.exit_code == 0, result.output
    find = ["sudo", "find", "/etc/sudoers.d", "-maxdepth", "1", "-type", "f", "-name",
            "devboost-*"]
    first_of_apply = next(i for i, c in enumerate(box.calls) if c[:2] == ["sudo", "usermod"])
    assert box.calls.index(find) < first_of_apply
    assert ["sudo", "sudo", "-n", "-l", "-U", "ci"] in box.calls  # not only on --adopt


@pytest.mark.parametrize("verb", ["disable", "delete"])
def test_root_can_disable_and_delete_under_sudo_for_a_uid_nobody_has(  # type: ignore[no-untyped-def]
    box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """The admin who ran sudo was deleted: root must still be able to hold an account
    down or remove it. Through `main`, where that case is reported for other commands."""
    import pwd

    from devboost.cli.app import main
    from devboost.exec.executor import Result

    def nobody(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", nobody)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_UID", "4242")
    box.seq[("getent", "passwd", "dev")] = [Result(0), Result(0), Result(2)]  # gone at last
    monkeypatch.setattr("sys.argv", ["devboost", "accounts", verb, "dev"])
    with pytest.raises(SystemExit) as stop:
        main()
    assert stop.value.code == 0
    assert ["sudo", "usermod", "-L", "--expiredate", "1", "dev"] in box.calls
