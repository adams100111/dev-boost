"""A private temporary directory, made and removed through the executor."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from devboost.core.errors import InstallError
from devboost.model import Ctx


@contextmanager
def made(ctx: Ctx, who: str, *, sudo: bool = False) -> Iterator[str]:
    """``mktemp -d`` as whoever the module runs for (mode 0700, a name nobody could
    predict), removed afterwards; with *sudo*, root's, for a file root will run.
    Raises ``InstallError`` for *who* when it cannot be made: a download never falls
    back to a fixed name in a shared directory."""
    mk = ctx.ex.run(["mktemp", "-d"], sudo=sudo)
    tmp = mk.stdout.strip()
    if not mk.ok or not tmp.startswith("/"):
        raise InstallError(who, "mktemp -d", mk.code or 1)
    try:
        yield tmp
    finally:
        ctx.ex.run(["rm", "-rf", tmp], sudo=sudo)
