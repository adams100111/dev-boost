# Runner profile and `devboost runner` Implementation Plan (plan-lite)

> **For agentic workers:** execute with `sdd-lanes` (plugin `sdd-lanes@sdd-lanes`). Format:
> `skills/sdd-lanes/plan-lite.md` in that plugin. Tests first, from the **Tests** list of each task; no task in this
> plan ships full implementation code. Steps use checkbox (`- [ ]`) syntax for tracking.

**Status:** ready. The owner confirmed the decisions below on 2026-12-04, asking for the production-ready option in each case.

**Goal:** One command, `devboost runner`, creates a capped, no-sudo account that holds only what a `runners` machine
needs: the agent CLIs and the owner's agent rules and skills.

**Architecture:** A new `agent-config` module applies the agent subset of the existing chezmoi source, so skills no
longer need the whole workstation dotfiles. A `runner` profile lists the lean set. `devboost runner` reuses the
`accounts` path as `devboost brain` does, plus the existing-account guard `accounts create` has and `brain` lacks.
Two existing defects that would make the result wrong on a fresh account are fixed first: a demoted command neither
finds tools in the account's own home nor checks for them there, and `claude-code` installs outside `~/.local/bin`.

**Tech Stack:** Python 3 (Typer, Pydantic), uv, pytest with `FakeExecutor`, chezmoi, systemd slices via `accounts`.

**Spec:** `docs/superpowers/specs/2026-12-04-runner-profile-design.md` (D1-D10), corrected in the same change as this
plan. This plan covers its milestones M1 and M3 and the unit-level part of M5. Not in this plan: M2 (one machine set
up for real, an owner step, listed at the end), M4 (`--containers rootless`, waits for a project to pass a gate under
it) and M5's VM proof.

## Global Constraints

- Merge gates, run from `engine/`: `uv run ruff check`, `uv run mypy` (strict), `uv run pytest -n 4`.
- One typed file per module, `@register`, `requires` as class refs, side effects only through `ctx.ex`
  (`docs/adding-a-module.md`). Every module's `profiles` must name profiles that exist in `profiles.toml`
  (`core/registry.py:71`).
- The command never signs in to an agent CLI, never copies a login, and never installs or registers `runners`.
- It never changes an account it did not create unless the owner passes `--adopt`.
- No machine names in any file. No terminal multiplexer in the `runner` profile.
- Conventional Commits. **No `Co-Authored-By` trailer and no Claude/Anthropic/AI attribution.**
- After any `profiles.toml` change: regenerate the README table with
  `uv run --project engine python scripts/gen_profiles_table.py` and paste it between the
  `<!-- BEGIN generated profiles table (scripts/gen_profiles_table.py) -->` markers.

## Review Focus

1. **`devboost runner --name <an account that already exists and is in daily use>`:** it must refuse, not strip that
   account's sudo and Docker rights (Task 7).
2. **A workstation that installs only `claude` or `codex`** must still get the full dotfiles it gets today (Task 2).
3. **Root already has a tool, the new account does not:** the account's bootstrap must install it, and a tool the
   bootstrap just put in the account's `~/.local/bin` must be found by the next module (Task 5).
4. **A fresh account has no `gh` and no GitHub token:** `mise` and the skills install must still complete (Task 2).
5. **A machine that already has `claude` from npm or Homebrew** must end with one working `claude` at
   `~/.local/bin/claude` and be told about the other copy (Task 3).

## Decisions

