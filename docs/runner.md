# `devboost runner`: set a machine up as a runner

`runners` (a separate tool) runs commands and coding agents on other machines over SSH. It
uses whatever machine and account it is given and sets up neither. `devboost runner` does
both on a Linux machine, in one command: it installs what the machine needs and creates a
dedicated account for the jobs, capped, without sudo, holding only what a job needs.

On a fresh machine, one line:

```bash
curl -fsSL https://raw.githubusercontent.com/adams100111/dev-boost/main/scripts/get.sh | bash -s -- runner [flags]
```

It installs `devboost`, then runs `sudo devboost runner [flags]`. sudo asks for your
password once. With `devboost` already installed:

```bash
sudo devboost runner --dry-run   # print what it would do; changes nothing
sudo devboost runner             # do it
```

Run it as root. Without root it stops at once, before it reads or saves anything
(`--dry-run` and `--no-apply` do not need root; a dry run without root shows the same
rows as one with it). It runs on Linux only (the Fedora, Debian/Ubuntu and Arch
families, x86_64 and arm64). On macOS it stops with one line.

A machine without `sudo` (a root login, for example Debian installed with a root
password) works too: run `devboost runner` as root. No step needs the `sudo` program
there. The one-line installer prints the `su -c '...'` line to run instead.

dev-boost stays optional for `runners`: this is the one-command way to get a runner if
you already use dev-boost.

## What it installs on the machine

| Step | What it does when the machine has none |
|---|---|
| Nix | Installs Determinate Nix with its installer: multi-user, with its daemon, flakes on |
| Docker | Installs the Docker engine, enables and starts it. Skipped when the account's containers mode is `none` |
| Disk scheduler | Puts the disks under the account's home and Docker's data on BFQ, now and at every boot. Docker's data is where `data-root` in `/etc/docker/daemon.json` says, else `/var/lib/docker`; the daemon itself is never asked. A `daemon.json` that is a link is followed only when the link, its directory and the directory of what it names are root's alone (a `..` in the link is walked as the kernel walks it, never shortened in the text); otherwise the row says why it was not used |
| Tailscale | Installs Tailscale and signs in: unattended with `TAILSCALE_AUTHKEY` in the secrets bundle, otherwise it runs `tailscale up --ssh` and you open the link it prints. This step is last, because it can wait for you |
| Account | Creates the capped account and installs its profile (see "What the account is") |
| Git key | Makes an SSH key for the account, in the account's own home, and prints the public half |
| Nix trusted users | Checks that the account is not a Nix trusted user (that would make it root). Only a check |

`runners add` then installs the user-level tools itself, through that Nix: flakes,
devenv, git and jq.

### The one rule

The machine may already run something that matters. So for every step:

- **absent**: it is installed;
- **present and working**: it is reported, and nothing is done;
- **anything else** (stopped, signed out, half installed, set up another way): it is
  reported with the command for you to run. It is never changed.

Nothing that was already on the machine is restarted, reconfigured, upgraded, enabled or
started. Package installs made by this command restart no running service.

On Debian and Ubuntu every package install this command makes itself is simulated first
(`apt-get install -s`): Docker, the OpenSSH client, the library Node needs. It is not
run if it would upgrade or remove a package the machine has, or configure one that an
earlier install left half configured (that can start its service). The row then says
which install was refused and why, with the command for you to run. Tailscale's own
install script is the exception: it runs its own `apt-get install`, which this command
cannot simulate.

On Arch the package database is never synced by this command: `pacman -Sy` without a
full upgrade breaks a rolling system. If a `pacman -S` install fails with a 404, the
database is older than the mirrors. `sudo pacman -Syu` brings it up to date; it upgrades
the whole system, so it is your step, never this command's.

### A second run

For Nix, Docker, Tailscale and the disk scheduler a second run changes nothing: each is
found and reported.

For the account a second run applies its own settings again. Nothing of yours is
changed, and what is already in place is mostly left alone, but these commands run each
time:

- `users.toml` (the registry) is written again;
- dev-boost's own sudoers file for the account is removed again (no sudo) or written
  again (a sudo tier); stale `devboost-<name>` sudoers files are looked for;
