"""Changes to sessions: renaming and moving to another working directory."""

import json
import os
import re
import shutil
from pathlib import Path

from claudesessions.fsutil import atomic_write
from claudesessions.memory import (
    MEMORY_DIR_NAME,
    describe_notes,
    memory_dir_for,
    memory_notes,
    merge_memory,
    remove_if_unneeded,
)
from claudesessions.paths import CLAUDE_DIR, IS_WINDOWS, PROJECTS_DIR
from claudesessions.purge import backup_session
from claudesessions.sessions import DesktopRecord, Session, loads_record, session_files

# The line of an environment attachment that names the working directory.
PRIMARY_DIR_RE = re.compile(r"(Primary working directory: )[^\n]*")
# The memory folder of any project, as Claude Code writes it in its instructions.
MEMORY_PATH_RE = re.compile(re.escape(str(PROJECTS_DIR)) + r"[\\/][^\\/\s\"'`]+[\\/]" + MEMORY_DIR_NAME + r"(?![\w.-])")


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


def _set_memory_path(obj: dict, memory: Path) -> set[Path]:
    """Points the instructions saved in a ``prompt_snapshot`` record at ``memory``.

    Claude Code stores the session's system prompt in the transcript and reuses it on
    resume, so without this a moved session keeps writing notes to its old project.
    The format is undocumented: anything unexpected is left alone.

    Returns:
        The other memory folders that were named there; empty when nothing changed.
    """
    attachment = obj.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "prompt_snapshot":
        return set()
    prompt = attachment.get("systemPrompt")
    if not isinstance(prompt, list):
        return set()
    stale: set[Path] = set()

    def replace(match: re.Match[str]) -> str:
        if Path(match.group()) != memory:
            stale.add(Path(match.group()))
        return str(memory)

    updated = [MEMORY_PATH_RE.sub(replace, part) if isinstance(part, str) else part for part in prompt]
    if stale:
        attachment["systemPrompt"] = updated
    return stale


def _rewrite_transcript(src: Path, dest: Path, new_cwd: str, old_cwd: str | None, memory: Path) -> set[Path]:
    """Copies a transcript line by line to ``dest``, rewriting its directory fields.

    Only lines that change are serialized again; every other line is copied byte for byte.

    Args:
        src: Transcript to read.
        dest: File to write (replaced if it exists).
        new_cwd: The new working directory.
        old_cwd: When given, only top-level ``cwd`` values equal to it are replaced.
            When None, every directory field is set (see ``_set_directory_fields``).
        memory: Memory folder the saved instructions should name (see ``_set_memory_path``).

    Returns:
        Memory folders of other projects that the saved instructions named before.

    Raises:
        OSError: If a file cannot be read or written.
    """
    stale: set[Path] = set()
    with src.open("rb") as f, dest.open("wb") as out:
        for raw in f:
            if b'"cwd"' in raw or b'"workingDirectory"' in raw or b'"prompt_snapshot"' in raw:
                obj = loads_record(raw)
                if obj is not None:
                    if old_cwd is None:
                        changed = _set_directory_fields(obj, new_cwd)
                    else:
                        changed = obj.get("cwd") == old_cwd
                        if changed:
                            obj["cwd"] = new_cwd
                    named = _set_memory_path(obj, memory)
                    stale |= named
                    if changed or named:
                        out.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
                        continue
            out.write(raw)
    return stale


def move_session(
    session: Session, new_cwd: str, target_dir: Path, complete: bool = False
) -> tuple[Path, set[Path]]:
    """Points a session at a new working directory.

    By default only top-level ``cwd`` fields equal to the session's directory are
    rewritten; the rest, e.g. environment snapshots, is history and stays untouched.
    With ``complete`` every directory field is rewritten instead, in the transcript and
    in the subagent transcripts: all ``cwd`` values, including other directories (a fork
    carries the history of its parent) and their Git Bash spelling, plus the working
    directory of the environment snapshots (see ``_set_directory_fields``). Both ways
    update the memory folder in the saved instructions (see ``_set_memory_path``). Then all
    session files are moved to the project folder of the new directory, where
    ``claude --resume`` looks for them. Rewritten files go through a temporary file.

    Args:
        session: Session to move; must have a known ``cwd``.
        new_cwd: New working directory (already validated by the caller). With
            ``complete`` it may equal the current one, which unifies leftover values.
        target_dir: Project folder matching ``new_cwd``.
        complete: Rewrite every directory field, not only those equal to ``session.cwd``.

    Returns:
        New transcript path, and the memory folders of other projects that the saved
        instructions named before.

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
    memory = memory_dir_for(new_cwd, target_dir)
    if complete:
        for sub in (session.path.parent / session.session_id).glob("subagents/*.jsonl"):
            sub_tmp = sub.with_name(sub.name + ".tmp")
            try:
                _rewrite_transcript(sub, sub_tmp, new_cwd, None, memory)
                os.replace(sub_tmp, sub)
            finally:
                sub_tmp.unlink(missing_ok=True)
    dest = target_dir / session.path.name
    tmp = target_dir / f"{session.path.name}.tmp"
    try:
        stale = _rewrite_transcript(session.path, tmp, new_cwd, None if complete else old_cwd, memory)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    if not same_dir:
        session.path.unlink()
        for p in siblings:
            shutil.move(p, target_dir / p.name)
    return dest, stale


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


def memory_plan(session: Session, new_cwd: str, target_dir: Path) -> str | None:
    """Describes what moving ``session`` to ``new_cwd`` does with its project memory.

    Project memory (``memory/`` in a project folder) belongs to the directory, not to one
    session: it is moved along when no other session stays in the old project folder,
    copied otherwise, and merged when the target already has a memory of its own.

    Returns:
        A short description for the user, or None when there are no notes to carry over.

    Raises:
        OSError: If a memory folder cannot be read.
    """
    memory = session.path.parent / MEMORY_DIR_NAME
    target_memory = memory_dir_for(new_cwd, target_dir)
    notes = describe_notes(memory)
    if target_memory == memory or target_dir == session.path.parent or not notes:
        return None
    action = "copied (other sessions still use it)" if _other_sessions(session) else "moved"
    if memory_notes(target_memory):
        action += " and merged with the notes of the new project"
    return f"{action}: {notes}"


def _other_sessions(session: Session) -> bool:
    """Whether the session's project folder stores transcripts of other sessions."""
    return any(p.stem != session.session_id for p in session.path.parent.glob("*.jsonl"))


