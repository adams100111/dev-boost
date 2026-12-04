"""agent-config — apply the agent subset of the bundled dotfiles (rules, skills, lock file).

An account that only runs agent jobs needs the agent CLIs' rules and skills, not the whole
workstation shell. This applies just those targets from the same chezmoi source the
`dotfiles` module applies in full, so it is safe before or after a full apply. After a
full apply of the same source there is nothing left to do and nothing is applied again.
Left out on
purpose: `.claude/hooks`, `.claude/statusline.sh`, `.codex/hooks` and `.codex/hooks.json`
(workstation extras; the Codex hook calls a multiplexer script).
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from devboost.core.errors import ConfigError, InstallError
from devboost.core.registry import register
from devboost.core.settings import settings
from devboost.model import Ctx, Module
from devboost.modules.base import Chezmoi
from devboost.modules.shell import Dotfiles

#: Home-relative targets handed to `chezmoi apply`, in this order.
AGENT_TARGETS: tuple[str, ...] = (
    ".claude/CLAUDE.md", ".claude/rules", ".claude/skills", ".agents/skills",
    ".agents/.skill-lock.json", ".codex/AGENTS.md",
)
#: The source entries behind those targets; their digest is the stamp.
_HASHED: tuple[str, ...] = (
    "private_dot_claude/CLAUDE.md", "private_dot_claude/rules", "private_dot_claude/skills",
    "private_dot_agents", "private_dot_codex/AGENTS.md",
)


def _home() -> Path:
    return Path(os.environ["HOME"])


def _source_digest(src: Path) -> str:
    """Content+name digest of the hashed source paths (as `Dotfiles._source_digest`).

    A hashed path that is missing raises: hashed as nothing, a source that lost a target
    would stamp as applied.
    """
    h = hashlib.sha256()
    for rel in _HASHED:
        root = src / rel
        if not root.exists():
            raise ConfigError(f"agent-config: the dotfiles source has no {root}")
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
        for p in files:
            h.update(p.relative_to(src).as_posix().encode())
            h.update(b"\0")
            h.update(p.read_bytes())
    return h.hexdigest()


@register
class AgentConfig(Module):
    name = "agent-config"
    category = "shell"
    description = "Apply the agent subset of the dotfiles: rules, skills and the skill lock file."
    requires = (Chezmoi,)
    profiles = ("runner",)
    portable = True  # chezmoi from brew on macOS; the same targets on every OS

    def _stamp(self) -> Path:
        return _home() / ".config" / "devboost" / "agent-config.sha256"

    def verify(self, ctx: Ctx) -> bool:
        stamp = self._stamp()
        try:
            digest = _source_digest(settings.root / "dotfiles")
        except ConfigError:
            return False  # install raises it, naming the path
        return (
            (_home() / ".agents" / ".skill-lock.json").is_file()
            and stamp.is_file()
            and stamp.read_text(encoding="utf-8").strip() == digest
        )

    def install(self, ctx: Ctx) -> None:
        home = _home()
        src = settings.root / "dotfiles"
        digest = _source_digest(src)  # raises on an incomplete source, before any apply
        if not ctx.force and self._full_apply_is_current(src):
            # A workstation that had dotfiles before agent-config existed: the targets
            # are already this source's. Applying again would only overwrite local edits
            # (CLAUDE.md, the lock file), so record the state and stop.
            self._write_stamp(digest)
            return
        targets = [home / t for t in AGENT_TARGETS]
        # --force: never prompt on a changed target (see Dotfiles.install).
        # --parent-dirs: chezmoi makes each target's parents itself, as whoever it runs as
        # and with the source's private_ mode. Made here they would be this process's:
        # root's in an account bootstrap, and the account's chezmoi could not write there.
        res = ctx.ex.run([
            "chezmoi", "apply", "--force", "--parent-dirs",
            "--source", str(src), "--destination", str(home), *(str(t) for t in targets),
        ])
        if not res.ok:
            raise InstallError(self.name, "chezmoi apply", res.code)
        self._write_stamp(digest)

    def _full_apply_is_current(self, src: Path) -> bool:
        """True when `dotfiles` has applied this exact source and the lock file is there.

        Its stamp is the digest of the whole source (`Dotfiles._source_digest`), and
        `.chezmoiignore` skips none of the agent targets on any OS, so a matching stamp
        means every target here was laid down from the content this module would apply.
        A runner account has no dotfiles stamp and always gets the apply.
        """
        full = Dotfiles()._stamp()
        return (
            (_home() / ".agents" / ".skill-lock.json").is_file()
            and full.is_file()
            and full.read_text(encoding="utf-8").strip() == Dotfiles._source_digest(src)
        )

    def _write_stamp(self, digest: str) -> None:
        stamp = self._stamp()
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(digest + "\n", encoding="utf-8")
