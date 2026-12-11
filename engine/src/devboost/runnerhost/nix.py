"""Multi-user Nix for a runner: install it when the machine has none, else report it.

`runners add` installs flakes, devenv, git and jq through an existing Nix but never Nix
itself (it needs root), and it accepts only a multi-user one: a daemon socket at
``/nix/var/nix/daemon-socket/socket``. Presence is read from the filesystem, never from
PATH: under sudo's ``secure_path`` a present ``nix`` is often not found.

The socket test is the one the `runners` tool makes (``[ -S … ]``), so a socket file left
behind by a daemon that is no longer running also reads as ready here.
"""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from pathlib import Path

from devboost.core import log
from devboost.core.errors import InstallError, UnsupportedOS
from devboost.exec.executor import system_scoped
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
#: `nix` package ships the units itself. Fedora's is looked up by distro id, not family:
#: RHEL, CentOS, Rocky and AlmaLinux do not carry it.
_DAEMON_PACKAGE = {
    "fedora": "sudo dnf install nix-daemon",
    "debian": "sudo apt-get install nix-setup-systemd",
}
#: The installer's flags, from its README and `src/cli/subcommand/install` (v3.24.5):
#: `--no-confirm` runs unattended. Its default is Determinate Nix.
INSTALLER_ARGS = ("install", "linux", "--no-confirm")
#: The same on a Mac: its planner is `macos`.
INSTALLER_ARGS_MACOS = ("install", "macos", "--no-confirm")
#: The install report's only off switch (detsys-ids-client 0.7.0, `is_telemetry_enabled`).
#: `--diagnostic-endpoint=` is not one: an empty endpoint fails to build its transport and
#: `build_or_default` then falls back to the default endpoint.
INSTALLER_ENV = "DETSYS_IDS_TELEMETRY=disabled"
#: The download's limits, added to `remote_script.DOWNLOAD`'s flags: seconds to connect,
#: seconds in all.
DOWNLOAD_LIMITS = ("--connect-timeout", "30", "--max-time", "600")
#: A config file larger than this is reported, not searched.
MAX_CONF_BYTES = 1 << 20
#: The installer's receipt is its whole plan as JSON (an SELinux policy's bytes included,
#: `ProvisionSelinux.policy_content`); one larger than this is not read.
MAX_RECEIPT_BYTES = 8 << 20
#: Who must own the receipt for what it says to count: /nix/receipt.json is root's.
RECEIPT_OWNER = 0
#: `ActionState` (v3.24.5 `src/action/stateful.rs`), as serde writes it in the receipt.
_DONE = ("Completed", "Skipped")
_NOT_DONE = ("Progress", "Uncompleted")


def installer_url(arch: str, platform: str = "linux") -> str:
    """The release asset the GitHub API's digest (the catalog pin) describes."""
    return (
        "https://github.com/DeterminateSystems/nix-installer/releases/download/"
        f"v{nix_installer_pin().version}/nix-installer-{arch}-{platform}"
    )


def daemon_ready(nix_root: Path = NIX_ROOT) -> bool:
    """Whether the multi-user daemon's socket is there (the same path on a Mac)."""
    return _daemon_socket(nix_root)


def _daemon_socket(nix_root: Path) -> bool:
    try:
        return stat.S_ISSOCK((nix_root / _SOCKET).stat().st_mode)
    except OSError:
        return False


def _exists(path: Path) -> bool:
    """Whether *path* is there, of any kind (the installer links its units out of /nix,
    and a dangling link is still Nix). Only not-found is absent: a path that cannot be
    examined (a dead FUSE or network mount, no permission) counts as present."""
    try:
        os.lstat(path)
    except OSError as exc:
        return exc.errno not in (errno.ENOENT, errno.ENOTDIR)
    return True


def _unit(unit: str, unit_dirs: Sequence[Path]) -> Path | None:
    """The file systemd would load for *unit*, or None."""
    return next((d / unit for d in unit_dirs if _exists(d / unit)), None)


