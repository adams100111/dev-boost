# Runner profile and `devboost runner` Implementation Plan (plan-lite)

> **For agentic workers:** execute with `sdd-lanes` (plugin `sdd-lanes@sdd-lanes`). Format:
> `skills/sdd-lanes/plan-lite.md` in that plugin. Tests first, from the **Tests** list of each task; no task in this
> plan ships full implementation code. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One command, `devboost runner`, creates a capped, no-sudo account that holds only what a `runners` machine
needs: the agent CLIs and the owner's agent rules and skills.

**Architecture:** A new `agent-config` module applies the agent subset of the existing chezmoi source, so skills no
longer need the whole workstation dotfiles. A `runner` profile lists the lean set. `devboost runner` reuses the
`accounts` path exactly as `devboost brain` does. Two existing defects that would make the result dishonest on a
fresh account are fixed first: `claude-code` installs outside `~/.local/bin`, and a demoted `which` answers for root.

**Tech Stack:** Python 3 (Typer, Pydantic), uv, pytest with `FakeExecutor`, chezmoi, systemd slices via `accounts`.

**Spec:** `docs/superpowers/specs/2026-12-04-runner-profile-design.md` (D1-D10). This plan covers its milestones M1
and M3 and the unit-level part of M5. Not in this plan: M2 (one machine set up by hand, an owner step, listed at the
end), M4 (`--containers rootless`, waits for a project to pass a gate under it) and M5's VM proof.

## Global Constraints

- Merge gates, run from `engine/`: `uv run ruff check`, `uv run mypy` (strict), `uv run pytest -n 4`.
- One typed file per module, `@register`, `requires` as class refs, side effects only through `ctx.ex`
  (`docs/adding-a-module.md`).
- The command never signs in to an agent CLI, never copies a login, and never installs or registers `runners`.
- No machine names in any file. No terminal multiplexer in the `runner` profile.
- Conventional Commits. **No `Co-Authored-By` trailer and no Claude/Anthropic/AI attribution.**
- After any `profiles.toml` change: regenerate the README table with
  `uv run --project engine python scripts/gen_profiles_table.py` and paste it between the
  `<!-- BEGIN generated profiles table (scripts/gen_profiles_table.py) -->` markers.

## Review Focus

1. **A workstation that installs only `claude` or `codex`** must still get the full dotfiles it gets today (Task 2).
2. **Root already has `claude`, the new account does not:** the account's bootstrap must install it, not skip it
   (Task 4).
3. **A machine that already has an npm-installed `claude`** must end with exactly one working `claude`, not two
   (Task 3).
4. **`devboost runner` run twice, the second time with different caps or `--containers`,** must converge to the
   second call and not error (Task 7).
5. **No SSH key anywhere** (`--ssh-key` absent, no `~/.ssh/*.pub`): the account is still created and the command says
   plainly that nobody can log in to it yet (Task 7).

## Decisions

| # | Decision | Why |
|---|---|---|
| P1 | The subset module is named `agent-config` and is the real dependency of `claude-skills` and `codex-skills` (in place of `Dotfiles`). `claude` and `codex` profiles gain an explicit `dotfiles` token so a workstation's behaviour is unchanged | The skills modules use the dotfiles source only for the lock file and vendored skills; requiring the whole shell chain was incidental (`claude_skills.py:170`, `shell.py:434`) |
| P2 | `agent-config` applies exactly: `.claude/CLAUDE.md`, `.claude/rules`, `.claude/skills`, `.agents/skills`, `.agents/.skill-lock.json`, `.codex/AGENTS.md`. It does **not** apply `.claude/hooks`, `.claude/statusline.sh`, `.codex/hooks`, `.codex/hooks.json` | Those four are workstation extras; the Codex hook calls a multiplexer script |
| P3 | `claude-code` installs with the native installer (`curl -fsSL https://claude.ai/install.sh \| bash`), which puts the binary at `~/.local/bin/claude` | Claude Code's docs name the native install as recommended; `runners` finds tools in `~/.local/bin`, and an npm install under mise's node needs `node` on PATH to run at all |
| P4 | Spec D4 changes: no shell config and no link module are needed once P3 lands; Codex's installer already links into `~/.local/bin` | Fewer parts |
| P5 | `DemotingExecutor.which` answers for the target user | Otherwise `verify` passes for an account because root has the tool |
| P6 | Default caps for `devboost runner`: RAM 60% of the machine's memory (whole GB, at least 2G), CPU `(cores − 1) × 100%` (at least `100%`), tasks `4096`, no disk quota. All are flags | A runner account should not be able to take the whole machine; the owner reviews them, as with `brain` |
| P7 | `--containers` accepts `none` (default) and `root-daemon` in this plan. `rootless` is added by its own plan (spec M4) | It needs host packages and a per-account daemon that nothing here builds |
| P8 | `devboost runner --dry-run` prints the account recipe and the profile's module order, and changes nothing | Spec §7; `brain --dry-run` prints neither today |

