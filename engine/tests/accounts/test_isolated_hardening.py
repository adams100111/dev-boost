"""The fix wave on the isolated bootstrap: who controls the home's path, what the child
inherits, how it is confined and stopped, and where a frozen binary runs from."""

from __future__ import annotations

import os
import signal
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from devboost.accounts import bootstrap
from devboost.accounts import isolated as iso
from devboost.accounts.config import AccountsError
from devboost.accounts.isolated import Account
from devboost.core.osinfo import OsInfo
from devboost.core.settings import settings
from devboost.exec.executor import FakeExecutor, Result
from tests.accounts.test_isolated import ACCT, FakeOs

pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded.*fork:DeprecationWarning")

DIR, LINK = stat.S_IFDIR | 0o755, stat.S_IFLNK | 0o777


def _fs(entries: dict[str, tuple[Any, ...]]) -> dict[str, Any]:
    """lstat/readlink over a made-up tree: path -> (mode, uid[, link target])."""

    def lstat(path: str) -> Any:
        if path not in entries:
            raise FileNotFoundError(2, "No such file or directory", path)
        return SimpleNamespace(st_mode=entries[path][0], st_uid=entries[path][1])

    return {"lstat": lstat, "readlink": lambda path: entries[path][2]}


# --- 5(e): every directory above the home is root's --------------------------------------


def test_a_home_under_roots_directories_is_fine() -> None:
    fs = _fs({"/": (DIR, 0), "/home": (DIR, 0)})
    assert iso.chain_problem("/home", **fs) is None


@pytest.mark.parametrize(
    ("entries", "said"),
    [
        ({"/": (DIR, 0), "/srv": (DIR, 1000)}, "/srv does not belong to root"),
        ({"/": (DIR, 0), "/srv": (stat.S_IFDIR | 0o777, 0)}, "/srv is writable by others"),
        ({"/": (DIR, 0), "/srv": (stat.S_IFDIR | 0o775, 0)}, "/srv is writable by others"),
        ({"/": (DIR, 0), "/srv": (LINK, 1000, "/etc")}, "/srv does not belong to root"),
        ({"/": (DIR, 0)}, "/srv cannot be read"),
    ],
)
def test_a_directory_somebody_else_controls_is_named(entries: Any, said: str) -> None:
    assert said in (iso.chain_problem("/srv", **_fs(entries)) or "")


def test_roots_own_link_is_followed_and_its_target_checked() -> None:
    tree: dict[str, tuple[Any, ...]] = {
        "/": (DIR, 0), "/home": (LINK, 0, "var/home"), "/var": (DIR, 0), "/var/home": (DIR, 0),
    }
    assert iso.chain_problem("/home", **_fs(tree)) is None
    tree["/var"] = (DIR, 1000)
    assert "/var does not belong to root" in (iso.chain_problem("/home", **_fs(tree)) or "")


def test_a_link_loop_ends() -> None:
    tree: dict[str, tuple[Any, ...]] = {"/": (DIR, 0), "/a": (LINK, 0, "/a")}
    assert "too many links" in (iso.chain_problem("/a", **_fs(tree)) or "")


def test_lookup_refuses_a_home_under_a_directory_root_does_not_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd

    pw = SimpleNamespace(pw_name="dev", pw_uid=tmp_path.stat().st_uid, pw_gid=1,
                         pw_dir=str(tmp_path), pw_shell="/bin/sh")
    monkeypatch.setattr(pwd, "getpwnam", lambda name: pw)
    monkeypatch.setattr(iso, "chain_problem", lambda path: "/data does not belong to root")
    with pytest.raises(AccountsError, match="only root controls — /data does not belong"):
        iso.lookup("dev")


# --- 4: the environment carries only what this plan's modules declare ---------------------

TELEGRAM = {"DEVBOOST_HERDR_TELEGRAM_TOKEN": "123:abc", "DEVBOOST_HERDR_TELEGRAM_CHAT_ID": "42"}
LINUX = [OsInfo("fedora", "fedora", "x86_64"), OsInfo("ubuntu", "debian", "x86_64"),
         OsInfo("arch", "arch", "x86_64")]


def _declared(profile: str, os_info: OsInfo) -> set[str]:
    modules, plan = bootstrap.isolated_plan([profile], settings.root, os_info)
    return {n for pm in plan if pm.skip_reason is None for n in modules[pm.name].env_names}


