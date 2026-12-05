"""Low-level, idempotent user operations. Every effect goes through ctx.ex.run."""

from __future__ import annotations

import itertools
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable

from devboost.accounts import isolated as iso
from devboost.core import log
from devboost.exec.executor import (
    DemotingExecutor,
    FakeExecutor,
    RootExecutor,
    account_name_problem,
    system_scoped,
    system_sh,
)
from devboost.model import Ctx


def exists(ctx: Ctx, user: str) -> bool:
    return ctx.ex.run(["getent", "passwd", user]).ok


def uid_of(ctx: Ctx, user: str) -> int:
    res = ctx.ex.run(["id", "-u", user])
    text = res.stdout.strip()
    if not res.ok or not text.isdigit():
        raise AccountsError(f"could not read the uid of {user!r} (id exit {res.code})")
    return int(text)


#: login.defs(5): "The default value for UID_MIN (resp. UID_MAX) is 1000 (resp. 60000)."
_DEFAULT_UID_MIN = 1000


def uid_min(ctx: Ctx) -> int:
    """The lowest uid of a regular user here: ``UID_MIN`` of /etc/login.defs, else 1000."""
    res = ctx.ex.run(["grep", "-E", "^[[:space:]]*UID_MIN[[:space:]]", "/etc/login.defs"])
    fields = res.stdout.split()
    try:
        return int(fields[1], 0) if res.ok else _DEFAULT_UID_MIN
    except (IndexError, ValueError):
        return _DEFAULT_UID_MIN


def system_account_reason(ctx: Ctx, user: str) -> str | None:
    """Why *user* is a system account dev-boost does not manage, or None when it is not."""
    if user == "root":
        return "root is the superuser"
    if not exists(ctx, user):
        return None
    uid, floor = uid_of(ctx, user), uid_min(ctx)
    return f"its uid {uid} is below this system's UID_MIN ({floor})" if uid < floor else None


def admin_group(ctx: Ctx) -> str:
    return "wheel" if ctx.ex.run(["getent", "group", "wheel"]).ok else "sudo"


def ensure_user(ctx: Ctx, user: str, *, shell: str, home: str | None = None) -> None:
    if not exists(ctx, user):
        argv = ["useradd", "-m", "-s", shell]
        if home is not None:
            argv += ["-d", home]
        argv.append(user)
        res = ctx.ex.run(argv, sudo=True)
        if not res.ok:
            raise AccountsError(f"useradd failed for {user!r} (exit {res.code})")
    elif _login_shell(ctx, user) != shell:
        # A shell (or lock_shell) changed in users.toml has to reach the account that
        # already exists: useradd only ran the first time.
        res = ctx.ex.run(["usermod", "-s", shell, user], sudo=True)
        if not res.ok:
            raise AccountsError(f"could not set the shell of {user!r} (usermod exit {res.code})")
    if home is not None:
        # A home given by path was made by root before the user existed (the btrfs
        # subvolume), and `useradd -m` leaves a directory that already exists as it is.
        # The name is an entry of the root-owned parent, so the account cannot swap it;
        # -h changes a link itself, never what it points at.
        own = ctx.ex.run(["chown", "-h", f"{user}:", home], sudo=True)
        if not own.ok:
            raise AccountsError(f"could not hand {home} to {user!r} (exit {own.code})")


def _login_shell(ctx: Ctx, user: str) -> str | None:
    """The shell in *user*'s passwd entry, or None when the entry cannot be read."""
    fields = ctx.ex.run(["getent", "passwd", user]).stdout.strip().split(":")
    return fields[6] if len(fields) == 7 else None


#: Runs as the account (``DemotingExecutor.run_script``, or root's own child that has
#: become the account); the keys arrive on stdin.
#: ``$HOME`` is the passwd home (``sudo -H``, ``account_env``), wherever that is. The
#: keys go to a new file that is then renamed over ``authorized_keys``: a FIFO or a link
#: the account put under that name is replaced, never opened or followed. A directory
#: there is refused (``mv`` would move the file into it).
_WRITE_KEYS = (
    'umask 077; d="$HOME/.ssh"; mkdir -p "$d" && chmod 700 "$d" || exit 1; '
    'if [ -d "$d/authorized_keys" ]; then '
    'echo "$d/authorized_keys is a directory" >&2; exit 1; fi; '
    'tmp=$(mktemp "$d/authorized_keys.XXXXXX") || exit 1; '
    'cat > "$tmp" && chmod 600 "$tmp" && mv -f "$tmp" "$d/authorized_keys" && exit 0; '
    'rm -f "$tmp"; exit 1'
)
#: Seconds the key write may take. It works in a directory the account owns.
_KEYS_TIMEOUT = 30.0


