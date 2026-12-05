"""What root enforces on a managed account that may be hostile: rights really removed,
processes really ended, the account really gone. Fakes only."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from devboost.accounts.config import AccountsError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import usermgmt as um
from devboost.model import Ctx
from tests.scripted import PS_QUIET, Sequenced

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


def test_a_machine_without_sudo_gives_no_account_sudo_rights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A root login on a minimal host: no sudo binary, so nobody has sudo. Said, and
    not "could not check"."""
    said: list[str] = []
    monkeypatch.setattr("devboost.core.log.info", said.append)
    monkeypatch.setattr(um, "_SUDOERS", "/nonexistent/sudoers")  # this machine may have one
    ex = FakeExecutor(scripts={"sudo": Result(127, stderr="sudo: No such file or directory")})
    assert um.sudo_rights(_ctx(ex), "dev") == []
    assert "no sudo" in said[0] and "dev" in said[0]


def test_a_machine_with_sudo_rs_or_a_sudoers_file_is_not_a_machine_without_sudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sudo` is not on the system PATH, but a sudo there is under another name, or
    the rules a sudo would read are: that is "could not check", never "no rights"."""
    gone = Result(127, stderr="sudo: No such file or directory")
    monkeypatch.setattr(um, "_SUDOERS", "/nonexistent/sudoers")
    ex = FakeExecutor(scripts={"sudo": gone}, present={"sudo-rs"})
    assert um.sudo_rights(_ctx(ex), "dev") is None
    rules = tmp_path / "sudoers"
    rules.write_text("root ALL=(ALL) ALL\n")
    monkeypatch.setattr(um, "_SUDOERS", str(rules))
    assert um.sudo_rights(_ctx(FakeExecutor(scripts={"sudo": gone})), "dev") is None


def test_a_sudo_that_is_there_and_could_not_be_started_is_still_unread() -> None:
    ex = FakeExecutor(scripts={"sudo": Result(127)}, present={"sudo"})
    assert um.sudo_rights(_ctx(ex), "dev") is None


# --- the key write of a root process (no sudo binary needed) -----------------------------


class _NoSudo:
    """A machine without sudo: every command that starts with it is "not found"."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def system_scoped(self) -> _NoSudo:
        return self

    def run(self, argv: Sequence[str], **_kw: Any) -> Result:
        self.calls.append(list(argv))
        return Result(127, stderr="sudo: No such file or directory")

    def which(self, cmd: str) -> bool:
        return False


def _as_root(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """This process counts as root, and "becoming the account" changes no privilege: the
    child takes the account's environment and goes to its home, as the real drop does."""
    import os

    from devboost.accounts import isolated as iso

    def drop(acct: iso.Account, env: dict[str, str]) -> None:
        os.environ.clear()
        os.environ.update(env)
        os.chdir(acct.home)

    real = iso.run_as_account
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr(iso, "slice_scope", lambda ex, acct, **kw: None)  # has its own tests
    monkeypatch.setattr(
        iso, "lookup", lambda name: iso.Account(name, 1001, 1001, str(home), "/bin/sh")
    )
    monkeypatch.setattr(
        iso, "run_as_account", lambda acct, work, **kw: real(acct, work, drop=drop, **kw)
    )


def test_root_writes_the_keys_through_a_child_of_its_own_without_sudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as_root(monkeypatch, tmp_path)
    ex = _NoSudo()
    um.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", ("ssh-ed25519 AAAA one", "ssh-rsa B two"))
    written = tmp_path / ".ssh" / "authorized_keys"
    assert written.read_text() == "ssh-ed25519 AAAA one\nssh-rsa B two\n"
    assert written.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / ".ssh").stat().st_mode & 0o777 == 0o700
    assert ex.calls == []  # no sudo, and nothing else of root's


def test_roots_key_write_runs_in_a_scope_of_the_accounts_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shell and the helpers run as the account: they are held by its caps, and
    whatever is left of them is killed with the scope. Each write has a name of its own."""
    from devboost.accounts import isolated as iso

    _as_root(monkeypatch, tmp_path)
    asked: list[tuple[str, str]] = []
    given: list[Any] = []

    def scope(ex: Any, acct: iso.Account, *, unit_prefix: str) -> Any:
        asked.append((type(ex).__name__, unit_prefix))
        return None

    real = iso.run_as_account

    def spy(acct: iso.Account, work: Any, **kw: Any) -> int:
        given.append(kw["scope"])  # the keyword is passed, whatever the host gives
        return real(acct, work, **kw)

    monkeypatch.setattr(iso, "slice_scope", scope)
    monkeypatch.setattr(iso, "run_as_account", spy)
    for _ in range(2):
        um.set_authorized_keys(Ctx(os=FEDORA, ex=_NoSudo()), "dev", ("ssh-ed25519 AAAA one",))
    assert [who for who, _ in asked] == ["RootExecutor", "RootExecutor"]
    first, second = (prefix for _, prefix in asked)
    assert first.startswith("devboost-keys-") and second.startswith("devboost-keys-")
    assert first != second
    assert given == [None, None]


def test_roots_key_write_replaces_a_link_and_never_follows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as_root(monkeypatch, tmp_path)
    target = tmp_path / "elsewhere"
    target.write_text("untouched\n")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "authorized_keys").symlink_to(target)
    um.set_authorized_keys(Ctx(os=FEDORA, ex=_NoSudo()), "dev", ())
    assert target.read_text() == "untouched\n"
    assert not (tmp_path / ".ssh" / "authorized_keys").is_symlink()
    assert (tmp_path / ".ssh" / "authorized_keys").read_text() == ""


def test_roots_key_write_that_the_account_blocks_is_an_error_with_what_was_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as_root(monkeypatch, tmp_path)
    (tmp_path / ".ssh" / "authorized_keys").mkdir(parents=True)
    with pytest.raises(AccountsError, match="authorized_keys is a directory"):
        um.set_authorized_keys(Ctx(os=FEDORA, ex=_NoSudo()), "dev", ("ssh-ed25519 AAAA one",))


def test_a_recording_fake_starts_no_child_even_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("os.geteuid", lambda: 0)
    ex = FakeExecutor()
    um.set_authorized_keys(_ctx(ex), "dev", ())
    assert ex.calls[0][:2] == ["sudo", "--user=dev"]


def test_the_frozen_binary_in_an_admins_home_keeps_sudo_while_there_is_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The account cannot read that file, so a child that became it could load no code:
    with a sudo on the machine the write goes through it, as before."""
    import sys

    class Sudo(_NoSudo):
        def which(self, cmd: str) -> bool:
            return cmd == "sudo"

        def run(self, argv: Sequence[str], **_kw: Any) -> Result:
            self.calls.append(list(argv))
            return Result(0)

    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/_MEI", raising=False)
    monkeypatch.setattr("devboost.accounts.isolated.runs_staged", lambda: False)
    monkeypatch.setattr(
        "devboost.accounts.isolated.lookup", lambda name: pytest.fail("no child here")
    )
    ex = Sudo()
    um.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", ())
    assert ex.calls[0][:2] == ["sudo", "--user=dev"]


# --- processes (items 1, 3) --------------------------------------------------------------


def _ps(*rows: str) -> Result:
    return Result(0, stdout="".join(f"{row}\n" for row in ("1 0 0 0::/init.scope", *rows)))


def _quiet(**seq: list[Result]) -> Sequenced:
    """An account with no process: pgrep finds none and ps lists only init."""
    answers: dict[tuple[str, ...], list[Result]] = {("pgrep",): [GONE], ("ps",): [PS_QUIET]}
    answers.update({tuple(k.split()): v for k, v in seq.items()})
    return Sequenced(seq=answers)


def _end(ex: FakeExecutor, **kw: object) -> None:
    um.end_processes(_ctx(ex), "dev", 1005, sleep=lambda s: None, **kw)  # type: ignore[arg-type]


def _ticking() -> dict[str, object]:
    ticks = iter(range(1000))
    return {"timeout": 3, "clock": lambda: float(next(ticks))}


def test_processes_are_killed_by_uid_until_none_is_left() -> None:
    ex = _quiet(**{"pgrep -u 1005": [YES, YES, GONE]})
    _end(ex)
    assert ex.calls[0] == ["sudo", "loginctl", "terminate-user", "dev"]
    kills = [c for c in ex.calls if c[:3] == ["sudo", "pkill", "-KILL"]]
    assert ["sudo", "pkill", "-KILL", "-u", "1005"] in kills
    assert ["sudo", "pkill", "-KILL", "-U", "1005"] in kills
    assert len(kills) == 6  # three rounds, effective and real uid each


def test_a_process_that_survives_the_deadline_is_an_error() -> None:
    with pytest.raises(AccountsError, match="still has processes"):
        _end(_quiet(pgrep=[YES]), **_ticking())


def test_a_process_listing_that_fails_is_an_error() -> None:
    with pytest.raises(AccountsError, match="list"):
        _end(_quiet(pgrep=[Result(3)]))


def test_the_listing_is_roots_own_so_a_hidden_proc_cannot_say_none() -> None:
    """With hidepid on /proc an unprivileged pgrep sees only its own processes."""
    ex = _quiet()
    _end(ex)
    assert ["sudo", "pgrep", "-u", "1005"] in ex.calls and ["pgrep", "-u", "1005"] not in ex.calls
    listing = ["sudo", "ps", "-ww", "-e"]
    listing += ["-o", "pid=", "-o", "euid=", "-o", "ruid=", "-o", "cgroup="]
    assert listing in ex.calls


def test_the_accounts_whole_slice_is_killed_every_round() -> None:
    ex = _quiet(**{"pgrep -u 1005": [YES, GONE]})
    _end(ex)
    slice_kill = ["sudo", "systemctl", "kill", "--signal=SIGKILL", "user-1005.slice"]
    assert ex.calls.count(slice_kill) == 2


SUBUID = Result(0, stdout="other:200000:65536\ndev:100000:65536\n1005:300000:10\n")


def test_a_process_under_a_subordinate_uid_is_the_accounts_and_is_killed() -> None:
    """A rootless container runs under uids of the account's /etc/subuid range."""
    ex = _quiet(
        **{"cat /etc/subuid": [SUBUID]},
        ps=[_ps("811 100123 100123 0::/system.slice/x.service", "812 0 300009 -"), PS_QUIET],
    )
    _end(ex)
    assert ["sudo", "cat", "/etc/subuid"] in ex.calls
    for sub in ("100123", "300009"):
        assert ["sudo", "pkill", "-KILL", "-u", sub] in ex.calls
        assert ["sudo", "pkill", "-KILL", "-U", sub] in ex.calls
    assert len([c for c in ex.calls if c[:2] == ["sudo", "ps"]]) == 2  # asked again


def test_another_accounts_subordinate_uids_are_left_alone() -> None:
    ex = _quiet(**{"cat /etc/subuid": [SUBUID]}, ps=[_ps("900 200001 200001 -", "901 165536 0 -")])
    _end(ex)
    assert not [c for c in ex.calls if c[:3] == ["sudo", "pkill", "-KILL"] and c[-1] != "1005"]


def test_a_subordinate_process_that_survives_is_an_error() -> None:
    ex = _quiet(**{"cat /etc/subuid": [SUBUID]}, ps=[_ps("811 100123 100123 -")])
    with pytest.raises(AccountsError, match="subordinate"):
        _end(ex, **_ticking())


def test_a_root_process_left_in_the_accounts_slice_is_not_taken_for_quiet() -> None:
    """What the account started through sudo before the right was removed runs as root,
    in the account's session."""
    in_slice = "77 0 0 0::/user.slice/user-1005.slice/session-3.scope"
    ex = _quiet(ps=[_ps(in_slice)], systemctl=[Result(1)])
    with pytest.raises(AccountsError, match=r"user-1005\.slice.*systemctl kill exit 1"):
        _end(ex, **_ticking())
    _end(_quiet(ps=[_ps(in_slice), PS_QUIET]))  # gone on the second look
    _end(_quiet(ps=[_ps("78 0 0 0::/user.slice/user-10050.slice/session-9.scope")]))


@pytest.mark.parametrize(
    "theirs",
    [
        # Another account made these under its own delegated control group.
        "0::/user.slice/user-1002.slice/user@1002.service/user-1005.slice/x",
        "0::/user.slice/user-1002.slice/user@1002.service/x,0::/user.slice/user-1005.slice",
        "0::/user.slice/user-1002.slice/user@1002.service/x:/user.slice/user-1005.slice/y",
    ],
)
def test_a_control_group_another_account_named_like_the_slice_is_not_the_slice(
    theirs: str,
) -> None:
    """Only the fixed place of the slice counts, never a name somewhere in the path:
    otherwise one account could make another's kill time out."""
    _end(_quiet(ps=[_ps(f"900 1002 1002 {theirs}")]), **_ticking())


def test_the_slice_itself_with_nothing_below_it_counts() -> None:
    with pytest.raises(AccountsError, match=r"1 of other users in user-1005\.slice"):
        _end(_quiet(ps=[_ps("77 0 0 0::/user.slice/user-1005.slice")]), **_ticking())


REFUSED = Result(1, stderr="sudo: a password is required\n")


def test_a_sudo_that_fails_for_pgrep_is_not_taken_for_no_process() -> None:
    """sudo's own failure is exit 1 too, the status pgrep gives for "none": root's
    process table, which raises when it cannot be read, has the last word."""
    ex = _quiet(pgrep=[REFUSED], ps=[_ps("640 1005 1005 0::/system.slice/cron.service")])
    with pytest.raises(AccountsError, match="under its own uid"):
        _end(ex, **_ticking())
    _end(_quiet(pgrep=[REFUSED], ps=[_ps("641 0 1005 -"), PS_QUIET]))  # real uid; then gone


def test_a_warning_from_sudo_does_not_make_a_quiet_account_an_error() -> None:
    """sudo can warn on standard error and still run the command."""
    warned = Result(1, stderr="sudo: unable to resolve host box: Name or service not known\n")
    _end(_quiet(pgrep=[warned]))


@pytest.mark.parametrize("ps", [Result(1), Result(0, stdout=""), Result(0, stdout="x y z\n")])
def test_a_process_table_that_cannot_be_read_is_an_error(ps: Result) -> None:
    with pytest.raises(AccountsError, match="process table"):
        _end(_quiet(ps=[ps]))


def test_no_subuid_file_means_no_subordinate_uids() -> None:
    ex = _quiet(**{"cat /etc/subuid": [Result(1)], "test -e /etc/subuid": [Result(1)]})
    _end(ex)


@pytest.mark.parametrize("cat", [Result(1), Result(0, stdout="dev:100000\n"),
                                 Result(0, stdout="1005:x:5\n")])
def test_a_subuid_file_that_cannot_be_read_is_an_error(cat: Result) -> None:
    with pytest.raises(AccountsError, match="/etc/subuid"):
        _end(_quiet(**{"cat /etc/subuid": [cat]}))


# --- delete (item 3) ---------------------------------------------------------------------


def test_delete_checks_userdel() -> None:
    with pytest.raises(AccountsError, match="userdel"):
        um.delete(_ctx(FakeExecutor(scripts={"userdel": Result(8)})), "dev")


def test_delete_checks_that_the_account_is_gone() -> None:
    with pytest.raises(AccountsError, match="still exists"):
        um.delete(_ctx(FakeExecutor()), "dev")  # getent still finds it
    assert um.delete(_ctx(FakeExecutor(scripts={"getent": Result(2)})), "dev") is None


def test_delete_returns_what_userdel_said_when_the_account_is_gone_all_the_same() -> None:
    """userdel(8): "12  can't remove home directory", after the passwd entry went."""
    said = Result(12, stderr="userdel: error removing directory /home/dev\n")
    ex = FakeExecutor(scripts={"userdel": said, "getent": Result(2)})
    left = um.delete(_ctx(ex), "dev")
    assert left is not None and "exit 12" in left and "/home/dev" in left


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


def test_the_stale_drop_ins_are_found_without_removing_any() -> None:
    """What a dry run announces is what the real run prunes: one decision."""
    ex = Sequenced(
        scripts={"find": Result(0, stdout="/etc/sudoers.d/devboost-old\n")},
        seq={
            ("cat", "/etc/sudoers.d/devboost-old"): [_rule("#1005")],
            ("id", "-u", "old"): [Result(0, stdout="2000\n")],
        },
    )
    assert um.stale_sudoers(_ctx(ex)) == ["old"]
    assert not [c for c in ex.calls if c[:2] == ["sudo", "rm"]]


@pytest.mark.parametrize(
    "text",
    [
        "#1005 ALL=(ALL) NOPASSWD: ALL\n#1005 ALL=(root) /usr/bin/x\n",  # a second rule
        "#1005 was this account's uid\n",  # a comment
        "#1005 ALL=(ALL) ALL\n",
        "#1005 ALL=(ALL) NOPASSWD: ALL\n\n",
    ],
)
def test_a_file_that_is_not_dev_boosts_own_line_is_left_and_named_whatever_uid_it_starts_with(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core import log

    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    ex = Sequenced(
        scripts={"find": Result(0, stdout="/etc/sudoers.d/devboost-old\n")},
        seq={
            ("cat", "/etc/sudoers.d/devboost-old"): [Result(0, stdout=text)],
            ("id", "-u", "old"): [Result(0, stdout="2000\n")],
        },
    )
    assert um.stale_sudoers(_ctx(ex)) == [] and not said  # what only reads says nothing
    assert um.prune_stale_sudoers(_ctx(ex)) == []
    assert not [c for c in ex.calls if c[:2] == ["sudo", "rm"]]
    assert len(said) == 1 and "/etc/sudoers.d/devboost-old" in said[0] and "left" in said[0]


DROPIN = "/etc/sudoers.d/devboost-dev"


def test_a_drop_in_that_is_not_there_reads_as_empty() -> None:
    ex = Sequenced(seq={("cat", DROPIN): [Result(1)], ("test", "-e", DROPIN): [Result(1)]})
    assert um.read_sudoers(_ctx(ex), "dev") == ""


def test_a_drop_in_that_is_there_and_cannot_be_read_is_never_read_as_none() -> None:
    ex = Sequenced(seq={("cat", DROPIN): [Result(1)], ("test", "-e", DROPIN): [Result(0)]})
    with pytest.raises(AccountsError, match="could not read /etc/sudoers.d/devboost-dev"):
        um.read_sudoers(_ctx(ex), "dev")


def test_a_drop_in_that_cannot_be_read_is_not_pruned() -> None:
    ex = Sequenced(
        scripts={"find": Result(0, stdout=f"{DROPIN}\n")},
        seq={("cat", DROPIN): [Result(1)], ("id", "-u", "dev"): [Result(1)]},
    )
    assert um.prune_stale_sudoers(_ctx(ex)) == []
    assert not [c for c in ex.calls if c[:2] == ["sudo", "rm"]]


@pytest.mark.parametrize(
    ("field", "locked"),
    [
        ("!$6$salt$hash", True), ("!!$6$salt$hash", True), ("$6$salt$hash", False),
        ("!", False), ("!!", False), ("*", False), ("!*", False), ("", False),
    ],
)
def test_only_a_hash_behind_the_mark_is_a_locked_password(field: str, locked: bool) -> None:
    """A key-only account has `!`, `!!` or `*` there: no password, nothing locked."""
    ex = Sequenced(seq={("getent", "shadow", "dev"): [
        Result(0, stdout=f"dev:{field}:19900:0:99999:7::20000:\n")
    ]})
    assert um.lock_state(_ctx(ex), "dev") == (locked, "20000")
