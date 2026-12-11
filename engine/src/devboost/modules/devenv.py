"""devenv profile — multi-user Nix for a workstation, devenv, and devenv's binary cache.

`nix` reuses the runner's installer (`runnerhost.nix`: one pinned, digest-checked
Determinate installer for both), run through sudo by the owner's account. A Nix that is
already there is reported, never installed over.

`devenv-cli` puts devenv in the account's own Nix profile and adds devenv's cache to the
daemon's own configuration, so builds come from https://devenv.cachix.org with nobody
made a trusted user: a trusted user is as good as root, and a runner account may share
the machine. Per project, `.envrc` holds `eval "$(devenv direnvrc)"` + `use devenv`; the
shell fragments already hook direnv.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from devboost.core.errors import InstallError
from devboost.core.registry import register
from devboost.model import Ctx, Module
from devboost.runnerhost import nix as nixhost

#: devenv v2.4.0 docs, binary-caching.mdx, "Configuring the caches in the daemon".
CACHE_URL = "https://devenv.cachix.org"
CACHE_KEY = "devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw="
#: The daemon's own `nix` (the installer's default profile): a fresh install is not on
#: this run's PATH yet.
NIX_BIN = "/nix/var/nix/profiles/default/bin/nix"
#: The installer turns these on in nix.conf; passing them also serves a Nix that did not.
_FEATURES = ("--extra-experimental-features", "nix-command flakes")
#: Where a Mac's Nix daemon is defined; the plist that is there names the daemon to restart.
LAUNCH_DAEMONS = Path("/Library/LaunchDaemons")
_LAUNCHD_LABELS = ("systems.determinate.nix-daemon", "org.nixos.nix-daemon")
_SYSTEMD_SERVICES = ("determinate-nixd.service", "nix-daemon.service")
_CUSTOM = "nix.custom.conf"


@register
class Nix(Module):
    name = "nix"
    category = "devenv"
    description = "Multi-user Nix (pinned Determinate installer, shared with the runner)."
    profiles = ("devenv",)
    portable: ClassVar[bool] = True  # the same installer binary, its `macos` planner on a Mac
    needs_sudo_on_macos: ClassVar[bool] = True

    def verify(self, ctx: Ctx) -> bool:
        return nixhost.daemon_ready(nixhost.NIX_ROOT)

    def install(self, ctx: Ctx) -> None:
        step = nixhost.ensure(ctx, sudo=True)
        if step.state not in ("ready", "installed", "would-install"):
            why = step.detail + (f" — fix: {step.fix}" if step.fix else "")
            raise InstallError(self.name, why, 1)


def cache_conf() -> Path:
    """Where the cache is written: the custom conf the installer's nix.conf includes
    (it survives Nix upgrades), else nix.conf itself."""
    conf = nixhost.ETC_NIX / "nix.conf"
    try:
        text = conf.read_text(encoding="utf-8")
    except OSError:
        text = ""
    for raw in text.splitlines():
        words = raw.split("#", 1)[0].split()
        if len(words) == 2 and words[0] in ("include", "!include") and words[1] == _CUSTOM:
            return nixhost.ETC_NIX / _CUSTOM
    return conf


def cache_configured() -> bool:
    """Both the substituter and its key, in nix.conf or a file it includes."""
    found = nixhost.conf_settings(nixhost.ETC_NIX / "nix.conf")
    urls = {v for _, name, vals in found if name.endswith("substituters") for v in vals}
    keys = {v for _, name, vals in found if name.endswith("trusted-public-keys") for v in vals}
    return CACHE_URL in urls and CACHE_KEY in keys


def cache_text() -> str:
    """The lines appended to the daemon's configuration."""
    return (
        "\n# devboost: devenv's binary cache, trusted by the daemon for every user\n"
        f"extra-substituters = {CACHE_URL}\n"
        f"extra-trusted-public-keys = {CACHE_KEY}\n"
    )


def _restart_daemon(ctx: Ctx) -> None:
    """Restart the daemon that runs, so it reads the cache. Only one that is there."""
    if ctx.os.family == "macos":
        for label in _LAUNCHD_LABELS:
            if (LAUNCH_DAEMONS / f"{label}.plist").exists():
                ctx.ex.run(["launchctl", "kickstart", "-k", f"system/{label}"], sudo=True)
                return
        return
    for svc in _SYSTEMD_SERVICES:
        if ctx.ex.run(["systemctl", "is-active", "--quiet", svc]).ok:
            ctx.ex.run(["systemctl", "restart", svc], sudo=True)
            return


def _devenv_bin() -> Path:
    return Path(os.environ["HOME"]) / ".nix-profile" / "bin" / "devenv"


@register
class Devenv(Module):
    # Not "devenv": that is the profile's name, and a profile listing its own name drops it.
    name = "devenv-cli"
    category = "devenv"
    description = "devenv (Nix dev environments) + its binary cache in the Nix daemon."
    requires = (Nix,)
    profiles = ("devenv",)
    portable: ClassVar[bool] = True  # nix profile + /etc/nix: the same on Linux and macOS
    # Writing the cache into /etc/nix and restarting the daemon are root's.
    needs_sudo_on_macos: ClassVar[bool] = True

    def verify(self, ctx: Ctx) -> bool:
        # The profile's path, not `which devenv`: a fresh Nix is not on PATH until a new shell.
        return _devenv_bin().exists() and cache_configured()

    def sudo_needed(self, ctx: Ctx) -> bool:
        # Adding devenv to the account's own profile needs no root; only the cache does.
        return ctx.force or not cache_configured()

    def install(self, ctx: Ctx) -> None:
        # Not again under --force: Nix refuses a package its profile already has.
        if not _devenv_bin().exists():
            argv = [NIX_BIN, *_FEATURES, "profile", "install", "nixpkgs#devenv"]
            res = ctx.ex.run(argv)
            if not res.ok:
                raise InstallError(self.name, " ".join(argv), res.code)
        if not cache_configured():
            conf = cache_conf()
            put = ctx.ex.run(["tee", "-a", str(conf)], sudo=True, stdin=cache_text())
            if not put.ok:
                raise InstallError(self.name, f"tee -a {conf}", put.code)
            _restart_daemon(ctx)
