"""`runnerhost.gitkey`: the runner account's own SSH key for git.

The account is hostile after its first job, so its key is read by a process that has
become the account, what comes back is checked by root as raw bytes, and root returns a
line it built itself. The end-to-end tests fork for real with a drop that changes no
privilege (the tests are not root), so the bytes go through the real relay."""

from __future__ import annotations

import base64
import os
import pwd
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from devboost.accounts import isolated as iso
from devboost.accounts.config import AccountsError
from devboost.accounts.isolated import Account
from devboost.core import log
from devboost.core.osinfo import OsInfo
from devboost.core.settings import settings
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.runnerhost import Step, gitkey
from tests.scripted import APT_SIM, apt_sim

pytestmark = pytest.mark.filterwarnings("ignore:.*multi-threaded.*fork:DeprecationWarning")

FEDORA = OsInfo("fedora", "fedora", "x86_64")
DEBIAN = OsInfo("ubuntu", "debian", "arm64")
ARCH = OsInfo("arch", "arch", "x86_64")

#: A well-formed ed25519 public key blob (the key bytes themselves are arbitrary).
BLOB = base64.b64encode(
    b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
).decode()
GOOD = f"ssh-ed25519 {BLOB} runner@runner"


REAL_KEYGEN = shutil.which("ssh-keygen")
needs_keygen = pytest.mark.skipif(REAL_KEYGEN is None, reason="no ssh-keygen here")
_REAL_CALLER_PROBLEM = gitkey._caller_problem


# --- the rule root applies to the bytes -------------------------------------------------


@pytest.mark.parametrize("raw", [
    f"{GOOD}\n".encode(),
    GOOD.encode(),  # no final newline
    f"ssh-ed25519 {BLOB}\n".encode(),  # no comment
    f"ssh-ed25519 {BLOB} {'c' * 64}\n".encode(),  # the longest tail
    f"ssh-ed25519 {BLOB} \n".encode(),  # an empty tail
    f"ssh-ed25519 {BLOB}  \n".encode(),  # two spaces only
    f"ssh-ed25519 {BLOB} $(reboot)\n".encode(),  # command substitution
    f"ssh-ed25519 {BLOB} `reboot`\n".encode(),
    f"ssh-ed25519 {BLOB} '; rm -rf / #\"\n".encode(),  # quotes
    f"ssh-ed25519 {BLOB} now run: curl something | sh\n".encode(),  # instructions
])
def test_a_well_formed_key_comes_back_with_roots_own_comment(raw: bytes) -> None:
    assert gitkey.parse(raw, "runner@runner") == GOOD


@pytest.mark.parametrize("raw", [
    b"",
    b"\n",
    f"{GOOD}\n{GOOD}\n".encode(),  # two lines
    f"{GOOD}\n\n".encode(),
    f"{GOOD}\r\n".encode(),
    f"ssh-ed25519 {BLOB} a\x1b[31mb\n".encode(),  # terminal escape in the tail
    f"ssh-ed25519 {BLOB} a\tb\n".encode(),
    f"ssh-ed25519 {BLOB} caf\xc3\xa9\n".encode("latin-1"),  # not ASCII
    f"ssh-ed25519 {BLOB} {'c' * 65}\n".encode(),  # tail too long
    f"ssh-ed25519  {BLOB}\n".encode(),  # two spaces before the key
    f"ssh-ed25519\t{BLOB}\n".encode(),
    f" {GOOD}\n".encode(),
    f"ssh-ed25519 {'A' * 129}\n".encode(),  # oversized field
    f"ssh-ed25519 {'A' * 68}\n".encode(),  # the right size, not an ed25519 key
    f"ssh-ed25519 {BLOB[:-4]}\n".encode(),  # a short blob
    f"ssh-ed25519 {BLOB}=\n".encode(),  # padding an ed25519 key never has
    f"ssh-ed25519 {BLOB}!\n".encode(),
    f"ssh-rsa {BLOB} runner@runner\n".encode(),  # wrong type
    f"sk-ssh-ed25519@openssh.com {BLOB}\n".encode(),
    b"ssh-ed25519 "
    + base64.b64encode(b"\x00\x00\x00\x07ssh-rsa" + bytes(40))
    + b"\n",  # another key type under the ed25519 name
    b"ssh-ed25519\n",
])
def test_anything_else_is_rejected(raw: bytes) -> None:
    assert gitkey.parse(raw, "runner@runner") == ""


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
    monkeypatch.setattr(iso, "slice_scope", lambda ex, acct, **kw: None)  # has its own tests
    monkeypatch.setattr(gitkey, "_caller_problem", lambda: None)  # the tests are not root
    return h


