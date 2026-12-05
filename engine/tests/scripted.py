"""A FakeExecutor that answers by argv prefix — for code that calls one tool several ways."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from devboost.exec.executor import FakeExecutor, Result

#: What root's `ps -e` prints on a machine where the account under test runs nothing.
PS_QUIET = Result(0, stdout="    1     0     0 0::/init.scope\n")


@dataclass
class Scripted(FakeExecutor):
    """``answers`` maps an argv prefix to a Result; the longest matching prefix wins, then
    ``scripts`` (by argv[0]), then Result(0). ``envs`` / ``interactives`` record each call's
    ``env`` and ``interactive`` arguments, index-aligned with ``calls``.

    See also P2's ``tests.passstore.fakes.RuleExecutor`` (ordered token rules, not argv
    prefixes); both are kept on purpose (ruling C-R10)."""

    answers: dict[tuple[str, ...], Result] = field(default_factory=dict)
    envs: list[Mapping[str, str] | None] = field(default_factory=list)
    interactives: list[bool] = field(default_factory=list)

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
        default = super().run(
            argv, sudo=sudo, stdin=stdin, env=env, cwd=cwd, interactive=interactive
        )
        self.envs.append(env)
        self.interactives.append(interactive)
        key = tuple(argv)
        for n in range(len(key), 0, -1):
            if key[:n] in self.answers:
                return self.answers[key[:n]]
        return default


@dataclass
class Sequenced(FakeExecutor):
    """``seq`` maps an argv prefix to its answers in call order; the last one repeats.
    For code that asks the same question before and after it acts (``id -nG``, ``pgrep``).
    The longest matching prefix wins, then ``scripts`` (by argv[0]), then Result(0)."""

    seq: dict[tuple[str, ...], list[Result]] = field(default_factory=dict)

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
        default = super().run(
            argv, sudo=sudo, stdin=stdin, env=env, cwd=cwd, interactive=interactive
        )
        key = tuple(argv)
        for n in range(len(key), 0, -1):
            answers = self.seq.get(key[:n])
            if answers:
                return answers.pop(0) if len(answers) > 1 else answers[0]
        return default


#: The simulation a keep-mode apt install runs first (`pkg.Apt`), as the fakes see it.
APT_SIM: tuple[str, ...] = ("env", "LC_ALL=C", "apt-get", "install", "-s")


def apt_sim(
    new: Sequence[str] = (), upgraded: Sequence[str] = (), removed: Sequence[str] = ()
) -> Result:
    """What `LC_ALL=C apt-get install -s` prints, built from apt's source (the formats
    quoted in ``pkg.py``); not captured from a real machine."""
    lines = [
        "Reading package lists...", "Building dependency tree...",
        "Reading state information...",
        f"{len(upgraded)} upgraded, {len(new)} newly installed, "
        f"{len(removed)} to remove and 3 not upgraded.",
        *(f"Remv {name} [1.0-1]" for name in removed),
        *(f"Inst {name} [1.0-1] (1.1-1 Ubuntu:24.04/noble-updates [arm64])" for name in upgraded),
        *(f"Inst {name} (2.0-1 Ubuntu:24.04/noble [arm64])" for name in new),
        *(f"Conf {name} (2.0-1 Ubuntu:24.04/noble [arm64])" for name in (*upgraded, *new)),
    ]
    return Result(0, stdout="\n".join(lines) + "\n")
