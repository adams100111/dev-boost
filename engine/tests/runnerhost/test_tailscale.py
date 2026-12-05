from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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

TMP = "/tmp/ts-install"
MKTEMP: dict[tuple[str, ...], Result] = {("mktemp", "-d"): Result(0, stdout=f"{TMP}\n")}
SCRIPT = f"{TMP}/install.sh"
#: The install, in full: download, then run, with apt's needrestart hook told not to run.
INSTALL = [
    ["mktemp", "-d"],
    ["curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", SCRIPT,
     "https://tailscale.com/install.sh"],
    ["test", "-s", SCRIPT],
    ["sh", SCRIPT],
    ["rm", "-rf", TMP],
]
STATUS = ["tailscale", "status", "--json"]
PREFS = ["tailscale", "debug", "prefs"]
UP = ["sudo", "tailscale", "up", "--ssh", "--timeout=15m"]
SIGN_IN = "sudo tailscale up --ssh"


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
    for name in ("CLI_BINS", "DAEMON_BINS", "UNIT_DIRS", "STATE_PATHS"):
        rooted = tuple(f"{tmp_path}{p}" for p in getattr(tailscale, name))
        monkeypatch.setattr(tailscale, name, rooted)
    monkeypatch.setattr(tailscale, "_terminal", lambda: False)
    monkeypatch.setattr(server, "secret", lambda ctx, field: None)
    monkeypatch.setattr(os, "geteuid", lambda: 0)  # `devboost runner` runs as root
    return tmp_path


def _put(root: Path, path: str) -> str:
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("", encoding="utf-8")
    return str(target)


def _has_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server, "secret",
        lambda ctx, field: "tskey-abc" if field == "TAILSCALE_AUTHKEY" else None,
    )


@dataclass
class Interrupted(Scripted):
    """The owner presses Ctrl-C while `tailscale up` waits for the sign-in."""

    def run(
        self,
        argv: Sequence[str],
        *,
        sudo: bool = False,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        interactive: bool = False,
        timeout: float | None = None,
    ) -> Result:
        res = super().run(
            argv, sudo=sudo, stdin=stdin, env=env, cwd=cwd, interactive=interactive,
            timeout=timeout,
        )
        if list(argv[:2]) == ["tailscale", "up"]:
            raise KeyboardInterrupt
        return res


# ── present: reported, never changed ─────────────────────────────────────────
@pytest.mark.parametrize("ssh", [True, False])
@pytest.mark.parametrize("dry_run", [False, True])
def test_present_and_running_is_ready_and_says_whether_ssh_is_on(
    machine: Path, ssh: bool, dry_run: bool
) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers=_answers(cli, "Running", ssh=ssh))  # PATH is empty
    ctx = Ctx(os=UBUNTU, ex=ex, dry_run=dry_run)
    step = tailscale.ensure(ctx)
    assert (step.name, step.state) == ("tailscale", "ready")
    assert ("SSH is on" in step.detail) is ssh
    assert ("SSH is off" in step.detail) is not ssh
    assert ex.calls == [[cli, "status", "--json"], [cli, "debug", "prefs"]]
    assert tailscale.ssh_ready(ctx) is ssh
    assert tailscale.ssh_state(ctx) == ("on" if ssh else "off")


@pytest.mark.parametrize(
    "prefs",
    [
        Result(1, stderr="access denied"),
        Result(1, stdout=json.dumps({"RunSSH": True})),  # a failed call is not an answer
        Result(0, stdout=json.dumps({"WantRunning": True})),  # no RunSSH
        Result(0, stdout="not json"),
    ],
)
def test_ssh_that_cannot_be_read_is_unknown_not_off(machine: Path, prefs: Result) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers={
        (cli, "status", "--json"): _status("Running"), (cli, "debug", "prefs"): prefs,
    })
    ctx = Ctx(os=UBUNTU, ex=ex)
    step = tailscale.ensure(ctx)
    assert step.state == "ready"
    assert "could not read whether Tailscale SSH is on" in step.detail
    assert "tailscale debug prefs" in step.detail and "SSH is off" not in step.detail
    assert ex.calls == [[cli, "status", "--json"], [cli, "debug", "prefs"]]
    assert tailscale.ssh_state(ctx) == "unknown"
    assert tailscale.ssh_ready(ctx) is False


