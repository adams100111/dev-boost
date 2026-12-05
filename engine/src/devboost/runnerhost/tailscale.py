"""Tailscale for a runner: installed and signed in only where the machine has none.

A Tailscale that is already there is only asked for its state. `tailscale up` is never
run on it: it would change the settings of a node that may be serving something.
"Already there" is any trace of it: the CLI or daemon, a unit file, its state directory,
its socket or its network interface.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Literal

from devboost.core.errors import InstallError
from devboost.exec.executor import system_scoped
from devboost.exec.primitives import pkg
from devboost.exec.primitives.remote_script import run_script
from devboost.model import Ctx
from devboost.modules import server
from devboost.runnerhost import Step

SshState = Literal["on", "off", "unknown"]

#: Fixed places, because under sudo's secure_path a present tool can be missing from PATH.
CLI_BINS: tuple[str, ...] = (
    "/usr/bin/tailscale", "/usr/sbin/tailscale", "/usr/local/bin/tailscale",
    "/snap/bin/tailscale", "/var/lib/snapd/snap/bin/tailscale",
)
DAEMON_BINS: tuple[str, ...] = (
    "/usr/sbin/tailscaled", "/usr/bin/tailscaled", "/usr/local/bin/tailscaled",
)
UNIT_DIRS: tuple[str, ...] = (
    "/etc/systemd/system", "/run/systemd/system", "/usr/local/lib/systemd/system",
    "/usr/lib/systemd/system", "/lib/systemd/system",
)
UNITS: tuple[str, ...] = ("tailscaled.service", "snap.tailscale.tailscaled.service")
#: What a Tailscale leaves on a machine: its state directory (first: alone, it is what
#: an uninstall leaves behind), its socket, its interface.
STATE_PATHS: tuple[str, ...] = (
    "/var/lib/tailscale", "/run/tailscale/tailscaled.sock", "/sys/class/net/tailscale0",
)

#: A plain DNS name, the only thing ``dns_name`` hands on to be printed in a command.
_DNS_NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")

_UP = "sudo tailscale up --ssh"
#: up.go: "maximum amount of time to wait for tailscaled to enter a Running state;
#: default (0s) blocks forever".
_UP_TIMEOUT = "--timeout=15m"
#: With a key nobody has to act here, so Running comes at once or, on a tailnet that
#: approves new machines by hand, not before an admin does.
_KEY_TIMEOUT = "2m"
_ASK = "tailscale status"
#: ipn.State, as `tailscale status --json` prints it in BackendState (ipnstate.Status).
_STATES = frozenset({"NoState", "NeedsLogin", "NeedsMachineAuth", "Stopped", "Starting", "Running"})
#: What the owner is told for each state that is not Running: (what it is, the command).
_NOT_RUNNING: dict[str, tuple[str, str]] = {
    "NeedsLogin": ("not signed in (state NeedsLogin)", _UP),
    # `tailscale up --ssh` on a node with other non-default settings is refused
    # ("requires mentioning all non-default flags"); a bare `up` only reconnects.
    "Stopped": (
        "stopped (state Stopped); `sudo tailscale set --ssh` afterwards turns Tailscale "
        "SSH on, if it is wanted",
        "sudo tailscale up",
    ),
    "NeedsMachineAuth": (
        "signed in, waiting for an admin to approve this machine in the tailnet's admin "
        "console (state NeedsMachineAuth)",
        "",
    ),
    "Starting": ("still starting (state Starting); run this command again in a moment", _ASK),
    "NoState": ("not connected (state NoState)", _ASK),
    "": ("the daemon did not answer", _ASK),
}


def _terminal() -> bool:
    """Somebody can see a sign-in link. `tailscale up` reads nothing and prints the link
    to stderr (up.go: `fmt.Fprintf(Stderr, "\\nTo authenticate, visit:…")`), so stderr is
    the stream that has to be a terminal."""
    if os.environ.get("DEVBOOST_NONINTERACTIVE"):
        return False
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):  # detached/closed streams
        return False


def _scoped(ctx: Ctx) -> Ctx:
    """*ctx* on the system PATH only: never a `tailscale` in a home's ~/.local/bin."""
    return replace(ctx, ex=system_scoped(ctx.ex))


