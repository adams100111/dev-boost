"""dev-stacks profiles — python, web, laravel, dotnet, data, devops, react-native."""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from devboost.core import log
from devboost.core.errors import InstallError
from devboost.core.osinfo import OsMap
from devboost.core.registry import register
from devboost.exec import userpaths
from devboost.exec.primitives import config, mise, pkg, remote_script
from devboost.exec.resources import resource_path
from devboost.model import Ctx, Module
from devboost.modules import _zed
from devboost.modules._brew import BrewCask, BrewFormula
from devboost.modules._lsp import LspModule, all_pins
from devboost.modules._playwright_mcp import PLAYWRIGHT_MCP_PKG
from devboost.modules.base import Chezmoi  # noqa: F401 — keeps base import side effects predictable
from devboost.modules.ddev import Ddev
from devboost.modules.docker import Docker
from devboost.modules.editors import Fresh
from devboost.modules.macos import Homebrew
from devboost.modules.mise import Mise

_UV_VERSION = "0.11.23"


def _home() -> Path:
    return Path(os.environ["HOME"])


# --- python ------------------------------------------------------------------------------


@register
class Uv(Module):
    name = "uv"
    category = "python"
    description = "uv — fast Python package/project manager."
    profiles = ("python",)
    requires = (Homebrew,)
    per_os = OsMap(macos=BrewFormula("uv"))

    def verify(self, ctx: Ctx) -> bool:
        if (s := self.os_strategy(ctx)) is not None:
            return s.verify(ctx)
        return ctx.ex.which("uv")

    def install(self, ctx: Ctx) -> None:
        if (s := self.os_strategy(ctx)) is not None:
            s.install(ctx)
            return
        if ctx.os.family == "arch":
            # uv is a first-class Arch package; prefer it over the curl|sh escape hatch so
            # pacman owns the file and `omarchy update` keeps it current.
            pkg.install(ctx, "uv")
            return
        ctx.ex.run(["sh", "-c", f"curl -LsSf https://astral.sh/uv/{_UV_VERSION}/install.sh | sh"])


@register
class PythonLsp(LspModule):
    name = "python-lsp"
    description = "basedpyright + ruff for Python (fresh)."
    requires = (Fresh, Mise, Uv)
    profiles = ("python",)
    servers_file = "python-lsp.tsv"


# --- web ---------------------------------------------------------------------------------


@register
class WebRuntimes(Module):
    name = "web-runtimes"
    category = "web"
    description = "node/pnpm/bun via mise."
    requires = (Mise,)
    profiles = ("web",)
    portable: ClassVar[bool] = True  # mise; node/pnpm/bun ship darwin-arm64
    _SPECS = ("node@22", "pnpm@11.8.0", "bun@1.3.14")

    def verify(self, ctx: Ctx) -> bool:
        return all(ctx.ex.which(c) for c in ("node", "pnpm", "bun"))

    def install(self, ctx: Ctx) -> None:
        ctx.ex.run(["mise", "use", "-g", *self._SPECS])


# Chromium's shared-library deps on Fedora (Playwright's install-deps is apt-only). All resolve
# on Fedora 44; installed best-effort so a future rename degrades to a warn, never an error.
_CHROMIUM_FEDORA_LIBS = (
    "alsa-lib", "atk", "at-spi2-atk", "at-spi2-core", "cairo", "cups-libs", "dbus-libs",
    "expat", "glib2", "gtk3", "libX11", "libXcomposite", "libXdamage", "libXext", "libXfixes",
    "libXrandr", "libdrm", "libxcb", "libxkbcommon", "mesa-libgbm", "nspr", "nss", "pango",
)


# Chromium's libraries on the Arch family, by Arch's own package names: each is in the
# `depends` of Arch's `chromium` package (archlinux.org/packages/extra/x86_64/chromium)
# and provides the library Playwright's Debian table asks for (libasound.so.2 is
# alsa-lib, libatk/libatk-bridge/libatspi are at-spi2-core, libgbm is mesa, …).
_CHROMIUM_ARCH_LIBS = (
    "alsa-lib", "at-spi2-core", "cairo", "dbus", "glib2", "libcups", "libdrm", "libx11",
    "libxcb", "libxcomposite", "libxdamage", "libxext", "libxfixes", "libxkbcommon",
    "libxrandr", "mesa", "nspr", "nss", "pango",
)

