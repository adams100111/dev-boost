"""`runnerhost.gitkey`: the runner account's own SSH key for git.

The account is hostile after its first job, so its key file is read by a process that has
become the account, and what comes back is checked by root as raw bytes before any of it
is returned. The end-to-end tests fork for real with a drop that changes no privilege
(the tests are not root), so the bytes go through the real relay."""

from __future__ import annotations

import base64
import os
import pwd
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from devboost.accounts import isolated as iso
from devboost.accounts.isolated import Account
from devboost.core import log
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.runnerhost import Step, gitkey

pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded.*fork:DeprecationWarning")

FEDORA = OsInfo("fedora", "fedora", "x86_64")
DEBIAN = OsInfo("ubuntu", "debian", "arm64")
ARCH = OsInfo("arch", "arch", "x86_64")

#: A well-formed ed25519 public key blob (the key bytes themselves are arbitrary).
BLOB = base64.b64encode(
    b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
).decode()
GOOD = f"ssh-ed25519 {BLOB} runner@runner"


# --- the rule root applies to the bytes -------------------------------------------------


@pytest.mark.parametrize("raw", [
    f"{GOOD}\n".encode(),
    GOOD.encode(),  # no final newline
    f"ssh-ed25519 {BLOB}\n".encode(),  # no comment
    f"ssh-ed25519 {BLOB} {'c' * 64}\n".encode(),  # the longest comment
])
def test_a_well_formed_key_is_returned_without_its_newline(raw: bytes) -> None:
    assert gitkey.parse(raw) == raw.decode().rstrip("\n")


@pytest.mark.parametrize("raw", [
    b"",
    b"\n",
    f"{GOOD}\n{GOOD}\n".encode(),  # two lines
    f"{GOOD}\n\n".encode(),
    f"{GOOD}\r\n".encode(),
    f"ssh-ed25519 {BLOB} a\x1b[31mb\n".encode(),  # terminal escape in the comment
    f"ssh-ed25519 {BLOB} a\tb\n".encode(),
    f"ssh-ed25519 {BLOB} caf\xc3\xa9\n".encode("latin-1"),  # not ASCII
    f"ssh-ed25519 {BLOB} {'c' * 65}\n".encode(),  # comment too long
    f"ssh-ed25519 {BLOB} \n".encode(),  # an empty comment field
    f"ssh-ed25519  {BLOB}\n".encode(),  # two spaces
    f"ssh-ed25519\t{BLOB}\n".encode(),
    f" {GOOD}\n".encode(),
    f"ssh-ed25519 {'A' * 129}\n".encode(),  # oversized field
    f"ssh-ed25519 {'A' * 128}\n".encode(),  # the right size class, not an ed25519 key
    f"ssh-ed25519 {BLOB[:-4]}\n".encode(),  # a short blob
    f"ssh-ed25519 {BLOB}!\n".encode(),
    f"ssh-rsa {BLOB} runner@runner\n".encode(),  # wrong type
    f"sk-ssh-ed25519@openssh.com {BLOB}\n".encode(),
    b"ssh-ed25519 "
    + base64.b64encode(b"\x00\x00\x00\x07ssh-rsa" + bytes(40))
    + b"\n",  # another key type under the ed25519 name
    b"ssh-ed25519\n",
])
def test_anything_else_is_rejected(raw: bytes) -> None:
    assert gitkey.parse(raw) == ""


# --- end to end, through a real fork and the real relay ---------------------------------


def _soft_drop(acct: Account, env: dict[str, str]) -> None:
    os.environ.clear()
    os.environ.update(env)
    os.chdir(acct.home)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "acct-home"
    h.mkdir()
    if h.stat().st_uid == 0:
        pytest.skip("run as root: lookup() refuses a uid-0 account")
    pw = SimpleNamespace(
        pw_name="runner", pw_uid=h.stat().st_uid, pw_gid=4343, pw_dir=str(h), pw_shell="/bin/sh"
    )
    monkeypatch.setattr(pwd, "getpwnam", lambda name: pw)
    monkeypatch.setattr(iso, "become_account", _soft_drop)
    monkeypatch.setattr(iso, "_single_threaded", lambda: True)
    monkeypatch.setattr(iso, "chain_problem", lambda path, **fs: None)  # tmp_path is not root's
    monkeypatch.setattr(iso, "slice_scope", lambda ex, acct: None)  # has its own tests
    return h


