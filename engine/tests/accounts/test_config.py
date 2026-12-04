from __future__ import annotations

from pathlib import Path

import pytest

from devboost.accounts.config import (
    AccountsError,
    ManagedUser,
    dump_users_toml,
    load_users,
    teardown_user,
    users_path,
)


def test_users_path_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DEVBOOST_USERS_PATH", str(tmp_path / "u.toml"))
    assert users_path() == tmp_path / "u.toml"


def test_users_path_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEVBOOST_USERS_PATH", raising=False)
    assert users_path() == Path("/etc/devboost/users.toml")


def test_load_users_parses_and_defaults(tmp_path: Path) -> None:
    p = tmp_path / "u.toml"
    p.write_text(
        '[users.dev]\nram = "4G"\ncpu = "50%"\ntasks = 200\nprivilege = "nopasswd"\n',
        encoding="utf-8",
    )
    users = load_users(p)
    assert set(users) == {"dev"}
    dev = users["dev"]
    assert dev == ManagedUser(
        name="dev", enabled=True, shell="/bin/bash", lock_shell=False, linger=False,
        privilege="nopasswd", sudo_commands=(), ram="4G", cpu="50%", tasks=200,
        disk=None, ssh_authorized_keys=(), bootstrap_profiles=(),
    )


def test_load_users_missing_file_is_empty(tmp_path: Path) -> None:
    assert load_users(tmp_path / "nope.toml") == {}


def test_a_bad_cpu_is_reported_for_its_own_entry(tmp_path: Path) -> None:
    p = tmp_path / "u.toml"
    p.write_text('[users.dev]\ncpu = "fast"\n[users.ops]\nram = "2G"\n', encoding="utf-8")
    users = load_users(p)
    assert list(users) == ["ops"]
    assert "cpu" in users.invalid["dev"][1] and "fast" in users.invalid["dev"][1]


def test_a_relative_sudo_command_is_reported_for_its_own_entry(tmp_path: Path) -> None:
    p = tmp_path / "u.toml"
    p.write_text('[users.dev]\nprivilege = "allowlist"\nsudo_commands = ["systemctl restart x"]\n',
                 encoding="utf-8")
    users = load_users(p)
    assert users == {} and "absolute" in users.invalid["dev"][1]


def test_dump_then_load_roundtrips(tmp_path: Path) -> None:
    u = ManagedUser(
        name="dev", enabled=False, shell="/bin/bash", lock_shell=True, linger=True,
        privilege="allowlist", sudo_commands=("/usr/bin/systemctl restart x",),
        ram="2G", cpu="25%", tasks=100, disk="10G",
        ssh_authorized_keys=("ssh-ed25519 AAAA",), bootstrap_profiles=("terminal",),
    )
    p = tmp_path / "u.toml"
    p.write_text(dump_users_toml({"dev": u}), encoding="utf-8")
    assert load_users(p) == {"dev": u}


def _named(name: str) -> ManagedUser:
    return ManagedUser(
        name=name, enabled=True, shell="/bin/bash", lock_shell=False, linger=False,
        privilege="none", sudo_commands=(), ram=None, cpu=None, tasks=None, disk=None,
        ssh_authorized_keys=(), bootstrap_profiles=(),
    )


@pytest.mark.parametrize(
    "name",
    [
        "dev", "_svc", "runner-b1", "a", "x" * 32,
        # what useradd(8) accepts beyond the old lower-case rule
        "john.doe", "Admin", "0day", "x" * 33, "x" * 256, "A1_b-c.d",
    ],
)
def test_a_name_useradd_can_create_is_accepted(name: str) -> None:
    assert _named(name).name == name


@pytest.mark.parametrize(
    "name",
    [
        "#0",  # `sudo -u '#0'` is uid 0
        "#1000", "-u", "--help", "a b", "a;id", "a/b", "dev\n", "", "x" * 257,
        "root:root", "$(id)", "ALL", "%wheel", "+net", "~dev", "a\tb", "a\x1b[31m", "dev$",
        "1000",  # read as a uid by id, getent and pkill
        ".", "..", "a,b", "a\\b", "a'b", 'a"b', "a*", "a=b",
    ],
)
def test_a_name_unsafe_for_sudo_or_sudoers_is_refused(name: str) -> None:
    # The name becomes `sudo --user=<name>`, an argument of root's tools and a file
    # name: it is checked once, where every ManagedUser is built.
    with pytest.raises(AccountsError, match="user name"):
        _named(name)


_MIXED = (
    '[users.dev]\nram = "4G"\n'
    '[users."#0"]\nram = "1G"\n'
    '[users."john.doe"]\ncpu = "50%"\n'
    '[users.Admin]\n'
)


def test_one_bad_name_does_not_hide_the_other_users(tmp_path: Path) -> None:
    p = tmp_path / "u.toml"
    p.write_text(_MIXED, encoding="utf-8")
    users = load_users(p)
    assert sorted(users) == ["Admin", "dev", "john.doe"]
    assert list(users.invalid) == ["#0"]
    raw, why = users.invalid["#0"]
    assert raw == {"ram": "1G"} and "user name" in why and "#0" in why


def test_saving_keeps_an_entry_that_could_not_be_read(tmp_path: Path) -> None:
    # load, change, save is what every command does: the bad row must survive it.
    p = tmp_path / "u.toml"
    p.write_text(_MIXED, encoding="utf-8")
    users = load_users(p)
    del users["dev"]
    p.write_text(dump_users_toml(users), encoding="utf-8")
    again = load_users(p)
    assert sorted(again) == ["Admin", "john.doe"]
    assert again.invalid["#0"][0] == {"ram": "1G"}


def test_teardown_of_an_unreadable_row_goes_by_its_name_when_the_name_is_usable() -> None:
    stale = teardown_user("dev", {"cpu": "fast", "disk": "10G"})
    assert stale is not None and stale.name == "dev" and stale.disk == "10G"
    assert teardown_user("dev", {"disk": 7}) is not None  # an unreadable disk is dropped
    assert teardown_user("#0", {"ram": "1G"}) is None
    assert teardown_user("-u", "not a table") is None
