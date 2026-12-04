"""`devboost runner`: every test runs against a FakeExecutor; nothing reaches this machine."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from devboost.accounts.config import ManagedUser, dump_users_toml, load_users
from devboost.cli.app import app
from devboost.cli.runner import runner_user
from devboost.core import osinfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx

cli = CliRunner()
KEY = "ssh-ed25519 AAAAC3Nz owner"
GROUP_TOOLS = {"usermod", "gpasswd", "id"}


@dataclass
class Spies:
    ex: FakeExecutor
    users_path: Path
    existing: set[str] = field(default_factory=set)
    save: list[dict[str, ManagedUser]] = field(default_factory=list)
    apply: list[ManagedUser] = field(default_factory=list)
    bootstrap: list[tuple[str, Path, dict[str, Any]]] = field(default_factory=list)
    #: every step in the order it happened: "save", "apply", or a command's argv
    order: list[Any] = field(default_factory=list)

    def group_calls(self) -> list[list[str]]:
        return [c for c in self.ex.calls if GROUP_TOOLS & set(c[:2])]

    def stored(self, name: str = "runner") -> ManagedUser:
        return load_users(self.users_path)[name]


@pytest.fixture
def spies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Spies:
    users_path = tmp_path / "users.toml"
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(users_path))
    s = Spies(ex=FakeExecutor(), users_path=users_path)

    class Recording(FakeExecutor):
        def run(self, argv: Any, **kw: Any) -> Result:
            s.order.append((["sudo", *argv]) if kw.get("sudo") else list(argv))
            return super().run(argv, **kw)

    s.ex = Recording(scripts={"id": Result(0, stdout="runner\n")})
    monkeypatch.setattr(
        "devboost.cli.runner._ctx",
        lambda force, dry_run: Ctx(os=osinfo.detect(), ex=s.ex, force=force, dry_run=dry_run),
    )
    monkeypatch.setattr("devboost.cli.runner.machine_size", lambda: (24 * 1024 * 1024, 4))
    monkeypatch.setattr(
        "devboost.exec.primitives.usermgmt.exists", lambda ctx, name: name in s.existing
    )
    monkeypatch.setattr(
        "devboost.exec.primitives.usermgmt.system_account_reason",
        lambda ctx, name: "root is the superuser" if name == "root" else None,
    )

    def save(ctx: Ctx, users: Any) -> None:
        s.save.append(dict(users))
        s.order.append("save")
        users_path.write_text(dump_users_toml(users), encoding="utf-8")

    def apply_user(ctx: Ctx, user: ManagedUser, *, bootstrap: Any = None) -> None:
        s.apply.append(user)
        s.order.append("apply")
        s.existing.add(user.name)
        if bootstrap is not None:
            bootstrap(ctx, user)

    def bootstrap_user(ctx: Ctx, user: ManagedUser, *, root: Path, **kw: Any) -> None:
        s.bootstrap.append((user.name, root, kw))

    monkeypatch.setattr("devboost.accounts.reconcile.save", save)
    monkeypatch.setattr("devboost.accounts.reconcile.apply_user", apply_user)
    monkeypatch.setattr("devboost.accounts.bootstrap.bootstrap_user", bootstrap_user)
    return s


def _seed(spies: Spies, user: ManagedUser) -> None:
    spies.users_path.write_text(dump_users_toml({user.name: user}), encoding="utf-8")
    spies.existing.add(user.name)


def _runner(**over: Any) -> ManagedUser:
    base: dict[str, Any] = {
        "name": "runner", "ssh_keys": (KEY,), "ram": "14G", "cpu": "300%", "disk": None,
        "tasks": 4096, "privilege": "none",
    }
    return runner_user(**{**base, **over})


# --- the two refusals (P9) ----------------------------------------------------------


def test_existing_unmanaged_account_refused_and_untouched(spies: Spies) -> None:
    spies.existing.add("alice")
    result = cli.invoke(app, ["runner", "--name", "alice", "--ssh-key", KEY])
    assert result.exit_code == 2
    assert (
        "runner: alice already exists on this machine and is not managed by dev-boost. "
        "Nothing was changed. Use another --name, or pass --adopt to take it over (its "
        "sudo and docker rights will be set to what you ask for here)."
    ) in result.output
    assert spies.save == [] and spies.apply == [] and spies.bootstrap == []
    assert spies.ex.calls == []  # no group call, and no other command either


def test_adopt_takes_over_an_existing_account(spies: Spies) -> None:
    spies.existing.add("alice")
    spies.ex.scripts["id"] = Result(0, stdout="alice wheel docker\n")
    result = cli.invoke(app, ["runner", "--name", "alice", "--adopt", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    saved = spies.save[0]["alice"]
    assert saved.privilege == "none" and saved.bootstrap_profiles == ("runner",)
    assert spies.apply == [saved]
    # What it takes away is said, in the words of the refusal.
    assert "its sudo and docker rights will be set to what you ask for here" in result.output
    assert "alice is in the wheel group and is removed from it" in result.output
    assert ["sudo", "gpasswd", "-d", "alice", "docker"] in spies.ex.calls


def test_adopt_refuses_a_system_account(spies: Spies) -> None:
    spies.existing.add("root")
    result = cli.invoke(app, ["runner", "--name", "root", "--adopt", "--ssh-key", KEY])
    assert result.exit_code == 2
    assert "system account" in result.output
    assert spies.save == [] and spies.apply == [] and spies.ex.calls == []


def test_name_of_other_managed_account_refused(spies: Spies) -> None:
    _seed(spies, replace(_runner(name="devbrain"), bootstrap_profiles=("brain-tools",)))
    before = spies.users_path.read_text(encoding="utf-8")
    for extra in ([], ["--adopt"]):
        result = cli.invoke(app, ["runner", "--name", "devbrain", "--ssh-key", KEY, *extra])
        assert result.exit_code == 2
        assert (
            "runner: devbrain is already a managed account for something else. "
            "Nothing was changed."
        ) in result.output
    assert spies.save == [] and spies.apply == [] and spies.ex.calls == []
    assert spies.users_path.read_text(encoding="utf-8") == before


def test_unusable_registry_entry_of_that_name_refused(spies: Spies) -> None:
    spies.users_path.write_text('[users.runner]\nram = "lots"\n', encoding="utf-8")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 2
    assert spies.save == [] and spies.apply == [] and spies.ex.calls == []


# --- the normal run -------------------------------------------------------------------


def test_default_saves_applies_and_prints_next_steps(spies: Spies, tmp_path: Path) -> None:
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, "--root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    saved = spies.save[0]["runner"]
    assert saved == _runner()  # caps from the machine: 24 GB, 4 CPUs
    assert spies.apply == [saved]
    assert spies.order[:2] == ["save", "apply"]
    # The profile is bootstrapped as that user, through the one call the merge flips.
    assert spies.bootstrap == [("runner", tmp_path, {"isolated": True})]
    assert (
        "next, as the owner: 1) sign in to each agent CLI as runner (claude auth login; "
        "codex login --device-auth)  2) give runner git access to your projects  3) on "
        "your own machine: runners add <runner-name> runner@<this-host>"
    ) in result.output
    assert "review runner's caps for this machine: devboost accounts edit runner" in result.output
    # A new account is in no group to leave, and `none` adds it to none.
    assert not [c for c in spies.ex.calls if {"usermod", "gpasswd"} & set(c)]
    assert "has sudo" not in result.output


def test_it_installs_no_host_profile(spies: Spies, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_run(*a: Any, **k: Any) -> list[Any]:
        raise AssertionError("devboost runner installs nothing at host level")

    monkeypatch.setattr("devboost.cli.app._run", no_run)
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0


def test_no_apply_saves_only(spies: Spies) -> None:
    spies.existing.add("runner")  # even an account that is there is left alone
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    result = cli.invoke(app, ["runner", "--no-apply", "--ssh-key", KEY, "--ram", "8G"])
    assert result.exit_code == 0, result.output
    assert len(spies.save) == 1 and spies.save[0]["runner"].ram == "8G"
    assert spies.apply == [] and spies.bootstrap == []
    assert spies.group_calls() == []
    assert "next, as the owner" not in result.output


def test_dry_run_prints_recipe_and_writes_nothing(spies: Spies) -> None:
    spies.ex.present.add("dockerd")
    result = cli.invoke(
        app,
        ["runner", "--dry-run", "--ssh-key", KEY, "--ssh-key", KEY + "2",
         "--containers", "root-daemon", "--privilege", "nopasswd"],
    )
    assert result.exit_code == 0, result.output
    for part in ("runner", "14G", "300%", "4096", "nopasswd", "root-daemon", "ssh keys: 2"):
        assert part in result.output
    # The profile's module order, each module on its own line.
    lines = [line.strip() for line in result.output.splitlines()]
    for module in ("claude-code", "codex-code", "agent-config", "runner-account-config"):
        assert module in lines
    assert lines.index("chezmoi") < lines.index("agent-config")
    assert "xcode-clt" not in lines and "homebrew" not in lines  # what this OS installs
    assert spies.save == [] and spies.apply == [] and spies.bootstrap == []
    assert spies.ex.calls == []  # no command at all: nothing changed, no group call
    assert not spies.users_path.exists()
    assert "next, as the owner" not in result.output


def test_dry_run_still_refuses_an_unmanaged_account(spies: Spies) -> None:
    spies.existing.add("alice")
    result = cli.invoke(app, ["runner", "--dry-run", "--name", "alice"])
    assert result.exit_code == 2
    assert "already exists on this machine" in result.output


# --- containers -------------------------------------------------------------------------


def test_root_daemon_without_docker_exits_2(spies: Spies) -> None:
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 2
    assert (
        "runner: --containers root-daemon needs Docker installed on this machine first "
        "(devboost install docker)"
    ) in result.output
    assert spies.save == [] and spies.apply == [] and spies.ex.calls == []


def test_root_daemon_adds_group_and_warns(spies: Spies) -> None:
    spies.ex.present.add("dockerd")
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    add = ["sudo", "usermod", "-aG", "docker", "runner"]
    assert add in spies.ex.calls
    assert spies.order.index("apply") < spies.order.index(add)  # after the apply
    assert (
        "runner: runner is in the docker group. That is root on this machine in practice."
    ) in result.output
    assert not [c for c in spies.ex.calls if "gpasswd" in c]


def test_root_daemon_group_add_failure_exits_1(spies: Spies) -> None:
    spies.ex.present.add("dockerd")
    spies.ex.scripts["usermod"] = Result(6, stderr="group 'docker' does not exist")
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert "is in the docker group" not in result.output


def test_none_removes_group_when_member(spies: Spies) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner dockerusers docker\n")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    remove = ["sudo", "gpasswd", "-d", "runner", "docker"]
    assert remove in spies.ex.calls
    # Root takes the group away before anything runs as the account.
    assert spies.order.index(remove) < spies.order.index("apply")
    assert "runner is in the docker group and is removed from it" in result.output


def test_none_leaves_a_non_member_alone(spies: Spies) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner dockerusers\n")  # not the docker group
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert not [c for c in spies.ex.calls if "gpasswd" in c]


def test_none_removal_failure_stops_before_the_account_runs_anything(spies: Spies) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    spies.ex.scripts["gpasswd"] = Result(1, stderr="gpasswd: failed")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert spies.apply == [] and spies.bootstrap == []


def test_unreadable_groups_stop_before_the_account_runs_anything(spies: Spies) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(1, stderr="id: cannot find name for user")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert spies.apply == [] and spies.bootstrap == []
    assert "next, as the owner" not in result.output


def test_rootless_not_yet_exits_2(spies: Spies) -> None:
    result = cli.invoke(app, ["runner", "--containers", "rootless", "--ssh-key", KEY])
    assert result.exit_code == 2
    assert (
        "runner: --containers rootless is not built yet (design D7, milestone M4). "
        "Use none or root-daemon."
    ) in result.output
    assert spies.save == [] and spies.ex.calls == []


# --- re-runs --------------------------------------------------------------------------


def test_rerun_with_new_caps_converges(spies: Spies) -> None:
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    result = cli.invoke(app, ["runner", "--ram", "8G", "--cpu", "150%", "--tasks", "2048"])
    assert result.exit_code == 0, result.output  # its own account: no --adopt needed
    again = spies.stored()
    assert (again.ram, again.cpu, again.tasks) == ("8G", "150%", 2048)
    assert again.ssh_authorized_keys == (KEY,)  # a flag not given keeps what is stored
    assert spies.apply[-1] == again
    assert "ram 14G -> 8G" in result.output


def test_rerun_without_flags_keeps_caps_the_owner_lowered(spies: Spies) -> None:
    _seed(spies, _runner(ram="4G", cpu="100%", tasks=512, disk="20G"))
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert spies.stored() == _runner(ram="4G", cpu="100%", tasks=512, disk="20G")


def test_rerun_sets_privilege_to_what_is_asked_now(spies: Spies) -> None:
    _seed(spies, _runner(privilege="nopasswd"))
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert spies.stored().privilege == "none"
    assert "privilege nopasswd -> none" in result.output


def test_rerun_keeps_a_disabled_account_disabled(spies: Spies) -> None:
    _seed(spies, replace(_runner(), enabled=False))
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert spies.stored().enabled is False
    assert "runner is disabled and stays disabled" in result.output
    assert "next, as the owner" not in result.output


def test_failed_apply_exits_1_without_next_steps(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.accounts.config import AccountsError

    def boom(ctx: Ctx, user: ManagedUser, **k: Any) -> None:
        raise AccountsError("could not write ~/.ssh/authorized_keys")

    spies.ex.present.add("dockerd")
    monkeypatch.setattr("devboost.accounts.reconcile.apply_user", boom)
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert not [c for c in spies.ex.calls if "usermod" in c]  # no docker rights either
    assert "next, as the owner" not in result.output


# --- keys, privilege, input checks ----------------------------------------------------


def test_no_keys_still_creates_and_warns(spies: Spies) -> None:
    result = cli.invoke(app, ["runner"])  # HOME is an empty tmp dir: no ~/.ssh/*.pub
    assert result.exit_code == 0, result.output
    assert (
        "runner: no --ssh-key given and no ~/.ssh/*.pub found: nobody can log in to "
        "runner until a key is added (devboost accounts edit runner)"
    ) in result.output
    assert spies.save[0]["runner"].ssh_authorized_keys == ()
    assert len(spies.apply) == 1


def test_rerun_of_a_keyless_account_looks_for_the_owners_keys(
    spies: Spies, tmp_path: Path
) -> None:
    _seed(spies, _runner(ssh_keys=()))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519.pub").write_text(KEY + "\n", encoding="utf-8")
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert spies.stored().ssh_authorized_keys == (KEY,)
    assert "nobody can log in" not in result.output


def test_privilege_other_than_none_warns(spies: Spies) -> None:
    result = cli.invoke(app, ["runner", "--privilege", "full", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert spies.save[0]["runner"].privilege == "full"
    assert "runner: runner has sudo (full). A runner account does not need it." in result.output


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["--containers", "podman"], "none, root-daemon"),
        (["--privilege", "root"], "none, full, nopasswd"),
        (["--privilege", "allowlist"], "none, full, nopasswd"),
        (["--name", "-rf"], "--name"),
        (["--name", "a b"], "--name"),
        (["--ram", "lots"], "ram"),
        (["--cpu", "3"], "cpu"),
        (["--disk", "20G; reboot"], "disk"),
        (["--tasks", "-1"], "tasks"),
        (["--ssh-key", "ssh-ed25519 K a\nssh-ed25519 EVIL b"], "--ssh-key"),
        (["--ssh-key", " "], "--ssh-key"),
    ],
)
def test_bad_value_exits_2_before_any_system_call(
    spies: Spies, args: list[str], said: str
) -> None:
    result = cli.invoke(app, ["runner", *args])
    assert result.exit_code == 2
    assert said in result.output
    assert spies.save == [] and spies.apply == [] and spies.ex.calls == []


def test_help_lists_runner() -> None:
    assert "runner" in cli.invoke(app, ["--help"]).output
    result = cli.invoke(app, ["runner", "--help"])
    assert result.exit_code == 0
    for flag in ("--name", "--ram", "--cpu", "--disk", "--tasks", "--ssh-key", "--containers",
                 "--privilege", "--adopt", "--dry-run", "--force", "--no-apply"):
        assert flag in result.output
