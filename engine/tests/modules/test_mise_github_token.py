"""mise points itself at `gh` for GitHub tokens, so tool installs are not rate-limited.

Unauthenticated, GitHub allows 60 API requests per hour **per IP**. A `base` install
resolves seven GitHub-backed tools, and anything else on the same IP shares that budget:
a second machine, CI, an office NAT. Past the limit GitHub answers 403 and the tools fail
to install — which is what happened on a clean-VM rehearsal.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from devboost.core import log
from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import mise
from devboost.model import Ctx
from devboost.modules import mise as mise_module
from devboost.modules.mise import _GH_CREDENTIAL_CMD, _GH_CREDENTIAL_KEY, Mise

MAC = OsInfo("macos", "macos", "aarch64")
LINUX = OsInfo("fedora", "fedora", "x86_64")

GET = ["mise", "settings", "get", _GH_CREDENTIAL_KEY]


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))  # no nvm/sdkman to migrate


@dataclass
class FakeMise(FakeExecutor):
    """A mise whose `settings get`/`set` answer as the real one does (observed on
    2026.9.11): unset is exit 0 with an empty line, a key it does not know is exit 1 with
    "Unknown setting" for both commands, and a set is what the next get returns."""

    value: str | None = None  #: the setting; None = unset
    known: bool = True  #: False: this mise has no such setting
    get_code: int = 0  #: non-zero: `settings get` fails for some other reason
    set_code: int = 0  #: non-zero: `settings set` fails

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        res = super().run(argv, **kw)
        if list(argv[:2]) != ["mise", "settings"]:
            return res
        code = self.get_code if argv[2] == "get" else self.set_code
        if not self.known:
            return Result(1, stderr=f"mise ERROR Unknown setting: {argv[3]}\n")
        if code:
            return Result(code, stderr="mise ERROR cannot read the config file\n")
        if argv[2] == "set":
            self.value = argv[4]
            return Result(0)
        return Result(0, stdout=f"{self.value or ''}\n")


@pytest.fixture
def warned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(mise_module, "_warned", set())  # each test is a fresh process
    seen: list[str] = []
    monkeypatch.setattr(log, "warn", seen.append)
    return seen


def _sets(ex: FakeExecutor) -> list[list[str]]:
    return [c for c in ex.calls if c[:3] == ["mise", "settings", "set"]]


def test_install_points_mise_at_gh_for_github_tokens() -> None:
    """`gh` is already in the `cli` profile and authenticated per user, which lifts the
    limit to 5000/hour. mise runs the command on demand, so no token is written to disk
    or exported into the environment."""
    ex = FakeMise(present={"gh"})  # setting unset
    Mise().install(Ctx(os=MAC, ex=ex))
    assert _sets(ex) == [["mise", "settings", "set", _GH_CREDENTIAL_KEY, _GH_CREDENTIAL_CMD]]


def test_install_is_idempotent_once_the_command_is_set() -> None:
    ex = FakeMise(value=_GH_CREDENTIAL_CMD, present={"gh"})
    Mise().install(Ctx(os=MAC, ex=ex))
    assert _sets(ex) == []


def test_a_credential_command_the_user_chose_is_kept() -> None:
    """A work PAT or a GitHub Enterprise host is the user's call, not ours."""
    theirs = "cat /run/secrets/gh-token"
    ex = FakeMise(value=theirs, present={"gh"})
    Mise().install(Ctx(os=MAC, ex=ex))
    assert _sets(ex) == []


def test_linux_gets_the_same_treatment() -> None:
    """The rate limit is per IP, not per OS."""
    ex = FakeMise(present={"mise", "gh"})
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
    first = FakeMise(present={"mise"})  # no gh yet
    Mise().install(Ctx(os=LINUX, ex=first))
    assert _sets(first) == []
    assert Mise().verify(Ctx(os=LINUX, ex=first)) is True

    later = FakeMise(present={"mise", "gh"})
    assert Mise().verify(Ctx(os=LINUX, ex=later)) is False
    Mise().install(Ctx(os=LINUX, ex=later))
    assert _sets(later) == [["mise", "settings", "set", _GH_CREDENTIAL_KEY, _GH_CREDENTIAL_CMD]]
    assert Mise().verify(Ctx(os=LINUX, ex=later)) is True


@pytest.mark.parametrize("os_", [LINUX, MAC])
def test_gh_before_mise_verifies_once_the_command_is_set(os_: OsInfo) -> None:
    done = FakeMise(value=_GH_CREDENTIAL_CMD, present={"mise", "gh"})
    assert Mise().verify(Ctx(os=os_, ex=done)) is True
    unset = FakeMise(present={"mise", "gh"})
    assert Mise().verify(Ctx(os=os_, ex=unset)) is False


def test_a_credential_command_the_user_chose_counts_as_applied() -> None:
    """install() keeps it, so verify must not ask for another install forever."""
    ex = FakeMise(value="cat /run/secrets/gh-token", present={"mise", "gh"})
    assert Mise().verify(Ctx(os=LINUX, ex=ex)) is True


def test_verify_without_mise_does_not_query_settings() -> None:
    ex = FakeExecutor(present={"gh"})
    assert Mise().verify(Ctx(os=LINUX, ex=ex)) is False
    assert GET not in ex.calls


def test_a_mise_without_the_setting_warns_once_and_verifies(warned: list[str]) -> None:
    """An older mise answers "Unknown setting". Nothing can be set there, so the step
    does not apply: verify must not say "not done" forever and block every module that
    requires mise."""
    ex = FakeMise(known=False, present={"mise", "gh"})
    ctx = Ctx(os=LINUX, ex=ex)
    assert Mise().verify(ctx) is True
    # verify is true, so a run never reaches install: the warning comes from verify.
    assert len(warned) == 1 and _GH_CREDENTIAL_KEY in warned[0]
    assert Mise().verify(ctx) is True
    Mise().install(ctx)  # as --force does
    assert Mise().verify(ctx) is True
    assert _sets(ex) == []
    assert len(warned) == 1  # once per process, however often it is asked


def test_a_supported_setting_that_fails_to_set_is_an_error() -> None:
    ex = FakeMise(set_code=1, present={"mise", "gh"})
    with pytest.raises(InstallError, match="mise settings set"):
        Mise().install(Ctx(os=LINUX, ex=ex))
    assert Mise().verify(Ctx(os=LINUX, ex=ex)) is False


def test_a_failing_settings_read_is_an_error_not_unset() -> None:
    """Read as "unset" it would be answered with a set on a mise that cannot be read."""
    ex = FakeMise(get_code=1, present={"mise", "gh"})
    assert Mise().verify(Ctx(os=LINUX, ex=ex)) is False
    with pytest.raises(InstallError, match="mise settings get"):
        Mise().install(Ctx(os=LINUX, ex=ex))
    assert _sets(ex) == []


def test_setting_get_reads_both_forms_of_unset() -> None:
    """Exit 0 with an empty line (this setting), and exit 1 "is not set" (an optional one,
    mise 2026.5.7 and newer)."""
    assert mise.setting_get(Ctx(os=LINUX, ex=FakeMise()), _GH_CREDENTIAL_KEY) is None
    not_set = FakeExecutor(scripts={"mise": Result(
        1, stderr=f"mise ERROR Setting [{_GH_CREDENTIAL_KEY}] is not set\n"
    )})
    assert mise.setting_get(Ctx(os=LINUX, ex=not_set), _GH_CREDENTIAL_KEY) is None
    with pytest.raises(mise.UnknownSetting):
        mise.setting_get(Ctx(os=LINUX, ex=FakeMise(known=False)), _GH_CREDENTIAL_KEY)
