"""The isolated account phase: the child-side drop (fakes for every ``os`` call) and a real
fork with a drop that changes no privilege. No test needs root or creates a user."""

from __future__ import annotations

import contextlib
import os
import pwd
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from devboost.accounts import isolated as iso
from devboost.accounts.config import AccountsError
from devboost.accounts.isolated import Account
from devboost.core import log
from devboost.core.settings import settings
from devboost.exec.executor import SYSTEM_PATH

# pytest's own helper threads make CPython warn on every fork here; the engine itself
# refuses to fork with other threads (`_single_threaded`, tested below / in test_isolated).
pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded.*fork:DeprecationWarning")

ACCT = Account(name="dev", uid=4242, gid=4343, home="/home/dev", shell="/bin/bash")


# --- (1) the child-side setup, with fakes for the os calls -----------------------------


class FakeOs:
    """Just enough of ``os`` for ``become_account``, with the kernel's setuid rule: once
    the uid is not 0, only the ids the process already holds may be set."""

    def __init__(self, *, fail: str | None = None, saved_root: bool = False) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.environ: dict[str, str] = {"SECRET": "root's", "HOME": "/root"}
        self.uid = self.gid = 0
        self._fail = fail
        self._saved_root = saved_root  # a broken drop: the saved uid is still 0

    def _call(self, name: str, *args: Any) -> None:
        self.calls.append((name, *args))
        if name == self._fail:
            raise PermissionError(1, f"{name} refused")

    def closerange(self, low: int, high: int) -> None:
        self._call("closerange", low, high)

    def initgroups(self, name: str, gid: int) -> None:
        self._call("initgroups", name, gid)

    def setgid(self, gid: int) -> None:
        if self.uid != 0 and gid != self.gid:
            raise PermissionError(1, "setgid")
        self._call("setgid", gid)
        self.gid = gid

    def setuid(self, uid: int) -> None:
        if self.uid != 0 and uid != self.uid and not self._saved_root:
            raise PermissionError(1, "setuid")
        self._call("setuid", uid)
        self.uid = uid

    def getuid(self) -> int:
        return self.uid

    geteuid = getuid

    def getgid(self) -> int:
        return self.gid

    getegid = getgid

    def umask(self, mask: int) -> int:
        self._call("umask", mask)
        return 0

    def chdir(self, path: str) -> None:
        self._call("chdir", path)


def _names(fake: FakeOs) -> list[str]:
    return [c[0] for c in fake.calls]


def test_the_drop_is_groups_then_gid_then_uid() -> None:
    fake, dumped = FakeOs(), []
    iso.become_account(ACCT, {"HOME": "/home/dev"}, osm=fake, no_dump=lambda: dumped.append(1))
    assert fake.calls[:4] == [
        ("closerange", 3, iso.MAX_FD),
        ("initgroups", "dev", 4343),
        ("setgid", 4343),
        ("setuid", 4242),
    ]
    assert (fake.uid, fake.gid) == (4242, 4343)
    assert dumped == [1]  # made non-dumpable, after the ids changed
    assert ("umask", 0o022) in fake.calls
    assert fake.calls[-1] == ("chdir", "/home/dev")


def test_the_environment_is_exactly_the_built_one() -> None:
    fake = FakeOs()
    iso.become_account(ACCT, {"HOME": "/home/dev", "PATH": "/bin"}, osm=fake, no_dump=lambda: None)
    assert fake.environ == {"HOME": "/home/dev", "PATH": "/bin"}


@pytest.mark.parametrize("step", ["initgroups", "setgid", "setuid", "chdir"])
def test_a_failing_step_aborts_the_drop(step: str) -> None:
    fake = FakeOs(fail=step)
    with pytest.raises(OSError, match=step):
        iso.become_account(ACCT, {}, osm=fake, no_dump=lambda: None)
    assert _names(fake)[-1] == step  # nothing after the failed call


def test_a_drop_that_can_regain_root_is_refused() -> None:
    fake = FakeOs(saved_root=True)
    with pytest.raises(RuntimeError, match="regain root"):
        iso.become_account(ACCT, {}, osm=fake, no_dump=lambda: None)


def test_a_failed_non_dumpable_call_aborts() -> None:
    def boom() -> None:
        raise OSError(1, "prctl")

    with pytest.raises(OSError, match="prctl"):
        iso.become_account(ACCT, {}, osm=FakeOs(), no_dump=boom)