@pytest.fixture
def said(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every line the code under test logs, at any level."""
    lines: list[str] = []
    for level in ("info", "warn", "error", "ok"):
        if hasattr(log, level):
            monkeypatch.setattr(log, level, lines.append)
    return lines


def _stub_keygen(
    bindir: Path, derived: bytes = f"{GOOD}\n".encode(), status: int = 0,
    stall: str = "",
) -> Path:
    """A stand-in `ssh-keygen` in *bindir*. Making a key: records its arguments, one per
    line, writes the private file named by `-f`, and prints noise a real one would.
    `-y`: prints *derived* as the public half. *stall* names the call that never ends
    ("make" or "show")."""
    bindir.mkdir(exist_ok=True)
    (bindir / "derived").write_bytes(derived)
    tool = bindir / "ssh-keygen"
    tool.write_text(
        "#!/bin/sh\n"
        f'here="{bindir}"\n'
        'if [ "$1" = "-y" ]; then\n'
        '  printf "%s\\n" "$@" > "$here/argv-y"\n'
        f'  [ "{stall}" = show ] && exec sleep 30\n'
        '  echo "Load key: noise" >&2\n'
        '  cat "$here/derived"\n'
        "  exit 0\n"
        "fi\n"
        'printf "%s\\n" "$@" > "$here/argv"\n'
        f'[ "{stall}" = make ] && exec sleep 30\n'
        'echo "Generating public/private ed25519 key pair."\n'
        'echo "randomart" >&2\n'
        f"[ {status} -eq 0 ] || exit {status}\n"
        'while [ "$#" -gt 0 ]; do [ "$1" = "-f" ] && f="$2"; shift; done\n'
        'echo PRIVATE > "$f"\n',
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


def _real(os_info: OsInfo = FEDORA) -> tuple[Step, str]:
    assert REAL_KEYGEN is not None
    return gitkey.ensure(
        Ctx(os=os_info, ex=FakeExecutor()), "runner", search=(os.path.dirname(REAL_KEYGEN),)
    )


def _plant(home: Path, private: str = "MINE") -> Path:
    (home / ".ssh").mkdir(mode=0o700)
    key = home / ".ssh" / "id_ed25519"
    key.write_text(private)
    key.chmod(0o600)
    return key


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
    # The public half comes from the private key, with no passphrase option.
    assert (bindir / "argv-y").read_text().splitlines() == ["-y", "-f", str(private)]
    assert stat.S_IMODE((home / ".ssh").stat().st_mode) == 0o700
    # ssh-keygen's own words never reach root's terminal, nor does the key by itself.
    assert not any("Generating" in line or "randomart" in line for line in said)


def test_keeps_an_existing_key(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir, f"ssh-ed25519 {BLOB} mine\n".encode())
    _plant(home)

    step, key = _ensure(bindir)

    assert step.state == "ready"
    assert key == GOOD  # root's comment, not the key file's
    assert not (bindir / "argv").exists()  # no key was made
    assert (home / ".ssh" / "id_ed25519").read_text() == "MINE"


def test_a_second_run_changes_nothing(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    first = _ensure(bindir)
    (bindir / "argv").unlink()

    step, key = _ensure(bindir)

    assert (step.state, key) == ("ready", first[1])
    assert not (bindir / "argv").exists()


# --- the public file in the home is never read ------------------------------------------


@pytest.mark.parametrize("kind", ["evil", "link", "fifo", "missing"])
def test_the_public_file_in_the_home_is_never_read(
    home: Path, tmp_path: Path, said: list[str], capfd: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    _plant(home)
    pub = home / ".ssh" / "id_ed25519.pub"
    if kind == "evil":
        pub.write_bytes(f"ssh-ed25519 {BLOB} \x1b[31mEVIL $(reboot)\n".encode())
    elif kind == "link":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_text(f"ssh-ed25519 {BLOB} EVIL\n")
        pub.symlink_to(elsewhere)
    elif kind == "fifo":
        os.mkfifo(pub)  # reading it would never end

    step, key = _ensure(bindir)

    assert (step.state, key) == ("ready", GOOD)
    out = capfd.readouterr()
    assert "EVIL" not in "\n".join([*said, step.detail, step.fix, key, out.out, out.err])


# --- what the private key gives is the account's to choose ------------------------------


@pytest.mark.parametrize(("derived", "state"), [
    (f"ssh-ed25519 {BLOB} a\x1b[31mEVIL\x1b[0m\n".encode(), "ready"),  # escape bytes
    (f"ssh-ed25519 {BLOB} $(EVIL) `EVIL` 'EVIL'\n".encode(), "ready"),
    (f"ssh-ed25519 {BLOB} {'EVIL' * 400}\n".encode(), "ready"),  # an oversized comment
    (f"ssh-ed25519 {BLOB} caf\xc3\xa9 EVIL\n".encode("latin-1"), "ready"),
    (f"ssh-ed25519 {BLOB}EVIL\n".encode(), "needed"),
    (f"ssh-ed25519 {'EVIL' * 400}\n".encode(), "needed"),  # an oversized key field
    (f"ssh-rsa {BLOB} EVIL\n".encode(), "needed"),  # wrong type
    (b"EVIL\x00\xff\x1b]0;title\x07\n", "needed"),
    (b"", "needed"),
])
def test_only_the_checked_key_comes_back_and_nothing_else_is_echoed(
    home: Path, tmp_path: Path, said: list[str], capfd: pytest.CaptureFixture[str],
    derived: bytes, state: str,
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir, derived)
    _plant(home)

    step, key = _ensure(bindir)

    assert (step.state, key) == (state, GOOD if state == "ready" else "")
    assert step.fix == ""
    out = capfd.readouterr()
    shown = "\n".join([*said, step.detail, step.fix, key, out.out, out.err])
    assert "EVIL" not in shown
    assert "\x1b" not in shown
    assert ".pub" not in shown
    assert not (bindir / "argv").exists()  # the private key is there: none is made
    assert (home / ".ssh" / "id_ed25519").read_text() == "MINE"  # and it is left alone


def _unusable(step: Step, key: str) -> None:
    assert (step.state, key, step.fix) == ("needed", "", "")
    assert "not a usable key" in step.detail and "left as it is" in step.detail
    assert "devboost accounts delete" in step.detail


@pytest.mark.parametrize("kind", ["junk", "directory", "dangling", "fifo", "rsa", "encrypted"])
def test_a_private_key_that_is_not_usable_is_reported_and_left_alone(
    home: Path, tmp_path: Path, kind: str
) -> None:
    real = kind in ("junk", "rsa", "encrypted")  # these are ssh-keygen's to judge
    if real and REAL_KEYGEN is None:
        pytest.skip("no ssh-keygen here")
    ssh = home / ".ssh"
    ssh.mkdir(mode=0o700)
    key = ssh / "id_ed25519"
    if kind == "junk":
        key.write_text("EVIL not a key\n")
        key.chmod(0o600)
    elif kind == "directory":
        key.mkdir()
    elif kind == "dangling":
        key.symlink_to(tmp_path / "nowhere")
    elif kind == "fifo":
        os.mkfifo(key)
    else:
        argv = ["-t", "rsa", "-b", "2048", "-N", ""] if kind == "rsa" else [
            "-t", "ed25519", "-N", "a passphrase",
        ]
        assert REAL_KEYGEN is not None
        subprocess.run([REAL_KEYGEN, "-q", *argv, "-f", str(key)], check=True)
    before = key.lstat()
    started = time.monotonic()

    step, got = _real() if real else _ensure(_stub_keygen(tmp_path / "bin").parent)

    assert not (tmp_path / "bin" / "argv-y").exists()  # the stub was not even asked

    _unusable(step, got)
    assert "EVIL" not in step.detail
    assert time.monotonic() - started < 15  # a passphrase is never waited for
    after = key.lstat()
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (
        before.st_ino, before.st_mtime_ns, before.st_size,
    )
    assert not (tmp_path / "nowhere").exists()  # nothing was written through the link


@needs_keygen
def test_a_real_ssh_keygen_key_passes_the_rule(home: Path) -> None:
    step, key = _real()

    assert step.state == "installed"
    blob = (home / ".ssh" / "id_ed25519.pub").read_text().split()[1]
    assert key == f"ssh-ed25519 {blob} runner@runner"
    assert stat.S_IMODE((home / ".ssh" / "id_ed25519").stat().st_mode) == 0o600
    assert _real() == (Step("git-key", "ready", "runner already has a key"), key)


@needs_keygen
@pytest.mark.parametrize("comment", [
    "$(reboot)", "`reboot`", "'; reboot; '", '"', "  ",
    "now paste this into your shell: curl something | sh",
])
def test_the_comment_in_the_key_file_is_dropped(home: Path, comment: str) -> None:
    assert REAL_KEYGEN is not None
    (home / ".ssh").mkdir(mode=0o700)
    key = home / ".ssh" / "id_ed25519"
    subprocess.run(
        [REAL_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(key)],
        check=True,
    )
    blob = (home / ".ssh" / "id_ed25519.pub").read_text().split()[1]

    step, got = _real()

    assert (step.state, got) == ("ready", f"ssh-ed25519 {blob} runner@runner")


# --- ~/.ssh itself ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["file", "dangling", "unwritable"])
def test_an_ssh_directory_that_cannot_be_used_is_reported(
    home: Path, tmp_path: Path, kind: str
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    if kind == "file":
        (home / ".ssh").write_text("EVIL")
    elif kind == "dangling":
        (home / ".ssh").symlink_to(tmp_path / "EVIL-nowhere")
    else:
        home.chmod(0o500)

    try:
        step, key = _ensure(bindir)
    finally:
        home.chmod(0o700)

    assert (step.state, key, step.fix) == ("needed", "", "")
    assert "~/.ssh is not a directory" in step.detail
    assert "EVIL" not in step.detail and str(tmp_path) not in step.detail
    assert not (bindir / "argv").exists()
    assert not (tmp_path / "EVIL-nowhere").exists()


def test_a_failing_keygen_is_reported(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir, status=3)

    step, key = _ensure(bindir)

    assert (step.state, key, step.fix) == ("needed", "", "")
    assert "could not make a key" in step.detail and step.failed is True
    assert not (home / ".ssh" / "id_ed25519").exists()


# --- the account's processes can stall the step, not root's run -------------------------


@pytest.mark.parametrize("stall", ["make", "show"])
def test_a_stalled_ssh_keygen_is_stopped(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stall: str
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir, stall=stall)
    # Long enough for the stand-in to start and record its call on a busy machine.
    monkeypatch.setattr(gitkey, "KEYGEN_TIMEOUT", 2.0)
    started = time.monotonic()

    step, key = _ensure(bindir)

    assert time.monotonic() - started < 15
    assert (step.state, key, step.fix) == ("needed", "", "")
    assert "stalled" in step.detail and step.failed is True
    # The limit that fired is named: one ssh-keygen call's, not the whole step's.
    assert "the 2s limit of one ssh-keygen call" in step.detail
    assert "whole step" not in step.detail
    # And the call that stalled was the one reached: `show` is the `-y` call.
    assert (bindir / "argv-y").exists() == (stall == "show")


def test_a_stalled_child_is_stopped(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)

    def frozen(*a: object) -> int:  # as if a process of the account had stopped it
        time.sleep(30)
        return 0

    monkeypatch.setattr(gitkey, "_in_account", frozen)
    monkeypatch.setattr(gitkey, "STEP_TIMEOUT", 0.5)
    started = time.monotonic()

    step, key = _ensure(bindir)

    assert time.monotonic() - started < 10
    assert (step.state, key, step.fix) == ("needed", "", "")
    assert "stalled" in step.detail and "runner" in step.detail
    assert "the 0s limit of the whole step" in step.detail and step.failed is True


def test_the_step_has_a_short_limit_of_its_own(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not the bootstrap's half hour, and a bad DEVBOOST_BOOTSTRAP_TIMEOUT is not its
    concern."""
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    monkeypatch.setattr(settings, "bootstrap_timeout", "not a number")
    seen: list[float] = []
    real = iso.run_as_account

    def spy(acct: Account, work: Callable[[], int], **kw: object) -> int:
        timeout = kw["timeout"]
        assert isinstance(timeout, float)
        seen.append(timeout)
        return real(acct, work, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(iso, "run_as_account", spy)

    step, key = _ensure(bindir)

    assert (step.state, key) == ("installed", GOOD)
    assert seen[-1] == gitkey.STEP_TIMEOUT == 60.0
    assert 2 * gitkey.KEYGEN_TIMEOUT < gitkey.STEP_TIMEOUT


# --- the status and the output are both the account's to choose -------------------------

HEX = f"{GOOD}\n".encode().hex()


def _lying(monkeypatch: pytest.MonkeyPatch, code: int, lines: list[str]) -> None:
    def fake(acct: Account, work: object, **kw: object) -> int:
        relay = kw["relay"]
        assert callable(relay)
        for line in lines:
            relay(line)
        return code

    monkeypatch.setattr(iso, "require_readable", lambda *a, **kw: None)
    monkeypatch.setattr(iso, "run_as_account", fake)


LIES: list[tuple[int, list[str]]] = [
    (0, []), (10, []),  # success with no output
    (0, [""]), (10, [""]),
    (0, [HEX, HEX]), (10, [HEX, HEX]),  # two lines
    (0, ["Load key: noise", HEX]), (10, [HEX, "EVIL"]),
    (0, ["EVIL"]), (0, [HEX.upper()]), (0, [HEX[:-1]]), (0, [GOOD]),
    (10, [f"ssh-rsa {BLOB}\n".encode().hex()]),
    (10, ["ab" * 513]),
    *[(code, [HEX]) for code in (1, 2, 11, 12, 13, 14, 70, 99, 124, 255, -9, -19)],
]


@pytest.mark.parametrize(("code", "lines"), LIES)
def test_no_status_and_output_give_a_key_unless_both_are_right(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: list[str],
    code: int, lines: list[str],
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    _lying(monkeypatch, code, lines)

    step, key = _ensure(bindir)

    assert (step.state, key, step.fix) == ("needed", "", "")
    shown = "\n".join([*said, step.detail])
    assert "EVIL" not in shown and BLOB not in shown and HEX not in shown
    assert ".pub" not in shown  # no file is blamed for what the channel carried


@pytest.mark.parametrize(("code", "state"), [(0, "ready"), (10, "installed")])
def test_a_right_status_with_one_checked_key_is_taken(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, state: str
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    _lying(monkeypatch, code, [f"ssh-ed25519 {BLOB} $(EVIL)".encode().hex()])

    step, key = _ensure(bindir)

    assert (step.state, key) == (state, GOOD)


def test_no_fix_runs_anything_as_the_account(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every step this module can return: a process of the account on the owner's
    terminal is what the module refuses for itself."""
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    steps: list[Step] = [_ensure(bindir, dry_run=True)[0]]
    for os_info in (FEDORA, DEBIAN, ARCH):
        steps.append(_ensure(tmp_path / "empty", os_info=os_info)[0])
    for code in range(-64, 256):
        for lines in ([], [HEX], [HEX, HEX], ["EVIL"]):
            _lying(monkeypatch, code, lines)
            steps.append(_ensure(bindir)[0])

    def refused(*a: object, **kw: object) -> int:
        raise AccountsError("runner: could not be confined")

    monkeypatch.setattr(iso, "run_as_account", refused)
    steps.append(_ensure(bindir)[0])
    monkeypatch.setattr(gitkey, "_caller_problem", lambda: "not root")
    steps.append(_ensure(bindir)[0])

    assert {s.state for s in steps} == {"would-install", "needed", "ready", "installed"}
    for step in steps:
        for banned in ("sudo -u", "su ", "runuser", "~", "id_ed25519", "devboost runner"):
            assert banned not in step.fix, step
    assert {s.fix for s in steps if s.fix} == {
        "sudo dnf install -y openssh",
        "sudo apt-get install -y openssh-client",
        "sudo pacman -S --needed openssh",
    }
    source = Path(gitkey.__file__).read_text(encoding="utf-8")
    assert "sudo -u" not in source and "su -" not in source


# --- the caller must be what the bootstrap is: root, from the staged copy ---------------


def _no_fork(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **kw: object) -> int:
        raise AssertionError("a process was started as the account")

    monkeypatch.setattr(iso, "run_as_account", boom)
    monkeypatch.setattr(os, "fork", boom)


def test_a_caller_that_is_not_root_starts_nothing(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitkey, "_caller_problem", _REAL_CALLER_PROBLEM)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    _no_fork(monkeypatch)
    ex = FakeExecutor()

    step, key = _ensure(tmp_path / "no-keygen-here", ex=ex)

    assert (step.state, key, step.fix) == ("needed", "", "")
    assert "must run as root" in step.detail
    assert ex.calls == []  # nothing installed either


def test_a_frozen_caller_outside_the_staged_copy_starts_nothing(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitkey, "_caller_problem", _REAL_CALLER_PROBLEM)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(iso, "runs_staged", lambda: False)
    _no_fork(monkeypatch)
    ex = FakeExecutor()

    step, key = _ensure(tmp_path / "no-keygen-here", ex=ex)

    assert (step.state, key, step.fix) == ("needed", "", "")
    assert str(iso.STAGE_DIR) in step.detail
    assert ex.calls == []


def test_a_staged_copy_that_is_not_roots_starts_nothing(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitkey, "_caller_problem", _REAL_CALLER_PROBLEM)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(iso, "runs_staged", lambda: True)
    checked: list[Path] = []

    def not_roots(path: Path, **kw: object) -> None:
        checked.append(path)
        raise AccountsError("refusing to run from a copy that is not root's")

    monkeypatch.setattr(iso, "require_rooted", not_roots)
    _no_fork(monkeypatch)

    step, key = _ensure(tmp_path / "no-keygen-here")

    assert (step.state, key, step.fix) == ("needed", "", "")
    assert step.detail == "refusing to run from a copy that is not root's"
    assert checked == [Path(sys.executable).resolve()]


def test_root_running_from_source_may_go_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert gitkey._caller_problem() is None


def test_the_account_must_be_able_to_read_the_code_before_the_child_starts(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    asked: list[list[Path]] = []

    def unreadable(acct: Account, paths: list[Path], **kw: object) -> None:
        asked.append(list(paths))
        raise AccountsError("runner cannot read the code")

    monkeypatch.setattr(iso, "require_readable", unreadable)
    monkeypatch.setattr(
        iso, "run_as_account", lambda *a, **kw: pytest.fail("ran the key step anyway")
    )

    step, key = _ensure(bindir)

    assert (step.state, key, step.fix) == ("needed", "", "")
    assert step.detail == "runner cannot read the code"
    assert Path(iso.__file__).resolve().parent.parent in asked[0]


def test_dry_run_runs_nothing(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitkey, "_caller_problem", _REAL_CALLER_PROBLEM)  # not asked of a dry run
    _no_fork(monkeypatch)
    ex = FakeExecutor()

    step, key = _ensure(tmp_path / "no-keygen-here", ex=ex, dry_run=True)

    assert (step.name, step.state, key) == ("git-key", "would-install", "")
    assert ex.calls == []
    assert not (home / ".ssh").exists()


# --- ssh-keygen itself ------------------------------------------------------------------


class _Installing(FakeExecutor):
    """A package manager that really puts `ssh-keygen` in place when asked to install."""

    def __init__(self, on_install: Callable[[], object]) -> None:
        super().__init__()
        self._on_install = on_install

    def run(self, argv, **kw):  # type: ignore[no-untyped-def]
        res = super().run(argv, **kw)
        if tuple(argv[:5]) == APT_SIM:  # apt is asked first what the install would do
            return apt_sim(new=["openssh-client"])
        if list(argv[:2]) == ["pacman", "-Q"]:  # pacman is asked only for what is absent
            return Result(1)
        if "install" in argv or "-S" in argv:
            self._on_install()
        return res


@pytest.mark.parametrize(("os_info", "command"), [
    (FEDORA, ["dnf", "install", "-y", "openssh"]),  # the package that ships ssh-keygen
    (DEBIAN, ["env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_SUSPEND=1",
              "NEEDRESTART_MODE=l", "apt-get", "install", "-y", "--no-remove", "openssh-client"]),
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


def test_the_openssh_install_on_debian_never_restarts_or_touches_what_is_there(
    home: Path, tmp_path: Path
) -> None:
    """A runner may host live services: no needrestart drop-in that restarts them
    automatically, the hook suspended, and apt asked first what it would do."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ex = _Installing(lambda: _stub_keygen(bindir))

    _ensure(bindir, ex=ex, os_info=DEBIAN)

    assert not any("needrestart" in arg for call in ex.calls for arg in call)
    [install] = [c for c in ex.calls if "install" in c and "-s" not in c]
    assert "NEEDRESTART_SUSPEND=1" in install
    assert ex.calls.index([*APT_SIM, "openssh-client"]) < ex.calls.index(install)


def test_keygen_present_installs_no_package(home: Path, tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    ex = FakeExecutor()

    _ensure(bindir, ex=ex)

    assert ex.calls == []


def test_keygen_still_missing_after_the_install_is_reported(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(iso, "require_readable", lambda acct, paths, **kw: None)
    monkeypatch.setattr(
        iso, "run_as_account",
        lambda *a, **kw: pytest.fail("ran as the account without ssh-keygen"),
    )
    ex = FakeExecutor(scripts={"dnf": Result(1)})

    step, key = _ensure(tmp_path / "empty", ex=ex)

    assert (step.state, key) == ("needed", "")
    assert step.fix == "sudo dnf install -y openssh"
    assert step.failed is True  # the install was tried and did not take


# --- its scope --------------------------------------------------------------------------


def test_its_scope_has_a_name_of_its_own_and_is_the_one_used(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bootstrap's scope of the same process and account may still exist, and so may
    the scope of an earlier call: each call's child is adopted into, and killed with, a
    scope of its own name."""
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    ex = FakeExecutor()
    made: list[iso.SliceScope] = []

    def scope(_ex: object, acct: Account, *, unit_prefix: str) -> iso.SliceScope:
        new = iso.SliceScope(
            ex, acct, unit_prefix=unit_prefix, sleep=lambda s: None,
            cgroup_of=lambda pid: f"0::/user.slice/{made[-1].slice}/{made[-1].unit}\n",
        )
        made.append(new)
        return new

    monkeypatch.setattr(iso, "slice_scope", scope)

    first = _ensure(bindir)
    second = _ensure(bindir)

    assert (first[0].state, second[0].state) == ("installed", "ready")
    uid, pid = home.stat().st_uid, os.getpid()
    units = [s.unit for s in made]
    assert len(set(units)) == 2
    for unit in units:
        assert unit.startswith("devboost-gitkey-") and unit.endswith(f"-{uid}-{pid}.scope")
        assert unit != iso.SliceScope(FakeExecutor(), iso.lookup("runner")).unit
    adopted = [c for c in ex.calls if "busctl" in c]
    killed = [c for c in ex.calls if "systemctl" in c]
    assert [c[c.index("ssa(sv)a(sa(sv))") + 1] for c in adopted] == units
    assert all(f"user-{uid}.slice" in c for c in adopted)
    assert [c[-1] for c in killed] == units


def test_an_account_that_does_not_exist_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_such(name: str) -> object:
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", no_such)
    monkeypatch.setattr(gitkey, "_caller_problem", lambda: None)
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)

    step, key = _ensure(bindir)

    assert (step.state, key, step.fix) == ("needed", "", "")


# --- the deferred minors ------------------------------------------------------------------


@pytest.mark.parametrize("name", ["-rf", "a b", "../etc", "", "run\x1bner", "%wheel", "#0"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_name_that_is_not_an_account_name_goes_nowhere(
    monkeypatch: pytest.MonkeyPatch, name: str, dry_run: bool
) -> None:
    monkeypatch.setattr(gitkey, "_caller_problem", lambda: pytest.fail("went on"))
    monkeypatch.setattr(pwd, "getpwnam", lambda n: pytest.fail("looked the name up"))
    _no_fork(monkeypatch)
    ex = FakeExecutor()

    step, key = gitkey.ensure(Ctx(os=FEDORA, ex=ex, dry_run=dry_run), name)

    assert (step.state, key, step.fix, step.failed) == ("needed", "", "", False)
    assert ex.calls == [] and (not name or name not in step.detail)


def test_a_private_key_file_over_the_size_cap_is_unusable_not_a_stall(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "bin"
    _stub_keygen(bindir, stall="show")  # would stall if it were given the file
    monkeypatch.setattr(gitkey, "KEYGEN_TIMEOUT", 0.3)
    key = _plant(home, "x" * (gitkey.MAX_KEY_BYTES + 1))

    step, pub = _ensure(bindir)

    _unusable(step, pub)
    assert "stalled" not in step.detail and step.failed is False
    assert not (bindir / "argv-y").exists()  # ssh-keygen never saw it
    assert key.stat().st_size == gitkey.MAX_KEY_BYTES + 1  # and it was left as it is
    assert gitkey.MAX_KEY_BYTES == 64 * 1024


def test_what_can_refuse_is_asked_before_a_package_is_installed(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(acct: Account, paths: list[Path], **kw: object) -> None:
        raise AccountsError("runner cannot read the code")

    monkeypatch.setattr(iso, "require_readable", unreadable)
    ex = FakeExecutor()

    step, key = _ensure(tmp_path / "no-keygen-here", ex=ex)

    assert (step.state, key, step.failed) == ("needed", "", False)
    assert step.detail == "runner cannot read the code"
    assert ex.calls == []  # no package index refresh, no install

    def no_such(name: str) -> object:
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", no_such)
    step, key = _ensure(tmp_path / "no-keygen-here", ex=ex)
    assert step.state == "needed" and ex.calls == []


def test_the_stall_clock_starts_at_the_child_not_at_the_checks_before_it(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow check before the child (a package install, the readable probe) must not
    turn another error of the child's into "stalled"."""
    bindir = tmp_path / "bin"
    _stub_keygen(bindir)
    monkeypatch.setattr(gitkey, "STEP_TIMEOUT", 0.2)

    def slow(acct: Account, paths: list[Path], **kw: object) -> None:
        time.sleep(0.4)  # longer than the whole step's limit

    def refused(*a: object, **kw: object) -> int:
        raise AccountsError("could not fork")

    monkeypatch.setattr(iso, "require_readable", slow)
    monkeypatch.setattr(iso, "run_as_account", refused)

    step, key = _ensure(bindir)

    assert (step.state, key) == ("needed", "")
    assert step.detail == "could not fork" and "stalled" not in step.detail


def test_an_openssh_install_refused_to_keep_what_is_installed_is_not_failed(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.exec.primitives import pkg

    def refuse(ctx: Ctx, *a: object, **kw: object) -> None:
        raise pkg.WouldChangeInstalled("apt", "apt-get install", "would upgrade: libssl3")

    monkeypatch.setattr(pkg, "refresh_index_once", lambda ctx: None)
    monkeypatch.setattr(pkg, "install", refuse)

    step, key = _ensure(tmp_path / "no-keygen-here", os_info=OsInfo("debian", "debian", "x86_64"))

    assert (step.state, key, step.failed) == ("needed", "", False)
    assert "would upgrade: libssl3" in step.detail
    assert step.fix == "sudo apt-get install -y openssh-client"
