"""codex-plugins — register Codex marketplaces + install enabled plugins (reuses the claude set)."""

from __future__ import annotations

import json
from typing import ClassVar

from devboost.core import log
from devboost.core.registry import register
from devboost.core.userconfig import UserConfig, load_user_config
from devboost.model import Ctx, Module
from devboost.modules.claude_plugins import enabled_plugins
from devboost.modules.codex_code import CodexCode
from devboost.modules.secrets import Secrets

# marketplace name → source (owner/repo). clickup-flow was a local path → github for portability.
CODEX_MARKETPLACES: dict[str, str] = {
    "claude-plugins-official": "anthropics/claude-plugins-official",
    "qa-e2e-pilot": "adams100111/qa-e2e-pilot",
    "wave-pilot": "adams100111/wave-pilot",
    "ui-ux-pro-max-skill": "nextlevelbuilder/ui-ux-pro-max-skill",
}
#: Every shipped marketplace above is PUBLIC; private or personal ones go in
#: `extra_marketplaces` in ~/.config/devboost/config.toml (see claude_plugins).


def codex_marketplaces(cfg: UserConfig | None = None) -> dict[str, str]:
    """Shipped marketplaces plus the user's own, theirs winning on a name clash."""
    conf = cfg if cfg is not None else load_user_config()
    return {**CODEX_MARKETPLACES, **conf.extra_marketplaces}


@register
class CodexPlugins(Module):
    name = "codex-plugins"
    category = "cli"
    description = "Register Codex marketplaces + install enabled plugins."
    # Secrets → git credentials, for anyone whose `extra_marketplaces` are private.
    requires = (CodexCode, Secrets)
    profiles = ("codex",)
    portable: ClassVar[bool] = True  # only drives the codex CLI

    def _codex_json(self, ctx: Ctx, *args: str) -> object:
        res = ctx.ex.run(["codex", *args])
        if not res.ok:
            return None
        try:
            return json.loads(res.stdout)
        except ValueError:
            return None

    def _installed_marketplaces(self, ctx: Ctx) -> str:
        res = ctx.ex.run(["codex", "plugin", "marketplace", "list"])
        return res.stdout if res.ok else ""

    def _installed_plugins(self, ctx: Ctx) -> set[str]:
        # Unlike `claude plugin list --json` (a bare list), codex wraps its entries in
        # {"installed": [...], "available": [...]} — read the "installed" list; a bare
        # list is also accepted in case an older codex CLI still returns one.
        data = self._codex_json(ctx, "plugin", "list", "--available", "--json")
        entries: object = data.get("installed") if isinstance(data, dict) else data
        names: set[str] = set()
        if isinstance(entries, list):
            for e in entries:
                if isinstance(e, dict) and e.get("installed") and isinstance(e.get("name"), str):
                    names.add(e["name"])
        return names

    def verify(self, ctx: Ctx) -> bool:
        if not ctx.ex.which("codex"):
            return False
        installed = self._installed_plugins(ctx)
        return all(p.split("@", 1)[0] in installed for p in enabled_plugins())

    def install(self, ctx: Ctx) -> None:
        if not ctx.ex.which("codex"):
            log.warn("codex-plugins: codex CLI not found — skipping")
            return
        markets = self._installed_marketplaces(ctx)
        for name, source in codex_marketplaces().items():
            if name in markets:
                log.skip(f"codex-plugins: marketplace {name} already configured")
                continue
            res = ctx.ex.run(["codex", "plugin", "marketplace", "add", source])
            if not res.ok:
                why = log.quoted(res.stderr)
                log.warn(f"codex-plugins: marketplace add {source} failed: {why}")
        installed = self._installed_plugins(ctx)
        for plugin in enabled_plugins():
            if plugin.split("@", 1)[0] in installed:
                log.skip(f"codex-plugins: {plugin} already installed")
                continue
            res = ctx.ex.run(["codex", "plugin", "add", plugin, "--json"])
            if not res.ok:
                log.warn(f"codex-plugins: install {plugin} failed: {log.quoted(res.stderr)}")
