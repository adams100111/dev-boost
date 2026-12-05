"""`devboost runner`: every test runs against a FakeExecutor; nothing reaches this machine."""

from __future__ import annotations

import inspect
import os
import re
import tempfile
from collections.abc import Callable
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
from devboost.runnerhost import Step, bfq, docker, gitkey, nix, tailscale

cli = CliRunner()
#: The real functions the spies stand in for: every call is bound to the real
#: signature, so a wrong keyword or argument order fails here as it would there.
REAL: dict[str, Callable[..., Any]] = {
    "nix": nix.ensure, "docker": docker.ensure, "bfq": bfq.ensure, "gitkey": gitkey.ensure,
    "trusted": nix.trusted_problem, "tailscale": tailscale.ensure,
    "ssh_ready": tailscale.ssh_ready, "ssh_state": tailscale.ssh_state,
}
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
    #: how each command was run, index-aligned with ``ex.calls``: env, interactive, sudo
    runs: list[dict[str, Any]] = field(default_factory=list)
    chdir: list[Any] = field(default_factory=list)  # where the process went, never for real
    #: root's files by path: what `tee` wrote (or a test put there) is what `cat` reads
    files: dict[str, str] = field(default_factory=dict)

    def steps(self) -> list[str]:
        return [step for step in self.order if isinstance(step, str)]

    def group_calls(self) -> list[list[str]]:
        return [c for c in self.ex.calls if GROUP_TOOLS & set(c[:2])]

    def stored(self, name: str = "runner") -> ManagedUser:
        return load_users(self.users_path)[name]


@pytest.fixture(autouse=True)
def _owner_is_not_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    # CI machines run the suite as a user named `runner`, the command's default --name.
    monkeypatch.setenv("USER", "owner")  # who the run is for (conftest reads $USER)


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
            s.runs.append({
                "env": kw.get("env"), "interactive": kw.get("interactive", False),
                "sudo": kw.get("sudo", False),
            })
            res = super().run(argv, **kw)
            if list(argv[:2]) == ["id", "-u"] and not res.stdout.strip().isdigit():
                return Result(0, stdout="1005\n")  # the tests script `id` as its groups
            if argv[0] == "tee" and res.ok:
                s.files[argv[1]] = kw.get("stdin") or ""
            if argv[0] == "cat" and argv[1] in s.files:
                return Result(0, stdout=s.files[argv[1]])
            if list(argv[:2]) == ["getent", "shadow"] and res.ok and not res.stdout:
                return Result(0, stdout=f"{argv[2]}:$6$salt$hash:19900:0:99999:7:::\n")
            return res

    # A run that applies takes the caller's temp directory out of its environment, and
    # a frozen one becomes another program: neither may happen to the test process.
    for var in ("TMPDIR", "TEMP", "TMP"):
        if var in os.environ:
            monkeypatch.setenv(var, os.environ[var])
        else:
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    monkeypatch.delenv(rn.STAGED_VAR, raising=False)
    monkeypatch.setattr(os, "chdir", s.chdir.append)
    monkeypatch.setattr(os, "execve", lambda *a: pytest.fail(f"execve{a[:2]} in a test"))
    monkeypatch.setattr("devboost.cli.runner.DOCKER_CONF", str(tmp_path / "daemon.json"))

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
        def call(*a: Any, **kw: Any) -> Any:
            given = inspect.signature(REAL[name]).bind(*a, **kw).arguments
            ctx = given["ctx"]
            s.order.append(name)
            s.seen.append((ctx.dry_run, os.environ.get(pkg.KEEP_SERVICES_VAR, "")))
            if name == "bfq":
                s.bfq_paths.append(list(given["paths"]))
            if name == "trusted":
                assert given["account"] == "runner" or given["account"] in s.existing
                s.trusted_groups.append(set(given["groups"]))
            if name == "gitkey":
                assert isinstance(given["account"], str)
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
    def ssh_ready(*a: Any, **kw: Any) -> bool:
        inspect.signature(REAL["ssh_ready"]).bind(*a, **kw)
        return s.ssh == "ready"

    def ssh_state(*a: Any, **kw: Any) -> str:
        inspect.signature(REAL["ssh_state"]).bind(*a, **kw)
        return "on" if s.ssh == "ready" else s.ssh

    monkeypatch.setattr("devboost.runnerhost.tailscale.ssh_ready", ssh_ready)
    monkeypatch.setattr("devboost.runnerhost.tailscale.ssh_state", ssh_state)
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
        "tasks": 4096, "privilege": "none", "containers": "root-daemon",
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
    assert (
        "its sudo and docker rights will be set to privilege none, containers none "
        "(--containers)"
    ) in result.output
    # The removal itself (groups, sudo, ending its processes, the report of sudo rights
    # from elsewhere) is apply_user's: it is told what to drop and that this is a take-over.
    assert spies.apply_kw == [{"drop_groups": ("docker",), "check_sudo": True, "widen": False}]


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
        "nix", "docker", "save", "apply", "save", "bfq", "gitkey", "trusted", "tailscale"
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
    assert spies.ex.calls == [PRUNE]  # one read (stale sudoers files): no group call
    assert not spies.users_path.exists()
    assert "runners add" not in result.output
    # Each host step was asked for its state, with the dry-run ctx, and nothing else ran.
    assert spies.steps() == ["nix", "docker", "bfq", "gitkey", "trusted", "tailscale"]
    assert all(dry for dry, _keep in spies.seen)
    # All eight rows, and the effective containers mode with where it comes from.
    table = _table(result.output)
    assert list(table) == list(rn.ITEMS)
    assert table["account"] == (
        "would install (create runner; would join the docker group once Docker is ready)"
    )
    assert table["nix-trusted"] == "ready (runner is not a Nix trusted user)"
    assert spies.trusted_groups == [set()]  # by name: it has no groups yet
    assert "  containers: root-daemon (--containers; the docker group: root on" in result.output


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
    # docker is kept; a new account gets the whole recipe
    assert spies.apply_kw == [{"drop_groups": (), "check_sudo": True, "widen": True}]


def test_root_daemon_group_add_failure_exits_1(spies: Spies) -> None:
    spies.ex.scripts["usermod"] = Result(6, stderr="group 'docker' does not exist")
    result = cli.invoke(app, ["runner", "--containers", "root-daemon", "--ssh-key", KEY])
    assert result.exit_code == 1  # this run tried a change and it did not take
    assert "is in the docker group" not in result.output
    # The account was created, applied and bootstrapped: it is ready, and says what failed.
    table = _table(result.output)
    assert table["account"] == (
        "ready (runner; adding it to the docker group failed (group 'docker' does not "
        "exist). Run this command again)"
    )
    # So what needs the account still runs, and the owner's next commands are printed.
    assert spies.steps() == [
        "nix", "docker", "save", "apply", "bfq", "gitkey", "trusted", "tailscale"
    ]
    assert table["git-key"].startswith("ready") and table["nix-trusted"].startswith("ready")
    assert table["login"] == "ready (1 authorized key)"
    assert spies.bfq_paths == [["/home", "/var/lib/docker"]]
    assert f"  runners add <name> runner@{HOST}" in result.output
    assert "  runners doctor <name>" in result.output
    assert "the account step failed" not in result.output and "no account" not in result.output
    assert spies.trusted_groups == [{"runner"}]  # the groups it really has


