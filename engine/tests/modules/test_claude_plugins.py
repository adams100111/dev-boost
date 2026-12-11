from __future__ import annotations

import json
from pathlib import Path

import pytest

from devboost.core.osinfo import OsInfo
from devboost.core.userconfig import UserConfig
from devboost.exec.executor import FakeExecutor
from devboost.model import Ctx
from devboost.modules.claude_plugins import (
    ENABLED_PLUGINS,
    MARKETPLACES,
    ClaudePlugins,
    enabled_plugins,
    marketplaces,
)

FEDORA = OsInfo("fedora", "fedora", "x86_64")


def _ctx(**kw: object) -> Ctx:
    return Ctx(os=FEDORA, ex=FakeExecutor(**kw))  # type: ignore[arg-type]


def _enable_clickup(home: Path) -> None:
    """Opt in to the (private) clickup-flow plugin the way a user would."""
    cfg = home / ".config" / "devboost" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'extra_marketplaces = { clickup-flow-marketplace = "adams100111/clickup-flow" }\n'
        'extra_plugins = ["clickup-flow@clickup-flow-marketplace"]\n',
        encoding="utf-8",
    )


def test_every_shipped_marketplace_is_public_and_not_a_local_directory() -> None:
    """A private or personal marketplace in the shipped list makes every OTHER install try
    to register a repo it cannot read. Those belong in `extra_marketplaces`."""
    assert not any(v.get("source") == "directory" for v in MARKETPLACES.values())
    shipped = {v["repo"] for v in MARKETPLACES.values()}
    # clickup-flow is private: shipping it meant every other install tried to register a
    # repo it cannot read. qa-e2e-pilot and wave-pilot share an owner but are public, so
    # they stay — the rule is "reachable by everyone", not "not this person's".
    assert "adams100111/clickup-flow" not in shipped


def test_a_users_own_marketplace_and_plugin_are_merged_in() -> None:
    cfg = UserConfig(
        extra_marketplaces={"mine": "someone/their-market"},
        extra_plugins=("thing@mine",),
    )
    assert marketplaces(cfg)["mine"] == {"source": "github", "repo": "someone/their-market"}
    assert enabled_plugins(cfg)[-1] == "thing@mine"
    assert set(ENABLED_PLUGINS) <= set(enabled_plugins(cfg))


def test_a_users_marketplace_wins_a_name_clash() -> None:
    cfg = UserConfig(extra_marketplaces={"zoom-skills": "me/fork"})
    assert marketplaces(cfg)["zoom-skills"]["repo"] == "me/fork"


def test_merge_preserves_existing_and_adds_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")

    ClaudePlugins()._merge_settings(_ctx())

    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"  # preserved
    zoom = data["extraKnownMarketplaces"]["zoom-skills"]
    assert zoom["source"]["source"] == "github"  # schema nests source: {source, repo}
    assert zoom["source"]["repo"] == "zoom/skills"
    for plugin in ENABLED_PLUGINS:
        assert data["enabledPlugins"][plugin] is True


