"""mise — install the runtime version manager and migrate nvm/sdkman init blocks."""

from __future__ import annotations

import os
from pathlib import Path

from devboost.core import log
from devboost.core.errors import InstallError
from devboost.core.osinfo import OsMap
from devboost.core.registry import register
from devboost.exec.primitives import config, mise
from devboost.exec.primitives.config import _atomic_write
from devboost.model import Ctx, Module
from devboost.modules._brew import BrewFormula
from devboost.modules.macos import Homebrew
from devboost.modules.shell import back_up_once

_NOTE_NVM = "# devboost: migrated nvm init to mise"
_NOTE_SDKMAN = "# devboost: migrated sdkman init to mise"

# mise is not in Ubuntu apt; its apt repo needs a dearmored key + per-arch suite. The
# official cross-distro installer (https://mise.run) avoids all of that and drops the
# binary in ~/.local/bin (on the executor's PATH), so verify (`which mise`) succeeds.
_MISE_INSTALL = "curl https://mise.run | sh"

#: mise downloads release assets from the GitHub API, which allows 60 requests per hour
#: per IP unauthenticated. A `base` install resolves seven GitHub-backed tools (marksman,
#: taplo, k9s, helm, kubectl, opentofu, tofu-ls), and anything else on the same IP — a
#: second machine, CI, an office NAT — shares that budget. Past it, GitHub answers 403 and
#: the tools fail to install.
#:
#: mise's own mechanism for this is a credential command, which it runs on demand, so the
#: token is never written to disk and never appears in the environment. `gh` is already
#: part of dev-boost's `cli` profile and authenticated per user, which raises the limit to
#: 5000/hour. When `gh` is logged out the command simply fails and mise falls back to
#: unauthenticated requests, never an error. With no `gh` on PATH at all (an account that
#: only runs agent jobs) the setting is not written: there is nothing for it to call.
#: Docs: https://mise.jdx.dev/dev-tools/github-tokens.html
#:
#: A mise that answers "Unknown setting" for the key is one the step does not apply to,
#: in every version. The setting came in 2026.3.15; until 2026.5.7 `settings get` said
#: "Unknown setting" for an unset one too ("Previously both returned `Unknown setting`",
#: release notes 2026.5.7), but the same release is the first to run the command "with
#: `MISE_CREDENTIAL_HOST` … in the environment", which the command below needs. So the
#: answer means either no such setting, or a mise the command cannot work on.
_GH_CREDENTIAL_KEY = "github.credential_command"
_GH_CREDENTIAL_CMD = 'gh auth token --hostname "$MISE_CREDENTIAL_HOST"'

#: rc files nvm/sdkman may have written `# BEGIN ...` / `# END ...` blocks into, per OS
#: family (Z2 ruling R2). macOS: M2 leaves ~/.zshrc.local, ~/.zprofile.local and
#: ~/.bash_profile.local to the user — ~/.zshrc / ~/.zprofile are chezmoi-managed, and
#: their drifted copies go to .pre-devboost. Every other family (Linux) keeps ~/.bashrc.
_RC_FILES: dict[str, tuple[str, ...]] = {
    "macos": (".zshrc.local", ".zprofile.local", ".bash_profile.local"),
}
_RC_FILES_DEFAULT: tuple[str, ...] = (".bashrc",)

#: The malformed mise apt source dev-boost ≤0.1.5 wrote (root-owned paths under /etc).
_LEGACY_APT_FILES: tuple[str, ...] = (
    "/etc/apt/sources.list.d/mise-jdx-dev.list",
    "/etc/apt/keyrings/mise-jdx-dev.gpg",
)

#: Warnings already given in this process: verify runs several times in one run.
_warned: set[str] = set()


def _warn_no_credential_setting() -> None:
    """Once per process. From verify too: it is true on such a mise, so a run never
    reaches install, and the owner would otherwise never be told."""
    if _GH_CREDENTIAL_KEY not in _warned:
        _warned.add(_GH_CREDENTIAL_KEY)
        log.warn(
            f"mise: this mise has no usable {_GH_CREDENTIAL_KEY} (it needs 2026.5.7 or "
            "newer) — GitHub downloads stay unauthenticated until mise is updated"
        )


def _home() -> Path:
    return Path(os.environ["HOME"])


def ensure_node(ctx: Ctx) -> None:
    """Install `node@lts` globally through mise, only when `node` is missing.

    Every module that runs `npx`/`npm`, or configures something that will, calls this
    itself (and requires `Mise`) instead of relying on another module having done it.
    """
    if not ctx.ex.which("node"):
        mise.use_global(ctx, "node@lts")


