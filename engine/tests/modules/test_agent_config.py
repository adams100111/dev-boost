"""agent-config applies only the agent subset of the dotfiles source, and stamps it."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest

from devboost.core.errors import ConfigError, InstallError
from devboost.core.osinfo import OsInfo
from devboost.core.settings import Settings, settings
from devboost.exec.executor import FakeExecutor, RealExecutor, Result
from devboost.model import Ctx
from devboost.modules.agent_config import AGENT_TARGETS, AgentConfig, _source_digest
from devboost.modules.shell import Dotfiles

FEDORA = OsInfo("fedora", "fedora", "x86_64")
#: The four workstation extras the subset leaves out (plan decision P2).
EXCLUDED = (".claude/hooks", ".claude/statusline.sh", ".codex/hooks", ".codex/hooks.json")


@pytest.fixture(autouse=True)
def _hermetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """HOME and a small dotfiles source both live under tmp_path."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(settings, "root", tmp_path / "root")
    src = tmp_path / "root" / "dotfiles"
    for rel in ("private_dot_claude/CLAUDE.md", "private_dot_claude/rules/a.md",
                "private_dot_claude/skills/symlink_x", "private_dot_agents/skills/x/SKILL.md",
                "private_dot_agents/dot_skill-lock.json", "private_dot_codex/AGENTS.md",
                "private_dot_claude/hooks/h.sh", "dot_bashrc"):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(rel, encoding="utf-8")
    return home


@dataclass
class Chezmoi(FakeExecutor):
    """A chezmoi whose apply lays the lock file down, as the real one does."""

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        res = super().run(argv, **kw)
        if res.ok and list(argv[:2]) == ["chezmoi", "apply"]:
            lock = Path(argv[argv.index("--destination") + 1]) / ".agents" / ".skill-lock.json"
            lock.parent.mkdir(exist_ok=True)
            lock.write_text("{}", encoding="utf-8")
        return res


def _stamp(home: Path) -> Path:
    return home / ".config" / "devboost" / "agent-config.sha256"


def test_install_applies_exactly_the_agent_targets(_hermetic: Path) -> None:
    ex = Chezmoi()
    AgentConfig().install(Ctx(FEDORA, ex))
    [call] = ex.calls
    assert call == [
        "chezmoi", "apply", "--force", "--parent-dirs",
        "--source", str(settings.root / "dotfiles"),
        "--destination", str(_hermetic), *(str(_hermetic / t) for t in AGENT_TARGETS),
    ]
    assert AGENT_TARGETS == (
        ".claude/CLAUDE.md", ".claude/rules", ".claude/skills", ".agents/skills",
        ".agents/.skill-lock.json", ".codex/AGENTS.md",
    )
    assert not set(AGENT_TARGETS) & set(EXCLUDED)


def test_install_makes_no_target_directory_itself(_hermetic: Path) -> None:
    """In an account bootstrap this process is root and chezmoi runs as the account: a
    parent made here would be root's, mode 0700, and chezmoi could not write into it.
    chezmoi makes them itself (`--parent-dirs`)."""
    AgentConfig().install(Ctx(FEDORA, FakeExecutor()))
    for d in (".claude", ".agents", ".codex"):
        assert not (_hermetic / d).exists(), d


@pytest.mark.skipif(shutil.which("chezmoi") is None, reason="chezmoi is not installed")
def test_real_chezmoi_applies_the_six_targets_into_a_fresh_home(_hermetic: Path) -> None:
    """The real chezmoi, a scratch source and a home with nothing in it."""
    src = settings.root / "dotfiles"
    for rel in ("private_dot_claude/executable_statusline.sh", "private_dot_codex/hooks/h.sh",
                "private_dot_codex/hooks.json"):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text("{}", encoding="utf-8")
    ctx = Ctx(FEDORA, RealExecutor())
    AgentConfig().install(ctx)
    for target in AGENT_TARGETS:
        assert (_hermetic / target).exists() or (_hermetic / target).is_symlink(), target
    for excluded in EXCLUDED:
        assert not (_hermetic / excluded).exists(), excluded
    assert not (_hermetic / ".bashrc").exists()
    for d in (".claude", ".agents", ".codex"):
        # The source declares them private_: no full dotfiles apply fixes it later.
        assert (_hermetic / d).stat().st_mode & 0o777 == 0o700, d
    assert AgentConfig().verify(ctx) is True


def test_verify_false_without_stamp_true_after_install(_hermetic: Path) -> None:
    ctx = Ctx(FEDORA, Chezmoi())
    assert AgentConfig().verify(ctx) is False
    AgentConfig().install(ctx)
    assert AgentConfig().verify(ctx) is True


def test_verify_false_when_source_changes(_hermetic: Path) -> None:
    ctx = Ctx(FEDORA, Chezmoi())
    AgentConfig().install(ctx)
    src = settings.root / "dotfiles"
    # Outside the subset: the stamp does not move.
    (src / "dot_bashrc").write_text("changed", encoding="utf-8")
    (src / "private_dot_claude" / "hooks" / "h.sh").write_text("changed", encoding="utf-8")
    assert AgentConfig().verify(ctx) is True
    (src / "private_dot_claude" / "rules" / "a.md").write_text("changed", encoding="utf-8")
    assert AgentConfig().verify(ctx) is False


