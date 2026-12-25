"""Interactive browser for Claude Code sessions stored as JSONL transcripts.

Lists every session under ``~/.claude/projects`` (or ``$CLAUDE_CONFIG_DIR/projects``)
in a split view: the session list on the left, the selected transcript on the right.
Sessions renamed by the user are shown in white, unnamed ones in dark grey. Pinned
sessions are marked with ★ and listed first. Archived sessions are shown as a single grey
entry (one-line title and date) at the very bottom; archiving removes the pin. Settings
live in ``SETTINGS_FILE`` (created at startup when missing, missing keys are added): ``pinned`` and ``archived`` are lists of session ids and
``default_session_dir`` the directory where new sessions start. Pins and archives are not
synchronized with the Claude desktop app.

Actions are offered by a right-click menu on a session (m, or Shift+F10, opens it from the
keyboard); there is no key legend at the bottom, but every action keeps its key, which the
menu shows next to it.

Keys: Up/Down navigate, Enter (or a double click) resumes the session in Claude Code in
a new terminal tab (see ``open_in_terminal``), n starts a new session in
``default_session_dir``, p (or f) pins or unpins, a archives or unarchives,
r renames, c changes the session's working directory, C (Shift+C) changes it completely,
rewriting every directory field after a backup (see ``move_session``), Delete, Backspace
(the Mac "delete" key) or x permanently removes the session together with every local
trace of it (see ``purge_session``), F5 rescans, Tab switches focus between the list and
the preview, q quits.

Runs on macOS and Windows. Installed as a uv tool, it provides the ``claudesessions``
command (see ``main``).
"""

import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

try:
    from rich.console import Console
    from rich.text import Text
    from textual import events, work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.message import Message
    from textual.screen import ModalScreen
    from textual.widgets import Input, Label, OptionList, Static
    from textual.widgets.option_list import Option
    from textual.worker import get_current_worker
except ImportError:
    sys.exit("The textual package is missing. Reinstall the tool with: uv tool install --reinstall claudesessions")

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
PROJECTS_DIR = CLAUDE_DIR / "projects"
# Global state file; it lives inside the config dir only when CLAUDE_CONFIG_DIR is set.
CLAUDE_JSON = CLAUDE_DIR / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude.json"
IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    DESKTOP_DATA_DIR = LOCAL_APPDATA / "Claude-Data"
    CLI_CACHE_DIR = LOCAL_APPDATA / "claude-cli-nodejs" / "Cache"
    TEMP_CLAUDE_DIR = Path(tempfile.gettempdir()) / "claude"
else:
    LIBRARY = Path.home() / "Library"
    DESKTOP_DATA_DIR = LIBRARY / "Application Support" / "Claude"
    CLI_CACHE_DIR = LIBRARY / "Caches" / "claude-cli-nodejs"
    # Claude Code ignores $TMPDIR here and keeps per-user scratch folders in /tmp.
    TEMP_CLAUDE_DIR = Path("/tmp") / f"claude-{os.getuid()}"
# Session records of the desktop app; nesting under the data dir differs between platforms.
DESKTOP_RECORD_GLOBS = ("claude-code-sessions/**/local_*.json", "*/claude-code-sessions/**/local_*.json")
# Every deletion first copies the session here (override with CLAUDE_SESSION_BACKUP_DIR).
# It must stay outside the folders `purge_session` cleans, or the copy would be deleted too.
# On macOS the default sits in ~/ClaudeSessions, the folder that holds the session workspaces.
DEFAULT_BACKUP_DIR = Path.home() / ("ClaudeSessionBackups" if IS_WINDOWS else "ClaudeSessions/ClaudeSessionBackups")
BACKUP_DIR = Path(os.environ.get("CLAUDE_SESSION_BACKUP_DIR") or DEFAULT_BACKUP_DIR).expanduser()

# Kept in the user's config dir, not next to the code: an installed tool lives in a
# managed environment that is replaced on every upgrade. CLAUDESESSIONS_CONFIG_DIR overrides it.
if config_dir := os.environ.get("CLAUDESESSIONS_CONFIG_DIR"):
    CONFIG_DIR = Path(config_dir).expanduser()
elif IS_WINDOWS:
    CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "claudesessions"
else:
    CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "claudesessions"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
# Written for every key missing from the file at startup. An empty "default_session_dir"
# means "not configured": the new-session command then refuses to start.
DEFAULT_SETTINGS: dict[str, object] = {"pinned": [], "archived": [], "default_session_dir": ""}
# Title styles by (named, pinned). Unnamed, unpinned sessions are deliberately dark grey so
# they do not clutter the list; pinned ones stay dim but get a white star.
NAMED_PINNED_STYLE = "bold yellow"
NAMED_STYLE = "#e0e0e0"  # "white" is ANSI colour 7, which most terminals render as light grey
UNNAMED_STYLE = "grey42"
# Archived sessions are greyed out completely, darker than any other entry.
ARCHIVED_STYLE = "grey30"

# Shown in the terminal tab title (see set_terminal_title).
APP_TITLE = "Claude Code Sessions"
# Narrowest session list, so titles stay readable in a small terminal.
LIST_MIN_WIDTH = 30
TIME_FMT = "%Y-%m-%d %H:%M"
# A transcript written to this recently probably belongs to a session that is still open.
ACTIVE_WINDOW_S = 120
PREVIEW_MAX_ENTRIES = 300
PREVIEW_MAX_CHARS = 4000
# Claude Code shortens very long project directory names in a way this tool does not
# replicate, so moving a session to such a path is refused instead of guessed.
MAX_PROJECT_DIR_LEN = 200

TAG_RE = re.compile(r"<[^>]+>")
NON_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]")
# A "cwd" key with its JSON string value (escapes included) on a raw transcript line.
CWD_RE = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')
# The line of an environment attachment that names the working directory.
PRIMARY_DIR_RE = re.compile(r"(Primary working directory: )[^\n]*")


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


def _loads(raw: bytes) -> dict | None:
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
                obj = _loads(raw)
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
                obj = _loads(raw)
                if obj and obj.get("type") == "custom-title":
                    custom_title = obj.get("customTitle") or custom_title
                elif obj and obj.get("type") == "ai-title":
                    ai_title = obj.get("aiTitle") or ai_title
                continue
            if first_prompt is None and b'"type":"user"' in raw:
                obj = _loads(raw)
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
    launch_dirs = [c for c in cwds if NON_ALNUM_RE.sub("-", c) == path.parent.name]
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
    _atomic_write(record.path, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    record.title, record.title_source = title, "user"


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
            obj = _loads(raw)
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


def format_size(size: int) -> str:
    """Formats a byte count with a binary unit, e.g. ``1.4 MB``."""
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def load_settings() -> dict:
    """Reads ``SETTINGS_FILE``; a missing file yields an empty dict.

    Keys this version does not know are kept as they are. A malformed file (invalid JSON,
    a root that is not an object, or ``pinned`` / ``archived`` that is not a list of
    strings) is moved
    aside to ``settings.json.corrupt`` so it is never silently overwritten.

    Raises:
        ValueError: If the file was malformed (it has been moved aside).
        OSError: If the file cannot be read.
    """
    if not SETTINGS_FILE.exists():
        return {}
    try:
        settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise TypeError("the root must be a JSON object")
        for key in ("pinned", "archived"):
            ids = settings.get(key, [])
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise TypeError(f"{key} must be a list of strings")
    except (ValueError, TypeError) as e:
        backup = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".corrupt")
        os.replace(SETTINGS_FILE, backup)
        raise ValueError(f"the file was corrupt ({e}); it was kept as {backup.name}") from e
    return settings