def test_none_has_apply_drop_the_docker_group(spies: Spies) -> None:
    _seed(spies, _runner())
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, "--containers", "none"])
    assert result.exit_code == 0, result.output
    assert "docker" not in spies.steps()  # the Docker step is skipped, not run
    assert "  docker: skipped (--containers none)" in result.output
    assert spies.bfq_paths == [["/home"]]  # and Docker's data is not the account's to fill
    assert spies.apply_kw == [{"drop_groups": ("docker",), "check_sudo": True, "widen": False}]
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
    # The pending group add was done, and that is the one thing written down.
    assert spies.stored() == replace(
        _runner(ram="4G", cpu="100%", tasks=512, disk="20G"), docker_group_added=True
    )


def test_rerun_keeps_the_stored_privilege_and_sets_one_that_is_typed(spies: Spies) -> None:
    """Falling back to `none` would narrow it, but applying that ends the account's
    sessions and jobs: a flag that was left out changes nothing."""
    _seed(spies, _runner(privilege="nopasswd"))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert spies.stored().privilege == "nopasswd" and "changes:" not in result.output
    result = cli.invoke(app, ["runner", "--privilege", "none"])
    assert result.exit_code == 0, result.output
    assert spies.stored().privilege == "none"
    assert "privilege nopasswd -> none" in result.output


def test_rerun_keeps_the_shell_lock_and_linger_the_owner_set(spies: Spies) -> None:
    mine = replace(_runner(), shell="/usr/bin/zsh", lock_shell=True, linger=False)
    _seed(spies, mine)
    result = cli.invoke(app, ["runner", "--ram", "8G"])
    assert result.exit_code == 0, result.output
    assert spies.apply[-1] == replace(mine, ram="8G")
    assert spies.stored() == replace(mine, ram="8G", docker_group_added=True)


def test_allowlist_typed_without_commands_never_reuses_another_tiers(spies: Spies) -> None:
    # Hand-edited: commands left in a row whose tier is not allowlist.
    _seed(spies, replace(_runner(), sudo_commands=("/usr/bin/journalctl",)))
    result = cli.invoke(app, ["runner", "--privilege", "allowlist"])
    assert result.exit_code == 2 and "--sudo-cmd" in result.output
    assert spies.save == [] and spies.apply == []
    assert spies.stored().privilege == "none"


def test_rerun_takes_new_allowlist_commands_without_the_tier_typed_again(
    spies: Spies,
) -> None:
    _seed(spies, _runner(privilege="allowlist", sudo_commands=("/usr/bin/journalctl",)))
    assert cli.invoke(app, ["runner", "--sudo-cmd", "/usr/bin/true"]).exit_code == 0
    assert spies.stored().sudo_commands == ("/usr/bin/true",)
    # On an account whose tier is another, they are refused as before.
    _seed(spies, _runner())
    result = cli.invoke(app, ["runner", "--sudo-cmd", "/usr/bin/true"])
    assert result.exit_code == 2 and "only for --privilege allowlist" in result.output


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


