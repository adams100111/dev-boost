"""runner-account-config: pinned agent CLIs, auto-update off, the runner finish rule.

Nothing here installs anything or calls the network: commands go to a fake, files live
under a temporary HOME.
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from devboost.core.errors import ConfigError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.media.catalog import agent_cli_pins
from devboost.model import Ctx
from devboost.modules.runner_account_config import WORKSTATION_HEADING, RunnerAccountConfig

FEDORA = OsInfo("fedora", "fedora", "x86_64")
REPO = Path(__file__).resolve().parents[3]
SOURCES = {
    ".claude/CLAUDE.md": REPO / "dotfiles" / "private_dot_claude" / "CLAUDE.md",
    ".codex/AGENTS.md": REPO / "dotfiles" / "private_dot_codex" / "AGENTS.md",
}
RUNNER_TEXT = (REPO / "data" / "runner" / "finish-branch.md").read_text(encoding="utf-8")
RUNNER_HEADING = "## Finishing a development branch — runner account"
TMP = "/tmp/tmp.devboost"
PINS = agent_cli_pins()
#: Codex's installer writes this for the latest channel and removes it for `--release`.
MARKER = ".codex/packages/standalone/auto-update-version"
CODEX_RUN = ["sh", f"{TMP}/install.sh", "--release", PINS["codex"]]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A HOME as `agent-config` leaves it: both files, workstation section in each."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for rel, src in SOURCES.items():
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True)
        dest.write_bytes(src.read_bytes())
    return tmp_path


def _bin(cli: str) -> str:
    return str(Path(os.environ["HOME"]) / ".local" / "bin" / cli)


@dataclass
class Installers(FakeExecutor):
    """Codex's installer, run with `--release`, removes its latest-channel marker."""

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        res = super().run(argv, **kw)
        if list(argv) == CODEX_RUN and res.ok:
            (Path(os.environ["HOME"]) / MARKER).unlink(missing_ok=True)
        return res


def _ex(claude: str | None = None, codex: str | None = None) -> FakeExecutor:
    """A fake whose natively installed CLIs report the given versions (default: the
    pinned ones). Keyed on the ~/.local/bin paths: a bare `claude` or `codex` answers
    nothing, as a copy elsewhere on PATH must never be the one that is asked."""
    return Installers(scripts={
        "mktemp": Result(0, stdout=f"{TMP}\n"),
        _bin("claude"): Result(0, stdout=f"{claude or PINS['claude-code']} (Claude Code)\n"),
        _bin("codex"): Result(0, stdout=f"codex-cli {codex or PINS['codex']}\n"),
    })


def _ctx(ex: FakeExecutor | None = None) -> Ctx:
    return Ctx(os=FEDORA, ex=ex or _ex())


def _snapshot(home: Path) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file()}


def test_metadata() -> None:
    assert RunnerAccountConfig.name == "runner-account-config"
    assert [c.name for c in RunnerAccountConfig.requires] == [
        "claude-code", "codex-code", "agent-config",
    ]
    assert RunnerAccountConfig.profiles == ("runner",)


def test_source_files_still_carry_the_heading() -> None:
    """A rename in the dotfiles source must fail here, not on a runner."""
    for src in SOURCES.values():
        lines = src.read_text(encoding="utf-8").splitlines()
        assert lines.count(WORKSTATION_HEADING) == 1, src
    assert RUNNER_TEXT.splitlines()[0] == RUNNER_HEADING


def test_install_replaces_the_section_in_both_files(home: Path) -> None:
    RunnerAccountConfig().install(_ctx())
    for rel, src in SOURCES.items():
        before = src.read_text(encoding="utf-8")
        after = (home / rel).read_text(encoding="utf-8")
        start = before.index(WORKSTATION_HEADING)
        end = before.index("\n## ", start)  # the blank line before the next section stays
        assert WORKSTATION_HEADING not in after
        assert "gh pr merge" not in after
        # everything but the section is byte-identical
        assert after == before[:start] + RUNNER_TEXT.rstrip("\n") + "\n" + before[end:]
    assert RunnerAccountConfig().verify(_ctx()) is True


def test_install_twice_changes_nothing(home: Path) -> None:
    RunnerAccountConfig().install(_ctx())
    once = _snapshot(home)
    ex = _ex()
    RunnerAccountConfig().install(_ctx(ex))
    assert _snapshot(home) == once
    assert [c for c in ex.calls if c[0] in ("curl", "bash", "sh")] == []


