"""devboost github: the machine key, its registration on GitHub, the SSH proof, gh login."""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from loguru import logger

from devboost.core.errors import GithubError, InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.exec.primitives import github, pkg
from devboost.exec.primitives.github import HttpResponse
from devboost.model import Ctx
from devboost.modules import _github_access as gha
from devboost.modules._github_access import KeyInfo, Registration, SshProof
from tests.scripted import Scripted

UBUNTU = OsInfo("ubuntu", "debian", "x86_64")
_FP = "256 SHA256:Xk3abcDEF devboost:hp-ubts (ED25519)\n"
_PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMachineKey devboost:hp-ubts\n"
#: What `ssh-keygen -y -P ""` prints for a key with a passphrase (OpenSSH 9/10).
_LOCKED = Result(
    255, stderr='Load key "k": incorrect passphrase supplied to decrypt private key\n')
_PRIVATE = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n"


@pytest.fixture(autouse=True)
def _no_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The browser decision reads the session: start every test from none."""
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def ssh_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".ssh"
    d.mkdir()
    return d


@pytest.fixture
def logs() -> Iterator[list[str]]:
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), format="{message}")
    yield seen
    logger.remove(sink)


def _with_key(ssh_dir: Path) -> Path:
    (ssh_dir / "id_ed25519").write_text(_PRIVATE, encoding="utf-8")
    (ssh_dir / "id_ed25519.pub").write_text(_PUB, encoding="utf-8")
    return ssh_dir / "id_ed25519"


def _ctx(answers: dict[tuple[str, ...], Result] | None = None) -> tuple[Ctx, Scripted]:
    ex = Scripted(answers={("ssh-keygen", "-lf"): Result(0, stdout=_FP), **(answers or {})})
    return Ctx(os=UBUNTU, ex=ex), ex


# --- the machine key -------------------------------------------------------------------


def test_existing_key_is_reported_not_regenerated(ssh_dir: Path) -> None:
    key = _with_key(ssh_dir)
    ctx, ex = _ctx()
    info = gha.ensure_key(ctx, interactive=True)
    assert info == KeyInfo(key, "SHA256:Xk3abcDEF", False)
    assert not any(c[:3] == ["ssh-keygen", "-t", "ed25519"] for c in ex.calls)
    assert ["ssh-keygen", "-lf", f"{key}.pub"] in ex.calls


def test_no_key_is_none(ssh_dir: Path) -> None:
    ctx, _ = _ctx()
    assert gha.key_info(ctx) is None


def test_encrypted_key_detected(ssh_dir: Path) -> None:
    key = _with_key(ssh_dir)
    ctx, ex = _ctx({("ssh-keygen", "-y"): _LOCKED})
    info = gha.key_info(ctx)
    assert info is not None and info.encrypted is True
    assert ["ssh-keygen", "-y", "-P", "", "-f", str(key)] in ex.calls


def test_unreadable_key_is_an_error_not_encrypted(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    ctx, _ = _ctx({("ssh-keygen", "-y"): Result(255, stderr='Load key "k": bad permissions\n')})
    with pytest.raises(GithubError, match="bad permissions"):
        gha.key_info(ctx)


def _keygen_call(ex: Scripted) -> tuple[list[str], bool]:
    i = next(i for i, c in enumerate(ex.calls) if c[:3] == ["ssh-keygen", "-t", "ed25519"])
    return ex.calls[i], ex.interactives[i]


def test_unattended_keygen_has_empty_passphrase(ssh_dir: Path) -> None:
    ctx, ex = _ctx()
    info = gha.ensure_key(ctx, interactive=False)
    key = str(ssh_dir / "id_ed25519")
    argv, interactive = _keygen_call(ex)
    assert argv == ["ssh-keygen", "-t", "ed25519", "-C", f"devboost:{socket.gethostname()}",
                    "-f", key, "-N", ""]
    assert interactive is False
    assert info.fingerprint == "SHA256:Xk3abcDEF"


def test_interactive_keygen_lets_ssh_keygen_ask(ssh_dir: Path, logs: list[str]) -> None:
    ctx, ex = _ctx()
    gha.ensure_key(ctx, interactive=True)
    argv, interactive = _keygen_call(ex)
    assert argv == ["ssh-keygen", "-t", "ed25519", "-C", f"devboost:{socket.gethostname()}",
                    "-f", str(ssh_dir / "id_ed25519")]
    assert interactive is True
    assert ("Passphrase for this machine's GitHub key (Enter for none: best for a machine "
            "agents use unattended):") in "".join(logs)


def test_failed_keygen_raises(ssh_dir: Path) -> None:
    ctx, _ = _ctx({("ssh-keygen", "-t"): Result(1, stderr="boom")})
    with pytest.raises(InstallError):
        gha.ensure_key(ctx, interactive=False)


def test_private_key_without_pub_is_never_regenerated(ssh_dir: Path) -> None:
    (ssh_dir / "id_ed25519").write_text(_PRIVATE, encoding="utf-8")
    ctx, ex = _ctx()
    info = gha.ensure_key(ctx, interactive=False)
    assert info.fingerprint == "SHA256:Xk3abcDEF"
    assert not any(c[:2] == ["ssh-keygen", "-t"] for c in ex.calls)


def test_other_keys_lists_private_keys_only(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    (ssh_dir / "id_rsa").write_text(
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n", encoding="utf-8")
    (ssh_dir / "id_rsa.pub").write_text("ssh-rsa AAAA me@x\n", encoding="utf-8")
    (ssh_dir / "config").write_text("Host *\n", encoding="utf-8")
    (ssh_dir / "known_hosts").write_text("github.com ssh-ed25519 AAAA\n", encoding="utf-8")
    assert gha.other_keys() == ["id_rsa"]


# --- registration ----------------------------------------------------------------------


class Http:
    def __init__(self, get: HttpResponse, post: HttpResponse | None = None) -> None:
        self.get = get
        self.post = post or HttpResponse(201, "{}")
        self.calls: list[tuple[str, str, bytes | None]] = []

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> HttpResponse:
        self.calls.append((method, url, body))
        return self.get if method == "GET" else self.post


def _info(ssh_dir: Path) -> KeyInfo:
    return KeyInfo(_with_key(ssh_dir), "SHA256:Xk3abcDEF", False)


def test_registered_by_body_reports_its_title_and_date(ssh_dir: Path) -> None:
    listed = json.dumps([{"id": 7, "title": "hp-ubts-key",
                          "key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMachineKey",
                          "created_at": "2026-12-11T09:00:00Z"}])
    http = Http(HttpResponse(200, listed))
    ctx, _ = _ctx()
    reg = gha.registration(ctx, "pat", _info(ssh_dir), http=http)
    assert reg == Registration("registered", "hp-ubts-key", "2026-12-11T09:00:00Z")
    assert all(m == "GET" for m, _, _ in http.calls)


def test_unregistered_is_added_as_devboost_host(ssh_dir: Path) -> None:
    # An old key under the same title is a different key: it must not count as this one.
    listed = json.dumps([{"id": 1, "title": f"devboost:{socket.gethostname()}",
                          "key": "ssh-ed25519 OldBody", "created_at": "2025-01-01T00:00:00Z"}])
    http = Http(HttpResponse(200, listed))
    ctx, _ = _ctx()
    reg = gha.registration(ctx, "pat", _info(ssh_dir), http=http)
    title = f"devboost:{socket.gethostname()}"
    assert reg == Registration("added", title)
    posts = [json.loads(b or b"{}") for m, _, b in http.calls if m == "POST"]
    assert posts == [{"title": title,
                      "key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMachineKey"}]


def test_in_use_elsewhere_is_reported(ssh_dir: Path) -> None:
    http = Http(HttpResponse(200, "[]"),
                HttpResponse(422, '{"errors":[{"message":"key is already in use"}]}'))
    ctx, _ = _ctx()
    reg = gha.registration(ctx, "pat", _info(ssh_dir), http=http)
    assert reg.state == "elsewhere"


def test_unlistable_token_is_unlisted(ssh_dir: Path) -> None:
    http = Http(HttpResponse(403, '{"message":"Resource not accessible"}'))
    ctx, _ = _ctx()
    reg = gha.registration(ctx, "pat", _info(ssh_dir), http=http)
    assert reg.state == "unlisted"
    assert "403" in reg.reason
    assert not any(m == "POST" for m, _, _ in http.calls)


# --- the SSH proof ---------------------------------------------------------------------

def _ssh(ssh_dir: Path) -> tuple[str, ...]:
    # StrictHostKeyChecking=yes: the proof never writes known_hosts (status is read-only).
    # No agent or known_hosts change either: AddKeysToAgent=no, UpdateHostKeys=no.
    return ("ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "AddKeysToAgent=no",
            "-o", "UpdateHostKeys=no", "-i", str(ssh_dir / "id_ed25519"), "git@github.com")


_DENIED = Result(255, stderr="git@github.com: Permission denied (publickey).\n")


def test_ssh_proof_success_parses_user(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    hi = ("Hi adams100111! You've successfully authenticated, "
          "but GitHub does not provide shell access.\n")
    ctx, ex = _ctx({_ssh(ssh_dir): Result(1, stderr=hi)})
    assert gha.ssh_proof(ctx) == SshProof(True, "adams100111")
    assert list(_ssh(ssh_dir)) in ex.calls


def test_ssh_proof_denied(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    ctx, _ = _ctx({_ssh(ssh_dir): _DENIED})
    assert gha.ssh_proof(ctx) == SshProof(False, reason="denied")


def test_ssh_proof_hostkey(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    failed = Result(255, stderr="Host key verification failed.\n")
    ctx, _ = _ctx({_ssh(ssh_dir): failed})
    assert gha.ssh_proof(ctx) == SshProof(False, reason="hostkey")


def test_ssh_proof_other(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    failed = Result(255, stderr="ssh: Could not resolve hostname github.com\n")
    ctx, _ = _ctx({_ssh(ssh_dir): failed})
    assert gha.ssh_proof(ctx) == SshProof(False, reason="other")


def test_ssh_proof_locked_when_encrypted_and_agent_empty(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    ctx, _ = _ctx({
        _ssh(ssh_dir): _DENIED,
        ("ssh-keygen", "-y"): _LOCKED,
        ("ssh-add", "-l"): Result(1, stdout="The agent has no identities.\n"),
    })
    assert gha.ssh_proof(ctx) == SshProof(False, reason="locked")


def test_ssh_proof_denied_when_encrypted_and_agent_holds_this_key(ssh_dir: Path) -> None:
    _with_key(ssh_dir)
    ctx, _ = _ctx({
        _ssh(ssh_dir): _DENIED,
        ("ssh-keygen", "-y"): _LOCKED,
        ("ssh-add", "-l"): Result(0, stdout=_FP),
    })
    assert gha.ssh_proof(ctx) == SshProof(False, reason="denied")


def test_ssh_proof_locked_when_agent_holds_only_other_keys(ssh_dir: Path) -> None:
    # IdentitiesOnly offers only the machine key: another key in the agent does not count.
    _with_key(ssh_dir)
    other = "256 SHA256:OtherAccountKey dits-sa@laptop (ED25519)\n"
    ctx, _ = _ctx({
        _ssh(ssh_dir): _DENIED,
        ("ssh-keygen", "-y"): _LOCKED,
        ("ssh-add", "-l"): Result(0, stdout=other),
    })
    assert gha.ssh_proof(ctx) == SshProof(False, reason="locked")


# --- gh: status, login, scope ----------------------------------------------------------

# `gh auth status --hostname github.com` (gh 2.105), one block per account.
_STATUS = """github.com
  ✓ Logged in to github.com account dits-sa (keyring)
  - Active account: false
  - Git operations protocol: https
  - Token: gho_************************************
  - Token scopes: 'gist', 'read:org', 'repo'

  ✓ Logged in to github.com account adams100111 (/home/dev/.config/gh/hosts.yml)
  - Active account: true
  - Git operations protocol: ssh
  - Token: gho_************************************
  - Token scopes: 'admin:public_key', 'gist', 'read:org', 'repo'
