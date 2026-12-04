# `devboost runner`: an account for running jobs

`runners` (a separate tool) runs commands and coding agents on other machines over SSH. It
uses whatever account it is given and never creates one. `devboost runner` creates that
account on a Linux machine: dedicated, capped, without sudo, holding only what a job needs.

```bash
sudo devboost runner --dry-run   # print what it would make; changes nothing
sudo devboost runner             # make it
```

dev-boost stays optional for `runners`: this is the one-command way to get the account if
you already use dev-boost.

## What it makes

- **A user account**, named `runner` unless you pass `--name`. It has no sudo and is in no
  admin group. Its systemd slice caps memory, CPU and the number of processes. Linger is
  on, so a job started over SSH keeps running after the connection closes.
- **Your SSH keys** in its `~/.ssh/authorized_keys`: the keys you pass with `--ssh-key`,
  or else your own `~/.ssh/*.pub`. With no key at all the account is still created, and
  the command tells you that nobody can log in to it yet.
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

Nothing is installed at host level. The command never signs in to an agent CLI, never
copies a login, and never installs or registers `runners`.

Root's part (the account, its caps, its sudo and group rights, linger) is done first.
Then the profile's modules are installed **as the account**: that phase runs in a
separate process that has become the account and cannot go back to root.

## An account that already exists

If an account of that name exists and dev-boost does not manage it, the command stops
before changing anything:

```
runner: <name> already exists on this machine and is not managed by dev-boost. Nothing was changed. Use another --name, or pass --adopt to take it over (its sudo and docker rights will be set to what you ask for here).
```

`--adopt` takes the account over. Its sudo and docker rights become what this command
line asks for. With the defaults that means: it is removed from the admin group
(`wheel` or `sudo`), dev-boost's sudoers file for it is removed, and it is removed from
the `docker` group. The command says so when it removes the account from a group. Sudo
that another sudoers entry gives the account is not found or removed: check with
`sudo -l -U <name>` afterwards. Do not adopt an account
somebody uses every day.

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
| `--privilege` | `none` | `none`, `full` or `nopasswd`. Anything but `none` gives the account sudo, and the command says so |
| `--adopt` | off | Take over an existing account dev-boost does not manage |
| `--dry-run` | off | Print the account and the modules the profile installs on this OS, in order; save and change nothing |
| `--no-apply` | off | Save the account to the registry only. Run the command again without it to create the account |
| `--force` | off | Reinstall the profile's modules even where they are already in place |

A value that is not valid (a name, a size, a mode) stops the command before it runs
anything.

Under `sudo`, "your `~/.ssh/*.pub`" may be root's. Pass `--ssh-key "$(cat ~/.ssh/id_ed25519.pub)"`
to be sure which key goes in.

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
sudo devboost accounts disable runner        # lock it and end its sessions; reversible
sudo devboost accounts enable runner
sudo devboost accounts delete runner         # remove the account, its home and its caps
sudo devboost accounts delete runner --purge # also remove its files outside its home
```

`accounts edit` and `accounts enable` re-apply the account's settings. They do not
reinstall the profile; `devboost runner` does.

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
| Profile install | commands run as the account, started one by one by root | one process that has become the account, with no way back to root |

Both have no sudo by default, are capped, and keep running without an open login.
