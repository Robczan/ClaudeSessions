"""Backups and permanent deletion of a session with every local trace of it."""

import json
import os
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from claudesessions.fsutil import OS_JUNK_FILES, atomic_write, force_remove, remove_if_empty
from claudesessions.memory import MEMORY_DIR_NAME, memory_notes, remove_if_unneeded
from claudesessions.paths import (
    BACKUP_DIR,
    CLAUDE_DIR,
    CLAUDE_JSON,
    CLI_CACHE_DIR,
    DESKTOP_DATA_DIR,
    PROJECTS_DIR,
    TEMP_CLAUDE_DIR,
)
from claudesessions.sessions import Session, desktop_record_paths


def _drop_history_lines(path: Path, session_id: str) -> int:
    """Removes the session's entries from the prompt history (``history.jsonl``).

    Returns:
        Number of removed lines.

    Raises:
        OSError: If the file cannot be read or written.
    """
    if not path.exists():
        return 0
    needle = f'"sessionId":"{session_id}"'.encode()
    kept: list[bytes] = []
    dropped = 0
    with path.open("rb") as f:
        for raw in f:
            if needle in raw:
                dropped += 1
            else:
                kept.append(raw)
    if dropped:
        atomic_write(path, b"".join(kept))
    return dropped


def _scrub_json_file(path: Path, session_id: str) -> int:
    """Deletes every key whose value is the session id (e.g. ``lastSessionId``).

    Used for ``.claude.json`` and its backups, which Claude Code writes as JSON
    indented with two spaces, so the file is re-serialized the same way.

    Returns:
        Number of removed keys.

    Raises:
        OSError: If the file cannot be read or written.
        ValueError: If the file is not valid JSON.
    """
    if not path.exists():
        return 0
    raw = path.read_bytes()
    if session_id.encode() not in raw:
        return 0
    data = json.loads(raw)
    removed = 0

    def walk(node: object) -> None:
        nonlocal removed
        if isinstance(node, dict):
            for key in [k for k, v in node.items() if v == session_id]:
                del node[key]
                removed += 1
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    if removed:
        atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    return removed


def desktop_scratch_dir(session: Session) -> Path | None:
    """Returns the session's working directory if it is a desktop-app scratch workspace."""
    if not session.cwd:
        return None
    cwd = Path(session.cwd)
    in_workspaces = "workspaces" in (part.lower() for part in cwd.parts)
    return cwd if in_workspaces and cwd.is_relative_to(DESKTOP_DATA_DIR) and cwd.is_dir() else None


def _config_dir_traces(session_id: str) -> list[Path]:
    """Lists files and folders named after the session id in the config dir.

    The ``projects`` folder is skipped (its sessions are handled separately). Typical
    hits are ``file-history/<id>``, ``todos/<id>-*.json`` and ``session-env/<id>``.
    """
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(CLAUDE_DIR):
        current = Path(dirpath)
        if current == CLAUDE_DIR and "projects" in dirnames:
            dirnames.remove("projects")
        found.extend(current / name for name in [*dirnames, *filenames] if session_id in name)
        # A matching folder is removed as a whole, so there is no need to look inside it.
        dirnames[:] = [d for d in dirnames if session_id not in d]
    return found


def orphaned_memory(session: Session) -> Path | None:
    """Returns the project notes that deleting this session would leave without a user.

    That is the ``memory/`` folder of the session's project folder when it holds notes, the
    session's working directory no longer exists and no other session is stored in that
    folder. Claude Code reads a project memory only for sessions started in its directory,
    so nothing would read such notes unless the directory is recreated. They may still be
    worth keeping, so deleting them is up to the user (see ``delete_session``).

    Raises:
        OSError: If the project folder cannot be read.
    """
    folder = session.path.parent
    memory = folder / MEMORY_DIR_NAME
    if not session.cwd or Path(session.cwd).exists() or not memory_notes(memory):
        return None
    for entry in folder.iterdir():
        own = entry.name.startswith(session.session_id) or entry == memory
        if not own and not (entry.name in OS_JUNK_FILES and entry.is_file()):
            return None
    return memory


