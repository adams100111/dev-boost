"""Install a managed user's bootstrap_profiles as that user.

Two ways. Isolated (``bootstrap_user(..., isolated=True)``): the module phase runs in a
child process that has become the account (``accounts/isolated.py``); root's process
never takes the account's HOME. In-process (the older way, kept for ``accounts create
--with-profile``): the modules run inside root's process through ``DemotingExecutor``,
which trusts the account's home.
"""

from __future__ import annotations

import math
import os
import pwd
import stat
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from devboost.accounts import isolated as iso
from devboost.accounts.config import AccountsError, ManagedUser
from devboost.accounts.reconcile import home_of
from devboost.core import log
from devboost.core.graph import toposort
from devboost.core.osinfo import OsInfo
from devboost.core.plan import PlannedModule, build_plan
from devboost.core.profiles import expand, load_profiles
from devboost.core.registry import load, validate_profiles
from devboost.core.runner import RunResult, module_ctx, run_plan
from devboost.core.settings import settings
from devboost.exec.executor import (
    AccountExecutor,
    DemotingExecutor,
    RootExecutor,
    system_scoped,
)
from devboost.exec.primitives import pkg
from devboost.exec.resources import SAFE_CWD, self_argv
from devboost.model import Ctx, Module

#: One ``os.fwalk`` yield: (dirpath, dirnames, filenames, an open fd for dirpath).
FwalkEntry = tuple[str, list[str], list[str], int]
Fwalk = Callable[[Path], Iterator[FwalkEntry]]
#: ``stat``/``chown`` of a *bare name* relative to an already-open directory fd.
StatAt = Callable[[str, int | None], os.stat_result]
ChownAt = Callable[[str, int, int, int | None], None]
#: ``open`` of a bare name relative to a directory fd, then ``fstat``/``fchown`` of that fd.
OpenAt = Callable[[str, int], int]
FstatFd = Callable[[int], os.stat_result]
FchownFd = Callable[[int, int, int], None]

#: sysctl that stops an unprivileged user hardlinking a file they neither own nor can
#: write. 1 on every distro dev-boost targets (Fedora, Debian/Ubuntu, Arch).
PROTECTED_HARDLINKS = Path("/proc/sys/fs/protected_hardlinks")

#: Cap on per-path warnings from one reclaim pass, so a HOME full of vanished cache files
#: (a concurrent `rm -rf`) cannot turn into unbounded log spam.
_WARN_LIMIT = 10


class HostInstallRefused(AccountsError):
    """A profile's host step did not install a package, to leave what the machine has
    alone (``pkg.WouldChangeInstalled``, keep mode): those packages were not installed
    and nothing ran as the account. The other modules' host steps still ran, and may
    have installed theirs. ``packages`` were asked for, ``reason`` is why they were
    refused, ``fix`` is the owner's own command."""

    def __init__(self, user: str, refusals: list[pkg.WouldChangeInstalled]) -> None:
        self.packages = tuple(dict.fromkeys(p for r in refusals for p in r.packages))
        self.reason = "; ".join(dict.fromkeys(r.reason for r in refusals))
        self.fix = f"sudo apt-get install {' '.join(self.packages)}"
        super().__init__(
            f"{user}: its profile was not installed, because installing "
            f"{', '.join(self.packages)} {self.reason}. {', '.join(self.packages)} "
            f"{'was' if len(self.packages) == 1 else 'were'} not installed and nothing "
            f"ran as the account. Run `{self.fix}` yourself, then run this again"
        )


def plan_profiles(
    tokens: list[str], root: Path, os_info: OsInfo, *, gpu_inject: bool = True
) -> tuple[dict[str, type[Module]], list[PlannedModule]]:
    """The registry and the plan for *tokens* on this OS, from root-owned inputs only."""
    modules = load()
    profiles = load_profiles(root / "profiles.toml")
    validate_profiles(modules, set(profiles))
    order = toposort(expand(tokens, profiles, modules), modules)
    return modules, build_plan(order, modules, os_info, gpu_inject=gpu_inject)


