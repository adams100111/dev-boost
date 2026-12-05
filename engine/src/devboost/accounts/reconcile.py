"""Converge one managed user to its declared state, idempotently."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from devboost.accounts.config import (
    AccountsError,
    ManagedUser,
    dump_users_toml,
    sudo_command_problem,
    users_path,
)
from devboost.core import log
from devboost.exec.primitives import usermgmt as um
from devboost.model import Ctx

Bootstrap = Callable[[Ctx, ManagedUser], None]


def home_of(user: ManagedUser) -> str:
    return f"/home/{user.name}"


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
    for who in (f"#{uid}", *(() if _ALIAS.fullmatch(name) else (name,))):
        line = dropin.removeprefix(f"{who} ALL=(ALL) NOPASSWD: ")
        if line == dropin:
            continue
        commands = tuple(line.removesuffix("\n").split(", "))
        if commands == ("ALL",) or not any(
            "#" in c or sudo_command_problem(c) for c in commands
        ):
            return commands
    return None


#: Said with every change that makes root lock the account and end what it runs: a
#: right that is removed stays in every process the account already runs.
ENDS = "this ends its sessions and jobs"


@dataclass(frozen=True)
class DropinChange:
    """What one apply does to the account's sudoers drop-in.

    ``grant`` is what the drop-in grants afterwards: the commands (``("ALL",)`` for
    every command), ``()`` for no drop-in, None when the file is left exactly as it is.
    ``gone`` and ``gained`` are the commands the account loses and gets; ``withheld``
    the ones stored for it that the machine does not have and this apply does not put
    back. ``unread``: the drop-in is not in dev-boost's own format (``own_grant``), so
    what it grants, and what the account loses or gets with it, is not known.
    """

    grant: tuple[str, ...] | None
    gone: tuple[str, ...]
    gained: tuple[str, ...]
    withheld: tuple[str, ...]
    unread: bool = False


def dropin_change(user: ManagedUser, dropin: str, *, uid: int, widen: bool) -> DropinChange:
    """The change from *dropin* (the text on disk, empty for none) to *user*'s tier;
    *uid* is the account's.

    With *widen* the stored tier is written, whatever is there. Without it the account
    never gets more than the drop-in on disk grants: a command that is stored but not
    there is left out, and a file that grants less than a stored ``nopasswd`` stays as
    it is. A file that is not in dev-boost's own format (its owner wrote something else
    there) is left exactly as it is without *widen*, under every tier: what it grants
    is not known, so it is neither written again as a grant nor taken away. What is
    written is always built from the stored commands, never from the text on disk. One
    function for the apply and for what is announced before it.
    """
    wanted = {"nopasswd": ("ALL",), "allowlist": user.sudo_commands}.get(user.privilege, ())
    own = own_grant(dropin, uid, user.name)
    if own is None:
        return DropinChange(
            grant=wanted if widen else None, gone=(), gained=wanted if widen else (),
            withheld=() if widen else wanted, unread=True,
        )
    had = set(own)
    grant: tuple[str, ...] | None = wanted
    if not widen and "ALL" not in had:
        if "ALL" in wanted or (wanted and not had):
            grant = None if had else ()  # as it is; one that is gone stays gone
        else:
            grant = tuple(c for c in wanted if c in had)
    after = had if grant is None else set(grant)
    return DropinChange(
        grant=grant,
        gone=() if "ALL" in after else tuple(sorted(had - after)),
        gained=() if "ALL" in had else tuple(sorted(after - had)),
        withheld=tuple(c for c in wanted if c not in after and "ALL" not in after),
    )


#: How the two messages name a drop-in that ``own_grant`` does not read.
_UNREAD = "not in dev-boost's own format"


def rights_preview(
    user: ManagedUser,
    groups: Collection[str],
    dropin: str | None,
    *,
    uid: int,
    admin: str,
    widen: bool,
) -> tuple[list[str], list[str]]:
    """(what applying *user* changes in its sudo rights, what it leaves narrower than
    stored), for an account that exists. Reads nothing.

    From the machine's state, as the apply decides it (``_apply_privilege``): *groups*
    are the account's groups now, *dropin* its drop-in's text (None when it could not
    be read), *uid* its uid, *admin* the group a ``full`` or ``nopasswd`` account is
    added to.
    """
    changes: list[str] = []
    notes: list[str] = []
    tier = user.privilege
    if tier not in ("full", "nopasswd"):
        changes += [f"leaves the {g} group; {ENDS}" for g in um.ADMIN_GROUPS if g in groups]
    elif admin not in groups and widen:
        changes.append(f"joins the {admin} group")
    elif admin not in groups:
        notes.append(
            f"privilege {tier} is stored for it, but it is not in the {admin} group: "
            f"left out (pass --privilege {tier} to put it back)"
        )
    if dropin is None:
        notes.append("sudo rules could not be read without root")
        return changes, notes
    change = dropin_change(user, dropin, uid=uid, widen=widen)
    without = "sudo without a password for"
    if change.unread and change.grant is None:
        notes.append(
            f"its sudoers drop-in is {_UNREAD}, so what it grants is not known: left as "
            f"it is (pass --privilege {tier} to "
            f"{'remove' if tier in ('none', 'full') else 'replace'} it)"
        )
        return changes, notes
    if change.unread:
        # It may have granted anything: the apply ends what may still carry that.
        changes.append(
            f"sudo rules change: its drop-in, which is {_UNREAD}, is "
            f"{'replaced' if change.grant else 'removed'}; {ENDS}"
        )
    if change.gone:
        changes.append(f"sudo rules change: loses {without} {', '.join(change.gone)}; {ENDS}")
    if change.gained:
        changes.append(f"sudo rules change: gains {without} {', '.join(change.gained)}")
    if "ALL" in change.withheld:
        state = "grants less" if dropin else "is gone"
        notes.append(
            f"privilege {tier} is stored for it, but its sudoers drop-in {state}: left as "
            f"it is (pass --privilege {tier} to put it back)"
        )
    elif change.withheld:
        flags = " ".join(f"--sudo-cmd {c}" for c in user.sudo_commands)
        notes.append(
            f"{without} {', '.join(change.withheld)} is stored for it, but not in its "
            f"sudoers drop-in: left out (pass {flags} to put it back)"
        )
    return changes, notes


def _apply_privilege(
    ctx: Ctx, user: ManagedUser, uid: int, hold: Callable[[], None], widen: bool = True
) -> list[str]:
    """Set the account's sudo tier; return the rights it had and lost (for the caller
    to act on: they are still held by whatever the account is running). *hold* is
    called before the first of them goes. Without *widen* nothing is given that the
    account does not have now: no admin group is added, and the drop-in only ever gets
    narrower (``dropin_change``). A drop-in that is not in dev-boost's own format is
    left without *widen*; with it, it is replaced or removed like a right that goes."""
    lost: list[str] = []
    if user.privilege in ("full", "nopasswd"):
        if widen:  # else: in it already, or taken out by its owner and left out
            um.add_admin_group(ctx, user.name)
    else:
        groups = um.remove_admin_group(ctx, user.name, hold=hold)
        lost += [f"the {group} group" for group in groups]
    change = dropin_change(user, um.read_sudoers(ctx, user.name), uid=uid, widen=widen)
    replaced = change.unread and change.grant is not None
    if change.gone or replaced:
        hold()
    if change.grant:
        content = um.sudoers_content(f"#{uid}", user.privilege, change.grant)
        assert content is not None  # a grant is only ever for nopasswd or allowlist
        um.write_sudoers(ctx, user.name, content)
    elif change.grant is not None:
        um.remove_sudoers(ctx, user.name)
    if change.gone:
        lost.append("sudo without a password for " + ", ".join(change.gone))
    if replaced:
        lost.append(f"a sudoers drop-in that was {_UNREAD}, which may have given it sudo")
    return lost


def report_other_sudo(ctx: Ctx, user: ManagedUser) -> None:
    """Warn about sudo rights *user* has that dev-boost did not give it.

    Asked of sudo itself, by root, after dev-boost's own file and the admin groups are
    gone: whatever is still listed comes from another sudoers entry, which dev-boost
    neither wrote nor removes. An answer that cannot be read is said to be unread.
    """
    rights = um.sudo_rights(ctx, user.name)
    if rights is None:
        log.warn(
            f"{user.name}: could not check what sudo rights it still has — run "
            f"`sudo -l -U {user.name}` and remove any rule you did not mean to keep"
        )
    elif rights:
        shown = log.printable("; ".join(rights), limit=600, one_line=True)
        log.warn(
            f"{user.name}: still has sudo rights that dev-boost did not give it and does "
            f"not remove ({shown}) — they come from another entry in /etc/sudoers or "
            "/etc/sudoers.d"
        )


def kill_marker(name: str) -> Path:
    """The file that says *name*'s processes still have to be ended.

    It sits next to users.toml, in the registry's root-owned directory: a managed
    account cannot make or remove it. It is not a field of the user's row, because
    `runner`, `brain` and `accounts edit` build the row again from their flags.
    """
    return users_path().parent / f"kill-pending-{name}"


def _tighten(
    ctx: Ctx,
    user: ManagedUser,
    uid: int,
    drop_groups: tuple[str, ...],
    check_sudo: bool,
    hold: Callable[[], None] = lambda: None,
    widen: bool = True,
) -> list[str]:
    """Take from an account that exists what it must not have; return what it lost.

    The sudo tier and the groups. *hold* is called before the first right goes (an
    account that is already held passes none). When the account should have no sudo,
    and either something was removed or the caller asks (*check_sudo*), sudo itself is
    asked what the account may still run, before anything that can fail.
    """
    lost = _apply_privilege(ctx, user, uid, hold, widen)
    dropped = um.remove_from_groups(ctx, user.name, drop_groups, hold=hold)
    lost += [f"the {group} group" for group in dropped]
    if user.privilege == "none" and (lost or check_sudo):
        report_other_sudo(ctx, user)
    return lost


def _root(ctx: Ctx, *argv: str) -> None:
    res = ctx.ex.run(list(argv), sudo=True)
    if not res.ok:
        raise AccountsError(f"{' '.join(argv)} failed (exit {res.code})")


def disabled_note(name: str) -> Path:
    """The file in which ``disable_user`` keeps the lock *name* had before it was
    disabled. It stays while the account is disabled, next to ``kill_marker``: the lock
    of a disable is dev-boost's own, and without this file a later run would read it as
    one the account's owner took."""
    return users_path().parent / f"disabled-{name}"