| # | Decision | Why |
|---|---|---|
| P1 | The subset module is `agent-config`, and it becomes the dependency of `claude-skills` and `codex-skills` in place of `Dotfiles`. The `claude` and `codex` profiles gain an explicit `dotfiles` token so a workstation's result is unchanged | The skills modules use the dotfiles source only for the lock file and vendored skills (`claude_skills.py:84-104`); requiring the whole shell chain (`shell.py:434`) was incidental. This changes module wiring for every dev-boost user, not only runner accounts |
| P2 | `agent-config` applies exactly: `.claude/CLAUDE.md`, `.claude/rules`, `.claude/skills`, `.agents/skills`, `.agents/.skill-lock.json`, `.codex/AGENTS.md`. Not applied: `.claude/hooks`, `.claude/statusline.sh`, `.codex/hooks`, `.codex/hooks.json` | Those four are workstation extras; the Codex hook calls a multiplexer script |
| P3 | `claude-code` installs with the native installer, which puts the binary at `~/.local/bin/claude`, on every OS and every profile | Claude Code's docs name the native install at that path as recommended. `runners` looks in `~/.local/bin`, and the npm copy needs `node` on PATH to run. It changes how every workstation gets Claude Code |
| P4 | Modules that call `npx` ensure Node themselves through one helper; `claude-code` no longer does it for them | Today `claude_code.py` is the only thing that installs Node for `claude-skills` and `claude-mcp`; P3 would remove it silently |
| P5 | A demoted command runs with the target account's `~/.local/bin` and mise shims on PATH, and a demoted `which` asks the same question the same way | Today `which` asks root's PATH (`exec/executor.py:224`) and `run` uses whatever PATH sudo gives. It changes every account bootstrap, `brain` included |
| P6 | Default caps: RAM 60% of the machine's memory (whole GB, at least 2G), CPU `(cores − 1) × 100%` (at least `100%`), tasks `4096`, no disk quota. All are flags | A runner account should not be able to take the whole machine; the owner reviews them, as with `brain` |
| P7 | `--containers` accepts `none` (default) and `root-daemon` in this plan; `rootless` is added by its own plan (spec M4) | It needs host packages and a per-account daemon that nothing here builds |
| P8 | `devboost runner --dry-run` prints the account recipe and the profile's module order, and changes nothing | Spec §7; `brain --dry-run` prints neither today |
| P9 | `devboost runner` refuses an OS account that exists and is not in the registry unless `--adopt` is given, and refuses a registry entry that bootstraps a different profile | `reconcile.apply_user` applies privilege to whatever user it is given (`accounts/reconcile.py:44`); the guard lives only in `accounts create` (`cli/accounts.py:77`) |
| P10 | The profile lists neither `git` nor `jq` | `runners add` installs both for itself; the profile holds only what dev-boost alone provides |
| P11 | A runner account's agent CLIs are **pinned**: the versions come from `catalog.toml`, and background auto-update is off for that account. Workstations keep updating themselves as today | The owner asked for pinned, reproducible accounts; agent workers need Claude Code 2.1.259 or newer |
| P12 | On a runner account the "Finishing a development branch" section of the global `CLAUDE.md` and `AGENTS.md` is replaced by a runner version: commit, push, report, never merge | The owner's version tells an agent to merge its own pull requests; a lane worker pushes and reports, and the lead or the owner decides what merges. One source file, one replaced section, no second copy of the rules |
| P13 | P11 and P12 live in one module, `runner-account-config`, in the `runner` profile only | They are the only things that differ between a runner account and a workstation |

## File Structure

| File | Responsibility |
|---|---|
| `engine/src/devboost/modules/agent_config.py` (new) | `AgentConfig`: apply and stamp the agent subset |
| `engine/src/devboost/modules/mise.py` | `ensure_node(ctx)` helper; GitHub credential step tolerant of a missing `gh` |
| `engine/src/devboost/modules/claude_skills.py`, `codex_skills.py`, `claude_mcp.py`, `codex_code.py`, `browser_mcp.py`, `_lsp.py` | Requirements per P1/P4; call `ensure_node` |
| `engine/src/devboost/modules/claude_code.py` | Native installer; no `Mise` requirement |
| `engine/src/devboost/modules/runner_account_config.py` (new), `data/runner/finish-branch.md` (new), `catalog.toml`, `engine/src/devboost/media/catalog.py` | Pins, auto-update off, the runner finish rule |
| `profiles.toml`, `README.md` | `runner` profile; `dotfiles` token in `claude` and `codex`; regenerated table |
| `engine/src/devboost/exec/executor.py` | `DemotingExecutor.run` PATH and `which` |
| `engine/src/devboost/exec/primitives/usermgmt.py` | Quota package name per OS family |
| `engine/src/devboost/cli/runner.py` (new) | `runner_user(...)`, `default_caps(...)` |
| `engine/src/devboost/cli/app.py` | `runner` command |
| `docs/runner.md` (new), `docs/remote-fleet.md`, `docs/agents.md` | Operator docs |