# What `playwright install-deps chromium` installs on the Debian family: the `chromium`
# and `tools` groups (the command always adds `tools`) of Playwright's own table,
# playwright-core src/server/registry/nativeDeps.ts, for ubuntu22.04, ubuntu24.04,
# ubuntu26.04, debian12 and debian13 (x64 and arm64 share one list), read at
# playwright-core 1.66.0-alpha-2026-11-18. Root installs a name only if it is here.
_CHROMIUM_DEBS = frozenset({
    # chromium
    "libasound2", "libatk-bridge2.0-0", "libatk1.0-0", "libatspi2.0-0", "libcairo2",
    "libcups2", "libdbus-1-3", "libdrm2", "libgbm1", "libglib2.0-0", "libnspr4", "libnss3",
    "libpango-1.0-0", "libwayland-client0", "libx11-6", "libxcb1", "libxcomposite1",
    "libxdamage1", "libxext6", "libxfixes3", "libxkbcommon0", "libxrandr2",
    # chromium, as renamed by the 64-bit time_t transition (ubuntu24.04+, debian13)
    "libasound2t64", "libatk-bridge2.0-0t64", "libatk1.0-0t64", "libatspi2.0-0t64",
    "libcups2t64", "libglib2.0-0t64",
    # tools
    "xvfb", "fonts-noto-color-emoji", "fonts-unifont", "libfontconfig1", "libfreetype6",
    "xfonts-cyrillic", "xfonts-scalable", "fonts-liberation", "fonts-ipafont-gothic",
    "fonts-wqy-zenhei", "fonts-tlwg-loma-otf", "fonts-freefont-ttf",
})

#: The libraries of the table that have two names: before the rename -> after it. A
#: release's archive has one of the two as a real package, never both.
_T64_RENAMES = {name[:-3]: name for name in _CHROMIUM_DEBS if name.endswith("t64")}


def _named_for_this_release(ctx: Ctx, names: list[str]) -> list[str]:
    """*names* with each renamed library once, under the name this release's apt has.

    The dry-run may print either name of a library, or both; asking apt for a name the
    release does not have fails the whole install. Which one exists is apt's answer,
    asked by root (`pkg.apt_candidates`), not what the account's program printed. A
    library apt has under neither name fails the step: that is an empty or broken
    package index, not a release.
    """
    def base(name: str) -> str:
        return name[:-3] if name.endswith("t64") and name[:-3] in _T64_RENAMES else name

    renamed = sorted({base(n) for n in names} & _T64_RENAMES.keys())
    if not renamed:
        return names
    has = pkg.apt_candidates(ctx, *(n for b in renamed for n in (b, _T64_RENAMES[b])))
    chosen: dict[str, str] = {}
    for b in renamed:
        if _T64_RENAMES[b] in has:
            chosen[b] = _T64_RENAMES[b]
        elif b in has:
            chosen[b] = b
        else:
            raise InstallError(
                "playwright", f"apt-cache policy {b} {_T64_RENAMES[b]} (apt has neither)", 1
            )
    return list(dict.fromkeys(chosen.get(base(n), n) for n in names))


#: Asks Playwright which of Chromium's system packages are missing. It simulates the
#: install (`apt-get install -s`), so it needs no root and changes nothing.
_PLAYWRIGHT_DEPS_DRY_RUN = ("npx", "--yes", "playwright", "install-deps", "--dry-run", "chromium")
# The two strings below are the two `console.log` lines of `reportMissingDependenciesLinux`
# in playwright-core src/server/registry/dependencies.ts (what `installDependenciesLinux`
# calls for --dry-run): "All system dependencies are installed." with exit 0, or
# "Missing system dependencies (N):" followed by N names, two spaces each, with exit 1.
# The names are every `Inst <package>` line of the simulated install, so they include
# packages apt would pull in as dependencies, not only the names of the table.
_DEPS_NONE_MISSING = "All system dependencies are installed."
#: The count has four digits at most: a real answer lists a few hundred packages.
_DEPS_MISSING_HEADER = re.compile(r"Missing system dependencies \((\d{1,4})\):")
#: A Debian package name (Policy §5.6.1): lower-case letters, digits, `+`, `-`, `.`; at
#: least two characters; starts with a letter or digit — so never an option or a path.
#: Policy sets no length; no package in the archive comes near 100 characters.
_DEB_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]{1,99}")
#: Bounds on the dry-run, which is the account's own program under a bootstrap: how long
#: it may run (it starts npx and simulates an apt install), and how much it may print (a
#: full answer is a few kilobytes).
_DEPS_DRY_RUN_TIMEOUT = 300.0
_DEPS_MAX_OUTPUT = 64 * 1024
#: How many skipped names the warning spells out; the rest are counted.
_DEPS_WARN_NAMES = 3