def test_verify_false_after_agent_config_reapply(home: Path) -> None:
    """`agent-config` restores the workstation section; the next run must repair it."""
    RunnerAccountConfig().install(_ctx())
    assert RunnerAccountConfig().verify(_ctx()) is True
    for rel, src in SOURCES.items():
        (home / rel).write_bytes(src.read_bytes())
        assert RunnerAccountConfig().verify(_ctx()) is False
        RunnerAccountConfig().install(_ctx())
        assert RunnerAccountConfig().verify(_ctx()) is True


@pytest.mark.parametrize("rel", list(SOURCES))
def test_missing_heading_fails_and_changes_nothing(home: Path, rel: str) -> None:
    path = home / rel
    path.write_text("# Global instructions\n\n## Git commits\n- none\n", encoding="utf-8")
    before = _snapshot(home)
    ex = _ex(claude="2.1.300", codex="0.100.0")
    with pytest.raises(ConfigError) as err:
        RunnerAccountConfig().install(_ctx(ex))
    assert str(path) in str(err.value) and WORKSTATION_HEADING in str(err.value)
    assert _snapshot(home) == before  # the other file and settings.json untouched too
    assert [c for c in ex.calls if c[0] in ("curl", "bash", "sh")] == []  # no installer
    assert RunnerAccountConfig().verify(_ctx()) is False


def test_both_headings_in_one_file_fails_and_never_adds_a_section(home: Path) -> None:
    path = home / ".claude" / "CLAUDE.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n" + RUNNER_TEXT, encoding="utf-8")
    before = _snapshot(home)
    with pytest.raises(ConfigError, match="CLAUDE.md"):
        RunnerAccountConfig().install(_ctx())
    assert _snapshot(home) == before


def test_missing_file_fails_and_changes_nothing(home: Path) -> None:
    (home / ".codex" / "AGENTS.md").unlink()
    before = _snapshot(home)
    with pytest.raises(ConfigError, match="AGENTS.md"):
        RunnerAccountConfig().install(_ctx())
    assert _snapshot(home) == before
    assert RunnerAccountConfig().verify(_ctx()) is False


def test_section_at_end_of_file_is_replaced(home: Path) -> None:
    path = home / ".claude" / "CLAUDE.md"
    path.write_text(f"# Rules\n\n{WORKSTATION_HEADING}\n- merge it\n", encoding="utf-8")
    RunnerAccountConfig().install(_ctx())
    assert path.read_text(encoding="utf-8") == f"# Rules\n\n{RUNNER_TEXT}"


@pytest.mark.parametrize(
    ("cli", "runs"),
    [
        ("claude", ["bash", f"{TMP}/install.sh", PINS["claude-code"]]),
        ("codex", CODEX_RUN),
    ],
)
def test_pin_installs_only_when_version_differs(home: Path, cli: str, runs: list[str]) -> None:
    same = _ex()
    RunnerAccountConfig().install(_ctx(same))
    assert not any(c[0] in ("curl", "bash", "sh") for c in same.calls)

    other = _ex(**{cli: "0.0.1"})
    assert RunnerAccountConfig().verify(_ctx(other)) is False
    RunnerAccountConfig().install(_ctx(other))
    assert [c for c in other.calls if c[0] in ("bash", "sh")] == [runs]
    url = {"claude": "https://claude.ai/install.sh",
           "codex": "https://chatgpt.com/codex/install.sh"}[cli]
    assert [c[-1] for c in other.calls if c[0] == "curl"] == [url]


def test_the_version_asked_is_the_native_copys(home: Path) -> None:
    """mise's shims come before ~/.local/bin on the executor's PATH, so an old npm copy
    would answer a bare `claude --version` and the pin would never verify."""
    ex = _ex()
    assert RunnerAccountConfig().verify(_ctx(ex)) is False  # files not yet replaced
    RunnerAccountConfig().install(_ctx(ex))
    asked = {tuple(c) for c in ex.calls if c[-1] == "--version"}
    assert asked == {(_bin("claude"), "--version"), (_bin("codex"), "--version")}