def test_an_undeclared_variable_does_not_reach_the_account() -> None:
    env = iso.account_env(ACCT, {**TELEGRAM, "TERM": "xterm"})
    assert not set(TELEGRAM) & set(env) and env["TERM"] == "xterm"


def test_a_declared_variable_does() -> None:
    env = iso.account_env(ACCT, TELEGRAM, declared=TELEGRAM)
    assert {k: env[k] for k in TELEGRAM} == TELEGRAM


@pytest.mark.parametrize("os_info", LINUX, ids=lambda o: o.family)
def test_herdr_plugins_declares_the_telegram_variables_and_the_runner_closure_nothing(
    os_info: OsInfo,
) -> None:
    assert _declared("brain-tools", os_info) == set(TELEGRAM)
    assert _declared("runner", os_info) == set()


# --- 5(d): no new privileges --------------------------------------------------------------


def test_no_new_privs_is_set_after_the_drop_and_before_the_environment() -> None:
    fake = FakeOs()
    order: list[Any] = []
    iso.become_account(
        ACCT, {"HOME": "/home/dev"}, osm=fake, no_dump=lambda: order.append("no_dump"),
        no_new_privs=lambda: order.append(("no_new_privs", fake.uid)),
    )
    assert order == [("no_new_privs", ACCT.uid), "no_dump"]


def test_a_failed_no_new_privs_aborts_the_drop() -> None:
    def boom() -> None:
        raise OSError(1, "prctl")

    with pytest.raises(OSError):
        iso.become_account(ACCT, {}, osm=FakeOs(), no_dump=lambda: None, no_new_privs=boom)


# --- 5(a,b): the fork branch and the parent's signals -------------------------------------


def _soft_drop(acct: Account, env: dict[str, str]) -> None:
    os.environ.clear()
    os.environ.update(env)
    os.chdir(acct.home)


@pytest.fixture
def acct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Account:
    home = tmp_path / "acct-home"
    home.mkdir()
    monkeypatch.setattr(iso, "_single_threaded", lambda: True)
    return Account(name="dev", uid=4242, gid=4343, home=str(home), shell="/bin/sh")


def _run(acct: Account, work: Any, **kw: Any) -> int:
    kw.setdefault("drop", _soft_drop)
    kw.setdefault("relay", lambda line: None)
    return iso.run_as_account(acct, work, env=iso.account_env(acct, {}), **kw)


@pytest.mark.skipif(
    not hasattr(os, "waitid"),
    reason="without os.waitid the exit is learned by reaping, and no group is killed after",
)
def test_without_a_scope_what_the_work_left_running_is_killed_before_the_reap(
    acct: Account, tmp_path: Path
) -> None:
    """No systemd, so no scope: a helper the work started and did not wait for (blocked
    on a FIFO, or made to fork) is in the child's process group, and goes with it,
    while the exited child still holds the group's id (``iso._reap``)."""
    import subprocess
    import time

    left = tmp_path / "left.pid"

    def work() -> int:
        helper = subprocess.Popen(["sleep", "600"])  # noqa: S603, S607
        left.write_text(str(helper.pid))
        return 0

    assert _run(acct, work) == 0
    pid = int(left.read_text())
    for _ in range(50):  # init reaps it; until then it is still a pid
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, 9)
        pytest.fail("the helper outlived the work")


