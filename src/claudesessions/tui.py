"""Interactive browser for Claude Code sessions stored as JSONL transcripts.

Lists every session under ``~/.claude/projects`` (or ``$CLAUDE_CONFIG_DIR/projects``)
in a split view: the session list on the left, the selected transcript on the right.
Sessions renamed by the user are shown in white, unnamed ones in dark grey. Pinned
sessions are marked with ★ and listed first. Archived sessions are shown as a single grey
entry (one-line title and date) at the very bottom; archiving removes the pin. Settings
live in ``SETTINGS_FILE`` (created at startup when missing, missing keys are added):
``pinned`` and ``archived`` are lists of session ids. Pins and archives are not
synchronized with the Claude desktop app.

Actions are offered by a right-click menu on a session (m, or Shift+F10, opens it from the
keyboard); there is no key legend at the bottom, but every action keeps its key, which the
menu shows next to it.

Keys: Up/Down navigate, Enter (or a double click) resumes the session in Claude Code in
a new terminal tab (see ``open_in_terminal``), n starts a new session in
``~/ClaudeSessions`` (created when missing), p (or f) pins or unpins, a archives or unarchives,
r renames, c changes the session's working directory, C (Shift+C) changes it completely,
rewriting every directory field after a backup (see ``move_session``), Delete, Backspace
(the Mac "delete" key) or x permanently removes the session together with every local
trace of it (see ``purge_session``), u removes unneeded project folders and offers to move
or delete notes left without a project (see ``cleanup``), F5 rescans, Tab switches focus between the list and
the preview, q quits.

Runs on macOS and Windows. Installed as a uv tool, it provides the ``claudesessions``
command (see ``main``).

This module is the Textual front end only; the logic lives in UI-independent modules:
``sessions`` (reading), ``catalog`` (state and rules), ``operations`` (rename, move),
``purge`` (backup, delete), ``cleanup`` (unneeded project folders) and ``terminal``
(opening Claude Code).
"""

import shutil
import sys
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

from claudesessions.catalog import ArchivedSessionError, Catalog, new_session_dir
from claudesessions.cleanup import CleanupCandidate, CleanupResult, clean_up, find_cleanup_candidates
from claudesessions.memory import describe_notes
from claudesessions.operations import change_directory, memory_plan, rename_session
from claudesessions.paths import BACKUP_DIR, IS_WINDOWS, PROJECTS_DIR
from claudesessions.purge import delete_session, desktop_scratch_dir, orphaned_memory
from claudesessions.sessions import Session, load_transcript, scan_all
from claudesessions.terminal import open_in_terminal, restore_terminal_title, resume_in_claude, set_terminal_title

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
PREVIEW_MAX_CHARS = 4000
# Folders without notes listed by name in the clean-up dialog; the rest are only counted.
CLEANUP_MAX_LISTED = 15


def format_size(size: int) -> str:
    """Formats a byte count with a binary unit, e.g. ``1.4 MB``."""
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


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


class ConfirmDeleteWithNotes(ModalScreen[str | None]):
    """Confirms deleting a session whose project notes nothing would read afterwards.

    Dismisses with "keep" (delete the session, keep the notes), "delete" (delete both)
    or None when cancelled.
    """

    BINDINGS = [
        Binding("enter", "answer('keep')", "Keep notes", priority=True),
        Binding("d", "answer('delete')", "Delete notes"),
        Binding("n", "answer('')", "No"),
        Binding("escape", "answer('')", "No", show=False),
    ]

    def __init__(self, message: Text) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self._message)
            yield Label("Enter – delete, keep the notes   d – delete the notes too   Esc / n – no", classes="hint")

    def action_answer(self, value: str) -> None:
        self.dismiss(value or None)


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
    ("cleanup", "Clean up projects", "u"),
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


