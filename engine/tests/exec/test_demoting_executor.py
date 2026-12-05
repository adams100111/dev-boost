from __future__ import annotations

import inspect
import os
import pwd
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from devboost.exec import executor as executor_module
from devboost.exec.executor import (
    AccountFakeExecutor,
    DemotingExecutor,
    FakeExecutor,
    NoPromptSudoExecutor,
    RealExecutor,
    Result,
)


def test_privileged_command_runs_as_root_directly() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["dnf", "install", "-y", "ripgrep"], sudo=True)
    # sudo=False passed to inner -> no 'sudo' prefix recorded
    assert inner.calls == [["dnf", "install", "-y", "ripgrep"]]


#: The one PATH a demoted command runs with: the account's own tool dirs, then sudo's PATH.
#: ``$HOME`` is expanded by the account's own ``sh`` (``sudo -H`` set it), never by root.
_PATH = '$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH'
_SUDO = ["sudo", "--user=dev", "-H", "/bin/sh", "-c"]
_WRAP = [*_SUDO, f'PATH="{_PATH}" exec "$@"', "sh"]
#: `which`: the same system shell with the same PATH; `command -v` is a builtin, so the
#: probe starts no program the account could have planted (its own `sh` least of all).
_WHICH = [*_SUDO, f'PATH="{_PATH}"; command -v "$1" >/dev/null', "sh"]


@dataclass
class _RootHas(AccountFakeExecutor):
    """The account can run ``present``; root's own lookup also finds ``root_has``."""

    root_has: set[str] = field(default_factory=set)

    def which(self, cmd: str) -> bool:
        return cmd in self.root_has or super().which(cmd)


def test_unprivileged_command_demoted_to_target_user() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["chezmoi", "apply"])
    assert inner.calls == [[*_WRAP, "chezmoi", "apply"]]


def test_demoted_argv_carries_the_account_path() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["mise", "install", "node"])
    assert inner.calls == [[
        "sudo", "--user=dev", "-H", "/bin/sh", "-c",
        'PATH="$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH" exec "$@"',
        "sh", "mise", "install", "node",
    ]]


def test_demoted_arguments_stay_separate_argv_items() -> None:
    # Nothing from the caller is spliced into the shell string: a hostile argument is one
    # argv item that `exec "$@"` passes on untouched.
    inner = FakeExecutor()
    nasty = '"; rm -rf "$HOME'
    DemotingExecutor(inner, "dev").run(["echo", nasty, "$(id)"])
    assert inner.calls == [[*_WRAP, "echo", nasty, "$(id)"]]
    assert nasty not in inner.calls[0][6]


def test_root_run_command_never_gets_the_account_path() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["dnf", "install", "-y", "ripgrep"], sudo=True)
    assert inner.calls == [["dnf", "install", "-y", "ripgrep"]]
    assert not any("PATH" in a or "$HOME" in a for a in inner.calls[0])


def test_demoted_run_passes_every_option_through() -> None:
    seen: dict[str, Any] = {}

    class _Spy(FakeExecutor):
        def run(self, argv: Sequence[str], **kw: Any) -> Result:
            seen.update(kw)
            return Result(0)

    DemotingExecutor(_Spy(), "dev").run(
        ["x"], stdin="in", env={"A": "b"}, cwd=Path("/srv"), interactive=True, timeout=3.0
    )
    assert seen == {
        "sudo": False, "stdin": "in", "env": {"A": "b"}, "cwd": Path("/srv"),
        "interactive": True, "timeout": 3.0,
    }


def test_which_true_when_probe_succeeds() -> None:
    inner = AccountFakeExecutor(present={"mise"})
    assert DemotingExecutor(inner, "dev").which("mise") is True
    # the question is asked as the account, with the same PATH `run` uses
    assert inner.calls == [[*_WHICH, "mise"]]


def test_which_false_when_only_root_has_it() -> None:
    inner = _RootHas(root_has={"mise"})  # root's PATH has it; the account does not
    assert inner.which("mise") is True
    assert DemotingExecutor(inner, "dev").which("mise") is False