def isolated_plan(
    tokens: list[str], root: Path, os_info: OsInfo
) -> tuple[dict[str, type[Module]], list[PlannedModule]]:
    """The plan of an isolated account bootstrap: no GPU module is ever added to it.
    The one builder for the bootstrap itself and for every preview of it (--dry-run)."""
    return plan_profiles(tokens, root, os_info, gpu_inject=False)


def _run_profiles(
    ctx: Ctx, tokens: list[str], root: Path, *, gpu_inject: bool = True
) -> list[RunResult]:
    modules, plan = plan_profiles(tokens, root, ctx.os, gpu_inject=gpu_inject)
    return run_plan(plan, modules, ctx)


def _hand_to_root(ctx: Ctx, user: ManagedUser, root: Path) -> None:
    """Run this account's isolated bootstrap in a root process that can do it.

    Two cases end here: this process is not root (`devboost brain` runs as the admin
    and asks for sudo itself), or it is the frozen binary from somebody's home, which
    the account cannot read and so cannot run from. Either way root gets one command,
    in the foreground with the terminal: `accounts bootstrap <name>`, from the staged
    root-owned copy when frozen (``stage_binary`` has checked, in this process, that
    only root can replace that copy, before it is run). Its exit status is all that
    comes back.

    Under sudo this run's own ``DEVBOOST_*`` settings travel by name
    (``--preserve-env``), their values in sudo's environment and never in an argument:
    the root process reads the same registry, timeout and module settings as this one.
    What reaches the account is still chosen there, by ``account_env``.
    """
    am_root = os.geteuid() == 0
    ex = RootExecutor(ctx.ex) if am_root else system_scoped(ctx.ex)
    frozen = getattr(sys, "_MEIPASS", None) is not None
    argv = [str(iso.stage_binary(ex))] if frozen else self_argv()
    argv += ["accounts", "bootstrap", user.name]
    if root != settings.root:
        argv += ["--root", os.path.abspath(root)]  # the command starts in SAFE_CWD
    argv += ["--force"] if ctx.force else []
    argv += ["--dry-run"] if ctx.dry_run else []
    if not am_root:
        names = sorted(n for n in os.environ if n.startswith("DEVBOOST_"))
        argv = ["sudo", *([f"--preserve-env={','.join(names)}"] if names else []), "--", *argv]
    res = ex.run(argv, interactive=True, cwd=SAFE_CWD)
    if not res.ok:
        raise AccountsError(
            f"{user.name}: its bootstrap did not finish (status {res.code}) — see the "
            "lines above"
        )


def _fwalk_nofollow(home: Path) -> Iterator[FwalkEntry]:
    """``os.fwalk`` with the safe settings. Yields nothing when *home* is a symlink."""
    return os.fwalk(home, follow_symlinks=False)


def _stat_at(name: str, dir_fd: int | None) -> os.stat_result:
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _chown_at(name: str, uid: int, gid: int, dir_fd: int | None) -> None:
    # fchownat(dir_fd, name, …, AT_SYMLINK_NOFOLLOW): no parent component is re-resolved
    # and a symlink is chowned as a link, never through it.
    os.chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=False)


#: O_NOFOLLOW: a symlink (including one swapped in after the stat) fails with ELOOP instead
#: of being followed. O_NONBLOCK: a FIFO swapped in cannot hang the pass. O_NOCTTY: a tty
#: never becomes root's controlling terminal. Read-only: the fd is only fstat'ed/fchown'ed.
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


def _open_at(name: str, dir_fd: int) -> int:
    return os.open(name, _OPEN_FLAGS, dir_fd=dir_fd)


def _hardlinks_protected(marker: Path = PROTECTED_HARDLINKS) -> bool:
    """Is ``fs.protected_hardlinks`` on? Unreadable (non-Linux, container) counts as off."""
    try:
        return marker.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        return False


