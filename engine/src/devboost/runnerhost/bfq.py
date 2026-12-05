"""The BFQ disk scheduler for the disks a runner's jobs write to.

Disk weights (ionice, --blkio-weight) are accepted and ignored under any other scheduler,
so a job's disk use would not be kept behind the owner's. The rule line and the module-load
file are the ones `runners doctor` names, so its io-scheduler check goes green.

The machine may host live services. Only the disks that hold the given paths are touched,
never "every disk" when a path cannot be traced, and nothing that already exists and is not
exactly ours is changed: a disk whose scheduler something else sets, a rule file with other
content, or a file that cannot be read is reported with the owner's command. A file that is not
a regular file, or is over a size cap, cannot be judged and counts as someone else's.

Kernel disk names can change across reboots, and the rule follows the name, as the doctor's does.
"""

from __future__ import annotations

import fnmatch
import os
import re
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from devboost.exec.executor import Result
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
_PROFILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
# Not disks to weigh: loop, ram, zram, device mapper, software RAID, optical, network block, ZFS.
# Also DRBD, bcache and the null block test device.
_NOT_DISKS = ("loop", "ram", "zram", "dm-", "md", "sr", "nbd", "zd", "drbd", "bcache", "nullb")
# The most of any file this reads; a rule or conf file is a few KiB.
_CAP = 1 << 20
_ROOT_READ_TIMEOUT = 10.0

#: Who else sets a disk's scheduler: (what to tell the owner, whether it covers a disk).
_Setter = tuple[str, Callable[[str], bool]]


@dataclass(frozen=True)
class Roots:
    """Where the trees this reads and writes live; tests use a tmp tree."""

    sys: Path = Path("/sys")
    etc: Path = Path("/etc")
    dev: Path = Path("/dev")
    proc: Path = Path("/proc")
    run: Path = Path("/run")
    usr_lib: Path = Path("/usr/lib")
    usr_local_lib: Path = Path("/usr/local/lib")
    lib: Path = Path("/lib")


def _rule_line(disk: str) -> str:
    return f'ACTION=="add|change", KERNEL=="{disk}", ATTR{{queue/scheduler}}="bfq"\n'


def _show(text: str) -> str:
    """*text* for a line the owner reads: a mount source or a path may carry control bytes."""
    return "".join(c if c.isprintable() else "?" for c in text)[:300]


def _all(disk: str) -> bool:
    return True


def _kernel_covers(pats: Sequence[str], disk: str) -> bool:
    """Whether a rule's KERNEL== patterns match *disk*; a rule with none matches every disk."""
    return not pats or any(fnmatch.fnmatchcase(disk, pat) for pat in pats)


def _file_covers(target: str, disk: str) -> bool:
    return fnmatch.fnmatchcase(f"/sys/block/{disk}/queue/scheduler", target)