## File Structure

| File | Responsibility |
|---|---|
| `engine/src/devboost/modules/agent_config.py` (new) | `AgentConfig` module: apply and stamp the agent subset |
| `engine/src/devboost/modules/claude_skills.py`, `codex_skills.py` | `requires` moves to `AgentConfig` (+ `Mise` for `npx`); `after = (Dotfiles,)` |
| `engine/src/devboost/modules/claude_code.py` | Native installer; no `Mise` requirement |
| `profiles.toml`, `README.md` | `runner` profile; `dotfiles` token in `claude` and `codex`; regenerated table |
| `engine/src/devboost/exec/executor.py` | `DemotingExecutor.which` |
| `engine/src/devboost/exec/primitives/usermgmt.py` | Quota package name per OS family |
| `engine/src/devboost/cli/runner.py` (new) | `runner_user(...)` recipe, `default_caps(...)` |
| `engine/src/devboost/cli/app.py` | `runner` command |
| `docs/runner.md` (new), `docs/remote-fleet.md`, `docs/agents.md` | Operator docs |

## Lanes

| Wave | Lane | Tasks | Owns files | Consumes (from) |
|---|---|---|---|---|
| 1 | A | 1, 2, 3 | `modules/agent_config.py`, `modules/claude_skills.py`, `modules/codex_skills.py`, `modules/claude_code.py`, their tests | — |
| 1 | B | 4, 5 | `exec/executor.py`, `exec/primitives/usermgmt.py`, their tests | — |
| 2 | C | 6, 7, 8 | `profiles.toml`, `README.md`, `cli/runner.py`, `cli/app.py`, `docs/*`, their tests | `agent-config` module name (A); honest `which` (B) |

---

### Task 1: `agent-config` applies the agent subset   (Lane A, risk: normal)

**Files:** Create `engine/src/devboost/modules/agent_config.py`. Test `engine/tests/modules/test_agent_config.py`.
**Interfaces:** Consumes `Chezmoi` (the class `Dotfiles.requires` names), `settings.root`. Produces
`class AgentConfig(Module)` with `name = "agent-config"`, `category = "shell"`, `requires = (Chezmoi,)`,
`portable = True`, and module constant `AGENT_TARGETS: tuple[str, ...]`.
**Exact values:** `AGENT_TARGETS = (".claude/CLAUDE.md", ".claude/rules", ".claude/skills", ".agents/skills",
".agents/.skill-lock.json", ".codex/AGENTS.md")`. Source dirs hashed for the stamp: `private_dot_claude/CLAUDE.md`,
`private_dot_claude/rules`, `private_dot_claude/skills`, `private_dot_agents`, `private_dot_codex/AGENTS.md`. Stamp
file `~/.config/devboost/agent-config.sha256`. argv: `["chezmoi", "apply", "--force", "--source", <root>/dotfiles,
"--destination", <home>, *<absolute targets>]`.
**Behaviour:**
- `install` creates each target's parent directory, then runs the one `chezmoi apply` with the targets, then writes
  the stamp only if the apply succeeded.
- `verify` is true only when the stamp equals the current digest of the hashed source paths and
  `~/.agents/.skill-lock.json` exists.
