"""The `devenv` profile: multi-user Nix for a workstation, devenv, and devenv's cache."""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.exec.resources import resource_path
from devboost.model import Ctx
from devboost.modules import devenv
from devboost.modules.devenv import CACHE_KEY, CACHE_URL, Devenv, Nix
from devboost.runnerhost import Step
from devboost.runnerhost import nix as nixhost
from tests.scripted import Scripted

UBUNTU = OsInfo(distro="ubuntu", family="debian", arch="x86_64", headless=True)
MAC = OsInfo(distro="macos", family="macos", arch="aarch64")
NIX = "/nix/var/nix/profiles/default/bin/nix"
PROFILE_ADD = [
    NIX, "--extra-experimental-features", "nix-command flakes",
    "profile", "install", "nixpkgs#devenv",
]


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home, an /etc/nix and a LaunchDaemons dir under *tmp_path*."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    (tmp_path / "etc-nix").mkdir()
    (tmp_path / "launchd").mkdir()
    monkeypatch.setattr(nixhost, "ETC_NIX", tmp_path / "etc-nix")
    monkeypatch.setattr(devenv, "LAUNCH_DAEMONS", tmp_path / "launchd")
    return tmp_path


def _conf(box: Path, name: str, text: str) -> Path:
    path = box / "etc-nix" / name
    path.write_text(text, encoding="utf-8")
    return path


def _devenv_bin(box: Path) -> None:
    b = box / "home" / ".nix-profile" / "bin" / "devenv"
    b.parent.mkdir(parents=True)
    b.write_text("")


def _cache(text: str) -> str:
    return f"{text}extra-substituters = {CACHE_URL}\nextra-trusted-public-keys = {CACHE_KEY}\n"


@dataclass
class Recording(Scripted):
    """Scripted, also keeping what each call was handed on stdin."""

    stdins: list[str | None] = field(default_factory=list)

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        self.stdins.append(kw.get("stdin"))
        return super().run(argv, **kw)


def _ctx(os_info: OsInfo = UBUNTU, answers: dict[str, Result] | None = None) -> Ctx:
    """A context whose executor answers each command (space-separated argv prefix)."""
    keyed = {tuple(k.split()): v for k, v in (answers or {}).items()}
    return Ctx(os=os_info, ex=Recording(answers=keyed))


# --- the cache settings are devenv's own ------------------------------------------------


def test_the_cache_is_the_one_devenvs_docs_name() -> None:
    # devenv v2.4.0 docs/src/content/docs/binary-caching.mdx, "Configuring the caches in
    # the daemon".
    assert CACHE_URL == "https://devenv.cachix.org"
    assert CACHE_KEY == "devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw="


# --- nix --------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["ready", "installed"])
def test_nix_installs_through_the_runner_installer_with_sudo(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    seen: list[dict[str, object]] = []

    def ensure(ctx: Ctx, **kw: object) -> Step:
        seen.append(kw)
        return Step("nix", state)  # type: ignore[arg-type]

    monkeypatch.setattr(nixhost, "ensure", ensure)
    Nix().install(_ctx())
    assert seen == [{"sudo": True}]


def test_nix_that_is_there_but_not_ready_is_reported_never_installed_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = Step("nix", "needed", "/etc/nix is there but no Nix daemon is", "sudo fix-it")
    monkeypatch.setattr(nixhost, "ensure", lambda ctx, **kw: step)
    with pytest.raises(InstallError, match="no Nix daemon"):
        Nix().install(_ctx())


def test_nix_is_verified_by_the_daemon_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nixhost, "daemon_ready", lambda root: root == Path("/nix"))
    assert Nix().verify(_ctx()) is True


# --- devenv: where the cache goes ---------------------------------------------------------


def test_the_cache_goes_to_the_custom_conf_the_installer_includes(box: Path) -> None:
    _conf(box, "nix.conf", "max-jobs = auto\n!include nix.custom.conf\n")
    assert devenv.cache_conf() == box / "etc-nix" / "nix.custom.conf"


def test_the_cache_goes_to_nix_conf_when_nothing_is_included(box: Path) -> None:
    _conf(box, "nix.conf", "max-jobs = auto\n")
    assert devenv.cache_conf() == box / "etc-nix" / "nix.conf"


@pytest.mark.parametrize("where", ["nix.conf", "nix.custom.conf"])
def test_a_cache_already_configured_anywhere_counts(box: Path, where: str) -> None:
    _conf(box, "nix.conf", "!include nix.custom.conf\n")
    _conf(box, where, _cache("!include nix.custom.conf\n" if where == "nix.conf" else ""))
    assert devenv.cache_configured() is True


def test_half_a_cache_is_not_a_cache(box: Path) -> None:
    _conf(box, "nix.conf", f"extra-substituters = {CACHE_URL}\n")
    assert devenv.cache_configured() is False


# --- devenv: install ------------------------------------------------------------------------


