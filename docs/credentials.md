# Credentials — how `secrets` gets git identity and GitHub access

Applies to **every OS**, not just Omarchy.

The `secrets` module configures `git config --global user.name/user.email` and gives
dev-boost a GitHub token, which `ssh-setup` (registers your SSH key), `chezmoi-repo`
(clones your personal dotfiles) and `obsidian-sync` (vault deploy key) then use.

## One command: `devboost github`

`devboost github` takes this machine from nothing to working GitHub access over SSH, and
re-running it on a machine that is already set up changes nothing and prints the same summary:

| Command | Does |
|---|---|
| `devboost github` | Signs `gh` in, makes or reuses the machine key, registers it, proves SSH works, sets up the agent when the key has a passphrase, then prints a summary. |
| `devboost github status` | The summary only: changes nothing, asks nothing. Exit 1 only on a `✗` row; `!` warnings keep exit 0. |
| `devboost github unlock` | Loads the key into the machine's agent (`ssh-add`), e.g. after declining the login prompt. |

```
GitHub access on hp-ubts
  ✓ gh          signed in as adams100111 (ssh protocol)
  ✓ key         SHA256:Xk… ed25519, no passphrase
  ✓ on GitHub   already on GitHub as "hp-ubts-key" (added 2026-12-11)
  ✓ SSH         works (git@github.com as adams100111)
  – agent       not needed (key has no passphrase)
  ! token       stored in plain text (~/.config/gh/hosts.yml): no keyring on this machine
```

What each step does:

- **gh.** Installed when missing. Not signed in → `gh auth login --hostname github.com
  --git-protocol ssh --web --skip-ssh-key`, then `gh auth setup-git`. `--skip-ssh-key`: dev-boost
  owns the key, so gh never adds a second one. In a session with no display (SSH or mosh, even
  into a desktop machine) gh does not try to open a browser; dev-boost prints `Open https://github.com/login/device on any device and enter
  the code below` instead. A token without `admin:public_key` is refreshed with
  `gh auth refresh --scopes admin:public_key`, which listing and adding keys needs.
- **The machine key** is `~/.ssh/id_ed25519` (the managed `~/.ssh/config` block pins it). An
  existing key is never replaced or re-encrypted. With no key, `devboost github` asks for a
  passphrase at a terminal (Enter for none, best for a machine agents use unattended). Other
  private keys in `~/.ssh` are listed as `other keys` and never touched.
- **On GitHub.** The account's keys are matched by key body, not title, and an existing key is
  **reported** (`already on GitHub as "<title>" (added <date>)`), never passed silently. A key
  that is not there is uploaded as `devboost:<hostname>`. GitHub allows one key body on one
  account only; a key that is on another account is a warning (`!`) and nothing is changed.
- **SSH proof.** `ssh -T git@github.com` with the machine key only: it reports which account
  GitHub sees, or why it refused (key locked, key not on this account, host key mismatch).
- **Unattended** (no TTY), it never prompts: each step that needs a person is a `needs you:`
  row naming the command to run: `devboost github` for most steps,
  `gh auth refresh -s admin:public_key` for a token without the key scope,
  `devboost github unlock` for a locked key, `sudo loginctl enable-linger <user>` when linger
  is off.

`ssh-setup` (inside `devboost install`) uses the same registration check with its usual token
sources (bundle first), and logs `ssh-setup: key already on GitHub as "<title>"`, `ssh-setup:
added to GitHub as "<title>"`, or a warning when the key is on another account or the token
cannot list keys (then it checks `ssh -T` instead). None of these warnings blocks the install.
With a token that cannot list keys, `ssh-setup` stays red in `devboost verify` even when SSH
works; `devboost github` fixes the scope.

### The agent (only when the key has a passphrase)

- **Linux.** One agent per user on `$XDG_RUNTIME_DIR/openssh_agent`, kept by the systemd user
  manager; `loginctl enable-linger` keeps it running after the SSH session ends, so background
  jobs can use it. Ubuntu's own `ssh-agent.socket` already listens there and is used as is.
  Fedora's and Arch's `ssh-agent.socket` listens on `%t/ssh-agent.socket` instead, so there
  dev-boost runs its own `devboost-ssh-agent.service` on `%t/openssh_agent` and leaves the
  distro socket alone: every consumer names one path. `~/.config/environment.d/50-devboost-ssh-agent.conf`
  gives systemd user services the path, and the shell fragments always set `SSH_AUTH_SOCK` to
  the machine's socket, never a forwarded agent (a key added to a forwarded agent leaves with the
  SSH session).