def test_which_name_is_an_argument_not_shell_text() -> None:
    inner = AccountFakeExecutor()
    assert DemotingExecutor(inner, "dev").which("x; touch /tmp/p") is False
    assert inner.calls == [[*_WHICH, "x; touch /tmp/p"]]


def test_which_and_run_share_one_path_string() -> None:
    src = inspect.getsource(executor_module)
    assert src.count(_PATH) == 1
    inner = FakeExecutor()
    ex = DemotingExecutor(inner, "dev")
    ex.run(["x"])
    ex.which("x")
    assert inner.calls[0][:5] == inner.calls[1][:5] == _SUDO
    assert _PATH in inner.calls[0][5] and _PATH in inner.calls[1][5]


def test_account_fake_answers_the_probe_from_present() -> None:
    inner = AccountFakeExecutor(present={"git"}, scripts={"sudo": Result(0, stdout="out")})
    ex = DemotingExecutor(inner, "dev")
    assert ex.which("git") is True and ex.which("nope") is False
    assert ex.run(["git", "status"]).stdout == "out"  # every other call: FakeExecutor's answer
    assert inner.calls[-1] == [*_WRAP, "git", "status"]


# --- root-run commands never resolve in account-writable directories ----------------

_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

Spawned = list[tuple[list[str], dict[str, str]]]


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> Spawned:
    """Every (argv, environment) the real executor would start. Nothing is started."""
    seen: Spawned = []

    def fake_run(
        cmd: Sequence[str], *, env: Mapping[str, str], **_: Any
    ) -> subprocess.CompletedProcess[str]:
        seen.append((list(cmd), dict(env)))
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