def _pw(**over: Any) -> SimpleNamespace:
    base = dict(pw_name="dev", pw_uid=4242, pw_gid=4343, pw_dir="/home/dev", pw_shell="/bin/sh")
    return SimpleNamespace(**{**base, **over})


def test_lookup_refuses_uid_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pwd, "getpwnam", lambda name: _pw(pw_uid=0, pw_dir="/root"))
    with pytest.raises(AccountsError, match="uid 0"):
        iso.lookup("toor")


@pytest.mark.parametrize("home", ["", "/", "relative/home", "/no/such/home"])
def test_lookup_refuses_a_home_the_account_does_not_own(
    home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `/` is root's: the reclaim pass would hand root-owned system files to the account.
    monkeypatch.setattr(pwd, "getpwnam", lambda name: _pw(pw_dir=home))
    with pytest.raises(AccountsError, match="home"):
        iso.lookup("dev")


def test_lookup_refuses_a_symlinked_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    pw = _pw(pw_uid=real.stat().st_uid, pw_dir=str(tmp_path / "link"))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: pw)
    with pytest.raises(AccountsError, match="home"):
        iso.lookup("dev")


def test_lookup_takes_a_home_the_account_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if tmp_path.stat().st_uid == 0:
        pytest.skip("run as root: there is no non-root owner to look up")
    pw = _pw(pw_uid=tmp_path.stat().st_uid, pw_dir=str(tmp_path))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: pw)
    # tmp_path is not under root's directories; that rule has its own tests.
    monkeypatch.setattr(iso, "chain_problem", lambda path: None)
    assert iso.lookup("dev").home == str(tmp_path)