def test_linux_install_adds_devenv_as_the_user_and_the_cache_as_root(box: Path) -> None:
    _conf(box, "nix.conf", "!include nix.custom.conf\n")
    ctx = _ctx(answers={"systemctl is-active --quiet nix-daemon.service": Result(0),
                  "systemctl is-active --quiet determinate-nixd.service": Result(3)})

    Devenv().install(ctx)

    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert PROFILE_ADD in calls  # the user's own profile: no sudo
    tee = ["sudo", "tee", "-a", str(box / "etc-nix" / "nix.custom.conf")]
    assert tee in calls
    assert ctx.ex.stdins[calls.index(tee)] == devenv.cache_text()  # type: ignore[attr-defined]
    assert ["sudo", "systemctl", "restart", "nix-daemon.service"] in calls
    assert ["sudo", "systemctl", "restart", "determinate-nixd.service"] not in calls


def test_the_written_cache_is_read_back_and_trusts_nobody(box: Path) -> None:
    """The daemon's own config carries the cache, so no account becomes a trusted user
    (one would be as good as root, and a runner account may share this machine)."""
    conf = _conf(box, "nix.conf", "!include nix.custom.conf\n")
    text = devenv.cache_text()
    (box / "etc-nix" / "nix.custom.conf").write_text(text, encoding="utf-8")

    assert devenv.cache_configured() is True
    assert "trusted-users" not in text
    assert nixhost.trusted_problem(_ctx(), "runner", ("runner",), etc_nix=conf.parent) is None


def test_determinate_nix_restarts_its_own_daemon(box: Path) -> None:
    _conf(box, "nix.conf", "")
    _devenv_bin(box)
    ctx = _ctx(answers={"systemctl is-active --quiet determinate-nixd.service": Result(0)})

    Devenv().install(ctx)

    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "systemctl", "restart", "determinate-nixd.service"] in calls
    assert PROFILE_ADD not in calls  # devenv is already in the profile


@pytest.mark.parametrize(
    "plist", ["org.nixos.nix-daemon", "systems.determinate.nix-daemon"]
)
def test_macos_kickstarts_the_daemon_that_is_installed(box: Path, plist: str) -> None:
    _conf(box, "nix.conf", "!include nix.custom.conf\n")
    (box / "launchd" / f"{plist}.plist").write_text("")
    ctx = _ctx(MAC)

    Devenv().install(ctx)

    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "launchctl", "kickstart", "-k", f"system/{plist}"] in calls
    assert not any("systemctl" in c for c in calls)


def test_a_configured_cache_is_not_written_again_or_the_daemon_restarted(box: Path) -> None:
    _conf(box, "nix.conf", _cache(""))
    ctx = _ctx()

    Devenv().install(ctx)

    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert calls == [PROFILE_ADD]


def test_a_failed_profile_add_raises_naming_it(box: Path) -> None:
    _conf(box, "nix.conf", _cache(""))
    ctx = _ctx(answers={NIX: Result(1)})
    with pytest.raises(InstallError, match="nixpkgs#devenv"):
        Devenv().install(ctx)


def test_a_failed_cache_write_raises(box: Path) -> None:
    _conf(box, "nix.conf", "")
    _devenv_bin(box)
    ctx = _ctx(answers={"tee": Result(1)})
    with pytest.raises(InstallError, match="tee"):
        Devenv().install(ctx)


# --- devenv: verify and the macOS sudo probe ----------------------------------------------


def test_verify_needs_both_the_binary_and_the_cache(box: Path) -> None:
    _conf(box, "nix.conf", _cache(""))
    assert Devenv().verify(_ctx()) is False  # no binary yet
    _devenv_bin(box)
    assert Devenv().verify(_ctx()) is True
    _conf(box, "nix.conf", "")
    assert Devenv().verify(_ctx()) is False  # binary, no cache


def test_macos_asks_for_sudo_only_when_the_cache_is_missing(box: Path) -> None:
    _conf(box, "nix.conf", _cache(""))
    assert Devenv().sudo_needed(Ctx(os=MAC, ex=Scripted())) is False  # profile add is the user's
    _conf(box, "nix.conf", "")
    assert Devenv().sudo_needed(Ctx(os=MAC, ex=Scripted())) is True


def test_the_profile_resolves_to_both_modules() -> None:
    from devboost.core.profiles import expand, load_profiles
    from devboost.core.registry import load

    profiles = load_profiles(resource_path("profiles.toml"))
    assert expand(["devenv"], profiles, load()) == ["nix", "devenv-cli"]


def test_both_ask_for_sudo_on_macos() -> None:
    assert Nix.needs_sudo_on_macos and Devenv.needs_sudo_on_macos
    assert Devenv.requires == (Nix,)


# --- profiles -----------------------------------------------------------------------------


def test_devenv_is_opt_in_on_linux_and_default_on_macos() -> None:
    profiles = tomllib.loads(
        resource_path("profiles.toml").read_text(encoding="utf-8")
    )["profiles"]
    assert profiles["devenv"] == ["nix", "devenv-cli"]
    assert "devenv" in profiles["macos"]
    assert "devenv" not in profiles["full"] and "devenv" not in profiles["omarchy"]