@pytest.fixture
def account_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The process as an accounts bootstrap leaves it: ``$HOME`` is the target account's
    home, which holds its own `dnf`, `tee` and `sudo` and names its own mise data dir."""
    home = tmp_path / "home" / "dev"
    for d in (home / ".local" / "bin", home / ".local" / "share" / "mise" / "shims"):
        d.mkdir(parents=True)
        for tool in ("dnf", "tee", "sudo"):
            (d / tool).write_text("#!/bin/sh\n")
            (d / tool).chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MISE_DATA_DIR", str(home / ".local" / "share" / "mise"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("PATH", f"{home}/.local/bin::.:/usr/bin")
    return home


def _assert_system_only(env: dict[str, str], home: Path) -> None:
    assert env["PATH"] == _SYSTEM_PATH
    for entry in env["PATH"].split(os.pathsep):
        assert entry and os.path.isabs(entry)  # an empty or relative entry is the cwd
        assert not Path(entry).is_relative_to(home)
    assert env["HOME"] == pwd.getpwuid(os.geteuid()).pw_dir != str(home)
    assert not [k for k in env if k.startswith(("MISE_", "XDG_"))]
    assert not [k for k, v in env.items() if str(home) in v]


def test_root_run_command_resolves_on_the_system_path_only(
    spawned: Spawned, account_home: Path
) -> None:
    ex = DemotingExecutor(RealExecutor(), "dev")
    ex.run(["dnf", "install", "-y", "ripgrep"], sudo=True, env={"NEEDRESTART_MODE": "a"})
    ex.run(["tee", "/etc/x"], sudo=True, stdin="x")
    assert [argv for argv, _ in spawned] == [
        ["dnf", "install", "-y", "ripgrep"], ["tee", "/etc/x"],
    ]
    for _, env in spawned:
        _assert_system_only(env, account_home)
    assert spawned[0][1]["NEEDRESTART_MODE"] == "a"  # the caller's own variables still arrive


def test_root_run_command_ignores_a_caller_path_and_home(
    spawned: Spawned, account_home: Path
) -> None:
    ex = DemotingExecutor(RealExecutor(), "dev")
    ex.run(
        ["dnf", "check-update"], sudo=True,
        env={"PATH": f"{account_home}/.local/bin", "HOME": str(account_home)},
    )
    _assert_system_only(spawned[0][1], account_home)


def test_demoted_command_finds_sudo_on_the_system_path(
    spawned: Spawned, account_home: Path
) -> None:
    # `sudo` is started by root: it must not be the account's own ~/.local/bin/sudo. The
    # account's dirs reach only the account's shell, through the wrapper's PATH.
    DemotingExecutor(RealExecutor(), "dev").run(["mise", "install", "node"])
    argv, env = spawned[0]
    assert argv == [*_WRAP, "mise", "install", "node"]
    _assert_system_only(env, account_home)


def test_demoted_which_is_launched_from_the_system_path(
    spawned: Spawned, account_home: Path
) -> None:
    assert DemotingExecutor(RealExecutor(), "dev").which("mise") is True
    argv, env = spawned[0]
    assert argv == [*_WHICH, "mise"]
    _assert_system_only(env, account_home)


def test_system_scope_survives_a_no_prompt_wrapper(
    spawned: Spawned, account_home: Path
) -> None:
    DemotingExecutor(NoPromptSudoExecutor(RealExecutor()), "dev").run(["tee", "/x"], sudo=True)
    _assert_system_only(spawned[0][1], account_home)


def test_system_scoped_which_does_not_search_the_account_home(account_home: Path) -> None:
    (account_home / ".local" / "bin" / "only-the-account-has-this").write_text("#!/bin/sh\n")
    (account_home / ".local" / "bin" / "only-the-account-has-this").chmod(0o755)
    assert RealExecutor().which("only-the-account-has-this") is True
    assert RealExecutor().system_scoped().which("only-the-account-has-this") is False


def test_self_run_keeps_the_users_own_tool_dirs(
    spawned: Spawned, account_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # devboost run by a user for themselves: unchanged. Their shims come first, and HOME
    # and the XDG/mise variables are their own.
    monkeypatch.setattr(os, "geteuid", lambda: 1000)  # a user, also where the suite is root
    RealExecutor().run(["mise", "install"])
    RealExecutor().run(["dnf", "install", "-y", "x"], sudo=True)
    shims = str(account_home / ".local" / "share" / "mise" / "shims")
    for _, env in spawned:
        parts = env["PATH"].split(os.pathsep)
        assert parts[0] == shims and str(account_home / ".local" / "bin") in parts
        assert env["HOME"] == str(account_home)
        assert env["XDG_DATA_HOME"] == str(account_home / ".local" / "share")
    assert spawned[1][0] == ["sudo", "dnf", "install", "-y", "x"]


# --- NoPromptSudoExecutor (ruling C-R18) -------------------------------------------


def test_no_prompt_sudo_runs_root_steps_as_sudo_n() -> None:
    inner = FakeExecutor(present={"brew"})
    ex = NoPromptSudoExecutor(inner)
    ex.run(["softwareupdate", "--install-rosetta"], sudo=True)
    ex.run(["brew", "list"])
    assert inner.calls == [
        ["sudo", "-n", "softwareupdate", "--install-rosetta"],
        ["brew", "list"],
    ]
    assert ex.which("brew") is True and ex.which("nope") is False


def test_no_prompt_sudo_passes_the_failure_through() -> None:
    # `sudo -n` without a cached timestamp exits 1 "a password is required": the step
    # fails at once instead of waiting on a prompt nobody can see.
    denied = Result(1, stderr="sudo: a password is required")
    ex = NoPromptSudoExecutor(FakeExecutor(scripts={"sudo": denied}))
    assert ex.run(["touch", "/x"], sudo=True) == denied


# --- root's side fails closed and never starts in a directory it was not given -------


class _NotScoped:
    """An executor that builds a real environment but cannot confine itself."""

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        return Result(0)

    def which(self, cmd: str) -> bool:
        return True


def test_an_executor_that_cannot_be_system_scoped_is_refused() -> None:
    # Handing it back unchanged would run root's commands on whatever PATH it builds.
    with pytest.raises(TypeError, match="system_scoped"):
        DemotingExecutor(_NotScoped(), "dev")
    with pytest.raises(TypeError, match="system_scoped"):
        executor_module.system_scoped(_NotScoped())


def test_a_recording_fake_is_still_accepted_as_it_is() -> None:
    fake = AccountFakeExecutor()
    assert executor_module.system_scoped(fake) is fake


@pytest.fixture
def started_in(monkeypatch: pytest.MonkeyPatch) -> list[Path | None]:
    """The working directory of every command the real executor would start."""
    seen: list[Path | None] = []

    def fake_run(
        cmd: Sequence[str], *, cwd: Path | None = None, **_: Any
    ) -> subprocess.CompletedProcess[str]:
        seen.append(cwd)
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def test_what_root_starts_runs_in_the_root_directory_unless_told(
    started_in: list[Path | None],
) -> None:
    # The process may stand anywhere, the account's own directories included: a root-run
    # command, and the sudo that launches a demoted one, start in `/` instead.
    ex = DemotingExecutor(RealExecutor(), "dev")
    ex.run(["dpkg", "-i", "x.deb"], sudo=True)
    ex.run(["mise", "install"])
    ex.run(["tee", "x"], sudo=True, cwd=Path("/srv"))
    assert started_in == [Path("/"), Path("/"), Path("/srv")]


def test_a_self_run_keeps_the_callers_directory(started_in: list[Path | None]) -> None:
    RealExecutor().run(["mise", "install"])
    assert started_in == [None]


# --- a caller's env= reaches the account's command, and no value is ever in argv ------


def _carry(*names: str) -> list[str]:
    """The demoted wrapper with `names` carried through sudo's env_reset."""
    return [*_WRAP[:3], f"--preserve-env={','.join(names)}", *_WRAP[3:]]