- A failed apply raises the module error the engine already uses for a failed step, and writes no stamp.
- It never touches `.claude/hooks`, `.claude/statusline.sh`, `.codex/hooks` or `.codex/hooks.json`.
- It is safe after a full `dotfiles` apply: same source, same result.
**Tests (write first):**
- `test_install_applies_exactly_the_agent_targets` — FakeExecutor, tmp HOME → one chezmoi call whose trailing args are
  the six targets under HOME, in order.
- `test_install_creates_parent_dirs` — empty HOME → `.claude`, `.agents`, `.codex`, `.config/devboost` exist.
- `test_verify_false_without_stamp_true_after_install` — before/after.
- `test_verify_false_when_source_changes` — install, touch a file under a hashed source path → false.
- `test_verify_false_when_lock_file_missing` — stamp present, lock file removed → false.
- `test_failed_apply_writes_no_stamp` — chezmoi scripted to fail → error raised, no stamp.
- `test_targets_are_a_subset_of_the_dotfiles_source` — every target has a source entry under `dotfiles/`.
**Implementation notes:** reuse `Dotfiles._source_digest`'s method on the listed paths only; do not import the
`Dotfiles` class's stamp.

- [ ] Write the tests; run `uv run pytest tests/modules/test_agent_config.py` and see them fail.
- [ ] Implement; run it again and see them pass; run `uv run mypy && uv run ruff check`.
- [ ] Commit `feat(agent-config): apply the agent subset of the dotfiles`.

### Task 2: skills depend on `agent-config`, not on the whole dotfiles   (Lane A, risk: high)

**Files:** Modify `engine/src/devboost/modules/claude_skills.py` (line 170 region), `codex_skills.py` (line 25
region). Test `engine/tests/modules/test_claude_skills.py`, `test_codex_skills.py`.
**Interfaces:** Consumes `AgentConfig` (Task 1), `Mise`. Produces `ClaudeSkills.requires = (ClaudeCode, AgentConfig,
Mise)`, `after = (Dotfiles,)`; `CodexSkills.requires = (CodexCode, AgentConfig)`, `after = (Dotfiles,)`.
**Behaviour:**
- Selecting `claude-skills` alone plans `agent-config` and `chezmoi`, and none of `dotfiles`, `starship`, `atuin`,
  `zoxide`, `direnv`.
- When `dotfiles` is also selected it runs before both skills modules.
- With no lock file after `agent-config` ran, the skills module fails with a message naming
  `dotfiles/private_dot_agents/dot_skill-lock.json`; it must not report success with nothing installed.
- Existing vendored-restore and lockfile behaviour is unchanged.
**Tests (write first):**
- `test_claude_skills_alone_does_not_pull_the_shell_chain` — `toposort(["claude-skills"])` → contains
  `agent-config`, excludes the five names above. Same for `codex-skills`.
- `test_dotfiles_orders_before_skills_when_both_selected` — order assertion.
- `test_empty_lock_is_an_error_not_a_pass` — HOME without the lock file → `verify` false and `install` raises.
- [ ] Write the tests; see them fail. Implement; see them pass; gates. Commit
  `refactor(skills): depend on agent-config instead of the whole dotfiles`.

### Task 3: `claude-code` uses the native installer   (Lane A, risk: high)

**Files:** Modify `engine/src/devboost/modules/claude_code.py`. Test `engine/tests/modules/test_claude_code.py`
(create if absent).
**Interfaces:** Produces `ClaudeCode.requires = ()`, description `"Claude Code CLI (native installer)."`.
**Exact values:** install argv `["sh", "-c", "curl -fsSL https://claude.ai/install.sh | bash"]`. Binary path
`~/.local/bin/claude`. npm package to detect: `@anthropic-ai/claude-code`.
**Behaviour:**
- `verify` is true only when `~/.local/bin/claude` exists (not merely `claude` somewhere on PATH).
- `install` runs the native installer. It runs no `npm` and no `mise` command.
- When an npm global install is present (`npm ls -g @anthropic-ai/claude-code` succeeds), `install` removes it with
  `npm uninstall -g @anthropic-ai/claude-code` after the native install succeeded, and logs one line saying so.
