from __future__ import annotations

import inspect
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from devboost.exec import executor as executor_module
from devboost.exec.executor import DemotingExecutor, FakeExecutor, NoPromptSudoExecutor, Result


def test_privileged_command_runs_as_root_directly() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["dnf", "install", "-y", "ripgrep"], sudo=True)
    # sudo=False passed to inner -> no 'sudo' prefix recorded
    assert inner.calls == [["dnf", "install", "-y", "ripgrep"]]


#: The one PATH a demoted command runs with: the account's own tool dirs, then sudo's PATH.
#: ``$HOME`` is expanded by the account's own ``sh`` (``sudo -H`` set it), never by root.
_PATH = '$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH'
_WRAP = ["sudo", "-u", "dev", "-H", "sh", "-c", f'PATH="{_PATH}" exec "$@"', "sh"]
_PROBE = ["sh", "-c", 'command -v "$1" >/dev/null', "sh"]


@dataclass
class _RootHas(FakeExecutor):
    """Root's PATH has ``present``; the account can run only what is in ``account_has``."""

    account_has: set[str] = field(default_factory=set)

    def run(self, argv: Sequence[str], **kw: Any) -> Result:
        super().run(argv, **kw)
        if list(argv[-5:-1]) == _PROBE:
            return Result(0 if argv[-1] in self.account_has else 1)
        return Result(0)


def test_unprivileged_command_demoted_to_target_user() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["chezmoi", "apply"])
    assert inner.calls == [[*_WRAP, "chezmoi", "apply"]]


def test_demoted_argv_carries_the_account_path() -> None:
    inner = FakeExecutor()
    DemotingExecutor(inner, "dev").run(["mise", "install", "node"])
    assert inner.calls == [[
        "sudo", "-u", "dev", "-H", "sh", "-c",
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
    inner = _RootHas(account_has={"mise"})
    assert DemotingExecutor(inner, "dev").which("mise") is True
    # the question is asked as the account, with the same wrapper `run` uses
    assert inner.calls == [[*_WRAP, *_PROBE, "mise"]]


def test_which_false_when_only_root_has_it() -> None:
    inner = _RootHas(present={"mise"})  # root's PATH has it; the account does not
    assert inner.which("mise") is True
    assert DemotingExecutor(inner, "dev").which("mise") is False


def test_which_name_is_an_argument_not_shell_text() -> None:
    inner = _RootHas()
    assert DemotingExecutor(inner, "dev").which("x; touch /tmp/p") is False
    assert inner.calls == [[*_WRAP, *_PROBE, "x; touch /tmp/p"]]


def test_which_and_run_share_one_path_string() -> None:
    src = inspect.getsource(executor_module)
    assert src.count(_PATH) == 1
    inner = FakeExecutor()
    ex = DemotingExecutor(inner, "dev")
    ex.run(["x"])
    ex.which("x")
    assert inner.calls[0][:8] == inner.calls[1][:8] == _WRAP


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