def _cli(ctx: Ctx) -> str:
    """The tailscale CLI to call: its fixed path when there is one, else the PATH name."""
    for path in CLI_BINS:
        if Path(path).exists():
            return path
    return "tailscale" if ctx.ex.which("tailscale") else ""


def _trace(ctx: Ctx) -> str:
    """Where a Tailscale without its CLI shows on this machine, or ""."""
    units = tuple(str(Path(d, unit)) for d in UNIT_DIRS for unit in UNITS)
    state_dir, *live = STATE_PATHS
    found = next((p for p in (*DAEMON_BINS, *units, *live) if Path(p).exists()), "")
    if found:
        return found
    if ctx.ex.which("tailscaled"):
        return "`tailscaled` on PATH"
    return state_dir if Path(state_dir).exists() else ""


def _json(ctx: Ctx, argv: list[str]) -> dict[str, object]:
    """What *argv* printed as a JSON object; {} when it failed or printed something else."""
    res = ctx.ex.run(argv)
    if not res.ok:
        return {}
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _state(ctx: Ctx, cli: str) -> str:
    """BackendState, or "" when the daemon does not answer with one of the known states."""
    state = _json(ctx, [cli, "status", "--json"]).get("BackendState") if cli else None
    return state if isinstance(state, str) and state in _STATES else ""


def _ssh(ctx: Ctx, cli: str) -> SshState:
    # The status has no field for this node's own SSH server; the RunSSH pref is the
    # setting `--ssh` writes.
    run_ssh = _json(ctx, [cli, "debug", "prefs"]).get("RunSSH") if cli else None
    return "on" if run_ssh is True else "off" if run_ssh is False else "unknown"


def ssh_state(ctx: Ctx) -> SshState:
    """Whether Tailscale SSH is turned on, or "unknown" when that cannot be read (no
    Tailscale CLI, a daemon that does not answer, prefs without the setting). Reads only."""
    ctx = _scoped(ctx)
    return _ssh(ctx, _cli(ctx))


def ssh_ready(ctx: Ctx) -> bool:
    """Tailscale is running and its SSH server is known to be on. Reads only."""
    ctx = _scoped(ctx)
    cli = _cli(ctx)
    return _state(ctx, cli) == "Running" and _ssh(ctx, cli) == "on"


def dns_name(ctx: Ctx) -> str:
    """This machine's name in its tailnet (``Self.DNSName`` of the status), without the
    trailing dot. Empty when Tailscale is not running or the name is anything but a
    plain DNS name (letters, digits, dots, dashes). Reads only."""
    ctx = _scoped(ctx)
    cli = _cli(ctx)
    status = _json(ctx, [cli, "status", "--json"]) if cli else {}
    me = status.get("Self")
    name = me.get("DNSName") if isinstance(me, dict) else None
    if status.get("BackendState") != "Running" or not isinstance(name, str):
        return ""
    name = name.removesuffix(".")
    return name if _DNS_NAME.fullmatch(name) else ""


def _ssh_detail(ctx: Ctx, cli: str) -> str:
    ssh = _ssh(ctx, cli)
    if ssh == "on":
        return "running; Tailscale SSH is on"
    if ssh == "off":
        return "running; Tailscale SSH is off (`sudo tailscale set --ssh` turns it on)"
    return "running; could not read whether Tailscale SSH is on (`tailscale debug prefs` shows it)"


def _not_running(lead: str, state: str) -> Step:
    what, fix = _NOT_RUNNING[state]
    return Step("tailscale", "needed", f"{lead} {what}", fix)


