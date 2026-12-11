from __future__ import annotations

import json
from pathlib import Path

import pytest

from devboost.core.errors import SecretsError
from devboost.core.osinfo import OsInfo
from devboost.exec.executor import FakeExecutor, Result
from devboost.exec.primitives import age
from devboost.model import Ctx

FEDORA = OsInfo("fedora", "fedora", "x86_64")
_BUNDLE_JSON = json.dumps({"GIT_USER": "u", "GIT_EMAIL": "e@x", "GITHUB_PAT": "ghp_x"})


def _ctx(stdout: str = _BUNDLE_JSON, code: int = 0) -> tuple[Ctx, FakeExecutor]:
    ex = FakeExecutor(scripts={"age": Result(code, stdout=stdout)})
    return Ctx(os=FEDORA, ex=ex), ex


def _bundle(tmp_path: Path) -> Path:
    b = tmp_path / "secrets.age"
    b.write_text("ciphertext", encoding="utf-8")
    return b


def test_age_decrypt_returns_dict(tmp_path: Path) -> None:
    ctx, _ = _ctx()
    data = age.decrypt(ctx, _bundle(tmp_path), tmp_path / "key")
    assert data["GIT_EMAIL"] == "e@x"


def test_age_decrypt_missing_bundle_raises(tmp_path: Path) -> None:
    ctx, _ = _ctx()
    with pytest.raises(SecretsError):
        age.decrypt(ctx, tmp_path / "nope.age", tmp_path / "key")


def test_age_decrypt_bad_cipher_raises(tmp_path: Path) -> None:
    ctx, _ = _ctx(code=1)
    with pytest.raises(SecretsError):
        age.decrypt(ctx, _bundle(tmp_path), tmp_path / "key")


def test_age_doctor_states(tmp_path: Path) -> None:
    ok_ctx, _ = _ctx()
    assert age.doctor_state(ok_ctx, _bundle(tmp_path), tmp_path / "key") == "ok"
    assert age.doctor_state(ok_ctx, tmp_path / "nope.age", tmp_path / "key") == "missing"
    bad_ctx, _ = _ctx(code=1)
    assert age.doctor_state(bad_ctx, _bundle(tmp_path), tmp_path / "key") == "cannot-decrypt"
    incomplete_ctx, _ = _ctx(stdout=json.dumps({"GIT_USER": "u"}))
    assert age.doctor_state(incomplete_ctx, _bundle(tmp_path), tmp_path / "key") == "incomplete"