## Lanes

| Wave | Lane | Tasks | Owns files | Consumes (from) |
|---|---|---|---|---|
| 1 | A | 1, 2, 3, 4 | `modules/agent_config.py`, `modules/runner_account_config.py`, `data/runner/*`, `catalog.toml`, `media/catalog.py`, `modules/mise.py`, `modules/claude_skills.py`, `modules/codex_skills.py`, `modules/claude_mcp.py`, `modules/codex_code.py`, `modules/browser_mcp.py`, `modules/_lsp.py`, `modules/claude_code.py`, `profiles.toml`, `README.md`, tests under `tests/modules` and the profile tests under `tests/cli`, `tests/core` | — |
| 1 | B | 5, 6 | `exec/executor.py`, `exec/primitives/usermgmt.py`, tests under `tests/exec`, `tests/accounts`, `tests/primitives` | — |
| 2 | C | 7, 8 | `cli/runner.py`, `cli/app.py`, `docs/*`, `tests/cli/test_runner_helpers.py`, `tests/cli/test_runner_cli.py` | the `runner` profile (A); demoted PATH and `which` (B) |

---

### Task 1: `agent-config` and the first `runner` profile   (Lane A, risk: normal)

**Files:** Create `engine/src/devboost/modules/agent_config.py`. Modify `profiles.toml`. Test
`engine/tests/modules/test_agent_config.py`, `engine/tests/cli/test_runner_profile.py`.
**Interfaces:** Consumes `devboost.modules.base.Chezmoi`, `settings.root`. Produces `class AgentConfig(Module)` with
`name = "agent-config"`, `category = "shell"`, `requires = (Chezmoi,)`, `profiles = ("runner",)`, `portable = True`,
and the constant `AGENT_TARGETS: tuple[str, ...]`.
**Exact values:** `AGENT_TARGETS = (".claude/CLAUDE.md", ".claude/rules", ".claude/skills", ".agents/skills",
".agents/.skill-lock.json", ".codex/AGENTS.md")`. Source paths hashed for the stamp: `private_dot_claude/CLAUDE.md`,
`private_dot_claude/rules`, `private_dot_claude/skills`, `private_dot_agents`, `private_dot_codex/AGENTS.md`. Stamp
file `~/.config/devboost/agent-config.sha256`. argv: `["chezmoi", "apply", "--force", "--source", <root>/dotfiles,
"--destination", <home>, *<absolute targets>]`. Profile line, with this comment above it:
`# runner — the lean set for a runners machine account: agent CLIs, rules and skills. No plugins, MCP servers,
editors or shell extras. Separate entry point; not part of full, macos, server or brain-tools.`
`runner = ["claude-code","codex-code","agent-config"]`
**Behaviour:**
- `install` creates each target's parent directory, runs the one `chezmoi apply` with the targets, and writes the
  stamp only if the apply succeeded.
- `verify` is true only when the stamp equals the current digest of the hashed source paths and
  `~/.agents/.skill-lock.json` exists.
- A failed apply raises the engine's install error and writes no stamp.
- It never touches the four paths P2 excludes. It is safe after a full `dotfiles` apply.
- `runner` appears in none of `full`, `macos`, `server`, `brain-tools`.
**Tests (write first):**
- `test_install_applies_exactly_the_agent_targets` — FakeExecutor, tmp HOME → one chezmoi call whose trailing args are
  the six targets under HOME, in order.
- `test_install_creates_parent_dirs` — empty HOME → `.claude`, `.agents`, `.codex`, `.config/devboost` exist.
- `test_verify_false_without_stamp_true_after_install`; `test_verify_false_when_source_changes`;
  `test_verify_false_when_lock_file_missing`; `test_failed_apply_writes_no_stamp`.
- `test_targets_are_a_subset_of_the_dotfiles_source` — every target has a source entry under `dotfiles/`.
- `test_runner_not_in_aggregates` — for each of the four aggregates.
**Implementation notes:** hash the listed paths with the method of `Dotfiles._source_digest` (`shell.py:444`); keep a
separate stamp file.