"""
_GH_STATUS = ("gh", "auth", "status", "--hostname", "github.com")
_LOGIN = ["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "ssh", "--web",
          "--skip-ssh-key"]
_REFRESH = ["gh", "auth", "refresh", "--hostname", "github.com", "--scopes", "admin:public_key"]
_DEVICE = "Open https://github.com/login/device on any device and enter the code below"


def _gh_ctx(os: OsInfo = UBUNTU, answers: dict[tuple[str, ...], Result] | None = None
            ) -> tuple[Ctx, Scripted]:
    ex = Scripted(answers=answers or {}, present={"gh"})
    return Ctx(os=os, ex=ex), ex


def test_gh_status_parses_user_scopes_protocol() -> None:
    ctx, ex = _gh_ctx(answers={_GH_STATUS: Result(0, stdout=_STATUS)})
    assert gha.gh_status(ctx) == gha.GhStatus(
        "adams100111", ("admin:public_key", "gist", "read:org", "repo"), "ssh",
        "/home/dev/.config/gh/hosts.yml")
    assert list(_GH_STATUS) in ex.calls


def test_gh_status_none_when_signed_out() -> None:
    ctx, _ = _gh_ctx(answers={_GH_STATUS: Result(
        1, stderr="You are not logged into any GitHub hosts. To log in, run: gh auth login\n")})
    assert gha.gh_status(ctx) is None


def test_gh_status_never_reports_an_inactive_account() -> None:
    text = """github.com
  X Timeout trying to log in to github.com account adams100111 (keyring)
  - Active account: true

  ✓ Logged in to github.com account dits-sa (keyring)
  - Active account: false
  - Git operations protocol: https
  - Token scopes: 'repo'