def _masked(path: Path) -> str:
    """How *path* masks its unit, "" when it does not. systemd.unit(5): a unit file that
    is empty or a link to /dev/null is masked."""
    try:
        st = os.stat(path)
    except OSError:  # a dangling link masks nothing
        return ""
    if os.path.realpath(path) == "/dev/null":
        return "links to /dev/null"
    return "is empty" if stat.S_ISREG(st.st_mode) and st.st_size == 0 else ""


def _receipt(path: Path) -> tuple[str, bool] | None:
    """What the installer's receipt records: (the init system it was told to set up,
    whether every action is done). None when that cannot be read from it.

    The receipt is the `InstallPlan` as JSON (v3.24.5 `src/plan.rs`): `planner.init.init`
    is "Systemd" or "None" (`--init none`, a root-only Nix), and each of `actions` has
    its `state`. It is written when an action fails or the install is cancelled, and
    again after the last action: so an action that is not done means a failed install.
    """
    text = _read(path, limit=MAX_RECEIPT_BYTES, owner=RECEIPT_OWNER)
    try:
        plan = json.loads(text or "")
        init = plan["planner"]["init"]["init"]
        states = [action["state"] for action in plan["actions"]]
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    known = isinstance(init, str) and states and all(
        isinstance(s, str) and s in (*_DONE, *_NOT_DONE) for s in states
    )
    return (init, all(s in _DONE for s in states)) if known else None


def _units_step(units: dict[str, Path]) -> Step:
    """Units are there and the socket is not: the owner's command, never run here."""
    wanted = [u for u in _SOCKETS if u in units] or [u for u in _SERVICES if u in units]
    # Any masked unit, not only the ones to enable: a socket cannot start a masked service.
    masked = [u for u in units if _masked(units[u])]
    if masked:
        return Step(
            "nix", "needed",
            f"Nix is installed but its daemon is not up: {' and '.join(masked)} is masked "
            f"({units[masked[0]]} {_masked(units[masked[0]])}), which is the owner's decision",
        )
    return Step(
        "nix", "needed", "Nix is installed but its daemon is not up",
        f"{_ENABLE} {' '.join(wanted)}",
    )


def _recorded(nix_root: Path, units: dict[str, Path]) -> Step | None:
    """The step for a machine whose /nix holds an installer receipt and no daemon socket,
    read from what the receipt records. None: the units decide (a finished install)."""
    path = nix_root / "receipt.json"
    recorded = _receipt(path)
    if recorded is None:
        # Nothing is known about that install, so nothing that removes it is named.
        enable = _units_step(units).fix if units else ""
        return Step(
            "nix", "needed",
            f"{path} is there but could not be read as the Nix installer's receipt "
            "(not a regular file of root's, too large, or not its format), so whether "
            "that install finished cannot be told; it was left as it is"
            + (f". If it did finish, `{enable}` brings its daemon up" if enable else ""),
        )
    init, finished = recorded
    uninstaller = nix_root / "nix-installer"
    if not finished and _exists(uninstaller):
        return Step(
            "nix", "needed",
            "a Nix install on this machine did not finish (its receipt records steps "
            "that were not completed); uninstall it, then run this again",
            f"sudo {uninstaller} uninstall",
        )
    if not finished:
        return Step(
            "nix", "needed",
            "a Nix install on this machine did not finish (its receipt records steps "
            f"that were not completed) and left no uninstaller at {uninstaller}; it was "
            "left as it is",
        )
    if units:
        return None
    if init == "None":
        return Step(
            "nix", "needed",
            "this machine has a root-only Nix, installed without a daemon (`--init "
            "none`); a runner needs multi-user Nix, so it was left as it is",
        )
    return Step(
        "nix", "needed",
        f"{path} records a finished Nix install, but neither its systemd units nor its "
        "daemon socket are there; it was left as it is",
    )


def _links_into(path: Path, root: Path) -> bool:
    # os.path.islink: False on any error. Path.is_symlink raises on EIO, EACCES, ….
    return os.path.islink(path) and Path(os.path.realpath(path)).is_relative_to(
        os.path.realpath(root)
    )


