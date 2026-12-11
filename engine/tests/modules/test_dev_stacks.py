from __future__ import annotations

from pathlib import Path

import pytest

from devboost.core.errors import InstallError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx
from devboost.modules.dev_stacks import (
    AndroidSdk,
    Aspire,
    DataServices,
    DevopsTools,
    DotnetLsp,
    DotnetSdk,
    Expo,
    PythonLsp,
    Uv,
    WebRuntimes,
)

FEDORA = OsInfo("fedora", "fedora", "x86_64")


def _ctx(**kw: object) -> Ctx:
    return Ctx(os=FEDORA, ex=FakeExecutor(**kw))  # type: ignore[arg-type]


def test_uv_installs_pinned() -> None:
    ctx = _ctx()
    Uv().install(ctx)
    assert "astral.sh/uv/0.11.23" in ctx.ex.calls[0][2]  # type: ignore[attr-defined]


def test_web_runtimes_pins_node_pnpm_bun() -> None:
    ctx = _ctx()
    WebRuntimes().install(ctx)
    assert ["mise", "use", "-g", "node@22", "pnpm@11.8.0", "bun@1.3.14"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_dotnet_sdk_install_and_verify() -> None:
    ctx = _ctx()
    DotnetSdk().install(ctx)
    assert ["sudo", "dnf", "install", "-y", "dotnet-sdk-10.0"] in ctx.ex.calls  # type: ignore[attr-defined]
    ctx2 = _ctx(scripts={"dotnet": Result(0, stdout="10.0.100 [/usr/lib/...]")})
    assert DotnetSdk().verify(ctx2) is True


def test_aspire_installs_tool() -> None:
    ctx = _ctx()
    Aspire().install(ctx)
    assert ["dotnet", "tool", "install", "-g", "Aspire.Cli"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_aspire_verify_checks_the_tools_path_not_which(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """`dotnet tool install -g` lands in ~/.dotnet/tools, which is not on PATH in the install
    session — which("aspire") returned False right after a successful install ("verify failed
    after install"). verify() must check the path, like the sibling DotnetLsp."""
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    assert Aspire().verify(ctx) is False           # tool not present yet
    tools = tmp_path / ".dotnet" / "tools"
    tools.mkdir(parents=True)
    (tools / "aspire").write_text("#!/bin/sh\n")
    assert Aspire().verify(ctx) is True             # present on disk, even if not on PATH


def test_dotnet_lsp_installs_csharp_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    DotnetLsp().install(ctx)
    assert ["dotnet", "tool", "install", "-g", "csharp-ls", "--version", "0.28.0"] in ctx.ex.calls  # type: ignore[attr-defined]


def test_dotnet_lsp_failed_tool_install_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = Ctx(os=FEDORA, ex=FakeExecutor(scripts={"dotnet": Result(1)}))
    with pytest.raises(InstallError, match="csharp-ls"):
        DotnetLsp().install(ctx)


def test_devops_tools_pins_clis() -> None:
    ctx = _ctx()
    DevopsTools().install(ctx)
    flat = " ".join(ctx.ex.calls[0])  # type: ignore[attr-defined]
    assert "opentofu/opentofu@1.11.6" in flat and "derailed/k9s@0.51.0" in flat


def test_python_lsp_seeds_and_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = _ctx()
    PythonLsp().install(ctx)
    assert ["mise", "use", "-g", "pipx:basedpyright@1.39.8"] in ctx.ex.calls  # type: ignore[attr-defined]
    cfg = tmp_path / ".config" / "fresh" / "config.json"
    assert "basedpyright-langserver" in cfg.read_text(encoding="utf-8")


def test_data_services_verify_reads_bundled_compose() -> None:
    assert DataServices().verify(_ctx()) is True


def test_data_services_compose_images_are_fully_qualified() -> None:
    # M4-D3 carry-over: an unqualified `postgres:18` can resolve against a registry
    # mirror a runtime or corporate network has configured for docker.io — pin the
    # registry explicitly so `data-services` always pulls the intended image.
    text = DataServices()._compose().read_text(encoding="utf-8")
    for image in (
        "docker.io/library/postgres:18",
        "docker.io/valkey/valkey:8.1",
        "docker.io/dbgate/dbgate:7.2.0",
    ):
        assert f"image: {image}" in text, image


def test_expo_verify_reads_bundled_template() -> None:
    assert Expo().verify(_ctx()) is True


def test_android_sdk_provisions_jdk_and_sdkmanager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "Android" / "Sdk"))
    ctx = _ctx()
    AndroidSdk().install(ctx)
    assert ["mise", "use", "-g", "java@temurin-17"] in ctx.ex.calls  # type: ignore[attr-defined]
    assert any("sdkmanager" in " ".join(c) for c in ctx.ex.calls)  # type: ignore[attr-defined]


def test_android_sdk_treats_an_empty_android_home_as_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exported-but-empty ANDROID_HOME must fall back to the default SDK path, same as
    the macOS strategy (_AndroidSdkMac.sdk) — not Path(""), which is the cwd in disguise."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANDROID_HOME", "")
    assert AndroidSdk()._home_sdk() == tmp_path / "Android" / "Sdk"


