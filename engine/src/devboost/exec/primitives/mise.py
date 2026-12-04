"""mise primitive — pin a tool globally, and read/write mise's own settings."""

from __future__ import annotations

from devboost.core.errors import DevbootError, InstallError
from devboost.exec.executor import Result
from devboost.model import Ctx


def use_global(ctx: Ctx, spec: str) -> None:
    """`mise use -g <spec>` — e.g. node@22, java@21, npm:@anthropic-ai/claude-code.
    A failed pin raises: the caller goes on to use the tool."""
    res = ctx.ex.run(["mise", "use", "-g", spec])
    if not res.ok:
        raise InstallError("mise", f"mise use -g {spec}", res.code)


class UnknownSetting(DevbootError):
    """This mise has no setting of that name: it is older than the setting."""


def _settings(ctx: Ctx, *args: str) -> Result:
    """`mise settings <args…>`. Unknown key → UnknownSetting; any other failure →
    InstallError, except "is not set", which the caller reads as unset."""
    res = ctx.ex.run(["mise", "settings", *args])
    if res.ok or "is not set" in res.stderr:
        return res
    if "Unknown setting" in res.stderr:
        raise UnknownSetting(f"mise has no setting {args[1]!r}")
    raise InstallError("mise", f"mise settings {args[0]} {args[1]}", res.code)


def setting_get(ctx: Ctx, key: str) -> str | None:
    """The effective value of a mise setting, or None when it is unset.

    mise answers an unset setting two ways: exit 0 with an empty line, or (an optional
    one, mise 2026.5.7+) exit 1 with "Setting [key] is not set". A key it does not know
    is exit 1 with "Unknown setting: key" and raises UnknownSetting; any other failure
    raises InstallError, so neither is mistaken for unset.
    """
    res = _settings(ctx, "get", key)
    return (res.stdout.strip() or None) if res.ok else None


def setting_set(ctx: Ctx, key: str, value: str) -> None:
    """`mise settings set <key> <value>` — mise edits its own config.toml in place,
    so the `[tools]` pins written by `use_global` are preserved. A failed set raises."""
    res = _settings(ctx, "set", key, value)
    if not res.ok:
        raise InstallError("mise", f"mise settings set {key}", res.code)