- **After a reboot** the agent is empty. The first login shell on a terminal (an SSH session or
  the console) asks once: `Unlock your GitHub key for agents? [Y/n]`. Sub-shells are never asked,
  so an agent can never hang on it: the prompt is skipped when `TMUX` or `HERDR_ENV` is set or
  `SHLVL` is greater than 1, because tmux opens every window as a login shell with a TTY.
  Declining is remembered until the next boot; `devboost github unlock` works any time.
- **macOS.** launchd already runs the agent. The managed `~/.ssh/config` block carries
  `IgnoreUnknown UseKeychain` + `UseKeychain yes`, and `ssh-add --apple-use-keychain` stores the
  passphrase in the login Keychain once; macOS unlocks the key at login by itself.

## Where credentials come from

Four sources, in order of decreasing automation. The first that yields a complete set wins.

| # | Source | When it applies |
|---|---|---|
| 1 | The `age`-encrypted bundle | Provisioned on the USB — the zero-touch path |
| 2 | An authenticated `gh` | Offered as the default choice at a terminal; used directly when unattended |
| 3 | An interactive choice | Only when a real TTY is attached |
| 4 | An error naming the options | Nothing available, and nobody to ask |

### 1. The bundle — zero-touch

A Ventoy/Kickstart install has nobody at the keyboard, so `GIT_USER`, `GIT_EMAIL` and
`GITHUB_PAT` are pre-provisioned once as encrypted JSON and decrypted at firstboot.

```bash
scripts/make-secrets.sh --out DIR     # writes secrets.age + age-key.txt, both 0600
```

dev-boost looks for them in `$DEVBOOST_BOOTSTRAP_DIR`, else `/opt/dev-boost` (the path the
Kickstart `%post` copies to). `$DEVBOOST_SECRETS` / `$DEVBOOST_SECRETS_KEY` override the
individual files. This still takes precedence over everything below, so **zero-touch
behaviour is unchanged** — a provisioned box never reaches the fallbacks.

On a machine you installed yourself, keep the bundle under `$HOME`:

```bash
scripts/make-secrets.sh --out ~/.config/devboost/bootstrap
export DEVBOOST_BOOTSTRAP_DIR=~/.config/devboost/bootstrap
```

`/opt/dev-boost` is right for firstboot because that runs as root; you run `devboost` as
yourself, and a root-owned `0600` private key would be unreadable.

### 2 & 3. No bundle — the fallbacks

Requiring an encrypted bundle from somebody who installed the OS by hand and just wants to
run `devboost install` is friction with nothing to show for it: there is no USB, no
`/opt/dev-boost`, and no reason to encrypt anything to supply an email address. That case
used to be a hard `SecretsError` plus three blocked modules.

At a terminal with `gh` already signed in:

```
? GitHub CLI is already signed in as octocat. How should dev-boost set up git + GitHub?
❯ Use the signed-in GitHub account (octocat)
  Sign in as a different GitHub account
  Enter name, email and a personal access token myself
  Skip — configure git credentials later
```

Without a `gh` session the first row becomes *Sign in with GitHub CLI*. It runs the same
login as `devboost github` (installs `gh` if needed, `--web`, `--skip-ssh-key`, the headless
device-code line), with one difference: git keeps HTTPS (`--git-protocol https`), because inside
`devboost install` `secrets` runs before `ssh-setup` has registered a key, and an SSH remote
could break a later clone in the same run.

The signed-in session is **offered, never assumed.** The `gh` account on a machine is
frequently not the one that box should commit as, and adopting it silently would write the
wrong name and email into every commit — invisible until somebody read the git log.
Choosing *Skip* is respected, not quietly overridden by the session just offered.

Signing in through this menu also runs `gh auth setup-git`, so git authenticates through
`gh` rather than a plaintext token in `~/.git-credentials`.

