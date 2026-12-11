"""`devboost github`: setup, status, unlock — the summary rows and exit codes (spec 4)."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Mapping
from pathlib import Path

import pytest
from typer.testing import CliRunner

from devboost.cli import app as cli_app
from devboost.cli import github_cmd
from devboost.cli.app import app
from devboost.core.osinfo import OsInfo
from devboost.exec import invoker
from devboost.exec.executor import FakeExecutor, NoPromptSudoExecutor, Result
from devboost.exec.primitives import github, pkg
from devboost.exec.primitives.github import HttpResponse
from devboost.model import Ctx
from devboost.modules import _credentials as creds_src
from tests.scripted import Scripted, Sequenced

UBUNTU = OsInfo("ubuntu", "debian", "x86_64")
runner = CliRunner()

_FP = "256 SHA256:Xk3abcDEF devboost:hp-ubts (ED25519)\n"
_PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMachineKey devboost:hp-ubts\n"
_BODY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMachineKey"
_PRIVATE = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n"
_LOCKED = Result(
    255, stderr='Load key "k": incorrect passphrase supplied to decrypt private key\n')
_TOKEN = "gho_SECRETtoken123"
_KEY_SCOPES = "'admin:public_key', 'gist', 'read:org', 'repo'"


def _status(scopes: str = _KEY_SCOPES, where: str = "/home/dev/.config/gh/hosts.yml") -> Result:
    # `gh auth status --hostname github.com` (gh 2.105): gh prints it on stdout.
    return Result(0, stdout=f"""github.com
  ✓ Logged in to github.com account adams100111 ({where})
  - Active account: true
  - Git operations protocol: ssh
  - Token: gho_************************************
  - Token scopes: {scopes}
