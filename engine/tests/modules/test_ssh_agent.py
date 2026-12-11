"""The machine's own ssh-agent: systemd user unit + linger on Linux, Keychain on macOS."""

from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec import invoker
from devboost.exec.executor import Result
from devboost.model import Ctx
from devboost.modules import _ssh_agent as agent
from tests.scripted import Scripted

UBUNTU = OsInfo(distro="ubuntu", family="debian", arch="x86_64", headless=True)
MAC = OsInfo(distro="macos", family="macos", arch="aarch64")
FP = "SHA256:abcDEF123ghiJKL456mnoPQR789stuVWX012yzABCD"

#: Ubuntu 26.04's /usr/lib/systemd/user/ssh-agent.socket (hp-ubts), trimmed.
UBUNTU_SOCKET = (
    "# /usr/lib/systemd/user/ssh-agent.socket\n[Socket]\nListenStream=%t/openssh_agent\n"
    "ExecStartPost=/usr/bin/systemctl --user set-environment "
    "SSH_AUTH_SOCK=%t/openssh_agent\n"
)
#: Fedora's openssh-clients-10.6p2-1.fc46 ssh-agent.socket, trimmed: another path.
FEDORA_SOCKET = (
    "# /usr/lib/systemd/user/ssh-agent.socket\n[Socket]\nListenStream=%t/ssh-agent.socket\n"
    "Service=ssh-agent.service\n"
)
CAT = ("systemctl", "--user", "cat", "ssh-agent.socket")
SHOW = ("systemctl", "--user", "show", "-p", "LoadState", "--value", "ssh-agent.socket")
LOADED = Result(0, stdout="loaded\n")
NOT_FOUND = Result(0, stdout="not-found\n")
NO_BUS = Result(1, stderr="Failed to connect to bus: No medium found")
GETENV = ("launchctl", "getenv", "SSH_AUTH_SOCK")
LAUNCHD_SOCK = "/private/tmp/com.apple.launchd.Ab12Cd34/Listeners"
LAUNCHD = Result(0, stdout=LAUNCHD_SOCK + "\n")
LINGER = ("loginctl", "show-user", "dev", "-p", "Linger", "--value")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(run))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/forwarded")
    monkeypatch.setattr(invoker, "run_user_name", lambda: "dev")
    return h


def _ctx(os_info: OsInfo = UBUNTU, answers: dict[tuple[str, ...], Result] | None = None) -> Ctx:
    return Ctx(os=os_info, ex=Scripted(answers=dict(answers or {})))


def _ex(ctx: Ctx) -> Scripted:
    assert isinstance(ctx.ex, Scripted)
    return ctx.ex


def _own_unit(home: Path) -> Path:
    return home / ".config" / "systemd" / "user" / "devboost-ssh-agent.service"


def test_linux_uses_distro_socket_unit_when_present(home: Path) -> None:
    ctx = _ctx(answers={SHOW: LOADED, CAT: Result(0, stdout=UBUNTU_SOCKET)})
    agent.ensure_agent(ctx)
    calls = _ex(ctx).calls
    assert ["systemctl", "--user", "enable", "--now", "ssh-agent.socket"] in calls
    assert not _own_unit(home).exists()
    assert not any("devboost-ssh-agent.service" in c for c in calls)


def test_linux_writes_own_unit_when_absent(home: Path) -> None:
    ctx = _ctx(answers={SHOW: NOT_FOUND})
    agent.ensure_agent(ctx)
    text = _own_unit(home).read_text(encoding="utf-8")
    assert "ExecStart=/usr/bin/ssh-agent -D -a %t/openssh_agent\n" in text
    assert "WantedBy=default.target" in text
    calls = _ex(ctx).calls
    assert ["systemctl", "--user", "daemon-reload"] in calls
    assert ["systemctl", "--user", "enable", "--now", "devboost-ssh-agent.service"] in calls
    assert ["systemctl", "--user", "enable", "--now", "ssh-agent.socket"] not in calls