def _retarget_history(session_id: str, new_cwd: str) -> int:
    """Points the session's prompt-history entries (``history.jsonl``) at ``new_cwd``.

    Claude Code offers previous prompts (Up arrow) per project, by the ``project`` field.

    Returns:
        Number of changed entries.

    Raises:
        OSError: If the file cannot be read or written.
    """
    path = CLAUDE_DIR / "history.jsonl"
    if not path.exists():
        return 0
    needle = f'"sessionId":"{session_id}"'.encode()
    lines: list[bytes] = []
    changed = 0
    with path.open("rb") as f:
        for raw in f:
            if needle in raw and (obj := loads_record(raw)) and obj.get("project") != new_cwd:
                obj["project"] = new_cwd
                raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
                changed += 1
            lines.append(raw)
    if changed:
        atomic_write(path, b"".join(lines))
    return changed


def change_directory(
    session: Session, new_cwd: str, target_dir: Path, complete: bool, pinned: bool
) -> tuple[Path, Path | None, list[str], list[str]]:
    """Moves a session to a new working directory (see ``move_session``).

    Besides the session files, its project memory follows it (see ``memory_plan``), an
    old project folder left empty is removed, and the prompt history and the memory folder
    in the session's saved instructions are re-pointed. A
    complete change is preceded by a backup (including both project memories) and also
    updates the desktop app's record. The ``session`` object itself is not modified;
    the caller updates its own state.

    Args:
        session: Session to move.
        new_cwd: Validated new working directory.
        target_dir: Project folder matching ``new_cwd``.
        complete: Rewrite every directory field instead of only the matching ones.
        pinned: Recorded in the backup so a restore can re-pin the session.

    Returns:
        The new transcript path, the backup folder (None without ``complete``), notes
        about what else was done and warnings about steps that failed or need attention
        after the move itself succeeded.

    Raises:
        OSError, ValueError: If the backup or the move fails; nothing was moved then.
    """
    old_folder = session.path.parent
    old_memory = old_folder / MEMORY_DIR_NAME
    new_memory = memory_dir_for(new_cwd, target_dir)
    plan = memory_plan(session, new_cwd, target_dir)
    backup = (
        backup_session(session, pinned, reason="dir-change", memory_dirs=[old_memory, new_memory])
        if complete else None
    )
    new_path, stale = move_session(session, new_cwd, target_dir, complete)
    notes: list[str] = []
    warnings: list[str] = []
    if complete and session.desktop:
        try:
            set_desktop_directory(session.desktop, new_cwd)
        except (OSError, ValueError) as e:
            warnings.append(f"The desktop app's record was not updated: {e}")
    if plan:
        # The session's own files are gone from the old folder now, so this sees only others.
        move = not any(old_folder.glob("*.jsonl"))
        try:
            warnings += merge_memory(old_memory, new_memory, move)
            notes.append(f"Project memory {plan}.")
        except OSError as e:
            warnings.append(f"The project memory was not carried over: {e}")
    if old_folder != target_dir:
        try:
            if remove_if_unneeded(old_folder):
                notes.append(f"Removed the empty project folder {old_folder.name}.")
        except OSError as e:
            warnings.append(f"The old project folder was not removed: {e}")
    if stale:
        notes.append("The session's saved instructions now name the project memory of its directory.")
    # An earlier move may have left the session writing notes to a project it had left.
    for memory in sorted(stale - {old_memory, new_memory}):
        try:
            left = describe_notes(memory)
        except OSError as e:
            left = f"unreadable: {e}"
        if left:
            warnings.append(
                f"Until now this session kept its notes in {memory} ({left}). They stay there; "
                "Clean up projects can move them if that project's directory is gone."
            )
    try:
        _retarget_history(session.session_id, new_cwd)
    except OSError as e:
        warnings.append(f"The prompt history was not updated: {e}")
    return new_path, backup, notes, warnings