def set_authorized_keys(ctx: Ctx, user: str, keys: tuple[str, ...]) -> None:
    """Write *keys* to the account's ``~/.ssh/authorized_keys``, as the account.

    The account owns ``~/.ssh`` and can put any link there. Root writing or chowning by
    path would follow it (`authorized_keys -> /etc/shadow`); the account's own write is
    held to the account's rights by the kernel. Keys go on stdin, never in argv.

    The file holds exactly *keys*: with none, it is emptied, so a key taken out of
    users.toml stops working.

    A process that is root needs no ``sudo`` for it (a root login on a minimal host has
    none): a child of its own becomes the account and runs the same script
    (``_write_keys_dropped``). An admin's process goes through ``sudo --user``.

    Raises ``AccountsError`` when the write fails or does not finish in time. The
    account can make it fail, so callers run it after everything root enforces.
    """
    data = "".join(f"{key}\n" for key in keys)
    if _drops_itself(ctx):
        code, said = _write_keys_dropped(ctx, user, data)
    else:
        res = DemotingExecutor(ctx.ex, user).run_script(
            _WRITE_KEYS, stdin=data, timeout=_KEYS_TIMEOUT
        )
        code, said = res.code, res.stderr
    if code != 0:
        # What was said is the account's to write: cleaned and capped before it is shown.
        shown = log.printable(said.strip(), limit=300, one_line=True)
        detail = shown or f"exit {code}"
        raise AccountsError(f"could not write ~/.ssh/authorized_keys as {user!r}: {detail}")


def _drops_itself(ctx: Ctx) -> bool:
    """Does this process write the keys through a child of its own that becomes the
    account, instead of through ``sudo --user``?

    Root does. A recording fake starts nothing, so it keeps the one recorded command.
    The frozen binary outside ``STAGE_DIR`` (`sudo devboost accounts …` from an admin's
    home) keeps sudo while the machine has one: the account cannot read that file, so a
    child that became it could load no code it had not loaded already. `devboost
    runner` always runs from the staged copy by then (``cli/runner._restage``).
    """
    if os.geteuid() != 0 or isinstance(ctx.ex, FakeExecutor):
        return False
    elsewhere = getattr(sys, "_MEIPASS", None) is not None and not iso.runs_staged()
    return not (elsewhere and system_scoped(ctx.ex).which("sudo"))


#: Numbers the key writes of this process: each one's scope has a name of its own (an
#: earlier one's may not be gone yet, and systemd starts no second unit under its name).
_KEY_WRITES = itertools.count(1)


def _write_keys_dropped(ctx: Ctx, user: str, data: str) -> tuple[int, str]:
    """Run ``_WRITE_KEYS`` in a child that has become *user* for good
    (``isolated.run_as_account``); (its exit status, what it printed).

    The same drop and the same scope as the account's bootstrap and its git key: the
    kernel holds the write to the account's rights, no program of another package
    stands between root and the account, and the shell and its helpers run in a scope
    of ``user-<uid>.slice``. They run as the account, so a process the account left
    running may be able to attach to them (ptrace) and make them start others: in the
    scope those are held by the account's caps, and all of them are killed with it when
    the write is over. On a host without systemd the child's process group is killed
    instead (``run_as_account``), which also ends a helper left blocked on a FIFO when
    the time limit fired.
    """
    acct = iso.lookup(user)
    argv = system_sh(_WRITE_KEYS)
    payload = data.encode("utf-8")

    def write() -> int:
        # As the account. Only what was loaded before the fork: bytes in, nothing decoded.
        try:
            done = subprocess.run(argv, input=payload, timeout=_KEYS_TIMEOUT, check=False)  # noqa: S603
        except subprocess.TimeoutExpired:
            return 124
        return done.returncode if 0 <= done.returncode < 256 else 1

    said: list[str] = []
    code = iso.run_as_account(
        acct, write, env=iso.account_env(acct, os.environ),
        timeout=_KEYS_TIMEOUT + 10, relay=said.append,
        scope=iso.slice_scope(
            RootExecutor(ctx.ex), acct, unit_prefix=f"devboost-keys-{next(_KEY_WRITES)}"
        ),
    )
    return code, " ".join(said) or ("timed out" if code == 124 else "")


def set_password(ctx: Ctx, user: str, password: str) -> None:
    ctx.ex.run(["chpasswd"], sudo=True, stdin=f"{user}:{password}\n")


def lock(ctx: Ctx, user: str) -> None:
    """No login of any kind: the password is locked and the account has expired.
    Raises when usermod fails: "locked" is what callers go on to rely on.

    An account that has no password (``_no_password``: key-only) has nothing to lock:
    only the expiry, which stops every kind of login, is set, and its password field
    stays as it is. An entry that cannot be read gets the password lock too.
    """
    mark = [] if _no_password(_shadow(ctx, user)) else ["-L"]
    res = ctx.ex.run(["usermod", *mark, "--expiredate", "1", user], sudo=True)
    if not res.ok:
        raise AccountsError(f"could not lock {user!r} (usermod exit {res.code})")


def _shadow(ctx: Ctx, user: str) -> tuple[str, str] | None:
    """(the password field, the expiry date field) of *user*'s shadow entry, read by
    root; None when the entry cannot be read.

    shadow(5): nine fields, "encrypted password" the second and "account expiration
    date ... expressed as the number of days since Jan 1, 1970" the eighth.
    """
    res = system_scoped(ctx.ex).run(["getent", "shadow", user], sudo=True)
    fields = res.stdout.strip().split(":")
    if not res.ok or len(fields) != 9 or fields[0] != user:
        return None
    return fields[1], fields[7]


