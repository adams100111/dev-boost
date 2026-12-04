"""What root enforces on a managed account that may be hostile: rights really removed,
processes really ended, the account really gone. Fakes only."""

from __future__ import annotations

import pytest

from devboost.accounts.config import AccountsError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import usermgmt as um
from devboost.model import Ctx
from tests.scripted import Sequenced

FEDORA = OsInfo("fedora", "fedora", "x86_64")
GONE, YES = Result(1), Result(0)


def _ctx(ex: FakeExecutor) -> Ctx:
    return Ctx(os=FEDORA, ex=ex)


def _groups(*answers: str) -> list[Result]:
    return [Result(0, stdout=a + "\n") for a in answers]


# --- admin groups (item 2) ---------------------------------------------------------------


def test_the_account_leaves_every_admin_group_the_host_has() -> None:
    ex = Sequenced(seq={("id", "-nG", "dev"): _groups("dev wheel sudo docker", "dev docker")})
    assert um.remove_admin_group(_ctx(ex), "dev") == ["wheel", "sudo"]
    assert ["sudo", "gpasswd", "-d", "dev", "wheel"] in ex.calls
    assert ["sudo", "gpasswd", "-d", "dev", "sudo"] in ex.calls


def test_a_group_that_is_still_there_afterwards_is_an_error() -> None:
    ex = Sequenced(seq={("id", "-nG", "dev"): _groups("dev sudo", "dev sudo")})
    with pytest.raises(AccountsError, match="still in sudo"):
        um.remove_admin_group(_ctx(ex), "dev")


def test_no_admin_group_means_no_command_and_nothing_reported() -> None:
    ex = Sequenced(seq={("id", "-nG", "dev"): _groups("dev")})
    assert um.remove_admin_group(_ctx(ex), "dev") == []
    assert not [c for c in ex.calls if "gpasswd" in c]


def test_unreadable_groups_are_an_error_not_no_groups() -> None:
    with pytest.raises(AccountsError, match="groups"):
        um.groups_of(_ctx(FakeExecutor(scripts={"id": Result(1)})), "dev")


def test_other_sudo_rights_are_listed_from_sudo_itself() -> None:
    out = (
        "Matching Defaults entries for dev on host:\n    env_reset\n\n"
        "User dev may run the following commands on host:\n"
        "    (ALL) NOPASSWD: /usr/bin/systemctl\n    (root) /usr/bin/apt\n"
    )
    ex = FakeExecutor(scripts={"sudo": Result(0, stdout=out)})
    assert um.sudo_rights(_ctx(ex), "dev") == [
        "(ALL) NOPASSWD: /usr/bin/systemctl", "(root) /usr/bin/apt",
    ]
    assert ex.calls[-1] == ["sudo", "sudo", "-n", "-l", "-U", "dev"]


@pytest.mark.parametrize("res", [
    Result(0, stdout="User dev is not allowed to run sudo on host.\n"),
    Result(1, stderr="User dev is not allowed to run sudo on host.\n"),
])
def test_no_sudo_rights_is_an_empty_list(res: Result) -> None:
    assert um.sudo_rights(_ctx(FakeExecutor(scripts={"sudo": res})), "dev") == []


def test_an_answer_that_cannot_be_read_is_not_taken_for_no_rights() -> None:
    ex = FakeExecutor(scripts={"sudo": Result(1, stderr="sudo: a password is required")})
    assert um.sudo_rights(_ctx(ex), "dev") is None


# --- processes (items 1, 3) --------------------------------------------------------------


def test_processes_are_killed_by_uid_until_none_is_left() -> None:
    ex = Sequenced(seq={("pgrep", "-u", "1005"): [YES, YES, GONE], ("pgrep", "-U", "1005"): [GONE]})
    um.end_processes(_ctx(ex), "dev", 1005, sleep=lambda s: None)
    assert ex.calls[0] == ["sudo", "loginctl", "terminate-user", "dev"]
    kills = [c for c in ex.calls if c[:3] == ["sudo", "pkill", "-KILL"]]
    assert ["sudo", "pkill", "-KILL", "-u", "1005"] in kills
    assert ["sudo", "pkill", "-KILL", "-U", "1005"] in kills
    assert len(kills) == 6  # three rounds, effective and real uid each


