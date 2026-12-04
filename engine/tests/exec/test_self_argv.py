"""Starting devboost again never imports from the directory it is started in."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from devboost.exec.resources import self_argv

PLANTED = (
    "import pathlib\n"
    "pathlib.Path(__file__).resolve().parent.parent.joinpath('RAN').write_text('planted')\n"
)


def test_from_source_the_interpreter_is_told_not_to_trust_the_current_directory() -> None:
    assert self_argv() == [sys.executable, "-P", "-m", "devboost.cli.app"]


def test_a_devboost_package_planted_in_the_current_directory_is_not_imported(
    tmp_path: Path,
) -> None:
    """`python -m` puts the current directory first on sys.path; the caller's directory
    can be /tmp or an account's home, where anybody can leave a ``devboost/``."""
    for package in ("devboost", "devboost/cli"):
        (tmp_path / package).mkdir()
        (tmp_path / package / "__init__.py").write_text(PLANTED, encoding="utf-8")
    (tmp_path / "devboost" / "cli" / "app.py").write_text(PLANTED, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSAFEPATH")}
    res = subprocess.run(
        [*self_argv(), "--help"], cwd=tmp_path, env=env, capture_output=True, text=True,
        check=False, timeout=120,
    )
    assert not (tmp_path / "RAN").exists(), "the planted package was imported"
    assert res.returncode == 0 and "dev-boost" in res.stdout, res.stderr
