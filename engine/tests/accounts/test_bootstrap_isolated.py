"""``bootstrap_user(isolated=True)``: the module phase runs in a child that became the
account; root's process never takes the account's HOME and never reads its files.

Every test forks for real with a drop that changes no privilege (the tests are not root):
what is asserted is *which process* did the work, recorded by pid in files."""

from __future__ import annotations

import os
import pwd
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

import devboost
from devboost.accounts import bootstrap
from devboost.accounts import isolated as iso
from devboost.accounts.config import AccountsError, ManagedUser
from devboost.accounts.isolated import Account
from devboost.core import log
from devboost.core import plan as plan_module
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Executor, FakeExecutor, Result
from devboost.model import Ctx, Module

# pytest's own helper threads make CPython warn on every fork here; the engine itself
# refuses to fork with other threads (`_single_threaded`, tested below / in test_isolated).
pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded.*fork:DeprecationWarning")

FEDORA = OsInfo("fedora", "fedora", "x86_64")


def _user(**over: object) -> ManagedUser:
    base = dict(
        name="dev", enabled=True, shell="/bin/bash", lock_shell=False, linger=False,
        privilege="none", sudo_commands=(), ram=None, cpu=None, tasks=None, disk=None,
        ssh_authorized_keys=(), bootstrap_profiles=("probes",),
    )
    base.update(over)
    return ManagedUser(**base)  # type: ignore[arg-type]


def _soft_drop(acct: Account, env: dict[str, str]) -> None:
    os.environ.clear()
    os.environ.update(env)
    os.chdir(acct.home)


@dataclass
class ScopedSpy(FakeExecutor):
    """A parent executor whose system-scoped form is a different, marked object."""

    scoped: FakeExecutor = field(default_factory=FakeExecutor)

    def system_scoped(self) -> Executor:
        return self.scoped


#: What the parent's hooks saw (the hooks run in this process, so a list is enough).
HOOKS: list[dict[str, Any]] = []


class Probe(Module):
    """Writes through ``~/.config/probe`` and records the pid of the process that did."""

    name = "probe"
    profiles: ClassVar[tuple[str, ...]] = ("probes",)

    @staticmethod
    def _target() -> Path:
        return Path(os.environ["HOME"]) / ".config" / "probe"

    def verify(self, ctx: Ctx) -> bool:
        return self._target().exists()

    def install(self, ctx: Ctx) -> None:
        self._target().parent.mkdir(parents=True, exist_ok=True)
        self._target().write_text(f"{os.getpid()} {type(ctx.ex).__name__}")

    def host_setup(self, ctx: Ctx) -> None:
        ctx.ex.run(["rm", "-f", "/etc/legacy"], sudo=True)
        HOOKS.append({
            "pid": os.getpid(), "HOME": os.environ.get("HOME"), "ex": ctx.ex,
            "child_ran": self._target().exists(),
        })


class NeedsRoot(Module):
    name = "needs-root"
    profiles: ClassVar[tuple[str, ...]] = ("rooty",)

    def verify(self, ctx: Ctx) -> bool:
        return False

    def install(self, ctx: Ctx) -> None:
        ctx.ex.run(["dnf", "install", "-y", "quota"], sudo=True)


class Nvidia(Module):
    name = "nvidia-probe"
    category = "hardware-nvidia"

    def verify(self, ctx: Ctx) -> bool:
        return False

    def install(self, ctx: Ctx) -> None:
        (Path(os.environ["HOME"]) / "nvidia-ran").write_text("x")

    def host_setup(self, ctx: Ctx) -> None:
        HOOKS.append({"nvidia": True})


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "acct-home"
    h.mkdir()
    HOOKS.clear()
    (tmp_path / "profiles.toml").write_text(
        '[profiles]\nprobes = ["probe"]\nrooty = ["needs-root"]\n', encoding="utf-8"
    )
    if h.stat().st_uid == 0:
        pytest.skip("run as root: lookup() refuses a uid-0 account, and the home must be its own")
    pw = SimpleNamespace(  # the uid that owns the home: lookup() checks it
        pw_name="dev", pw_uid=h.stat().st_uid, pw_gid=4343, pw_dir=str(h), pw_shell="/bin/sh"
    )
    monkeypatch.setattr(pwd, "getpwnam", lambda name: pw)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(iso, "become_account", _soft_drop)
    monkeypatch.setattr(iso, "_single_threaded", lambda: True)
    monkeypatch.setattr(iso, "chain_problem", lambda path, **fs: None)  # tmp_path is not root's
    monkeypatch.setattr(iso, "slice_scope", lambda ex, acct: None)  # has its own tests
    monkeypatch.setattr(iso, "bundle_paths", lambda root: [root / "profiles.toml"])
    monkeypatch.setattr(
        bootstrap, "load",
        lambda: {"probe": Probe, "needs-root": NeedsRoot, "nvidia-probe": Nvidia},
    )
    monkeypatch.setattr(bootstrap, "reclaim_home", lambda h, **kw: [])
    return h


