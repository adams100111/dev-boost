from __future__ import annotations

import json
from pathlib import Path

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.model import Ctx
from devboost.modules import server
from devboost.runnerhost import tailscale
from tests.scripted import Scripted

UBUNTU = OsInfo("ubuntu", "debian", "aarch64")

MKTEMP: dict[tuple[str, ...], Result] = {("mktemp", "-d"): Result(0, stdout="/tmp/ts-install\n")}
SCRIPT = "/tmp/ts-install/install.sh"


def _status(state: str) -> Result:
    # `tailscale status --json` prints the status whatever the state is.
    return Result(0, stdout=json.dumps({"BackendState": state, "Self": {}}))


def _prefs(ssh: bool) -> Result:
    return Result(0, stdout=json.dumps({"WantRunning": True, "RunSSH": ssh}))


def _answers(cli: str, state: str, *, ssh: bool = True) -> dict[tuple[str, ...], Result]:
    return {(cli, "status", "--json"): _status(state), (cli, "debug", "prefs"): _prefs(ssh)}


@pytest.fixture(autouse=True)
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty machine under tmp_path, no terminal, no secrets bundle."""
    for name in ("CLI_BINS", "DAEMON_BINS", "UNIT_DIRS"):
        rooted = tuple(f"{tmp_path}{p}" for p in getattr(tailscale, name))
        monkeypatch.setattr(tailscale, name, rooted)
    monkeypatch.setattr(tailscale, "_terminal", lambda: False)
    monkeypatch.setattr(server, "_secret", lambda ctx, field: None)
    return tmp_path


def _put(root: Path, path: str) -> str:
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("", encoding="utf-8")
    return str(target)


def _has_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server, "_secret",
        lambda ctx, field: "tskey-abc" if field == "TAILSCALE_AUTHKEY" else None,
    )


def _ups(ex: Scripted) -> list[list[str]]:
    return [c for c in ex.calls if "up" in c]


def _downloads(ex: Scripted) -> list[list[str]]:
    return [c for c in ex.calls if c[0] in ("curl", "sh", "mktemp")]


# ── present: reported, never changed ─────────────────────────────────────────
@pytest.mark.parametrize("ssh", [True, False])
def test_present_and_running_is_ready_and_says_whether_ssh_is_on(
    machine: Path, ssh: bool
) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers=_answers(cli, "Running", ssh=ssh))  # PATH is empty
    ctx = Ctx(os=UBUNTU, ex=ex)
    step = tailscale.ensure(ctx)
    assert (step.name, step.state) == ("tailscale", "ready")
    assert ("SSH is on" in step.detail) is ssh
    assert ("SSH is off" in step.detail) is not ssh
    assert tailscale.ssh_ready(ctx) is ssh
    assert _ups(ex) == [] and _downloads(ex) == []


def test_tailscale_on_path_alone_is_present() -> None:
    ex = Scripted(present={"tailscale"}, answers=_answers("tailscale", "Running"))
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert _downloads(ex) == []


@pytest.mark.parametrize("state", ["NeedsLogin", "Stopped", "NoState"])
def test_present_but_signed_out_is_reported_and_up_is_not_run(
    machine: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Even with a key in the bundle and a terminal: this run did not install it."""
    _has_key(monkeypatch)
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers=_answers(cli, state))
    ctx = Ctx(os=UBUNTU, ex=ex)
    step = tailscale.ensure(ctx)
    assert (step.state, step.fix) == ("needed", "sudo tailscale up --ssh")
    assert state in step.detail
    assert tailscale.ssh_ready(ctx) is False  # RunSSH set, but not running
    assert _ups(ex) == [] and _downloads(ex) == []


@pytest.mark.parametrize(
    "signal", ["/usr/sbin/tailscaled", "/usr/lib/systemd/system/tailscaled.service"]
)
def test_a_daemon_or_unit_alone_blocks_the_install(machine: Path, signal: str) -> None:
    _put(machine, signal)
    ex = Scripted()
    ctx = Ctx(os=UBUNTU, ex=ex)
    assert tailscale.ensure(ctx).state == "needed"
    assert tailscale.ssh_ready(ctx) is False
    assert ex.calls == []