class _Warner:
    """Emits at most ``_WARN_LIMIT`` warnings, then one aggregate line."""

    def __init__(self, limit: int = _WARN_LIMIT) -> None:
        self.limit = limit
        self.count = 0

    def __call__(self, msg: str) -> None:
        self.count += 1
        if self.count <= self.limit:
            log.warn(msg)

    def summarise(self, what: str) -> None:
        if self.count > self.limit:
            log.warn(f"accounts: … and {self.count - self.limit} more {what}")


def _should_reclaim(
    st: os.stat_result, *, since: float, allow_hardlinks: bool
) -> str | None:
    """None when this entry must be handed back, else why it is left alone."""
    if st.st_uid != 0:
        return "not-root-owned"  # already the user's (or another account's)
    if st.st_mtime < since and st.st_ctime < since:
        return "predates-the-run"  # an admin put it there on purpose
    if not allow_hardlinks and stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
        return "multiply-linked"
    return None


def _fd_checked_chown(
    name: str,
    dirfd: int,
    shown: Path,
    *,
    uid: int,
    gid: int,
    since: float,
    open_at: OpenAt,
    fstat_fd: FstatFd,
    fchown_fd: FchownFd,
    failed: Callable[[str], None],
    linked: Callable[[str], None],
) -> bool:
    """Open *name* under *dirfd*, re-check the opened inode, and ``fchown`` that same fd.

    The check and the change are on one inode, so a hardlink (or any other swap) planted
    after the name ``stat`` cannot redirect the chown. True when the fd was chowned.
    """
    try:
        fd = open_at(name, dirfd)
    except OSError as exc:  # ELOOP: swapped for a symlink; ENOENT: vanished; ENXIO: socket
        failed(f"accounts: could not open {shown} to reclaim it — {exc}")
        return False
    try:
        st = fstat_fd(fd)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            # Only these two have a meaningful link count here (a directory cannot be
            # hardlinked); anything else could be a link to an inode outside HOME.
            failed(f"accounts: leaving {shown} root-owned — not a regular file or directory")
            return False
        why = _should_reclaim(st, since=since, allow_hardlinks=False)
        if why == "multiply-linked":
            linked(
                f"accounts: leaving {shown} root-owned — it has {st.st_nlink} hardlinks "
                "and fs.protected_hardlinks is off"
            )
            return False
        if why is not None:
            return False
        fchown_fd(fd, uid, gid)
    except OSError as exc:
        failed(f"accounts: could not reclaim {shown} — {exc}")
        return False
    finally:
        os.close(fd)
    return True