def update_settings(**changes: object) -> None:
    """Sets the given keys in ``SETTINGS_FILE`` and writes it atomically.

    The file is read again first, so other keys, including edits made by hand while the
    manager runs, are preserved; only ``changes`` are overwritten.

    Raises:
        ValueError: If the existing file was malformed (it has been moved aside and
            nothing is written; the next call starts from an empty file).
        OSError: If the file cannot be read or written.
    """
    settings = load_settings()
    settings.update(changes)
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(SETTINGS_FILE, json.dumps(settings, indent=2, ensure_ascii=False).encode("utf-8"))


def title_styles(session: Session, pinned: bool) -> tuple[str, str]:
    """Returns the (star style, title style) for a session.

    Named + pinned: bold yellow star and title. Named only: plain white title.
    Unnamed: dark grey title, with a white star when pinned.
    """
    if session.is_named:
        return ("bold yellow", NAMED_PINNED_STYLE) if pinned else ("", NAMED_STYLE)
    return "bold #ffffff", UNNAMED_STYLE


# The title may take this many lines; the date line below it is always one line, so a list
# entry is at most BLOCK_MAX_LINES + 1 lines high (plus the divider below it).
BLOCK_MAX_LINES = 2


def clamp_lines(
    text: Text, width: int, console: Console, indent: str, max_lines: int = BLOCK_MAX_LINES
) -> Text:
    """Wraps `text` to at most `max_lines` lines, ending with "…" when it is cut.

    The wrapping is done here (explicit newlines) rather than left to the widget, because
    Textual has no per-entry line limit. Continuation lines are prefixed with `indent`.

    Args:
        text: Single-line text; may carry styles.
        width: Available width in cells for each line, excluding `indent`.
        console: Console used by Rich to measure and wrap.
        indent: Prefix for every line after the first.
        max_lines: Maximum number of lines.
    """
    width = max(width, 8)
    lines = text.wrap(console, width, overflow="fold", no_wrap=False)
    for line in lines:
        line.rstrip()
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        last.truncate(width - 1, overflow="crop")
        last.rstrip()
        last.append("…")
    result = Text()
    for number, line in enumerate(lines):
        if number:
            result.append("\n" + indent)
        result.append_text(line)
    return result


def list_prompt(
    session: Session, depth: int, pinned: bool, width: int, console: Console,
    archived: bool = False,
) -> Text:
    """Builds the list entry: the title, then the date of the last message.

    The title is wrapped to at most BLOCK_MAX_LINES lines and cut with "…" beyond that.
    Size and directory are shown in the preview only. An archived session is all dark grey:
    a one-line title (no star) and the date.

    Args:
        session: Session to describe.
        depth: Nesting level; side chats are indented under the chat they come from.
        pinned: Whether to mark the session with a star (ignored when archived).
        width: Width in cells available for one line of the entry.
        console: Console used to measure and wrap the text.
        archived: Whether the session is archived.
    """
    if archived:
        text = clamp_lines(
            Text(" ".join(session.title.split()), style=ARCHIVED_STYLE), width, console, "",
            max_lines=1,
        )
        text.append(f"\n{datetime.fromtimestamp(session.last_used):{TIME_FMT}}", style=ARCHIVED_STYLE)
        return text
    indent = "   " * depth
    inner = width - len(indent)
    star_style, title_style = title_styles(session, pinned)
    if not session.is_named and not session.ai_title:
        title_style += " italic"
    head = Text()
    if pinned:
        head.append("★ ", style=star_style)
    head.append(" ".join(session.title.split()), style=title_style)

    body = Text()
    if session.is_active:
        body.append("● ", style="bold green")
    body.append(f"{datetime.fromtimestamp(session.last_used):{TIME_FMT}}", style="dim")

    text = Text()
    if depth:
        text.append("   " * (depth - 1) + " ↳ ", style="dim")
    text.append_text(clamp_lines(head, inner, console, indent))
    text.append("\n" + indent)
    text.append_text(clamp_lines(body, inner, console, indent, max_lines=1))
    return text


def render_preview(
    session: Session, entries: list[tuple[str, str, str]], total: int, pinned: bool = False,
    archived: bool = False,
) -> Text:
    """Renders session metadata followed by the conversation."""
    text = Text()
    star_style, title_style = title_styles(session, pinned)
    if archived:
        text.append("(archived)  ", style="dim")  # the list shows the bare title instead
    elif pinned:
        text.append("★ ", style=star_style)
    # The preview is the reading pane, so unnamed titles stay readable (not dark grey) here.
    text.append(f"{session.title}\n", style=title_style if session.is_named else "bold")
    text.append(f"ID:        {session.session_id}\n", style="dim")
    origin = "desktop app" if session.desktop else "CLI"
    source = "set by you" if session.is_named else "automatic"
    text.append(f"Title:     {source} ({origin})\n", style="dim")
    if session.desktop and session.desktop.side:
        parent = session.parent_id or "the parent session no longer exists"
        text.append(f"Side chat from: {parent}\n", style="dim")
    text.append("Directory: ", style="dim")
    if session.cwd_exists:
        text.append(f"{session.cwd}\n")
    else:
        text.append(f"{session.cwd or '(none)'}  (directory does not exist)\n", style="red")
    text.append(f"Project:   {session.path.parent.name}\n", style="dim")
    text.append(
        f"Last used: {datetime.fromtimestamp(session.last_used):{TIME_FMT}}"
        f"   Size: {format_size(session.size)}\n",
        style="dim",
    )
    text.append("─" * 60 + "\n", style="dim")
    if total > len(entries):
        text.append(f"(showing the last {len(entries)} of {total} entries)\n", style="italic dim")
    if not entries:
        text.append("\n(no messages)\n", style="italic dim")
    for role, ts, body in entries:
        if role == "tool":
            text.append(f"  » tool: {body}\n", style="dim")
            continue
        if role == "meta":
            text.append(f"  {body}\n", style="dim italic")
            continue
        label, style = ("You", "bold cyan") if role == "user" else ("Claude", "bold green")
        text.append(f"\n{label}", style=style)
        text.append(f"  {ts} UTC\n", style="dim")
        if len(body) > PREVIEW_MAX_CHARS:
            body = body[:PREVIEW_MAX_CHARS] + " …"
        text.append(body.rstrip() + "\n")
    return text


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


