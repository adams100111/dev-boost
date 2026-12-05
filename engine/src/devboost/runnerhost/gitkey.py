"""The runner account's own SSH key for git (decision Q7).

The account gets a key of its own on the machine and the owner adds the public half
where the account should read from (for example a read-only deploy key per project). No
credential is copied.

The account is hostile after its first job, so root never opens a path in its home. A
child that has dropped to the account (``accounts/isolated.run_as_account``, the same
drop, scope and timeout as the bootstrap) makes the key when there is none and sends the
public file back. The relay cleans what a child prints before root sees it (a control
character becomes ``?``), which would hide exactly the bytes to refuse, so the child sends
the file as one line of hex and root checks the bytes themselves (``parse``) before any
of them is returned. What does not pass is never echoed.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import stat
from collections.abc import Sequence

from devboost.accounts import isolated as iso
from devboost.accounts.config import AccountsError
from devboost.core.errors import InstallError, UnsupportedOS
from devboost.core.osinfo import OsMap
from devboost.exec.executor import SYSTEM_PATH, AccountExecutor, RootExecutor
from devboost.exec.primitives import pkg
from devboost.model import Ctx
from devboost.runnerhost import Step

NAME = "git-key"

#: Where root looks for ``ssh-keygen``: the system's directories, never the account's.
KEYGEN_DIRS: tuple[str, ...] = tuple(SYSTEM_PATH.split(":"))
#: The package that brings ``ssh-keygen`` (on Fedora through its ``openssh`` dependency).
_OPENSSH = OsMap(fedora="openssh-clients", debian="openssh-client", arch="openssh")
_OPENSSH_FIX = OsMap(
    fedora="sudo dnf install -y openssh-clients",
    debian="sudo apt-get install -y openssh-client",
    arch="sudo pacman -S --needed openssh",
)

#: One line: the type, one base64 field of at most 128 characters, and an optional
#: comment of 1 to 64 printable ASCII characters. Bytes, with explicit classes only.
_LINE = re.compile(rb"ssh-ed25519 ([A-Za-z0-9+/]{1,126}={0,2})( [\x20-\x7e]{1,64})?\n?")
#: What that field decodes to for an ed25519 key: the type name, then 32 key bytes.
_BLOB_HEAD = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
_BLOB_LEN = len(_BLOB_HEAD) + 32

#: The most the child reads of the public file; the longest line ``parse`` takes is 206.
_MAX_READ = 512
_HEX = re.compile(rf"(?:[0-9a-f]{{2}}){{1,{_MAX_READ}}}")

#: The child's exit statuses (1 and 70 are ``run_as_account``'s own).
_KEPT, _CREATED, _KEYGEN_FAILED, _NO_PUB = 0, 10, 11, 12


def parse(raw: bytes) -> str:
    """The public key in *raw*, without its newline; empty when *raw* is anything but
    one well-formed ed25519 public key line."""
    m = _LINE.fullmatch(raw)
    if m is None:
        return ""
    try:
        blob = base64.b64decode(m.group(1), validate=True)
    except binascii.Error:
        return ""
    if len(blob) != _BLOB_LEN or not blob.startswith(_BLOB_HEAD):
        return ""
    return raw.rstrip(b"\n").decode("ascii")


def _find_keygen(search: Sequence[str]) -> str | None:
    for directory in search:
        path = os.path.join(directory, "ssh-keygen")
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _in_account(keygen: str, account: str, home: str) -> int:
    """Runs as the account: make the key when there is none, print the public file as
    hex. Everything it touches is the account's own to break."""
    ssh = os.path.join(home, ".ssh")
    key = os.path.join(ssh, "id_ed25519")
    os.makedirs(ssh, mode=0o700, exist_ok=True)
    code = _KEPT
    if not os.path.lexists(key):  # a dangling link counts as a key: never written through
        made = AccountExecutor().run(
            [keygen, "-q", "-t", "ed25519", "-N", "", "-C", f"{account}@runner", "-f", key]
        )
        if not made.ok:
            return _KEYGEN_FAILED
        code = _CREATED
    try:
        # No link is followed, and a FIFO put there cannot hold the read.
        fd = os.open(f"{key}.pub", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return _NO_PUB
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return _NO_PUB
        data = os.read(fd, _MAX_READ)
    finally:
        os.close(fd)
    print(data.hex())
    return code


def _needed(account: str, why: str, fix: str | None = None) -> tuple[Step, str]:
    if fix is None:
        fix = (
            f"sudo -u {account} -H sh -c 'rm -f ~/.ssh/id_ed25519.pub && ssh-keygen -y "
            "-f ~/.ssh/id_ed25519 > ~/.ssh/id_ed25519.pub', then run devboost runner again"
        )
    return Step(NAME, "needed", why, fix), ""


def ensure(
    ctx: Ctx, account: str, *, search: Sequence[str] = KEYGEN_DIRS
) -> tuple[Step, str]:
    """Give *account* an SSH key of its own when it has none; return the step and the
    public key (empty when there is none to show). *search* is where ``ssh-keygen`` is
    looked for."""
    if ctx.dry_run:
        return Step(NAME, "would-install", f"an SSH key for {account}, if it has none"), ""
    host = Ctx(os=ctx.os, ex=RootExecutor(ctx.ex), force=ctx.force)
    keygen = _find_keygen(search)
    if keygen is None:
        try:
            pkg.refresh_index_once(host)
            pkg.install(host, _OPENSSH)
        except (InstallError, UnsupportedOS):
            pass  # said below, with the command
        keygen = _find_keygen(search)
    if keygen is None:
        return _needed(
            account, "ssh-keygen is not on this machine and could not be installed",
            _OPENSSH_FIX.get(ctx.os) or "",
        )
    try:
        acct = iso.lookup(account)
        lines: list[str] = []
        scope = iso.slice_scope(host.ex, acct)
        if scope is not None:
            # A name of its own: the bootstrap's scope of this same process and account
            # may not be gone yet, and systemd refuses a second unit of one name.
            scope.unit = f"devboost-gitkey-{acct.uid}-{os.getpid()}.scope"
        code = iso.run_as_account(
            acct, lambda: _in_account(keygen, acct.name, acct.home),
            env=iso.account_env(acct, os.environ), timeout=iso.phase_timeout(),
            relay=lines.append,  # kept, never logged: the account's bytes
            scope=scope,
        )
    except AccountsError as exc:
        return _needed(account, str(exc), f"sudo devboost runner --name {account}")
    if code == _KEYGEN_FAILED:
        return _needed(
            account, f"ssh-keygen could not make a key in {account}'s ~/.ssh",
            f"sudo -u {account} -H ssh-keygen -t ed25519 -N '' -C {account}@runner "
            "-f ~/.ssh/id_ed25519",
        )
    if code == _NO_PUB:
        return _needed(account, f"{account} has a key but no readable ~/.ssh/id_ed25519.pub")
    if code not in (_KEPT, _CREATED):
        return _needed(
            account, f"could not work as {account} (status {code})",
            f"sudo devboost runner --name {account}",
        )
    key = ""
    if len(lines) == 1 and _HEX.fullmatch(lines[0]):
        key = parse(bytes.fromhex(lines[0]))
    if not key:
        return _needed(
            account,
            f"{account}'s ~/.ssh/id_ed25519.pub is not one ed25519 public key line "
            "(its content is not shown)",
        )
    if code == _CREATED:
        return Step(NAME, "installed", f"made a key for {account}"), key
    return Step(NAME, "ready", f"{account} already has a key"), key