#: (is the password locked, the expiry date field): ``um.lock_state``.
Lock = tuple[bool, str]
#: What the marker and ``disabled_note`` hold: the lock the account had before
#: dev-boost locked it, after the uid when a delete wrote it. One line, one write.
_NOTE = re.compile(r"(?:uid (\d+) )?kept (L|-) (\d+|-)")
_UNCHANGED = "nothing was changed"


def _note(found: Lock, uid: int | None = None) -> str:
    who = "" if uid is None else f"uid {uid} "
    return f"{who}kept {'L' if found[0] else '-'} {found[1] or '-'}\n"


def _read_note(ctx: Ctx, path: Path) -> tuple[int | None, Lock] | None:
    """(the uid, the lock) *path* holds, read by root as it is written; None when it
    holds anything else, nothing, or cannot be read."""
    res = ctx.ex.run(["cat", str(path)], sudo=True)
    note = _NOTE.fullmatch(res.stdout.removesuffix("\n")) if res.ok else None
    if note is None:
        return None
    return (int(note[1]) if note[1] else None), (note[2] == "L", note[3].strip("-"))


def _write_note(ctx: Ctx, path: Path, text: str) -> None:
    """One write of the whole note. One that fails leaves no file it made: a file with
    nothing in it would later be read as "locked before" (``_lock_before``)."""
    fresh = not path.exists()
    if not ctx.ex.run(["tee", str(path)], sudo=True, stdin=text).ok:
        if fresh:
            ctx.ex.run(["rm", "-f", str(path)], sudo=True)
        raise AccountsError(f"could not write {path}; {_UNCHANGED}")


