"""codex-code — install the OpenAI Codex CLI (standalone binary; self-updating)."""

from __future__ import annotations

from typing import ClassVar

from devboost.core.registry import register
from devboost.model import Ctx, Module
from devboost.modules.mise import Mise, ensure_node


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
        ctx.ex.run(["sh", "-c", "curl -fsSL https://chatgpt.com/codex/install.sh | sh"])