def test_a_refused_package_install_leaves_the_account_needed_with_the_owners_command(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apt would upgrade something to install the profile's host package: not a failure
    of the run. The account is there; the row says which install was refused, why, and
    the owner's command. What does not need the profile still runs."""
    from devboost.accounts import bootstrap as bs
    from devboost.exec.primitives.pkg import WouldChangeInstalled

    def refused(ctx: Ctx, user: ManagedUser, **kw: Any) -> None:
        raise bs.HostInstallRefused(user.name, [
            WouldChangeInstalled(
                "apt", "apt-get install -s libatomic1", "would upgrade: libc6, libgcc-s1",
                packages=("libatomic1",),
            )
        ])

    monkeypatch.setattr("devboost.accounts.bootstrap.bootstrap_user", refused)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    row = _table(result.output)["account"]
    assert row.startswith("still needed: runner exists")
    assert "libatomic1" in row and "would upgrade: libc6, libgcc-s1" in row
    # Only that package: another module's host step may have installed its own.
    assert "so libatomic1 was not installed" in row
    assert "othing was installed" not in result.output
    assert "      sudo apt-get install libatomic1\n" in result.output
    assert "run this command again" in row
    # The account is there and enabled: its key, its group, the checks on it.
    assert spies.steps() == [
        "nix", "docker", "save", "apply", "save", "bfq", "gitkey", "trusted", "tailscale",
    ]
    assert [c for c in spies.ex.calls if "usermod" in c]
    assert GIT_KEY in result.output
    assert "runners add" not in result.output  # not a runner yet: no profile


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


def test_rerun_of_a_keyless_account_never_writes_the_admins_keys_back(
    spies: Spies, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner emptied its key list on purpose (Tailscale SSH only). The admin's own
    keys are looked for only when the account is created."""
    _seed(spies, _runner(ssh_keys=()))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519.pub").write_text(KEY + "\n", encoding="utf-8")
    monkeypatch.setattr(
        "devboost.cli.runner.default_ssh_keys",
        lambda **kw: pytest.fail("the admin's keys were looked up on a re-run"),
    )
    spies.ssh = "ready"
    for args in (["runner"], ["runner", "--dry-run"], ["runner", "--ram", "8G"]):
        result = cli.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert spies.stored().ssh_authorized_keys == ()
        assert "  login: ready (Tailscale SSH)" in result.output
    assert all(user.ssh_authorized_keys == () for user in spies.apply)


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
    spies.files[str(marker)] = "kept - -\n"  # the account was open when it was held
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    calls = spies.ex.calls
    kill = calls.index(["sudo", "pkill", "-KILL", "-u", "1005"])
    assert calls.index(["sudo", "usermod", "-L", "--expiredate", "1", "runner"]) < kill
    # The marker goes last: an unlock that fails is tried again by the next run.
    assert kill < calls.index(["sudo", "usermod", "-U", "runner"]) \
        < calls.index(["sudo", "rm", "-f", str(marker), str(reconcile.disabled_note("runner"))])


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
        "nix", "docker", "save", "apply", "save", "bfq", "gitkey", "trusted", "tailscale"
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
    # Without Docker the account is not added to its group, so nothing is written down.
    assert spies.steps() == [
        "nix", "docker", "save", "apply", *(() if step == "docker" else ("save",)),
        "bfq", "gitkey", "trusted", "tailscale",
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
    assert spies.steps() == ["nix", "docker", "bfq", "gitkey", "trusted", "tailscale"]


def test_a_second_run_with_everything_ready_issues_no_changing_command(spies: Spies) -> None:
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")  # what the first run left
    spies.ex.calls.clear()
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    # The reads before anything (its groups, the stale sudoers files, its uid, its
    # sudoers drop-in), the stale-sudoers prune, and the group read after the apply;
    # the account's own convergence is apply_user's (faked here, and pinned by its
    # own tests).
    assert [c[:2] if c[0] == "sudo" else c[:1] for c in spies.ex.calls] == [
        ["id"], ["sudo", "find"], ["id"], ["sudo", "cat"], ["sudo", "find"], ["id"]
    ]
    assert spies.save[-1]["runner"].docker_group_added is True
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


class _Execed(Exception):
    """What the fake ``execve`` raises: the real one never returns."""


@dataclass
class Handed:
    staged: list[Any] = field(default_factory=list)  # the executor each staging got
    #: each step of the hand-over in order: ("flush", stream), ("execve", path, argv, env)
    did: list[tuple[Any, ...]] = field(default_factory=list)

    def execs(self) -> list[tuple[Any, ...]]:
        return [step[1:] for step in self.did if step[0] == "execve"]


def _frozen(monkeypatch: pytest.MonkeyPatch, *, staged: bool) -> Handed:
    import sys

    handed = Handed()

    def stage_binary(ex: Any) -> Path:
        handed.staged.append(ex)
        return STAGED

    def execve(path: Any, argv: Any, env: Any) -> None:
        handed.did.append(("execve", path, list(argv), dict(env)))
        raise _Execed

    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/_MEI0", raising=False)
    monkeypatch.setattr(sys, "argv", ["/usr/local/bin/devboost", "runner", "--ssh-key", KEY])
    monkeypatch.setattr("devboost.accounts.isolated.runs_staged", lambda: staged)
    monkeypatch.setattr("devboost.accounts.isolated.stage_binary", stage_binary)
    monkeypatch.setattr(os, "execve", execve)
    return handed


def test_a_frozen_binary_outside_the_stage_dir_becomes_the_staged_copy(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In place (execve): the same pid on the same terminal, so Ctrl-C reaches the
    process doing the work and its exit status is the command's. Nothing waits on a
    child that could be killed and leave a process of the account unsupervised."""
    import subprocess

    from devboost.exec.executor import SYSTEM_PATH

    handed = _frozen(monkeypatch, staged=False)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail("the hand-over waited on a child")
    )
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setenv("DEVBOOST_TIMEOUT", "90")
    monkeypatch.setenv("TMPDIR", "/home/somebody/tmp")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/home/somebody/.config")
    monkeypatch.setenv("PATH", "/home/somebody/.local/bin:/usr/bin")
    monkeypatch.setenv("HOME", "/home/somebody")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert isinstance(result.exception, _Execed)
    assert len(handed.staged) == 1
    # In SAFE_CWD, not the caller's directory, before the copy is staged or started.
    assert spies.chdir == [Path("/")] and len(handed.did) == 1
    [(path, argv, env)] = handed.execs()
    assert path == str(STAGED)
    assert argv == [str(STAGED), "runner", "--ssh-key", KEY]  # this run's own arguments
    # The environment of a system-scoped command, plus the marker that stops a loop.
    assert env["PATH"] == SYSTEM_PATH and env["HOME"] != "/home/somebody"
    assert env[rn.STAGED_VAR] == "1" and env[pkg.KEEP_SERVICES_VAR] == "1"
    assert env["SUDO_UID"] == "1000" and env["DEVBOOST_TIMEOUT"] == "90"
    assert env["DEVBOOST_USERS_PATH"] == str(spies.users_path)
    assert not {"TMPDIR", "TEMP", "TMP", "XDG_CONFIG_HOME"} & set(env)
    assert spies.ex.calls == [PRUNE] and spies.steps() == []  # every step is the staged copy's
    assert spies.save == [] and spies.apply == []


def test_the_hand_over_flushes_what_was_printed_before_it(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    handed = _frozen(monkeypatch, staged=False)

    class Stream:
        def __init__(self, name: str) -> None:
            self.name = name

        def flush(self) -> None:
            handed.did.append(("flush", self.name))

        def write(self, text: str) -> int:
            return len(text)

    def provision() -> None:
        monkeypatch.setattr(sys, "stdout", Stream("stdout"))
        monkeypatch.setattr(sys, "stderr", Stream("stderr"))
        rn._restage(Ctx(os=osinfo.detect(), ex=spies.ex), Path("/srv/devboost"))

    with pytest.raises(_Execed):
        provision()
    assert [step[:2] for step in handed.did[:3]] == [
        ("flush", "stdout"), ("flush", "stderr"), ("execve", str(STAGED))
    ]


def test_a_relative_root_is_made_absolute_and_passed_on(
    spies: Spies, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The copy starts in /, so a relative --root is resolved here, once, and given
    to it explicitly. The last --root is the one read."""
    import sys

    handed = _frozen(monkeypatch, staged=False)
    monkeypatch.setattr(Path, "cwd", classmethod(lambda cls: tmp_path))
    args = ["runner", "--ssh-key", KEY, "--root", "sub/../tree"]
    monkeypatch.setattr(sys, "argv", ["devboost", *args])
    assert isinstance(cli.invoke(app, args).exception, _Execed)
    [(_path, argv, _env)] = handed.execs()
    assert argv == [str(STAGED), *args, "--root", str(tmp_path / "tree")]
    # What the staged copy then does with those arguments: the last --root wins.
    monkeypatch.setattr("devboost.accounts.isolated.runs_staged", lambda: True)
    assert cli.invoke(app, argv[1:]).exit_code == 0
    assert [root for _name, root, _kw in spies.bootstrap] == [tmp_path / "tree"]


def test_a_caller_directory_that_is_gone_does_not_crash(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(cls: Any) -> Path:
        raise FileNotFoundError(2, "No such file or directory")

    handed = _frozen(monkeypatch, staged=False)
    monkeypatch.setattr(Path, "cwd", classmethod(gone))
    monkeypatch.setattr(os, "getcwd", lambda: gone(None))
    # The default --root is absolute: the directory is never asked for.
    assert isinstance(cli.invoke(app, ["runner", "--ssh-key", KEY]).exception, _Execed)
    assert len(handed.execs()) == 1
    # Only a relative --root needs it, and says so in one line.
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, "--root", "tree"])
    assert result.exit_code == 2 and "Traceback" not in result.output
    assert "--root is a relative path" in result.output
    assert len(handed.execs()) == 1 and len(handed.staged) == 1
    # The same from source, where nothing is handed over.
    monkeypatch.delattr("sys._MEIPASS")
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0


def test_a_copy_that_is_not_the_staged_one_never_hands_over_again(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed = _frozen(monkeypatch, staged=False)
    monkeypatch.setenv(rn.STAGED_VAR, "1")  # this process was handed over to
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 1 and "did not start as that copy" in result.output
    assert handed.staged == [] and handed.did == [] and spies.steps() == []


def test_a_staged_copy_that_cannot_be_started_is_one_line(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    _frozen(monkeypatch, staged=False)

    def execve(path: Any, argv: Any, env: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "execve", execve)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 1 and "Permission denied" in result.output
    assert "Traceback" not in result.output and spies.steps() == []


def test_every_refusal_comes_before_the_copy_is_staged(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look-up of the admin's own keys can refuse (a stale SUDO_UID, no --ssh-key):
    it does so before /opt/devboost is written, like every other refusal."""
    import pwd

    def nobody(uid: int) -> Any:
        raise KeyError(uid)

    handed = _frozen(monkeypatch, staged=False)
    monkeypatch.setattr(pwd, "getpwuid", nobody)
    monkeypatch.setenv("SUDO_UID", "4242")
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 2 and "--ssh-key" in result.output
    assert handed.staged == [] and handed.did == []
    result = cli.invoke(app, ["runner", "--privilege", "allowlist", "--ssh-key", KEY])
    assert result.exit_code == 2 and handed.staged == []
    spies.ex.scripts["id"] = Result(1)  # a legacy row whose groups cannot be read
    _seed(spies, replace(_runner(), containers=None))
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 1 and "Nothing was changed" in result.output
    assert handed.staged == [] and handed.did == [] and spies.save == []


@pytest.mark.parametrize("flag", ["--dry-run", "--no-apply"])
def test_a_run_that_applies_nothing_stages_nothing(
    spies: Spies, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    handed = _frozen(monkeypatch, staged=False)
    assert cli.invoke(app, ["runner", "--ssh-key", KEY, flag]).exit_code == 0
    reads = [PRUNE] if flag == "--dry-run" else []  # the stale sudoers files, only read
    assert handed.staged == [] and handed.did == [] and spies.ex.calls == reads


def test_a_refused_run_stages_nothing(spies: Spies, monkeypatch: pytest.MonkeyPatch) -> None:
    handed = _frozen(monkeypatch, staged=False)
    spies.existing.add("alice")
    assert cli.invoke(app, ["runner", "--name", "alice"]).exit_code == 2
    assert handed.staged == [] and handed.did == [] and spies.ex.calls == []


def test_the_staged_copy_and_a_source_checkout_run_the_steps_themselves(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed = _frozen(monkeypatch, staged=True)
    monkeypatch.setenv(rn.STAGED_VAR, "1")  # as the hand-over leaves it
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert handed.staged == [] and handed.did == [] and spies.steps()[0] == "nix"
    spies.order.clear()
    monkeypatch.delattr("sys._MEIPASS")  # from source: nothing to stage
    monkeypatch.setattr("devboost.accounts.isolated.runs_staged", lambda: False)
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert handed.staged == [] and handed.did == [] and spies.steps()[0] == "nix"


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
    monkeypatch.setattr("devboost.cli.runner.DOCKER_CONF", str(tmp_path / "daemon.json"))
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
    # A flag left out keeps what the account has: said for the two rights and in the text.
    assert "an existing account keeps the mode it has" in flat
    assert "an existing account keeps its tier" in flat
    assert "never raises a cap or widens a right you did not type" in flat


# --- a re-run never widens what the account may do ------------------------------------

ADD = ["sudo", "usermod", "-aG", "docker", "runner"]


def test_a_flagless_rerun_of_an_account_without_docker_gives_it_none(spies: Spies) -> None:
    """The command's own printed login fix is such a re-run: it must not add the
    account to the docker group (root in practice) or install Docker."""
    assert cli.invoke(app, ["runner", "--containers", "none"]).exit_code == 0
    assert spies.stored().containers == "none"
    spies.order.clear()
    spies.ex.calls.clear()
    for args in (["runner"], ["runner", "--name", "runner", "--ssh-key", KEY]):
        result = cli.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert "docker" not in spies.steps()  # no Docker step: nothing is installed
        assert not [c for c in spies.ex.calls if "usermod" in c]
        assert spies.stored().containers == "none"
        assert "  docker: skipped (containers none: stored with the account)" in result.output
        assert "runner containers: none (stored with the account)" in result.output
    assert spies.bfq_paths == [["/home"]] * 3
    # What it should not have is still taken away, as on the first run.
    assert spies.apply_kw[-1] == {
        "drop_groups": ("docker",), "check_sudo": True, "widen": False,
    }
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert "  containers: none (stored with the account)" in result.output
    assert "docker" not in spies.steps() and "docker group" not in result.output


def test_a_flagless_rerun_of_a_root_daemon_account_keeps_it(spies: Spies) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert "docker" in spies.steps() and not [c for c in spies.ex.calls if "usermod" in c]
    assert spies.stored().containers == "root-daemon"
    assert spies.apply_kw == [{"drop_groups": (), "check_sudo": True, "widen": False}]
    assert "runner containers: root-daemon (stored with the account)" in result.output


@pytest.mark.parametrize(
    ("groups", "mode", "why"),
    [
        ("runner docker", "root-daemon", "the account is already in the docker group"),
        ("runner", "none", "the account is not in the docker group"),
    ],
)
def test_a_row_from_before_the_mode_was_stored_keeps_what_the_account_has(
    spies: Spies, groups: str, mode: str, why: str
) -> None:
    _seed(spies, replace(_runner(), containers=None))
    spies.ex.scripts["id"] = Result(0, stdout=groups + "\n")
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert not [c for c in spies.ex.calls if "usermod" in c]
    assert ("docker" in spies.steps()) == (mode == "root-daemon")
    assert spies.stored().containers == mode  # stored from now on
    assert f"runner containers: {mode} ({why})" in result.output
    assert "changes:" not in result.output  # nothing of the account's changed


def test_only_a_typed_root_daemon_gives_docker_to_an_account_without_it(
    spies: Spies,
) -> None:
    _seed(spies, _runner(containers="none"))
    result = cli.invoke(app, ["runner", "--containers", "root-daemon"])
    assert result.exit_code == 0, result.output
    assert ADD in spies.ex.calls and spies.stored().containers == "root-daemon"
    assert "containers none -> root-daemon" in result.output
    assert spies.runs[spies.ex.calls.index(ADD)] == {
        "env": None, "interactive": False, "sudo": True
    }
    # And a typed none takes it away again, as before.
    result = cli.invoke(app, ["runner", "--containers", "none"])
    assert result.exit_code == 0, result.output
    assert spies.stored().containers == "none"
    assert spies.apply_kw[-1] == {
        "drop_groups": ("docker",), "check_sudo": True, "widen": False,
    }


def test_a_pending_docker_group_add_is_finished_by_a_flagless_rerun(spies: Spies) -> None:
    spies.host["docker"] = Step("docker", "needed", "Docker is installed but not running")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert ADD not in spies.ex.calls and spies.stored().containers == "root-daemon"
    assert "no flag is needed, the mode is stored with the account" in result.output
    assert _table(result.output)["account"] == (
        "ready (runner; not in the docker group yet: Docker is not ready. Run this "
        "command again once it is (no flag needed))"
    )
    spies.host["docker"] = Step("docker", "ready", "docker.service is active")
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert ADD in spies.ex.calls
    assert _table(result.output)["account"] == "ready (runner)"


@pytest.mark.parametrize(("groups", "mode"), [("alice docker", "root-daemon"), ("alice", "none")])
def test_taking_over_an_account_without_the_flag_keeps_what_it_has(
    spies: Spies, groups: str, mode: str
) -> None:
    spies.existing.add("alice")
    spies.ex.scripts["id"] = Result(0, stdout=groups + "\n")
    result = cli.invoke(app, ["runner", "--name", "alice", "--adopt", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    assert not [c for c in spies.ex.calls if "usermod" in c]
    assert spies.stored("alice").containers == mode


def test_the_callers_temp_directory_is_dropped_before_any_step(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root's in-process temp files (the Tailscale key file) follow TMPDIR too."""
    monkeypatch.setenv("TMPDIR", "/home/somebody/tmp")
    monkeypatch.setattr(tempfile, "tempdir", "/home/somebody/tmp")
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert "TMPDIR" not in os.environ and tempfile.tempdir is None


def test_a_temp_directory_that_is_roots_alone_stays_for_every_step(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine whose /tmp is mounted noexec: the owner names a root-owned directory."""
    monkeypatch.setattr("devboost.exec.executor.chain_problem", lambda path: None)
    monkeypatch.setenv("TMPDIR", "/var/lib/roots-tmp")
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert os.environ["TMPDIR"] == "/var/lib/roots-tmp" and tempfile.tempdir is None


# --- a change that was tried and did not take ------------------------------------------


@pytest.mark.parametrize("dry", [False, True])
def test_a_step_that_tried_and_failed_ends_the_run_with_status_1(
    spies: Spies, dry: bool
) -> None:
    spies.host["bfq"] = Step(
        "io-scheduler", "needed", "sda did not take bfq",
        "echo bfq | sudo tee /sys/block/sda/queue/scheduler", failed=True,
    )
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, *(["--dry-run"] if dry else [])])
    assert result.exit_code == 1
    assert _table(result.output)["io-scheduler"] == "still needed: sda did not take bfq"
    assert "tailscale" in spies.steps()  # the steps after it still ran
    spies.host["bfq"] = replace(spies.host["bfq"], failed=False)  # found, not tried
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0


def test_no_step_prints_raw_bytes_in_the_table(spies: Spies) -> None:
    spies.host["nix"] = Step(
        "nix", "needed", "odd \x1b[31mred\x1b[0m ‮evil\nsecond line\x07" + "x" * 5000,
        "sudo true\r\x1b]0;title\x07",
    )
    spies.host["tailscale"] = Step("tailscale", "ready", "café سلام\x08")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    for bad in ("\x1b", "‮", "\x07", "\r", "\x08"):
        assert bad not in result.output
    lines = result.output.splitlines()
    row = next(line for line in lines if line.startswith("  nix: "))
    assert row.startswith("  nix: still needed: odd ?[31mred?[0m ?evil second line?xxx")
    assert row.endswith("(5035 characters)") and len(row) < 2100  # capped, on one line
    assert "      sudo true??]0;title?" in lines
    # Letters of any script are text.
    assert "  tailscale: ready (café سلام?)" in lines


# --- Docker's data root -----------------------------------------------------------------


def _conf(tmp_path: Path, text: str | bytes) -> str:
    conf = tmp_path / "daemon.json"
    conf.write_bytes(text if isinstance(text, bytes) else text.encode())
    return str(conf)


def test_dockers_data_root_is_read_from_its_settings_file(tmp_path: Path) -> None:
    me = os.getuid()
    assert rn.docker_root(str(tmp_path / "absent.json")) == (rn.DOCKER_ROOT, "")
    assert rn.docker_root(_conf(tmp_path, '{"data-root": "/srv/docker/"}'), owner=me) == (
        "/srv/docker", ""
    )
    assert rn.docker_root(_conf(tmp_path, '{"debug": true}'), owner=me) == (rn.DOCKER_ROOT, "")


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("{not json", "it is not JSON"),
        (b"\xff\xfe{}", "it is not JSON"),
        ('["/srv/docker"]', "it is not a JSON object"),
        ('{"data-root": 7}', "its data-root is not a plain absolute path"),
        ('{"data-root": "srv/docker"}', "its data-root is not a plain absolute path"),
        ('{"data-root": "/srv/../home/runner"}', "its data-root is not a plain absolute path"),
        ('{"data-root": "/srv", "pad": "' + "x" * 70000 + '"}', "it is over 65536 bytes"),
    ],
)
def test_an_odd_settings_file_is_ignored_and_said(
    tmp_path: Path, text: str | bytes, why: str
) -> None:
    conf = _conf(tmp_path, text)
    where, note = rn.docker_root(conf, owner=os.getuid())
    assert where == rn.DOCKER_ROOT
    assert note == f"{conf} was not used ({why}); {rn.DOCKER_ROOT} was assumed"


def test_a_settings_file_that_is_not_roots_or_not_a_file_is_ignored(tmp_path: Path) -> None:
    conf = _conf(tmp_path, '{"data-root": "/home/runner/docker"}')
    assert rn.docker_root(conf, owner=os.getuid() + 1)[1].endswith(  # somebody else's
        f"(it does not belong to root); {rn.DOCKER_ROOT} was assumed"
    )
    assert inspect.signature(rn.docker_root).parameters["owner"].default == 0
    link = tmp_path / "link.json"
    link.symlink_to(conf)
    # A link in a directory that is not root's alone (a test's tmp dir) is not followed.
    assert "it is a link" in rn.docker_root(str(link), owner=os.getuid())[1]
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)  # never waited on
    assert "it is not a regular file" in rn.docker_root(str(fifo), owner=os.getuid())[1]
    assert "it is not a regular file" in rn.docker_root(str(tmp_path), owner=os.getuid())[1]


def test_a_linked_data_root_is_resolved_only_through_roots_own_directories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real = tmp_path / "disk2" / "docker"
    real.mkdir(parents=True)
    link = tmp_path / "docker"
    link.symlink_to(real)
    monkeypatch.setattr("devboost.cli.runner.DOCKER_ROOT", str(link))
    monkeypatch.setattr("devboost.cli.runner.DOCKER_CONF", str(tmp_path / "absent.json"))
    checked: list[str] = []

    def chain_problem(path: str) -> str | None:
        checked.append(path)
        return None

    monkeypatch.setattr("devboost.accounts.isolated.chain_problem", chain_problem)
    assert REAL_PATHS(_runner(), home=False, docker=True) == ([os.path.realpath(real)], [])
    assert checked == [str(link)]
    monkeypatch.setattr(
        "devboost.accounts.isolated.chain_problem",
        lambda path: f"{tmp_path} is writable by others than root",
    )
    paths, notes = REAL_PATHS(_runner(), home=False, docker=True)
    assert paths == [] and notes == [
        f"the disk under Docker's data ({link}) was not looked at: {tmp_path} is writable "
        "by others than root"
    ]


def test_an_ignored_settings_file_shows_in_the_scheduler_row(
    spies: Spies, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("devboost.cli.runner.scheduler_paths", REAL_PATHS)
    monkeypatch.setattr("devboost.accounts.isolated.chain_problem", lambda path: None)
    monkeypatch.setattr("devboost.cli.runner.DOCKER_ROOT", str(tmp_path / "absent"))
    conf = _conf(tmp_path, "{not json")
    result = cli.invoke(app, ["runner", "--ssh-key", KEY, "--dry-run"])
    assert _table(result.output)["io-scheduler"].startswith(
        f"still needed: {conf} was not used ("  # not JSON; as a test user, not root's either
    )


# --- the dry run's account row ------------------------------------------------------------


def test_the_dry_run_says_what_would_change_for_an_existing_account(spies: Spies) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert result.exit_code == 0, result.output
    table = _table(result.output)
    assert list(table) == list(rn.ITEMS)
    assert table["account"] == "ready (runner, nothing to change)"
    assert spies.trusted_groups == [{"runner", "docker"}]  # read for the account that exists
    result = cli.invoke(app, ["runner", "--dry-run", "--ram", "8G"])
    assert _table(result.output)["account"] == "would install (change runner: ram 14G -> 8G)"
    spies.existing.add("alice")
    spies.ex.scripts["id"] = Result(0, stdout="alice\n")
    result = cli.invoke(app, ["runner", "--dry-run", "--name", "alice", "--adopt"])
    assert _table(result.output)["account"] == (
        "would install (take over the existing account alice: ssh keys: its "
        "authorized_keys is replaced (0 keys))"
    )
    assert spies.save == [] and spies.apply == []
    reads = (["id"], ["sudo", "cat"], ["sudo", "find"])  # groups, uid, sudoers files
    assert all(c[:1] in reads or c[:2] in reads for c in spies.ex.calls)


def test_a_run_that_applies_stands_in_a_directory_only_root_can_write(spies: Spies) -> None:
    """From source or from the staged copy too: no command root starts, and no child
    of one, inherits the caller's directory."""
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert spies.chdir == [Path("/")]
    spies.chdir.clear()
    for flag in ("--dry-run", "--no-apply"):  # nothing is started that could inherit it
        assert cli.invoke(app, ["runner", "--ssh-key", KEY, flag]).exit_code == 0
    assert spies.chdir == []


ENDS = "this ends its sessions and jobs"
KEY2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOfTheOwners noura@desk"


def test_the_dry_run_says_when_a_flagless_run_takes_the_docker_group_away(
    spies: Spies,
) -> None:
    """Stored `containers = "none"`, put in the docker group by hand: the real run takes
    it out, which locks the account and ends everything it runs. Never "nothing to
    change"."""
    _seed(spies, _runner(containers="none"))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert _table(result.output)["account"] == (
        f"would install (change runner: leaves the docker group; {ENDS})"
    )
    assert spies.save == [] and spies.apply == []
    assert spies.group_calls() == [  # only read
        ["id", "-nG", "runner"], ["id", "-u", "runner"]
    ]


def test_the_dry_run_says_a_replaced_key_list_and_changed_sudo_commands(spies: Spies) -> None:
    _seed(spies, _runner(privilege="allowlist", sudo_commands=("/usr/bin/a", "/usr/bin/b")))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    spies.ex.scripts["cat"] = Result(  # the drop-in the first run wrote
        0, stdout="#1005 ALL=(ALL) NOPASSWD: /usr/bin/a, /usr/bin/b\n"
    )
    result = cli.invoke(
        app, ["runner", "--dry-run", "--ssh-key", KEY2, "--sudo-cmd", "/usr/bin/a"]
    )
    assert result.exit_code == 0, result.output
    assert _table(result.output)["account"] == (
        "would install (change runner: ssh keys: the list is replaced (1 -> 1), "
        "sudo rules change: loses sudo without a password for /usr/bin/b; "
        f"{ENDS})"
    )
    # A command that is only added ends nothing; the same key typed again changes nothing.
    result = cli.invoke(
        app, ["runner", "--dry-run", "--ssh-key", KEY, "--sudo-cmd", "/usr/bin/a",
              "--sudo-cmd", "/usr/bin/b", "--sudo-cmd", "/usr/bin/c"],
    )
    assert _table(result.output)["account"] == (
        "would install (change runner: sudo rules change: gains sudo without a "
        "password for /usr/bin/c)"
    )


def test_the_dry_run_says_an_admin_group_given_by_hand_and_a_pending_kill(spies: Spies) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker wheel\n")
    reconcile.kill_marker("runner").touch()
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == (
        f"would install (change runner: leaves the wheel group; {ENDS}, an earlier run "
        f"could not end its processes; {ENDS})"
    )


def test_the_dry_run_of_a_take_over_says_what_the_account_loses(spies: Spies) -> None:
    spies.existing.add("alice")
    spies.ex.scripts["id"] = Result(0, stdout="alice docker sudo\n")
    result = cli.invoke(
        app, ["runner", "--dry-run", "--name", "alice", "--adopt", "--containers", "none"]
    )
    assert _table(result.output)["account"] == (
        "would install (take over the existing account alice: ssh keys: its "
        f"authorized_keys is replaced (0 keys), leaves the sudo group; {ENDS}, leaves "
        f"the docker group; {ENDS})"
    )


def test_the_real_run_says_the_same_line_before_the_account_is_applied(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(spies, _runner(containers="none"))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    from devboost.core import log

    warn = log.warn

    def heard(msg: str) -> None:
        spies.order.append(msg)
        warn(msg)

    monkeypatch.setattr(log, "warn", heard)
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    line = f"runner: runner changes: leaves the docker group; {ENDS}"
    assert spies.order.count(line) == 1
    assert spies.order.index(line) < spies.order.index("apply")
    assert spies.apply_kw[0]["drop_groups"] == ("docker",)


def test_groups_that_cannot_be_read_stop_the_run_before_anything_is_changed(
    spies: Spies,
) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(1)
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 1 and "Nothing was changed" in result.output
    assert spies.save == [] and spies.apply == []


def test_a_linked_settings_file_is_followed_only_through_roots_own_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Config management links /etc/docker/daemon.json to its own copy: read when the
    link, its directory and the target's directory are root's alone, as the data root."""
    me = os.getuid()
    real = tmp_path / "managed" / "daemon.json"
    real.parent.mkdir()
    real.write_text('{"data-root": "/srv/docker"}')
    link = tmp_path / "daemon.json"
    link.symlink_to("managed/daemon.json")  # relative, as such tools write them
    asked: list[str] = []
    monkeypatch.setattr("devboost.accounts.isolated.chain_problem", lambda path: asked.append(path))
    assert rn.docker_root(str(link), owner=me) == ("/srv/docker", "")
    assert asked == [str(tmp_path), str(real.parent)]
    # The target's directory is somebody else's to change: not followed, and said.
    monkeypatch.setattr(
        "devboost.accounts.isolated.chain_problem",
        lambda path: f"{path} is writable by others than root" if "managed" in path else None,
    )
    where, note = rn.docker_root(str(link), owner=me)
    assert where == rn.DOCKER_ROOT
    assert "it is a link" in note and "is writable by others than root" in note
    # A link that is not root's own.
    monkeypatch.setattr("devboost.accounts.isolated.chain_problem", lambda path: None)
    assert "it is a link that does not belong to root" in rn.docker_root(
        str(link), owner=me + 1
    )[1]
    loop = tmp_path / "loop.json"
    loop.symlink_to("loop.json")
    assert "too many links" in rn.docker_root(str(loop), owner=me)[1]


def test_a_link_through_dot_dot_is_resolved_as_the_kernel_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`alias/../x` is not `x` when alias is a link: `..` is the parent of where the
    link leads. Collapsing it in the string would read another file."""
    (tmp_path / "other" / "sub").mkdir(parents=True)
    (tmp_path / "alias").symlink_to("other/sub")
    (tmp_path / "managed.json").write_text('{"data-root": "/srv/wrong"}')
    (tmp_path / "other" / "managed.json").write_text('{"data-root": "/srv/right"}')
    link = tmp_path / "daemon.json"
    link.symlink_to("alias/../managed.json")
    asked: list[str] = []
    monkeypatch.setattr("devboost.accounts.isolated.chain_problem", lambda path: asked.append(path))
    assert rn.docker_root(str(link), owner=os.getuid()) == ("/srv/right", "")
    # Every directory the walk goes through is checked, the linked one included.
    assert f"{os.path.realpath(tmp_path)}/alias/.." in asked
    monkeypatch.setattr(
        "devboost.accounts.isolated.chain_problem",
        lambda path: "alias does not belong to root" if path.endswith("/..") else None,
    )
    where, note = rn.docker_root(str(link), owner=os.getuid())
    assert where == rn.DOCKER_ROOT and "alias does not belong to root" in note


def test_a_machine_without_a_docker_group_says_so_and_adds_nobody(spies: Spies) -> None:
    """Docker from a snap has no docker group: `usermod -aG docker` would only fail."""
    spies.ex.scripts["getent"] = Result(2)
    result = cli.invoke(app, ["runner", "--ssh-key", KEY])
    assert result.exit_code == 0, result.output
    row = _table(result.output)["account"]
    assert "this machine has no docker group" in row and "cannot use Docker" in row
    assert "Run this command again" not in row
    assert not [c for c in spies.ex.calls if "usermod" in c or "groupadd" in c]


# --- the account preview is read from the machine, not from the stored row -----------------

DROPIN = ["sudo", "cat", "/etc/sudoers.d/devboost-runner"]


def _dropin(spies: Spies, text: str) -> None:
    spies.ex.scripts["cat"] = Result(0, stdout=text)


def test_sudo_rules_on_the_machine_that_the_stored_row_does_not_have_are_announced(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved with --no-apply, edited by hand, or left by an interrupted run: the row
    says `none` before and after, the drop-in on disk still grants sudo. The real run
    removes it, locks the account and ends its jobs; the dry run must say so."""
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    _dropin(spies, "#1005 ALL=(ALL) NOPASSWD: ALL\n")
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert result.exit_code == 0, result.output
    line = f"sudo rules change: loses sudo without a password for ALL; {ENDS}"
    assert _table(result.output)["account"] == f"would install (change runner: {line})"
    assert DROPIN in spies.ex.calls and spies.save == [] and spies.apply == []
    from devboost.core import log

    monkeypatch.setattr(log, "warn", spies.order.append)
    assert cli.invoke(app, ["runner"]).exit_code == 0
    said = f"runner: runner changes: {line}"
    assert spies.order.index(said) < spies.order.index("apply")


def test_a_flagless_run_does_not_put_back_an_admin_group_the_owner_removed(
    spies: Spies,
) -> None:
    """Stored `full`, taken out of wheel by hand: a run without --privilege keeps the
    narrower state and names the flag; only the typed flag widens."""
    _seed(spies, _runner(privilege="full"))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    note = (
        "privilege full is stored for it, but it is not in the wheel group: left out "
        "(pass --privilege full to put it back)"
    )
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == f"ready (runner, nothing to change; {note})"
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0 and note in result.output
    assert spies.apply_kw[-1]["widen"] is False
    result = cli.invoke(app, ["runner", "--dry-run", "--privilege", "full"])
    assert _table(result.output)["account"] == (
        "would install (change runner: joins the wheel group)"
    )
    assert cli.invoke(app, ["runner", "--privilege", "full"]).exit_code == 0
    assert spies.apply_kw[-1]["widen"] is True


def test_a_flagless_run_does_not_write_back_a_drop_in_the_owner_deleted(spies: Spies) -> None:
    _seed(spies, _runner(privilege="allowlist", sudo_commands=("/usr/bin/a", "/usr/bin/b")))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    _dropin(spies, "#1005 ALL=(ALL) NOPASSWD: /usr/bin/a\n")
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == (
        "ready (runner, nothing to change; sudo without a password for /usr/bin/b is "
        "stored for it, but not in its sudoers drop-in: left out (pass --sudo-cmd "
        "/usr/bin/a --sudo-cmd /usr/bin/b to put it back))"
    )
    _seed(spies, _runner(privilege="nopasswd"))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker wheel\n")
    _dropin(spies, "")
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == (
        "ready (runner, nothing to change; privilege nopasswd is stored for it, but its "
        "sudoers drop-in is gone: left as it is (pass --privilege nopasswd to put it back))"
    )
    result = cli.invoke(app, ["runner", "--dry-run", "--privilege", "nopasswd"])
    assert _table(result.output)["account"] == (
        "would install (change runner: sudo rules change: gains sudo without a password "
        "for ALL)"
    )


def test_a_dry_run_without_root_says_the_sudo_rules_were_not_read(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    monkeypatch.setattr("os.geteuid", lambda: 1000)
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert _table(result.output)["account"] == (
        "ready (runner; sudo rules could not be read without root)"
    )
    assert not [c for c in spies.ex.calls if c[0] == "sudo"]  # never asks for a password


def test_the_dry_run_of_a_take_over_says_the_key_list_is_replaced(spies: Spies) -> None:
    spies.existing.add("alice")
    spies.ex.scripts["id"] = Result(0, stdout="alice\n")
    result = cli.invoke(
        app, ["runner", "--dry-run", "--name", "alice", "--adopt", "--ssh-key", KEY]
    )
    assert _table(result.output)["account"] == (
        "would install (take over the existing account alice: ssh keys: its "
        "authorized_keys is replaced (1 key))"
    )


def test_what_a_disabled_account_loses_is_announced_too(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply_user tightens a disabled account as well: the groups go."""
    _seed(spies, replace(_runner(containers="none"), enabled=False))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker wheel\n")
    lost = f"leaves the wheel group; {ENDS}, leaves the docker group; {ENDS}"
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == (
        f"still needed: runner is disabled and stays disabled; {lost}"
    )
    from devboost.core import log

    monkeypatch.setattr(log, "warn", spies.order.append)
    assert cli.invoke(app, ["runner"]).exit_code == 0
    said = f"runner: runner changes: {lost}"
    assert spies.order.index(said) < spies.order.index("apply")


def test_no_apply_says_that_sudo_flags_must_be_typed_again_for_an_account_that_exists(
    spies: Spies,
) -> None:
    _seed(spies, _runner())
    result = cli.invoke(app, ["runner", "--no-apply", "--privilege", "full"])
    assert result.exit_code == 0 and spies.stored().privilege == "full"
    assert "type the sudo flags again on that run" in result.output
    assert "type the sudo flags" not in cli.invoke(app, ["runner", "--no-apply"]).output


def test_no_apply_still_says_what_the_saved_row_changes(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of the machine is read for it: the key list and the commands of the row."""
    from devboost.core import log

    said: list[str] = []
    monkeypatch.setattr(log, "info", said.append)
    _seed(spies, _runner(privilege="allowlist", sudo_commands=("/usr/bin/a",)))
    result = cli.invoke(
        app, ["runner", "--no-apply", "--ssh-key", KEY2, "--sudo-cmd", "/usr/bin/b"]
    )
    assert result.exit_code == 0, result.output
    assert (
        "runner: runner changes: ssh keys: the list is replaced (1 -> 1), "
        "sudo commands /usr/bin/a -> /usr/bin/b"
    ) in said
    assert spies.ex.calls == []


# --- a drop-in that is not dev-boost's own line is never read as a grant ---------------------


def test_a_drop_in_dev_boost_cannot_read_is_left_and_said_by_a_flagless_run(
    spies: Spies,
) -> None:
    _seed(spies, _runner(privilege="nopasswd"))
    spies.ex.scripts["id"] = Result(0, stdout="runner docker wheel\n")
    _dropin(spies, "# #1005 ALL=(ALL) NOPASSWD: ALL\n")  # commented out by its owner
    note = (
        "its sudoers drop-in is not in dev-boost's own format, so what it grants is not "
        "known: left as it is (pass --privilege nopasswd to replace it)"
    )
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == f"ready (runner, nothing to change; {note})"
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0 and note in result.output
    assert spies.apply_kw[-1]["widen"] is False
    result = cli.invoke(app, ["runner", "--dry-run", "--privilege", "nopasswd"])
    assert _table(result.output)["account"] == (
        "would install (change runner: sudo rules change: its drop-in, which is not in "
        f"dev-boost's own format, is replaced; {ENDS}, sudo rules change: gains sudo "
        "without a password for ALL)"
    )


def test_the_dry_run_says_a_stale_drop_in_is_pruned_as_the_real_run_does(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file names a uid that is no longer the account's: the real run removes it
    before the apply, with its own line and no kill. Never "loses ... ends its sessions"."""
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    spies.ex.scripts["find"] = Result(
        0, stdout="/etc/sudoers.d/devboost-runner\n/etc/sudoers.d/devboost-old\n"
    )
    _dropin(spies, "#999 ALL=(ALL) NOPASSWD: ALL\n")
    own = "its sudoers file is removed: the uid in it is no longer its own"
    other = "runner: the sudoers file of old is removed: the uid in it is no longer old's"
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert _table(result.output)["account"] == f"would install (change runner: {own})"
    assert other in result.output and ENDS not in result.output
    assert not [c for c in spies.ex.calls if c[:2] == ["sudo", "rm"]]
    from devboost.core import log

    monkeypatch.setattr(log, "warn", spies.order.append)
    monkeypatch.setattr(log, "info", spies.order.append)
    assert cli.invoke(app, ["runner"]).exit_code == 0
    for line in (f"runner: runner changes: {own}", other):
        assert spies.order.index(line) < spies.order.index("apply")


# --- the docker group is added once; taken out by hand, it stays out -------------------------

LEFT_OUT = (
    "containers root-daemon is stored for it and it has been in the docker group, but it "
    "is not in it now: left out (pass --containers root-daemon to put it back)"
)


def test_a_flagless_run_does_not_put_back_a_docker_group_the_owner_removed(
    spies: Spies,
) -> None:
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    assert cli.invoke(app, ["runner"]).exit_code == 0
    assert spies.stored().docker_group_added is True  # found in it: written down
    spies.ex.scripts["id"] = Result(0, stdout="runner\n")  # its owner took it out
    spies.ex.calls.clear()
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == f"ready (runner, nothing to change; {LEFT_OUT})"
    result = cli.invoke(app, ["runner"])
    assert result.exit_code == 0, result.output
    assert ADD not in spies.ex.calls and LEFT_OUT in result.output
    assert _table(result.output)["account"] == "ready (runner)"
    stored = spies.stored()
    assert (stored.containers, stored.docker_group_added) == ("root-daemon", True)
    result = cli.invoke(app, ["runner", "--dry-run", "--containers", "root-daemon"])
    assert _table(result.output)["account"] == (
        "would install (change runner: joins the docker group once Docker is ready)"
    )
    assert cli.invoke(app, ["runner", "--containers", "root-daemon"]).exit_code == 0
    assert ADD in spies.ex.calls


def test_a_pending_docker_group_add_is_announced_and_written_down_once_done(
    spies: Spies, monkeypatch: pytest.MonkeyPatch
) -> None:
    spies.host["docker"] = Step("docker", "needed", "Docker is installed but not running")
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 0
    assert ADD not in spies.ex.calls and spies.stored().docker_group_added is False
    spies.host["docker"] = Step("docker", "ready", "docker.service is active")
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == (
        "would install (change runner: joins the docker group once Docker is ready)"
    )
    from devboost.core import log

    monkeypatch.setattr(log, "info", spies.order.append)
    spies.order.clear()
    assert cli.invoke(app, ["runner"]).exit_code == 0
    said = "runner: runner changes: joins the docker group once Docker is ready"
    assert spies.order.index(said) < spies.order.index("apply") < spies.order.index(ADD)
    assert spies.stored().docker_group_added is True


def test_a_docker_group_add_that_failed_is_not_written_down_as_done(spies: Spies) -> None:
    spies.ex.scripts["usermod"] = Result(6, stderr="group 'docker' does not exist")
    assert cli.invoke(app, ["runner", "--ssh-key", KEY]).exit_code == 1
    assert spies.stored().docker_group_added is False
    del spies.ex.scripts["usermod"]
    assert cli.invoke(app, ["runner"]).exit_code == 0  # so a plain re-run finishes it
    assert ADD in spies.ex.calls and spies.stored().docker_group_added is True


def test_containers_none_forgets_that_the_docker_group_was_added(spies: Spies) -> None:
    _seed(spies, replace(_runner(), docker_group_added=True))
    assert cli.invoke(app, ["runner", "--containers", "none"]).exit_code == 0
    stored = spies.stored()
    assert (stored.containers, stored.docker_group_added) == ("none", False)


@pytest.mark.parametrize(
    ("record", "more"),
    [
        ("kept - -\n", ""),
        (
            "kept L 20000\n",
            "; its owner's own lock from before the disable is kept: it stays locked; "
            "`devboost accounts enable runner` opens it",
        ),
        # A record that says nothing is never read as "it was open".
        (
            "",
            "; its owner's own lock from before the disable is kept: it stays locked; "
            "`devboost accounts enable runner` opens it",
        ),
    ],
)
def test_the_dry_run_says_what_opening_the_lock_of_a_disable_does(
    spies: Spies, monkeypatch: pytest.MonkeyPatch, record: str, more: str
) -> None:
    """`accounts disable`, then `enabled = true` typed into users.toml: the apply opens
    the lock the disable took, which ends what the account runs, and keeps a lock its
    owner took before the disable. All of that is said first, as a warning."""
    _seed(spies, _runner())
    spies.ex.scripts["id"] = Result(0, stdout="runner docker\n")
    spies.ex.scripts["getent"] = Result(0, stdout="runner:!$6$salt$hash:19900:0:99999:7::1:\n")
    note = reconcile.disabled_note("runner")
    note.touch()
    spies.files[str(note)] = record
    line = (
        "it was disabled by dev-boost and its row says enabled: the lock dev-boost's "
        f"disable took is opened; {ENDS}{more}"
    )
    result = cli.invoke(app, ["runner", "--dry-run"])
    assert _table(result.output)["account"] == f"would install (change runner: {line})"
    from devboost.core import log

    monkeypatch.setattr(log, "warn", spies.order.append)
    assert cli.invoke(app, ["runner"]).exit_code == 0
    said = f"runner: runner changes: {line}"
    assert spies.order.index(said) < spies.order.index("apply")


@pytest.mark.parametrize("flags", [["--dry-run"], []])
def test_a_lock_state_that_cannot_be_read_stops_a_run_that_would_open_a_disables_lock(
    spies: Spies, flags: list[str]
) -> None:
    """What the owner locked cannot be told from the record alone: nothing is changed."""
    _seed(spies, _runner())
    spies.ex.scripts["getent"] = Result(2)
    note = reconcile.disabled_note("runner")
    note.touch()
    spies.files[str(note)] = "kept - -\n"
    result = cli.invoke(app, ["runner", *flags])
    assert result.exit_code == 1 and "could not read the account's lock state" in result.output
    assert not spies.apply and not spies.save


def test_a_disabled_row_is_still_applied_when_its_lock_state_cannot_be_read(
    spies: Spies,
) -> None:
    """Its record stays while it is disabled, and nothing of it is opened: the apply,
    which locks the account all the same, is not held up by a read it has no use for."""
    _seed(spies, replace(_runner(), enabled=False))
    spies.ex.scripts["getent"] = Result(2)
    reconcile.disabled_note("runner").touch()
    cli.invoke(app, ["runner"])
    assert [user.enabled for user in spies.apply] == [False]