def _stays_locked(name: str) -> str:
    return f"it stays locked; `devboost accounts enable {name}` opens it"


def _reopens(name: str, kept: Lock | None) -> str:
    """What is said of an apply that opens the lock a disable took. *kept* is what the
    account's owner had locked before the disable and is left with (``_lock_before``);
    None when that was not read. Opening it is a hold too: it ends what the account runs."""
    line = (
        "it was disabled by dev-boost and its row says enabled: the lock dev-boost's "
        f"disable took is opened; {ENDS}"
    )
    if kept is None:
        return f"{line}; a lock its owner took before the disable is kept"
    if kept[0] or kept[1]:
        return (
            f"{line}; its owner's own lock from before the disable is kept: "
            f"{_stays_locked(name)}"
        )
    return line


def reopen_line(ctx: Ctx, user: ManagedUser, *, read: bool) -> str:
    """``_reopens`` for *user*, before the apply: from the same reads the apply decides
    on. Without *read* (no root: the record is root's) what the record keeps is not
    known, and the line says so."""
    return _reopens(user.name, _lock_before(ctx, user) if read else None)


def _lock_before(ctx: Ctx, user: ManagedUser) -> Lock:
    """The lock *user* had before dev-boost locked it: what is restored after the kill.

    With no marker and no ``disabled_note`` it is the account's shadow entry as it is
    now; one that cannot be read, or whose expiry is not a number, raises before
    anything is changed. With one of them, the lock on the account may be dev-boost's
    own (``um.lock``: a ``!`` password, expiry ``1``), so the note says what was there
    before, except for a field its owner has changed since: a password that is no
    longer locked stays open, and an expiry that is no longer ``1`` is kept as it is
    now. A note that says nothing readable (written by an older build, or cut short)
    fails closed: the account counts as locked before.
    """
    found = um.lock_state(ctx, user.name)
    now = None if found is None or not re.fullmatch(r"\d*", found[1]) else found
    for path in (kill_marker(user.name), disabled_note(user.name)):
        if not path.exists():
            continue
        note = _read_note(ctx, path)
        if note is None:
            log.warn(
                f"{user.name}: {path} does not say whether it was locked before "
                f"dev-boost locked it, so {_stays_locked(user.name)}"
            )
            return True, "1"
        was = note[1]
        if now is None:
            return was
        return was[0] and now[0], was[1] if now[1] == "1" else now[1]
    if now is None:
        raise AccountsError(f"could not read the account's lock state; {_UNCHANGED}")
    return now


