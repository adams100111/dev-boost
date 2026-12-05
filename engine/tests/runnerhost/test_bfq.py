from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.model import Ctx
from devboost.runnerhost.bfq import Roots, _dirs, _udev_setters, ensure
from tests.scripted import Scripted

FEDORA = OsInfo("fedora", "fedora", "x86_64")
OFFERED = "[mq-deadline] none bfq\n"
NO_BFQ = "[mq-deadline] none\n"
ON_BFQ = "mq-deadline none [bfq]\n"
RULES = "etc/udev/rules.d/60-runners-ioscheduler.rules"
MODULES = "etc/modules-load.d/runners-bfq.conf"
UDEV_DIRS = (
    "etc/udev/rules.d",
    "usr/lib/udev/rules.d",
    "run/udev/rules.d",
    "usr/local/lib/udev/rules.d",
    "lib/udev/rules.d",
)
TMPFILES_DIRS = (
    "etc/tmpfiles.d",
    "usr/lib/tmpfiles.d",
    "run/tmpfiles.d",
    "usr/local/lib/tmpfiles.d",
    "lib/tmpfiles.d",
)
FOREIGN = 'ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{queue/scheduler}="mq-deadline"\n'


def rule(disk: str) -> str:
    return f'ACTION=="add|change", KERNEL=="{disk}", ATTR{{queue/scheduler}}="bfq"\n'


@dataclass
class Host(Scripted):
    """Applies the root writes (`tee`) and `modprobe bfq` to the tmp tree, like a real host.

    ``fail``: file names whose `tee` exits 1 and writes nothing. ``drop``: file names whose
    `tee` exits 0 and writes nothing."""

    root: Path = Path()
    modprobe_ok: bool = True
    gains_bfq: bool = True
    fail: tuple[str, ...] = ()
    drop: tuple[str, ...] = ()
    timeouts: dict[str, float | None] = field(default_factory=dict)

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
        res = super().run(argv, sudo=sudo, stdin=stdin, env=env, cwd=cwd, interactive=interactive)
        self.timeouts[argv[0]] = timeout
        if argv[0] == "tee":
            p = Path(argv[1])
            if p.name in self.fail:
                return Result(1, stderr=f"tee: {p}: Read-only file system")
            if p.name in self.drop:
                return res
            if p.name == "scheduler":
                p.write_text(ON_BFQ)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(stdin or "")
        if argv[:2] == ["modprobe", "bfq"]:
            if not self.modprobe_ok:
                return Result(1, stderr="modprobe: FATAL: Module bfq not found")
            if self.gains_bfq:
                for f in (self.root / "sys/block").glob("*/queue/scheduler"):
                    f.write_text(OFFERED)
        return res


def build(
    tmp: Path,
    disks: Mapping[str, str],
    *,
    source: str = "/dev/sda1",
    **kw: object,
) -> tuple[Host, Ctx, Roots]:
    for d, sched in disks.items():
        (tmp / f"sys/block/{d}/queue").mkdir(parents=True)
        (tmp / f"sys/block/{d}/queue/scheduler").write_text(sched)
        (tmp / f"sys/class/block/{d}").mkdir(parents=True)
    for d in (*UDEV_DIRS, *TMPFILES_DIRS, "etc/modules-load.d", "dev", "proc"):
        (tmp / d).mkdir(parents=True, exist_ok=True)
    (tmp / "proc/cmdline").write_text("BOOT_IMAGE=/vmlinuz root=UUID=0b1c ro quiet\n")
    answer = Result(0, stdout=f"{source}\n")
    ex = Host(root=tmp, answers={("findmnt",): answer}, **kw)  # type: ignore[arg-type]
    roots = Roots(
        sys=tmp / "sys",
        etc=tmp / "etc",
        dev=tmp / "dev",
        proc=tmp / "proc",
        run=tmp / "run",
        usr_lib=tmp / "usr/lib",
        usr_local_lib=tmp / "usr/local/lib",
        lib=tmp / "lib",
    )
    return ex, Ctx(os=FEDORA, ex=ex), roots


def partition(tmp: Path, part: str, disk: str) -> None:
    real = tmp / f"sys/devices/pci/{disk}/{part}"
    real.mkdir(parents=True)
    (real / "partition").write_text("1\n")
    (tmp / f"sys/class/block/{part}").symlink_to(real)


def two_disks(tmp: Path, **kw: object) -> tuple[Host, Ctx, Roots]:
    """A volume over sda and sdb, both offering bfq."""
    ex, ctx, roots = build(
        tmp, {"sda": OFFERED, "sdb": OFFERED}, source="/dev/mapper/vg-root", **kw
    )
    (tmp / "sys/class/block/dm-0/slaves/sda").mkdir(parents=True)
    (tmp / "sys/class/block/dm-0/slaves/sdb").mkdir(parents=True)
    (tmp / "dev/dm-0").write_text("")
    (tmp / "dev/mapper").mkdir()
    (tmp / "dev/mapper/vg-root").symlink_to("../dm-0")
    return ex, ctx, roots