def test_demoted_command_carries_the_callers_variables_by_name() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(
        ["sdkmanager", "--list"], env={"ANDROID_HOME": "/home/dev/Android/Sdk", "GIT_ASKPASS": ""}
    )
    assert inner.calls == [[*_carry("ANDROID_HOME", "GIT_ASKPASS"), "sdkmanager", "--list"]]


def test_a_carried_value_is_in_sudos_environment_and_never_in_argv(
    spawned: Spawned, account_home: Path
) -> None:
    # argv is world-readable in `ps`; a process's environment is not.
    DemotingExecutor(RealExecutor(), "dev").run(["tool"], env={"API_KEY": "s3cr3t-value"})
    argv, env = spawned[0]
    assert argv == [*_carry("API_KEY"), "tool"]
    assert env["API_KEY"] == "s3cr3t-value"
    assert not [a for a in argv if "s3cr3t-value" in a]
    _assert_system_only(env, account_home)


def test_no_env_leaves_the_demoted_argv_as_it_was() -> None:
    inner = FakeExecutor()
    ex = DemotingExecutor(inner, "dev")
    ex.run(["x"])
    ex.run(["x"], env={})
    assert inner.calls == [[*_WRAP, "x"], [*_WRAP, "x"]]


@pytest.mark.parametrize("name", ["HOME", "PATH", "USER", "LOGNAME", "SHELL", "MAIL"])
def test_the_accounts_own_identity_variables_are_never_carried(name: str) -> None:
    # sudo -H and the passwd entry set them for the account; root's value must not win.
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["x"], env={name: "/root", "A": "b"})
    assert inner.calls == [[*_carry("A"), "x"]]


@pytest.mark.parametrize("name", ["A=B", "A,B", "A B", "1A", "", "-E", "A-B", "A\nB", "é"])
def test_a_variable_name_that_is_not_a_name_is_refused_before_anything_runs(name: str) -> None:
    inner = FakeExecutor()
    with pytest.raises(ValueError, match="environment variable name"):
        DemotingExecutor(inner, "dev").run(["x"], env={name: "v"})
    assert inner.calls == []


def test_root_run_command_gets_its_env_directly_and_no_sudo_flag() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["apt-get", "update"], sudo=True, env={"A": "b"})
    assert inner.calls == [["apt-get", "update"]]


