"""`devboost github`: one command for this machine's GitHub access (spec 4).

``devboost github`` sets up or repairs gh's login, the machine key, its registration and
the agent, then prints the summary; ``status`` prints the same summary and changes nothing;
``unlock`` adds the key to the machine's agent. Exit 1 only when a row is ✗ (D6).
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import typer

from devboost.core import log, osinfo
from devboost.core.errors import GithubError, InstallError
from devboost.exec.executor import NoPromptSudoExecutor, RealExecutor
from devboost.exec.primitives import github
from devboost.model import Ctx
from devboost.modules import _credentials as creds_src
from devboost.modules import _github_access as gha
from devboost.modules import _ssh_agent as agent
from devboost.modules import ssh_setup
from devboost.modules._github_access import GhStatus, KeyInfo, Registration, SshProof

app = typer.Typer(
    help="This machine's GitHub access: gh login, SSH key, registration, agent.",
    invoke_without_command=True,
)

Mark = Literal["✓", "✗", "!", "–"]
#: What each step fails with (R6); OSError covers urllib's URLError when offline.
_STEP_ERRORS = (GithubError, InstallError, OSError)
_NEEDS_YOU = "needs you: devboost github"
_REFRESH = "gh auth refresh -s admin:public_key"


@dataclass(frozen=True)
class Row:
    mark: Mark
    name: str
    text: str


def _ctx() -> Ctx:
    if creds_src.is_interactive():
        return Ctx(os=osinfo.detect(), ex=RealExecutor())
    # Unattended: a sudo step (linger) fails fast instead of prompting (ruling C-R18).
    return Ctx(os=osinfo.detect(), ex=NoPromptSudoExecutor(RealExecutor()), no_sudo=True)


def _why(exc: Exception) -> str:
    return log.quoted(str(exc) or type(exc).__name__)


# --- the facts, gathered by setup (acting) or collect (read-only) ------------------------


@dataclass
class _Facts:
    gh: GhStatus | None = None
    #: Set when gh is signed in but not usable (scope), or the login failed.
    gh_text: str = ""
    token_line: str = ""
    key: KeyInfo | None = None
    key_text: str = f"no key (~/.ssh/id_ed25519): {_NEEDS_YOU}"
    key_new: bool = False
    #: None with ``reg_text`` set: not known (no token, a failed call) or not listed.
    reg: Registration | None = None
    reg_text: str = ""
    reg_mark: Mark = "✗"
    proof: SshProof | None = None
    proof_text: str = ""
    agent: agent.AgentState | None = None
    agent_text: str = ""


def _gh_rows_facts(ctx: Ctx, facts: _Facts) -> None:
    """gh's account and where its token is kept (the active account's `gh auth status`)."""
    facts.gh = gha.gh_status(ctx)
    if facts.gh is None:
        return
    res = ctx.ex.run(["gh", "auth", "status", "--hostname", "github.com"])
    block = gha._active_block(res.stdout + "\n" + res.stderr)
    facts.token_line = block[0] if block else ""


def _missing_scope(st: GhStatus) -> bool:
    # No scopes listed (a fine-grained or GH_TOKEN token): let the key listing decide.
    return bool(st.scopes) and not gha.has_key_scope(st)


def _pat(ctx: Ctx, facts: _Facts) -> str | None:
    found, reason = creds_src.from_gh_or_reason(ctx)
    if found is None:
        facts.reg_text = f"cannot ask GitHub: {reason}"
        return None
    return found["GITHUB_PAT"]


def _listed(pat: str, info: KeyInfo, facts: _Facts) -> None:
    """Read-only registration: the account's keys, matched by body; never uploads."""
    pub = info.path.with_name(info.path.name + ".pub")
    if not pub.exists():
        facts.reg_text, facts.reg_mark = f"cannot check: no public key file {pub}", "!"
        return
    body = github.key_body(pub.read_text(encoding="utf-8"))
    try:
        keys = github.list_ssh_keys(pat, http=github.urllib_http)
    except _STEP_ERRORS as exc:
        facts.reg = Registration("unlisted", reason=_why(exc))
        return
    for k in keys:
        if k.key == body:
            facts.reg = Registration("registered", k.title, k.created_at)
            return
    owner = f"{facts.gh.user}'s" if facts.gh else "this account's"
    facts.reg_text = f"not on {owner} keys: {_NEEDS_YOU}"


def _proof(ctx: Ctx, facts: _Facts) -> None:
    try:
        facts.proof = gha.ssh_proof(ctx)
    except _STEP_ERRORS as exc:
        facts.proof_text = f"could not check: {_why(exc)}"


def _agent_state(ctx: Ctx, info: KeyInfo, facts: _Facts) -> None:
    facts.agent = agent.agent_state(ctx, encrypted=info.encrypted, fingerprint=info.fingerprint)


