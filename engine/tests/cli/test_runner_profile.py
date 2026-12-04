from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.profiles import expand, load_profiles
from devboost.core.registry import load

REPO_ROOT = Path(__file__).resolve().parents[3]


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