def _missing_chromium_debs(ctx: Ctx) -> list[str]:
    """The packages of Playwright's table that Chromium still needs, as Playwright reports.

    The dry-run runs unprivileged, as whoever the module runs for — in an accounts
    bootstrap, the account, with its own `npx`. So what it prints only *selects* from
    `_CHROMIUM_DEBS`: a name outside that list is skipped with a warning and never
    reaches the package manager (apt installs real dependencies of the listed libraries
    itself). The answer is still read strictly: anything that is not exactly one of the
    two documented answers, any line that is not a package name, an answer that takes
    too long or is larger than any real one — each fails the step with `InstallError`.
    """
    res = ctx.ex.run(list(_PLAYWRIGHT_DEPS_DRY_RUN), timeout=_DEPS_DRY_RUN_TIMEOUT)
    command = " ".join(_PLAYWRIGHT_DEPS_DRY_RUN)

    def refuse(why: str) -> InstallError:
        return InstallError("playwright", f"{command} ({why})", res.code)

    if len(res.stdout) > _DEPS_MAX_OUTPUT:
        raise refuse(f"it printed {len(res.stdout)} characters, more than any real answer")
    lines = [ln.rstrip() for ln in res.stdout.splitlines() if ln.strip()]
    if res.code == 0 and _DEPS_NONE_MISSING in lines:
        return []
    start = next((i for i, ln in enumerate(lines) if _DEPS_MISSING_HEADER.fullmatch(ln)), None)
    if res.code != 1 or start is None:
        raise refuse("it did not print a list of missing packages")
    listed = lines[start + 1:]
    names = [ln[2:] for ln in listed if ln.startswith("  ")]
    bad = [ln for ln in listed if not (ln.startswith("  ") and _DEB_PACKAGE.fullmatch(ln[2:]))]
    if bad:
        raise refuse(f"not a package name: {bad[0]!r}")
    counted = _DEPS_MISSING_HEADER.fullmatch(lines[start])
    if not names or counted is None or int(counted.group(1)) != len(names):
        raise refuse("the list does not match its own count")
    skipped = [n for n in names if n not in _CHROMIUM_DEBS]
    if skipped:
        shown = ", ".join(skipped[:_DEPS_WARN_NAMES])
        more = len(skipped) - _DEPS_WARN_NAMES
        log.warn(
            f"playwright: not installing {len(skipped)} name(s) ({shown}"
            f"{f' and {more} more' if more > 0 else ''}) — not in Playwright's list of "
            "Chromium's system packages (apt installs real dependencies itself)"
        )
    return _named_for_this_release(ctx, [n for n in names if n in _CHROMIUM_DEBS])