def test_merge_leaves_invalid_json_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{ broken", encoding="utf-8")
    ClaudePlugins()._merge_settings(_ctx())
    assert settings.read_text(encoding="utf-8") == "{ broken"


def test_install_plugins_adds_only_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    from devboost.exec.executor import Result

    # `claude plugin list --json` reports superpowers already installed → it is skipped.
    ctx = _ctx(
        present={"claude"},
        scripts={
            "claude": Result(
                0, stdout='[{"name":"superpowers","marketplace":"claude-plugins-official"}]'
            )
        },
    )
    ClaudePlugins()._install_plugins(ctx)
    joined = [" ".join(c) for c in ctx.ex.calls]  # type: ignore[attr-defined]
    install_calls = [j for j in joined if "plugin install" in j]
    assert any(
        "ui-ux-pro-max@ui-ux-pro-max-skill" in j and "--yes" in j for j in install_calls
    )
    assert not any("superpowers@claude-plugins-official" in j for j in install_calls)


def test_install_plugins_reads_the_current_id_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude Code 2.1.x lists `{"id": "name@marketplace", ...}` with no `name` field; an
    # installed plugin must still be recognised, not reinstalled on every run.
    monkeypatch.setenv("HOME", str(tmp_path))
    from devboost.exec.executor import Result

    ctx = _ctx(
        present={"claude"},
        scripts={
            "claude": Result(0, stdout='[{"id":"superpowers@claude-plugins-official"}]')
        },
    )
    ClaudePlugins()._install_plugins(ctx)
    joined = [" ".join(c) for c in ctx.ex.calls]  # type: ignore[attr-defined]
    install_calls = [j for j in joined if "plugin install" in j]
    assert install_calls
    assert not any("superpowers@claude-plugins-official" in j for j in install_calls)


def test_install_plugins_noop_without_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()  # claude not present
    ClaudePlugins()._install_plugins(ctx)
    assert not any("plugin install" in " ".join(c) for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_clickup_token_written_to_settings_json_preserving_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    from devboost.exec.executor import Result

    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    # pre-existing settings (e.g. from _merge_settings) must be preserved
    settings.write_text(json.dumps({"theme": "dark", "env": {"OTHER": "keep"}}), encoding="utf-8")
    _enable_clickup(tmp_path)
    ctx = _ctx(present={"pass"}, scripts={"pass": Result(0, stdout="pk_secret_123\n")})
    ClaudePlugins()._resolve_clickup_token(ctx)

    data = json.loads(settings.read_text(encoding="utf-8"))
    # Claude Code reads env from the user-global settings.json (no user-level settings.local.json)
    assert data["env"]["CLICKUP_API_TOKEN"] == "pk_secret_123"
    assert data["env"]["OTHER"] == "keep"  # other env preserved
    assert data["theme"] == "dark"  # other keys preserved


def test_clickup_token_absent_pass_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()  # pass not present
    ClaudePlugins()._resolve_clickup_token(ctx)  # must not raise
    assert not (tmp_path / ".claude" / "settings.json").exists()


def test_node_is_ensured_here_not_through_claude_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enabled plugins start their servers with `npx`. claude-code used to bring Node as
    a side effect of its npm install; its native installer does not."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert "mise" in [c.name for c in ClaudePlugins.requires]
    without = _ctx(present={"claude"})
    ClaudePlugins().install(without)
    assert ["mise", "use", "-g", "node@lts"] in without.ex.calls  # type: ignore[attr-defined]
    with_node = _ctx(present={"claude", "node"})
    ClaudePlugins().install(with_node)
    assert not any(c[0] == "mise" for c in with_node.ex.calls)  # type: ignore[attr-defined]


# --- marketplaces are added, not only declared -------------------------------------------
# Claude Code clones a marketplace declared in settings.json only when it starts
# interactively, so on a fresh machine `claude plugin install` failed with "Plugin … not
# found in marketplace …" for every non-official plugin until Claude had been started once.


def _scripted(listed: str) -> Ctx:
    from devboost.exec.executor import Result
    from tests.scripted import Scripted

    return Ctx(
        os=FEDORA,
        ex=Scripted(
            present={"claude"},
            answers={
                ("claude", "plugin", "marketplace", "list", "--json"): Result(0, stdout=listed),
                ("claude", "plugin", "list", "--json"): Result(0, stdout="[]"),
            },
        ),
    )


def test_missing_marketplaces_are_added_before_any_plugin_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _enable_clickup(tmp_path)
    ctx = _scripted('[{"name": "claude-plugins-official"}]')

    ClaudePlugins()._install_plugins(ctx)

    calls = ctx.ex.calls  # type: ignore[attr-defined]
    adds = [c for c in calls if c[:4] == ["claude", "plugin", "marketplace", "add"]]
    added = {c[4] for c in adds}
    assert "adams100111/clickup-flow" in added
    assert "nextlevelbuilder/ui-ux-pro-max-skill" in added
    assert "anthropics/claude-plugins-official" not in added  # already there
    assert all(c[5:] == ["--scope", "user"] for c in adds)
    first_install = next(i for i, c in enumerate(calls) if c[:3] == ["claude", "plugin", "install"])
    assert max(calls.index(c) for c in adds) < first_install


def test_a_failed_marketplace_add_is_named_and_the_run_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core import log
    from devboost.exec.executor import Result

    monkeypatch.setenv("HOME", str(tmp_path))
    warned: list[str] = []
    monkeypatch.setattr(log, "warn", warned.append)
    ctx = _scripted("[]")
    ctx.ex.answers[("claude", "plugin", "marketplace", "add", "zoom/skills")] = Result(  # type: ignore[attr-defined]
        1, stderr="clone failed"
    )

    ClaudePlugins()._install_plugins(ctx)

    assert any("zoom-skills" in w and "clone failed" in w for w in warned), warned
    assert any(c[:3] == ["claude", "plugin", "install"] for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_an_unreadable_marketplace_list_adds_every_marketplace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding is idempotent ("already on disk"), so not knowing what is there is safe."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _scripted("not json")

    ClaudePlugins()._install_plugins(ctx)

    added = {c[4] for c in ctx.ex.calls if c[:4] == ["claude", "plugin", "marketplace", "add"]}  # type: ignore[attr-defined]
    assert added == {m["repo"] for m in MARKETPLACES.values()}
