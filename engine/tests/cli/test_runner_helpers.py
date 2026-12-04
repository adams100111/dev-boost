from __future__ import annotations

from devboost.cli.runner import default_caps, runner_user

_GB_KB = 1024 * 1024


def test_default_caps_24gb_4cpu() -> None:
    assert default_caps(24 * _GB_KB, 4) == ("14G", "300%")


def test_default_caps_floor() -> None:
    assert default_caps(2 * _GB_KB, 1) == ("2G", "100%")


def test_default_caps_just_under_a_whole_gb_rounds_down() -> None:
    # A "16 GB" machine reports a little less: 60% of 15.5 GB is 9.3, so 9G.
    assert default_caps(int(15.5 * _GB_KB), 8) == ("9G", "700%")


def test_runner_user_recipe() -> None:
    user = runner_user(
        name="runner", ssh_keys=("ssh-ed25519 K me",), ram="14G", cpu="300%", disk=None,
        tasks=4096, privilege="none",
    )
    assert user.name == "runner"
    assert user.privilege == "none"
    assert user.sudo_commands == ()
    assert user.linger is True
    assert user.lock_shell is False
    assert user.shell == "/bin/bash"
    assert user.enabled is True
    assert user.bootstrap_profiles == ("runner",)
    assert (user.ram, user.cpu, user.tasks, user.disk) == ("14G", "300%", 4096, None)
    assert user.ssh_authorized_keys == ("ssh-ed25519 K me",)