- A failed installer raises; nothing is uninstalled.
- First step of this task, before any code: confirm on the current docs page (`code.claude.com/docs/en/setup`) that
  the install command and the binary path above are still exact; stop and report if not.
**Tests (write first):**
- `test_install_runs_the_native_installer_only` — calls contain the exact argv; no call starts with `npm install`.
- `test_verify_checks_the_local_bin_path` — `claude` in `present` but no file at `~/.local/bin/claude` → false.
- `test_npm_copy_removed_after_native_install` — npm ls scripted ok → uninstall call recorded after the installer.
- `test_failed_installer_raises_and_uninstalls_nothing` — installer scripted to fail.
- [ ] Docs check. Tests fail. Implement. Tests pass; gates. Commit
  `fix(claude-code): install with the native installer into ~/.local/bin`.

### Task 4: a demoted `which` answers for the target user   (Lane B, risk: high)

**Files:** Modify `engine/src/devboost/exec/executor.py` (`DemotingExecutor.which`). Test
`engine/tests/exec/test_demoting_executor.py` (replace `test_which_delegates`).
**Interfaces:** Produces `DemotingExecutor.which(cmd: str) -> bool` meaning "the target user can run `cmd`".
**Exact values:** probe argv handed to the inner executor:
`["sudo", "-u", <user>, "-H", "sh", "-c", 'PATH="$HOME/.local/bin:$PATH" command -v "$1"', "sh", <cmd>]`.
**Behaviour:**
- True only when the probe exits 0. Root having `cmd` no longer makes it true.
- A tool in the target user's `~/.local/bin` is found even though a non-login `sudo -u` PATH lacks that directory.
- `run` is unchanged.
- First step: read how modules run under demotion today find tools in the user's home (`accounts/bootstrap.py`,
  `core/runner.py`); if `run` already sets a PATH, the probe uses the same one and the exact value above is replaced
  by it in this task's notes before coding.
**Tests (write first):**
- `test_which_true_when_probe_succeeds` — inner scripted ok for `sudo` → true, and the recorded argv is the probe.
- `test_which_false_when_only_root_has_it` — inner `present = {"claude"}`, probe scripted to fail → false.
- `test_bootstrap_installs_what_root_already_has` (`tests/accounts/test_bootstrap.py`) — root has `mise`, the user
  does not → the plan runs `mise`'s install for the user.
- [ ] Read step. Tests fail. Implement. Tests pass; run the whole `tests/accounts` and `tests/exec` folders; gates.
  Commit `fix(accounts): a demoted which answers for the target user`.

### Task 5: quota package name on the Arch family   (Lane B, risk: normal)

**Files:** Modify `engine/src/devboost/exec/primitives/usermgmt.py` (lines 232-236 region). Test
`engine/tests/primitives/test_usermgmt.py`.
**Exact values:** package `quota` on Fedora and Debian families, `quota-tools` on the Arch family.
**Behaviour:** the existing "skipped: cannot install quota tools" path stays for an unsupported OS; on Arch the
install is attempted with the right name. Admin-group detection and `useradd` are unchanged.
**Tests (write first):**
- `test_quota_install_uses_quota_tools_on_arch` — `OsInfo` for the arch family, ext4 with quota on, no `setquota` →
  the pacman call names `quota-tools`.
- `test_create_user_and_caps_on_arch_family` — the existing Fedora create/caps test, parametrised with an Arch
  `OsInfo`: same `useradd`, slice file and `set-property` calls.
- [ ] Tests fail. Implement with the project's `OsMap`. Tests pass; gates. Commit
  `fix(accounts): quota package name on the Arch family`.

### Task 6: the `runner` profile   (Lane C, risk: normal)

