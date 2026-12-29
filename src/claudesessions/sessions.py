"""Session model and read-only access to Claude Code transcripts and desktop-app records."""

import json
import os
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from claudesessions.paths import DESKTOP_DATA_DIR, DESKTOP_RECORD_GLOBS, PROJECTS_DIR, project_dir_name

# A transcript written to this recently probably belongs to a session that is still open.
ACTIVE_WINDOW_S = 120

PREVIEW_MAX_ENTRIES = 300

TAG_RE = re.compile(r"<[^>]+>")

# A "cwd" key with its JSON string value (escapes included) on a raw transcript line.
CWD_RE = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')


@dataclass
class DesktopRecord:
    """Session entry of the Claude desktop app (``local_*.json``).

    The app mirrors every sidebar title into the transcript as a ``custom-title`` record,
    generated ones included, so only ``title_source`` tells whether the user chose it.
    """

    path: Path
    title: str | None
    title_source: str | None  # "user" when renamed by the user, "auto" when generated
    desktop_id: str | None  # the app's own id ("local_<uuid>"), not the CLI session id
    forked_from: str | None  # desktop_id of the chat a side chat was forked from
    side: bool  # a "Side chat" forked from another chat


@dataclass
class Session:
    """Metadata of one session transcript, gathered by a single pass over the file."""

    path: Path
    custom_title: str | None
    ai_title: str | None
    first_prompt: str | None
    cwd: str | None
    cwd_exists: bool
    # Time of the last message; the list is sorted by it. File mtime is not used for
    # sorting because renaming or moving a session rewrites the file.
    last_used: float
    mtime: float
    size: int
    desktop: DesktopRecord | None = None
    # CLI id of the chat this side chat was forked from.
    parent_id: str | None = None

    @property
    def session_id(self) -> str:
        return self.path.stem

    @property
    def is_named(self) -> bool:
        # For CLI sessions `custom-title` is written only by /rename (generated titles
        # are `ai-title`); for desktop sessions it is written for every title.
        if self.desktop:
            return self.desktop.title_source == "user"
        return bool(self.custom_title)

    @property
    def title(self) -> str:
        desktop_title = self.desktop.title if self.desktop else None
        return desktop_title or self.custom_title or self.ai_title or self.first_prompt or "(empty session)"

    @property
    def is_active(self) -> bool:
        return time.time() - self.mtime < ACTIVE_WINDOW_S


