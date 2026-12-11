# `devboost github` — one command for a machine's GitHub access — design

**Status:** Design approved by the owner 2026-12-11. Docs only; plan next.
**Facts verified:** 2026-12-11 (this repo at `d8e83c2`; hp-ubts, Ubuntu 26.04, read-only; gh 2.106.1 `--help`).
**Merge gates:** `uv run ruff check`, `uv run mypy`, `uv run pytest`.

## 1. Why

Setting up GitHub access on a new machine today is several manual steps with sharp edges. On hp-ubts
(2026-12-11) the owner ran `gh auth login --hostname github.com --git-protocol ssh --web` by hand:

- gh offered to generate an SSH key, which dev-boost's `ssh-setup` also does under another title.
- On a headless box it failed to copy the one-time code ("No clipboard utilities available") and failed to open a
  browser (six `xdg-open` errors), though login then completed.
- Nothing told the owner whether the key it registered works, or whether one was already there.
- A key with a passphrase is unusable by agents unless an `ssh-agent` holds it unlocked, and dev-boost sets up no
  agent.

The owner's brief: **the best UX and DX**: one command that completely configures GitHub access, from the login on,
including the agent when the key has a passphrase.

## 2. Facts

| # | Fact | Source |
|---|---|---|
| F1 | `secrets`' interactive menu row "Sign in with GitHub CLI" runs a bare `gh auth login` (gh asks its own questions), then `gh auth setup-git` | `modules/_credentials.py:270-284` |
| F2 | `ssh-setup` makes `~/.ssh/id_ed25519` with an empty passphrase (`-N ""`), title `devboost:<hostname>`, writes a managed `~/.ssh/config` block (`AddKeysToAgent yes`, keepalives), seeds github.com host keys | `modules/ssh_setup.py` |
| F3 | `github.upload_ssh_key` returns True **silently** when a key with the same title or body is already registered | `exec/primitives/github.py:68-93` |
| F4 | gh 2.106.1 `auth login` has `--web`, `--git-protocol {ssh\|https}`, `--skip-ssh-key`, `--clipboard`, `--insecure-storage`, `--scopes` | `gh auth login --help` on hp-ubts |
| F5 | Without a keyring, gh stores its token in plain text in `~/.config/gh/hosts.yml` ("Authentication credentials saved in plain text") | owner's hp-ubts login output |
| F6 | gh's default scopes on that login: `admin:public_key`, `gist`, `read:org`, `repo`: enough to list and add the user's SSH keys | `gh auth status` on hp-ubts |
| F7 | Ubuntu ships a per-user agent: `ssh-agent.socket` listens on `%t/openssh_agent` and its `ExecStartPost` sets `SSH_AUTH_SOCK` in the systemd user environment; `dev` has `Linger=no` | `/usr/lib/systemd/user/ssh-agent.{socket,service}`, `loginctl` on hp-ubts |
| F8 | macOS runs a per-user `ssh-agent` from launchd already; `UseKeychain yes` + `ssh-add --apple-use-keychain` keep a passphrase in the login Keychain | Apple `ssh_config(5)`/`ssh-add(1)` |
| F9 | dev-boost's bash fragment (`dotfiles/dot_config/devboost/shell.bash`) is sourced only by interactive shells (`.bashrc` returns early otherwise); zsh has `shell.zsh` | `dotfiles/dot_bashrc`, `shell.bash:69-70` |
| F10 | `ssh -T git@github.com` exits 1 on success and prints `Hi <user>! You've successfully authenticated` | GitHub docs, "Testing your SSH connection" |

## 3. Approaches

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | A new `devboost github` command; the code is shared with `secrets` (its "Sign in with GitHub CLI" row calls the same login) and `ssh-setup` (the same key and registration check) | one new command to maintain; one behaviour everywhere |
| B | Only extend `secrets`/`ssh-setup` inside `devboost install` | no new command, but setting up GitHub means a whole install whose output buries this, and no place for a status check |
| C | A separate shell wizard | the constitution keeps logic in the typed engine; only `get.sh` stays bash |

The owner handed over the how ("the best setup for UX and DX"); A is the author's call.

## 4. Design

### 4.1 Commands

