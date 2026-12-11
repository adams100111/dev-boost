"""claude-plugins — register marketplaces, install enabled plugins, resolve CLICKUP token."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import ClassVar

from devboost.core import log
from devboost.core.registry import register
from devboost.core.userconfig import UserConfig, load_user_config
from devboost.model import Ctx, Module
from devboost.modules._pass import pass_line
from devboost.modules.claude_code import ClaudeCode
from devboost.modules.mise import Mise, ensure_node
from devboost.modules.pass_store import PassStore
from devboost.modules.secrets import Secrets
from devboost.modules.shell import Dotfiles

MARKETPLACES: dict[str, dict[str, str]] = {
    "claude-plugins-official": {"source": "github", "repo": "anthropics/claude-plugins-official"},
    "qa-e2e-pilot": {"source": "github", "repo": "adams100111/qa-e2e-pilot"},
    "wave-pilot": {"source": "github", "repo": "adams100111/wave-pilot"},
    "ui-ux-pro-max-skill": {"source": "github", "repo": "nextlevelbuilder/ui-ux-pro-max-skill"},
    "aspire-skills": {"source": "github", "repo": "microsoft/aspire-skills"},
    "zoom-skills": {"source": "github", "repo": "zoom/skills"},
}
#: Every shipped marketplace above is PUBLIC. A private or personal one belongs in
#: `extra_marketplaces` in ~/.config/devboost/config.toml: shipping one here makes every
#: other install try to register a repo it cannot read.

ENABLED_PLUGINS: tuple[str, ...] = (
    "claude-md-management@claude-plugins-official",
    "code-review@claude-plugins-official",
    "code-simplifier@claude-plugins-official",
    "context7@claude-plugins-official",
    "csharp-lsp@claude-plugins-official",
    "figma@claude-plugins-official",
    "frontend-design@claude-plugins-official",
    "github@claude-plugins-official",
    "php-lsp@claude-plugins-official",
    "playwright@claude-plugins-official",
    "pyright-lsp@claude-plugins-official",
    "typescript-lsp@claude-plugins-official",
    "superpowers@claude-plugins-official",
    "vercel@claude-plugins-official",
    "qa-e2e-pilot@qa-e2e-pilot",
    "wave-pilot@wave-pilot",
    "ui-ux-pro-max@ui-ux-pro-max-skill",
)

#: The plugin whose CLICKUP token we resolve, when it is enabled at all.
_CLICKUP_PLUGIN = "clickup-flow"


def marketplaces(cfg: UserConfig | None = None) -> dict[str, dict[str, str]]:
    """Shipped marketplaces plus the user's own, theirs winning on a name clash."""
    conf = cfg if cfg is not None else load_user_config()
    extra = {n: {"source": "github", "repo": r} for n, r in conf.extra_marketplaces.items()}
    return {**MARKETPLACES, **extra}


def enabled_plugins(cfg: UserConfig | None = None) -> tuple[str, ...]:
    """Shipped plugins plus the user's own, in that order and without duplicates."""
    conf = cfg if cfg is not None else load_user_config()
    seen: dict[str, None] = dict.fromkeys(ENABLED_PLUGINS)
    for plugin in conf.extra_plugins:
        seen.setdefault(plugin, None)
    return tuple(seen)


def claude_plugin_names(entries: object) -> set[str]:
    """Plugin names from `claude plugin list --json`.

    Current Claude Code (2.1.x) gives each entry an ``id`` of ``name@marketplace`` and no
    ``name``; older builds gave ``name``. Both are read, so an installed plugin is never
    mistaken for a missing one (and reinstalled on every run).
    """
    names: set[str] = set()
    if not isinstance(entries, list):
        return names
    for e in entries:
        if not isinstance(e, dict):
            continue
        if isinstance(e.get("name"), str):
            names.add(e["name"])
        elif isinstance(e.get("id"), str):
            names.add(e["id"].split("@", 1)[0])
    return names


def _home() -> Path:
    return Path(os.environ["HOME"])


