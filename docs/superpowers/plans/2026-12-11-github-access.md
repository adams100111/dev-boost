# `devboost github` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use sdd-lanes:sdd-lanes to implement this plan task-by-task. Steps use
> checkbox (`- [ ]`) syntax for tracking.

**Goal:** One command, `devboost github`, that takes a machine from nothing to working GitHub access over SSH (gh
login, this machine's key, registration reported, SSH proven, an agent when the key has a passphrase), plus `status`
and `unlock`.

**Architecture:** Shared logic in two private modules (`_github_access.py`: gh, key, registration, SSH proof;
`_ssh_agent.py`: the machine's agent on Linux and macOS), used by a new Typer sub-app `cli/github_cmd.py` and by the
existing `ssh-setup` module and `secrets` menu. Shell fragments gain an agent-env hook and a login-only unlock prompt.

**Tech Stack:** Python 3.12, Typer, rich, the `Executor` seam (`RealExecutor`/`FakeExecutor`/`tests.scripted.Scripted`),
urllib via `exec/primitives/github.py`, bash/zsh fragments deployed by chezmoi.

**Spec:** `docs/superpowers/specs/2026-12-11-github-access-design.md`

## Global Constraints

- Merge gates: `uv run ruff check`, `uv run mypy` (strict, covers `tests/`), `uv run pytest` (from `engine/`).
- Never replace, re-encrypt, move or delete an existing key; never create a second key for one machine.
- Never prompt when `_credentials.is_interactive()` is False; report `needs you` with the exact command instead.
- Never a silent "already done": every check reports what it found.
- The zero-touch bundle path (`secrets` source 1) is unchanged.
- The machine key is `~/.ssh/id_ed25519`; new keys are titled `devboost:<hostname>` (`socket.gethostname()`).
- Linux agent socket: `$XDG_RUNTIME_DIR/openssh_agent`; never a forwarded agent.

## Decisions

| # | Decision | From |
|---|---|---|
| D1 | `devboost github` / `status` / `unlock` | spec 4.1 |
| D2 | gh login argv `gh auth login --hostname github.com --git-protocol ssh --web --skip-ssh-key` | spec 4.2 |
| D3 | `secrets` menu reuses the login with `--git-protocol https` | spec 4.2 |
| D4 | Registration matched by key body; another account → warning, nothing changed | spec 4.4 |
| D5 | Unlock prompt only in a login shell on a TTY; declining remembered per boot | spec 4.5 |
| D6 | `status` exits 1 only on `✗` | spec 4.1 |

## File Structure

| File | Responsibility |
|---|---|
| `engine/src/devboost/exec/primitives/github.py` (modify) | `list_ssh_keys`; `upload_ssh_key` distinguishes "already in use" |
| `engine/src/devboost/modules/_github_access.py` (create) | gh status/login/scope, machine key, registration, SSH proof |
| `engine/src/devboost/modules/_ssh_agent.py` (create) | agent setup (systemd / launchd), state, unlock |
| `engine/src/devboost/cli/github_cmd.py` (create) | the sub-app, the summary table, exit codes |
| `engine/src/devboost/cli/app.py` (modify) | register the sub-app |
| `engine/src/devboost/modules/ssh_setup.py` (modify) | report registration via `_github_access` |
| `engine/src/devboost/modules/_credentials.py` (modify) | `_run_gh_login` → `_github_access.login(protocol="https")` |
| `dotfiles/dot_config/devboost/shell.bash`, `shell.zsh` (modify) | agent env + login unlock prompt |
| `docs/credentials.md`, `README.md` (modify) | the command |

## Lanes

| Wave | Lane | Tasks | Owns files | Consumes (from) |
|---|---|---|---|---|
| 1 | A | 1, 2, 3 | `github.py`, `_github_access.py` | — |
| 1 | B | 4, 5 | `_ssh_agent.py`, `shell.bash`, `shell.zsh` | — |
| 2 | C | 6, 7 | `github_cmd.py`, `app.py`, `ssh_setup.py`, `_credentials.py`, docs | A, B |

## Review Focus

1. **Owner already signed in and key already registered (hp-ubts today)** → `devboost github` changes nothing and
   reports `already on GitHub as "hp-ubts-key"`. Test in Task 6.
2. **Unattended run with no gh login** → no prompt, exit 1, `needs you: devboost github`. Test in Task 6.
3. **Key with passphrase, agent empty, non-login sub-shell (herdr pane)** → no prompt, ever. Test in Task 5.
4. **gh token lacks `admin:public_key`** → refresh offered at a TTY; unattended → `needs you` with the refresh
   command, registration line says it could not list keys. Test in Task 3/6.
5. **`ssh -T` reports a different user than gh** → `!` warning, exit 0. Test in Task 6.

---

### Task 1: list keys and tell "already in use" apart   (Lane A, risk: normal)

**Files:** Modify `engine/src/devboost/exec/primitives/github.py`; Test `engine/tests/exec/test_github_keys.py`.
**Interfaces:** Produces `RegisteredKey(id: int, title: str, key: str, created_at: str)` (frozen dataclass),
`list_ssh_keys(pat: str, *, api: str = API, http: HttpFn = _urllib_http) -> list[RegisteredKey]`,
`KeyInUse(GithubError)`.
**Exact values:** `GET {api}/user/keys`; `POST {api}/user/keys`; GitHub's 422 body contains `key is already in use`.
**Behaviour:**
- `list_ssh_keys` returns every key, `key` stripped of its comment (first two fields), raises `GithubError` on non-2xx.
- `upload_ssh_key` raises `KeyInUse` on a 422 whose body says `key is already in use`; other behaviour unchanged.
**Tests (write first):**
- `test_list_ssh_keys_reads_title_body_and_date` — fake http returning two keys → two `RegisteredKey`s.
- `test_list_ssh_keys_raises_on_403` — 403 → `GithubError`.
- `test_upload_in_use_raises_key_in_use` — GET empty, POST 422 `key is already in use` → `KeyInUse`.
- `test_upload_other_422_is_plain_error` — POST 422 other message → `GithubError`, not `KeyInUse`.
**Task gate:** `uv run pytest tests/exec/test_github_keys.py`

### Task 2: the machine key, its registration, and the SSH proof   (Lane A, risk: high)

**Files:** Create `engine/src/devboost/modules/_github_access.py`; Test `engine/tests/modules/test_github_access.py`.
**Interfaces:** Consumes Task 1. Produces:
- `KeyInfo(path: Path, fingerprint: str, encrypted: bool)`; `key_info(ctx: Ctx) -> KeyInfo | None`
- `ensure_key(ctx: Ctx, *, interactive: bool) -> KeyInfo`
- `other_keys() -> list[str]` (private-key file names in `~/.ssh` besides `id_ed25519`)
- `Registration(state: Literal["registered","added","elsewhere","unlisted"], title: str = "", created_at: str = "", reason: str = "")`;
  `registration(ctx: Ctx, pat: str, info: KeyInfo, *, http: HttpFn | None = None) -> Registration`
- `SshProof(ok: bool, user: str = "", reason: Literal["", "locked", "denied", "hostkey", "other"] = "")`;
  `ssh_proof(ctx: Ctx) -> SshProof`
**Exact values:** fingerprint `ssh-keygen -lf <key>.pub`; encrypted test `ssh-keygen -y -P "" -f <key>` (non-zero ⇒
encrypted); keygen `ssh-keygen -t ed25519 -C devboost:<hostname> -f <key>` plus `-N ""` only when not interactive;
proof `ssh -T -o BatchMode=yes git@github.com`, success = output matches `Hi (\S+)! You've successfully authenticated`
(exit code 1 is success, F10); `Permission denied (publickey)` ⇒ denied; `Host key verification failed` ⇒ hostkey.
**Behaviour:**
- `ensure_key` never touches an existing key; interactive keygen runs with `interactive=True` so ssh-keygen asks the
  passphrase itself (printed hint before it: spec 4.3 line, verbatim).
- `registration`: match by body → `registered` (title, created_at); else upload → `added`; `KeyInUse` → `elsewhere`;
  listing refused (`GithubError` on GET) → `unlisted` with the HTTP reason.
- `ssh_proof` with `denied` and `info.encrypted` and an empty agent (`ssh-add -l` exit 1) reports `locked`, not denied.
**Tests (write first):**
- `test_existing_key_is_reported_not_regenerated` — key + pub present → no `ssh-keygen -t` call; fingerprint parsed.
- `test_encrypted_key_detected` — `ssh-keygen -y` exit 1 → `encrypted=True`.
- `test_unattended_keygen_has_empty_passphrase` / `test_interactive_keygen_lets_ssh_keygen_ask` — argv with/without `-N ""`.
- `test_registered_by_body_reports_its_title_and_date` — list has body under `hp-ubts-key` → `registered`, no POST.
- `test_unregistered_is_added_as_devboost_host` / `test_in_use_elsewhere_is_reported` / `test_unlistable_token_is_unlisted`.
- `test_ssh_proof_success_parses_user`, `…_denied`, `…_hostkey`, `…_locked_when_encrypted_and_agent_empty`.
- `test_other_keys_lists_private_keys_only` — `id_rsa`, `id_rsa.pub`, `config`, `known_hosts` → `["id_rsa"]`.
**Task gate:** `uv run pytest tests/modules/test_github_access.py`

### Task 3: gh status, login and scope   (Lane A, risk: normal)

**Files:** Modify `_github_access.py`; Test same file as Task 2.
**Interfaces:** Produces `GhStatus(user: str, scopes: tuple[str, ...], protocol: str)`;
`gh_status(ctx: Ctx) -> GhStatus | None`; `login(ctx: Ctx, *, protocol: Literal["ssh","https"]) -> bool`;
`has_key_scope(st: GhStatus) -> bool`; `refresh_key_scope(ctx: Ctx) -> bool`.
**Exact values:** login argv `["gh","auth","login","--hostname","github.com","--git-protocol",protocol,"--web","--skip-ssh-key"]`
then `["gh","auth","setup-git"]`; scope `admin:public_key`; refresh argv
`["gh","auth","refresh","--hostname","github.com","--scopes","admin:public_key"]`; headless line (print before
login): `Open https://github.com/login/device on any device and enter the code below`.
**Behaviour:**
- `gh_status` parses `gh auth status --hostname github.com` (user, `Token scopes:`, `Git operations protocol:`);
  None when not signed in.
- Headless (`ctx.os.headless`): login runs with `GH_BROWSER` pointed at a no-op so gh's `xdg-open` errors never print,
  and without `--clipboard`. *First step of the task: confirm against gh's docs/`gh help environment` that
  `GH_BROWSER` is the variable gh reads; record the source in a code comment.*
- gh missing → install via `pkg.install(ctx, "github-cli" if arch else "gh")` (moved from `_credentials`).
**Tests (write first):**
- `test_gh_status_parses_user_scopes_protocol` — hp-ubts' real `gh auth status` text (spec F6) → fields.
- `test_login_argv_is_exact` / `test_headless_login_sets_gh_browser_and_prints_device_line` /
  `test_desktop_login_leaves_browser_alone`.
- `test_missing_key_scope_detected` / `test_refresh_argv_is_exact`.
**Task gate:** `uv run pytest tests/modules/test_github_access.py`

### Task 4: the machine's ssh-agent   (Lane B, risk: high)

**Files:** Create `engine/src/devboost/modules/_ssh_agent.py`; Test `engine/tests/modules/test_ssh_agent.py`.
**Interfaces:** Produces `AGENT_ENV = ~/.config/devboost/ssh-agent.env` (Path fn `agent_env() -> Path`);
`machine_socket() -> str`; `AgentState = Literal["not-needed","unlocked","locked","not-set-up"]`;
`ensure_agent(ctx: Ctx) -> None`; `agent_state(ctx: Ctx, key: KeyInfo) -> AgentState`; `unlock(ctx: Ctx, key: Path) -> bool`.
**Exact values:** Linux socket `${XDG_RUNTIME_DIR}/openssh_agent`; distro unit `ssh-agent.socket`
(`systemctl --user enable --now ssh-agent.socket`); own unit when absent:
`~/.config/systemd/user/devboost-ssh-agent.service` with `ExecStart=/usr/bin/ssh-agent -D -a %t/openssh_agent`;
linger `loginctl enable-linger <user>` (sudo); `~/.config/environment.d/50-devboost-ssh-agent.conf` =
`SSH_AUTH_SOCK=${XDG_RUNTIME_DIR}/openssh_agent`; `agent_env()` = `export SSH_AUTH_SOCK="$XDG_RUNTIME_DIR/openssh_agent"`.
macOS: `ssh-add --apple-use-keychain <key>` (the `UseKeychain yes` config line is Task 7's, in `ssh_setup.py`'s
managed block, which Lane C owns).
**Behaviour:**
- Linux: use the distro socket unit when `systemctl --user cat ssh-agent.socket` succeeds, else write + enable the
  own unit; then linger, environment.d, `agent_env()`. Idempotent: unchanged files are not rewritten.
- *First step: check which user units Fedora's `openssh-clients` and Arch's `openssh` ship (package file lists);
  record in a code comment.*
- `unlock` runs `ssh-add <key>` with `env={"SSH_AUTH_SOCK": machine_socket()}`, `interactive=True` (Linux); macOS
  uses the Keychain variant.
- `agent_state`: key not encrypted → `not-needed`; Linux socket absent → `not-set-up`; `ssh-add -l` (machine socket)
  lists the key's fingerprint → `unlocked`, else `locked`.
**Tests (write first):**
- `test_linux_uses_distro_socket_unit_when_present` / `test_linux_writes_own_unit_when_absent`.
- `test_linger_and_environment_d_written` / `test_second_run_rewrites_nothing`.
- `test_unlock_targets_machine_socket_not_forwarded` — env `SSH_AUTH_SOCK=/tmp/forwarded` → call env names machine socket.
- `test_macos_unlock_uses_keychain` / `test_agent_state_each_value`.
**Task gate:** `uv run pytest tests/modules/test_ssh_agent.py`

### Task 5: shell fragments: agent env and the login-only prompt   (Lane B, risk: high)

**Files:** Modify `dotfiles/dot_config/devboost/shell.bash`, `shell.zsh`; Test `engine/tests/dotfiles/test_ssh_unlock_prompt.py`.
**Interfaces:** Consumes Task 4's `agent_env()` path and socket.
**Exact values:** prompt `Unlock your GitHub key for agents? [Y/n] `; decline marker
`$XDG_RUNTIME_DIR/devboost-ssh-unlock-declined`.
**Behaviour:**
- When `~/.config/devboost/ssh-agent.env` exists, source it (both shells). Nothing else happens without it.
- Prompt only when all hold: login shell (`shopt -q login_shell` / `[[ -o login ]]`), stdin is a TTY, the key is
  encrypted (`ssh-keygen -y -P "" -f ~/.ssh/id_ed25519` fails), `ssh-add -l` against the machine socket has no
  identities, and no decline marker. Yes → `ssh-add ~/.ssh/id_ed25519`; No → touch the marker.
- Cheap: no `devboost` invocation at shell start.
**Tests (write first)** (bash via the existing `_bash`/`MakeBin` pattern in `test_shell_split.py`; zsh when present):
- `test_no_agent_env_means_no_output_and_no_prompt`.
- `test_login_tty_encrypted_empty_agent_prompts` (run under `script` for a TTY, `bash -l`).
- `test_non_login_subshell_never_prompts` — Review Focus 3.
- `test_decline_writes_marker_and_is_not_asked_again`.
- `test_unlocked_agent_does_not_prompt`.
**Task gate:** `uv run pytest tests/dotfiles/test_ssh_unlock_prompt.py tests/dotfiles/test_shell_split.py`

### Task 6: the `devboost github` command   (Lane C, risk: high)

**Files:** Create `engine/src/devboost/cli/github_cmd.py`; Modify `engine/src/devboost/cli/app.py`; Test `engine/tests/cli/test_github_cmd.py`.
**Interfaces:** Consumes Tasks 1–4. Produces `app: typer.Typer` registered as `github`; `Row(mark: Literal["✓","✗","!","–"], name: str, text: str)`;
`collect(ctx: Ctx) -> list[Row]` (read-only); `setup(ctx: Ctx) -> list[Row]`.
**Exact values:** summary title `GitHub access on <hostname>`; row names `gh`, `key`, `on GitHub`, `SSH`, `agent`,
`token`, `other keys`; lines quoted in spec 4.2–4.6 verbatim (e.g. `already on GitHub as "<title>" (added <date>)`,
`key works over SSH as <ssh-user>, but gh is signed in as <gh-user>`, `not needed (key has no passphrase)`,
`stored in plain text (~/.config/gh/hosts.yml): no keyring on this machine`).
**Behaviour:**
- `devboost github` (no subcommand) = `setup`: gh (login/scope) → key → host keys (`seed_github_host_keys`) →
  registration → agent (only when encrypted) → `unlock` when the agent is empty → summary. Unattended: skips every
  prompt, the affected row is `✗ needs you: devboost github`.
- `status` = `collect` + summary; changes nothing (asserted: no write/upload/keygen calls). `unlock` = `_ssh_agent.unlock`.
- Exit 1 iff any `✗` (D6); `!` rows (plain-text token, other account) keep 0.
- Plain-text token detected by `gh auth status` output containing `(…/hosts.yml)` with no keyring line.
**Tests (write first):**
- `test_set_up_machine_changes_nothing_and_reports_registered` — Review Focus 1.
- `test_unattended_without_login_asks_nothing_and_exits_1` — Review Focus 2.
- `test_missing_scope_unattended_says_refresh_command` — Review Focus 4.
- `test_other_account_is_a_warning_exit_0` — Review Focus 5.
- `test_status_never_writes` / `test_encrypted_key_sets_up_agent_and_unlocks` / `test_plain_key_skips_agent`.
**Task gate:** `uv run pytest tests/cli/test_github_cmd.py`

### Task 7: `ssh-setup`, the `secrets` menu, and docs   (Lane C, risk: normal)

**Files:** Modify `engine/src/devboost/modules/ssh_setup.py`, `engine/src/devboost/modules/_credentials.py`,
`docs/credentials.md`, `README.md`; Test `engine/tests/modules/test_ssh_setup.py` (extend), `engine/tests/modules/test_credentials*.py` (extend).
**Interfaces:** Consumes Tasks 2–3.
**Behaviour:**
- On macOS the managed ssh config block gains `IgnoreUnknown UseKeychain` + `UseKeychain yes` (spec 4.5).
- `ssh-setup` keeps its credential sources; replaces the silent upload with `registration(...)` and logs
  `ssh-setup: key already on GitHub as "<title>"` / `added to GitHub as "<title>"` / the `elsewhere` / `unlisted`
  line (warn, non-blocking). Its marker is written for `registered` and `added` only.
- `_run_gh_login` calls `_github_access.login(ctx, protocol="https")` (D3); gh install moved there.
- `docs/credentials.md`: a "One command: `devboost github`" section; README command list row.
**Tests (write first):**
- `test_macos_block_has_use_keychain` / `test_linux_block_has_no_use_keychain`.
- `test_ssh_setup_reports_already_registered_title` / `test_ssh_setup_reports_in_use_elsewhere_without_marker`.
- `test_secrets_menu_login_uses_https_and_skip_ssh_key`.
**Task gate:** `uv run pytest tests/modules/test_ssh_setup.py tests/modules -k credentials`

### Milestone gate (after Task 7)

`uv run ruff check && uv run mypy && uv run pytest` (full), then real checks:
hp-ubts `uv run devboost github status` → `✓` rows, `on GitHub "hp-ubts-key"`, exit 0, nothing changed;
the Mac `devboost github status` from the worktree → summary, nothing changed.
