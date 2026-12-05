"""Multi-user Nix for a runner: install it when the machine has none, else report it.

`runners add` installs flakes, devenv, git and jq through an existing Nix but never Nix
itself (it needs root), and it accepts only a multi-user one: a daemon socket at
``/nix/var/nix/daemon-socket/socket``. Presence is read from the filesystem, never from
PATH: under sudo's ``secure_path`` a present ``nix`` is often not found.

The socket test is the one the `runners` tool makes (``[ -S … ]``), so a socket file left
behind by a daemon that is no longer running also reads as ready here.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Collection, Sequence
from pathlib import Path

from devboost.core import log
from devboost.core.errors import InstallError, UnsupportedOS
from devboost.exec.primitives import tmpdir
from devboost.exec.primitives.remote_script import DOWNLOAD
from devboost.media.catalog import nix_installer_pin
from devboost.model import Ctx
from devboost.runnerhost import Step

NIX_ROOT = Path("/nix")
ETC_NIX = Path("/etc/nix")
FS_ROOT = Path("/")
#: Where systemd reads system units from (systemd.unit(5), "System Unit Search Path"),
#: in its order: the first directory that holds a unit decides (a mask in /etc wins).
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
_SOCKETS = ("determinate-nixd.socket", "nix-daemon.socket")
_SERVICES = ("determinate-nixd.service", "nix-daemon.service")
#: What a distro package puts in /usr/bin. Fedora's `nix-core` alone ships only `nix`,
#: Debian's `nix-bin` alone ships these and no unit (file lists read 2026-12-05).
_PACKAGED = ("usr/bin/nix", "usr/bin/nix-env", "usr/bin/nix-daemon")
#: Paths under the filesystem root that each mean "a Nix is here", besides /nix and the
#: units: a package, the Determinate daemon, NixOS, or a Nix configuration.
SIGNS = (
    *_PACKAGED,
    "usr/local/bin/nix",
    "usr/local/bin/determinate-nixd",
    "run/current-system/sw/bin/nix",
    "etc/nix",
    "etc/NIXOS",
)
#: sd_booted(3): systemd is the running init exactly when this is a directory.
SYSTEMD_RUNNING = "run/systemd/system"
_SOCKET = "var/nix/daemon-socket/socket"
_ENABLE = "sudo systemctl enable --now"
#: The package that ships nix-daemon.socket where the binaries come without it (Fedora's
#: nix.spec `%files daemon`; Debian and Ubuntu's `nix-setup-systemd` file list). Arch's
#: `nix` package ships the units itself.
_DAEMON_PACKAGE = {
    "fedora": "sudo dnf install nix-daemon",
    "debian": "sudo apt-get install nix-setup-systemd",
}
#: The installer's flags, from its README and `src/cli/subcommand/install` (v3.24.5):
#: `--no-confirm` runs unattended. Its default is Determinate Nix.
INSTALLER_ARGS = ("install", "linux", "--no-confirm")
#: The install report's only off switch (detsys-ids-client 0.7.0, `is_telemetry_enabled`).
#: `--diagnostic-endpoint=` is not one: an empty endpoint fails to build its transport and
#: `build_or_default` then falls back to the default endpoint.
INSTALLER_ENV = "DETSYS_IDS_TELEMETRY=disabled"
#: A config file larger than this is reported, not searched.
MAX_CONF_BYTES = 1 << 20


def installer_url(arch: str) -> str:
    """The release asset the GitHub API's digest (the catalog pin) describes."""
    return (
        "https://github.com/DeterminateSystems/nix-installer/releases/download/"
        f"v{nix_installer_pin().version}/nix-installer-{arch}-linux"
    )


def _daemon_socket(nix_root: Path) -> bool:
    try:
        return stat.S_ISSOCK((nix_root / _SOCKET).stat().st_mode)
    except OSError:
        return False


def _unit(unit: str, unit_dirs: Sequence[Path]) -> Path | None:
    """The file systemd would load for *unit*, or None. lexists: the installer links its
    units out of /nix, and a dangling link is still Nix."""
    return next((d / unit for d in unit_dirs if os.path.lexists(d / unit)), None)


