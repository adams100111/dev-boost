from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.graph import toposort
from devboost.core.osinfo import OsInfo
from devboost.core.plan import build_plan
from devboost.core.profiles import expand, load_profiles
from devboost.core.registry import load

REPO_ROOT = Path(__file__).resolve().parents[3]
LINUX = OsInfo("fedora", "fedora", "x86_64")


def _profiles() -> dict[str, list[str]]:
    return load_profiles(REPO_ROOT / "profiles.toml")


def test_runner_profile_lists_the_agent_clis_and_agent_config() -> None:
    members = expand(["runner"], _profiles(), load())
    assert {"claude-code", "codex-code", "agent-config"} <= set(members)


@pytest.mark.parametrize("aggregate", ["full", "macos", "server", "brain-tools"])
def test_runner_not_in_aggregates(aggregate: str) -> None:
    """`runner` is its own entry point: no aggregate names it, directly or through a
    profile it lists."""
    profiles = _profiles()
    seen: set[str] = set()
    stack = [aggregate]
    while stack:
        tok = stack.pop()
        if tok in seen:
            continue
        seen.add(tok)
        stack.extend(profiles.get(tok, []))
    assert "runner" not in seen
    assert "agent-config" not in seen  # only `runner` names it


def _plan(tokens: list[str], tmp_path: Path) -> list[str]:
    """Module names *tokens* resolve to on Linux, requirements included, in run order."""
    modules = load()
    order = toposort(expand(tokens, _profiles(), modules), modules)
    return [p.name for p in build_plan(order, modules, LINUX, gpu_marker=tmp_path / "none")]


def test_runner_resolves_to_the_exact_lean_set(tmp_path: Path) -> None:
    assert set(_plan(["runner"], tmp_path)) == {
        "agent-config", "chezmoi", "claude-code", "claude-skills", "codex-code",
        "codex-skills", "mise", "runner-account-config",
    }


def test_runner_profile_line_is_exact() -> None:
    assert _profiles()["runner"] == [
        "claude-code", "codex-code", "agent-config", "claude-skills", "codex-skills",
        "runner-account-config",
    ]


def test_runner_account_config_runs_after_what_it_rewrites(tmp_path: Path) -> None:
    """It replaces a section `agent-config` lays down and re-pins what the CLI modules
    install, so it comes after all three."""
    order = _plan(["runner"], tmp_path)
    for earlier in ("agent-config", "claude-code", "codex-code"):
        assert order.index(earlier) < order.index("runner-account-config")


def test_dotfiles_orders_before_skills_when_both_selected(tmp_path: Path) -> None:
    order = _plan(["claude-skills", "codex-skills", "dotfiles"], tmp_path)
    assert order.index("dotfiles") < order.index("claude-skills")
    assert order.index("dotfiles") < order.index("codex-skills")


@pytest.mark.parametrize("profile", ["claude", "codex"])
def test_claude_and_codex_still_pull_dotfiles(profile: str, tmp_path: Path) -> None:
    """A workstation that installs only `claude` or `codex` keeps the full dotfiles, by
    name in the profile rather than through a skills requirement."""
    assert "dotfiles" in _profiles()[profile]
    order = _plan([profile], tmp_path)
    assert {"dotfiles", "starship", "atuin", "zoxide", "direnv", "agent-config"} <= set(order)
    assert order.index("dotfiles") < order.index(f"{profile}-skills")