"""
    ctx, _ = _gh_ctx(answers={_GH_STATUS: Result(1, stdout=text)})
    st = gha.gh_status(ctx)
    # The active account timed out: reported as unreachable, never as dits-sa.
    assert st is not None and st.user == "adams100111" and st.unreachable


def test_gh_status_reads_single_account_output_without_active_line() -> None:
    text = """github.com
  ✓ Logged in to github.com as adams100111 (oauth_token)
  ✓ Git operations for github.com configured to use ssh protocol.
  - Git operations protocol: ssh
  - Token scopes: 'repo'
"""
    ctx, _ = _gh_ctx(answers={_GH_STATUS: Result(0, stderr=text)})
    st = gha.gh_status(ctx)
    assert st == gha.GhStatus("adams100111", ("repo",), "ssh", "oauth_token")


def test_gh_status_none_without_gh() -> None:
    ctx = Ctx(os=UBUNTU, ex=Scripted())
    assert gha.gh_status(ctx) is None


def test_login_argv_is_exact() -> None:
    ctx, ex = _gh_ctx(OsInfo("ubuntu", "debian", "x86_64", headless=True))
    assert gha.login(ctx, protocol="ssh") == "ok"
    i = ex.calls.index(_LOGIN)
    assert ex.interactives[i] is True
    assert ex.calls[i + 1] == ["gh", "auth", "setup-git"]


def test_failed_login_skips_setup_git() -> None:
    ctx, ex = _gh_ctx(answers={("gh", "auth", "login"): Result(1)})
    assert gha.login(ctx, protocol="ssh") == "login-failed"
    assert ["gh", "auth", "setup-git"] not in ex.calls


def test_headless_login_sets_gh_browser_and_prints_device_line(logs: list[str]) -> None:
    ctx, ex = _gh_ctx(OsInfo("ubuntu", "debian", "x86_64", headless=True))
    gha.login(ctx, protocol="https")
    argv = [*_LOGIN[:6], "https", *_LOGIN[7:]]
    i = ex.calls.index(argv)
    assert ex.envs[i] == {"GH_BROWSER": "true"}
    assert "--clipboard" not in argv
    assert _DEVICE in "".join(logs)


def test_desktop_login_leaves_browser_alone(
    logs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    ctx, ex = _gh_ctx()
    gha.login(ctx, protocol="ssh")
    argv = [*_LOGIN, "--clipboard"]
    assert ex.envs[ex.calls.index(argv)] is None
    assert _DEVICE not in "".join(logs)


def test_login_installs_missing_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[str] = []
    monkeypatch.setattr(pkg, "install", lambda ctx, *names: installed.extend(names))
    ctx = Ctx(os=OsInfo("arch", "arch", "x86_64"), ex=Scripted())
    gha.login(ctx, protocol="ssh")
    assert installed == ["github-cli"]


def test_login_stops_when_gh_still_missing_after_install(
    monkeypatch: pytest.MonkeyPatch, logs: list[str]
) -> None:
    monkeypatch.setattr(pkg, "install", lambda ctx, *names: None)
    ex = Scripted()
    assert gha.login(Ctx(os=UBUNTU, ex=ex), protocol="ssh") == "login-failed"
    assert not any(c[:3] == ["gh", "auth", "login"] for c in ex.calls)
    assert any("gh" in line for line in logs)


def test_missing_key_scope_detected() -> None:
    assert gha.has_key_scope(gha.GhStatus("u", ("admin:public_key", "repo"), "ssh"))
    assert not gha.has_key_scope(gha.GhStatus("u", ("gist", "read:org", "repo"), "ssh"))


def test_refresh_argv_is_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    ctx, ex = _gh_ctx()
    assert gha.refresh_key_scope(ctx) is True
    i = ex.calls.index([*_REFRESH, "--clipboard"])
    assert ex.interactives[i] is True
    assert ex.envs[i] is None


def test_headless_refresh_sets_gh_browser(logs: list[str]) -> None:
    ctx, ex = _gh_ctx(OsInfo("ubuntu", "debian", "x86_64", headless=True))
    gha.refresh_key_scope(ctx)
    assert ex.envs[ex.calls.index(_REFRESH)] == {"GH_BROWSER": "true"}
    assert _DEVICE in "".join(logs)


def test_ssh_proof_asks_the_machine_agent_not_an_inherited_one(
    ssh_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fresh SSH session has no (or a forwarded) SSH_AUTH_SOCK; the key was unlocked
    # into the machine's own agent, so the proof must offer it from there (spec 4.5).
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-forwarded/agent.1")
    _with_key(ssh_dir)
    ctx, ex = _ctx({
        _ssh(ssh_dir): _DENIED,
        ("ssh-keygen", "-y"): _LOCKED,
        ("ssh-add", "-l"): Result(1, stdout="The agent has no identities.\n"),
    })
    gha.ssh_proof(ctx)
    machine = {"SSH_AUTH_SOCK": "/run/user/1000/openssh_agent"}
    asked = [ex.envs[i] for i, c in enumerate(ex.calls) if c[0] in ("ssh", "ssh-add")]
    assert asked == [machine, machine]


def test_login_reports_a_failed_setup_git(logs: list[str]) -> None:
    ctx, _ = _gh_ctx(answers={("gh", "auth", "setup-git"): Result(1, stderr="failed")})
    assert gha.login(ctx, protocol="https") == "setup-git-failed"
    assert "gh auth setup-git failed — git over HTTPS will ask for credentials" in "".join(logs)


def test_gh_status_keeps_where_the_token_is_stored() -> None:
    keyring = _STATUS.replace("(/home/dev/.config/gh/hosts.yml)", "(keyring)")
    ctx, ex = _gh_ctx(answers={_GH_STATUS: Result(0, stdout=keyring)})
    st = gha.gh_status(ctx)
    assert st is not None and st.storage == "keyring"
    assert ex.calls.count(list(_GH_STATUS)) == 1


def test_ensure_gh_installs_without_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[str] = []
    monkeypatch.setattr(pkg, "install", lambda ctx, *names: installed.extend(names))
    assert gha.ensure_gh(Ctx(os=UBUNTU, ex=Scripted())) is False  # still not on PATH
    assert installed == ["gh"]
    assert gha.ensure_gh(Ctx(os=UBUNTU, ex=Scripted(present={"gh"}))) is True


def test_active_block_is_public() -> None:
    block = gha.active_block(_STATUS)
    assert block is not None and "adams100111" in block[0]



# --- final wave: browser per session, gh offline, timeouts, unreadable files ----------


@pytest.mark.parametrize(("family", "env", "browser"), [
    ("debian", {}, False),                                    # SSH/mosh to a desktop box
    ("debian", {"DISPLAY": ":0"}, True),
    ("fedora", {"WAYLAND_DISPLAY": "wayland-0"}, True),
    ("debian", {"DISPLAY": ":0", "SSH_CONNECTION": "1 2 3 4"}, True),  # X forwarding
    ("macos", {}, True),
    ("macos", {"SSH_CONNECTION": "10.0.0.2 51000 10.0.0.3 22"}, False),
    ("macos", {"SSH_TTY": "/dev/ttys004"}, False),
])
def test_browser_is_decided_per_session(family: str, env: dict[str, str], browser: bool) -> None:
    assert gha.session_has_browser(family, env) is browser


def test_desktop_target_over_ssh_uses_the_device_flow(logs: list[str]) -> None:
    # ctx.os says desktop (graphical target), but this session has no display.
    ctx, ex = _gh_ctx(OsInfo("ubuntu", "debian", "x86_64", headless=False))
    gha.login(ctx, protocol="ssh")
    i = ex.calls.index(_LOGIN)
    assert ex.envs[i] == {"GH_BROWSER": "true"}
    assert _DEVICE in "".join(logs)


_TIMEOUT_STATUS = """github.com
  X Timeout trying to log in to github.com account adams100111 (keyring)
  - Active account: true
