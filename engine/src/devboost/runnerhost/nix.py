"""Multi-user Nix for a runner: install it when the machine has none, else report it.

`runners add` installs flakes, devenv, git and jq through an existing Nix but never Nix
itself (it needs root), and it accepts only a multi-user one: a daemon socket at
``/nix/var/nix/daemon-socket/socket``. Presence is read from the filesystem, never from
PATH: under sudo's ``secure_path`` a present ``nix`` is often not found.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Collection, Sequence
from pathlib import Path

from devboost.core.errors import InstallError
from devboost.exec.primitives.remote_script import run_script
from devboost.media.catalog import nix_installer_pin
from devboost.model import Ctx
from devboost.runnerhost import Step

NIX_ROOT = Path("/nix")
ETC_NIX = Path("/etc/nix")
#: Where systemd reads system units from (systemd.unit(5), "System Unit Search Path").
UNIT_DIRS: tuple[Path, ...] = tuple(
    Path(p)
    for p in (
        "/etc/systemd/system",
        "/run/systemd/system",
        "/usr/local/lib/systemd/system",
        "/usr/lib/systemd/system",
        "/lib/systemd/system",
    )
)
_UNITS = (
    "nix-daemon.service",
    "nix-daemon.socket",
    "determinate-nixd.service",
    "determinate-nixd.socket",
)
_SOCKET = "var/nix/daemon-socket/socket"
#: The installer's flags, from its README and `src/cli/mod.rs` (read 2026-12-05):
#: `--no-confirm` runs unattended; an empty `--diagnostic-endpoint` sends no install report.
INSTALLER_ARGS = ("install", "linux", "--no-confirm", "--diagnostic-endpoint=")
_START_DAEMON = "sudo systemctl enable --now nix-daemon.socket"


def installer_url() -> str:
    return f"https://install.determinate.systems/nix/tag/v{nix_installer_pin()}"


def _daemon_socket(nix_root: Path) -> bool:
    try:
        return stat.S_ISSOCK((nix_root / _SOCKET).stat().st_mode)
    except OSError:
        return False


def ensure(
    ctx: Ctx, *, nix_root: Path = NIX_ROOT, unit_dirs: Sequence[Path] = UNIT_DIRS
) -> Step:
    """Install multi-user Nix when the machine has none; never change one that is there."""
    if _daemon_socket(nix_root):
        return Step("nix", "ready", "multi-user (daemon socket present)")
    # lexists: the installer links its units out of /nix, and a dangling link is still Nix.
    if any(os.path.lexists(d / unit) for d in unit_dirs for unit in _UNITS):
        return Step("nix", "needed", "Nix is installed but its daemon is not up", _START_DAEMON)
    if any(os.path.lexists(nix_root / p) for p in ("receipt.json", "store", _SOCKET)):
        return Step(
            "nix", "needed",
            f"{nix_root} holds a Nix with no daemon (single-user, or installed with no init "
            "system); a runner needs the multi-user daemon, and no one command converts it, "
            "so it was left as it is",
        )
    if ctx.dry_run:
        return Step("nix", "would-install", "the Determinate Systems installer, multi-user")
    run_script(ctx, "nix", installer_url(), "sh", *INSTALLER_ARGS)
    if not _daemon_socket(nix_root):
        raise InstallError("nix", f"test -S {nix_root / _SOCKET}", 1)
    return Step("nix", "installed", "multi-user, flakes on")


def _settings(path: Path, seen: set[Path]) -> list[tuple[Path, str, list[str]]]:
    """Every ``name = values`` line of *path* and the files it includes: (file, name, values)."""
    if path in seen:
        return []
    seen.add(path)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # a missing `!include` target, or no config at all
        return []
    found: list[tuple[Path, str, list[str]]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        words = line.split()
        if len(words) == 2 and words[0] in ("include", "!include"):
            found += _settings(path.parent / words[1], seen)  # an absolute path wins the join
        elif "=" in line:
            name, _, value = line.partition("=")
            found.append((path, name.strip(), value.split()))
    return found


def trusted_problem(
    ctx: Ctx, account: str, groups: Collection[str], *, etc_nix: Path = ETC_NIX
) -> str | None:
    """Why *account* is a Nix trusted user (which makes it root), or None. Changes nothing.

    A listing anywhere counts, even one a later line would override: for a hostile
    account the safe answer is to have the owner look.
    """
    seen: set[Path] = set()
    marks = {account, "*", *(f"@{g}" for g in groups)}
    for conf in ("nix.conf", "nix.custom.conf"):
        for path, name, values in _settings(etc_nix / conf, seen):
            hit = sorted(marks.intersection(values))
            if name in ("trusted-users", "extra-trusted-users") and hit:
                return (
                    f"{path} lists {hit[0]} in {name}, which makes the account {account} a "
                    "Nix trusted user (as good as root); remove it there"
                )
    return None