class ProjectPicker(ModalScreen[str | None]):
    """List of projects to choose from; dismisses with the chosen project folder or None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, projects: list[tuple[str, str]]) -> None:
        """Args: title: heading; projects: (project folder, label) pairs."""
        super().__init__()
        self._title = title
        self._projects = projects

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title")
            yield OptionList(*(Option(Text(label), id=folder) for folder, label in self._projects))
            yield Label("Enter – choose   Esc – cancel", classes="hint")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class CleanupDialog(ModalScreen[dict[str, str | None] | None]):
    """Clean-up confirmation that lets the user decide about every folder with notes.

    Dismisses with None when cancelled, otherwise with the folders to act on: folder name
    -> project folder to move its notes to, or None to delete it. Folders absent from the
    result are kept, which is the default.
    """

    BINDINGS = [
        Binding("enter", "apply", "Apply", priority=True),
        Binding("space", "choose", "Choose"),
        Binding("k", "keep", "Keep"),
        Binding("m", "move", "Move"),
        Binding("d", "remove", "Delete"),
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self, message: Text, with_notes: list[CleanupCandidate], projects: list[tuple[str, str]]
    ) -> None:
        """Args: message: about the other folders; projects: see ``ProjectPicker``."""
        super().__init__()
        self._message = message
        self._with_notes = with_notes
        self._projects = projects
        self._decisions: dict[str, str | None] = {}

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(f"Folders with notes ({len(self._with_notes)})", classes="dialog-title")
            yield Static(
                Text("Their directories no longer exist, so Claude Code does not read these notes.", style="dim")
            )
            yield OptionList(*(Option(self._row(c), id=c.folder.name) for c in self._with_notes), id="with-notes")
            yield Label("k – keep   m – move to another project   d – delete   Space / click – choose", classes="hint")
            with VerticalScroll(id="cleanup-rest"):
                yield Static(self._message)
            yield Label("Enter – apply   Esc – cancel", classes="hint")

    def on_mount(self) -> None:
        self.query_one("#with-notes", OptionList).focus()

    def _row(self, candidate: CleanupCandidate) -> Text:
        name = candidate.folder.name
        if name not in self._decisions:
            state, style = "keep", "bold green"
        elif target := self._decisions[name]:
            state, style = f"move to {dict(self._projects)[target]}", "bold yellow"
        else:
            state, style = "delete", "bold red"
        return Text.assemble((name, NAMED_STYLE), (f"  {candidate.notes}\n", "dim"), "  → ", (state, style))

    def _highlighted(self) -> CleanupCandidate | None:
        index = self.query_one("#with-notes", OptionList).highlighted
        return None if index is None else self._with_notes[index]

    def _refresh_row(self, candidate: CleanupCandidate) -> None:
        self.query_one("#with-notes", OptionList).replace_option_prompt(candidate.folder.name, self._row(candidate))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """A click on a row; Enter is taken by the dialog itself."""
        event.stop()
        self.action_choose()

    def action_choose(self) -> None:
        if self._highlighted() is None:
            return
        actions = {"keep": self.action_keep, "move": self.action_move, "delete": self.action_remove}
        items: list[tuple[str, str, str] | None] = [
            ("keep", "Keep", "k"), ("move", "Move to another project", "m"), ("delete", "Delete", "d"),
        ]
        self.app.push_screen(ActionMenu(items, None, None), lambda chosen: actions[chosen]() if chosen else None)

    def action_keep(self) -> None:
        if candidate := self._highlighted():
            self._decisions.pop(candidate.folder.name, None)
            self._refresh_row(candidate)

    def action_remove(self) -> None:
        if candidate := self._highlighted():
            self._decisions[candidate.folder.name] = None
            self._refresh_row(candidate)

    def action_move(self) -> None:
        candidate = self._highlighted()
        if candidate is None:
            return
        if not self._projects:
            self.notify("There is no project to move the notes to.", severity="warning")
            return

        def picked(folder: str | None) -> None:
            if folder:
                self._decisions[candidate.folder.name] = folder
                self._refresh_row(candidate)

        self.app.push_screen(ProjectPicker(f"Move the notes of {candidate.folder.name} to:", self._projects), picked)

    def action_apply(self) -> None:
        self.dismiss(self._decisions)

    def action_cancel(self) -> None:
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
    TextPrompt, Confirm, ConfirmDeleteWithNotes, ProjectPicker, CleanupDialog { align: center middle; }
    /* Only box-drawing borders (round): macOS Terminal.app draws the block glyphs of the
       "tall" and "thick" styles (▊ ▎ █) from the font, leaving gaps between rows. */
    .dialog { width: 90; max-width: 95%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; background: $surface; }
    Input { border: round $border-blurred; }
    Input:focus { border: round $border; }
    .dialog OptionList, .dialog OptionList:focus { border: round $border-blurred; max-height: 30vh; }
    #cleanup-rest { height: auto; max-height: 20vh; margin-top: 1; }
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
        Binding("u", "cleanup", "Clean up projects"),
        Binding("f5", "rescan", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]
    # Actions that must not fire underneath an open dialog.
    MAIN_ACTIONS = {
        "open_session", "new_session", "toggle_pin", "toggle_archive", "rename", "change_dir",
        "change_dir_full", "delete", "cleanup", "rescan", "quit",
    }

    def __init__(self, select_key: str | None = None) -> None:
        super().__init__()
        self.catalog, self._startup_errors = Catalog.open()
        # Entry width the list was last wrapped for; a resize to another width re-wraps it.
        self._entry_width_used = 0
        # Doubles as the session to re-select after the first scan.
        self._preview_key = select_key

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
        session = self.catalog.sessions.get(event.option.id or "")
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
        if session is not None and self.catalog.is_pinned(session):
            relabelled["toggle_pin"] = "Unpin"
        if session is not None and self.catalog.is_archived(session):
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
        try:
            warnings = self.catalog.resume_warnings(session)
        except ValueError as e:
            self.notify(f"Cannot open the session: {e}.", severity="error")
            return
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
            open_in_terminal(session.cwd or str(Path.home()), f"claude --resume {session.session_id}")
        except NotImplementedError:
            self.exit(session)
        except OSError as e:
            self.notify(f"Could not open a new tab: {e}", severity="error")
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
        self.catalog.set_sessions(sessions)
        if not sessions:
            self.query_one("#preview", Static).update(f"No sessions found in {PROJECTS_DIR}")
        self._rebuild_list(select_key)

    def _rebuild_list(self, select_key: str | None = None, fallback_index: int = 0) -> None:
        """Redraws the list in tree order and restores the highlight."""
        option_list = self.query_one("#sessions", OptionList)
        tree = self.catalog.tree_order()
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
                s, depth, self.catalog.is_pinned(s), width, self.console, self.catalog.is_archived(s)
            )
            entries.append(Option(prompt, id=k))
            entries.append(None)
        option_list.add_options(entries)
        pinned = sum(self.catalog.is_pinned(s) for s in ordered)
        archived = sum(self.catalog.is_archived(s) for s in ordered)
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
        if not self.catalog.sessions or self._entry_width() == self._entry_width_used:
            return
        highlighted = option_list.highlighted
        selected = (
            option_list.get_option_at_index(highlighted).id if highlighted is not None else None
        )
        self._rebuild_list(selected, fallback_index=highlighted or 0)

    def _current(self) -> Session | None:
        option_list = self.query_one("#sessions", OptionList)
        if option_list.highlighted is None:
            return None
        return self.catalog.sessions.get(option_list.get_option_at_index(option_list.highlighted).id or "")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        key = event.option.id
        if key in self.catalog.sessions:
            self._preview_key = key
            self.load_preview(self.catalog.sessions[key])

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
                session, entries, total, self.catalog.is_pinned(session), self.catalog.is_archived(session)
            )
        self.call_from_thread(self._show_preview, str(session.path), text)

    def _show_preview(self, key: str, text: Text) -> None:
        # A slower worker for a previously highlighted session must not overwrite the view.
        if key != self._preview_key:
            return
        self.query_one("#preview", Static).update(text)
        self.query_one("#preview-pane", VerticalScroll).scroll_home(animate=False)

    def action_toggle_pin(self) -> None:
        """Pins or unpins the highlighted session."""
        session = self._current()
        if session is None:
            return
        try:
            self.catalog.toggle_pin(session)
        except ArchivedSessionError:
            self.notify("Unarchive the session before pinning it.", severity="warning")
            return
        except (OSError, ValueError) as e:
            self.notify(f"Could not save the pinned sessions: {e}", severity="error")
            return
        self._rebuild_list(str(session.path))

    def action_toggle_archive(self) -> None:
        """Archives or unarchives the highlighted session (archiving removes the pin)."""
        session = self._current()
        if session is None:
            return
        try:
            self.catalog.toggle_archive(session)
        except (OSError, ValueError) as e:
            self.notify(f"Could not save the archived sessions: {e}", severity="error")
            return
        self._rebuild_list(str(session.path))

    def action_new_session(self) -> None:
        """Starts a new Claude Code session in ``SESSIONS_HOME``, creating it when missing."""
        if shutil.which("claude") is None:
            self.notify("The claude command was not found in PATH.", severity="error")
            return
        try:
            directory = new_session_dir()
        except OSError as e:
            self.notify(f"New session not started: could not create the directory: {e}", severity="error", timeout=20)
            return
        try:
            open_in_terminal(str(directory), "claude")
        except NotImplementedError:
            self.notify("Opening a new tab is not supported on this system.", severity="error")
        except OSError as e:
            self.notify(f"Could not open a new tab: {e}", severity="error")
        else:
            self.notify(f"Started a new session in: {directory}")

    def action_cleanup(self) -> None:
        """Looks for unneeded project folders and offers to remove them (see ``cleanup``)."""
        self.notify("Looking for unneeded project folders…")
        self.cleanup_scan_worker()

    @work(thread=True, exclusive=True, group="cleanup")
    def cleanup_scan_worker(self) -> None:
        candidates = find_cleanup_candidates()
        self.call_from_thread(self._confirm_cleanup, candidates)

    def _confirm_cleanup(self, candidates: list[CleanupCandidate]) -> None:
        if not candidates:
            self.notify(f"Nothing to clean up in {PROJECTS_DIR}.")
            return
        with_notes = [c for c in candidates if c.notes]
        unneeded = [c for c in candidates if not c.notes]
        message = Text()
        if unneeded:
            message.append(f"Remove {len(unneeded)} project folder(s) without sessions and notes?\n\n", style="bold")
            message.append(f"From {PROJECTS_DIR}:\n", style="dim")
            for candidate in unneeded[:CLEANUP_MAX_LISTED]:
                message.append(f"  {candidate.folder.name}", style=NAMED_STYLE)
                message.append(f"  – {candidate.reason}\n", style="dim")
            if len(unneeded) > CLEANUP_MAX_LISTED:
                message.append(f"  … and {len(unneeded) - CLEANUP_MAX_LISTED} more\n", style="dim")
        else:
            message.append("There are no other folders to remove.\n", style="dim")
        message.append(f"\nA backup will be made first, in:\n{BACKUP_DIR}\n", style="green")

        def decided(decisions: dict[str, str | None] | None) -> None:
            if decisions is None:
                return
            remove = unneeded + [c for c in with_notes if c.folder.name in decisions and not decisions[c.folder.name]]
            move = [(c, Path(target)) for c in with_notes if (target := decisions.get(c.folder.name))]
            if not remove and not move:
                self.notify("Nothing removed; the folders with notes were kept.")
                return
            self.cleanup_worker(remove, move)

        if with_notes:
            self.push_screen(CleanupDialog(message, with_notes, self._projects()), decided)
        else:
            self.push_screen(Confirm(message), lambda ok: decided({}) if ok else None)

    def _projects(self) -> list[tuple[str, str]]:
        """Lists projects with sessions in an existing directory, most recently used first.

        Returns:
            (project folder, working directory) pairs.
        """
        projects: dict[str, str] = {}
        for session in sorted(self.catalog.sessions.values(), key=lambda s: s.last_used, reverse=True):
            if session.cwd and session.cwd_exists:
                projects.setdefault(str(session.path.parent), session.cwd)
        return list(projects.items())

    @work(thread=True, exclusive=True, group="cleanup")
    def cleanup_worker(self, remove: list[CleanupCandidate], move: list[tuple[CleanupCandidate, Path]]) -> None:
        try:
            result = clean_up(remove, move)
        except (OSError, ValueError) as e:
            self.call_from_thread(
                self.notify, f"Clean-up aborted, nothing was removed: {e}", severity="error", timeout=20,
            )
            return
        self.call_from_thread(self._cleaned_up, result)

    def _cleaned_up(self, result: CleanupResult) -> None:
        text = f"Removed {len(result.removed)} project folder(s)."
        if result.moved:
            text += f"\nNotes moved from: {', '.join(result.moved)}"
        if result.backup:
            text += f"\nBackup: {result.backup}"
        self.notify(text, timeout=15)
        if result.skipped:
            self.notify(
                "Kept, because they changed in the meantime: " + ", ".join(result.skipped), severity="warning", timeout=20
            )
        for warning in result.warnings:
            self.notify(warning, severity="warning", timeout=20)
        if result.errors:
            self.notify("Could not clean up:\n" + "\n".join(result.errors[:5]), severity="error", timeout=20)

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
                rename_session(session, value)
            except (OSError, ValueError) as e:
                self.notify(f"Could not rename the session: {e}", severity="error")
                return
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
        pinned = self.catalog.is_pinned(session)

        def confirmed(ok: bool | None, new_cwd: str, target: Path) -> None:
            if ok:
                self.notify("Changing the directory…")
                self.change_dir_worker(session, new_cwd, target, complete, pinned)

        def entered(value: str | None) -> None:
            if not value:
                return
            try:
                checked = self.catalog.move_target(session, value, complete)
            except ValueError as e:
                self.notify(f"Cannot change the directory: {e}.", severity="error")
                return
            if checked is None:
                return
            new_cwd, target = checked
            try:
                plan = memory_plan(session, new_cwd, target)
            except OSError as e:
                self.notify(f"Cannot change the directory: the project memory is unreadable: {e}", severity="error")
                return
            message = Text()
            question = "Change the session's working directory completely?" if complete else "Change the session's working directory?"
            message.append(f"{question}\n\n", style="bold")
            message.append(f"{session.title}\n\n")
            message.append(f"from: {session.cwd}\nto:   {new_cwd}\n\n")
            message.append(f"Session files will be moved to: {target}\n", style="dim")
            if plan:
                message.append(f"Project memory will be {plan}.\n", style="yellow")
            message.append(
                "The memory folder named in the session's saved instructions is updated.\n", style="dim"
            )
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
        try:
            new_path, backup, notes, warnings = change_directory(session, new_cwd, target, complete, pinned)
        except (OSError, ValueError) as e:
            self.call_from_thread(
                self.notify, f"Could not change the directory: {e}", severity="error", timeout=20
            )
            return
        self.call_from_thread(self._dir_changed, old_key, session, new_path, new_cwd, backup, notes, warnings)

    def _dir_changed(
        self,
        old_key: str,
        session: Session,
        new_path: Path,
        new_cwd: str,
        backup: Path | None,
        notes: list[str],
        warnings: list[str],
    ) -> None:
        self.catalog.moved(old_key, session, new_path, new_cwd)
        self._rebuild_list(str(new_path))
        text = "\n".join([f"Session directory: {new_cwd}", *notes])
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
        cwd_shared = self.catalog.cwd_shared(session)
        scratch = None if cwd_shared else desktop_scratch_dir(session)
        try:
            memory = orphaned_memory(session)
            notes = describe_notes(memory) if memory else None
        except OSError as e:
            self.notify(f"Cannot delete the session: its project folder is unreadable: {e}", severity="error")
            return

        def confirmed(ok: bool | None, delete_notes: bool = False) -> None:
            if ok:
                self.notify("Deleting the session…")
                self.purge_worker(session, cwd_shared, index, self.catalog.is_pinned(session), delete_notes)

        message = Text()
        message.append("Permanently delete the session?\n\n", style="bold red")
        message.append(f"{session.title}\n", style=NAMED_STYLE if session.is_named else "")
        message.append(f"{session.session_id}\n\n", style="dim")
        message.append(
            "These will be deleted: the transcript (including copies in other projects), "
            "subagent files, prompt history, file-history, references in .claude.json, "
            "the desktop app entry, MCP logs and temporary files. The project folder goes "
            "too once nothing else is left in it (project notes keep it).\n",
            style="dim",
        )
        if scratch:
            message.append(f"\nAlso the desktop app's scratch working directory:\n{scratch}\n", style="yellow")
        if memory:
            message.append(f"\nThis project has a memory with {notes}:\n{memory}\n", style="bold yellow")
            message.append(
                "Its directory no longer exists and no other session uses it, so Claude Code will not "
                "read these notes again. They are kept unless you choose to delete them too (they are "
                "then included in the backup). Clean up projects can move them to another project later.\n",
                style="yellow",
            )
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
        if memory:
            self.push_screen(ConfirmDeleteWithNotes(message), lambda answer: confirmed(bool(answer), answer == "delete"))
        else:
            self.push_screen(Confirm(message), confirmed)

    @work(thread=True, group="purge")
    def purge_worker(
        self, session: Session, cwd_shared: bool, index: int, pinned: bool, delete_notes: bool
    ) -> None:
        try:
            backup, removed, errors = delete_session(session, cwd_shared, pinned, delete_notes)
        except (OSError, ValueError) as e:
            self.call_from_thread(
                self.notify,
                f"Deletion aborted – the backup could not be made, nothing was deleted: {e}",
                severity="error",
                timeout=20,
            )
            return
        self.call_from_thread(self._purged, session.session_id, index, len(removed), errors, backup)

    def _purged(self, session_id: str, index: int, removed: int, errors: list[str], backup: Path) -> None:
        errors += self.catalog.forget(session_id)
        self._rebuild_list(fallback_index=index)
        self.notify(f"Session deleted ({removed} items). Backup: {backup}", timeout=15)
        if errors:
            self.notify("Could not delete:\n" + "\n".join(errors[:5]), severity="error", timeout=20)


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
