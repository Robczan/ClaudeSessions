"""Finds and removes project folders under ``PROJECTS_DIR`` that no longer serve anything.

A project folder is unneeded when it holds no session transcript and nothing else worth
keeping: only files the OS drops into folders, an empty memory and leftover data of
deleted sessions (``<session id>/`` folders). Anything unknown keeps the folder, so files
added by future Claude Code versions are never deleted by guesswork.

Project notes are never unneeded by themselves. When their project's directory no longer
exists Claude Code will not read them again, but the user may still want them, so such
folders are reported separately and stay unless the user decides otherwise.
"""

import re
import shutil
import string
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from claudesessions.fsutil import OS_JUNK_FILES, force_remove
from claudesessions.memory import MEMORY_DIR_NAME, describe_notes, merge_memory
from claudesessions.paths import BACKUP_DIR, IS_WINDOWS, MAX_PROJECT_DIR_LEN, PROJECTS_DIR, project_dir_name
from claudesessions.purge import check_backup_location
from claudesessions.sessions import ACTIVE_WINDOW_S

SESSION_DIR_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass
class CleanupCandidate:
    """A project folder without sessions, with the reason it is listed, shown to the user."""

    folder: Path
    reason: str
    # Size of the project memory, e.g. "4 notes". None: nothing in the folder is worth keeping.
    notes: str | None = None


@dataclass
class CleanupResult:
    """What ``clean_up`` did; a failure of one folder does not stop the rest."""

    backup: Path | None = None  # None when there was nothing to do
    removed: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)  # folders whose notes went to another project
    skipped: list[str] = field(default_factory=list)  # folders that changed since the scan
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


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
    """Returns why ``folder`` is listed, or None when it must stay.

    Raises:
        OSError: If the folder cannot be read.
    """
    # A session starting right now may not have written its transcript yet.
    if time.time() - folder.stat().st_mtime < ACTIVE_WINDOW_S:
        return None
    notes = None
    has_leftovers = False
    for entry in folder.iterdir():
        if entry.is_file() and entry.name in OS_JUNK_FILES:
            continue
        if entry.is_dir() and entry.name == MEMORY_DIR_NAME:
            notes = describe_notes(entry)
        elif entry.is_dir() and SESSION_DIR_RE.fullmatch(entry.name):
            has_leftovers = True
        else:
            return None  # a transcript, or something this tool does not know
    if notes:
        # Too long a name was shortened by Claude Code, so its directory cannot be checked.
        if len(folder.name) > MAX_PROJECT_DIR_LEN or find_project_dir(folder.name):
            return None
        return CleanupCandidate(folder, "directory gone", notes)
    if has_leftovers:
        return CleanupCandidate(folder, "no sessions, only leftovers of deleted ones")
    return CleanupCandidate(folder, "empty")


def find_cleanup_candidates() -> list[CleanupCandidate]:
    """Lists project folders without sessions; folders that cannot be read are skipped.

    Those with ``notes`` set must not be removed without asking the user about them.
    """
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


def clean_up(remove: list[CleanupCandidate], move: list[tuple[CleanupCandidate, Path]]) -> CleanupResult:
    """Backs up and removes project folders, first moving the notes of some elsewhere.

    Each folder is checked again first: one that gained a session, or notes the user was
    not asked about, stays. The backup mirrors ``PROJECTS_DIR``: restoring is a plain copy
    back. It also holds the memories that notes are merged into, as they were before.

    Args:
        remove: Folders to remove with everything in them, notes included.
        move: Folders to remove after merging their notes into the memory of the given
            project folder (see ``merge_memory``).

    Raises:
        ValueError: If ``BACKUP_DIR`` lies inside a folder deletions clean up, or notes
            would be moved into a folder that is itself being removed.
        OSError: If the backup cannot be made; nothing is changed then.
    """
    check_backup_location()
    leaving = {candidate.folder for candidate in [*remove, *(c for c, _ in move)]}
    if any(target in leaving for _, target in move):
        raise ValueError("notes cannot be moved to a project folder that is being removed")
    result = CleanupResult()

    def unchanged(candidate: CleanupCandidate) -> bool:
        try:
            current = _check_folder(candidate.folder)
        except OSError:
            current = None
        if current and (candidate.notes or not current.notes):
            return True
        result.skipped.append(candidate.folder.name)
        return False

    removing = [candidate.folder for candidate in remove if unchanged(candidate)]
    moving = [(candidate.folder, target) for candidate, target in move if unchanged(candidate)]
    if not removing and not moving:
        return result

    backup = BACKUP_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_cleanup"
    try:
        for folder in [*removing, *(folder for folder, _ in moving)]:
            shutil.copytree(folder, backup / "projects" / folder.name)
        for memory in {target / MEMORY_DIR_NAME for _, target in moving}:
            if memory.is_dir():
                shutil.copytree(memory, backup / "projects" / memory.parent.name / memory.name)
    except OSError:
        shutil.rmtree(backup, ignore_errors=True)
        raise
    result.backup = backup

    for folder, target in moving:
        try:
            result.warnings += merge_memory(folder / MEMORY_DIR_NAME, target / MEMORY_DIR_NAME, move=True)
            result.moved.append(folder.name)
        except OSError as e:
            result.errors.append(f"{folder}: {e}")
            continue
        removing.append(folder)
    for folder in removing:
        try:
            force_remove(folder)
            result.removed.append(folder.name)
        except OSError as e:
            result.errors.append(f"{folder}: {e}")
    return result
