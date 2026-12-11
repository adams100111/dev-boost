"""shell.bash / shell.zsh: source the agent env file when there is one, and after a reboot ask
once, in a login shell on a terminal, to unlock the GitHub key. A sub-shell (herdr pane, tmux
window, agent shell) must never be asked: an agent would hang on the question.

The terminal is a pty from :func:`os.openpty` (as in test_zsh.py), not ``script``: the answer is
written to the pty before the shell starts, stdout and stderr stay separate pipes, and there is
no BSD (macOS) vs util-linux ``script`` argument split to handle."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from .conftest import MakeBin

PROMPT = "Unlock your GitHub key for agents? [Y/n] "
BASH = "/bin/bash" if Path("/bin/bash").exists() else shutil.which("bash") or "bash"
ZSH = shutil.which("zsh")

SHELLS = [
    pytest.param((BASH, "shell.bash"), id="bash"),
    pytest.param((ZSH, "shell.zsh"), id="zsh",
                 marks=pytest.mark.skipif(ZSH is None, reason="zsh not installed")),
]


class Box:
    """A HOME with the fragments, a runtime dir, a key and fake ssh-keygen / ssh-add."""

    def __init__(self, home: Path, tmp: Path, make_bin: MakeBin, bin_dir: Path) -> None:
        self.home, self.bin_dir = home, bin_dir
        self.run_dir = tmp / "run"
        self.run_dir.mkdir()
        self.log = tmp / "ssh-add.log"
        self.marker = self.run_dir / "devboost-ssh-unlock-declined"
        (home / ".ssh").mkdir()
        (home / ".ssh" / "id_ed25519").write_text("key\n", encoding="utf-8")
        self.agent_env = home / ".config" / "devboost" / "ssh-agent.env"
        self.agent_env.write_text(
            'export SSH_AUTH_SOCK="$XDG_RUNTIME_DIR/openssh_agent"\n', encoding="utf-8")
        self._make_bin = make_bin
        self.key(encrypted=True)
        self.agent(identities=False)

    def key(self, *, encrypted: bool) -> None:
        self._make_bin("ssh-keygen", "exit 1" if encrypted else "exit 0")

    def agent(self, *, identities: bool) -> None:
        # ssh-add -l: 0 = identities, 1 = agent up but empty. Other calls are logged.
        rc = 0 if identities else 1
        self._make_bin("ssh-add", f'[ "$1" = -l ] && exit {rc}\n'
                                  f'echo "$SSH_AUTH_SOCK $*" >> "{self.log}"')

    def added(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def run(self, shell: tuple[str | None, str], *, login: bool = True, tty: bool = True,
            answer: str = "\n", extra: dict[str, str] | None = None,
            ) -> subprocess.CompletedProcess[str]:
        exe, frag = shell
        assert exe is not None
        script = f'source "$HOME/.config/devboost/{frag}"; printf "SOCK=%s" "$SSH_AUTH_SOCK"'
        env = {
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "HOME": str(self.home),
            "ZDOTDIR": str(self.home),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_RUNTIME_DIR": str(self.run_dir),
            "HOMEBREW_PREFIX": str(self.home / "no-brew"),
            "TERM": "dumb",
            **(extra or {}),
        }
        # Still a login shell, minus the global profiles: macOS path_helper there would put
        # /usr/bin (the real ssh-add) ahead of the fakes.
        skip_global = "--noprofile" if frag == "shell.bash" else "-d"
        argv = [exe, skip_global, *(["-l"] if login else []), "-c", script]
        if not tty:
            return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30,
                                  stdin=subprocess.DEVNULL)
        leader, follower = os.openpty()
        try:
            os.write(leader, answer.encode())  # typed ahead; read by the prompt if it asks
            return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30,
                                  stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)


@pytest.fixture
def box(frag_home: Path, tmp_path: Path, make_bin: MakeBin, bin_dir: Path) -> Box:
    return Box(frag_home, tmp_path, make_bin, bin_dir)


@pytest.mark.parametrize("shell", SHELLS)
def test_no_agent_env_means_no_output_and_no_prompt(box: Box,
                                                    shell: tuple[str | None, str]) -> None:
    box.agent_env.unlink()  # macOS, or no passphrase: no env file is ever written
    res = box.run(shell, answer="y\n")
    assert PROMPT not in res.stderr
    assert res.stdout.endswith("SOCK=")
    assert box.added() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_login_tty_encrypted_empty_agent_prompts(box: Box,
                                                 shell: tuple[str | None, str]) -> None:
    res = box.run(shell, answer="\n")  # Enter = the default, yes
    sock = f"{box.run_dir}/openssh_agent"
    assert PROMPT in res.stderr
    assert res.stdout.endswith(f"SOCK={sock}")
    assert box.added() == [f"{sock} {box.home}/.ssh/id_ed25519"]
    assert not box.marker.exists()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("tty", [True, False], ids=["tty", "no-tty"])
def test_non_login_subshell_never_prompts(box: Box, shell: tuple[str | None, str],
                                          tty: bool) -> None:
    res = box.run(shell, login=False, tty=tty, answer="y\n")
    assert PROMPT not in res.stderr
    assert res.stdout.endswith(f"SOCK={box.run_dir}/openssh_agent")  # still uses the agent
    assert box.added() == []
    assert not box.marker.exists()


@pytest.mark.parametrize("shell", SHELLS)
def test_login_without_tty_never_prompts(box: Box, shell: tuple[str | None, str]) -> None:
    res = box.run(shell, tty=False)
    assert PROMPT not in res.stderr
    assert box.added() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_decline_writes_marker_and_is_not_asked_again(box: Box,
                                                      shell: tuple[str | None, str]) -> None:
    first = box.run(shell, answer="n\n")
    assert PROMPT in first.stderr
    assert box.marker.exists()
    second = box.run(shell, answer="y\n")
    assert PROMPT not in second.stderr
    assert box.added() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_unlocked_agent_does_not_prompt(box: Box, shell: tuple[str | None, str]) -> None:
    box.agent(identities=True)
    res = box.run(shell, answer="y\n")
    assert PROMPT not in res.stderr
    assert box.added() == []


@pytest.mark.parametrize("shell", SHELLS)
def test_key_without_passphrase_does_not_prompt(box: Box,
                                                shell: tuple[str | None, str]) -> None:
    box.key(encrypted=False)
    res = box.run(shell, answer="y\n")
    assert PROMPT not in res.stderr
    assert box.added() == []


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("extra", [
    # tmux opens every window as a login shell (empty default-command).
    pytest.param({"TMUX": "/tmp/tmux-1000/default,1,0"}, id="tmux"),
    pytest.param({"HERDR_ENV": "1"}, id="herdr"),
    pytest.param({"SHLVL": "2"}, id="nested"),  # e.g. an agent's `bash -l` on a pty
])
def test_nested_login_shell_never_prompts(box: Box, shell: tuple[str | None, str],
                                          extra: dict[str, str]) -> None:
    res = box.run(shell, answer="y\n", extra=extra)
    assert PROMPT not in res.stderr
    assert box.added() == []
    assert not box.marker.exists()