def session_files(session: Session) -> list[Path]:
    """Returns the transcript plus its siblings sharing the session id.

    Siblings are the ``<id>/`` folder (subagent transcripts, tool results) and files
    such as ``<id>.desktop-released.json`` written by the desktop app.
    """
    return sorted(session.path.parent.glob(f"{session.session_id}*"))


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
                obj = _loads(raw)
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
    _atomic_write(record.path, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _force_remove(path: Path) -> None:
    """Deletes a file or a directory tree, clearing a read-only flag (set e.g. by Windows).

    Raises:
        OSError: If the item cannot be deleted (e.g. it is open in another process).
    """

    def retry(func: Callable[[str], object], target: str, _exc: BaseException) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, onexc=retry)
        return
    try:
        path.unlink()
    except PermissionError:
        os.chmod(path, stat.S_IWRITE)
        path.unlink()


def _atomic_write(path: Path, data: bytes) -> None:
    """Replaces a file's content via a temporary file so a crash never leaves it truncated."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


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
        _atomic_write(path, b"".join(kept))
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
        _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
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


def backup_session(session: Session, pinned: bool = False, reason: str = "delete") -> Path:
    """Copies everything ``purge_session`` would delete, except what is regenerable.

    Made before a deletion and before a complete directory change, both of which are
    otherwise irreversible. ``pinned`` and ``reason`` are only recorded in ``session.json``
    (so a restore can re-pin the session); ``reason`` also ends the folder name.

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
    backup_root = BACKUP_DIR.resolve()
    for cleaned in (CLAUDE_DIR, DESKTOP_DATA_DIR, CLI_CACHE_DIR, TEMP_CLAUDE_DIR):
        if backup_root.is_relative_to(cleaned.resolve()):
            raise ValueError(f"the backup directory {BACKUP_DIR} is inside {cleaned}, which gets cleaned up")

    dest = BACKUP_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_{sid}_{reason}"
    dest.mkdir(parents=True)
    try:
        sources = [(p, dest / "projects" / p.parent.name / p.name) for p in PROJECTS_DIR.glob(f"*/{sid}*")]
        sources += [(p, dest / "config" / p.relative_to(CLAUDE_DIR)) for p in _config_dir_traces(sid)]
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


def purge_session(session: Session, cwd_shared: bool) -> tuple[list[str], list[str]]:
    """Permanently removes every local trace of a session kept by Claude tools.

    Covered:
        * the transcript in every project folder (copies of the same session can exist
          under several folders) with its ``<id>/`` folder and ``<id>.*`` siblings,
        * files and folders named after the id anywhere in the config dir
          (``file-history``, ``todos``, ``debug``, ``session-env`` and similar),
        * the session's lines in ``history.jsonl``,
        * ``lastSessionId``-style references in ``.claude.json`` and its backups,
        * the desktop app's session record (``local_*.json`` with this ``cliSessionId``)
          and, unless shared with another session, its scratch workspace,
        * CLI cache files (MCP logs) mentioning the id,
        * temp scratchpad folders.

    Not covered: desktop app logs, other transcripts quoting the id, and copies made
    by other programs (backups, sync clients, editors).

    Args:
        session: Session to remove.
        cwd_shared: Whether another session uses the same working directory.

    Returns:
        Descriptions of removed items and of failures; a failure does not stop the rest.
    """
    sid = session.session_id
    removed: list[str] = []
    errors: list[str] = []

    def drop(path: Path) -> None:
        try:
            _force_remove(path)
            removed.append(str(path))
        except OSError as e:
            errors.append(f"{path}: {e}")

    for path in PROJECTS_DIR.glob(f"*/{sid}*"):
        drop(path)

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

    return removed, errors


