"""Who a run is for, from the passwd database by uid: never from ``$USER`` or ``$SUDO_USER``.

Lives in the exec layer so that modules and the CLI share the one answer.
"""

from __future__ import annotations

import os
import pwd

from devboost.core.errors import DevbootError


class UnknownInvoker(DevbootError):
    """sudo names the user this run is for (``SUDO_UID``), and no user has that uid."""

    def __init__(self, uid: int) -> None:
        self.uid = uid
        super().__init__(
            f"sudo says the user with uid {uid} started this command (SUDO_UID), and no "
            "user has that uid; it is not run for root instead"
        )


def sudo_invoker() -> pwd.struct_passwd | None:
    """The user who started this process through sudo, when it runs as root for them.

    sudo(8), ENVIRONMENT: "SUDO_UID  Set to the user-ID of the user who invoked sudo."
    Read from the passwd database by that uid, never from ``$HOME`` or ``$USER``. None
    when the process is not root, or is root in its own right (a root login).

    Raises ``UnknownInvoker`` when that uid has no passwd entry (a user that was
    deleted, a directory that is down): the run is somebody's, and root is not them.
    """
    raw = os.environ.get("SUDO_UID", "")
    if os.geteuid() != 0 or not raw.isdigit() or int(raw) == 0:
        return None
    try:
        return pwd.getpwuid(int(raw))
    except KeyError:
        raise UnknownInvoker(int(raw)) from None


def run_user() -> pwd.struct_passwd | None:
    """The user this run is for; None when this process's own uid has no passwd entry.

    A process that is not root: its own user. Root under sudo: who invoked sudo
    (``sudo_invoker``, which raises when nobody has that uid). Root in its own right:
    root.

    ``SUDO_USER`` is never read. sudo(8): "SUDO_USER  Set to the login name of the user
    who invoked sudo." When root starts a command as an admin (`sudo --user=<admin>`,
    as `devboost brain` does), the invoker is root: the variable says ``root`` in a
    process that is the admin's.
    """
    try:
        return sudo_invoker() or pwd.getpwuid(os.getuid())
    except KeyError:
        return None


def run_user_name() -> str:
    """The login name of ``run_user``, empty when there is none."""
    user = run_user()
    return user.pw_name if user is not None else ""
