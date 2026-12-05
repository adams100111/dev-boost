# One-command runner setup: implementation plan

> **For agentic workers:** execute with `sdd-lanes:sdd-lanes`. Tasks are plan-lite: exact external
> values are verbatim, implementation code is yours.

**Goal:** on a fresh Linux machine, `curl -fsSL …/scripts/get.sh | bash -s -- runner [flags]` asks for sudo
once and leaves a machine that `runners add` accepts, with nothing left by hand but the logins.

**Architecture:** a new package `engine/src/devboost/runnerhost/`, one file per machine-level component,
each with `ensure(ctx, …) -> Step` (`runnerhost/__init__.py`, already written). `cli/runner.py` calls them
around the existing account steps and prints a readiness table. `scripts/get.sh` learns `runner`.

**Spec:** the owner's decisions, Q1 to Q11 (copy in the ledger folder as `decisions.md`). They correct
D3 of `docs/superpowers/specs/2026-12-04-runner-profile-design.md`.

## Global constraints

- Linux only (Fedora, Debian/Ubuntu, Arch families; x86_64 and arm64). `devboost runner` refuses on macOS.
- **The one rule (Q5), for every component:** absent → install; present and working → `ready`;
  present but not in the needed state → `needed` with the owner's exact command. Never restart,
  reconfigure, upgrade, enable or start something this run did not install. A second run changes nothing.
- **Presence is never decided by PATH alone.** Under sudo's `secure_path` a present tool can be missing
  from PATH; check fixed paths, unit files and state directories as well.
- `ctx.dry_run` (and `--no-apply`): install nothing, return `would-install` or the found state.
- Threat model: the runner account is hostile after its first job. Root never reads, writes or executes
  through anything the account controls. What is read from the account is read as the account and
  validated before it is printed.
- No credential is copied, no login is done for the owner.
- No machine name, host or address in any tracked file, test, commit or PR.
- Every root-run download goes through `exec/primitives/remote_script.run_script` (download, then run).
- Tests first (failing test, then code). Fakes follow `engine/tests/scripted.py` and the existing
  runner tests. All paths the code reads (`/sys`, `/etc`, `/nix`) are injectable for tests.
- Gates. Task: `uv run ruff check <changed>`, `uv run mypy`, `uv run pytest <related tests>`.
  Lane: `uv run ruff check && uv run mypy && uv run pytest -n 4` in `engine/`.
- Commits: Conventional Commits, one per task, no attribution lines of any kind.
- No destructive git (reset --hard, checkout/restore of paths, clean, stash drop, branch -D, force push).
- When something does not work, find out why with evidence and build it; never gate it off.

## Review focus

1. A machine that has Nix, but `nix` is not on root's PATH: the installer must not run.
2. Docker present but stopped or disabled, or only a `podman-docker` shim: reported, never changed.
3. Tailscale present but signed out: reported with the command, `tailscale up` not run.
4. The runner's home on LVM, LUKS or btrfs: the scheduler rule names the physical disks.
5. A re-run where the account replaced `~/.ssh/id_ed25519.pub` with a link or with terminal escape
   bytes: nothing of root's is read, nothing unvalidated is printed.

---

### Task 1: Nix (security, high)

**Files:** create `runnerhost/nix.py`, `engine/tests/runnerhost/test_nix.py`; add the installer pin where
`claude-code = "2.1.332"` is pinned.

**Produces:**
- `ensure(ctx: Ctx) -> Step` (name `nix`)
- `trusted_problem(ctx: Ctx, account: str, groups: Collection[str]) -> str | None`

- Present when any of these exists: `/nix/receipt.json`, `/nix/store`, `/nix/var/nix/daemon-socket/socket`,
  a `nix-daemon.service` or `determinate-nixd` unit.
- Present with the daemon socket → `ready`. Present without it (single-user) → `needed`, no change.
- Absent → the Determinate Systems installer, args `install linux --no-confirm` (README, 2026-12-05).
  Check its README for a versioned URL (`https://install.determinate.systems/nix/tag/v<version>`) and pin
  the version; if no versioned URL exists, say so in the report with the evidence. Send no install
  diagnostics (`--diagnostic-endpoint ""`). After it, the daemon socket must exist or the step fails.