class TextPrompt(ModalScreen[str | None]):
    """Single-line text input dialog; dismisses with the stripped value or None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, prompt: str, value: str) -> None:
        super().__init__()
        self._prompt = prompt
        self._value = value

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._prompt, classes="dialog-title")
            yield Input(value=self._value)
            yield Label("Enter – confirm   Esc – cancel", classes="hint")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class Confirm(ModalScreen[bool]):
    """Yes/no dialog."""

    BINDINGS = [
        Binding("enter", "answer(True)", "Yes", priority=True),
        Binding("n", "answer(False)", "No"),
        Binding("escape", "answer(False)", "No", show=False),
    ]

    def __init__(self, message: Text) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self._message)
            yield Label("Enter – yes   Esc / n – no", classes="hint")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)


# (action, label, shortcut) rows of the action menu; None draws a separator. The shortcuts
# only document the app bindings. "toggle_pin" is relabelled "Unpin" for pinned sessions and
# "toggle_archive" "Unarchive" for archived ones.
MENU_ITEMS: list[tuple[str, str, str] | None] = [
    ("open_session", "Open in Claude Code", "Enter"),
    ("toggle_pin", "Pin", "p"),
    ("toggle_archive", "Archive", "a"),
    ("rename", "Rename", "r"),
    ("change_dir", "Change directory", "c"),
    ("change_dir_full", "Change directory (full)", "C"),
    ("delete", "Delete", "Del" if IS_WINDOWS else "⌫"),
    None,
    ("new_session", "New session", "n"),
    ("rescan", "Refresh", "F5"),
    ("quit", "Quit", "q"),
]


class ActionMenu(ModalScreen[str | None]):
    """Popup list of actions next to the pointer.

    Dismisses with the name of the chosen action, or None when closed with Esc or by
    pressing the mouse anywhere outside the list.
    """

    BINDINGS = [Binding("escape", "close", "Close")]
    DEFAULT_CSS = """
    ActionMenu { background: transparent; }
    ActionMenu OptionList { background: $surface; padding: 0; }
    /* Listed with :focus too: OptionList's own focus rule (a "tall" border) would win otherwise. */
    ActionMenu OptionList, ActionMenu OptionList:focus { border: round $accent; }
    """

    def __init__(self, items: list[tuple[str, str, str] | None], x: int | None, y: int | None) -> None:
        """Args: items: menu rows; x, y: top-left corner on the screen, None to center."""
        super().__init__()
        self._menu_items = items
        self._menu_x = x
        self._menu_y = y

    def compose(self) -> ComposeResult:
        rows = [item for item in self._menu_items if item is not None]
        label_width = max(len(label) for _, label, _ in rows)
        key_width = max(len(key) for _, _, key in rows)
        options: list[Option | None] = []
        for item in self._menu_items:
            if item is None:
                options.append(None)
                continue
            action, label, key = item
            prompt = Text.assemble(
                (label.ljust(label_width), "red" if action == "delete" else ""),
                "  ",
                (key.rjust(key_width), "dim"),
            )
            options.append(Option(prompt, id=action))
        menu = OptionList(*options, id="action-menu")
        # Explicit size, so the position can be clamped to the screen before the first
        # layout: label, gap, key, option padding (2) and the border (2); one row per item
        # (a separator takes a row of its own) plus the border.
        self._menu_size = (label_width + 2 + key_width + 4, len(self._menu_items) + 2)
        menu.styles.width, menu.styles.height = self._menu_size
        yield menu

    def on_mount(self) -> None:
        menu = self.query_one(OptionList)
        width, height = self._menu_size
        screen_width, screen_height = self.app.size
        x = (screen_width - width) // 2 if self._menu_x is None else self._menu_x
        y = (screen_height - height) // 2 if self._menu_y is None else self._menu_y
        # The menu is the first child of an otherwise empty screen, so its offset is its position.
        menu.styles.offset = (max(0, min(x, screen_width - width)), max(0, min(y, screen_height - height)))
        menu.highlighted = 0
        menu.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()  # the app's own handler is for sessions, not for menu rows
        self.dismiss(event.option.id)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if not self.query_one(OptionList).region.contains(event.screen_x, event.screen_y):
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class SessionList(OptionList):
    """Option list where a single click only highlights; a double click or Enter selects.

    The stock widget selects on every click, which would open a session on a single
    click. Textual runs handlers along the class MRO and stops once the default action
    is prevented, so overriding ``_on_click`` replaces the stock one. A right click
    highlights the item under the pointer and asks the app for its action menu.
    """

    class MenuRequested(Message):
        """Posted by a right click on an item; carries the pointer position on the screen."""

        def __init__(self, screen_x: int, screen_y: int) -> None:
            super().__init__()
            self.screen_x = screen_x
            self.screen_y = screen_y

    class WidthChanged(Message):
        """Posted when the list is resized, so the app can re-wrap the entries."""

    def on_resize(self, event: events.Resize) -> None:
        self.post_message(self.WidthChanged())

    def _on_click(self, event: events.Click) -> None:
        event.prevent_default()
        clicked: int | None = event.style.meta.get("option")
        if clicked is None or self.get_option_at_index(clicked).disabled:
            return
        self.highlighted = clicked
        if event.button == 3:
            self.post_message(self.MenuRequested(event.screen_x, event.screen_y))
        # `== 2` so a triple click does not select a second time.
        elif event.button == 1 and event.chain == 2:
            self.action_select()


class SessionsApp(App[Session | None]):
    """Split-view session browser: list on the left, transcript preview on the right.

    Exits with None, or with the session chosen with Enter on platforms where it cannot
    be opened in a new terminal tab (the caller then resumes it in this terminal).
    """

    TITLE = APP_TITLE
    CSS = """
    #main { height: 1fr; }
    #sessions { width: 30%; border: round $primary; text-wrap: nowrap; text-overflow: ellipsis; }
    #sessions > .option-list--separator { color: $foreground 30%; }
    #preview-pane { width: 1fr; border: round $secondary; padding: 0 1; }
    TextPrompt, Confirm { align: center middle; }
    /* Only box-drawing borders (round): macOS Terminal.app draws the block glyphs of the
       "tall" and "thick" styles (▊ ▎ █) from the font, leaving gaps between rows. */
    .dialog { width: 90; max-width: 95%; height: auto; padding: 1 2; border: round $accent; background: $surface; }
    Input { border: round $border-blurred; }
    Input:focus { border: round $border; }
    .dialog-title { text-style: bold; margin-bottom: 1; }
    .hint { color: $text-muted; margin-top: 1; }
    """
    # No footer lists these: the actions are offered by the right-click menu (``MENU_ITEMS``).
    BINDINGS = [
        Binding("m", "show_menu", "Menu"),
        Binding("shift+f10", "show_menu", "Menu"),
        Binding("n", "new_session", "New session"),
        Binding("p", "toggle_pin", "Pin"),
        Binding("f", "toggle_pin", "Pin"),
        Binding("a", "toggle_archive", "Archive"),
        Binding("r", "rename", "Rename"),
        Binding("c", "change_dir", "Change directory"),
        Binding("C", "change_dir_full", "Change directory (full)"),
        Binding("delete", "delete", "Delete"),
        Binding("backspace", "delete", "Delete"),  # the Mac "delete" key
        Binding("x", "delete", "Delete"),
        Binding("f5", "rescan", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]
    # Actions that must not fire underneath an open dialog.
    MAIN_ACTIONS = {
        "open_session", "new_session", "toggle_pin", "toggle_archive", "rename", "change_dir",
        "change_dir_full", "delete", "rescan", "quit",
    }

    def __init__(self, select_key: str | None = None) -> None:
        super().__init__()
        self.sessions: dict[str, Session] = {}
        # Entry width the list was last wrapped for; a resize to another width re-wraps it.
        self._entry_width_used = 0
        # Doubles as the session to re-select after the first scan.
        self._preview_key = select_key
        self._startup_errors: list[str] = []
        settings: dict = {}
        can_write = True
        try:
            settings = load_settings()
        except ValueError as e:
            # Moved aside as corrupt; the defaults below start a fresh file.
            self._startup_errors.append(f"Could not load settings ({SETTINGS_FILE.name}): {e}")
        except OSError as e:
            # An unreadable file may be fine on disk, so it must not be overwritten.
            can_write = False
            self._startup_errors.append(f"Could not load settings ({SETTINGS_FILE.name}): {e}")
        self.pinned: set[str] = set(settings.get("pinned", []))
        self.archived: set[str] = set(settings.get("archived", []))
        # Creates a missing file and adds keys that appeared in newer versions of the manager.
        missing = {key: value for key, value in DEFAULT_SETTINGS.items() if key not in settings}
        if missing and can_write:
            try:
                update_settings(**missing)
            except (OSError, ValueError) as e:
                self._startup_errors.append(f"Could not write {SETTINGS_FILE}: {e}")

    def compose(self) -> ComposeResult:
        with Horizontal(id="main"):
            yield SessionList(id="sessions")
            with VerticalScroll(id="preview-pane"):
                yield Static(id="preview")

    def on_mount(self) -> None:
        option_list = self.query_one("#sessions", OptionList)
        option_list.border_title = "Sessions"
        option_list.border_subtitle = "Enter / double-click – open · right-click or m – actions"
        self.query_one("#preview-pane", VerticalScroll).border_title = "Preview"
        for error in self._startup_errors:
            self.notify(error, severity="error", timeout=20)
        self._fit_list_width(self.size.width)
        self.action_rescan()

    def on_resize(self, event: events.Resize) -> None:
        self._fit_list_width(event.size.width)

    def _fit_list_width(self, screen_width: int) -> None:
        """Sizes the session list to 40% of the screen minus 10 cells (CSS has no calc())."""
        width = max(LIST_MIN_WIDTH, screen_width * 2 // 5 - 10)
        self.query_one("#sessions", OptionList).styles.width = width

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Opens the session chosen with Enter or a double click."""
        session = self.sessions.get(event.option.id or "")
        if session is not None:
            self._open_session(session)

    def action_open_session(self) -> None:
        session = self._current()
        if session is not None:
            self._open_session(session)

    def on_session_list_menu_requested(self, event: SessionList.MenuRequested) -> None:
        self._open_menu(event.screen_x, event.screen_y)

    def action_show_menu(self) -> None:
        """Opens the action menu in the middle of the screen (keyboard access)."""
        self._open_menu(None, None)

    def _open_menu(self, x: int | None, y: int | None) -> None:
        """Shows the action menu for the highlighted session at (x, y), or centered."""
        session = self._current()
        relabelled = {}
        if session is not None and self.is_pinned(session):
            relabelled["toggle_pin"] = "Unpin"
        if session is not None and self.is_archived(session):
            relabelled["toggle_archive"] = "Unarchive"
        items: list[tuple[str, str, str] | None] = []
        for item in MENU_ITEMS:
            if item is None:
                items.append(None)
                continue
            action, label, key = item
            items.append((action, relabelled.get(action, label), key))

        async def chosen(action: str | None) -> None:
            if action:
                await self.run_action(action)

        self.push_screen(ActionMenu(items, x, y), chosen)

    def _open_session(self, session: Session) -> None:
        """Validates the session and opens it in Claude Code."""
        if not session.cwd or not session.cwd_exists:
            self.notify("The session's working directory does not exist – change it first with the c key.", severity="error")
            return
        if shutil.which("claude") is None:
            self.notify("The claude command was not found in PATH.", severity="error")
            return
        warnings: list[str] = []
        if session.is_active:
            warnings.append("The session was modified a moment ago – it may already be open in another window.")
        # `claude --resume` looks for the transcript in the project folder of the current
        # directory, so a session stored elsewhere (e.g. a copied folder) will not be found.
        if PROJECTS_DIR / NON_ALNUM_RE.sub("-", session.cwd) != session.path.parent:
            warnings.append(
                f"The session is stored in project folder '{session.path.parent.name}', which does not "
                "match its working directory – Claude may not find it."
            )
        if not warnings:
            self._launch(session)
            return
        message = Text()
        message.append("Open the session in Claude Code?\n\n", style="bold")
        message.append(f"{session.title}\n\n")
        for warning in warnings:
            message.append(f"Warning: {warning}\n", style="bold red")
        self.push_screen(Confirm(message), lambda ok: self._launch(session) if ok else None)

    def _launch(self, session: Session) -> None:
        """Opens the session in a new terminal tab; elsewhere falls back to resuming in place."""
        try:
            warning = open_in_terminal(session.cwd or str(Path.home()), f"claude --resume {session.session_id}")
        except NotImplementedError:
            self.exit(session)
        except OSError as e:
            self.notify(f"Could not open a new tab: {e}", severity="error")
        else:
            if warning:
                self.notify(warning, severity="warning", timeout=15)
            else:
                self.notify(f"Opened in a new tab: {session.title}")

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        modal = isinstance(self.screen, ModalScreen)
        if action == "show_menu":
            return not modal
        # The action menu runs its choice while it may still be on the screen stack, so
        # it must not block it; dialogs of the actions themselves do block the others.
        if action in self.MAIN_ACTIONS and modal and not isinstance(self.screen, ActionMenu):
            return False
        return True

    @work(thread=True, exclusive=True, group="scan")
    def scan_sessions(self, select_key: str | None) -> None:
        sessions = scan_all()
        self.call_from_thread(self._populate, sessions, select_key)

    def _populate(self, sessions: list[Session], select_key: str | None) -> None:
        self.sessions = {str(s.path): s for s in sessions}
        if not sessions:
            self.query_one("#preview", Static).update(f"No sessions found in {PROJECTS_DIR}")
        self._rebuild_list(select_key)

    def _rebuild_list(self, select_key: str | None = None, fallback_index: int = 0) -> None:
        """Redraws the list in tree order and restores the highlight."""
        option_list = self.query_one("#sessions", OptionList)
        tree = self._tree_order()
        ordered = [s for s, _ in tree]
        keys = [str(s.path) for s in ordered]
        named = sum(s.is_named for s in ordered)
        option_list.clear_options()
        # A None entry draws a divider under the previous option without taking an index, so
        # `highlighted` still maps 1:1 onto `keys`.
        width = self._entry_width()
        self._entry_width_used = width
        entries: list[Option | None] = []
        for (s, depth), k in zip(tree, keys):
            prompt = list_prompt(
                s, depth, self.is_pinned(s), width, self.console, self.is_archived(s)
            )
            entries.append(Option(prompt, id=k))
            entries.append(None)
        option_list.add_options(entries)
        pinned = sum(self.is_pinned(s) for s in ordered)
        archived = sum(self.is_archived(s) for s in ordered)
        option_list.border_title = (
            f"Sessions ({len(ordered)}, named: {named}, pinned: {pinned}, archived: {archived})"
        )
        if not keys:
            return
        index = keys.index(select_key) if select_key in keys else min(fallback_index, len(keys) - 1)
        option_list.highlighted = index
        option_list.focus()
        # The highlight event may not fire when the index is unchanged, so load explicitly;
        # the exclusive worker drops a duplicate request.
        self._preview_key = keys[index]
        self.load_preview(ordered[index])

    def _entry_width(self) -> int:
        """Cells available for one line of a list entry (list width minus option padding)."""
        option_list = self.query_one("#sessions", OptionList)
        padding = option_list.get_component_styles("option-list--option").padding.width
        # Before the first layout the width is 0; a rough value is replaced on the first resize.
        return option_list.scrollable_content_region.width - padding or 40

    def on_session_list_width_changed(self, event: SessionList.WidthChanged) -> None:
        """Re-wraps the entries when the list is resized, keeping the highlight."""
        option_list = self.query_one("#sessions", OptionList)
        if not self.sessions or self._entry_width() == self._entry_width_used:
            return
        highlighted = option_list.highlighted
        selected = (
            option_list.get_option_at_index(highlighted).id if highlighted is not None else None
        )
        self._rebuild_list(selected, fallback_index=highlighted or 0)

    def is_archived(self, session: Session) -> bool:
        return session.session_id in self.archived

    def is_pinned(self, session: Session) -> bool:
        # Archiving removes the pin; the check also covers a hand-edited settings file.
        return session.session_id in self.pinned and not self.is_archived(session)

    def _tree_order(self) -> list[tuple[Session, int]]:
        """Orders sessions: pinned first, then by last message time, archived last.

        Side chats are nested under their parent and ordered the same way among their
        siblings, so a pinned side chat stays under its parent. A side chat whose
        parent no longer exists is listed at the top level. Archived sessions are never
        nested, whatever their parent, and nothing is nested under them: they all
        go to the bottom, so a side chat of an archived session stays in the main part.

        Returns:
            ``(session, depth)`` pairs in display order.
        """
        by_last_used = sorted(self.sessions.values(), key=lambda s: s.last_used, reverse=True)
        # sorted() is stable, so sessions keep the time order within each group.
        by_last_used.sort(key=lambda s: (self.is_archived(s), not self.is_pinned(s)))
        present = {s.session_id for s in by_last_used if not self.is_archived(s)}
        children: dict[str, list[Session]] = {}
        roots: list[Session] = []
        for session in by_last_used:
            if (
                session.parent_id in present
                and session.parent_id != session.session_id
                and not self.is_archived(session)
            ):
                children.setdefault(session.parent_id, []).append(session)
            else:
                roots.append(session)

        ordered: list[tuple[Session, int]] = []
        expanded: set[str] = set()

        def add(session: Session, depth: int) -> None:
            ordered.append((session, depth))
            # Copies of one session (same id in several project folders) list its
            # side chats only once; this also stops any parent cycle.
            if session.session_id in expanded:
                return
            expanded.add(session.session_id)
            for child in children.get(session.session_id, []):
                add(child, depth + 1)

        for root in roots:
            add(root, 0)
        placed = {str(s.path) for s, _ in ordered}
        ordered.extend((s, 0) for s in by_last_used if str(s.path) not in placed)
        return ordered

    def _current(self) -> Session | None:
        option_list = self.query_one("#sessions", OptionList)
        if option_list.highlighted is None:
            return None
        return self.sessions.get(option_list.get_option_at_index(option_list.highlighted).id or "")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        key = event.option.id
        if key in self.sessions:
            self._preview_key = key
            self.load_preview(self.sessions[key])

    @work(thread=True, exclusive=True, group="preview")
    def load_preview(self, session: Session) -> None:
        worker = get_current_worker()
        try:
            entries, total = load_transcript(session.path, lambda: worker.is_cancelled)
        except OSError as e:
            text = Text(f"Could not read the file: {e}", style="red")
        else:
            if worker.is_cancelled:
                return
            text = render_preview(
                session, entries, total, self.is_pinned(session), self.is_archived(session)
            )
        self.call_from_thread(self._show_preview, str(session.path), text)

    def _show_preview(self, key: str, text: Text) -> None:
        # A slower worker for a previously highlighted session must not overwrite the view.
        if key != self._preview_key:
            return
        self.query_one("#preview", Static).update(text)
        self.query_one("#preview-pane", VerticalScroll).scroll_home(animate=False)

    def _project_dir_for(self, new_cwd: str) -> Path | None:
        """Finds the project folder Claude Code uses for ``new_cwd``.

        An existing folder whose sessions already use that directory wins; otherwise
        the name is derived like Claude Code does (every non-alphanumeric character
        becomes ``-``). Returns None when that name would be too long to derive safely.
        """
        wanted = os.path.normcase(os.path.normpath(new_cwd))
        for other in self.sessions.values():
            if other.cwd and os.path.normcase(os.path.normpath(other.cwd)) == wanted:
                return other.path.parent
        name = NON_ALNUM_RE.sub("-", new_cwd)
        return PROJECTS_DIR / name if len(name) <= MAX_PROJECT_DIR_LEN else None

    def action_toggle_pin(self) -> None:
        """Pins or unpins the highlighted session and saves it in ``SETTINGS_FILE``."""
        session = self._current()
        if session is None:
            return
        if self.is_archived(session):
            self.notify("Unarchive the session before pinning it.", severity="warning")
            return
        previous = set(self.pinned)
        self.pinned ^= {session.session_id}
        try:
            update_settings(pinned=sorted(self.pinned))
        except (OSError, ValueError) as e:
            self.pinned = previous
            self.notify(f"Could not save the pinned sessions: {e}", severity="error")
            return
        self._rebuild_list(str(session.path))

    def action_toggle_archive(self) -> None:
        """Archives or unarchives the highlighted session and saves it in ``SETTINGS_FILE``.

        Archiving also removes the pin; unarchiving does not bring it back.
        """
        session = self._current()
        if session is None:
            return
        previous = (set(self.pinned), set(self.archived))
        self.archived ^= {session.session_id}
        self.pinned -= self.archived
        try:
            update_settings(pinned=sorted(self.pinned), archived=sorted(self.archived))
        except (OSError, ValueError) as e:
            self.pinned, self.archived = previous
            self.notify(f"Could not save the archived sessions: {e}", severity="error")
            return
        self._rebuild_list(str(session.path))

    def action_new_session(self) -> None:
        """Starts a new Claude Code session in the ``default_session_dir`` setting.

        When the setting is missing, empty or not an existing directory, nothing is
        started and the user is told why. The file is read on every call, so the setting
        can be changed without restarting the manager.
        """
        try:
            raw = load_settings().get("default_session_dir")
        except (OSError, ValueError) as e:
            self.notify(f"Could not load settings ({SETTINGS_FILE.name}): {e}", severity="error", timeout=15)
            return
        if not isinstance(raw, str) or not raw.strip():
            self.notify(
                'New session not started: the "default_session_dir" key is empty, not text, '
                f"or missing. Set a directory in it in {SETTINGS_FILE}.",
                severity="error",
                timeout=20,
            )
            return
        # Absolute, so the terminal resolves it the same way regardless of its own cwd.
        directory = Path(os.path.abspath(os.path.expanduser(raw.strip().strip('"'))))
        if not directory.is_dir():
            self.notify(
                'New session not started: the directory from the "default_session_dir" key '
                f"does not exist: {directory}",
                severity="error",
                timeout=20,
            )
            return
        if shutil.which("claude") is None:
            self.notify("The claude command was not found in PATH.", severity="error")
            return
        try:
            warning = open_in_terminal(str(directory), "claude")
        except NotImplementedError:
            self.notify("Opening a new tab is not supported on this system.", severity="error")
        except OSError as e:
            self.notify(f"Could not open a new tab: {e}", severity="error")
        else:
            if warning:
                self.notify(warning, severity="warning", timeout=15)
            self.notify(f"Started a new session in: {directory}")

    def action_rescan(self) -> None:
        self.query_one("#preview", Static).update("Loading sessions…")
        self.scan_sessions(self._preview_key)

    def action_rename(self) -> None:
        session = self._current()
        if session is None:
            return

        def done(value: str | None) -> None:
            if not value or (session.is_named and value == session.title):
                return
            try:
                append_title_records(session, value)
                if session.desktop:
                    set_desktop_title(session.desktop, value)
            except (OSError, ValueError) as e:
                self.notify(f"Could not rename the session: {e}", severity="error")
                return
            session.custom_title = value
            self._rebuild_list(str(session.path))
            if session.desktop:
                self.notify(
                    "The name was also changed in the desktop app. If the app is running, it may "
                    "overwrite the name with its own version; it will show up there after a restart.",
                    severity="warning",
                )
            elif session.is_active:
                self.notify(
                    "The session may be open – Claude Code may overwrite the name with its own version.",
                    severity="warning",
                )
            else:
                self.notify(f"New name: {value}")

        current = (session.desktop and session.desktop.title) or session.custom_title or session.ai_title or ""
        self.push_screen(TextPrompt("New session name", current), done)

    def action_change_dir(self) -> None:
        """Moves the highlighted session to another working directory (see ``move_session``)."""
        self._change_dir(complete=False)

    def action_change_dir_full(self) -> None:
        """Like ``action_change_dir``, but rewrites every directory field, after a backup."""
        self._change_dir(complete=True)

    def _change_dir(self, complete: bool) -> None:
        session = self._current()
        if session is None:
            return
        if not session.cwd:
            self.notify("This session has no recorded working directory.", severity="error")
            return

        def confirmed(ok: bool | None, new_cwd: str, target: Path) -> None:
            if ok:
                self.notify("Changing the directory…")
                self.change_dir_worker(session, new_cwd, target, complete, self.is_pinned(session))

        def entered(value: str | None) -> None:
            if not value:
                return
            new_cwd = os.path.normpath(value.strip('"'))
            # A complete change may keep the directory: it then unifies leftover values.
            if new_cwd == session.cwd and not complete:
                return
            if not Path(new_cwd).is_dir():
                self.notify(f"The directory does not exist: {new_cwd}", severity="error")
                return
            target = self._project_dir_for(new_cwd)
            if target is None:
                self.notify("The path is too long to derive the project folder safely.", severity="error")
                return
            message = Text()
            question = "Change the session's working directory completely?" if complete else "Change the session's working directory?"
            message.append(f"{question}\n\n", style="bold")
            message.append(f"{session.title}\n\n")
            message.append(f"from: {session.cwd}\nto:   {new_cwd}\n\n")
            message.append(f"Session files will be moved to: {target}\n", style="dim")
            if complete:
                message.append(
                    '\nEvery directory field is rewritten: all "cwd" values in the transcript and the '
                    "subagent files (also those from other directories, e.g. history copied by a fork) "
                    "and the working directory of the environment snapshots. Message text is not changed.\n",
                    style="dim",
                )
                if session.desktop:
                    message.append("The desktop app's record of the session is updated too.\n", style="dim")
                message.append(f"\nA backup will be made first, in:\n{BACKUP_DIR}\n", style="green")
            if session.is_active:
                message.append("\nWarning: the session was modified a moment ago – it may be open.\n", style="bold red")
            self.push_screen(Confirm(message), lambda ok: confirmed(ok, new_cwd, target))

        prompt = "New working directory of the session" + (" (complete change)" if complete else "")
        self.push_screen(TextPrompt(prompt, session.cwd), entered)

    @work(thread=True, group="move")
    def change_dir_worker(self, session: Session, new_cwd: str, target: Path, complete: bool, pinned: bool) -> None:
        old_key = str(session.path)
        backup: Path | None = None
        warnings: list[str] = []
        try:
            if complete:
                backup = backup_session(session, pinned, reason="dir-change")
            new_path = move_session(session, new_cwd, target, complete)
        except (OSError, ValueError) as e:
            self.call_from_thread(
                self.notify, f"Could not change the directory: {e}", severity="error", timeout=20
            )
            return
        if complete and session.desktop:
            try:
                set_desktop_directory(session.desktop, new_cwd)
            except (OSError, ValueError) as e:
                warnings.append(f"The desktop app's record was not updated: {e}")
        self.call_from_thread(self._dir_changed, old_key, session, new_path, new_cwd, backup, warnings)

    def _dir_changed(
        self, old_key: str, session: Session, new_path: Path, new_cwd: str, backup: Path | None, warnings: list[str]
    ) -> None:
        self.sessions.pop(old_key, None)
        session.path = new_path
        session.cwd = new_cwd
        session.cwd_exists = True
        self.sessions[str(new_path)] = session
        self._rebuild_list(str(new_path))
        text = f"Session directory: {new_cwd}"
        if backup:
            text += f"\nBackup: {backup}"
        self.notify(text, timeout=15)
        for warning in warnings:
            self.notify(warning, severity="warning", timeout=20)

    def action_delete(self) -> None:
        session = self._current()
        if session is None:
            return
        index = self.query_one("#sessions", OptionList).highlighted or 0
        cwd_shared = any(
            other.cwd == session.cwd and other.session_id != session.session_id
            for other in self.sessions.values()
        )
        scratch = None if cwd_shared else desktop_scratch_dir(session)

        def confirmed(ok: bool | None) -> None:
            if ok:
                self.notify("Deleting the session…")
                self.purge_worker(session, cwd_shared, index, self.is_pinned(session))

        message = Text()
        message.append("Permanently delete the session?\n\n", style="bold red")
        message.append(f"{session.title}\n", style=NAMED_STYLE if session.is_named else "")
        message.append(f"{session.session_id}\n\n", style="dim")
        message.append(
            "These will be deleted: the transcript (including copies in other projects), "
            "subagent files, prompt history, file-history, references in .claude.json, "
            "the desktop app entry, MCP logs and temporary files.\n",
            style="dim",
        )
        if scratch:
            message.append(f"\nAlso the desktop app's scratch working directory:\n{scratch}\n", style="yellow")
        if session.desktop:
            # The app keeps its session list in memory and writes records back to disk,
            # so a record deleted while it runs reappears (observed on Windows).
            message.append(
                "\nThis is a desktop app session. If the app is running, it will recreate its "
                "sidebar entry: close it before deleting, or delete the entry in the app "
                "with its Delete button.\n",
                style="yellow",
            )
        message.append(
            f"\nA backup will be made before deleting, in:\n{BACKUP_DIR}\n"
            "(transcript, subagent files, file-history, the app entry and history lines; "
            "without MCP logs, the scratch directory and references in .claude.json).\n",
            style="green",
        )
        if scratch:
            message.append("The scratch directory is not included in the backup.\n", style="yellow")
        if session.is_active:
            message.append("\nWarning: the session was modified a moment ago – it may be open.\n", style="bold red")
        self.push_screen(Confirm(message), confirmed)

    @work(thread=True, group="purge")
    def purge_worker(self, session: Session, cwd_shared: bool, index: int, pinned: bool) -> None:
        try:
            backup = backup_session(session, pinned)
        except (OSError, ValueError) as e:
            self.call_from_thread(
                self.notify,
                f"Deletion aborted – the backup could not be made, nothing was deleted: {e}",
                severity="error",
                timeout=20,
            )
            return
        removed, errors = purge_session(session, cwd_shared)
        self.call_from_thread(self._purged, session.session_id, index, len(removed), errors, backup)

    def _purged(self, session_id: str, index: int, removed: int, errors: list[str], backup: Path) -> None:
        for key in [k for k, s in self.sessions.items() if s.session_id == session_id]:
            del self.sessions[key]
        if session_id in self.pinned or session_id in self.archived:
            self.pinned.discard(session_id)
            self.archived.discard(session_id)
            try:
                update_settings(pinned=sorted(self.pinned), archived=sorted(self.archived))
            except (OSError, ValueError) as e:
                errors.append(f"{SETTINGS_FILE.name}: {e}")
        self._rebuild_list(fallback_index=index)
        self.notify(f"Session deleted ({removed} items). Backup: {backup}", timeout=15)
        if errors:
            self.notify("Could not delete:\n" + "\n".join(errors[:5]), severity="error", timeout=20)


