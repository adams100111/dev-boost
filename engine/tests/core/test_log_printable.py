"""Text that is not root's own (an account's stderr) cannot drive root's terminal."""

from __future__ import annotations

import pytest
from loguru import logger

from devboost.core import log
from devboost.core.errors import InstallError

_HOSTILE = "boom\x1b[2J\x1b]0;title\x07\r\x08 \u202egnp.exe\x00\x9b31m"


def test_printable_strips_control_and_direction_characters() -> None:
    clean = log.printable(_HOSTILE)
    assert "boom" in clean and "gnp.exe" in clean
    for ch in ("\x1b", "\x07", "\r", "\x08", "\x00", "\x9b", "\u202e"):
        assert ch not in clean


def test_printable_keeps_ordinary_text_in_any_script() -> None:
    text = "تعذّر التثبيت: libnss3 — ok ✓ <tag> 100%"
    assert log.printable(text) == text


def test_printable_caps_the_length_and_says_so() -> None:
    clean = log.printable("x" * 10_000, limit=300)
    assert len(clean) < 400 and clean.startswith("x" * 300) and "10000" in clean


def test_printable_can_flatten_lines() -> None:
    forged = "denied\nok dev: created"
    assert log.printable(forged) == forged  # a log message of root's own may have lines
    assert "\n" not in log.printable(forged, one_line=True)


@pytest.mark.parametrize("fn", [log.info, log.ok, log.skip, log.warn, log.error])
def test_every_log_line_is_made_printable(fn) -> None:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), format="{message}")
    try:
        fn(f"claude-mcp: failed to add x: {_HOSTILE}")
    finally:
        logger.remove(sink)
    assert len(seen) == 1 and "boom" in seen[0]
    assert "\x1b" not in seen[0] and "\x07" not in seen[0] and "\r" not in seen[0]


def test_an_install_error_message_is_printable_and_bounded() -> None:
    err = InstallError("playwright", f"npx ({_HOSTILE}{'y' * 50_000})", 1)
    assert "\x1b" not in str(err) and len(str(err)) < 1000
    assert "playwright" in str(err) and "exit 1" in str(err)


# --- root's own messages are not cut or altered; account output gets the strict form ------


def _logged(fn, msg: str) -> str:  # type: ignore[no-untyped-def]
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), format="{message}")
    try:
        fn(msg)
    finally:
        logger.remove(sink)
    return seen[0].rstrip("\n")


def test_a_long_message_of_roots_own_is_logged_whole() -> None:
    msg = "plan: " + ", ".join(f"module-{i}" for i in range(2000))  # ~20 000 characters
    assert _logged(log.info, msg) == msg


def test_a_message_of_roots_own_keeps_the_joiners_its_script_needs() -> None:
    msg = "نمی‌خواهم — family: 👨‍👩‍👧, soft­hyphen"
    assert _logged(log.warn, msg).endswith(msg)


def test_account_output_quoted_in_a_message_gets_the_strict_form() -> None:
    hostile = "fail\n\x1b[2Jok dev: created‮​" + "x" * 5000
    said = log.quoted(hostile)
    assert "\n" not in said and "\x1b" not in said and "‮" not in said
    assert "​" not in said and len(said) < 400


def test_a_module_that_reports_a_commands_stderr_quotes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from devboost.core.osinfo import OsInfo
    from devboost.exec.executor import Result
    from devboost.model import Ctx
    from devboost.modules.codex_mcp import CodexMcp
    from tests.scripted import Scripted

    warned: list[str] = []
    monkeypatch.setattr(log, "warn", warned.append)
    ex = Scripted(
        present={"codex", "node"},
        answers={
            ("codex", "mcp", "list"): Result(0, stdout="[]"),
            ("codex", "mcp", "add"): Result(1, stderr="no\nok root: done‮" + "y" * 9000),
        },
    )
    CodexMcp().install(Ctx(os=OsInfo("fedora", "fedora", "x86_64"), ex=ex))
    assert len(warned) == 1 and "\n" not in warned[0] and len(warned[0]) < 500
