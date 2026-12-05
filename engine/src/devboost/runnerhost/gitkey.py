"""The runner account's own SSH key for git (decision Q7).

The account gets a key of its own on the machine and the owner adds the public half
where the account should read from (for example a read-only deploy key per project). No
credential is copied.

The account is hostile after its first job, so root never opens a path in its home and
never tells the owner to run anything as the account. A child that has dropped to the
account (``accounts/isolated.run_as_account``, the same drop and scope as the bootstrap,
with a short limit of its own) makes the key when there is none and derives the public
half from the private key (``ssh-keygen -y``); a public file in the home is never read.
The relay cleans what a child prints before root sees it (a control character becomes
``?``), which would hide exactly the bytes to refuse, so the child sends the line as hex
and root checks the bytes themselves (``parse``). Root returns a line it built: the
type, the checked key and its own comment. The status and the output are both the
account's to choose, so a key is returned only when both agree; nothing that came back
is ever echoed.
"""

from __future__ import annotations

import base64
import binascii
import itertools
import os
import re
import stat
import sys
import sysconfig
import time
from collections.abc import Sequence
from pathlib import Path

from devboost.accounts import isolated as iso
from devboost.accounts.config import AccountsError
from devboost.core.errors import InstallError, UnsupportedOS
from devboost.core.osinfo import OsMap
from devboost.exec.executor import (
    SYSTEM_PATH,
    AccountExecutor,
    RootExecutor,
    account_name_problem,
)
from devboost.exec.primitives import pkg
from devboost.model import Ctx
from devboost.runnerhost import Step

NAME = "git-key"

#: Where root looks for ``ssh-keygen``: the system's directories, never the account's.
KEYGEN_DIRS: tuple[str, ...] = tuple(SYSTEM_PATH.split(":"))
#: The package that ships ``ssh-keygen``. On Fedora that is ``openssh`` itself (its spec
#: lists ``%{_bindir}/ssh-keygen`` under the main ``%files``), not ``openssh-clients``.
_OPENSSH = OsMap(fedora="openssh", debian="openssh-client", arch="openssh")
_OPENSSH_FIX = OsMap(
    fedora="sudo dnf install -y openssh",
    debian="sudo apt-get install -y openssh-client",
    arch="sudo pacman -S --needed openssh",
)

#: Seconds the whole step may take as the account. It is a one-second job; a leftover
#: process of the account can stop the child, and must not hold root's run for long.
STEP_TIMEOUT = 60.0
#: Seconds each ``ssh-keygen`` call in the child may take (two calls, under the above).
KEYGEN_TIMEOUT = 20.0

#: What an ed25519 public key decodes to: the type name, then 32 key bytes (51 bytes,
#: so exactly 68 base64 characters with no padding).
_BLOB_HEAD = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
#: One line: the type, that field, and an optional tail of at most 64 printable ASCII
#: characters after one space (a comment), which is dropped. Bytes, explicit classes.
_LINE = re.compile(rb"ssh-ed25519 ([A-Za-z0-9+/]{68})(?: [\x20-\x7e]{0,64})?\n?")

#: The largest private key file ``ssh-keygen -y`` is given; an ed25519 one is about
#: 400 bytes. A larger file is not a usable key, and reading it is not waited for.
MAX_KEY_BYTES = 64 * 1024

#: The most the child sends back; the longest line ``parse`` takes is 146 bytes.
_MAX_SENT = 512
_HEX = re.compile(rf"(?:[0-9a-f]{{2}}){{1,{_MAX_SENT}}}")

#: The child's exit statuses (1 and 70 are ``run_as_account``'s own). The account can
#: make the child exit with any of them: none is trusted by itself.
_KEPT, _CREATED, _KEYGEN_FAILED, _UNUSABLE, _SSH_DIR, _STALLED = 0, 10, 11, 12, 13, 14

#: Makes each call's scope name its own (see ``ensure``).
_RUNS = itertools.count(1)


def parse(raw: bytes, comment: str) -> str:
    """The public key in *raw* as a line root builds itself: the type, the checked key
    field, and *comment* (root's own). Empty when *raw* is anything but one well-formed
    ed25519 public key line. Nothing after the key field is ever returned."""
    m = _LINE.fullmatch(raw)
    if m is None:
        return ""
    try:
        blob = base64.b64decode(m.group(1), validate=True)
    except binascii.Error:
        return ""
    if not blob.startswith(_BLOB_HEAD):
        return ""
    return f"ssh-ed25519 {base64.b64encode(blob).decode('ascii')} {comment}"