@register
class ClaudePlugins(Module):
    name = "claude-plugins"
    category = "cli"
    description = "Register Claude marketplaces + install enabled plugins; resolve CLICKUP token."
    # Secrets → git can authenticate to GitHub for the private clickup-flow marketplace
    # clone (gh's credential helper, git's osxkeychain helper on macOS, or the bundle
    # token in ~/.git-credentials on Linux — one source: _credentials.github_credentials).
    # PassStore is soft (after): the CLICKUP token is skipped until this device is approved.
    # Mise: enabled plugins start their servers with `npx`, and claude-code brings no Node.
    requires = (ClaudeCode, Dotfiles, Secrets, Mise)
    after = (PassStore,)
    profiles = ("claude",)
    portable: ClassVar[bool] = True  # ~/.claude/settings.json + the claude CLI

    def _settings_path(self) -> Path:
        return _home() / ".claude" / "settings.json"

    def _merge_settings(self, ctx: Ctx) -> None:
        path = self._settings_path()
        data: dict[str, object] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                log.warn("claude-plugins: settings.json is not valid JSON — left untouched")
                return
            if isinstance(loaded, dict):
                data = loaded
        markets_raw = data.get("extraKnownMarketplaces")
        markets: dict[str, object] = markets_raw if isinstance(markets_raw, dict) else {}
        for name, src in marketplaces().items():
            markets[name] = {"source": src}
        data["extraKnownMarketplaces"] = markets
        enabled_raw = data.get("enabledPlugins")
        enabled: dict[str, object] = enabled_raw if isinstance(enabled_raw, dict) else {}
        for plugin in enabled_plugins():
            enabled[plugin] = True
        data["enabledPlugins"] = enabled
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def verify(self, ctx: Ctx) -> bool:
        path = self._settings_path()
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        enabled = data.get("enabledPlugins")
        return isinstance(enabled, dict) and all(p in enabled for p in enabled_plugins())

    def _add_marketplaces(self, ctx: Ctx) -> None:
        """Add every declared marketplace Claude Code does not have yet.

        Declaring one in settings.json is not enough: Claude Code clones a declared
        marketplace only when it starts interactively, so before that first start every
        `claude plugin install` from it fails with "Plugin … not found in marketplace …".
        `marketplace add` is idempotent (an existing one reports "already on disk"), so an
        unreadable list just means adding them all.
        """
        listed = ctx.ex.run(["claude", "plugin", "marketplace", "list", "--json"])
        known: set[str] = set()
        if listed.ok:
            try:
                rows = json.loads(listed.stdout)
            except ValueError:
                rows = []
            if isinstance(rows, list):
                known = {r["name"] for r in rows if isinstance(r, dict) and "name" in r}
        for name, src in marketplaces().items():
            if name in known:
                continue
            res = ctx.ex.run(
                ["claude", "plugin", "marketplace", "add", src["repo"], "--scope", "user"]
            )
            if not res.ok:
                log.warn(
                    f"claude-plugins: adding marketplace {name} ({src['repo']}) failed: "
                    f"{log.quoted(res.stderr)}"
                )

    def _install_plugins(self, ctx: Ctx) -> None:
        if not ctx.ex.which("claude"):
            log.warn("claude-plugins: claude CLI not found — skipping plugin install")
            return
        self._add_marketplaces(ctx)
        # `list` plain-text format is unstable; `--json` gives {name, marketplace, …} per entry.
        listed = ctx.ex.run(["claude", "plugin", "list", "--json"])
        installed: set[str] = set()
        if listed.ok:
            try:
                installed = claude_plugin_names(json.loads(listed.stdout))
            except ValueError:
                installed = set()
        for plugin in enabled_plugins():
            name = plugin.split("@", 1)[0]
            if name in installed:
                log.skip(f"claude-plugins: {plugin} already installed")
                continue
            # --yes: non-interactive (auto-approves any headersHelper/command prompts).
            res = ctx.ex.run(["claude", "plugin", "install", plugin, "--scope", "user", "--yes"])
            if not res.ok:
                log.warn(f"claude-plugins: install {plugin} failed: {log.quoted(res.stderr)}")

    def _resolve_clickup_token(self, ctx: Ctx) -> None:
        # Only when the plugin that needs it is enabled: otherwise a stranger's install
        # reaches into a `pass` store for an entry that was never theirs.
        if not any(p.split("@", 1)[0] == _CLICKUP_PLUGIN for p in enabled_plugins()):
            return
        token = pass_line(ctx, "clickup/api-token", who="claude-plugins")
        if token is None:
            return
        # Claude Code reads `env` from the user-global ~/.claude/settings.json. There is NO
        # user-level settings.local.json (that name is project-scoped only), so the token must
        # land in settings.json. settings.json is a device-local home file — never committed to
        # the repo — so the plaintext-free-repo invariant still holds. Merge-preserving.
        path = self._settings_path()
        data: dict[str, object] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                log.warn("claude-plugins: settings.json invalid JSON — left untouched (token)")
                return
            if isinstance(loaded, dict):
                data = loaded
        env_raw = data.get("env")
        env: dict[str, object] = env_raw if isinstance(env_raw, dict) else {}
        env["CLICKUP_API_TOKEN"] = token
        data["env"] = env
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def install(self, ctx: Ctx) -> None:
        ensure_node(ctx)  # enabled plugins start their servers with `npx`
        self._merge_settings(ctx)
        self._install_plugins(ctx)
        self._resolve_clickup_token(ctx)