def set_terminal_title(title: str, save: bool = True) -> str | None:
    """Sets the title of the terminal window or tab this program runs in.

    Textual does not touch the title, so a Windows Terminal tab would keep showing the
    shell's name ("PowerShell"). Windows: the console API, which ConPTY forwards to Windows
    Terminal as a title change. Elsewhere: xterm escape sequences, saving the previous
    title on the terminal's title stack. The title is not shown when the terminal
    profile suppresses application titles (``suppressApplicationTitle`` in Windows
    Terminal).

    Args:
        title: New title.
        save: Whether to save the current title first (non-Windows: push it on the
            title stack). Pass False when setting it again, so the stack does not grow.

    Returns:
        The previous title to pass to ``restore_terminal_title``, or None when it is
        unknown (non-Windows: the terminal restores it from its title stack).
    """
    if IS_WINDOWS:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        buffer = ctypes.create_unicode_buffer(1024)
        length = kernel32.GetConsoleTitleW(buffer, len(buffer))
        kernel32.SetConsoleTitleW(title)
        return buffer.value if length else None
    if sys.stdout.isatty():
        # CSI 22;0t pushes the current title; OSC 2 sets a new one.
        sys.stdout.write(("\x1b[22;0t" if save else "") + f"\x1b]2;{title}\x07")
        sys.stdout.flush()
    return None


