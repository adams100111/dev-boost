"""The single side-effect seam. All system-tool invocation passes through an Executor."""

from __future__ import annotations

import os
import platform
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from shutil import which as _which
from typing import Protocol, runtime_checkable

from devboost.exec import userpaths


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


_HOMEBREW_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin")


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
        cmd = (["sudo", *argv]) if sudo else list(argv)
        # Start from the full process environment so that PATH, HOME, USER, etc. are
        # available.  Then prepend mise shims unconditionally.
        base: dict[str, str] = {
            **os.environ,
            "PATH": _prepend_mise_dirs(os.environ.get("PATH", "")),
        }
        if env is not None:
            # Caller-supplied overrides take precedence, but we still ensure mise dirs
            # appear at the front of whatever PATH the caller chose.
            caller_path = env.get("PATH", base["PATH"])
            effective: dict[str, str] = {
                **base, **dict(env), "PATH": _prepend_mise_dirs(caller_path),
            }
        else:
            effective = base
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


class DemotingExecutor:
    """Run as root, but demote unprivileged commands to *target_user*.

    Used by the accounts bootstrap: the engine runs as root, so sudo=True commands
    execute directly, while sudo=False commands (user-scoped writes to the user's HOME)
    are wrapped in ``sudo -u <user> -H`` so they run as — and create files owned by — the
    target user.

    A demoted command runs through the account's own ``sh`` with the account's user-level
    tool dirs put first on PATH. ``sudo`` looks a command up in — and hands it — sudoers'
    ``secure_path`` where one is set (the stock Fedora and Debian/Ubuntu sudoers), which
    holds no home directory, so a tool the bootstrap just installed for the account would
    otherwise be "command not found". ``which`` asks the same question the same way: it is
    true only when the account can run the command, whatever root has.

    Nothing from the caller reaches the shell text: ``$HOME`` is expanded by the account's
    shell (``sudo -H`` sets it from the passwd entry), and the command is passed as
    separate arguments that ``exec "$@"`` hands on untouched. This class adds nothing to
    a root-run (``sudo=True``) command; the PATH that command runs with is whatever the
    inner executor builds.
    """

    #: The account's ``~/.local/bin`` and mise shims, then the PATH sudo gave.
    _AS_ACCOUNT = 'PATH="$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH" exec "$@"'

    def __init__(self, inner: Executor, target_user: str) -> None:
        self._inner = inner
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
        wrapped = ["sudo", "-u", self._user, "-H", "sh", "-c", self._AS_ACCOUNT, "sh", *argv]
        return self._inner.run(
            wrapped, sudo=False, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
            timeout=timeout,
        )

    def which(self, cmd: str) -> bool:
        return self.run(["sh", "-c", 'command -v "$1" >/dev/null', "sh", cmd]).ok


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
