"""runner-account-config — what differs between a runner account and a workstation.

Three things, all for an account that runs agent jobs on a shared machine:

- the agent CLIs are brought to the versions pinned in ``catalog.toml`` (``[runner-agents]``);
- both CLIs' own updating is turned off, so the pins hold: Claude Code's background
  auto-update, and for Codex the latest-channel marker and the startup update check;
- the "Finishing a development branch" section of the global ``CLAUDE.md`` and
  ``AGENTS.md`` is replaced by the runner version (commit, push, report, never merge).

Installing a named version, per each CLI's own docs: Claude Code's native installer takes
it as its argument (``bash install.sh 2.1.89``, https://code.claude.com/docs/en/setup);
Codex's takes ``--release VERSION`` (``scripts/install/install.sh`` in openai/codex).

Codex's installer records the latest channel in a marker file, which its updater follows,
and removes it for a named release::

    if [ "$RELEASE" = "latest" ]; then … mv -f "$AUTO_UPDATE_VERSION.tmp.$$" "$AUTO_UPDATE_VERSION"
    else rm -f "$AUTO_UPDATE_VERSION"

So a Codex is pinned only while that marker is absent, whatever version it reports today.
Its config key, from ``codex-rs/core/src/config/mod.rs``: "When `true`, checks for Codex
updates on startup and surfaces update prompts. Set to `false` only if your Codex updates
are centrally managed."
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any, ClassVar

import tomli_w

from devboost.core.errors import ConfigError
from devboost.core.registry import register
from devboost.exec.primitives import remote_script
from devboost.exec.primitives.config import _atomic_write
from devboost.exec.resources import resource_path
from devboost.media.catalog import agent_cli_pins
from devboost.model import Ctx, Module
from devboost.modules.agent_config import AgentConfig
from devboost.modules.claude_code import INSTALLER_URL as _CLAUDE_INSTALLER
from devboost.modules.claude_code import ClaudeCode
from devboost.modules.codex_code import INSTALLER_ENV as _CODEX_INSTALLER_ENV
from devboost.modules.codex_code import INSTALLER_URL as _CODEX_INSTALLER
from devboost.modules.codex_code import CodexCode
from devboost.modules.codex_config import _deep_merge

#: The section `agent-config` lays down, replaced through the line before the next `## `.
WORKSTATION_HEADING = "## Finishing a development branch — default workflow"
#: Home-relative files that carry it.
RULE_FILES: tuple[str, ...] = (".claude/CLAUDE.md", ".codex/AGENTS.md")

_AUTOUPDATE_KEY = "DISABLE_AUTOUPDATER"
_CODEX_UPDATE_KEY = "check_for_update_on_startup"
#: Home-relative. Present: this Codex follows the latest channel (see the module docstring).
_CODEX_LATEST_MARKER = ".codex/packages/standalone/auto-update-version"
# A whole version, pre-release suffix included, so 2.1.33 never matches 2.1.332.
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?")


def _home() -> Path:
    return Path(os.environ["HOME"])


def _runner_section() -> str:
    """The runner finish rule, ending in exactly one newline."""
    text = resource_path("data", "runner", "finish-branch.md").read_text(encoding="utf-8")
    return text.rstrip("\n") + "\n"


def _with_runner_section(path: Path) -> tuple[str, str]:
    """*path*'s text as it is, and with its finish section replaced by the runner one.

    The file must hold exactly one finish section, the workstation's or the runner's;
    anything else is an error, so a second section is never added. Everything outside the
    section is returned byte for byte, blank lines before the next heading included.
    """
    section = _runner_section()
    headings = (WORKSTATION_HEADING, section.splitlines()[0])
    try:
        # bytes, not read_text: universal newlines would rewrite a CRLF file
        current = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: cannot read it to set the runner finish rule: {exc}") from exc
    lines = current.splitlines(keepends=True)
    found = [i for i, line in enumerate(lines) if line.rstrip("\r\n") in headings]
    if len(found) != 1:
        raise ConfigError(
            f"{path}: expected one {WORKSTATION_HEADING!r} section, found {len(found)} — "
            "left untouched"
        )
    start = found[0]
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1  # keep the blank lines that separate it from the next section
    return current, "".join(lines[:start]) + section + "".join(lines[end:])


def _settings_path() -> Path:
    return _home() / ".claude" / "settings.json"


def _settings_with_autoupdate_off() -> tuple[Any, dict[str, Any]]:
    """`~/.claude/settings.json` as it is (None when absent), and with the key merged in.

    Raises if it cannot be merged: not JSON, not an object, or `env` is not an object.
    """
    path = _settings_path()
    current: Any = None
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"{path} is not valid JSON — left untouched: {exc}") from exc
    data = {} if current is None else current
    env = data.get("env", {}) if isinstance(data, dict) else None
    if not isinstance(env, dict):
        raise ConfigError(f"{path}: expected a JSON object with an object `env` — left untouched")
    return current, {**data, "env": {**env, _AUTOUPDATE_KEY: "1"}}


def _codex_config_path() -> Path:
    return _home() / ".codex" / "config.toml"


def _codex_config_with_update_check_off() -> tuple[Any, dict[str, Any]]:
    """`~/.codex/config.toml` as it is (None when absent), and with the key merged in.

    Merged as `codex-config` merges its own keys, so every other key is kept. Raises if
    the file is not valid TOML.
    """
    path = _codex_config_path()
    current: dict[str, Any] | None = None
    if path.exists():
        try:
            current = tomllib.loads(path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as exc:  # TOMLDecodeError, UnicodeDecodeError
            raise ConfigError(f"{path} is not valid TOML — left untouched: {exc}") from exc
    return current, _deep_merge(dict(current or {}), {_CODEX_UPDATE_KEY: False})


def _codex_follows_latest() -> bool:
    return (_home() / _CODEX_LATEST_MARKER).exists()


def _installed_version(ctx: Ctx, cli: str) -> str | None:
    """The version of the copy both installers write, `~/.local/bin/<cli>`.

    By path, not by name: mise's shims come first on the executor's PATH, so an older npm
    copy would answer for the name and the pin could never be seen to hold.
    """
    res = ctx.ex.run([str(_home() / ".local" / "bin" / cli), "--version"])
    found = _VERSION.search(res.stdout) if res.ok else None
    return found.group(0) if found else None


@register
class RunnerAccountConfig(Module):
    name = "runner-account-config"
    category = "cli"
    description = (
        "Runner account: agent CLIs pinned from catalog.toml, auto-update off, "
        "and the runner finish rule."
    )
    requires = (ClaudeCode, CodexCode, AgentConfig)
    profiles = ("runner",)
    portable: ClassVar[bool] = True  # the same installers and files on macOS

    def verify(self, ctx: Ctx) -> bool:
        pins = agent_cli_pins()
        try:
            pairs: list[tuple[Any, Any]] = [
                _settings_with_autoupdate_off(), _codex_config_with_update_check_off(),
            ]
            pairs += [_with_runner_section(_home() / rel) for rel in RULE_FILES]
        except ConfigError:
            return False
        return (
            all(current == wanted for current, wanted in pairs)
            and _installed_version(ctx, "claude") == pins["claude-code"]
            and _installed_version(ctx, "codex") == pins["codex"]
            and not _codex_follows_latest()
        )

    def install(self, ctx: Ctx) -> None:
        pins = agent_cli_pins()
        # Work out every file first: a file that cannot be changed safely raises here,
        # before any command runs and before anything is written.
        had, settings = _settings_with_autoupdate_off()
        codex_had, codex_config = _codex_config_with_update_check_off()
        rules = {_home() / rel: _with_runner_section(_home() / rel) for rel in RULE_FILES}

        if _installed_version(ctx, "claude") != pins["claude-code"]:
            remote_script.run_script(ctx, self.name, _CLAUDE_INSTALLER, "bash", pins["claude-code"])
        # Also at the pinned version while it follows the latest channel: only a run with
        # --release takes it off that channel (the files are already there, so no download).
        if _installed_version(ctx, "codex") != pins["codex"] or _codex_follows_latest():
            remote_script.run_script(
                ctx, self.name, _CODEX_INSTALLER, "sh", "--release", pins["codex"],
                env=_CODEX_INSTALLER_ENV,
            )

        if had != settings:
            _atomic_write(_settings_path(), json.dumps(settings, indent=2) + "\n")
        if codex_had != codex_config:
            _atomic_write(_codex_config_path(), tomli_w.dumps(codex_config))
        for target, (current, wanted) in rules.items():
            if current != wanted:
                _atomic_write(target, wanted)