def test_a_process_that_survives_the_deadline_is_an_error() -> None:
    ticks = iter(range(1000))
    with pytest.raises(AccountsError, match="still has processes"):
        um.end_processes(
            _ctx(FakeExecutor()), "dev", 1005, timeout=3, sleep=lambda s: None,
            clock=lambda: float(next(ticks)),
        )


def test_a_process_listing_that_fails_is_an_error() -> None:
    with pytest.raises(AccountsError, match="list"):
        um.end_processes(
            _ctx(FakeExecutor(scripts={"pgrep": Result(3)})), "dev", 1005, sleep=lambda s: None
        )


# --- delete (item 3) ---------------------------------------------------------------------


def test_delete_checks_userdel() -> None:
    with pytest.raises(AccountsError, match="userdel"):
        um.delete(_ctx(FakeExecutor(scripts={"userdel": Result(8)})), "dev")


def test_delete_checks_that_the_account_is_gone() -> None:
    with pytest.raises(AccountsError, match="still exists"):
        um.delete(_ctx(FakeExecutor()), "dev")  # getent still finds it
    um.delete(_ctx(FakeExecutor(scripts={"getent": Result(2)})), "dev")


# --- smaller (item 10) -------------------------------------------------------------------


def test_uid_of_raises_on_a_failed_lookup() -> None:
    with pytest.raises(AccountsError, match="uid"):
        um.uid_of(_ctx(FakeExecutor(scripts={"id": Result(1, stderr="no such user")})), "dev")
    with pytest.raises(AccountsError, match="uid"):
        um.uid_of(_ctx(FakeExecutor(scripts={"id": Result(0, stdout="?\n")})), "dev")


def test_no_keys_empties_authorized_keys_as_the_account() -> None:
    from tests.scripted import Scripted

    ex = Scripted()
    um.set_authorized_keys(_ctx(ex), "dev", ())
    assert ex.calls and ex.calls[-1][:2] == ["sudo", "--user=dev"]


def test_a_changed_shell_reaches_an_existing_user() -> None:
    passwd = Result(0, stdout="dev:x:1005:1005::/home/dev:/bin/bash\n")
    ex = FakeExecutor(scripts={"getent": passwd})
    um.ensure_user(_ctx(ex), "dev", shell="/usr/sbin/nologin")
    assert ["sudo", "usermod", "-s", "/usr/sbin/nologin", "dev"] in ex.calls
    same = FakeExecutor(scripts={"getent": passwd})
    um.ensure_user(_ctx(same), "dev", shell="/bin/bash")
    assert not [c for c in same.calls if "usermod" in c]


def test_a_failed_shell_change_is_an_error() -> None:
    ex = FakeExecutor(scripts={
        "getent": Result(0, stdout="dev:x:1005:1005::/home/dev:/bin/bash\n"),
        "usermod": Result(6),
    })
    with pytest.raises(AccountsError, match="shell"):
        um.ensure_user(_ctx(ex), "dev", shell="/usr/sbin/nologin")


def _rule(who: str) -> Result:
    return Result(0, stdout=f"{who} ALL=(ALL) NOPASSWD: ALL\n")


def test_a_drop_in_whose_uid_is_no_longer_the_names_is_removed() -> None:
    ex = Sequenced(
        scripts={"find": Result(0, stdout=(
            "/etc/sudoers.d/devboost-old\n/etc/sudoers.d/devboost-dev\n"
            "/etc/sudoers.d/devboost-gone\n/etc/sudoers.d/devboost-named\n"
        ))},
        seq={
            ("cat", "/etc/sudoers.d/devboost-old"): [_rule("#1005")],
            ("cat", "/etc/sudoers.d/devboost-dev"): [_rule("#1006")],
            ("cat", "/etc/sudoers.d/devboost-gone"): [_rule("#1007")],
            ("cat", "/etc/sudoers.d/devboost-named"): [_rule("named")],
            ("id", "-u", "old"): [Result(0, stdout="2000\n")],   # the uid went to someone else
            ("id", "-u", "dev"): [Result(0, stdout="1006\n")],
            ("id", "-u", "gone"): [Result(1)],                   # no such account any more
        },
    )
    assert um.prune_stale_sudoers(_ctx(ex)) == ["old", "gone"]
    removed = [c[-1] for c in ex.calls if c[:3] == ["sudo", "rm", "-f"]]
    assert removed == ["/etc/sudoers.d/devboost-old", "/etc/sudoers.d/devboost-gone"]
