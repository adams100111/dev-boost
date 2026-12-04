"""`ensure_node` and the modules that need Node; mise on an account with no `gh`."""

from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core import log
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules import _lsp, _zed
from devboost.modules._lsp import LspModule
from devboost.modules.mise import _GH_CREDENTIAL_KEY, Mise, ensure_node

LINUX = OsInfo("fedora", "fedora", "x86_64")
NODE = ["mise", "use", "-g", "node@lts"]


def test_ensure_node_installs_only_when_missing() -> None:
    missing = FakeExecutor()
    ensure_node(Ctx(LINUX, missing))
    assert missing.calls == [NODE]
    present = FakeExecutor(present={"node"})
    ensure_node(Ctx(LINUX, present))
    assert present.calls == []


class _Lsp(LspModule):
    name = "t-lsp"
    servers_file = "t.tsv"


@pytest.mark.parametrize(("spec", "wants_node"), [
    ("npm:intelephense@1.12.0", True),
    ("aqua:artempyanykh/marksman@2026-02-08", False),
])
def test_npm_backed_lsp_ensures_node(
    monkeypatch: pytest.MonkeyPatch, spec: str, wants_node: bool
) -> None:
    monkeypatch.setattr(_lsp, "read_servers", lambda _file: [("lang", "server", spec)])
    monkeypatch.setattr(_zed, "refresh_after_lsp", lambda *_a: None)
    ex = FakeExecutor()
    _Lsp().install(Ctx(LINUX, ex))
    server = ["mise", "use", "-g", spec]
    assert server in ex.calls
    if wants_node:
        assert ex.calls.index(NODE) < ex.calls.index(server)
    else:
        assert NODE not in ex.calls


def test_npm_backed_lsp_leaves_an_existing_node_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = "npm:intelephense@1.12.0"
    monkeypatch.setattr(_lsp, "read_servers", lambda _file: [("lang", "server", spec)])
    monkeypatch.setattr(_zed, "refresh_after_lsp", lambda *_a: None)
    ex = FakeExecutor(present={"node"})  # e.g. web-runtimes' node@22
    _Lsp().install(Ctx(LINUX, ex))
    assert NODE not in ex.calls


def test_mise_install_without_gh_skips_the_credential_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh account has no `gh` and no GitHub token: mise still installs, and does not
    point itself at a command that cannot run."""
    lines: list[str] = []
    monkeypatch.setattr(log, "info", lines.append)
    ex = FakeExecutor(scripts={"mise": Result(1)}, present={"mise"})  # setting unset
    Mise().install(Ctx(LINUX, ex))
    assert not [c for c in ex.calls if c[:2] == ["mise", "settings"]]
    assert len([line for line in lines if _GH_CREDENTIAL_KEY in line]) == 1
