"""Who a run is for: read from the passwd database by uid, never from ``SUDO_USER``."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from devboost.core.osinfo import OsInfo
from devboost.exec import invoker
from devboost.exec.executor import FakeExecutor
from devboost.model import Ctx

REAL_NAME = invoker.run_user_name  # the root conftest swaps it for the modules' tests
PASSWD = {
    0: SimpleNamespace(pw_name="root", pw_dir="/root"),
    1000: SimpleNamespace(pw_name="faisal", pw_dir="/home/faisal"),
}
UBUNTU = OsInfo("ubuntu", "debian", "x86_64")


@pytest.fixture
def as_uid(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(invoker, "run_user_name", REAL_NAME)
    monkeypatch.setattr("pwd.getpwuid", lambda uid: PASSWD[uid])
    monkeypatch.delenv("SUDO_UID", raising=False)

    def become(uid: int) -> None:
        monkeypatch.setattr("os.getuid", lambda: uid)
        monkeypatch.setattr("os.geteuid", lambda: uid)

    return become


@pytest.fixture
def reexecuted_admin(as_uid, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    """`sudo --user=faisal` run by root: the process is faisal's, sudo says root ran it."""
    as_uid(1000)
    monkeypatch.setenv("SUDO_USER", "root")
    monkeypatch.setenv("SUDO_UID", "0")
    monkeypatch.setenv("USER", "root")


def test_a_process_that_is_not_root_is_for_its_own_user(reexecuted_admin: None) -> None:
    assert invoker.run_user_name() == "faisal"


def test_root_under_sudo_is_for_the_uid_that_ran_sudo_whatever_sudo_user_says(  # type: ignore[no-untyped-def]
    as_uid, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_uid(0)
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setenv("SUDO_USER", "someone-else")
    assert invoker.run_user_name() == "faisal"


def test_root_in_its_own_right_is_for_root(as_uid, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    as_uid(0)
    monkeypatch.setenv("SUDO_USER", "faisal")  # a stale variable, no SUDO_UID
    assert invoker.run_user_name() == "root"


def test_a_uid_with_no_passwd_entry_is_nobody(as_uid) -> None:  # type: ignore[no-untyped-def]
    as_uid(4242)
    assert invoker.run_user() is None and invoker.run_user_name() == ""


def test_code_server_is_enabled_for_the_real_user(reexecuted_admin: None) -> None:
    from devboost.modules.code_server import CodeServer

    ex = FakeExecutor(present={"code-server"})
    CodeServer().install(Ctx(os=UBUNTU, ex=ex))
    assert ["sudo", "systemctl", "enable", "--now", "code-server@faisal"] in ex.calls
    assert not any("code-server@root" in " ".join(c) for c in ex.calls)


def test_docker_adds_the_real_user_to_its_group(reexecuted_admin: None) -> None:
    from devboost.modules.docker import Docker

    ex = FakeExecutor(present={"dockerd", "docker"})
    Docker().install(Ctx(os=OsInfo("fedora", "fedora", "x86_64"), ex=ex))
    assert ["sudo", "usermod", "-aG", "docker", "faisal"] in ex.calls
    assert ["sudo", "usermod", "-aG", "docker", "root"] not in ex.calls


def test_orca_serve_lingers_the_real_user(
    reexecuted_admin: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.modules.orca import OrcaServe

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DEVBOOST_ORCA_PAIRING_ADDRESS", "100.64.1.20")
    ex = FakeExecutor(present={"orca-ide"})
    OrcaServe().install(Ctx(os=OsInfo("fedora", "fedora", "x86_64"), ex=ex))
    assert ["sudo", "loginctl", "enable-linger", "faisal"] in ex.calls
    assert ["sudo", "loginctl", "enable-linger", "root"] not in ex.calls


def test_voxtype_gives_the_input_group_to_the_real_user(reexecuted_admin: None) -> None:
    from devboost.modules import voxtype

    assert voxtype._desktop_user() == "faisal"


def test_agent_sudo_is_for_the_real_user(reexecuted_admin: None) -> None:
    from devboost.modules import server

    assert server._current_user() == "faisal"


# --- sudo names an invoker nobody is: an error, never root instead -----------------------


def test_root_under_sudo_for_a_uid_nobody_has_is_an_error_not_root(  # type: ignore[no-untyped-def]
    as_uid, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted user, or a directory that is down: acting for root instead would
    enable code-server@root and read root's keys."""
    as_uid(0)
    monkeypatch.setenv("SUDO_UID", "4242")
    for ask in (invoker.sudo_invoker, invoker.run_user, invoker.run_user_name):
        with pytest.raises(invoker.UnknownInvoker, match="4242"):
            ask()
    from devboost.modules.code_server import CodeServer

    ex = FakeExecutor(present={"code-server"})
    with pytest.raises(invoker.UnknownInvoker):
        CodeServer().install(Ctx(os=UBUNTU, ex=ex))
    assert not any("code-server@" in " ".join(c) for c in ex.calls)


@pytest.mark.parametrize("sudo_uid", [None, "0", "abc"])
def test_root_with_no_other_invoker_is_root_in_its_own_right(  # type: ignore[no-untyped-def]
    as_uid, monkeypatch: pytest.MonkeyPatch, sudo_uid: str | None
) -> None:
    as_uid(0)
    if sudo_uid is not None:
        monkeypatch.setenv("SUDO_UID", sudo_uid)
    assert invoker.sudo_invoker() is None and invoker.run_user_name() == "root"