- `trusted_problem`: read `trusted-users` and `extra-trusted-users` from `/etc/nix/nix.conf` and
  `/etc/nix/nix.custom.conf` (follow `include` / `!include`); a problem when the account name, one of its
  groups as `@group`, or `*` is listed. Returns the sentence naming the file; changes nothing.
- Tests: each presence signal alone blocks the install; PATH empty and `/nix/store` present → no
  installer; absent → exact argv; dry run → `would-install`, no command; `@group`, `*`, `extra-` and
  include cases of `trusted_problem`.

### Task 2: BFQ disk scheduler

**Files:** create `runnerhost/bfq.py`, `engine/tests/runnerhost/test_bfq.py`.

**Produces:** `ensure(ctx: Ctx, paths: Sequence[str]) -> Step` (name `io-scheduler`)

- Mirror the runners doctor so its `io-scheduler` line goes green. Read it first, read-only:
  `/private/tmp/claude-501/-Users-abdelrahmaneltahir-repos-skills/79cc8354-6a31-451a-bd82-6a86e297d84f/scratchpad/install/skills/runners/scripts/runners`
  lines 470-540 and `runners-agent.sh` lines 835-860 and 1485-1500 (how it finds the disks).
- Disks: the physical disks under each existing path in *paths* (device-mapper, LVM, LUKS and btrfs
  resolved through sysfs `slaves` / `lsblk`), only those with a scheduler choice (`[` in
  `queue/scheduler`).
- Per disk: current is `bfq` → ready. Any existing udev rule that sets `queue/scheduler` for that disk
  (`/etc/udev/rules.d`, `/usr/lib/udev/rules.d`, `/run/udev/rules.d`) → `needed`, not changed. Kernel does
  not offer bfq → `modprobe bfq` and write `bfq` to `/etc/modules-load.d/runners-bfq.conf` (only when
  that file is absent); still not offered → `needed`.
- Then write `/etc/udev/rules.d/60-runners-ioscheduler.rules`, one line per disk, exactly
  `ACTION=="add|change", KERNEL=="<disk>", ATTR{queue/scheduler}="bfq"`, and write `bfq` to
  `/sys/block/<disk>/queue/scheduler`. An existing file of that name with other content → `needed`.
- Tests: a fake `/sys` and `/etc` tree for: already bfq; offered; not offered then offered after
  modprobe; modprobe fails; foreign rule present; dm device over two disks; second run writes nothing.

### Task 3: Docker and Tailscale gates

**Files:** create `runnerhost/docker.py`, `runnerhost/tailscale.py`, tests beside them; refactor
`modules/docker.py` and `modules/server.py` only to expose their Linux install step for reuse (no
behaviour change for `devboost install`; their tests stay green).

**Produces:**
- `runnerhost.docker.ensure(ctx: Ctx) -> Step` (name `docker`)
- `runnerhost.tailscale.ensure(ctx: Ctx) -> Step` (name `tailscale`)
- `runnerhost.tailscale.ssh_ready(ctx: Ctx) -> bool` (running and Tailscale SSH on)

- Docker present: `dockerd` at a fixed path or on PATH, a `docker.service` unit file, or a snap Docker.
  Present and `docker.service` active → `ready`. Present, not active → `needed`
  (`sudo systemctl enable --now docker.service`), not run. Only a `podman-docker` shim → `needed` (the
  Fedora install would remove the shim; that is the owner's call), not installed.
- Docker absent → the existing module's package install for this family, then enable and start (this
  run installed it). **Never add the invoking user to the docker group** (the module does; this path
  must not).
- Tailscale present: `tailscale`/`tailscaled` at a fixed path or on PATH, or a `tailscaled.service` unit.
  Present and `tailscale status --json` says `BackendState: Running` → `ready`, detail says whether
  Tailscale SSH is on. Present, not running → `needed` (`sudo tailscale up --ssh`), not run.
- Tailscale absent → the existing module's install script, then: `TAILSCALE_AUTHKEY` in the secrets
  bundle → the module's existing key path; no key → run `tailscale up --ssh` so the sign-in link is
  printed (Q3). No terminal on stdin and stdout → do not block: `needed` with the command.
- Tests: every row above, plus "module's `usermod -aG docker <invoker>` is never in the commands".