def _present(ctx: Ctx, nix_root: Path, unit_dirs: Sequence[Path], fs_root: Path) -> Step | None:
    """The step for a Nix that is there without a daemon socket; None when there is no
    Nix at all. One reading of the disk for `ensure` and for a failed install's message,
    so the two cannot disagree."""
    units = {u: p for u in (*_SOCKETS, *_SERVICES) if (p := _unit(u, unit_dirs)) is not None}
    if _exists(nix_root / "receipt.json"):
        step = _recorded(nix_root, units)
        if step is not None:
            return step
    if units:
        return _units_step(units)
    # /nix of any kind counts, an empty directory too: the installer would accept one, but
    # it may be a mount point whose volume is not mounted, so it is the owner's to explain.
    signs = [p for p in (nix_root, *(fs_root / s for s in SIGNS)) if _exists(p)]
    if not signs:
        return None
    # The distro's package: not a link the Nix in /nix put in /usr/bin.
    packaged = [
        p for b in _PACKAGED if _exists(p := fs_root / b) and not _links_into(p, nix_root)
    ]
    package = _DAEMON_PACKAGE.get(
        ctx.os.distro if ctx.os.family == "fedora" else ctx.os.family, ""
    )
    interrupted = ", an install that was interrupted" if _exists(nix_root) else ""
    unitless = f"; {packaged[0]} comes with no daemon unit" if packaged and not package else ""
    return Step(
        "nix", "needed",
        f"{signs[0]} is there but no Nix daemon is (a single-user Nix, a package "
        f"without its daemon, one installed with no init system{interrupted}, or what an "
        f"uninstall left){unitless}; a runner needs the multi-user daemon, so it was left "
        "as it is",
        f"{package} && {_ENABLE} nix-daemon.socket" if packaged and package else "",
    )


def _install_failed(
    command: str, code: int, why: str, said: str, left: Step | None
) -> InstallError:
    """The installer's failure, with what the owner does next: what the next run will
    report (*left*). With `--no-confirm` a failed install is not reverted.
    Its output is captured, so the end of what it *said* is quoted."""
    err = InstallError("nix", command, code)
    if left is None:
        remedy = "It left nothing of Nix on this machine, so there is nothing to uninstall"
    else:
        remedy = f"Now: {left.detail}" + (f" (`{left.fix}`)" if left.fix else "")
    last = log.quoted(said.strip()[-300:])
    told = f" It said: {last!r}." if last else ""
    err.args = (f"module 'nix': the Nix installer {why} ({command}).{told} {remedy}",)
    return err


def _install(
    ctx: Ctx, arch: str, sha256: str, nix_root: Path, present: Callable[[], Step | None],
    *, sudo: bool = False,
) -> None:
    """Download the pinned installer binary, check its digest, run it.

    The upstream shell script only picks the architecture, downloads this same binary
    and runs it; running the binary directly is what lets its digest be checked.

    Everything here, the temp dir's `mktemp` and `rm` and the installer's own lookups
    (`systemctl`, `useradd`, …) included, runs on the system PATH with root's passwd
    home: a `sha256sum` in some `$HOME/.local/bin` never checks the digest.

    With *sudo* (an owner's account on a workstation) every one of those commands runs
    through sudo, the temp dir included: a binary root runs never sits in a directory
    the account could write to.
    """
    macos = ctx.os.family == "macos"
    ctx = replace(ctx, ex=system_scoped(ctx.ex))
    # The installer reads its settings from NIX_INSTALLER_* (a package URL, --force, …):
    # none of the caller's reach it. `env` does it because an executor only adds variables.
    unset = [arg for name in sorted(os.environ) if name.startswith("NIX_INSTALLER")
             for arg in ("-u", name)]
    args = INSTALLER_ARGS_MACOS if macos else INSTALLER_ARGS
    url = installer_url(arch, "darwin" if macos else "linux")
    with tmpdir.made(ctx, "nix", sudo=sudo) as tmp:
        binary = f"{tmp}/nix-installer"
        run = ["env", *unset, INSTALLER_ENV, binary, *args]
        for argv, stdin in (
            ([DOWNLOAD[0], *DOWNLOAD_LIMITS, *DOWNLOAD[1:], binary, url], None),
            (["sha256sum", "-c", "-"], f"{sha256}  {binary}\n"),
            (["chmod", "700", binary], None),
        ):
            res = ctx.ex.run(argv, stdin=stdin, sudo=sudo)
            if not res.ok:
                raise InstallError("nix", " ".join(argv), res.code)
        res = ctx.ex.run(run, sudo=sudo)
        command = " ".join(run)
        if res.code == 126:  # env(1): the command was found but could not be invoked
            raise _install_failed(
                command, res.code,
                f"could not be started: the temporary directory {os.path.dirname(tmp)} "
                "does not allow running programs (it may be mounted noexec). Run this "
                "command again with TMPDIR set to a root-owned directory that can run "
                "programs and that other users can enter: `sudo env TMPDIR=<directory> "
                "devboost runner`",
                res.stderr, present(),
            )
        if not res.ok:
            raise _install_failed(
                command, res.code, f"failed (exit {res.code})", res.stderr, present()
            )
        if not _daemon_socket(nix_root):
            raise _install_failed(
                command, 1, f"exited 0 but left no daemon socket at {nix_root / _SOCKET}",
                res.stderr, present(),
            )


