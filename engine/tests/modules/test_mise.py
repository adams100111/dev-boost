"""`ensure_node` and the modules that need Node; mise on an account with no `gh`."""

from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core import log
from devboost.core.errors import HostStepRequired, InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import AccountExecutor, FakeExecutor, Result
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


# --- a `mise use -g` that fails is an error, where it happens ----------------------------


def test_a_node_that_cannot_be_installed_is_an_error_here_not_a_missing_npx_later() -> None:
    """On a minimal Ubuntu arm64, `mise use -g node@lts` fails ("libatomic.so.1: cannot
    open shared object file"); the modules that need Node must not go on without it."""
    ex = FakeExecutor(scripts={"mise": Result(1)})
    with pytest.raises(InstallError, match=r"mise use -g node@lts.*exit 1"):
        ensure_node(Ctx(LINUX, ex))


def test_an_nvm_default_that_mise_cannot_pin_is_said_and_the_install_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """nvm's default is often an alias (`lts/*`, `node`), which is no mise version."""
    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    (tmp_path / ".nvm" / "alias").mkdir(parents=True)
    (tmp_path / ".nvm" / "alias" / "default").write_text("lts/*\n", encoding="utf-8")
    ex = FakeExecutor(scripts={"mise": Result(1)}, present={"mise"})
    Mise().install(Ctx(LINUX, ex))
    assert ["mise", "use", "-g", "node@lts/*"] in ex.calls
    assert any("node@lts/*" in m and "mise use -g" in m for m in said)


# --- the library Node's own binaries need is a host package ------------------------------

DEBIAN = OsInfo("ubuntu", "debian", "aarch64")
ARCH = OsInfo("arch", "arch", "x86_64")
APT = ["sudo", "apt-get", "install", "-y", "libatomic1"]
DNF = ["sudo", "dnf", "install", "-y", "libatomic"]


@pytest.mark.parametrize(
    ("os_info", "probe", "install"), [(DEBIAN, "dpkg", APT), (LINUX, "rpm", DNF)]
)
def test_roots_part_installs_nodes_library_when_it_is_missing(
    os_info: OsInfo, probe: str, install: list[str]
) -> None:
    missing = FakeExecutor(scripts={probe: Result(1)})
    Mise().host_setup(Ctx(os_info, missing))
    assert install in missing.calls
    there = FakeExecutor()
    Mise().host_setup(Ctx(os_info, there))
    assert install not in there.calls


def test_arch_has_the_library_in_its_base_system() -> None:
    ex = FakeExecutor(scripts={"pacman": Result(1)})
    Mise().host_setup(Ctx(ARCH, ex))
    assert ex.calls == []


def test_a_library_that_cannot_be_installed_stops_roots_part() -> None:
    ex = FakeExecutor(scripts={"dpkg": Result(1), "apt-get": Result(100)})
    with pytest.raises(InstallError, match="libatomic1"):
        Mise().host_setup(Ctx(DEBIAN, ex))


def test_a_self_run_installs_nodes_library_too() -> None:
    ex = FakeExecutor(scripts={"dpkg": Result(1)})
    Mise().install(Ctx(DEBIAN, ex))
    assert APT in ex.calls


def test_mise_is_not_done_while_nodes_library_is_missing() -> None:
    """mise went in on an earlier run, the library never did: install() has to run."""
    assert Mise().verify(Ctx(DEBIAN, FakeExecutor(present={"mise"}))) is True
    missing = FakeExecutor(scripts={"dpkg": Result(1)}, present={"mise"})
    assert Mise().verify(Ctx(DEBIAN, missing)) is False


def test_the_accounts_own_install_asks_for_no_root_once_root_did_its_part() -> None:
    inner = FakeExecutor(present={"mise"})  # dpkg says: installed
    Mise().install(Ctx(DEBIAN, AccountExecutor(inner, "mise")))
    assert not [c for c in inner.calls if c[0] == "sudo"]
    with pytest.raises(HostStepRequired):  # never a silent skip when root did not
        gone = FakeExecutor(scripts={"dpkg": Result(1)}, present={"mise"})
        Mise().install(Ctx(DEBIAN, AccountExecutor(gone, "mise")))