def _masked(path: Path) -> bool:
    return path.is_symlink() and os.readlink(path) == "/dev/null"


def _units_step(units: dict[str, Path]) -> Step:
    """Units are there and the socket is not: the owner's command, never run here."""
    wanted = [u for u in _SOCKETS if u in units] or [u for u in _SERVICES if u in units]
    # Any masked unit, not only the ones to enable: a socket cannot start a masked service.
    masked = [u for u in units if _masked(units[u])]
    if masked:
        return Step(
            "nix", "needed",
            f"Nix is installed but its daemon is not up: {' and '.join(masked)} is masked "
            f"({units[masked[0]]} links to /dev/null), which is the owner's decision",
        )
    return Step(
        "nix", "needed", "Nix is installed but its daemon is not up",
        f"{_ENABLE} {' '.join(wanted)}",
    )


def _install_failed(
    command: str, code: int, why: str, said: str, nix_root: Path
) -> InstallError:
    """The installer's failure, with what the owner does next. With `--no-confirm` a
    failed install is not reverted: its receipt and a copy of the installer stay in /nix.
    Its output is captured, so the end of what it *said* is quoted."""
    err = InstallError("nix", command, code)
    uninstaller = nix_root / "nix-installer"
    remedy = (
        f"What it installed was left in place: run `sudo {uninstaller} uninstall`, then "
        "run this again"
        if os.path.lexists(uninstaller)
        else "It left no uninstaller in /nix, so there is nothing to uninstall"
    )
    last = log.quoted(said.strip()[-300:])
    told = f" It said: {last!r}." if last else ""
    err.args = (f"module 'nix': the Nix installer {why} ({command}).{told} {remedy}",)
    return err


def _install(ctx: Ctx, arch: str, sha256: str, nix_root: Path) -> None:
    """Download the pinned installer binary, check its digest, run it.

    The upstream shell script only picks the architecture, downloads this same binary
    and runs it; running the binary directly is what lets its digest be checked.
    """
    # The installer reads its settings from NIX_INSTALLER_* (a package URL, --force, …):
    # none of the caller's reach it. `env` does it because an executor only adds variables.
    unset = [arg for name in sorted(os.environ) if name.startswith("NIX_INSTALLER")
             for arg in ("-u", name)]
    with tmpdir.made(ctx, "nix") as tmp:
        binary = f"{tmp}/nix-installer"
        run = ["env", *unset, INSTALLER_ENV, binary, *INSTALLER_ARGS]
        for argv, stdin in (
            ([*DOWNLOAD, binary, installer_url(arch)], None),
            (["sha256sum", "-c", "-"], f"{sha256}  {binary}\n"),
            (["chmod", "700", binary], None),
        ):
            res = ctx.ex.run(argv, stdin=stdin)
            if not res.ok:
                raise InstallError("nix", " ".join(argv), res.code)
        res = ctx.ex.run(run)
        command = " ".join(run)
        if not res.ok:
            raise _install_failed(
                command, res.code, f"failed (exit {res.code})", res.stderr, nix_root
            )
        if not _daemon_socket(nix_root):
            raise _install_failed(
                command, 1, f"exited 0 but left no daemon socket at {nix_root / _SOCKET}",
                res.stderr, nix_root,
            )