def test_linux_writes_own_unit_when_distro_socket_listens_elsewhere(home: Path) -> None:
    # Fedora and Arch ship ssh-agent.socket on %t/ssh-agent.socket: not the one path.
    ctx = _ctx(answers={SHOW: LOADED, CAT: Result(0, stdout=FEDORA_SOCKET)})
    agent.ensure_agent(ctx)
    assert _own_unit(home).exists()
    assert ["systemctl", "--user", "enable", "--now", "ssh-agent.socket"] not in _ex(ctx).calls


def test_linger_and_environment_d_written(home: Path) -> None:
    ctx = _ctx(answers={
        SHOW: LOADED, CAT: Result(0, stdout=UBUNTU_SOCKET), LINGER: Result(0, "no\n"),
    })
    agent.ensure_agent(ctx)
    assert ["sudo", "loginctl", "enable-linger", "dev"] in _ex(ctx).calls
    envd = home / ".config" / "environment.d" / "50-devboost-ssh-agent.conf"
    assert envd.read_text(encoding="utf-8") == "SSH_AUTH_SOCK=${XDG_RUNTIME_DIR}/openssh_agent\n"
    assert agent.agent_env() == home / ".config" / "devboost" / "ssh-agent.env"
    assert agent.agent_env().read_text(encoding="utf-8") == (
        'export SSH_AUTH_SOCK="$XDG_RUNTIME_DIR/openssh_agent"\n'
    )


def test_second_run_rewrites_nothing(home: Path) -> None:
    answers = {SHOW: NOT_FOUND, LINGER: Result(0, "no\n")}
    agent.ensure_agent(_ctx(answers=answers))
    files = [
        _own_unit(home),
        home / ".config" / "environment.d" / "50-devboost-ssh-agent.conf",
        agent.agent_env(),
    ]
    before = [p.stat().st_mtime_ns for p in files]
    for p in files:  # make any rewrite visible in mtime
        p.chmod(0o444)
    ctx = _ctx(answers={SHOW: NOT_FOUND, LINGER: Result(0, "yes\n")})
    agent.ensure_agent(ctx)
    assert [p.stat().st_mtime_ns for p in files] == before
    calls = _ex(ctx).calls
    assert ["systemctl", "--user", "daemon-reload"] not in calls
    assert ["sudo", "loginctl", "enable-linger", "dev"] not in calls


def test_ensure_agent_does_nothing_on_macos(home: Path) -> None:
    ctx = _ctx(MAC)
    agent.ensure_agent(ctx)
    assert _ex(ctx).calls == []
    assert not agent.agent_env().exists()


def test_machine_socket_falls_back_to_run_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr("os.getuid", lambda: 1000)
    assert agent.machine_socket() == "/run/user/1000/openssh_agent"


def test_unlock_targets_machine_socket_not_forwarded(home: Path, tmp_path: Path) -> None:
    (tmp_path / "run" / "openssh_agent").touch()
    ctx = _ctx()
    key = home / ".ssh" / "id_ed25519"
    assert agent.unlock(ctx, key) is True
    ex = _ex(ctx)
    assert ex.calls == [["ssh-add", str(key)]]
    assert ex.envs == [{"SSH_AUTH_SOCK": str(tmp_path / "run" / "openssh_agent")}]
    assert ex.interactives == [True]


def test_unlock_reports_failure(home: Path, tmp_path: Path) -> None:
    (tmp_path / "run" / "openssh_agent").touch()
    ctx = _ctx(answers={("ssh-add",): Result(1, stderr="Bad passphrase")})
    assert agent.unlock(ctx, home / ".ssh" / "id_ed25519") is False