@register
class Playwright(Module):
    name = "playwright"
    category = "web"
    description = "Playwright browsers + MCP — headless-shell on servers, full Chromium on GUI."
    requires = (WebRuntimes,)
    profiles = ("web",)  # semantic home; installed via the `devtools` aggregate in profiles.toml
    # npm + Playwright's own browser downloads; macOS needs no system libs.
    portable: ClassVar[bool] = True

    def _marker(self) -> Path:
        return Path(os.environ["HOME"]) / ".cache" / "ms-playwright" / ".devboost"

    def verify(self, ctx: Ctx) -> bool:
        return self._marker().exists()

    def install(self, ctx: Ctx) -> None:
        # Native aarch64 Chromium ships with Playwright (Puppeteer has none) — so this
        # works unchanged on the Ampere VPS.
        ctx.ex.run(["npm", "install", "-g", "playwright", PLAYWRIGHT_MCP_PKG])
        # Browser OS libs: Playwright's dep installer is apt-only. On Debian/Ubuntu ask it
        # what is missing and install that; on Arch and Fedora install the distro's own
        # packages (or run tests in a container).
        if ctx.os.family == "debian":
            # Root never runs `npx`: it is a user-level program (mise's, or a managed
            # account's own), and `install-deps` without --dry-run would run it as root.
            # The unprivileged dry-run names the packages; root installs them with apt.
            try:
                debs = _missing_chromium_debs(ctx)
            except InstallError as exc:
                # For a managed account the answer is the account's own program's and
                # is read strictly: anything unexpected stops the step. On a
                # workstation it is the user's own npx; an answer that cannot be read
                # costs only the system libraries, so say so and go on, as before.
                if ctx.account_bootstrap:
                    raise
                log.warn(
                    f"playwright: could not work out Chromium's system packages ({exc}) "
                    "— continuing without them; headed Chromium may need them"
                )
                debs = []
            pkg.install(ctx, *debs)
        elif ctx.os.family == "arch":
            pkg.install(ctx, *_CHROMIUM_ARCH_LIBS)
        # macOS: Chromium bundles its own frameworks — no system libraries to add.
        elif ctx.os.family != "macos":
            # Fedora: Playwright's install-deps is apt-only, so install Chromium's system libs
            # via dnf ourselves. Best-effort — a lib renamed on some future Fedora must NOT fail
            # the module (browsers still install; degrade with a warn, never error). dnf5 rejects
            # --skip-unavailable, so we just don't raise on a non-zero transaction.
            res = ctx.ex.run(["dnf", "install", "-y", *_CHROMIUM_FEDORA_LIBS], sudo=True)
            if not res.ok:
                log.warn(
                    "playwright: some Chromium system libs didn't install via dnf — headed "
                    "Chromium may need them; run tests in a container if it misbehaves"
                )
        # Headless box (VPS) → the small headless-shell for the agent screenshot loop.
        # GUI box (laptop) → the FULL Chromium too, so you can run tests --headed and
        # watch them against the VPS app over Tailscale. Same module, both modes.
        browsers = ["chromium-headless-shell"]
        if not ctx.os.headless:
            browsers = ["chromium", "chromium-headless-shell"]
        ctx.ex.run(["npx", "--yes", "playwright", "install", *browsers])
        # Wire the Playwright MCP into Claude Code so the agent can drive/screenshot pages.
        if ctx.ex.which("claude"):
            # `--browser chromium` is REQUIRED on arm64/headless: @playwright/mcp defaults to
            # the Google Chrome channel, which has no ARM64 Linux build, so the MCP fails to
            # launch a browser on the brain. Chromium (Playwright's own build, installed above)
            # works on every arch. `--` separates the MCP command from `claude mcp add`'s flags.
            ctx.ex.run(
                ["claude", "mcp", "add", "playwright", "--",
                 "npx", PLAYWRIGHT_MCP_PKG, "--browser", "chromium"]
            )
        m = self._marker()
        m.parent.mkdir(parents=True, exist_ok=True)
        m.write_text("ok\n", encoding="utf-8")


@register
class WebLsp(LspModule):
    name = "web-lsp"
    description = "ts/eslint/tailwind/prettier servers (fresh)."
    requires = (Fresh, Mise, WebRuntimes)
    profiles = ("web",)
    servers_file = "web-lsp.tsv"


# --- laravel -----------------------------------------------------------------------------


@register
class LaravelLsp(LspModule):
    name = "laravel-lsp"
    description = "intelephense for Laravel/PHP (fresh)."
    requires = (Fresh, Mise, Ddev)
    profiles = ("laravel",)
    servers_file = "laravel-lsp.tsv"


# --- dotnet ------------------------------------------------------------------------------

# Microsoft's official script host (dot.net/v1/dotnet-install.sh 301s here); pinning the
# final URL saves a redirect hop.
_DOTNET_INSTALL = "https://builds.dotnet.microsoft.com/dotnet/scripts/v1/dotnet-install.sh"
_DOTNET_CHANNEL = "10.0"  # .NET 10 LTS, the same pin as the Linux packages


def _has_sdk(listing: str) -> bool:
    major = _DOTNET_CHANNEL.split(".", 1)[0] + "."
    return any(ln.startswith(major) for ln in listing.splitlines())


