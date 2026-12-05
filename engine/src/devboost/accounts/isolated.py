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
terminal, its stdin is ``/dev/null``, and it cannot gain privileges through a
set-user-ID program (``no_new_privs``).

On a systemd host the child is first placed in a transient scope of the account's own
slice (``SliceScope``): the account's caps bind the whole bootstrap, and when the phase
ends, times out or is interrupted the scope is killed as a cgroup, which also reaches a
process that made a session of its own. Without systemd only the process group is.

A frozen binary is run from a root-owned copy in ``STAGE_DIR`` (``stage_binary``): the
one ``get.sh`` installs lives in the admin's home, which the account cannot read.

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
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import devboost
from devboost.accounts.config import AccountsError
from devboost.core import log
from devboost.core.settings import settings
from devboost.exec.executor import SYSTEM_PATH, Executor
from devboost.exec.resources import chain_problem as chain_problem  # its users' name for it

#: Seconds the account's whole module phase may take before it is killed: enough for a
#: first bootstrap to download its toolchains on a slow link, short enough that a phase
#: the account stalls does not hold root's run for hours. ``DEVBOOST_BOOTSTRAP_TIMEOUT``
#: (seconds) overrides it (``phase_timeout``).
PHASE_TIMEOUT = 30 * 60.0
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
})
#: prctl(2) options, from <linux/prctl.h>.
_PR_SET_DUMPABLE = 4
_PR_SET_NO_NEW_PRIVS = 38

#: Where root keeps the copy of the frozen binary that account bootstraps run from.
#: Under ``/opt``, not ``/usr/local``: Debian makes ``/usr/local`` writable by the
#: ``staff`` group. Created root:root 0755 by ``stage_binary``.
STAGE_DIR = Path("/opt/devboost")
#: systemd's own test for "this system runs systemd" (sd_booted(3)).
_SYSTEMD_RUNNING = Path("/run/systemd/system")


def phase_timeout() -> float:
    """Seconds the module phase may take: ``DEVBOOST_BOOTSTRAP_TIMEOUT`` or the default."""
    raw = settings.bootstrap_timeout
    if raw is None:
        return PHASE_TIMEOUT
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 0.0
    if not 0 < seconds < float("inf"):
        raise AccountsError(
            f"DEVBOOST_BOOTSTRAP_TIMEOUT={raw!r} is not a number of seconds above 0"
        )
    return seconds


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
    # And nobody but root decides which directory that name is.
    problem = chain_problem(os.path.dirname(acct.home))
    if problem is not None:
        raise AccountsError(
            f"{name}: its passwd home {acct.home!r} is not under directories only root "
            f"controls — {problem}"
        )
    return acct


def carried_names(declared: Iterable[str] = ()) -> frozenset[str]:
    """The variable names an account's process may take from root's environment:
    ``_CARRIED`` plus what the modules of this bootstrap's plan declare."""
    return _CARRIED | frozenset(declared)


def account_env(
    acct: Account, inherited: Mapping[str, str], declared: Iterable[str] = ()
) -> dict[str, str]:
    """The whole environment of the child, built from scratch.

    The account's identity comes from its passwd entry; PATH is its user tool dirs (where
    the bootstrap installs) and then the system's. From *inherited* (root's environment)
    only the names in ``_CARRIED`` pass, and the names in *declared*: what the modules
    of this bootstrap's own plan say they read (``Module.env_names``). A variable one
    profile needs (a token) therefore never reaches an account of another profile.
    """
    carried = carried_names(declared)
    env = {k: v for k, v in inherited.items() if k in carried}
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


def _no_new_privs() -> None:
    """Set ``no_new_privs`` (Linux): no program this process starts can gain privileges.

    PR_SET_NO_NEW_PRIVS(2const): "With no_new_privs set to 1, execve(2) promises not to
    grant privileges to do anything that could not have been done without the execve(2)
    call (for example, rendering the set-user-ID and set-group-ID mode bits, and file
    capabilities non-functional). Once set, the no_new_privs attribute cannot be unset.
    The setting of this attribute is inherited by children created by fork(2) and
    clone(2), and preserved across execve(2)." So a bootstrap cannot reach root through
    ``sudo``, ``su`` or any other set-user-ID program, whatever sudo rights the account
    has. Nothing in the runner or brain-tools profiles runs such a program.
    """
    if sys.platform != "linux":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS, 1): {os.strerror(err)}")


