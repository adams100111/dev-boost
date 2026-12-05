"""Resolve bundled static data so paths work from source and inside the frozen binary."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path

#: Where devboost starts itself again: a directory only root can write, whatever
#: directory the caller happened to be in.
SAFE_CWD = Path("/")


def chain_problem(
    path: str,
    *,
    lstat: Callable[[str], os.stat_result] = os.lstat,
    readlink: Callable[[str], str] = os.readlink,
) -> str | None:
    """Why the directory *path* is not reached through root's directories only, or None.

    Walked from ``/`` one name at a time, as the kernel resolves it. Every directory on
    the way must belong to root and be writable by nobody else, and every link on the
    way must be root's (its target is then walked the same way). Otherwise somebody
    other than root can put another directory under one of the names.
    """
    todo = [part for part in path.split("/") if part]
    here, hops = "/", 0
    while True:
        try:
            st = lstat(here)
        except OSError as exc:
            return f"{here} cannot be read ({exc.strerror})"
        if st.st_uid != 0:
            return f"{here} does not belong to root"
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > 40:
                return f"{path} goes through too many links"
            target = readlink(here)
            todo = [part for part in target.split("/") if part] + todo
            here = "/" if target.startswith("/") else os.path.dirname(here)
            continue
        if not stat.S_ISDIR(st.st_mode):
            return f"{here} is not a directory"
        if st.st_mode & 0o022:
            return f"{here} is writable by others than root"
        while todo and todo[0] in (".", ".."):
            if todo.pop(0) == "..":
                here = os.path.dirname(here)
        if not todo:
            return None
        here = os.path.join(here, todo.pop(0))


def resource_root() -> Path:
    """The directory holding bundled data (profiles.toml, templates/, …)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass is not None:  # running inside a PyInstaller one-file binary
        return Path(meipass)
    # running from source: the repo root (engine/src/devboost/exec/ -> repo root)
    return Path(__file__).resolve().parents[4]


def self_argv() -> list[str]:
    """The argv prefix that starts this same devboost again (a re-run as another user).

    Frozen: the binary itself. From source: this interpreter and the CLI module, since
    the console script may not be on the other user's PATH.

    ``-P``, because ``python -m module`` would "prepend the current working directory"
    to ``sys.path`` (Python docs, ``sys.path``), and the caller's directory can be one
    where anybody may leave a ``devboost/`` package (/tmp, an account's home). The
    docs for ``-P``: "Don't prepend the potentially unsafe path sys._path0 to
    sys.path" (added in 3.11; this project needs 3.12). Callers also start the command
    from ``SAFE_CWD``.
    """
    if getattr(sys, "_MEIPASS", None) is not None:
        return [sys.executable]
    return [sys.executable, "-P", "-m", "devboost.cli.app"]


def resource_path(*parts: str) -> Path:
    return resource_root().joinpath(*parts)


def tsv_rows(*parts: str, min_cols: int = 3) -> list[list[str]]:
    """Columns of every data row in a bundled TAB-separated file (comments/blanks skipped).

    Shared by every reader of dev-boost's bundled TSVs (``data/fresh/*.tsv``,
    ``data/zed/*.tsv``, …): blank lines and lines starting with ``#`` are skipped, each
    remaining line is split on TAB, and rows with fewer than *min_cols* columns are dropped.
    """
    text = resource_path(*parts).read_text(encoding="utf-8")
    rows: list[list[str]] = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= min_cols:
            rows.append(cols)
    return rows


def injection_archive_path(arch: str) -> Path:
    """Resolve the Ventoy injection tarball (``devboost-<arch>.tar.gz``).

    In **source** mode the tarball lives in ``dist/`` at the repo root (built by
    ``scripts/build-bundle.sh``).  In **frozen** mode (PyInstaller one-file binary) the
    tarball is shipped *alongside* the binary — not bundled inside ``_MEIPASS`` — so we
    look next to ``sys.executable`` instead.

    The release process ships ``devboost-<arch>`` + ``devboost-<arch>.tar.gz`` + checksums
    as a pair; this function finds the tarball regardless of whether it lives in the bundle
    directory or in the working tree.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass is not None:
        # Frozen: tarball is shipped alongside the binary, not inside _MEIPASS.
        # resolve() so a launch via the ~/.local/bin/devboost symlink (get.sh) still
        # finds the tarball next to the *real* binary in ~/.local/share/devboost/bin.
        return Path(sys.executable).resolve().parent / f"devboost-{arch}.tar.gz"
    # Source: in the repo's dist/ directory (created by scripts/build-bundle.sh).
    return resource_root() / "dist" / f"devboost-{arch}.tar.gz"