### 4. Nothing available

`secrets` fails with a message naming each option, and the three dependent modules are
reported as `blocked`. Every other module still installs — this is not a fatal run.

## Unattended runs never block

This is the property that keeps the zero-touch promise intact:

- Prompting requires **both** stdin and stdout to be a TTY.
- `DEVBOOST_NONINTERACTIVE=1` forces prompting off — use it in CI, or to reproduce an
  unattended run on a workstation.
- A firstboot service or `curl … | bash` therefore reaches step 4 and fails with an
  actionable message rather than hanging on a prompt nobody can answer. Where `gh` happens
  to be signed in, it is used directly, since that beats failing outright.

## What `verify()` accepts

Either credential source counts as configured:

- a `@github.com` line in `~/.git-credentials`, **or**
- an authenticated `gh`.

A box set up through `gh auth setup-git` deliberately has no plaintext token on disk.
Demanding the `.git-credentials` line would report that correctly configured machine as
broken and reinstall over it on every run.

## Token handling

- The PAT is never printed or logged; `make-secrets.sh` reads it silently and the
  interactive prompt masks it.
- When dev-boost holds a token it writes `~/.git-credentials` at `0600` — that is inherent
  to git's `credential.helper store`, and it is what `git clone` over HTTPS and the REST
  API calls in `ssh-setup` / `obsidian-sync` consume.
- Prefer a **fine-grained** PAT scoped to the repositories you need, not a classic token
  with blanket `repo` scope.
- `ssh-setup` exists so day-to-day pushes use your SSH key rather than the token.

## macOS

macOS is gh-first: signing in via the interactive menu runs `gh auth setup-git`, so git
authenticates through `gh` rather than a plaintext token on disk. If a bundle or manual
token is used instead, `secrets` sets `credential.helper osxkeychain` and hands the token
to `git credential approve` on stdin — it is stored in the login keychain, **never** written
to `~/.git-credentials`.

`devboost secrets import-key <file>` stores an `age-keygen`-format identity file (comment
lines ignored; it must contain exactly one `AGE-SECRET-KEY-…` line) in the login keychain
via `security -i` on stdin, so the key itself never appears in argv or `ps`; the file can
then be deleted. `secrets` reads it back from the keychain when no key file is present.

Modules obtain a GitHub token from exactly one place — `_credentials.github_credentials()`
— which tries, in order:

1. The `age`-encrypted bundle (its required fields must all be present).
2. An authenticated `gh` (`gh auth token`).
3. A `github.com` line in `~/.git-credentials`, if one exists.
4. `git credential fill`, which on macOS reads the token `secrets` stored via the
   `osxkeychain` helper.

The first source that yields a complete set wins; callers never raise on failure, since
`ssh-setup` and `obsidian-sync` treat `None` as "try again next run".

**The keychain age key only ever touches disk transiently.** When the identity lives in
the keychain (not a key file), `age_key()` materializes it as a `0600` `mkstemp` file
(`tempfile.mkstemp(prefix="devboost-age-")`, in `modules/secrets.py`) for the duration of a
single decrypt, then unlinks it in a `finally` block. A `SIGKILL` (or a power loss) between
that write and the unlink can leave the file behind, in `$TMPDIR` — a per-user
`/var/folders/…` directory on macOS. Risk is low: the file is `0600` (owner-only), and
`$TMPDIR` itself is per-user. If you want to check for or clean one up:
```sh
find "$TMPDIR" -maxdepth 1 -name 'devboost-age-*' -user "$USER" -delete
```

## Which tool holds what

| Secret | Lives in | Why |
|---|---|---|
| GitHub access (git over HTTPS, API) | `gh` (or the provisioned PAT) | first thing a box needs; `gh auth login` is the fallback |
| Every other credential (API tokens, bot tokens, …) | `pass` — see [pass.md](pass.md) | per-device keys, auto-sync, revocable |
| Bootstrap-only values (`GIT_USER`, `GIT_EMAIL`, `GITHUB_PAT`) | the `age` bundle | zero-touch installs before anything else exists |

The age bundle never carries a GPG key: each device makes its own and is approved from
another device.