def restore_terminal_title(previous: str | None) -> None:
    """Undoes ``set_terminal_title``, given the value it returned."""
    if IS_WINDOWS:
        if previous is not None:
            import ctypes

            ctypes.windll.kernel32.SetConsoleTitleW(previous)
    elif sys.stdout.isatty():
        sys.stdout.write("\x1b[23;0t")  # pops the title saved by set_terminal_title
        sys.stdout.flush()


# Opens a Terminal.app tab with Cmd+T in the window holding {tty} (this manager's tab) and
# runs {script} in it. Returns "tab", or "window:<reason>" after falling back to a new window.
# The window is found by tty because "front window" can be a phantom without tabs (seen on
# macOS 26). The command is sent only once the new tab exists: "do script" in the selected
# tab would otherwise type it into this manager.
TERMINAL_APP_TAB_SCRIPT = """\
tell application "Terminal"
activate
set targetWindow to missing value
repeat with w in windows
try
repeat with t in tabs of w
if tty of t is {tty} then set targetWindow to contents of w
end repeat
end try
end repeat
if targetWindow is missing value then
do script {script}
return "window:this terminal's window was not found"
end if
set index of targetWindow to 1
set tabCount to count of tabs of targetWindow
try
tell application "System Events" to tell process "Terminal"
set frontmost to true
keystroke "t" using command down
end tell
on error errorMessage
do script {script}
return "window:" & errorMessage
end try
repeat 30 times
if (count of tabs of targetWindow) > tabCount then
do script {script} in selected tab of targetWindow
return "tab"
end if
delay 0.1
end repeat
do script {script}
return "window:the new tab did not appear"
end tell"""