def check_backup_location() -> None:
    """Fails if ``BACKUP_DIR`` lies inside a folder that deletions clean up.

    Raises:
        ValueError: If a backup there could be deleted together with what it protects.
    """
    backup_root = BACKUP_DIR.resolve()
    for cleaned in (CLAUDE_DIR, DESKTOP_DATA_DIR, CLI_CACHE_DIR, TEMP_CLAUDE_DIR):
        if backup_root.is_relative_to(cleaned.resolve()):
            raise ValueError(f"the backup directory {BACKUP_DIR} is inside {cleaned}, which gets cleaned up")


def backup_session(
    session: Session, pinned: bool = False, reason: str = "delete", memory_dirs: list[Path] | None = None
) -> Path:
    """Copies everything ``purge_session`` would delete, except what is regenerable.

    Made before a deletion and before a complete directory change, both of which are
    otherwise irreversible. ``pinned`` and ``reason`` are only recorded in ``session.json``
    (so a restore can re-pin the session); ``reason`` also ends the folder name. Project
    memory folders in ``memory_dirs`` (those the operation removes or changes) are
    copied too, under their project folder.

    The copy mirrors the original layout so restoring is a plain copy back:
    ``projects/`` -> ``~/.claude/projects``, ``config/`` -> ``~/.claude``,
    ``desktop/`` -> the desktop app's data folder. The session's lines of
    ``history.jsonl`` go to ``history-lines.jsonl`` (append them to restore) and
    ``session.json`` describes the session. Not copied: MCP logs, references in
    ``.claude.json``, the desktop app's scratch workspace.

    Returns:
        The new backup folder, ``BACKUP_DIR/<timestamp>_<session id>_<reason>``.

    Raises:
        ValueError: If ``BACKUP_DIR`` lies inside a folder the deletion cleans, or a
            source path is outside its expected root; the partial copy is removed.
        OSError: If copying fails; the partial copy is removed and nothing is deleted.
    """
    sid = session.session_id
    check_backup_location()

    dest = BACKUP_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_{sid}_{reason}"
    dest.mkdir(parents=True)
    try:
        sources = [(p, dest / "projects" / p.parent.name / p.name) for p in PROJECTS_DIR.glob(f"*/{sid}*")]
        sources += [(p, dest / "config" / p.relative_to(CLAUDE_DIR)) for p in _config_dir_traces(sid)]
        sources += [(m, dest / "projects" / m.parent.name / m.name) for m in dict.fromkeys(memory_dirs or []) if m.is_dir()]
        if session.desktop:
            sources.append((session.desktop.path, dest / "desktop" / session.desktop.path.relative_to(DESKTOP_DATA_DIR)))
        for source, target in sources:
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)

        history = CLAUDE_DIR / "history.jsonl"
        needle = f'"sessionId":"{sid}"'.encode()
        if history.exists():
            with history.open("rb") as f:
                lines = [raw for raw in f if needle in raw]
            if lines:
                (dest / "history-lines.jsonl").write_bytes(b"".join(lines))

        info = {
            "sessionId": sid,
            "title": session.title,
            "cwd": session.cwd,
            "pinned": pinned,
            "reason": reason,
            "backedUpAt": datetime.now().isoformat(timespec="seconds"),
        }
        (dest / "session.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def purge_session(
    session: Session, cwd_shared: bool, memory: Path | None = None
) -> tuple[list[str], list[str]]:
    """Permanently removes every local trace of a session kept by Claude tools.

    Covered:
        * the transcript in every project folder (copies of the same session can exist
          under several folders) with its ``<id>/`` folder and ``<id>.*`` siblings, and
          each such project folder once nothing else is left in it (see
          ``remove_if_unneeded``; notes in Claude Code's per-project ``memory/`` keep it),
        * files and folders named after the id anywhere in the config dir
          (``file-history``, ``todos``, ``debug``, ``session-env`` and similar),
        * the session's lines in ``history.jsonl``,
        * ``lastSessionId``-style references in ``.claude.json`` and its backups,
        * the desktop app's session record (``local_*.json`` with this ``cliSessionId``)
          and, unless shared with another session, its scratch workspace,
        * CLI cache files (MCP logs) mentioning the id,
        * temp scratchpad folders, and their per-project parent once empty.

    Not covered: desktop app logs, other transcripts quoting the id, and copies made
    by other programs (backups, sync clients, editors).

    Args:
        session: Session to remove.
        cwd_shared: Whether another session uses the same working directory.
        memory: Project memory to delete as well; None keeps all notes.

    Returns:
        Descriptions of removed items and of failures; a failure does not stop the rest.
    """
    sid = session.session_id
    removed: list[str] = []
    errors: list[str] = []

    def drop(path: Path) -> None:
        try:
            force_remove(path)
            removed.append(str(path))
        except OSError as e:
            errors.append(f"{path}: {e}")

    def drop_if(remover: Callable[[Path], bool], folder: Path) -> None:
        try:
            if remover(folder):
                removed.append(str(folder))
        except OSError as e:
            errors.append(f"{folder}: {e}")

    project_dirs = set()
    for path in PROJECTS_DIR.glob(f"*/{sid}*"):
        project_dirs.add(path.parent)
        drop(path)
    if memory:
        drop(memory)
    for folder in project_dirs:
        drop_if(remove_if_unneeded, folder)

    for path in _config_dir_traces(sid):
        drop(path)

    try:
        if count := _drop_history_lines(CLAUDE_DIR / "history.jsonl", sid):
            removed.append(f"history.jsonl: {count} entries")
    except OSError as e:
        errors.append(f"history.jsonl: {e}")

    for path in [CLAUDE_JSON, *(CLAUDE_DIR / "backups").glob(".claude.json.backup*")]:
        try:
            if count := _scrub_json_file(path, sid):
                removed.append(f"{path}: {count} references")
        except (OSError, ValueError) as e:
            errors.append(f"{path}: {e}")

    desktop_needle = f'"cliSessionId":"{sid}"'.encode()
    for path in desktop_record_paths():
        try:
            if desktop_needle in path.read_bytes():
                drop(path)
        except OSError as e:
            errors.append(f"{path}: {e}")
    if not cwd_shared and (scratch := desktop_scratch_dir(session)):
        drop(scratch)

    sid_bytes = sid.encode()
    if CLI_CACHE_DIR.is_dir():
        for path in CLI_CACHE_DIR.rglob("*"):
            try:
                if path.is_file() and sid_bytes in path.read_bytes():
                    drop(path)
            except OSError as e:
                errors.append(f"{path}: {e}")

    for path in TEMP_CLAUDE_DIR.glob(f"*/{sid}"):
        drop(path)
        drop_if(remove_if_empty, path.parent)

    return removed, errors


def delete_session(
    session: Session, cwd_shared: bool, pinned: bool, delete_notes: bool = False
) -> tuple[Path, list[str], list[str]]:
    """Backs a session up, then purges it (see ``backup_session`` and ``purge_session``).

    Args:
        session: Session to delete.
        cwd_shared: Whether another session uses the same working directory.
        pinned: Recorded in the backup so a restore can re-pin the session.
        delete_notes: Also delete the project notes nothing would read any more (see
            ``orphaned_memory``), after adding them to the backup.

    Returns:
        The backup folder, descriptions of removed items and of failures.

    Raises:
        OSError, ValueError: If the backup cannot be made; nothing is deleted then.
    """
    # Checked before anything is deleted: the session's own files count as "no other session".
    memory = orphaned_memory(session) if delete_notes else None
    backup = backup_session(session, pinned, memory_dirs=[memory] if memory else None)
    removed, errors = purge_session(session, cwd_shared, memory)
    return backup, removed, errors
