"""The profiles that are bootstrapped isolated (`runner`, and `brain-tools` for devbrain)
must not need root in the account's process on any Linux family.

A module there that has a root step declares root's part in ``host_setup``; the parent
runs it. This reads the source of each module in the two closures: a guard for the next
module added to them, not a proof (a root step inside a shared primitive is not seen)."""

from __future__ import annotations

import inspect

import pytest

from devboost.core.graph import toposort
from devboost.core.osinfo import OsInfo
from devboost.core.plan import build_plan
from devboost.core.profiles import expand, load_profiles
from devboost.core.registry import load
from devboost.core.settings import settings
from devboost.model import Module

LINUX = [
    OsInfo("fedora", "fedora", "x86_64"),
    OsInfo("ubuntu", "debian", "x86_64"),
    OsInfo("arch", "arch", "x86_64"),
]


@pytest.mark.parametrize("profile", ["runner", "brain-tools"])
@pytest.mark.parametrize("os_info", LINUX, ids=lambda o: o.family)
def test_a_root_step_in_an_isolated_profile_has_a_host_hook(
    profile: str, os_info: OsInfo
) -> None:
    modules = load()
    profiles = load_profiles(settings.root / "profiles.toml")
    order = toposort(expand([profile], profiles, modules), modules)
    plan = build_plan(order, modules, os_info, gpu_inject=False)
    assert plan, profile
    for pm in plan:
        cls = modules[pm.name]
        if "sudo=True" in inspect.getsource(cls):
            assert cls.host_setup is not Module.host_setup, (
                f"{pm.name} asks for root and is in {profile!r}, which is bootstrapped as "
                "the account: give it a host_setup() for root's part"
            )


def test_mise_is_the_one_module_with_a_root_step_in_the_runner_profile() -> None:
    modules = load()
    profiles = load_profiles(settings.root / "profiles.toml")
    order = toposort(expand(["runner"], profiles, modules), modules)
    hooked = [n for n in order if modules[n].host_setup is not Module.host_setup]
    assert hooked == ["mise"]


def test_roots_part_of_mise_is_reached_for_the_runner_profile_on_ubuntu_arm64() -> None:
    """The parent calls host_setup for every module of the plan that is not skipped
    (bootstrap.py, `_bootstrap_isolated`); a plan never skips a module for being
    installed already (core/plan.py, `build_plan`)."""
    from devboost.accounts.bootstrap import isolated_plan

    _, plan = isolated_plan(["runner"], settings.root, OsInfo("ubuntu", "debian", "aarch64"))
    assert [pm.skip_reason for pm in plan if pm.name == "mise"] == [None]
