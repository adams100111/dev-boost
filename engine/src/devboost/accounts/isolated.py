"""Run work in a child process that has become a managed account, for good.

An account bootstrap used to run the modules inside root's own process with ``$HOME``
pointed at the account's home: every ``Path`` call of every module was root reading and
writing a tree the account owns. An account that runs other people's jobs plants a
symlink there and root writes wherever it points. No primitive can close that: almost
all module file I/O is direct.

So the module phase runs in a child that drops to the account before any module code and
before any read of the account's home (``become_account``), and cannot get root back.
What the kernel then refuses the account, it refuses the modules.

The root parent trusts one thing from the child: its exit status. The child's output is
text from an untrusted process: it is relayed line by line through ``log.printable``,
capped in line length and line count. The child is in a session of its own without a
terminal, its stdin is ``/dev/null``, and a child that outlives the timeout is killed
with its whole process group.

Linux only in practice (``accounts``/``brain`` are in ``cli/host.LINUX_ONLY``).
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import pwd
import select
import signal
import stat
import sys
import sysconfig
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devboost.accounts.config import AccountsError
from devboost.core import log
from devboost.core.settings import settings
from devboost.exec.executor import SYSTEM_PATH

#: Seconds the account's whole module phase may take before it is killed. Generous: a
#: first bootstrap downloads toolchains on whatever link the machine has.
PHASE_TIMEOUT = 2 * 60 * 60.0
#: Seconds the readability probe may take: it only calls ``access`` on a few paths.
_PROBE_TIMEOUT = 60.0

#: Exit status of the child when it failed before the work started (the drop itself).
EXIT_SETUP = 70
#: Exit status when the work raised instead of returning a status.
EXIT_FAILED = 1
#: The probe's exit status is ``_EXIT_UNREADABLE + index`` of the first unreadable path.
_EXIT_UNREADABLE = 100

#: Upper end of the descriptor range closed in the child (``os.closerange`` ignores the
#: ones that are not open, and uses close_range(2) where the platform has it).
MAX_FD = 1 << 20

#: Longest relayed line, and how many lines of one child are shown at all.
MAX_LINE = 2000
MAX_LINES = 5000

#: Variables the child inherits from root's environment, by exact name: the terminal
#: type and time zone, the language, and how this machine reaches the network (the
#: installers are ``curl`` downloads). Everything else is built from the passwd entry.
#: Never carried: HOME/USER/PATH (root's), ``XDG_*``/``MISE_*``/``GNUPGHOME`` (they point
#: into root's home), ``SUDO_*``, ``SSH_AUTH_SOCK``, ``LD_*`` and ``PYTHON*``.
_CARRIED = frozenset({
    "TERM", "TZ", "LANG", "LC_ALL",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE",
    # dev-boost's own switches that a module of the isolated profiles reads when it runs
    # (herdr-plugins, docs/remote-fleet.md). A new one is added here by name.
    "DEVBOOST_HERDR_TELEGRAM_TOKEN", "DEVBOOST_HERDR_TELEGRAM_CHAT_ID",
})
#: prctl(2) option, from <linux/prctl.h>.
_PR_SET_DUMPABLE = 4


@dataclass(frozen=True)
class Account:
    """The passwd entry of the account the child becomes."""

    name: str
    uid: int
    gid: int
    home: str
    shell: str


#: The child-side drop: (account, the environment to install).
Drop = Callable[[Account, dict[str, str]], None]


def lookup(name: str) -> Account:
    """*name*'s passwd entry. Root itself is refused: there would be nothing to drop."""
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        raise AccountsError(f"{name}: no such account in the passwd database") from None
    if pw.pw_uid == 0:
        raise AccountsError(f"{name}: has uid 0 — an account bootstrap never runs as root")
    acct = Account(pw.pw_name, pw.pw_uid, pw.pw_gid, pw.pw_dir, pw.pw_shell or "/bin/sh")
    # The home becomes the child's HOME and cwd, and root's reclaim pass walks it: it has
    # to be the account's own directory, not `/` or a shared tree. lstat of the name only.
    try:
        st = os.lstat(acct.home) if os.path.isabs(acct.home) else None
    except OSError:
        st = None
    if st is None or not stat.S_ISDIR(st.st_mode) or st.st_uid != acct.uid:
        raise AccountsError(
            f"{name}: its passwd home {acct.home!r} is not a directory that {name} owns — "
            "an account is bootstrapped only into a home of its own"
        )
    return acct


