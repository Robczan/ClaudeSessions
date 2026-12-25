"""Changes to sessions: renaming and moving to another working directory."""

import json
import os
import re
import shutil
from pathlib import Path

from claudesessions.fsutil import atomic_write
from claudesessions.paths import IS_WINDOWS
from claudesessions.purge import backup_session
from claudesessions.sessions import DesktopRecord, Session, loads_record, session_files

# The line of an environment attachment that names the working directory.
PRIMARY_DIR_RE = re.compile(r"(Primary working directory: )[^\n]*")


def append_title_records(session: Session, title: str) -> None:
    """Renames a session the way Claude Code does: by appending title records.

    Two records carry the name: ``agent-name`` (shown in the CLI prompt box) and
    ``custom-title`` (shown in session lists); the last record of each type wins.

    Raises:
        OSError: If the transcript cannot be written.
    """
    records = (
        {"type": "agent-name", "agentName": title, "sessionId": session.session_id},
        {"type": "custom-title", "customTitle": title, "sessionId": session.session_id},
    )
    payload = b"".join(
        json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n" for r in records
    )
    with session.path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        needs_newline = False
        if f.tell():
            f.seek(-1, os.SEEK_END)
            needs_newline = f.read(1) != b"\n"
    with session.path.open("ab") as f:
        f.write((b"\n" if needs_newline else b"") + payload)