"""
_FAILED_STATUS = """github.com
  X Failed to log in to github.com account adams100111 (keyring)
  - Active account: true
  - The token in keyring is invalid.
"""


def test_gh_status_timeout_is_unreachable_not_signed_out() -> None:
    ctx, _ = _gh_ctx(answers={_GH_STATUS: Result(1, stdout=_TIMEOUT_STATUS)})
    st = gha.gh_status(ctx)
    assert st is not None and st.unreachable and st.user == "adams100111"


def test_gh_status_command_timeout_is_unreachable() -> None:
    ctx, ex = _gh_ctx(answers={_GH_STATUS: Result(124, stderr="gh: timed out after 30.0s")})
    st = gha.gh_status(ctx)
    assert st is not None and st.unreachable


def test_gh_status_failed_login_offline_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    # gh prints "token is invalid" for any non-timeout error, a DNS failure included
    # (cli/cli pkg/cmd/auth/status/status.go): GitHub itself is asked whether it answers.
    def offline(*a: object) -> HttpResponse:
        raise GithubError("GET https://api.github.com: no route to host")

    monkeypatch.setattr(github, "urllib_http", offline)
    ctx, _ = _gh_ctx(answers={_GH_STATUS: Result(1, stdout=_FAILED_STATUS)})
    st = gha.gh_status(ctx)
    assert st is not None and st.unreachable


def test_gh_status_failed_login_online_is_signed_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github, "urllib_http", lambda *a: HttpResponse(200, "{}"))
    ctx, _ = _gh_ctx(answers={_GH_STATUS: Result(1, stdout=_FAILED_STATUS)})
    assert gha.gh_status(ctx) is None


def test_gh_status_has_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ex = _gh_ctx(answers={_GH_STATUS: Result(0, stdout=_STATUS)})
    timeouts: list[float | None] = []
    real = ex.run

    def run(argv: list[str], **kw: object) -> Result:
        timeouts.append(kw.get("timeout"))  # type: ignore[arg-type]
        return real(argv, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(ex, "run", run)
    gha.gh_status(ctx)
    assert timeouts == [30.0]


def test_other_keys_unreadable_ssh_dir_is_empty(
    ssh_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(self: Path) -> object:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "iterdir", denied)
    assert gha.other_keys() == []


def test_registration_unreadable_pub_is_a_github_error(ssh_dir: Path) -> None:
    info = _info(ssh_dir)
    pub = ssh_dir / "id_ed25519.pub"
    pub.unlink()
    pub.mkdir()
    ctx, _ = _ctx()
    with pytest.raises(GithubError, match="id_ed25519.pub"):
        gha.registration(ctx, "pat", info, http=Http(HttpResponse(200, "[]")))