def _hold(
    ctx: Ctx, user: ManagedUser, *, uid: int | None = None, disabling: bool = False
) -> None:
    """Write the marker, then lock the account: the start of the sequence that ends
    its processes.

    The marker is there before the first right is removed and goes only when the whole
    sequence is over (``_release``). A run that fails or is interrupted anywhere in
    between leaves it, and the next apply or enable does the sequence again, whatever
    that one removes. A marker that cannot be written stops the run with nothing
    changed.

    The lock is this sequence's own, and ``_end_processes`` opens it again. So what the
    account's owner had locked before (its password, an expiry date) is read first
    (``_lock_before``) and is what the marker holds, in the one write that makes it: a
    marker is never there without it. *uid* is written with it by a delete, which needs
    it once the name is gone. With *disabling* the same note is kept in
    ``disabled_note`` first, for the run that enables the account again.
    """
    before = _lock_before(ctx, user)
    if disabling:
        _write_note(ctx, disabled_note(user.name), _note(before))
    _write_note(ctx, kill_marker(user.name), _note(before, uid))
    um.lock(ctx, user.name)


def _release(ctx: Ctx, user: ManagedUser, *, disabled: bool = False) -> None:
    """Remove the marker; ``disabled_note`` too unless the account stays *disabled*."""
    paths = [kill_marker(user.name), *(() if disabled else (disabled_note(user.name),))]
    _root(ctx, "rm", "-f", *(str(path) for path in paths))


def _kill(ctx: Ctx, user: ManagedUser, uid: int) -> None:
    """End what the account runs; the caller has locked it and written the marker."""
    try:
        um.end_processes(ctx, user.name, uid)
    except AccountsError as exc:
        raise AccountsError(
            f"{exc}. {user.name} stays locked and without the rights that were removed; "
            "the next `devboost accounts apply` (or re-run) tries again"
        ) from exc