def _no_password(entry: tuple[str, str] | None) -> bool:
    """Does the entry say the account has no password: a field with something in it
    and no hash (`!`, `!!`, `*`, `!*`: what a key-only account has)? ``lock`` and
    ``unlock`` leave such a field exactly as it is. False for an entry that was not
    read, and for an empty field: ``lock`` gives that one the password lock, and
    ``unlock`` then finds the mark alone there and leaves it (an empty password is not
    put back)."""
    return entry is not None and entry[0] != "" and entry[0].lstrip("!") in ("", "*")


def lock_state(ctx: Ctx, user: str) -> tuple[bool, str] | None:
    """(is the password locked, the expiry date field) of *user*'s shadow entry, read
    by root; None when the entry cannot be read.

    shadow(5): "A password field which starts with an exclamation mark means that the
    password is locked." Locked is a password that is there, behind the mark: a field
    with no hash after it (`!`, `!!`, `!*`; a key-only account) holds no password,
    which is nothing anybody locked. These are the two things ``lock`` sets.
    """
    entry = _shadow(ctx, user)
    if entry is None:
        return None
    return entry[0].lstrip("!") not in (entry[0], "", "*"), entry[1]


def unlock(ctx: Ctx, user: str, *, password: bool = True, expire: str = "") -> None:
    """Undo ``lock``. ``usermod -U`` can refuse an account that would be left with no
    password at all (a key-only account that was never locked), so only the expiry,
    which is what stops every kind of login, is checked.

    The defaults open the account. A caller that locked an account it found locked
    (``lock_state``) passes what it found: *password* False leaves the password
    locked, and *expire* is the expiry date to put back. An account that has no
    password (``_no_password``) was not given a password lock by ``lock``, so none is
    taken off: its field stays as it is. What is relied on of
    ``usermod -e``: a number is taken as a count of days since 1970-01-01 (the form the
    shadow entry holds), and an empty string clears the expiry.
    """
    if password and not _no_password(_shadow(ctx, user)):
        ctx.ex.run(["usermod", "-U", user], sudo=True)
    res = ctx.ex.run(["usermod", "-e", expire, user], sudo=True)
    if not res.ok:
        raise AccountsError(f"could not unlock {user!r} (usermod exit {res.code})")


#: Seconds ``end_processes`` keeps killing before it gives up and raises.
_END_TIMEOUT = 30.0
#: pgrep(1) selects by effective (``-u``) and by real (``-U``) user id; a set-user-ID
#: program the account started has only the real one. Both are asked and both are killed.
_BY_UID = ("-u", "-U")
_SUBUID = "/etc/subuid"


def has_processes(ctx: Ctx, uid: int) -> bool:
    """Does any process run with *uid* as its effective or real user id?

    Asked by root, on the system PATH: on a /proc mounted with ``hidepid`` a user sees
    only its own processes, and an unprivileged pgrep would answer "none".

    pgrep(1), EXIT STATUS: "0 One or more processes matched the criteria ... 1 No
    processes matched". Any other status is an error here, never "none".

    Status 1 alone proves nothing: sudo(8), EXIT VALUE, "if there is a
    configuration/permission problem or if the given command cannot be executed, sudo
    exits with a value of 1". So ``end_processes`` does not rest on this answer: root's
    process table (``_others_of``, which raises when it cannot be read) says it too.
    """
    root = system_scoped(ctx.ex)
    for by in _BY_UID:
        res = root.run(["pgrep", by, str(uid)], sudo=True)
        if res.code == 0:
            return True
        if res.code != 1:
            raise AccountsError(
                f"could not list the processes of uid {uid} (pgrep exit {res.code})"
            )
    return False


def subuid_ranges(ctx: Ctx, user: str, uid: int) -> list[range]:
    """The subordinate uids of the account: what its rootless containers run under.

    subuid(5) (its wording as remembered, not fetched): each line of /etc/subuid has
    three fields delimited by colons, "login name or UID", "numerical subordinate user
    ID", "numerical subordinate user ID count". An account can have several lines, by
    name or by uid. Read by root. No file means no range; a file or a line of the
    account that cannot be read raises, it is never taken for "no range".
    """
    root = system_scoped(ctx.ex)
    res = root.run(["cat", _SUBUID], sudo=True)
    if not res.ok:
        if root.run(["test", "-e", _SUBUID], sudo=True).ok:
            raise AccountsError(f"could not read {_SUBUID} (cat exit {res.code})")
        return []
    ranges: list[range] = []
    for line in res.stdout.splitlines():
        fields = line.strip().split(":")
        if fields[0] not in (user, str(uid)):
            continue
        if len(fields) != 3 or not (fields[1].isdigit() and fields[2].isdigit()):
            raise AccountsError(f"could not read the line of {user!r} in {_SUBUID}")
        ranges.append(range(int(fields[1]), int(fields[1]) + int(fields[2])))
    return ranges


def _in_slice(cgroup: str, uid: int) -> bool:
    """Is a process with this ``ps -o cgroup=`` value in ``user-<uid>.slice``?

    On the unified hierarchy the value is one entry, ``0::<path>``, and the slice is at
    one fixed place: ``/user.slice/user-<uid>.slice``. Only that prefix counts. An
    account can make control groups of any name below its own (its user manager's are
    delegated to it), so a ``user-<uid>.slice`` further down the path is another
    account's doing and must not hold up this one's kill.

    Anything else is a host with version 1 hierarchies: ps joins their entries with
    commas, which a control-group name can hold too, so no entry after the first can be
    told apart. There the name anywhere in the path still counts: too many, never too few.
    """
    if cgroup.startswith("0::"):
        slice_path = f"/user.slice/user-{uid}.slice"
        return cgroup[3:] == slice_path or cgroup[3:].startswith(slice_path + "/")
    return f"user-{uid}.slice" in cgroup.split("/")