def test_nothing_unwinds_out_of_the_fork_branch(
    acct: Account, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt before the child's own guard must not return into the caller's code
    in the child: that code is the parent's, and the child is still root."""

    def interrupted(*args: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(iso, "_in_child", interrupted)
    marker = tmp_path / "ran-twice"
    code = _run(acct, lambda: 0)
    with marker.open("a") as fh:  # the parent's code after the call: once, in the parent
        fh.write(f"{os.getpid()}\n")
    assert code == iso.EXIT_SETUP
    assert marker.read_text() == f"{os.getpid()}\n"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_stopped_parent_kills_and_reaps_the_child_first(
    acct: Account, tmp_path: Path, signum: int
) -> None:
    pidfile = tmp_path / "child.pid"

    def work() -> int:
        pidfile.write_text(str(os.getpid()))
        time.sleep(60)
        return 0

    before = signal.getsignal(signum)
    old_alarm = signal.signal(signal.SIGALRM, lambda *_: os.kill(os.getpid(), signum))
    signal.setitimer(signal.ITIMER_REAL, 1.0)
    try:
        with pytest.raises(SystemExit) as stopped:
            _run(acct, work)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_alarm)
    assert stopped.value.code == 128 + signum
    with pytest.raises(ProcessLookupError):  # killed and reaped: no such process is left
        os.kill(int(pidfile.read_text()), 0)
    assert signal.getsignal(signum) is before  # the handler was only ours for the phase


# --- 5(c): the account's slice -------------------------------------------------------------


class SpyScope:
    def __init__(self, marker: Path, fail: bool = False) -> None:
        self.marker, self.fail, self.events = marker, fail, []  # type: ignore[var-annotated]

    def adopt(self, pid: int) -> None:
        self.events.append(("adopt", pid != os.getpid(), self.marker.exists()))
        if self.fail:
            raise AccountsError("could not place the bootstrap in user-4242.slice")

    def kill(self) -> None:
        self.events.append(("kill", self.marker.exists()))


def test_the_child_is_placed_before_it_starts_and_the_scope_is_killed_after(
    acct: Account, tmp_path: Path
) -> None:
    marker = tmp_path / "work-ran"
    scope = SpyScope(marker)

    def work() -> int:
        marker.write_text("x")
        return 7

    assert _run(acct, work, scope=scope) == 7
    # adopted: another pid than ours, before the work wrote anything; killed after it.
    assert scope.events == [("adopt", True, False), ("kill", True)]


def test_a_child_that_cannot_be_placed_never_runs(acct: Account, tmp_path: Path) -> None:
    marker = tmp_path / "work-ran"
    scope = SpyScope(marker, fail=True)
    with pytest.raises(AccountsError, match="could not place"):
        _run(acct, lambda: marker.write_text("x") and 0, scope=scope)
    assert not marker.exists()
    assert scope.events[-1] == ("kill", False)


def test_a_timeout_also_kills_the_scope(acct: Account, tmp_path: Path) -> None:
    scope = SpyScope(tmp_path / "unused")

    def work() -> int:
        time.sleep(60)
        return 0

    with pytest.raises(AccountsError, match="was killed"):
        _run(acct, work, scope=scope, timeout=0.5)
    assert scope.events[-1][0] == "kill"


def _scope(ex: FakeExecutor, cgroup: str) -> iso.SliceScope:
    return iso.SliceScope(ex, ACCT, cgroup_of=lambda pid: cgroup, sleep=lambda s: None)


def test_the_scope_is_made_in_the_accounts_slice_with_the_childs_pid() -> None:
    ex = FakeExecutor()
    unit = f"devboost-bootstrap-4242-{os.getpid()}.scope"
    scope = _scope(ex, f"0::/user.slice/user-4242.slice/{unit}\n")
    scope.adopt(777)
    assert ex.calls == [[
        "sudo", "busctl", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
        unit, "fail", "2", "PIDs", "au", "1", "777", "Slice", "s", "user-4242.slice", "0",
    ]]
    scope.kill()
    assert ex.calls[-1] == ["sudo", "systemctl", "kill", "--signal=SIGKILL", unit]


def test_a_scope_can_be_given_another_name_than_the_bootstraps() -> None:
    ex = FakeExecutor()
    unit = f"devboost-other-4242-{os.getpid()}.scope"
    scope = iso.SliceScope(
        ex, ACCT, unit_prefix="devboost-other", sleep=lambda s: None,
        cgroup_of=lambda pid: f"0::/user.slice/user-4242.slice/{unit}\n",
    )
    assert scope.unit == unit
    scope.adopt(777)
    scope.kill()
    assert unit in ex.calls[0] and ex.calls[-1][-1] == unit


def test_slice_scope_passes_the_name_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(iso, "_SYSTEMD_RUNNING", tmp_path)
    scope = iso.slice_scope(FakeExecutor(), ACCT, unit_prefix="devboost-other")
    assert scope is not None and scope.unit == f"devboost-other-4242-{os.getpid()}.scope"


@pytest.mark.parametrize(
    ("answer", "cgroup"),
    [
        (Result(1, stderr="Call failed: Access denied"), ""),
        (Result(0), "0::/user.slice/user-1000.slice/session-3.scope\n"),  # never moved
    ],
)
def test_a_child_that_is_not_in_the_scope_afterwards_is_an_error(
    answer: Result, cgroup: str
) -> None:
    with pytest.raises(AccountsError, match=r"user-4242\.slice"):
        _scope(FakeExecutor(scripts={"busctl": answer}), cgroup).adopt(777)


def test_a_host_without_systemd_gets_no_scope_and_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core import log

    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    monkeypatch.setattr(iso, "_SYSTEMD_RUNNING", tmp_path / "absent")
    assert iso.slice_scope(FakeExecutor(), ACCT) is None
    assert said and "does not run systemd" in said[0]
    monkeypatch.setattr(iso, "_SYSTEMD_RUNNING", tmp_path)
    assert isinstance(iso.slice_scope(FakeExecutor(), ACCT), iso.SliceScope)


# --- 5(g): the phase timeout ---------------------------------------------------------------


def test_the_phase_timeout_is_half_an_hour_unless_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "bootstrap_timeout", None)
    assert iso.phase_timeout() == 30 * 60
    monkeypatch.setattr(settings, "bootstrap_timeout", "5400")
    assert iso.phase_timeout() == 5400