@dataclass(frozen=True)
class _DotnetUserInstall:
    """macOS: Microsoft's dotnet-install.sh into ~/.dotnet — no sudo, no .pkg (spec §2).

    The executor puts ~/.dotnet on PATH (dotnet tools install in the same run); env.sh
    exports DOTNET_ROOT so tools like csharp-ls find the runtime later.
    """

    def verify(self, ctx: Ctx) -> bool:
        dotnet = userpaths.dotnet_root(_home()) / "dotnet"
        out = ctx.ex.run([str(dotnet), "--list-sdks"])
        return out.ok and _has_sdk(out.stdout)

    def install(self, ctx: Ctx) -> None:
        remote_script.run_script(
            ctx, "dotnet-sdk", _DOTNET_INSTALL, "bash",
            "--channel", _DOTNET_CHANNEL, "--install-dir", str(userpaths.dotnet_root(_home())),
        )


@register
class DotnetSdk(Module):
    name = "dotnet-sdk"
    category = "dotnet"
    description = ".NET 10 LTS SDK."
    profiles = ("dotnet",)
    # macOS installs into ~/.dotnet (no brew), but Homebrew stays first on a Mac: the
    # foundation every macOS module orders after (and Linux plans drop it).
    requires = (Homebrew,)
    per_os = OsMap(macos=_DotnetUserInstall())

    def verify(self, ctx: Ctx) -> bool:
        if (s := self.os_strategy(ctx)) is not None:
            return s.verify(ctx)
        out = ctx.ex.run(["dotnet", "--list-sdks"])
        return out.ok and _has_sdk(out.stdout)

    def install(self, ctx: Ctx) -> None:
        if (s := self.os_strategy(ctx)) is not None:
            s.install(ctx)
            return
        if ctx.os.family == "debian":
            # Microsoft's config package wires up the correct prod repo AND its current
            # signing key for the running Ubuntu release; a hand-rolled repo + the
            # generic microsoft.asc misses that key (NO_PUBKEY on the prod suite).
            deb = (
                "https://packages.microsoft.com/config/ubuntu/"
                f"{ctx.os.version_id}/packages-microsoft-prod.deb"
            )
            # Root fetches and installs it in a directory of its own: a file a user
            # downloaded (or any path in the shared /tmp) is theirs to swap before dpkg.
            pkg.install_deb_from_url(ctx, deb)
            ctx.ex.run(
                ["apt-get", "update"],
                sudo=True,
                env={"DEBIAN_FRONTEND": "noninteractive"},
            )
            pkg.install(ctx, "dotnet-sdk-10.0")
        elif ctx.os.family == "arch":
            # Arch ships the current SDK unversioned as `dotnet-sdk` (10.x in [extra]);
            # there is no `dotnet-sdk-10.0` name to install.
            pkg.install(ctx, "dotnet-sdk")
        else:
            pkg.install(ctx, "dotnet-sdk-10.0")


@register
class Aspire(Module):
    name = "aspire"
    category = "dotnet"
    description = "Aspire CLI (dotnet global tool)."
    requires = (DotnetSdk,)
    profiles = ("dotnet",)
    portable: ClassVar[bool] = True  # `dotnet tool install` (~/.dotnet on PATH)

    def verify(self, ctx: Ctx) -> bool:
        # `dotnet tool install -g` lands in ~/.dotnet/tools, which is NOT on PATH in the
        # install session, so which("aspire") returned False right after a successful install
        # ("verify failed after install"). Check the path directly — the same way the sibling
        # DotnetLsp verifies its own global tools.
        return (_home() / ".dotnet" / "tools" / "aspire").exists()

    def install(self, ctx: Ctx) -> None:
        ctx.ex.run(["dotnet", "tool", "install", "-g", "Aspire.Cli"])


#: (dotnet global tool, pinned version). csharp-ls 0.29.0+ targets net11.0 only and
#: will not install on the .NET 10 SDK that dotnet-sdk pins; 0.28.0 is its last
#: net10.0 release. Move the pin with the SDK.
_DOTNET_TOOLS: tuple[tuple[str, str], ...] = (("csharp-ls", "0.28.0"), ("csharpier", "1.4.2"))


