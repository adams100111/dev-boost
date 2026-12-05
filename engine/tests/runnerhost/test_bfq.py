from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from devboost.core.osinfo import OsInfo
from devboost.exec.executor import Result
from devboost.model import Ctx
from devboost.runnerhost.bfq import Roots, ensure
from tests.scripted import Scripted

FEDORA = OsInfo("fedora", "fedora", "x86_64")
OFFERED = "[mq-deadline] none bfq\n"
NO_BFQ = "[mq-deadline] none\n"
RULES = "etc/udev/rules.d/60-runners-ioscheduler.rules"


def rule(disk: str) -> str:
    return f'ACTION=="add|change", KERNEL=="{disk}", ATTR{{queue/scheduler}}="bfq"\n'


@dataclass
class Host(Scripted):
    """Applies the root writes (`tee`) and `modprobe bfq` to the tmp tree, like a real host."""

    root: Path = Path()
    modprobe_ok: bool = True
    gains_bfq: bool = True
    stdins: list[str | None] = None  # type: ignore[assignment]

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
        if argv[0] == "tee":
            p = Path(argv[1])
            if p.name == "scheduler":
                p.write_text("mq-deadline none [bfq]\n")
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
    fstype: str = "ext4",
    uuid: str = "",
    **kw: object,
) -> tuple[Host, Ctx, Roots]:
    for d, sched in disks.items():
        (tmp / f"sys/block/{d}/queue").mkdir(parents=True)
        (tmp / f"sys/block/{d}/queue/scheduler").write_text(sched)
        (tmp / f"sys/class/block/{d}").mkdir(parents=True)
    for d in ("etc/udev/rules.d", "usr/lib/udev/rules.d", "run/udev/rules.d"):
        (tmp / d).mkdir(parents=True, exist_ok=True)
    for d in ("etc/modules-load.d", "dev"):
        (tmp / d).mkdir(parents=True, exist_ok=True)
    answer = Result(0, stdout=f"{source} {fstype} {uuid}\n")
    ex = Host(root=tmp, answers={("findmnt",): answer}, **kw)  # type: ignore[arg-type]
    roots = Roots(
        sys=tmp / "sys",
        etc=tmp / "etc",
        udev_lib=tmp / "usr/lib/udev",
        udev_run=tmp / "run/udev",
        dev=tmp / "dev",
    )
    return ex, Ctx(os=FEDORA, ex=ex), roots


def partition(tmp: Path, part: str, disk: str) -> None:
    real = tmp / f"sys/devices/pci/{disk}/{part}"
    real.mkdir(parents=True)
    (real / "partition").write_text("1\n")
    (tmp / f"sys/class/block/{part}").symlink_to(real)


def scheduler_writes(ex: Host) -> list[list[str]]:
    return [c for c in ex.calls if c[:1] == ["sudo"] and c[1:2] == ["tee"]]