@pytest.mark.parametrize("bad", ["soon", "0", "-5", "inf", "nan"])
def test_a_timeout_that_is_not_a_time_is_refused(bad: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "bootstrap_timeout", bad)
    with pytest.raises(AccountsError, match="DEVBOOST_BOOTSTRAP_TIMEOUT"):
        iso.phase_timeout()


def test_the_timeout_setting_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from devboost.core.settings import Settings

    monkeypatch.setenv("DEVBOOST_BOOTSTRAP_TIMEOUT", "90")
    assert Settings().bootstrap_timeout == "90"


# --- 7: the staged copy of the frozen binary -----------------------------------------------


FILE = stat.S_IFREG | 0o755
STAGE = "/opt/devboost"


def _staged() -> str:
    import devboost

    return f"{STAGE}/devboost-{devboost.__version__}"


class Staging(FakeExecutor):
    """Records the commands; a ``mv`` into place leaves a root-owned 0755 file there."""

    def __init__(self, entries: dict[str, tuple[Any, ...]], **kw: Any) -> None:
        super().__init__(**kw)
        self.entries = {"/": (DIR, 0), "/opt": (DIR, 0), STAGE: (DIR, 0), **entries}
        self.fs = _fs(self.entries)

    def run(self, argv: Any, **kw: Any) -> Result:
        res = super().run(argv, **kw)
        if argv[0] == "mv" and res.ok:
            self.entries[argv[-1]] = (FILE, 0)
        if argv[:2] == ["install", "-d"] and res.ok:
            self.entries[argv[-1]] = (DIR, 0)
        return res

    def restaged(self) -> bool:
        return any(c[1] == "mv" for c in self.calls)


@pytest.fixture
def stage_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(iso, "STAGE_DIR", Path(STAGE))


def test_staging_makes_a_root_owned_directory_and_replaces_the_copy_atomically(
    tmp_path: Path, stage_dir: None
) -> None:
    ex = Staging({}, scripts={"cmp": Result(1)})  # no copy yet, or another build
    dest = iso.stage_binary(ex, source=tmp_path / "devboost", **ex.fs)
    name = Path(_staged()).name
    assert str(dest) == _staged()
    assert ex.calls == [
        ["sudo", "install", "-d", "-m", "0755", "-o", "root", "-g", "root", "/opt/devboost"],
        ["sudo", "chown", "root:root", "/opt/devboost"],
        ["sudo", "chmod", "0755", "/opt/devboost"],
        ["sudo", "cmp", "-s", str(tmp_path / "devboost"), str(dest)],
        ["sudo", "install", "-m", "0755", "-o", "root", "-g", "root",
         str(tmp_path / "devboost"), f"{dest}.new"],
        ["sudo", "mv", "-f", f"{dest}.new", str(dest)],
        ["sudo", "find", "/opt/devboost", "-maxdepth", "1", "-type", "f", "-name",
         "devboost-*", "!", "-name", name, "-delete"],
    ]


def test_an_identical_copy_is_reused(tmp_path: Path, stage_dir: None) -> None:
    ex = Staging({_staged(): (FILE, 0)})  # cmp says: the same, and it is root's
    iso.stage_binary(ex, source=tmp_path / "devboost", **ex.fs)
    assert not ex.restaged()