def reclaim_home(
    home: Path,
    *,
    uid: int,
    gid: int,
    since: float,
    fwalk: Fwalk = _fwalk_nofollow,
    stat_at: StatAt = _stat_at,
    chown_at: ChownAt = _chown_at,
    hardlinks_protected: Callable[[], bool] = _hardlinks_protected,
    open_at: OpenAt = _open_at,
    fstat_fd: FstatFd = os.fstat,
    fchown_fd: FchownFd = os.fchown,
) -> list[Path]:
    """Give (uid, gid) back every root-owned path under *home* touched since *since*.

    The root path of an ``accounts`` run writes plenty of user config in-process —
    ``jsonc_merge_deep``, ``atomic_write``, ``_zed.seed_files``, the ``fs.write`` helpers,
    the ``shell.py`` rc writers — and ``DemotingExecutor`` only demotes *shelled-out*
    commands, so those files land root-owned. One post-pass fixes all of them at once.

    Safety. This runs **as root** over a directory an unprivileged user owns and can
    rewrite at any instant, so every operation is performed against an already-open
    directory fd, never by re-resolving a path:

    * ``os.fwalk(follow_symlinks=False)`` opens each directory relative to its parent's fd
      and verifies with ``samestat`` that the fd it got is the directory it classified, so
      swapping a subdirectory for ``sub -> /etc`` mid-pass cannot make the walk descend
      into the target. (``os.walk`` would: it re-resolves by name, and ``lchown`` only
      guards the *final* component of a path.)
    * ownership is changed with ``os.chown(name, …, dir_fd=…, follow_symlinks=False)`` —
      a bare name against that verified fd, so no parent component is re-resolved, and a
      symlink planted inside HOME is chowned as a *link* whose target is never touched.
    * *home* itself is refused unless it is a real directory: ``os.fwalk`` yields nothing
      for a symlinked top, and this checks first so it can say why.
    * a path that was not root-owned is never touched, and neither is one that predates
      the run.

    Hardlinks. ``chown`` follows the *inode*, so a hardlink the user planted to a
    root-owned file elsewhere would hand that inode over. With ``fs.protected_hardlinks``
    at 1 (the default on every distro dev-boost targets) the kernel refuses to let the user
    link a file they neither own nor can both read and write, so multiply-linked files are
    reclaimed normally — which matters, because hardlink stores *inside* HOME are ordinary:
    ``uv`` links from ``~/.cache/uv`` into every venv, and ``pnpm``/``npm`` do the same from
    their content-addressable stores. The sysctl does not stop a link to a root-owned file
    the user can already read *and* write (e.g. a 0666 file on the same filesystem); reclaim
    then makes them its owner. That is a narrow, low-ceiling residual (they already had
    write access, and ``chown`` clears setuid/setgid bits), accepted here.

    When the sysctl is off or unreadable, the multiply-linked check is enforced on the
    inode that is actually changed: each candidate is opened relative to the directory fd
    with ``O_NOFOLLOW|O_NONBLOCK``, the *fd* is ``fstat``-ed and re-checked (root-owned,
    touched since *since*, a regular file with one link), and the *fd* is ``fchown``-ed. A
    link planted between the name ``stat`` and the change is therefore seen, and the file
    is left root-owned (and logged); a symlink cannot be opened that way, so it too is left
    root-owned while the sysctl is off. Hardlink stores stay root-owned in that mode.

    Errors. A path that vanishes, or refuses the open or the chown, is logged and skipped.
    The walk itself can still raise ``OSError`` — ``os.fwalk`` re-raises a failure on HOME
    itself (removed or unreadable after the check below) — so callers must contain it;
    ``bootstrap_user`` does. Returns the paths actually chowned, sorted.

    This is Linux-only in practice: ``accounts`` is in ``cli/host.LINUX_ONLY`` and the
    root guard in ``cli/host.invocation_error`` refuses euid 0 on macOS outright.
    """
    root = Path(home)
    try:
        top = stat_at(str(root), None)
    except OSError as exc:
        said = log.printable(str(exc), one_line=True)  # the path is the account's to name
        log.warn(f"accounts: cannot stat {root} — skipping the reclaim pass ({said})")
        return []
    if not stat.S_ISDIR(top.st_mode):
        kind = "a symlink" if stat.S_ISLNK(top.st_mode) else "not a directory"
        log.warn(f"accounts: {root} is {kind} — skipping the reclaim pass")
        return []

    allow_hardlinks = hardlinks_protected()
    failed, linked = _Warner(), _Warner()
    reclaimed: list[Path] = []

    for dirpath, dirnames, filenames, dirfd in fwalk(root):
        here = Path(dirpath)
        # Real subdirectories come back as their own dirpath, so taking directories from
        # the *parent's* listing visits each exactly once — and is the only way a
        # symlinked dir (listed, never entered) gets reclaimed as a link. `.` covers HOME
        # itself on the first yield.
        names = ["."] if here == root else []
        names += dirnames + filenames
        for name in names:
            try:
                st = stat_at(name, dirfd)
            except OSError as exc:  # vanished mid-walk
                failed(f"accounts: cannot stat {here / name} — {exc}")
                continue
            why = _should_reclaim(st, since=since, allow_hardlinks=allow_hardlinks)
            if why == "multiply-linked":
                linked(
                    f"accounts: leaving {here / name} root-owned — it has "
                    f"{st.st_nlink} hardlinks and fs.protected_hardlinks is off"
                )
                continue
            if why is not None:
                continue
            if allow_hardlinks:
                try:
                    chown_at(name, uid, gid, dirfd)
                except OSError as exc:
                    failed(f"accounts: could not reclaim {here / name} — {exc}")
                    continue
            else:
                if stat.S_ISLNK(st.st_mode):
                    linked(
                        f"accounts: leaving symlink {here / name} root-owned — it cannot "
                        "be re-checked through an fd while fs.protected_hardlinks is off"
                    )
                    continue
                if not _fd_checked_chown(
                    name, dirfd, here / name,
                    uid=uid, gid=gid, since=since, open_at=open_at, fstat_fd=fstat_fd,
                    fchown_fd=fchown_fd, failed=failed, linked=linked,
                ):
                    continue
            reclaimed.append(here if name == "." else here / name)

    failed.summarise("path(s) that could not be reclaimed")
    linked.summarise("multiply-linked path(s)")
    return sorted(reclaimed)