# --- the account name is one argument sudo cannot read as an option or a uid ---------


def test_the_account_is_named_in_one_user_argument() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "john.doe").run(["true"])
    assert inner.calls[0][:3] == ["sudo", "--user=john.doe", "-H"]
    assert "-u" not in inner.calls[0]


@pytest.mark.parametrize("name", ["#0", "#1000", "-u", "--help", "%wheel", "a b", "", "0", "ALL"])
def test_a_name_sudo_could_misread_is_refused_before_anything_runs(name: str) -> None:
    # sudo(8) reads `#0` as uid 0 in `-u '#0'` and `--user=#0` alike.
    inner = FakeExecutor()
    with pytest.raises(ValueError, match="account name"):
        DemotingExecutor(inner, name)
    assert inner.calls == []


# --- root's own scripts, run as the account ------------------------------------------


class _Kw(FakeExecutor):
    """Records the keyword arguments of every call, index-aligned with ``calls``."""

    def __init__(self) -> None:
        super().__init__()
        self.kw: list[dict[str, Any]] = []

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        self.kw.append(kw)
        return super().run(argv, **kw)


def test_a_root_authored_script_runs_in_the_system_shell_on_the_system_path() -> None:
    inner = _Kw()
    DemotingExecutor(inner, "dev").run_script(
        'cat > "$1"', "target", stdin="data", timeout=5.0
    )
    assert inner.calls == [[
        *_SUDO, f'PATH={executor_module.SYSTEM_PATH}; export PATH; cat > "$1"', "sh", "target",
    ]]
    assert "$HOME" not in inner.calls[0][5].split(";")[0]  # no account directory on PATH
    assert inner.kw[0]["stdin"] == "data" and inner.kw[0]["timeout"] == 5.0


def test_the_which_probe_has_a_timeout() -> None:
    inner = _Kw()
    DemotingExecutor(inner, "dev").which("mise")
    assert inner.kw[0]["timeout"] and inner.kw[0]["timeout"] <= 60


def _plant(home: Path, *names: str) -> Path:
    """The account's own programs of those names in ~/.local/bin; each leaves a mark."""
    mark = home / "planted-ran"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        tool = bin_dir / name
        tool.write_text(f"#!/bin/sh\necho {name} >> {mark}\nexit 1\n", encoding="utf-8")
        tool.chmod(0o755)
    return mark


def _as_the_account(argv: list[str], home: Path) -> subprocess.CompletedProcess[str]:
    """Run what sudo would start (the argv after `sudo --user=dev -H`) with HOME=home."""
    assert argv[:3] == ["sudo", "--user=dev", "-H"]
    env = {"HOME": str(home), "PATH": executor_module.SYSTEM_PATH}
    return subprocess.run(  # noqa: S603
        argv[3:], env=env, capture_output=True, text=True, timeout=20, check=False
    )


def test_the_which_probe_never_starts_the_accounts_own_sh(tmp_path: Path) -> None:
    mark = _plant(tmp_path, "sh", "mytool")
    inner = FakeExecutor()
    ex = DemotingExecutor(inner, "dev")
    ex.which("mytool")
    ex.which("no-such-tool-here")
    found, missing = (_as_the_account(c, tmp_path) for c in inner.calls)
    assert found.returncode == 0  # the account's own tool dir is still searched
    assert missing.returncode != 0
    assert not mark.exists()  # ~/.local/bin/sh did not run


def test_a_root_authored_script_never_starts_the_accounts_own_tools(tmp_path: Path) -> None:
    mark = _plant(tmp_path, "sh", "cat", "mkdir", "chmod", "mv", "mktemp", "rm")
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run_script(
        'mkdir -p "$HOME/d" && cat /dev/null > "$HOME/d/f" && chmod 600 "$HOME/d/f"', timeout=5.0
    )
    done = _as_the_account(inner.calls[0], tmp_path)
    assert done.returncode == 0 and (tmp_path / "d" / "f").exists()
    assert not mark.exists()