def account_env(acct: Account, inherited: Mapping[str, str]) -> dict[str, str]:
    """The whole environment of the child, built from scratch.

    The account's identity comes from its passwd entry; PATH is its user tool dirs (where
    the bootstrap installs) and then the system's. From *inherited* (root's environment)
    only the names in ``_CARRIED`` pass.
    """
    env = {k: v for k, v in inherited.items() if k in _CARRIED}
    env.setdefault("LANG", "C.UTF-8")
    env.update(
        HOME=acct.home,
        USER=acct.name,
        LOGNAME=acct.name,
        SHELL=acct.shell,
        PATH=f"{acct.home}/.local/bin:{acct.home}/.local/share/mise/shims:{SYSTEM_PATH}",
        # Its stdin is /dev/null: a module must never wait for an answer.
        DEVBOOST_NONINTERACTIVE="1",
    )
    return env


def _no_dump() -> None:
    """Make this process non-dumpable (Linux), so the account cannot attach to it.

    The child still holds a copy of root's memory. A non-dumpable process cannot be
    ptrace-attached by an unprivileged process and its ``/proc/<pid>`` files belong to
    root. Called after the drop, so that nothing the uid change does to the flag can
    undo it (prctl(2) describes a reset on a change of effective uid).
    """
    if sys.platform != "linux":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_DUMPABLE, 0): {os.strerror(err)}")


def become_account(
    acct: Account,
    env: dict[str, str],
    *,
    osm: Any = os,
    no_dump: Callable[[], None] = _no_dump,
) -> None:
    """Turn this process into *acct*, irreversibly. Raises on the first step that fails.

    Order matters. Descriptors root had open are closed first. Supplementary groups and
    the gid are set while the process is still root (afterwards it may not). ``setuid``
    as root sets the real, effective and saved uid at once; that is then proved rather
    than assumed: the ids must read back as the account's, and setting uid or gid 0 again
    must be refused. Only then the environment is replaced, and the process moves into
    the account's home as the account.

    *osm* is the ``os`` module, replaceable so the sequence is testable without root.
    """
    osm.closerange(3, MAX_FD)
    osm.initgroups(acct.name, acct.gid)
    osm.setgid(acct.gid)
    osm.setuid(acct.uid)
    if (osm.getuid(), osm.geteuid()) != (acct.uid, acct.uid):
        raise RuntimeError(f"still uid {osm.getuid()}/{osm.geteuid()} after setuid({acct.uid})")
    if (osm.getgid(), osm.getegid()) != (acct.gid, acct.gid):
        raise RuntimeError(f"still gid {osm.getgid()}/{osm.getegid()} after setgid({acct.gid})")
    for name, ids in (("getresuid", acct.uid), ("getresgid", acct.gid)):
        saved = getattr(osm, name, None)  # Linux: the saved id is readable
        if saved is not None and saved() != (ids, ids, ids):
            raise RuntimeError(f"{name}() is {saved()}, not {ids} three times")
    for regain, mine in ((osm.setuid, acct.uid), (osm.setgid, acct.gid)):
        if mine == 0:
            continue  # a gid-0 account keeps its own group; uid 0 was refused by lookup()
        try:
            regain(0)
        except OSError:
            continue
        raise RuntimeError(f"the process could regain root after the drop to {acct.name}")
    no_dump()
    osm.environ.clear()
    osm.environ.update(env)
    osm.umask(0o022)
    osm.chdir(acct.home)


def _single_threaded() -> bool:
    """A fork copies only the calling thread; a lock another thread held stays held."""
    return threading.active_count() == 1


def _in_child(acct: Account, env: dict[str, str], drop: Drop, work: Callable[[], int],
              read_end: int, write_end: int) -> None:
    """The child's whole life. Never returns: every path ends in ``os._exit``."""
    code = EXIT_SETUP
    try:
        os.setsid()  # no controlling terminal; one group the parent can kill
        os.close(read_end)
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)
        os.dup2(write_end, 1)
        os.dup2(write_end, 2)
        for fd in (devnull, write_end):
            if fd > 2:
                os.close(fd)
        # Python's stdout/stderr objects may wrap other descriptors (a redirect, a test's
        # capture): rebind them, and the log sink, to the pipe.
        sys.stdout = os.fdopen(1, "w", buffering=1, errors="replace", closefd=False)
        sys.stderr = os.fdopen(2, "w", buffering=1, errors="replace", closefd=False)
        log.use_stream(sys.stderr)
        drop(acct, env)
        code = EXIT_FAILED
        code = int(work())
    except BaseException as exc:  # noqa: BLE001 — nothing may unwind into the parent's frames
        with contextlib.suppress(Exception):
            log.error(f"{type(exc).__name__}: {exc}")
    finally:
        with contextlib.suppress(Exception):
            sys.stdout.flush()
            sys.stderr.flush()
        os._exit(code)