@pytest.mark.parametrize(
    "existing",
    [
        (FILE, 1005),  # the same bytes, but the file is an account's to rewrite
        (stat.S_IFREG | 0o775, 0),  # group-writable
        (stat.S_IFREG | 0o757, 0),  # world-writable
        (LINK, 0, "/home/dev/devboost"),  # not a file at all
    ],
)
def test_an_identical_copy_somebody_else_can_write_is_staged_again(
    tmp_path: Path, stage_dir: None, existing: tuple[Any, ...]
) -> None:
    ex = Staging({_staged(): existing})  # cmp says: the same
    dest = iso.stage_binary(ex, source=tmp_path / "devboost", **ex.fs)
    assert ex.restaged() and ex.entries[str(dest)] == (FILE, 0)


@pytest.mark.parametrize(
    "above",
    [{"/opt": (DIR, 1005)}, {"/opt": (stat.S_IFDIR | 0o777, 0)}, {"/": (DIR, 1005)}],
)
def test_a_staged_copy_under_a_directory_somebody_else_controls_is_refused(
    tmp_path: Path, stage_dir: None, above: dict[str, tuple[Any, ...]]
) -> None:
    """Root cannot make /opt its own from here: the copy is never handed back to run,
    and root writes nothing under a name somebody else could have put there."""
    ex = Staging({_staged(): (FILE, 0), **above})
    with pytest.raises(AccountsError, match="refusing to run an account bootstrap from"):
        iso.stage_binary(ex, source=tmp_path / "devboost", **ex.fs)
    assert ex.calls == []


def test_a_file_where_a_directory_above_the_stage_should_be_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """lstat of a name below a file is ENOTDIR, not ENOENT: a refusal like the other
    chain failures, never a traceback."""
    monkeypatch.setattr(iso, "STAGE_DIR", Path("/opt/dev/boost"))
    ex = Staging({"/opt": (FILE, 0)})

    def lstat(path: str) -> Any:
        if path.startswith("/opt/"):
            raise NotADirectoryError(20, "Not a directory", path)
        return ex.fs["lstat"](path)

    with pytest.raises(AccountsError, match="refusing to run .* /opt is not a directory"):
        iso.stage_binary(ex, source=tmp_path / "devboost", lstat=lstat, readlink=ex.fs["readlink"])
    assert ex.calls == []


def test_a_stage_directory_that_is_not_there_yet_is_made_under_roots_directories(
    tmp_path: Path, stage_dir: None
) -> None:
    ex = Staging({}, scripts={"cmp": Result(1)})
    del ex.entries[STAGE]  # the first run on this machine
    dest = iso.stage_binary(ex, source=tmp_path / "devboost", **ex.fs)
    assert ex.calls[0][:3] == ["sudo", "install", "-d"] and ex.entries[str(dest)] == (FILE, 0)


def test_a_copy_that_is_still_not_roots_after_staging_is_refused(
    tmp_path: Path, stage_dir: None
) -> None:
    class Stubborn(Staging):
        def run(self, argv: Any, **kw: Any) -> Result:
            res = super().run(argv, **kw)
            if argv[0] == "mv":
                self.entries[argv[-1]] = (FILE, 1005)  # somebody swapped it at once
            return res

    ex = Stubborn({}, scripts={"cmp": Result(1)})
    with pytest.raises(AccountsError, match="refusing to run an account bootstrap from"):
        iso.stage_binary(ex, source=tmp_path / "devboost", **ex.fs)


@pytest.mark.parametrize("step", ["install", "chown", "mv"])
def test_a_failed_staging_step_is_an_error(tmp_path: Path, step: str) -> None:
    ex = FakeExecutor(scripts={"cmp": Result(1), step: Result(1)})
    with pytest.raises(AccountsError, match="could not put a copy"):
        iso.stage_binary(ex, source=tmp_path / "devboost", **_fs({"/": (DIR, 0), "/opt": (DIR, 0)}))


def test_a_binary_somebody_else_could_replace_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "devboost"
    binary.write_bytes(b"ELF")
    with pytest.raises(AccountsError, match="refusing to run an account bootstrap from"):
        iso.require_rooted(binary)  # tmp_path is not root's
    monkeypatch.setattr(iso, "chain_problem", lambda path, **fs: None)
    if binary.stat().st_uid != 0:
        with pytest.raises(AccountsError, match="root-owned file"):
            iso.require_rooted(binary)  # the directories pass, the file is not root's
