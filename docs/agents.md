# AI agent tooling (modules)

dev-boost reproduces your AI coding-agent setup across devices. Install a profile with
`devboost install <profile>`. The **Claude**, **Codex**, and **Pi** bundles are part of `full`
(every workstation); **Orca** is opt-in.

## Profiles at a glance

| Profile | Installs | In `full`? |
|---|---|---|
| `claude` | Claude Code CLI + plugins + skills + MCP servers | yes |
| `codex` | OpenAI Codex CLI + config + plugins + MCP + skills | yes |
| `pi` | `pi-harness` — bootstraps your Pi harness (`harness-cli`) | yes |
| `orca` | `orca-ide` — Orca desktop app + `orca-ide` CLI | no (opt-in) |
| `orca-box` | `orca-ide` + `orca-serve` — headless Orca server | no (opt-in) |
| `cli` (every OS) | … includes herdr + herdr-plugins (pinned, curated), worktrunk + worktrunk-agents, and glow | yes |

herdr and its pinned plugin set are installed by default on every OS (macOS included;
Omarchy ships its own herdr). herdr is pinned to 0.9.1 per OS and arch in `catalog.toml`.

**worktrunk** (`wt`, git worktrees for parallel agents) is pinned the same way (`[worktrunk]` in
`catalog.toml`, SHA256-verified, `wt` + `git-wt` into `~/.local/bin`). Shell integration (so
`wt switch` can change directory) is in `shell.zsh` / `shell.bash`, not written by
`wt config shell install`, because chezmoi owns the rc files. `worktrunk-agents` then runs
`wt config plugins claude|codex install --yes` for each harness on the box: in Claude Code its
`WorktreeCreate`/`WorktreeRemove` hooks make every agent worktree (`isolation: "worktree"`) a
`wt switch --create` / `wt remove`; Codex gets the skill and the `wt list` activity markers.
Upgrade the pin by editing `[worktrunk]` (version, URLs, and each asset's `.sha256` from the release).

## Claude / Codex

`devboost install claude` / `codex` (both already in `full`). Each reproduces your marketplaces,
enabled plugins, skills (the shared `~/.agents/skills`), and MCP servers. Integration secrets (e.g.
CLICKUP) come from your `pass` store — every workstation has it (`base`); see [pass.md](pass.md). You
sign in to each CLI once per box.

Claude Code is installed with its native installer on every OS and profile: the binary is
`~/.local/bin/claude` and needs no Node to run. If an npm or Homebrew copy is also present,
the install tells you how to remove it.

`agent-config` applies the agent part of the dotfiles (the global `CLAUDE.md`, `rules/`,
`AGENTS.md`, the vendored skills and their lock file) without the rest of the workstation
dotfiles; the skills modules depend on it. Runner accounts get it through the `runner`
profile, with the CLIs pinned: see [runner.md](runner.md).

## Pi

`devboost install pi` (in `full`). dev-boost bootstraps your own
[`agent-harness`](https://github.com/adams100111/agent-harness) (`harness-cli`) onto `PATH`; that
CLI — driven by its git-tracked manifest — then installs and configures everything under `~/.pi`.
dev-boost does **not** replicate `~/.pi` config (that would drift from your manifest). git must be
able to read the private harness repo — through gh (`gh auth login`; macOS and gh users) or the
secrets-bundle token (Linux). First session: `pi /login`
(`devboost doctor` reminds you). Override the harness source with `DEVBOOST_HARNESS_REPO` /
`DEVBOOST_HARNESS_REF`.

## Orca

[Orca](https://github.com/stablyai/orca) is an Electron multi-agent development environment (it
orchestrates Claude/Codex/etc. in parallel git worktrees — bring your own agent CLIs/keys).

- **Laptop:** `devboost install orca` → the desktop app + CLI. Installed natively per-OS: Fedora
  `.rpm` (dnf), Ubuntu `.deb` (apt), Omarchy/Arch via the AUR `stably-orca-bin` package. The Linux
  command is `orca-ide` (or `stably-orca` on Arch). Pin a version with `DEVBOOST_ORCA_VERSION`.
- **Headless box:** `devboost install orca-box` → also installs a systemd `--user` service that runs
  `orca-ide serve` under your user with linger enabled (survives logout). It needs a **pairing
  address** clients dial: set `DEVBOOST_ORCA_PAIRING_ADDRESS`, or leave it and dev-boost derives your
  **Tailscale IP** (`tailscale ip -4`). Port defaults to `6768` (`DEVBOOST_ORCA_PORT`). The first run
  prints an `orca://pair?code=…` in the service journal — read it with
  `journalctl --user -u orca-serve` and pair a laptop/mobile client. Fedora/Ubuntu only. Headless
  Orca does not self-update; re-run `devboost install orca-box --force` (then
  `systemctl --user restart orca-serve`) to upgrade.

## Zed (in-editor agents)

The `zed` module (profile `editors`) registers Claude, Codex and Pi as Zed external agents
(`agent_servers`: `claude-acp`, `codex-acp`, `pi-acp` from the ACP registry). Open the Agent
Panel and start a thread; each agent uses the login you already did for its CLI (see below) —
no API keys in Zed's settings. Details: [zed](zed.md).

## Environment variables

| Variable | Module(s) | Default | Meaning |
|---|---|---|---|
| `DEVBOOST_PASS_REPO` | `pass-store` | `adams100111/password-store` | overrides `pass_repo` in `~/.config/devboost/config.toml` |
| `DEVBOOST_HARNESS_REPO` | `pi-harness` | `adams100111/agent-harness` | the Pi harness repo to bootstrap |
| `DEVBOOST_HARNESS_REF` | `pi-harness` | `main` | branch / tag / SHA of the harness to install |
| `DEVBOOST_ORCA_VERSION` | `orca-ide` | latest | pin a specific Orca release (Fedora/Ubuntu) |
| `DEVBOOST_ORCA_PAIRING_ADDRESS` | `orca-serve` | Tailscale IP | host clients dial to pair |
| `DEVBOOST_ORCA_PORT` | `orca-serve` | `6768` | port `orca-ide serve` binds |
| `DEVBOOST_NTFY_URL` | `claude-notify`, `pass-store` | — | ntfy topic for phone push on Claude task-done |

## First-run authentication (once per box — not automatable)

| Agent | Step |
|---|---|
| Claude | sign in to `claude` |
| Codex | sign in to `codex` |
| Pi | `pi /login` |
| Orca | pair with the `orca://pair?code=…` from the desktop app or the `orca-serve` journal |

## Adding your own plugin marketplaces

Every dev-boost setting lives in one place: **[configuration](configuration.md)**.

The marketplaces dev-boost ships are all public, so every install can register them. Your
own — private ones included — go in `~/.config/devboost/config.toml`:

```toml
extra_marketplaces = { my-market = "owner/repo" }
extra_plugins = ["my-plugin@my-market"]
```

Both Claude and Codex read the same two keys. A name that matches a shipped marketplace
replaces it, so you can point one at your own fork. A private repo needs git credentials,
which the `secrets` module sets up.
