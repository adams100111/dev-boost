"""Machine-level steps of `devboost runner`: Nix, Docker, the disk scheduler, Tailscale.

One rule for every component, because a runner may already host live services:
absent -> install it; present and working -> report it; present but not in the state a
runner needs -> report it with the owner's command. Nothing that already exists is ever
restarted, reconfigured or upgraded, and a second run changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

State = Literal["ready", "installed", "needed", "would-install", "skipped"]


@dataclass(frozen=True)
class Step:
    """What one component's `ensure(ctx, ...)` found or did."""

    name: str
    state: State
    detail: str = ""
    fix: str = ""  # the owner's exact command, when state is "needed"