def _read(ctx: Ctx, p: Path) -> str | None:
    """The text of *p*: "" when it is absent, None when it cannot be judged.

    A file the invoking user cannot open (0600 root) is read by root, so it is never taken
    for an empty one and written over. Only a regular file of at most _CAP bytes is read: a
    FIFO, a device or a huge file is None, and is never waited on. A link to /dev/null is a
    masked file, which is empty."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError:
        res = ctx.ex.run(
            ["head", "-c", str(_CAP + 1), str(p)], sudo=True, timeout=_ROOT_READ_TIMEOUT
        )
        return res.stdout if res.ok and len(res.stdout.encode()) <= _CAP else None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if stat.S_ISCHR(st.st_mode) and os.path.samestat(st, os.stat("/dev/null")):
            return ""
        if not stat.S_ISREG(st.st_mode):
            return None
        data = f.read(_CAP + 1)
    return None if len(data) > _CAP else data.decode("utf-8", errors="replace")


def _names(ctx: Ctx, d: Path) -> list[str] | None:
    """The entries of directory *d*: none when it is absent, None when it cannot be listed."""
    try:
        return sorted(e.name for e in d.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        res = ctx.ex.run(["ls", "-1A", str(d)], sudo=True)
        return sorted(res.stdout.splitlines()) if res.ok else None


def _kind(p: Path) -> str:
    """absent, link, there, or unknown when *p* cannot be looked at. Never follows a link."""
    try:
        mode = os.lstat(p).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unknown"
    return "link" if stat.S_ISLNK(mode) else "there"


def _tee(ctx: Ctx, p: Path, content: str) -> Result:
    return ctx.ex.run(["tee", str(p)], sudo=True, stdin=content)


def _why(res: Result) -> str:
    lines = res.stderr.strip().splitlines()
    return _show(lines[-1]) if lines else f"exit {res.code}"


def _scheduler(roots: Roots, disk: str) -> tuple[str, list[str]] | None:
    """(the scheduler in force, every one offered), or None when the disk has no choice."""
    try:
        text = (roots.sys / "block" / disk / "queue" / "scheduler").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    if "[" not in text:
        return None
    cur = re.search(r"\[([^\]]*)\]", text)
    return (cur.group(1) if cur else "", text.replace("[", " ").replace("]", " ").split())


def _blk_disks(roots: Roots, name: str, depth: int = 0) -> set[str]:
    """The whole disks behind block device *name*: itself, a partition's disk, or the slaves of
    a device-mapper or software-RAID device (LUKS, LVM, md), followed down."""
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


def _source_disks(roots: Roots, source: str) -> set[str]:
    name = (roots.dev / source[len("/dev/") :]).resolve().name
    names = {name}
    # btrfs: findmnt names one member; every member holds the data. The kernel lists them.
    for members in (roots.sys / "fs" / "btrfs").glob("*/devices"):
        held = {m.name for m in members.iterdir()}
        if name in held:
            names |= held
    disks = {d for n in names for d in _blk_disks(roots, n)}
    return {d for d in disks if _DISK.fullmatch(d) and not d.startswith(_NOT_DISKS)}


def _disks_of(ctx: Ctx, roots: Roots, path: str) -> tuple[set[str], str]:
    """(the disks that hold *path*, "") or (nothing, why it could not be traced to a disk)."""
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        return set(), "it is not a plain absolute path"
    # Not followed: a link in the path could point this at a disk that does not hold it.
    for part in (*reversed(p.parents), p):
        kind = _kind(part)
        if kind == "link":
            return set(), f"{_show(str(part))} is a symbolic link, which is not followed"
        if kind == "unknown":
            return set(), f"{_show(str(part))} cannot be looked at"
        if kind == "absent":
            break  # not there yet: traced from the nearest existing parent
        p = part
    # One column, so nothing in it can be taken for another; -v keeps a btrfs subvolume or a
    # bind mount's "[/dir]" out of it; --target answers with one filesystem at most.
    res = ctx.ex.run(["findmnt", "-n", "-v", "-o", "SOURCE", "--target", str(p)])
    lines = res.stdout.splitlines() if res.ok else []
    source = lines[0].strip() if lines else ""
    if not source:
        return set(), f"findmnt named no source ({_why(res)})"
    if not source.startswith("/dev/"):
        return set(), f"its source is {_show(source)}, not a block device"
    try:
        disks = _source_disks(roots, source)
    except OSError as e:  # sysfs changes while it is read: nothing is guessed
        return (
            set(),
            f"{_show(str(e.filename or source))} cannot be listed ({_show(e.strerror or '')})",
        )
    if not disks:
        return set(), f"{_show(source)} is not on a disk whose scheduler can be set"
    return disks, ""


def _dirs(roots: Roots, sub: str) -> list[Path]:
    """*sub* under each tree of the search path, once: /lib is /usr/lib on a merged-usr system."""
    seen: set[Path] = set()
    out: list[Path] = []
    for tree in (roots.etc, roots.usr_lib, roots.run, roots.usr_local_lib, roots.lib):
        d = tree / sub
        if d.resolve() not in seen:
            seen.add(d.resolve())
            out.append(d)
    return out


def _sysfs_setter(what: str, target: str) -> _Setter | None:
    """A setter for a write to the sysfs path *target* (a glob), or None if it is no scheduler's."""
    if target.startswith("/sys/block/"):
        return (what, partial(_file_covers, target))
    return (what, _all) if "queue/scheduler" in target else None


