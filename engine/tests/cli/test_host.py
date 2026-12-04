from __future__ import annotations

import threading
import time

from devboost.cli import host as plat
from devboost.cli.app import default_profile
from devboost.core.osinfo import OsInfo

MAC = OsInfo("macos", "macos", "aarch64")
FEDORA = OsInfo("fedora", "fedora", "x86_64")


def test_root_is_refused_on_macos_only() -> None:
    assert plat.invocation_error(MAC, "install", euid=0) is not None
    assert "Homebrew" in (plat.invocation_error(MAC, "install", euid=0) or "")
    assert plat.invocation_error(FEDORA, "install", euid=0) is None


def test_linux_only_commands_refused_on_macos() -> None:
    for cmd in ("installer", "accounts", "brain", "runner"):
        msg = plat.invocation_error(MAC, cmd, euid=501)
        assert msg is not None and "Linux-only" in msg
    assert plat.invocation_error(MAC, "install", euid=501) is None
    assert plat.invocation_error(FEDORA, "installer", euid=1000) is None
    assert plat.invocation_error(FEDORA, "pass", euid=1000) is None


def test_pass_is_allowed_on_macos() -> None:
    assert plat.invocation_error(MAC, "pass", euid=501) is None


def test_sudo_keepalive_validates_then_refreshes() -> None:
    seen: list[list[str]] = []
    refreshed = threading.Event()

    def _record(argv: list[str]) -> int:
        seen.append(argv)
        if argv == ["sudo", "-n", "-v"]:
            refreshed.set()
        return 0

    with plat.SudoKeepalive(run=_record, interval=0.01):
        # Wait for the refresh to happen rather than sleeping a fixed span and hoping.
        # A loaded CI runner can leave the keepalive thread unscheduled well past 50ms,
        # which failed this test on xcode-27 while the same commit passed on macos-15.
        assert refreshed.wait(timeout=5), f"no refresh within 5s (saw {seen})"
    assert seen[0] == ["sudo", "-v"]
    assert ["sudo", "-n", "-v"] in seen[1:]
    count = len(seen)
    time.sleep(0.03)
    assert len(seen) == count  # thread stopped on exit


def test_keep_awake_waits_on_our_pid() -> None:
    started: list[list[str]] = []
    plat.keep_awake(popen=lambda argv: started.append(argv))
    assert started[0][:3] == ["caffeinate", "-dimsu", "-w"]


def test_mac_session_is_noop_off_macos_and_in_dry_run() -> None:
    with plat.mac_session(FEDORA, dry_run=False):
        pass
    with plat.mac_session(MAC, dry_run=True):
        pass


def test_default_profile_on_macos() -> None:
    assert default_profile(MAC) == "macos"


def test_install_help_names_every_default_it_actually_uses() -> None:
    """`devboost install --help` said "default: `full`; `omarchy` on Omarchy" long after
    macOS was added to the map, so a Mac was told the wrong answer by its own binary.
    Pin the text to the map rather than to a copy of it."""
    from devboost.cli.app import _DEFAULT_PROFILE, install

    help_text = install.__doc__ or ""
    for distro, profile in _DEFAULT_PROFILE.items():
        assert profile in help_text, f"{distro} -> {profile} missing from install --help"
    assert "full" in help_text  # the fallback


def test_sudo_keepalive_reports_whether_sudo_was_granted() -> None:
    with plat.SudoKeepalive(run=lambda argv: 1, interval=10) as denied:
        assert denied.granted is False
    with plat.SudoKeepalive(run=lambda argv: 0, interval=10) as ok:
        assert ok.granted is True
