"""Thin loguru wrapper preserving the bash engine's info/ok/skip/error semantics."""

from __future__ import annotations

import sys
import unicodedata
from typing import TextIO

from loguru import logger

logger.remove()
logger.add(sys.stderr, format="{message}", level="INFO")

# Messages are passed as format *arguments*: loguru colours only the format string, so text
# like `git clone <repo>` or a stray backslash is printed verbatim, never parsed as markup.


#: Longest message a log line carries. Root's own messages are far shorter; a message
#: that quotes another program's output is as long as that program likes.
_MAX_MESSAGE = 8000
#: Unicode categories that act on a terminal instead of printing: control characters
#: (ESC, BEL, CR, backspace, the C1 set), format characters (the direction overrides
#: that reorder a line), lone surrogates, and the line and paragraph separators.
_NOT_TEXT = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def printable(text: str, *, limit: int = _MAX_MESSAGE, one_line: bool = False) -> str:
    """*text* made safe to show on root's terminal or to put in an error message.

    The one place text that is not root's own is cleaned: a command's stderr or stdout —
    during an accounts bootstrap, whatever the account's programs print. Characters that
    act on a terminal become ``?`` and the length is capped (the cut says how long the
    text was). ``one_line`` also folds line breaks and tabs into spaces, so quoted output
    cannot pose as further lines of root's own.
    """
    keep = "" if one_line else "\n\t"
    shown = text if len(text) <= limit else text[:limit]
    clean = "".join(
        ch if ch in keep or unicodedata.category(ch) not in _NOT_TEXT
        else (" " if ch in "\n\t" else "?")
        for ch in shown
    )
    return clean if len(text) <= limit else f"{clean}… ({len(text)} characters)"


def use_stream(stream: TextIO) -> None:
    """Send every log line to *stream*, uncoloured: for a process whose stderr is no
    longer the terminal the sink above was bound to (the child of an isolated account
    bootstrap writes to a pipe its parent reads)."""
    logger.remove()
    logger.add(stream, format="{message}", level="INFO", colorize=False)


def info(msg: str) -> None:
    logger.opt(colors=True).info("{}", printable(msg))


def ok(msg: str) -> None:
    logger.opt(colors=True).info("<green>ok</green> {}", printable(msg))


def skip(msg: str) -> None:
    logger.opt(colors=True).info("<yellow>skip</yellow> {}", printable(msg))


def warn(msg: str) -> None:
    logger.opt(colors=True).warning("<yellow>warn</yellow> {}", printable(msg))


def error(msg: str) -> None:
    logger.opt(colors=True).error("<red>error</red> {}", printable(msg))
