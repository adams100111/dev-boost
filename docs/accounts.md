# `accounts` — sandbox-user management

`devboost accounts` is a **standalone CLI sub-app** for creating and managing self-contained,
resource-capped Linux users on Fedora and Ubuntu. It is not part of the declarative install
pipeline (`@register`, toposort, `install`/`verify`); it is imperative admin tooling with its own
reconcile loop.

Canonical design: `docs/superpowers/specs/2026-06-29-term-rename-and-accounts-sandbox-design.md`
(Part 2).

---

## Motivation

On a box with a default admin user (e.g. `ubuntu`), `accounts` carves out an extra account — such
as `dev` — that is walled off with its own RAM/CPU/process budget, an optional disk cap, and a
controlled privilege level. The user can be **disabled reversibly** or **deleted cleanly** in one
command without leaving residue across the system.

Concrete uses: a contained account for an untrusted workload, a long-running agent under a hard
cap, or a project-specific sandbox that can be torn down when a contract ends.

---

## Registry file — `/etc/devboost/users.toml`

State lives at `/etc/devboost/users.toml` (dir `0755`, file `0644`, root-owned). Override with
`DEVBOOST_USERS_PATH` (useful in tests or multi-machine setups).

### Schema

Each user is a TOML table under `[users.<name>]`:

```toml
[users.dev]
enabled = true                       # false = account locked; config retained
shell = "/bin/bash"                  # default /bin/bash
lock_shell = false                   # true → /usr/sbin/nologin (no interactive login)
linger = false                       # loginctl enable-linger (keep slice alive after logout)
privilege = "none"                   # none | full | nopasswd | allowlist
sudo_commands = []                   # absolute paths; only used when privilege = "allowlist"
ram = "4G"                           # MemoryMax for the user's systemd slice; null = unbounded
cpu = "50%"                          # CPUQuota; >100% spans multiple cores; null = unbounded
tasks = 200                          # TasksMax (max processes); null = unbounded
disk = "20G"                         # disk quota; null = unbounded; best-effort by filesystem
ssh_authorized_keys = ["ssh-ed25519 AAAA…"]
bootstrap_profiles = ["terminal"]    # dev-boost profiles to install for this user after create
```

### Field reference

| Field | Type | Default | Meaning |
|---|---|---|---|
| `enabled` | bool | `true` | `false` locks the account with `usermod -L`; config is retained for re-enable |
| `shell` | string | `"/bin/bash"` | Login shell passed to `useradd -s` |
| `lock_shell` | bool | `false` | When `true` the shell is forced to `/usr/sbin/nologin` |
| `linger` | bool | `false` | `loginctl enable-linger` keeps the user slice alive without an active session |
| `privilege` | string | `"none"` | One of `none / full / nopasswd / allowlist` — see Privilege tiers below |
| `sudo_commands` | list | `[]` | Commands for the `allowlist` privilege. Each is an absolute path with no `..` part, then its arguments separated by single spaces. `,`, `\`, `!`, `=`, `:`, `#`, a line break and the word `ALL` are refused, because sudoers reads them as more, or less, than this one command. A stored entry that breaks the rule is reported as unusable until it is fixed, and so is an `allowlist` entry with no command: nothing is applied from it |
| `ram` | string \| null | `null` | RAM cap, e.g. `"4G"`, `"512M"`. `MemoryHigh` is auto-derived at ≈90%; `null` = unbounded |
| `cpu` | string \| null | `null` | CPU quota, e.g. `"50%"`, `"200%"` (multi-core). `null` = unbounded |
| `tasks` | int \| null | `null` | Max concurrent processes (`TasksMax`). Must be a positive integer; `null` = unbounded |
| `disk` | string \| null | `null` | Disk quota, e.g. `"20G"`. Best-effort by filesystem — see Disk quota below |
| `ssh_authorized_keys` | list | `[]` | Public keys written to `~/.ssh/authorized_keys` (`0600`) |
| `bootstrap_profiles` | list | `[]` | dev-boost profile names installed for the user via `--with-profile` |
| `containers` | string | absent | Written only by `devboost runner`, for a runner account: the Docker mode it was asked to have, `none` or `root-daemon` (see [runner.md](runner.md), "Running it again"). The other `accounts` commands keep it as it is and act on nothing in it. Any other value makes the entry unusable until it is fixed |
| `docker_group_added` | bool | absent | Written only by `devboost runner`, as `true`, once it has added the account to the `docker` group or found it there under `containers = "root-daemon"`. From then on an account that is out of the group was taken out by its owner, and a run without `--containers root-daemon` keeps it out. Absent means the add was never done, and a run finishes it (see [runner.md](runner.md), "Running it again"). The other `accounts` commands keep it as it is |