""")


_NOT_SIGNED_IN = Result(1, stderr="You are not logged into any GitHub hosts. To log in, run: "
                                  "gh auth login\n")
_HI = Result(1, stderr="Hi adams100111! You've successfully authenticated, but GitHub does "
                       "not provide shell access.\n")
_LISTED = json.dumps([{"id": 7, "title": "hp-ubts-key", "key": _BODY,
                       "created_at": "2026-12-11T09:00:00Z"}])


class Http:
    def __init__(self, get: HttpResponse, post: HttpResponse | None = None) -> None:
        self.get = get
        self.post = post or HttpResponse(201, "{}")
        self.calls: list[tuple[str, str]] = []

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> HttpResponse:
        self.calls.append((method, url))
        return self.get if method == "GET" else self.post

    @property
    def posts(self) -> int:
        return sum(1 for m, _ in self.calls if m == "POST")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("DEVBOOST_NONINTERACTIVE", "1")
    monkeypatch.setattr(socket, "gethostname", lambda: "hp-ubts")
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "SSH_CONNECTION", "SSH_TTY"):
        monkeypatch.delenv(var, raising=False)  # the browser decision reads the session
    # The root callback's release check fetches over the network.
    monkeypatch.setattr(cli_app, "_maybe_warn_update", lambda: None)
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    # GitHub already trusted: seeding host keys needs no network.
    (ssh / "known_hosts").write_text("github.com ssh-ed25519 AAAAHostKey\n", encoding="utf-8")
    return tmp_path


def _key(home: Path) -> Path:
    (home / ".ssh" / "id_ed25519").write_text(_PRIVATE, encoding="utf-8")
    (home / ".ssh" / "id_ed25519.pub").write_text(_PUB, encoding="utf-8")
    return home / ".ssh" / "id_ed25519"


def _ssh_t(home: Path) -> tuple[str, ...]:
    return ("ssh", "-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "AddKeysToAgent=no",
            "-o", "UpdateHostKeys=no", "-i", str(home / ".ssh" / "id_ed25519"),
            "git@github.com")


def _answers(home: Path, **over: Result) -> dict[tuple[str, ...], Result]:
    base = {
        ("ssh-keygen", "-lf"): Result(0, stdout=_FP),
        ("gh", "auth", "status"): over.get("status", _status()),
        ("gh", "api", "user"): Result(0, stdout=json.dumps(
            {"login": "adams100111", "id": 1, "email": "faisal.alharbi@innovation-lab.co"})),
        ("gh", "auth", "token"): Result(0, stdout=_TOKEN + "\n"),
        _ssh_t(home): over.get("ssh", _HI),
    }
    if "keygen_y" in over:
        base[("ssh-keygen", "-y")] = over["keygen_y"]
    return base


def _use(monkeypatch: pytest.MonkeyPatch, ex: FakeExecutor, http: Http) -> None:
    ex.present |= {"gh", "ssh", "ssh-keygen"}
    monkeypatch.setattr(github_cmd, "_ctx", lambda: Ctx(os=UBUNTU, ex=ex))
    monkeypatch.setattr(github, "urllib_http", http)


def _scripted(home: Path, monkeypatch: pytest.MonkeyPatch, http: Http,
              **over: Result) -> Scripted:
    ex = Scripted(answers=_answers(home, **over))
    _use(monkeypatch, ex, http)
    return ex


def _wrote(calls: list[list[str]]) -> list[list[str]]:
    """Calls that would change something: keygen, login, refresh, agent set-up, ssh-add."""
    acting = (["ssh-keygen", "-t"], ["gh", "auth", "login"], ["gh", "auth", "refresh"],
              ["gh", "auth", "setup-git"], ["systemctl"], ["loginctl", "enable-linger"],
              ["sudo"], ["ssh-add"])
    return [c for c in calls if any(c[:len(a)] == a for a in acting)]


# --- Review Focus 1: a set-up machine ----------------------------------------------------


def test_set_up_machine_changes_nothing_and_reports_registered(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    http = Http(HttpResponse(200, _LISTED))
    ex = _scripted(home, monkeypatch, http)
    known = (home / ".ssh" / "known_hosts").read_text(encoding="utf-8")

    setup = runner.invoke(app, ["github"])
    status = runner.invoke(app, ["github", "status"])

    assert setup.exit_code == 0, setup.output
    assert setup.output == status.output
    assert setup.output.splitlines() == [
        "GitHub access on hp-ubts",
        "  ✓ gh          signed in as adams100111 (ssh protocol)",
        "  ✓ key         SHA256:Xk3abcDEF ed25519, no passphrase",
        '  ✓ on GitHub   already on GitHub as "hp-ubts-key" (added 2026-12-11)',
        "  ✓ SSH         works (git@github.com as adams100111)",
        "  – agent       not needed (key has no passphrase)",
        "  ! token       stored in plain text (/home/dev/.config/gh/hosts.yml): "
        "no keyring on this machine",
    ]
    assert http.posts == 0
    # setup-git is idempotent and runs on the signed-in path too (spec 4.2); status: nothing.
    assert _wrote(ex.calls) == [["gh", "auth", "setup-git"]]
    assert (home / ".ssh" / "known_hosts").read_text(encoding="utf-8") == known
    # One `gh auth status` per command (the token's storage comes with it); the token
    # from `gh auth token`, never `gh api user` (no commit email needed here).
    assert ex.calls.count(["gh", "auth", "status", "--hostname", "github.com"]) == 2
    assert ex.calls.count(["gh", "auth", "token", "--hostname", "github.com"]) == 2
    assert not any(c[:3] == ["gh", "api", "user"] for c in ex.calls)
    assert _TOKEN not in setup.output + status.output
    assert not any(_TOKEN in " ".join(c) for c in ex.calls)


def test_keyring_token_and_home_path_shown_with_tilde(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    plain = _status(where=str(home / ".config" / "gh" / "hosts.yml"))
    _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)), status=plain)
    out = runner.invoke(app, ["github", "status"]).output
    assert "stored in plain text (~/.config/gh/hosts.yml): no keyring on this machine" in out

    _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)),
              status=_status(where="keyring"))
    assert "  ✓ token       in the system keyring" in runner.invoke(app, ["github"]).output


# --- Review Focus 2: unattended, no gh login -------------------------------------------


def test_unattended_without_login_asks_nothing_and_exits_1(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    http = Http(HttpResponse(200, _LISTED))
    ex = _scripted(home, monkeypatch, http, status=_NOT_SIGNED_IN)
    res = runner.invoke(app, ["github"])
    assert res.exit_code == 1
    assert "  ✗ gh          not signed in: needs you: devboost github" in res.output
    assert "  – on GitHub   not checked (gh is not signed in)" in res.output
    assert not any(ex.interactives)
    assert not any(c[:3] == ["gh", "auth", "login"] for c in ex.calls)
    assert http.calls == []


def test_unattended_without_key_makes_one_without_passphrase(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http = Http(HttpResponse(200, "[]"))
    ex = _scripted(home, monkeypatch, http)
    key = home / ".ssh" / "id_ed25519"

    def keygen(argv: list[str]) -> None:
        key.write_text(_PRIVATE, encoding="utf-8")
        key.with_name("id_ed25519.pub").write_text(_PUB, encoding="utf-8")

    real_run = ex.run

    def run(argv: list[str], **kw: object) -> Result:
        if argv[:2] == ["ssh-keygen", "-t"]:
            keygen(argv)
        return real_run(argv, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(ex, "run", run)
    res = runner.invoke(app, ["github"])
    assert ["ssh-keygen", "-t", "ed25519", "-C", "devboost:hp-ubts", "-f", str(key),
            "-N", ""] in ex.calls
    assert "ed25519, no passphrase, made now" in res.output
    assert '  ✓ on GitHub   Added to GitHub as "devboost:hp-ubts"' in res.output
    assert http.posts == 1
    assert not any(ex.interactives)


# --- Review Focus 4: the token lacks admin:public_key ---------------------------------


def test_missing_scope_unattended_says_refresh_command(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    http = Http(HttpResponse(404, '{"message":"Not Found"}'))
    ex = _scripted(home, monkeypatch, http, status=_status(scopes="'gist', 'repo'"))
    res = runner.invoke(app, ["github"])
    assert res.exit_code == 1
    assert ("  ✗ gh          signed in as adams100111, but the token lacks admin:public_key: "
            "needs you: gh auth refresh -s admin:public_key") in res.output
    assert ("  ! on GitHub   could not list keys (token lacks admin:public_key): "
            "GET /user/keys failed (HTTP 404)") in res.output
    assert not any(c[:3] == ["gh", "auth", "refresh"] for c in ex.calls)
    assert http.posts == 0


def test_missing_scope_at_a_terminal_is_refreshed(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    ex = Sequenced(seq={
        ("ssh-keygen", "-lf"): [Result(0, stdout=_FP)],
        ("gh", "auth", "status"): [_status(scopes="'gist'"), _status()],
        ("gh", "api", "user"): [Result(0, stdout='{"login": "adams100111", "id": 1}')],
        ("gh", "auth", "token"): [Result(0, stdout=_TOKEN)],
        _ssh_t(home): [_HI],
    })
    _use(monkeypatch, ex, Http(HttpResponse(200, _LISTED)))
    monkeypatch.setattr(creds_src, "is_interactive", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")  # a desktop session: gh opens the browser
    res = runner.invoke(app, ["github"])
    assert res.exit_code == 0, res.output
    assert ["gh", "auth", "refresh", "--hostname", "github.com", "--scopes",
            "admin:public_key", "--clipboard"] in ex.calls
    assert "already on GitHub" in res.output


# --- Review Focus 5: the key is on another account -------------------------------------


def test_other_account_is_a_warning_exit_0(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    http = Http(HttpResponse(200, "[]"),
                HttpResponse(422, '{"errors":[{"message":"key is already in use"}]}'))
    hi = Result(1, stderr="Hi dits-sa! You've successfully authenticated, but GitHub does "
                          "not provide shell access.\n")
    _scripted(home, monkeypatch, http, ssh=hi)
    setup = runner.invoke(app, ["github"])
    status = runner.invoke(app, ["github", "status"])
    line = "  ! SSH         key works over SSH as dits-sa, but gh is signed in as adams100111"
    reg = "  ! on GitHub   on another GitHub account (SSH answers as dits-sa)"
    assert setup.exit_code == 0, setup.output
    assert status.exit_code == 0, status.output
    for out in (setup.output, status.output):
        assert line in out
        assert reg in out
        assert "needs you" not in out


# --- status is read-only -------------------------------------------------------------


def test_status_never_writes(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    http = Http(HttpResponse(200, "[]"))
    denied = Result(255, stderr="git@github.com: Permission denied (publickey).\n")
    ex = _scripted(home, monkeypatch, http, ssh=denied, keygen_y=_LOCKED)
    res = runner.invoke(app, ["github", "status"])
    assert res.exit_code == 1
    assert "  ✗ on GitHub   not on adams100111's keys: needs you: devboost github" in res.output
    assert "  ✗ agent       not set up: needs you: devboost github" in res.output
    assert http.posts == 0
    assert _wrote(ex.calls) == [["ssh-add", "-l"]]  # the proof's read of the agent
    assert not any(ex.interactives)


def test_status_without_key_does_not_make_one(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, "[]")))
    res = runner.invoke(app, ["github", "status"])
    assert res.exit_code == 1
    assert "  ✗ key         no key (~/.ssh/id_ed25519): needs you: devboost github" in res.output
    assert not (home / ".ssh" / "id_ed25519").exists()
    assert _wrote(ex.calls) == []


# --- the agent -------------------------------------------------------------------------


def test_encrypted_key_sets_up_agent_and_unlocks(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key(home)
    (home / "run").mkdir()
    (home / "run" / "openssh_agent").touch()
    ex = Sequenced(seq={
        ("ssh-keygen", "-lf"): [Result(0, stdout=_FP)],
        ("ssh-keygen", "-y"): [_LOCKED],
        ("gh", "auth", "status"): [_status()],
        ("gh", "api", "user"): [Result(0, stdout='{"login": "adams100111", "id": 1}')],
        ("gh", "auth", "token"): [Result(0, stdout=_TOKEN)],
        ("systemctl", "--user", "show"): [Result(0, stdout="loaded\n")],
        ("systemctl", "--user", "cat"): [Result(0, stdout="ListenStream=%t/openssh_agent\n")],
        ("loginctl", "show-user"): [Result(0, stdout="yes\n")],
        ("ssh-add", "-l"): [Result(1, stdout="The agent has no identities.\n"),
                            Result(0, stdout=_FP)],
        _ssh_t(home): [_HI],
    })
    _use(monkeypatch, ex, Http(HttpResponse(200, _LISTED)))
    monkeypatch.setattr(creds_src, "is_interactive", lambda: True)
    res = runner.invoke(app, ["github"])
    assert res.exit_code == 0, res.output
    assert ["systemctl", "--user", "enable", "--now", "ssh-agent.socket"] in ex.calls
    assert ["ssh-add", str(key)] in ex.calls
    assert "  ✓ agent       key unlocked in the machine's agent" in res.output
    assert "  ✓ key         SHA256:Xk3abcDEF ed25519, passphrase" in res.output


def test_encrypted_key_unattended_is_not_unlocked(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = _key(home)
    (home / "run").mkdir()
    (home / "run" / "openssh_agent").touch()
    over = _answers(home, keygen_y=_LOCKED)
    over |= {
        ("systemctl", "--user", "show"): Result(0, stdout="loaded\n"),
        ("systemctl", "--user", "cat"): Result(0, stdout="ListenStream=%t/openssh_agent\n"),
        ("loginctl", "show-user"): Result(0, stdout="yes\n"),
        ("ssh-add", "-l"): Result(1, stdout="The agent has no identities.\n"),
    }
    ex = Scripted(answers=over)
    _use(monkeypatch, ex, Http(HttpResponse(200, _LISTED)))
    res = runner.invoke(app, ["github"])
    assert res.exit_code == 1
    assert "  ✗ agent       key locked: needs you: devboost github unlock" in res.output
    assert ["ssh-add", str(key)] not in ex.calls
    assert not any(ex.interactives)


def test_plain_key_skips_agent(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)))
    res = runner.invoke(app, ["github"])
    assert "  – agent       not needed (key has no passphrase)" in res.output
    assert not any(c[0] in ("systemctl", "loginctl", "ssh-add") for c in ex.calls)


# --- errors become rows (R6), root, other keys, unlock --------------------------------


def test_unreadable_key_is_a_row_not_a_traceback(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    bad = Result(255, stderr='Load key "k": bad permissions\n')
    _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)), keygen_y=bad)
    for argv in (["github"], ["github", "status"]):
        res = runner.invoke(app, argv)
        assert res.exit_code == 1
        assert "  ✗ key         cannot read the machine key" in res.output
        assert res.exception is None or isinstance(res.exception, SystemExit)


def test_failed_upload_is_a_row(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    http = Http(HttpResponse(200, "[]"), HttpResponse(500, '{"message":"Server Error"}'))
    _scripted(home, monkeypatch, http)
    res = runner.invoke(app, ["github"])
    assert res.exit_code == 1
    assert "  ✗ on GitHub   could not add the key:" in res.output


def test_offline_listing_is_a_row(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error

    def offline(method: str, url: str, headers: Mapping[str, str],
                body: bytes | None) -> HttpResponse:
        raise urllib.error.URLError("nodename nor servname provided")

    _key(home)
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, "[]")))
    monkeypatch.setattr(github, "urllib_http", offline)
    res = runner.invoke(app, ["github", "status"])
    assert "  ! on GitHub   could not list keys: " in res.output
    assert res.exit_code == 0, res.output  # the SSH proof still works
    assert res.exception is None
    assert ex.calls


def test_root_is_refused(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, "[]")))
    # Linux's case: on macOS the root callback refuses root before the sub-app runs.
    monkeypatch.setattr("devboost.cli.app.plat.invocation_error", lambda *_: None)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    for argv in (["github"], ["github", "status"], ["github", "unlock"]):
        res = runner.invoke(app, argv)
        assert res.exit_code == 2
        assert "run it without sudo" in res.output
    assert ex.calls == []


def test_other_keys_are_listed(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    (home / ".ssh" / "id_rsa").write_text(_PRIVATE, encoding="utf-8")
    _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)))
    res = runner.invoke(app, ["github", "status"])
    assert "  – other keys  id_rsa (information only; not used)" in res.output
    assert res.exit_code == 0


def test_unlock_unattended_does_not_prompt(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _key(home)
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, "[]")), keygen_y=_LOCKED)
    res = runner.invoke(app, ["github", "unlock"])
    assert res.exit_code == 1
    assert "run it at a terminal" in res.output
    assert ["ssh-add", str(key)] not in ex.calls


def test_unlock_adds_the_key(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _key(home)
    (home / "run").mkdir()
    (home / "run" / "openssh_agent").touch()
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, "[]")), keygen_y=_LOCKED)
    monkeypatch.setattr(creds_src, "is_interactive", lambda: True)
    res = runner.invoke(app, ["github", "unlock"])
    assert res.exit_code == 0, res.output
    i = ex.calls.index(["ssh-add", str(key)])
    assert ex.interactives[i] is True


def test_unattended_sudo_never_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    # Linger is a sudo step inside the agent set-up: unattended it must fail fast (sudo -n).
    monkeypatch.setenv("DEVBOOST_NONINTERACTIVE", "1")
    ctx = github_cmd._ctx()
    assert isinstance(ctx.ex, NoPromptSudoExecutor) and ctx.no_sudo
    monkeypatch.setattr(creds_src, "is_interactive", lambda: True)
    assert not isinstance(github_cmd._ctx().ex, NoPromptSudoExecutor)



def test_cannot_ask_github_is_not_called_another_account(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    hi = Result(1, stderr="Hi dits-sa! You've successfully authenticated, but GitHub does "
                          "not provide shell access.\n")
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, "[]")), ssh=hi)
    ex.answers[("gh", "auth", "token")] = Result(1, stderr="no oauth token")
    res = runner.invoke(app, ["github", "status"])
    assert "  ✗ on GitHub   cannot ask GitHub: `gh auth token` gave no token" in res.output
    assert "on another GitHub account" not in res.output


def test_gh_missing_is_installed_even_unattended(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    installed: list[str] = []
    monkeypatch.setattr(pkg, "install", lambda ctx, *names: installed.extend(names))
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)))
    ex.present.discard("gh")
    status = runner.invoke(app, ["github", "status"])
    assert "  ✗ gh          not installed: needs you: devboost github" in status.output
    assert installed == []
    setup = runner.invoke(app, ["github"])
    assert installed == ["gh"]  # no terminal needed for the install itself
    assert "  ✗ gh          not installed: needs you: devboost github" in setup.output
    assert not any(ex.interactives)


def test_unreadable_public_key_is_a_row(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    pub = home / ".ssh" / "id_ed25519.pub"
    pub.unlink()
    pub.mkdir()  # reading it fails (IsADirectoryError)
    _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)))
    for argv in (["github", "status"], ["github"]):
        res = runner.invoke(app, argv)
        assert res.exception is None or isinstance(res.exception, SystemExit), argv
        assert "id_ed25519.pub" in res.output


def _encrypted_linux(home: Path, linger: str) -> dict[tuple[str, ...], Result]:
    (home / "run").mkdir(exist_ok=True)
    (home / "run" / "openssh_agent").touch()
    over = _answers(home, keygen_y=_LOCKED)
    over |= {
        ("systemctl", "--user", "show"): Result(0, stdout="loaded\n"),
        ("systemctl", "--user", "cat"): Result(0, stdout="ListenStream=%t/openssh_agent\n"),
        ("loginctl", "show-user"): Result(0, stdout=linger + "\n"),
        ("ssh-add", "-l"): Result(0, stdout=_FP),
    }
    return over


def test_linger_off_is_a_warning_in_setup_and_status(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    monkeypatch.setattr(invoker, "run_user_name", lambda: "dev")
    ex = Scripted(answers=_encrypted_linux(home, "no"))
    _use(monkeypatch, ex, Http(HttpResponse(200, _LISTED)))
    line = "  ! agent       linger off: needs you: sudo loginctl enable-linger dev"
    for argv in (["github"], ["github", "status"]):
        res = runner.invoke(app, argv)
        assert line in res.output, res.output
        assert res.exit_code == 0, res.output  # a warning, not a failure


def test_linger_on_adds_no_row(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    monkeypatch.setattr(invoker, "run_user_name", lambda: "dev")
    ex = Scripted(answers=_encrypted_linux(home, "yes"))
    _use(monkeypatch, ex, Http(HttpResponse(200, _LISTED)))
    assert "linger" not in runner.invoke(app, ["github", "status"]).output



# --- final wave: macOS UseKeychain, gh offline, timeouts ------------------------------

MAC = OsInfo("macos", "macos", "aarch64")
_LAUNCHD = Result(0, stdout="/private/tmp/com.apple.launchd.Ab12/Listeners\n")


def _mac_encrypted(home: Path, monkeypatch: pytest.MonkeyPatch) -> Scripted:
    _key(home)
    ex = Scripted(answers=_answers(home, keygen_y=_LOCKED) | {
        ("launchctl", "getenv", "SSH_AUTH_SOCK"): _LAUNCHD,
        ("ssh-add", "-l"): Result(0, stdout=_FP),
    })
    ex.present |= {"gh", "ssh", "ssh-keygen"}
    monkeypatch.setattr(github_cmd, "_ctx", lambda: Ctx(os=MAC, ex=ex))
    monkeypatch.setattr(github, "urllib_http", Http(HttpResponse(200, _LISTED)))
    return ex


def test_existing_mac_gets_use_keychain_once(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from devboost.modules import ssh_setup

    _mac_encrypted(home, monkeypatch)
    cfg = home / ".ssh" / "config"
    cfg.write_text(ssh_setup._ensure_block("", mac=False), encoding="utf-8")  # the old block
    warn = "  ! agent       UseKeychain not in ~/.ssh/config: needs you: devboost github"
    before = runner.invoke(app, ["github", "status"])
    assert warn in before.output
    assert "UseKeychain" not in cfg.read_text(encoding="utf-8")  # status writes nothing
    for _ in range(2):
        res = runner.invoke(app, ["github"])
        assert res.exit_code == 0, res.output
        assert warn not in res.output
    assert cfg.read_text(encoding="utf-8").count("  UseKeychain yes\n") == 1
    assert warn not in runner.invoke(app, ["github", "status"]).output


def test_setup_writes_the_managed_block_on_linux_too(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)))
    runner.invoke(app, ["github"])
    cfg = (home / ".ssh" / "config").read_text(encoding="utf-8")
    assert "IdentityFile ~/.ssh/id_ed25519" in cfg and "UseKeychain" not in cfg


_TIMEOUT_STATUS = Result(1, stdout="""github.com
  X Timeout trying to log in to github.com account adams100111 (keyring)
  - Active account: true
""")


def test_offline_gh_is_a_warning_and_never_logs_in(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key(home)
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)), status=_TIMEOUT_STATUS)
    monkeypatch.setattr(creds_src, "is_interactive", lambda: True)
    for argv in (["github"], ["github", "status"]):
        res = runner.invoke(app, argv)
        assert "  ! gh          could not reach GitHub (signed in as adams100111)" in res.output
    assert not any(c[:3] in (["gh", "auth", "login"], ["gh", "auth", "refresh"])
                   for c in ex.calls)


def test_gh_token_has_a_timeout(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _key(home)
    ex = _scripted(home, monkeypatch, Http(HttpResponse(200, _LISTED)))
    seen: list[object] = []
    real = ex.run

    def run(argv: list[str], **kw: object) -> Result:
        if argv[:3] == ["gh", "auth", "token"]:
            seen.append(kw.get("timeout"))
        return real(argv, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(ex, "run", run)
    runner.invoke(app, ["github", "status"])
    assert seen == [30.0]