@pytest.fixture
def said(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every line the code under test logs, at any level."""
    lines: list[str] = []
    for level in ("info", "warn", "error", "ok"):
        if hasattr(log, level):
            monkeypatch.setattr(log, level, lines.append)
    return lines


def _stub_keygen(bindir: Path, pub: bytes = f"{GOOD}\n".encode(), status: int = 0) -> Path:
    """A stand-in `ssh-keygen` in *bindir*: records its arguments, one per line, writes
    the key pair named by `-f`, and prints noise a real one would."""
    bindir.mkdir(exist_ok=True)
    (bindir / "pub").write_bytes(pub)
    tool = bindir / "ssh-keygen"
    tool.write_text(
        "#!/bin/sh\n"
        f'here="{bindir}"\n'
        'printf "%s\\n" "$@" > "$here/argv"\n'
        'echo "Generating public/private ed25519 key pair."\n'
        'echo "randomart" >&2\n'
        f"[ {status} -eq 0 ] || exit {status}\n"
        'while [ "$#" -gt 0 ]; do [ "$1" = "-f" ] && f="$2"; shift; done\n'
        'echo PRIVATE > "$f"\n'
        'cat "$here/pub" > "$f.pub"\n',
        encoding="utf-8",
    )
    tool.chmod(0o755)
    return tool


def _ensure(
    bindir: Path, *, ex: FakeExecutor | None = None, os_info: OsInfo = FEDORA,
    dry_run: bool = False,
) -> tuple[Step, str]:
    ctx = Ctx(os=os_info, ex=ex or FakeExecutor(), dry_run=dry_run)
    return gitkey.ensure(ctx, "runner", search=(str(bindir),))


def test_creates_the_key_when_absent(home: Path, tmp_path: Path, said: list[str]) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)

    step, key = _ensure(bindir)

    assert (step.name, step.state) == ("git-key", "installed")
    assert key == GOOD
    private = home / ".ssh" / "id_ed25519"
    assert (bindir / "argv").read_text().splitlines() == [
        "-q", "-t", "ed25519", "-N", "", "-C", "runner@runner", "-f", str(private),
    ]
    assert stat.S_IMODE((home / ".ssh").stat().st_mode) == 0o700
    # ssh-keygen's own words never reach root's terminal, nor does the key by itself.
    assert not any("Generating" in line or "randomart" in line for line in said)


def test_keeps_an_existing_key(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    (home / ".ssh").mkdir(mode=0o700)
    (home / ".ssh" / "id_ed25519").write_text("MINE")
    (home / ".ssh" / "id_ed25519.pub").write_text(f"ssh-ed25519 {BLOB} mine\n")

    step, key = _ensure(bindir)

    assert step.state == "ready"
    assert key == f"ssh-ed25519 {BLOB} mine"
    assert not (bindir / "argv").exists()  # ssh-keygen did not run
    assert (home / ".ssh" / "id_ed25519").read_text() == "MINE"


def test_a_second_run_changes_nothing(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    first = _ensure(bindir)
    (bindir / "argv").unlink()

    step, key = _ensure(bindir)

    assert (step.state, key) == ("ready", first[1])
    assert not (bindir / "argv").exists()


def _plant(home: Path, pub: bytes) -> None:
    (home / ".ssh").mkdir(mode=0o700)
    (home / ".ssh" / "id_ed25519").write_text("MINE")
    (home / ".ssh" / "id_ed25519.pub").write_bytes(pub)


@pytest.mark.parametrize("pub", [
    f"ssh-ed25519 {BLOB} a\x1b[31mEVIL\x1b[0m\n".encode(),  # escape bytes
    f"{GOOD}\nssh-ed25519 {BLOB} EVIL\n".encode(),  # more than one line
    f"ssh-ed25519 {BLOB} {'EVIL' * 400}\n".encode(),  # oversized
    f"ssh-rsa {BLOB} EVIL\n".encode(),  # wrong type
    b"EVIL\x00\xff\x1b]0;title\x07\n",
    b"",
])
def test_a_planted_public_key_is_rejected_and_not_echoed(
    home: Path, tmp_path: Path, said: list[str], capfd: pytest.CaptureFixture[str],
    pub: bytes,
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    _plant(home, pub)

    step, key = _ensure(bindir)

    assert (step.state, key) == ("needed", "")
    assert step.fix
    out = capfd.readouterr()
    shown = "\n".join([*said, step.detail, step.fix, out.out, out.err])
    assert "EVIL" not in shown
    assert "\x1b" not in shown
    assert pub.hex() not in shown or not pub
    assert not (bindir / "argv").exists()  # the private key is there: no keygen


def test_a_public_key_that_is_a_link_is_not_followed(
    home: Path, tmp_path: Path, said: list[str]
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text(f"{GOOD}\n")  # even a well-formed target is not taken
    (home / ".ssh").mkdir(mode=0o700)
    (home / ".ssh" / "id_ed25519").write_text("MINE")
    (home / ".ssh" / "id_ed25519.pub").symlink_to(elsewhere)

    step, key = _ensure(bindir)

    assert (step.state, key) == ("needed", "")


def test_a_public_key_that_is_a_fifo_does_not_hang(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    (home / ".ssh").mkdir(mode=0o700)
    (home / ".ssh" / "id_ed25519").write_text("MINE")
    os.mkfifo(home / ".ssh" / "id_ed25519.pub")

    step, key = _ensure(bindir)

    assert (step.state, key) == ("needed", "")


def test_a_failing_keygen_is_reported(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir, status=3)

    step, key = _ensure(bindir)

    assert (step.state, key) == ("needed", "")
    assert not (home / ".ssh" / "id_ed25519").exists()


def test_dry_run_runs_nothing(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **kw: object) -> int:
        raise AssertionError("a dry run started a process as the account")

    monkeypatch.setattr(iso, "run_as_account", boom)
    ex = FakeExecutor()

    step, key = _ensure(tmp_path / "no-keygen-here", ex=ex, dry_run=True)

    assert (step.name, step.state, key) == ("git-key", "would-install", "")
    assert ex.calls == []
    assert not (home / ".ssh").exists()


class _Installing(FakeExecutor):
    """A package manager that really puts `ssh-keygen` in place when asked to install."""

    def __init__(self, on_install: Callable[[], object]) -> None:
        super().__init__()
        self._on_install = on_install

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        res = super().run(argv, **kw)
        if "install" in argv or "-S" in argv:
            self._on_install()
        return res


@pytest.mark.parametrize(("os_info", "command"), [
    (FEDORA, ["dnf", "install", "-y", "openssh-clients"]),
    (DEBIAN, ["apt-get", "install", "-y", "openssh-client"]),
    (ARCH, ["pacman", "-S", "--needed", "--noconfirm", "openssh"]),
])
def test_installs_the_openssh_client_when_keygen_is_missing(
    home: Path, tmp_path: Path, os_info: OsInfo, command: list[str]
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ex = _Installing(lambda: _stub_keygen(bindir))

    step, key = _ensure(bindir, ex=ex, os_info=os_info)

    assert command in ex.calls  # root's own command: no `sudo` in front
    assert (step.state, key) == ("installed", GOOD)


def test_keygen_present_installs_no_package(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    ex = FakeExecutor()

    _ensure(bindir, ex=ex)

    assert ex.calls == []


def test_keygen_still_missing_after_the_install_is_reported(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        iso, "run_as_account",
        lambda *a, **kw: pytest.fail("ran as the account without ssh-keygen"),
    )
    ex = FakeExecutor(scripts={"dnf": Result(1)})

    step, key = _ensure(tmp_path / "empty", ex=ex)

    assert (step.state, key) == ("needed", "")
    assert step.fix == "sudo dnf install -y openssh-clients"


def test_its_scope_has_a_name_of_its_own(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bootstrap's scope of the same process and account may still exist."""
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    seen: list[iso.SliceScope] = []

    def fake(acct: Account, work: object, **kw: object) -> int:
        scope = kw["scope"]
        assert isinstance(scope, iso.SliceScope)
        seen.append(scope)
        return 12

    monkeypatch.setattr(iso, "slice_scope", lambda ex, acct: iso.SliceScope(ex, acct))
    monkeypatch.setattr(iso, "run_as_account", fake)

    _ensure(bindir)

    uid = home.stat().st_uid
    assert seen[0].unit == f"devboost-gitkey-{uid}-{os.getpid()}.scope"
    assert seen[0].unit != iso.SliceScope(FakeExecutor(), iso.lookup("runner")).unit
    assert seen[0].slice == f"user-{uid}.slice"


def test_an_account_that_does_not_exist_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_such(name: str) -> object:
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", no_such)
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)

    step, key = _ensure(bindir)

    assert (step.state, key) == ("needed", "")


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="no ssh-keygen here")
def test_a_real_ssh_keygen_key_passes_the_rule(home: Path) -> None:
    real = shutil.which("ssh-keygen")
    assert real is not None
    ctx = Ctx(os=FEDORA, ex=FakeExecutor())

    step, key = gitkey.ensure(ctx, "runner", search=(os.path.dirname(real),))

    assert step.state == "installed"
    assert key.startswith("ssh-ed25519 ") and key.endswith(" runner@runner")
    assert stat.S_IMODE((home / ".ssh" / "id_ed25519").stat().st_mode) == 0o600
