"""The devboost Typer CLI: install / verify / list / term / devtools."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Literal

import typer

from devboost import __version__
from devboost.cli import accounts as _accounts
from devboost.cli import devhygiene as dh
from devboost.cli import docker_cmd as _docker_cmd
from devboost.cli import github_cmd as _github_cmd
from devboost.cli import host as plat
from devboost.cli import lifecycle as lc
from devboost.cli import pass_cmd as _pass
from devboost.cli import revert as _revert
from devboost.cli import secrets_cmd as _secrets_cmd
from devboost.cli.doctor import all_ok, run_checks
from devboost.cli.installer import installer as _installer
from devboost.cli.permissions import permissions as _permissions
from devboost.cli.selection import select_modules
from devboost.core import log, osinfo
from devboost.core.graph import toposort
from devboost.core.osinfo import OsInfo
from devboost.core.plan import PlannedModule, build_plan
from devboost.core.profiles import expand, load_profiles
from devboost.core.registry import load, validate_profiles
from devboost.core.runner import RunResult, module_ctx, run_plan
from devboost.core.settings import settings
from devboost.exec import invoker
from devboost.exec.executor import NoPromptSudoExecutor, RealExecutor
from devboost.exec.primitives import pkg
from devboost.exec.resources import SAFE_CWD, self_argv
from devboost.model import Ctx, Module

app = typer.Typer(help="dev-boost — typed workstation installer", no_args_is_help=True)

ProfilesArg = Annotated[list[str], typer.Argument(help="profiles/modules (default: full)")]
RootOpt = Annotated[Path, typer.Option(help="repo root with profiles.toml + modules")]
DryOpt = Annotated[bool, typer.Option("--dry-run", help="preview without executing")]
ForceOpt = Annotated[
    bool,
    typer.Option(
        "--force", help="reinstall the selected modules (not their dependencies) even if verified"
    ),
]
UpdateOpt = Annotated[
    bool,
    typer.Option(
        "--update",
        help="force-refresh only self-updating tools (CLI tools); mutually exclusive with --force",
    ),
]
AllOpt = Annotated[
    bool,
    typer.Option(
        "--all/--no-all",
        "-a",
        help="install all apps in the tier (default); --no-all opens an interactive picker",
    ),
]
AppOpt = Annotated[
    list[str],
    typer.Option("--app", help="install only this app (repeatable)"),
]


#: Per-distro default install target. `full` is the Fedora/Ubuntu workstation aggregate;
#: an OS that already ships its own desktop, system and multimedia layers gets an
#: aggregate scoped to what dev-boost actually adds there — Omarchy and macOS each
#: get their own, narrower default.
_DEFAULT_PROFILE = {"omarchy": "omarchy", "macos": "macos"}
#: What sudo(8) sets in every command it starts, naming whoever invoked it.
_SUDO_VARS = ("SUDO_USER", "SUDO_UID", "SUDO_GID", "SUDO_COMMAND")


def default_profile(os_info: osinfo.OsInfo | None = None) -> str:
    """The profile `devboost install` uses when the operator names none."""
    info = os_info if os_info is not None else osinfo.detect()
    return _DEFAULT_PROFILE.get(info.distro, "full")


def _resolve(
    tokens: list[str], root: Path
) -> tuple[dict[str, type[Module]], list[str]]:
    modules = load()
    profiles = load_profiles(root / "profiles.toml")
    validate_profiles(modules, set(profiles))
    expanded = expand(tokens or [default_profile()], profiles, modules)
    return modules, expanded


def _order(tokens: list[str], root: Path) -> tuple[list[str], dict[str, type[Module]]]:
    modules, expanded = _resolve(tokens, root)
    return toposort(expanded, modules), modules


def _offline_installable(cls: type[Module]) -> bool:
    """True if a module installs from packages alone, with no network of its own.

    dnf/flatpak modules can be satisfied by a local repo or an already-populated cache;
    everything else (mise, npm, GitHub releases, curl|sh installers) reaches out itself.
    """
    from devboost.modules._pkgmodule import PackageModule
    from devboost.modules.apps import FlatpakApp

    return issubclass(cls, (PackageModule, FlatpakApp))


def _apply_offline_filter(
    plan: list[PlannedModule],
    modules: Mapping[str, type[Module]],
) -> list[PlannedModule]:
    """Replace network-only modules with a needs-network skip; leave already-skipped ones alone."""
    return [
        pm
        if pm.skip_reason is not None or _offline_installable(modules[pm.name])
        else PlannedModule(name=pm.name, skip_reason="needs-network")
        for pm in plan
    ]


def _brew_managed_on_macos(cls: type[Module]) -> bool:
    """True when a module's whole macOS install is one Homebrew formula or cask.

    `brew upgrade` is safe for all of these; custom macOS strategies (the Android SDK,
    Tailscale, …) are provisioning steps and stay out of `--update`, as on Linux. A
    `CaskApp` (`CaskInstall`) is one cask too: it wraps `BrewCask`, so a cask that updates
    itself is skipped, and a forced re-run never re-opens the app (M5-D6).
    """
    from devboost.modules._brew import BrewCask, BrewFormula
    from devboost.modules._cask import CaskInstall
    from devboost.modules._pkgmodule import PackageModule
    from devboost.modules.apps import FlatpakApp

    if issubclass(cls, FlatpakApp):
        return cls.cask is not None
    if issubclass(cls, PackageModule):
        return True
    return isinstance(cls.per_os.macos, (BrewFormula, BrewCask, CaskInstall))


def _apply_update_filter(
    plan: list[PlannedModule],
    modules: Mapping[str, type[Module]],
    os_info: OsInfo | None = None,
) -> list[PlannedModule]:
    """Keep only self-updating modules (single-package/binary tools safe to force-refresh).

    Non-self-updating modules are dropped from the plan entirely — `--update` must not
    install a heavy provisioning module, only refresh the CLI tools. On macOS every module
    that is exactly a Homebrew formula or cask is refreshed too (casks that update
    themselves are skipped by BrewCask).
    """
    on_mac = os_info is not None and os_info.family == "macos"
    return [
        pm
        for pm in plan
        if modules[pm.name].self_updating
        or (on_mac and _brew_managed_on_macos(modules[pm.name]))
    ]


def _needs_sudo(
    plan: list[PlannedModule],
    modules: Mapping[str, type[Module]],
    ctx: Ctx,
    forced: Collection[str] | None = None,
) -> bool:
    """True when a module that will run on macOS needs root (ruling C-R3: ask lazily).

    Only flagged modules (``needs_sudo_on_macos``) are probed, with their read-only
    ``sudo_needed`` presence probe, under the context each will run with (``--force``
    reaches only the ``forced`` names; see ``runner.module_ctx``). A probe that raises
    counts as pending: asking once too often beats a sudo step that fails mid-run with
    "a password is required".
    """
    for pm in plan:
        cls = modules[pm.name]
        if pm.skip_reason is not None or not cls.needs_sudo_on_macos:
            continue
        try:
            if cls().sudo_needed(module_ctx(ctx, pm.name, forced)):
                return True
        except Exception:  # noqa: BLE001 — a probe must never break the run
            return True
    return False


def _added_dependencies(plan: list[PlannedModule], selected: Sequence[str]) -> list[str]:
    """Modules the plan will run that the user did not ask for (their dependencies).

    Read from the final plan (after the ``--update`` filter), not from the dependency
    closure: a dependency only another OS needs (Homebrew under a brew-backed tool on
    Linux) is dropped by build_plan, and one the plan will only skip (``curl`` provided by
    macOS) is not news to the user either.
    """
    chosen = set(selected)
    return [pm.name for pm in plan if pm.name not in chosen and pm.skip_reason is None]


def _run(
    tokens: list[str],
    root: Path,
    dry_run: bool,
    force: bool,
    offline: bool = False,
    *,
    all_: bool = True,
    apps: list[str] | None = None,
    update: bool = False,
) -> list[RunResult]:
    try:
        # Modules act for the user of the run (the docker group, code-server@<user>):
        # with nobody behind SUDO_UID there is no such user, and root is not a stand-in.
        invoker.sudo_invoker()
    except invoker.UnknownInvoker as exc:
        log.error(str(exc))
        raise typer.Exit(1) from exc
    modules, expanded = _resolve(tokens, root)
    selected = select_modules(expanded, modules, all_=all_, apps=apps or [])
    order = toposort(selected, modules)
    ctx = Ctx(os=osinfo.detect(), ex=RealExecutor(), force=force, dry_run=dry_run)
    plan = build_plan(order, modules, ctx.os)
    #: --force reinstalls what the user selected, never the dependencies added for it;
    #: --update force-refreshes every module its filter keeps (None = all).
    forced: Collection[str] | None = set(selected)
    if update:
        plan = _apply_update_filter(plan, modules, ctx.os)
        if not plan:
            log.info("nothing to update in selection")
        ctx = Ctx(os=ctx.os, ex=ctx.ex, force=True, dry_run=dry_run)  # force-refresh the kept tools
        forced = None
    extra = _added_dependencies(plan, selected)
    if extra:
        log.info(f"+{len(extra)} required dependencies added: {', '.join(extra)}")
    if offline:
        plan = _apply_offline_filter(plan, modules)
    sudo = ctx.os.family == "macos" and not dry_run and _needs_sudo(plan, modules, ctx, forced)
    with plat.mac_session(ctx.os, dry_run=dry_run, sudo=sudo) as sudo_held:
        if ctx.os.family == "macos" and not (sudo and sudo_held):
            # No sudo timestamp: either nothing pending needed root, or the password was
            # asked for and not given (no tty in an unattended run). The runner blocks
            # every flagged module whose sudo step is pending, and a sudo step that runs
            # anyway fails fast instead of prompting on a hidden tty (ruling C-R18).
            ctx = replace(ctx, ex=NoPromptSudoExecutor(ctx.ex), no_sudo=True)
        if not offline and not dry_run:
            # Refresh the package index once up front so installs don't fail against a
            # stale index on a fresh box (no network access happens in offline/dry-run
            # modes).
            pkg.refresh_index_once(ctx)
        results = run_plan(plan, modules, ctx, forced=forced)
    if any(r.status == "fail" for r in results):
        raise typer.Exit(code=1)
    return results


def _version(value: bool | None) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


def _maybe_warn_update() -> None:
    """Print a one-line update hint to stderr if a newer release is cached. Never raises."""
    from devboost.core import selfupdate

    new = selfupdate.update_available()
    if new:
        typer.echo(
            f"dev-boost {new} is available (you have {__version__})"
            " — run: devboost self-update",
            err=True,
        )


@app.callback()
def main_callback(
    ctx: typer.Context,
    version: Annotated[
        bool | None, typer.Option("--version", callback=_version, is_eager=True)
    ] = None,
) -> None:
    """dev-boost CLI root."""
    problem = plat.invocation_error(osinfo.detect(), ctx.invoked_subcommand, os.geteuid())
    if problem is not None:
        log.error(problem)
        raise typer.Exit(code=2)
    if ctx.invoked_subcommand not in (None, "self-update"):
        _maybe_warn_update()


@app.command()
def install(
    profiles: ProfilesArg = [],
    root: RootOpt = settings.root,
    dry_run: DryOpt = False,
    force: ForceOpt = False,
    offline: Annotated[
        bool, typer.Option("--offline", help="skip modules that need network")
    ] = False,
    all_: AllOpt = True,
    app: AppOpt = [],
    update: UpdateOpt = False,
) -> None:
    """Install one or more profiles/modules.

    With none named, the default comes from this OS: `macos` on a Mac, `omarchy` on
    Omarchy, `full` everywhere else (`default_profile`).
    """
    if force and update:
        raise typer.BadParameter("--force and --update are mutually exclusive")
    _run(profiles, root, dry_run, force, offline, all_=all_, apps=app, update=update)


@app.command()
def brain(
    root: RootOpt = settings.root,
    ram: Annotated[str, typer.Option("--ram", help="devbrain RAM cap")] = "8G",
    cpu: Annotated[str, typer.Option("--cpu", help="devbrain CPU cap")] = "200%",
    disk: Annotated[str, typer.Option("--disk", help="devbrain disk quota")] = "50G",
    tasks: Annotated[int, typer.Option("--tasks", help="devbrain max processes")] = 4096,
    ssh_key: Annotated[
        list[str], typer.Option("--ssh-key", help="authorized key for devbrain (repeatable)")
    ] = [],  # noqa: B006
    admin: Annotated[
        str,
        typer.Option(
            "--admin",
            help="in a root login: the admin (a login name) the host tools and the "
            "default key are for",
        ),
    ] = "",
    dry_run: DryOpt = False,
    force: ForceOpt = False,
    apply_: Annotated[bool, typer.Option("--apply/--no-apply")] = True,
) -> None:
    """Provision the sandboxed brain: install brain-host tools + the capped devbrain account."""
    from devboost.accounts import bootstrap as bs
    from devboost.accounts import reconcile
    from devboost.cli.accounts import apply_one, load_registry, prune_stale_sudoers
    from devboost.cli.brain import brain_admin, default_ssh_keys, devbrain_user

    if os.geteuid() == 0:
        # Root never does the host step itself: it configures the admin's own account
        # (code-server@<admin>, the Caddyfile, browser-view) and the default key is the
        # admin's. As root all of it would be root's. So the command starts again as
        # the admin (who ran sudo, or --admin in a root login), and that process asks
        # for sudo itself where a step needs root.
        try:
            login = brain_admin(
                admin, managed=load_registry().names(),
                ctx=Ctx(os=osinfo.detect(), ex=RealExecutor()),
            )
        except (invoker.UnknownInvoker, ValueError) as exc:
            log.error(f"brain: {exc}")
            raise typer.Exit(1) from exc
        carried = sorted(k for k in os.environ if k.startswith("DEVBOOST_"))
        argv = ["sudo", f"--user={login}", "-H"]
        argv += [f"--preserve-env={','.join(carried)}"] if carried else []
        # sudo(8) sets these itself in what it starts ("SUDO_USER  Set to the login name
        # of the user who invoked sudo": root, here), so they are dropped after it, by
        # env(1) ("-u name ... remove it"): the admin's process is nobody's sudo run.
        unset = [f for name in _SUDO_VARS for f in ("-u", name)]
        # The new process starts in SAFE_CWD, not in whatever directory sudo was run
        # from; a --root given relative to that directory is passed on absolute.
        moved = [] if root.is_absolute() else ["--root", os.path.abspath(root)]
        os.chdir(SAFE_CWD)
        os.execvp(
            "sudo",
            [*argv, "--", "/usr/bin/env", *unset, *self_argv(), *sys.argv[1:], *moved],
        )
    if admin and admin != invoker.run_user_name():
        # The admin's own process still has `--admin <login>` on its command line.
        log.error(
            f"brain: --admin {admin} is for root to start this as {admin}; you are "
            f"{invoker.run_user_name()}. Run `sudo devboost brain --admin {admin}`"
        )
        raise typer.Exit(1)

    # 1) host-level brain tools, for the admin running this (sudo where a step needs
    # root): mosh, caddy, crossarch-build.
    _run(["brain-host"], root, dry_run, force)

    # 2) the capped, sudo-less devbrain account (bootstraps brain-tools into its home).
    # Root's part runs through sudo; the profile is installed by one root process that
    # drops to devbrain (bootstrap_user, isolated). Nothing is read from devbrain's home.
    users = load_registry()
    stored = users.get("devbrain")
    # No key given on a re-run: the stored keys stay. Replacing them with whatever key
    # this run happens to find could lock the owner out.
    keys = (
        tuple(ssh_key)
        or (stored.ssh_authorized_keys if stored is not None else ())
        or default_ssh_keys(managed=users.names())
    )
    if not keys:
        log.warn(
            "brain: no --ssh-key given and no ~/.ssh/*.pub found — add an authorized key "
            "before you can `mosh devbrain@this-host`"
        )
    user = devbrain_user(
        ssh_keys=keys, ram=ram, cpu=cpu, disk=disk, tasks=tasks,
        # A re-run keeps a disabled devbrain disabled, like `runner` and `accounts edit`.
        enabled=stored.enabled if stored is not None else True,
    )
    ctx = Ctx(os=osinfo.detect(), ex=RealExecutor(), force=force, dry_run=dry_run)
    users["devbrain"] = user
    if not dry_run:
        reconcile.save(ctx, users)
        if apply_:
            prune_stale_sudoers(ctx)  # before devbrain can be given a recycled uid
        if apply_ and not apply_one(
            # devbrain runs agents: its modules run as the account, never in this process.
            ctx, user, bootstrap=lambda c, u: bs.bootstrap_user(c, u, root=root, isolated=True),
            check_sudo=True,
        ):
            raise typer.Exit(1)
    if not user.enabled:
        log.warn(
            "brain: devbrain is disabled and stays disabled (devboost accounts enable devbrain)"
        )
    log.info(
        "review devbrain caps for this box (ram/cpu/disk/tasks) — production headroom "
        "matters: devboost accounts edit devbrain"
    )


@app.command()
def runner(
    root: RootOpt = settings.root,
    name: Annotated[str, typer.Option("--name", help="account name")] = "runner",
    ram: Annotated[
        str, typer.Option("--ram", help="RAM cap, e.g. 8G (default: 60% of this machine's memory)")
    ] = "",
    cpu: Annotated[
        str, typer.Option("--cpu", help="CPU cap, e.g. 300% (default: all cores but one)")
    ] = "",
    disk: Annotated[str, typer.Option("--disk", help="disk quota, e.g. 50G (default: none)")] = "",
    tasks: Annotated[int, typer.Option("--tasks", help="max processes (default: 4096)")] = 0,
    ssh_key: Annotated[
        list[str],
        typer.Option(
            "--ssh-key",
            help="authorized key (repeatable; default for a new account: your "
            "~/.ssh/*.pub; an existing account keeps its keys)",
        ),
    ] = [],  # noqa: B006
    containers: Annotated[
        str,
        typer.Option(
            "--containers",
            help="root-daemon: Docker is installed when the machine has none and the "
            "account joins the docker group (root on this machine in practice); "
            "none: no Docker access. Default: root-daemon for a new account; an "
            "existing account keeps the mode it has, so only typing root-daemon gives "
            "Docker to an account that has none",
        ),
    ] = "",
    privilege: Annotated[
        str,
        typer.Option(
            "--privilege",
            help="sudo tier: none, full, nopasswd or allowlist (default: none for a new "
            "account; an existing account keeps its tier)",
        ),
    ] = "",
    sudo_cmd: Annotated[
        list[str],
        typer.Option("--sudo-cmd", help="with --privilege allowlist: a command (repeatable)"),
    ] = [],  # noqa: B006
    adopt: Annotated[
        bool,
        typer.Option(
            "--adopt",
            help="take over an existing account that dev-boost does not manage: it ends "
            "that account's sessions and jobs and sets its sudo and docker rights to what "
            "you ask for here. It is never for a daily user",
        ),
    ] = False,
    dry_run: DryOpt = False,
    force: ForceOpt = False,
    apply_: Annotated[bool, typer.Option("--apply/--no-apply")] = True,
) -> None:
    """Set this Linux machine up as a runner: what it needs, and a capped account for jobs.

    Installs multi-user Nix, Docker, the BFQ disk scheduler rule and Tailscale where the
    machine has none, then creates a capped, sudo-less account (the `runner` profile) and
    an SSH key of its own for git. Whatever is already on the machine is reported and
    never restarted, reconfigured or upgraded. It ends with what is ready, what is still
    yours to do, and the commands to run on your own machine.

    Run again to change the account: a flag you leave out keeps what the account
    already has (its caps, keys, sudo tier and containers mode), so a re-run never
    raises a cap or widens a right you did not type. It never signs in for you, to an
    agent CLI or anywhere else.
    """
    from devboost.accounts import bootstrap as bs
    from devboost.cli import runner as rn

    rn.provision(
        name=name, ram=ram, cpu=cpu, disk=disk, tasks=tasks, ssh_keys=tuple(ssh_key),
        containers=containers, privilege=privilege, sudo_commands=tuple(sudo_cmd),
        adopt=adopt, dry_run=dry_run, force=force, apply=apply_, root=root,
        # What the bootstrap installs on this OS: its own plan, without what it skips.
        module_order=lambda: [
            pm.name
            for pm in bs.isolated_plan([rn.PROFILE], root, osinfo.detect())[1]
            if pm.skip_reason is None
        ],
    )


@app.command(name="list")
def list_(
    profiles: ProfilesArg = [],
    root: RootOpt = settings.root,
    json_out: Annotated[
        bool, typer.Option("--json", help="machine-readable rows (name/category/…)")
    ] = False,
    status: Annotated[
        bool, typer.Option("--status", help="with --json, also run each module's verify()")
    ] = False,
) -> None:
    """Print the resolved install order (or `--json` rows for a UI to consume)."""
    order, modules = _order(profiles, root)
    if not json_out:
        for name in order:
            typer.echo(name)
        return

    # The plan, so a UI shows exactly what `install` would do on THIS host — wrong-OS
    # modules are absent and platform-provided ones carry their skip reason.
    os_info = osinfo.detect()
    plan = build_plan(order, modules, os_info)
    ctx = Ctx(os=os_info, ex=RealExecutor()) if status else None
    rows: list[dict[str, object]] = []
    for pm in plan:
        cls = modules[pm.name]
        installed: bool | None = None
        if ctx is not None and pm.skip_reason is None:
            # One process for the whole catalog: a UI that shelled out per module would
            # pay the interpreter start-up cost ~100 times over.
            try:
                installed = cls().verify(ctx)
            except Exception:  # noqa: BLE001 — a probe must never break the listing
                installed = None
        rows.append(
            {
                "name": pm.name,
                "category": cls.category,
                "description": cls.description,
                "profiles": list(cls.profiles),
                "gui": cls.gui,
                "skip_reason": pm.skip_reason,
                "installed": installed,
            }
        )
    typer.echo(json.dumps(rows, indent=2))


@app.command()
def verify(profiles: ProfilesArg = [], root: RootOpt = settings.root) -> None:
    """Report which modules are installed."""
    order, modules = _order(profiles, root)
    os_info = osinfo.detect()
    # Verify what `install` would actually run — i.e. the PLAN, not the raw profile
    # expansion. Without this, a module scoped to another OS (rpmfusion on Arch,
    # ffmpeg-ubuntu on Fedora) or one the platform provides is reported "missing", so
    # `devboost verify` can never go green on a correctly provisioned non-Fedora box.
    plan = build_plan(order, modules, os_info)
    ctx = Ctx(os=os_info, ex=RealExecutor())
    failed = False
    for pm in plan:
        if pm.skip_reason is not None:
            log.skip(f"{pm.name} ({pm.skip_reason})")
            continue
        if modules[pm.name]().verify(ctx):
            log.ok(f"{pm.name}: installed")
        else:
            log.error(f"{pm.name}: missing")
            failed = True
    if failed:
        raise typer.Exit(code=1)


@app.command()
def doctor(
    root: RootOpt = settings.root,
    gpu: Annotated[bool, typer.Option("--gpu", help="NVIDIA-stack diagnostics")] = False,
) -> None:
    """Environment preflight."""
    if gpu:
        from devboost.exec.primitives import gpu as gpu_prim

        gpus = gpu_prim.detect(_ctx())
        vendors = [n for n, on in
                   (("intel", gpus.intel), ("amd", gpus.amd), ("nvidia", gpus.nvidia)) if on]
        log.ok(f"doctor --gpu: detected {', '.join(vendors) or 'no recognized GPU'}")
        if gpus.nvidia:
            ctx = _ctx()
            for chk, ok in (("akmod-nvidia", ctx.ex.run(["rpm", "-q", "akmod-nvidia"]).ok),
                            ("nvidia-ctk", ctx.ex.which("nvidia-ctk"))):
                (log.ok if ok else log.warn)(f"  {chk}: {'present' if ok else 'missing'}")
        return
    ctx = Ctx(os=osinfo.detect(), ex=RealExecutor())
    checks = run_checks(ctx, root)
    for c in checks:
        (log.ok if c.ok else log.error)(f"{c.name}: {c.detail or ('ok' if c.ok else 'missing')}")
    if not all_ok(checks):
        raise typer.Exit(code=1)


@app.command(name="term")
def term(
    root: RootOpt = settings.root,
    dry_run: DryOpt = False,
    force: ForceOpt = False,
    all_: AllOpt = True,
    app: AppOpt = [],
) -> None:
    """Install the terminal tier (--no-all to pick interactively, --app NAME for one)."""
    _run(["terminal"], root, dry_run, force, all_=all_, apps=app)


@app.command()
def devtools(
    root: RootOpt = settings.root,
    dry_run: DryOpt = False,
    force: ForceOpt = False,
    all_: AllOpt = True,
    app: AppOpt = [],
) -> None:
    """Install the devtools tier."""
    _run(["devtools"], root, dry_run, force, all_=all_, apps=app)


@app.command()
def server(
    root: RootOpt = settings.root,
    dry_run: DryOpt = False,
    force: ForceOpt = False,
    all_: AllOpt = True,
    app: AppOpt = [],
) -> None:
    """Install the server tier (headless-VPS hardening + ops; Ubuntu/Debian)."""
    _run(["server"], root, dry_run, force, all_=all_, apps=app)


def _ctx() -> Ctx:
    return Ctx(os=osinfo.detect(), ex=RealExecutor())


@app.command()
def add(name: str, root: RootOpt = settings.root) -> None:
    """Scaffold a new typed module file."""
    path = lc.scaffold_module(root / "engine" / "src" / "devboost" / "modules", name)
    log.ok(f"created {path}")


@app.command()
def export(root: RootOpt = settings.root) -> None:
    """Snapshot the actual installed state."""
    out = lc.export_snapshot(_ctx(), root / "workstation-config" / "exports")
    typer.echo(str(out))


@app.command()
def diff(profiles: ProfilesArg = [], root: RootOpt = settings.root) -> None:
    """Report declared-vs-actual drift (exit != 0 on drift)."""
    drift = lc.diff_drift(_ctx(), profiles, root)
    for name in drift:
        log.warn(f"drift: {name} not installed")
    if drift:
        raise typer.Exit(code=1)


@app.command()
def update(root: RootOpt = settings.root) -> None:
    """Regenerate the deterministic devboost.lock (no commit).

    This only rewrites devboost.lock — it installs nothing. To upgrade installed
    software, use `devboost install --update` (CLI tools) or `devboost self-update`
    (the engine binary).
    """
    log.ok(f"wrote {lc.write_lock(root)}")


@app.command(name="self-update")
def self_update(
    root: RootOpt = settings.root,
    check: Annotated[
        bool, typer.Option("--check", help="print current vs latest without installing")
    ] = False,
) -> None:
    """Update dev-boost to the latest release (or git-pull from source)."""
    from devboost.core import selfupdate

    if check:
        latest = selfupdate.latest_version()
        if latest is None:
            typer.echo("could not determine latest version (offline?)", err=True)
            raise typer.Exit(code=1)
        if selfupdate.version_tuple(latest) > selfupdate.version_tuple(__version__):
            typer.echo(f"update available: {__version__} → {latest}")
        else:
            typer.echo(f"up to date: {__version__}")
        return

    if selfupdate.is_frozen():
        latest = selfupdate.latest_version()
        if latest == __version__:
            typer.echo(f"already on the latest version ({__version__})")
            return
        try:
            old, new = selfupdate.update_frozen()
        # OSError: e.g. a root-owned install dir or a full disk; UnicodeDecodeError: a
        # garbled checksums.txt. Reported without a traceback. The old binary survives any
        # failure up to its own (atomic) replacement; on Linux a failure replacing the Ventoy
        # archive afterwards leaves the new binary beside the old archive (see update_frozen).
        except (RuntimeError, OSError, UnicodeDecodeError) as exc:
            typer.echo(f"self-update failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(f"updated {old} → {new}")
    else:
        if not lc.self_update(_ctx(), root):
            raise typer.Exit(code=1)


@app.command()
def dev(action: Annotated[str, typer.Argument(help="status | gc | down")]) -> None:
    """Dev-environment resource hygiene."""
    valid: tuple[Literal["status", "gc", "down"], ...] = ("status", "gc", "down")
    if action not in valid:
        log.error("usage: devboost dev <status|gc|down>")
        raise typer.Exit(code=1)
    ctx = _ctx()
    if action == "status":
        typer.echo(dh.status(ctx))
    elif action == "gc":
        log.ok(f"gc: removed {dh.gc(ctx)} orphaned container(s)")
    else:
        log.ok(f"down: stopped {dh.down(ctx)} container(s)")


app.command(name="installer")(_installer)
app.command(name="permissions")(_permissions)
app.add_typer(_accounts.app, name="accounts")
app.add_typer(_pass.app, name="pass")
app.add_typer(_secrets_cmd.app, name="secrets")
app.add_typer(_revert.app, name="revert")
app.add_typer(_docker_cmd.app, name="docker")
app.add_typer(_github_cmd.app, name="github")


def main() -> None:
    try:
        app()
    except invoker.UnknownInvoker as exc:
        # Any command that asks who the run is for (a module's verify, the admin's
        # home) with nobody behind SUDO_UID: one line, wherever it was asked.
        log.error(str(exc))
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
