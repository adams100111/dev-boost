# `devboost runner`: an account for running jobs

`runners` (a separate tool) runs commands and coding agents on other machines over SSH. It
uses whatever account it is given and never creates one. `devboost runner` creates that
account on a Linux machine: dedicated, capped, without sudo, holding only what a job needs.

```bash
sudo devboost runner --dry-run   # print what it would make; changes nothing
sudo devboost runner             # make it
```

Run it as root. Without root it stops at once, before it reads or saves anything
(`--dry-run` and `--no-apply` do not need root).

dev-boost stays optional for `runners`: this is the one-command way to get the account if
you already use dev-boost.

## What it makes

- **A user account**, named `runner` unless you pass `--name`. It has no sudo and is in no
  admin group. Its systemd slice caps memory, CPU and the number of processes. Linger is
  on, so a job started over SSH keeps running after the connection closes.
- **Your SSH keys** in its `~/.ssh/authorized_keys`: the keys you pass with `--ssh-key`,
  or else your own `~/.ssh/*.pub`. "Your own" is the user who ran `sudo`, found by uid in
  the passwd database, not root and not `$HOME`. With no key at all the account is still
  created, and the command tells you that nobody can log in to it yet and prints the
  command that adds one.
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

One package is installed at host level, by root, when it is missing: the library Node
needs to start (`libatomic1` on Debian and Ubuntu, `libatomic` on Fedora; Arch has it in
its base system). Without it Node cannot be installed on a minimal Ubuntu arm64. If Node
still cannot be installed, the command now fails at that step and says so, instead of
going on and failing later with "npx not found". Nothing else is installed at host level.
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

The home directory must sit under directories that only root controls; otherwise the
command stops and names the directory. If `devboost` is the single-file binary in your
home (where `get.sh` puts it), root first copies it to `/opt/devboost/devboost-<version>`
(root-owned, readable by all) and the account's part runs from that copy. Copies of other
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
account is unlocked after that, and only if it is enabled. If a process survives for 30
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
not remove such a rule; you do. Before the account is applied, the command also removes
any `devboost-<name>` sudoers file whose uid no longer belongs to that name (see
[accounts.md](accounts.md), `accounts apply`): a new account can be given such a uid.

## An account that already exists

If an account of that name exists and dev-boost does not manage it, the command stops
before changing anything:

```
runner: <name> already exists on this machine and is not managed by dev-boost. Nothing was changed. Use another --name, or pass --adopt to take it over (its sudo and docker rights will be set to what you ask for here).
```

`--adopt` takes the account over. Its sudo and docker rights become what this command
line asks for. With the defaults that means: it is removed from the admin group
(`wheel` or `sudo`), dev-boost's sudoers file for it is removed, and it is removed from
the `docker` group. Its running sessions and processes are ended (see "When a right is
taken away"), and any sudo it still has from elsewhere is reported. Do not adopt an
account somebody uses every day.

Two more refusals, both before anything is changed:

- a name that dev-boost already manages for something else (for example `devbrain`);
  `--adopt` does not change this;
- `root`, or any system account (a uid below the system's `UID_MIN`).

## Running it again

Running the command again on an account it created updates that account; `--adopt` is not
needed. A flag you leave out keeps the value the account already has, so caps you lowered
with `devboost accounts edit` are not raised back to the defaults. Changed values are
printed (`ram 14G -> 8G`).

Two things are always set to what the current command line says, flag or no flag:
`--privilege` and `--containers`. Both default to `none`. If the account was set up with
`--containers root-daemon`, pass it again on every re-run, or the account leaves the
`docker` group.

SSH keys: `--ssh-key` replaces the list. Without it the keys the account already has
stay; your own `~/.ssh/*.pub` are looked for only when it has none.

A disabled account stays disabled.

## Flags

| Flag | Default | Meaning |
|---|---|---|
| `--name` | `runner` | The account's name |
| `--ram` | 60% of the machine's memory, in whole GB, at least `2G` | Memory cap, for example `8G` |
| `--cpu` | all cores but one (`300%` on four cores), at least `100%` | CPU cap; `100%` is one core |
| `--tasks` | `4096` | Most processes and threads at once |
| `--disk` | none | Disk quota, for example `50G`. Best effort: see [accounts.md](accounts.md) |
| `--ssh-key` | your `~/.ssh/*.pub` | A public key that may log in; repeat for more |
| `--containers` | `none` | `none` or `root-daemon`, see below |
| `--privilege` | `none` | `none`, `full`, `nopasswd` or `allowlist`. Anything but `none` gives the account sudo, and the command says so |
| `--sudo-cmd` | none | With `--privilege allowlist`: an absolute path (and its arguments) the account may run with sudo, without a password; repeat for more. Checked and written like `accounts create --sudo-cmd`: `,`, `\`, `!`, `=`, `:`, a line break, a `..` part and the word `ALL` are refused |
| `--adopt` | off | Take over an existing account dev-boost does not manage |
| `--dry-run` | off | Print the account and the modules the profile installs on this OS, in order; save and change nothing |
| `--no-apply` | off | Save the account to the registry only. Run the command again without it to create the account |
| `--force` | off | Reinstall the profile's modules even where they are already in place |

A value that is not valid (a name, a size, a mode) stops the command before it runs
anything.

In a root login (no `sudo`), "your `~/.ssh/*.pub`" is root's. Pass
`--ssh-key "$(cat /home/<you>/.ssh/id_ed25519.pub)"` to choose the key.

The defaults for memory and CPU are a starting point. On a machine that also hosts
something that matters, lower them.

## Containers

- **`none`** (default). The account cannot use Docker. If it is in the `docker` group, it
  is removed from it, before anything runs as the account.
- **`root-daemon`**. The account joins the `docker` group and uses the machine's Docker
  daemon. Anyone who can talk to that daemon can become root on the machine, so this
  gives up most of what "no sudo" protects. Use it only for jobs you trust. Docker must be
  installed first (`devboost install docker`); otherwise the command stops.
- **`rootless`** is not built yet. It will give the account its own Docker daemon without
  root rights. Asking for it now stops the command with a message.

## Your steps afterwards

The command ends by printing these. They are yours; dev-boost does none of them.

1. Sign in to each agent CLI as the account: `claude auth login` and
   `codex login --device-auth`.
2. Give the account git access to your projects.
3. On your own machine: `runners add <runner-name> <account>@<this-host>`.

Then review the caps: `devboost accounts edit <name>`.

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
the next account that gets the uid does not start with the old caps. With a `--disk`
quota on ext4 or xfs it also clears that uid's quota (`setquota`), on the filesystem
the home was on. If this clean-up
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
| Host-level install | yes: `mosh`, `caddy`, the cross-architecture builder | none |
| Profile | `brain-tools` (a terminal multiplexer and its plugins) | `runner` (agent CLIs, rules, skills) |
| Agent CLI versions | update themselves | pinned, updating off |
| Finish rule | yours | commit, push, report, never merge |
| Default caps | fixed (`8G`, `200%`, `50G` disk) | from the machine's size, no disk quota |
| Existing account of that name | converged | refused unless `--adopt` |
| Who runs the command | you (`devboost brain`); it asks for sudo | root (`sudo devboost runner`) |

Both have no sudo by default, are capped, and keep running without an open login. Both
profiles are installed the same way: by one process that has become the account, with no
way back to root.