def _end_processes(
    ctx: Ctx, user: ManagedUser, uid: int, lost: list[str], *, pending: bool = True
) -> None:
    """End what an enabled account runs, with the account already locked and capped.

    A group or a sudo rule that is removed stays in every process the account already
    runs (credentials are read when a process starts). The account is unlocked only
    after a clean kill, and the marker goes last: an unlock that fails is tried again.
    The unlock opens the lock ``_hold`` took, no more: a password or an expiry date
    that was locked before it (the marker's note) is left, or put back, as it was
    found, and that is said. A marker that cannot be read now opens nothing.
    """
    _kill(ctx, user, uid)
    marker = kill_marker(user.name)
    note = _read_note(ctx, marker)
    if note is None:
        raise AccountsError(
            f"could not read in {marker} whether {user.name} was locked before this "
            f"run: {_stays_locked(user.name)}"
        )
    locked, expire = note[1]
    um.unlock(ctx, user.name, password=not locked, expire=expire)
    reopening = not lost and not pending  # only the lock of a disable was there to open
    if (locked or expire) and not reopening:
        kept = [
            *(["its password lock"] if locked else []),
            *([f"its expiry date (day {expire} since 1970)"] if expire else []),
        ]
        log.warn(
            f"{user.name}: {' and '.join(kept)} from before this run was kept: an "
            f"account its owner locked is not opened here; {_stays_locked(user.name)}"
        )
    _release(ctx, user)
    if reopening:
        log.warn(f"{user.name}: {_reopens(user.name, (locked, expire))}")
        return
    why = f"lost {', '.join(lost)}" if lost else "an earlier run could not end its processes"
    log.warn(
        f"{user.name}: {why}; its sessions and processes were ended, because a running "
        "process keeps the rights it started with"
    )


def apply_user(
    ctx: Ctx,
    user: ManagedUser,
    *,
    bootstrap: Bootstrap | None = None,
    drop_groups: tuple[str, ...] = (),
    check_sudo: bool = False,
    widen: bool = True,
) -> None:
    """Converge *user*. Root's part first, then what runs as the account.

    The account may be hostile and owns its home: it can make any command that runs as
    it fail or hang. So everything root enforces on it (lock, privilege, caps, quota,
    linger) is applied before the first such command, and a re-apply can always tighten
    the account. The key write raises ``AccountsError`` when the account blocks it.

    When a right is about to be removed, or an earlier sequence did not finish
    (``kill_marker``), the account is held (``_hold``: its lock is read, then the
    marker is written, then it is locked) before anything is
    taken from it, and its processes are ended. Before that kill it is locked, without
    the rights and capped, so a kill that fails leaves it that way (``_end_processes``).
    When a step in between fails, the kill is still tried and the step's error is raised
    afterwards; the account stays locked and marked, and the next apply does it again.

    *drop_groups* are groups the account must not be in (a runner without container
    access: ``docker``). A disabled account is locked first, then tightened the same
    way, and its processes are ended whatever the tightening did (``disable_user``).
    *check_sudo* has the account's remaining sudo rights checked and reported even when
    nothing was removed (a create, an adoption, every `runner` run).
    An enabled account that a disable locked (``disabled_note`` is there: its row was
    enabled again by hand) goes through the same sequence, which ends in the unlock:
    that lock is dev-boost's own, and the row says it is not wanted.
    Without *widen* (a `runner` run on an account that exists, with no sudo flag typed)
    the account's sudo rights are only ever narrowed: what is stored for it but not on
    the machine is not put back (``dropin_change``).
    """
    if not user.enabled:
        def tighten(uid: int) -> None:
            _tighten(ctx, user, uid, drop_groups, check_sudo, widen=widen)
            um.set_slice(ctx, uid, ram=user.ram, cpu=user.cpu, tasks=user.tasks)

        disable_user(ctx, user, tighten=tighten)
        return
    home = home_of(user)
    shell = "/usr/sbin/nologin" if user.lock_shell else user.shell
    pending = kill_marker(user.name).exists()
    if pending and not um.exists(ctx, user.name):
        # A delete removed the account and not all that was set for its uid: that is
        # finished before the name is made again, or the uid's record would be lost.
        try:
            _finish_delete(ctx, user)
        except AccountsError as exc:
            raise AccountsError(
                f"{exc}. {user.name} is not made again until what an earlier delete left "
                "is removed; running this again tries again"
            ) from exc
        pending = False
    if user.disk is not None and um.fstype_of(ctx, "/home") == "btrfs":
        um.ensure_subvolume(ctx, home)
        um.ensure_user(ctx, user.name, shell=shell, home=home)
    else:
        um.ensure_user(ctx, user.name, shell=shell)
    uid = um.uid_of(ctx, user.name)
    held = False

    def hold() -> None:
        nonlocal held
        if not held:
            _hold(ctx, user)
            held = True

    if pending or disabled_note(user.name).exists():
        hold()
    tightened = False
    try:
        lost = _tighten(ctx, user, uid, drop_groups, check_sudo, hold, widen)
        um.set_slice(ctx, uid, ram=user.ram, cpu=user.cpu, tasks=user.tasks)
        tightened = True
    finally:
        if held and not tightened:
            # Like a disable: the kill does not wait for a run in which every step
            # works. The account stays locked and the marker stays, for the next apply.
            _kill(ctx, user, uid)
    if held:
        _end_processes(ctx, user, uid, lost, pending=pending)
    if user.disk is not None:
        status = um.set_quota(ctx, user.name, home, user.disk)
        (log.ok if status == "enforced" else log.warn)(f"{user.name}: disk quota {status}")
    (um.enable_linger if user.linger else um.disable_linger)(ctx, user.name)
    # Root's part is done. From here on commands run as the account.
    um.set_authorized_keys(ctx, user.name, user.ssh_authorized_keys)
    if bootstrap is not None and user.bootstrap_profiles:
        bootstrap(ctx, user)