def test_macos_unlock_uses_keychain(home: Path) -> None:
    # SSH_AUTH_SOCK=/tmp/forwarded (the fixture): an SSH session into the Mac that
    # forwards an agent. The key goes to the Mac's own launchd agent all the same.
    ctx = _ctx(MAC, {GETENV: LAUNCHD})
    key = home / ".ssh" / "id_ed25519"
    assert agent.unlock(ctx, key) is True
    ex = _ex(ctx)
    assert ex.calls == [list(GETENV), ["ssh-add", "--apple-use-keychain", str(key)]]
    assert ex.envs[1] == {"SSH_AUTH_SOCK": LAUNCHD_SOCK}
    assert ex.interactives[1] is True


def test_macos_unlock_without_launchd_agent_fails(home: Path) -> None:
    ctx = _ctx(MAC, {GETENV: Result(0, stdout="\n")})
    assert agent.unlock(ctx, home / ".ssh" / "id_ed25519") is False
    assert not any(c[0] == "ssh-add" for c in _ex(ctx).calls)


def test_no_user_bus_raises_and_writes_no_unit(home: Path) -> None:
    ctx = _ctx(answers={SHOW: NO_BUS, CAT: NO_BUS})
    with pytest.raises(InstallError, match="Failed to connect to bus"):
        agent.ensure_agent(ctx)
    assert not _own_unit(home).exists()
    assert not any("enable" in c for c in _ex(ctx).calls)


def test_enable_failure_raises(home: Path) -> None:
    enable = ("systemctl", "--user", "enable", "--now", "devboost-ssh-agent.service")
    ctx = _ctx(answers={SHOW: NOT_FOUND, enable: Result(1, stderr="Unit is masked.")})
    with pytest.raises(InstallError, match="Unit is masked"):
        agent.ensure_agent(ctx)


def test_daemon_reload_failure_raises(home: Path) -> None:
    reload = ("systemctl", "--user", "daemon-reload")
    ctx = _ctx(answers={SHOW: NOT_FOUND, reload: Result(1, stderr="Access denied")})
    with pytest.raises(InstallError, match="daemon-reload"):
        agent.ensure_agent(ctx)


def test_agent_state_each_value(home: Path, tmp_path: Path) -> None:
    listed = Result(0, stdout=f"256 {FP} devboost:hp-ubts (ED25519)\n")
    other = Result(0, stdout="256 SHA256:other devboost:else (ED25519)\n")
    empty = Result(1, stdout="The agent has no identities.\n")
    ssh_l = ("ssh-add", "-l")

    assert agent.agent_state(_ctx(), encrypted=False, fingerprint=FP) == "not-needed"
    assert agent.agent_state(_ctx(), encrypted=True, fingerprint=FP) == "not-set-up"

    (tmp_path / "run" / "openssh_agent").touch()
    ctx = _ctx(answers={ssh_l: listed})
    assert agent.agent_state(ctx, encrypted=True, fingerprint=FP) == "unlocked"
    assert _ex(ctx).envs == [{"SSH_AUTH_SOCK": str(tmp_path / "run" / "openssh_agent")}]
    assert agent.agent_state(_ctx(answers={ssh_l: other}), encrypted=True,
                             fingerprint=FP) == "locked"
    assert agent.agent_state(_ctx(answers={ssh_l: empty}), encrypted=True,
                             fingerprint=FP) == "locked"
    # A fingerprint is matched whole, never as a prefix of another one.
    assert agent.agent_state(_ctx(answers={ssh_l: listed}), encrypted=True,
                             fingerprint=FP[:-4]) == "locked"
    # No agent answers on the socket (exit 2): not set up, not locked.
    no_agent = Result(2, stderr="Could not open a connection to your authentication agent.")
    assert agent.agent_state(_ctx(answers={ssh_l: no_agent}), encrypted=True,
                             fingerprint=FP) == "not-set-up"


