"""Playwright's system libraries on the Debian family: the account asks, root installs.

Root never runs ``npx``. ``npx playwright install-deps --dry-run`` runs as whoever the
module runs for and prints what is missing; root installs exactly those names with the
package manager.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import AccountFakeExecutor, DemotingExecutor, FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules.dev_stacks import Playwright

UBUNTU = OsInfo("ubuntu", "debian", "x86_64", headless=True)
DRY_RUN = ["npx", "--yes", "playwright", "install-deps", "--dry-run", "chromium"]

#: What `install-deps --dry-run` prints (playwright-core, registry/dependencies.ts).
NONE_MISSING = Result(0, stdout="All system dependencies are installed.\n")
TWO_MISSING = Result(1, stdout="Missing system dependencies (2):\n  libgbm1\n  libnss3\n")


@dataclass
class _Box(AccountFakeExecutor):
    """A machine whose dry-run answers ``dry_run`` and whose apt exits ``apt_code``."""

    dry_run: Result = NONE_MISSING
    apt_code: int = 0

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        result = super().run(argv, **kw)
        if "--dry-run" in argv:
            return self.dry_run
        if "apt-get" in argv and "install" in argv:
            return Result(self.apt_code)
        return result


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))


def _install(box: _Box) -> list[list[str]]:
    Playwright().install(Ctx(os=UBUNTU, ex=box))
    return box.calls


def test_the_dry_run_runs_unprivileged_and_root_installs_the_names() -> None:
    calls = _install(_Box(dry_run=TWO_MISSING))
    assert DRY_RUN in calls  # no sudo prefix: it runs as the user
    apt = ["sudo", "apt-get", "install", "-y", "libgbm1", "libnss3"]
    assert apt in calls and calls.index(DRY_RUN) < calls.index(apt)
    assert not [c for c in calls if c[0] == "sudo" and "npx" in c]


def test_under_an_account_bootstrap_root_never_runs_npx() -> None:
    inner = _Box(dry_run=TWO_MISSING)
    Playwright().install(Ctx(os=UBUNTU, ex=DemotingExecutor(inner, "dev")))
    as_account = [c for c in inner.calls if c[:3] == ["sudo", "-u", "dev"]]
    as_root = [c for c in inner.calls if c[:3] != ["sudo", "-u", "dev"]]
    assert any(c[-len(DRY_RUN):] == DRY_RUN for c in as_account)
    assert ["apt-get", "install", "-y", "libgbm1", "libnss3"] in as_root
    assert not [c for c in as_root if "npx" in c or "npm" in c]


def test_nothing_missing_installs_nothing() -> None:
    calls = _install(_Box(dry_run=NONE_MISSING))
    assert DRY_RUN in calls
    assert not [c for c in calls if "apt-get" in c]
    assert ["npx", "--yes", "playwright", "install", "chromium-headless-shell"] in calls


@pytest.mark.parametrize(
    "answer",
    [
        Result(1, stdout="Missing system dependencies (1):\n  -o\n"),
        Result(1, stdout="Missing system dependencies (1):\n  --allow-unauthenticated\n"),
        Result(1, stdout="Missing system dependencies (1):\n  libnss3; rm -rf /\n"),
        Result(1, stdout="Missing system dependencies (1):\n  $(id)\n"),
        Result(1, stdout="Missing system dependencies (1):\n  Libnss3\n"),
        Result(1, stdout="Missing system dependencies (1):\n  ./local.deb\n"),
        Result(1, stdout="Missing system dependencies (1):\n  libnss3=1.0\n"),
        Result(1, stdout="Missing system dependencies (1):\n  libnss3 libgbm1\n"),
        Result(1, stdout="Missing system dependencies (2):\n  libnss3\n"),  # count differs
        Result(1, stdout="Missing system dependencies (1):\n  libnss3\nand something else\n"),
        Result(1, stdout="Missing system dependencies (1):\nlibnss3\n"),  # not indented
        Result(1, stdout="Missing system dependencies (0):\n"),
        Result(1, stdout=""),
        Result(1, stdout="  libnss3\n"),  # no header
        Result(0, stdout=""),  # success without saying so
        Result(0, stdout="Missing system dependencies (1):\n  libnss3\n"),  # code and text disagree
        Result(1, stdout="All system dependencies are installed.\n"),
        # an older Playwright prints the command it would run instead of a list
        Result(0, stdout='sudo -- sh -c "apt-get update&& apt-get install -y libnss3"\n'),
        Result(127, stderr="npx: not found"),
        Result(2, stdout="Missing system dependencies (1):\n  libnss3\n"),
    ],
)
def test_an_answer_that_is_not_a_clean_package_list_fails_closed(answer: Result) -> None:
    box = _Box(dry_run=answer)
    with pytest.raises(InstallError, match="playwright") as err:
        _install(box)
    assert "install-deps --dry-run" in str(err.value)
    assert not [c for c in box.calls if "apt-get" in c]  # nothing reached the package manager
    assert not [c for c in box.calls if c[:4] == ["npx", "--yes", "playwright", "install"]]


def test_a_failed_install_is_reported() -> None:
    box = _Box(dry_run=TWO_MISSING, apt_code=100)
    with pytest.raises(InstallError, match="apt-get install -y libgbm1 libnss3"):
        _install(box)
    assert not Playwright().verify(Ctx(os=UBUNTU, ex=FakeExecutor()))  # no marker written
