"""codex-code installs with Codex's standalone installer, downloaded and then run.

No test here runs the installer or touches the network: every command goes to a fake.
"""

from __future__ import annotations

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules.codex_code import INSTALLER_URL, CodexCode
from tests.scripted import Scripted

FEDORA = OsInfo("fedora", "fedora", "x86_64")
TMP = "/tmp/tmp.devboost"
SCRIPT = f"{TMP}/install.sh"
MKTEMP = {"mktemp": Result(0, stdout=f"{TMP}\n")}


def test_installs_via_official_standalone_script() -> None:
    """Over HTTPS only into a private temp dir, then run: never piped into a shell."""
    ex = Scripted(scripts=dict(MKTEMP), present={"node"})
    CodexCode().install(Ctx(os=FEDORA, ex=ex))
    assert INSTALLER_URL == "https://chatgpt.com/codex/install.sh"
    assert ex.calls == [
        ["mktemp", "-d"],
        ["curl", "-fsSL", "--proto", "=https", "--tlsv1.2", "-o", SCRIPT, INSTALLER_URL],
        ["test", "-s", SCRIPT],
        ["sh", SCRIPT],
        ["rm", "-rf", TMP],
    ]
    # its documented switch to skip prompts: it asks on /dev/tty, piped or not
    assert ex.envs[ex.calls.index(["sh", SCRIPT])] == {"CODEX_NON_INTERACTIVE": "1"}


@pytest.mark.parametrize("failing", ["curl", "sh"])
def test_a_failed_download_or_installer_raises(failing: str) -> None:
    ex = FakeExecutor(scripts={**MKTEMP, failing: Result(1)}, present={"node"})
    with pytest.raises(InstallError, match="codex-code"):
        CodexCode().install(Ctx(os=FEDORA, ex=ex))
    assert ex.calls[-1] == ["rm", "-rf", TMP]


def test_provisions_node_when_absent() -> None:
    ex = FakeExecutor(scripts=dict(MKTEMP))  # node not present
    CodexCode().install(Ctx(os=FEDORA, ex=ex))
    assert ["mise", "use", "-g", "node@lts"] in ex.calls


def test_verify_uses_codex_binary() -> None:
    assert CodexCode().verify(Ctx(os=FEDORA, ex=FakeExecutor(present={"codex"}))) is True
    assert CodexCode().verify(Ctx(os=FEDORA, ex=FakeExecutor())) is False