def disable_user(
    ctx: Ctx, user: ManagedUser, *, tighten: Callable[[int], None] | None = None
) -> None:
    """Lock the account and leave none of its processes running.

    Held first (``_hold``: the lock it had before is written down, then the marker,
    then the lock), so nothing new can log in while the rest is ended, and a disable
    that does not finish is finished by the next apply or enable. When that cannot be
    written, or the lock it had cannot be read, the account is locked all the same:
    its row says disabled. Linger is turned off: a lingering user's
    manager is started again at boot, with the account's own units. ``enable``
    re-applies the account, which turns linger back on.

    *tighten* (``apply_user``: the rights and the caps) runs on the locked account,
    before the kill, so a kill that fails leaves it without them. The kill is tried even
    when *tighten* fails; its error is raised afterwards.
    """
    if not um.exists(ctx, user.name):
        return
    try:
        _hold(ctx, user, disabling=True)
    except AccountsError as exc:
        um.lock(ctx, user.name)
        locked = f"{user.name} was locked all the same, because it is disabled"
        raise AccountsError(str(exc).replace(_UNCHANGED, locked)) from exc
    um.disable_linger(ctx, user.name)
    uid = um.uid_of(ctx, user.name)
    try:
        if tighten is not None:
            tighten(uid)
    finally:
        _kill(ctx, user, uid)
    _release(ctx, user, disabled=True)


def enable_user(ctx: Ctx, user: ManagedUser) -> None:
    """Unlock and re-apply. With a kill still pending (a disable or an apply whose kill
    did not finish) the account stays locked until ``apply_user`` has ended its
    processes; it is unlocked there, after the proof."""
    # Enabling is the owner asking for it open: no lock that was found before is kept,
    # whatever a hold or a disable wrote down, and whatever a marker fails to say.
    _root(ctx, "rm", "-f", str(disabled_note(user.name)))
    marker = kill_marker(user.name)
    if not marker.exists():
        um.unlock(ctx, user.name)
    elif um.exists(ctx, user.name):  # else the marker holds a delete's uid: left
        _write_note(ctx, marker, _note((False, "")))
        um.lock(ctx, user.name)  # so the hold reads its own lock, not one to keep
    apply_user(ctx, user)


def _left_uid(ctx: Ctx, name: str) -> int | None:
    """The uid ``delete_user`` wrote in *name*'s marker, None when it holds none (a
    hold's note, or nothing). A bare number is a uid too: what a build before the note
    wrote. The name is gone by now, so there is no lock this could open.

    Read by root, as it is written (`sudo tee`, under root's umask): the caller may be
    an admin who cannot open it. A marker that is there and cannot be read, or holds
    something else, raises: it is never taken for "no uid", which would end the
    clean-up with nothing removed.
    """
    marker = kill_marker(name)
    if not marker.exists():
        return None
    res = ctx.ex.run(["cat", str(marker)], sudo=True)
    text = res.stdout.strip()
    note = _NOTE.fullmatch(text) if res.ok else None
    if note is not None:
        return int(note[1]) if note[1] else None
    if not res.ok or (text and not text.isdigit()):
        raise AccountsError(
            f"could not read the uid in {marker} (cat exit {res.code}); nothing was "
            f"removed for {name}"
        )
    return int(text) if text else None