**Files:** Modify `profiles.toml`, `README.md` (generated table only). Test `engine/tests/cli/test_runner_profile.py`.
**Interfaces:** Consumes module names `agent-config`, `claude-code`, `codex-code`, `claude-skills`, `codex-skills`.
**Exact values:**
`runner = ["git","jq","claude-code","codex-code","agent-config","claude-skills","codex-skills"]`;
`claude = ["dotfiles","claude-code","claude-plugins","claude-skills","claude-mcp"]`;
`codex = ["dotfiles","codex-code","codex-config","codex-plugins","codex-mcp","codex-skills"]`.
A comment above `runner`: `# runner — the lean set for a runners machine account: agent CLIs, rules and skills. No
plugins, MCP servers, editors or shell extras. Separate entry point; not part of full, server or brain-tools.`
**Behaviour:**
- `runner` resolves (with requirements) to a set that excludes every one of: `dotfiles`, `starship`, `atuin`,
  `zoxide`, `direnv`, `herdr`, `herdr-plugins`, `claude-plugins`, `claude-mcp`, `codex-plugins`, `codex-mcp`,
  `codex-config`.
- `runner` is in none of `full`, `macos`, `server`, `brain-tools`.
- `claude` and `codex` still resolve to a set that includes `dotfiles` (Review Focus 1).
**Tests (write first):**
- `test_runner_profile_is_lean` — `toposort(expand(["runner"]))` → includes the seven tokens plus `mise` and
  `chezmoi`; excludes the twelve names above.
- `test_runner_not_in_aggregates` — for each of the four aggregates.
- `test_claude_and_codex_still_pull_dotfiles` — both.
- [ ] Tests fail. Edit `profiles.toml`; regenerate and paste the README table. Tests pass; run
  `uv run devboost list runner` and check it prints the lean order; gates. Commit
  `feat(profiles): add the lean runner profile`.

### Task 7: `devboost runner`   (Lane C, risk: high)

**Files:** Create `engine/src/devboost/cli/runner.py`. Modify `engine/src/devboost/cli/app.py` (after `brain`). Test
`engine/tests/cli/test_runner_helpers.py`, `engine/tests/cli/test_runner_cli.py`.
**Interfaces:** Consumes `merge_flags` (`accounts/form.py:25`), `default_ssh_keys` (`cli/brain.py`),
`reconcile.save`, `reconcile.apply_user`, `bootstrap.bootstrap_user`, `_run`. Produces
`default_caps(mem_total_kb: int, cpus: int) -> tuple[str, str]` (ram, cpu) and
`runner_user(*, name: str, ssh_keys: tuple[str, ...], ram: str, cpu: str, disk: str | None, tasks: int,
privilege: Privilege) -> ManagedUser`.
**Exact values:** flags `--name` (default `runner`), `--ram`, `--cpu`, `--disk` (default none), `--tasks` (default
`4096`), `--ssh-key` (repeatable), `--containers` (`none`|`root-daemon`, default `none`), `--privilege` (default
`none`), `--dry-run`, `--force`, `--apply/--no-apply`. Recipe: `shell="/bin/bash"`, `lock_shell=False`,
`linger=True`, `bootstrap_profiles=("runner",)`. Caps rule (P6): ram = `max(2, floor(mem_total_gb × 0.6))` + `G`;
cpu = `max(1, cpus − 1) × 100` + `%`. Messages, verbatim:
- no keys: `runner: no --ssh-key given and no ~/.ssh/*.pub found: nobody can log in to <name> until a key is added (devboost accounts edit <name>)`
- `root-daemon`: `runner: <name> is in the docker group. That is root on this machine in practice.`
- privilege other than `none`: `runner: <name> has sudo (<tier>). A runner account does not need it.`
- closing lines: `next, as the owner: 1) sign in to each agent CLI as <name> (claude auth login; codex login --device-auth)  2) give <name> git access to your projects  3) on your own machine: runners add <runner-name> <name>@<this-host>` and
  `review <name>'s caps for this machine: devboost accounts edit <name>`
**Behaviour:**
- No host-level profile is installed for `none`. For `root-daemon`, `dockerd` must already be on PATH; if not, exit 2
  with `runner: --containers root-daemon needs Docker installed on this machine first (devboost install docker)`.
- The account is saved to the users registry and reconciled exactly as `brain` does it, then the `runner` profile is
  bootstrapped as that user.
