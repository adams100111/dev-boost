# Runner profile and `devboost runner` — design

**Status:** Design proposed 2026-12-04, decided with the owner. Docs only; no plan yet.
**Facts verified:** 2026-12-04 (this repo at `2679401`, three Linux machines read-only, Docker's rootless docs).
**Merge gates:** `uv run ruff check`, `uv run mypy`, `uv run pytest`.

## 0. Why this document lives here

One profile, one command modelled on an existing one, and two small gaps in existing modules: the single-module shape
(`docs/superpowers/specs/`), not a Spec Kit cycle. It follows the nushell/orca layout (Facts → Decisions → Design →
Non-goals → Risks → Testing → Milestones).

## 1. Why

`runners` (a separate skill, in the owner's skills repo) runs commands on other machines over SSH and, later, coding
agent workers too. It uses whatever account it is given and never creates one. Its design
(`2026-12-04-runners-account-design.md` and `2026-12-04-runners-agent-sessions-design.md` there) recommends a
**dedicated, capped, no-sudo account per machine** and checks for it, but leaves creating it to the machine's owner.

dev-boost already has almost all of that: `accounts` makes a capped, sudo-less user and bootstraps profiles into it,
and `devboost brain` is a one-command preset of exactly that kind. What is missing is a preset and a profile sized for
a runner: only what a runner needs, so the account does not spend the machine's memory on a workstation's tools.

**dev-boost stays optional for runners.** runners checks what is on the machine, never how it got there. This is the
one-command way to get there for someone who uses dev-boost.

## 2. Facts

| # | Fact | Source |
|---|---|---|
| F1 | `accounts create` makes a managed user with `privilege` (`none`/`full`/`nopasswd`/`allowlist`), RAM/CPU/tasks caps on its systemd slice, a best-effort disk quota, SSH keys, linger, and `bootstrap_profiles` installed as that user through a demoting executor. It does not touch unrelated groups such as `docker` | `docs/accounts.md` |
| F2 | `devboost brain` installs host tools, then creates `devbrain` (`privilege="none"`, caps, linger, the owner's keys) and bootstraps `brain-tools` into it | `engine/src/devboost/cli/brain.py`, `docs/remote-fleet.md` §2-3 |
| F3 | The `claude` profile is `claude-code`, `claude-plugins`, `claude-skills`, `claude-mcp`; `codex` is `codex-code`, `codex-config`, `codex-plugins`, `codex-mcp`, `codex-skills`. They are separate modules | `profiles.toml` |
| F4 | `claude-skills` and `codex-skills` require `Dotfiles`, and `Dotfiles` requires `Chezmoi`, `Starship`, `Atuin`, `Zoxide`, `Direnv`. The agent rules (`CLAUDE.md`, `rules/`, `AGENTS.md`) and vendored skills are in the chezmoi source (`dotfiles/private_dot_claude`, `private_dot_codex`, `private_dot_agents`), which already chooses files per OS with `.chezmoiignore` | `engine/src/devboost/modules/claude_skills.py`, `codex_skills.py`, `shell.py`, `dotfiles/` |
| F5 | `docs/accounts.md` names Fedora and Ubuntu; a comment in `accounts/bootstrap.py` names Arch as a target too. Whether `accounts` works end to end on an Arch-family machine has not been run | `docs/accounts.md`, `engine/src/devboost/accounts/bootstrap.py` |
| F6 | Measured on three Linux machines used as runners: whole-session memory of a coding agent is about 0.4 GB bare and 2.1 to 2.5 GB with MCP servers and language servers running. On all three, a non-interactive SSH command does not find the current agent CLI on its PATH (missing on two, an older copy on one) | read-only checks, 2026-12-03/04 |
| F7 | The same three machines: cgroup v2 with the systemd driver on all; Docker's `dockerd-rootless-setuptool.sh` present on two, absent on one that has `newuidmap` | read-only checks, 2026-12-04 |
| F8 | Docker rootless mode needs `newuidmap`/`newgidmap`, at least 65,536 subordinate ids for the user, and is set up per user with `dockerd-rootless-setuptool.sh install`, kept alive by linger; container resource limits need cgroup v2 and systemd; AppArmor, checkpoint, overlay networks and SCTP ports are unsupported | Docker docs, rootless mode and its troubleshooting page |
| F9 | This repo already runs rootless containers for `devbrain` builds (podman) and has deferred rootless Docker for ddev because of ddev's own caveats | `docs/remote-fleet.md`, `docs/roadmap.md` |

## 3. Decisions

| # | Decision |
|---|---|
| D1 | A **`runner` profile**: `git`, `jq`, the agent CLIs alone (`claude-code`, `codex-code`, with `mise`, which both require), and the owner's agent rules and skills. No plugins, no MCP servers, no language servers, no editors, no prompt or shell extras, no multiplexer. |
| D2 | The agent rules and skills reach a runner account **without** the workstation dotfiles: a runner-only apply of the chezmoi source limited to the agent directories, so the `Starship`/`Atuin`/`Zoxide`/`Direnv` chain of F4 is not pulled in. |
| D3 | Nix and devenv are **not** in the profile. `runners add` does not install Nix: it needs a multi-user Nix that is already there, and installs flakes, devenv, git and jq through it at user level. `devboost runner` installs that Nix at host level when the machine has none (corrected 2026-12-05). |
| D4 | No shell config. runners sets the PATH of its own jobs and, per its spec, adds `~/.local/bin` there; the profile only has to install the CLIs where they already install themselves (F6). |
| D5 | A **`devboost runner`** command modelled on `brain`: creates the account (default name `runner`, `privilege="none"`, caps, the owner's keys, linger) and bootstraps the `runner` profile into it. Idempotent like `brain`. |
| D6 | Caps default from the machine's size and are flags (`--ram`, `--cpu`, `--disk`, `--tasks`), with the same closing reminder `brain` prints to review them on a machine that hosts production. |
| D7 | Container access is a choice, `--containers none|rootless|root-daemon`. The default is `none` until `rootless` ships (M4), then `rootless`: `rootless` sets up the account's own Docker daemon (F8); `root-daemon` adds the account to the `docker` group and prints that this is root in practice; `none` does neither. |
| D8 | Privilege is a choice too (`--privilege`, default `none`), using the existing tiers. Anything other than `none` prints one line saying what it gives up. |
| D9 | The command never signs in to an agent CLI and never copies a login. It ends by printing the owner's own next steps: sign in to each CLI as that account, give it git access, then `runners add <name> <account>@<host>`. |
| D10 | `accounts` and the `runner` profile work on the Arch family, proven by a run, with whatever F5 turns up fixed. |

## 4. Design

### 4.1 The `runner` profile

One line in `profiles.toml`, plus the two pieces that do not exist yet:

- **`agent-config`** (new module): applies the agent subset of the chezmoi source (`private_dot_claude`,
  `private_dot_codex`, `private_dot_agents`), with no dependency on `Dotfiles`. It reuses
  the chezmoi source and its `.chezmoiignore` mechanism; it does not add a second copy of the rules or skills.
- **Skills without `Dotfiles`:** `claude-skills` and `codex-skills` take their vendored-skill fallback from
  `agent-config` when `Dotfiles` is not selected. Their lockfile behaviour is unchanged.

The profile is not part of `full`, `server` or `brain-tools`. It is a separate entry point, like `terminal`.

Settings the profile writes for the agent CLIs keep MCP servers and plugins empty. A workstation profile installed
into the same account later is the owner's choice and simply adds its own.

### 4.2 `devboost runner`

Same two steps as `brain`, in order:

1. **Host level (sudo):** the packages the chosen container mode needs. For `rootless`: `uidmap`/`shadow-utils` as the
   distribution names them, Docker's rootless extras where they are a separate package, and subordinate id ranges for
   the account. Nothing for `none`. Group membership for `root-daemon`.
2. **The account:** created through the existing `accounts` path with the recipe of D5-D8, then the `runner` profile
   bootstrapped as that user. For `rootless`, `dockerd-rootless-setuptool.sh install` runs as the account, and the
   account's environment for non-login commands carries the socket it reports (how: Q5).

Flags: `--name`, `--ram`, `--cpu`, `--disk`, `--tasks`, `--ssh-key` (repeatable; falls back to the caller's
`~/.ssh/*.pub`), `--containers`, `--privilege`, `--dry-run`, `--force`, `--apply/--no-apply`.

`devboost accounts edit|disable|enable|delete --purge` manage the account afterwards, unchanged.

### 4.3 Docs

`docs/accounts.md` gains the Arch family once D10 is proven. A short `docs/runner.md` covers the command, the three
container modes in plain words, and the owner's steps after it (D9). `docs/remote-fleet.md` links to it and says how
`devbrain` and a runner account differ: a brain hosts the owner's long-lived sessions; a runner account hosts jobs.

## 5. Non-goals

- Installing or configuring `runners` itself, or registering the machine with it.
- Signing in to an agent CLI, or moving a login between machines.
- Nix, devenv, or any project toolchain.
- A terminal multiplexer on the runner account. runners needs none.
- Namespace isolation. The boundary is a capped, unprivileged user, as for `devbrain`.

## 6. Risks

| Risk | Handling |
|---|---|
| A project's containers behave differently under rootless Docker (file ownership in bind mounts, networking, image builds) | `rootless` is the default but not forced; `root-daemon` exists; the runners spec has each project prove one gate first |
| The account's caps and the live slice disagree. Seen on one machine: `users.toml` says 80% CPU and 512 tasks, the live slice says 300% and 8192 | Find the cause before D6 ships (Q2). runners reads the live cgroup, so a wrong file misleads nobody there |
| The runner-only apply drifts from the workstation's copy of the rules | One chezmoi source for both (4.1); a test asserts the runner subset is a subset |
| A second account cannot be reached over the machine's SSH setup | Printed as an owner step by D9; noted as open in the runners spec |

## 7. Testing

Unit tests in the engine's existing style: the `runner` profile resolves to the modules of D1 and their own requirements, and pulls in
none of the `Dotfiles` chain; `devboost runner --dry-run` plans the account recipe for each `--containers` and
`--privilege` value; re-running converges. A VM run per supported family (Fedora, Ubuntu, Arch) that ends with the
agent CLIs present under the new account's `~/.local/bin`, and, for `rootless`, `docker run` working as
that account with a memory limit applied.

## 8. Milestones

1. **M1** `agent-config`, skills without `Dotfiles`, the `runner` profile (D1-D4).
2. **M2** One machine set up by hand with `accounts create --with-profile runner`, used by runners for real; what was
   missing is fixed before the preset copies it.
3. **M3** `devboost runner` with `--containers none|root-daemon` (D5-D6, D8-D9).
4. **M4** `--containers rootless` (D7), after one container-using project has passed a gate under it.
5. **M5** Arch family proven (D10), docs.

None of this depends on a runners release; M1-M3 can start now.

## 9. Open questions

- **Q1** Does `accounts` work end to end on an Arch-family machine today (F5)?
- **Q2** Why do one machine's declared and live caps differ?
- **Q3** Can chezmoi apply the agent subset to an account cleanly when the full source was never applied there, or
  does the runner apply need its own target state?
- **Q4** Which package provides Docker's rootless extras on each supported family, and whether the Arch family ships
  the setup tool at all.
- **Q5** How a rootless Docker socket reaches commands started over SSH without a login shell: a systemd user
  environment file, or a setting runners reads.

## 10. Corrections after reading the code (2026-12-04)

Found while writing the plan (`docs/superpowers/plans/2026-12-04-runner-profile.md`); where this section and an
earlier one disagree, this one holds.

- **The subset module is `agent-config`**, and it becomes the dependency of the skills modules in place of `Dotfiles`
  for everyone; the `claude` and `codex` profiles name `dotfiles` explicitly so a workstation's result is unchanged.
  There is no "fallback when `Dotfiles` is not selected" (§4.1).
- **Q3 is answered: yes.** `claude_skills.py` already applies chosen targets from the same chezmoi source
  (`_restore_vendored`), creating parent directories first.
- **The subset excludes four paths:** `.claude/hooks`, `.claude/statusline.sh`, `.codex/hooks` and
  `.codex/hooks.json`. The Codex hook file calls a multiplexer script.
- **Without the lock file the skills modules pass while installing nothing** (`verify` is `all([])`). `agent-config`
  applies the lock file, and an empty lock becomes an error.
- **`claude-code` installs through npm under mise's Node**, so its binary is not in `~/.local/bin` and needs `node`
  on PATH to run. The plan moves it to the native installer (owner's decision), which replaces D4.
- **`claude_code.py` is also what installs Node** for `claude-skills` and `claude-mcp`. Modules that call `npx` ensure
  Node themselves.
- **Under an account bootstrap, `which` asks root's PATH** (`exec/executor.py:224`), so a module can be skipped for an
  account because root has the tool. Fixed in the plan, together with the PATH demoted commands run with.
- **`devboost brain`'s path has no existing-account guard**; `reconcile.apply_user` applies privilege to whatever
  account it is given. `devboost runner` refuses an existing unmanaged account unless `--adopt` is passed (new D11).
- **`--dry-run` in `brain` prints no recipe**; printing it is new behaviour for `runner` (§7).
- **Arch family:** `osinfo` maps it and `useradd` is portable; the quota package is `quota-tools` there, and no
  accounts test covers the family. Still unproven end to end (Q1).
- **Rootless Docker:** no code for it exists in the repo; `crossarch-build` relies on `useradd` assigning subordinate
  ids. Unchanged: it is M4.
- **Decided by the owner (2026-12-04):** the profile lists neither `git` nor `jq` (D1 changes; `runners add` installs
  both); a runner account's agent CLIs are pinned from `catalog.toml` with background auto-update off; and on a runner
  account the "Finishing a development branch" section of the global `CLAUDE.md` and `AGENTS.md` is replaced by a
  runner version (commit, push, report, never merge). Both live in one runner-only module, `runner-account-config`.
  Default caps: 60% of memory and all cores but one.
