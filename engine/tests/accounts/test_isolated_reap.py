"""The supervised child is reaped in one place, and its process group is signalled only
while its id is still reserved: before the reap. Fakes for every ``os`` call."""

from __future__ import annotations

import os
import select
import signal
import time
from typing import Any

import pytest

from devboost.accounts import isolated as iso

PID = 4242


class FakeOs:
    """The calls ``_supervise`` makes, in the order they happened. The child is gone
    from the start; once it is reaped its pid belongs to somebody else."""

    WNOHANG, WEXITED, WNOWAIT, P_PID = os.WNOHANG, 4, 0x01000000, 1

    def __init__(self, *, waitid: bool, running: int = 0, interrupt: bool = False) -> None:
        self.events: list[str] = []
        self.reaped = False
        self.interrupt = interrupt  # Ctrl-C lands as the reaping waitpid returns
        self.running = running  # polls that still find the child running
        if waitid:
            self.waitid = self._waitid

    def set_blocking(self, fd: int, on: bool) -> None: ...

    def read(self, fd: int, size: int) -> bytes:
        return b""

    def _waitid(self, idtype: int, pid: int, options: int) -> object | None:
        assert (idtype, pid) == (self.P_PID, PID)
        assert options == self.WEXITED | self.WNOWAIT | self.WNOHANG  # never blocks, never reaps
        if self.reaped:
            raise ChildProcessError
        self.events.append("waitid")
        if self.running:
            self.running -= 1
            return None
        return object()

    def killpg(self, pid: int, sig: int) -> None:
        assert (pid, sig) == (PID, signal.SIGKILL)
        assert not self.reaped, "the group of a reaped pid may be another process's"
        self.events.append("killpg")

    def kill(self, pid: int, sig: int) -> None:
        assert not self.reaped
        self.events.append("kill")

    def waitpid(self, pid: int, options: int) -> tuple[int, int]:
        assert pid == PID
        if self.reaped:
            raise ChildProcessError
        if options == self.WNOHANG and self.running:
            self.running -= 1
            return 0, 0
        self.events.append("waitpid")
        self.reaped = True
        if self.interrupt:
            raise KeyboardInterrupt
        return PID, 0

    def waitstatus_to_exitcode(self, status: int) -> int:
        return os.waitstatus_to_exitcode(status)


def _supervise(monkeypatch: pytest.MonkeyPatch, fake: FakeOs, timeout: float = 60.0) -> Any:
    monkeypatch.setattr(iso, "os", fake)
    monkeypatch.setattr(select, "select", lambda r, w, x, t: (r, [], []))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return iso._supervise(PID, 7, timeout, iso._Relay(lambda line: None))


def test_the_exit_is_learned_without_reaping_then_the_group_is_killed_then_it_is_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOs(waitid=True, running=2)
    assert _supervise(monkeypatch, fake) == 0
    assert fake.events == ["waitid", "waitid", "waitid", "killpg", "kill", "waitpid"]


def test_without_waitid_no_group_is_killed_after_the_reap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOs(waitid=False, running=2)
    assert _supervise(monkeypatch, fake) == 0
    assert fake.events == ["waitpid"]


@pytest.mark.parametrize("waitid", [True, False])
def test_a_child_that_runs_too_long_is_killed_with_its_group_before_it_is_reaped(
    monkeypatch: pytest.MonkeyPatch, waitid: bool
) -> None:
    fake = FakeOs(waitid=waitid, running=10**6)
    assert _supervise(monkeypatch, fake, timeout=0.0) is None
    assert fake.events == ["killpg", "kill", "waitpid"]


@pytest.mark.parametrize(
    ("waitid", "events"), [(True, ["waitid", "killpg", "kill", "waitpid"]), (False, ["waitpid"])]
)
def test_an_interrupt_right_after_the_reap_signals_nothing(
    monkeypatch: pytest.MonkeyPatch, waitid: bool, events: list[str]
) -> None:
    """The child is reaped and its status is not yet kept: its pid may be another
    process's by now, so what cleans up asks first and finds no child."""
    fake = FakeOs(waitid=waitid, interrupt=True)
    with pytest.raises(KeyboardInterrupt):
        _supervise(monkeypatch, fake)
    assert fake.events == events


@pytest.mark.parametrize("waitid", [True, False])
def test_an_interrupt_while_the_child_runs_still_kills_its_group_and_reaps_it(
    monkeypatch: pytest.MonkeyPatch, waitid: bool
) -> None:
    fake = FakeOs(waitid=waitid, running=10**6)
    monkeypatch.setattr(iso, "os", fake)

    def interrupted(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(select, "select", interrupted)
    with pytest.raises(KeyboardInterrupt):
        iso._supervise(PID, 7, 60.0, iso._Relay(lambda line: None))
    assert fake.events[-3:] == ["killpg", "kill", "waitpid"]


def test_run_as_account_signals_nothing_once_the_child_is_reaped() -> None:
    """The one group kill is the supervisor's, before the reap."""
    import inspect

    source = inspect.getsource(iso.run_as_account)
    assert "os.kill" not in source and "os.waitpid" not in source
