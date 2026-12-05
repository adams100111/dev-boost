"""The BFQ disk scheduler for the disks a runner's jobs write to.

Disk weights (ionice, --blkio-weight) are accepted and ignored under any other scheduler,
so a job's disk use would not be kept behind the owner's. This mirrors `runners doctor`'s
io-scheduler check: the same disks, the same rule line, the same module-load file.
Nothing that already exists and is not exactly ours is changed.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from devboost.exec.primitives import fs
from devboost.model import Ctx
from devboost.runnerhost import Step

_RULE_NAME = "60-runners-ioscheduler.rules"
_MODULES_FILE = "runners-bfq.conf"
# The name goes into a udev rule and a command the owner runs with sudo: only a kernel device name.
_DISK = re.compile(r"[A-Za-z0-9_-]+")
_OUR_LINE = re.compile(
    r'ACTION=="add\|change", KERNEL=="([A-Za-z0-9_-]+)", ATTR\{queue/scheduler\}="bfq"'
)
_KERNEL = re.compile(r"KERNEL==\"([^\"]*)\"")
_UUID = re.compile(r"[0-9A-Fa-f-]+")
# Not disks to weigh: loop, ram, zram, device mapper, software RAID, optical, network block, ZFS.
_NOT_DISKS = ("loop", "ram", "zram", "dm-", "md", "sr", "nbd", "zd")


@dataclass(frozen=True)
class Roots:
    """Where /sys, /etc, udev's other rule trees and /dev live; tests use a tmp tree."""

    sys: Path = Path("/sys")
    etc: Path = Path("/etc")
    udev_lib: Path = Path("/usr/lib/udev")
    udev_run: Path = Path("/run/udev")
    dev: Path = Path("/dev")


def _rule_line(disk: str) -> str:
    return f'ACTION=="add|change", KERNEL=="{disk}", ATTR{{queue/scheduler}}="bfq"\n'


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _scheduler(roots: Roots, disk: str) -> tuple[str, list[str]] | None:
    """(the scheduler in force, every one offered), or None when the disk has no choice."""
    text = _read(roots.sys / "block" / disk / "queue" / "scheduler")
    if "[" not in text:
        return None
    cur = re.search(r"\[([^\]]*)\]", text)
    return (cur.group(1) if cur else "", text.replace("[", " ").replace("]", " ").split())


def _blk_disks(roots: Roots, name: str, depth: int = 0) -> set[str]:
    """The whole disks behind block device *name*: itself, a partition's disk, or a device-mapper
    device's slaves (LUKS, LVM), followed down."""
    if not name or "/" in name or name.startswith(".") or depth > 8:
        return set()
    d = roots.sys / "class" / "block" / name
    if not d.exists():
        return set()
    slaves = d / "slaves"
    if slaves.is_dir() and any(slaves.iterdir()):
        out: set[str] = set()
        for s in slaves.iterdir():
            out |= _blk_disks(roots, s.name, depth + 1)
        return out
    if (d / "partition").exists():
        return {d.resolve().parent.name}
    return {name}


def _disks_of(ctx: Ctx, roots: Roots, path: str) -> set[str]:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    r = ctx.ex.run(["findmnt", "-n", "-o", "SOURCE,FSTYPE,UUID", "--target", str(p)])
    fields = r.stdout.split() if r.ok else []
    if not fields or not fields[0].startswith("/dev/"):
        return set()
    source = fields[0].split("[", 1)[0]
    names = {(roots.dev / source[len("/dev/") :]).resolve().name}
    # btrfs: df and findmnt name one member; every member holds the data.
    if len(fields) > 1 and fields[1] == "btrfs" and len(fields) > 2 and _UUID.fullmatch(fields[2]):
        members = roots.sys / "fs" / "btrfs" / fields[2] / "devices"
        if members.is_dir():
            names |= {m.name for m in members.iterdir()}
    return {d for n in names for d in _blk_disks(roots, n)}


def _real_disks(roots: Roots) -> set[str]:
    return {
        d.name
        for d in (roots.sys / "block").glob("*")
        if not d.name.startswith(_NOT_DISKS) and _scheduler(roots, d.name) is not None
    }


