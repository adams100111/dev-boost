from __future__ import annotations

import pytest

from devboost.accounts import reconcile
from devboost.accounts.config import ManagedUser
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx

FEDORA = OsInfo("fedora", "fedora", "x86_64")
ARCH = OsInfo(distro="arch", family="arch", arch="x86_64")


def _ctx(os: OsInfo = FEDORA, **kw: object) -> Ctx:
    return Ctx(os=os, ex=FakeExecutor(**kw))  # type: ignore[arg-type]


def _user(**over: object) -> ManagedUser:
    base = dict(
        name="dev", enabled=True, shell="/bin/bash", lock_shell=False, linger=False,
        privilege="none", sudo_commands=(), ram="4G", cpu="50%", tasks=200, disk=None,
        ssh_authorized_keys=(), bootstrap_profiles=(),
    )
    base.update(over)
    return ManagedUser(**base)  # type: ignore[arg-type]


def test_apply_user_creates_and_caps() -> None:
    ctx = _ctx(scripts={"getent": Result(2), "id": Result(0, stdout="1005\n")})
    reconcile.apply_user(ctx, _user())
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "useradd", "-m", "-s", "/bin/bash", "dev"] in calls
    assert any(c[1:4] == ["systemctl", "set-property", "user-1005.slice"] for c in calls)


@pytest.mark.parametrize("os_info", [FEDORA, ARCH], ids=["fedora", "arch"])
def test_create_user_and_caps_on_arch_family(os_info: OsInfo) -> None:
    ctx = _ctx(os_info, scripts={"getent": Result(2), "id": Result(0, stdout="1005\n")})
    reconcile.apply_user(ctx, _user())
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "useradd", "-m", "-s", "/bin/bash", "dev"] in calls
    assert ["sudo", "tee", "/etc/systemd/system/user-1005.slice.d/50-devboost.conf"] in calls
    props = [c for c in calls if c[1:4] == ["systemctl", "set-property", "user-1005.slice"]]
    assert len(props) == 1
    assert props[0][4:] == [
        f"MemoryHigh={int(4 * 1024**3 * 0.9)}", "MemoryMax=4G", "CPUQuota=50%", "TasksMax=200",
    ]


def test_apply_user_nopasswd_writes_sudoers() -> None:
    ctx = _ctx(scripts={"getent": Result(2), "id": Result(0, stdout="1005\n"), "visudo": Result(0)})
    reconcile.apply_user(ctx, _user(privilege="nopasswd"))
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert any(c[1] == "mv" and c[-1] == "/etc/sudoers.d/devboost-dev" for c in calls)


def test_apply_user_disabled_locks_instead_of_creating() -> None:
    ctx = _ctx(scripts={"getent": Result(0), "id": Result(0, stdout="1005\n")})
    reconcile.apply_user(ctx, _user(enabled=False))
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "usermod", "-L", "--expiredate", "1", "dev"] in calls


def test_delete_user_tears_down_and_removes() -> None:
    ctx = _ctx(scripts={"id": Result(0, stdout="1005\n"), "findmnt": Result(0, stdout="ext4\n")})
    reconcile.delete_user(ctx, _user())
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "userdel", "-r", "dev"] in calls
    assert any(c[1] == "rm" and "sudoers.d/devboost-dev" in c[-1] for c in calls)
    assert any(c[1] == "rm" and "50-devboost.conf" in c[-1] for c in calls)


def test_apply_user_first_run_writes_keys_as_the_new_account() -> None:
    ctx = _ctx(scripts={"getent": Result(2), "id": Result(0, stdout="1005\n")})
    reconcile.apply_user(ctx, _user(ssh_authorized_keys=("ssh-ed25519 AAAA faisal@laptop",)))
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    useradd = ["sudo", "useradd", "-m", "-s", "/bin/bash", "dev"]
    keys = [c for c in calls if c[-1] == "/home/dev/.ssh"]
    assert len(keys) == 1 and keys[0][:3] == ["sudo", "--user=dev", "-H"]
    assert calls.index(useradd) < calls.index(keys[0])  # the account exists first
    assert not [c for c in calls if c[:2] == ["sudo", "tee"] and ".ssh" in c[-1]]
    assert not [c for c in calls if c[:2] == ["sudo", "chown"]]


class _Stdin(FakeExecutor):
    """Records the stdin of every call, index-aligned with ``calls``."""

    def __init__(self, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.stdins: list[str | None] = []

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        self.stdins.append(kw.get("stdin"))
        return super().run(argv, **kw)


def test_the_sudoers_line_names_the_account_by_uid_never_by_name() -> None:
    # sudoers reads an upper-case name as an alias (and ALL as everyone); a uid is neither.
    ex = _Stdin(scripts={"getent": Result(2), "id": Result(0, stdout="1005\n")})
    reconcile.apply_user(Ctx(os=FEDORA, ex=ex), _user(name="ADMIN", privilege="nopasswd"))
    staged = [i for i, c in enumerate(ex.calls) if c[:2] == ["sudo", "tee"] and "sudoers" in c[-1]]
    assert [ex.stdins[i] for i in staged] == ["#1005 ALL=(ALL) NOPASSWD: ALL\n"]
    assert any(c[-1] == "/etc/sudoers.d/devboost-ADMIN" for c in ex.calls)
