"""mise points itself at `gh` for GitHub tokens, so tool installs are not rate-limited.

Unauthenticated, GitHub allows 60 API requests per hour **per IP**. A `base` install
resolves seven GitHub-backed tools, and anything else on the same IP shares that budget:
a second machine, CI, an office NAT. Past the limit GitHub answers 403 and the tools fail
to install — which is what happened on a clean-VM rehearsal.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules.mise import _GH_CREDENTIAL_CMD, _GH_CREDENTIAL_KEY, Mise

MAC = OsInfo("macos", "macos", "aarch64")
LINUX = OsInfo("fedora", "fedora", "x86_64")

GET = ["mise", "settings", "get", _GH_CREDENTIAL_KEY]


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))  # no nvm/sdkman to migrate


def _sets(ex: FakeExecutor) -> list[list[str]]:
    return [c for c in ex.calls if c[:3] == ["mise", "settings", "set"]]


def test_install_points_mise_at_gh_for_github_tokens() -> None:
    """`gh` is already in the `cli` profile and authenticated per user, which lifts the
    limit to 5000/hour. mise runs the command on demand, so no token is written to disk
    or exported into the environment."""
    ex = FakeExecutor(scripts={"mise": Result(1)}, present={"gh"})  # setting unset
    Mise().install(Ctx(os=MAC, ex=ex))
    assert _sets(ex) == [["mise", "settings", "set", _GH_CREDENTIAL_KEY, _GH_CREDENTIAL_CMD]]


def test_install_is_idempotent_once_the_command_is_set() -> None:
    ex = FakeExecutor(scripts={"mise": Result(0, stdout=f"{_GH_CREDENTIAL_CMD}\n")})
    Mise().install(Ctx(os=MAC, ex=ex))
    assert _sets(ex) == []


def test_a_credential_command_the_user_chose_is_kept() -> None:
    """A work PAT or a GitHub Enterprise host is the user's call, not ours."""
    theirs = "cat /run/secrets/gh-token"
    ex = FakeExecutor(scripts={"mise": Result(0, stdout=f"{theirs}\n")})
    Mise().install(Ctx(os=MAC, ex=ex))
    assert _sets(ex) == []


def test_linux_gets_the_same_treatment() -> None:
    """The rate limit is per IP, not per OS."""
    ex = FakeExecutor(scripts={"mise": Result(1)}, present={"mise", "gh"})
    Mise().install(Ctx(os=LINUX, ex=ex))
    assert _sets(ex) == [["mise", "settings", "set", _GH_CREDENTIAL_KEY, _GH_CREDENTIAL_CMD]]


def test_the_command_reads_the_host_mise_asks_about() -> None:
    """`$MISE_CREDENTIAL_HOST` is expanded by mise per host, so a GitHub Enterprise host
    gets that host's token rather than github.com's. Single-quoted so the shell running
    devboost never expands it."""
    assert "$MISE_CREDENTIAL_HOST" in _GH_CREDENTIAL_CMD
    assert _GH_CREDENTIAL_CMD.startswith("gh auth token ")


def test_verify_without_gh_asks_mise_nothing() -> None:
    """No `gh`, nothing to apply: verify is the strategy's answer and makes no settings
    call."""
    ex = FakeExecutor(present={"mise"})
    assert Mise().verify(Ctx(os=LINUX, ex=ex)) is True
    assert GET not in ex.calls


def test_gh_arriving_after_mise_is_picked_up_by_the_next_run() -> None:
    """`devboost install base`, then `cli`: mise went in when there was no `gh`, so the
    credential command was skipped. Once `gh` is there verify says not done, and the
    install it triggers writes the setting."""
    first = FakeExecutor(scripts={"mise": Result(1)}, present={"mise"})  # no gh yet
    Mise().install(Ctx(os=LINUX, ex=first))
    assert _sets(first) == []
    assert Mise().verify(Ctx(os=LINUX, ex=first)) is True

    later = FakeExecutor(scripts={"mise": Result(1)}, present={"mise", "gh"})
    assert Mise().verify(Ctx(os=LINUX, ex=later)) is False
    Mise().install(Ctx(os=LINUX, ex=later))
    assert _sets(later) == [["mise", "settings", "set", _GH_CREDENTIAL_KEY, _GH_CREDENTIAL_CMD]]


@pytest.mark.parametrize("os_", [LINUX, MAC])
def test_gh_before_mise_verifies_once_the_command_is_set(os_: OsInfo) -> None:
    done = FakeExecutor(
        scripts={"mise": Result(0, stdout=f"{_GH_CREDENTIAL_CMD}\n")}, present={"mise", "gh"}
    )
    assert Mise().verify(Ctx(os=os_, ex=done)) is True
    unset = FakeExecutor(scripts={"mise": Result(1)}, present={"mise", "gh"})
    assert Mise().verify(Ctx(os=os_, ex=unset)) is False


def test_a_credential_command_the_user_chose_counts_as_applied() -> None:
    """install() keeps it, so verify must not ask for another install forever."""
    ex = FakeExecutor(
        scripts={"mise": Result(0, stdout="cat /run/secrets/gh-token\n")}, present={"mise", "gh"}
    )
    assert Mise().verify(Ctx(os=LINUX, ex=ex)) is True


def test_verify_without_mise_does_not_query_settings() -> None:
    ex = FakeExecutor(present={"gh"})
    assert Mise().verify(Ctx(os=LINUX, ex=ex)) is False
    assert GET not in ex.calls