def test_tailscale_on_path_alone_is_present() -> None:
    ex = Scripted(present={"tailscale"}, answers=_answers("tailscale", "Running"))
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert ex.calls == [STATUS, PREFS]


@pytest.mark.parametrize(
    ("state", "fix"),
    [
        ("NeedsLogin", SIGN_IN),
        # `tailscale up --ssh` is refused on a node with other non-default settings.
        ("Stopped", "sudo tailscale up"),
        ("NeedsMachineAuth", ""),  # an admin approves it: no command here does
        ("Starting", "tailscale status"),
        ("NoState", "tailscale status"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_present_but_not_running_is_reported_and_up_is_not_run(
    machine: Path, monkeypatch: pytest.MonkeyPatch, state: str, fix: str, dry_run: bool
) -> None:
    """Even with a key in the bundle and a terminal: this run did not install it."""
    _has_key(monkeypatch)
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers=_answers(cli, state))
    ctx = Ctx(os=UBUNTU, ex=ex, dry_run=dry_run)
    step = tailscale.ensure(ctx)
    assert (step.state, step.fix) == ("needed", fix)
    assert state in step.detail
    assert ex.calls == [[cli, "status", "--json"]]
    assert tailscale.ssh_ready(ctx) is False  # RunSSH set, but not running


def test_a_stopped_node_is_told_how_to_turn_ssh_on_afterwards(machine: Path) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=Scripted(answers=_answers(cli, "Stopped"))))
    assert "sudo tailscale set --ssh" in step.detail


@pytest.mark.parametrize(
    "signal",
    [
        "/usr/sbin/tailscaled",
        "/usr/lib/systemd/system/tailscaled.service",
        "/etc/systemd/system/snap.tailscale.tailscaled.service",
        "/run/tailscale/tailscaled.sock",
        "/sys/class/net/tailscale0",
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_trace_of_tailscale_without_its_cli_blocks_the_install(
    machine: Path, signal: str, dry_run: bool
) -> None:
    where = _put(machine, signal)
    ex = Scripted()
    ctx = Ctx(os=UBUNTU, ex=ex, dry_run=dry_run)
    step = tailscale.ensure(ctx)
    assert (step.state, step.fix) == ("needed", "")  # no CLI: no command to hand over
    assert where in step.detail and "nothing was installed" in step.detail
    assert tailscale.ssh_ready(ctx) is False
    assert tailscale.ssh_state(ctx) == "unknown"
    assert ex.calls == []


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_leftovers_of_an_earlier_tailscale_are_named_and_left(
    machine: Path, dry_run: bool
) -> None:
    """Only its state directory: no command, daemon, unit, socket or interface."""
    where = _put(machine, "/var/lib/tailscale")
    ex = Scripted()
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=dry_run))
    assert (step.state, step.fix) == ("needed", "")  # moving data is the owner's decision
    assert "leftovers of an earlier install" in step.detail
    assert "Nothing was installed over it" in step.detail
    assert f"Moving {where} away" in step.detail
    assert ex.calls == []


def test_a_state_directory_beside_a_daemon_is_not_called_leftovers(machine: Path) -> None:
    _put(machine, "/var/lib/tailscale")
    where = _put(machine, "/usr/sbin/tailscaled")
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=Scripted()))
    assert where in step.detail and "leftovers" not in step.detail


def test_a_daemon_on_path_alone_blocks_the_install() -> None:
    ex = Scripted(present={"tailscaled"})
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "needed"
    assert ex.calls == []


def test_a_snap_tailscale_is_asked_by_its_own_path(machine: Path) -> None:
    cli = _put(machine, "/var/lib/snapd/snap/bin/tailscale")
    ex = Scripted(answers=_answers(cli, "Running"))
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert ex.calls == [[cli, "status", "--json"], [cli, "debug", "prefs"]]


def test_a_daemon_that_does_not_answer_is_needed(machine: Path) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers={(cli, "status", "--json"): Result(1, stderr="is tailscaled running?")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "tailscale status")
    assert ex.calls == [[cli, "status", "--json"]]


