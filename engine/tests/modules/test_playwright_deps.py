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


#: The libraries the 64-bit time_t transition renamed (Ubuntu 24.04+, Debian 13).
_RENAMED = ("libasound2", "libatk-bridge2.0-0", "libatk1.0-0", "libatspi2.0-0", "libcups2",
            "libglib2.0-0")


def _policy(release: str, asked: Sequence[str]) -> str:
    """What `apt-cache policy <asked>` prints on a release of that style.

    A real package has a version as its candidate; on a renamed release the old name is
    a virtual package (`Candidate: (none)`); a name apt does not know prints nothing.
    """
    out = []
    for name in asked:
        renamed = name.endswith("t64")
        if release == "old" and renamed:
            continue  # unknown here: "N: Unable to locate package", on stderr
        real = renamed if release == "t64" else True
        candidate = "1.2.3-4" if real else "(none)"
        out.append(f"{name}:\n  Installed: (none)\n  Candidate: {candidate}\n  Version table:\n")
    return "".join(out)


@dataclass
class _Box(AccountFakeExecutor):
    """A machine whose dry-run answers ``dry_run`` and whose apt exits ``apt_code``.

    ``release`` is how its archive names the renamed libraries: "t64" or "old".
    """

    dry_run: Result = NONE_MISSING
    apt_code: int = 0
    release: str = "t64"
    policy: Result | None = None

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        result = super().run(argv, **kw)
        if "--dry-run" in argv:
            return self.dry_run
        if list(argv[:2]) == ["apt-cache", "policy"]:
            return self.policy or Result(0, stdout=_policy(self.release, argv[2:]))
        if "apt-get" in argv and "install" in argv:
            return Result(self.apt_code)
        return result


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))


def _install(box: _Box) -> list[list[str]]:
    # An account bootstrap: the answer is the account's own program's, read strictly.
    # (A workstation self-run warns and goes on: tests/modules/test_dev_stacks.py.)
    Playwright().install(Ctx(os=UBUNTU, ex=box, account_bootstrap=True))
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
    as_account = [c for c in inner.calls if c[:2] == ["sudo", "--user=dev"]]
    as_root = [c for c in inner.calls if c[:2] != ["sudo", "--user=dev"]]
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


# --- root installs only names from Playwright's own table ----------------------------

ARCH = OsInfo("arch", "arch", "x86_64", headless=True)


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from devboost.core import log

    seen: list[str] = []
    monkeypatch.setattr(log, "warn", seen.append)
    return seen


def _apt_installs(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if "apt-get" in c and "install" in c]


def test_a_name_outside_the_table_is_skipped_with_a_warning(warnings: list[str]) -> None:
    # A well-formed package name is not enough: the account's npx printed this list, and
    # it would otherwise pick any package in the archive for root to install.
    answer = Result(
        1, stdout="Missing system dependencies (3):\n  libgbm1\n  libnss3\n  openssh-server\n"
    )
    calls = _install(_Box(dry_run=answer))
    assert _apt_installs(calls) == [["sudo", "apt-get", "install", "-y", "libgbm1", "libnss3"]]
    assert not [c for c in calls if "openssh-server" in c]
    assert len(warnings) == 1 and "openssh-server" in warnings[0]


def test_only_names_outside_the_table_installs_nothing_and_goes_on(warnings: list[str]) -> None:
    answer = Result(1, stdout="Missing system dependencies (2):\n  nmap\n  sudo\n")
    calls = _install(_Box(dry_run=answer))
    assert _apt_installs(calls) == []
    assert len(warnings) == 1 and "nmap" in warnings[0] and "sudo" in warnings[0]
    assert ["npx", "--yes", "playwright", "install", "chromium-headless-shell"] in calls


def test_a_dependency_apt_would_pull_in_is_left_to_apt(warnings: list[str]) -> None:
    # `apt-get install -s` lists transitive dependencies too. Root does not name them:
    # apt installs them itself as dependencies of the listed libraries.
    answer = Result(
        1, stdout="Missing system dependencies (2):\n  libavahi-client3\n  libcups2t64\n"
    )
    calls = _install(_Box(dry_run=answer))
    assert _apt_installs(calls) == [["sudo", "apt-get", "install", "-y", "libcups2t64"]]


@pytest.mark.parametrize(
    "name",
    [
        "libcairo2", "libgbm1", "libwayland-client0", "libxkbcommon0", "libxrandr2",
        # the `tools` group `install-deps chromium` always adds
        "xvfb", "fonts-liberation", "fonts-noto-color-emoji", "libfontconfig1", "xfonts-cyrillic",
    ],
)
@pytest.mark.parametrize("release", ["t64", "old"])
def test_every_name_of_playwrights_table_is_installable(
    name: str, release: str, warnings: list[str]
) -> None:
    answer = Result(1, stdout=f"Missing system dependencies (1):\n  {name}\n")
    calls = _install(_Box(dry_run=answer, release=release))
    assert _apt_installs(calls) == [["sudo", "apt-get", "install", "-y", name]]
    assert warnings == []
    assert not [c for c in calls if "apt-cache" in c]  # no renamed name: nothing to ask


# --- a renamed library: one name, the one this release has ---------------------------


