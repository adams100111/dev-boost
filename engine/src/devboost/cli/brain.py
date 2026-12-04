"""The sandboxed-brain recipe: the `devbrain` managed-account definition + key discovery.

`devboost brain` (in app.py) installs the brain-host tools then reconciles this account —
a capped, sudo-less user whose bootstrap_profiles install herdr et al. into its home.
"""

from __future__ import annotations

import pwd
from collections.abc import Collection
from pathlib import Path

from devboost.accounts.config import ManagedUser
from devboost.accounts.form import merge_flags
from devboost.cli import host
from devboost.exec.invoker import sudo_invoker


def default_ssh_keys(
    home: Path | None = None, *, managed: Collection[str] = ()
) -> tuple[str, ...]:
    """Best-effort: the invoking admin's public keys, so `mosh devbrain@brain` works.

    Reads ``~/.ssh/*.pub`` of the admin the run acts for (``host.admin_home``: whoever
    invoked sudo, else this user), never of ``$HOME``, which under sudo is root's.
    Returns () when none are found, and when that admin is itself one of the *managed*
    accounts: root reads no key file out of a home such an account owns.
    """
    invoker = sudo_invoker()
    if invoker is not None and invoker.pw_name in managed:
        return ()
    ssh = (home if home is not None else host.admin_home()) / ".ssh"
    if not ssh.is_dir():
        return ()
    keys: list[str] = []
    for pub in sorted(ssh.glob("*.pub")):
        try:
            text = pub.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            keys.append(text)
    return tuple(keys)


def brain_admin(admin: str, *, managed: Collection[str]) -> str:
    """The login root starts `devboost brain` again as: *admin* when given (--admin),
    else the user who ran sudo.

    Raises ``ValueError`` saying what to run when there is neither (a root login), and
    when *admin* is not a user, is root, or is an account dev-boost manages: the host
    step would run as it, with the sudo it then asks for. ``UnknownInvoker`` (sudo
    names a uid nobody has) is the caller's to report too.
    """
    if not admin:
        invoker = sudo_invoker()
        if invoker is None:
            raise ValueError(
                "this is a root login, so there is no admin to set the host tools "
                "(code-server, Caddy) and the default key up for, and they are not set "
                "up for root. Run `devboost brain --admin <login>` with the login of "
                "the admin who will use the brain"
            )
        return invoker.pw_name
    try:
        entry = pwd.getpwnam(admin)
    except KeyError:
        raise ValueError(f"--admin {admin}: there is no user of that name") from None
    if entry.pw_uid == 0:
        raise ValueError(f"--admin {admin}: that is root; name the admin's own login")
    if admin in managed:
        raise ValueError(
            f"--admin {admin}: dev-boost manages that account; an admin is a person's "
            "own login with sudo"
        )
    return admin


def devbrain_user(
    *, ssh_keys: tuple[str, ...], ram: str, cpu: str, disk: str, tasks: int
) -> ManagedUser:
    """The devbrain recipe: a capped, sudo-less user that bootstraps the brain-tools profile."""
    return merge_flags(
        "devbrain",
        ram=ram,
        cpu=cpu,
        disk=disk,
        tasks=tasks,
        privilege="none",  # the safety core: cannot sudo
        sudo_commands=(),
        shell="/bin/bash",
        lock_shell=False,
        linger=True,  # herdr / mosh-server persist without an active login
        ssh_keys=ssh_keys,
        bootstrap_profiles=("brain-tools",),
    )