def become_account(
    acct: Account,
    env: dict[str, str],
    *,
    osm: Any = os,
    no_dump: Callable[[], None] = _no_dump,
    no_new_privs: Callable[[], None] = _no_new_privs,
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
    no_new_privs()
    no_dump()
    osm.environ.clear()
    osm.environ.update(env)
    osm.umask(0o022)
    osm.chdir(acct.home)


def _single_threaded() -> bool:
    """A fork copies only the calling thread; a lock another thread held stays held."""
    return threading.active_count() == 1


def _in_child(acct: Account, env: dict[str, str], drop: Drop, work: Callable[[], int],
              read_end: int, write_end: int, go_read: int, go_write: int) -> None:
    """The child's whole life. Never returns: every path ends in ``os._exit``."""
    code = EXIT_SETUP
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, signal.SIG_DFL)  # not the parent's clean-up handlers
        os.setsid()  # no controlling terminal; one group the parent can kill
        os.close(read_end)
        os.close(go_write)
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
        # Wait until the parent has placed this process (the account's slice). End of
        # file instead means the parent is gone or gave up: nothing runs.
        if os.read(go_read, 1) != b"1":
            raise RuntimeError("the parent did not release the bootstrap")
        os.close(go_read)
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


def _reap(pid: int) -> int:
    """Kill the child's process group, then reap the child; its wait status.

    The one place the child is waited for to its end, and the order is the point: until
    it is reaped, an exited child is a zombie that keeps its pid, and so the id of its
    process group, from being given to anything else. Whatever the group still holds
    (a helper the work did not wait for) is killed while that id can only be the
    child's. After the reap the id may be another process's, and nothing is signalled.
    """
    _kill_group(pid)
    return os.waitpid(pid, 0)[1]


def _ended(pid: int) -> tuple[bool, int | None]:
    """(has the child exited, its wait status when asking reaped it).

    With ``os.waitid`` the exit is learned without reaping (``WNOWAIT``), so ``_reap``
    can still kill the group first. Where the platform has no ``waitid`` (macOS, where
    no runner account is set up) asking reaps the child, and its group is then left
    alone: a child that ran too long is still killed with its group before it is reaped.
    """
    if hasattr(os, "waitid"):
        gone = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        return gone is not None, None
    reaped, status = os.waitpid(pid, os.WNOHANG)
    return bool(reaped), status if reaped else None


def _cgroup_of(pid: int) -> str:
    """The cgroup membership of *pid* as the kernel reports it, empty when unreadable."""
    try:
        return Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return ""