def ensure(ctx: Ctx) -> Step:
    ctx = _scoped(ctx)
    cli = _cli(ctx)
    trace = "" if cli else _trace(ctx)
    if trace == STATE_PATHS[0]:  # nothing but the state directory
        return Step(
            "tailscale", "needed",
            f"{trace} found, with no Tailscale command, daemon, unit or socket: this looks "
            "like the leftovers of an earlier install. Nothing was installed over it. "
            f"Moving {trace} away lets this command install a fresh Tailscale",
        )
    if trace:
        return Step(
            "tailscale", "needed",
            f"a Tailscale was found ({trace}) but not its command, so its state could not "
            "be read; nothing was installed",
        )
    if cli:
        state = _state(ctx, cli)
        if state == "Running":
            return Step("tailscale", "ready", _ssh_detail(ctx, cli))
        return _not_running("installed but", state)
    if ctx.dry_run:  # before the root check: a dry run says what the real run would do
        return Step("tailscale", "would-install", "Tailscale, then the sign-in")
    if os.geteuid() != 0:  # never through a nested sudo
        return Step(
            "tailscale", "needed",
            "Tailscale is not installed, and installing it must run as root (this command "
            "was started without root)",
        )
    # As root the script calls apt-get itself (install.sh: `SUDO=""` when `id -u` is 0),
    # so its apt-get inherits this and needrestart's hook restarts nothing.
    run_script(ctx, "tailscale", server.TS_INSTALL_URL, "sh", env=pkg.KEEP_SERVICES_ENV)
    cli = _cli(ctx) or "tailscale"
    # A sign-in this run started and that did not finish (interrupted, or timed out
    # waiting for the owner or for an admin's approval) is not a failure of the run
    # (``Step.failed`` stays false): Tailscale is installed, nothing was left half done,
    # and the sign-in is the owner's to finish, with the command in the row. A join
    # that errors for another reason raises, which is a failure.
    key = server.secret(ctx, "TAILSCALE_AUTHKEY")
    if key:
        # Ctrl-C ends this step, not the whole run.
        try:
            code = server.up_with_key(ctx, key, timeout=_KEY_TIMEOUT).code
        except KeyboardInterrupt:
            code = None
        # A join that ends non-zero with the node Running did what the step is for: the
        # state decides, below, as for a join that ended 0.
        state = _state(ctx, cli) if code != 0 else "Running"
        if state != "Running":
            if state == "NeedsMachineAuth":
                return _not_running("installed;", state)
            if state == "Starting":
                return Step(
                    "tailscale", "needed",
                    f"installed; signed in with the key but not connected after "
                    f"{_KEY_TIMEOUT} (state Starting). If this tailnet approves new "
                    "machines by hand, approve this one in its admin console",
                    _ASK,
                )
            if code is None:
                return Step("tailscale", "needed", "installed; the sign-in was interrupted", _UP)
            raise InstallError("tailscale", "tailscale up --ssh --auth-key=file:…", code or 1)
    elif _terminal():
        # On the owner's terminal, so the sign-in link is seen. It waits for the sign-in,
        # for 15 minutes at most; Ctrl-C ends this step, not the whole run.
        try:
            res = ctx.ex.run(["tailscale", "up", "--ssh", _UP_TIMEOUT], sudo=True, interactive=True)
        except KeyboardInterrupt:
            return Step("tailscale", "needed", "installed; the sign-in was interrupted", _UP)
        if not res.ok:
            # The state tells a sign-in that is still waiting (for the owner, for an
            # admin, for the connection) from a join that broke for another reason.
            state = _state(ctx, cli)
            if state == "NeedsLogin":
                return Step("tailscale", "needed", "installed; the sign-in was not finished", _UP)
            if state in ("NeedsMachineAuth", "Starting"):
                return _not_running("installed;", state)
            if state != "Running":
                return Step(
                    "tailscale", "needed",
                    f"installed; `tailscale up --ssh` failed (exit {res.code}): "
                    f"{_NOT_RUNNING[state][0]}",
                    _UP, failed=True,
                )
    else:
        return Step("tailscale", "needed", "installed; nobody is here to sign in", _UP)
    state = _state(ctx, cli)
    if state != "Running":
        return _not_running("installed;", state)
    return Step("tailscale", "installed", _ssh_detail(ctx, cli))
