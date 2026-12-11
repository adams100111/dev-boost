"""github primitive — GitHub REST via stdlib HTTP (not a bundled library, not the gh CLI).

The HTTP transport is injectable so tests are hermetic (no network).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import NamedTuple

from devboost.core.errors import GithubError

API = "https://api.github.com"


class HttpResponse(NamedTuple):
    status: int
    body: str


# (method, url, headers, body) -> HttpResponse
HttpFn = Callable[[str, str, Mapping[str, str], bytes | None], HttpResponse]


def _urllib_http(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None
) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(req) as resp:  # noqa: S310 — fixed api.github.com host
            return HttpResponse(resp.status, resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return HttpResponse(exc.code, exc.read().decode("utf-8"))


#: The default transport, public so callers can name it as a default (tests inject a fake).
urllib_http: HttpFn = _urllib_http


class KeyInUse(GithubError):
    """GitHub refused the key: its body is already registered (to another account, since
    our own account's keys are checked first). A key body can be on only one account."""


@dataclass(frozen=True)
class RegisteredKey:
    id: int
    title: str
    key: str  # "<type> <base64>", no comment
    created_at: str


def key_body(pubkey: str) -> str:
    """The comparable part of a public key: its first two fields, without the comment.
    GitHub stores and returns keys this way, while a `.pub` file carries a comment."""
    return " ".join(pubkey.split()[:2])


#: GitHub's page size cap; `HttpFn` exposes no headers, so a short page ends the listing.
_PER_PAGE = 100
#: shortcut: stops after 10 000 keys, far beyond any real account.
_MAX_PAGES = 100


def _headers(pat: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def host_keys(http: HttpFn = _urllib_http) -> list[str]:
    """GitHub's own SSH host keys, from its published metadata.

    `api.github.com/meta` is fetched over TLS, so the keys are authenticated by GitHub's
    certificate. That is the difference from `ssh-keyscan github.com`, which asks the
    server it is trying to authenticate and trusts whatever answers — fine interactively,
    where a human compares the fingerprint, useless unattended.

    Returns [] on any failure: seeding known_hosts is best-effort, never a failed install.
    """
    res = http("GET", "https://api.github.com/meta", {"Accept": "application/vnd.github+json"},
               None)
    if res.status != 200:
        return []
    try:
        keys = json.loads(res.body).get("ssh_keys", [])
    except json.JSONDecodeError:
        return []
    return [k for k in keys if isinstance(k, str) and k.strip()]


def list_ssh_keys(
    pat: str, *, api: str = API, http: HttpFn = _urllib_http
) -> list[RegisteredKey]:
    """Every SSH key on the token's account (`GET /user/keys`, all pages).

    Raises GithubError on a non-2xx answer (e.g. a token without the key permission).
    """
    keys: list[RegisteredKey] = []
    for page in range(1, _MAX_PAGES + 1):
        resp = http("GET", f"{api}/user/keys?per_page={_PER_PAGE}&page={page}",
                    _headers(pat), None)
        if not (200 <= resp.status < 300):
            raise GithubError(f"GET /user/keys failed (HTTP {resp.status})")
        try:
            batch = json.loads(resp.body or "[]")
        except json.JSONDecodeError as exc:
            raise GithubError("GET /user/keys returned invalid JSON") from exc
        if not isinstance(batch, list):
            raise GithubError("GET /user/keys did not return a list")
        keys += [
            RegisteredKey(int(k.get("id", 0)), str(k.get("title", "")),
                          key_body(str(k.get("key", ""))), str(k.get("created_at", "")))
            for k in batch
        ]
        if len(batch) < _PER_PAGE:
            break
    return keys


def add_ssh_key(
    pat: str, pubkey: str, title: str, *, api: str = API, http: HttpFn = _urllib_http
) -> None:
    """`POST /user/keys` without any listing first.

    Raises KeyInUse when GitHub answers 422 "key is already in use", GithubError otherwise.
    """
    payload = json.dumps({"title": title, "key": key_body(pubkey)}).encode("utf-8")
    headers = {**_headers(pat), "Content-Type": "application/json"}
    resp = http("POST", f"{api}/user/keys", headers, payload)
    if 200 <= resp.status < 300:
        return
    if resp.status == 422 and "key is already in use" in resp.body:
        raise KeyInUse("POST /user/keys: key is already in use")
    raise GithubError(f"POST /user/keys failed (HTTP {resp.status})")


def upload_ssh_key(
    pat: str,
    pubkey_body: str,
    title: str,
    *,
    api: str = API,
    http: HttpFn = _urllib_http,
) -> bool:
    """Register a user SSH key. Idempotent: returns True if title/key already exist.

    Returns True on success or already-registered; raises KeyInUse when the key is on
    another account, GithubError on any other API failure.
    """
    body = key_body(pubkey_body)
    for k in list_ssh_keys(pat, api=api, http=http):
        if k.title == title or k.key == body:
            return True
    add_ssh_key(pat, body, title, api=api, http=http)
    return True


def add_deploy_key(
    pat: str,
    owner: str,
    repo: str,
    pubkey_body: str,
    title: str,
    *,
    read_only: bool = False,
    api: str = API,
    http: HttpFn = _urllib_http,
) -> bool:
    """Register a repo deploy key. Idempotent by title/key; raises GithubError on failure."""
    key_body = pubkey_body.strip()
    path = f"{api}/repos/{owner}/{repo}/keys"
    resp = http("GET", path, _headers(pat), None)
    if not (200 <= resp.status < 300):
        raise GithubError(f"GET deploy keys failed (HTTP {resp.status})")
    for k in json.loads(resp.body or "[]"):
        if k.get("title") == title or k.get("key") == key_body:
            return True
    payload = json.dumps({"title": title, "key": key_body, "read_only": read_only}).encode("utf-8")
    headers = {**_headers(pat), "Content-Type": "application/json"}
    resp = http("POST", path, headers, payload)
    if not (200 <= resp.status < 300):
        raise GithubError(f"POST deploy key failed (HTTP {resp.status})")
    return True