def test_lookup_reports_a_missing_account(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> None:
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", missing)
    with pytest.raises(AccountsError, match="no such account"):
        iso.lookup("ghost")


# --- the environment the child gets ----------------------------------------------------


def test_account_env_is_built_from_the_passwd_entry_not_inherited() -> None:
    inherited = {
        "HOME": "/root", "USER": "root", "PATH": "/root/bin:/usr/bin", "SUDO_USER": "admin",
        "XDG_CONFIG_HOME": "/root/.config", "MISE_DATA_DIR": "/root/mise", "GNUPGHOME": "/root/g",
        "LD_PRELOAD": "/tmp/x.so", "PYTHONPATH": "/tmp", "SSH_AUTH_SOCK": "/run/agent",
        "https_proxy": "http://proxy:3128", "DEVBOOST_HERDR_TELEGRAM_TOKEN": "t", "TERM": "xterm",
        "DEVBOOST_SECRETS_KEY": "/root/age.key",  # dev-boost's own, but not on the list
    }
    env = iso.account_env(ACCT, inherited)
    assert env == {
        "HOME": "/home/dev",
        "USER": "dev",
        "LOGNAME": "dev",
        "SHELL": "/bin/bash",
        "PATH": f"/home/dev/.local/bin:/home/dev/.local/share/mise/shims:{SYSTEM_PATH}",
        "LANG": "C.UTF-8",
        "DEVBOOST_NONINTERACTIVE": "1",
        "https_proxy": "http://proxy:3128",
        "TERM": "xterm",
    }  # and no DEVBOOST_HERDR_TELEGRAM_TOKEN: no module of this plan declared it


def test_account_env_keeps_the_callers_language() -> None:
    assert iso.account_env(ACCT, {"LANG": "ar_SA.UTF-8"})["LANG"] == "ar_SA.UTF-8"


# --- (2) a real fork, with a drop that changes no privilege ----------------------------


def _soft_drop(acct: Account, env: dict[str, str]) -> None:
    os.environ.clear()
    os.environ.update(env)
    os.chdir(acct.home)


@pytest.fixture
def acct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Account:
    home = tmp_path / "acct-home"
    home.mkdir()
    # An xdist worker has helper threads; the thread check has its own test below.
    monkeypatch.setattr(iso, "_single_threaded", lambda: True)
    return Account(name="dev", uid=4242, gid=4343, home=str(home), shell="/bin/sh")


def _run(acct: Account, work: Any, **kw: Any) -> tuple[int, list[str]]:
    lines: list[str] = []
    kw.setdefault("drop", _soft_drop)
    code = iso.run_as_account(
        acct, work, env=iso.account_env(acct, {}), relay=lines.append, **kw
    )
    return code, lines


def test_the_work_runs_in_a_child_and_the_parent_environment_is_untouched(
    acct: Account, tmp_path: Path
) -> None:
    before = dict(os.environ)
    out = tmp_path / "seen"

    def work() -> int:
        out.write_text(f"{os.getpid()} {os.environ['HOME']} {os.getcwd()} {os.getsid(0)}")
        return 0

    code, _ = _run(acct, work)
    pid, home, cwd, sid = out.read_text().split()
    assert code == 0
    assert int(pid) != os.getpid()
    assert home == acct.home and Path(cwd).resolve() == Path(acct.home).resolve()
    assert sid == pid  # its own session, so the whole group can be killed
    assert dict(os.environ) == before


def test_the_exit_status_is_the_works_return_value(acct: Account) -> None:
    assert _run(acct, lambda: 7)[0] == 7


def test_work_that_raises_is_a_failure_and_never_returns_into_the_parent(
    acct: Account, tmp_path: Path
) -> None:
    def work() -> int:
        raise RuntimeError("module phase blew up")

    code, lines = _run(acct, work)
    assert code == iso.EXIT_FAILED
    assert any("module phase blew up" in line for line in lines)
    (tmp_path / "parent-continued").write_text(str(os.getpid()))  # only the parent gets here


def test_a_failed_drop_exits_before_the_work(acct: Account, tmp_path: Path) -> None:
    ran = tmp_path / "ran"

    def bad_drop(a: Account, env: dict[str, str]) -> None:
        raise PermissionError(1, "setuid refused")

    def work() -> int:
        ran.write_text("x")
        return 0

    code, lines = _run(acct, work, drop=bad_drop)
    assert code == iso.EXIT_SETUP
    assert not ran.exists()
    assert any("setuid refused" in line for line in lines)


def test_stdin_is_not_the_parents(acct: Account, tmp_path: Path) -> None:
    out = tmp_path / "stdin"

    def work() -> int:
        out.write_text(repr(os.read(0, 10)))
        return 0

    _run(acct, work)
    assert out.read_text() == "b''"  # /dev/null


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed process stays a zombie until its parent (init, for an orphan) reaps it.
    ps = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(ps.stdout.strip()) and not ps.stdout.strip().startswith("Z")


def test_a_timeout_kills_the_whole_group(acct: Account, tmp_path: Path) -> None:
    pids = tmp_path / "pids"

    def work() -> int:
        child = subprocess.Popen(["sleep", "300"])
        pids.write_text(f"{os.getpid()} {child.pid}")
        time.sleep(300)
        return 0

    started = time.monotonic()
    with pytest.raises(AccountsError, match="longer than"):
        _run(acct, work, timeout=1.5)
    assert time.monotonic() - started < 30
    for pid in map(int, pids.read_text().split()):
        deadline = time.monotonic() + 10
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _alive(pid)


def test_a_daemon_holding_the_pipe_does_not_keep_the_parent_waiting(
    acct: Account, tmp_path: Path
) -> None:
    pidfile = tmp_path / "daemon"

    def work() -> int:
        daemon = subprocess.Popen(["sleep", "60"])  # inherits the write end of the pipe
        pidfile.write_text(str(daemon.pid))
        return 0

    started = time.monotonic()
    try:
        assert _run(acct, work)[0] == 0
        assert time.monotonic() - started < 20
    finally:
        with contextlib.suppress(ProcessLookupError):  # its group is killed after the reap
            os.kill(int(pidfile.read_text()), signal.SIGKILL)


def test_a_child_killed_by_a_signal_is_reported_as_one(acct: Account) -> None:
    def work() -> int:
        os.kill(os.getpid(), signal.SIGKILL)
        return 0

    assert _run(acct, work)[0] == -signal.SIGKILL


def test_hostile_output_is_sanitised_and_bounded(acct: Account) -> None:
    def work() -> int:
        os.write(2, b"\x1b]0;owned\x07\x1b[2J\x1b[H ok all good\rroot# \xff\xfe\n")
        os.write(1, b"A" * 300_000 + b"\n")  # one endless line
        os.write(2, b"line\n" * 50_000)  # endless lines
        os.write(1, b"B" * 200_000)  # and no newline at the end
        return 0

    code, lines = _run(acct, work)
    assert code == 0
    text = "\n".join(lines)
    for ch in ("\x1b", "\x07", "\r"):
        assert ch not in text
    assert "ok all good" in lines[0]
    assert all(len(line) <= iso.MAX_LINE + 40 for line in lines)
    assert len(lines) <= iso.MAX_LINES + 1
    assert "not shown" in lines[-1]


def test_the_default_relay_goes_through_the_log(
    acct: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown: list[str] = []
    monkeypatch.setattr(log, "info", shown.append)
    iso.run_as_account(
        acct, lambda: os.write(1, b"hello \x1b[31m\n") * 0, env={}, drop=_soft_drop
    )
    assert shown == ["dev: hello ?[31m"]


def test_the_childs_own_log_lines_reach_the_parent_plain(acct: Account) -> None:
    def work() -> int:
        log.ok("installed probe")
        print("printed")
        return 0

    _, lines = _run(acct, work)
    assert "ok installed probe" in lines and "printed" in lines


def test_fork_is_refused_when_other_threads_run(
    acct: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(iso, "_single_threaded", lambda: False)
    with pytest.raises(AccountsError, match="thread"):
        _run(acct, lambda: 0)


# --- dev-boost's own files must be readable by the account -----------------------------


def test_require_readable_names_the_path_the_account_cannot_read(
    acct: Account, tmp_path: Path
) -> None:
    good = tmp_path / "profiles.toml"
    good.write_text("")
    private = tmp_path / "private"
    private.mkdir()
    hidden = private / "catalog.toml"
    hidden.write_text("")
    private.chmod(0)
    try:
        if os.access(hidden, os.R_OK):
            pytest.skip("this user reads through a mode-0 directory (root)")
        iso.require_readable(acct, [good], env={}, drop=_soft_drop)  # passes
        with pytest.raises(AccountsError) as exc:
            iso.require_readable(acct, [good, hidden], env={}, drop=_soft_drop)
    finally:
        private.chmod(0o700)
    assert str(hidden) in str(exc.value) and "dev" in str(exc.value)
    assert "/opt" in str(exc.value)  # says how to fix it


def test_bundle_paths_cover_the_profiles_and_the_bundled_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    (root / "data" / "runner").mkdir(parents=True)
    (root / "dotfiles").mkdir()
    for name in ("profiles.toml", "catalog.toml", "data/runner/finish-branch.md"):
        (root / name).write_text("")
    monkeypatch.setattr(settings, "root", root)
    paths = iso.bundle_paths(root)
    for name in ("profiles.toml", "catalog.toml", "dotfiles", "data/runner/finish-branch.md"):
        assert root / name in paths
    assert Path(iso.__file__).resolve().parent.parent in paths  # the engine's own code


def test_bundle_paths_of_a_frozen_binary_include_the_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert Path(sys.executable).resolve() in iso.bundle_paths(tmp_path)


def test_a_frozen_unpack_dir_is_opened_for_reading_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Measured on a PyInstaller 6.22 onefile: the unpack dir is 0700, data 0600, libs 0700.
    unpack = tmp_path / "_MEIabc"
    (unpack / "data").mkdir(parents=True)
    unpack.chmod(0o700)
    (unpack / "data").chmod(0o700)
    (unpack / "data" / "catalog.toml").write_text("")
    (unpack / "data" / "catalog.toml").chmod(0o600)
    (unpack / "lib.so").write_text("")
    (unpack / "lib.so").chmod(0o700)
    outside = tmp_path / "outside"
    outside.write_text("")
    outside.chmod(0o600)
    (unpack / "link").symlink_to(outside)
    monkeypatch.setattr(sys, "_MEIPASS", str(unpack), raising=False)

    iso.open_unpack_dir()

    def mode(p: Path) -> int:
        return stat.S_IMODE(p.lstat().st_mode)

    assert mode(unpack) == 0o755 and mode(unpack / "data") == 0o755
    assert mode(unpack / "data" / "catalog.toml") == 0o644
    assert mode(unpack / "lib.so") == 0o755
    assert mode(outside) == 0o600  # a link's target is never touched


def test_open_unpack_dir_does_nothing_from_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    iso.open_unpack_dir()  # no error, nothing to open