@register
class DotnetLsp(Module):
    name = "dotnet-lsp"
    category = "dotnet"
    description = "csharp-ls + csharpier (dotnet global tools)."
    requires = (Fresh, DotnetSdk)
    profiles = ("dotnet",)
    portable: ClassVar[bool] = True  # `dotnet tool install` (~/.dotnet on PATH)

    def verify(self, ctx: Ctx) -> bool:
        return (_home() / ".dotnet" / "tools" / "csharp-ls").exists()

    def install(self, ctx: Ctx) -> None:
        tools = _home() / ".dotnet" / "tools"
        for tool, pin in _DOTNET_TOOLS:
            if (tools / tool).exists():
                continue  # `dotnet tool install` refuses a tool that is already there
            argv = ["dotnet", "tool", "install", "-g", tool, "--version", pin]
            res = ctx.ex.run(argv)
            if not res.ok:
                raise InstallError(self.name, " ".join(argv), res.code)
        _zed.refresh_after_lsp(ctx, all_pins())


# --- data --------------------------------------------------------------------------------


@register
class DataServices(Module):
    name = "data-services"
    category = "data"
    description = "Containerized data services (postgres/valkey/dbgate) compose template."
    requires = (Docker,)
    profiles = ("data",)
    portable: ClassVar[bool] = True  # a bundled compose template only

    def _compose(self) -> Path:
        return resource_path("templates", "data", "compose.yaml")

    def verify(self, ctx: Ctx) -> bool:
        c = self._compose()
        if not c.exists():
            return False
        text = c.read_text(encoding="utf-8")
        return all(m in text for m in ("postgres:18", "valkey/valkey", "dbgate/dbgate"))

    def install(self, ctx: Ctx) -> None:
        # The compose template ships in-repo (bundled); nothing to fetch.
        return


# --- devops ------------------------------------------------------------------------------


@register
class DevopsTools(Module):
    name = "devops-tools"
    category = "devops"
    description = "OpenTofu/kubectl/helm/k9s via mise."
    requires = (Mise,)
    profiles = ("devops",)
    portable: ClassVar[bool] = True  # mise + aqua (darwin-arm64 builds)
    _SPECS = (
        "aqua:opentofu/opentofu@1.11.6",
        "aqua:kubernetes/kubectl@1.35.2",
        "aqua:helm/helm@4.1.4",
        "aqua:derailed/k9s@0.51.0",
    )

    def verify(self, ctx: Ctx) -> bool:
        return all(ctx.ex.which(c) for c in ("tofu", "kubectl", "helm", "k9s"))

    def install(self, ctx: Ctx) -> None:
        ctx.ex.run(["mise", "use", "-g", *self._SPECS])


@register
class DevopsLsp(LspModule):
    name = "devops-lsp"
    description = "tofu-ls for Terraform/OpenTofu (fresh)."
    requires = (Fresh, Mise, DevopsTools)
    profiles = ("devops",)
    servers_file = "devops-lsp.tsv"


# --- react-native ------------------------------------------------------------------------

_ANDROID_PACKAGES = "'platform-tools' 'platforms;android-35' 'build-tools;35.0.0'"


@dataclass(frozen=True)
class _AndroidSdkMac:
    """macOS: Google's command-line tools from the Homebrew cask (sdkmanager lands in
    /opt/homebrew/bin), the SDK in $ANDROID_HOME (~/Library/Android/sdk, exported by
    env.sh). No /etc/profile.d on a Mac."""

    uses_brew: ClassVar[bool] = True

    @staticmethod
    def sdk() -> Path:
        default = _home() / "Library" / "Android" / "sdk"
        return Path(os.environ.get("ANDROID_HOME") or str(default))

    def verify(self, ctx: Ctx) -> bool:
        return (self.sdk() / "platform-tools" / "adb").exists()

    def install(self, ctx: Ctx) -> None:
        mise.use_global(ctx, "java@temurin-17")
        BrewCask("android-commandlinetools").install(ctx)
        sdk = self.sdk()
        sdk.mkdir(parents=True, exist_ok=True)
        cmd = f"yes | sdkmanager --sdk_root={shlex.quote(str(sdk))} {_ANDROID_PACKAGES}"
        res = ctx.ex.run(["sh", "-c", cmd])
        if not res.ok:
            raise InstallError("android-sdk", f"sdkmanager {_ANDROID_PACKAGES}", res.code)


