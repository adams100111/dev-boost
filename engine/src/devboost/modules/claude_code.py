"""claude-code — install the Claude Code CLI with Anthropic's native installer.

The native install lands at ``~/.local/bin/claude`` and needs no Node to run, which is
where a non-login command looks for it. Docs: https://code.claude.com/docs/en/setup
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from devboost.core import log
from devboost.core.registry import register
from devboost.exec.primitives import remote_script
from devboost.model import Ctx, Module

#: The documented native installer. It takes one optional argument: a version or channel.
INSTALLER_URL = "https://claude.ai/install.sh"
_NPM_PACKAGE = "@anthropic-ai/claude-code"
#: Homebrew's two casks: `claude-code` tracks the stable channel, `claude-code@latest` the
#: latest one (https://code.claude.com/docs/en/setup). Each is listed and removed by name.
_BREW_CASKS = ("claude-code", "claude-code@latest")


def native_bin() -> Path:
    """Where the native installer puts the binary."""
    return Path(os.environ["HOME"]) / ".local" / "bin" / "claude"


@register
class ClaudeCode(Module):
    name = "claude-code"
    category = "cli"
    description = "Claude Code CLI (native installer)."
    requires = ()
    profiles = ("cli",)
    portable: ClassVar[bool] = True  # the same installer on macOS

    def verify(self, ctx: Ctx) -> bool:
        # The native path, not `which claude`: an npm or Homebrew copy on PATH is not it.
        return native_bin().exists()

    def install(self, ctx: Ctx) -> None:
        # Download-then-run over HTTPS only: a failed or empty download raises before
        # anything runs.
        remote_script.run_script(ctx, self.name, INSTALLER_URL, "bash")
        self._report_other_copies(ctx)

    def _report_other_copies(self, ctx: Ctx) -> None:
        """Name any other copy and how to remove it. Removing it is the owner's step."""
        if ctx.ex.which("npm") and ctx.ex.run(["npm", "ls", "-g", _NPM_PACKAGE]).ok:
            log.warn(
                f"claude-code: an npm copy is also installed; {native_bin()} is the one "
                f"dev-boost manages. Remove the other with: npm uninstall -g {_NPM_PACKAGE}"
            )
        if ctx.os.family != "macos" or not ctx.ex.which("brew"):
            return
        for cask in _BREW_CASKS:
            if ctx.ex.run(["brew", "list", "--cask", cask]).ok:
                log.warn(
                    f"claude-code: a Homebrew copy is also installed; {native_bin()} is the "
                    f"one dev-boost manages. Remove the other with: brew uninstall --cask {cask}"
                )