def _udev_setters(ctx: Ctx, roots: Roots, ours: Path) -> list[_Setter]:
    out: list[_Setter] = []
    for d in _dirs(roots, "udev/rules.d"):
        names = _names(ctx, d)
        if names is None:
            out.append(
                (
                    f"{_show(str(d))} cannot be listed, so a rule in it may set its I/O scheduler",
                    _all,
                )
            )
            continue
        for n in names:
            f = d / n
            if not n.endswith(".rules") or f == ours:
                continue
            text = _read(ctx, f)
            if text is None:
                out.append(
                    (f"{_show(str(f))} cannot be read, so it may set its I/O scheduler", _all)
                )
                continue
            for line in text.replace("\\\n", " ").splitlines():
                if line.lstrip().startswith("#") or "queue/scheduler" not in line:
                    continue
                # udev's fnmatch(3) reads [^a] as "not a"; Python's fnmatch only reads [!a] so.
                pats = [
                    pat.replace("[^", "[!")
                    for k in _KERNEL.finditer(line)
                    for pat in k.group(1).split("|")
                ]
                out.append(
                    (f"{_show(str(f))} sets its I/O scheduler", partial(_kernel_covers, pats))
                )
    return out


def _tmpfiles_setters(ctx: Ctx, roots: Roots) -> list[_Setter]:
    out: list[_Setter] = []
    for d in _dirs(roots, "tmpfiles.d"):
        names = _names(ctx, d)
        if names is None:
            out.append(
                (
                    f"{_show(str(d))} cannot be listed, so a line in it may set its I/O scheduler",
                    _all,
                )
            )
            continue
        for n in names:
            if not n.endswith(".conf"):
                continue
            f = _show(str(d / n))
            text = _read(ctx, d / n)
            if text is None:
                out.append((f"{f} cannot be read, so it may set its I/O scheduler", _all))
                continue
            for line in text.splitlines():
                fields = line.split()
                if len(fields) < 2 or fields[0].startswith("#"):
                    continue
                if s := _sysfs_setter(f"{f} writes its I/O scheduler", fields[1].strip("\"'")):
                    out.append(s)
    return out


def _sysfsutils_setters(ctx: Ctx, roots: Roots) -> list[_Setter]:
    """sysfsutils (Debian, Ubuntu): `block/sda/queue/scheduler = bfq`, paths relative to /sys."""
    out: list[_Setter] = []
    names = _names(ctx, roots.etc / "sysfs.d")
    if names is None:
        what = f"{_show(str(roots.etc / 'sysfs.d'))} cannot be listed, so it may set a scheduler"
        return [(what, _all)]
    for f in (
        roots.etc / "sysfs.conf",
        *(roots.etc / "sysfs.d" / n for n in names if n.endswith(".conf")),
    ):
        text = _read(ctx, f)
        if text is None:
            out.append((f"{_show(str(f))} cannot be read, so it may set its I/O scheduler", _all))
            continue
        for line in text.splitlines():
            attr = line.partition("=")[0].split()  # `mode`, `owner` lines have more words
            if line.lstrip().startswith("#") or "=" not in line or len(attr) != 1:
                continue
            if s := _sysfs_setter(
                f"{_show(str(f))} sets its I/O scheduler", f"/sys/{attr[0].lstrip('/')}"
            ):
                out.append(s)
    return out