| Command | Does |
|---|---|
| `devboost github` | Sets up or repairs everything below, in order, and ends with a summary. Re-running on a set-up machine changes nothing and prints the same summary. |
| `devboost github status` | The summary only: changes nothing, asks nothing. Exit 1 only when something does not work (`✗`); warnings (`!`, e.g. the plain-text token) keep exit 0, so scripts and `doctor` can rely on it. *(Author's call.)* |
| `devboost github unlock` | Unlocks the key into the agent (`ssh-add`); for when the login prompt (4.5) was skipped. |

Unattended (no TTY), `devboost github` never prompts: it does what needs no answer and reports each remaining step as
`needs you` with its exact command, like other dev-boost modules.

### 4.2 Step 1: gh and the login

1. gh missing → install it (the existing `pkg.install` path in F1).
2. Already signed in (`gh auth status`) → report `GitHub: signed in as <user> (scopes …)`. If `admin:public_key` is
   missing, say so and run `gh auth refresh -s admin:public_key` (needed to list and add keys).
3. Not signed in → `gh auth login --hostname github.com --git-protocol ssh --web --skip-ssh-key`, given the terminal.
   - `--skip-ssh-key`: dev-boost owns the key (step 2), so there is never a second one.
   - **Headless:** no `--clipboard`, and gh's browser launch is replaced by dev-boost's own line,
     `Open https://github.com/login/device on any device and enter the code below`, instead of gh's failing
     `xdg-open` noise. *(Builder: how gh is told not to launch a browser, e.g. its `GH_BROWSER` / `BROWSER`
     variable, is to be checked against gh's docs and its headless output tested.)*
   - Desktop: gh opens the browser and copies the code as it does today.
   - Decided per session, not by the machine's systemd target: the browser path only with `DISPLAY` or
     `WAYLAND_DISPLAY` set on Linux, or on macOS outside an SSH session (`SSH_CONNECTION`/`SSH_TTY`);
     a desktop box reached over SSH or mosh gets the headless path.
4. `gh auth setup-git`.

`secrets`' menu row "Sign in with GitHub CLI" reuses this login (headless-clean output, `--skip-ssh-key`) but keeps
its git protocol as today: inside `devboost install`, `secrets` runs before `ssh-setup` has registered a key, so
switching gh to SSH there could break a later clone in the same run. *(Author's call.)*

### 4.3 Step 2: this machine's key

- `~/.ssh/id_ed25519` exists → report its fingerprint, and whether it has a passphrase. **An existing key is never
  replaced or re-encrypted.**
- `id_ed25519` is *the* machine key: dev-boost's managed `~/.ssh/config` block already pins
  `IdentityFile ~/.ssh/id_ed25519` + `IdentitiesOnly yes`. Other private keys in `~/.ssh` are listed in the
  summary as `other keys: id_rsa, …` (information only; never used, moved or deleted). *(Author's call.)*
- None → ask once, at a terminal:
  `Passphrase for this machine's GitHub key (Enter for none: best for a machine agents use unattended):`.
  Then `ssh-keygen -t ed25519 -C devboost:<hostname>`. Unattended → no passphrase, as `ssh-setup` does today.

### 4.4 Step 3: registered on GitHub, and working: told, never silent

The owner's requirement (2026-12-11): an already-registered key is **detected and reported in the terminal**.

1. List the user's keys (`GET /user/keys` with gh's token) and match **by key body**, not title.
2. Found → `Key SHA256:… is already on GitHub as "hp-ubts-key" (added 2026-12-11)`. Not found → upload it as
   `devboost:<hostname>` and report `Added to GitHub as "devboost:<hostname>"`.
3. Seed github.com host keys (existing `seed_github_host_keys`).
4. **Another account** *(owner's decision 2026-12-11: report and carry on)*: GitHub lets one key body be on only one
   account, so a key already on another account (the owner has `adams100111` and `dits-sa`) is not in this
   account's list and the upload answers "key is already in use". Then nothing is changed, and the summary warns
   (`!`, not `✗`): `key works over SSH as dits-sa, but gh is signed in as adams100111`. `status` compares the
   `ssh -T` user with gh's user every time.
5. **Prove it works:** `ssh -T git@github.com` (F10). Report `SSH to GitHub works (as adams100111)`, or the reason
   it does not: key locked (agent empty) → point at `devboost github unlock`; permission denied → the key is not on
   this account; host key mismatch → the known_hosts entry.

`ssh-setup` (the unattended module) uses the same report, so a plain `devboost install` also logs
`already on GitHub as …` instead of passing silently (replaces F3's silent True). **Tokens** *(author's call)*:
`devboost github` uses gh's token, so step 1 signs gh in even on a machine provisioned from the secrets bundle.
`ssh-setup` keeps its credential sources unchanged (bundle PAT first): the zero-touch path is untouched. When its
token cannot list keys (a fine-grained PAT without the SSH-key permission), it says so and falls back to the
`ssh -T` proof alone.

### 4.5 Step 4: the agent (only when the key has a passphrase)

**Linux (systemd):**
- `systemctl --user enable --now ssh-agent.socket` (F7).
- `sudo loginctl enable-linger <user>`, so the agent outlives the SSH session and serves background jobs.
- `~/.config/environment.d/50-devboost-ssh-agent.conf` with
  `SSH_AUTH_SOCK=${XDG_RUNTIME_DIR}/openssh_agent`, so systemd user services (e.g. the pass sync timer) see it.
- The shell fragments always set `SSH_AUTH_SOCK` to the machine's socket (never a forwarded one, even when one is
  already set), so herdr panes and every interactive shell use it.
- Unlock now: `ssh-add` once.
- **After a reboot:** the owner's first *login* session finds the key encrypted and the agent empty
  (`ssh-add -l` against the machine's own socket), and asks once: `Unlock your GitHub key for agents? [Y/n]` →
  `ssh-add`. *(Author's call, from the builder check.)* "Login session" means a login shell on a TTY (an SSH
  session or the console), never a sub-shell: herdr panes, tmux windows, `wt` shells and agent-spawned shells are
  never asked, so an agent can never hang on it. A login shell on a TTY is not enough by itself, because tmux opens
  every window as one: the prompt is also skipped when `TMUX` or `HERDR_ENV` is set or `SHLVL` is greater than 1. Declining is remembered until the next boot by a marker in
  `$XDG_RUNTIME_DIR`; `devboost github unlock` works any time.
- **The machine's own agent, always.** `unlock`, `status` and the shell fragments use the machine's socket
  (`$XDG_RUNTIME_DIR/openssh_agent`), never a forwarded one: a key added to a forwarded agent leaves with the SSH
  session and background jobs never see it. In agent mode the fragment sets `SSH_AUTH_SOCK` to the machine's
  socket. *(Author's call: the owner's ssh config sets no `ForwardAgent`.)*
- **Every Linux family.** Ubuntu uses the distro's `ssh-agent.socket` user unit, which listens on `%t/openssh_agent`
  (F7). Fedora and Arch ship that unit on `%t/ssh-agent.socket`, so there dev-boost runs its own
  `devboost-ssh-agent.service` on `%t/openssh_agent` and leaves the distro socket alone: `environment.d` and the
  fragments name one path everywhere.

**macOS:** the managed `~/.ssh/config` block gains `UseKeychain yes`, and `ssh-add --apple-use-keychain` runs once;
from then on macOS unlocks it at login by itself (F8). No prompt, no command.

**No passphrase:** none of this is set up; the summary says `Agent: not needed (key has no passphrase)`.

### 4.6 Summary (what the owner sees at the end, and from `status`)

```
GitHub access on hp-ubts
  ✓ gh          signed in as adams100111 (ssh protocol)
  ✓ key         SHA256:Xk… ed25519, no passphrase
  ✓ on GitHub   already on GitHub as "hp-ubts-key" (added 2026-12-11)
  ✓ SSH         works (git@github.com as adams100111)
  – agent       not needed (key has no passphrase)
  ! token       stored in plain text (~/.config/gh/hosts.yml): no keyring on this machine
```

## 5. Goals, non-goals, anti-goals

- **Goals:** one command from nothing to working GitHub access over SSH; the same command reports and repairs;
  agents never prompted; headless output clean.
- **Not in this change:** moving gh's token out of plain text on a headless machine (F5). It needs a Secret
  Service keyring that runs without a desktop session. That is a real gap, not a limit: the summary reports it
  (4.6), and it is a follow-up to design separately.
- **Anti-goals (a failure even if it works):** a second key for one machine; any silent "already done"; replacing or
  re-encrypting an existing key; a prompt in an unattended run; changing the zero-touch bundle path
  (`secrets` source 1, `docs/credentials.md`).

## 6. Testing

- Unit tests with `Scripted`: each step's branches (signed in or not, scope missing, key present/absent/encrypted,
  registered/unregistered, ssh -T success/locked/denied, Linux vs macOS agent steps, unattended run asks nothing).
- `ssh-setup` and `secrets` tests updated for the shared code (report instead of silent).
- Real: hp-ubts (Ubuntu, existing gh login and key: must report "already on GitHub as hp-ubts-key" and change
  nothing), and the Mac (existing key) via `devboost github status`.

## 7. Left to the builder

Module layout (a `github` sub-app beside `pass`/`secrets`, shared helpers in a `_github_access.py` or similar);
exact wording of lines other than the ones quoted above; how the summary is rendered (rich table like `pass status`).
