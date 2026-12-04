"""The stable contract: Ctx, Installer, Module, and the typed install-source value objects.

The engine only ever calls Module.verify(ctx)/install(ctx) + reads class metadata. Everything
else (primitives, per-OS strategies) is how a module implements those two methods.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Literal, NoReturn, Protocol, runtime_checkable

from devboost.core.osinfo import OsInfo, OsMap
from devboost.exec.executor import Executor


@dataclass(frozen=True)
class Ctx:
    """Injected context carried into every install/verify/primitive call."""

    os: OsInfo
    ex: Executor
    force: bool = False
    dry_run: bool = False
    #: True while the modules run for a managed account (``accounts/bootstrap.py``), not
    #: for the person at the keyboard: what the account's own programs print is then
    #: untrusted, and nothing of the account's goes into a system-wide file.
    account_bootstrap: bool = False
    #: True on a macOS run whose session holds no sudo timestamp (the password was not
    #: asked for, or was not given). A ``needs_sudo_on_macos`` module whose sudo step is
    #: still pending is then reported ``blocked`` and never attempted (runner._run_one).
    no_sudo: bool = False


@runtime_checkable
class Installer(Protocol):
    def install(self, ctx: Ctx) -> None: ...
    def verify(self, ctx: Ctx) -> bool: ...


# --- typed third-party install sources (layer-3 OS divergence) ---------------------------


@dataclass(frozen=True)
class DnfRepo:
    name: str
    baseurl: str
    gpgcheck: bool = True
    gpgkey: str | None = None


@dataclass(frozen=True)
class AptRepo:  # seam — not implemented for the Fedora-only delivery
    list_line: str
    key_url: str


@dataclass(frozen=True)
class BrewTap:
    """A Homebrew tap (third-party formula/cask repository), e.g. ``ddev/ddev``."""

    name: str
    url: str | None = None


@dataclass(frozen=True)
class Script:
    url: str


#: System Settings → Privacy & Security anchor ids. ListenEvent = "Input Monitoring",
#: ScreenCapture = "Screen Recording".
TccService = Literal["Accessibility", "ListenEvent", "Microphone", "ScreenCapture"]


@dataclass(frozen=True)
class TccGrant:
    """A macOS privacy permission an app needs; only the user can grant it."""

    service: TccService
    app: str


Source = OsMap[DnfRepo | AptRepo | BrewTap | Script]


class Module:
    """Base class for an installable unit. A Module IS an Installer."""

    name: ClassVar[str]
    category: ClassVar[str] = ""
    description: ClassVar[str] = ""
    requires: ClassVar[tuple[type[Module], ...]] = ()
    #: Ordering-only dependencies: when a target is ALSO in the plan, this module runs
    #: after it. Unlike `requires`, a target is never pulled into the plan, and its
    #: failure or `blocked` state never blocks this module — use it for soft inputs the
    #: module degrades without (e.g. secrets read from `pass` while this device awaits
    #: approval).
    after: ClassVar[tuple[type[Module], ...]] = ()
    profiles: ClassVar[tuple[str, ...]] = ()
    #: Environment variables this module reads when it installs. An isolated account
    #: bootstrap builds the account's environment from scratch and carries, from the
    #: admin's, only the names declared by the modules of its own plan: a module that
    #: reads a variable not listed here does not see it there.
    env_names: ClassVar[tuple[str, ...]] = ()
    self_updating: ClassVar[bool] = False
    families: ClassVar[tuple[str, ...]] = ()
    #: Distro ids / families whose base platform ALREADY provides this concern, so
    #: dev-boost must not install it there. Unlike `families` (which scopes a module to
    #: the OSes it *can* run on, and drops it elsewhere), this keeps the module in the
    #: plan and reports a `provided-by-<distro>` skip — the constitution requires that a
    #: module which does nothing says why. Omarchy, for instance, packages herdr and ships
    #: its own terminal and fonts; reinstalling ours would downgrade or fight the platform.
    provided_by: ClassVar[tuple[str, ...]] = ()
    #: macOS privacy permissions this module's app needs (scripts cannot grant them;
    #: the runner reports them as `blocked` with a one-click fix until confirmed).
    tcc: ClassVar[tuple[TccGrant, ...]] = ()
    #: True when a custom-install module is verified to work unchanged on macOS (no
    #: per_os.macos needed). Read by the macOS catalog contract test.
    portable: ClassVar[bool] = False
    #: True when this module's macOS install runs sudo (or a script that needs a cached
    #: sudo timestamp). A macOS run asks for the password up front only when such a
    #: module is pending; otherwise it never prompts.
    needs_sudo_on_macos: ClassVar[bool] = False
    gui: ClassVar[bool] = False
    per_os: ClassVar[OsMap[Installer]] = OsMap()

    @classmethod
    def supported_on(cls, os_info: OsInfo) -> bool:
        """False when this module must not run on *os_info* (e.g. too old a macOS).

        The plan reports a False here as ``unsupported-os`` — a clean, explained skip —
        rather than letting install fail on a version the app does not support (spec §0).
        """
        return True

    def os_strategy(self, ctx: Ctx) -> Installer | None:
        """The ``per_os`` strategy declared for the running OS, or None.

        A module whose own install()/verify() implement its Linux path calls this first,
        so a declared entry such as ``per_os = OsMap(macos=BrewFormula("x"))`` still
        decides on that OS::

            def install(self, ctx: Ctx) -> None:
                if (s := self.os_strategy(ctx)) is not None:
                    s.install(ctx)
                    return
                ...  # the Linux path
        """
        return self.per_os.get(ctx.os)

    def _strategy(self, ctx: Ctx) -> Installer:
        return self.os_strategy(ctx) or self

    def _require_override(self, what: str) -> NoReturn:
        raise NotImplementedError(
            f"{type(self).__name__} must override {what}() or declare per_os"
        )

    def verify(self, ctx: Ctx) -> bool:
        strat = self._strategy(ctx)
        if strat is self:
            self._require_override("verify")
        return strat.verify(ctx)

    def sudo_needed(self, ctx: Ctx) -> bool:
        """Whether this run's install would need root on macOS (read-only probe).

        Read by the macOS sudo pre-check, only for modules flagged ``needs_sudo_on_macos``.
        The default is conservative: anything not installed, and anything forced, counts.
        A module whose sudo step depends on less than its whole ``verify`` (Homebrew
        present with analytics still on needs no root) overrides this with a presence
        probe, so a re-run does not ask for a password it will never use.
        """
        return ctx.force or not self.verify(ctx)

    def install(self, ctx: Ctx) -> None:
        strat = self._strategy(ctx)
        if strat is self:
            self._require_override("install")
        strat.install(ctx)

    def host_setup(self, ctx: Ctx) -> None:
        """Root's part of this module in an isolated account bootstrap. Default: none.

        There the module phase runs in a process that has become the account and cannot
        ask for root (``accounts/bootstrap.py``); a ``sudo=True`` command in it raises
        ``HostStepRequired``. A module whose install has a root step moves that step
        here, and makes install() not ask for it once it is done. The root parent calls
        this before the account's process starts, for every module the plan will run.

        *ctx* is root's own: ``ctx.ex`` runs every command as root on the system PATH.
        It runs with root's HOME, so it must use constants and root-owned files only:
        never the account's name or home, nor anything read from them. Never called on
        a self-run (``devboost install``), so install() still has to cover that case.
        """