def loads_record(raw: bytes) -> dict | None:
    """Parses one JSONL line, returning None for malformed or non-object lines."""
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _prompt_text(content: object) -> str | None:
    """Extracts a human-typed prompt from a user message content, or None.

    Content starting with ``<`` is skipped: Claude Code uses tagged pseudo-messages
    (slash-command echoes, local command output, reminders) that are not prompts.
    """
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = next(
            (b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"),
            "",
        )
    else:
        return None
    text = text.strip()
    if not text or text.startswith("<"):
        return None
    return " ".join(text.split())[:200]


def _last_message_time(path: Path) -> float | None:
    """Returns the timestamp of the last main-thread user or assistant record.

    The file is read backwards in growing chunks: only the tail matters and
    transcripts can be tens of megabytes.

    Raises:
        OSError: If the file cannot be read.
    """
    chunk = 1 << 20
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        while True:
            start = max(0, size - chunk)
            f.seek(start)
            lines = f.read(size - start).split(b"\n")
            if start:
                lines = lines[1:]  # the first line of a mid-file chunk is incomplete
            for raw in reversed(lines):
                if b'"type":"user"' not in raw and b'"type":"assistant"' not in raw:
                    continue
                obj = loads_record(raw)
                if not obj or obj.get("type") not in ("user", "assistant") or obj.get("isSidechain"):
                    continue
                try:
                    return datetime.fromisoformat(str(obj.get("timestamp"))).timestamp()
                except ValueError:
                    continue
            if not start:
                return None
            chunk *= 4


def scan_session(path: Path) -> Session:
    """Reads a transcript and collects its titles, first prompt and working directory.

    Substring checks on raw bytes run before JSON parsing, because transcripts can be
    tens of megabytes and only a handful of lines are relevant. Title records are
    re-appended by Claude Code during a session, so the last one wins.

    Raises:
        OSError: If the file cannot be read or stat'ed.
    """
    custom_title = ai_title = first_prompt = None
    # Every path recorded as "cwd", ordered by last appearance. A fork starts with the
    # parent's copied history and the shell may cd elsewhere, so the first one is not
    # necessarily the directory the session belongs to.
    cwds: dict[str, None] = {}
    with path.open("rb") as f:
        for raw in f:
            if b'-title"' in raw:
                obj = loads_record(raw)
                if obj and obj.get("type") == "custom-title":
                    custom_title = obj.get("customTitle") or custom_title
                elif obj and obj.get("type") == "ai-title":
                    ai_title = obj.get("aiTitle") or ai_title
                continue
            if first_prompt is None and b'"type":"user"' in raw:
                obj = loads_record(raw)
                if obj and obj.get("type") == "user" and not obj.get("isSidechain") and not obj.get("isMeta"):
                    first_prompt = _prompt_text((obj.get("message") or {}).get("content"))
            if b'"cwd":"' in raw:
                for match in CWD_RE.finditer(raw):
                    try:
                        value = json.loads(b'"' + match.group(1) + b'"')
                    except ValueError:
                        continue
                    cwds.pop(value, None)
                    cwds[value] = None
    # `claude --resume` finds a session only from the directory its project folder encodes.
    launch_dirs = [c for c in cwds if project_dir_name(c) == path.parent.name]
    cwd = launch_dirs[0] if launch_dirs else next(reversed(cwds), None)
    info = path.stat()
    return Session(
        path=path,
        custom_title=custom_title,
        ai_title=ai_title,
        first_prompt=first_prompt,
        cwd=cwd,
        cwd_exists=bool(cwd) and Path(cwd).is_dir(),
        last_used=_last_message_time(path) or info.st_mtime,
        mtime=info.st_mtime,
        size=info.st_size,
    )


def desktop_record_paths() -> set[Path]:
    """Returns the desktop app's session record files (``local_*.json``)."""
    return {path for pattern in DESKTOP_RECORD_GLOBS for path in DESKTOP_DATA_DIR.glob(pattern)}


def load_desktop_records() -> dict[str, DesktopRecord]:
    """Maps CLI session ids to the desktop app's session records.

    Unreadable or malformed files are skipped, since the app may be writing them.
    """
    records: dict[str, DesktopRecord] = {}
    for path in desktop_record_paths():
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        session_id = data.get("cliSessionId") or path.stem.removeprefix("local_")
        records[session_id] = DesktopRecord(
            path=path,
            title=data.get("title"),
            title_source=data.get("titleSource"),
            desktop_id=data.get("sessionId"),
            forked_from=data.get("forkedFromSessionId"),
            side=data.get("sideSession") is True,
        )
    return records


def scan_all() -> list[Session]:
    """Scans all top-level session transcripts; files that vanish mid-scan are skipped."""
    desktop = load_desktop_records()
    cli_id_by_desktop_id = {r.desktop_id: cli_id for cli_id, r in desktop.items() if r.desktop_id}
    sessions = []
    for path in PROJECTS_DIR.glob("*/*.jsonl"):
        try:
            session = scan_session(path)
        except OSError:
            continue
        record = desktop.get(session.session_id)
        session.desktop = record
        if record and record.side and record.forked_from:
            session.parent_id = cli_id_by_desktop_id.get(record.forked_from)
        sessions.append(session)
    return sessions


def load_transcript(
    path: Path, is_cancelled: Callable[[], bool]
) -> tuple[list[tuple[str, str, str]], int]:
    """Loads the conversation for the preview pane.

    Args:
        path: Transcript file.
        is_cancelled: Polled per line so a superseded preview stops reading early.

    Returns:
        The last ``PREVIEW_MAX_ENTRIES`` entries as ``(role, timestamp, text)`` tuples,
        where role is ``user``, ``assistant``, ``tool`` or ``meta``, and the total count.

    Raises:
        OSError: If the file cannot be read.
    """
    entries: deque[tuple[str, str, str]] = deque(maxlen=PREVIEW_MAX_ENTRIES)
    total = 0
    with path.open("rb") as f:
        for raw in f:
            if is_cancelled():
                break
            if b'"type":"user"' not in raw and b'"type":"assistant"' not in raw:
                continue
            obj = loads_record(raw)
            if not obj or obj.get("isSidechain") or obj.get("isMeta"):
                continue
            kind = obj.get("type")
            content = (obj.get("message") or {}).get("content")
            ts = str(obj.get("timestamp", ""))[:19].replace("T", " ")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    text = str(block.get("text", "")).strip()
                    if not text:
                        continue
                    if kind == "user" and text.startswith("<"):
                        entries.append(("meta", ts, " ".join(TAG_RE.sub(" ", text).split())[:200]))
                    else:
                        entries.append((kind, ts, text))
                    total += 1
                elif kind == "assistant" and block.get("type") == "tool_use":
                    entries.append(("tool", ts, str(block.get("name", "?"))))
                    total += 1
    return list(entries), total


def session_files(session: Session) -> list[Path]:
    """Returns the transcript plus its siblings sharing the session id.

    Siblings are the ``<id>/`` folder (subagent transcripts, tool results) and files
    such as ``<id>.desktop-released.json`` written by the desktop app.
    """
    return sorted(session.path.parent.glob(f"{session.session_id}*"))