def _kill_group(pid: int) -> None:
    """SIGKILL the child's process group, and the child itself in case it had not yet
    made the group."""
    for send in (os.killpg, os.kill):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            send(pid, signal.SIGKILL)


class _Relay:
    """Turns the child's bytes into bounded, cleaned lines for *sink*."""

    def __init__(self, sink: Callable[[str], None]) -> None:
        self._sink = sink
        self._buf = b""
        self._lines = 0

    def feed(self, data: bytes) -> None:
        self._buf += data
        *lines, self._buf = self._buf.split(b"\n")
        for line in lines:
            self._emit(line)
        if len(self._buf) > MAX_LINE * 4:  # an endless line: show its start, keep reading
            self._emit(self._buf)
            self._buf = b""

    def close(self) -> None:
        if self._buf:
            self._emit(self._buf)
            self._buf = b""

    def _emit(self, raw: bytes) -> None:
        self._lines += 1
        if self._lines > MAX_LINES:
            if self._lines == MAX_LINES + 1:
                self._sink(f"… more output not shown (over {MAX_LINES} lines)")
            return
        text = raw[: MAX_LINE * 4].decode("utf-8", errors="replace").rstrip("\r")
        self._sink(log.printable(text, limit=MAX_LINE, one_line=True))


def _supervise(pid: int, read_end: int, timeout: float, relay: _Relay) -> int | None:
    """Relay the child's output until it has exited; None when it had to be killed.

    The loop ends when the child is reaped, not at end-of-file: a daemon the account
    starts inherits the pipe and may hold it open for ever.
    """
    deadline = time.monotonic() + timeout
    os.set_blocking(read_end, False)
    status: int | None = None
    timed_out = eof = False
    late_reads = 64  # what is read after the exit: a daemon may write for ever
    try:
        while True:
            if status is None and time.monotonic() >= deadline:
                timed_out = True
                _kill_group(pid)
                status = os.waitpid(pid, 0)[1]
            wait = 0.2 if status is None else 0.0
            ready = [] if eof else select.select([read_end], [], [], wait)[0]
            data = b""
            if ready:
                try:
                    data = os.read(read_end, 65536)
                except BlockingIOError:
                    data = b""
                else:
                    eof = not data
                relay.feed(data)
            elif eof and status is None:
                time.sleep(0.05)
            if status is None:
                reaped, st = os.waitpid(pid, os.WNOHANG)
                if reaped:
                    status = st
            else:
                late_reads -= 1
                if not data or late_reads <= 0:
                    break  # exited, and nothing left to read right now
    finally:
        if status is None:  # interrupted (Ctrl-C) or an error here: leave nothing behind
            _kill_group(pid)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)
        relay.close()
    return None if timed_out else os.waitstatus_to_exitcode(status)


def run_as_account(
    acct: Account,
    work: Callable[[], int],
    *,
    env: dict[str, str],
    drop: Drop | None = None,
    timeout: float = PHASE_TIMEOUT,
    relay: Callable[[str], None] | None = None,
) -> int:
    """Fork; in the child become *acct* (``drop``) and run *work*; return its exit status.

    The status is ``work()``'s return value, ``EXIT_SETUP`` when the drop failed (the
    work never started), ``EXIT_FAILED`` when the work raised, or ``-signal`` when the
    child was killed. A child that runs past *timeout* is killed with its process group
    and reported as ``AccountsError``.

    *drop* defaults to ``become_account``; a test passes one that changes no privilege.
    *relay* receives each cleaned line of the child's output (default: the log, prefixed
    with the account's name).
    """
    if not _single_threaded():
        names = ", ".join(t.name for t in threading.enumerate())
        raise AccountsError(
            f"{acct.name}: cannot fork safely while other threads run ({names})"
        )
    if relay is None:
        def relay(line: str) -> None:
            log.info(f"{acct.name}: {line}")
    do_drop = drop if drop is not None else become_account
    sys.stdout.flush()
    sys.stderr.flush()
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        _in_child(acct, env, do_drop, work, read_end, write_end)
    os.close(write_end)
    try:
        code = _supervise(pid, read_end, timeout, _Relay(relay))
    finally:
        os.close(read_end)
    if code is None:
        raise AccountsError(
            f"{acct.name}: its part ran longer than {timeout:.0f}s and was killed"
        )
    return code