- the account's caps are set again with `systemctl set-property`. The slice drop-in
  (`/etc/systemd/system/user-<uid>.slice.d/50-devboost.conf`) is written, and
  `systemctl daemon-reload` is run, only when its content changed;
- linger is turned on again (`loginctl enable-linger`);
- `~/.ssh/authorized_keys` of the account is written again from the stored list, by a
  process that has become the account;
- on Debian and Ubuntu `/etc/apt/apt.conf.d/99-devboost-lock-timeout` is written again
  and `apt-get update` is run;
- the profile's modules run again as the account; each skips what is already in place.

### What a fresh install changes on the machine

Only where this command installed the thing itself:

- Docker turns on IP forwarding at its first start, and drops forwarded packets it does
  not own. This applies only where forwarding was off before.
- A fresh Docker install adds Docker's package source. On Debian and Ubuntu: the key
  `/etc/apt/keyrings/download-docker-com.asc` (fetched as Docker serves it; no `gpg` is
  needed) and `/etc/apt/sources.list.d/download-docker-com.list`, then `apt-get update`.
  `/etc/apt/keyrings` is made only where there is none; one that exists keeps its mode.
  A source that an earlier `devboost install` wrote is left as it is. On the Fedora
  family: `/etc/yum.repos.d/docker-ce.repo`, and the package `dnf-plugins-core` when it
  is missing. If the install is refused or fails, the files this run added are removed
  again. Arch installs Docker from its own repositories.
- A fresh Docker install on Debian and Ubuntu is simulated first (see "The one rule").
  On the Fedora family dnf has no way to refuse an upgrade, so an upgrade of a
  dependency during a fresh Docker install cannot be ruled out there; the checks for an
  existing containerd and runc (which stop the install) are the protection.
- A fresh Docker is enabled and started (`systemctl enable --now docker.service`).
- A fresh Tailscale install is done by Tailscale's own script. It adds Tailscale's
  package source (on Debian and Ubuntu `/usr/share/keyrings/tailscale-archive-keyring.gpg`
  and `/etc/apt/sources.list.d/tailscale.list`; on the Fedora family a `tailscale.repo`
  through `dnf config-manager`), runs `apt-get update` and its own package install,
  and enables and starts `tailscaled`.
- A fresh Tailscale sign-in accepts the tailnet's DNS settings by default.
- The Nix installer installs Determinate Nix with its daemon.
- The disk scheduler: the udev rule file `/etc/udev/rules.d/60-runners-ioscheduler.rules`
  is written, and the scheduler of those disks is set now. Where the kernel does not
  offer BFQ yet, `modprobe bfq` is run and `/etc/modules-load.d/runners-bfq.conf` is
  written so the module loads at every boot. The rule names disks by their kernel name
  (`sda`, `nvme0n1`). A kernel name can change across reboots.