def _find_keygen(search: Sequence[str]) -> str | None:
    for directory in search:
        path = os.path.join(directory, "ssh-keygen")
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _in_account(keygen: str, account: str, home: str, limit: float) -> int:
    """Runs as the account: make the key when there is none, then print the public half
    of the private key as hex. Everything it touches is the account's own to break; an
    existing key file is never deleted or written over."""
    ex = AccountExecutor()
    ssh = os.path.join(home, ".ssh")
    key = os.path.join(ssh, "id_ed25519")
    try:
        os.makedirs(ssh, mode=0o700, exist_ok=True)
    except OSError:  # a file, a dangling link, a home it cannot write
        return _SSH_DIR
    code = _KEPT
    if not os.path.lexists(key):  # a dangling link counts as a key: never written through
        made = ex.run(
            [keygen, "-q", "-t", "ed25519", "-N", "", "-C", f"{account}@runner", "-f", key],
            timeout=limit,
        )
        if made.code == 124:
            return _STALLED
        if not made.ok:
            return _KEYGEN_FAILED
        code = _CREATED
    try:
        st = os.stat(key)
    except OSError:
        return _UNUSABLE
    # A directory, a FIFO (would block), or a file ssh-keygen would spend its time on.
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_KEY_BYTES:
        return _UNUSABLE
    # ssh-keygen(1): "-y  This option will read a private OpenSSH format file and print
    # an OpenSSH public key to stdout." It asks for a passphrase when the key has one;
    # here it has no terminal (setsid), stdin is /dev/null and the environment names no
    # askpass program, so it fails instead. The time limit covers what is left.
    shown = ex.run([keygen, "-y", "-f", key], timeout=limit)
    if shown.code == 124:
        return _STALLED
    fields = shown.stdout.split("\n", 1)[0].split(" ")
    if not shown.ok or len(fields) < 2 or fields[0] != "ssh-ed25519":
        return _UNUSABLE
    # Only the type and the key: the comment in the key file is not root's to show.
    print(" ".join(fields[:2]).encode("utf-8", "replace")[:_MAX_SENT].hex())
    return code


def _needed(why: str, fix: str = "", *, failed: bool = False) -> tuple[Step, str]:
    """No ``fix`` here ever runs anything as the account or touches its home: a process
    of the account on the owner's terminal is what this module refuses for itself.
    *failed*: this run tried to install the tool or make the key and that did not take."""
    return Step(NAME, "needed", why, fix, failed=failed), ""


def _caller_problem() -> str | None:
    """Why this process may not start a child that becomes an account, or None. The
    same conditions as the account bootstrap (``accounts/bootstrap``): root, and when
    frozen, the root-owned staged copy. A failure is the caller's bug."""
    if os.geteuid() != 0:
        return "the git key step must run as root (it was started without root)"
    if getattr(sys, "_MEIPASS", None) is not None:
        if not iso.runs_staged():
            return f"the git key step must run from the copy of devboost in {iso.STAGE_DIR}"
        try:
            iso.require_rooted(Path(sys.executable).resolve())
        except AccountsError as exc:
            return str(exc)
    return None


def _code_paths() -> list[Path]:
    """What the child may still load after the drop: the code part of
    ``iso.bundle_paths`` (this step reads no profile and no bundled data)."""
    unpack = getattr(sys, "_MEIPASS", None)
    if unpack is not None:
        return [Path(unpack), Path(sys.executable).resolve()]
    return [
        Path(iso.__file__).resolve().parent.parent,
        *(Path(sysconfig.get_paths()[k]) for k in ("purelib", "stdlib")),
    ]