# --- dev-boost's own files: the account has to be able to read them ---------------------


def open_unpack_dir() -> None:
    """Let other users read (never write) the frozen binary's unpack directory.

    PyInstaller's one-file bootloader unpacks into a ``_MEI…`` directory of mode 0700
    with 0600 data files (measured on 6.22). It holds ``settings.root`` (profiles,
    catalog, dotfiles source, data) and every extension module: the public content of
    the release, nothing secret. It was created private to this process's user, so
    nobody else can have put anything in it; only entries that user owns are touched,
    and never through a symlink. Does nothing when running from source.
    """
    unpack = getattr(sys, "_MEIPASS", None)
    if unpack is None:
        return
    me = os.geteuid()
    for _dirpath, _dirs, files, dirfd in os.fwalk(unpack, follow_symlinks=False):
        here = os.fstat(dirfd)
        if here.st_uid != me:
            continue
        os.fchmod(dirfd, stat.S_IMODE(here.st_mode) | 0o055)
        for name in files:
            st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode) and st.st_uid == me:
                mode = stat.S_IMODE(st.st_mode)
                os.chmod(name, mode | 0o044 | (0o011 if mode & 0o100 else 0), dir_fd=dirfd)


def bundle_paths(root: Path) -> list[Path]:
    """What the account's process must be able to read of dev-boost itself.

    The profiles file under *root*, the bundled data under ``settings.root`` the modules
    read, and the code it may still import after the drop: a frozen binary reopens its
    own executable for every module it loads later (PyInstaller's archive reader opens
    the file per read); a source run reads the engine, its dependencies and the standard
    library. A path is readable only if every directory above it can be entered.
    """
    paths = [root / "profiles.toml", settings.root]
    paths += [
        p for p in (
            settings.root / "catalog.toml",
            settings.root / "dotfiles",
            settings.root / "data" / "runner" / "finish-branch.md",
        ) if p.exists()
    ]
    if getattr(sys, "_MEIPASS", None) is not None:
        paths.append(Path(sys.executable).resolve())
    else:
        paths.append(Path(__file__).resolve().parent.parent)
        paths += [Path(sysconfig.get_paths()[k]) for k in ("purelib", "stdlib")]
    return list(dict.fromkeys(paths))


def _fix_hint(path: Path) -> str:
    if getattr(sys, "_MEIPASS", None) is not None and path == Path(sys.executable).resolve():
        return (
            "Put a copy of the binary where every account can read it and run that copy: "
            f"`sudo install -D -m 0755 {path} /opt/devboost/devboost`, then "
            "`sudo /opt/devboost/devboost …`"
        )
    return (
        "Keep dev-boost where every account can read it (a checkout under /opt, not in a "
        f"private home), or open it: `chmod -R o+rX {path}` and `chmod o+x` on each "
        "directory above it"
    )


def require_readable(
    acct: Account,
    paths: Iterable[Path],
    *,
    env: dict[str, str],
    drop: Drop | None = None,
) -> None:
    """Raise ``AccountsError`` naming the first of *paths* that *acct* cannot read.

    Asked of the kernel, as the account, in a child of its own: mode bits, ACLs and the
    directories above each path all count, and none of that is recomputed here. The
    paths are root's own, and the child answers with an index into them.
    """
    wanted = list(paths)

    def probe() -> int:
        for i, path in enumerate(wanted):
            need = os.R_OK | (os.X_OK if os.path.isdir(path) else 0)
            if not os.access(path, need):
                return _EXIT_UNREADABLE + min(i, 100)
        return 0

    code = run_as_account(acct, probe, env=env, drop=drop, timeout=_PROBE_TIMEOUT)
    if code == 0:
        return
    if _EXIT_UNREADABLE <= code < _EXIT_UNREADABLE + len(wanted):
        path = wanted[code - _EXIT_UNREADABLE]
        raise AccountsError(
            f"{acct.name} cannot read {path} (or cannot enter a directory above it), and "
            f"its bootstrap runs as {acct.name}. {_fix_hint(path)}"
        )
    raise AccountsError(
        f"{acct.name}: could not start a process as the account (status {code}) — "
        "nothing was changed in its home"
    )