def _bootstrap_isolated(
    ctx: Ctx, user: ManagedUser, root: Path, *, handed_over: bool = False
) -> None:
    """Root's part here, then the module phase in a child that has become the account.

    This process keeps its own HOME and environment throughout, builds its plan from
    root-owned inputs only (the registry, ``profiles.toml`` under *root*, the OS), and
    reads nothing from the account's home. From the child it takes the exit status.

    A process that cannot do that itself (not root, or a frozen binary outside
    ``STAGE_DIR``) hands the whole step to one that can (``_hand_to_root``);
    *handed_over* marks that process, which must never hand over again.
    """
    tokens = list(user.bootstrap_profiles)
    modules, plan = isolated_plan(tokens, root, ctx.os)
    # What the account's process may take from the admin's environment: only what the
    # modules of this very plan declare.
    declared = frozenset(
        name for pm in plan if pm.skip_reason is None for name in modules[pm.name].env_names
    )
    frozen = getattr(sys, "_MEIPASS", None) is not None
    if os.geteuid() != 0 or (frozen and not iso.runs_staged()):
        if handed_over:
            raise AccountsError(
                f"{user.name}: its bootstrap must run as root"
                + (f", from the copy in {iso.STAGE_DIR}" if frozen else "")
            )
        _hand_to_root(ctx, user, root)
        return
    if frozen:
        iso.require_rooted(Path(sys.executable).resolve())
    acct = iso.lookup(user.name)
    env = iso.account_env(acct, os.environ, declared)
    iso.open_unpack_dir()
    iso.require_readable(acct, iso.bundle_paths(root), env=env)

    host = Ctx(os=ctx.os, ex=RootExecutor(ctx.ex), force=ctx.force, dry_run=ctx.dry_run)
    if not ctx.dry_run:
        pkg.refresh_index_once(host)  # as the install command does before its plan
        refused: list[pkg.WouldChangeInstalled] = []
        for pm in plan:
            if pm.skip_reason is not None:
                continue
            try:
                modules[pm.name]().host_setup(module_ctx(host, pm.name, None))
            except pkg.WouldChangeInstalled as exc:
                refused.append(exc)  # the other modules' too: one command for the owner
            except Exception as exc:
                raise AccountsError(
                    f"{user.name}: {pm.name}'s host step failed, nothing ran as the "
                    f"account — {exc}"
                ) from exc
        if refused:
            raise HostInstallRefused(user.name, refused)

    child = Ctx(
        os=ctx.os, ex=AccountExecutor(), force=ctx.force, dry_run=ctx.dry_run,
        account_bootstrap=True,
    )

    def module_phase() -> int:
        results = run_plan(plan, modules, child)
        return 1 if any(r.status == "fail" for r in results) else 0

    # No reclaim walk afterwards: nothing in this path writes in the home as root. The
    # modules run as the account, the key write runs as the account, and a host_setup
    # hook works with root-owned files only. A walk would be root reading a tree the
    # account controls, to chown files that cannot exist.
    code = iso.run_as_account(
        acct, module_phase, env=env, timeout=iso.phase_timeout(),
        scope=iso.slice_scope(host.ex, acct),
    )
    if code == iso.EXIT_SETUP:
        raise AccountsError(
            f"{user.name}: could not become the account — none of its modules ran"
        )
    if code < 0:
        raise AccountsError(f"{user.name}: its bootstrap was killed by signal {-code}")
    if code != 0:
        raise AccountsError(
            f"{user.name}: one or more modules failed in its bootstrap (status {code}) — "
            "see the lines above"
        )


