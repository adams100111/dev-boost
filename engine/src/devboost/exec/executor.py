"""The single side-effect seam. All system-tool invocation passes through an Executor."""

from __future__ import annotations

import os
import platform
import pwd
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from shutil import which as _which
from typing import Protocol, runtime_checkable

from devboost.core import log
from devboost.core.errors import HostStepRequired
from devboost.exec import userpaths
from devboost.exec.resources import chain_problem


@dataclass(frozen=True)
class Result:
    code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0


@runtime_checkable
class Executor(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        """Run ``argv``. ``timeout`` (seconds) bounds the call: an expired timeout kills
        the child and comes back as a failed ``Result`` (code 124), never an exception."""
        ...

    def which(self, cmd: str) -> bool: ...


@runtime_checkable
class SystemScoped(Protocol):
    """An executor that can hand out a copy of itself confined to the system PATH."""

    def system_scoped(self) -> Executor: ...


def system_scoped(ex: Executor) -> Executor:
    """*ex* confined to the system PATH.

    A recording fake (``FakeExecutor`` and its subclasses) starts nothing and builds no
    environment, so it is returned as it is. Any other executor that cannot confine
    itself is refused: handing it back unchanged would run root's commands on whatever
    PATH it builds.
    """
    if isinstance(ex, SystemScoped):
        return ex.system_scoped()
    if isinstance(ex, FakeExecutor):
        return ex
    raise TypeError(
        f"{type(ex).__name__} has no system_scoped(): it cannot run root's commands "
        "confined to the system PATH"
    )


@runtime_checkable
class ModuleScoped(Protocol):
    """An executor that names the module it is running for in what it reports."""

    def for_module(self, name: str) -> Executor: ...


_HOMEBREW_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin")

#: The only directories a system-scoped command is looked up in. All absolute, none under
#: a home directory. On a stock install of the Linux distros dev-boost targets only root
#: can write them; that is the system's own guarantee and is not checked here.
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

#: Variables that say where per-user tools and config live. A system-scoped command does
#: not inherit them: during an accounts bootstrap they describe the target account.
_PER_USER_ENV = ("MISE_", "XDG_")
#: Where temporary files go (mktemp(1) and Python read TMPDIR; Python also TEMP and TMP).
#: Inherited only when ``temp_dir_kept``: under `sudo -E` it can name a directory the
#: caller owns, where what root downloads could be swapped before root runs it.
_TEMP_ENV = frozenset({"TMPDIR", "TEMP", "TMP"})


def temp_dir_problem(value: str) -> str | None:
    """Why a system-scoped command does not keep this TMPDIR (or TEMP, TMP) of the
    caller's, or None when it does.

    Kept is only an absolute path that is a directory reached through root's
    directories alone, itself root's and writable by nobody else (``chain_problem``):
    nobody but root can put or swap a file there. It is the way to run on a machine
    whose /tmp cannot run programs (mounted noexec). Anything else is dropped, and the
    system default is used.
    """
    if not os.path.isabs(value):
        return "it is not an absolute path"
    return chain_problem(value)


def temp_dir_kept(value: str) -> bool:
    """May a system-scoped command keep this temp directory (``temp_dir_problem``)?"""
    return temp_dir_problem(value) is None


def drop_unsafe_temp_env() -> None:
    """Take out of this process's own environment every temp-directory variable a
    system-scoped command would not keep (``temp_dir_problem``), and say which: the
    caller set it, and root's temporary files go somewhere else than it asked."""
    dropped: list[str] = []
    for var in sorted(_TEMP_ENV, reverse=True):
        if var not in os.environ:
            continue
        problem = temp_dir_problem(os.environ[var])
        if problem is not None:
            shown = log.printable(os.environ[var], limit=200, one_line=True)
            dropped.append(f"{var}={shown} ({log.printable(problem, one_line=True)})")
            del os.environ[var]
    if dropped:
        log.warn(
            f"not used for root's temporary files: {', '.join(dropped)}. The system's "
            "temporary directory is used instead"
        )


def _own_home() -> str:
    """The home of the user this process runs as, from the passwd database — not from
    ``$HOME``, which an accounts bootstrap points at the target account."""
    try:
        return pwd.getpwuid(os.geteuid()).pw_dir
    except KeyError:
        return "/"


def _system_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """The environment of a system-scoped command: the process's own, without the
    per-user variables and without a temp-directory one that is not root's alone
    (``temp_dir_kept``), plus the caller's — with PATH and HOME fixed last, so neither the
    process nor a caller can point them into an account's directories."""
    inherited = {
        k: v for k, v in os.environ.items()
        if not k.startswith(_PER_USER_ENV) and (k not in _TEMP_ENV or temp_dir_kept(v))
    }
    return {**inherited, **dict(env or {}), "PATH": SYSTEM_PATH, "HOME": _own_home()}


def _prepend_mise_dirs(path: str, system: str | None = None) -> str:
    """Return *path* with the user tool dirs prepended (if not already present).

    Ensures tools found in subprocesses even on a fresh firstboot where the user's shell
    profile has not been sourced: ``mise`` shims (node, pnpm, bun, …), ``~/.local/bin``, and
    ``~/.dotnet/tools`` (where ``dotnet tool install -g`` puts aspire, csharp-ls, csharpier).

    On macOS a ``curl | bash`` run has no brew shellenv yet, so Homebrew's prefix is
    added too — brew and everything it installs resolve without a new login shell — and so
    is ``~/.dotnet``, where the dotnet-sdk module installs the SDK on macOS.
    """
    try:
        home = Path.home()
    except RuntimeError:
        return path
    prepend = [
        str(userpaths.mise_shims(home)),
        str(home / ".local" / "bin"),
        str(home / ".dotnet" / "tools"),
    ]
    if (system or platform.system()) == "Darwin":
        prepend.append(str(userpaths.dotnet_root(home)))
        prepend.extend(_HOMEBREW_DIRS)
    existing = path.split(os.pathsep) if path else []
    new_parts = [p for p in prepend if p not in existing]
    return os.pathsep.join([*new_parts, *existing]) if new_parts else path


class RealExecutor:
    """Runs argv lists via subprocess — never a shell string.

    All subprocess invocations receive an environment derived from ``os.environ`` with
    ``~/.local/share/mise/shims`` and ``~/.local/bin`` prepended to PATH.  This ensures
    mise-managed tools are discoverable immediately after ``mise install`` without waiting
    for a new shell login.

    ``cwd`` runs the command in a directory: some third-party scripts resolve their own
    helpers relative to the caller's working directory, so it is part of the contract, not
    a convenience.

    ``system_scoped()`` gives the executor root uses while it works on another account
    (``DemotingExecutor``): every command, ``sudo`` included, is looked up on
    ``SYSTEM_PATH`` only and gets this process's own passwd home as ``HOME``. Nothing is
    taken from ``$HOME``, which an accounts bootstrap points at the target account — whose
    directories that account can write, so a command found there would be the account's
    program running as root. A system-scoped command given no ``cwd`` starts in ``/``,
    not in whatever directory the process stands in.
    """

    #: A class default, so a subclass with an ``__init__`` of its own is a self-run executor.
    _system_only: bool = False

    def __init__(self, *, system_only: bool = False) -> None:
        self._system_only = system_only

    def system_scoped(self) -> RealExecutor:
        return RealExecutor(system_only=True)

    def _env(self, env: Mapping[str, str] | None) -> dict[str, str]:
        if self._system_only:
            return _system_env(env)
        # Start from the full process environment so that PATH, HOME, USER, etc. are
        # available.  Then prepend mise shims unconditionally.
        base: dict[str, str] = {
            **os.environ,
            "PATH": _prepend_mise_dirs(os.environ.get("PATH", "")),
        }
        if env is None:
            return base
        # Caller-supplied overrides take precedence, but we still ensure mise dirs
        # appear at the front of whatever PATH the caller chose.
        caller_path = env.get("PATH", base["PATH"])
        return {**base, **dict(env), "PATH": _prepend_mise_dirs(caller_path)}

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        # A process that is root runs a root command itself: it needs no `sudo`, and a
        # root login on a minimal host has none (every such call was a 127). The command
        # gets what sudo's reset would have given it: the system PATH, root's own home.
        as_root = sudo and os.geteuid() == 0
        cmd = (["sudo", *argv]) if sudo and not as_root else list(argv)
        effective = _system_env(env) if as_root else self._env(env)
        if self._system_only and cwd is None:
            cwd = Path("/")
        try:
            if interactive:
                # Hand the real terminal to the child. A tool that drives its own TUI or
                # reads a secret (`gh auth login`, an editor) needs the tty: capturing its
                # output hides the prompt and it blocks forever on input nobody can see.
                # Nothing is captured, so stdout/stderr come back empty by construction.
                completed = subprocess.run(
                    cmd, env=effective, cwd=cwd, check=False, timeout=timeout
                )
                return Result(code=completed.returncode)
            proc = subprocess.run(
                cmd,
                input=stdin,
                env=effective,
                cwd=cwd,
                capture_output=True,
                text=True,
                # Output is whatever bytes the program writes (an account's program,
                # under a bootstrap): undecodable ones become U+FFFD, never an exception.
                errors="replace",
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            # subprocess.run has already killed the child. Same code as coreutils timeout.
            return Result(code=124, stderr=f"{cmd[0]}: timed out after {timeout}s")
        except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
            # The command (or sudo) was not found / not executable.  Report this as the
            # conventional shell "command not found" exit code (127) rather than raising,
            # so callers — notably verify() probes for not-yet-installed tools — see a
            # non-ok Result instead of an unhandled traceback.
            return Result(code=127, stderr=f"{cmd[0]}: {exc.strerror}")
        return Result(code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    def which(self, cmd: str) -> bool:
        if self._system_only:
            return _which(cmd, path=SYSTEM_PATH) is not None
        return _which(cmd, path=_prepend_mise_dirs(os.environ.get("PATH", ""))) is not None


@dataclass
class FakeExecutor:
    """Recording fake for hermetic tests.

    Records every command as an argv list (sudo-prefixed) in ``calls``.  Returns
    ``Result(0)`` by default; ``scripts`` maps the first argv token to a canned
    ``Result``; ``present`` is the set of commands ``which`` reports as found.
    """

    calls: list[list[str]] = field(default_factory=list)
    scripts: dict[str, Result] = field(default_factory=dict)
    present: set[str] = field(default_factory=set)
    #: cwd of each recorded call, index-aligned with ``calls`` (None = caller's directory).
    cwds: list[Path | None] = field(default_factory=list)

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        recorded = (["sudo", *argv]) if sudo else list(argv)
        self.calls.append(recorded)
        self.cwds.append(cwd)
        return self.scripts.get(argv[0], Result(0)) if argv else Result(0)

    def which(self, cmd: str) -> bool:
        return cmd in self.present


#: An account name dev-boost will act on: what useradd(8) documents ("lower and upper
#: case letters, digits, underscores, dashes, or dots ... Dashes are not allowed at the
#: beginning of the username ... up to 256 characters long"), without the trailing `$`
#: of a machine account. So never an option (`-u`), a `#uid` (sudo(8): "a numeric
#: user-ID (UID) prefixed with the '#' character (e.g., '#0' for UID 0)"), a `%group`,
#: a path, white space, or anything a shell or sudoers reads as syntax.
_ACCOUNT_NAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,255}")


def account_name_problem(name: str) -> str | None:
    """Why *name* cannot be an account dev-boost acts on, or None when it can.

    One rule for the stored name (users.toml, the flags, the form) and for the name
    handed to ``sudo --user=``, so the two cannot drift apart.
    """
    if not _ACCOUNT_NAME.fullmatch(name):
        return (
            "letters, digits, '_', '.' and '-' only, not starting with '-'; "
            "256 characters at most"
        )
    if name.isdigit():
        return "an all-digit name is read as a uid"
    if name in (".", ".."):
        return "'.' and '..' are directory names"
    if name == "ALL":
        return "ALL is sudoers' word for every user"
    return None


#: The shell of everything root starts as an account: the system's, by absolute path. It
#: is never looked up on a PATH, so it is never the account's own ``~/.local/bin/sh``.
_SYSTEM_SH = "/bin/sh"
#: The account's ``~/.local/bin`` and mise shims, then the PATH sudo gave. ``$HOME`` is
#: expanded by the shell that runs as the account (``sudo -H`` set it), never by root.
_ACCOUNT_PATH = 'PATH="$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH"'
#: How a demoted ``which`` asks its question; the name looked up follows as one argument.
#: ``command -v`` is a builtin of that one shell: the probe starts no other program.
_WHICH_PROBE = f'{_ACCOUNT_PATH}; command -v "$1" >/dev/null'
#: Seconds a probe may take. An account controls its own PATH directories (a FIFO or a
#: dead network mount there can block a lookup); root's run must not wait on it for ever.
_PROBE_TIMEOUT = 15.0


def system_sh(script: str, *args: str) -> list[str]:
    """The argv that runs *script* (constant text root wrote) in the system shell with
    ``SYSTEM_PATH`` and nothing else, *args* as ``$1`` …: no tool it names is looked up
    in a directory an account can write."""
    return [_SYSTEM_SH, "-c", f"PATH={SYSTEM_PATH}; export PATH; {script}", "sh", *args]


@dataclass
class AccountFakeExecutor(FakeExecutor):
    """The fake to put *inside* a ``DemotingExecutor`` in tests.

    A demoted ``which`` is a command, not a call to the inner ``which``, and a plain
    ``FakeExecutor`` answers every command with ``Result(0)`` — so every tool would look
    installed. This one answers the probe from ``present`` (what the account can run) and
    is a ``FakeExecutor`` for every other call.
    """

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        result = super().run(
            argv, sudo=sudo, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
            timeout=timeout,
        )
        if list(argv[-3:-1]) == [_WHICH_PROBE, "sh"]:
            return Result(0 if argv[-1] in self.present else 1)
        return result


class DemotingExecutor:
    """Run as root, but demote unprivileged commands to *target_user*.

    Used by the accounts bootstrap: the engine runs as root, so sudo=True commands
    execute directly, while sudo=False commands (user-scoped writes to the user's HOME)
    are wrapped in ``sudo --user=<user> -H`` so they run as — and create files owned by —
    the target user. The name is one ``--user=<name>`` argument, which sudo cannot read
    as an option of its own, and it is checked first (``account_name_problem``): sudo(8)
    reads a name that starts with ``#`` as a uid in either form.

    A demoted command runs through the system's ``/bin/sh``, running as the account,
    with the account's user-level tool dirs put first on PATH. ``sudo`` looks a command
    up in — and hands it — sudoers'
    ``secure_path`` where one is set (the stock Fedora and Debian/Ubuntu sudoers), which
    holds no home directory, so a tool the bootstrap just installed for the account would
    otherwise be "command not found". ``which`` asks the same question on the same PATH,
    inside that one system shell: it is true only when the account can run the command,
    whatever root has.

    That PATH is for the account's own tools only. A script root wrote for its own
    purposes (writing the account's ``authorized_keys``) goes through ``run_script``:
    the same system shell, with ``SYSTEM_PATH`` and nothing else, so its ``cat``,
    ``mkdir`` or ``chmod`` is never a program the account put in ``~/.local/bin``.

    Nothing from the caller reaches the shell text: ``$HOME`` is expanded by that shell,
    as the account (``sudo -H`` sets it from the passwd entry), and the command is passed as
    separate arguments that ``exec "$@"`` hands on untouched.

    A caller's ``env=`` reaches a demoted command by name only: sudo's default
    ``env_reset`` drops what its own environment holds, so the names (validated) are
    listed in ``--preserve-env=`` and the values travel in the environment of the ``sudo``
    process. No value is ever an argument, because arguments are readable by every user
    in ``ps``; this holds for a secret as well, so no caller needs a second channel.
    sudoers lets the invoking user name variables this way when its rule for the command
    is ``ALL`` (which implies ``SETENV``; sudoers(5)), as root's stock rule is. Where it
    is not, sudo refuses and the command fails without running. ``HOME``, ``PATH`` and
    the account's other identity variables are never carried: sudo sets them for the
    account.

    sudo-rs (the default ``sudo`` of recent Ubuntu) takes the same three options. Its
    sudo(8) documents ``-u user, --user=user`` and ``--preserve-env=list`` ("the
    comma-separated list of environment variables to those preserved from the user's
    environment"); only the bare ``-E`` is unsupported. ``-H`` is not in its man page:
    its option parser accepts it and does nothing ("this option is ignored, since it is
    the default for sudo-rs"), and its sudoers(5) says ``HOME`` is "initialized based on
    the target user".

    Everything root starts here — a root-run (``sudo=True``) command, and the ``sudo`` that
    launches a demoted one — goes through the system-scoped form of the inner executor, so
    it is looked up on ``SYSTEM_PATH`` and never in a directory the account can write. The
    account's dirs exist only inside the shell that runs as the account.
    """

    _AS_ACCOUNT = f'{_ACCOUNT_PATH} exec "$@"'
    _ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    #: What sudo sets for the account from its passwd entry (and the wrapper, for PATH).
    #: A caller's value for one of these is root's view and is never carried.
    _SET_FOR_ACCOUNT = frozenset({"HOME", "PATH", "USER", "LOGNAME", "SHELL", "MAIL"})

    def __init__(self, inner: Executor, target_user: str) -> None:
        problem = account_name_problem(target_user)
        if problem:
            raise ValueError(f"not an account name: {target_user!r} ({problem})")
        self._inner = system_scoped(inner)
        self._user = target_user

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        if sudo:
            return self._inner.run(
                argv, sudo=False, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
                timeout=timeout,
            )
        wrapped = [*self._sudo(env), _SYSTEM_SH, "-c", self._AS_ACCOUNT, "sh", *argv]
        return self._inner.run(
            wrapped, sudo=False, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
            timeout=timeout,
        )

    def _sudo(self, env: Mapping[str, str] | None = None) -> list[str]:
        return ["sudo", f"--user={self._user}", "-H", *self._carry(env)]

    def run_script(
        self, script: str, *args: str, stdin: str | None = None, timeout: float
    ) -> Result:
        """Run *script*, written by root for root's purposes, as the account.

        The system shell with ``SYSTEM_PATH`` only: no tool the script names is looked
        up in a directory the account can write. *script* is constant text; anything
        that varies goes in *args* (``$1`` …) or on *stdin*. The timeout is required:
        the script works in the account's own directories, where the account decides
        what a name is.
        """
        return self._inner.run(
            [*self._sudo(), *system_sh(script, *args)], stdin=stdin, timeout=timeout
        )

    def _carry(self, env: Mapping[str, str] | None) -> list[str]:
        """The sudo option that lets the caller's variables through ``env_reset``."""
        bad = [name for name in env or {} if not self._ENV_NAME.fullmatch(name)]
        if bad:
            raise ValueError(f"not an environment variable name: {bad[0]!r}")
        names = [name for name in env or {} if name not in self._SET_FOR_ACCOUNT]
        return [f"--preserve-env={','.join(names)}"] if names else []

    def which(self, cmd: str) -> bool:
        probe = [*self._sudo(), _SYSTEM_SH, "-c", _WHICH_PROBE, "sh", cmd]
        return self._inner.run(probe, timeout=_PROBE_TIMEOUT).ok


class AccountExecutor:
    """The executor of a process that has become an account for good (the child of an
    isolated account bootstrap, ``accounts/isolated.py``).

    Commands run directly: the process is the account, so there is no ``sudo -u`` and no
    wrapper shell, and ``which`` is the account's own PATH lookup. There is no way back
    to root, so a ``sudo=True`` request is never run and never handed to ``sudo`` (the
    account may have sudo rights of its own; a bootstrap must not use them): it raises
    ``HostStepRequired`` naming the module the runner bound with ``for_module``.
    """

    def __init__(self, inner: Executor | None = None, module: str = "?") -> None:
        self._inner: Executor = inner if inner is not None else RealExecutor()
        self._module = module

    def for_module(self, name: str) -> AccountExecutor:
        return AccountExecutor(self._inner, name)

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        if sudo:
            raise HostStepRequired(self._module, " ".join(argv))
        return self._inner.run(
            argv, stdin=stdin, env=env, cwd=cwd, interactive=interactive, timeout=timeout
        )

    def which(self, cmd: str) -> bool:
        return self._inner.which(cmd)


class RootExecutor:
    """Root's own commands while it prepares an isolated account bootstrap.

    The process is root, so ``sudo=True`` runs the command itself with no ``sudo`` in
    front, like ``DemotingExecutor`` does; unlike it, nothing is ever demoted. Everything
    goes through the system-scoped form of *inner*: ``SYSTEM_PATH`` only, root's passwd
    home as ``HOME``.
    """

    def __init__(self, inner: Executor) -> None:
        self._inner = system_scoped(inner)

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        return self._inner.run(
            argv, sudo=False, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
            timeout=timeout,
        )

    def which(self, cmd: str) -> bool:
        return self._inner.which(cmd)


class NoPromptSudoExecutor:
    """Run ``sudo=True`` commands as ``sudo -n``: fail fast, never prompt (ruling C-R18).

    A macOS run that found no pending step needing root does not ask for the password up
    front (ruling C-R3). If a step asks for root anyway (a module missing its
    ``needs_sudo_on_macos`` flag), plain ``sudo`` would prompt on a /dev/tty that the
    captured subprocess hides, and the run would hang. ``sudo -n`` fails at once with
    "a password is required" instead, and the runner reports that module as failed.
    """

    def __init__(self, inner: Executor) -> None:
        self._inner = inner

    def system_scoped(self) -> NoPromptSudoExecutor:
        return NoPromptSudoExecutor(system_scoped(self._inner))

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        cmd = ["sudo", "-n", *argv] if sudo else list(argv)
        return self._inner.run(
            cmd, sudo=False, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
            timeout=timeout,
        )

    def which(self, cmd: str) -> bool:
        return self._inner.which(cmd)