def ensure(
    ctx: Ctx, account: str, *, search: Sequence[str] = KEYGEN_DIRS
) -> tuple[Step, str]:
    """Give *account* an SSH key of its own when it has none; return the step and the
    public key (empty when there is none to show). *search* is where ``ssh-keygen`` is
    looked for."""
    problem = account_name_problem(account)
    if problem is not None:  # before the name goes anywhere, a message included
        return _needed(f"the git key step was given no usable account name ({problem})")
    if ctx.dry_run:
        return Step(NAME, "would-install", f"an SSH key for {account}, if it has none"), ""
    problem = _caller_problem()
    if problem is not None:
        return _needed(problem)  # before anything is installed or forked
    try:  # what can refuse, before a package is installed for a step that cannot run
        acct = iso.lookup(account)
        env = iso.account_env(acct, os.environ)
        iso.open_unpack_dir()
        iso.require_readable(acct, _code_paths(), env=env)
    except AccountsError as exc:
        return _needed(str(exc))
    host = Ctx(os=ctx.os, ex=RootExecutor(ctx.ex), force=ctx.force)
    keygen = _find_keygen(search)
    refused, tried = "", False
    if keygen is None:
        try:
            pkg.refresh_index_once(host)
            with pkg.keeping_services():
                pkg.install(host, _OPENSSH)
            tried = True
        except pkg.WouldChangeInstalled as exc:
            # Refused before it was tried, to leave what is installed alone: the
            # owner's call, not a change of this run's that did not take.
            refused = f": installing it {exc.reason}, so nothing was installed"
        except InstallError:
            tried = True  # said below, with the command
        except UnsupportedOS:
            pass  # no package manager known here: nothing was tried
        keygen = _find_keygen(search)
    if keygen is None:
        return _needed(
            f"ssh-keygen is not on this machine and could not be installed{refused}",
            _OPENSSH_FIX.get(ctx.os) or "",
            failed=tried,
        )
    limit, each = STEP_TIMEOUT, KEYGEN_TIMEOUT
    lines: list[str] = []
    fired = f"the {each:.0f}s limit of one ssh-keygen call"  # the child's own report
    started = time.monotonic()  # the clock of the stall check: nothing before the child
    try:
        code = iso.run_as_account(
            acct, lambda: _in_account(keygen, acct.name, acct.home, each),
            env=env, timeout=limit,
            relay=lines.append,  # kept, never logged: the account's bytes
            # A name of its own. The bootstrap's scope of this process and account, or
            # an earlier call's, may not be gone yet (its kill is not waited for), and
            # systemd refuses to start a second unit under a name still in use; the
            # pid in the name does not tell two calls of one process apart.
            scope=iso.slice_scope(
                host.ex, acct, unit_prefix=f"devboost-gitkey-{next(_RUNS)}"
            ),
        )
    except AccountsError as exc:
        if time.monotonic() - started < limit:
            return _needed(str(exc))
        code, fired = _STALLED, f"the {limit:.0f}s limit of the whole step"
    stalled = (
        f"{account}'s own processes stalled the key step (it was stopped at {fired}); "
        "nothing was returned"
    )
    unusable = (
        f"{account}'s ~/.ssh/id_ed25519 is not a usable key (an ed25519 private key "
        "without a passphrase) and was left as it is. A new key needs that file gone: "
        f"remove it from a job running as {account}, or delete and recreate the "
        "account with `devboost accounts delete`"
    )
    failures = {
        _STALLED: stalled,
        _UNUSABLE: unusable,
        _SSH_DIR: (
            f"{account}'s ~/.ssh is not a directory it can use (a file, a link to "
            "nothing, or a home it cannot write) and was left as it is"
        ),
        _KEYGEN_FAILED: f"ssh-keygen could not make a key in {account}'s ~/.ssh",
    }
    if code in failures:
        # A stall and a keygen that failed are changes this run tried; a key or a
        # directory found unusable was found, and left alone.
        return _needed(failures[code], failed=code in (_STALLED, _KEYGEN_FAILED))
    if code not in (_KEPT, _CREATED):
        return _needed(f"could not work as {account} (status {code})")
    key = ""
    if len(lines) == 1 and _HEX.fullmatch(lines[0]):
        key = parse(bytes.fromhex(lines[0]), f"{account}@runner")
    if not key:
        return _needed(
            f"what the key step sent back as {account} is not one ed25519 public key "
            "line (it is not shown)"
        )
    if code == _CREATED:
        return Step(NAME, "installed", f"made a key for {account}"), key
    return Step(NAME, "ready", f"{account} already has a key"), key
