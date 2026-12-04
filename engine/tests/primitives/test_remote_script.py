"""run_script fails closed: nothing runs unless a non-empty script was downloaded."""

from __future__ import annotations

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.exec.primitives import remote_script
from devboost.model import Ctx
from tests.scripted import Scripted

FEDORA = OsInfo("fedora", "fedora", "x86_64")
TMP = "/tmp/db.9"
SCRIPT = f"{TMP}/install.sh"


def test_a_downloaded_script_is_checked_then_run() -> None:
    ex = Scripted(answers={("mktemp", "-d"): Result(0, stdout=f"{TMP}\n")})
    remote_script.run_script(Ctx(os=FEDORA, ex=ex), "probe", "https://x/i.sh", "sh", "--flag")
    assert ex.calls == [
        ["mktemp", "-d"],
        ["curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", SCRIPT, "https://x/i.sh"],
        ["test", "-s", SCRIPT],
        ["sh", SCRIPT, "--flag"],
        ["rm", "-rf", TMP],
    ]


def test_an_empty_download_runs_nothing() -> None:
    """curl can exit 0 with an empty body; `sh <empty file>` would then exit 0 too and
    the install would look done."""
    ex = Scripted(answers={
        ("mktemp", "-d"): Result(0, stdout=f"{TMP}\n"),
        ("test", "-s"): Result(1),
    })
    with pytest.raises(InstallError, match="test -s"):
        remote_script.run_script(Ctx(os=FEDORA, ex=ex), "probe", "https://x/i.sh", "sh")
    assert not any(c[0] == "sh" for c in ex.calls)
    assert ex.calls[-1] == ["rm", "-rf", TMP]
