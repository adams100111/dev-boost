from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from devboost.exec.executor import FakeExecutor, RealExecutor, Result, _prepend_mise_dirs


def test_fake_records_calls_and_sudo_prefix() -> None:
    ex = FakeExecutor()
    ex.run(["dnf", "install", "-y", "ripgrep"], sudo=True)
    ex.run(["rpm", "-q", "ripgrep"])
    assert ex.calls == [
        ["sudo", "dnf", "install", "-y", "ripgrep"],
        ["rpm", "-q", "ripgrep"],
    ]


def test_fake_scripts_and_present() -> None:
    ex = FakeExecutor(scripts={"rpm": Result(1)}, present={"rg"})
    assert ex.run(["rpm", "-q", "x"]).code == 1
    assert ex.run(["true"]).ok
    assert ex.which("rg") is True
    assert ex.which("nope") is False


def test_real_which_finds_python() -> None:
    assert RealExecutor().which("python3") is True
    assert RealExecutor().which("definitely-not-a-real-binary-xyz") is False


def test_prepend_mise_dirs_adds_shims_before_existing_path() -> None:
    """mise shims and ~/.local/bin must appear before existing PATH entries."""
    original = "/usr/bin:/usr/local/bin"
    augmented = _prepend_mise_dirs(original)
    parts = augmented.split(os.pathsep)
    shims_idx = next((i for i, p in enumerate(parts) if "mise" in p and "shims" in p), None)
    usr_bin_idx = next((i for i, p in enumerate(parts) if p == "/usr/bin"), None)
    assert shims_idx is not None, "mise shims dir not found in augmented PATH"
    assert usr_bin_idx is not None
    assert shims_idx < usr_bin_idx, "mise shims must come before /usr/bin"


def test_prepend_mise_dirs_is_idempotent() -> None:
    """Calling _prepend_mise_dirs twice must not duplicate dirs."""
    path = _prepend_mise_dirs("/usr/bin")
    twice = _prepend_mise_dirs(path)
    parts_once = path.split(os.pathsep)
    parts_twice = twice.split(os.pathsep)
    assert parts_once == parts_twice


def test_prepend_mise_dirs_handles_empty_path() -> None:
    result = _prepend_mise_dirs("")
    assert "mise" in result or ".local/bin" in result


def test_real_executor_run_has_mise_on_path() -> None:
    """RealExecutor.run passes an env that includes mise shims in PATH."""
    ex = RealExecutor()
    result = ex.run(["sh", "-c", "echo $PATH"])
    assert result.ok
    assert "mise" in result.stdout or ".local" in result.stdout


def test_real_executor_run_missing_binary_returns_127_not_raise() -> None:
    """A missing command must yield Result(127), never raise FileNotFoundError.

    verify() methods probe tools that may not be installed yet (e.g. `dotnet
    --list-sdks`); the executor seam must report this as a non-ok Result so the
    runner treats it as "not installed" rather than crashing with a traceback.
    """
    ex = RealExecutor()
    result = ex.run(["definitely-not-a-real-binary-xyz", "--version"])
    assert not result.ok
    assert result.code == 127
    assert "definitely-not-a-real-binary-xyz" in result.stderr


def test_real_executor_runs_in_cwd_when_given(tmp_path: Path) -> None:
    """Some third-party scripts resolve their own helpers relative to the *caller's* cwd
    (Ventoy2Disk.sh captures `OLDDIR=$(pwd)` before cd'ing to its own directory), so the
    seam must be able to say where a command runs."""
    ex = RealExecutor()
    result = ex.run(["pwd"], cwd=tmp_path)
    assert result.ok
    assert result.stdout.strip() == str(tmp_path)


def test_real_executor_without_cwd_keeps_the_process_directory() -> None:
    ex = RealExecutor()
    assert ex.run(["pwd"]).stdout.strip() == str(Path.cwd())


def test_prepend_mise_dirs_includes_dotnet_tools() -> None:
    """`dotnet tool install -g` (aspire, csharp-ls, csharpier) lands in ~/.dotnet/tools;
    dev-boost must find those in-session, not just via the interactive shell."""
    from pathlib import Path

    augmented = _prepend_mise_dirs("/usr/bin")
    parts = augmented.split(os.pathsep)
    dotnet = str(Path.home() / ".dotnet" / "tools")
    assert dotnet in parts
    assert parts.index(dotnet) < parts.index("/usr/bin")


def test_darwin_path_includes_homebrew_after_user_dirs() -> None:
    out = _prepend_mise_dirs("/usr/bin", system="Darwin").split(os.pathsep)
    assert out.index("/opt/homebrew/bin") < out.index("/usr/bin")
    assert "/opt/homebrew/sbin" in out
    assert out[0].endswith(".local/share/mise/shims")


def test_linux_path_has_no_homebrew() -> None:
    assert "/opt/homebrew/bin" not in _prepend_mise_dirs("/usr/bin", system="Linux")


def test_homebrew_not_duplicated() -> None:
    path = f"/opt/homebrew/bin{os.pathsep}/usr/bin"
    out = _prepend_mise_dirs(path, system="Darwin").split(os.pathsep)
    assert out.count("/opt/homebrew/bin") == 1


def test_a_subclass_with_its_own_init_is_still_a_self_run_executor() -> None:
    # A subclass that defines __init__ without calling RealExecutor's (a test's device
    # executor does) must still run commands and answer `which`.
    class Device(RealExecutor):
        def __init__(self) -> None:
            self.label = "device"

    device = Device()
    result = device.run([sys.executable, "-c", "print('ran')"])
    assert result.ok and result.stdout.strip() == "ran"
    assert device.which("sh") is True