def _tuned_setters(ctx: Ctx, roots: Roots) -> list[_Setter]:
    """tuned's active profiles, and the ones they include: an `elevator` key sets every disk, a
    sysfs plugin key (a /sys/block/... path) the disks its glob covers."""
    if not any(
        _kind(base / "systemd" / "system" / "tuned.service") != "absent"
        for base in (roots.etc, roots.usr_lib, roots.lib)
    ):
        return []
    active = _read(ctx, roots.etc / "tuned" / "active_profile")
    if active is None:
        return [("tuned's active profile cannot be read, so it may set the elevator", _all)]
    todo = active.split()
    out: list[_Setter] = []
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        if _PROFILE.fullmatch(name) is None:  # a path or a variable: never opened by root
            return [(f"tuned's profile {_show(name)} cannot be checked for an elevator", _all)]
        for base in (roots.etc / "tuned", roots.usr_lib / "tuned"):
            for conf in (base / "profiles" / name / "tuned.conf", base / name / "tuned.conf"):
                text = _read(ctx, conf)
                if text is None:
                    return [(f"{conf} (tuned) cannot be read, so it may set the elevator", _all)]
                section = ""
                for line in text.splitlines():
                    key, _, value = line.strip().partition("=")
                    key = key.strip()
                    if key.startswith("[") and key.endswith("]"):
                        section = key[1:-1].strip()
                    elif key == "elevator":
                        return [(f"{conf} (tuned's active profile) sets the elevator", _all)]
                    elif key == "include" and section == "main":
                        todo += value.replace(",", " ").split()
                    elif section != "main" and (
                        s := _sysfs_setter(f"{conf} (tuned's active profile) sets it", key)
                    ):  # the sysfs plugin: the key is the path to write
                        out.append(s)
    return out


def _setters(ctx: Ctx, roots: Roots, ours: Path) -> list[_Setter]:
    out = _udev_setters(ctx, roots, ours)
    cmdline = _read(ctx, roots.proc / "cmdline")
    if cmdline is None or any(w.startswith("elevator=") for w in cmdline.split()):
        out.append((f"the kernel command line ({roots.proc / 'cmdline'}) sets elevator=", _all))
    return (
        out
        + _tmpfiles_setters(ctx, roots)
        + _sysfsutils_setters(ctx, roots)
        + _tuned_setters(ctx, roots)
    )