def open_in_terminal(cwd: str, command: str) -> str | None:
    """Runs a shell command, e.g. ``claude --resume <id>``, in ``cwd`` in a new tab.

    Windows: a new tab in the most recently used Windows Terminal window (``wt -w 0``),
    which is the one this manager runs in, since the user has just pressed a key there;
    ``wt`` opens a new window when none exists. Without ``wt`` a tab is impossible and a
    new console window is used. PowerShell runs with ``-NoExit``, so the tab stays open
    after the command exits.

    macOS: a new tab in the current window of iTerm2 or Terminal.app, whichever this
    manager runs in; from any other terminal, a new Terminal.app window. Terminal.app has
    no scripting command for tabs, so Cmd+T is sent through System Events, which needs
    Accessibility access for Terminal (System Settings > Privacy & Security >
    Accessibility); without it a new window is opened instead. The first launch also asks
    for permission to control the terminal app (Privacy & Security > Automation).

    Args:
        cwd: Existing directory to start in (not checked here).
        command: Command line for the shell; must come from this program, not from input.

    Returns:
        A warning to show when a tab could not be opened and a new window was used.

    Raises:
        NotImplementedError: On other platforms.
        OSError: If the terminal cannot be started.
    """
    if IS_WINDOWS:
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        args = [shell, "-NoExit", "-Command", command]
        if wt := shutil.which("wt"):
            # wt splits its command line on ";", so a literal one in the path is escaped.
            subprocess.Popen([wt, "-w", "0", "new-tab", "-d", cwd.replace(";", r"\;"), *args])
        else:
            subprocess.Popen(args, cwd=cwd, creationflags=subprocess.CREATE_NEW_CONSOLE)
    elif sys.platform == "darwin":
        # json.dumps yields a double-quoted string with backslash escapes, which is also
        # valid AppleScript string syntax (non-ASCII kept as-is, AppleScript lacks \u).
        script = json.dumps(f"cd {shlex.quote(cwd)} && {command}", ensure_ascii=False)
        if os.environ.get("TERM_PROGRAM") == "iTerm.app":
            lines = [
                'tell application "iTerm2"',
                "if (count of windows) = 0 then create window with default profile",
                "tell current window to create tab with default profile",
                f"tell current session of current window to write text {script}",
                "activate",
                "end tell",
            ]
        elif os.environ.get("TERM_PROGRAM") == "Apple_Terminal" and (tty := _own_tty()):
            applescript = TERMINAL_APP_TAB_SCRIPT.replace("{tty}", json.dumps(tty)).replace("{script}", script)
            # Run synchronously (well under a second normally) to learn whether a tab was opened.
            try:
                result = subprocess.run(
                    ["osascript", "-e", applescript], capture_output=True, text=True, timeout=15, check=False
                )
            except subprocess.TimeoutExpired as e:
                raise OSError("osascript did not respond") from e
            if result.returncode:
                raise OSError(result.stderr.strip() or f"osascript exited with code {result.returncode}")
            outcome = result.stdout.strip()
            if outcome.startswith("window:"):
                return (
                    f"Opened in a new window ({outcome.removeprefix('window:')}). For tabs, allow Terminal in "
                    "System Settings > Privacy & Security > Accessibility."
                )
            return None
        else:
            lines = [f'tell application "Terminal" to do script {script}', 'tell application "Terminal" to activate']
        subprocess.Popen(["osascript", *(arg for line in lines for arg in ("-e", line))])
    else:
        raise NotImplementedError(sys.platform)
    return None


