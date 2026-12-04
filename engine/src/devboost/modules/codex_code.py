"""codex-code — install the OpenAI Codex CLI (standalone binary; self-updating)."""

from __future__ import annotations

from typing import ClassVar

from devboost.core.registry import register
from devboost.exec.primitives import remote_script
from devboost.model import Ctx, Module
from devboost.modules.mise import Mise, ensure_node

#: The documented standalone installer. `--release VERSION` installs a named version.
INSTALLER_URL = "https://chatgpt.com/codex/install.sh"
#: Its documented switch to skip prompts, which it otherwise asks on /dev/tty.
INSTALLER_ENV = {"CODEX_NON_INTERACTIVE": "1"}


@register
class CodexCode(Module):
    name = "codex-code"
    category = "cli"
    description = "OpenAI Codex CLI (standalone binary; self-updating via `codex update`)."
    requires = (Mise,)  # node for the `npx` servers codex-mcp registers
    profiles = ("codex",)
    portable: ClassVar[bool] = True  # its install.sh handles darwin/aarch64

    def verify(self, ctx: Ctx) -> bool:
        return ctx.ex.which("codex")

    def install(self, ctx: Ctx) -> None:
        ensure_node(ctx)
        # Official standalone installer → ~/.codex/packages/standalone, symlinked onto PATH.
        # Downloaded over HTTPS only and then run, never piped into a shell: a failed or
        # empty download, or a failed installer, raises.
        remote_script.run_script(ctx, self.name, INSTALLER_URL, "sh", env=INSTALLER_ENV)
