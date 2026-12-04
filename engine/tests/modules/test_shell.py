from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules.base import Chezmoi
from devboost.modules.cli_tools import Atuin, Direnv, Zoxide
from devboost.modules.shell import (
    BashConfig,
    ClaudeNotify,
    ClaudeStatusline,
    Dotfiles,
    Ghostty,
    NerdFonts,
    Starship,
    Wezterm,
)

FEDORA = OsInfo("fedora", "fedora", "x86_64")
UBUNTU = OsInfo("ubuntu", "debian", "x86_64")
MAC = OsInfo("macos", "macos", "aarch64")


def _ctx(**kw: object) -> Ctx:
    return Ctx(os=FEDORA, ex=FakeExecutor(**kw))  # type: ignore[arg-type]


def test_starship_installs_via_official_installer_on_fedora() -> None:
    """Not in Fedora's default repos either — use the official install.sh into ~/.local/bin."""
    ctx = _ctx()
    Starship().install(ctx)
    joined = [" ".join(c) for c in ctx.ex.calls]  # type: ignore[attr-defined]
    assert any("starship.rs/install.sh" in j and ".local/bin" in j for j in joined)
    assert not any("dnf" in j for j in joined)


def test_starship_installs_via_official_script_on_ubuntu() -> None:
    """Not in Ubuntu apt — use the official install.sh into ~/.local/bin, no apt."""
    ctx = Ctx(os=UBUNTU, ex=FakeExecutor())
    Starship().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    joined = [" ".join(c) for c in calls]
    assert any("starship.rs/install.sh" in j and ".local/bin" in j for j in joined)
    assert not any("apt-get" in j for j in joined)


def test_ghostty_is_gui_and_uses_copr() -> None:
    assert Ghostty.gui is True
    ctx = _ctx()
    Ghostty().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert ["sudo", "dnf", "copr", "enable", "-y", "scottames/ghostty"] in calls
    assert ["sudo", "dnf", "install", "-y", "ghostty"] in calls


def test_ghostty_is_the_default_terminal() -> None:
    assert Ghostty.profiles == ("shell",)
    assert Ghostty.provided_by == ("omarchy",)  # Omarchy keeps foot


def test_ghostty_is_a_cask_on_macos() -> None:
    ex = FakeExecutor()
    Ghostty().install(Ctx(os=MAC, ex=ex))
    assert ex.calls == [["brew", "install", "--cask", "-y", "--adopt", "ghostty"]]
    ex = FakeExecutor(scripts={"brew": Result(1)}, present={"ghostty"})
    assert Ghostty().verify(Ctx(os=MAC, ex=ex)) is False
    assert ex.calls == [["brew", "list", "--cask", "--versions", "ghostty"]]


def test_wezterm_is_opt_in_and_still_installs_the_nightly_appimage_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Wezterm.gui is True
    assert Wezterm.profiles == ("optional-terminals",)
    assert "deprecated" in Wezterm.description
    ctx = _ctx()
    Wezterm().install(ctx)
    joined = [" ".join(c) for c in ctx.ex.calls]  # type: ignore[attr-defined]
    assert any("WezTerm-nightly" in j and "AppImage" in j for j in joined)


def test_wezterm_is_the_nightly_cask_on_macos() -> None:
    ex = FakeExecutor()
    Wezterm().install(Ctx(os=MAC, ex=ex))
    assert ex.calls == [["brew", "install", "--cask", "-y", "--adopt", "wezterm@nightly"]]


def test_nerd_fonts_is_a_cask_on_macos() -> None:
    ex = FakeExecutor()
    NerdFonts().install(Ctx(os=MAC, ex=ex))
    assert ex.calls == [
        ["brew", "install", "--cask", "-y", "--adopt", "font-jetbrains-mono-nerd-font"]
    ]
    ex = FakeExecutor()
    assert NerdFonts().verify(Ctx(os=MAC, ex=ex)) is True
    assert ex.calls == [["brew", "list", "--cask", "--versions", "font-jetbrains-mono-nerd-font"]]


