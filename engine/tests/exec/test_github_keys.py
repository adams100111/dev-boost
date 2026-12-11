"""GitHub user SSH keys: listing them, and telling "already in use" from other failures."""

from __future__ import annotations

import json
from collections.abc import Mapping

import pytest

from devboost.core.errors import GithubError
from devboost.exec.primitives import github
from devboost.exec.primitives.github import HttpResponse, KeyInUse, RegisteredKey


class Http:
    """Answers GET and POST with fixed responses; records (method, url, body)."""

    def __init__(self, get: HttpResponse, post: HttpResponse | None = None) -> None:
        self.get = get
        self.post = post or HttpResponse(201, "{}")
        self.calls: list[tuple[str, str, bytes | None]] = []

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> HttpResponse:
        self.calls.append((method, url, body))
        return self.get if method == "GET" else self.post


_TWO = json.dumps([
    {"id": 1, "title": "hp-ubts-key", "key": "ssh-ed25519 AAAA1",
     "created_at": "2026-12-11T09:00:00Z"},
    {"id": 2, "title": "laptop", "key": "ssh-rsa BBBB2 me@laptop",
     "created_at": "2025-01-02T03:04:05Z"},
])


def test_list_ssh_keys_reads_title_body_and_date() -> None:
    http = Http(HttpResponse(200, _TWO))
    keys = github.list_ssh_keys("pat", http=http)
    assert keys == [
        RegisteredKey(1, "hp-ubts-key", "ssh-ed25519 AAAA1", "2026-12-11T09:00:00Z"),
        RegisteredKey(2, "laptop", "ssh-rsa BBBB2", "2025-01-02T03:04:05Z"),
    ]
    assert http.calls[0][1].startswith(f"{github.API}/user/keys")


def test_list_ssh_keys_follows_full_pages() -> None:
    page = [{"id": i, "title": f"k{i}", "key": f"ssh-ed25519 K{i}", "created_at": ""}
            for i in range(100)]
    answers = [HttpResponse(200, json.dumps(page)), HttpResponse(200, _TWO)]
    urls: list[str] = []

    def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None
             ) -> HttpResponse:
        urls.append(url)
        return answers.pop(0)

    keys = github.list_ssh_keys("pat", http=http)
    assert len(keys) == 102
    assert "page=2" in urls[1]


def test_list_ssh_keys_raises_on_403() -> None:
    with pytest.raises(GithubError) as exc:
        github.list_ssh_keys("pat", http=Http(HttpResponse(403, '{"message":"forbidden"}')))
    assert not isinstance(exc.value, KeyInUse)


def test_list_ssh_keys_rejects_non_list_json() -> None:
    with pytest.raises(GithubError):
        github.list_ssh_keys("pat", http=Http(HttpResponse(200, '{"message":"odd"}')))


def test_upload_in_use_raises_key_in_use() -> None:
    body = json.dumps({"message": "Validation Failed", "errors": [
        {"resource": "PublicKey", "code": "custom", "field": "key",
         "message": "key is already in use"}]})
    http = Http(HttpResponse(200, "[]"), HttpResponse(422, body))
    with pytest.raises(KeyInUse):
        github.upload_ssh_key("pat", "ssh-ed25519 AAAA devboost:host", "devboost:host", http=http)


def test_upload_other_422_is_plain_error() -> None:
    body = json.dumps({"message": "Validation Failed", "errors": [
        {"field": "key", "message": "key is invalid. You must supply a key in OpenSSH format"}]})
    http = Http(HttpResponse(200, "[]"), HttpResponse(422, body))
    with pytest.raises(GithubError) as exc:
        github.upload_ssh_key("pat", "ssh-ed25519 AAAA devboost:host", "devboost:host", http=http)
    assert not isinstance(exc.value, KeyInUse)


def test_upload_matches_body_without_its_comment() -> None:
    http = Http(HttpResponse(200, _TWO))
    assert github.upload_ssh_key("pat", "ssh-ed25519 AAAA1 devboost:host\n", "devboost:host",
                                 http=http) is True
    assert all(method == "GET" for method, _, _ in http.calls)