def set_desktop_title(record: DesktopRecord, title: str) -> None:
    """Renames a desktop session in the app's own record and marks the title as user-set.

    The record is a single-line compact JSON file, so it is written back the same way.

    Raises:
        OSError: If the file cannot be read or written.
        ValueError: If the file is not valid JSON.
    """
    data = json.loads(record.path.read_bytes())
    data["title"] = title
    data["titleSource"] = "user"
    atomic_write(record.path, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    record.title, record.title_source = title, "user"


def _posix_style(path: str) -> str:
    """Converts ``C:\\a\\b`` to the Git Bash form ``/c/a/b``; other paths only get ``/``."""
    if len(path) >= 2 and path[1] == ":":
        path = "/" + path[0].lower() + path[2:]
    return path.replace("\\", "/")

def _set_directory_fields(obj: dict, new_cwd: str) -> bool:
    """Points every directory field of a transcript record at ``new_cwd``.

    Covers the top-level ``cwd`` (kept in Git Bash style, ``/c/...``, when it was
    written that way) and the environment snapshot of attachment records: its
    ``workingDirectory`` and the "Primary working directory" line of its rendered text.
    Text of messages and tool results is never touched.

    Returns:
        Whether the record changed.
    """
    changed = False
    cwd = obj.get("cwd")
    if isinstance(cwd, str):
        # Only Windows has a Git Bash spelling; elsewhere every path starts with "/".
        value = _posix_style(new_cwd) if IS_WINDOWS and cwd.startswith("/") else new_cwd
        if cwd != value:
            obj["cwd"] = value
            changed = True
    attachment = obj.get("attachment")
    snapshot = attachment.get("snapshot") if isinstance(attachment, dict) else None
    if isinstance(snapshot, dict) and isinstance(snapshot.get("workingDirectory"), str):
        if snapshot["workingDirectory"] != new_cwd:
            snapshot["workingDirectory"] = new_cwd
            changed = True
        for part in attachment.get("rendered") or []:
            text = part.get("content") if isinstance(part, dict) else None
            if isinstance(text, str):
                # A function as replacement, so backslashes in the path are not read as escapes.
                updated = PRIMARY_DIR_RE.sub(lambda m: m.group(1) + new_cwd, text)
                if updated != text:
                    part["content"] = updated
                    changed = True
    return changed

def _rewrite_transcript(src: Path, dest: Path, new_cwd: str, old_cwd: str | None) -> None:
    """Copies a transcript line by line to ``dest``, rewriting its directory fields.

    Only lines that change are serialized again; every other line is copied byte for byte.

    Args:
        src: Transcript to read.
        dest: File to write (replaced if it exists).
        new_cwd: The new working directory.
        old_cwd: When given, only top-level ``cwd`` values equal to it are replaced.
            When None, every directory field is set (see ``_set_directory_fields``).

    Raises:
        OSError: If a file cannot be read or written.
    """
    with src.open("rb") as f, dest.open("wb") as out:
        for raw in f:
            if b'"cwd"' in raw or b'"workingDirectory"' in raw:
                obj = loads_record(raw)
                if obj is not None:
                    if old_cwd is None:
                        changed = _set_directory_fields(obj, new_cwd)
                    else:
                        changed = obj.get("cwd") == old_cwd
                        if changed:
                            obj["cwd"] = new_cwd
                    if changed:
                        out.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
                        continue
            out.write(raw)

def move_session(session: Session, new_cwd: str, target_dir: Path, complete: bool = False) -> Path:
    """Points a session at a new working directory.

    By default only top-level ``cwd`` fields equal to the session's directory are
    rewritten; the rest, e.g. environment snapshots, is history and stays untouched.
    With ``complete`` every directory field is rewritten instead, in the transcript and
    in the subagent transcripts: all ``cwd`` values, including other directories (a fork
    carries the history of its parent) and their Git Bash spelling, plus the working
    directory of the environment snapshots (see ``_set_directory_fields``). Then all
    session files are moved to the project folder of the new directory, where
    ``claude --resume`` looks for them. Rewritten files go through a temporary file.

    Args:
        session: Session to move; must have a known ``cwd``.
        new_cwd: New working directory (already validated by the caller). With
            ``complete`` it may equal the current one, which unifies leftover values.
        target_dir: Project folder matching ``new_cwd``.
        complete: Rewrite every directory field, not only those equal to ``session.cwd``.

    Returns:
        New transcript path.

    Raises:
        ValueError: If the session has no recorded working directory.
        FileExistsError: If a file of this session already exists in ``target_dir``.
        OSError: On any other filesystem error. With ``complete`` the subagent
            transcripts are rewritten first, so a failure can leave some of them changed
            while the main transcript is not; the caller should have made a backup.
    """
    if not session.cwd:
        raise ValueError("the session has no recorded working directory")
    old_cwd = session.cwd
    same_dir = target_dir.exists() and target_dir.resolve() == session.path.parent.resolve()
    siblings = [p for p in session_files(session) if p != session.path]
    if not same_dir:
        for p in [session.path, *siblings]:
            if (target_dir / p.name).exists():
                raise FileExistsError(f"{p.name} already exists in the target directory")
    target_dir.mkdir(parents=True, exist_ok=True)
    if complete:
        for sub in (session.path.parent / session.session_id).glob("subagents/*.jsonl"):
            sub_tmp = sub.with_name(sub.name + ".tmp")
            try:
                _rewrite_transcript(sub, sub_tmp, new_cwd, None)
                os.replace(sub_tmp, sub)
            finally:
                sub_tmp.unlink(missing_ok=True)
    dest = target_dir / session.path.name
    tmp = target_dir / f"{session.path.name}.tmp"
    try:
        _rewrite_transcript(session.path, tmp, new_cwd, None if complete else old_cwd)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    if not same_dir:
        session.path.unlink()
        for p in siblings:
            shutil.move(p, target_dir / p.name)
    return dest

def set_desktop_directory(record: DesktopRecord, new_cwd: str) -> None:
    """Points the desktop app's record of a session at ``new_cwd``.

    Sets ``cwd``, ``originCwd`` and ``folderPlace`` (``cwd``, ``realPath``), where present.
    Git anchors and other fields are left alone. The record is compact one-line JSON.

    Raises:
        OSError: If the file cannot be read or written.
        ValueError: If the file is not valid JSON.
    """
    data = json.loads(record.path.read_bytes())
    for key in ("cwd", "originCwd"):
        if isinstance(data.get(key), str):
            data[key] = new_cwd
    place = data.get("folderPlace")
    if isinstance(place, dict):
        for key in ("cwd", "realPath"):
            if isinstance(place.get(key), str):
                place[key] = new_cwd
    atomic_write(record.path, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def rename_session(session: Session, title: str) -> None:
    """Renames a session in its transcript and, for desktop sessions, in the app's record.

    Raises:
        OSError: If a file cannot be read or written.
        ValueError: If the desktop record is not valid JSON.
    """
    append_title_records(session, title)
    if session.desktop:
        set_desktop_title(session.desktop, title)
    session.custom_title = title


def change_directory(
    session: Session, new_cwd: str, target_dir: Path, complete: bool, pinned: bool
) -> tuple[Path, Path | None, list[str]]:
    """Moves a session to a new working directory (see ``move_session``).

    A complete change is preceded by a backup and also updates the desktop app's record.
    The ``session`` object itself is not modified; the caller updates its own state.

    Args:
        session: Session to move.
        new_cwd: Validated new working directory.
        target_dir: Project folder matching ``new_cwd``.
        complete: Rewrite every directory field instead of only the matching ones.
        pinned: Recorded in the backup so a restore can re-pin the session.

    Returns:
        The new transcript path, the backup folder (None without ``complete``) and
        warnings about steps that failed after the move itself succeeded.

    Raises:
        OSError, ValueError: If the backup or the move fails; nothing was moved then.
    """
    backup = backup_session(session, pinned, reason="dir-change") if complete else None
    new_path = move_session(session, new_cwd, target_dir, complete)
    warnings: list[str] = []
    if complete and session.desktop:
        try:
            set_desktop_directory(session.desktop, new_cwd)
        except (OSError, ValueError) as e:
            warnings.append(f"The desktop app's record was not updated: {e}")
    return new_path, backup, warnings