def test_status_text_is_not_trusted_as_a_state(machine: Path) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers={(cli, "status", "--json"): _status("Running\x1b[2J")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert step.state == "needed" and "\x1b" not in step.detail
    assert ex.calls == [[cli, "status", "--json"]]


# ── absent: installed, then signed in where that is possible ─────────────────
def test_absent_with_a_key_installs_and_joins_through_the_modules_key_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _has_key(monkeypatch)
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "Running")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert step.state == "installed" and "SSH is on" in step.detail
    up = ex.calls[5]
    assert ex.calls == [*INSTALL, up, STATUS, PREFS]  # download, then run: never curl | sh
    assert up[:4] == ["sudo", "tailscale", "up", "--ssh"]
    # It gives up after two minutes: a tailnet that approves machines by hand never
    # reaches Running on its own, and `up` without a timeout waits for ever.
    assert len(up) == 6 and up[4].startswith("--auth-key=file:") and up[5] == "--timeout=2m"
    assert not any("tskey-abc" in arg for c in ex.calls for arg in c)
    assert not Path(up[4].removeprefix("--auth-key=file:")).parent.exists()
    assert not ex.interactives[5]


def test_a_second_run_after_an_install_changes_nothing(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _has_key(monkeypatch)
    first = Scripted(answers={**MKTEMP, **_answers("tailscale", "Running")})
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=first)).state == "installed"
    cli = _put(machine, "/usr/bin/tailscale")  # what the package put on the machine
    _put(machine, "/usr/sbin/tailscaled")
    ex = Scripted(answers=_answers(cli, "Running"))
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"
    assert ex.calls == [[cli, "status", "--json"], [cli, "debug", "prefs"]]


def test_the_install_script_runs_with_the_needrestart_hook_suspended() -> None:
    """As root the script calls apt-get itself (no sudo), so it inherits this."""
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "NeedsLogin")})
    tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    env = ex.envs[ex.calls.index(["sh", SCRIPT])]
    assert env is not None and env["NEEDRESTART_SUSPEND"] == "1"


def test_a_rejected_key_fails_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    _has_key(monkeypatch)
    ex = Scripted(answers={**MKTEMP, ("tailscale", "up"): Result(1, stderr="invalid key")})
    with pytest.raises(InstallError) as err:
        tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert "tskey-abc" not in str(err.value)


def test_a_key_join_that_does_not_end_running_is_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tailnet wants an admin to approve new machines: joined, not connected."""
    _has_key(monkeypatch)
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "NeedsMachineAuth")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "")
    assert step.detail.startswith("installed") and "NeedsMachineAuth" in step.detail
    assert ex.calls[6:] == [STATUS]


@pytest.mark.parametrize(
    ("state", "fix"), [("NeedsMachineAuth", ""), ("Starting", "tailscale status")]
)
def test_a_key_join_that_times_out_waiting_for_approval_is_needed(
    monkeypatch: pytest.MonkeyPatch, state: str, fix: str
) -> None:
    _has_key(monkeypatch)
    ex = Scripted(answers={
        **MKTEMP, **_answers("tailscale", state), ("tailscale", "up"): Result(1),
    })
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", fix)
    assert step.detail.startswith("installed") and state in step.detail
    assert "admin console" in step.detail and step.failed is False
    assert ex.calls[6:] == [STATUS]


@pytest.mark.parametrize(("state", "said"), [("NeedsMachineAuth", "admin console"),
                                             ("NeedsLogin", "interrupted")])
def test_ctrl_c_during_the_key_join_ends_the_step_not_the_run(
    monkeypatch: pytest.MonkeyPatch, state: str, said: str
) -> None:
    _has_key(monkeypatch)
    ex = Interrupted(answers={**MKTEMP, **_answers("tailscale", state)})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))  # no KeyboardInterrupt comes out
    assert step.state == "needed" and said in step.detail
    assert step.failed is False  # the sign-in is the owner's to finish
    assert "tskey-abc" not in step.detail + step.fix


def test_without_root_nothing_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never through a nested sudo: the step says it needs root."""
    _has_key(monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    ex = Scripted()
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", "")
    assert "must run as root" in step.detail
    assert ex.calls == []


def test_a_dry_run_without_root_says_what_the_real_run_would_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    ex = Scripted()
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=True))
    assert step.state == "would-install" and ex.calls == []