def _own_tty() -> str | None:
    """Returns the tty this program runs in (e.g. ``/dev/ttys001``), or None."""
    for stream in (sys.__stdin__, sys.__stdout__):
        try:
            return os.ttyname(stream.fileno())  # type: ignore[union-attr]
        except (OSError, AttributeError, ValueError):
            continue
    return None


def resume_in_claude(session: Session) -> None:
    """Runs ``claude --resume <id>`` in the session's working directory and waits for it.

    Fallback for platforms where ``open_in_terminal`` cannot open a new terminal.

    Ctrl+C is ignored in this process meanwhile: the console delivers it to both
    processes, and Claude uses it to interrupt a response, not to quit.
    """
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        subprocess.run([shutil.which("claude") or "claude", "--resume", session.session_id], cwd=session.cwd)
    except OSError as e:
        print(f"Could not start Claude Code: {e}")
        input("Press Enter to return to the session list…")
    finally:
        signal.signal(signal.SIGINT, previous)


def main() -> None:
    """Entry point of the ``claudesessions`` command."""
    previous_title = set_terminal_title(APP_TITLE)
    try:
        selected: Session | None = None
        while (selected := SessionsApp(str(selected.path) if selected else None).run()) is not None:
            resume_in_claude(selected)
            # Claude Code sets its own title while it runs in this terminal.
            set_terminal_title(APP_TITLE, save=False)
    finally:
        restore_terminal_title(previous_title)
