"""`devboost runner`: every test runs against a FakeExecutor; nothing reaches this machine."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from devboost.accounts import reconcile
from devboost.accounts.config import ManagedUser, dump_users_toml, load_users
from devboost.cli.app import app
from devboost.cli.runner import runner_user
from devboost.core import osinfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.model import Ctx

cli = CliRunner()
REAL_APPLY = reconcile.apply_user  # the spies fixture swaps it out
KEY = "ssh-ed25519 AAAAC3Nz owner"
GROUP_TOOLS = {"usermod", "gpasswd", "id"}


@dataclass
class Spies:
    ex: FakeExecutor
    users_path: Path
    existing: set[str] = field(default_factory=set)
    save: list[dict[str, ManagedUser]] = field(default_factory=list)
    apply: list[ManagedUser] = field(default_factory=list)
    #: the keyword arguments of each apply, index-aligned with ``apply``
    apply_kw: list[dict[str, Any]] = field(default_factory=list)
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
    monkeypatch.delenv("SUDO_UID", raising=False)
    monkeypatch.setattr("os.geteuid", lambda: 0)  # the command is for root; nothing runs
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

    def apply_user(ctx: Ctx, user: ManagedUser, *, bootstrap: Any = None, **kw: Any) -> None:
        s.apply.append(user)
        s.apply_kw.append(kw)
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
    result = cli.invoke(app, ["runner", "--name", "alice", "--adopt", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    saved = spies.save[0]["alice"]
    assert saved.privilege == "none" and saved.bootstrap_profiles == ("runner",)
    assert spies.apply == [saved]
    # What it takes away is said, in the words of the refusal.
    assert "its sudo and docker rights will be set to what you ask for here" in result.output
    # The removal itself (groups, sudo, ending its processes, the report of sudo rights
    # from elsewhere) is apply_user's: it is told what to drop and that this is a take-over.
    assert spies.apply_kw == [{"drop_groups": ("docker",), "check_sudo": True}]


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
    assert [step for step in spies.order if isinstance(step, str)] == ["save", "apply"]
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
    assert spies.apply_kw == [{"drop_groups": (), "check_sudo": True}]  # docker is kept


def test_root_daemon_group_add_failure_exits_1(spies: Spies) -> None:
    spies.ex.present.add("dockerd")
    spies.ex.scripts["usermod"] = Result(6, stderr="group 'docker' does not exist")
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert "is in the docker group" not in result.output


def test_none_has_apply_drop_the_docker_group(spies: Spies) -> None:
    _seed(spies, _runner())
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert spies.apply_kw == [{"drop_groups": ("docker",), "check_sudo": True}]
    # Nothing is announced here for a step that may not happen: apply_user reports
    # what it really removed.
    assert "removed from it" not in result.output
    assert not [c for c in spies.ex.calls if "gpasswd" in c]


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
        "runner until a key is added (sudo devboost runner --name runner "
        '--ssh-key "$(cat ~/.ssh/id_ed25519.pub)")'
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
        (["--privilege", "allowlist"], "--sudo-cmd"),
        (["--privilege", "allowlist", "--sudo-cmd", "systemctl"], "absolute path"),
        (["--privilege", "allowlist", "--sudo-cmd", "/usr/bin/a, /bin/sh"], "--sudo-cmd"),
        (["--privilege", "allowlist", "--sudo-cmd", "/usr/bin/a ALL"], "--sudo-cmd"),
        (["--privilege", "allowlist", "--sudo-cmd", "/usr/../bin/sh"], "--sudo-cmd"),
        (["--sudo-cmd", "/usr/bin/systemctl"], "only for --privilege allowlist"),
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
    # Under CI the help is styled, and the escape codes split a flag's two dashes.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for flag in ("--name", "--ram", "--cpu", "--disk", "--tasks", "--ssh-key", "--containers",
                 "--privilege", "--adopt", "--dry-run", "--force", "--no-apply"):
        assert flag in plain


# --- the fix wave: allowlist, root, keys, the preview -----------------------------------


def test_allowlist_takes_its_commands_like_accounts_create(spies: Spies) -> None:
    args = ["runner", "--privilege", "allowlist", "--ssh-key", KEY,
            "--sudo-cmd", "/usr/bin/systemctl restart app", "--sudo-cmd", "/usr/bin/journalctl"]
    result = cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    saved = spies.stored()
    assert saved.privilege == "allowlist"
    assert saved.sudo_commands == ("/usr/bin/systemctl restart app", "/usr/bin/journalctl")
    # The same generator `accounts` uses writes the drop-in from this.
    from devboost.exec.primitives import usermgmt as um

    assert um.sudoers_content("#1005", saved.privilege, saved.sudo_commands) == (
        "#1005 ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart app, /usr/bin/journalctl\n"
    )


def test_rerun_keeps_the_allowlist_commands(spies: Spies) -> None:
    _seed(spies, _runner(privilege="allowlist", sudo_commands=("/usr/bin/journalctl",)))
    assert cli.invoke(app, ["runner", "--privilege", "allowlist"]).exit_code == 0
    assert spies.stored().sudo_commands == ("/usr/bin/journalctl",)


def test_not_root_is_refused_before_anything_is_read_or_saved(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 2 and "sudo devboost runner" in result.output
    assert spies.ex.calls == [] and spies.save == [] and spies.apply == []
    # A preview changes nothing, so anybody may ask for one.
    assert cli.invoke(app, ["runner", "--ssh-key", KEY, "--dry-run"]).exit_code == 0


def test_rerun_without_a_key_keeps_the_stored_keys(spies: Spies, tmp_path: Path) -> None:
    _seed(spies, _runner())
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 ROOTS root\n", encoding="utf-8")
    assert cli.invoke(app, ["runner"]).exit_code == 0
    assert spies.stored().ssh_authorized_keys == (KEY,)


def test_the_preview_is_the_bootstraps_own_plan(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core.plan import PlannedModule

    asked: list[list[str]] = []

    def isolated_plan(tokens: list[str], root: Path, os_info: Any) -> Any:
        asked.append(tokens)
        return {}, [PlannedModule("alpha"), PlannedModule("beta", skip_reason="unsupported-os")]

    monkeypatch.setattr("devboost.accounts.bootstrap.isolated_plan", isolated_plan)
    result = cli.invoke(app, ["runner", "--dry-run", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert asked == [["runner"]]
    assert "  alpha" in result.output and "beta" not in result.output


# --- the last review: stale sudoers files, sudo from elsewhere, a kill still pending ------

PRUNE = ["sudo", "find", "/etc/sudoers.d", "-maxdepth", "1", "-type", "f", "-name", "devboost-*"]


def test_stale_sudoers_files_are_pruned_before_the_account_is_applied(spies: Spies) -> None:
    """A drop-in left by an account deleted outside dev-boost names a uid the new
    account may get: it goes before anything is written for this one."""
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert spies.order.index(PRUNE) < spies.order.index("apply")
    spies.order.clear()
    cli.invoke(app, ["runner", "--ssh-key", KEY, "--no-apply"])
    assert PRUNE not in spies.order  # nothing is changed without an apply


def _real_apply(spies: Spies, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.scripted import PS_QUIET

    monkeypatch.setattr("devboost.accounts.reconcile.apply_user", REAL_APPLY)
    spies.ex.scripts.update({
        "id": Result(0, stdout="1005\n"), "pgrep": Result(1), "ps": PS_QUIET,
        "cat": Result(1), "test": Result(1),
        "sudo": Result(0, stdout="User runner is not allowed to run sudo on host.\n"),
    })


def test_every_run_asks_sudo_what_the_account_may_still_run(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    _real_apply(spies, monkeypatch)
    _seed(spies, _runner())
    result = cli.invoke(app, ["runner"])  # a plain re-run: nothing is removed
    assert result.exit_code == 0, result.output
    assert ["sudo", "sudo", "-n", "-l", "-U", "runner"] in spies.ex.calls


def test_a_rerun_ends_processes_an_earlier_run_could_not_end(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is built again from the flags on every run; the pending kill is not in
    the row, so it is still known, and it is done although no right is lost now."""
    _real_apply(spies, monkeypatch)
    _seed(spies, _runner())
    marker = reconcile.kill_marker("runner")
    marker.touch()
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    calls = spies.ex.calls
    kill = calls.index(["sudo", "pkill", "-KILL", "-u", "1005"])
    assert calls.index(["sudo", "usermod", "-L", "--expiredate", "1", "runner"]) < kill
    # The marker goes last: an unlock that fails is tried again by the next run.
    assert kill < calls.index(["sudo", "usermod", "-U", "runner"]) \
        < calls.index(["sudo", "rm", "-f", str(marker)])


