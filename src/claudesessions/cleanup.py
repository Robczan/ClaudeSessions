"""Finds and removes project folders under ``PROJECTS_DIR`` that no longer serve anything.

A project folder is unneeded when it holds no session transcript and nothing else worth
keeping: only files the OS drops into folders, leftover data of deleted sessions
(``<session id>/`` folders) and, when the project's directory no longer exists, the
project memory, which Claude Code would never read again. Anything unknown keeps the
folder, so files added by future Claude Code versions are never deleted by guesswork.
"""

import re
import shutil
import string
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from claudesessions.fsutil import force_remove
from claudesessions.paths import BACKUP_DIR, IS_WINDOWS, MAX_PROJECT_DIR_LEN, PROJECTS_DIR, project_dir_name
from claudesessions.purge import OS_JUNK_FILES, check_backup_location
from claudesessions.sessions import ACTIVE_WINDOW_S

SESSION_DIR_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass
class CleanupCandidate:
    """A project folder that can be removed, with the reason shown to the user."""

    folder: Path
    reason: str


def find_project_dir(name: str) -> Path | None:
    """Finds the existing directory whose project folder name is ``name``.

    The name cannot be decoded (every non-alphanumeric character became ``-``), so the
    filesystem is searched from the root, descending only into directories whose
    encoded path is a prefix of ``name``.

    Returns:
        The directory, or None when none exists.
    """
    roots = [Path(f"{drive}:\\") for drive in string.ascii_uppercase] if IS_WINDOWS else [Path("/")]
    stack = [root for root in roots if name.startswith(project_dir_name(str(root)))]
    while stack:
        path = stack.pop()
        if project_dir_name(str(path)) == name:
            return path
        try:
            children = list(path.iterdir())
        except OSError:
            continue
        for child in children:
            encoded = project_dir_name(str(child))
            if (name == encoded or name.startswith(encoded + "-")) and child.is_dir():
                stack.append(child)
    return None


def _check_folder(folder: Path) -> CleanupCandidate | None:
    """Returns why ``folder`` can be removed, or None when it must stay."""
    # A session starting right now may not have written its transcript yet.
    if time.time() - folder.stat().st_mtime < ACTIVE_WINDOW_S:
        return None
    has_memory = has_leftovers = False
    for entry in folder.iterdir():
        if entry.is_file() and entry.name in OS_JUNK_FILES:
            continue
        if entry.is_dir() and entry.name == "memory":
            has_memory = True
        elif entry.is_dir() and SESSION_DIR_RE.fullmatch(entry.name):
            has_leftovers = True
        else:
            return None  # a transcript, or something this tool does not know
    if has_memory:
        # Too long a name was shortened by Claude Code, so its directory cannot be checked.
        if len(folder.name) > MAX_PROJECT_DIR_LEN or find_project_dir(folder.name):
            return None
        return CleanupCandidate(folder, "directory gone, only the project memory is left")
    if has_leftovers:
        return CleanupCandidate(folder, "no sessions, only leftovers of deleted ones")
    return CleanupCandidate(folder, "empty")


def find_cleanup_candidates() -> list[CleanupCandidate]:
    """Lists the unneeded project folders; folders that cannot be read are skipped."""
    if not PROJECTS_DIR.is_dir():
        return []
    candidates = []
    for folder in sorted(PROJECTS_DIR.iterdir()):
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            candidate = _check_folder(folder)
        except OSError:
            continue
        if candidate:
            candidates.append(candidate)
    return candidates


def clean_up(candidates: list[CleanupCandidate]) -> tuple[Path | None, list[str], list[str]]:
    """Backs up and removes the given project folders.

    Each folder is checked again first, so one that gained a session in the meantime
    stays. The backup mirrors ``PROJECTS_DIR``: restoring is a plain copy back.

    Returns:
        The backup folder (None when nothing was left to remove), the removed folders
        and descriptions of failures; a failure does not stop the rest.

    Raises:
        ValueError: If ``BACKUP_DIR`` lies inside a folder deletions clean up.
        OSError: If the backup cannot be made; nothing is removed then.
    """
    check_backup_location()
    still = []
    for candidate in candidates:
        try:
            if candidate.folder.is_dir() and _check_folder(candidate.folder):
                still.append(candidate.folder)
        except OSError:
            continue
    if not still:
        return None, [], []
    backup = BACKUP_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_cleanup"
    try:
        for folder in still:
            shutil.copytree(folder, backup / "projects" / folder.name)
    except OSError:
        shutil.rmtree(backup, ignore_errors=True)
        raise
    removed: list[str] = []
    errors: list[str] = []
    for folder in still:
        try:
            force_remove(folder)
            removed.append(str(folder))
        except OSError as e:
            errors.append(f"{folder}: {e}")
    return backup, removed, errors
