"""Typed exception hierarchy. All engine failures derive from DevbootError."""

from __future__ import annotations

from devboost.core.log import printable

#: Longest command text an ``InstallError`` message shows.
_MAX_COMMAND = 400


class DevbootError(Exception):
    """Base class for every dev-boost engine error."""


class ManifestError(DevbootError):
    """A module declaration is invalid (bad metadata, duplicate name, …)."""


class ProfileError(DevbootError):
    """A profile is unknown or references a missing module."""


class DependencyCycle(DevbootError):
    """The module dependency graph contains a cycle."""


class InstallError(DevbootError):
    """A module failed to install."""

    def __init__(self, module: str, command: str, code: int) -> None:
        self.module = module
        self.command = command
        self.code = code
        # The command text may quote what a program printed (a refused line of its
        # output): cleaned and capped like every such text.
        shown = printable(command, limit=_MAX_COMMAND, one_line=True)
        super().__init__(f"module {module!r}: command {shown!r} failed (exit {code})")


class UnsupportedOS(DevbootError):
    """No install path exists for the detected OS."""


class NeedsUser(DevbootError):
    """A step only a human can perform (sign in, approve, grant a permission).

    Reported as ``blocked`` with the exact fix, never as a failure: the rest of the plan
    keeps going, and the next run picks up where the human left off.
    """

    def __init__(self, reason: str, how_to_fix: str) -> None:
        self.reason = reason
        self.how_to_fix = how_to_fix
        super().__init__(f"{reason} — {how_to_fix}")


class PresentUnmanaged(DevbootError):
    """The thing is already installed outside dev-boost and must not be overwritten."""

    def __init__(self, item: str) -> None:
        self.item = item
        super().__init__(f"{item} is installed but not managed by dev-boost")


class SecretsError(DevbootError):
    """The age-encrypted secrets bundle is missing, undecryptable, or incomplete."""


class ConfigError(DevbootError):
    """A required configuration value or environment variable is missing or invalid."""


class GithubError(DevbootError):
    """A GitHub REST API call failed."""


class MediaError(DevbootError):
    """Base for `devboost installer` build failures."""


class DeviceError(MediaError):
    """The target device is unsafe or invalid."""


class DownloadError(MediaError):
    """A download failed or failed verification."""

    def __init__(self, url: str, reason: str) -> None:
        self.url = url
        super().__init__(f"download {url}: {reason}")


class VentoyError(MediaError):
    """A Ventoy install/layout step failed."""


class MirrorError(MediaError):
    """An offline-mirror step failed."""