def ensure(ctx: Ctx, paths: Sequence[str], roots: Roots | None = None) -> Step:
    """Put the disks that hold *paths* on bfq, now and at every boot.

    *paths* are plain absolute paths owned by root down to the nearest existing directory
    (never one the runner account controls). A path that does not exist yet is traced from
    its nearest existing parent; a symbolic link anywhere in it is reported, not followed.
    """
    roots = roots or Roots()
    name = "io-scheduler"
    notes: list[str] = []
    fixes: list[str] = []
    failed = False  # this run tried a change (modprobe, a file, the scheduler) and it did not take
    found: set[str] = set()
    for p in paths:
        disks, why = _disks_of(ctx, roots, p)
        found |= disks
        if why:
            notes.append(f"the disk under {_show(p)} could not be traced: {why}")

    def sched(d: str) -> tuple[str, list[str]]:
        return _scheduler(roots, d) or ("", [])

    def sysfs(d: str) -> Path:
        return roots.sys / "block" / d / "queue" / "scheduler"

    # A traced disk with no choice of scheduler has nothing to set; no other disk stands in.
    fixed = sorted(d for d in found if _scheduler(roots, d) is None)
    off = sorted(d for d in found - set(fixed) if sched(d)[0] != "bfq")
    on = sorted(found - set(fixed) - set(off))

    rules = roots.etc / "udev" / "rules.d" / _RULE_NAME
    modules = roots.etc / "modules-load.d" / _MODULES_FILE
    todo: list[str] = []
    have: set[str] = set()
    if off:  # nothing below is read on a machine that is already set
        setters = _setters(ctx, roots, rules)
        for d in off:
            what = next((w for w, covers in setters if covers(d)), None)
            if what is None:
                todo.append(d)
            else:
                notes.append(f"{d} is on {sched(d)[0]}: {what}")
                fixes.append(f"echo bfq | sudo tee {sysfs(d)}")
    if todo:
        kind = _kind(rules)
        text = _read(ctx, rules) if kind == "there" else None
        lines = [ln for ln in (text or "").splitlines() if ln.strip()]
        problem = ""
        if kind == "link":
            problem = "is a symbolic link, which is not written through"
        elif kind == "unknown" or (kind == "there" and text is None):
            problem = "cannot be read"
        elif kind == "there" and not lines:
            problem = "is an empty file, which this never writes (it masks a rule of that name)"
        elif any(_OUR_LINE.fullmatch(ln) is None for ln in lines):
            problem = "holds other content"
        if problem:
            notes += [f"{d} is not on bfq: {rules} {problem}" for d in todo]
            fixes.append(f"add the rule for {', '.join(todo)} to {rules} by hand")
            todo = []
        have = {m.group(1) for ln in lines if (m := _OUR_LINE.fullmatch(ln))}

    missing = [d for d in todo if "bfq" not in sched(d)[1]]
    trial = ""  # a dry run cannot know whether modprobe will give the kernel bfq
    if missing:
        kind = _kind(modules)
        if kind in ("link", "unknown"):
            state = "is a symbolic link" if kind == "link" else "cannot be looked at"
            notes += [
                f"{d} is not on bfq and the kernel does not offer it: {modules} {state}, "
                "so the module is not loaded"
                for d in missing
            ]
            fixes.append("sudo modprobe bfq")
        elif ctx.dry_run:
            # loading the module is the change a dry run does not make
            trial = "; the kernel does not offer bfq yet, so it would try modprobe bfq first"
            missing = []
        else:
            loaded = ctx.ex.run(["modprobe", "bfq"], sudo=True)
            if loaded.ok and kind == "absent":
                wrote = _tee(ctx, modules, "bfq\n")
                if not wrote.ok:
                    failed = True
                    notes.append(
                        f"bfq is loaded now but not at the next boot: writing {modules} "
                        f"failed ({_why(wrote)})"
                    )
                    fixes.append(f"echo bfq | sudo tee {modules}")
            still = [d for d in missing if "bfq" not in sched(d)[1]]
            # The owner's command never truncates a modules file that is already there.
            kept = "" if kind == "absent" else f" ({modules} exists and is left as it is)"
            notes += [f"{d} is not on bfq and the kernel does not offer it{kept}" for d in still]
            if still:
                failed = True  # modprobe ran and the kernel still does not offer bfq
                tee = f" && echo bfq | sudo tee {modules}" if kind == "absent" else ""
                fixes.append(f"sudo modprobe bfq{tee}")
            missing = still
        todo = [d for d in todo if d not in missing]

    done: list[str] = []
    if todo and not ctx.dry_run:
        if not set(todo) <= have:
            body = "".join(_rule_line(d) for d in sorted(have | set(todo)))
            wrote = _tee(ctx, rules, body)
            if not wrote.ok or _read(ctx, rules) != body:
                reason = _why(wrote) if not wrote.ok else "it does not hold what was written"
                failed = True
                notes.append(f"{', '.join(todo)} not set: writing {rules} failed ({reason})")
                fixes.append(f"add the rule for {', '.join(todo)} to {rules} by hand")
                todo = []
        for d in todo:
            _tee(ctx, sysfs(d), "bfq\n")
            if sched(d)[0] == "bfq":  # the kernel's answer, not tee's exit code
                done.append(d)
            else:
                failed = True
                notes.append(f"{d} did not take bfq")
                fixes.append(f"echo bfq | sudo tee {sysfs(d)}")

    if notes:
        if done:
            notes.insert(0, f"bfq set on {', '.join(done)}")
        elif todo and ctx.dry_run:
            notes.insert(0, f"would set bfq on {', '.join(todo)}{trial}")
        return Step(
            name, "needed", "; ".join(notes), " && ".join(dict.fromkeys(fixes)), failed=failed
        )
    if todo and ctx.dry_run:
        return Step(name, "would-install", f"bfq on {', '.join(todo)}{trial}")
    if done:
        return Step(name, "installed", f"bfq on {', '.join(done)}")
    if on:
        return Step(name, "ready", f"bfq on {', '.join(on)}")
    if fixed:
        return Step(name, "ready", f"no choice of I/O scheduler on {', '.join(fixed)}")
    return Step(name, "ready", "no disk to set")
