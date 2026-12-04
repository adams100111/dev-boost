from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from devboost.accounts.config import AccountsError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import usermgmt
from devboost.model import Ctx

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UBUNTU = OsInfo(distro="ubuntu", family="debian", arch="x86_64")
ARCH = OsInfo(distro="arch", family="arch", arch="x86_64")


def _ctx(os: OsInfo = FEDORA, **kw: object) -> Ctx:
    return Ctx(os=os, ex=FakeExecutor(**kw))  # type: ignore[arg-type]


def test_exists_true_when_getent_ok() -> None:
    ctx = _ctx(scripts={"getent": Result(0)})
    assert usermgmt.exists(ctx, "dev") is True
    assert ["getent", "passwd", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_exists_false_when_getent_fails() -> None:
    assert usermgmt.exists(_ctx(scripts={"getent": Result(2)}), "dev") is False


def test_uid_of_parses_id() -> None:
    ctx = _ctx(scripts={"id": Result(0, stdout="1005\n")})
    assert usermgmt.uid_of(ctx, "dev") == 1005


def test_admin_group_wheel_when_present() -> None:
    assert usermgmt.admin_group(_ctx(scripts={"getent": Result(0)})) == "wheel"


def test_admin_group_sudo_when_wheel_absent() -> None:
    assert usermgmt.admin_group(_ctx(scripts={"getent": Result(2)})) == "sudo"


def test_ensure_user_creates_with_home_and_shell_when_absent() -> None:
    ctx = _ctx(scripts={"getent": Result(2)})  # does not exist
    usermgmt.ensure_user(ctx, "dev", shell="/bin/bash")
    assert ["sudo", "useradd", "-m", "-s", "/bin/bash", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_ensure_user_noop_when_present() -> None:
    ctx = _ctx(scripts={"getent": Result(0)})  # exists
    usermgmt.ensure_user(ctx, "dev", shell="/bin/bash")
    assert not any("useradd" in c for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_lock_sets_password_lock_and_expiry() -> None:
    ctx = _ctx()
    usermgmt.lock(ctx, "dev")
    assert ["sudo", "usermod", "-L", "--expiredate", "1", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_delete_removes_home() -> None:
    ctx = _ctx(scripts={"getent": Result(2)})  # gone afterwards
    usermgmt.delete(ctx, "dev")
    assert ["sudo", "userdel", "-r", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_ensure_user_creates_with_explicit_home() -> None:
    ctx = _ctx(scripts={"getent": Result(2)})  # user absent
    usermgmt.ensure_user(ctx, "dev", shell="/bin/bash", home="/home/dev")
    assert ["sudo", "useradd", "-m", "-s", "/bin/bash", "-d", "/home/dev", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_sudoers_content_none_for_basic_tiers() -> None:
    assert usermgmt.sudoers_content("dev", "none", ()) is None
    assert usermgmt.sudoers_content("dev", "full", ()) is None


def test_sudoers_content_nopasswd() -> None:
    assert usermgmt.sudoers_content("dev", "nopasswd", ()) == "dev ALL=(ALL) NOPASSWD: ALL\n"


def test_sudoers_content_allowlist() -> None:
    out = usermgmt.sudoers_content("dev", "allowlist", ("/usr/bin/systemctl restart x",))
    assert out == "dev ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart x\n"


def test_sudoers_path_is_dot_free() -> None:
    assert usermgmt.sudoers_path("dev") == "/etc/sudoers.d/devboost-dev"


def test_write_sudoers_validates_then_atomically_moves() -> None:
    ctx = _ctx(scripts={"visudo": Result(0)})
    usermgmt.write_sudoers(ctx, "dev", "dev ALL=(ALL) NOPASSWD: ALL\n")
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert any(c[:2] == ["sudo", "tee"] for c in calls)            # staged write
    assert any(c[1] == "visudo" and "-cf" in c for c in calls)     # validated
    assert any(c[1] == "chmod" and "0440" in c for c in calls)     # mode
    assert any(c[1] == "mv" and c[-1] == "/etc/sudoers.d/devboost-dev" for c in calls)


def test_write_sudoers_raises_on_invalid() -> None:
    ctx = _ctx(scripts={"visudo": Result(1, stderr="parse error")})
    with pytest.raises(AccountsError, match="sudoers"):
        usermgmt.write_sudoers(ctx, "dev", "garbage\n")
    # never moved into place:
    assert not any(c[1:2] == ["mv"] for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_slice_dropin_text_none_when_all_unset() -> None:
    assert usermgmt.slice_dropin_text(None, None, None) is None


def test_slice_dropin_text_includes_only_set_knobs() -> None:
    text = usermgmt.slice_dropin_text("4G", "50%", 200)
    assert text is not None
    assert "[Slice]" in text
    assert "MemoryMax=4G" in text
    assert "MemoryHigh=" in text          # ~90% derived
    assert "CPUQuota=50%" in text
    assert "TasksMax=200" in text
    text2 = usermgmt.slice_dropin_text(None, "25%", None)
    assert text2 is not None
    assert "MemoryMax" not in text2 and "CPUQuota=25%" in text2


def test_set_slice_writes_dropin_reloads_and_sets_property() -> None:
    ctx = _ctx()
    usermgmt.set_slice(ctx, 1005, ram="4G", cpu="50%", tasks=200)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert any(c[1] == "install" and c[-1].endswith("user-1005.slice.d") for c in calls)
    assert any(c[1] == "tee" and c[-1].endswith("50-devboost.conf") for c in calls)
    assert ["sudo", "systemctl", "daemon-reload"] in calls
    assert any(c[1:4] == ["systemctl", "set-property", "user-1005.slice"] for c in calls)


CONTROL = "/etc/systemd/system.control/user-1005.slice.d"
DROPIN = "/etc/systemd/system/user-1005.slice.d/50-devboost.conf"
RELOAD = ["sudo", "systemctl", "daemon-reload"]


def _capped(text: str | None, **scripts: Result) -> Ctx:
    """A slice whose dev-boost drop-in holds *text* (None: there is none). Every
    `test -e` answers yes: systemd's own file for each property is there, whoever
    ran the `systemctl set-property` that wrote it."""
    had = Result(1) if text is None else Result(0, stdout=text)
    return _ctx(scripts={"cat": had, **scripts})


ALL_CAPS = usermgmt.slice_dropin_text("4G", "50%", 200)


def _did(ctx: Ctx) -> list[list[str]]:
    return [c for c in ctx.ex.calls if c[:2] != ["sudo", "cat"]]  # type: ignore[attr-defined]


def test_set_slice_reads_its_own_drop_in_through_root_before_it_changes_it() -> None:
    ctx = _capped(ALL_CAPS)
    usermgmt.set_slice(ctx, 1005, ram=None, cpu="50%", tasks=None)
    assert ctx.ex.calls[0] == ["sudo", "cat", DROPIN]  # type: ignore[attr-defined]


def test_set_slice_with_no_cap_clears_what_an_earlier_apply_set() -> None:
    """Caps taken out of users.toml have to leave the account that already has them."""
    ctx = _capped(ALL_CAPS)
    usermgmt.set_slice(ctx, 1005, ram=None, cpu=None, tasks=None)
    usermgmt.clear_slice(cleared := _ctx(), 1005)
    assert _did(ctx) == cleared.ex.calls != []  # type: ignore[attr-defined]


def test_set_slice_with_no_cap_leaves_an_account_dev_boost_never_capped_alone() -> None:
    """No drop-in of dev-boost's. The file under system.control is then what an admin's
    own `systemctl set-property user-1005.slice TasksMax=50` wrote: it stays, and so
    do the distribution's defaults for a user slice."""
    ctx = _capped(None)
    usermgmt.set_slice(ctx, 1005, ram=None, cpu=None, tasks=None)
    assert not _did(ctx)


def test_set_slice_takes_off_only_the_caps_its_own_drop_in_names() -> None:
    """dev-boost had set CPUQuota; TasksMax under system.control is the admin's."""
    ctx = _capped("[Slice]\nCPUQuota=50%\n")
    usermgmt.set_slice(ctx, 1005, ram=None, cpu=None, tasks=None)
    assert _did(ctx) == [
        ["sudo", "rm", "-f", DROPIN],
        ["sudo", "rm", "-f", f"{CONTROL}/50-CPUQuota.conf"],
        RELOAD,
        ["sudo", "systemctl", "set-property", "--runtime", "user-1005.slice", "CPUQuota="],
    ]


def test_set_slice_leaves_an_admins_cap_alone_when_it_sets_another() -> None:
    for had in (None, "[Slice]\nCPUQuota=25%\n"):
        ctx = _capped(had)
        usermgmt.set_slice(ctx, 1005, ram=None, cpu="50%", tasks=None)
        assert not any(c[1] == "rm" or "--runtime" in c for c in _did(ctx))


def test_a_dropped_cap_is_taken_off_even_when_the_new_caps_cannot_be_set() -> None:
    """The drop-in was rewritten without it: nothing else would say it was dev-boost's."""
    ctx = _capped(ALL_CAPS, systemctl=Result(1))
    with pytest.raises(AccountsError, match="resource caps"):
        usermgmt.set_slice(ctx, 1005, ram="4G", cpu="50%", tasks=None)
    assert ["sudo", "rm", "-f", f"{CONTROL}/50-TasksMax.conf"] in _did(ctx)


def test_clear_slice_removes_what_set_property_made_persistent_then_resets() -> None:
    """`systemctl set-property` without --runtime writes one file per property under
    system.control; left there they bring the caps back at the next boot."""
    ctx = _ctx()
    usermgmt.clear_slice(ctx, 1005)
    assert ctx.ex.calls == [  # type: ignore[attr-defined]
        ["sudo", "rm", "-f", DROPIN],
        ["sudo", "rm", "-f", f"{CONTROL}/50-MemoryHigh.conf", f"{CONTROL}/50-MemoryMax.conf",
         f"{CONTROL}/50-CPUQuota.conf", f"{CONTROL}/50-TasksMax.conf"],
        RELOAD,
        ["sudo", "systemctl", "set-property", "--runtime", "user-1005.slice",
         "MemoryHigh=", "MemoryMax=", "CPUQuota=", "TasksMax="],
    ]


def test_set_slice_clears_only_the_caps_that_were_dropped() -> None:
    ctx = _capped(ALL_CAPS)
    usermgmt.set_slice(ctx, 1005, ram=None, cpu="50%", tasks=None)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "rm", "-f", DROPIN] not in calls  # it was just written
    dropped = ["sudo", "rm", "-f", f"{CONTROL}/50-MemoryHigh.conf",
               f"{CONTROL}/50-MemoryMax.conf", f"{CONTROL}/50-TasksMax.conf"]
    reset = ["sudo", "systemctl", "set-property", "--runtime", "user-1005.slice",
             "MemoryHigh=", "MemoryMax=", "TasksMax="]
    kept = ["sudo", "systemctl", "set-property", "user-1005.slice", "CPUQuota=50%"]
    assert calls.index(kept) < calls.index(dropped) < calls.index(reset)
    assert calls[calls.index(dropped) + 1] == RELOAD


def test_set_slice_with_every_cap_clears_nothing() -> None:
    ctx = _ctx()
    usermgmt.set_slice(ctx, 1005, ram="4G", cpu="50%", tasks=200)
    assert not any(c[1] == "rm" or "--runtime" in c for c in ctx.ex.calls)  # type: ignore[attr-defined]


REVERT = ["sudo", "systemctl", "revert", "user-1005.slice"]


def test_revert_slice_asks_systemd_to_drop_everything_set_for_the_uid() -> None:
    ctx = _ctx()
    usermgmt.revert_slice(ctx, 1005)
    assert ctx.ex.calls == [REVERT]  # type: ignore[attr-defined]


def test_a_revert_that_fails_and_leaves_something_is_an_error() -> None:
    ctx = _ctx(scripts={"systemctl": Result(1)})  # `test -e` answers: still there
    with pytest.raises(AccountsError, match="revert"):
        usermgmt.revert_slice(ctx, 1005)


def test_a_revert_that_fails_with_nothing_left_is_not_an_error() -> None:
    ctx = _ctx(scripts={"systemctl": Result(1), "test": Result(1)})
    usermgmt.revert_slice(ctx, 1005)
    assert ["sudo", "test", "-e", CONTROL] in ctx.ex.calls  # type: ignore[attr-defined]


def test_clear_slice_removes_and_resets() -> None:
    ctx = _ctx()
    usermgmt.clear_slice(ctx, 1005)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert any(c[1] == "rm" and c[-1].endswith("50-devboost.conf") for c in calls)
    assert ["sudo", "systemctl", "daemon-reload"] in calls
    assert any(c[1:3] == ["systemctl", "set-property"] and "--runtime" in c for c in calls)


def test_fstype_of_reads_findmnt() -> None:
    ctx = _ctx(scripts={"findmnt": Result(0, stdout="btrfs\n")})
    assert usermgmt.fstype_of(ctx, "/home/dev") == "btrfs"


def test_set_quota_btrfs_enables_and_limits() -> None:
    ctx = _ctx(scripts={"findmnt": Result(0, stdout="btrfs\n")})
    status = usermgmt.set_quota(ctx, "dev", "/home/dev", "20G")
    assert status == "enforced"
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert any(c[1:3] == ["btrfs", "quota"] and "enable" in c for c in calls)
    assert any(c[1:4] == ["btrfs", "qgroup", "limit"] and c[-1] == "/home/dev" for c in calls)


def test_set_quota_ext4_skips_when_not_active() -> None:
    # findmnt -> ext4; quotaon returns non-zero -> skipped, never fails.
    ctx = _ctx(scripts={"findmnt": Result(0, stdout="ext4\n"), "quotaon": Result(1)})
    status = usermgmt.set_quota(ctx, "dev", "/home/dev", "20G")
    assert status.startswith("skipped:")
    assert not any("setquota" in c for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_set_quota_ext4_enforces_when_active() -> None:
    ctx = _ctx(scripts={"findmnt": Result(0, stdout="ext4\n"), "quotaon": Result(0)},
               present={"setquota"})
    status = usermgmt.set_quota(ctx, "dev", "/home/dev", "20G")
    assert status == "enforced"
    assert any(c[1] == "setquota" and "20G" in c for c in ctx.ex.calls)  # type: ignore[attr-defined]


_EXT4_QUOTA_ON = {"findmnt": Result(0, stdout="ext4\n"), "quotaon": Result(0)}


@pytest.mark.parametrize(
    ("os_info", "package"),
    [(FEDORA, "quota"), (UBUNTU, "quota")],
    ids=["fedora", "debian"],
)
def test_quota_install_uses_quota_on_fedora_and_debian(os_info: OsInfo, package: str) -> None:
    ctx = _ctx(os_info, scripts=dict(_EXT4_QUOTA_ON))  # no `setquota` on PATH
    assert usermgmt.set_quota(ctx, "dev", "/home/dev", "20G") == "enforced"
    installs = [c for c in ctx.ex.calls if "install" in c or "-S" in c]  # type: ignore[attr-defined]
    assert len(installs) == 1 and installs[0][-1] == package


def test_quota_install_uses_quota_tools_on_arch() -> None:
    ctx = _ctx(ARCH, scripts=dict(_EXT4_QUOTA_ON))  # no `setquota` on PATH
    assert usermgmt.set_quota(ctx, "dev", "/home/dev", "20G") == "enforced"
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    installs = [c for c in calls if c[:2] == ["sudo", "pacman"]]
    assert len(installs) == 1 and installs[0][-1] == "quota-tools"
    assert not any("quota" in c for c in calls)  # never the Fedora/Debian name
    assert any(c[1] == "setquota" and "20G" in c for c in calls)


def test_quota_install_skipped_on_an_unsupported_os() -> None:
    ctx = _ctx(OsInfo("void", "unknown", "x86_64"), scripts=dict(_EXT4_QUOTA_ON))
    status = usermgmt.set_quota(ctx, "dev", "/home/dev", "20G")
    assert status.startswith("skipped: cannot install quota tools")
    assert not any("setquota" in c for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_set_quota_unsupported_fs_skips() -> None:
    ctx = _ctx(scripts={"findmnt": Result(0, stdout="overlay\n")})
    assert usermgmt.set_quota(ctx, "dev", "/home/dev", "20G").startswith("skipped:")


def test_ensure_user_raises_on_useradd_failure() -> None:
    ctx = _ctx(scripts={"getent": Result(2), "useradd": Result(1)})
    with pytest.raises(AccountsError, match="useradd failed for 'dev'"):
        usermgmt.ensure_user(ctx, "dev", shell="/bin/bash")


def test_add_admin_group_raises_on_usermod_failure() -> None:
    ctx = _ctx(scripts={"usermod": Result(1)})
    with pytest.raises(AccountsError, match="failed adding 'dev' to admin group"):
        usermgmt.add_admin_group(ctx, "dev")


def test_set_slice_raises_on_set_property_failure() -> None:
    ctx = _ctx(scripts={"systemctl": Result(1)})
    with pytest.raises(AccountsError, match="failed applying resource caps to user-1005.slice"):
        usermgmt.set_slice(ctx, 1005, ram="4G", cpu=None, tasks=None)


# --- authorized_keys: written by the account itself, never by root ------------------


class _Stdin(FakeExecutor):
    """Records the stdin and timeout of every call, index-aligned with ``calls``."""

    def __init__(self, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.stdins: list[str | None] = []
        self.timeouts: list[float | None] = []

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        self.stdins.append(kw.get("stdin"))
        self.timeouts.append(kw.get("timeout"))
        return super().run(argv, **kw)


KEYS = ("ssh-ed25519 AAAAC3Nza faisal@laptop", "ssh-ed25519 AAAAC3Nzb noura@desk")


def _key_write(user: str = "dev") -> _Stdin:
    ex = _Stdin()
    usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), user, KEYS)
    return ex


def test_authorized_keys_are_written_as_the_account_with_keys_on_stdin() -> None:
    ex = _key_write()
    # One command, and root is not its user: a planted `~/.ssh/authorized_keys ->
    # /etc/shadow` is then refused by the kernel instead of followed by root.
    assert len(ex.calls) == 1
    call = ex.calls[0]
    assert call[:5] == ["sudo", "--user=dev", "-H", "/bin/sh", "-c"]
    assert call[6:] == ["sh"]  # nothing of the caller's is an argument or shell text
    assert ex.stdins == ["\n".join(KEYS) + "\n"]
    assert not [arg for arg in call if "AAAAC3Nz" in arg]  # no key in argv


def test_the_keys_go_to_the_passwd_home_not_a_path_built_from_the_name() -> None:
    # `sudo -H` sets HOME from the passwd entry, so an adopted account whose home is
    # not /home/<name> gets its keys where sshd looks for them.
    call = _key_write("ops").calls[0]
    assert '"$HOME/.ssh"' in call[5]
    assert not [arg for arg in call if "/home" in arg]


def test_the_key_script_looks_its_tools_up_on_the_system_path_only() -> None:
    script = _key_write().calls[0][5]
    assert script.startswith("PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin;")
    assert ".local/bin" not in script


def test_the_key_write_has_a_timeout() -> None:
    ex = _key_write()
    assert ex.timeouts[0] and ex.timeouts[0] <= 120


def test_root_runs_nothing_by_path_inside_the_accounts_ssh_dir() -> None:
    ex = _key_write()
    as_root = [c for c in ex.calls if c[:2] != ["sudo", "--user=dev"]]
    assert as_root == []
    assert not [c for c in ex.calls if {"tee", "chown", "install"} & set(c)]


def test_a_refused_write_is_reported_not_ignored() -> None:
    # e.g. the kernel refusing a link that points at a file the account cannot write
    ex = _Stdin(scripts={"sudo": Result(1, stderr="sh: cannot create: Permission denied")})
    with pytest.raises(AccountsError, match="authorized_keys"):
        usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", KEYS)


def test_a_key_write_that_hangs_is_reported_as_timed_out() -> None:
    ex = _Stdin(scripts={"sudo": Result(124, stderr="sudo: timed out after 30s")})
    with pytest.raises(AccountsError, match="timed out"):
        usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", KEYS)


def test_the_accounts_stderr_is_made_printable_in_the_error() -> None:
    hostile = "\x1b[2J\x1b]0;owned\x07denied\nok dev: created\n" + "z" * 5000
    ex = _Stdin(scripts={"sudo": Result(1, stderr=hostile)})
    with pytest.raises(AccountsError) as err:
        usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", KEYS)
    text = str(err.value)
    assert "denied" in text and "\x1b" not in text and "\x07" not in text
    assert "\n" not in text and len(text) < 600


# The script itself, run for real as this test's user with HOME in tmp_path: what the
# account planted in ~/.ssh must neither hang the write nor be followed.


def _write_for_real(home: Path) -> subprocess.CompletedProcess[str]:
    argv = _key_write().calls[0]
    env = {"HOME": str(home), "PATH": "/nonexistent"}
    return subprocess.run(  # noqa: S603
        argv[3:], input="\n".join(KEYS) + "\n", env=env, capture_output=True, text=True,
        timeout=20, check=False,
    )


def _written(home: Path) -> Path:
    target = home / ".ssh" / "authorized_keys"
    assert target.is_file() and not target.is_symlink()
    assert target.read_text(encoding="utf-8") == "\n".join(KEYS) + "\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE((home / ".ssh").stat().st_mode) == 0o700
    assert [p.name for p in (home / ".ssh").iterdir()] == ["authorized_keys"]  # no temp left
    return target


def test_first_run_creates_the_directory_and_the_file(tmp_path: Path) -> None:
    assert _write_for_real(tmp_path).returncode == 0
    _written(tmp_path)


def test_a_fifo_named_authorized_keys_is_replaced_not_opened(tmp_path: Path) -> None:
    (tmp_path / ".ssh").mkdir()
    os.mkfifo(tmp_path / ".ssh" / "authorized_keys")  # opening it for writing blocks forever
    assert _write_for_real(tmp_path).returncode == 0
    _written(tmp_path)


def test_a_link_named_authorized_keys_is_replaced_not_followed(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("untouched\n", encoding="utf-8")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "authorized_keys").symlink_to(elsewhere)
    assert _write_for_real(tmp_path).returncode == 0
    _written(tmp_path)
    assert elsewhere.read_text(encoding="utf-8") == "untouched\n"


def test_an_existing_file_is_replaced(tmp_path: Path) -> None:
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "authorized_keys").write_text("ssh-ed25519 OLD\n", encoding="utf-8")
    assert _write_for_real(tmp_path).returncode == 0
    _written(tmp_path)


@pytest.mark.parametrize(
    "planted", ["ssh-is-a-file", "keys-is-a-directory", "keys-links-a-directory"]
)
def test_what_cannot_be_written_fails_and_leaves_no_temp_file(
    tmp_path: Path, planted: str
) -> None:
    ssh = tmp_path / ".ssh"
    if planted == "ssh-is-a-file":
        ssh.write_text("not a directory\n", encoding="utf-8")
    else:
        ssh.mkdir()
        (tmp_path / "real").mkdir()
        if planted == "keys-is-a-directory":
            (ssh / "authorized_keys").mkdir()
        else:
            (ssh / "authorized_keys").symlink_to(tmp_path / "real")
    done = _write_for_real(tmp_path)
    assert done.returncode != 0
    assert not list(tmp_path.rglob("authorized_keys.*"))
    if planted != "ssh-is-a-file":
        assert list((tmp_path / "real").iterdir()) == []  # nothing was moved into it


def test_a_home_made_before_the_user_is_handed_to_the_user() -> None:
    # useradd -m leaves a directory that already exists (the btrfs subvolume root made
    # first) owned by root, and the account must be able to create ~/.ssh in it.
    ctx = _ctx(scripts={"getent": Result(2)})
    usermgmt.ensure_user(ctx, "dev", shell="/bin/bash", home="/home/dev")
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    useradd = ["sudo", "useradd", "-m", "-s", "/bin/bash", "-d", "/home/dev", "dev"]
    chown = ["sudo", "chown", "-h", "dev:", "/home/dev"]
    assert calls.index(useradd) < calls.index(chown)


def test_a_failed_handover_of_the_home_is_reported() -> None:
    ctx = _ctx(scripts={"getent": Result(0), "chown": Result(1)})
    with pytest.raises(AccountsError, match="/home/dev"):
        usermgmt.ensure_user(ctx, "dev", shell="/bin/bash", home="/home/dev")


def test_without_an_explicit_home_nothing_is_chowned() -> None:
    ctx = _ctx(scripts={"getent": Result(2)})
    usermgmt.ensure_user(ctx, "dev", shell="/bin/bash")
    assert not [c for c in ctx.ex.calls if "chown" in c]  # type: ignore[attr-defined]


# --- names with a dot, and system accounts -------------------------------------------


def test_sudoers_path_has_no_dot_for_a_dotted_name() -> None:
    # sudoers(5) skips drop-ins whose name contains a '.': the rule would never load.
    path = usermgmt.sudoers_path("john.doe")
    assert path == "/etc/sudoers.d/devboost-john%2Edoe"
    assert "." not in path.rsplit("/", 1)[1]
    assert usermgmt.sudoers_path("john-doe") != usermgmt.sudoers_path("john.doe")


@pytest.mark.parametrize(
    ("answer", "floor"),
    [
        (Result(0, stdout="UID_MIN\t\t\t 1000\n"), 1000),
        (Result(0, stdout="UID_MIN 500\n"), 500),
        (Result(0, stdout="  UID_MIN   0x200\n"), 512),
        (Result(1), 1000),  # no such line, or no such file
        (Result(0, stdout="UID_MIN\n"), 1000),
        (Result(0, stdout="UID_MIN lots\n"), 1000),
    ],
)
def test_uid_min_is_read_from_login_defs_with_1000_as_the_default(
    answer: Result, floor: int
) -> None:
    ctx = _ctx(scripts={"grep": answer})
    assert usermgmt.uid_min(ctx) == floor
    assert ctx.ex.calls[0][-1] == "/etc/login.defs"  # type: ignore[attr-defined]


def test_root_is_a_system_account_without_asking_the_system() -> None:
    ctx = _ctx()
    assert "superuser" in (usermgmt.system_account_reason(ctx, "root") or "")
    assert ctx.ex.calls == []  # type: ignore[attr-defined]


def test_an_account_below_uid_min_is_a_system_account() -> None:
    low = _ctx(scripts={"id": Result(0, stdout="33\n"), "grep": Result(0, stdout="UID_MIN 1000\n")})
    assert "33" in (usermgmt.system_account_reason(low, "www-data") or "")
    regular = _ctx(scripts={"id": Result(0, stdout="1005\n"), "grep": Result(1)})
    assert usermgmt.system_account_reason(regular, "dev") is None
    absent = _ctx(scripts={"getent": Result(2)})
    assert usermgmt.system_account_reason(absent, "ghost") is None


# --- clearing a disk quota, also for a uid whose home `userdel -r` removed ----------------


def _mounts(fs: str, *, home: bool = False, **kw: object) -> Ctx:
    """`findmnt` as util-linux answers: nothing, exit 1, for a path that is not there.
    /home is a mount of *fs*; /home/dev is there only with *home*."""
    from tests.scripted import Scripted

    at = "/home/dev" if home else "/home"
    answers = {
        ("findmnt",): Result(1),
        ("findmnt", "-no", "FSTYPE", "--target", at): Result(0, stdout=f"{fs}\n"),
        ("findmnt", "-no", "TARGET", "--target", at): Result(0, stdout="/home\n"),
        **kw.pop("answers", {}),  # type: ignore[dict-item]
    }
    return Ctx(os=FEDORA, ex=Scripted(answers=answers, **kw))  # type: ignore[arg-type]


_CLEAR = ["sudo", "setquota", "-u", "1005", "0", "0", "0", "0", "/home"]


def test_clear_quota_finds_the_mount_from_the_parent_when_the_home_is_gone() -> None:
    ctx = _mounts("ext4", present={"setquota"})
    usermgmt.clear_quota(ctx, "1005", "/home/dev")
    assert _CLEAR in ctx.ex.calls  # type: ignore[attr-defined]


def test_clear_quota_raises_when_setquota_fails() -> None:
    ctx = _mounts("xfs", present={"setquota"}, answers={("setquota",): Result(3)})
    with pytest.raises(AccountsError, match="disk quota of 1005 on /home .*exit 3"):
        usermgmt.clear_quota(ctx, "1005", "/home/dev")


@pytest.mark.parametrize(
    "kw",
    [{"present": {"setquota"}, "answers": {("quotaon",): Result(1)}}, {"present": set()}],
    ids=["quota not enabled on the mount", "setquota not installed"],
)
def test_clear_quota_has_nothing_to_clear_where_set_quota_set_nothing(kw: dict) -> None:  # type: ignore[type-arg]
    ctx = _mounts("ext4", **kw)
    usermgmt.clear_quota(ctx, "1005", "/home/dev")
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert not any("setquota" in c for c in calls)
    assert not any("install" in c for c in calls)  # a delete installs nothing


def test_clear_quota_btrfs_leaves_a_home_that_is_gone_alone() -> None:
    ctx = _mounts("btrfs")
    usermgmt.clear_quota(ctx, "1005", "/home/dev")
    assert not any("btrfs" in c for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_clear_quota_btrfs_lifts_the_limit_of_a_home_that_is_there() -> None:
    ctx = _mounts("btrfs", home=True)
    usermgmt.clear_quota(ctx, "dev", "/home/dev")
    assert ["sudo", "btrfs", "qgroup", "limit", "none", "/home/dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_clear_quota_raises_when_findmnt_answers_for_no_directory() -> None:
    ctx = _ctx(scripts={"findmnt": Result(1)}, present={"setquota"})
    with pytest.raises(AccountsError, match="/home/dev"):
        usermgmt.clear_quota(ctx, "1005", "/home/dev")
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert calls[-1] == ["findmnt", "-no", "FSTYPE", "--target", "/"]
    assert not any("setquota" in c for c in calls)