@register
class Mise(Module):
    name = "mise"
    category = "base"
    description = "Install mise runtime version manager; migrate nvm/sdkman init blocks."
    profiles = ("base",)
    requires = (Homebrew,)  # macOS installs through brew (per_os); dropped on Linux
    # macOS: brew's formula, then the same nvm/sdkman migration below (rc files by OS).
    per_os = OsMap(macos=BrewFormula("mise"))

    def verify(self, ctx: Ctx) -> bool:
        s = self.os_strategy(ctx)
        present = s.verify(ctx) if s is not None else ctx.ex.which("mise")
        # Not done while `gh` is there and the credential command is unset: mise may have
        # gone in before `gh` did (`install base`, then `cli`), and install() skipped the
        # step then. A command the user chose counts as set; install() keeps it.
        return present and not (ctx.ex.which("gh") and self._credential_command_missing(ctx))

    def _credential_command_missing(self, ctx: Ctx) -> bool:
        """True when install() still has the credential command to write."""
        try:
            return mise.setting_get(ctx, _GH_CREDENTIAL_KEY) is None
        except mise.UnknownSetting:
            _warn_no_credential_setting()
            return False  # nothing to write on this mise: see _GH_CREDENTIAL_KEY
        except InstallError:
            return True  # mise could not be asked; install() raises it

    def install(self, ctx: Ctx) -> None:
        if (s := self.os_strategy(ctx)) is not None:
            s.install(ctx)
        else:
            # Root is asked only when there is something to remove: an account that became
            # itself (an isolated bootstrap) has none to ask, and host_setup already ran.
            if ctx.os.family == "debian" and any(map(os.path.lexists, _LEGACY_APT_FILES)):
                self._cleanup_legacy_apt_source(ctx)
            if not ctx.ex.which("mise"):
                # Official cross-distro installer → ~/.local/bin (on PATH), no root. mise
                # is not in Fedora's default repos (`dnf install mise` fails), so use the
                # script on every OS.
                ctx.ex.run(["sh", "-c", _MISE_INSTALL])
        self._authenticate_github(ctx)
        self._migrate_nvm(ctx)
        self._migrate_sdkman(ctx)

    def host_setup(self, ctx: Ctx) -> None:
        """Root's part in an isolated account bootstrap: the one step install() runs as
        root, on the one family that has it."""
        if ctx.os.family == "debian":
            self._cleanup_legacy_apt_source(ctx)

    def _authenticate_github(self, ctx: Ctx) -> None:
        """Point mise at `gh` for GitHub tokens, so tool installs are not rate-limited.

        Idempotent, and it never overwrites a credential command the user chose: a machine
        with its own token source (a work PAT, an Enterprise host) keeps it. Skipped on
        an account with no `gh`; once `gh` is there verify() fails and the next run adds it.
        A mise too old for the setting gets one warning; a set that fails raises.
        """
        if not ctx.ex.which("gh"):
            log.info(f"mise: no gh on PATH — leaving {_GH_CREDENTIAL_KEY} unset")
            return
        try:
            current = mise.setting_get(ctx, _GH_CREDENTIAL_KEY)
        except mise.UnknownSetting:
            _warn_no_credential_setting()
            return
        if current == _GH_CREDENTIAL_CMD:
            return
        if current is not None:
            log.info(f"mise: keeping your own {_GH_CREDENTIAL_KEY}")
            return
        mise.setting_set(ctx, _GH_CREDENTIAL_KEY, _GH_CREDENTIAL_CMD)

    def _cleanup_legacy_apt_source(self, ctx: Ctx) -> None:
        """Remove the malformed mise apt repo earlier versions (≤0.1.5) wrote.

        That broken source (wrong URL/suite + an un-dearmored key) makes every subsequent
        ``apt-get update`` fail with exit 100, which silently degrades unrelated installs.
        Removing it is idempotent and unblocks apt on already-affected boxes.
        """
        ctx.ex.run(["rm", "-f", *_LEGACY_APT_FILES], sudo=True)

    def _migrate_nvm(self, ctx: Ctx) -> None:
        nvm_dir = _home() / ".nvm"
        if not nvm_dir.is_dir():
            return
        self._comment_out(ctx, "# BEGIN NVM", "# END NVM", _NOTE_NVM)
        alias = nvm_dir / "alias" / "default"
        if alias.is_file():
            ver = alias.read_text(encoding="utf-8").strip().lstrip("v")
            if ver:
                mise.use_global(ctx, f"node@{ver}")

    def _migrate_sdkman(self, ctx: Ctx) -> None:
        sdkman_dir = _home() / ".sdkman"
        if not sdkman_dir.is_dir():
            return
        self._comment_out(ctx, "# BEGIN SDKMAN", "# END SDKMAN", _NOTE_SDKMAN)
        current = sdkman_dir / "candidates" / "java" / "current"
        if current.exists():
            ver = current.resolve().name
            if ver and ver != "current":
                mise.use_global(ctx, f"java@{ver}")

    def _rc_files(self, ctx: Ctx) -> tuple[Path, ...]:
        names = _RC_FILES.get(ctx.os.family, _RC_FILES_DEFAULT)
        return tuple(_home() / name for name in names)

    def _comment_out(self, ctx: Ctx, begin: str, end: str, note: str) -> None:
        for rc in self._rc_files(ctx):
            if not rc.exists():
                continue
            # errors="replace": a non-UTF-8 byte in this user-owned rc file must not
            # crash the migration (and block everything mise gates) — the file is only
            # ever read here to find the BEGIN/END markers, never re-encoded verbatim.
            text = rc.read_text(encoding="utf-8", errors="replace")
            if begin not in text or note in text:
                if note in text:
                    log.skip(f"mise: {begin} block already migrated in {rc.name}")
                continue
            # Back up once before the first rewrite — dev-boost never touched this file
            # before, and a crash mid-write must not be able to truncate the user's own rc.
            back_up_once(rc)
            _atomic_write(rc, config.comment_block(text, begin, end) + note + "\n")