class SliceScope:
    """A transient systemd scope in the account's own slice, for one bootstrap.

    The child is adopted into it before it becomes the account, so the caps on
    ``user-<uid>.slice`` bind everything the bootstrap starts, and ``kill`` signals the
    whole cgroup: a process that made its own session or process group is still in it.

    Made with ``StartTransientUnit`` and the ``PIDs`` property (systemd's
    CONTROL_GROUP_INTERFACE: "``PIDs`` for scope units ... is used for construction of
    the scope only and specifies the initial PIDs to add to the scope object"), the
    documented way to put an existing process in a scope. ``systemd-run --scope`` can
    only place itself and the command it then executes, which a forked Python child is
    not; writing the pid into the slice's ``cgroup.procs`` would be a second writer in a
    cgroup tree systemd owns, and the slice has child cgroups, where cgroup v2 allows no
    processes. The start is a queued job, so the move is confirmed from
    ``/proc/<pid>/cgroup`` (root's own view; the child is still root then).
    """

    def __init__(
        self,
        ex: Executor,
        acct: Account,
        *,
        unit_prefix: str = "devboost-bootstrap",
        cgroup_of: Callable[[int], str] = _cgroup_of,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._ex = ex
        self._cgroup_of = cgroup_of
        self._sleep = sleep
        self.slice = f"user-{acct.uid}.slice"
        self.unit = f"{unit_prefix}-{acct.uid}-{os.getpid()}.scope"

    def adopt(self, pid: int) -> None:
        """Move *pid* into the scope, or raise ``AccountsError``: a bootstrap that
        could not be confined does not run."""
        res = self._ex.run(
            ["busctl", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
             "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
             self.unit, "fail", "2", "PIDs", "au", "1", str(pid), "Slice", "s", self.slice,
             "0"],
            sudo=True,
        )
        if res.ok:
            for _ in range(50):
                if any(
                    line.rstrip().endswith(f"/{self.slice}/{self.unit}")
                    for line in self._cgroup_of(pid).splitlines()
                ):
                    return
                self._sleep(0.1)
        said = log.printable(res.stderr.strip(), limit=300, one_line=True)
        raise AccountsError(
            f"could not place the bootstrap in {self.slice} (busctl exit {res.code}) "
            f"{said}".rstrip()
        )

    def kill(self) -> None:
        """SIGKILL every process left in the scope (systemctl kill signals the whole
        unit unless ``--kill-whom`` narrows it). A scope that is already gone is fine."""
        self._ex.run(["systemctl", "kill", "--signal=SIGKILL", self.unit], sudo=True)


def slice_scope(
    ex: Executor, acct: Account, *, unit_prefix: str = "devboost-bootstrap"
) -> SliceScope | None:
    """The scope for *acct*'s bootstrap; None, with a warning, on a host without systemd
    (no slice exists there: caps do not apply and only the process group is killed).
    *unit_prefix* starts the unit's name, for a caller whose scope must not share the
    bootstrap's name."""
    if not _SYSTEMD_RUNNING.is_dir():
        log.warn(
            f"{acct.name}: this host does not run systemd — the bootstrap is not held "
            "by the account's caps, and only its process group is killed when it ends"
        )
        return None
    return SliceScope(ex, acct, unit_prefix=unit_prefix)


@contextlib.contextmanager
def _stop_on_signals() -> Iterator[None]:
    """SIGTERM and SIGHUP end the parent the way Ctrl-C does: as an exception, so the
    ``finally`` blocks kill and reap the child before the process exits."""

    def stop(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    old = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for signum, handler in old.items():
            signal.signal(signum, handler)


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

    The loop ends when the child has exited, not at end-of-file: a daemon the account
    starts inherits the pipe and may hold it open for ever. The child's process group is
    killed and the child reaped in ``_reap``, however this ends: on time, too late, or
    interrupted (Ctrl-C).
    """
    deadline = time.monotonic() + timeout
    os.set_blocking(read_end, False)
    status: int | None = None
    timed_out = eof = exited = False
    late_reads = 64  # what is read after the exit: a daemon may write for ever
    try:
        while True:
            if not exited and time.monotonic() >= deadline:
                timed_out = exited = True
                status = _reap(pid)
            wait = 0.0 if exited else 0.2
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
            elif eof and not exited:
                time.sleep(0.05)
            if not exited:
                exited, status = _ended(pid)
            else:
                late_reads -= 1
                if not data or late_reads <= 0:
                    break  # exited, and nothing left to read right now
        if status is None:
            status = _reap(pid)
    finally:
        if status is None:  # interrupted (Ctrl-C) or an error here: leave nothing behind
            # Asked first: an interrupt can land when the child is reaped and its status
            # is not yet kept. Then there is no child (ChildProcessError), its pid may be
            # another process's, and nothing is signalled.
            with contextlib.suppress(ChildProcessError):
                if _ended(pid)[1] is None:
                    _reap(pid)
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
    scope: SliceScope | None = None,
) -> int:
    """Fork; in the child become *acct* (``drop``) and run *work*; return its exit status.

    The status is ``work()``'s return value, ``EXIT_SETUP`` when the drop failed (the
    work never started), ``EXIT_FAILED`` when the work raised, or ``-signal`` when the
    child was killed. A child that runs past *timeout* is killed with its process group
    and reported as ``AccountsError``.

    *drop* defaults to ``become_account``; a test passes one that changes no privilege.
    *relay* receives each cleaned line of the child's output (default: the log, prefixed
    with the account's name). *scope* confines the child before it starts (it waits for
    that) and is killed when the phase is over, however it ended; so is the child's
    process group, before the child is reaped (``_reap``), which is all there is to
    kill on a host without systemd.

    The parent may be interrupted (Ctrl-C) or stopped (SIGTERM, SIGHUP): the child's
    process group and scope are killed and the child is reaped before the parent exits.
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
    go_read, go_write = os.pipe()
    with _stop_on_signals():
        pid = os.fork()
        if pid == 0:
            # Nothing may unwind out of this branch: it would be the parent's code,
            # running as root in the child. _in_child ends in os._exit itself; this
            # guard covers an interrupt before it gets there.
            try:
                _in_child(acct, env, do_drop, work, read_end, write_end, go_read, go_write)
            finally:
                os._exit(EXIT_SETUP)
        os.close(write_end)
        os.close(go_read)
        try:
            try:
                if scope is not None:
                    scope.adopt(pid)
                os.write(go_write, b"1")
            except BaseException:
                with contextlib.suppress(ChildProcessError):
                    _reap(pid)
                raise
            finally:
                os.close(go_write)
            code = _supervise(pid, read_end, timeout, _Relay(relay))
        finally:
            os.close(read_end)
            # The child is reaped by now, and what its process group still held was
            # killed before that (``_reap``): its pid is signalled no more, as a pid
            # or as a group, because either may be another process's by now.
            if scope is not None:
                scope.kill()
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