- [ ] Write the tests; run `uv run pytest tests/modules/test_agent_config.py tests/cli/test_runner_profile.py`; fail.
- [ ] Implement; pass; `uv run mypy && uv run ruff check`.
- [ ] Commit `feat(agent-config): apply the agent subset of the dotfiles`.

### Task 2: skills depend on `agent-config`; Node is ensured where it is used   (Lane A, risk: high)

**Files:** Modify `modules/mise.py`, `modules/claude_skills.py` (line 170 region), `modules/codex_skills.py` (line 25
region), `modules/claude_mcp.py` (line 35 region), `modules/codex_code.py`, `modules/browser_mcp.py` (line 96 region),
`modules/_lsp.py` (line 88 region), `profiles.toml`, `README.md`. Test
`tests/modules/test_claude_skills.py`, `test_codex_skills.py`, `test_mise.py`, `tests/cli/test_runner_profile.py`, and
whichever of `tests/cli/test_terminal_profiles.py`, `test_macos_desktop_profiles.py`, `tests/core/test_m5_profile_seed.py`
pin the contents of `claude` or `codex`.
**Interfaces:** Consumes `AgentConfig` (Task 1). Produces `mise.ensure_node(ctx: Ctx) -> None` (installs `node@lts`
globally through mise only when `node` is missing); `ClaudeSkills.requires = (ClaudeCode, AgentConfig, Mise)`,
`after = (Dotfiles,)`; `CodexSkills.requires = (CodexCode, AgentConfig, Mise)`, `after = (Dotfiles,)`;
`ClaudeMcp.requires = (ClaudeCode, Dotfiles, Mise)`; `BrowserMcp.requires = (Dotfiles, Mise)`.
**Exact values:**
`runner = ["claude-code","codex-code","agent-config","claude-skills","codex-skills"]` (Task 4 appends `runner-account-config`);
`claude = ["dotfiles","claude-code","claude-plugins","claude-skills","claude-mcp"]`;
`codex = ["dotfiles","codex-code","codex-config","codex-plugins","codex-mcp","codex-skills"]`.
**Behaviour:**
- On Linux, `runner` resolves with requirements to **exactly** `{agent-config, chezmoi, claude-code, claude-skills,
  codex-code, codex-skills, mise}`.
- Selecting `claude-skills` alone plans none of `dotfiles`, `starship`, `atuin`, `zoxide`, `direnv`. When `dotfiles`
  is also selected it runs before both skills modules.
- `claude` and `codex` still resolve to a set that includes `dotfiles` (Review Focus 2).
- Every module that needs Node, at install time or in what it configures to run later, calls `ensure_node`:
  `claude-skills`, `codex-skills` (`npx skills`), `claude-mcp` and `browser-mcp` (servers started with `npx`),
  `codex-code` (its existing step, now through the helper; it also covers `codex-mcp`, which requires it), and the
  LSP installer in `_lsp.py` for a server whose mise spec uses the `npm:` backend. Read, and unchanged:
  `dev_stacks.py` installs its own Node (`node@22`); `macos_system.py` only names `node_modules` paths.
- First step: `grep -n 'npm\|npx' engine/src/devboost/modules/*.py` and account for every hit in the commit message,
  so a module added since this plan was written is not missed.
- With no lock file after `agent-config` ran, a skills module fails with a message naming
  `dotfiles/private_dot_agents/dot_skill-lock.json`; it does not report success with nothing installed.
- `mise`'s install completes on an account with no `gh` on PATH: the GitHub credential step is skipped with one
  log line, not an error (Review Focus 4).
**Tests (write first):**
- `test_runner_resolves_to_the_exact_lean_set` — Linux `OsInfo` → set equality with the seven names above.
- `test_claude_skills_alone_does_not_pull_the_shell_chain` (and the Codex twin).
- `test_dotfiles_orders_before_skills_when_both_selected`.
- `test_claude_and_codex_still_pull_dotfiles`.
- `test_empty_lock_is_an_error_not_a_pass` — `verify` false and `install` raises.
- `test_ensure_node_installs_only_when_missing` — with and without `node` in `present`.
- `test_skills_install_ensures_node_first` — call order: the mise node call precedes the first `npx`.
- `test_mcp_modules_ensure_node` — `claude-mcp` and `browser-mcp` with no `node` → the mise node call is made.
- `test_npm_backed_lsp_ensures_node` — an `npm:` spec with no `node` → node first; an `aqua:` spec → no node call.
- `test_mise_install_without_gh_skips_the_credential_step`.
- [ ] Tests fail. Implement. Update the profile-pinning tests found by running `tests/cli tests/core`. Regenerate the
  README table. All of `tests/modules tests/cli tests/core` pass; gates.