def collect(ctx: Ctx) -> list[Row]:
    """The summary, read-only: no login, no keygen, no upload, no agent set-up."""
    facts = _Facts()
    _gh_rows_facts(ctx, facts)
    if facts.gh is not None and _missing_scope(facts.gh):
        facts.gh_text = _scope_text(facts.gh)
    try:
        facts.key = gha.key_info(ctx)
    except _STEP_ERRORS as exc:
        facts.key_text = _why(exc)
    if facts.key is not None:
        if facts.gh is not None:
            pat = _pat(ctx, facts)
            if pat is not None:
                _listed(pat, facts.key, facts)
        _proof(ctx, facts)
        _agent_state(ctx, facts.key, facts)
    return _rows(facts)


def _scope_text(st: GhStatus) -> str:
    return f"signed in as {st.user}, but the token lacks {gha.KEY_SCOPE}: needs you: {_REFRESH}"


def _setup_gh(ctx: Ctx, facts: _Facts, interactive: bool) -> None:
    _gh_rows_facts(ctx, facts)
    if facts.gh is None:
        if not interactive:
            return
        if not gha.login(ctx, protocol="ssh"):
            facts.gh_text = "not signed in: gh auth login did not complete; run devboost github"
            return
        _gh_rows_facts(ctx, facts)
        if facts.gh is None:
            facts.gh_text = "not signed in after gh auth login; run devboost github"
            return
    if _missing_scope(facts.gh):
        if interactive and gha.refresh_key_scope(ctx):
            _gh_rows_facts(ctx, facts)
        if facts.gh is not None and _missing_scope(facts.gh):
            facts.gh_text = _scope_text(facts.gh)


def _register(ctx: Ctx, info: KeyInfo, facts: _Facts) -> None:
    pat = _pat(ctx, facts)
    if pat is None:
        return
    try:
        facts.reg = gha.registration(ctx, pat, info, http=github.urllib_http)
    except _STEP_ERRORS as exc:
        facts.reg_text = f"could not add the key: {_why(exc)}"


def _setup_agent(ctx: Ctx, info: KeyInfo, facts: _Facts, interactive: bool) -> None:
    try:
        agent.ensure_agent(ctx)
    except _STEP_ERRORS as exc:
        facts.agent_text = f"could not set up the agent: {_why(exc)}"
        return
    _agent_state(ctx, info, facts)
    if facts.agent == "locked" and interactive:
        agent.unlock(ctx, info.path)
        _agent_state(ctx, info, facts)


def setup(ctx: Ctx) -> list[Row]:
    """Set up or repair each step in order, then the summary. Unattended: no prompt, ever."""
    interactive = creds_src.is_interactive()
    facts = _Facts()
    _setup_gh(ctx, facts, interactive)
    try:
        facts.key_new = gha.key_info(ctx) is None
        facts.key = gha.ensure_key(ctx, interactive=interactive)
    except _STEP_ERRORS as exc:
        facts.key_text = _why(exc)
    if facts.key is None:
        return _rows(facts)
    try:
        ssh_setup.seed_github_host_keys(ctx)
    except _STEP_ERRORS as exc:
        log.warn(f"github: could not add GitHub's host keys: {_why(exc)}")
    if facts.gh is not None:
        _register(ctx, facts.key, facts)
    if facts.key.encrypted:
        _setup_agent(ctx, facts.key, facts, interactive)
    else:
        _agent_state(ctx, facts.key, facts)
    _proof(ctx, facts)
    return _rows(facts)


# --- the summary rows ------------------------------------------------------------------


def _gh_row(f: _Facts) -> Row:
    if f.gh_text:
        return Row("✗", "gh", f.gh_text)
    if f.gh is None:
        return Row("✗", "gh", f"not signed in: {_NEEDS_YOU}")
    proto = f" ({f.gh.protocol} protocol)" if f.gh.protocol else ""
    return Row("✓", "gh", f"signed in as {f.gh.user}{proto}")


def _key_row(f: _Facts) -> Row:
    if f.key is None:
        return Row("✗", "key", f.key_text)
    lock = "passphrase" if f.key.encrypted else "no passphrase"
    made = ", made now" if f.key_new else ""
    return Row("✓", "key", f"{f.key.fingerprint} ed25519, {lock}{made}")


def _other_account(f: _Facts) -> bool:
    return bool(f.proof and f.proof.ok and f.gh and f.proof.user != f.gh.user)