def staged_binary(version: str | None = None) -> Path:
    """Where the staged copy of this release's binary lives."""
    return STAGE_DIR / f"devboost-{version or devboost.__version__}"


def runs_staged() -> bool:
    """Is this process the frozen binary, started from ``STAGE_DIR``?"""
    return (
        getattr(sys, "_MEIPASS", None) is not None
        and Path(sys.executable).resolve().parent == STAGE_DIR.resolve()
    )


def stage_binary(
    ex: Executor,
    source: Path | None = None,
    *,
    lstat: Callable[[str], os.stat_result] = os.lstat,
    readlink: Callable[[str], str] = os.readlink,
) -> Path:
    """Put a root-owned, world-readable copy of the frozen binary in ``STAGE_DIR``.

    Every step is a root-run command (``sudo=True`` on *ex*). The directory is made
    and reset to root:root 0755 each time; the copy is written under another name in
    it and renamed over the final one, so a reader never sees half a file; copies of
    other versions are removed.

    Before the first of them, the directories above ``STAGE_DIR`` are checked
    (``chain_problem``, from the deepest one that exists): root writes nothing under a
    name somebody else could have put there.

    A copy that is already there is reused only when it is identical and ``rooted``:
    the same bytes in a file somebody else owns or can write would be theirs to change
    before it runs. Whatever is there in the end is checked the same way here, by the
    caller's own process, before the path is returned: the copy is never started to
    vouch for itself. Raises ``AccountsError`` when a step fails or the check does.
    """
    src = str(source if source is not None else Path(sys.executable).resolve())
    dest = staged_binary()
    new = f"{dest}.new"

    def root(*argv: str) -> bool:
        return ex.run(list(argv), sudo=True).ok

    def there(path: Path) -> bool:
        try:
            lstat(str(path))
        except (FileNotFoundError, NotADirectoryError):
            # Below a name that is a file: not there either. ``chain_problem`` then
            # names that file as the reason.
            return False
        return True

    above = next((p for p in STAGE_DIR.parents if there(p)), Path("/"))
    problem = chain_problem(str(above), lstat=lstat, readlink=readlink)
    if problem is not None:
        raise AccountsError(f"refusing to run an account bootstrap from {dest} — {problem}")
    ok = (
        root("install", "-d", "-m", "0755", "-o", "root", "-g", "root", str(STAGE_DIR))
        and root("chown", "root:root", str(STAGE_DIR))
        and root("chmod", "0755", str(STAGE_DIR))
    )
    reuse = (
        ok
        and root("cmp", "-s", src, str(dest))
        and rooted_problem(dest, lstat=lstat, readlink=readlink) is None
    )
    if ok and not reuse:
        ok = (
            root("install", "-m", "0755", "-o", "root", "-g", "root", src, new)
            and root("mv", "-f", new, str(dest))
        )
    if not ok:
        raise AccountsError(
            f"could not put a copy of {src} in {STAGE_DIR} for the account to run from"
        )
    require_rooted(dest, lstat=lstat, readlink=readlink)
    root(
        "find", str(STAGE_DIR), "-maxdepth", "1", "-type", "f", "-name", "devboost-*",
        "!", "-name", dest.name, "-delete",
    )
    return dest


def rooted_problem(
    path: Path,
    *,
    lstat: Callable[[str], os.stat_result] = os.lstat,
    readlink: Callable[[str], str] = os.readlink,
) -> str | None:
    """Why somebody other than root could replace or rewrite the file *path*, or None.

    Its directories are root's all the way up (``chain_problem``), and it is itself a
    regular file that root owns and nobody else can write.
    """
    problem = chain_problem(str(path.parent), lstat=lstat, readlink=readlink)
    if problem is not None:
        return problem
    try:
        st = lstat(str(path))
    except OSError as exc:
        return f"{path} cannot be read ({exc.strerror})"
    if st.st_uid != 0 or not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022:
        return f"{path} is not a root-owned file that only root can write"
    return None


def require_rooted(
    path: Path,
    *,
    lstat: Callable[[str], os.stat_result] = os.lstat,
    readlink: Callable[[str], str] = os.readlink,
) -> None:
    """Raise unless *path* is a root-owned file nobody else can write, in directories
    only root controls: no account may be able to replace what a bootstrap runs."""
    problem = rooted_problem(path, lstat=lstat, readlink=readlink)
    if problem is not None:
        raise AccountsError(f"refusing to run an account bootstrap from {path} — {problem}")


def _fix_hint(path: Path) -> str:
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