- [ ] Commit `refactor(skills): depend on agent-config; ensure node where npx is used`.

### Task 3: `claude-code` uses the native installer   (Lane A, risk: high)

**Files:** Modify `modules/claude_code.py`. Test `tests/modules/test_claude_code.py` (create if absent).
**Interfaces:** Produces `ClaudeCode.requires = ()`, description `"Claude Code CLI (native installer)."`.
**Exact values:** install argv `["sh", "-c", "curl -fsSL https://claude.ai/install.sh | bash"]`. Binary path
`~/.local/bin/claude`. Other-copy probes: `npm ls -g @anthropic-ai/claude-code`; on macOS
`brew list --cask claude-code`.
**Behaviour:**
- First step, before any code: confirm on `code.claude.com/docs/en/setup` that the install command and the binary
  path are still exact, and read how `claude install <version>` is written (Task 4 uses it). Stop and report if they differ.
- `verify` is true only when `~/.local/bin/claude` exists, not merely when `claude` is somewhere on PATH.
- `install` runs the native installer and no `npm` or `mise` command.
- Another copy (npm global, Homebrew cask) is **reported, not removed**: one warning naming it and the command that
  removes it. Removing software the owner installed is the owner's step.
- A failed installer raises.
**Tests (write first):**
- `test_install_runs_the_native_installer_only`; `test_verify_checks_the_local_bin_path`;
  `test_other_copy_is_reported_not_removed` (npm probe ok → a warning, no uninstall call);
  `test_failed_installer_raises`.
- [ ] Docs check. Tests fail. Implement. Pass; gates. Commit
  `fix(claude-code): install with the native installer into ~/.local/bin`.

### Task 4: `runner-account-config`: pinned CLIs and the runner finish rule   (Lane A, risk: high)