def test_a_longer_version_is_not_a_match(home: Path) -> None:
    """2.1.33 is not 2.1.332: versions are compared whole, never as a prefix."""
    near = _ex(claude=PINS["claude-code"] + "9")
    assert RunnerAccountConfig().verify(_ctx(near)) is False


def test_settings_merge_keeps_other_keys(home: Path) -> None:
    settings = home / ".claude" / "settings.json"
    settings.write_text(
        json.dumps({"model": "opus", "env": {"FOO": "bar"}, "statusLine": {"padding": 0}}),
        encoding="utf-8",
    )
    RunnerAccountConfig().install(_ctx())
    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "model": "opus",
        "env": {"FOO": "bar", "DISABLE_AUTOUPDATER": "1"},
        "statusLine": {"padding": 0},
    }


def test_settings_created_when_absent_and_part_of_verify(home: Path) -> None:
    settings = home / ".claude" / "settings.json"
    RunnerAccountConfig().install(_ctx())
    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "env": {"DISABLE_AUTOUPDATER": "1"}
    }
    settings.write_text('{"env": {"DISABLE_AUTOUPDATER": "0"}}', encoding="utf-8")
    assert RunnerAccountConfig().verify(_ctx()) is False


@pytest.mark.parametrize("body", ["{not json", "[1, 2]", '{"env": "x"}'])
def test_invalid_settings_json_left_untouched_and_fails(home: Path, body: str) -> None:
    settings = home / ".claude" / "settings.json"
    settings.write_text(body, encoding="utf-8")
    before = _snapshot(home)
    ex = _ex(claude="2.1.300")
    with pytest.raises(ConfigError) as err:
        RunnerAccountConfig().install(_ctx(ex))
    assert str(settings) in str(err.value)
    assert _snapshot(home) == before  # settings.json and both rule files
    assert [c for c in ex.calls if c[0] in ("curl", "bash", "sh")] == []
    assert RunnerAccountConfig().verify(_ctx()) is False


def test_codex_at_the_pinned_version_but_on_the_latest_channel_is_pinned(home: Path) -> None:
    """The plain `codex-code` install leaves Codex following the latest channel. The
    version can match the pin on the day and move the next: the pin is held only once
    the installer has run with `--release`, which removes the marker."""
    RunnerAccountConfig().install(_ctx())
    marker = home / MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text(PINS["codex"], encoding="utf-8")
    ex = _ex()
    assert RunnerAccountConfig().verify(_ctx(ex)) is False
    RunnerAccountConfig().install(_ctx(ex))
    assert [c for c in ex.calls if c[0] in ("bash", "sh")] == [CODEX_RUN]
    assert not marker.exists()
    assert RunnerAccountConfig().verify(_ctx(ex)) is True


def test_codex_update_check_is_turned_off_keeping_other_keys(home: Path) -> None:
    config = home / ".codex" / "config.toml"
    config.write_text('model = "gpt"\n\n[features]\nhooks = true\n', encoding="utf-8")
    RunnerAccountConfig().install(_ctx())
    assert tomllib.loads(config.read_text(encoding="utf-8")) == {
        "model": "gpt", "features": {"hooks": True}, "check_for_update_on_startup": False,
    }
    assert RunnerAccountConfig().verify(_ctx()) is True
    config.write_text("check_for_update_on_startup = true\n", encoding="utf-8")
    assert RunnerAccountConfig().verify(_ctx()) is False


def test_codex_config_created_when_absent_and_part_of_verify(home: Path) -> None:
    config = home / ".codex" / "config.toml"
    RunnerAccountConfig().install(_ctx())
    assert tomllib.loads(config.read_text(encoding="utf-8")) == {
        "check_for_update_on_startup": False
    }
    config.unlink()
    assert RunnerAccountConfig().verify(_ctx()) is False


def test_invalid_codex_config_left_untouched_and_fails(home: Path) -> None:
    config = home / ".codex" / "config.toml"
    config.write_text("= not toml", encoding="utf-8")
    before = _snapshot(home)
    ex = _ex(codex="0.100.0")
    with pytest.raises(ConfigError) as err:
        RunnerAccountConfig().install(_ctx(ex))
    assert str(config) in str(err.value)
    assert _snapshot(home) == before
    assert [c for c in ex.calls if c[0] in ("curl", "bash", "sh")] == []
    assert RunnerAccountConfig().verify(_ctx()) is False