**Size format:** `ram` and `disk` accept a numeric value with a unit suffix — `K`, `M`, `G`, `T`
(with optional `i`/`B`), e.g. `"4G"`, `"512M"`, `"1.5T"`. Plain integers (bytes) are also
accepted. `cpu` must be a whole-number percentage, e.g. `"50%"`.

---

## Privilege tiers

| Tier | Effect |
|---|---|
| `none` | Not in admin group; no sudoers drop-in |
| `full` | Added to admin group (`wheel` on Fedora, `sudo` on Ubuntu — auto-detected); stock group rule grants sudo with password |
| `nopasswd` | Admin group **plus** a drop-in: `<user> ALL=(ALL) NOPASSWD: ALL` |
| `allowlist` | No admin group; drop-in: `<user> ALL=(ALL) NOPASSWD: <cmd1>, <cmd2>, …` (absolute paths from `sudo_commands`) |

The admin group is detected at runtime via `getent group wheel` (Fedora) or falls back to `sudo`
(Ubuntu). Any sudoers drop-in is written via a stage→`visudo -cf`→atomic-mv sequence; a malformed
drop-in aborts the reconcile rather than breaking `sudo` system-wide. Drop-in files are named
`/etc/sudoers.d/devboost-<user>` (dot-free, so sudoers does not silently skip them).

---

## Resource caps

### RAM, CPU, tasks — systemd slice (reliable)

Caps are written to `/etc/systemd/system/user-<uid>.slice.d/50-devboost.conf` and pushed onto
the live slice immediately via `systemctl set-property` — no re-login required:

```ini
[Slice]
MemoryHigh=<≈90% of ram>   # soft limit — throttles before hitting the hard cap
MemoryMax=<ram>            # hard cap
CPUQuota=<cpu>             # e.g. 50% or 200% for multi-core
TasksMax=<tasks>           # max concurrent processes
```

Only the knobs that are set in `users.toml` appear in the file. These caps apply whenever the
user has processes; `linger` only controls whether the slice stays alive between sessions.

**These caps are reliable on both Fedora and Ubuntu (cgroup v2).**

### Disk quota — best-effort by filesystem

Disk containment depends on the filesystem hosting the user's home directory:

| Filesystem | Behaviour |
|---|---|
| **btrfs** (Fedora default) | Home is a dedicated subvolume; `btrfs quota enable` + `btrfs qgroup limit <size> <home>`. **Reboot-free.** |
| **ext4 / xfs** | Enforced only if quota is already active on the mount (detected via `quotaon -pu`). If active, `setquota` is used (the `quota` package is auto-installed if missing). If **not** active, the cap is **skipped** with a message: add `usrquota` to the mount options in `/etc/fstab` and reboot to enable. |
| Other (overlay, tmpfs, zfs, nfs, …) | **Skipped** with a message: `"disk quota unsupported on <fstype>"`. |

A missing or skipped disk cap is **non-fatal** — the create/apply succeeds with a warning. The
compute caps (RAM/CPU/tasks) are the reliable containment boundary; storage is best-effort.

---

## Commands

### `accounts create [NAME]`

Create a managed user. With `NAME` omitted (or with `--interactive`) an interactive
`questionary` form is shown. With a name, all limits are set via flags (unset = unbounded).

The interactive form ends with an optional, **nothing-checked-by-default** toolchain picker
(`terminal` / `devtools`) that maps to `--with-profile`; skip it (Enter) for a bare account.
When a user is created with no toolchains, a hint prints the follow-up command
(`devboost install terminal devtools`) so provisioning stays a deliberate, re-runnable step.

```
devboost accounts create dev \
  --ram 4G \
  --cpu 50% \
  --disk 20G \
  --tasks 200 \
  --privilege nopasswd \
  --ssh-key 'ssh-ed25519 AAAA…' \
  --with-profile terminal
```

Key flags:

| Flag | Default | Meaning |
|---|---|---|
| `--ram TEXT` | (none) | RAM cap, e.g. `4G` |
| `--cpu TEXT` | (none) | CPU quota, e.g. `50%` |
| `--disk TEXT` | (none) | Disk quota, e.g. `20G` |
| `--tasks INT` | (none) | Max processes |
| `--privilege TEXT` | `none` | One of `none / full / nopasswd / allowlist` |
| `--sudo-cmd TEXT` | (none) | Repeatable; one command for the `allowlist` tier, checked by the `sudo_commands` rule above |
| `--shell TEXT` | `/bin/bash` | Login shell |
| `--lock-shell` | off | Force shell to `/usr/sbin/nologin` |
| `--linger` | off | Enable loginctl linger |
| `--ssh-key TEXT` | (none) | Repeatable; public key added to `authorized_keys` |
| `--with-profile TEXT` | (none) | Repeatable; bootstrap profile(s) installed after create |
| `--no-apply` | off | Write config only; skip reconcile |
| `--adopt` | off | Accept an existing unmanaged account into the registry |
| `--interactive` | off | Force the interactive form even when NAME is given |

