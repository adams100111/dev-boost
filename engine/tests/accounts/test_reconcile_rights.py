"""Removed rights reach running processes; delete and disable leave nothing behind."""

from __future__ import annotations

from pathlib import Path

import pytest

from devboost.accounts import reconcile
from devboost.accounts.config import AccountsError, ManagedUser
from devboost.core import log
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.model import Ctx
from tests.scripted import PS_QUIET, Sequenced

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UID = Result(0, stdout="1005\n")
QUIET: dict[tuple[str, ...], list[Result]] = {("pgrep",): [Result(1)], ("ps",): [PS_QUIET]}


def _user(**over: object) -> ManagedUser:
    base = dict(
        name="dev", enabled=True, shell="/bin/bash", lock_shell=False, linger=False,
        privilege="none", sudo_commands=(), ram="4G", cpu="50%", tasks=200, disk=None,
        ssh_authorized_keys=("ssh-ed25519 K me",), bootstrap_profiles=(),
    )
    base.update(over)
    return ManagedUser(**base)  # type: ignore[arg-type]


def _ex(groups: list[str], **seq: list[Result]) -> Sequenced:
    answers: dict[tuple[str, ...], list[Result]] = {
        ("id", "-u"): [UID],
        ("id", "-nG", "dev"): [Result(0, stdout=g + "\n") for g in groups],
        ("cat", "/etc/sudoers.d/devboost-dev"): [Result(1)],
        ("test", "-e", "/etc/sudoers.d/devboost-dev"): [Result(1)],
        **QUIET,
    }
    answers.update({tuple(k.split()): v for k, v in seq.items()})
    return Sequenced(seq=answers)


def _index(ex: Sequenced, *prefix: str) -> int:
    return next(i for i, c in enumerate(ex.calls) if c[: len(prefix)] == list(prefix))


def _new(path: object) -> str:
    """Where a note is written before it is moved into place: beside it."""
    final = Path(str(path))
    return str(final.with_name(f".{final.name}.new"))


def _put(path: object) -> tuple[str, ...]:
    """The command that puts a note in place: whole, or not at all."""
    return ("sudo", "mv", "-f", _new(path), str(path))


def _killed(ex: Sequenced) -> bool:
    return any(c[:3] == ["sudo", "pkill", "-KILL"] for c in ex.calls)