- `--containers root-daemon` adds the account to the `docker` group after the apply (`usermod -aG docker <name>`,
  sudo); `--containers none` removes it when it is a member (`gpasswd -d <name> docker`, sudo). Both are skipped
  under `--dry-run` and `--no-apply`.
- Re-running with different values converges to the new values (Review Focus 4).
- `--dry-run` prints the recipe (name, caps, privilege, containers, key count) and the profile's module order, and
  writes nothing.
- An invalid `--containers` or `--privilege` value exits 2 naming the allowed values. `rootless` is not accepted yet;
  the message names the spec section (`D7`, milestone M4).
- A name already in the registry with different `bootstrap_profiles` (for example `devbrain`) is refused, exit 2:
  `runner: <name> is already a managed account for something else`.
**Tests (write first):**
- helpers: `test_default_caps_24gb_4cpu` → `("14G", "300%")`; `test_default_caps_floor` (2 GB, 1 CPU) →
  `("2G", "100%")`; `test_runner_user_recipe` → privilege none, linger, `bootstrap_profiles == ("runner",)`.
- cli (CliRunner, spies as in `test_brain_cli.py`): `test_default_saves_applies_and_prints_next_steps`;
  `test_no_apply_saves_only`; `test_dry_run_prints_recipe_and_writes_nothing`;
  `test_root_daemon_without_docker_exits_2`; `test_root_daemon_adds_group_and_warns`;
  `test_none_removes_group_when_member`; `test_rerun_with_new_caps_converges`;
  `test_no_keys_still_creates_and_warns`; `test_rootless_not_yet_exits_2`;
  `test_name_of_other_managed_account_refused`; `test_help_lists_runner`.
- [ ] Helper tests fail → implement `cli/runner.py` → pass. CLI tests fail → implement the command → pass; gates.
  Commit `feat(cli): add devboost runner`.

### Task 8: docs   (Lane C, risk: normal)

**Files:** Create `docs/runner.md`. Modify `docs/remote-fleet.md` (one paragraph and link), `docs/agents.md` (the
`claude-code` install line and one line on `agent-config`), `docs/superpowers/specs/2026-12-04-runner-profile-design.md`
(D4 and §4.1 to match P1-P4; mark Q3 answered).
**Behaviour:** `docs/runner.md` covers, in this order: what the command makes; the flags; the two container modes in
plain words and that `rootless` is coming; the owner's steps afterwards; how to change caps, disable and delete the
account; how a runner account differs from `devbrain`. `docs/accounts.md` is **not** changed to name Arch until the
VM proof (spec M5) has run.
- [ ] Write; check every command in the page against `devboost runner --help` and `devboost accounts --help`.
  Commit `docs(runner): operator guide for devboost runner`.

---

## Done criteria (tiered)

- **Task:** its own test file(s) pass, plus `uv run mypy && uv run ruff check`.
- **Lane:** the lane's test folders pass (`tests/modules`, or `tests/exec tests/accounts tests/primitives`, or
  `tests/cli`).
- **Milestone:** `uv run pytest -n 4` in full, once, after all lanes merge; `uv run devboost list runner` and
  `uv run devboost runner --dry-run` read correctly.

## After this plan (owner steps, not tasks)

1. On one machine: `sudo devboost runner`, sign in to the agent CLIs as the new account, give it git access, then
   `runners add` it and run real jobs (spec M2). Report what was missing.
2. A VM run on an Arch-family image before `docs/accounts.md` names it (spec M5).
3. `--containers rootless` gets its own plan once a container-using project has passed a gate under rootless Docker.

## Self-review

- Spec coverage: D1-D3 → Tasks 1, 2, 6. D4 → replaced by P3/P4, spec corrected in Task 8. D5, D6, D8, D9 → Task 7.
  D7 → Task 7 for `none` and `root-daemon`; `rootless` deferred (P7). D10 → Task 5 at unit level; VM proof is an owner
  step. Spec risks: caps drift (Q2) is not addressed by any task and stays open.
- No file is owned by two lanes. Lane C starts after A and B merge.
- Names used across tasks: `agent-config` / `AgentConfig`, `runner_user`, `default_caps`.
