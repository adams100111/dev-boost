from __future__ import annotations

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
    ctx = _ctx()
    usermgmt.delete(ctx, "dev")
    assert ["sudo", "userdel", "-r", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_ensure_user_creates_with_explicit_home() -> None:
    ctx = _ctx(scripts={"getent": Result(2)})  # user absent
    usermgmt.ensure_user(ctx, "dev", shell="/bin/bash", home="/home/dev")
    assert ["sudo", "useradd", "-m", "-s", "/bin/bash", "-d", "/home/dev", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_terminate_sessions_ignores_nonzero_exits() -> None:
    ctx = _ctx(scripts={"loginctl": Result(1), "pkill": Result(1)})
    usermgmt.terminate_sessions(ctx, "dev")  # must not raise
    assert ["sudo", "loginctl", "terminate-user", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "pkill", "-u", "dev"] in ctx.ex.calls  # type: ignore[attr-defined]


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


def test_set_slice_noop_when_all_unset() -> None:
    ctx = _ctx()
    usermgmt.set_slice(ctx, 1005, ram=None, cpu=None, tasks=None)
    assert ctx.ex.calls == []  # type: ignore[attr-defined]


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
    """Records the stdin of every call, index-aligned with ``calls``."""

    def __init__(self, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.stdins: list[str | None] = []

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        self.stdins.append(kw.get("stdin"))
        return super().run(argv, **kw)


KEYS = ("ssh-ed25519 AAAAC3Nza faisal@laptop", "ssh-ed25519 AAAAC3Nzb noura@desk")


def test_authorized_keys_are_written_as_the_account_with_keys_on_stdin() -> None:
    ex = _Stdin()
    usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", "/home/dev", KEYS)
    # One command, and root is not its user: a planted `~/.ssh/authorized_keys ->
    # /etc/shadow` is then refused by the kernel instead of followed by root.
    assert len(ex.calls) == 1
    call = ex.calls[0]
    assert call[:3] == ["sudo", "--user=dev", "-H"]
    assert call[-2:] == ["sh", "/home/dev/.ssh"]  # the directory is an argument…
    script = call[-3]
    assert "/home/dev" not in script and "dev" not in script  # …never shell text
    assert 'mkdir -p "$1"' in script  # first run: ~/.ssh does not exist yet
    assert 'chmod 700 "$1"' in script and 'chmod 600 "$1/authorized_keys"' in script
    assert ex.stdins == ["\n".join(KEYS) + "\n"]
    assert not [arg for arg in call if "AAAAC3Nz" in arg]  # no key in argv


def test_root_runs_nothing_by_path_inside_the_accounts_ssh_dir() -> None:
    ex = _Stdin()
    usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", "/home/dev", KEYS)
    as_root = [c for c in ex.calls if c[:2] != ["sudo", "--user=dev"]]
    assert as_root == []
    assert not [c for c in ex.calls if {"tee", "chown", "install"} & set(c)]


def test_a_refused_write_is_reported_not_ignored() -> None:
    # e.g. the kernel refusing a link that points at a file the account cannot write
    ex = _Stdin(scripts={"sudo": Result(1, stderr="sh: cannot create: Permission denied")})
    with pytest.raises(AccountsError, match="authorized_keys"):
        usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", "/home/dev", KEYS)


def test_no_keys_runs_nothing() -> None:
    ex = _Stdin()
    usermgmt.set_authorized_keys(Ctx(os=FEDORA, ex=ex), "dev", "/home/dev", ())
    assert ex.calls == []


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