The entry is written to `users.toml` first, then reconciled (unless `--no-apply`). The account
must not already be in the registry; if the OS account exists but is unmanaged, `--adopt` is
required.

### `accounts list`

Print a Rich table of all managed users and their declared caps:

```
devboost accounts list
```

Columns: `user`, `enabled`, `ram`, `cpu`, `tasks`, `disk`, `privilege`.

### `accounts edit NAME`

Open a prefilled interactive form for an existing managed user, then re-apply:

```
devboost accounts edit dev
```

### `accounts disable NAME`

**Reversible lock.** Runs `usermod -L --expiredate 1` to prevent login, ends the account's
sessions, kills its processes (its slice, its uid and its subordinate uids, as described
under `accounts apply`) and waits until none is left (the command fails if one
survives), and flips `enabled: false` in `users.toml`. All limits and privilege config are
retained so `enable` can restore the account exactly.

```
devboost accounts disable dev
```

### `accounts enable NAME`

Unlock and re-apply a previously disabled account. If an earlier `disable` or `apply`
could not end the account's processes (the file `kill-pending-<name>` next to `users.toml`
says so), the account stays locked until they are ended, and is unlocked only then.
`enable` opens the account whatever lock it had before dev-boost locked it. Setting
`enabled = true` in `users.toml` and running `accounts apply` opens only the lock that
`disable` took: a password lock or an expiry date the account had before stays:

```
devboost accounts enable dev
```

### `accounts passwd NAME`

Set or reset a managed user's **login password** (prompted twice; never written to
`users.toml`). Needed before `--privilege full` (password-prompted sudo) is usable:

```
sudo devboost accounts passwd dev
```

Run as **root** — `chpasswd` requires privilege, and you can't reset the password of an
account whose sudo you're locked out of. Passwords are deliberately kept out of managed
config (FR-014); this is an imperative action, not persisted state.

### `accounts delete NAME [--purge]`

Full teardown, in this order: write the kill marker and lock the account, remove the
sudoers drop-in and the admin-group membership, end its sessions and kill its processes
until none is left, `userdel -r` (the account must be gone), and only then remove the
slice drop-in and the disk quota and drop the entry from `users.toml`. If a step fails the
command fails: the account stays in `users.toml`, locked, capped and without sudo, and
`delete` can be run again; `apply` or `enable` instead ends its processes and unlocks it.
If `userdel` removes the account but ends with an error (it could not remove the home),
the clean-up is still done and the command ends with what `userdel` said.

```
devboost accounts delete dev          # full teardown; leaves any UID-owned files outside home in place
devboost accounts delete dev --purge  # sweeps orphaned UID-owned files on the root filesystem
```

`--purge` runs `find / -xdev -uid <uid>` (does not cross filesystem boundaries; skips
pseudo-filesystems) and removes what it finds, guarding against UID-reuse leaks after deletion.

### `accounts apply [NAME]`

Reconcile all managed users, or a single named user, against the current `users.toml`. Idempotent:
safe to re-run at any time to converge drift. A user that fails (a bad entry, a failed
command, a failed profile install) is reported by name; the others still run, and the
command exits non-zero.

`apply` also removes a `devboost-<name>` sudoers drop-in whose `#uid` no longer belongs to
that managed name (the account was deleted outside dev-boost and the uid may be reused),
and says so. `accounts create`, `devboost runner` and `devboost brain` do the same before
they apply their account.

When `apply`, `edit` or a re-run takes a right away (an admin group, the sudo rule), the
account's sessions and processes are ended before anything runs as it, and the command
says so. The account is removed from every admin group the host has (`wheel` and
`sudo`); if it is still in one afterwards the command fails. For `privilege = "none"`,
sudo is then asked what the account may still run (`sudo -l -U <name>`), and anything it
lists is reported; `accounts create` (with or without `--adopt`), `devboost runner` and
`devboost brain` ask on every run, whether a right was removed or not.