def ensure(
    ctx: Ctx,
    *,
    nix_root: Path = NIX_ROOT,
    unit_dirs: Sequence[Path] = UNIT_DIRS,
    fs_root: Path = FS_ROOT,
) -> Step:
    """Install multi-user Nix when the machine has none; never change one that is there."""
    determinate = any(
        os.path.lexists(p)
        for p in (fs_root / "usr/local/bin/determinate-nixd", nix_root / "receipt.json")
    )
    if _daemon_socket(nix_root):
        kind = "Determinate Nix, multi-user" if determinate else "multi-user"
        return Step("nix", "ready", f"{kind} (daemon socket present)")
    found = {u: p for u in (*_SOCKETS, *_SERVICES) if (p := _unit(u, unit_dirs)) is not None}
    uninstaller = nix_root / "nix-installer"
    if not found and all(os.path.lexists(p) for p in (uninstaller, nix_root / "receipt.json")):
        return Step(
            "nix", "needed",
            "an earlier Nix install did not finish; uninstall it, then run this again",
            f"sudo {uninstaller} uninstall",
        )
    if found:
        return _units_step(found)
    # /nix of any kind counts, an empty directory too: the installer would accept one, but
    # it may be a mount point whose volume is not mounted, so it is the owner's to explain.
    signs = [p for p in (nix_root, *(fs_root / s for s in SIGNS)) if os.path.lexists(p)]
    if signs:
        package = _DAEMON_PACKAGE.get(ctx.os.family, "")
        packaged = any(os.path.lexists(fs_root / b) for b in _PACKAGED)
        return Step(
            "nix", "needed",
            f"{signs[0]} is there but no Nix daemon is (a single-user Nix, a package "
            "without its daemon, one installed with no init system, or what an "
            "uninstall left); a runner needs the multi-user daemon, so it was left as it is",
            f"{package} && {_ENABLE} nix-daemon.socket" if packaged and package else "",
        )
    if not (fs_root / SYSTEMD_RUNNING).is_dir():
        return Step(
            "nix", "needed",
            "multi-user Nix needs systemd, which is not running on this machine",
        )
    sha256 = nix_installer_pin().sha256.get(ctx.os.arch)
    if sha256 is None:
        raise UnsupportedOS(f"no pinned Nix installer binary for {ctx.os.arch!r}")
    if ctx.dry_run:
        return Step("nix", "would-install", "Determinate Nix, multi-user, by its installer")
    _install(ctx, ctx.os.arch, sha256, nix_root)
    return Step("nix", "installed", "Determinate Nix, multi-user, flakes on")


def _read(path: Path) -> str | None:
    """The text of a regular file of at most MAX_CONF_BYTES; "" when there is nothing to
    read (missing, or not a regular file: a FIFO or device is opened without blocking and
    never read), None when it is larger."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:  # a missing `!include` target, or no config at all
        return ""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return ""
    with os.fdopen(fd, "rb") as handle:
        try:
            data = handle.read(MAX_CONF_BYTES + 1)
        except OSError:
            return ""
    return None if len(data) > MAX_CONF_BYTES else data.decode("utf-8", errors="replace")


def _settings(
    path: Path, seen: set[str], too_large: list[Path]
) -> list[tuple[Path, str, list[str]]]:
    """Every ``name = values`` line of *path* and the files it includes: (file, name, values)."""
    real = os.path.realpath(path)  # one file, however an include spells its path
    if real in seen:
        return []
    seen.add(real)
    text = _read(path)
    if text is None:
        too_large.append(path)
        return []
    found: list[tuple[Path, str, list[str]]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        words = line.split()
        if len(words) == 2 and words[0] in ("include", "!include"):
            # an absolute path wins the join
            found += _settings(path.parent / words[1], seen, too_large)
        elif "=" in line:
            name, _, value = line.partition("=")
            found.append((path, name.strip(), value.split()))
    return found


def trusted_problem(
    ctx: Ctx, account: str, groups: Collection[str], *, etc_nix: Path = ETC_NIX
) -> str | None:
    """Why *account* is a Nix trusted user (which makes it root), or None. Changes nothing.

    A listing anywhere counts, even one a later line would override: for a hostile
    account the safe answer is to have the owner look. A file too large to search is a
    problem too, for the same reason.
    """
    seen: set[str] = set()
    too_large: list[Path] = []
    marks = {account, "*", *(f"@{g}" for g in groups)}
    for conf in ("nix.conf", "nix.custom.conf"):
        for path, name, values in _settings(etc_nix / conf, seen, too_large):
            hit = sorted(marks.intersection(values))
            if name in ("trusted-users", "extra-trusted-users") and hit:
                return (
                    f"{path} lists {hit[0]} in {name}, which makes the account {account} a "
                    "Nix trusted user (as good as root); remove it there"
                )
    if too_large:
        return (
            f"{too_large[0]} is too large to search (over {MAX_CONF_BYTES} bytes) for a "
            f"trusted-users line naming the account {account}; check it by hand"
        )
    return None