def test_verify_false_when_lock_file_missing(_hermetic: Path) -> None:
    ctx = Ctx(FEDORA, Chezmoi())
    AgentConfig().install(ctx)
    (_hermetic / ".agents" / ".skill-lock.json").unlink()
    assert AgentConfig().verify(ctx) is False


def test_failed_apply_writes_no_stamp(_hermetic: Path) -> None:
    ex = Chezmoi(scripts={"chezmoi": Result(1, stderr="boom")})
    with pytest.raises(InstallError, match="agent-config"):
        AgentConfig().install(Ctx(FEDORA, ex))
    assert not _stamp(_hermetic).exists()


def _source_entry(src: Path, target: str) -> Path | None:
    """The chezmoi source entry for *target*, under the naming the repo's source uses."""
    here = src
    for part in target.split("/"):
        names = [part]
        if part.startswith("."):
            names = [f"private_dot_{part[1:]}", f"dot_{part[1:]}"]
        found = next((here / n for n in names if (here / n).exists()), None)
        if found is None:
            return None
        here = found
    return here


def test_targets_are_a_subset_of_the_dotfiles_source() -> None:
    src = Settings().root / "dotfiles"  # the repo's real source
    for target in AGENT_TARGETS:
        assert _source_entry(src, target) is not None, target


def test_a_missing_hashed_source_path_is_an_error_naming_it(_hermetic: Path) -> None:
    """Hashed as nothing, a path that went missing would stamp as applied."""
    gone = settings.root / "dotfiles" / "private_dot_codex" / "AGENTS.md"
    gone.unlink()
    ex = Chezmoi()
    assert AgentConfig().verify(Ctx(FEDORA, ex)) is False
    with pytest.raises(ConfigError) as err:
        AgentConfig().install(Ctx(FEDORA, ex))
    assert str(gone) in str(err.value)
    assert ex.calls == []  # nothing applied from a source that is not whole
    assert not _stamp(_hermetic).exists()


def test_the_repo_source_has_every_hashed_path() -> None:
    assert _source_digest(Settings().root / "dotfiles")


def _full_apply_done(home: Path) -> Path:
    """A home as a workstation's full `dotfiles` apply leaves it, with a local edit."""
    stamp = home / ".config" / "devboost" / "dotfiles.sha256"
    stamp.parent.mkdir(parents=True)
    digest = Dotfiles._source_digest(settings.root / "dotfiles")
    stamp.write_text(digest + "\n", encoding="utf-8")
    lock = home / ".agents" / ".skill-lock.json"
    lock.parent.mkdir()
    lock.write_text('{"mine": true}', encoding="utf-8")
    return stamp


def test_a_current_full_dotfiles_apply_is_adopted_not_applied_again(_hermetic: Path) -> None:
    """A workstation upgrading to this version has no agent-config stamp. The full apply
    already laid this same source down, so nothing is applied again (which would overwrite
    a locally changed CLAUDE.md or lock file); the stamp is written instead."""
    _full_apply_done(_hermetic)
    ex = Chezmoi()
    ctx = Ctx(FEDORA, ex)
    assert AgentConfig().verify(ctx) is False  # verify itself writes nothing
    AgentConfig().install(ctx)
    assert ex.calls == []
    assert (_hermetic / ".agents" / ".skill-lock.json").read_text(encoding="utf-8") == (
        '{"mine": true}'
    )
    assert AgentConfig().verify(ctx) is True
    # The stamp is agent-config's own from here on: a change outside the subset makes the
    # dotfiles stamp stale and still applies nothing here.
    (settings.root / "dotfiles" / "dot_bashrc").write_text("changed", encoding="utf-8")
    assert AgentConfig().verify(ctx) is True


def test_a_stale_dotfiles_stamp_is_not_adopted(_hermetic: Path) -> None:
    _full_apply_done(_hermetic).write_text("0" * 64 + "\n", encoding="utf-8")
    ex = Chezmoi()
    AgentConfig().install(Ctx(FEDORA, ex))
    assert [c[:2] for c in ex.calls] == [["chezmoi", "apply"]]


def test_a_full_apply_without_the_lock_file_is_not_adopted(_hermetic: Path) -> None:
    _full_apply_done(_hermetic)
    (_hermetic / ".agents" / ".skill-lock.json").unlink()
    ex = Chezmoi()
    AgentConfig().install(Ctx(FEDORA, ex))
    assert [c[:2] for c in ex.calls] == [["chezmoi", "apply"]]


def test_force_applies_even_after_a_full_apply(_hermetic: Path) -> None:
    _full_apply_done(_hermetic)
    ex = Chezmoi()
    AgentConfig().install(Ctx(FEDORA, ex, force=True))
    assert [c[:2] for c in ex.calls] == [["chezmoi", "apply"]]


def test_the_ignore_list_skips_no_agent_target() -> None:
    """Adoption rests on this: a full apply lays every agent target down on every OS."""
    text = (Settings().root / "dotfiles" / ".chezmoiignore").read_text(encoding="utf-8")
    patterns = [
        line.strip() for line in text.split("*/ -}}", 1)[1].splitlines()
        if line.strip() and not line.startswith("{{")
    ]
    assert patterns
    for pattern in patterns:
        assert not pattern.startswith((".claude", ".agents", ".codex")), pattern