def test_macos_agent_state_loads_keychain_first_on_launchd_socket(home: Path) -> None:
    listed = Result(0, stdout=f"256 {FP} devboost:mac (ED25519)\n")
    ctx = _ctx(MAC, {GETENV: LAUNCHD, ("ssh-add", "-l"): listed})
    assert agent.agent_state(ctx, encrypted=True, fingerprint=FP) == "unlocked"
    ex = _ex(ctx)
    assert ex.calls == [list(GETENV), ["ssh-add", "--apple-load-keychain"], ["ssh-add", "-l"]]
    assert ex.envs[1:] == [{"SSH_AUTH_SOCK": LAUNCHD_SOCK}] * 2
    assert ex.interactives[1:] == [False, False]


def test_macos_agent_state_without_launchd_agent(home: Path) -> None:
    ctx = _ctx(MAC, {GETENV: Result(1)})
    assert agent.agent_state(ctx, encrypted=True, fingerprint=FP) == "not-set-up"


# --- linger, atomic files, a reload that failed last time ------------------------------


def test_linger_enabled_reads_loginctl(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert agent.linger_enabled(_ctx(answers={LINGER: Result(0, "yes\n")})) is True
    assert agent.linger_enabled(_ctx(answers={LINGER: Result(0, "no\n")})) is False
    assert agent.linger_enabled(_ctx(answers={LINGER: Result(1, stderr="no such user")})) is False
    monkeypatch.setattr(invoker, "run_user_name", lambda: "")
    assert agent.linger_enabled(_ctx(answers={LINGER: Result(0, "yes\n")})) is False


def test_env_files_written_atomically_with_mode_0644(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    replaced: list[str] = []
    real_replace = os.replace

    def spy(src: str, dst: str) -> None:
        replaced.append(str(dst))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    old = os.umask(0o077)
    try:
        agent.ensure_agent(_ctx(answers={SHOW: LOADED, CAT: Result(0, stdout=UBUNTU_SOCKET)}))
    finally:
        os.umask(old)
    envd = home / ".config" / "environment.d" / "50-devboost-ssh-agent.conf"
    for path in (envd, agent.agent_env()):
        assert str(path) in replaced
        assert path.stat().st_mode & 0o777 == 0o644
    assert not [p for p in envd.parent.iterdir() if p.name != envd.name]  # no temp left


def test_failed_reload_is_retried_on_the_next_run(home: Path) -> None:
    reload = ("systemctl", "--user", "daemon-reload")
    need = ("systemctl", "--user", "show", "-p", "NeedDaemonReload", "--value",
            "devboost-ssh-agent.service")
    with pytest.raises(InstallError):
        agent.ensure_agent(_ctx(answers={SHOW: NOT_FOUND, reload: Result(1, stderr="denied")}))
    ctx = _ctx(answers={SHOW: NOT_FOUND, need: Result(0, stdout="yes\n")})
    agent.ensure_agent(ctx)
    assert ["systemctl", "--user", "daemon-reload"] in _ex(ctx).calls


def test_unreadable_old_file_is_rewritten_not_a_traceback(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = agent.agent_env()
    env.parent.mkdir(parents=True)
    env.write_text("old\n", encoding="utf-8")
    real_read = Path.read_text

    def read(self: Path, *a: object, **k: object) -> str:
        if self == env:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read)
    agent.ensure_agent(_ctx(answers={SHOW: LOADED, CAT: Result(0, stdout=UBUNTU_SOCKET)}))
    assert real_read(env, encoding="utf-8") == (
        'export SSH_AUTH_SOCK="$XDG_RUNTIME_DIR/openssh_agent"\n')


def test_linux_unlock_without_the_agent_says_so(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core import log

    lines: list[str] = []
    monkeypatch.setattr(log, "warn", lines.append)
    ctx = _ctx()  # no socket at $XDG_RUNTIME_DIR/openssh_agent
    assert agent.unlock(ctx, home / ".ssh" / "id_ed25519") is False
    assert not any(c[0] == "ssh-add" for c in _ex(ctx).calls)
    assert any("the agent isn't set up: run devboost github" in ln for ln in lines)