def _foreign_rule(roots: Roots, disk: str) -> Path | None:
    """An udev rule that is not ours and sets queue/scheduler for *disk*."""
    ours = roots.etc / "udev" / "rules.d" / _RULE_NAME
    for tree in (roots.etc / "udev", roots.udev_lib, roots.udev_run):
        for f in sorted((tree / "rules.d").glob("*.rules")):
            if f == ours:
                continue
            for line in _read(f).splitlines():
                if line.lstrip().startswith("#") or "queue/scheduler" not in line:
                    continue
                k = _KERNEL.search(line)
                pats = k.group(1).split("|") if k else []
                if k is None or any(fnmatch.fnmatchcase(disk, pat) for pat in pats):
                    return f
    return None


def ensure(ctx: Ctx, paths: Sequence[str], roots: Roots | None = None) -> Step:
    roots = roots or Roots()
    name = "io-scheduler"
    found: set[str] = set()
    for p in paths:
        found |= _disks_of(ctx, roots, p)
    disks = sorted(d for d in found if _DISK.fullmatch(d) and _scheduler(roots, d) is not None)
    if not disks:
        disks = sorted(_real_disks(roots))
    if not disks:
        return Step(name, "ready", "no disk with a choice of I/O scheduler")

    rules = roots.etc / "udev" / "rules.d" / _RULE_NAME
    modules = roots.etc / "modules-load.d" / _MODULES_FILE
    notes: list[str] = []
    fixes: list[str] = []
    todo: list[str] = []
    for d in disks:
        cur, _ = _scheduler(roots, d) or ("", [])
        if cur == "bfq":
            continue
        foreign = _foreign_rule(roots, d)
        if foreign is not None:
            notes.append(f"{d} is on {cur}: {foreign} sets its I/O scheduler")
            fixes.append(f"echo bfq | sudo tee {roots.sys}/block/{d}/queue/scheduler")
        else:
            todo.append(d)

    existing = _read(rules).splitlines() if rules.exists() else []
    if todo and any(_OUR_LINE.fullmatch(ln) is None for ln in existing if ln.strip()):
        for d in todo:
            notes.append(f"{d} is not on bfq: {rules} holds other content")
        fixes.append(f"add the rule for {', '.join(todo)} to {rules} by hand")
        todo = []

    def offers(d: str) -> bool:
        return "bfq" in (_scheduler(roots, d) or ("", []))[1]

    missing = [d for d in todo if not offers(d)]
    if missing and ctx.dry_run:
        return Step(name, "would-install", f"bfq on {', '.join(todo)}")
    if missing:
        r = ctx.ex.run(["modprobe", "bfq"], sudo=True)
        if r.ok and not modules.exists():
            fs.write(ctx, str(modules), "bfq\n", sudo=True)
        todo2 = [d for d in todo if offers(d)]
        for d in todo:
            if d not in todo2:
                notes.append(f"{d} is not on bfq and the kernel does not offer it")
        if len(todo2) < len(todo):
            fixes.append(f"sudo modprobe bfq && echo bfq | sudo tee {modules}")
        todo = todo2

    if todo and ctx.dry_run:
        return Step(name, "would-install", f"bfq on {', '.join(todo)}")
    done: list[str] = []
    if todo:
        have = {m.group(1) for ln in existing if (m := _OUR_LINE.fullmatch(ln))}
        if not set(todo) <= have:
            body = "".join(_rule_line(d) for d in sorted(have | set(todo)))
            fs.write(ctx, str(rules), body, sudo=True)
        for d in todo:
            fs.write(ctx, f"{roots.sys}/block/{d}/queue/scheduler", "bfq\n", sudo=True)
            if (_scheduler(roots, d) or ("", []))[0] == "bfq":
                done.append(d)
            else:
                notes.append(f"{d} did not take bfq")
                fixes.append(f"echo bfq | sudo tee {roots.sys}/block/{d}/queue/scheduler")

    if notes:
        return Step(name, "needed", "; ".join(notes), " && ".join(dict.fromkeys(fixes)))
    if done:
        return Step(name, "installed", f"bfq on {', '.join(done)}")
    return Step(name, "ready", f"bfq on {', '.join(disks)}")