def _others_of(ctx: Ctx, uid: int, ranges: list[range]) -> tuple[bool, set[int], int]:
    """What root's process table shows of the account: whether a process has its uid
    (effective or real), the subordinate uids in use, and the number of processes in
    its slice under any other uid.

    One listing by root. ps(1): "-e Select all processes"; "-o format User-defined
    format ... If all column headers are empty (ps -o pid= -o comm=) then the header
    line will not be output ... Use multiple -o options when in doubt"; "-w Wide
    output. Use this option twice for unlimited width" (a cut control-group path would
    read as "not in the slice"); ``euid``, ``ruid`` and ``cgroup`` are standard format
    specifiers. A listing that fails, is
    empty (ps lists at least itself) or has a line that cannot be read raises.
    """
    res = system_scoped(ctx.ex).run(
        ["ps", "-ww", "-e", "-o", "pid=", "-o", "euid=", "-o", "ruid=", "-o", "cgroup="],
        sudo=True,
    )
    lines = [line.split(None, 3) for line in res.stdout.splitlines() if line.strip()]
    if not res.ok or not lines or any(
        len(f) < 3 or not (f[1].isdigit() and f[2].isdigit()) for f in lines
    ):
        raise AccountsError(f"could not read the process table (ps exit {res.code})")
    own = False
    subs: set[int] = set()
    in_slice = 0
    for fields in lines:
        ids = {int(fields[1]), int(fields[2])}
        mine = {i for i in ids if any(i in r for r in ranges)}
        subs |= mine
        own = own or uid in ids
        cgroup = fields[3] if len(fields) == 4 else ""
        if not mine and uid not in ids and _in_slice(cgroup, uid):
            in_slice += 1
    return own, subs, in_slice