def test_nerd_fonts_download_unzip_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx(scripts={"mktemp": Result(0, stdout="/tmp/tmp.Xy1\n")})
    NerdFonts().install(ctx)
    cmds = [c[0] for c in ctx.ex.calls]  # type: ignore[attr-defined]
    assert cmds == ["mktemp", "curl", "unzip", "rm", "fc-cache"]


def test_nerd_fonts_is_gui_so_it_skips_on_headless() -> None:
    """Fonts render in the CLIENT terminal — pointless on a headless server (and fc-list may be
    absent). gui=True makes the runner skip it there instead of failing verify."""
    assert NerdFonts.gui is True


def test_nerd_fonts_verify_reads_fc_list() -> None:
    ctx = _ctx(scripts={"fc-list": Result(0, stdout="JetBrainsMono Nerd Font:style=Regular")})
    assert NerdFonts().verify(ctx) is True


def test_dotfiles_requires_runtime_tools() -> None:
    assert {Chezmoi, Starship, Atuin, Zoxide, Direnv} <= set(Dotfiles.requires)


def test_dotfiles_install_then_verify_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a successful apply the module MUST verify True — otherwise the runner reports
    'verify failed after install' and blocks dependents (claude-statusline/bash-config).
    Verify is stamp-based (source digest), which is reliably symmetric with apply."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()  # chezmoi apply is faked ok
    assert Dotfiles().verify(ctx) is False  # no stamp yet → will apply
    Dotfiles().install(ctx)
    assert Dotfiles().verify(ctx) is True  # stamp written → in sync


def test_dotfiles_apply_uses_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """apply MUST pass --force: managed dotfiles are the source of truth, and without it
    chezmoi prompts on /dev/tty for any drifted target (btop/atuin rewrite their own
    config at runtime), which blocks forever under captured stdout and hangs the run."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    Dotfiles().install(ctx)
    apply = next(c for c in ctx.ex.calls if c[:2] == ["chezmoi", "apply"])  # type: ignore[attr-defined]
    assert "--force" in apply


def test_dotfiles_verify_false_on_source_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed source (new release) drifts the stamp so it re-applies on next install."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    Dotfiles().install(ctx)
    (tmp_path / ".config" / "devboost" / "dotfiles.sha256").write_text("stale", encoding="utf-8")
    assert Dotfiles().verify(ctx) is False


def test_dotfiles_install_raises_on_apply_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed chezmoi apply must surface as an error, not a silent partial apply."""
    from devboost.core.errors import InstallError

    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = Ctx(os=FEDORA, ex=FakeExecutor(scripts={"chezmoi": Result(1)}))
    with pytest.raises(InstallError):
        Dotfiles().install(ctx)


def test_claude_statusline_merges_preserving_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"model": "opus", "permissions": {"x": 1}}), encoding="utf-8")

    ctx = _ctx()
    assert ClaudeStatusline().verify(ctx) is False
    ClaudeStatusline().install(ctx)

    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["model"] == "opus"  # existing settings preserved
    assert data["permissions"] == {"x": 1}
    assert data["statusLine"]["command"] == str(tmp_path / ".claude" / "statusline.sh")
    assert data["statusLine"]["type"] == "command"
    assert ClaudeStatusline().verify(ctx) is True


def test_claude_statusline_creates_settings_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    ClaudeStatusline().install(ctx)
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert data["statusLine"]["command"].endswith("/.claude/statusline.sh")