def ensure(
    ctx: Ctx,
    *,
    nix_root: Path = NIX_ROOT,
    unit_dirs: Sequence[Path] = UNIT_DIRS,
    fs_root: Path = FS_ROOT,
    sudo: bool = False,
) -> Step:
    """Install multi-user Nix when the machine has none; never change one that is there.

    *sudo*: the caller is the owner's account on a workstation (`devboost install nix`),
    so the install runs through sudo instead of requiring root. On a Mac the installer's
    `macos` planner runs; it needs no systemd.
    """
    if _daemon_socket(nix_root):
        determinate = any(
            _exists(p)
            for p in (fs_root / "usr/local/bin/determinate-nixd", nix_root / "receipt.json")
        )
        kind = "Determinate Nix, multi-user" if determinate else "multi-user"
        return Step("nix", "ready", f"{kind} (daemon socket present)")

    def present() -> Step | None:
        return _present(ctx, nix_root, unit_dirs, fs_root)

    found = present()
    if found is not None:
        return found
    macos = ctx.os.family == "macos"
    if not macos and not (fs_root / SYSTEMD_RUNNING).is_dir():
        return Step(
            "nix", "needed",
            "multi-user Nix needs systemd, which is not running on this machine",
        )
    key = f"{ctx.os.arch}-darwin" if macos else ctx.os.arch
    sha256 = nix_installer_pin().sha256.get(key)
    if sha256 is None:
        raise UnsupportedOS(f"no pinned Nix installer binary for {key!r}")
    if ctx.dry_run:  # before the root check: a dry run says what the real run would do
        return Step("nix", "would-install", "Determinate Nix, multi-user, by its installer")
    if os.geteuid() != 0 and not sudo:
        # As a user the installer re-runs itself through sudo, from that user's temp dir.
        return Step("nix", "needed", "installing Nix needs root; run this as root")
    _install(ctx, ctx.os.arch, sha256, nix_root, present, sudo=sudo and os.geteuid() != 0)
    return Step("nix", "installed", "Determinate Nix, multi-user, flakes on")


def _read(path: Path, *, limit: int | None = None, owner: int | None = None) -> str | None:
    """The text of a regular file of at most *limit* bytes (MAX_CONF_BYTES when not
    given); "" when there is nothing to read (missing, or not a regular file: a FIFO or
    device is opened without blocking and never read), None when it is larger. With
    *owner*, a link is not followed and a file of anyone else's is nothing to read."""
    limit = MAX_CONF_BYTES if limit is None else limit
    follow = 0 if owner is None else os.O_NOFOLLOW
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | follow)
    except OSError:  # a missing `!include` target, or no config at all
        return ""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or owner not in (None, st.st_uid):
        os.close(fd)
        return ""
    with os.fdopen(fd, "rb") as handle:
        try:
            data = handle.read(limit + 1)
        except OSError:
            return ""
    return None if len(data) > limit else data.decode("utf-8", errors="replace")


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


def conf_settings(path: Path) -> list[tuple[Path, str, list[str]]]:
    """Every ``name = values`` line of the Nix config *path* and what it includes."""
    return _settings(path, set(), [])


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
