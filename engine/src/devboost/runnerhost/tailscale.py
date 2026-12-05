"""Tailscale for a runner: installed and signed in only where the machine has none.

A Tailscale that is already there is only asked for its state. `tailscale up` is never
run on it: it would change the settings of a node that may be serving something.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from devboost.core.errors import InstallError
from devboost.exec.primitives.remote_script import run_script
from devboost.model import Ctx
from devboost.modules import server
from devboost.runnerhost import Step

#: Fixed places, because under sudo's secure_path a present tool can be missing from PATH.
CLI_BINS: tuple[str, ...] = (
    "/usr/bin/tailscale", "/usr/sbin/tailscale", "/usr/local/bin/tailscale", "/snap/bin/tailscale",
)
DAEMON_BINS: tuple[str, ...] = (
    "/usr/sbin/tailscaled", "/usr/bin/tailscaled", "/usr/local/bin/tailscaled",
)
UNIT_DIRS: tuple[str, ...] = (
    "/etc/systemd/system", "/run/systemd/system", "/usr/local/lib/systemd/system",
    "/usr/lib/systemd/system", "/lib/systemd/system",
)

_UP = "sudo tailscale up --ssh"
#: ipn.State, as `tailscale status --json` prints it in BackendState (ipnstate.Status).
_STATES = frozenset({"NoState", "NeedsLogin", "NeedsMachineAuth", "Stopped", "Starting", "Running"})


def _terminal() -> bool:
    """Somebody can see a sign-in link. `tailscale up` reads nothing, so a terminal on
    either side is enough: under `curl … | bash` stdin is the pipe and stdout the terminal."""
    if os.environ.get("DEVBOOST_NONINTERACTIVE"):
        return False
    try:
        return sys.stdin.isatty() or sys.stdout.isatty()
    except (AttributeError, ValueError):  # detached/closed streams
        return False


def _cli(ctx: Ctx) -> str:
    """The tailscale CLI to call: its fixed path when there is one, else the PATH name."""
    for path in CLI_BINS:
        if Path(path).exists():
            return path
    return "tailscale" if ctx.ex.which("tailscale") else ""


def _present(ctx: Ctx) -> bool:
    return bool(
        _cli(ctx)
        or any(Path(p).exists() for p in DAEMON_BINS)
        or ctx.ex.which("tailscaled")
        or any(Path(d, "tailscaled.service").exists() for d in UNIT_DIRS)
    )


def _json(ctx: Ctx, argv: list[str]) -> dict[str, object]:
    try:
        data = json.loads(ctx.ex.run(argv).stdout)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _state(ctx: Ctx, cli: str) -> str:
    """BackendState, or "" when the daemon does not answer with one of the known states."""
    state = _json(ctx, [cli, "status", "--json"]).get("BackendState") if cli else None
    return state if isinstance(state, str) and state in _STATES else ""


def _ssh_on(ctx: Ctx, cli: str) -> bool:
    # The status has no field for this node's own SSH server; the RunSSH pref is the
    # setting `--ssh` writes.
    return _json(ctx, [cli, "debug", "prefs"]).get("RunSSH") is True


def ssh_ready(ctx: Ctx) -> bool:
    """Tailscale is running and its SSH server is on. Reads only."""
    cli = _cli(ctx)
    return _state(ctx, cli) == "Running" and _ssh_on(ctx, cli)


def _ssh_detail(ctx: Ctx, cli: str) -> str:
    if _ssh_on(ctx, cli):
        return "running; Tailscale SSH is on"
    return "running; Tailscale SSH is off (`sudo tailscale set --ssh` turns it on)"


def ensure(ctx: Ctx) -> Step:
    if _present(ctx):
        cli = _cli(ctx)
        state = _state(ctx, cli)
        if state == "Running":
            return Step("tailscale", "ready", _ssh_detail(ctx, cli))
        found = f"state {state}" if state else "the daemon did not answer"
        return Step("tailscale", "needed", f"installed but not connected ({found})", _UP)
    if ctx.dry_run:
        return Step("tailscale", "would-install", "Tailscale, then the sign-in")
    run_script(ctx, "tailscale", server.TS_INSTALL_URL, "sh")
    cli = _cli(ctx) or "tailscale"
    key = server._secret(ctx, "TAILSCALE_AUTHKEY")
    if key:
        res = server.up_with_key(ctx, key)
        if not res.ok:
            raise InstallError("tailscale", "tailscale up --ssh --auth-key=file:…", res.code)
    elif _terminal():
        # On the owner's terminal, so the sign-in link is seen; it waits for the sign-in.
        ctx.ex.run(["tailscale", "up", "--ssh"], sudo=True, interactive=True)
    else:
        return Step("tailscale", "needed", "installed; nobody is here to sign in", _UP)
    if _state(ctx, cli) != "Running":
        return Step("tailscale", "needed", "installed; the sign-in was not finished", _UP)
    return Step("tailscale", "installed", _ssh_detail(ctx, cli))