def root_calls(ex: Host) -> list[list[str]]:
    return [c for c in ex.calls if c[:1] == ["sudo"]]


def tees(ex: Host) -> list[list[str]]:
    return [c for c in ex.calls if c[:2] == ["sudo", "tee"]]


def unreadable(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    """*paths* refuse the invoking user (a 0600 root file), whoever runs the tests."""
    real = os.open

    def opener(p: os.PathLike[str] | str, *a: int, **k: object) -> int:
        if Path(p) in paths:
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", opener)


def unlistable(monkeypatch: pytest.MonkeyPatch, *dirs: Path) -> None:
    real = Path.iterdir

    def iterdir(self: Path) -> Iterator[Path]:
        if self in dirs:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)


# --- the plain rows -----------------------------------------------------------------


def test_already_bfq_is_ready_and_writes_nothing(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": ON_BFQ})
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert (step.name, step.state) == ("io-scheduler", "ready")
    assert not root_calls(ex)


def test_offered_writes_rule_and_sets_scheduler(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "installed"
    assert (tmp_path / RULES).read_text() == rule("sda")
    assert ["sudo", "tee", str(tmp_path / "sys/block/sda/queue/scheduler")] in ex.calls
    assert not any(c[:3] == ["sudo", "modprobe", "bfq"] for c in ex.calls)


def test_second_run_issues_no_changing_command(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    ensure(ctx, [str(tmp_path)], roots)
    ex.calls.clear()
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "ready"
    assert ex.calls and all(c[0] == "findmnt" for c in ex.calls)


def test_a_path_that_does_not_exist_yet_uses_its_nearest_parent(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    assert ensure(ctx, [str(tmp_path / "srv/runner/work")], roots).state == "installed"
    assert ex.calls[0][-1] == str(tmp_path)


def test_not_offered_then_offered_after_modprobe(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "installed"
    assert ["sudo", "modprobe", "bfq"] in ex.calls
    assert (tmp_path / MODULES).read_text() == "bfq\n"
    assert (tmp_path / RULES).read_text() == rule("sda")


def test_modules_load_file_that_exists_is_left_alone(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    keep = tmp_path / MODULES
    keep.write_text("# the owner's\nbfq\n")
    ensure(ctx, [str(tmp_path)], roots)
    assert keep.read_text() == "# the owner's\nbfq\n"


def test_modprobe_fails_is_needed_with_the_owners_command(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ}, modprobe_ok=False)
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert step.fix == f"sudo modprobe bfq && echo bfq | sudo tee {tmp_path / MODULES}"
    assert not (tmp_path / RULES).exists()
    assert not (tmp_path / MODULES).exists()


def test_modprobe_fix_never_overwrites_an_existing_modules_file(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ}, modprobe_ok=False)
    partition(tmp_path, "sda1", "sda")
    (tmp_path / MODULES).write_text("# the owner's\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert step.fix == "sudo modprobe bfq"
    assert "tee" not in step.fix
    assert str(tmp_path / MODULES) in step.detail


def test_modprobe_ok_but_still_not_offered_is_needed(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ}, gains_bfq=False)
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert not (tmp_path / RULES).exists()


def test_dm_device_over_two_disks_names_both_physical_disks(tmp_path: Path) -> None:
    ex, ctx, roots = two_disks(tmp_path)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "installed"
    assert (tmp_path / RULES).read_text() == rule("sda") + rule("sdb")
    assert "dm-0" not in (tmp_path / RULES).read_text()


def test_luks_on_a_partition_resolves_to_the_whole_disk(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"nvme0n1": OFFERED}, source="/dev/mapper/luks-1")
    partition(tmp_path, "nvme0n1p3", "nvme0n1")
    (tmp_path / "sys/class/block/dm-1/slaves/nvme0n1p3").mkdir(parents=True)
    (tmp_path / "dev/dm-1").write_text("")
    (tmp_path / "dev/mapper").mkdir()
    (tmp_path / "dev/mapper/luks-1").symlink_to("../dm-1")
    ensure(ctx, [str(tmp_path)], roots)
    assert (tmp_path / RULES).read_text() == rule("nvme0n1")


@pytest.mark.parametrize(
    ("part", "disk"), [("nvme0n1p2", "nvme0n1"), ("mmcblk0p1", "mmcblk0"), ("sda1", "sda")]
)
def test_a_partition_resolves_to_its_disk_by_name(tmp_path: Path, part: str, disk: str) -> None:
    ex, ctx, roots = build(tmp_path, {disk: OFFERED}, source=f"/dev/{part}")
    partition(tmp_path, part, disk)
    assert ensure(ctx, [str(tmp_path)], roots).state == "installed"
    assert (tmp_path / RULES).read_text() == rule(disk)
    assert tees(ex)[-1] == ["sudo", "tee", str(tmp_path / f"sys/block/{disk}/queue/scheduler")]


def test_btrfs_names_every_member_device(tmp_path: Path) -> None:
    # findmnt names one member and is asked for no UUID: the members come from sysfs.
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED, "sdb": OFFERED}, source="/dev/sda2")
    partition(tmp_path, "sda2", "sda")
    partition(tmp_path, "sdb1", "sdb")
    dev = tmp_path / "sys/fs/btrfs/0b1c2d3e-aaaa-bbbb-cccc-1234567890ab/devices"
    dev.mkdir(parents=True)
    (dev / "sda2").write_text("")
    (dev / "sdb1").write_text("")
    other = tmp_path / "sys/fs/btrfs/99999999-aaaa-bbbb-cccc-1234567890ab/devices"
    other.mkdir(parents=True)
    (other / "sdc1").write_text("")
    ensure(ctx, [str(tmp_path)], roots)
    assert (tmp_path / RULES).read_text() == rule("sda") + rule("sdb")


def test_findmnt_is_asked_for_one_column_without_the_subvolume(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": ON_BFQ})
    partition(tmp_path, "sda1", "sda")
    ensure(ctx, [str(tmp_path)], roots)
    assert ex.calls == [["findmnt", "-n", "-v", "-o", "SOURCE", "--target", str(tmp_path)]]


# --- C1, I3: only the disks under the given paths ---------------------------------------


@pytest.mark.parametrize(
    "source", ["tmpfs", "overlay", "rpool/home data", "files.example:/export", "/dev/root"]
)
def test_untraced_path_is_needed_and_no_disk_is_touched(tmp_path: Path, source: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED, "nvme0n1": NO_BFQ}, source=source)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(tmp_path) in step.detail and source in step.detail
    assert not (tmp_path / RULES).exists()
    assert not root_calls(ex)
    assert (tmp_path / "sys/block/sda/queue/scheduler").read_text() == OFFERED


def test_findmnt_missing_or_failing_is_needed_and_no_disk_is_touched(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    ex.answers[("findmnt",)] = Result(127, stderr="findmnt: command not found")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "findmnt" in step.detail
    assert not (tmp_path / RULES).exists()
    assert not root_calls(ex)


def test_disk_without_a_scheduler_choice_is_nothing_to_do(tmp_path: Path) -> None:
    # An unrelated disk that offers bfq gets no rule and no sysfs write.
    ex, ctx, roots = build(tmp_path, {"sda": "none\n", "sdb": OFFERED})
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "ready"
    assert "sda" in step.detail and "sdb" not in step.detail
    assert not (tmp_path / RULES).exists()
    assert not root_calls(ex)


def test_one_traced_path_is_set_and_the_untraced_one_is_reported(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED, "sdb": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "data").mkdir()
    ex.answers[("findmnt", "-n", "-v", "-o", "SOURCE", "--target", str(tmp_path / "data"))] = (
        Result(0, stdout="tmpfs\n")
    )
    step = ensure(ctx, [str(tmp_path), str(tmp_path / "data")], roots)
    assert step.state == "needed"
    assert "bfq set on sda" in step.detail and str(tmp_path / "data") in step.detail
    assert (tmp_path / RULES).read_text() == rule("sda")


@pytest.mark.parametrize(
    "dev",
    ["loop0", "zd0", "nbd0", "dm-3", "md0", "sr0", "zram0", "ram0", "drbd0", "bcache0", "nullb0"],
)
def test_a_path_on_something_that_is_not_a_disk_is_needed(tmp_path: Path, dev: str) -> None:
    ex, ctx, roots = build(tmp_path, {dev: OFFERED, "sda": OFFERED}, source=f"/dev/{dev}")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert dev in step.detail
    assert not (tmp_path / RULES).exists()
    assert not root_calls(ex)


def test_control_bytes_in_a_source_are_not_printed(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED}, source="evil\x1b[2J" + "x" * 900)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "\x1b" not in step.detail and "x" * 400 not in step.detail


# --- M3: links in the given path are not followed ----------------------------------------


def test_a_link_in_the_path_is_needed_and_not_followed(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "real").mkdir()
    (tmp_path / "home").symlink_to("real")
    step = ensure(ctx, [str(tmp_path / "home/runner")], roots)
    assert step.state == "needed"
    assert str(tmp_path / "home") in step.detail and "link" in step.detail
    assert not ex.calls


@pytest.mark.parametrize("path", ["srv/runner", "/srv/../etc"])
def test_a_path_that_is_not_plain_and_absolute_is_needed(tmp_path: Path, path: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    assert ensure(ctx, [path], roots).state == "needed"
    assert not ex.calls


# --- C2: our files, unreadable or linked -----------------------------------------------


def test_unreadable_rules_file_is_read_as_root_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / RULES).write_text("# the owner's own\n")
    unreadable(monkeypatch, tmp_path / RULES)
    ex.answers[("head",)] = Result(0, stdout="# the owner's own\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert ["sudo", "head", "-c", str(2**20 + 1), str(tmp_path / RULES)] in ex.calls
    assert ex.timeouts["head"]
    assert not tees(ex)


def test_rules_file_that_root_cannot_read_either_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / RULES).write_text("# the owner's own\n")
    unreadable(monkeypatch, tmp_path / RULES)
    ex.answers[("head",)] = Result(1, stderr="head: Permission denied")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "cannot be read" in step.detail
    assert not tees(ex)


def test_unreadable_rules_file_that_is_ours_is_not_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / RULES).write_text(rule("sda"))
    unreadable(monkeypatch, tmp_path / RULES)
    ex.answers[("head",)] = Result(0, stdout=rule("sda"))
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "installed"
    assert tees(ex) == [["sudo", "tee", str(tmp_path / "sys/block/sda/queue/scheduler")]]