def test_output_that_is_not_utf8_is_decoded_with_replacement_not_raised() -> None:
    # A command's output is whatever bytes it likes; under an accounts bootstrap, an
    # account's. It must come back as a Result, never as a UnicodeDecodeError.
    code = "import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe\\x80 end'); " \
           "sys.stderr.buffer.write(b'err \\xc3\\x28')"
    result = RealExecutor().run([sys.executable, "-c", code])
    assert result.ok
    assert result.stdout.startswith("ok ") and result.stdout.endswith(" end")
    assert "\ufffd" in result.stdout and result.stderr.startswith("err ")


# ── sudo=True in a process that is already root ──────────────────────────────
class _Ran:
    returncode = 0
    stdout = ""
    stderr = ""


def _capture(monkeypatch: pytest.MonkeyPatch, euid: int) -> list[tuple[list[str], dict[str, str]]]:
    import subprocess

    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(cmd: list[str], **kw: object) -> _Ran:
        seen.append((cmd, kw["env"]))  # type: ignore[arg-type]
        return _Ran()

    monkeypatch.setattr(os, "geteuid", lambda: euid)
    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def test_root_runs_a_sudo_command_itself_on_the_system_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A root login on a minimal host has no `sudo`: every such call was a 127. Root gets
    what sudo would have given the command: the system PATH and root's own home."""
    from devboost.exec.executor import SYSTEM_PATH, RealExecutor

    monkeypatch.setenv("HOME", "/home/somebody")
    seen = _capture(monkeypatch, 0)
    RealExecutor().run(["apt-get", "update"], sudo=True, env={"DEBIAN_FRONTEND": "noninteractive"})
    [(cmd, env)] = seen
    assert cmd == ["apt-get", "update"]
    assert env["PATH"] == SYSTEM_PATH and env["HOME"] != "/home/somebody"
    assert env["DEBIAN_FRONTEND"] == "noninteractive"  # which sudo's env_reset dropped


def test_a_user_still_goes_through_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    from devboost.exec.executor import RealExecutor

    seen = _capture(monkeypatch, 1000)
    RealExecutor().run(["apt-get", "update"], sudo=True)
    assert seen[0][0] == ["sudo", "apt-get", "update"]


def test_root_without_sudo_keeps_its_own_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the sudo=True call changes: a plain command as root is run as before."""
    from devboost.exec.executor import SYSTEM_PATH, RealExecutor

    seen = _capture(monkeypatch, 0)
    RealExecutor().run(["true"])
    assert seen[0][0] == ["true"] and seen[0][1]["PATH"] != SYSTEM_PATH


@pytest.mark.parametrize("var", ["TMPDIR", "TEMP", "TMP"])
def test_a_system_scoped_command_never_gets_the_callers_temp_directory(
    monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    """Under `sudo -E` the caller's TMPDIR can be a directory that caller owns: root's
    `mktemp -d` there would hand them what root downloads before root runs it."""
    from devboost.exec.executor import RealExecutor

    monkeypatch.setenv(var, "/home/somebody/tmp")
    seen = _capture(monkeypatch, 0)
    RealExecutor().system_scoped().run(["mktemp", "-d"])
    RealExecutor().run(["mktemp", "-d"], sudo=True)  # root's own command
    assert [var in env for _cmd, env in seen] == [False, False]


@pytest.mark.parametrize("var", ["TMPDIR", "TEMP", "TMP"])
def test_a_temp_directory_that_is_roots_alone_is_kept(
    monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    """The way to run on a machine whose /tmp is mounted noexec: an absolute path whose
    whole chain is root's and writable by nobody else stays in root's commands."""
    from devboost.exec import executor

    asked: list[str] = []
    monkeypatch.setattr(executor, "chain_problem", lambda path: asked.append(path))
    monkeypatch.setenv(var, "/var/lib/roots-tmp")
    seen = _capture(monkeypatch, 0)
    executor.RealExecutor().system_scoped().run(["mktemp", "-d"])
    executor.RealExecutor().run(["mktemp", "-d"], sudo=True)
    assert [env.get(var) for _cmd, env in seen] == ["/var/lib/roots-tmp"] * 2
    assert "/var/lib/roots-tmp" in asked


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("roots-tmp", None),  # relative: where it is depends on who starts the command
        ("", None),
        ("/var/tmp", "/var/tmp is writable by others than root"),
    ],
)
def test_a_temp_directory_that_is_not_roots_alone_is_dropped(
    monkeypatch: pytest.MonkeyPatch, value: str, problem: str | None
) -> None:
    from devboost.exec import executor

    monkeypatch.setattr(executor, "chain_problem", lambda path: problem)
    monkeypatch.setenv("TMPDIR", value)
    assert "TMPDIR" not in executor._system_env(None)
    executor.drop_unsafe_temp_env()
    assert "TMPDIR" not in os.environ


def test_a_dropped_temp_directory_is_said_once_with_its_name_value_and_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from devboost.core import log
    from devboost.exec import executor

    said: list[str] = []
    monkeypatch.setattr(log, "warn", said.append)
    monkeypatch.setattr(
        executor, "chain_problem", lambda path: "/home/noura does not belong to root"
    )
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TMPDIR", "/home/noura/tmp\x1b[2J")
    monkeypatch.setenv("TMP", "scratch")
    executor.drop_unsafe_temp_env()
    assert len(said) == 1
    assert "TMPDIR=/home/noura/tmp?[2J (/home/noura does not belong to root)" in said[0]
    assert "TMP=scratch (it is not an absolute path)" in said[0]
    assert "\x1b" not in said[0]
    executor.drop_unsafe_temp_env()  # gone from the environment: nothing more to say
    assert len(said) == 1