# --- sudo names an invoker nobody is ------------------------------------------------------


def test_default_keys_for_a_sudo_uid_nobody_has_are_refused_not_taken_from_root(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """"Your ~/.ssh/*.pub" has no owner then; root's keys are not a stand-in."""
    import pwd

    def nobody(uid: int) -> Any:
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", nobody)
    monkeypatch.setenv("SUDO_UID", "4242")
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 2 and "Traceback" not in result.output
    assert "4242" in result.output and "--ssh-key" in result.output
    assert spies.save == [] and spies.apply == []
    # Root can still act: with a key given, nobody's home is needed.
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0


def test_a_step_that_asks_who_the_run_is_for_under_a_stale_sudo_uid_is_one_line(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`runner --ssh-key K` needs nobody's home, but a step of the apply may still ask
    who the run is for. That ends in the one line too, never in a traceback."""
    from devboost.exec.invoker import UnknownInvoker

    def asks(ctx: Ctx, user: ManagedUser, **kw: Any) -> None:
        raise UnknownInvoker(4242)

    monkeypatch.setattr("devboost.accounts.reconcile.apply_user", asks)
    monkeypatch.setenv("SUDO_UID", "4242")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 1 and result.exception.__class__ is SystemExit
    assert "4242" in result.output and "Traceback" not in result.output


def test_no_default_key_is_read_from_a_managed_home_whose_row_is_unreadable(
    spies: Spies, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd
    from types import SimpleNamespace

    spies.users_path.write_text('[users.ops]\ncpu = "fast"\n', encoding="utf-8")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 THEIRS x\n", encoding="utf-8")
    monkeypatch.setenv("SUDO_UID", "1001")
    monkeypatch.setattr(
        pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="ops", pw_dir=str(tmp_path))
    )
    assert cli.invoke(app, ["runner"]).exit_code == 0
    assert spies.stored().ssh_authorized_keys == ()
