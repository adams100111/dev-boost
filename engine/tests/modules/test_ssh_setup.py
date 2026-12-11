"""ssh-setup: the managed ssh config block per OS, and the key's registration reported.

An already-registered key is told, never passed silently (spec 4.4); a key on another
account or a failed check warns and never blocks the install, and writes no marker.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from devboost.core import log
from devboost.core.errors import GithubError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import github
from devboost.model import Ctx
from devboost.modules import _github_access as gha
from devboost.modules import ssh_setup
from devboost.modules.ssh_setup import SshSetup

FEDORA = OsInfo("fedora", "fedora", "x86_64")
_REAL_HOST_KEYS = github.host_keys
MAC = OsInfo("macos", "macos", "aarch64")
_JSON = json.dumps({"GIT_USER": "alice", "GIT_EMAIL": "a@x", "GITHUB_PAT": "ghp_x"})


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bundle = tmp_path / "secrets.age"
    bundle.write_text("cipher", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DEVBOOST_SECRETS", str(bundle))
    monkeypatch.setenv("DEVBOOST_SECRETS_KEY", str(tmp_path / "key"))
    monkeypatch.setattr(github, "host_keys", lambda: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir(mode=0o700)
    (ssh / "id_ed25519").write_text("priv", encoding="utf-8")
    (ssh / "id_ed25519.pub").write_text("ssh-ed25519 AAA devboost:box", encoding="utf-8")
    return tmp_path


@pytest.fixture
def said(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    lines: list[str] = []
    monkeypatch.setattr(log, "warn", lines.append)
    monkeypatch.setattr(log, "ok", lines.append)
    monkeypatch.setattr(log, "info", lines.append)
    return lines


def _ctx(os_info: OsInfo = FEDORA) -> Ctx:
    return Ctx(os=os_info, ex=FakeExecutor(scripts={"age": Result(0, stdout=_JSON)},
                                           present={"age"}))


def _registers_as(monkeypatch: pytest.MonkeyPatch, reg: gha.Registration) -> list[str]:
    pats: list[str] = []

    def fake(ctx: Ctx, pat: str, info: gha.KeyInfo, **_: object) -> gha.Registration:
        pats.append(pat)
        return reg

    monkeypatch.setattr(gha, "registration", fake)
    return pats


# --- the managed block -------------------------------------------------------------------


def test_macos_block_has_use_keychain(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registers_as(monkeypatch, gha.Registration("registered", "mac"))
    SshSetup().install(_ctx(MAC))
    cfg = (home / ".ssh" / "config").read_text(encoding="utf-8")
    # IgnoreUnknown first: an OpenSSH without Apple's patch then skips UseKeychain.
    assert "  IgnoreUnknown UseKeychain\n  UseKeychain yes\n" in cfg


def test_linux_block_has_no_use_keychain(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registers_as(monkeypatch, gha.Registration("registered", "box"))
    SshSetup().install(_ctx())
    cfg = (home / ".ssh" / "config").read_text(encoding="utf-8")
    assert "UseKeychain" not in cfg
    assert "IdentityFile ~/.ssh/id_ed25519" in cfg


# --- registration, reported ---------------------------------------------------------------


def test_ssh_setup_reports_already_registered_title(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    pats = _registers_as(
        monkeypatch, gha.Registration("registered", "hp-ubts-key", "2026-12-11T08:00:00Z")
    )
    ctx = _ctx()
    SshSetup().install(ctx)
    assert pats == ["ghp_x"]  # the bundle's PAT: credential sources unchanged
    assert 'ssh-setup: key already on GitHub as "hp-ubts-key" (added 2026-12-11)' in said
    assert SshSetup().verify(ctx) is True


def test_ssh_setup_reports_added_title(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    _registers_as(monkeypatch, gha.Registration("added", "devboost:box"))
    ctx = _ctx()
    SshSetup().install(ctx)
    assert 'ssh-setup: added to GitHub as "devboost:box"' in said
    assert SshSetup().verify(ctx) is True


def test_ssh_setup_reports_in_use_elsewhere_without_marker(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    _registers_as(monkeypatch, gha.Registration("elsewhere"))
    ctx = _ctx()
    SshSetup().install(ctx)  # non-blocking
    assert any("another GitHub account" in s and "nothing changed" in s for s in said)
    assert SshSetup().verify(ctx) is False


def test_ssh_setup_unlisted_falls_back_to_the_ssh_proof_without_marker(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    _registers_as(monkeypatch, gha.Registration("unlisted", reason="GET /user/keys (HTTP 403)"))
    monkeypatch.setattr(gha, "ssh_proof", lambda ctx: gha.SshProof(True, "alice"))
    ctx = _ctx()
    SshSetup().install(ctx)
    assert any("cannot list GitHub keys" in s and "HTTP 403" in s for s in said)
    assert "ssh-setup: SSH to GitHub works (as alice)" in said
    assert SshSetup().verify(ctx) is False


def test_ssh_setup_unlisted_and_ssh_refused_warns(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    _registers_as(monkeypatch, gha.Registration("unlisted", reason="no scope"))
    monkeypatch.setattr(gha, "ssh_proof", lambda ctx: gha.SshProof(False, reason="denied"))
    SshSetup().install(_ctx())
    assert any("SSH to GitHub does not work yet (denied)" in s for s in said)


def test_ssh_setup_upload_failure_warns_without_marker(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    def boom(*a: object, **k: object) -> gha.Registration:
        raise GithubError("POST /user/keys failed (HTTP 500)")

    monkeypatch.setattr(gha, "registration", boom)
    ctx = _ctx()
    SshSetup().install(ctx)
    assert any("HTTP 500" in s and "retry" in s for s in said)
    assert SshSetup().verify(ctx) is False


def test_ssh_setup_unreadable_key_warns_without_marker(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    def unreadable(ctx: Ctx) -> gha.KeyInfo | None:
        raise GithubError("cannot read the machine key: bad permissions")

    monkeypatch.setattr(gha, "key_info", unreadable)
    ctx = _ctx()
    SshSetup().install(ctx)
    assert any("cannot read the machine key" in s for s in said)
    assert SshSetup().verify(ctx) is False


def test_ensure_block_switches_os_in_place() -> None:
    mac = ssh_setup._ensure_block("Host a\n", mac=True)
    assert "UseKeychain yes" in mac
    linux = ssh_setup._ensure_block(mac, mac=False)
    assert "UseKeychain" not in linux and linux.count("# BEGIN devboost-managed") == 1
    assert linux.startswith("Host a\n")


def test_ssh_setup_proof_failure_never_stops_the_install(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    _registers_as(monkeypatch, gha.Registration("unlisted", reason="no scope"))

    def unreadable(ctx: Ctx) -> gha.SshProof:
        raise GithubError("cannot read the machine key: bad permissions")

    monkeypatch.setattr(gha, "ssh_proof", unreadable)
    ctx = _ctx()
    SshSetup().install(ctx)  # does not raise
    assert any("cannot read the machine key" in s and "retry" in s for s in said)
    assert SshSetup().verify(ctx) is False


def test_ensure_block_twice_on_macos_keeps_one_use_keychain() -> None:
    twice = ssh_setup._ensure_block(ssh_setup._ensure_block("", mac=True), mac=True)
    assert twice.count("UseKeychain yes") == 1
    assert twice.count("IgnoreUnknown UseKeychain") == 1


def test_ssh_setup_offline_warns_and_never_raises(
    home: Path, monkeypatch: pytest.MonkeyPatch, said: list[str]
) -> None:
    import urllib.error
    import urllib.request

    def offline(*a: object, **k: object) -> object:
        raise urllib.error.URLError("nodename nor servname provided")

    monkeypatch.setattr(urllib.request, "urlopen", offline)
    monkeypatch.setattr(github, "host_keys", _REAL_HOST_KEYS)
    ctx = _ctx()
    SshSetup().install(ctx)  # no traceback: offline is a warning, retried next run
    assert any("cannot list GitHub keys" in s for s in said)
    assert SshSetup().verify(ctx) is False


def test_ensure_config_adds_use_keychain_to_an_old_mac_block(home: Path) -> None:
    # An existing Mac: ssh-setup verified long ago, so its block predates UseKeychain.
    cfg = home / ".ssh" / "config"
    cfg.write_text("Host work\n  User git\n\n" + ssh_setup._ensure_block("", mac=False),
                   encoding="utf-8")
    assert ssh_setup.keychain_configured() is False
    ssh_setup.ensure_config(_ctx(MAC))
    ssh_setup.ensure_config(_ctx(MAC))
    text = cfg.read_text(encoding="utf-8")
    assert text.count("  UseKeychain yes\n") == 1
    assert text.startswith("Host work\n  User git\n")
    assert ssh_setup.keychain_configured() is True


def test_ensure_config_on_linux_has_no_use_keychain(home: Path) -> None:
    ssh_setup.ensure_config(_ctx())
    assert "UseKeychain" not in (home / ".ssh" / "config").read_text(encoding="utf-8")
    assert ssh_setup.keychain_configured() is False
