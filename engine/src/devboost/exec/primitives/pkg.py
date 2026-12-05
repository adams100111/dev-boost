"""Package primitive with OS dispatch.

The package manager is selected from ctx.os; no module ever names dnf/apt directly.
Dnf (Fedora), Apt (Debian/Ubuntu) and Pacman (Arch/Omarchy) are implemented.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from devboost.core import log
from devboost.core.errors import InstallError, NeedsUser, PresentUnmanaged, UnsupportedOS
from devboost.core.osinfo import OsInfo, OsMap
from devboost.exec.executor import Result
from devboost.exec.primitives.remote_script import DOWNLOAD
from devboost.model import AptRepo, BrewTap, Ctx, DnfRepo

# A package name: a plain string, or per-OS names resolved distro->family->default.
Pkg = str | OsMap[str]
# A third-party install source per OS.
Repo = DnfRepo | AptRepo | BrewTap
Source = OsMap[Repo]


@runtime_checkable
class PackageManager(Protocol):
    def install(self, ctx: Ctx, *pkgs: str) -> None: ...
    def installed(self, ctx: Ctx, pkg: str) -> bool: ...
    def add_repo(self, ctx: Ctx, repo: Repo) -> None: ...


class Dnf:
    def install(self, ctx: Ctx, *pkgs: str) -> None:
        if pkgs:
            result = ctx.ex.run(["dnf", "install", "-y", *pkgs], sudo=True)
            if not result.ok:
                raise InstallError("dnf", f"dnf install -y {' '.join(pkgs)}", result.code)

    def installed(self, ctx: Ctx, pkg: str) -> bool:
        return ctx.ex.run(["rpm", "-q", pkg]).ok

    def add_repo(self, ctx: Ctx, repo: Repo) -> None:
        if not isinstance(repo, DnfRepo):
            raise TypeError(f"Dnf.add_repo expects DnfRepo, got {type(repo).__name__}")
        body = (
            f"[{repo.name}]\nname={repo.name}\nbaseurl={repo.baseurl}\n"
            f"gpgcheck={1 if repo.gpgcheck else 0}\nenabled=1\n"
        )
        if repo.gpgkey is not None:
            body += f"gpgkey={repo.gpgkey}\n"
        dest = f"/etc/yum.repos.d/{repo.name}.repo"
        result = ctx.ex.run(["tee", dest], sudo=True, stdin=body)
        if not result.ok:
            raise InstallError("dnf", f"tee {dest}", result.code)


def _apt_slug(list_line: str) -> str:
    """Derive a stable filename slug from the first URL in an apt list_line."""
    m = re.search(r"https?://([^/\s]+)", list_line)
    return m.group(1).replace(".", "-") if m else "custom-repo"


# Ubuntu 24.04's apt post-hook runs needrestart, which pops whiptail prompts that hang a
# non-interactive (agent / curl|bash) install: a "restart which services?" prompt AND a
# "pending kernel upgrade" msgbox. NEEDRESTART_MODE=a silences the first, but the kernel
# hint is only disabled via config — so drop in a conf that turns both off.
_NEEDRESTART_CONF = "/etc/needrestart/conf.d/99-devboost.conf"
_NEEDRESTART_BODY = (
    "# devboost — keep apt's needrestart hook from hanging non-interactive installs.\n"
    "$nrconf{restart} = 'a';\n"       # auto-restart services, don't ask
    "$nrconf{kernelhints} = -1;\n"    # no 'pending kernel upgrade' msgbox
    "$nrconf{ucodehints} = 0;\n"      # no microcode msgbox
)


#: Set (to any non-empty value) for a run on a machine that may host live services
#: (`devboost runner`): a package install must then never restart anything that is running.
KEEP_SERVICES_VAR = "DEVBOOST_KEEP_SERVICES"
#: needrestart(1): "NEEDRESTART_SUSPEND: If set to a non-empty value the apt-get(8) hook
#: will not run needrestart after installing or updating packages." NEEDRESTART_MODE=l
#: ("(l)ist only") covers a needrestart that does not know the first one.
KEEP_SERVICES_ENV: dict[str, str] = {"NEEDRESTART_SUSPEND": "1", "NEEDRESTART_MODE": "l"}


def keep_services() -> bool:
    """This run must not restart services that are already running."""
    return bool(os.environ.get(KEEP_SERVICES_VAR))


@contextmanager
def keeping_services() -> Iterator[None]:
    """``keep_services()`` holds inside the block, whatever the caller's environment says;
    the variable is put back as it was afterwards."""
    before = os.environ.get(KEEP_SERVICES_VAR)
    os.environ[KEEP_SERVICES_VAR] = "1"
    try:
        yield
    finally:
        if before is None:
            del os.environ[KEEP_SERVICES_VAR]
        else:
            os.environ[KEEP_SERVICES_VAR] = before


def needrestart_auto_restart_left() -> bool:
    """An earlier `devboost install` left its needrestart drop-in on this machine: apt
    restarts services automatically after every install. Reads only."""
    return Path(_NEEDRESTART_CONF).exists()


class WouldChangeInstalled(InstallError):
    """A keep-mode install was not run, because it would upgrade or remove packages the
    machine already has, or because that could not be told. ``reason`` says which, and
    ``packages`` what was asked for (the owner's own install command names them)."""

    def __init__(
        self, manager: str, command: str, reason: str, *, packages: tuple[str, ...] = ()
    ) -> None:
        super().__init__(manager, command, 1)
        self.reason = reason
        self.packages = packages
        self.args = (f"{manager}: `{command}` {reason}; nothing was installed",)


# What `apt-get -s` prints for each dpkg operation, from apt's source
# (apt-pkg/algorithms.cc, pkgSimulate): an unpack is
#     cout << "Inst "; Describe(Pkg,cout,true,true);
# a removal is
#     cout << "Purg " / "Remv "; Describe(Pkg,cout,true,false);
# and Describe prints
#     out << Pkg.FullName(true);
#     if (Current) { Ver = Pkg.CurrentVer(); if (!Ver.end()) out << " [" << Ver.VerStr() << ']'; }
#     if (Candidate) { ...; out << " (" << Ver.VerStr() << ' ' << Ver.RelStr() << ')'; }
# So a bracket between the name and the parenthesis is the installed version: that package
# exists and would be replaced. Brackets after the parenthesis are something else (broken
# packages, apt-get(8): "Square brackets indicate broken packages").
_SIM_INST = re.compile(r"Inst (\S+)( \[[^\]]*\])? \(")
_SIM_REMV = re.compile(r"(?:Remv|Purg) (\S+)(?: |$)")
# A configure step is `cout << "Conf "; Describe(Pkg,cout,false,true);` (same file). One
# with no `Inst` line of its own is a package that is installed and was left
# unconfigured: `apt-get install` configures it too (and its postinst can start a service).
_SIM_CONF = re.compile(r"Conf (\S+)(?: |$)")
# The totals of the same run (apt-private/private-output.cc, Stats):
#     "%lu upgraded, %lu newly installed, " ["%lu reinstalled, "] ["%lu downgraded, "]
#     "%lu to remove and %lu not upgraded.\n"
# and with APT::Output-Version >= 30:
#     "Upgrading: %lu, Installing: %lu, " ["Reinstalling: %lu, "] ["Downgrading: %lu, "]
#     "Removing: %lu, Not Upgrading: %lu\n"
# The lines above are only believed when they add up to these.
_SIM_TOTALS = (
    re.compile(
        r"(\d+) upgraded, (\d+) newly installed, (?:(\d+) reinstalled, )?"
        r"(?:(\d+) downgraded, )?(\d+) to remove and \d+ not upgraded\."
    ),
    re.compile(
        r"\s*Upgrading: (\d+), Installing: (\d+), (?:Reinstalling: (\d+), )?"
        r"(?:Downgrading: (\d+), )?Removing: (\d+), Not Upgrading: \d+"
    ),
)


def apt_simulated(stdout: str) -> tuple[list[str], list[str], int, list[str]] | None:
    """What an `apt-get install -s` run (C locale) says it would do: the installed
    packages it would replace (upgrade, downgrade, reinstall), those it would remove, how
    many new ones it would install, and the installed ones it would only configure (left
    half-configured before). None when the output is not in the form above."""
    replaced: list[str] = []
    removed: list[str] = []
    unpacked: set[str] = set()
    configured: list[str] = []
    new = 0
    totals: tuple[int, int, int] | None = None
    for line in stdout.splitlines():
        if line.startswith("Inst "):
            inst = _SIM_INST.match(line)
            if inst is None:
                return None
            unpacked.add(inst.group(1))
            if inst.group(2):
                replaced.append(inst.group(1))
            else:
                new += 1
        elif line.startswith("Conf "):
            conf = _SIM_CONF.match(line)
            if conf is None:
                return None
            configured.append(conf.group(1))
        elif line.startswith(("Remv ", "Purg ")):
            remv = _SIM_REMV.match(line)
            if remv is None:
                return None
            removed.append(remv.group(1))
        else:
            for form in _SIM_TOTALS:
                found = form.fullmatch(line)
                if found:
                    up, fresh, re_, down, gone = (int(n or 0) for n in found.groups())
                    totals = (up + re_ + down, gone, fresh)
    if totals != (len(replaced), len(removed), new):
        return None
    return replaced, removed, new, [name for name in configured if name not in unpacked]


_KEYRINGS = "/etc/apt/keyrings"


def _keyrings_there() -> bool:
    return Path(_KEYRINGS).is_dir()


class Apt:
    def _touches_nothing(self, ctx: Ctx, pkgs: tuple[str, ...]) -> bool:
        """Ask apt what installing *pkgs* would do, without doing it. True when it would
        only add packages; False when there is nothing to install; anything that would
        upgrade, remove or configure an installed package (or cannot be told) raises.

        apt-get(8): "-s ... perform a simulation of events that would occur based on the
        current system state but do not actually change the system"."""
        cmd = f"apt-get install -s {' '.join(pkgs)}"
        sim = ctx.ex.run(["env", "LC_ALL=C", "apt-get", "install", "-s", *pkgs], sudo=True)
        if not sim.ok:
            raise InstallError("apt", cmd, sim.code)
        told = apt_simulated(sim.stdout)
        if told is None:
            raise WouldChangeInstalled(
                "apt", cmd,
                "could not be checked for upgrades or removals of installed packages: "
                "apt's simulation printed something this command cannot read",
                packages=pkgs,
            )
        replaced, removed, new, configured = told
        parts = [
            f"would {verb}: {', '.join(names)}"
            for verb, names in (("upgrade", replaced), ("remove", removed)) if names
        ]
        if configured and new:  # with nothing new, no real run follows: nothing is configured
            parts.append(
                f"would configure: {', '.join(configured)} (installed, but left "
                "unconfigured by an earlier install)"
            )
        if parts:
            raise WouldChangeInstalled("apt", cmd, " and ".join(parts), packages=pkgs)
        return new > 0

    def _quiet_needrestart(self, ctx: Ctx) -> None:
        ctx.ex.run(["mkdir", "-p", "/etc/needrestart/conf.d"], sudo=True)
        ctx.ex.run(["tee", _NEEDRESTART_CONF], sudo=True, stdin=_NEEDRESTART_BODY)

    def install(self, ctx: Ctx, *pkgs: str) -> None:
        if pkgs:
            if keep_services():
                if not self._touches_nothing(ctx, pkgs):
                    return  # all there already: not even marked as manually installed
                # No drop-in (it would auto-restart services on every later apt run too),
                # and the hook is told not to run. The variables are arguments of `env`:
                # sudo's env_reset drops them from the environment of the process.
                # apt-get(8), --no-remove: "If any packages are to be removed apt-get
                # immediately aborts without prompting."
                settings = {"DEBIAN_FRONTEND": "noninteractive", **KEEP_SERVICES_ENV}
                result = ctx.ex.run(
                    ["env", *(f"{k}={v}" for k, v in settings.items()),
                     "apt-get", "install", "-y", "--no-remove", *pkgs],
                    sudo=True,
                )
            else:
                self._quiet_needrestart(ctx)
                result = ctx.ex.run(
                    ["apt-get", "install", "-y", *pkgs],
                    sudo=True,
                    env={"DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"},
                )
            if not result.ok:
                raise InstallError("apt", f"apt-get install -y {' '.join(pkgs)}", result.code)

    def installed(self, ctx: Ctx, pkg: str) -> bool:
        return ctx.ex.run(["dpkg", "-s", pkg]).ok

    def _repo_files(self, repo: AptRepo) -> tuple[str, str]:
        """(the key file, the list file) of *repo*. The key is ``<slug>.gpg``, or the
        ``<slug>.asc`` the list line names in ``signed-by`` when it names that one."""
        slug = _apt_slug(repo.list_line)
        armored = f"/etc/apt/keyrings/{slug}.asc"
        key = armored if f"signed-by={armored}]" in repo.list_line else armored[:-3] + "gpg"
        return key, f"/etc/apt/sources.list.d/{slug}.list"

    def repo_files_absent(self, repo: AptRepo) -> list[str]:
        """What ``add_repo`` would create (and so may be removed again): not a file that
        is there."""
        key_path, list_path = self._repo_files(repo)
        files = ((key_path, bool(repo.key_url)), (list_path, True))
        return [path for path, written in files if written and not Path(path).exists()]

    def _fetch_key(self, ctx: Ctx, url: str, key_path: str) -> None:
        if key_path.endswith(".asc"):
            # The armored key as the vendor serves it, named in signed-by: what Docker's
            # install page does (`curl -fsSL …/gpg -o /etc/apt/keyrings/docker.asc`,
            # `chmod a+r`). No gpg, which a minimal machine does not have. The chmod is
            # for apt's own user (`_apt`) under a root umask of 077.
            # The directory is made only where there is none: `install -d -m` on one
            # that exists would set its mode, which is its owner's.
            make = [] if _keyrings_there() else [["install", "-m", "0755", "-d", _KEYRINGS]]
            steps = [*make, [*DOWNLOAD, key_path, url], ["chmod", "a+r", key_path]]
        else:
            # Normalize to a BINARY keyring. Vendors serve either ASCII-armored keys
            # (ddev, Microsoft, Docker) or binary keyrings; `gpg --dearmor` accepts both
            # and always emits binary, matching the `.gpg` name used in signed-by.
            # Writing an armored key straight to `.gpg` (the old behavior) trips
            # NO_PUBKEY. Pipe curl→gpg in one shell run so a binary key is never
            # corrupted by round-tripping through captured stdout.
            script = (
                "mkdir -p /etc/apt/keyrings && "
                f"curl -fsSL {shlex.quote(url)} "
                f"| gpg --dearmor --yes -o {shlex.quote(key_path)}"
            )
            steps = [["sh", "-c", script]]
        for argv in steps:
            put = ctx.ex.run(argv, sudo=True)
            if not put.ok:
                raise InstallError("apt", f"import key {url}", put.code)

    def add_repo(self, ctx: Ctx, repo: Repo) -> None:
        if not isinstance(repo, AptRepo):
            raise TypeError(f"Apt.add_repo expects AptRepo, got {type(repo).__name__}")
        key_path, list_path = self._repo_files(repo)
        created = self.repo_files_absent(repo)
        # Keep mode: a source that is there (an earlier `devboost install` wrote it, with
        # its own key file) is left as it is; only the index is read again.
        if not (keep_services() and Path(list_path).exists()):
            if repo.key_url:
                self._fetch_key(ctx, repo.key_url, key_path)
            # Write the sources list entry.
            put = ctx.ex.run(["tee", list_path], sudo=True, stdin=repo.list_line + "\n")
            if not put.ok:
                raise InstallError("apt", f"tee {list_path}", put.code)
        # Refresh the package index.
        upd = ctx.ex.run(
            ["apt-get", "update"],
            sudo=True,
            env={"DEBIAN_FRONTEND": "noninteractive"},
        )
        if not upd.ok:
            # A source apt cannot read (a suite the vendor does not publish) breaks every
            # later `apt-get update` on the machine: take back what this call added.
            if created:
                ctx.ex.run(["rm", "-f", *created], sudo=True)
            raise InstallError("apt", "apt-get update", upd.code)


# Omarchy ships idempotent package helpers that wrap pacman/yay, verify the package
# actually registered afterwards, and manage their own privilege elevation. When they are
# on PATH we delegate to them rather than shelling out to pacman ourselves: it is the
# platform's own convention, and it keeps dev-boost out of the sudo-prompt business.
_OMARCHY_ADD = "omarchy-pkg-add"
_OMARCHY_AUR_ADD = "omarchy-pkg-aur-add"


class Pacman:
    """Arch family. Official repos via pacman; AUR via an AUR helper.

    Deliberately never runs ``pacman -Sy``. On a rolling release, syncing the package
    database without also upgrading (``-Syu``) creates a *partial upgrade* — the classic
    way to break an Arch box, because a freshly-synced package can link against libraries
    the installed system has not upgraded to yet. Refreshing the index is therefore the
    OS updater's job (``omarchy update`` / ``pacman -Syu``), not an installer's; see
    ``refresh_index`` below.
    """

    def install(self, ctx: Ctx, *pkgs: str) -> None:
        if keep_services():
            # pacman(8), --needed: "Do not reinstall the targets that are already
            # up-to-date": a target that is installed but out of date would be upgraded,
            # so only what is absent is asked for.
            pkgs = tuple(p for p in pkgs if not self.installed(ctx, p))
        if not pkgs:
            return
        # The helper calls `sudo` itself, which a root login may not have, and is found
        # on PATH: a keep-mode (root, runner) install asks pacman directly.
        if not keep_services() and ctx.ex.which(_OMARCHY_ADD):
            # Manages its own elevation (root-aware); wrapping it in sudo would nest.
            result = ctx.ex.run([_OMARCHY_ADD, *pkgs])
            cmd = f"{_OMARCHY_ADD} {' '.join(pkgs)}"
        else:
            result = ctx.ex.run(
                ["pacman", "-S", "--needed", "--noconfirm", *pkgs], sudo=True
            )
            cmd = f"pacman -S --needed --noconfirm {' '.join(pkgs)}"
            if not result.ok:
                err = InstallError("pacman", cmd, result.code)
                # The database is never synced here (see the class): say what a stale
                # one looks like, and whose step the sync is.
                err.args = (
                    f"{err.args[0]}. If pacman reported a 404, this machine's package "
                    "database is older than the mirrors: `sudo pacman -Syu` brings it up "
                    "to date. That upgrades the whole system, so this command never runs "
                    "it; run it yourself when the machine can take it, then run this again",
                )
                raise err
        if not result.ok:
            raise InstallError("pacman", cmd, result.code)

    def installed(self, ctx: Ctx, pkg: str) -> bool:
        return ctx.ex.run(["pacman", "-Q", pkg]).ok

    def add_repo(self, ctx: Ctx, repo: Repo) -> None:
        # Arch third-party software comes from the AUR or a distro-provided repo, not from
        # per-package repo files. A module reaching here has a per-OS Source that simply
        # does not apply to Arch — say so instead of silently doing nothing.
        raise UnsupportedOS(
            "pacman has no per-package repo mechanism; use install_aur() "
            "or an official/OPR package name on the Arch family"
        )

    def install_aur(self, ctx: Ctx, *pkgs: str) -> None:
        """Install AUR packages via an AUR helper (never as root — yay refuses)."""
        if not pkgs:
            return
        if ctx.ex.which(_OMARCHY_AUR_ADD):
            result = ctx.ex.run([_OMARCHY_AUR_ADD, *pkgs])
            cmd = f"{_OMARCHY_AUR_ADD} {' '.join(pkgs)}"
        elif ctx.ex.which("yay"):
            result = ctx.ex.run(["yay", "-S", "--needed", "--noconfirm", *pkgs])
            cmd = f"yay -S --needed --noconfirm {' '.join(pkgs)}"
        elif ctx.ex.which("paru"):
            result = ctx.ex.run(["paru", "-S", "--needed", "--noconfirm", *pkgs])
            cmd = f"paru -S --needed --noconfirm {' '.join(pkgs)}"
        else:
            raise UnsupportedOS(
                "no AUR helper found (looked for omarchy-pkg-aur-add, yay, paru)"
            )
        if not result.ok:
            raise InstallError("aur", cmd, result.code)


#: Every brew call runs with these. Auto-update is replaced by one explicit `brew update`
#: per run (refresh_index); cleanup and hints are noise in an unattended install.
BREW_ENV: dict[str, str] = {
    "HOMEBREW_NO_AUTO_UPDATE": "1",
    "HOMEBREW_NO_INSTALL_CLEANUP": "1",
    "HOMEBREW_NO_ENV_HINTS": "1",
    "NONINTERACTIVE": "1",
}

# brew's messages when a cask's app already exists and cannot be taken over
# (Homebrew 7.0.4, cask/artifact/moved.rb). With --adopt, a hand-installed app whose
# bundle version differs raises the first; the second is the wording without
# --adopt/--force, kept as a fallback should brew's flow change.
_ALREADY_PRESENT = (
    "is different from the one being installed",
    "already an App at",
)

#: sudo's refusals when brew runs a sudo step (``sudo -E -- chmod -R …`` while adopting an
#: app whose files another user owns) with no cached timestamp and no tty for a password.
_SUDO_REFUSED = (
    "a password is required",
    "a terminal is required",
)


def _token(name: str) -> str:
    """The bare formula/cask token of a possibly tap-qualified name (`user/tap/token`)."""
    return name.rsplit("/", 1)[-1]


class Brew:
    """macOS. Formulae and casks via Homebrew — never under sudo (brew refuses root).

    ``brew`` is invoked by name: the executor puts ``/opt/homebrew/bin`` on PATH on
    macOS, so this works before the user's shell has brew's shellenv.
    """

    def _brew(self, ctx: Ctx, *args: str) -> Result:
        return ctx.ex.run(["brew", *args], env=BREW_ENV)

    def install(self, ctx: Ctx, *pkgs: str) -> None:
        if not pkgs:
            return
        res = self._brew(ctx, "install", "--formula", "-y", *pkgs)
        if not res.ok:
            raise InstallError("brew", f"brew install --formula -y {' '.join(pkgs)}", res.code)

    def install_cask(self, ctx: Ctx, *casks: str) -> None:
        """Install casks, adopting an app bundle that is already in place.

        Adopting runs ``sudo chmod -R`` over the bundle when the user cannot fix its
        permissions alone (files owned by another user), which fails in a session without
        sudo. So without sudo (``ctx.no_sudo``) a hand-installed app is left untouched
        before brew is asked (ruling R6), and a sudo failure brew reports anyway is read
        the same way when the bundle exists. With sudo, adoption proceeds.
        """
        if not casks:
            return
        todo = list(casks)
        unmanaged: list[str] = []
        if ctx.no_sudo:
            unmanaged = [c for c in todo if self._hand_installed(ctx, c)]
            todo = [c for c in todo if c not in unmanaged]
        if todo:
            self._install_casks(ctx, todo)
        if unmanaged:
            raise PresentUnmanaged(", ".join(unmanaged))

    def _install_casks(self, ctx: Ctx, casks: list[str]) -> None:
        res = self._brew(ctx, "install", "--cask", "-y", "--adopt", *casks)
        if res.ok:
            return
        output = f"{res.stdout}\n{res.stderr}"
        if any(marker in output for marker in _ALREADY_PRESENT):
            raise PresentUnmanaged(", ".join(casks))
        if any(marker in output for marker in _SUDO_REFUSED):
            if any(self._bundle_present(ctx, c) for c in casks):
                raise PresentUnmanaged(", ".join(casks))
            raise NeedsUser(
                f"brew needs your password to install {', '.join(casks)}",
                "re-run `devboost install` in a terminal (needs your password)",
            )
        raise InstallError("brew", f"brew install --cask -y --adopt {' '.join(casks)}", res.code)

    def cask_app_paths(self, ctx: Ctx, cask: str) -> list[Path]:
        """The app bundles the cask installs (``brew info`` artifacts); [] when unknown."""
        res = self._brew(ctx, "info", "--json=v2", "--cask", cask)
        if not res.ok:
            return []
        try:
            artifacts = json.loads(res.stdout)["casks"][0]["artifacts"]
        except (ValueError, KeyError, IndexError, TypeError):
            return []
        paths: list[Path] = []
        for art in artifacts if isinstance(artifacts, list) else []:
            if not isinstance(art, dict) or "app" not in art:
                continue
            target = art.get("target")
            if isinstance(target, str) and target:
                paths.append(Path(target).expanduser())
                continue
            for entry in art["app"] if isinstance(art["app"], list) else []:
                if isinstance(entry, str) and entry:
                    paths.append(Path("/Applications") / Path(entry).name)
        return paths

    def _bundle_present(self, ctx: Ctx, cask: str) -> bool:
        return any(p.exists() for p in self.cask_app_paths(ctx, cask))

    def _hand_installed(self, ctx: Ctx, cask: str) -> bool:
        """The cask's app is in place but brew does not list the cask as installed."""
        return not self.cask_installed(ctx, cask) and self._bundle_present(ctx, cask)

    # Presence is probed by the bare token; install/upgrade/info/trust keep the
    # tap-qualified name, which is what selects (and auto-taps) the third-party tap.
    # Homebrew 7.0.4 cmd/list.rb keeps a named cask only if Caskroom/<name> exists, and
    # that directory is the token, so `brew list --cask --versions nikitabobko/tap/aerospace`
    # exits 1 even with AeroSpace installed. A formula's rack is Cellar/<token> too, and
    # a qualified formula name fails outright once its tap is gone (Formulary.to_rack).

    def installed(self, ctx: Ctx, pkg: str) -> bool:
        return self._brew(ctx, "list", "--formula", "--versions", _token(pkg)).ok

    def cask_installed(self, ctx: Ctx, cask: str) -> bool:
        return self._brew(ctx, "list", "--cask", "--versions", _token(cask)).ok

    def formula_linked(self, ctx: Ctx, formula: str) -> bool:
        """True when the formula's keg is linked into the brew prefix (``linked_keg``).

        Unknown counts as linked: a failed or unparsable ``brew info`` must not trigger a
        `brew link --overwrite` that was never asked for.
        """
        res = self._brew(ctx, "info", "--json=v2", "--formula", formula)
        if not res.ok:
            return True
        try:
            return json.loads(res.stdout)["formulae"][0].get("linked_keg") is not None
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return True

    def upgrade(self, ctx: Ctx, *pkgs: str) -> None:
        if not pkgs:
            return
        res = self._brew(ctx, "upgrade", "--formula", *pkgs)
        if not res.ok:
            raise InstallError("brew", f"brew upgrade --formula {' '.join(pkgs)}", res.code)

    def upgrade_cask(self, ctx: Ctx, *casks: str) -> None:
        if not casks:
            return
        res = self._brew(ctx, "upgrade", "--cask", *casks)
        if not res.ok:
            raise InstallError("brew", f"brew upgrade --cask {' '.join(casks)}", res.code)

    def cask_auto_updates(self, ctx: Ctx, cask: str) -> bool:
        """True when the cask declares ``auto_updates`` (the app updates itself).

        Any failure (brew exits non-zero, unparsable JSON, no such cask) answers False:
        the caller then runs `brew upgrade --cask`, which at worst re-downloads an app
        that would have updated itself — safer than silently never upgrading it.
        """
        res = self._brew(ctx, "info", "--json=v2", "--cask", cask)
        if not res.ok:
            return False
        try:
            return bool(json.loads(res.stdout)["casks"][0].get("auto_updates"))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return False

    def add_repo(self, ctx: Ctx, repo: Repo) -> None:
        if not isinstance(repo, BrewTap):
            raise TypeError(f"Brew.add_repo expects BrewTap, got {type(repo).__name__}")
        args = ["tap", repo.name, *([repo.url] if repo.url else [])]
        res = self._brew(ctx, *args)
        if not res.ok:
            raise InstallError("brew", f"brew {' '.join(args)}", res.code)


def manager_for(os_info: OsInfo) -> PackageManager:
    if os_info.family == "fedora":
        return Dnf()
    if os_info.family == "debian":
        return Apt()
    if os_info.family == "arch":
        return Pacman()
    if os_info.family == "macos":
        return Brew()
    raise UnsupportedOS(f"no package manager implemented for {os_info.distro!r}")


def _resolve_names(ctx: Ctx, pkgs: tuple[Pkg, ...]) -> list[str]:
    names: list[str] = []
    for p in pkgs:
        if isinstance(p, str):
            names.append(p)
        else:
            name = p.get(ctx.os)
            if name is None:
                raise UnsupportedOS(f"no package name for {ctx.os.distro!r}")
            names.append(name)
    return names


def install(
    ctx: Ctx,
    *pkgs: Pkg,
    source: Source | None = None,
    refresh: bool = False,
) -> None:
    mgr = manager_for(ctx.os)
    created: list[str] = []
    if source is not None:
        repo = source.get(ctx.os)
        if repo is None:
            raise UnsupportedOS(f"no install source for {ctx.os.distro!r}")
        if keep_services() and isinstance(mgr, Apt) and isinstance(repo, AptRepo):
            created = mgr.repo_files_absent(repo)
        mgr.add_repo(ctx, repo)
    names = _resolve_names(ctx, pkgs)
    if created:
        # Keep mode: an install that is refused or fails leaves no source behind.
        try:
            mgr.install(ctx, *names)
        except InstallError:
            ctx.ex.run(["rm", "-f", *created], sudo=True)
            raise
        return
    if refresh and isinstance(mgr, Dnf) and names:
        result = ctx.ex.run(["dnf", "install", "--refresh", "-y", *names], sudo=True)
        if not result.ok:
            raise InstallError("dnf", f"dnf install --refresh -y {' '.join(names)}", result.code)
        return
    mgr.install(ctx, *names)


def installed(ctx: Ctx, pkg: str) -> bool:
    return manager_for(ctx.os).installed(ctx, pkg)


def apt_candidates(ctx: Ctx, *names: str) -> set[str]:
    """Those of *names* this release's archive can install: apt's own answer.

    `apt-cache policy` prints a stanza per name it knows; a real package has a version
    as its `Candidate:`, a virtual one (a name another package provides) has `(none)`,
    and an unknown name prints nothing. Root asks (on the system PATH under an accounts
    bootstrap), in the C locale: the answer decides what root installs.
    """
    res = ctx.ex.run(["apt-cache", "policy", *names], sudo=True, env={"LC_ALL": "C"})
    if not res.ok:
        raise InstallError("apt", f"apt-cache policy {' '.join(names)}", res.code)
    found: set[str] = set()
    current = ""
    for line in res.stdout.splitlines():
        if line and not line[0].isspace() and line.endswith(":"):
            current = line.split(":", 1)[0]  # `name:` or, for another arch, `name:arch:`
        elif line.strip().startswith("Candidate:"):
            if current in names and line.split(":", 1)[1].strip() not in ("", "(none)"):
                found.add(current)
    return found


def install_deb_from_url(ctx: Ctx, url: str) -> None:
    """Install the ``.deb`` at *url* (HTTPS): root downloads it, root installs it.

    Every step is root-run, in a directory root's own ``mktemp -d`` just made (0700), so
    no other user — the account of an accounts bootstrap included — can write or swap
    the file root installs. A download that fails or comes back empty stops before
    ``dpkg``; the directory is removed either way.
    """
    if not url.startswith("https://"):
        raise ValueError(f"not an https URL: {url!r}")
    mk = ctx.ex.run(["mktemp", "-d"], sudo=True)
    tmp = mk.stdout.strip()
    if not mk.ok or not tmp.startswith("/") or tmp == "/" or "\n" in tmp:
        raise InstallError("apt", "mktemp -d", mk.code or 1)
    deb = f"{tmp}/package.deb"
    try:
        for argv in ([*DOWNLOAD, deb, url], ["test", "-s", deb], ["dpkg", "-i", deb]):
            res = ctx.ex.run(argv, sudo=True)
            if not res.ok:
                raise InstallError("apt", " ".join(argv), res.code)
    finally:
        ctx.ex.run(["rm", "-rf", "--", tmp], sudo=True)


def install_aur(ctx: Ctx, *pkgs: str) -> None:
    """Install AUR packages. Arch family only — raises UnsupportedOS elsewhere.

    Kept separate from ``install`` because the AUR is not a repo you add but a build
    service you invoke: it needs a helper, must not run as root, and carries a different
    trust model (unreviewed third-party PKGBUILDs) that a caller should opt into by name.
    """
    mgr = manager_for(ctx.os)
    if not isinstance(mgr, Pacman):
        raise UnsupportedOS(f"the AUR is Arch-only; detected {ctx.os.distro!r}")
    mgr.install_aur(ctx, *pkgs)


def _brew_or_raise(ctx: Ctx, what: str) -> Brew:
    mgr = manager_for(ctx.os)
    if not isinstance(mgr, Brew):
        raise UnsupportedOS(f"{what} is macOS-only; detected {ctx.os.distro!r}")
    return mgr


def install_cask(ctx: Ctx, *casks: str) -> None:
    """Install Homebrew casks (GUI apps). macOS only."""
    _brew_or_raise(ctx, "casks").install_cask(ctx, *casks)


def cask_installed(ctx: Ctx, cask: str) -> bool:
    """True when the cask is installed; always False off macOS (never raises)."""
    if ctx.os.family != "macos":
        return False
    return Brew().cask_installed(ctx, cask)


def formula_linked(ctx: Ctx, formula: str) -> bool:
    """True when the brew formula is linked (always True off macOS; never raises)."""
    if ctx.os.family != "macos":
        return True
    return Brew().formula_linked(ctx, formula)


def upgrade(ctx: Ctx, *pkgs: str) -> None:
    """Upgrade formulae in place (`devboost install --update` on macOS)."""
    _brew_or_raise(ctx, "brew upgrade").upgrade(ctx, *pkgs)


def upgrade_cask(ctx: Ctx, *casks: str) -> None:
    """Upgrade casks in place (`devboost install --update` on macOS)."""
    _brew_or_raise(ctx, "brew upgrade --cask").upgrade_cask(ctx, *casks)


def cask_auto_updates(ctx: Ctx, cask: str) -> bool:
    """True when the cask updates itself; always False off macOS (never raises)."""
    if ctx.os.family != "macos":
        return False
    return Brew().cask_auto_updates(ctx, cask)


BrewServiceVerb = Literal["start", "stop", "restart"]


def brew_services(ctx: Ctx, verb: BrewServiceVerb, formula: str) -> Result:
    """`brew services <verb> <formula>` (macOS). The result is returned, not raised on:
    stopping a service that is not running fails harmlessly, so the caller decides."""
    return _brew_or_raise(ctx, "brew services")._brew(ctx, "services", verb, formula)


def service_running(ctx: Ctx, formula: str) -> bool:
    """True when Homebrew reports the formula's service running.

    Reads ``brew services info --json`` — never a launchd label, which Homebrew 7 renamed
    to ``sh.brew.<formula>`` (spec §0).
    """
    res = _brew_or_raise(ctx, "brew services")._brew(
        ctx, "services", "info", "--json", formula
    )
    if not res.ok:
        return False
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return False
    entries = data if isinstance(data, list) else [data]
    return any(
        isinstance(e, dict) and e.get("name") == formula and e.get("running") is True
        for e in entries
    )


def brew_link(ctx: Ctx, *formulae: str, overwrite: bool = False) -> Result:
    """`brew link [--overwrite] <formulae>` — take a binary name back from a cask."""
    args = ["link", *(["--overwrite"] if overwrite else []), *formulae]
    return _brew_or_raise(ctx, "brew link")._brew(ctx, *args)


def brew_unlink(ctx: Ctx, *formulae: str) -> Result:
    """`brew unlink <formulae>` — free a binary name for a cask that ships its own."""
    return _brew_or_raise(ctx, "brew unlink")._brew(ctx, "unlink", *formulae)


#: Seconds apt waits for a held dpkg/apt lock before giving up (drop-in below).
_APT_LOCK_TIMEOUT = 300
_APT_LOCK_CONF = "/etc/apt/apt.conf.d/99-devboost-lock-timeout"


def refresh_index(ctx: Ctx) -> None:
    """Refresh the package index once before the install loop (best-effort).

    On Debian/Ubuntu a fresh or minimal system can carry a stale/incomplete apt index,
    so installing an otherwise-available package (e.g. ``du-dust`` from universe) fails
    with apt exit 100.  A single ``apt-get update`` up front makes installs robust without
    per-package overhead.  No-op on Fedora (dnf refreshes metadata on demand) and on any
    OS without a package manager.  Failures are logged, never raised: a transient mirror
    error must not abort the run, and a usable cached index may still satisfy installs.

    Also a deliberate no-op on Arch: ``pacman -Sy`` without ``-u`` is a partial upgrade,
    the standard way to break a rolling-release system.  Syncing belongs to the OS updater
    (``omarchy update`` / ``pacman -Syu``), which snapshots first.
    On macOS it is a single best-effort `brew update`.
    """
    if ctx.os.family == "macos":
        # One explicit update per run (auto-update is disabled on every other brew call).
        res = ctx.ex.run(["brew", "update"], env=BREW_ENV)
        if not res.ok:
            log.warn(f"brew update failed (code {res.code}); using the existing index")
        return
    if ctx.os.family != "debian":
        return
    # Make every apt call WAIT up to _APT_LOCK_TIMEOUT for a held dpkg/apt lock (e.g.
    # cloud-init / unattended-upgrades on a fresh VM) instead of failing with exit 100.
    # A drop-in applies globally — including the user's own later `apt`. Best-effort.
    ctx.ex.run(
        ["tee", _APT_LOCK_CONF],
        sudo=True,
        stdin=f'DPkg::Lock::Timeout "{_APT_LOCK_TIMEOUT}";\n',
    )
    result = ctx.ex.run(
        ["apt-get", "update"],
        sudo=True,
        env={"DEBIAN_FRONTEND": "noninteractive"},
    )
    if not result.ok:
        log.warn(f"apt-get update failed (code {result.code}); using the existing index")


#: Set by the first ``refresh_index_once`` of this process (one process is one run).
_index_refreshed = False


def refresh_index_once(ctx: Ctx) -> None:
    """``refresh_index``, unless this run already did it.

    The install command refreshes before its plan and an accounts bootstrap before the
    account's modules; `brain` does both in one run, and one refresh serves both.
    """
    global _index_refreshed
    if not _index_refreshed:
        _index_refreshed = True
        refresh_index(ctx)