def test_claude_statusline_leaves_invalid_json_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{ not valid json ", encoding="utf-8")
    ctx = _ctx()
    ClaudeStatusline().install(ctx)
    assert settings.read_text(encoding="utf-8") == "{ not valid json "  # untouched


def test_claude_notify_wires_hooks_preserving_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"model": "opus"}), encoding="utf-8")

    ctx = _ctx()
    assert ClaudeNotify().verify(ctx) is False
    ClaudeNotify().install(ctx)

    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["model"] == "opus"  # other settings preserved
    stop_cmd = data["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert stop_cmd.endswith("/.claude/hooks/notify.sh done")
    assert data["hooks"]["Notification"][0]["hooks"][0]["command"].endswith("notify.sh input")
    assert ClaudeNotify().verify(ctx) is True


def test_bash_config_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    assert BashConfig().verify(ctx) is False
    (tmp_path / ".bashrc").write_text(
        "eval \"$(starship init bash)\"  # devboost\n", encoding="utf-8"
    )
    assert BashConfig().verify(ctx) is True


def test_bash_config_verify_tolerates_a_non_utf8_bashrc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another tool may have appended latin-1 bytes (e.g. an accented comment) to ~/.bashrc;
    a non-UTF-8 byte must not crash verify — decode with errors="replace" like zsh-config."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    (tmp_path / ".bashrc").write_bytes(
        "eval \"$(starship init bash)\"  # café devboost\n".encode("latin-1")
    )
    assert BashConfig().verify(ctx) is True


def _dotfiles_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "dotfiles"


def test_env_puts_dotnet_tools_on_path() -> None:
    """`dotnet tool install -g` (aspire, csharp-ls, csharpier) installs into ~/.dotnet/tools.
    The shared env must add it to PATH or those tools are "not found" in an interactive
    shell — which is exactly what happened to `aspire` after `devboost install full`."""
    env = (_dotfiles_dir() / "dot_config" / "devboost" / "env.sh").read_text(encoding="utf-8")
    assert '_devboost_path_prepend "${HOME}/.dotnet/tools"' in env


def test_bashrc_sources_the_portable_fragment() -> None:
    """~/.bashrc must delegate to the fragment, so a distro that owns ~/.bashrc itself
    (Omarchy) can source exactly the same config instead of losing it."""
    bashrc = (_dotfiles_dir() / "dot_bashrc").read_text(encoding="utf-8")
    assert 'source "${HOME}/.config/devboost/shell.bash"' in bashrc


def test_chezmoiignore_protects_omarchy_owned_configs() -> None:
    """Every path Omarchy ships and refreshes on update must be ignored there, or
    `omarchy update` overwrites the chezmoi-applied file and drift becomes permanent."""
    ignore = (_dotfiles_dir() / ".chezmoiignore").read_text(encoding="utf-8")
    assert '.chezmoi.osRelease.id "omarchy"' in ignore
    for path in (
        ".bashrc",
        ".tmux.conf",
        ".config/starship.toml",
        ".config/btop",
        ".config/lazygit",
        ".config/herdr",
        ".config/git/config",
    ):
        assert f"\n{path}\n" in ignore, path


def test_bash_config_appends_source_line_on_omarchy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Omarchy dev-boost appends to the distro's bashrc — never replaces it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    omarchy = OsInfo("omarchy", "arch", "x86_64", id_like=("arch",))
    ctx = Ctx(os=omarchy, ex=FakeExecutor())
    bashrc = tmp_path / ".bashrc"
    original = 'source "$OMARCHY_PATH/default/bash/rc"\n'
    bashrc.write_text(original, encoding="utf-8")
    frag = tmp_path / ".config" / "devboost" / "shell.bash"
    frag.parent.mkdir(parents=True)
    frag.write_text("# fragment\n", encoding="utf-8")

    assert BashConfig().verify(ctx) is False
    BashConfig().install(ctx)
    text = bashrc.read_text(encoding="utf-8")
    assert original in text, "Omarchy's own bashrc content must survive"
    assert 'source "${HOME}/.config/devboost/shell.bash"' in text
    assert BashConfig().verify(ctx) is True

    # Re-running must not append the block a second time.
    BashConfig().install(ctx)
    assert bashrc.read_text(encoding="utf-8").count(">>> devboost >>>") == 1
