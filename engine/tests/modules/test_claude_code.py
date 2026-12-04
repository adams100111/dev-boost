"""claude-code installs with Anthropic's native installer into ~/.local/bin.

No test here runs the installer or touches the network: every command goes to a fake.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core import log
from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules.claude_code import ClaudeCode
from tests.scripted import Scripted

FEDORA = OsInfo("fedora", "fedora", "x86_64")
MAC = OsInfo("macos", "macos", "aarch64")
TMP = "/tmp/tmp.devboost"
MKTEMP = {"mktemp": Result(0, stdout=f"{TMP}\n")}
DOWNLOAD = [
    "curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", f"{TMP}/install.sh",
    "https://claude.ai/install.sh",
]
CHECK = ["test", "-s", f"{TMP}/install.sh"]
RUN = ["bash", f"{TMP}/install.sh"]


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture
def warned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(log, "warn", seen.append)
    return seen


def test_install_runs_the_native_installer_only(warned: list[str]) -> None:
    """Downloaded over HTTPS into a private temp dir, then run: never piped into a shell.
    No npm and no mise command, and no Node needed to run the result."""
    ex = FakeExecutor(scripts=dict(MKTEMP))
    ClaudeCode().install(Ctx(os=FEDORA, ex=ex))
    assert ex.calls == [["mktemp", "-d"], DOWNLOAD, CHECK, RUN, ["rm", "-rf", TMP]]
    assert warned == []
    assert ClaudeCode.requires == ()
    assert ClaudeCode.description == "Claude Code CLI (native installer)."


def test_verify_checks_the_local_bin_path(tmp_path: Path) -> None:
    """A `claude` somewhere on PATH (npm under mise, Homebrew) is not the native one."""
    ctx = Ctx(os=FEDORA, ex=FakeExecutor(present={"claude"}))
    assert ClaudeCode().verify(ctx) is False
    native = tmp_path / ".local" / "bin" / "claude"
    native.parent.mkdir(parents=True)
    native.write_text("", encoding="utf-8")
    assert ClaudeCode().verify(Ctx(os=FEDORA, ex=FakeExecutor())) is True


def test_other_copy_is_reported_not_removed(warned: list[str]) -> None:
    ex = Scripted(
        scripts=dict(MKTEMP), present={"npm", "brew"},
        answers={("brew", "list", "--cask", "claude-code@latest"): Result(1)},
    )
    ClaudeCode().install(Ctx(os=MAC, ex=ex))
    assert ["npm", "ls", "-g", "@anthropic-ai/claude-code"] in ex.calls
    assert ["brew", "list", "--cask", "claude-code"] in ex.calls
    assert len(warned) == 2
    assert "npm uninstall -g @anthropic-ai/claude-code" in warned[0]
    assert warned[1].endswith("brew uninstall --cask claude-code")
    assert not any("uninstall" in c for c in ex.calls)


def test_the_latest_channel_cask_is_reported_with_its_own_command(warned: list[str]) -> None:
    """Homebrew has two casks; `claude-code@latest` is not found by asking for
    `claude-code`, and is not removed by uninstalling it."""
    ex = Scripted(
        scripts=dict(MKTEMP), present={"brew"},
        answers={("brew", "list", "--cask", "claude-code"): Result(1)},
    )
    ClaudeCode().install(Ctx(os=MAC, ex=ex))
    assert ["brew", "list", "--cask", "claude-code@latest"] in ex.calls
    assert len(warned) == 1
    assert warned[0].endswith("brew uninstall --cask claude-code@latest")


def test_no_other_copy_no_warning(warned: list[str]) -> None:
    ex = FakeExecutor(
        scripts={**MKTEMP, "npm": Result(1), "brew": Result(1)}, present={"npm", "brew"}
    )
    ClaudeCode().install(Ctx(os=MAC, ex=ex))
    assert warned == []


def test_homebrew_is_only_probed_on_macos(warned: list[str]) -> None:
    ex = FakeExecutor(scripts=dict(MKTEMP), present={"brew"})
    ClaudeCode().install(Ctx(os=FEDORA, ex=ex))
    assert not any(c[0] == "brew" for c in ex.calls)


def test_failed_installer_raises() -> None:
    ex = FakeExecutor(scripts={**MKTEMP, "bash": Result(1)})
    with pytest.raises(InstallError):
        ClaudeCode().install(Ctx(os=FEDORA, ex=ex))
    assert ex.calls[-1] == ["rm", "-rf", TMP]


def test_failed_download_never_runs_a_script() -> None:
    ex = FakeExecutor(scripts={**MKTEMP, "curl": Result(22)})
    with pytest.raises(InstallError):
        ClaudeCode().install(Ctx(os=FEDORA, ex=ex))
    assert not any(c[0] == "bash" for c in ex.calls)