def _missing(*names: str) -> Result:
    listed = "".join(f"  {n}\n" for n in names)
    return Result(1, stdout=f"Missing system dependencies ({len(names)}):\n{listed}")


@pytest.mark.parametrize("base", _RENAMED)
@pytest.mark.parametrize("printed", ["old name", "t64 name", "both"])
@pytest.mark.parametrize("release", ["t64", "old"])
def test_a_renamed_library_is_installed_once_under_this_releases_name(
    base: str, printed: str, release: str, warnings: list[str]
) -> None:
    names = {"old name": [base], "t64 name": [f"{base}t64"], "both": [base, f"{base}t64"]}
    calls = _install(_Box(dry_run=_missing(*names[printed], "libnss3"), release=release))
    wanted = f"{base}t64" if release == "t64" else base
    assert _apt_installs(calls) == [["sudo", "apt-get", "install", "-y", wanted, "libnss3"]]
    assert warnings == []


def test_the_release_is_asked_of_apt_by_root_not_taken_from_the_account() -> None:
    inner = _Box(dry_run=_missing("libasound2", "libasound2t64", "libcups2"), release="old")
    Playwright().install(Ctx(os=UBUNTU, ex=DemotingExecutor(inner, "dev")))
    asked = [c for c in inner.calls if "apt-cache" in c]
    assert len(asked) == 1 and asked[0][:2] == ["apt-cache", "policy"]  # root-run: no sudo -u
    assert set(asked[0][2:]) == {"libasound2", "libasound2t64", "libcups2", "libcups2t64"}
    assert ["apt-get", "install", "-y", "libasound2", "libcups2"] in inner.calls


@pytest.mark.parametrize(
    "policy",
    [
        Result(0, stdout=""),  # apt knows neither name: an empty index, not an old release
        Result(100, stderr="E: could not open lock file"),
        Result(0, stdout="libasound2:\n  Installed: (none)\n  Candidate: (none)\n"),
    ],
)
def test_a_library_apt_has_under_neither_name_fails_the_step(policy: Result) -> None:
    box = _Box(dry_run=_missing("libasound2"), policy=policy)
    with pytest.raises(InstallError, match="libasound2"):
        _install(box)
    assert _apt_installs(box.calls) == []


def test_arch_installs_chromiums_libraries_with_pacman() -> None:
    box = _Box()
    Playwright().install(Ctx(os=ARCH, ex=box))
    pacman = [c for c in box.calls if c[:5] == ["sudo", "pacman", "-S", "--needed", "--noconfirm"]]
    assert len(pacman) == 1
    assert {"alsa-lib", "at-spi2-core", "libcups", "mesa", "nss", "libxkbcommon"} <= set(pacman[0])
    assert not [c for c in box.calls if "dnf" in c or "apt-get" in c or "--dry-run" in c]
    assert ["npx", "--yes", "playwright", "install", "chromium-headless-shell"] in box.calls


def test_arch_reports_a_failed_library_install() -> None:
    box = _Box(scripts={"pacman": Result(1)})
    with pytest.raises(InstallError, match="pacman"):
        Playwright().install(Ctx(os=ARCH, ex=box))


# --- the dry-run's answer is bounded ---------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        # a count no honest list has; int() of it would raise ValueError, not InstallError
        Result(1, stdout=f"Missing system dependencies ({'9' * 5000}):\n  libnss3\n"),
        Result(1, stdout="Missing system dependencies (10000):\n" + "  libnss3\n" * 10000),
        # more output than any real answer
        Result(1, stdout="Missing system dependencies (1):\n  libnss3\n" + "\n" * 2_000_000),
        Result(0, stdout="x" * 2_000_000 + "\nAll system dependencies are installed.\n"),
        Result(1, stdout="Missing system dependencies (1):\n  " + "a" * 300 + "\n"),
        Result(124, stderr="sudo: timed out after 300s"),
    ],
)
def test_an_oversized_or_absurd_answer_fails_closed(answer: Result) -> None:
    box = _Box(dry_run=answer)
    with pytest.raises(InstallError, match="playwright") as err:
        _install(box)
    assert len(str(err.value)) < 1000
    assert not [c for c in box.calls if "apt-get" in c]


def test_the_warning_for_unknown_names_lists_a_few_and_a_count(warnings: list[str]) -> None:
    names = [f"pkg{i}" for i in range(60)]
    answer = Result(
        1, stdout="Missing system dependencies (61):\n" + "".join(f"  {n}\n" for n in names)
        + "  libnss3\n"
    )
    calls = _install(_Box(dry_run=answer))
    assert _apt_installs(calls) == [["sudo", "apt-get", "install", "-y", "libnss3"]]
    assert len(warnings) == 1 and len(warnings[0]) < 400
    assert "pkg0" in warnings[0] and "pkg59" not in warnings[0] and "60" in warnings[0]


def test_the_dry_run_has_a_timeout() -> None:
    timeouts: list[float | None] = []

    class _Timed(_Box):
        def run(self, argv: Sequence[str], **kw: Any) -> Result:
            if "--dry-run" in argv:
                timeouts.append(kw.get("timeout"))
            return super().run(argv, **kw)

    Playwright().install(Ctx(os=UBUNTU, ex=_Timed()))
    assert len(timeouts) == 1 and timeouts[0] and timeouts[0] <= 900