def delete_user(ctx: Ctx, user: ManagedUser, *, purge: bool = False) -> None:
    """Remove the account and what was set for its uid. Any failure raises, and the
    caller keeps the account in the registry; running it again finishes the job.
    ``userdel`` exiting non-zero with the account gone (it could not remove the home)
    does not stop the clean-up: it is raised at the end, for the operator to see.

    The account is held first, as in ``apply_user``: the marker, then the lock, before
    the first right goes, so a delete that stops at the kill is finished by the next
    apply or enable (kill, then unlock) and never by an unlock alone. Then what gives
    the account rights goes (the sudoers drop-in, the admin groups): a delete that
    stops half-way must never leave it with more than it had. Until
    ``userdel`` has succeeded the account is locked, without those rights, and under
    whatever caps the last apply set: what holds it down (the caps, the quota) goes
    last, once the account is really gone, so a surviving process is never left
    uncapped. Its other groups (``docker``) go with ``userdel``: a process keeps the
    groups it started with until it is killed, whenever the membership is removed.

    The marker holds the uid: after ``userdel`` no name leads to it, and a clean-up
    that failed could not be run again. It holds the lock the account had before, in
    the same write: a delete that fails leaves an account its owner locked locked.
    Everything of the clean-up is tried; the marker
    goes last, and only when nothing failed. Left on an account ``userdel`` did not
    remove (it failed, or the run was interrupted), it is an ordinary pending kill: the
    next apply ends the processes and unlocks an enabled account. Left for a uid whose
    name is gone, it is finished by the next delete, or by ``apply_user`` before it
    makes the name again (``_finish_delete``).
    """
    if not um.exists(ctx, user.name):
        um.remove_sudoers(ctx, user.name)
        _finish_delete(ctx, user, purge=purge)
        return
    uid = um.uid_of(ctx, user.name)
    _hold(ctx, user, uid=uid)
    um.remove_sudoers(ctx, user.name)
    um.remove_admin_group(ctx, user.name)
    um.disable_linger(ctx, user.name)
    um.end_processes(ctx, user.name, uid)
    complaint = um.delete(ctx, user.name)
    try:
        _clear_uid(ctx, user, uid, purge=purge)
    except AccountsError as exc:
        if complaint is None:
            raise
        raise AccountsError(f"{exc}. Also: {complaint}") from exc
    _release(ctx, user)
    if complaint is not None:
        # The account is gone, so the clean-up was done all the same; what userdel
        # could not remove (the home, the mail spool) is the operator's to look at.
        raise AccountsError(
            f"{user.name} is gone and nothing set for its uid {uid} is left, but "
            f"{complaint} — remove what it could not (files of uid {uid}) by hand"
        )


def _clear_uid(ctx: Ctx, user: ManagedUser, uid: int, *, purge: bool) -> None:
    """Remove what was set for *uid*, which *user* had and no account has now: the caps,
    the quota and, with *purge*, its files. Everything is tried; a revert that failed
    raises afterwards."""
    failed: AccountsError | None = None
    um.clear_slice(ctx, uid)
    try:
        um.revert_slice(ctx, uid)
    except AccountsError as exc:
        failed = exc
    if user.disk is not None:
        # By uid: the name is gone, and the uid may be handed to the next account.
        um.clear_quota(ctx, str(uid), home_of(user))
    if purge:
        ctx.ex.run(["find", "/", "-xdev", "-uid", str(uid), "-delete"], sudo=True)
    if failed is not None:
        raise AccountsError(
            f"{user.name} is gone, but what was set for its uid {uid} is not all removed "
            f"({failed}); run `devboost accounts delete {user.name}` again"
        )


def _finish_delete(ctx: Ctx, user: ManagedUser, *, purge: bool = False) -> None:
    """With the name gone: finish the clean-up for the uid an earlier delete left in the
    marker, then remove the marker. Raises, and keeps the marker, when it cannot."""
    left = _left_uid(ctx, user.name)
    if left is not None and ctx.ex.run(["getent", "passwd", str(left)]).ok:
        log.warn(
            f"{user.name}: its uid {left} now belongs to another account, so nothing "
            f"set for that uid was removed — check `systemctl cat user-{left}.slice`"
        )
    elif left is not None:
        _clear_uid(ctx, user, left, purge=purge)
    _release(ctx, user)


def save(ctx: Ctx, users: Mapping[str, ManagedUser]) -> None:
    path = users_path()
    ctx.ex.run(["install", "-d", "-m", "755", str(path.parent)], sudo=True)
    ctx.ex.run(["tee", str(path)], sudo=True, stdin=dump_users_toml(users))