**Files:** Create `engine/src/devboost/modules/runner_account_config.py`, `data/runner/finish-branch.md`. Modify
`catalog.toml`, `engine/src/devboost/media/catalog.py`, `profiles.toml`, `README.md`. Test
`tests/modules/test_runner_account_config.py`, `tests/media/test_catalog.py` (the existing pin tests' file).
**Interfaces:** Consumes `ClaudeCode`, `CodexCode`, `AgentConfig`. Produces `class RunnerAccountConfig(Module)` with
`name = "runner-account-config"`, `requires = (ClaudeCode, CodexCode, AgentConfig)`, `profiles = ("runner",)`; and
`catalog.agent_cli_pins() -> dict[str, str]` (harness name → version).
**Exact values:** `catalog.toml` block, with a comment giving the date the versions were read and from where:
`[runner-agents]` / `claude-code = "<current stable version, read at task time, not below 2.1.259>"` /
`codex = "<current version, read at task time>"`. Settings written to `~/.claude/settings.json`, merged into what is
there: `{"env": {"DISABLE_AUTOUPDATER": "1"}}`. Section heading replaced in `~/.claude/CLAUDE.md` and
`~/.codex/AGENTS.md`: `## Finishing a development branch — default workflow` (through the line before the next `## `).
`data/runner/finish-branch.md`, verbatim:
```
## Finishing a development branch — runner account
- You are a lane worker on a shared machine. When your work is complete: commit, push your branch, and report what
  you did and what you did not verify.
- NEVER merge a pull request, and never push to a project's default branch. The lead session or the owner decides
  what merges.
```
**Behaviour:**
- First step, before any code: read the current Claude Code setup docs for the exact form of installing a named
  version (`claude install <version>`), and Codex's `install.sh` for a version argument. Write both exact commands
  into this task's notes. If Codex's installer takes no version, pin it by the mechanism its own docs give and say
  which; do not leave it unpinned silently.
- `install` brings each CLI to its pinned version only when `<cli> --version` differs, writes the settings key, and
  replaces the section in both files.
- `verify` is true only when both versions match their pins, the settings key is present, and both files carry the
  runner section and not the workstation one. So a later `agent-config` re-apply, which restores the workstation
  section, makes `verify` false and the next run repairs it.
- `~/.claude/settings.json` that is not valid JSON is left untouched and the step fails with a message naming the
  file, as `claude-statusline` does (`shell.py:667`).
- A pin below `2.1.259` for `claude-code` is refused when the catalog is loaded.
- If the workstation heading is missing from a file, the step fails naming the file and the heading; it never appends
  a second section.
- `runner` profile becomes
  `["claude-code","codex-code","agent-config","claude-skills","codex-skills","runner-account-config"]`.
**Tests (write first):**
- `test_source_files_still_carry_the_heading` — both dotfiles source files contain the exact heading (so a rename in
  the source fails CI here, not on a runner).
- `test_install_replaces_the_section_in_both_files` — the rest of each file is byte-identical.
- `test_verify_false_after_agent_config_reapply` — apply, restore the workstation text, → false.
- `test_missing_heading_fails_and_changes_nothing`.
- `test_pin_installs_only_when_version_differs` — for each CLI.
- `test_settings_merge_keeps_other_keys`; `test_invalid_settings_json_left_untouched_and_fails`.
- `test_catalog_refuses_claude_pin_below_floor`; `test_agent_cli_pins_reads_the_block`.
- `test_runner_resolves_to_the_exact_lean_set` (Task 2's test) gains `runner-account-config`.
- [ ] Docs read. Tests fail. Implement. Regenerate the README table. `tests/modules tests/media tests/cli` pass; gates.
- [ ] Commit `feat(runner): pin the agent CLIs and set the runner finish rule`.

### Task 5: demoted commands see the account's own tools   (Lane B, risk: high)

**Files:** Modify `exec/executor.py` (`DemotingExecutor.run`, `.which`). Test `tests/exec/test_demoting_executor.py`
(replace `test_which_delegates`, update `test_unprivileged_command_demoted_to_target_user`),
`tests/accounts/test_bootstrap.py`.
**Interfaces:** Produces: demoted argv
`["sudo", "-u", <user>, "-H", "sh", "-c", 'PATH="$HOME/.local/bin:$HOME/.local/share/mise/shims:$PATH" exec "$@"', "sh", *argv]`;
`which(cmd)` runs the demoted form of `["sh", "-c", 'command -v "$1" >/dev/null', "sh", cmd]` and returns its success.
**Behaviour:**
- First step: reproduce the defect before changing anything. In a container or VM with a fresh user and a
  user-level tool at `~/.local/bin/x`, run `sudo -u <user> -H x` and record whether it is found; and check how
  `brain`'s bootstrap gets past it today. Put the evidence in the commit message. If `run` is not broken, only
  `which` changes and the PATH string is dropped from `run`.
- `which` is true only when the target user can run `cmd` with that PATH. Root having `cmd` does not make it true.
- `run` and `which` use the same PATH, so a true `which` never precedes a "command not found".
- `sudo=True` commands are unchanged. `stdin`, `env`, `cwd`, `interactive` and `timeout` pass through unchanged.
**Tests (write first):**
- `test_demoted_argv_carries_the_account_path` — exact argv above.
- `test_which_true_when_probe_succeeds`; `test_which_false_when_only_root_has_it`.
- `test_which_and_run_share_one_path_string` — the PATH literal appears once in the module and both use it.
- `test_bootstrap_installs_what_root_already_has` — root has `mise`, the user does not → the user's install runs.
- [ ] Reproduce. Tests fail. Implement. Run all of `tests/exec tests/accounts`; gates. Commit
  `fix(accounts): demoted commands find and check the account's own tools`.

### Task 6: quota package name on the Arch family   (Lane B, risk: normal)

**Files:** Modify `exec/primitives/usermgmt.py` (lines 232-236 region). Test `tests/primitives/test_usermgmt.py`.
**Exact values:** package `quota` on the Fedora and Debian families, `quota-tools` on the Arch family.
**Behaviour:** the existing "skipped: cannot install quota tools" path stays for an unsupported OS; on Arch the install
is attempted with the right name. Admin-group detection and `useradd` are unchanged.
**Tests (write first):**
- `test_quota_install_uses_quota_tools_on_arch` — Arch `OsInfo`, ext4 with quota on, no `setquota` → the install call
  names `quota-tools`.
- `test_create_user_and_caps_on_arch_family` — the existing Fedora create/caps test parametrised with an Arch
  `OsInfo`: same `useradd`, slice file and `set-property` calls.
- [ ] Tests fail. Implement with the project's `OsMap`. Pass; gates. Commit
  `fix(accounts): quota package name on the Arch family`.

### Task 7: `devboost runner`   (Lane C, risk: high)

**Files:** Create `cli/runner.py`. Modify `cli/app.py` (after `brain`). Test `tests/cli/test_runner_helpers.py`,
`tests/cli/test_runner_cli.py`.
**Interfaces:** Consumes `merge_flags` (`accounts/form.py:25`), `default_ssh_keys` (`cli/brain.py`), `um.exists`,
`load_users`, `reconcile.save`, `reconcile.apply_user`, `bootstrap.bootstrap_user`. Produces
`default_caps(mem_total_kb: int, cpus: int) -> tuple[str, str]` (ram, cpu) and
`runner_user(*, name: str, ssh_keys: tuple[str, ...], ram: str, cpu: str, disk: str | None, tasks: int,
privilege: Privilege) -> ManagedUser`.
**Exact values:** flags `--name` (default `runner`), `--ram`, `--cpu`, `--disk` (default none), `--tasks` (default
`4096`), `--ssh-key` (repeatable), `--containers` (`none`|`root-daemon`, default `none`), `--privilege` (default
`none`), `--adopt`, `--dry-run`, `--force`, `--apply/--no-apply`. Recipe: `shell="/bin/bash"`, `lock_shell=False`,
`linger=True`, `bootstrap_profiles=("runner",)`. Caps rule (P6): ram = `max(2, floor(mem_total_gb × 0.6))` + `G`;
cpu = `max(1, cpus − 1) × 100` + `%`. Messages, verbatim:
- exists, unmanaged: `runner: <name> already exists on this machine and is not managed by dev-boost. Nothing was changed. Use another --name, or pass --adopt to take it over (its sudo and docker rights will be set to what you ask for here).`
- managed for something else: `runner: <name> is already a managed account for something else. Nothing was changed.`
- no keys: `runner: no --ssh-key given and no ~/.ssh/*.pub found: nobody can log in to <name> until a key is added (devboost accounts edit <name>)`
- `root-daemon`: `runner: <name> is in the docker group. That is root on this machine in practice.`
- privilege other than `none`: `runner: <name> has sudo (<tier>). A runner account does not need it.`
- `root-daemon` without Docker: `runner: --containers root-daemon needs Docker installed on this machine first (devboost install docker)`
- `rootless`: `runner: --containers rootless is not built yet (design D7, milestone M4). Use none or root-daemon.`
- closing: `next, as the owner: 1) sign in to each agent CLI as <name> (claude auth login; codex login --device-auth)  2) give <name> git access to your projects  3) on your own machine: runners add <runner-name> <name>@<this-host>` and
  `review <name>'s caps for this machine: devboost accounts edit <name>`
**Behaviour:**
- The two refusals (P9) come before anything is saved or applied, and exit 2.
- No host-level profile is installed. For `root-daemon`, `dockerd` must already be on PATH, else exit 2.
- The account is saved to the registry and reconciled as `brain` does it, then the `runner` profile is bootstrapped as
  that user.
- `root-daemon` adds the account to the `docker` group after the apply (`usermod -aG docker <name>`, sudo); `none`
  removes it when it is a member (`gpasswd -d <name> docker`, sudo). Both are skipped under `--dry-run` and
  `--no-apply`.
- Re-running on an account this command created converges to the new values without `--adopt`.
- `--dry-run` prints the recipe (name, caps, privilege, containers, key count) and the profile's module order, and
  writes nothing.
- An invalid `--containers` or `--privilege` value exits 2 naming the allowed values.
**Tests (write first):**
- helpers: `test_default_caps_24gb_4cpu` → `("14G", "300%")`; `test_default_caps_floor` (2 GB, 1 CPU) →
  `("2G", "100%")`; `test_runner_user_recipe` → privilege none, linger, `bootstrap_profiles == ("runner",)`.
- cli (CliRunner, spies as in `test_brain_cli.py`): `test_existing_unmanaged_account_refused_and_untouched` (no save,
  no apply, no group call); `test_adopt_takes_over_an_existing_account`;
  `test_name_of_other_managed_account_refused`; `test_default_saves_applies_and_prints_next_steps`;
  `test_no_apply_saves_only`; `test_dry_run_prints_recipe_and_writes_nothing`;
  `test_root_daemon_without_docker_exits_2`; `test_root_daemon_adds_group_and_warns`;
  `test_none_removes_group_when_member`; `test_rerun_with_new_caps_converges`;
  `test_no_keys_still_creates_and_warns`; `test_rootless_not_yet_exits_2`; `test_help_lists_runner`.
- [ ] Helper tests fail → implement `cli/runner.py` → pass. CLI tests fail → implement the command → pass; gates.
  Commit `feat(cli): add devboost runner`.

### Task 8: docs   (Lane C, risk: normal)

**Files:** Create `docs/runner.md`. Modify `docs/remote-fleet.md` (one paragraph and link), `docs/agents.md` (the
Claude Code install line, one line on `agent-config`).
**Behaviour:** `docs/runner.md` covers, in this order: what the command makes; that it refuses an existing account
and what `--adopt` does; the flags; the two container modes in plain words and that `rootless` is coming; the owner's
steps afterwards; how to change caps, disable and delete the account; how a runner account differs from `devbrain`.
`docs/accounts.md` is **not** changed to name Arch until the VM proof (spec M5) has run.
- [ ] Write; check every command in the page against `devboost runner --help` and `devboost accounts --help`.
  Commit `docs(runner): operator guide for devboost runner`.

---

## Done criteria (tiered)

- **Task:** its own test file(s) pass, plus `uv run mypy && uv run ruff check`.
- **Lane:** the lane's test folders pass (A: `tests/modules tests/media tests/cli tests/core`; B: `tests/exec tests/accounts
  tests/primitives`; C: `tests/cli`).
- **Milestone:** `uv run pytest -n 4` in full, once, after all lanes merge; `uv run devboost list runner` and
  `uv run devboost runner --dry-run` read correctly.

## Decided by the owner (2026-12-04)

Asked as seven questions; the owner chose the production-ready option for each: native Claude Code install everywhere
(P3); skills wired to `agent-config` for everyone (P1); the demoted-PATH fix for every bootstrapped account (P5); caps
at 60% of memory and all cores but one (P6); pinned agent CLIs on runner accounts (P11); no `git` or `jq` in the
profile (P10); a runner version of the finish rule (P12).

## After this plan (owner steps, not tasks)

1. On one machine: `sudo devboost runner`, sign in to the agent CLIs as the new account, give it git access, then
   `runners add` it and run real jobs (spec M2). Report what was missing.
2. A VM run on an Arch-family image before `docs/accounts.md` names it (spec M5).
3. `--containers rootless` gets its own plan once a container-using project has passed a gate under rootless Docker.

## Self-review

- Spec coverage: D1-D3 → Tasks 1-2 and 4. D4 → replaced by P3 (spec corrected with this plan). D5, D6, D8, D9 → Task 7.
  D7 → Task 7 for `none` and `root-daemon`; `rootless` deferred (P7). D10 → Task 6 at unit level; VM proof is an
  owner step. The spec's caps-drift risk (Q2) is not addressed by any task and stays open.
- No file is owned by two lanes. `profiles.toml` is Lane A only; Lane C starts after A and B merge.
- Names used across tasks: `agent-config` / `AgentConfig`, `runner-account-config` / `RunnerAccountConfig`,
  `catalog.agent_cli_pins`, `mise.ensure_node`, `runner_user`, `default_caps`.
- Not verified, flagged in the tasks that own them: that `run` under demotion fails to find user-level tools today
  (Task 5 reproduces first); the exact form of `claude install <version>` and whether Codex's installer takes a version (Task 4 reads both first).