def _reg_row(f: _Facts) -> Row:
    reg = f.reg
    if reg is None:
        mark: Mark = "!" if _other_account(f) else f.reg_mark
        if f.gh is None:
            return Row("–", "on GitHub", "not checked (gh is not signed in)")
        return Row(mark, "on GitHub", f.reg_text)
    if reg.state == "registered":
        return Row("✓", "on GitHub",
                   f'already on GitHub as "{reg.title}" (added {reg.created_at[:10]})')
    if reg.state == "added":
        return Row("✓", "on GitHub", f'Added to GitHub as "{reg.title}"')
    if reg.state == "elsewhere":
        return Row("!", "on GitHub", "on another GitHub account (GitHub: key is already in use)")
    hint = f" (token lacks {gha.KEY_SCOPE})" if f.gh and _missing_scope(f.gh) else ""
    return Row("!", "on GitHub", f"could not list keys{hint}: {reg.reason}")


_PROOF_TEXT = {
    "locked": "key locked (not in the agent): run devboost github unlock",
    "denied": "permission denied: the key is not on this account; run devboost github",
    "hostkey": "host key verification failed: check github.com in ~/.ssh/known_hosts",
    "other": "could not reach git@github.com over SSH",
}


def _ssh_row(f: _Facts) -> Row:
    p = f.proof
    if p is None:
        return Row("✗", "SSH", f.proof_text)
    if not p.ok:
        return Row("✗", "SSH", _PROOF_TEXT[p.reason or "other"])
    if f.gh is not None and p.user != f.gh.user:
        return Row("!", "SSH",
                   f"key works over SSH as {p.user}, but gh is signed in as {f.gh.user}")
    return Row("✓", "SSH", f"works (git@github.com as {p.user})")


_AGENT_ROWS: dict[agent.AgentState, tuple[Mark, str]] = {
    "not-needed": ("–", "not needed (key has no passphrase)"),
    "unlocked": ("✓", "key unlocked in the machine's agent"),
    "locked": ("✗", "key locked: needs you: devboost github unlock"),
    "not-set-up": ("✗", f"not set up: {_NEEDS_YOU}"),
}


def _agent_row(f: _Facts) -> Row:
    if f.agent is None:
        return Row("✗", "agent", f.agent_text)
    mark, text = _AGENT_ROWS[f.agent]
    return Row(mark, "agent", text)


def _token_row(line: str) -> Row | None:
    """Where gh keeps its token: the parenthesis of the active account's line."""
    if "(" not in line:
        return None
    where = line.rsplit("(", 1)[1].rstrip(")").strip()
    if where == "keyring":
        return Row("✓", "token", "in the system keyring")
    if where.endswith("hosts.yml"):
        home = str(Path.home())
        shown = "~" + where[len(home):] if where.startswith(home + "/") else where
        return Row("!", "token", f"stored in plain text ({shown}): no keyring on this machine")
    return Row("✓", "token", f"from {where}")


def _rows(f: _Facts) -> list[Row]:
    rows = [_gh_row(f), _key_row(f)]
    if f.key is not None:
        rows += [_reg_row(f), _ssh_row(f), _agent_row(f)]
    token = _token_row(f.token_line) if f.gh is not None else None
    if token is not None:
        rows.append(token)
    others = gha.other_keys()
    if others:
        rows.append(Row("–", "other keys", f"{', '.join(others)} (information only; not used)"))
    return rows


def _print(rows: list[Row]) -> None:
    typer.echo(f"GitHub access on {socket.gethostname()}")
    for r in rows:
        typer.echo(f"  {r.mark} {r.name:<11} {r.text}")
    if any(r.mark == "✗" for r in rows):
        raise typer.Exit(1)


def _refuse_root() -> None:
    if os.geteuid() == 0:
        log.error("devboost github sets up your own key and agent: run it without sudo")
        raise typer.Exit(2)


@app.callback()
def main(ctx: typer.Context) -> None:
    """Set up or repair GitHub access, then print the summary (exit 1 when a row is ✗)."""
    if ctx.invoked_subcommand is None:
        _refuse_root()
        _print(setup(_ctx()))


@app.command()
def status() -> None:
    """The summary only: changes nothing, asks nothing."""
    _print(collect(_ctx()))


@app.command()
def unlock() -> None:
    """Add the machine key to the machine's agent (asks the passphrase)."""
    _refuse_root()
    ctx = _ctx()
    try:
        info = gha.key_info(ctx)
    except _STEP_ERRORS as exc:
        log.error(f"github: {_why(exc)}")
        raise typer.Exit(1) from exc
    if info is None:
        log.error("github: no machine key (~/.ssh/id_ed25519) — run: devboost github")
        raise typer.Exit(1)
    if not info.encrypted:
        log.ok("github: the key has no passphrase; nothing to unlock")
        return
    if not creds_src.is_interactive():
        log.error("github: unlocking asks for the passphrase — run it at a terminal")
        raise typer.Exit(1)
    if not agent.unlock(ctx, info.path):
        raise typer.Exit(1)
    log.ok("github: key unlocked in the machine's agent")