### Task 4: git key for the account (security)

**Files:** create `runnerhost/gitkey.py`, `engine/tests/runnerhost/test_gitkey.py`.

**Produces:** `ensure(ctx: Ctx, account: str) -> tuple[Step, str]` (name `git-key`; the string is the
public key, empty when there is none)

- Runs as the account through `accounts/isolated.run_as_account` (same drop, scope and timeout as the
  bootstrap): when `~/.ssh/id_ed25519` is absent, `ssh-keygen -t ed25519 -N "" -C <account>@runner -f
  ~/.ssh/id_ed25519`; then print `~/.ssh/id_ed25519.pub`. Root never opens a path in the home.
- Validate what comes back before returning it: exactly one line, `ssh-ed25519`, one base64 field of at
  most 128 characters, an optional comment of printable ASCII up to 64 characters. Anything else →
  `needed` and an empty key, with the bytes not echoed.
- `ssh-keygen` missing on the machine → install the family's OpenSSH client package as root first.
- Tests: creates when absent; keeps an existing key (no keygen); multi-line, escape bytes, oversized and
  wrong-type output all rejected; dry run runs nothing.

### Task 5: `get.sh runner` (security)

**Files:** `scripts/get.sh`, `engine/tests/scripts/test_get_sh.py`.

- First argument `runner`: on macOS refuse before any download ("a runner is a Linux machine"). On Linux
  install the binary as today, then run `devboost runner` with the remaining arguments (the word
  `runner` dropped), by absolute path: `exec sudo "${GS_PREFIX}/bin/devboost" runner "$@"`, or without
  `sudo` when already root. Never `devboost install runner`.
- Check what `devboost runner` needs from the invoking user under sudo (its `--root` bundle path, the
  admin's `~/.ssh/*.pub` lookup through `SUDO_USER`) and keep it working; read `cli/runner.py`
  `_own_keys` and `exec/invoker.py`.
- Tests in the style of the existing `usb` / `none` cases: argv handed to the binary, macOS refusal
  before download, root path without sudo, extra flags passed through unchanged.

### Task 6: integration, readiness, docs (after 1 to 4)

**Files:** `cli/runner.py`, `cli/app.py`, `engine/tests/cli/test_runner_*.py`, `docs/runner.md`,
`docs/remote-fleet.md`, the D3 line of the design spec.

- `--containers` default becomes `root-daemon` (Q4). With `none`, the Docker step is `skipped`.
- Order: check values → refusals → (dry run: print the recipe plus each host step's state, stop) →
  `nix.ensure` → `docker.ensure` → account (existing code) → `bfq.ensure([home, Docker data root])` →
  `gitkey.ensure` → `nix.trusted_problem` → `tailscale.ensure` last (it can wait on a sign-in).
- The "needs Docker installed first" refusal goes; a Docker step that ends `needed` skips the docker
  group step and shows in readiness.
- Q6: when the name exists and is not managed, the refusal no longer suggests `--adopt`. It says to pick
  another `--name` and that the existing account was left untouched. `--adopt` stays a flag; its help
  says it ends that account's sessions and jobs and is never for a daily user.
- Login path: with no `--ssh-key` and no `~/.ssh/*.pub`, do not warn "nobody can log in" when
  `tailscale.ssh_ready`; readiness item `login` is ready by key or by Tailscale SSH.
- Readiness (Q8): one line per item (`nix`, `docker`, `io-scheduler`, `tailscale`, `account`, `login`,
  `git-key`, `nix-trusted`), "ready" or "still needed: <what> — <command>". Then the public key with
  where to add it (a read-only deploy key per project), then exactly
  `runners add <name> <account>@<host>` and `runners doctor <name>`, `<host>` being this machine's
  Tailscale name when it has one, else its hostname. Exit 0 when the account step succeeded, even with
  items still needed; exit 1 when a step this run attempted failed.
- Update the command's docstring and help (it now installs at host level), `docs/runner.md` (the one
  line, what it installs, what it never touches, what stays by hand), `docs/remote-fleet.md`.
- Tests: order of calls; dry run calls no installer; `needed` rows; refusal text has no `--adopt`;
  second run with everything ready issues no changing command.