def end_processes(
    ctx: Ctx,
    user: str,
    uid: int,
    *,
    timeout: float | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> None:
    """End every session and process of *user*, and prove that none is left.

    ``loginctl terminate-user`` first (logind stops the sessions and the user manager);
    its result is not relied on. Then, again and again, because a process that forks
    between the listing and the signal survives one round:

    - SIGKILL to the account's slice. systemctl(1), ``--kill-whom=``: "select whether
      to kill only the main process, the control process, all processes in the unit's
      control group or all processes of the unit ... If omitted, defaults to all". The
      slice's control group holds the account's sessions and its user manager, whatever
      uid a process there runs as: a root shell the account started through sudo before
      the right was removed is in its session. A slice with no session is not loaded
      and the command fails; that only matters when something is found there below.
    - SIGKILL by numeric uid, effective and real: processes outside the slice (started
      through cron, ``at`` or a container) are not logind's.
    - SIGKILL by each subordinate uid in use (``subuid_ranges``), by uid like the rest:
      a pid from a listing may belong to another process by the time it is signalled.

    The proof is root's own listing: no process with the uid (in the process table,
    ``_others_of``, and for pgrep, ``has_processes``), none under a subordinate uid and
    none of any other uid in the slice.
    Raises ``AccountsError`` when something is still there after *timeout* seconds: the
    caller must not go on as if the account were quiet.
    """
    timeout = _END_TIMEOUT if timeout is None else timeout
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    root = system_scoped(ctx.ex)
    root.run(["loginctl", "terminate-user", user], sudo=True)
    ranges = subuid_ranges(ctx, user, uid)
    deadline = clock() + timeout
    while True:
        slice_kill = root.run(
            ["systemctl", "kill", "--signal=SIGKILL", f"user-{uid}.slice"], sudo=True
        )
        for by in _BY_UID:
            root.run(["pkill", "-KILL", by, str(uid)], sudo=True)
        listed, subs, in_slice = _others_of(ctx, uid, ranges)
        for sub in sorted(subs):
            for by in _BY_UID:
                root.run(["pkill", "-KILL", by, str(sub)], sudo=True)
        own = has_processes(ctx, uid) or listed
        if not (own or subs or in_slice):
            return
        if clock() >= deadline:
            left = [
                *(["under its own uid"] if own else []),
                *([f"under {len(subs)} of its subordinate uids"] if subs else []),
                *(
                    [f"{in_slice} of other users in user-{uid}.slice "
                     f"(systemctl kill exit {slice_kill.code})"]
                    if in_slice else []
                ),
            ]
            raise AccountsError(
                f"{user} (uid {uid}) still has processes after {timeout:.0f}s of SIGKILL: "
                + ", ".join(left)
            )
        sleep(0.2)


def delete(ctx: Ctx, user: str) -> str | None:
    """``userdel -r``, judged by whether the account is gone, then by its exit status.

    Raises when the account is still there. userdel(8) also exits non-zero after it has
    removed the passwd entry ("12  can't remove home directory"): the account is gone
    then, and what userdel said is returned for the caller to report once it has
    finished its own clean-up. None when userdel had nothing to say.
    """
    res = ctx.ex.run(["userdel", "-r", user], sudo=True)
    said = log.printable(res.stderr.strip(), limit=300, one_line=True)
    if exists(ctx, user):
        if res.ok:
            raise AccountsError(f"{user!r} still exists after userdel")
        raise AccountsError(f"userdel failed for {user!r} (exit {res.code}) {said}".rstrip())
    return None if res.ok else f"userdel -r {user} ended with exit {res.code} {said}".rstrip()


def enable_linger(ctx: Ctx, user: str) -> None:
    ctx.ex.run(["loginctl", "enable-linger", user], sudo=True)


def disable_linger(ctx: Ctx, user: str) -> None:
    ctx.ex.run(["loginctl", "disable-linger", user], sudo=True)


# ---------------------------------------------------------------------------
# Privilege tiers: admin group + visudo-validated sudoers drop-in
# ---------------------------------------------------------------------------

from devboost.accounts.config import (  # noqa: E402
    AccountsError,
    Privilege,
    sudo_command_problem,
)

_STAGE = "/etc/sudoers.d/.devboost-stage"


#: The groups the stock sudoers of the supported distros give sudo to: ``wheel`` (Fedora,
#: Arch) and ``sudo`` (Debian, Ubuntu). A host can have both.
ADMIN_GROUPS = ("wheel", "sudo")


def groups_of(ctx: Ctx, user: str) -> set[str]:
    """The account's groups as the system's own ``id`` reports them (system PATH).

    A read that fails raises: "in no group" must never be a guess.
    """
    res = system_scoped(ctx.ex).run(["id", "-nG", user])
    if not res.ok:
        raise AccountsError(f"could not read the groups of {user!r} (id exit {res.code})")
    return set(res.stdout.split())


def in_admin_group(ctx: Ctx, user: str) -> bool:
    return bool(groups_of(ctx, user) & set(ADMIN_GROUPS))


def remove_from_groups(
    ctx: Ctx, user: str, groups: Iterable[str], *, hold: Callable[[], None] | None = None
) -> list[str]:
    """Take *user* out of each of *groups* it is in; return the ones it was taken out of.

    The membership is read before and after. A group the account is still in afterwards
    raises ``AccountsError``; nothing is reported for a group it was never in. *hold* is
    called once there is a group to take away, before the first one goes.
    """
    wanted = list(groups)
    before = groups_of(ctx, user)
    removed = [g for g in wanted if g in before]
    if removed and hold is not None:
        hold()
    for group in removed:
        ctx.ex.run(["gpasswd", "-d", user, group], sudo=True)
    if removed:
        left = [g for g in removed if g in groups_of(ctx, user)]
        if left:
            raise AccountsError(f"{user} is still in {', '.join(left)} after gpasswd -d")
    return removed


def add_admin_group(ctx: Ctx, user: str) -> None:
    res = ctx.ex.run(["usermod", "-aG", admin_group(ctx), user], sudo=True)
    if not res.ok:
        raise AccountsError(f"failed adding {user!r} to admin group (exit {res.code})")


def remove_admin_group(
    ctx: Ctx, user: str, *, hold: Callable[[], None] | None = None
) -> list[str]:
    """Out of every admin group this host has; the groups it was really taken out of."""
    return remove_from_groups(ctx, user, ADMIN_GROUPS, hold=hold)


_NOT_ALLOWED = "is not allowed to run sudo"
#: The rules every sudo reads. Where the file is there, some sudo may be too.
_SUDOERS = "/etc/sudoers"
_MAY_RUN = "may run the following commands"


def sudo_rights(ctx: Ctx, user: str) -> list[str] | None:
    """What sudo itself says *user* may run, one entry per rule; None when unreadable.

    ``sudo -l -U user``, asked by root. sudo(8): "-U user ... Used in conjunction with
    the -l option to list the privileges for user instead of for the invoking user", and
    "If the -l option was specified without a command, sudo will exit with a value of 0
    if the user is allowed to run sudo". sudo-rs exits 1 for a user with no rule. So the
    exit status alone decides nothing here: the answer is the list under "may run the
    following commands", or the sentence "is not allowed to run sudo"; anything else is
    None ("could not check"), never "no rights". One exception: where the machine has no
    sudo at all (the command is not found, neither ``sudo`` nor ``sudo-rs`` is on the
    system PATH, and there is no /etc/sudoers for one to read), nobody has sudo rights,
    and that is said. A sudo under another name, or its rules without it, is "could not
    check".
    """
    res = ctx.ex.run(["sudo", "-n", "-l", "-U", user], sudo=True)
    system = system_scoped(ctx.ex)
    if (
        res.code == 127
        and not (system.which("sudo") or system.which("sudo-rs"))
        and not os.path.lexists(_SUDOERS)
    ):
        # A root login on a host without the sudo package: there is no sudo to give
        # anybody a right, and no sudoers file that is read.
        log.info(f"{user}: this machine has no sudo, so the account has no sudo rights")
        return []
    lines = res.stdout.splitlines()
    start = next((i for i, ln in enumerate(lines) if _MAY_RUN in ln), None)
    if start is not None:
        return [ln.strip() for ln in lines[start + 1:] if ln.strip()]
    if _NOT_ALLOWED in res.stdout or _NOT_ALLOWED in res.stderr:
        return []
    return None


def sudoers_path(user: str) -> str:
    # sudoers(5) skips "file names that end in '~' or contain a '.' character", so a
    # dot in the name is written as %2E; '%' is in no account name, so no two names
    # share a file, and a name without a dot keeps the path it always had.
    return f"/etc/sudoers.d/devboost-{user.replace('.', '%2E')}"


def sudoers_content(
    user: str, privilege: Privilege, sudo_commands: tuple[str, ...]
) -> str | None:
    """The drop-in for *user*: the sudoers user of the line, a name or a ``#uid``.

    ``apply_user`` passes ``#<uid>``: sudoers reads an upper-case name as an alias and
    ``ALL`` as every user, and a uid is neither.
    """
    if privilege in ("none", "full"):
        return None
    if privilege == "nopasswd":
        return f"{user} ALL=(ALL) NOPASSWD: ALL\n"
    # allowlist
    cmds = ", ".join(sudo_commands)
    return f"{user} ALL=(ALL) NOPASSWD: {cmds}\n"


#: A name sudoers reads as an alias, never as a user (sudoers(5), "NAME ::=
#: [A-Z]([A-Z][0-9]_)*"): a line that starts with it grants the account nothing.
_ALIAS = re.compile(r"[A-Z][A-Z0-9_]*")


def own_grant(dropin: str, uid: int, name: str) -> tuple[str, ...] | None:
    """The commands *dropin* grants the account, read only from dev-boost's own format:
    ``()`` for no text at all, None for any other text (what it grants is not known).

    The whole text has to be the one line ``sudoers_content`` writes, for this account:
    ``#<uid> ALL=(ALL) NOPASSWD: <commands>``, or the same line with the account's name
    (what 1.4.0 wrote), then at most one line break. The commands are ``ALL`` alone, or
    commands that could be stored (``sudo_command_problem``) joined by ", " and without
    a ``#``, which starts a comment in sudoers. A comment, a second line, another user,
    host or run-as user, or anything else is not read as a grant.
    """
    if not dropin:
        return ()
    # ``Defaults`` starts a line of settings, never a user's rule (sudoers(5),
    # "Default_Type ::= 'Defaults' | ..."; it gives that one spelling).
    named = () if _ALIAS.fullmatch(name) or name == "Defaults" else (name,)
    for who in (f"#{uid}", *named):
        line = dropin.removeprefix(f"{who} ALL=(ALL) NOPASSWD: ")
        if line == dropin:
            continue
        commands = tuple(line.removesuffix("\n").split(", "))
        if commands == ("ALL",) or not any(
            "#" in c or sudo_command_problem(c) for c in commands
        ):
            return commands
    return None


def write_sudoers(ctx: Ctx, user: str, content: str) -> None:
    """Stage -> validate with visudo -> fix mode/owner -> atomic move. Raise on invalid."""
    ctx.ex.run(["tee", _STAGE], sudo=True, stdin=content)
    if not ctx.ex.run(["visudo", "-cf", _STAGE], sudo=True).ok:
        ctx.ex.run(["rm", "-f", _STAGE], sudo=True)
        raise AccountsError(f"sudoers content for {user!r} failed visudo validation")
    ctx.ex.run(["chown", "root:root", _STAGE], sudo=True)
    ctx.ex.run(["chmod", "0440", _STAGE], sudo=True)
    ctx.ex.run(["mv", "-f", _STAGE, sudoers_path(user)], sudo=True)


def remove_sudoers(ctx: Ctx, user: str) -> None:
    ctx.ex.run(["rm", "-f", sudoers_path(user)], sudo=True)


def read_sudoers(ctx: Ctx, user: str) -> str:
    """The text of *user*'s drop-in, empty when there is none. A file that is there and
    cannot be read raises: it is never taken for "no drop-in", which callers go on to
    remove or to leave unwritten."""
    path = sudoers_path(user)
    res = ctx.ex.run(["cat", path], sudo=True)
    if res.ok:
        return res.stdout
    if ctx.ex.run(["test", "-e", path], sudo=True).ok:
        raise AccountsError(f"could not read {path} (cat exit {res.code})")
    return ""


_SUDOERS_UID = re.compile(r"#([0-9]+)\s")


def _stale_sudoers(ctx: Ctx) -> tuple[list[str], list[str]]:
    """(the names whose dev-boost drop-in is dev-boost's own line for a uid that is no
    longer their account's, the paths of the files that start with such a uid and are
    not that line).

    A drop-in names its account by uid (``sudoers_content``). When the account was
    removed outside dev-boost, the file stays, and the next user to get that uid gets
    its sudo. Only a file whose whole text is the one line dev-boost writes for the uid
    it names (``own_grant``) is dev-boost's to remove: with a second rule or a comment
    in it, somebody else wrote there. A file whose name is not an account name, that
    does not start with a ``#uid``, or that cannot be read is not dev-boost's to judge
    and is left alone.
    """
    found = ctx.ex.run(
        ["find", "/etc/sudoers.d", "-maxdepth", "1", "-type", "f", "-name", "devboost-*"],
        sudo=True,
    )
    stale: list[str] = []
    other: list[str] = []
    for path in found.stdout.splitlines():
        name = path.rsplit("/", 1)[-1].removeprefix("devboost-").replace("%2E", ".")
        if account_name_problem(name) or path != sudoers_path(name):
            continue
        try:
            text = read_sudoers(ctx, name)
        except AccountsError:
            continue
        uid = _SUDOERS_UID.match(text)
        if uid is None:
            continue
        now = ctx.ex.run(["id", "-u", name])
        if now.ok and now.stdout.strip() == uid.group(1):
            continue
        if own_grant(text, int(uid.group(1)), name) is None:
            other.append(path)
        else:
            stale.append(name)
    return stale, other


def stale_sudoers(ctx: Ctx) -> list[str]:
    """The names whose drop-in ``prune_stale_sudoers`` removes. Only reads: what a run
    says before it does."""
    return _stale_sudoers(ctx)[0]


def prune_stale_sudoers(ctx: Ctx) -> list[str]:
    """Remove the drop-ins that are dev-boost's own line for a uid their account no
    longer has (``_stale_sudoers``). Returns the names removed. A file that starts with
    such a uid and is not that line is left, and named."""
    stale, other = _stale_sudoers(ctx)
    for path in other:
        log.warn(
            f"{path}: starts with a uid that is not its account's, but is not the line "
            "dev-boost writes, so it is left as it is — it gives whoever has that uid "
            "what it says: check it and remove it by hand"
        )
    for name in stale:
        remove_sudoers(ctx, name)
    return stale


# ---------------------------------------------------------------------------
# Resource caps: systemd slice + drop-in + daemon-reload + set-property
# ---------------------------------------------------------------------------

_UNITS = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def _to_bytes(size: str) -> int:
    s = size.rstrip("iB")
    if s and s[-1] in _UNITS:
        return int(float(s[:-1]) * _UNITS[s[-1]])
    return int(s)


def mem_high(ram: str) -> str:
    """≈90% of *ram*, emitted in bytes (systemd accepts a bare byte count)."""
    return str(int(_to_bytes(ram) * 0.9))


def slice_dropin_text(ram: str | None, cpu: str | None, tasks: int | None) -> str | None:
    if ram is None and cpu is None and tasks is None:
        return None
    lines = ["[Slice]"]
    if ram is not None:
        lines.append(f"MemoryHigh={mem_high(ram)}")
        lines.append(f"MemoryMax={ram}")
    if cpu is not None:
        lines.append(f"CPUQuota={cpu}")
    if tasks is not None:
        lines.append(f"TasksMax={tasks}")
    return "\n".join(lines) + "\n"


def _slice_dir(uid: int) -> str:
    return f"/etc/systemd/system/user-{uid}.slice.d"


#: What dev-boost caps a slice with. `systemctl set-property` without --runtime keeps
#: each one in its own file, ``50-<Property>.conf``, under ``_control_dir``.
_CAPS = ("MemoryHigh", "MemoryMax", "CPUQuota", "TasksMax")


def _control_dir(uid: int) -> str:
    return f"/etc/systemd/system.control/user-{uid}.slice.d"


def _slice_props(ram: str | None, cpu: str | None, tasks: int | None) -> list[str]:
    props: list[str] = []
    if ram is not None:
        props += [f"MemoryHigh={mem_high(ram)}", f"MemoryMax={ram}"]
    if cpu is not None:
        props.append(f"CPUQuota={cpu}")
    if tasks is not None:
        props.append(f"TasksMax={tasks}")
    return props


def set_slice(ctx: Ctx, uid: int, *, ram: str | None, cpu: str | None, tasks: int | None) -> None:
    """Cap the slice with what is given, and take off every cap of dev-boost's that is
    not: a cap removed from users.toml has to leave the account that already has it.

    Only a cap dev-boost's own drop-in names is taken off (``_named_caps``, read before
    the drop-in is rewritten or removed). A file under system.control proves nothing:
    an admin's own `systemctl set-property` writes the same one. So an account, or a
    cap, that dev-boost never set is not touched, and neither is the distribution's own
    default for a user slice. A dropped cap is taken off even when the new ones cannot
    be set: the rewritten drop-in no longer says it was dev-boost's.
    """
    text = slice_dropin_text(ram, cpu, tasks)
    d = _slice_dir(uid)
    now = _own_dropin(ctx, uid)
    had = _named_caps(now)
    if text is None:
        if had is not None:
            ctx.ex.run(["rm", "-f", f"{d}/50-devboost.conf"], sudo=True)
            _take_off(ctx, uid, had)
        return
    if now != text:  # a re-run with the same caps rewrites nothing and reloads nothing
        ctx.ex.run(["install", "-d", "-m", "755", d], sudo=True)
        ctx.ex.run(["tee", f"{d}/50-devboost.conf"], sudo=True, stdin=text)
        ctx.ex.run(["systemctl", "daemon-reload"], sudo=True)
    props = _slice_props(ram, cpu, tasks)
    res = ctx.ex.run(["systemctl", "set-property", f"user-{uid}.slice", *props], sudo=True)
    dropped = tuple(c for c in had or () if not any(p.startswith(f"{c}=") for p in props))
    if dropped:
        _take_off(ctx, uid, dropped)
    if not res.ok:
        raise AccountsError(f"failed applying resource caps to user-{uid}.slice (exit {res.code})")


def _own_dropin(ctx: Ctx, uid: int) -> str | None:
    """The text of dev-boost's drop-in for the slice, None when there is none. Read
    through root."""
    res = ctx.ex.run(["cat", f"{_slice_dir(uid)}/50-devboost.conf"], sudo=True)
    return res.stdout if res.ok else None


def _named_caps(dropin: str | None) -> tuple[str, ...] | None:
    """The caps *dropin* names: the ones an earlier ``set_slice`` set. None for None."""
    if dropin is None:
        return None
    named = {line.split("=", 1)[0].strip() for line in dropin.splitlines() if "=" in line}
    return tuple(c for c in _CAPS if c in named)


def _take_off(ctx: Ctx, uid: int, caps: tuple[str, ...]) -> None:
    """Take *caps* off the slice, now and for the next boot.

    The files ``set_slice``'s own `systemctl set-property` left under system.control
    go, and only those: they are read before the runtime ones, so left there they would
    win over the reset below and bring the caps back at the next boot. Another drop-in
    an admin put there stays. Then systemd reads its files again, and the running slice
    is reset.
    """
    if caps:
        kept = [f"{_control_dir(uid)}/50-{cap}.conf" for cap in caps]
        ctx.ex.run(["rm", "-f", *kept], sudo=True)
    ctx.ex.run(["systemctl", "daemon-reload"], sudo=True)
    if caps:
        ctx.ex.run(
            ["systemctl", "set-property", "--runtime", f"user-{uid}.slice",
             *(f"{cap}=" for cap in caps)],
            sudo=True,
        )


def clear_slice(ctx: Ctx, uid: int) -> None:
    """Take every cap of dev-boost's off the slice: its drop-in, then ``_take_off``."""
    ctx.ex.run(["rm", "-f", f"{_slice_dir(uid)}/50-devboost.conf"], sudo=True)
    _take_off(ctx, uid, _CAPS)


def revert_slice(ctx: Ctx, uid: int) -> None:
    """Leave nothing set for ``user-<uid>.slice``, for a uid whose account is gone: the
    next account to get the uid must not start with these caps.

    systemctl(1), ``revert``: "Revert one or more unit files to their vendor versions.
    This command removes drop-in configuration files that modify the specified units
    ... Also, if the unit has any runtime or persistent properties set via
    set-property, these are undone" (its wording as remembered, not fetched). A revert
    that fails raises only when one of the two directories is still there.
    """
    res = ctx.ex.run(["systemctl", "revert", f"user-{uid}.slice"], sudo=True)
    if res.ok:
        return
    for left in (_slice_dir(uid), _control_dir(uid)):
        if ctx.ex.run(["test", "-e", left], sudo=True).ok:
            raise AccountsError(
                f"systemctl revert user-{uid}.slice failed (exit {res.code}) and {left} "
                "is still there"
            )


# ---------------------------------------------------------------------------
# Disk quota: tiered, best-effort per-user cap
# ---------------------------------------------------------------------------

from devboost.core.errors import InstallError, UnsupportedOS  # noqa: E402
from devboost.core.osinfo import OsMap  # noqa: E402
from devboost.exec.primitives import pkg  # noqa: E402

#: The package that ships ``setquota``. No default: an OS without an entry is "skipped".
_QUOTA_PKG: OsMap[str] = OsMap(fedora="quota", debian="quota", arch="quota-tools")


def fstype_of(ctx: Ctx, path: str) -> str:
    return ctx.ex.run(["findmnt", "-no", "FSTYPE", "--target", path]).stdout.strip()


def _mountpoint_of(ctx: Ctx, path: str) -> str:
    return ctx.ex.run(["findmnt", "-no", "TARGET", "--target", path]).stdout.strip() or "/"


def ensure_subvolume(ctx: Ctx, path: str) -> None:
    if not ctx.ex.run(["btrfs", "subvolume", "show", path]).ok:
        ctx.ex.run(["btrfs", "subvolume", "create", path], sudo=True)


def set_quota(ctx: Ctx, user: str, home: str, size: str) -> str:
    """Best-effort per-user disk cap. Returns 'enforced' or 'skipped: <reason>'. Never raises."""
    fs = fstype_of(ctx, home)
    if fs == "btrfs":
        ctx.ex.run(["btrfs", "quota", "enable", "/"], sudo=True)
        ctx.ex.run(["btrfs", "qgroup", "limit", size, home], sudo=True)
        return "enforced"
    if fs in ("ext4", "xfs"):
        mnt = _mountpoint_of(ctx, home)
        if not ctx.ex.run(["quotaon", "-pu", mnt]).ok:
            return f"skipped: quota not enabled on {mnt} (needs usrquota mount + reboot)"
        if not ctx.ex.which("setquota"):
            try:
                pkg.install(ctx, _QUOTA_PKG)
            except (InstallError, UnsupportedOS) as exc:
                return f"skipped: cannot install quota tools — {exc}"
        ctx.ex.run(["setquota", "-u", user, "0", size, "0", "0", mnt], sudo=True)
        return "enforced"
    return f"skipped: disk quota unsupported on {fs or 'unknown fs'}"


def clear_quota(ctx: Ctx, user: str, home: str) -> None:
    fs = fstype_of(ctx, home)
    if fs == "btrfs":
        ctx.ex.run(["btrfs", "qgroup", "limit", "none", home], sudo=True)
    elif fs in ("ext4", "xfs"):
        mnt = _mountpoint_of(ctx, home)
        ctx.ex.run(["setquota", "-u", user, "0", "0", "0", "0", mnt], sudo=True)