def test_already_bfq_is_ready_and_writes_nothing(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": "mq-deadline none [bfq]\n"})
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert (step.name, step.state) == ("io-scheduler", "ready")
    assert not any(c[:2] == ["sudo", "tee"] for c in ex.calls)


def test_offered_writes_rule_and_sets_scheduler(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "installed"
    assert (tmp_path / RULES).read_text() == rule("sda")
    assert ["sudo", "tee", str(tmp_path / "sys/block/sda/queue/scheduler")] in ex.calls
    assert not any(c[:3] == ["sudo", "modprobe", "bfq"] for c in ex.calls)


def test_second_run_changes_nothing(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    ensure(ctx, [str(tmp_path)], roots)
    ex.calls.clear()
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "ready"
    assert ex.calls and all(c[0] == "findmnt" for c in ex.calls)


def test_not_offered_then_offered_after_modprobe(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "installed"
    assert ["sudo", "modprobe", "bfq"] in ex.calls
    assert (tmp_path / "etc/modules-load.d/runners-bfq.conf").read_text() == "bfq\n"
    assert (tmp_path / RULES).read_text() == rule("sda")


def test_modules_load_file_that_exists_is_left_alone(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    keep = tmp_path / "etc/modules-load.d/runners-bfq.conf"
    keep.write_text("# the owner's\nbfq\n")
    ensure(ctx, [str(tmp_path)], roots)
    assert keep.read_text() == "# the owner's\nbfq\n"


def test_modprobe_fails_is_needed_with_the_owners_command(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ}, modprobe_ok=False)
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert "sudo modprobe bfq" in step.fix
    assert not (tmp_path / RULES).exists()
    assert not (tmp_path / "etc/modules-load.d/runners-bfq.conf").exists()


def test_modprobe_ok_but_still_not_offered_is_needed(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ}, gains_bfq=False)
    partition(tmp_path, "sda1", "sda")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert not (tmp_path / RULES).exists()


def test_foreign_rule_in_any_udev_dir_is_needed_and_untouched(tmp_path: Path) -> None:
    for d in ("etc/udev/rules.d", "usr/lib/udev/rules.d", "run/udev/rules.d"):
        t = tmp_path / d.replace("/", "_")
        t.mkdir()
        ex, ctx, roots = build(t, {"sda": OFFERED})
        partition(t, "sda1", "sda")
        foreign = t / d / "60-ioschedulers.rules"
        text = 'ACTION=="add|change", KERNEL=="sd[a-z]", ATTR{queue/scheduler}="mq-deadline"\n'
        foreign.write_text(text)
        step = ensure(ctx, [str(t)], roots)
        assert step.state == "needed", d
        assert foreign.read_text() == text
        assert not (t / RULES).exists()
        assert not scheduler_writes(ex)


def test_unrelated_rule_does_not_block(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / "etc/udev/rules.d/70-other.rules").write_text(
        'ACTION=="add", KERNEL=="sdb", ATTR{queue/scheduler}="none"\n'
        'ACTION=="add", KERNEL=="sda", ATTR{queue/rotational}="0"\n'
    )
    assert ensure(ctx, [str(tmp_path)], roots).state == "installed"


def test_our_rule_file_with_other_content_is_needed_and_untouched(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": OFFERED})
    partition(tmp_path, "sda1", "sda")
    (tmp_path / RULES).write_text("# the owner's own\n")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "needed"
    assert (tmp_path / RULES).read_text() == "# the owner's own\n"
    assert not scheduler_writes(ex)


def test_dm_device_over_two_disks_names_both_physical_disks(tmp_path: Path) -> None:
    ex, ctx, roots = build(
        tmp_path, {"sda": OFFERED, "sdb": OFFERED}, source="/dev/mapper/vg-root", fstype="xfs"
    )
    (tmp_path / "sys/class/block/dm-0/slaves/sda").mkdir(parents=True)
    (tmp_path / "sys/class/block/dm-0/slaves/sdb").mkdir(parents=True)
    (tmp_path / "dev/dm-0").write_text("")
    (tmp_path / "dev/mapper").mkdir()
    (tmp_path / "dev/mapper/vg-root").symlink_to("../dm-0")
    step = ensure(ctx, [str(tmp_path)], roots)
    assert step.state == "installed"
    assert (tmp_path / RULES).read_text() == rule("sda") + rule("sdb")
    assert "dm-0" not in (tmp_path / RULES).read_text()


def test_luks_on_a_partition_resolves_to_the_whole_disk(tmp_path: Path) -> None:
    ex, ctx, roots = build(
        tmp_path, {"nvme0n1": OFFERED}, source="/dev/mapper/luks-1", fstype="ext4"
    )
    partition(tmp_path, "nvme0n1p3", "nvme0n1")
    (tmp_path / "sys/class/block/dm-1/slaves/nvme0n1p3").mkdir(parents=True)
    (tmp_path / "dev/dm-1").write_text("")
    (tmp_path / "dev/mapper").mkdir()
    (tmp_path / "dev/mapper/luks-1").symlink_to("../dm-1")
    ensure(ctx, [str(tmp_path)], roots)
    assert (tmp_path / RULES).read_text() == rule("nvme0n1")


def test_btrfs_names_every_member_device(tmp_path: Path) -> None:
    uuid = "0b1c2d3e-aaaa-bbbb-cccc-1234567890ab"
    ex, ctx, roots = build(
        tmp_path,
        {"sda": OFFERED, "sdb": OFFERED},
        source="/dev/sda2[/@home]",
        fstype="btrfs",
        uuid=uuid,
    )
    partition(tmp_path, "sda2", "sda")
    partition(tmp_path, "sdb1", "sdb")
    dev = tmp_path / f"sys/fs/btrfs/{uuid}/devices"
    dev.mkdir(parents=True)
    (dev / "sda2").write_text("")
    (dev / "sdb1").write_text("")
    ensure(ctx, [str(tmp_path)], roots)
    assert (tmp_path / RULES).read_text() == rule("sda") + rule("sdb")


def test_unresolvable_path_checks_every_real_disk(tmp_path: Path) -> None:
    ex, ctx, roots = build(
        tmp_path, {"sda": OFFERED, "loop0": OFFERED, "dm-0": OFFERED}, source="tmpfs"
    )
    ensure(ctx, [str(tmp_path)], roots)
    assert (tmp_path / RULES).read_text() == rule("sda")


def test_disk_without_a_scheduler_choice_is_skipped(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": "none\n"})
    partition(tmp_path, "sda1", "sda")
    assert ensure(ctx, [str(tmp_path)], roots).state == "ready"
    assert not scheduler_writes(ex)


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    ex, ctx, roots = build(tmp_path, {"sda": NO_BFQ})
    partition(tmp_path, "sda1", "sda")
    step = ensure(Ctx(os=FEDORA, ex=ex, dry_run=True), [str(tmp_path)], roots)
    assert step.state == "would-install"
    assert all(c[0] == "findmnt" for c in ex.calls)
    assert not (tmp_path / RULES).exists()