def test_a_daemon_that_does_not_answer_is_needed(machine: Path) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers={(cli, "status", "--json"): Result(1, stderr="is tailscaled running?")})
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "needed"
    assert _ups(ex) == []


def test_status_text_is_not_trusted_as_a_state(machine: Path) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers={(cli, "status", "--json"): _status("Running\x1b[2J")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert step.state == "needed" and "\x1b" not in step.detail


# ── absent: installed, then signed in where that is possible ─────────────────
def test_absent_downloads_then_runs_the_install_script(monkeypatch: pytest.MonkeyPatch) -> None:
    _has_key(monkeypatch)
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "Running")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert step.state == "installed"
    download = next(c for c in ex.calls if c[0] == "curl")
    assert download[-2:] == [SCRIPT, "https://tailscale.com/install.sh"]
    assert ex.calls.index(download) < ex.calls.index(["sh", SCRIPT])
    assert not any("|" in arg for c in ex.calls for arg in c)  # never curl | sh


def test_absent_with_a_key_joins_through_the_modules_key_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _has_key(monkeypatch)
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "Running")})
    tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    [up] = _ups(ex)
    assert up[:4] == ["sudo", "tailscale", "up", "--ssh"]
    assert len(up) == 5 and up[4].startswith("--auth-key=file:")
    assert not any("tskey-abc" in arg for c in ex.calls for arg in c)
    assert not Path(up[4].removeprefix("--auth-key=file:")).parent.exists()
    assert not ex.interactives[ex.calls.index(up)]


def test_a_rejected_key_fails_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    _has_key(monkeypatch)
    ex = Scripted(answers={**MKTEMP, ("tailscale", "up"): Result(1, stderr="invalid key")})
    with pytest.raises(InstallError) as err:
        tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert "tskey-abc" not in str(err.value)


def test_absent_without_a_key_runs_up_on_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sign-in link goes to the owner's terminal: the call is not captured."""
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "Running")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    [up] = _ups(ex)
    assert up == ["sudo", "tailscale", "up", "--ssh"]
    assert ex.interactives[ex.calls.index(up)] is True
    assert step.state == "installed" and "SSH is on" in step.detail


def test_a_sign_in_that_was_not_finished_is_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={
        **MKTEMP, **_answers("tailscale", "NeedsLogin"), ("tailscale", "up"): Result(130),
    })
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "sudo tailscale up --ssh")


def test_absent_without_a_key_or_a_terminal_does_not_block() -> None:
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "NeedsLogin")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "sudo tailscale up --ssh")
    assert ["sh", SCRIPT] in ex.calls  # installed
    assert _ups(ex) == []  # but nothing waits on a sign-in nobody can do


def test_a_failed_install_script_fails_the_step() -> None:
    ex = Scripted(answers={**MKTEMP, ("sh", SCRIPT): Result(1)})
    with pytest.raises(InstallError):
        tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert _ups(ex) == []


def test_dry_run_installs_nothing() -> None:
    ex = Scripted()
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=True))
    assert step.state == "would-install"
    assert ex.calls == []


def test_ssh_ready_is_false_on_a_machine_without_tailscale() -> None:
    ex = Scripted()
    assert tailscale.ssh_ready(Ctx(os=UBUNTU, ex=ex)) is False
    assert ex.calls == []


class _Stream:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.mark.parametrize(
    ("stdin", "stdout", "off", "seen"),
    [
        (False, True, "", True),  # curl … | bash: stdin is the pipe, stdout the terminal
        (True, False, "", True),
        (False, False, "", False),
        (True, True, "1", False),  # DEVBOOST_NONINTERACTIVE
    ],
)
def test_a_terminal_on_either_side_can_show_the_sign_in_link(
    monkeypatch: pytest.MonkeyPatch, stdin: bool, stdout: bool, off: str, seen: bool
) -> None:
    monkeypatch.undo()  # the real _terminal, not the fixture's
    monkeypatch.setattr("sys.stdin", _Stream(stdin))
    monkeypatch.setattr("sys.stdout", _Stream(stdout))
    monkeypatch.setenv("DEVBOOST_NONINTERACTIVE", off)
    assert tailscale._terminal() is seen
