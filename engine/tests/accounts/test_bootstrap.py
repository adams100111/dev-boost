from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from devboost.accounts import bootstrap
from devboost.accounts.config import ManagedUser
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx

_WRAP = [
    "sudo", "-u", "dev", "-H", "sh", "-c",
    'PATH="$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH" exec "$@"', "sh",
]


def _user(**over: object) -> ManagedUser:
    base = dict(
        name="dev", enabled=True, shell="/bin/bash", lock_shell=False, linger=False,
        privilege="none", sudo_commands=(), ram=None, cpu=None, tasks=None, disk=None,
        ssh_authorized_keys=(), bootstrap_profiles=("terminal",),
    )
    base.update(over)
    return ManagedUser(**base)  # type: ignore[arg-type]


def test_bootstrap_demotes_unprivileged_commands_to_user(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Stub the heavy pipeline so the test asserts only the executor wiring.
    seen: dict[str, object] = {}

    def fake_run_profiles(c: Ctx, tokens: list[str], root: Path) -> None:
        seen["executor"] = type(c.ex).__name__
        seen["tokens"] = tokens
        c.ex.run(["chezmoi", "apply"])  # an unprivileged user-scoped command

    monkeypatch.setattr(bootstrap, "_run_profiles", fake_run_profiles)
    inner = FakeExecutor()
    ctx = Ctx(os=OsInfo("fedora", "fedora", "x86_64"), ex=inner)
    bootstrap.bootstrap_user(ctx, _user(), root=tmp_path)
    assert seen["executor"] == "DemotingExecutor"
    assert seen["tokens"] == ["terminal"]
    assert [*_WRAP, "chezmoi", "apply"] in inner.calls


def test_bootstrap_installs_what_root_already_has(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Root's PATH has `mise`; the new account has none. A module's "is it there?" check
    # must answer for the account, so the account's own install still runs.
    class _RootHasMise(FakeExecutor):
        def run(self, argv: Sequence[str], **kw: Any) -> Result:
            super().run(argv, **kw)
            return Result(1 if "command -v" in " ".join(argv) else 0)

    def fake_run_profiles(c: Ctx, tokens: list[str], root: Path) -> None:
        if not c.ex.which("mise"):
            c.ex.run(["sh", "-c", "curl https://mise.run | sh"])

    monkeypatch.setattr(bootstrap, "_run_profiles", fake_run_profiles)
    inner = _RootHasMise(present={"mise"})
    ctx = Ctx(os=OsInfo("fedora", "fedora", "x86_64"), ex=inner)
    bootstrap.bootstrap_user(ctx, _user(), root=tmp_path)
    assert [*_WRAP, "sh", "-c", "curl https://mise.run | sh"] in inner.calls