@register
class AndroidSdk(Module):
    name = "android-sdk"
    category = "react-native"
    description = "Android SDK (cmdline-tools + platform/build-tools) + JDK via mise."
    requires = (Mise, Homebrew)
    profiles = ("react-native",)
    per_os = OsMap(macos=_AndroidSdkMac())
    _CMDLINE_VERSION = "13114758"

    def _home_sdk(self) -> Path:
        # `or` (not .get's default) so ANDROID_HOME="" is treated as unset, same as the
        # macOS strategy above (_AndroidSdkMac.sdk) — an exported-but-empty var must not
        # resolve to Path(""), which is the cwd in disguise.
        return Path(os.environ.get("ANDROID_HOME") or str(_home() / "Android" / "Sdk"))

    def verify(self, ctx: Ctx) -> bool:
        if (s := self.os_strategy(ctx)) is not None:
            return s.verify(ctx)
        return (self._home_sdk() / "platform-tools" / "adb").exists()

    def install(self, ctx: Ctx) -> None:
        if (s := self.os_strategy(ctx)) is not None:
            s.install(ctx)
            return
        mise.use_global(ctx, "java@temurin-17")
        if ctx.os.family == "debian":
            # libfuse2 is required by the Android Emulator on Ubuntu (FUSE2 compat layer).
            pkg.install(ctx, "libfuse2")
        sdk = self._home_sdk()
        tools = sdk / "cmdline-tools" / "latest"
        if not (tools / "bin" / "sdkmanager").exists():
            url = (
                "https://dl.google.com/android/repository/"
                f"commandlinetools-linux-{self._CMDLINE_VERSION}_latest.zip"
            )
            zip_path = sdk / "cmdline-tools.zip"
            sdk.mkdir(parents=True, exist_ok=True)
            ctx.ex.run(["curl", "-fsSL", "-o", str(zip_path), url])
            ctx.ex.run(["unzip", "-q", "-o", str(zip_path), "-d", str(sdk / "cmdline-tools")])
            # The zip extracts to cmdline-tools/cmdline-tools/ (nested); rename to
            # cmdline-tools/latest/ so sdkmanager is found at the expected path.
            extracted = sdk / "cmdline-tools" / "cmdline-tools"
            if extracted.is_dir() and not tools.exists():
                extracted.rename(tools)
        sm = str(tools / "bin" / "sdkmanager")
        ctx.ex.run(["sh", "-c", f"yes | {sm} --sdk_root={sdk} {_ANDROID_PACKAGES}"])
        # Persist ANDROID_HOME so shells pick it up after reboot.
        if ctx.account_bootstrap:
            # A managed account's SDK lives in its own home: the lines go in its own
            # shell rc, written as the account. A file in /etc/profile.d would be read
            # by every user's shell and point them into a directory the account owns.
            rc = str(_home() / ".bashrc")
            config.ensure_line(ctx, rc, f'export ANDROID_HOME="{sdk}"')
            config.ensure_line(
                ctx, rc,
                'export PATH="$PATH:$ANDROID_HOME/cmdline-tools/latest/bin'
                ':$ANDROID_HOME/platform-tools"',
            )
            return
        profile_d = Path("/etc/profile.d")
        android_sh = profile_d / "devboost-android.sh"
        content = (
            f"# written by devboost android-sdk\n"
            f"export ANDROID_HOME=\"{sdk}\"\n"
            f"export PATH=\"$PATH:$ANDROID_HOME/cmdline-tools/latest/bin"
            f":$ANDROID_HOME/platform-tools\"\n"
        )
        ctx.ex.run(["tee", str(android_sh)], sudo=True, stdin=content)


@register
class Expo(Module):
    name = "expo"
    category = "react-native"
    description = "React Native / Expo project template (npx-only; no global expo-cli)."
    requires = (WebRuntimes,)
    profiles = ("react-native",)
    portable: ClassVar[bool] = True  # a bundled template only

    def verify(self, ctx: Ctx) -> bool:
        return resource_path("templates", "react-native", "README.md").exists()

    def install(self, ctx: Ctx) -> None:
        # The template ships in-repo (bundled); projects use `npx create-expo-app`.
        return