def _go(tmp_path: Path, ex: Executor | None = None, **over: object) -> None:
    ctx = Ctx(os=FEDORA, ex=ex or FakeExecutor())
    bootstrap.bootstrap_user(ctx, _user(**over), root=tmp_path, isolated=True)


# --- (2) the module phase runs in the child; the parent's HOME never changes -----------


def test_the_module_phase_runs_in_the_child_with_the_account_executor(
    home: Path, tmp_path: Path
) -> None:
    before = os.environ["HOME"]
    _go(tmp_path)
    pid, executor = (home / ".config" / "probe").read_text().split()
    assert int(pid) != os.getpid()
    assert executor == "AccountExecutor"  # runs the account's commands directly
    assert os.environ["HOME"] == before
    assert HOOKS[0]["HOME"] == before  # nor did it change while root's part ran


def test_the_parent_never_assigns_home(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = os.getpid()
    seen: list[str] = []
    real = os.environ.__class__.__setitem__

    def spy(self: Any, key: str, value: str) -> None:
        if os.getpid() == parent and key == "HOME":
            seen.append(value)
        real(self, key, value)

    monkeypatch.setattr(os.environ.__class__, "__setitem__", spy)
    _go(tmp_path)
    assert seen == []


# --- (3) a planted symlink is written by the child, not by root's process --------------


def test_a_planted_symlink_is_followed_by_the_child_not_the_parent(
    home: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / ".config").symlink_to(outside)  # what a hostile account plants
    _go(tmp_path)
    writer = int((outside / "probe").read_text().split()[0])
    assert writer != os.getpid()


# --- exit status and failure reporting --------------------------------------------------


def test_a_failed_module_fails_the_bootstrap(home: Path, tmp_path: Path) -> None:
    with pytest.raises(AccountsError, match="module"):
        _go(tmp_path, bootstrap_profiles=("rooty",))


def test_the_isolated_path_never_walks_the_accounts_home(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing here writes in the home as root, so there is nothing to hand back, and a
    walk would be root reading a tree the account controls."""
    walked: list[Path] = []

    def walk(h: Path, **kw: Any) -> list[Path]:
        walked.append(h)
        return []

    monkeypatch.setattr(bootstrap, "reclaim_home", walk)
    _go(tmp_path)
    with pytest.raises(AccountsError):
        _go(tmp_path, bootstrap_profiles=("rooty",))
    assert walked == []


class Interactive(FakeExecutor):
    """Records which calls asked for the terminal."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.interactive: list[bool] = []

    def run(self, argv: Any, **kw: Any) -> Result:
        self.interactive.append(bool(kw.get("interactive")))
        return super().run(argv, **kw)


def test_a_process_that_is_not_root_hands_the_step_to_root(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`devboost brain` runs as the admin: one root command does the account's part."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    for name in [n for n in os.environ if n.startswith("DEVBOOST_")]:
        monkeypatch.delenv(name)
    # The root process reads the same settings as this one; what the account gets is
    # chosen there. Names only: a value is never an argument.
    monkeypatch.setenv("DEVBOOST_BOOTSTRAP_TIMEOUT", "5400")
    monkeypatch.setenv("DEVBOOST_USERS_PATH", "/srv/admin/users.toml")
    monkeypatch.setenv("TERM", "xterm")
    ex = Interactive()
    _go(tmp_path, ex)
    assert ex.calls == [[
        "sudo", "--preserve-env=DEVBOOST_BOOTSTRAP_TIMEOUT,DEVBOOST_USERS_PATH", "--",
        sys.executable, "-P", "-m", "devboost.cli.app",
        "accounts", "bootstrap", "dev", "--root", str(tmp_path),
    ]]
    assert ex.interactive == [True]  # in the foreground: sudo may ask for the password
    assert ex.cwds == [Path("/")]  # root's process never starts in the caller's directory
    assert not (home / ".config").exists() and HOOKS == []  # nothing ran in this process


def test_the_keep_services_switch_travels_to_the_root_process(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`devboost runner` sets it; the root process's apt installs must still see it."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    for name in [n for n in os.environ if n.startswith("DEVBOOST_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("DEVBOOST_KEEP_SERVICES", "1")
    ex = Interactive()
    _go(tmp_path, ex)
    assert ex.calls[0][:3] == ["sudo", "--preserve-env=DEVBOOST_KEEP_SERVICES", "--"]


def test_a_failed_hand_over_is_an_error(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(AccountsError, match="status 1"):
        _go(tmp_path, FakeExecutor(scripts={"sudo": Result(1)}))


def test_the_process_root_was_handed_never_hands_over_again(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    ex = FakeExecutor()
    with pytest.raises(AccountsError, match="as root"):
        bootstrap.bootstrap_user(
            Ctx(os=FEDORA, ex=ex), _user(), root=tmp_path, isolated=True, handed_over=True
        )
    assert ex.calls == []


def test_a_frozen_binary_outside_the_stage_dir_is_staged_and_run_from_there(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The binary get.sh installs is in the admin's home, which the account cannot
    read: root copies it to a root-owned place and the bootstrap runs from the copy."""
    binary = tmp_path / "admin-home" / "devboost"
    binary.parent.mkdir()
    binary.write_bytes(b"ELF")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_MEI1"), raising=False)
    monkeypatch.setattr(sys, "executable", str(binary))
    monkeypatch.setattr(iso, "STAGE_DIR", tmp_path / "stage")
    monkeypatch.setattr(iso, "rooted_problem", lambda path, **fs: None)  # tmp_path is not root's
    ex = Interactive(scripts={"cmp": Result(1)})
    _go(tmp_path, ex)
    staged = str(tmp_path / "stage" / f"devboost-{devboost.__version__}")
    assert ex.calls[-1] == [staged, "accounts", "bootstrap", "dev", "--root", str(tmp_path)]
    assert ex.interactive[-1] is True
    assert ["install", "-m", "0755", "-o", "root", "-g", "root", str(binary), f"{staged}.new"] \
        in ex.calls
    assert ["mv", "-f", f"{staged}.new", staged] in ex.calls
    assert HOOKS == []  # the copy does the work, not this process


def test_a_staged_copy_that_is_not_roots_is_never_run(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check is the parent's, before the hand-over: the copy does not get to run
    first and vouch for itself."""
    binary = tmp_path / "admin-home" / "devboost"
    binary.parent.mkdir()
    binary.write_bytes(b"ELF")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_MEI1"), raising=False)
    monkeypatch.setattr(sys, "executable", str(binary))
    monkeypatch.setattr(iso, "STAGE_DIR", tmp_path / "stage")  # this user's, not root's
    ex = Interactive()
    with pytest.raises(AccountsError, match="refusing to run an account bootstrap from"):
        _go(tmp_path, ex)
    assert not any("bootstrap" in c for c in ex.calls)



def test_an_unreadable_bundle_stops_before_any_change(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(iso, "bundle_paths", lambda root: [tmp_path / "missing.toml"])
    ex = FakeExecutor()
    with pytest.raises(AccountsError, match="missing.toml"):
        _go(tmp_path, ex)
    assert HOOKS == [] and ex.calls == [] and not (home / ".config").exists()


# --- (5) root's part of a module runs in the parent, first, system-scoped ---------------


def test_the_host_hook_runs_in_the_parent_before_the_child(home: Path, tmp_path: Path) -> None:
    ex = ScopedSpy()
    _go(tmp_path, ex)
    (hook,) = HOOKS
    assert hook["pid"] == os.getpid()
    assert hook["child_ran"] is False
    # Through the system-scoped executor, as root itself: no `sudo` in front.
    assert ex.scoped.calls == [["rm", "-f", "/etc/legacy"]]
    assert ex.calls == []


def test_a_dry_run_runs_no_host_hook(home: Path, tmp_path: Path) -> None:
    ctx = Ctx(os=FEDORA, ex=FakeExecutor(), dry_run=True)
    bootstrap.bootstrap_user(ctx, _user(), root=tmp_path, isolated=True)
    assert HOOKS == [] and not (home / ".config").exists()


def test_a_failing_host_hook_stops_before_the_child(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Probe, ctx: Ctx) -> None:
        raise RuntimeError("apt is locked")

    monkeypatch.setattr(Probe, "host_setup", boom)
    with pytest.raises(AccountsError, match="apt is locked"):
        _go(tmp_path)
    assert not (home / ".config").exists()


def test_an_install_refused_to_keep_what_is_installed_is_its_own_error(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep mode (`devboost runner`): apt would upgrade something, so the package was
    not installed. The caller is told which package and why, to hand the owner the
    command; nothing runs as the account."""
    from devboost.exec.primitives import pkg

    def refused(self: Probe, ctx: Ctx) -> None:
        raise pkg.WouldChangeInstalled(
            "apt", "apt-get install -s libatomic1", "would upgrade: libc6",
            packages=("libatomic1",),
        )

    monkeypatch.setattr(Probe, "host_setup", refused)
    with pytest.raises(bootstrap.HostInstallRefused) as err:
        _go(tmp_path)
    assert isinstance(err.value, AccountsError)
    assert err.value.packages == ("libatomic1",)
    assert err.value.reason == "would upgrade: libc6"
    assert err.value.fix == "sudo apt-get install libatomic1"
    assert "-s" not in err.value.fix  # the owner's command, never the simulation
    assert "sudo apt-get install libatomic1" in str(err.value)
    # Another module's host step may have installed its package before or after.
    assert "libatomic1 was not installed" in str(err.value)
    assert "Nothing was installed" not in str(err.value)
    assert not (home / ".config").exists()


def test_the_package_index_is_refreshed_by_root_before_the_child(
    home: Path, tmp_path: Path
) -> None:
    ex = FakeExecutor()
    ctx = Ctx(os=OsInfo("ubuntu", "debian", "x86_64"), ex=ex)
    bootstrap.bootstrap_user(ctx, _user(), root=tmp_path, isolated=True)
    assert ["apt-get", "update"] in ex.calls
    assert not [c for c in ex.calls if c[0] == "sudo"]  # root itself: no sudo, no demotion


# --- (7) the gpu-vendor file of the account is never read by root -----------------------


def test_the_accounts_gpu_vendor_file_injects_nothing_and_is_not_read(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = home / ".local" / "state" / "devboost" / "gpu-vendor"
    marker.parent.mkdir(parents=True)
    marker.write_text("nvidia")
    reads = tmp_path / "gpu-reads"
    real = plan_module._read_gpu_vendor

    def spy(path: Path | None) -> str:
        with reads.open("a") as fh:
            fh.write(f"{os.getpid()}\n")
        return real(path)

    monkeypatch.setattr(plan_module, "_read_gpu_vendor", spy)
    # Even with root's own HOME pointing at a marker that says nvidia.
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    _go(tmp_path)
    assert not reads.exists()  # neither process read a marker
    assert not (home / "nvidia-ran").exists() and {"nvidia": True} not in HOOKS


# --- (6) the legacy path stays, and says the home is trusted ---------------------------


def test_the_in_process_path_warns_that_the_home_is_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[str] = []
    monkeypatch.setattr(log, "warn", warned.append)
    monkeypatch.setattr(bootstrap, "_run_profiles", lambda c, tokens, root: [])
    bootstrap.bootstrap_user(Ctx(os=FEDORA, ex=FakeExecutor()), _user(), root=tmp_path)
    assert len(warned) == 1 and "trusted" in warned[0] and "dev" in warned[0]


def test_the_isolated_path_does_not_warn(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[str] = []
    monkeypatch.setattr(log, "warn", warned.append)
    _go(tmp_path)
    assert warned == []