- The OpenSSH client package is installed when the machine has no `ssh-keygen` (the
  account's git key needs it).
- When `devboost` is the single-file binary, a copy of it is put at
  `/opt/devboost/devboost-<version>` (see "What the account is").
- On Debian and Ubuntu, `/etc/apt/apt.conf.d/99-devboost-lock-timeout` is written: apt
  waits for another apt run to finish instead of failing. `apt-get update` is run.
- The account's caps: the drop-in
  `/etc/systemd/system/user-<uid>.slice.d/50-devboost.conf`, a `systemctl
  daemon-reload`, and `systemctl set-property user-<uid>.slice`.
- A rootless Docker that one user runs for themself is not detected, and not touched.

### A `/tmp` that cannot run programs

The Nix installer is downloaded to a temporary directory and started from there. On a
machine whose `/tmp` is mounted `noexec` that fails, and the `nix` row says so. Give the
command another temporary directory:

```bash
sudo env TMPDIR=<directory> devboost runner
```

The directory must be root-owned, writable by nobody else, able to run programs, and
other users must be able to enter it (mode `755`). Every directory above it must be
root-owned and writable by nobody else too. Such a `TMPDIR` (or `TEMP`, `TMP`) is kept
for every step. Any other value is dropped, as before: a directory somebody else can
write is no place for what root downloads and runs. The command says so once, with the
variable, its value and the reason (`TMPDIR=/home/you/tmp (/home/you does not belong to
root)`).

### Telemetry

The Nix installer's own report is turned off for the install. The Determinate Nix
daemon it installs has its own telemetry, which this command does not change: that is
your choice. Determinate documents the off switch, the environment variable
`DETSYS_IDS_TELEMETRY=disabled` for the daemon:
<https://docs.determinate.systems/guides/telemetry>.

### A step that fails

A step that fails does not stop the others. The steps that do not need it still run, the
table at the end says which step failed and why, and the command exits with status 1.
When the account step fails, the steps that need the account (the git key, the trusted
check, the disk under its home) are not tried.

"Failed" means this run tried to change something and it did not take: an install that
errored, a file that could not be written, a disk that did not take the scheduler, a
key that could not be made. The command then exits with status 1 even though the row
reads `still needed`. Something that was found and left alone, an install that was
refused before it was tried, and a sign-in that waits for you are not failures: the row
says what is still yours to do and the status is 0.

If the account was created but could not be added to the `docker` group, the `account`
row says it is ready and that the add failed. The steps that need the account still
run, and the command exits with status 1. Run it again to finish the add.

If apt refused to install the package the profile needs (`libatomic1`), because that
would upgrade or remove something the machine has, the `account` row reads `still
needed`: the account exists with its caps and rights, its profile is not installed, and
the next line is your command (`sudo apt-get install libatomic1`). This is not a
failure: the status is 0. The git key, the trusted check and the other steps still run.
Run the command again after the install.

A Docker installed as a snap has no `docker` group. The account is then not added to
any group, and the `account` row says the account cannot use Docker: only root can
reach that Docker's socket. The group is not created for you.

### What it prints at the end

One line per item: `nix`, `docker`, `io-scheduler`, `tailscale`, `account`, `login`,
`git-key`, `nix-trusted`. Each is `ready` or `still needed:` with the reason, and your
command on the next line when there is one:

```
  nix: ready (multi-user (daemon socket present))
  docker: still needed: Docker is installed but not running; left as it is
      sudo systemctl enable --now docker.service
```

A Docker that is already on the machine is only looked at, and nothing is started to
find out: the socket is never connected to, because that would start a socket-activated
Docker.

| What is found | The `docker` row |
|---|---|
| `docker.service` (or the snap's `snap.docker.dockerd.service`) is active | `ready` |
| that service is in the `failed` state, whatever `docker.socket` says | `still needed: Docker is installed but its service failed to start`, with `journalctl -u docker.service -n 50` to see why, and `sudo systemctl start docker` (`sudo snap start docker` for the snap) |
| the service is at rest (`inactive`) and `docker.socket` is active | `ready`: Docker starts on first use. A service in any other state (`activating` after a crash) is not at rest, and the row names the state |
| no unit is active, `/run/docker.sock` is a real socket (not a link) and a `dockerd` of root's is running (a machine without systemd) | `ready` |
| anything else | `still needed: Docker is installed but not running`, with `sudo systemctl enable --now docker.service` where that unit exists |

A socket file alone is not a running Docker: a daemon that could not start leaves it
behind. The account joins the `docker` group only when the row is `ready`.

`login` is ready when the account has an authorized key or Tailscale SSH is on and
running. Then come the account's public key and the two commands for your own machine.

## What stays by hand

dev-boost does none of these, and never will: it copies no credential and signs in
nowhere for you.

1. **The logins.** Sign in to each agent CLI as the account (`claude auth login`,
   `codex login --device-auth`), and open the Tailscale link when the command shows one.
2. **The deploy key.** Add the public key the command prints to each project the account
   should read, as a read-only deploy key, one per project. Never add it to your own
   account: the key belongs to the runner account, which runs code you did not write.
3. **On your own machine**: `runners add <name> <account>@<host>`, then
   `runners doctor <name>`. The command prints both with this machine's name filled in.

Then review the caps: `devboost accounts edit <name>`.

## A machine you already use

The command is safe on a machine where `runners` jobs run today as your daily user. It
fills in what the machine lacks and creates the separate account beside that user. It
never takes over your user: the name of the account you run the command as is refused,
and so is any account that already exists (see "An account that already exists").
Moving your runners to the new account is a later step, one machine at a time, with
`runners add <name> <account>@<host>`.

## What the account is

- **A user account**, named `runner` unless you pass `--name`. It has no sudo and is in no
  admin group. Its systemd slice caps memory, CPU and the number of processes. Linger is
  on, so a job started over SSH keeps running after the connection closes.
- **Your SSH keys** in its `~/.ssh/authorized_keys`: the keys you pass with `--ssh-key`,
  or else your own `~/.ssh/*.pub`. "Your own" is the user who ran `sudo`, found by uid in
  the passwd database, not root and not `$HOME`. With no key at all the account is still
  created. The `login` line at the end then says whether Tailscale SSH lets you in, and
  if it does not, prints the command that adds a key.
- **The `runner` profile**, installed in the account's own home. `devboost list runner`
  prints its modules. In short:
  - Claude Code and Codex. Claude Code is installed with its native installer, which
    puts the binary at `~/.local/bin/claude`.
  - Your agent rules and skills (`agent-config`): the agent part of the dotfiles, without
    the shell, prompt and editor setup of a workstation.
  - `runner-account-config`: both CLIs are **pinned** to the versions in `catalog.toml`
    and their own updating is turned off, so every runner account runs the same versions.
    The "finishing a development branch" rule is replaced by a runner version: commit,
    push, report, never merge.
  - No plugins, MCP servers, language servers, editors or terminal multiplexer.

For the profile, one more package is installed at host level, by root, when it is
missing: the library Node needs to start (`libatomic1` on Debian and Ubuntu, `libatomic` on Fedora; Arch has it in
its base system). Without it Node cannot be installed on a minimal Ubuntu arm64. If Node
still cannot be installed, the command now fails at that step and says so, instead of
going on and failing later with "npx not found".
The command never signs in to an agent CLI, never copies a login, and never installs or
registers `runners`.

Root's part (the account, its caps, its sudo and group rights, linger) is done first.
Then the profile's modules are installed **as the account**: that phase runs in a
separate process that has become the account and cannot go back to root. That process:

- runs in a scope of the account's own systemd slice (`user-<uid>.slice`), so the
  account's caps hold it and everything it starts, and root kills the whole scope when
  the phase ends, times out or is interrupted. On a host without systemd the command
  says so: the caps do not apply there and only the process group is killed;
- cannot gain rights through a set-uid program (`no_new_privs`);
- gets only the environment variables the modules of its own plan declare; the `runner`
  profile declares none;
- has 30 minutes. Set `DEVBOOST_BOOTSTRAP_TIMEOUT` (seconds) for a slow machine.

The home directory must sit under directories that only root controls. Otherwise the
profile is not installed: the account step fails and names the directory. The account
exists by then, with its caps and without its profile. The steps that do not need the
account still run, the disk under that home is not looked at, and the command exits
with status 1.

If `devboost` is the single-file binary in your home (where `get.sh` puts it), root
first copies it to `/opt/devboost/devboost-<version>` (root-owned, readable by all).
The command then replaces itself with that copy, with the same arguments: the same
process and terminal, so Ctrl-C and the exit status are the copy's own. The copy starts
in `/`, not in the directory you were in; a relative `--root` is made absolute first.
Every step, the account's part included, then runs from a file only root can replace.
Every refusal comes before the copy is written. A dry run and `--no-apply` copy nothing. Copies of other
versions are removed. The copy is checked before it is run or reused: only root may be
able to write it or any directory above it, otherwise it is written again or refused.

## When a right is taken away

Whenever a run removes the account from a group (an admin group, `docker`) or removes its
sudo rule, root also ends the account's sessions and kills its processes, before anything
runs as the account. A process that was started with the old right would otherwise keep
it. The command says which rights went and that the processes were ended. This applies to
a re-run, to `--adopt`, and to `devboost accounts edit` and `apply`.

The order is fixed. The rights are removed, the account is locked (no login of any
kind) and its caps are set, and only then are its processes killed:

- its whole systemd slice (`user-<uid>.slice`), which also holds anything it started
  through sudo and that still runs as root in its session;
- every process with its uid, effective or real;
- every process under one of its subordinate uids (`/etc/subuid`), which is what its
  rootless containers run as.

Root then lists the processes itself and goes on only when none of these is left. The
account is unlocked after that, and only if it is enabled. The unlock opens the lock
this sequence took and no more: an enabled account that you had locked yourself
(`usermod -L`, an expiry date) is left as locked as it was found. A locked password
is one with a hash behind the `!`. An account with no password at all (key-only: `!`,
`!!` or `*` in its shadow entry) is not one you locked: the sequence sets and clears
only its expiry date, leaves that field as it is, and says nothing about a lock.
What was found is written in the marker below by the run that starts the sequence, so a later run that
finishes it puts the same state back, except for what you changed by hand in the
meantime: a password you unlocked stays open, and an expiry date other than the one
this sequence sets is kept as it is. Whenever a lock or an expiry date is kept, the
command says so. A marker that does not say what was found (cut short by a full disk,
or written by an older build) is never read as "the account was open": the account
stays locked and the command names `devboost accounts enable <name>`, which opens the
account whatever was found. The lock of `devboost accounts disable` is dev-boost's own:
what the account had before it is kept next to `users.toml` (`disabled-<name>`), so
that lock is never taken for yours. When you enable the row again by hand in
`users.toml`, the next apply or re-run opens that lock (and only that one) with the
same sequence, so it ends the account's sessions and jobs, and says so first, as a
warning: `it was disabled by dev-boost and its row says enabled: the lock dev-boost's
disable took is opened; this ends its sessions and jobs`. When you had locked the
account yourself before the disable, the line adds that your own lock is kept and the
account stays locked.
If the account's lock state cannot be read when a sequence starts, the run stops with
nothing changed, also when a marker or a `disabled-<name>` record is there: what it
says is not put back without knowing what you changed since. If a process survives for 30
seconds the command fails: the account stays locked, capped and without the rights, it
stays in `users.toml`, and a marker next to `users.toml` (`kill-pending-<name>`, root's)
makes the next `devboost runner` or `devboost accounts apply` kill again, even when that
run removes nothing.

The marker is written before the first right is removed and is removed last, after the
unlock. So a run that fails or is interrupted at any point in between (the caps cannot
be set, the unlock fails, Ctrl-C) is finished by the next run: lock, caps, kill, unlock.
When a step after the lock fails (the caps cannot be set), the kill is still done in
that same run; the account stays locked and the run fails with that step's error.

The account is removed from every admin group the machine has (`wheel` and `sudo`), and
its groups are read again afterwards: if it is still in one, the command fails.

On every `devboost runner` run, when the account should have no sudo, root asks sudo
itself (`sudo -l -U <name>`) and warns with what it answers if a rule from somewhere
else (another sudoers file, a group, LDAP) still gives the account sudo. dev-boost does
not remove such a rule; you do. On a machine that has no `sudo` at all, the command
says so: no account has sudo rights there. Before the account is applied, the command also removes
any `devboost-<name>` sudoers file whose uid no longer belongs to that name (see
[accounts.md](accounts.md), `accounts apply`): a new account can be given such a uid.

## An account that already exists

If an account of that name exists and dev-boost does not manage it, the command stops
before changing anything:

```
runner: <name> already exists on this machine and is not managed by dev-boost. It was left untouched. Pick another --name.
```

Pick another name. That is the answer for any account somebody uses.

`--adopt` exists for an account nobody uses any more. It takes the account over: it ends
that account's sessions and jobs (see "When a right is taken away") and sets its sudo
and docker rights to what this command line asks for. With `--privilege none` it is
removed from the admin group (`wheel` or `sudo`) and dev-boost's sudoers file for it is
removed; with `--containers none` it is removed from the `docker` group. With
`--containers` left out it keeps the Docker access it has, and gains none. Any sudo it
still has from elsewhere is reported. It is never for a daily user.

Three more refusals, all before anything is changed:

- the name of the account you run the command as (the user who ran `sudo`, or root in a
  root login). The runner account must never be the one that owns your files and the
  installed `devboost`; `--adopt` does not change this;
- a name that dev-boost already manages for something else (for example `devbrain`);
  `--adopt` does not change this;
- `root`, or any system account (a uid below the system's `UID_MIN`).

## Running it again

Running the command again on an account it created updates that account; `--adopt` is not
needed. **A flag you leave out keeps what the account already has. A re-run never raises
a cap and never widens a right you did not type.** Changed values are printed
(`ram 14G -> 8G`).

"What the account has" is read from the machine, not from the stored row: its groups,
and its sudoers drop-in (`/etc/sudoers.d/devboost-<name>`). The rule for sudo rights on
an account that exists:

| The machine, compared with the stored row | A run without `--privilege` / `--sudo-cmd` | A run with the flag typed |
|---|---|---|
| has more (a command added to the drop-in's line or left by an interrupted run, an admin group added by hand, a row narrowed with `--no-apply`) | narrows it to the row, and says so first | sets what was typed |
| has less (you took the account out of `wheel` or `sudo`, deleted its drop-in or a command in it) | keeps the narrower state and names the flag that puts it back | puts it back |
| the same | changes nothing | sets what was typed |
| has a drop-in that is not dev-boost's own line (see below) | leaves the file exactly as it is, says so and names the flag | replaces it (removes it for `none` and `full`), and ends the account's sessions and jobs |
| has the account out of the `docker` group, stored mode `root-daemon`, and the account has been in the group since that mode was stored (you took it out) | keeps it out and names `--containers root-daemon` | `--containers root-daemon` puts it back |
| has the account out of the `docker` group, stored mode `root-daemon`, and it was never added (Docker was not ready on the earlier run) | adds it once Docker is ready, and says so first | `--containers root-daemon` adds it |

What the drop-in grants is read only from the one line dev-boost itself writes, and
only when that line is the whole file: `#<uid> ALL=(ALL) NOPASSWD: <commands>` for this
account's uid (or the same line with the account's name, which 1.4.0 wrote), the
commands being `ALL` or stored-style commands separated by `, `. A file with a comment,
a second line, another user, host or run-as user, or anything else is never read as
"what the account already has": a line you commented out is not written back as a live
rule. A run without the flag leaves such a file untouched. For an account without a
sudo tier, the run still reports what sudo itself says the account may run.
A drop-in that already holds exactly the line to write is not written again. One that
grants the same commands in another form (by name, in another order) is written in the
current form, and the run says so first: `sudo rule rewritten in its current form;
same rights`. Nothing is ended for it.

Whether the account "has been in the group" is kept in its row (`docker_group_added`),
written when a run adds it to the `docker` group or finds it there. A row from before
this was stored and an account that is not in the group counts as "never added".

So `devboost runner --privilege full --no-apply` followed by a plain `devboost runner`
does not give an account that exists `full`: the second run needs the flag too, and the
first one says so. The same holds for a run with the flag that was interrupted before
the right was given: type the flag again. An account that does not exist yet gets the
whole stored row.
`devboost accounts apply` is not bound by this: it sets what `users.toml` says. When it
replaces or removes a drop-in that is not dev-boost's own line, it treats that as a right
that may have gone and ends the account's sessions and jobs.

A sudoers file `devboost-<name>` that names a uid its account no longer has is removed
before the account is applied (the uid may be given to another account). The dry run
and the real run say so with a line of its own; nothing is ended for it. Only a file
that is dev-boost's own line for that uid, and nothing else, is removed: one that
starts with such a uid and holds anything more (a second rule, a comment) is left as it
is, and the real run names it for you to check.

A re-run can take a right away without a flag: an account whose stored mode is
`containers = "none"` and that somebody added to the `docker` group by hand is taken
out of it again, and so is an account without a sudo tier that was added to `wheel` or
`sudo` by hand. That ends the account's sessions and jobs (see "When a right is taken
away"). The dry run's `account` row lists each such change with "this ends its sessions
and jobs" (`leaves the wheel group`, `sudo rules change: loses sudo without a password
for ...`), and also `joins the wheel group`, `joins the docker group once Docker is
ready`, `sudo rules change: gains ...`, a replaced
key list (always on a take-over with `--adopt`) and a kill that an earlier run could
not finish. A disabled account's row lists them too: it is still tightened. A dry run
without root cannot read the drop-in and says `sudo rules could not be read without
root`. The real run prints the same lines before it applies the account.

- **Caps** (`--ram`, `--cpu`, `--tasks`, `--disk`): caps you lowered with
  `devboost accounts edit` are not raised back to the defaults.
- **Sudo** (`--privilege`): the stored tier stays. `--privilege allowlist` typed with no
  `--sudo-cmd` is refused unless the account's tier is already `allowlist`.
- **Docker** (`--containers`): the mode is stored with the account (`containers` in
  `users.toml`). The table below says which mode a run uses.
- **SSH keys**: `--ssh-key` replaces the list. Without it the list stays as it is, also
  when it is empty: your own `~/.ssh/*.pub` are looked for only when the account is
  created. An account you left without keys on purpose (Tailscale SSH only) stays
  without keys.
- **Shell, shell lock, linger, enabled**: what you set with `devboost accounts` stays. A
  disabled account stays disabled.

| The account | `--containers` typed | `--containers` left out |
|---|---|---|
| New | the typed mode | `root-daemon` |
| Managed, mode stored | the typed mode | the stored mode |
| Managed, from before the mode was stored | the typed mode | `root-daemon` if it is in the `docker` group now, else `none` |
| Existing, taken over with `--adopt` | the typed mode | `root-daemon` if it is in the `docker` group now, else `none` |

So only a typed `--containers root-daemon` gives Docker to an account that has none,
and only then is Docker installed. A typed `--containers none` takes the account out of
the `docker` group. The mode a run uses is printed with where it comes from, in the dry
run too.

When the mode is `root-daemon` and Docker was not ready, the account is not added to
the `docker` group and the `account` row says so. Run the command again once Docker is
ready, with no flag: the mode is stored, so that run finishes the add.

## Flags

| Flag | Default | Meaning |
|---|---|---|
| `--name` | `runner` | The account's name |
| `--ram` | 60% of the machine's memory, in whole GB, at least `2G` | Memory cap, for example `8G` |
| `--cpu` | all cores but one (`300%` on four cores), at least `100%` | CPU cap; `100%` is one core |
| `--tasks` | `4096` | Most processes and threads at once |
| `--disk` | none | Disk quota, for example `50G`. Best effort: see [accounts.md](accounts.md) |
| `--ssh-key` | new account: your `~/.ssh/*.pub`; existing: its keys | A public key that may log in; repeat for more |
| `--containers` | new account: `root-daemon`; existing: the mode it has | `root-daemon` or `none`, see below and "Running it again" |
| `--privilege` | new account: `none`; existing: its tier | `none`, `full`, `nopasswd` or `allowlist`. Anything but `none` gives the account sudo, and the command says so |
| `--sudo-cmd` | none | With `--privilege allowlist`: an absolute path (and its arguments) the account may run with sudo, without a password; repeat for more. Checked and written like `accounts create --sudo-cmd`: `,`, `\`, `!`, `=`, `:`, `#`, a line break, a `..` part and the word `ALL` are refused |
| `--adopt` | off | Take over an existing account dev-boost does not manage. It ends that account's sessions and jobs. Never for a daily user |
| `--dry-run` | off | Print the account, the modules the profile installs on this OS, in order, and all eight rows of the table: what each machine step finds and what would be created or changed for the account; save, install and change nothing. Where the real run asks first (apt, for Docker), the row says the install happens "unless that would upgrade or remove an installed package" |
| `--no-apply` | off | Save the account to the registry only. Nothing is installed on the machine either. Run the command again without it to set the machine up |
| `--force` | off | Reinstall the profile's modules even where they are already in place |

A value that is not valid (a name, a size, a mode) stops the command before it runs
anything.

In a root login (no `sudo`), "your `~/.ssh/*.pub`" is root's. Pass
`--ssh-key "$(cat /home/<you>/.ssh/id_ed25519.pub)"` to choose the key.

The defaults for memory and CPU are a starting point. On a machine that also hosts
something that matters, lower them.

## Containers

- **`root-daemon`** (the default for a new account). The account joins the `docker` group and uses the
  machine's Docker daemon. Anyone who can talk to that daemon can become root on the
  machine, so this gives up most of what "no sudo" protects. Use it only for jobs you
  trust. Docker is installed when the machine has none. The account joins the group only
  when Docker is ready; if Docker is there but not running, the `docker` line says so
  with your command, and you run `devboost runner` again afterwards (no flag needed).
- **`none`**. The account cannot use Docker, and the Docker step is skipped. If the
  account is in the `docker` group, it is removed from it, before anything runs as the
  account.
- **`rootless`** is not built yet. It will give the account its own Docker daemon without
  root rights. Asking for it now stops the command with a message.

## Changing, disabling, deleting

The account is an ordinary managed account ([accounts.md](accounts.md)):

```bash
sudo devboost runner --ram 8G --cpu 200%     # change caps
sudo devboost accounts edit runner           # the same, in a form (also privilege)
sudo devboost runner --ssh-key "ssh-ed25519 ..."  # replace the list of keys that may log in
sudo devboost accounts disable runner        # lock it, end its sessions and processes; reversible
sudo devboost accounts enable runner
sudo devboost accounts delete runner         # remove the account, its home and its caps
sudo devboost accounts delete runner --purge # also remove its files outside its home
```

`accounts edit` and `accounts enable` re-apply the account's settings. They do not
reinstall the profile; `devboost runner` does.

`disable` locks the account first and leaves no process of it running, also when a
later step (its rights, its caps) fails. `delete` first writes the marker and locks the
account, then takes away its sudo rule and admin groups, kills its processes and
removes the account, and only when the account is really gone removes its caps and its
registry entry. If a step fails (a process that will not die, `userdel` refusing), the
command fails and says so: the account is still listed, locked, under the caps it had
and without the sudo dev-boost gave it, so you can run `delete` again. If you keep the
account instead, `accounts apply` or `accounts enable` ends its processes first and
then unlocks it.

After the account is gone, `delete` runs `systemctl revert user-<uid>.slice`. That
removes everything set for that uid's slice, also a drop-in you put there yourself, so
the next account that gets the uid does not start with the old caps. If this clean-up
fails, the command says the account is gone and what is left; run `delete` again and it
finishes (the uid is kept in the marker next to `users.toml` until then). If you run
`devboost runner` or `accounts apply` for that name instead, the clean-up for the old
uid is finished first, and the account is not made again until it is.

`userdel` can remove the account and still end with an error (it could not remove the
home directory). The clean-up for the uid is then done all the same, and `delete` ends
with what `userdel` said, so you can remove what is left by hand. Run `delete` once
more to drop the entry from `users.toml`.

A cap you take out of `users.toml` (`accounts edit`) is now taken off the account by
the next apply, and stays off after a reboot. Only a cap dev-boost set is taken off: one
you set yourself with `systemctl set-property user-<uid>.slice …` stays.

## How it differs from `devbrain`

| | `devbrain` (`devboost brain`) | a runner account (`devboost runner`) |
|---|---|---|
| Hosts | your own long-lived sessions | jobs, which may run code you did not write |
| Host-level install | yes: `mosh`, `caddy`, the cross-architecture builder | yes, only what is absent: Nix, Docker, the disk scheduler rule, Tailscale |
| Profile | `brain-tools` (a terminal multiplexer and its plugins) | `runner` (agent CLIs, rules, skills) |
| Agent CLI versions | update themselves | pinned, updating off |
| Finish rule | yours | commit, push, report, never merge |
| Default caps | fixed (`8G`, `200%`, `50G` disk) | from the machine's size, no disk quota |
| Existing account of that name | converged | refused: pick another name |
| Who runs the command | you (`devboost brain`); it asks for sudo | root (`sudo devboost runner`) |

Both have no sudo by default, are capped, and keep running without an open login. Both
profiles are installed the same way: by one process that has become the account, with no
way back to root.
