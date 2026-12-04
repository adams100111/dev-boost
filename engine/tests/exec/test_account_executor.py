"""The executors of an isolated account bootstrap: the child's (no way back to root) and
the root parent's (root itself, on the system PATH)."""

from __future__ import annotations

import pytest

from devboost.core.errors import HostStepRequired, InstallError
from devboost.core.osinfo import OsInfo
from devboost.core.runner import module_ctx
from devboost.exec.executor import AccountExecutor, FakeExecutor, RootExecutor
from devboost.model import Ctx

FEDORA = OsInfo("fedora", "fedora", "x86_64")


def test_the_account_executor_runs_commands_directly() -> None:
    inner = FakeExecutor(present={"mise"})
    ex = AccountExecutor(inner)
    assert ex.run(["mise", "install"]).ok
    assert inner.calls == [["mise", "install"]]  # no `sudo -u`, no shell wrapper
    assert ex.which("mise") and not ex.which("gh")


def test_a_root_request_in_the_child_raises_and_runs_nothing() -> None:
    inner = FakeExecutor()
    ex = AccountExecutor(inner).for_module("quota-tools")
    with pytest.raises(HostStepRequired) as exc:
        ex.run(["dnf", "install", "-y", "quota"], sudo=True)
    assert inner.calls == []
    assert isinstance(exc.value, InstallError)
    assert exc.value.module == "quota-tools"
    text = str(exc.value)
    assert "quota-tools" in text and "dnf install -y quota" in text
    assert "host-level" in text and "admin" in text


def test_the_runner_binds_each_modules_name_to_the_account_executor() -> None:
    ctx = Ctx(os=FEDORA, ex=AccountExecutor(FakeExecutor()))
    with pytest.raises(HostStepRequired, match="'caddy'"):
        module_ctx(ctx, "caddy", None).ex.run(["true"], sudo=True)


def test_the_runner_leaves_other_executors_alone() -> None:
    ex = FakeExecutor()
    assert module_ctx(Ctx(os=FEDORA, ex=ex), "caddy", None).ex is ex


def test_the_root_executor_is_root_itself_on_the_system_path() -> None:
    inner = FakeExecutor(present={"apt-get"})
    ex = RootExecutor(inner)
    ex.run(["apt-get", "update"], sudo=True)
    ex.run(["rm", "-f", "/etc/x"])
    assert inner.calls == [["apt-get", "update"], ["rm", "-f", "/etc/x"]]  # never `sudo …`
    assert ex.which("apt-get")


def test_the_root_executor_refuses_an_executor_it_cannot_confine() -> None:
    class Unscoped:
        pass

    with pytest.raises(TypeError, match="system_scoped"):
        RootExecutor(Unscoped())  # type: ignore[arg-type]
