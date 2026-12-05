"""`devboost runner`: every test runs against a FakeExecutor; nothing reaches this machine."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from devboost.accounts import reconcile
from devboost.accounts.config import ManagedUser, dump_users_toml, load_users
from devboost.cli import runner as rn
from devboost.cli.app import app
from devboost.cli.runner import runner_user
from devboost.core import osinfo
from devboost.core.errors import InstallError
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import pkg
from devboost.model import Ctx
from devboost.runnerhost import Step

cli = CliRunner()
REAL_APPLY = reconcile.apply_user  # the spies fixture swaps it out
REAL_PATHS = rn.scheduler_paths  # and this
HOST = "runner-host.example"
GIT_KEY = "ssh-ed25519 " + "A" * 68 + " runner@runner"
HOST_STEPS = ["nix", "docker", "bfq", "gitkey", "trusted", "tailscale"]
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
    #: every step in the order it happened: "save", "apply", a host step's name
    #: (``HOST_STEPS``), or a command's argv
    order: list[Any] = field(default_factory=list)
    #: what each host step answers; an exception is raised instead
    host: dict[str, Any] = field(default_factory=dict)
    #: (dry_run, DEVBOOST_KEEP_SERVICES) at each host step, index-aligned with ``steps()``
    seen: list[tuple[bool, str]] = field(default_factory=list)
    bfq_paths: list[list[str]] = field(default_factory=list)
    trusted_groups: list[set[str]] = field(default_factory=list)
    ssh: str = "off"  # Tailscale SSH: "ready" (running and on), "on", "off", "unknown"

    def steps(self) -> list[str]:
        return [step for step in self.order if isinstance(step, str)]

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

    # The machine-level steps: recording fakes, so no test looks at this machine.
    monkeypatch.setenv(pkg.KEEP_SERVICES_VAR, "")  # put back after the test
    s.host.update(
        nix=Step("nix", "ready", "multi-user (daemon socket present)"),
        docker=Step("docker", "ready", "docker.service is active"),
        bfq=Step("io-scheduler", "ready", "bfq on sda"),
        gitkey=(Step("git-key", "ready", "runner already has a key"), GIT_KEY),
        trusted=None,
        tailscale=Step("tailscale", "ready", "running; Tailscale SSH is off"),
    )

    def host_step(name: str) -> Any:
        def call(ctx: Ctx, *a: Any, **kw: Any) -> Any:
            s.order.append(name)
            s.seen.append((ctx.dry_run, os.environ.get(pkg.KEEP_SERVICES_VAR, "")))
            if name == "bfq":
                s.bfq_paths.append(list(a[0]))
            if name == "trusted":
                s.trusted_groups.append(set(a[1]))
            answer = s.host[name]
            if isinstance(answer, Exception):
                raise answer
            return answer

        return call

    monkeypatch.setattr("devboost.runnerhost.nix.ensure", host_step("nix"))
    monkeypatch.setattr("devboost.runnerhost.docker.ensure", host_step("docker"))
    monkeypatch.setattr("devboost.runnerhost.bfq.ensure", host_step("bfq"))
    monkeypatch.setattr("devboost.runnerhost.gitkey.ensure", host_step("gitkey"))
    monkeypatch.setattr("devboost.runnerhost.nix.trusted_problem", host_step("trusted"))
    monkeypatch.setattr("devboost.runnerhost.tailscale.ensure", host_step("tailscale"))
    monkeypatch.setattr(
        "devboost.runnerhost.tailscale.ssh_ready", lambda ctx: s.ssh == "ready"
    )
    monkeypatch.setattr(
        "devboost.runnerhost.tailscale.ssh_state",
        lambda ctx: "on" if s.ssh == "ready" else s.ssh,
    )
    monkeypatch.setattr("devboost.runnerhost.tailscale.CLI_BINS", ())
    monkeypatch.setattr("socket.gethostname", lambda: HOST)
    monkeypatch.setattr(
        "devboost.cli.runner.scheduler_paths",
        lambda user, *, home, docker: (
            [*(["/home"] if home else []), *(["/var/lib/docker"] if docker else [])], []
        ),
    )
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
        "It was left untouched. Pick another --name."
    ) in result.output
    assert "--adopt" not in result.output  # never suggested: it ends a daily user's sessions
    assert spies.save == [] and spies.apply == [] and spies.bootstrap == []
    assert spies.ex.calls == []  # no group call, and no other command either


def test_adopt_takes_over_an_existing_account(spies: Spies) -> None:
    spies.existing.add("alice")
    result = cli.invoke(
        app, ["runner", "--name", "alice", "--adopt", "--ssh-key", KEY, "--containers", "none"]
    )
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
    assert spies.steps() == [
        "nix", "docker", "save", "apply", "bfq", "gitkey", "trusted", "tailscale"
    ]
    # The profile is bootstrapped as that user, through the one call the merge flips.
    assert spies.bootstrap == [("runner", tmp_path, {"isolated": True})]
    assert (
        "sign in to each agent CLI as runner yourself (claude auth login; "
        "codex login --device-auth)"
    ) in result.output
    assert "review runner's caps for this machine: devboost accounts edit runner" in result.output
    # The default is the root daemon: the account joins the docker group, after the apply.
    assert ["sudo", "usermod", "-aG", "docker", "runner"] in spies.ex.calls
    assert not [c for c in spies.ex.calls if "gpasswd" in c]
    assert "has sudo" not in result.output


def test_it_installs_no_host_profile(spies: Spies, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_run(*a: Any, **k: Any) -> list[Any]:
        raise AssertionError("devboost runner installs no profile on the host")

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
    assert "runners add" not in result.output
    assert spies.steps() == ["save"]  # nothing at host level either


def test_dry_run_prints_recipe_and_writes_nothing(spies: Spies) -> None:
    result = cli.invoke(
        app,
        ["runner", "--dry-run", "--ssh-key", KEY, "--ssh-key", KEY + "2",
         "--containers", "root-daemon", "--privilege", "nopasswd"],
    )
    assert result.exit_code == 0, result.output
    for part in ("runner", "14G", "300%", "4096", "nopasswd", "root-daemon", "ssh keys: 2"):
        assert part in result.output
    assert "  login: ready (2 authorized keys)" in result.output
    # The profile's module order, each module on its own line.
    lines = [line.strip() for line in result.output.splitlines()]
    for module in ("claude-code", "codex-code", "agent-config", "runner-account-config"):
        assert module in lines
    assert lines.index("chezmoi") < lines.index("agent-config")
    assert "xcode-clt" not in lines and "homebrew" not in lines  # what this OS installs
    assert spies.save == [] and spies.apply == [] and spies.bootstrap == []
    assert spies.ex.calls == []  # no command at all: nothing changed, no group call
    assert not spies.users_path.exists()
    assert "runners add" not in result.output
    # Each host step was asked for its state, with the dry-run ctx, and nothing else ran.
    assert spies.steps() == ["nix", "docker", "bfq", "gitkey", "tailscale"]
    assert all(dry for dry, _keep in spies.seen)


def test_dry_run_still_refuses_an_unmanaged_account(spies: Spies) -> None:
    spies.existing.add("alice")
    result = cli.invoke(app, ["runner", "--dry-run", "--name", "alice"])
    assert result.exit_code == 2
    assert "already exists on this machine" in result.output


# --- containers -------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["ready", "installed"])
def test_docker_group_only_after_a_docker_step_that_ended_well(spies: Spies, state: Any) -> None:
    spies.host["docker"] = Step("docker", state, "docker.service is active")
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert ["sudo", "usermod", "-aG", "docker", "runner"] in spies.ex.calls


def test_docker_still_needed_adds_no_group_and_shows_in_readiness(spies: Spies) -> None:
    spies.host["docker"] = Step(
        "docker", "needed", "Docker is installed but not running; left as it is",
        "sudo systemctl enable --now docker.service",
    )
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output  # still needed is not a failure
    assert not [c for c in spies.ex.calls if "usermod" in c]
    assert spies.apply and "was not added to the docker group" in result.output
    assert (
        "  docker: still needed: Docker is installed but not running; left as it is\n"
        "      sudo systemctl enable --now docker.service\n"
    ) in result.output


def test_root_daemon_adds_group_and_warns(spies: Spies) -> None:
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
    spies.ex.scripts["usermod"] = Result(6, stderr="group 'docker' does not exist")
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert "is in the docker group" not in result.output
    assert "  account: still needed: failed: could not add runner to the docker group" in (
        result.output
    )


def test_none_has_apply_drop_the_docker_group(spies: Spies) -> None:
    _seed(spies, _runner())
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, "--containers", "none"])
    assert result.exit_code == 0, result.output
    assert "docker" not in spies.steps()  # the Docker step is skipped, not run
    assert "  docker: skipped (--containers none)" in result.output
    assert spies.bfq_paths == [["/home"]]  # and Docker's data is not the account's to fill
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
    assert "  account: still needed: runner is disabled and stays disabled\n" in result.output
    assert "      sudo devboost accounts enable runner\n" in result.output
    assert "runners add" not in result.output
    assert "gitkey" not in spies.steps() and not [c for c in spies.ex.calls if "usermod" in c]
    # It is there, so what only looks at it still runs.
    assert spies.bfq_paths == [["/home", "/var/lib/docker"]] and "trusted" in spies.steps()
    assert "  git-key: still needed: no key was made: the account is disabled" in result.output


def test_failed_apply_exits_1_without_next_steps(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.accounts.config import AccountsError

    def boom(ctx: Ctx, user: ManagedUser, **k: Any) -> None:
        raise AccountsError("could not write ~/.ssh/authorized_keys")

    monkeypatch.setattr("devboost.accounts.reconcile.apply_user", boom)
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert not [c for c in spies.ex.calls if "usermod" in c]  # no docker rights either
    assert "runners add" not in result.output
    # What needs the account is not tried; the rest still runs and the table is printed.
    assert spies.steps() == ["nix", "docker", "save", "bfq", "tailscale"]
    assert spies.bfq_paths == [["/var/lib/docker"]]  # never a path under a home not made
    for row in ("account", "login", "git-key", "nix-trusted"):
        assert f"  {row}: still needed: " in result.output
    assert "  nix: ready" in result.output and "  tailscale: ready" in result.output


# --- keys, privilege, input checks ----------------------------------------------------


def test_no_keys_still_creates_and_warns(spies: Spies) -> None:
    result = cli.invoke(app, ["runner"])  # HOME is an empty tmp dir: no ~/.ssh/*.pub
    assert result.exit_code == 0, result.output
    assert (
        "  login: still needed: runner has no authorized key and Tailscale SSH is off\n"
        '      sudo devboost runner --name runner --ssh-key "$(cat ~/.ssh/id_ed25519.pub)"\n'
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
    assert "  login: ready (1 authorized key)" in result.output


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


# --- the whole machine in one command (Q1 to Q8) -------------------------------------------


def _table(output: str) -> dict[str, str]:
    """The readiness rows of *output*: item -> the rest of its line."""
    rows = re.findall(r"^  ([a-z-]+): (.*)$", output, flags=re.MULTILINE)
    return {name: rest for name, rest in rows if name in rn.ITEMS}


def test_macos_is_refused_before_anything_else(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.core.osinfo import OsInfo

    monkeypatch.setattr(osinfo, "detect", lambda: OsInfo("macos", "macos", "arm64"))
    monkeypatch.setattr("os.geteuid", lambda: 501)  # root on macOS is refused app-wide
    result = cli.invoke(app, ["runner", "--name", "a b"])  # not even the values are read
    assert result.exit_code == 2
    # The app's own gate for its Linux-only commands (cli/host.LINUX_ONLY), before the
    # command's code: one line.
    assert result.output == "error `devboost runner` is Linux-only\n"
    assert spies.order == [] and spies.ex.calls == []


def test_the_name_of_the_admin_who_runs_it_is_refused(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("USER", "faisal")  # who the run is for (conftest reads $USER)
    spies.existing.add("faisal")
    result = cli.invoke(app, ["runner", "--name", "faisal", "--adopt", "--ssh-key", KEY])
    assert result.exit_code == 2
    assert (
        "runner: faisal is the account you are running this as. A runner account must "
        "never be the one that owns your files and the installed devboost. Pick another "
        "--name. Nothing was changed."
    ) in result.output
    assert spies.order == [] and spies.ex.calls == [] and not spies.users_path.exists()


def test_a_stale_sudo_uid_is_nobodys_name(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.exec.invoker import UnknownInvoker

    def nobody() -> str:
        raise UnknownInvoker(4242)

    monkeypatch.setattr("devboost.exec.invoker.run_user_name", nobody)
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0


def test_no_service_is_restarted_from_the_first_host_step_on(spies: Spies) -> None:
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert spies.steps()[0] == "nix"
    assert [keep for _dry, keep in spies.seen] == ["1"] * len(HOST_STEPS)
    assert os.environ[pkg.KEEP_SERVICES_VAR] == "1"  # the bootstrap's process inherits it


def test_a_dry_run_and_no_apply_leave_the_environment_alone(spies: Spies) -> None:
    for flag in ("--dry-run", "--no-apply"):
        assert cli.invoke(app, ["runner", "--ssh-key", KEY, flag]).exit_code == 0
        assert os.environ[pkg.KEEP_SERVICES_VAR] == ""


def test_tailscale_is_the_last_step_and_the_account_comes_after_docker(spies: Spies) -> None:
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert spies.steps() == [
        "nix", "docker", "save", "apply", "bfq", "gitkey", "trusted", "tailscale"
    ]
    add = ["sudo", "usermod", "-aG", "docker", "runner"]
    assert spies.order.index("apply") < spies.order.index(add) < spies.order.index("bfq")
    assert spies.bfq_paths == [["/home", "/var/lib/docker"]]
    assert spies.trusted_groups == [{"runner", "docker"}]  # with the group it just joined


def test_everything_ready_prints_the_table_and_the_two_lines(spies: Spies) -> None:
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert _table(result.output) == {
        "nix": "ready (multi-user (daemon socket present))",
        "docker": "ready (docker.service is active)",
        "io-scheduler": "ready (bfq on sda)",
        "tailscale": "ready (running; Tailscale SSH is off)",
        "account": "ready (runner)",
        "login": "ready (1 authorized key)",
        "git-key": "ready (runner already has a key)",
        "nix-trusted": "ready (runner is not a Nix trusted user)",
    }
    assert list(_table(result.output)) == list(rn.ITEMS)  # always in this order
    lines = result.output.splitlines()
    at = lines.index(f"  runners add <name> runner@{HOST}")
    assert lines[at + 1] == "  runners doctor <name>"
    assert sum("runners " in line for line in lines) == 2  # exactly these two
    # The account's public key, and where it may go.
    assert f"  {GIT_KEY}" in lines
    assert "read-only deploy key, one per project" in result.output
    assert "Never add it to your own account" in result.output
    assert "runs code you did not write" in result.output


def test_a_row_still_needed_with_and_without_a_command(spies: Spies) -> None:
    spies.host["nix"] = Step(
        "nix", "needed", "an earlier Nix install did not finish",
        "sudo /nix/nix-installer uninstall",
    )
    spies.host["tailscale"] = Step("tailscale", "needed", "waiting for an admin to approve")
    spies.host["gitkey"] = (Step("git-key", "needed", "ssh-keygen is not on this machine"), "")
    spies.host["trusted"] = "/etc/nix/nix.conf lists runner in trusted-users"
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output  # nothing failed: the owner has steps left
    lines = result.output.splitlines()
    at = lines.index("  nix: still needed: an earlier Nix install did not finish")
    assert lines[at + 1] == "      sudo /nix/nix-installer uninstall"
    at = lines.index("  tailscale: still needed: waiting for an admin to approve")
    assert lines[at + 1].startswith("  account: ")  # no empty command line
    assert "  git-key: still needed: ssh-keygen is not on this machine" in lines
    assert "  nix-trusted: still needed: /etc/nix/nix.conf lists runner in trusted-users" in lines
    assert "deploy key" not in result.output  # no key, so no place to add one
    assert f"  runners add <name> runner@{HOST}" in lines  # the account itself is ready


def test_installed_and_would_install_rows(spies: Spies) -> None:
    spies.host["docker"] = Step("docker", "installed", "docker.service enabled and started")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert _table(result.output)["docker"] == (
        "ready (set up now: docker.service enabled and started)"
    )
    spies.host["nix"] = Step("nix", "would-install", "Determinate Nix, multi-user")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, "--dry-run"])
    assert _table(result.output)["nix"] == "would install (Determinate Nix, multi-user)"


@pytest.mark.parametrize("step", ["nix", "docker", "bfq", "gitkey", "trusted", "tailscale"])
def test_a_step_that_raises_does_not_stop_the_others(spies: Spies, step: str) -> None:
    spies.host[step] = InstallError(step, "curl --fail https://example.invalid", 22)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 1
    assert spies.steps() == [
        "nix", "docker", "save", "apply", "bfq", "gitkey", "trusted", "tailscale"
    ]
    table = _table(result.output)
    assert list(table) == list(rn.ITEMS)
    failed = [name for name, rest in table.items() if rest.startswith("still needed: failed: ")]
    row = {"bfq": "io-scheduler", "gitkey": "git-key", "trusted": "nix-trusted"}.get(step, step)
    assert failed == [row] and "exit 22" in table[row]
    # A Docker step that failed gives nobody the docker group.
    assert (step == "docker") == (not [c for c in spies.ex.calls if "usermod" in c])


def test_a_dry_run_step_that_raises_is_a_row_and_exit_1(spies: Spies) -> None:
    from devboost.core.errors import UnsupportedOS

    spies.host["nix"] = UnsupportedOS("no pinned Nix installer binary for 'riscv64'")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, "--dry-run"])
    assert result.exit_code == 1
    assert "  nix: still needed: failed: " in result.output and "riscv64" in result.output
    assert spies.steps() == ["nix", "docker", "bfq", "gitkey", "tailscale"]


def test_a_second_run_with_everything_ready_issues_no_changing_command(spies: Spies) -> None:
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")  # what the first run left
    spies.ex.calls.clear()
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    # The stale-sudoers prune and the group read; the account's own convergence is
    # apply_user's (faked here, and pinned by its own tests).
    assert [c[:2] if c[0] == "sudo" else c[:1] for c in spies.ex.calls] == [
        ["sudo", "find"], ["id"]
    ]
    assert "still needed" not in result.output


# --- who can log in -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("keys", "ssh", "row"),
    [
        (True, "off", "ready (1 authorized key)"),
        (False, "ready", "ready (Tailscale SSH)"),
        (False, "off", "still needed: runner has no authorized key and Tailscale SSH is off"),
        (
            False, "on",
            "still needed: runner has no authorized key and Tailscale is not running "
            "(its SSH is turned on)",
        ),
        (
            False, "unknown",
            "still needed: runner has no authorized key and whether Tailscale SSH is on is "
            "unknown",
        ),
    ],
)
def test_login_readiness(spies: Spies, keys: bool, ssh: str, row: str) -> None:
    spies.ssh = ssh
    result = cli.invoke(app, ["runner", *(["--ssh-key", KEY] if keys else [])])
    assert result.exit_code == 0, result.output
    assert _table(result.output)["login"] == row
    assert "nobody can log in" not in result.output


# --- the staged copy --------------------------------------------------------------------

STAGED = Path("/opt/devboost/devboost-0.0.0")


def _frozen(monkeypatch: pytest.MonkeyPatch, *, staged: bool) -> list[Any]:
    import sys

    made: list[Any] = []

    def stage_binary(ex: Any) -> Path:
        made.append(ex)
        return STAGED

    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/_MEI0", raising=False)
    monkeypatch.setattr(sys, "argv", ["/usr/local/bin/devboost", "runner", "--ssh-key", KEY])
    monkeypatch.setattr("devboost.accounts.isolated.runs_staged", lambda: staged)
    monkeypatch.setattr("devboost.accounts.isolated.stage_binary", stage_binary)
    return made


def test_a_frozen_binary_outside_the_stage_dir_runs_itself_again_from_it(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _frozen(monkeypatch, staged=False)
    spies.ex.scripts[str(STAGED)] = Result(3)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 3  # the staged run's own status
    assert len(made) == 1
    assert spies.ex.calls == [[str(STAGED), "runner", "--ssh-key", KEY]]
    assert spies.ex.cwds == [Path.cwd()]  # the same arguments in the same directory
    assert spies.steps() == []  # every step is the staged process's
    assert os.environ[pkg.KEEP_SERVICES_VAR] == "1"  # which inherits this


@pytest.mark.parametrize("flag", ["--dry-run", "--no-apply"])
def test_a_run_that_applies_nothing_stages_nothing(
    spies: Spies, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    made = _frozen(monkeypatch, staged=False)
    assert cli.invoke(app, ["runner", "--ssh-key", KEY, flag]).exit_code == 0
    assert made == [] and spies.ex.calls == []


def test_a_refused_run_stages_nothing(spies: Spies, monkeypatch: pytest.MonkeyPatch) -> None:
    made = _frozen(monkeypatch, staged=False)
    spies.existing.add("alice")
    assert cli.invoke(app, ["runner", "--name", "alice"]).exit_code == 2
    assert made == [] and spies.ex.calls == []


def test_the_staged_copy_and_a_source_checkout_run_the_steps_themselves(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _frozen(monkeypatch, staged=True)
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert made == [] and spies.steps()[0] == "nix"
    spies.order.clear()
    monkeypatch.delattr("sys._MEIPASS")  # from source: nothing to stage
    monkeypatch.setattr("devboost.accounts.isolated.runs_staged", lambda: False)
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert made == [] and spies.steps()[0] == "nix"


def test_a_copy_that_cannot_be_staged_is_one_line(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    from devboost.accounts.config import AccountsError

    _frozen(monkeypatch, staged=False)

    def refuse(ex: Any) -> Path:
        raise AccountsError("/opt does not belong to root")

    monkeypatch.setattr("devboost.accounts.isolated.stage_binary", refuse)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 1 and "/opt does not belong to root" in result.output
    assert spies.steps() == [] and "Traceback" not in result.output


# --- this machine's name, and the disks ---------------------------------------------------


def _tailscale(spies: Spies, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: Any) -> None:
    import json

    cli_bin = tmp_path / "tailscale"
    cli_bin.touch()
    monkeypatch.setattr("devboost.runnerhost.tailscale.CLI_BINS", (str(cli_bin),))
    spies.ex.scripts[str(cli_bin)] = Result(0, stdout=json.dumps(status))


@pytest.mark.parametrize(
    ("status", "host"),
    [
        ({"BackendState": "Running", "Self": {"DNSName": "builder.tailnet.example."}},
         "builder.tailnet.example"),
        ({"BackendState": "NeedsLogin", "Self": {"DNSName": "builder.tailnet.example."}}, HOST),
        ({"BackendState": "Running", "Self": {"DNSName": ""}}, HOST),
        ({"BackendState": "Running", "Self": {"DNSName": "a b; reboot."}}, HOST),
        ({"BackendState": "Running"}, HOST),
        (["not", "an", "object"], HOST),
    ],
)
def test_the_host_in_the_runners_line(
    spies: Spies, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: Any, host: str
) -> None:
    _tailscale(spies, monkeypatch, tmp_path, status)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert f"  runners add <name> runner@{host}" in result.output.splitlines()


def test_a_hostname_that_is_not_a_plain_name_is_not_printed(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: "bad\x1b[2Jname")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert "  runners add <name> runner@<this-host>" in result.output.splitlines()


def test_scheduler_paths_are_roots_own_and_never_inside_the_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import pwd
    from types import SimpleNamespace

    real = tmp_path / "var" / "home"
    real.mkdir(parents=True)
    (tmp_path / "home").symlink_to(real)  # as on an image-based Fedora
    docker_root = tmp_path / "docker"
    docker_root.mkdir()
    monkeypatch.setattr(
        pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=f"{tmp_path}/home/{name}")
    )
    monkeypatch.setattr("devboost.cli.runner.DOCKER_ROOT", str(docker_root))
    checked: list[str] = []

    def chain_problem(path: str) -> str | None:
        checked.append(path)
        return None

    monkeypatch.setattr("devboost.accounts.isolated.chain_problem", chain_problem)
    paths, notes = REAL_PATHS(_runner(), home=True, docker=True)
    # The real path of the home's parent (no link in it), then Docker's data.
    assert paths == [os.path.realpath(real), str(docker_root)] and notes == []
    assert checked == [f"{tmp_path}/home"]  # judged as the kernel resolves it
    assert REAL_PATHS(_runner(), home=False, docker=True)[0] == [str(docker_root)]
    monkeypatch.setattr("devboost.cli.runner.DOCKER_ROOT", str(tmp_path / "absent"))
    assert REAL_PATHS(_runner(), home=False, docker=True) == ([], [])

    # A parent somebody else controls is not given to the step, and that is said.
    monkeypatch.setattr(
        "devboost.accounts.isolated.chain_problem", lambda path: f"{path} does not belong to root"
    )
    paths, notes = REAL_PATHS(_runner(), home=True, docker=False)
    assert paths == [] and len(notes) == 1 and "does not belong to root" in notes[0]


def test_scheduler_paths_of_an_account_not_made_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    import pwd

    def absent(name: str) -> Any:
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", absent)
    monkeypatch.setattr("devboost.accounts.isolated.chain_problem", lambda path: None)
    monkeypatch.setattr("os.path.realpath", lambda path: path)
    assert REAL_PATHS(_runner(), home=True, docker=False) == (["/home"], [])


def test_a_path_that_was_withheld_shows_in_the_scheduler_row(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "devboost.cli.runner.scheduler_paths",
        lambda user, *, home, docker: (
            ["/var/lib/docker"], ["the disk under runner's home was not looked at: /home is odd"]
        ),
    )
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert _table(result.output)["io-scheduler"] == (
        "still needed: the disk under runner's home was not looked at: /home is odd; bfq on sda"
    )


def test_help_says_what_it_installs_and_what_adopt_ends() -> None:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", cli.invoke(app, ["runner", "--help"]).output)
    text = " ".join(plain.split())
    for word in ("Nix", "Docker", "Tailscale", "disk scheduler"):
        assert word in text
    assert "never installs anything at host level" not in text
    flat = re.sub(r"[│\s]+", " ", plain)
    assert "ends that account's sessions and jobs" in flat
    assert "never for a daily user" in flat