@pytest.mark.parametrize("target", ["owners.rules", "missing.rules", "/dev/null"])
def test_linked_rules_file_is_never_written_through(tmp_path: Path, target: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    owners = tmp_path / "etc/udev/rules.d/owners.rules"
    owners.write_text("")
    (tmp_path / RULES).symlink_to(target)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "link" in step.detail
    assert not tees(ex)
    assert owners.read_text() == ""
    assert not (tmp_path / "etc/udev/rules.d/missing.rules").exists()


@pytest.mark.parametrize("target", ["owners.conf", "missing.conf", "/dev/null"])
def test_linked_modules_file_is_never_written_through(tmp_path: Path, target: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    owners = tmp_path / "etc/modules-load.d/owners.conf"
    owners.write_text("")
    (tmp_path / MODULES).symlink_to(target)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "link" in step.detail
    assert not tees(ex)
    assert owners.read_text() == ""
    assert not (tmp_path / "etc/modules-load.d/missing.conf").exists()


# --- I1: a write that failed is not reported as done ------------------------------------


@pytest.mark.parametrize("how", ["fail", "drop"])
def test_rule_file_write_that_fails_is_needed_and_sets_no_scheduler(
    tmp_path: Path, how: str
) -> None:
    ex, ctx, roots = build(
        tmp_path,
        {"sda": OFFERED},
        fail=(Path(RULES).name,) if how == "fail" else (),
        drop=(Path(RULES).name,) if how == "drop" else (),
    )
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(tmp_path / RULES) in step.detail
    assert tees(ex) == [["sudo", "tee", str(tmp_path / RULES)]]
    assert ("Read-only file system" in step.detail) == (how == "fail")
    assert (tmp_path / "sys/block/sda/queue/scheduler").read_text() == OFFERED


def test_modules_file_write_that_fails_is_reported(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ}, fail=(Path(MODULES).name,))
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(tmp_path / MODULES) in step.detail and "bfq set on sda" in step.detail
    assert f"echo bfq | sudo tee {tmp_path / MODULES}" in step.fix
    assert (tmp_path / RULES).read_text() == rule("sda")


@pytest.mark.parametrize("how", ["fail", "drop"])
def test_scheduler_write_that_fails_after_the_rule_is_needed(tmp_path: Path, how: str) -> None:
    ex, ctx, roots = build(
        tmp_path,
        {"sda": OFFERED},
        fail=("scheduler",) if how == "fail" else (),
        drop=("scheduler",) if how == "drop" else (),
    )
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "sda" in step.detail
    assert step.fix == f"echo bfq | sudo tee {tmp_path / 'sys/block/sda/queue/scheduler'}"
    assert (tmp_path / RULES).read_text() == rule("sda")


# --- I2: whoever else sets the scheduler ------------------------------------------------


@pytest.mark.parametrize("d", UDEV_DIRS)
def test_foreign_rule_in_any_udev_dir_is_needed_and_untouched(tmp_path: Path, d: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    foreign = tmp_path / d / "60-ioschedulers.rules"
    foreign.write_text(FOREIGN)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(foreign) in step.detail
    assert foreign.read_text() == FOREIGN
    assert not (tmp_path / RULES).exists()
    assert not tees(ex)


def test_lib_that_is_a_link_to_usr_lib_is_read_once(tmp_path: Path) -> None:
    (tmp_path / "usr/lib/udev/rules.d").mkdir(parents=True)
    (tmp_path / "lib").symlink_to("usr/lib")
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "usr/lib/udev/rules.d/60-ioschedulers.rules").write_text(FOREIGN)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(tmp_path / "usr/lib/udev") in step.detail
    assert len(_udev_setters(ctx, roots, tmp_path / RULES)) == 1


@pytest.mark.parametrize(
    "text",
    [
        'ACTION=="add", KERNEL=="sd*|nvme*", ATTR{queue/scheduler}="none"\n',
        'ACTION=="add", KERNEL=="nvme*|sd*", ATTR{queue/scheduler}="none"\n',
        'ACTION=="add|change", SUBSYSTEM=="block", ATTR{queue/scheduler}="kyber"\n',
        'ACTION=="add", KERNEL=="sd[a-z]", \\\n  ATTR{queue/scheduler}="none"\n',
        'ACTION=="add", KERNEL=="sd[^b]", ATTR{queue/scheduler}="none"\n',
        'ACTION=="add", KERNEL=="sd[!b]", ATTR{queue/scheduler}="none"\n',
        'ACTION=="add", KERNEL!="nvme*", ATTR{queue/scheduler}="none"\n',
    ],
    ids=["alternation", "alternation-last", "no-kernel", "continuation", "caret", "bang", "not"],
)
def test_rule_that_covers_the_disk_is_foreign(tmp_path: Path, text: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "usr/local/lib/udev/rules.d/61-site.rules").write_text(text)
    assert ensure(ctx, [str(tmp_path)], roots).state == "needed"
    assert not tees(ex)


@pytest.mark.parametrize(
    "text",
    [
        'ACTION=="add", KERNEL=="sdb", ATTR{queue/scheduler}="none"\n'
        'ACTION=="add", KERNEL=="sda", ATTR{queue/rotational}="0"\n',
        'ACTION=="add", KERNEL=="sd[^a]", ATTR{queue/scheduler}="none"\n',
        'ACTION=="add", KERNEL=="nvme*|mmcblk*", ATTR{queue/scheduler}="none"\n',
        '# ACTION=="add", KERNEL=="sda", ATTR{queue/scheduler}="none"\n',
    ],
    ids=["other-disk", "caret", "alternation", "comment"],
)
def test_rule_that_does_not_cover_the_disk_does_not_block(tmp_path: Path, text: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "etc/udev/rules.d/70-other.rules").write_text(text)
    assert ensure(ctx, [str(tmp_path)], roots).state == "installed"


def test_unreadable_foreign_rule_is_read_as_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    foreign = tmp_path / "etc/udev/rules.d/10-private.rules"
    foreign.write_text(FOREIGN)
    unreadable(monkeypatch, foreign)
    ex.answers[("head",)] = Result(0, stdout=FOREIGN)
    assert ensure(ctx, [str(tmp_path)], roots).state == "needed"
    assert not tees(ex)


def test_rule_or_directory_nobody_can_read_counts_as_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i, what in enumerate(("file", "dir")):
        t = tmp_path / str(i)
        t.mkdir()
        ex, ctx, roots = build(t, {"sda": OFFERED})
        partition(t, "sda1", "sda")
        foreign = t / "etc/udev/rules.d/10-private.rules"
        foreign.write_text("")
        if what == "file":
            unreadable(monkeypatch, foreign)
        else:
            unlistable(monkeypatch, foreign.parent)
        ex.answers[("head",)] = Result(1, stderr="head: Permission denied")
        ex.answers[("ls",)] = Result(2, stderr="ls: Permission denied")
        step = ensure(ctx, [str(t)], roots)
        assert step.state == "needed", what
        assert not tees(ex), what


def test_our_rule_file_with_other_content_is_needed_and_untouched(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / RULES).write_text("# the owner's own\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert (tmp_path / RULES).read_text() == "# the owner's own\n"
    assert not tees(ex)


def test_kernel_command_line_elevator_is_foreign(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "proc/cmdline").write_text("root=/dev/sda1 ro elevator=deadline quiet\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "elevator=" in step.detail
    assert not tees(ex)


@pytest.mark.parametrize("d", TMPFILES_DIRS)
def test_tmpfiles_line_that_writes_the_scheduler_is_foreign(tmp_path: Path, d: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    conf = tmp_path / d / "io.conf"
    conf.write_text("# io\nw /sys/block/sd*/queue/scheduler - - - - mq-deadline\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(conf) in step.detail
    assert not tees(ex)


def test_tmpfiles_line_for_another_disk_does_not_block(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "etc/tmpfiles.d/io.conf").write_text(
        "w /sys/block/nvme*/queue/scheduler - - - - none\n"
        "w /sys/block/sda/queue/rotational - - - - 0\n"
        "d /run/sda 0755 root root -\n"
    )
    assert ensure(ctx, [str(tmp_path)], roots).state == "installed"


def tuned(tmp: Path, active: str, profiles: Mapping[str, str], *, unit: bool = True) -> None:
    (tmp / "etc/tuned").mkdir(parents=True, exist_ok=True)
    (tmp / "etc/tuned/active_profile").write_text(active)
    if unit:
        (tmp / "usr/lib/systemd/system").mkdir(parents=True, exist_ok=True)
        (tmp / "usr/lib/systemd/system/tuned.service").write_text("[Unit]\n")
    for where, text in profiles.items():
        (tmp / where).mkdir(parents=True, exist_ok=True)
        (tmp / where / "tuned.conf").write_text(text)


ELEVATOR = "[main]\nsummary=io\n\n[disk]\nelevator=mq-deadline\n"


@pytest.mark.parametrize(
    "profiles",
    [
        {"usr/lib/tuned/io": ELEVATOR},
        {"etc/tuned/io": ELEVATOR},
        {"usr/lib/tuned/profiles/io": ELEVATOR},
        {"etc/tuned/profiles/io": ELEVATOR},
        {"etc/tuned/io": "[main]\ninclude=base\n", "usr/lib/tuned/base": ELEVATOR},
        {"etc/tuned/io": "[main]\n\n[data_disks]\ntype=disk\nelevator = none\n"},
    ],
    ids=["usr-lib", "etc", "usr-lib-profiles", "etc-profiles", "include", "typed-section"],
)
def test_active_tuned_profile_with_an_elevator_is_foreign(
    tmp_path: Path, profiles: Mapping[str, str]
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    tuned(tmp_path, "io\n", profiles)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "tuned" in step.detail
    assert not tees(ex)


def test_second_of_two_active_tuned_profiles_is_read(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    profiles = {"usr/lib/tuned/balanced": "[main]\n", "etc/tuned/io": ELEVATOR}
    tuned(tmp_path, "balanced io\n", profiles)
    assert ensure(ctx, [str(tmp_path)], roots).state == "needed"


def test_tuned_profile_name_that_is_a_path_is_foreign_and_not_opened(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    tuned(tmp_path, "../../home/runner\n", {})
    assert ensure(ctx, [str(tmp_path)], roots).state == "needed"
    assert not tees(ex)


@pytest.mark.parametrize(
    ("active", "unit", "conf"),
    [
        ("io\n", True, "[main]\nsummary=quiet\n\n[cpu]\ngovernor=performance\n"),
        ("io\n", False, ELEVATOR),
        ("\n", True, ELEVATOR),
    ],
    ids=["no-elevator", "no-unit", "no-active-profile"],
)
def test_tuned_that_sets_no_elevator_does_not_block(
    tmp_path: Path, active: str, unit: bool, conf: str
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    tuned(tmp_path, active, {"usr/lib/tuned/io": conf}, unit=unit)
    assert ensure(ctx, [str(tmp_path)], roots).state == "installed"


def test_one_foreign_disk_and_one_fixable_disk(tmp_path: Path) -> None:
    ex, ctx, roots = two_disks(tmp_path)
    foreign = tmp_path / "etc/udev/rules.d/60-site.rules"
    foreign.write_text('ACTION=="add", KERNEL=="sdb", ATTR{queue/scheduler}="none"\n')
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "bfq set on sda" in step.detail
    assert "sdb is on mq-deadline" in step.detail and str(foreign) in step.detail
    assert (tmp_path / RULES).read_text() == rule("sda")
    assert tees(ex)[-1] == ["sudo", "tee", str(tmp_path / "sys/block/sda/queue/scheduler")]
    assert (tmp_path / "sys/block/sdb/queue/scheduler").read_text() == OFFERED


# --- dry run ----------------------------------------------------------------------------


@pytest.mark.parametrize("sched", [NO_BFQ, OFFERED])
def test_dry_run_changes_nothing(tmp_path: Path, sched: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": sched})
    partition(tmp_path, "sda1", "sda")
    step = ensure(Ctx(os=FEDORA, ex=ex, dry_run=True), [str(tmp_path)], roots)
    assert step.state == "would-install"
    assert step.detail.startswith("bfq on sda")
    # The kernel may or may not give bfq to modprobe: a dry run says it would try.
    assert ("modprobe bfq" in step.detail) == (sched == NO_BFQ)
    assert all(c[0] == "findmnt" for c in ex.calls)
    assert not (tmp_path / RULES).exists()


def test_dry_run_still_reports_the_disks_it_would_not_set(tmp_path: Path) -> None:
    ex, ctx, roots = two_disks(tmp_path)
    foreign = tmp_path / "etc/udev/rules.d/60-site.rules"
    foreign.write_text('ACTION=="add", KERNEL=="sdb", ATTR{queue/scheduler}="none"\n')
    step = ensure(Ctx(os=FEDORA, ex=ex, dry_run=True), [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "would set bfq on sda" in step.detail
    assert "sdb is on mq-deadline" in step.detail and str(foreign) in step.detail
    assert not root_calls(ex)
    assert not (tmp_path / RULES).exists()


def test_dry_run_reports_other_content_in_our_rule_file(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / RULES).write_text("# the owner's own\n")
    step = ensure(Ctx(os=FEDORA, ex=ex, dry_run=True), [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(tmp_path / RULES) in step.detail
    assert not root_calls(ex)


def test_dry_run_reports_a_linked_modules_file(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / MODULES).symlink_to("missing.conf")
    step = ensure(Ctx(os=FEDORA, ex=ex, dry_run=True), [str(tmp_path)], roots)
    assert step.state == "needed"
    assert str(tmp_path / MODULES) in step.detail
    assert not root_calls(ex)


def test_a_directory_in_the_path_that_cannot_be_looked_at_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "srv").mkdir()
    real = os.lstat

    def lstat(p: os.PathLike[str] | str) -> os.stat_result:
        if Path(p) == tmp_path / "srv/runner":
            raise PermissionError(13, "Permission denied", str(p))
        return real(p)

    monkeypatch.setattr(os, "lstat", lstat)
    step = ensure(ctx, [str(tmp_path / "srv/runner/work")], roots)
    assert step.state == "needed"
    assert str(tmp_path / "srv/runner") in step.detail
    assert not ex.calls


@pytest.mark.parametrize("text", ["", "\n  \n"])
def test_empty_rule_file_of_our_name_is_needed_and_untouched(tmp_path: Path, text: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / RULES).write_text(text)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert (tmp_path / RULES).read_text() == text
    assert not tees(ex)


# --- scheduler setters found in re-review ----------------------------------------------


def test_tmpfiles_line_in_usr_local_lib_is_foreign(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    conf = tmp_path / "usr/local/lib/tmpfiles.d/site.conf"
    conf.write_text("w /sys/block/sda/queue/scheduler - - - - none\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed" and str(conf) in step.detail
    assert not tees(ex)


def test_tmpfiles_lib_that_is_a_link_to_usr_lib_is_read_once(tmp_path: Path) -> None:
    (tmp_path / "usr/lib/tmpfiles.d").mkdir(parents=True)
    (tmp_path / "lib").symlink_to("usr/lib")
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    assert len(_dirs(roots, "tmpfiles.d")) == 4


@pytest.mark.parametrize(
    ("key", "foreign"),
    [
        ("/sys/block/sda/queue/scheduler", True),
        ("/sys/block/sd*/queue/scheduler", True),
        ("/sys/block/sdb/queue/scheduler", False),
        ("/sys/block/nvme*/queue/scheduler", False),
        ("/sys/devices/pci0000:00/ata1/host0/queue/scheduler", True),
        ("/sys/block/sda/queue/rotational", False),
    ],
)
@pytest.mark.parametrize("via", ["direct", "include"])
def test_tuned_sysfs_entry_covers_only_its_disks(
    tmp_path: Path, key: str, foreign: bool, via: str
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    conf = f"[main]\nsummary=io\n\n[sysfs]\n{key}=bfq\n"
    if via == "direct":
        tuned(tmp_path, "io\n", {"etc/tuned/io": conf})
    else:
        tuned(
            tmp_path,
            "io\n",
            {"etc/tuned/io": "[main]\ninclude=base\n", "usr/lib/tuned/base": conf},
        )
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == ("needed" if foreign else "installed")
    assert (not tees(ex)) == foreign


@pytest.mark.parametrize("where", ["etc/sysfs.conf", "etc/sysfs.d/io.conf"])
def test_sysfsutils_scheduler_entry_is_foreign(tmp_path: Path, where: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    f = tmp_path / where
    f.parent.mkdir(exist_ok=True)
    f.write_text("# io\nblock/sda/queue/scheduler = mq-deadline\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed" and str(f) in step.detail
    assert not tees(ex)


def test_sysfsutils_other_entries_do_not_block(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "etc/sysfs.d").mkdir()
    (tmp_path / "etc/sysfs.conf").write_text(
        "block/sdb/queue/scheduler = none\n"
        "block/sda/queue/rotational = 0\n"
        "mode block/sda/queue/scheduler = 0600\n"
        "#block/sda/queue/scheduler = none\n"
    )
    assert ensure(ctx, [str(tmp_path)], roots).state == "installed"


# --- files that cannot be judged ---------------------------------------------------------


def fifo(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)


@pytest.mark.parametrize("what", ["fifo", "oversized", "zero"])
def test_a_rule_file_that_cannot_be_judged_is_foreign_without_a_hang(
    tmp_path: Path, what: str
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    f = tmp_path / "etc/udev/rules.d/10-odd.rules"
    if what == "fifo":
        fifo(f)
    elif what == "oversized":
        f.write_text("# x\n" * (2**20 // 4 + 10))
    else:
        f.symlink_to("/dev/zero")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed" and "cannot be read" in step.detail
    assert not tees(ex)
    assert not (tmp_path / RULES).exists()


def test_a_link_to_dev_null_masks_a_rule_and_does_not_block(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "etc/udev/rules.d/60-ioschedulers.rules").symlink_to("/dev/null")
    assert ensure(ctx, [str(tmp_path)], roots).state == "installed"


@pytest.mark.parametrize("what", ["fifo", "oversized"])
def test_our_rule_file_that_cannot_be_judged_is_not_written(tmp_path: Path, what: str) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    if what == "fifo":
        fifo(tmp_path / RULES)
    else:
        (tmp_path / RULES).write_text(rule("sda") * 20000)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed" and "cannot be read" in step.detail
    assert not tees(ex)


def test_command_line_that_is_a_fifo_is_foreign(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "proc/cmdline").unlink()
    fifo(tmp_path / "proc/cmdline")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed" and "command line" in step.detail
    assert not tees(ex)


def test_root_read_that_returns_more_than_the_cap_is_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    f = tmp_path / "etc/udev/rules.d/10-private.rules"
    f.write_text("")
    unreadable(monkeypatch, f)
    ex.answers[("head",)] = Result(0, stdout="#" * (2**20 + 1))
    assert ensure(ctx, [str(tmp_path)], roots).state == "needed"
    assert not tees(ex)


# --- listing failures, names that reach the owner ----------------------------------------


def test_btrfs_member_listing_that_fails_is_needed_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED}, source="/dev/sda2")
    partition(tmp_path, "sda2", "sda")
    dev = tmp_path / "sys/fs/btrfs/0b1c2d3e-aaaa-bbbb-cccc-1234567890ab/devices"
    dev.mkdir(parents=True)
    unlistable(monkeypatch, dev)
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed" and "cannot be listed" in step.detail
    assert not root_calls(ex)
    assert not (tmp_path / RULES).exists()


def test_two_btrfs_filesystems_only_the_one_under_the_path_is_set(tmp_path: Path) -> None:
    ex, ctx, roots = build(
        tmp_path, {"sda": OFFERED, "sdb": OFFERED, "sdc": OFFERED}, source="/dev/sdb1"
    )
    for part, disk in (("sda1", "sda"), ("sdb1", "sdb"), ("sdc1", "sdc")):
        partition(tmp_path, part, disk)
    for uuid, members in (("aaaa", ("sda1",)), ("bbbb", ("sdb1", "sdc1"))):
        dev = tmp_path / f"sys/fs/btrfs/{uuid}-0000/devices"
        dev.mkdir(parents=True)
        for m in members:
            (dev / m).write_text("")
    ensure(ctx, [str(tmp_path)], roots)
    assert (tmp_path / RULES).read_text() == rule("sdb") + rule("sdc")
    assert (tmp_path / "sys/block/sda/queue/scheduler").read_text() == OFFERED


def test_control_bytes_in_a_file_name_are_not_printed(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "etc/udev/rules.d/60-\x1b[2Jevil.rules").write_text(FOREIGN)
    (tmp_path / "etc/tmpfiles.d/io\x1b[2J.conf").write_text(
        "w /sys/block/sda/queue/scheduler - - - - none\n"
    )
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "evil" in step.detail and "\x1b" not in step.detail


def test_dry_run_with_a_modules_file_that_is_there_still_says_it_would_try(
    tmp_path: Path,
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / MODULES).write_text("# the owner's\n")
    step = ensure(Ctx(os=FEDORA, ex=ex, dry_run=True), [str(tmp_path)], roots)
    assert step.state == "would-install" and "modprobe bfq" in step.detail
    assert not root_calls(ex)


# --- a change this run tried that did not take is a failure of the run ------------------


@pytest.mark.parametrize(
    ("sched", "kw", "said"),
    [
        (OFFERED, {"fail": ("60-runners-ioscheduler.rules",)}, "writing"),
        (OFFERED, {"drop": ("60-runners-ioscheduler.rules",)}, "does not hold what was written"),
        (OFFERED, {"drop": ("scheduler",)}, "sda did not take bfq"),
        (NO_BFQ, {"fail": ("runners-bfq.conf",)}, "not at the next boot"),
        (NO_BFQ, {"modprobe_ok": False}, "the kernel does not offer it"),
        (NO_BFQ, {"gains_bfq": False}, "the kernel does not offer it"),
    ],
)
def test_a_write_or_a_scheduler_that_did_not_take_is_failed(
    tmp_path: Path, sched: str, kw: dict[str, object], said: str
) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": sched}, **kw)  # type: ignore[arg-type]
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert (step.state, step.failed) == ("needed", True) and said in step.detail


def test_what_was_found_and_left_alone_is_not_failed(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "etc/udev/rules.d/60-other.rules").write_text(FOREIGN)  # somebody else's
    step = ensure(ctx, [str(tmp_path)], roots)
    assert (step.state, step.failed) == ("needed", False)
    assert not any(c[:2] == ["sudo", "tee"] for c in ex.calls)  # nothing was tried
    ex, ctx, roots = build(tmp_path / "second", {"sda": NO_BFQ})
    partition(tmp_path / "second", "sda1", "sda")
    dry = ensure(Ctx(os=FEDORA, ex=ex, dry_run=True), [str(tmp_path / "second")], roots)
    assert dry.failed is False
    assert ensure(ctx, [str(tmp_path / "second")], roots).failed is False  # it took