def test_android_sdk_renames_nested_cmdline_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate unzip producing cmdline-tools/cmdline-tools/ (nested); verify rename to latest/."""
    sdk = tmp_path / "Android" / "Sdk"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANDROID_HOME", str(sdk))
    # pre-create the nested directory that unzip produces
    nested = sdk / "cmdline-tools" / "cmdline-tools" / "bin"
    nested.mkdir(parents=True)
    (nested / "sdkmanager").write_text("#!/bin/sh", encoding="utf-8")
    ctx = _ctx()
    AndroidSdk().install(ctx)
    # The nested dir should have been renamed to latest/
    assert (sdk / "cmdline-tools" / "latest" / "bin" / "sdkmanager").exists()
    assert not (sdk / "cmdline-tools" / "cmdline-tools").exists()


def test_android_sdk_writes_profile_d_android(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = tmp_path / "Android" / "Sdk"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANDROID_HOME", str(sdk))
    ctx = _ctx()
    AndroidSdk().install(ctx)
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert any("devboost-android.sh" in " ".join(c) for c in calls)


def test_playwright_wires_mcp_with_chromium_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # arm64/headless: the MCP must be wired with `--browser chromium` (the default Chrome
    # channel has no ARM64 Linux build and fails to launch on the brain).
    from devboost.modules.dev_stacks import Playwright

    monkeypatch.setenv("HOME", str(tmp_path))
    ex = FakeExecutor(
        present={"claude"},
        scripts={"npx": Result(0, stdout="All system dependencies are installed.\n")},
    )
    Playwright().install(Ctx(os=OsInfo("ubuntu", "debian", "aarch64"), ex=ex))
    assert [
        "claude", "mcp", "add", "playwright", "--",
        "npx", "@playwright/mcp@0.0.82", "--browser", "chromium",
    ] in ex.calls
    assert ["npm", "install", "-g", "playwright", "@playwright/mcp@0.0.82"] in ex.calls


# --- a workstation self-run and an account bootstrap differ in two places ------------------

UBUNTU = OsInfo("ubuntu", "debian", "x86_64")
_UNREADABLE = Result(1, stdout="npm error could not determine executable to run\n")


def test_playwright_on_a_workstation_warns_and_goes_on_when_the_dry_run_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core import log
    from devboost.modules.dev_stacks import Playwright

    monkeypatch.setenv("HOME", str(tmp_path))
    warned: list[str] = []
    monkeypatch.setattr(log, "warn", warned.append)
    ctx = Ctx(os=UBUNTU, ex=FakeExecutor(scripts={"npx": _UNREADABLE}))
    Playwright().install(ctx)
    assert any("could not work out Chromium's system packages" in w for w in warned)
    assert Playwright().verify(ctx)  # the browsers were still installed
    assert not [c for c in ctx.ex.calls if "apt-get" in c]  # type: ignore[attr-defined]


def test_playwright_in_an_account_bootstrap_stays_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core.errors import InstallError
    from devboost.modules.dev_stacks import Playwright

    monkeypatch.setenv("HOME", str(tmp_path))
    ctx = Ctx(os=UBUNTU, ex=FakeExecutor(scripts={"npx": _UNREADABLE}), account_bootstrap=True)
    with pytest.raises(InstallError):
        Playwright().install(ctx)
    assert not Playwright().verify(ctx)


def test_android_sdk_in_an_account_bootstrap_writes_the_accounts_own_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = tmp_path / "Android" / "Sdk"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANDROID_HOME", str(sdk))
    ctx = Ctx(os=FEDORA, ex=FakeExecutor(), account_bootstrap=True)
    AndroidSdk().install(ctx)
    AndroidSdk().install(ctx)  # twice: the lines are not repeated
    calls = ctx.ex.calls  # type: ignore[attr-defined]
    assert not [c for c in calls if "/etc/profile.d" in " ".join(c)]
    assert not [c for c in calls if c[0] == "sudo" and "tee" in c]
    rc = (tmp_path / ".bashrc").read_text(encoding="utf-8").splitlines()
    assert rc == [
        f'export ANDROID_HOME="{sdk}"',
        'export PATH="$PATH:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools"',
    ]


def test_a_download_goes_to_a_directory_of_its_own_made_through_the_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core.errors import InstallError
    from devboost.modules.optional import JetbrainsToolbox
    from devboost.modules.shell import NerdFonts

    monkeypatch.setenv("HOME", str(tmp_path))
    for module in (NerdFonts(), JetbrainsToolbox()):
        made = FakeExecutor(scripts={"mktemp": Result(0, stdout="/tmp/tmp.Xy1\n")})
        ctx = Ctx(os=FEDORA, ex=made)
        module.install(ctx)
        calls = ctx.ex.calls  # type: ignore[attr-defined]
        assert calls[0] == ["mktemp", "-d"] and calls[-2 if module.name == "nerd-fonts" else -1] \
            == ["rm", "-rf", "/tmp/tmp.Xy1"]
        text = " ".join(" ".join(c) for c in calls)
        assert "/tmp/tmp.Xy1/" in text
        assert "/tmp/jbtb.tar.gz" not in text and "/tmp/devboost-jetbrainsmono.zip" not in text
        with pytest.raises(InstallError):  # no directory, no download to a shared name
            module.install(Ctx(os=FEDORA, ex=FakeExecutor(scripts={"mktemp": Result(1)})))
