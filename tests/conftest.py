"""Points every location the package uses at a throwaway folder.

``claudesessions.paths`` reads the environment at import, so this runs before any test
module imports the package. Nothing here may touch the real ``~/.claude``.
"""

import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

ROOT = Path(tempfile.mkdtemp(prefix="claudesessions-tests-")).resolve()
for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
    os.environ[name] = str(ROOT / "home")
os.environ["CLAUDE_CONFIG_DIR"] = str(ROOT / "claude")
os.environ["CLAUDESESSIONS_CONFIG_DIR"] = str(ROOT / "config")
os.environ["CLAUDE_SESSION_BACKUP_DIR"] = str(ROOT / "backups")

from claudesessions import paths, purge  # noqa: E402

assert paths.PROJECTS_DIR.is_relative_to(ROOT)


@pytest.fixture(autouse=True)
def clean_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Starts every test from empty folders."""
    monkeypatch.setattr(purge, "TEMP_CLAUDE_DIR", ROOT / "tmp-claude")
    shutil.rmtree(ROOT, ignore_errors=True)
    paths.PROJECTS_DIR.mkdir(parents=True)
    yield
    shutil.rmtree(ROOT, ignore_errors=True)


@pytest.fixture
def root() -> Path:
    return ROOT


@pytest.fixture
def make_project() -> Callable[..., Path]:
    """Creates the project folder of ``cwd``, old enough for the clean-up to consider it."""

    def make(cwd: Path, notes: dict[str, str] | None = None, exists: bool = False) -> Path:
        if exists:
            cwd.mkdir(parents=True, exist_ok=True)
        folder = paths.PROJECTS_DIR / paths.project_dir_name(str(cwd))
        folder.mkdir(exist_ok=True)
        if notes is not None:
            (folder / "memory").mkdir()
            for name, text in notes.items():
                (folder / "memory" / name).write_text(text, encoding="utf-8")
        age(folder)
        return folder

    return make


@pytest.fixture
def make_session() -> Callable[..., Path]:
    """Writes a transcript whose saved instructions name the memory of ``memory_of``."""

    def make(cwd: Path, sid: str, memory_of: Path | None = None) -> Path:
        folder = paths.PROJECTS_DIR / paths.project_dir_name(str(cwd))
        folder.mkdir(exist_ok=True)
        memory = paths.PROJECTS_DIR / paths.project_dir_name(str(memory_of or cwd)) / "memory"
        common = {"cwd": str(cwd), "sessionId": sid, "timestamp": "2026-12-01T10:00:00Z"}
        records = [
            {"type": "attachment", **common, "attachment": {
                "type": "prompt_snapshot",
                "systemPrompt": ["You are an agent.", f"# Memory\n\nYou have a memory at `{memory}{os.sep}`. Use it."],
            }},
            {"type": "user", **common, "message": {"role": "user", "content": f"Look into {memory}"}},
        ]
        path = folder / f"{sid}.jsonl"
        path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records), encoding="utf-8")
        return path

    return make


def age(folder: Path) -> None:
    """Makes a folder look untouched for an hour."""
    past = time.time() - 3600
    os.utime(folder, (past, past))