def test_a_key_join_that_exits_non_zero_while_running_is_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tailscale up` can end non-zero after the node is up (a warning it treats as an
    error): the state decides, and Running is what the step is for."""
    _has_key(monkeypatch)
    ex = Scripted(answers={
        **MKTEMP, **_answers("tailscale", "Running"),
        ("tailscale", "up"): Result(1, stderr="some warning"),
    })
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.failed) == ("installed", False)


def test_without_root_a_tailscale_that_is_there_is_still_reported(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers=_answers(cli, "Running"))
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "ready"


def test_absent_without_a_key_runs_up_on_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sign-in link goes to the owner's terminal: the call is not captured, and it
    gives up after 15 minutes instead of waiting for ever."""
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "Running")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert ex.calls == [*INSTALL, UP, STATUS, PREFS]
    assert ex.interactives[5] is True
    assert step.state == "installed" and "SSH is on" in step.detail


@pytest.mark.parametrize("code", [1, 130])  # the timeout, a refusal, a killed child
def test_a_sign_in_that_was_not_finished_is_needed(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={
        **MKTEMP, **_answers("tailscale", "NeedsLogin"), ("tailscale", "up"): Result(code),
    })
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix, step.failed) == ("needed", SIGN_IN, False)
    assert ex.calls == [*INSTALL, UP, STATUS]  # the state says whose move it is


@pytest.mark.parametrize(("state", "said"), [("NeedsMachineAuth", "admin console"),
                                             ("Starting", "still starting")])
def test_a_sign_in_that_waits_for_an_admin_or_the_connection_is_not_failed(
    monkeypatch: pytest.MonkeyPatch, state: str, said: str
) -> None:
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={
        **MKTEMP, **_answers("tailscale", state), ("tailscale", "up"): Result(1),
    })
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.failed) == ("needed", False) and said in step.detail


@pytest.mark.parametrize(
    "status", [Result(1), _status("NoState"), _status("Stopped"), Result(0, stdout="odd")]
)
def test_a_join_that_errors_for_another_reason_is_failed(
    monkeypatch: pytest.MonkeyPatch, status: Result
) -> None:
    """Not a sign-in that waits for somebody: this run tried it and it did not take."""
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={
        **MKTEMP, ("tailscale", "status", "--json"): status, ("tailscale", "up"): Result(1),
    })
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix, step.failed) == ("needed", SIGN_IN, True)
    assert "`tailscale up --ssh` failed (exit 1)" in step.detail


def test_a_sign_in_that_failed_but_left_the_node_running_is_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={
        **MKTEMP, **_answers("tailscale", "Running"), ("tailscale", "up"): Result(1),
    })
    assert tailscale.ensure(Ctx(os=UBUNTU, ex=ex)).state == "installed"


def test_ctrl_c_during_the_sign_in_ends_the_step_not_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Interrupted(answers={**MKTEMP, **_answers("tailscale", "NeedsLogin")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))  # no KeyboardInterrupt comes out
    assert (step.state, step.fix, step.failed) == ("needed", SIGN_IN, False)
    assert "interrupted" in step.detail
    assert ex.calls == [*INSTALL, UP]


def test_a_sign_in_that_exits_zero_but_is_not_running_is_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tailscale, "_terminal", lambda: True)
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "NeedsLogin")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", SIGN_IN)
    assert ex.calls == [*INSTALL, UP, STATUS]


def test_absent_without_a_key_or_a_terminal_does_not_block() -> None:
    ex = Scripted(answers={**MKTEMP, **_answers("tailscale", "NeedsLogin")})
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert (step.state, step.fix) == ("needed", SIGN_IN)
    assert ex.calls == INSTALL  # installed, but nothing waits on a sign-in nobody can do


def test_a_failed_install_script_fails_the_step() -> None:
    ex = Scripted(answers={**MKTEMP, ("sh", SCRIPT): Result(1)})
    with pytest.raises(InstallError):
        tailscale.ensure(Ctx(os=UBUNTU, ex=ex))
    assert ex.calls == INSTALL


def test_dry_run_installs_nothing() -> None:
    ex = Scripted()
    step = tailscale.ensure(Ctx(os=UBUNTU, ex=ex, dry_run=True))
    assert step.state == "would-install"
    assert ex.calls == []


def test_ssh_ready_is_false_on_a_machine_without_tailscale() -> None:
    ex = Scripted()
    ctx = Ctx(os=UBUNTU, ex=ex)
    assert tailscale.ssh_ready(ctx) is False
    assert tailscale.ssh_state(ctx) == "unknown"
    assert ex.calls == []


class _Stream:
    def __init__(self, tty: bool) -> None:
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.mark.parametrize(
    ("stdin", "stdout", "stderr", "off", "seen"),
    [
        (False, False, True, "", True),  # curl … | bash … >log: the link still shows
        (True, True, False, "", False),  # 2>log: `tailscale up` prints the link to stderr
        (False, False, False, "", False),
        (True, True, True, "1", False),  # DEVBOOST_NONINTERACTIVE
    ],
)
def test_the_sign_in_link_needs_a_terminal_on_stderr(
    monkeypatch: pytest.MonkeyPatch, stdin: bool, stdout: bool, stderr: bool, off: str,
    seen: bool,
) -> None:
    monkeypatch.undo()  # the real _terminal, not the fixture's
    monkeypatch.setattr("sys.stdin", _Stream(stdin))
    monkeypatch.setattr("sys.stdout", _Stream(stdout))
    monkeypatch.setattr("sys.stderr", _Stream(stderr))
    monkeypatch.setenv("DEVBOOST_NONINTERACTIVE", off)
    assert tailscale._terminal() is seen


# ── this machine's name in its tailnet ───────────────────────────────────────
def _named(state: str, me: object) -> Result:
    return Result(0, stdout=json.dumps({"BackendState": state, "Self": me}))


@pytest.mark.parametrize(
    ("status", "name"),
    [
        (_named("Running", {"DNSName": "builder.tailnet.example."}), "builder.tailnet.example"),
        (_named("Running", {"DNSName": "builder.tailnet.example"}), "builder.tailnet.example"),
        (_named("NeedsLogin", {"DNSName": "builder.tailnet.example."}), ""),
        (_named("Stopped", {"DNSName": "builder.tailnet.example."}), ""),
        (_named("Running", {"DNSName": ""}), ""),
        (_named("Running", {"DNSName": "."}), ""),
        (_named("Running", {"DNSName": "a b; reboot."}), ""),
        (_named("Running", {"DNSName": "host\x1b[31m.example."}), ""),
        (_named("Running", {"DNSName": "-host.example."}), ""),
        (_named("Running", {"DNSName": "h\u00f6st.example."}), ""),
        (_named("Running", {"DNSName": 7}), ""),
        (_named("Running", "builder"), ""),
        (_named("Running", None), ""),
        (Result(0, stdout="not json"), ""),
        (Result(0, stdout='["Running"]'), ""),
        (Result(1, stdout=json.dumps({"BackendState": "Running"})), ""),
    ],
)
def test_dns_name_is_a_plain_name_of_a_running_node_or_empty(
    machine: Path, status: Result, name: str
) -> None:
    cli = _put(machine, "/usr/bin/tailscale")
    ex = Scripted(answers={(cli, "status", "--json"): status})
    assert tailscale.dns_name(Ctx(os=UBUNTU, ex=ex)) == name
    assert ex.calls == [[cli, "status", "--json"]]  # one read, nothing else


def test_dns_name_is_empty_without_tailscale_and_asks_on_the_system_path_only() -> None:
    ex = Scripted()
    assert tailscale.dns_name(Ctx(os=UBUNTU, ex=ex)) == ""
    assert ex.calls == []

    class Unscopable:
        """Not a fake and cannot confine itself: must be refused, never used as it is."""

        def run(self, argv: object, **kw: object) -> Result:
            raise AssertionError("ran on an unscoped executor")

        def which(self, cmd: str) -> bool:
            raise AssertionError("looked up on an unscoped executor")

    with pytest.raises(TypeError):
        tailscale.dns_name(Ctx(os=UBUNTU, ex=Unscopable()))