def test_a_removed_admin_group_ends_the_accounts_processes_before_anything_runs_as_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    ex = _ex(["dev sudo", "dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "gpasswd", "-d", "dev", "sudo") \
        < _index(ex, "sudo", "pkill", "-KILL") < _index(ex, "sudo", "--user=dev")
    assert any("the sudo group" in m and "processes were ended" in m for m in said)


def test_nothing_removed_means_nothing_killed_and_nothing_said(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    ex = _ex(["dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(), drop_groups=("docker",))
    assert not _killed(ex) and not said


def test_a_dropped_group_ends_the_processes() -> None:
    ex = _ex(["dev docker", "dev docker", "dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(), drop_groups=("docker",))
    assert ["sudo", "gpasswd", "-d", "dev", "docker"] in ex.calls
    assert _killed(ex)


def test_a_removed_sudo_rule_ends_the_processes() -> None:
    had = [Result(0, stdout="#1005 ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b\n")]
    ex = _ex(["dev"], **{"cat /etc/sudoers.d/devboost-dev": had})
    user = _user(privilege="allowlist", sudo_commands=("/usr/bin/a",))
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user)
    assert _killed(ex)


def test_a_wider_sudo_rule_ends_nothing() -> None:
    had = [Result(0, stdout="#1005 ALL=(ALL) NOPASSWD: /usr/bin/a\n")]
    ex = _ex(["dev"], **{"cat /etc/sudoers.d/devboost-dev": had})
    user = _user(privilege="allowlist", sudo_commands=("/usr/bin/a", "/usr/bin/b"))
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user)
    assert not _killed(ex)


def test_a_disabled_account_is_tightened_locked_and_left_with_no_process() -> None:
    ex = _ex(["dev wheel", "dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False, linger=True))
    assert ["sudo", "gpasswd", "-d", "dev", "wheel"] in ex.calls
    assert _index(ex, "sudo", "usermod", "-L") < _index(ex, "sudo", "loginctl", "disable-linger")
    assert _killed(ex)
    assert not any(c[:2] == ["sudo", "--user=dev"] for c in ex.calls)  # nothing runs as it


def test_disable_fails_when_a_process_survives(monkeypatch: pytest.MonkeyPatch) -> None:
    import devboost.exec.primitives.usermgmt as um

    ex = _ex(["dev"], pgrep=[Result(0)])
    ticks = iter(range(1000))
    monkeypatch.setattr(um, "_END_TIMEOUT", 2.0)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("time.monotonic", lambda: float(next(ticks)))
    with pytest.raises(AccountsError, match="still has processes"):
        reconcile.disable_user(Ctx(os=FEDORA, ex=ex), _user())


def test_delete_takes_rights_first_and_caps_last() -> None:
    ex = _ex(["dev"], **{"getent passwd dev": [Result(0), Result(2)]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    order = [
        _index(ex, "sudo", "usermod", "-L"),  # held before the first right goes
        _index(ex, "sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev"),
        _index(ex, "sudo", "pkill", "-KILL"),
        _index(ex, "sudo", "userdel", "-r", "dev"),
        _index(ex, "sudo", "rm", "-f", "/etc/systemd/system/user-1005.slice.d/50-devboost.conf"),
    ]
    assert order == sorted(order)


def test_a_failed_userdel_leaves_the_caps_in_place() -> None:
    ex = _ex(["dev"], userdel=[Result(8)])
    with pytest.raises(AccountsError, match="userdel"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not any("50-devboost.conf" in c[-1] for c in ex.calls)
    assert ["sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev"] in ex.calls  # sudo-less


def test_an_account_that_is_already_gone_only_loses_its_sudoers_file() -> None:
    ex = _ex(["dev"], **{"getent passwd dev": [Result(2)]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert ["sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev"] in ex.calls
    assert not any("userdel" in c for c in ex.calls)


# --- a kill that does not finish leaves the account held down, and is tried again ---------


def _stuck(monkeypatch: pytest.MonkeyPatch) -> None:
    """The account's processes never go away; the clock runs out at once."""
    import devboost.exec.primitives.usermgmt as um

    ticks = iter(range(1000))
    monkeypatch.setattr(um, "_END_TIMEOUT", 2.0)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("time.monotonic", lambda: float(next(ticks)))


def _has(ex: Sequenced, *prefix: str) -> bool:
    return any(c[: len(prefix)] == list(prefix) for c in ex.calls)


def test_the_account_is_locked_capped_and_sudo_less_before_the_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stuck(monkeypatch)
    ex = _ex(["dev wheel", "dev"], pgrep=[Result(0)])
    with pytest.raises(AccountsError, match="stays locked"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    marker = str(reconcile.kill_marker("dev"))
    kill = _index(ex, "sudo", "pkill", "-KILL")
    for before in (
        ("sudo", "gpasswd", "-d", "dev", "wheel"),
        ("sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev"),
        ("sudo", "usermod", "-L", "--expiredate", "1", "dev"),
        ("sudo", "systemctl", "set-property", "user-1005.slice"),
        _put(marker),
    ):
        assert _index(ex, *before) < kill, before
    assert not _has(ex, "sudo", "usermod", "-U")  # still locked
    assert not _has(ex, "sudo", "rm", "-f", marker)  # the next apply tries again
    assert not _has(ex, "sudo", "--user=dev")  # nothing ran as the account


def test_a_pending_kill_is_tried_again_when_no_right_is_lost_this_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    marker = reconcile.kill_marker("dev")
    _left_marker("kept - -\n")
    ex = _ex(["dev"], **{f"cat {marker}": [Result(0, stdout="kept - -\n")]})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    order = [
        _index(ex, "sudo", "usermod", "-L"),
        _index(ex, "sudo", "systemctl", "set-property"),
        _index(ex, "sudo", "pkill", "-KILL"),
        _index(ex, "sudo", "usermod", "-e", "", "dev"),
        _index(ex, "sudo", "rm", "-f", str(marker)),  # last: a failed unlock is retried
        _index(ex, "sudo", "--user=dev"),
    ]
    assert order == sorted(order)
    assert any("an earlier run could not end" in m for m in said)


def test_a_clean_kill_unlocks_an_enabled_account_only_afterwards() -> None:
    ex = _ex(["dev docker", "dev docker", "dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(), drop_groups=("docker",))
    assert _index(ex, "sudo", "usermod", "-L") < _index(ex, "sudo", "pkill", "-KILL") \
        < _index(ex, "sudo", "usermod", "-U", "dev") < _index(ex, "sudo", "--user=dev")


def test_a_disabled_account_is_never_unlocked_by_a_clean_kill() -> None:
    ex = _ex(["dev wheel", "dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False))
    assert _killed(ex) and not _has(ex, "sudo", "usermod", "-U")
    assert _has(ex, "sudo", "systemctl", "set-property", "user-1005.slice")  # and capped


def test_an_account_that_cannot_be_locked_is_an_error() -> None:
    ex = _ex(["dev wheel", "dev"], **{"usermod -L": [Result(6)]})
    with pytest.raises(AccountsError, match="lock"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "--user=dev")


def test_disable_and_delete_clear_a_pending_kill() -> None:
    marker = str(reconcile.kill_marker("dev"))
    ex = _ex(["dev"])
    reconcile.disable_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "pkill", "-KILL") < _index(ex, "sudo", "rm", "-f", marker)
    ex = _ex(["dev"], **{"getent passwd dev": [Result(0), Result(2)]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "userdel", "-r", "dev") < _index(ex, "sudo", "rm", "-f", marker)


# --- sudo rights from elsewhere are reported whenever the caller asks ---------------------

NO_SUDO = [Result(0, stdout="User dev is not allowed to run sudo on host.\n")]
OTHER_SUDO = [Result(0, stdout="User dev may run the following commands on host:\n"
                               "    (ALL) NOPASSWD: /usr/bin/apt\n")]


def test_other_sudo_rights_are_reported_even_when_nothing_was_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    ex = _ex(["dev"], **{"sudo -n -l -U dev": OTHER_SUDO})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(), check_sudo=True)
    assert any("/usr/bin/apt" in m and "did not give it" in m for m in said)
    assert not _killed(ex)
    said.clear()
    reconcile.apply_user(Ctx(os=FEDORA, ex=_ex(["dev"], **{"sudo -n -l -U dev": OTHER_SUDO})),
                         _user())
    assert said == []  # a plain apply that removed nothing does not ask


def test_other_sudo_rights_are_reported_before_a_kill_that_may_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stuck(monkeypatch)
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    ex = _ex(["dev wheel", "dev"], pgrep=[Result(0)], **{"sudo -n -l -U dev": OTHER_SUDO})
    with pytest.raises(AccountsError):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert any("/usr/bin/apt" in m for m in said)


def test_a_disable_whose_kill_fails_is_finished_by_enable_before_it_unlocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The account was disabled, its processes did not die: `enable` must not unlock it
    and run as it while they live on with what they had."""
    _stuck(monkeypatch)
    marker = reconcile.kill_marker("dev")
    ex = _ex(["dev"], pgrep=[Result(0)])
    with pytest.raises(AccountsError, match="still has processes"):
        reconcile.disable_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False))
    assert _index(ex, *_put(marker)) < _index(ex, "sudo", "pkill", "-KILL")
    assert not _has(ex, "sudo", "rm", "-f", str(marker))

    _left_marker("kept - -\n")  # what the failed disable left behind
    ex = _ex(["dev"], **{f"cat {marker}": [Result(0, stdout="kept - -\n")]})
    reconcile.enable_user(Ctx(os=FEDORA, ex=ex), _user())
    kill = _index(ex, "sudo", "pkill", "-KILL")
    assert _index(ex, "sudo", "usermod", "-L") < kill < _index(ex, "sudo", "usermod", "-U", "dev")
    assert kill < _index(ex, "sudo", "--user=dev")


def test_enable_without_a_pending_kill_unlocks_and_kills_nothing() -> None:
    ex = _ex(["dev"])
    reconcile.enable_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _has(ex, "sudo", "usermod", "-U", "dev") and not _killed(ex)


# --- the marker covers the whole sequence: written before a right goes, removed last ------

STAGE_FILE = "/etc/sudoers.d/.devboost-stage"


def test_the_marker_is_written_and_the_account_locked_before_a_group_is_removed() -> None:
    """Caps fail after the group went: without the marker the next apply would see
    nothing lost, and the processes that hold the group would live on."""
    ex = _ex(["dev docker", "dev docker", "dev"], **{"systemctl set-property": [Result(1)]})
    with pytest.raises(AccountsError, match="resource caps"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(), drop_groups=("docker",))
    marker = str(reconcile.kill_marker("dev"))
    removed = _index(ex, "sudo", "gpasswd", "-d", "dev", "docker")
    assert _index(ex, *_put(marker)) < _index(ex, "sudo", "usermod", "-L") < removed
    assert not _has(ex, "sudo", "rm", "-f", marker) and not _has(ex, "sudo", "usermod", "-U")


def test_the_marker_is_written_before_a_sudo_rule_is_narrowed() -> None:
    had = [Result(0, stdout="#1005 ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b\n")]
    ex = _ex(["dev"], visudo=[Result(1)], **{"cat /etc/sudoers.d/devboost-dev": had})
    user = _user(privilege="allowlist", sudo_commands=("/usr/bin/a",))
    with pytest.raises(AccountsError, match="visudo"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user)
    marker = str(reconcile.kill_marker("dev"))
    assert _index(ex, *_put(marker)) < _index(ex, "sudo", "tee", STAGE_FILE)
    assert not _has(ex, "sudo", "rm", "-f", marker)


def test_the_marker_outlives_an_unlock_that_fails() -> None:
    ex = _ex(["dev wheel", "dev"], **{"usermod -e": [Result(1)]})
    with pytest.raises(AccountsError, match="unlock"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _killed(ex)
    assert not _has(ex, "sudo", "rm", "-f", str(reconcile.kill_marker("dev")))


@pytest.mark.parametrize(
    ("fails", "error"),
    [({"systemctl set-property": [Result(1)]}, "resource caps"),
     ({"id -nG dev": [Result(1)]}, "groups")],
)
def test_a_disabled_account_is_locked_and_killed_even_when_tightening_fails(
    fails: dict[str, list[Result]], error: str
) -> None:
    ex = _ex(["dev"], **fails)
    with pytest.raises(AccountsError, match=error):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False))
    assert _index(ex, "sudo", "usermod", "-L") < _index(ex, "sudo", "pkill", "-KILL")
    assert not _has(ex, "sudo", "usermod", "-U")


def test_a_disabled_account_has_lost_its_rights_and_is_capped_before_a_kill_that_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stuck(monkeypatch)
    ex = _ex(["dev wheel", "dev"], pgrep=[Result(0)])
    with pytest.raises(AccountsError, match="still has processes"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False))
    marker = str(reconcile.kill_marker("dev"))
    order = [
        _index(ex, *_put(marker)),
        _index(ex, "sudo", "usermod", "-L"),
        _index(ex, "sudo", "gpasswd", "-d", "dev", "wheel"),
        _index(ex, "sudo", "systemctl", "set-property", "user-1005.slice"),
        _index(ex, "sudo", "pkill", "-KILL"),
    ]
    assert order == sorted(order)
    assert not _has(ex, "sudo", "rm", "-f", marker)


# --- delete: nothing of the uid is left for the next account to inherit ------------------

REVERT = ["sudo", "systemctl", "revert", "user-1005.slice"]
GONE = {"getent passwd dev": [Result(2)], "getent passwd 1005": [Result(2)]}


def _left_marker(text: str) -> str:
    marker = reconcile.kill_marker("dev")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(text, encoding="utf-8")
    return str(marker)


def test_delete_reverts_the_slice_once_the_account_is_gone() -> None:
    """`systemctl set-property` left files for the uid; the next account with that uid
    would start with these caps."""
    ex = _ex(["dev"], **{"getent passwd dev": [Result(0), Result(2)]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    marker = str(reconcile.kill_marker("dev"))
    order = [
        _index(ex, *_put(marker)),  # the uid, kept for a delete that is run again
        _index(ex, "sudo", "pkill", "-KILL"),
        _index(ex, "sudo", "userdel", "-r", "dev"),
        _index(ex, *REVERT),
        _index(ex, "sudo", "rm", "-f", marker),
    ]
    assert order == sorted(order)
    assert _note(ex) == "uid 1005 kept - -\n"


def test_a_delete_whose_cleanup_failed_is_finished_when_it_is_run_again() -> None:
    """`userdel` worked, the revert did not: the name is gone from passwd, so the uid
    comes from root's marker."""
    ex = _ex(["dev"], systemctl=[Result(1)], **{"getent passwd dev": [Result(0), Result(2)]})
    user = _user(disk="10G")
    with pytest.raises(AccountsError, match="dev is gone, but .*run .*delete.* again"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), user, purge=True)
    marker = str(reconcile.kill_marker("dev"))
    assert not _has(ex, "sudo", "rm", "-f", marker)
    # What comes after the revert still ran.
    assert _index(ex, *REVERT) < _index(ex, "sudo", "find", "/", "-xdev", "-uid", "1005")

    marker = _left_marker("1005\n")
    ex = _ex(["dev"], **{**GONE, f"cat {marker}": [UID]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), user)
    assert not _has(ex, "sudo", "userdel")
    assert _index(ex, *REVERT) < _index(ex, "sudo", "rm", "-f", marker)
    assert _has(ex, "sudo", "rm", "-f", "/etc/systemd/system/user-1005.slice.d/50-devboost.conf")


def test_a_uid_that_now_belongs_to_another_account_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    marker = _left_marker("1005\n")
    # `getent passwd 1005` answers
    ex = _ex(["dev"], **{"getent passwd dev": [Result(2)], f"cat {marker}": [UID]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user(), purge=True)
    assert not _has(ex, *REVERT) and not _has(ex, "sudo", "find")
    assert _has(ex, "sudo", "rm", "-f", marker)
    assert any("1005" in m and "user-1005.slice" in m for m in said)


def test_a_marker_without_a_uid_is_only_removed() -> None:
    marker = _left_marker("kept - -\n")  # a kill that was pending when the account went
    ex = _ex(["dev"], **{**GONE, f"cat {marker}": [Result(0, stdout="kept - -\n")]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, *REVERT) and _has(ex, "sudo", "rm", "-f", marker)


@pytest.mark.parametrize("fails", [{"tee": [Result(1)]}, {"getent shadow dev": [Result(2)]}])
def test_a_disabled_account_is_locked_even_when_its_state_cannot_be_written_down(
    fails: dict[str, list[Result]],
) -> None:
    ex = _ex(["dev"], **fails)
    with pytest.raises(AccountsError, match="was locked all the same"):
        reconcile.disable_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False))
    assert _has(ex, "sudo", "usermod", "-L", "--expiredate", "1", "dev")


def test_an_enabled_account_keeps_its_rights_when_the_marker_cannot_be_written() -> None:
    """No marker, no removal: nothing would make the next apply end its processes."""
    ex = _ex(["dev wheel", "dev"], tee=[Result(1)])
    with pytest.raises(AccountsError, match="could not write"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "gpasswd")


class _CtrlCInUserdel(Sequenced):
    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        res = super().run(argv, **kw)
        if argv[0] == "userdel":
            raise KeyboardInterrupt
        return res


@pytest.mark.parametrize("how", ["fails", "interrupted"])
def test_a_delete_that_did_not_remove_the_account_is_resolved_by_the_next_apply(
    how: str,
) -> None:
    """The account is still there, locked, its row enabled. The marker stays, so the
    next apply does the usual sequence: kill, then unlock. Never an unlock without the
    kill, and never a lock that no apply takes off."""
    if how == "fails":
        ex = _ex(["dev"], userdel=[Result(8)])
        with pytest.raises(AccountsError, match="userdel"):
            reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    else:
        ex = _CtrlCInUserdel(seq=_ex(["dev"]).seq)
        with pytest.raises(KeyboardInterrupt):
            reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    marker = str(reconcile.kill_marker("dev"))
    assert _has(ex, *_put(marker)) and not _has(ex, "sudo", "rm", "-f", marker)

    _left_marker("uid 1005 kept - -\n")  # what `tee` left
    again = _ex(["dev"], **{f"cat {marker}": [Result(0, stdout="uid 1005 kept - -\n")]})
    reconcile.apply_user(Ctx(os=FEDORA, ex=again), _user())
    order = [
        _index(again, "sudo", "pkill", "-KILL"),
        _index(again, "sudo", "usermod", "-e", "", "dev"),
        _index(again, "sudo", "rm", "-f", marker),
    ]
    assert order == sorted(order)
    assert not _has(again, "sudo", "systemctl", "revert")  # the uid is the account's own


def test_a_uid_a_delete_left_is_cleaned_up_before_the_name_is_made_again() -> None:
    """`userdel` worked, the clean-up did not, the row stayed. An apply (or `runner`) of
    that row must not make the account again and forget the old uid."""
    marker = _left_marker("1005\n")
    ex = _ex(
        ["dev"],
        **{"getent passwd dev": [Result(2), Result(2), Result(0)],
           "getent passwd 1005": [Result(2)],
           "id -u": [Result(0, stdout="1009\n")], f"cat {marker}": [UID]},
    )
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(disk="10G"))
    order = [
        _index(ex, *REVERT),
        _index(ex, "sudo", "rm", "-f", marker),
        _index(ex, "sudo", "useradd"),
    ]
    assert order == sorted(order)
    assert not _has(ex, "sudo", "find")  # an apply never sweeps files
    assert not _killed(ex) and not _has(ex, "sudo", "usermod", "-L")  # a new account


def test_the_name_is_not_made_again_while_the_old_uid_cannot_be_cleaned_up() -> None:
    marker = _left_marker("1005\n")
    ex = _ex(["dev"], systemctl=[Result(1)], **{**GONE, f"cat {marker}": [UID]})
    with pytest.raises(AccountsError, match="uid 1005 .* dev is not made again until"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "useradd") and not _has(ex, "sudo", "rm", "-f", marker)


def test_an_apply_leaves_a_uid_that_now_belongs_to_another_account_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    marker = _left_marker("1005\n")
    gone_then_made = [Result(2), Result(2), Result(0)]
    ex = _ex(["dev"], **{"getent passwd dev": gone_then_made, f"cat {marker}": [UID]})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, *REVERT)
    assert _index(ex, "sudo", "rm", "-f", marker) < _index(ex, "sudo", "useradd")
    assert any("user-1005.slice" in m for m in said)


# --- an enabled account that is held is killed even when a later step fails ---------------


def test_an_enabled_account_that_lost_a_right_is_killed_even_when_the_caps_fail() -> None:
    """The group is gone from the files; the processes that hold it must not wait for a
    run in which the caps can be set."""
    ex = _ex(["dev docker", "dev docker", "dev"], **{"systemctl set-property": [Result(1)]})
    with pytest.raises(AccountsError, match="resource caps"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(), drop_groups=("docker",))
    removed = _index(ex, "sudo", "gpasswd", "-d", "dev", "docker")
    assert removed < _index(ex, "sudo", "pkill", "-KILL")
    # Something failed: still locked, and the marker has the next apply do it again.
    assert not _has(ex, "sudo", "usermod", "-U") and not _has(ex, "sudo", "usermod", "-e")
    assert not _has(ex, "sudo", "rm", "-f", str(reconcile.kill_marker("dev")))
    assert not _has(ex, "sudo", "--user=dev")


@pytest.mark.parametrize(
    ("fails", "error"),
    [({"systemctl set-property": [Result(1)]}, "resource caps"),
     ({"id -nG dev": [Result(1)]}, "groups")],
)
def test_a_pending_kill_is_done_on_every_apply_even_when_a_step_keeps_failing(
    fails: dict[str, list[Result]], error: str
) -> None:
    marker = _left_marker("kept - -\n")  # an earlier run held the account
    ex = _ex(["dev"], **fails)
    with pytest.raises(AccountsError, match=error):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "usermod", "-L") < _index(ex, "sudo", "pkill", "-KILL")
    assert not _has(ex, "sudo", "usermod", "-e") and not _has(ex, "sudo", "rm", "-f", marker)


def test_an_enabled_account_that_is_not_held_is_not_killed_when_a_step_fails() -> None:
    ex = _ex(["dev"], **{"systemctl set-property": [Result(1)]})
    with pytest.raises(AccountsError, match="resource caps"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _killed(ex) and not _has(ex, "sudo", "usermod", "-L")


# --- delete holds the account before it takes a right, like apply -------------------------


def test_delete_writes_the_marker_and_locks_before_the_first_right_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its processes do not die and the operator keeps the account after all: `enable`
    must find the marker, or it would unlock with the old group still in use."""
    _stuck(monkeypatch)
    ex = _ex(["dev wheel", "dev"], pgrep=[Result(0)])
    with pytest.raises(AccountsError, match="still has processes"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user(privilege="full"))
    marker = str(reconcile.kill_marker("dev"))
    order = [
        _index(ex, *_put(marker)),
        _index(ex, "sudo", "usermod", "-L"),
        _index(ex, "sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev"),
        _index(ex, "sudo", "gpasswd", "-d", "dev", "wheel"),
        _index(ex, "sudo", "pkill", "-KILL"),
    ]
    assert order == sorted(order)
    assert not _has(ex, "sudo", "rm", "-f", marker) and not _has(ex, "sudo", "userdel")


def test_delete_changes_nothing_when_the_marker_cannot_be_written() -> None:
    ex = _ex(["dev wheel"], tee=[Result(1)])
    with pytest.raises(AccountsError, match="nothing was changed"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user(privilege="full"))
    marker = str(reconcile.kill_marker("dev"))
    assert [c for c in ex.calls if c[0] == "sudo"] == [
        ["sudo", "getent", "shadow", "dev"],  # only read
        ["sudo", "tee", _new(marker)],
        ["sudo", "rm", "-f", _new(marker)],  # what the failed write may have left
    ]


# --- userdel exits non-zero with the account already gone -------------------------------


def test_a_userdel_that_complains_after_removing_the_account_does_not_stop_the_cleanup() -> None:
    """userdel(8) exit 12, "can't remove home directory": the passwd entry is gone. What
    was set for the uid is removed all the same, and the complaint is the error."""
    home = Result(12, stderr="userdel: error removing directory /home/dev\n")
    ex = _ex(["dev"], userdel=[home], **{"getent passwd dev": [Result(0), Result(2)]})
    with pytest.raises(AccountsError, match="exit 12.*error removing directory /home/dev"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user(disk="10G"), purge=True)
    marker = str(reconcile.kill_marker("dev"))
    order = [
        _index(ex, "sudo", "userdel", "-r", "dev"),
        _index(ex, *REVERT),
        _index(ex, "sudo", "find", "/", "-xdev", "-uid", "1005"),
        _index(ex, "sudo", "rm", "-f", marker),  # nothing of the uid is left to finish
    ]
    assert order == sorted(order)


def test_a_userdel_that_complains_and_a_cleanup_that_fails_keep_the_uid() -> None:
    ex = _ex(
        ["dev"], userdel=[Result(12)], systemctl=[Result(1)],
        **{"getent passwd dev": [Result(0), Result(2)]},
    )
    with pytest.raises(AccountsError, match="dev is gone, but .*run .*delete.* again"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "rm", "-f", str(reconcile.kill_marker("dev")))


# --- the marker is read the way it is written: by root ----------------------------------


def test_a_marker_only_root_can_read_still_gives_the_uid() -> None:
    """Written by `sudo tee`, under root's umask: the admin's own process may not be
    able to open it."""
    marker = reconcile.kill_marker("dev")
    _left_marker("1005\n")
    marker.chmod(0)
    ex = _ex(["dev"], **{**GONE, f"cat {marker}": [UID]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user(), purge=True)
    assert _index(ex, *REVERT) < _index(ex, "sudo", "rm", "-f", str(marker))
    assert _has(ex, "sudo", "find", "/", "-xdev", "-uid", "1005")


@pytest.mark.parametrize(
    "answer",
    [
        Result(1), Result(0, stdout="not a uid\n"),
        Result(0, stdout=""),  # cut short: says nothing, which is not "no uid"
        Result(0, stdout="١٠٠٥\n"), Result(0, stdout="uid 1005 kept - -"),
    ],
)
def test_a_marker_that_cannot_be_read_is_an_error_never_no_uid(answer: Result) -> None:
    marker = _left_marker("1005\n")
    ex = _ex(["dev"], **{**GONE, f"cat {marker}": [answer]})
    with pytest.raises(AccountsError, match="could not read"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user(), purge=True)
    assert not _has(ex, "sudo", "rm", "-f", marker)
    with pytest.raises(AccountsError, match="could not read"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "useradd")


# --- a run that may not widen (`devboost runner` without the flag) -------------------------

DROPIN = "cat /etc/sudoers.d/devboost-dev"


def _on_disk(*commands: str) -> list[Result]:
    return [Result(0, stdout=f"#1005 ALL=(ALL) NOPASSWD: {', '.join(commands)}\n")]


@pytest.mark.parametrize(
    ("tier", "stored", "disk", "grant", "gone", "withheld"),
    [
        # the stored tier is on the machine: written again, as always
        ("nopasswd", (), "ALL", ("ALL",), (), ()),
        ("allowlist", ("/a", "/b"), "/a, /b", ("/a", "/b"), (), ()),
        # the machine has more than is stored: narrowed
        ("allowlist", ("/a",), "/a, /c", ("/a",), ("/c",), ()),
        ("allowlist", ("/a",), "ALL", ("/a",), ("ALL",), ()),
        ("none", (), "ALL", (), ("ALL",), ()),
        # the machine has less: never put back
        ("nopasswd", (), "", (), (), ("ALL",)),
        ("nopasswd", (), "/a", None, (), ("ALL",)),  # a narrower file stays as it is
        ("allowlist", ("/a", "/b"), "/a", ("/a",), (), ("/b",)),
        ("allowlist", ("/a", "/b"), "/a, /c", ("/a",), ("/c",), ("/b",)),
        ("allowlist", ("/a",), "", (), (), ("/a",)),
    ],
)
def test_without_widening_the_drop_in_only_ever_gets_narrower(
    tier: str, stored: tuple[str, ...], disk: str, grant: tuple[str, ...] | None,
    gone: tuple[str, ...], withheld: tuple[str, ...],
) -> None:
    text = f"#1005 ALL=(ALL) NOPASSWD: {disk}\n" if disk else ""
    change = reconcile.dropin_change(
        _user(privilege=tier, sudo_commands=stored), text, uid=1005, widen=False
    )
    assert (change.grant, change.gone, change.withheld) == (grant, gone, withheld)
    assert change.gained == ()


def test_widening_writes_the_stored_tier_whatever_is_on_disk() -> None:
    change = reconcile.dropin_change(
        _user(privilege="allowlist", sudo_commands=("/a", "/b")),
        "#1005 ALL=(ALL) NOPASSWD: /a, /c\n", uid=1005, widen=True,
    )
    assert (change.grant, change.gone, change.gained, change.withheld) == (
        ("/a", "/b"), ("/c",), ("/b",), ()
    )


def test_an_apply_that_may_not_widen_adds_no_admin_group_and_writes_no_drop_in() -> None:
    ex = _ex(["dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(privilege="nopasswd"), widen=False)
    assert not _has(ex, "sudo", "usermod", "-aG") and not _has(ex, "sudo", "tee", STAGE_FILE)
    assert not _killed(ex)
    ex = _ex(["dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(privilege="nopasswd"))
    assert _has(ex, "sudo", "usermod", "-aG") and _has(ex, "sudo", "tee", STAGE_FILE)


def test_an_apply_that_may_not_widen_still_narrows() -> None:
    ex = _ex(["dev"], **{DROPIN: _on_disk("/usr/bin/a", "/usr/bin/c")})
    user = _user(privilege="allowlist", sudo_commands=("/usr/bin/a", "/usr/bin/b"))
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user, widen=False)
    assert _has(ex, "sudo", "tee", STAGE_FILE) and _killed(ex)


def test_a_narrower_file_under_a_stored_nopasswd_is_left_as_it_is() -> None:
    ex = _ex(["dev wheel"], **{DROPIN: _on_disk("/usr/bin/a")})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(privilege="nopasswd"), widen=False)
    assert not _has(ex, "sudo", "tee", STAGE_FILE)
    assert not _has(ex, "sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev")


def test_a_drop_in_that_already_holds_the_line_is_not_written_again() -> None:
    user = _user(privilege="allowlist", sudo_commands=("/usr/bin/a", "/usr/bin/b"))
    for widen in (False, True):
        ex = _ex(["dev"], **{DROPIN: _on_disk("/usr/bin/a", "/usr/bin/b")})
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user, widen=widen)
        assert not _has(ex, "sudo", "tee", STAGE_FILE) and not _has(ex, "sudo", "visudo")
        assert not _has(ex, "sudo", "mv") and not _killed(ex)
        assert reconcile.rights_preview(
            user, ["dev"], _on_disk("/usr/bin/a", "/usr/bin/b")[0].stdout,
            uid=1005, admin="", widen=widen,
        ) == ([], [])


@pytest.mark.parametrize(
    "text",
    [
        "dev ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b\n",  # by name: what 1.4.0 wrote
        "#1005 ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b",  # no line break at the end
        "#1005 ALL=(ALL) NOPASSWD: /usr/bin/b, /usr/bin/a\n",  # in another order
    ],
)
def test_a_line_in_another_form_is_written_in_the_current_one_and_that_is_said(
    text: str,
) -> None:
    user = _user(privilege="allowlist", sudo_commands=("/usr/bin/a", "/usr/bin/b"))
    ex = _ex(["dev"], **{DROPIN: [Result(0, stdout=text)]})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user, widen=False)
    assert ex.stdin_of[("tee", STAGE_FILE)] == _on_disk("/usr/bin/a", "/usr/bin/b")[0].stdout
    assert not _killed(ex)  # the same rights: nothing to end
    assert reconcile.rights_preview(
        user, ["dev"], text, uid=1005, admin="", widen=False
    ) == (["sudo rule rewritten in its current form; same rights"], [])


# --- the lock of a hold is opened again only as far as the hold closed it -----------------

SHADOW = "getent shadow dev"
MARKER_TEXT = "kept L 20000\n"


def _shadow(password: str, expire: str) -> list[Result]:
    return [Result(0, stdout=f"dev:{password}:19900:0:99999:7::{expire}:\n")]


def test_an_account_its_owner_locked_by_hand_stays_locked_after_a_right_is_removed() -> None:
    """Enabled in users.toml, locked by its owner (`usermod -L`, an expiry date): the
    hold locks it again, and must not open afterwards what it did not close."""
    ex = _ex(["dev wheel", "dev"], **{SHADOW: _shadow("!$6$salt$hash", "20000")})
    marker = str(reconcile.kill_marker("dev"))
    ex.seq[("cat", marker)] = [Result(0, stdout=MARKER_TEXT)]  # what the hold wrote
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "getent", "shadow", "dev") < _index(ex, *_put(marker)) \
        < _index(ex, "sudo", "usermod", "-L") < _index(ex, "sudo", "pkill", "-KILL")
    assert not _has(ex, "sudo", "usermod", "-U")
    assert ["sudo", "usermod", "-e", "20000", "dev"] in ex.calls
    assert ["sudo", "usermod", "-e", "", "dev"] not in ex.calls
    assert _has(ex, "sudo", "rm", "-f", marker)


def test_an_account_that_was_open_is_opened_again_as_before() -> None:
    ex = _ex(["dev wheel", "dev"], **{SHADOW: _shadow("$6$salt$hash", "")})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _note(ex) == "kept - -\n"  # said, never left to be read from nothing
    assert ["sudo", "usermod", "-U", "dev"] in ex.calls
    assert ["sudo", "usermod", "-e", "", "dev"] in ex.calls


def test_the_state_found_survives_a_run_that_was_interrupted() -> None:
    """The second run finds the lock the first one took. What it restores is what the
    first run wrote down, never dev-boost's own lock that it reads now."""
    marker = reconcile.kill_marker("dev")
    marker.parent.mkdir(parents=True)
    marker.write_text(MARKER_TEXT)
    ex = _ex(["dev"], **{SHADOW: _shadow("!$6$salt$hash", "1")})
    ex.seq[("cat", str(marker))] = [Result(0, stdout=MARKER_TEXT)]
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _note(ex) == MARKER_TEXT
    assert _killed(ex) and not _has(ex, "sudo", "usermod", "-U")
    assert ["sudo", "usermod", "-e", "20000", "dev"] in ex.calls


def test_enable_opens_an_account_whatever_an_unfinished_hold_wrote_down() -> None:
    marker = reconcile.kill_marker("dev")
    marker.parent.mkdir(parents=True)
    marker.write_text(MARKER_TEXT)
    ex = _ex(["dev"])
    ex.seq[("cat", str(marker))] = [Result(0, stdout=MARKER_TEXT)]
    reconcile.enable_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "pkill", "-KILL") < _index(ex, "sudo", "usermod", "-U", "dev")
    assert ["sudo", "usermod", "-e", "", "dev"] in ex.calls


def test_a_marker_that_holds_a_lock_state_is_no_uid_of_a_delete() -> None:
    marker = reconcile.kill_marker("dev")
    marker.parent.mkdir(parents=True)
    marker.write_text(MARKER_TEXT)
    ex = _ex(["dev"], **{"getent passwd dev": [Result(2)]})
    ex.seq[("cat", str(marker))] = [Result(0, stdout=MARKER_TEXT)]
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())  # the name is gone already
    assert _has(ex, "sudo", "rm", "-f", str(marker))


# --- what the account "has" is read only from dev-boost's own drop-in format ---------------

UNREAD = [
    "# #1005 ALL=(ALL) NOPASSWD: ALL\n",  # commented out
    "#1005 ALL=(deploy) NOPASSWD: ALL\n",  # as another user
    "#1005 otherhost=(ALL) NOPASSWD: ALL\n",  # on another host
    "# a note\n#1006 ALL=(ALL) NOPASSWD: ALL\n",  # another uid's rule
    "# off: #1005 ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b\n",
    # the stored allowlist, rewritten by hand: in two lines, with a comment
    "#1005 ALL=(ALL) NOPASSWD: /usr/bin/a\n#1005 ALL=(ALL) NOPASSWD: /usr/bin/b\n",
    "#1005 ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b # mine\n",
    "#1005 ALL=(ALL) NOPASSWD: /usr/bin/a : #1006 ALL=(ALL) NOPASSWD: ALL\n",
    "\n",
]
TIERS = [("none", ()), ("nopasswd", ()), ("allowlist", ("/usr/bin/a", "/usr/bin/b"))]
RM_DROPIN = ("sudo", "rm", "-f", "/etc/sudoers.d/devboost-dev")


@pytest.mark.parametrize("text", UNREAD)
@pytest.mark.parametrize(("tier", "stored"), TIERS)
def test_a_drop_in_dev_boost_cannot_read_is_left_by_a_run_that_may_not_widen(
    text: str, tier: str, stored: tuple[str, ...]
) -> None:
    user = _user(privilege=tier, sudo_commands=stored)
    change = reconcile.dropin_change(user, text, uid=1005, widen=False)
    assert change.unread and change.grant is None
    assert (change.gone, change.gained) == ((), ())
    groups = "dev wheel" if tier == "nopasswd" else "dev"
    changes, notes = reconcile.rights_preview(
        user, set(groups.split()), text, uid=1005, admin="wheel", widen=False
    )
    assert changes == [] and len(notes) == 1
    assert "left as it is" in notes[0] and f"--privilege {tier}" in notes[0]
    assert "\n" not in notes[0]
    ex = _ex([groups], **{DROPIN: [Result(0, stdout=text)]})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user, widen=False)
    assert not _has(ex, *RM_DROPIN) and not _has(ex, "sudo", "tee", STAGE_FILE)
    assert not _killed(ex) and not _has(ex, "sudo", "usermod", "-L")


@pytest.mark.parametrize("text", UNREAD)
@pytest.mark.parametrize(("tier", "stored"), TIERS)
def test_a_drop_in_dev_boost_cannot_read_is_replaced_under_a_hold_when_it_converges(
    text: str, tier: str, stored: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`accounts apply`: the file may have granted anything, so the sessions that may
    carry it are ended, and that is said."""
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    user = _user(privilege=tier, sudo_commands=stored)
    change = reconcile.dropin_change(user, text, uid=1005, widen=True)
    assert change.unread and change.grant == {"nopasswd": ("ALL",)}.get(tier, stored)
    groups = "dev wheel" if tier == "nopasswd" else "dev"
    changes, notes = reconcile.rights_preview(
        user, set(groups.split()), text, uid=1005, admin="wheel", widen=True
    )
    assert notes == [] and any(
        ("removed" if tier == "none" else "replaced") in c and reconcile.ENDS in c
        for c in changes
    )
    ex = _ex([groups], **{DROPIN: [Result(0, stdout=text)]})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), user)
    changed = RM_DROPIN if tier == "none" else ("sudo", "tee", STAGE_FILE)
    assert _index(ex, *_put(reconcile.kill_marker("dev"))) \
        < _index(ex, "sudo", "usermod", "-L") < _index(ex, *changed)
    assert _killed(ex)
    assert any("not in dev-boost's own format" in m and "were ended" in m for m in said)
    assert all("\n" not in m for m in said)


@pytest.mark.parametrize(
    ("text", "name", "grant"),
    [
        ("#1005 ALL=(ALL) NOPASSWD: ALL\n", "dev", ("ALL",)),
        ("#1005 ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b x\n", "dev",
         ("/usr/bin/a", "/usr/bin/b x")),
        ("#1005 ALL=(ALL) NOPASSWD: /usr/bin/a", "dev", ("/usr/bin/a",)),
        ("dev ALL=(ALL) NOPASSWD: ALL\n", "dev", ("ALL",)),  # what 1.4.0 wrote
        ("", "dev", ()),
        ("ADMIN ALL=(ALL) NOPASSWD: ALL\n", "ADMIN", None),  # sudoers reads an alias
        ("Defaults ALL=(ALL) NOPASSWD: ALL\n", "Defaults", None),  # sudoers' own keyword
        ("other ALL=(ALL) NOPASSWD: ALL\n", "dev", None),
        ("#1006 ALL=(ALL) NOPASSWD: ALL\n", "dev", None),
        ("#1005 ALL=(ALL) NOPASSWD: ALL, /usr/bin/a\n", "dev", None),
        ("#1005 ALL=(ALL) NOPASSWD: /usr/bin/a,/usr/bin/b\n", "dev", None),
        ("#1005 ALL=(ALL) NOPASSWD: ALL\n\n", "dev", None),
    ],
)
def test_only_the_lines_dev_boost_itself_writes_are_read_as_a_grant(
    text: str, name: str, grant: tuple[str, ...] | None
) -> None:
    assert reconcile.own_grant(text, 1005, name) == grant


# --- the marker is one write, and one that says nothing fails closed -----------------------

MARKER = "kill-pending-dev"
RECORD = "disabled-dev"
ENABLE = "devboost accounts enable dev"


def _note(ex: Sequenced, name: str = MARKER) -> str | None:
    return ex.stdin_of.get(("tee", _new(reconcile.kill_marker("dev").parent / name)))


def test_the_marker_is_written_once_with_the_state_the_account_was_found_in() -> None:
    ex = _ex(["dev wheel", "dev"])
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    marker = str(reconcile.kill_marker("dev"))
    assert not _has(ex, "sudo", "touch")
    assert [c for c in ex.calls if marker in c[2:]] == [
        list(_put(marker)),  # put there once, whole: never written in place
        ["sudo", "cat", marker],
        ["sudo", "rm", "-f", marker, str(reconcile.disabled_note("dev"))],
    ]
    assert _note(ex) == "kept - -\n"
    assert _index(ex, "sudo", "getent", "shadow", "dev") < _index(ex, *_put(marker)) \
        < _index(ex, "sudo", "usermod", "-L")
    assert ["sudo", "usermod", "-U", "dev"] in ex.calls


@pytest.mark.parametrize(
    "text",
    [
        "", "garbage\n", "1005\n", "kept L\n", "kept - -\nx\n",
        "kept - -",  # cut short: the line break is the end of what was written
        "kept - ٢٠٠٠٠\n",  # digits, but not the ones a shadow entry holds
    ],
)
def test_a_marker_that_does_not_say_what_was_found_leaves_the_account_locked(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk (which the account can cause) or an interrupted run leaves a marker
    with nothing in it: that is never read as "the account was open"."""
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    marker = _left_marker(text)
    ex = _ex(["dev"], **{f"cat {marker}": [Result(0, stdout=text)],
                         SHADOW: _shadow("!$6$salt$hash", "1")})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _killed(ex)
    assert not _has(ex, "sudo", "usermod", "-U")
    assert ["sudo", "usermod", "-e", "", "dev"] not in ex.calls
    assert any(ENABLE in m and "stays locked" in m for m in said)


def test_enable_opens_an_account_whose_marker_says_nothing() -> None:
    marker = _left_marker("")
    ex = _ex(["dev"], **{SHADOW: _shadow("!$6$salt$hash", "1")})
    reconcile.enable_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "pkill", "-KILL") < _index(ex, "sudo", "usermod", "-U", "dev")
    assert ["sudo", "usermod", "-e", "", "dev"] in ex.calls
    assert _has(ex, "sudo", "rm", "-f", marker)


def test_a_marker_that_cannot_be_written_whole_is_not_left_behind() -> None:
    ex = _ex(["dev wheel", "dev"], tee=[Result(1)])
    with pytest.raises(AccountsError, match="nothing was changed"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "gpasswd") and not _has(ex, "sudo", "usermod", "-L")
    marker = reconcile.kill_marker("dev")
    assert _has(ex, "sudo", "rm", "-f", _new(marker))
    assert not any(str(marker) in c for c in ex.calls)  # never written in place


@pytest.mark.parametrize("fails", ["tee", "mv"])
def test_a_marker_that_is_there_is_whole_after_a_write_that_fails(fails: str) -> None:
    """A second hold over a marker: what a failed write leaves is the marker as it was,
    which is what "nothing was changed" says. Only what was written beside it goes."""
    marker = _left_marker("kept L 20000\n")
    ex = _ex(["dev wheel", "dev"], **{f"cat {marker}": [Result(0, stdout="kept L 20000\n")],
                                      SHADOW: _shadow("!$6$salt$hash", "1"),
                                      fails: [Result(1)]})
    with pytest.raises(AccountsError, match=f"could not write {marker}; nothing was changed"):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "tee", marker) and not _has(ex, "sudo", "rm", "-f", marker)
    assert _has(ex, "sudo", "rm", "-f", _new(marker))
    assert not _has(ex, "sudo", "gpasswd") and not _has(ex, "sudo", "usermod", "-L")


def test_a_marker_and_a_lock_state_that_cannot_be_read_change_nothing() -> None:
    """The note alone does not say what the owner did since it was written."""
    marker = _left_marker("kept - -\n")
    ex = _ex(["dev wheel", "dev"], **{f"cat {marker}": [Result(0, stdout="kept - -\n")],
                                      SHADOW: [Result(2)]})
    with pytest.raises(
        AccountsError, match="could not read the account's lock state; nothing was changed"
    ):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "usermod", "-L") and not _has(ex, "sudo", "usermod", "-e")
    assert not _has(ex, "sudo", "gpasswd") and not _has(ex, "sudo", "tee")
    assert not _killed(ex)


@pytest.mark.parametrize(
    "shadow",
    [
        [Result(2)], [Result(0, stdout="dev:x:1:2\n")], _shadow("$6$salt$hash", "soon"),
        _shadow("$6$salt$hash", "٢٠٠٠٠"),
    ],
)
def test_a_lock_state_that_cannot_be_read_stops_the_run_before_a_right_goes(
    shadow: list[Result],
) -> None:
    ex = _ex(["dev wheel", "dev"], **{SHADOW: shadow})
    with pytest.raises(
        AccountsError, match="could not read the account's lock state; nothing was changed"
    ):
        reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, "sudo", "gpasswd") and not _has(ex, "sudo", "tee")
    assert not _has(ex, "sudo", "usermod", "-L")
    ex = _ex(["dev wheel", "dev"], **{SHADOW: shadow})
    with pytest.raises(AccountsError, match="could not read the account's lock state"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert not _has(ex, *RM_DROPIN) and not _has(ex, "sudo", "userdel")


# --- what the owner changed by hand while a marker was there wins --------------------------


@pytest.mark.parametrize(
    ("note", "now", "password_opened", "expire"),
    [
        ("kept L 20000\n", ("$6$salt$hash", ""), True, ""),  # unlocked by hand
        ("kept L 20000\n", ("!$6$salt$hash", "1"), False, "20000"),  # dev-boost's own lock
        ("kept - -\n", ("!$6$salt$hash", "20500"), True, "20500"),  # an expiry set by hand
        ("kept L -\n", ("!$6$salt$hash", "20500"), False, "20500"),
        ("kept - -\n", ("!$6$salt$hash", "1"), True, ""),
    ],
)
def test_a_later_run_restores_what_the_owner_set_in_the_meantime(
    note: str, now: tuple[str, str], password_opened: bool, expire: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    marker = _left_marker(note)
    ex = _ex(["dev"], **{f"cat {marker}": [Result(0, stdout=note)], SHADOW: _shadow(*now)})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _has(ex, "sudo", "usermod", "-U", "dev") == password_opened
    assert ["sudo", "usermod", "-e", expire, "dev"] in ex.calls
    kept = [m for m in said if ENABLE in m]
    assert len(kept) == (0 if password_opened and not expire else 1)


# --- a delete writes down the lock it found, in the same write as the uid ------------------


def test_a_delete_that_fails_leaves_an_account_its_owner_locked_locked() -> None:
    ex = _ex(["dev"], userdel=[Result(8)], **{SHADOW: _shadow("!$6$salt$hash", "20000")})
    with pytest.raises(AccountsError, match="userdel"):
        reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    marker = str(reconcile.kill_marker("dev"))
    assert _note(ex) == "uid 1005 kept L 20000\n"
    assert len([c for c in ex.calls if c == list(_put(marker))]) == 1

    _left_marker("uid 1005 kept L 20000\n")
    again = _ex(["dev"], **{f"cat {marker}": [Result(0, stdout="uid 1005 kept L 20000\n")],
                            SHADOW: _shadow("!$6$salt$hash", "1")})
    reconcile.apply_user(Ctx(os=FEDORA, ex=again), _user())
    assert _killed(again) and not _has(again, "sudo", "usermod", "-U")
    assert ["sudo", "usermod", "-e", "20000", "dev"] in again.calls


def test_a_delete_over_a_marker_keeps_what_that_marker_says() -> None:
    marker = _left_marker("kept L 20000\n")
    ex = _ex(["dev"], **{f"cat {marker}": [Result(0, stdout="kept L 20000\n")],
                         SHADOW: _shadow("!$6$salt$hash", "1"),
                         "getent passwd dev": [Result(0), Result(2)]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _note(ex) == "uid 1005 kept L 20000\n"


def test_the_uid_of_a_delete_is_read_from_the_new_marker_once_the_name_is_gone() -> None:
    marker = _left_marker("uid 1005 kept - -\n")
    ex = _ex(["dev"], **{**GONE, f"cat {marker}": [Result(0, stdout="uid 1005 kept - -\n")]})
    reconcile.delete_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, *REVERT) < _index(ex, "sudo", "rm", "-f", marker)


# --- the lock of a disable is dev-boost's own, not the owner's -----------------------------


def test_a_row_enabled_again_by_hand_is_opened_by_the_hold_of_the_next_apply() -> None:
    ex = _ex(["dev"])
    reconcile.disable_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False))
    record = reconcile.disabled_note("dev")
    assert _note(ex, RECORD) == "kept - -\n" and _note(ex) == "kept - -\n"
    assert _index(ex, *_put(record)) < _index(ex, "sudo", "usermod", "-L")
    assert not _has(ex, "sudo", "touch") and not _has(ex, "sudo", "rm", "-f", str(record))

    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("kept - -\n")  # what the disable left; users.toml now says enabled
    ex = _ex(["dev docker", "dev docker", "dev"],
             **{f"cat {record}": [Result(0, stdout="kept - -\n")],
                SHADOW: _shadow("!$6$salt$hash", "1")})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(), drop_groups=("docker",))
    assert _index(ex, "sudo", "pkill", "-KILL") < _index(ex, "sudo", "usermod", "-U", "dev")
    assert ["sudo", "usermod", "-e", "", "dev"] in ex.calls
    assert any(str(record) in c for c in ex.calls if c[:3] == ["sudo", "rm", "-f"])


def test_a_disable_keeps_the_lock_the_owner_took_before_it() -> None:
    ex = _ex(["dev"], **{SHADOW: _shadow("!$6$salt$hash", "20000")})
    reconcile.disable_user(Ctx(os=FEDORA, ex=ex), _user(enabled=False))
    assert _note(ex, RECORD) == "kept L 20000\n"


def test_enable_forgets_what_a_disable_wrote_down() -> None:
    record = reconcile.disabled_note("dev")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("kept L 20000\n")
    ex = _ex(["dev"])
    reconcile.enable_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _index(ex, "sudo", "rm", "-f", str(record)) < _index(ex, "sudo", "usermod", "-U", "dev")


def test_a_row_enabled_again_by_hand_is_opened_by_an_apply_that_removes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock is the disable's own (its note says so) and the row says enabled: left
    there, the note would outlive the lock and later be read against one the owner took."""
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    monkeypatch.setattr(log, "info", said.append)
    record = reconcile.disabled_note("dev")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("kept - -\n")
    ex = _ex(["dev"], **{f"cat {record}": [Result(0, stdout="kept - -\n")],
                         SHADOW: _shadow("!$6$salt$hash", "1")})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert ["sudo", "usermod", "-U", "dev"] in ex.calls
    assert ["sudo", "usermod", "-e", "", "dev"] in ex.calls
    assert _has(ex, "sudo", "rm", "-f", str(reconcile.kill_marker("dev")), str(record))
    assert said == [
        "dev: it was disabled by dev-boost and its row says enabled: the lock dev-boost's "
        "disable took is opened; this ends its sessions and jobs"
    ]


def test_a_row_enabled_again_by_hand_keeps_the_lock_its_owner_took_before_the_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record says the owner had it locked before the disable: that lock is put
    back, so the line must not say the account is open."""
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    monkeypatch.setattr(log, "info", said.append)
    record = reconcile.disabled_note("dev")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("kept L 20000\n")
    ex = _ex(["dev"], **{f"cat {record}": [Result(0, stdout="kept L 20000\n")],
                         SHADOW: _shadow("!$6$salt$hash", "1")})
    ctx = Ctx(os=FEDORA, ex=ex)
    before = reconcile.reopen_line(ctx, "dev", read=True)
    reconcile.apply_user(ctx, _user())
    assert _killed(ex) and not _has(ex, "sudo", "usermod", "-U")
    assert ["sudo", "usermod", "-e", "20000", "dev"] in ex.calls
    assert said == [f"dev: {before}"]  # one line, the one announced before the apply
    assert "its owner's own lock from before the disable is kept" in before
    assert "it stays locked" in before and ENABLE in before and reconcile.ENDS in before
    assert "unlocked" not in before


def test_what_a_disable_kept_is_not_guessed_when_its_record_is_not_read() -> None:
    line = reconcile.reopen_line(Ctx(os=FEDORA, ex=_ex(["dev"])), "dev", read=False)
    assert "the lock dev-boost's disable took is opened" in line and reconcile.ENDS in line
    assert "a lock its owner took before the disable, if there is one, is kept" in line


# --- an account without a password is not one its owner locked -----------------------------


@pytest.mark.parametrize("field", ["!", "!!", "*", "!*"])
@pytest.mark.parametrize("old_note", [None, "kept L -\n"])
def test_a_key_only_account_is_held_and_released_with_its_password_field_untouched(
    field: str, old_note: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No hash after the `!`: nothing its owner locked. The hold and the restore change
    the expiry only, so the field is left as it was found, and nothing is said to stay
    locked. *old_note*: a marker an earlier build wrote, which read the `!` as a lock."""
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    seq = {SHADOW: _shadow(field, "1" if old_note else "")}
    if old_note:
        seq[f"cat {_left_marker(old_note)}"] = [Result(0, stdout=old_note)]
    ex = _ex(["dev wheel", "dev"], **seq)
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user())
    assert _note(ex) == "kept - -\n" and _killed(ex)
    assert not _has(ex, "sudo", "usermod", "-L") and not _has(ex, "sudo", "usermod", "-U")
    assert _index(ex, "sudo", "usermod", "--expiredate", "1", "dev") \
        < _index(ex, "sudo", "pkill", "-KILL") < _index(ex, "sudo", "usermod", "-e", "", "dev")
    assert not any("stays locked" in m for m in said)