def bootstrap_user(
    ctx: Ctx, user: ManagedUser, *, root: Path, isolated: bool = False,
    handed_over: bool = False,
) -> None:
    """Install user.bootstrap_profiles for *user*.

    ``isolated=True`` runs the whole module phase as the account, in a child process: use
    it for every account that may run code its owner does not control. It needs root, and
    a module that asks for root in it fails with ``HostStepRequired``.

    ``isolated=False`` is the in-process path: root for privileged commands, the user for
    the rest, with the modules' own file I/O done by root inside the account's home. It
    trusts that home, and says so.
    """
    if isolated:
        _bootstrap_isolated(ctx, user, root, handed_over=handed_over)
        return
    log.warn(
        f"accounts: bootstrapping {user.name} inside root's process — {user.name}'s home "
        "is trusted in this mode (anything already in it can redirect root's writes)"
    )
    old_home = os.environ.get("HOME")
    home = home_of(user)
    os.environ["HOME"] = home  # modules compute ~paths from $HOME
    # Floor to the second: a filesystem with 1 s timestamp granularity truncates, so a
    # file written in this very second would otherwise round below `since` and be missed.
    since = math.floor(time.time())
    try:
        demoted = Ctx(
            os=ctx.os,
            ex=DemotingExecutor(ctx.ex, user.name),
            force=ctx.force,
            dry_run=ctx.dry_run,
            account_bootstrap=True,
        )
        if not ctx.dry_run:
            # As the install command does before its plan: a module that asks the package
            # manager a question (Playwright's dry-run simulates an install) needs a
            # current index, and this path never went through that command.
            pkg.refresh_index_once(demoted)
        _run_profiles(demoted, list(user.bootstrap_profiles), root)
    finally:
        # Still inside the user's HOME: hand back whatever the in-process writers created
        # as root. Runs even when the profiles raised; anything the pass raises (it can,
        # see reclaim_home) is contained below, so it never masks the run's own error.
        if os.geteuid() == 0 and not ctx.dry_run:
            try:
                pw = pwd.getpwnam(user.name)
                if pw.pw_dir and pw.pw_dir != home:
                    # home_of() hard-codes /home/<name>, which is what this run put in
                    # $HOME and therefore the only tree the modules wrote into — so that
                    # is what gets reclaimed. A divergence means the two disagree and the
                    # account's real home was never written to; say so rather than
                    # silently reclaiming a tree nobody touched.
                    log.warn(
                        f"accounts: {user.name}'s passwd home is {pw.pw_dir}, but the "
                        f"bootstrap used {home} — reclaiming {home}"
                    )
                done = reclaim_home(Path(home), uid=pw.pw_uid, gid=pw.pw_gid, since=since)
                if done:
                    log.info(f"accounts: reclaimed {len(done)} root-owned path(s) in {home}")
            except Exception as exc:  # never mask the run's own error
                why = log.printable(str(exc), one_line=True)
                log.warn(f"accounts: could not reclaim root-owned files in {home} — {why}")
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