Before the kill the account is locked and its caps are set. The kill covers its systemd
slice (`user-<uid>.slice`, which holds what it started through sudo), every process with
its uid, and every process under its subordinate uids (`/etc/subuid`); root lists the
processes itself and goes on only when none is left. The account is unlocked after a
clean kill, and only if it is enabled. If the kill does not finish, the command fails
and the account stays locked, capped, without the rights and in `users.toml`; the file
`kill-pending-<name>` next to `users.toml` makes the next `apply` or re-run kill again
even when it removes nothing.

```
devboost accounts apply        # all users
devboost accounts apply dev    # one user
```

---

## Bootstrap (`--with-profile`)

When `bootstrap_profiles` is set (or `--with-profile` is passed to `create`), dev-boost installs
the named profiles **as the new user** immediately after the account is created. This uses a
`DemotingExecutor` that wraps the real executor: privileged commands (`sudo=True`) run directly
(the process is already root), while unprivileged commands are demoted via `sudo -u <user> -H`.
The entire existing module catalog installs correctly for the new user with no per-module changes.

That in-process path **trusts the account's home**: the modules' own file reads and writes
happen in root's process inside a directory the account owns, so it is only for an account
whose contents you control. `accounts create --with-profile` on a **new** account uses it
and prints a warning. With `--adopt` on an account that already exists, the profile is
installed isolated (below), because that home already holds files root did not put there;
a profile with a module that needs root then stops with that module named.

An account that runs code its owner does not control (`devbrain`, a runner account) is
bootstrapped **isolated** instead: the whole module phase runs in a child process that has
become the account (groups, gid, uid; no way back to root; a clean environment; its own
session; no terminal). Root's process keeps its own `HOME`, reads nothing from the account's
home, and takes only the child's exit status; the child's output is shown cleaned and
capped. Consequences:

- The account's part runs in one root process. `devboost runner` and `devboost accounts`
  are run as root; `devboost brain` is run as you and starts that one process with sudo.
- The process runs in a scope of the account's systemd slice (so its caps apply and root
  can kill everything it started), with `no_new_privs`, for at most 30 minutes
  (`DEVBOOST_BOOTSTRAP_TIMEOUT`, in seconds). The account's home must sit under
  directories only root controls.
- Only environment variables declared by the modules of that plan (`env_names` on the
  module) are passed to it.
- A module that asks for root there fails with a message naming the module and the command:
  it is a host-level step, installed on the host first. A module's own root step goes in
  its `host_setup()` hook, which root runs before the account's process starts.
- The account must be able to read dev-boost's own files. A source checkout in a private
  home is refused with the path named; keep it somewhere like `/opt`. The frozen binary
  that `get.sh` puts under your own home needs no step from you: root copies it to
  `/opt/devboost/devboost-<version>` (root-owned, mode 0755, replaced atomically, other
  versions removed) and the account's part runs from that copy. Before the copy is run,
  and before an identical copy from an earlier run is reused, it is checked: a regular
  file owned by root that nobody else can write, under directories owned by root that
  nobody else can write. A copy that fails is written again; if it still fails (for
  example `/opt` belongs to somebody else) the command stops and never runs it.
- NVIDIA modules are never auto-added to an account's plan.

Example: `--with-profile terminal` provisions the account and installs ~32 terminal/shell tools
into the user's home in one step.

---

## Idempotence and safety guarantees

- **Registry-scoped:** only users listed in `users.toml` are touched. Accounts not in the
  registry (`root`, `ubuntu`, etc.) are never modified.
- **Owns only its artifacts:** the admin-group membership bit, the `devboost-<user>` sudoers
  drop-in, the `50-devboost.conf` slice drop-in, and the quota/subvolume. Unrelated group
  memberships (e.g. `docker`) are not touched by `accounts`; `devboost runner` manages
  the `docker` group of its own accounts.
- **No transactional rollback:** a partially-applied user stays partially applied. Re-running
  `apply` converges the remainder. This matches the engine's best-effort install semantics.
- **Fatal on structural failures** (user creation, privilege application, slice write): the
  reconcile aborts and reports the failing command. Disk quota failures are non-fatal (warn and
  continue).

---

## Cross-distro notes

| Aspect | Fedora | Ubuntu |
|---|---|---|
| Admin group | `wheel` | `sudo` |
| `useradd` | `-m -s <shell>` always passed | Same (`-m -s` required; Ubuntu defaults to no home and `/bin/sh`) |
| Disk quota (default fs) | btrfs — reboot-free subvolume qgroup | ext4 on root — usually needs `usrquota` mount + reboot |

Everything else (systemd slice, sudoers.d, shadow-utils lock/unlock) is identical between distros.
