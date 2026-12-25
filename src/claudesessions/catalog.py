"""The set of known sessions plus the user's pins and archive, independent of any UI.

``Catalog`` holds what a front end displays and the rules behind it: display order,
pinning and archiving (persisted in the settings file), and the checks done before a
session is opened, moved or deleted. Long-running work (scanning, moving, deleting)
stays in plain functions, so a UI can run it in a background thread and then report the
result back to the catalog on its own thread.
"""

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from claudesessions.paths import MAX_PROJECT_DIR_LEN, PROJECTS_DIR, SETTINGS_FILE, project_dir_name
from claudesessions.sessions import Session
from claudesessions.settings import DEFAULT_SETTINGS, load_settings, update_settings


class ArchivedSessionError(Exception):
    """Raised when pinning an archived session; it must be unarchived first."""


@dataclass
class Catalog:
    """Sessions keyed by transcript path, with pinned and archived session ids."""

    sessions: dict[str, Session] = field(default_factory=dict)
    pinned: set[str] = field(default_factory=set)
    archived: set[str] = field(default_factory=set)

    @classmethod
    def open(cls) -> tuple["Catalog", list[str]]:
        """Creates a catalog with pins and archive read from the settings file.

        A missing file is created and keys added in newer versions are filled in.
        Problems do not stop the start; they are returned for the UI to show.

        Returns:
            The catalog (without sessions; see ``set_sessions``) and error messages.
        """
        errors: list[str] = []
        settings: dict = {}
        can_write = True
        try:
            settings = load_settings()
        except ValueError as e:
            # Moved aside as corrupt; the defaults below start a fresh file.
            errors.append(f"Could not load settings ({SETTINGS_FILE.name}): {e}")
        except OSError as e:
            # An unreadable file may be fine on disk, so it must not be overwritten.
            can_write = False
            errors.append(f"Could not load settings ({SETTINGS_FILE.name}): {e}")
        missing = {key: value for key, value in DEFAULT_SETTINGS.items() if key not in settings}
        if missing and can_write:
            try:
                update_settings(**missing)
            except (OSError, ValueError) as e:
                errors.append(f"Could not write {SETTINGS_FILE}: {e}")
        catalog = cls(pinned=set(settings.get("pinned", [])), archived=set(settings.get("archived", [])))
        return catalog, errors

    def set_sessions(self, sessions: list[Session]) -> None:
        """Replaces the known sessions, e.g. with the result of ``scan_all``."""
        self.sessions = {str(s.path): s for s in sessions}

    def is_archived(self, session: Session) -> bool:
        return session.session_id in self.archived

    def is_pinned(self, session: Session) -> bool:
        # Archiving removes the pin; the check also covers a hand-edited settings file.
        return session.session_id in self.pinned and not self.is_archived(session)

    def toggle_pin(self, session: Session) -> None:
        """Pins or unpins a session and saves the pins; on failure nothing changes.

        Raises:
            ArchivedSessionError: If the session is archived.
            OSError, ValueError: If the settings file cannot be written.
        """
        if self.is_archived(session):
            raise ArchivedSessionError("unarchive the session before pinning it")
        pinned = self.pinned ^ {session.session_id}
        update_settings(pinned=sorted(pinned))
        self.pinned = pinned

    def toggle_archive(self, session: Session) -> None:
        """Archives or unarchives a session and saves it; on failure nothing changes.

        Archiving also removes the pin; unarchiving does not bring it back.

        Raises:
            OSError, ValueError: If the settings file cannot be written.
        """
        archived = self.archived ^ {session.session_id}
        pinned = self.pinned - archived
        update_settings(pinned=sorted(pinned), archived=sorted(archived))
        self.pinned, self.archived = pinned, archived

    def tree_order(self) -> list[tuple[Session, int]]:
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

    def resume_warnings(self, session: Session) -> list[str]:
        """Checks a session before it is opened in Claude Code.

        Returns:
            Warnings the user should confirm; empty when the session can be opened.

        Raises:
            ValueError: If the session cannot be opened at all.
        """
        if not session.cwd or not session.cwd_exists:
            raise ValueError("the session's working directory does not exist – change it first with the c key")
        if shutil.which("claude") is None:
            raise ValueError("the claude command was not found in PATH")
        warnings: list[str] = []
        if session.is_active:
            warnings.append("The session was modified a moment ago – it may already be open in another window.")
        # `claude --resume` looks for the transcript in the project folder of the current
        # directory, so a session stored elsewhere (e.g. a copied folder) will not be found.
        if PROJECTS_DIR / project_dir_name(session.cwd) != session.path.parent:
            warnings.append(
                f"The session is stored in project folder '{session.path.parent.name}', which does not "
                "match its working directory – Claude may not find it."
            )
        return warnings

    def project_dir_for(self, new_cwd: str) -> Path | None:
        """Finds the project folder Claude Code uses for ``new_cwd``.

        An existing folder whose sessions already use that directory wins; otherwise
        the name is derived like Claude Code does (every non-alphanumeric character
        becomes ``-``). Returns None when that name would be too long to derive safely.
        """
        wanted = os.path.normcase(os.path.normpath(new_cwd))
        for other in self.sessions.values():
            if other.cwd and os.path.normcase(os.path.normpath(other.cwd)) == wanted:
                return other.path.parent
        name = project_dir_name(new_cwd)
        return PROJECTS_DIR / name if len(name) <= MAX_PROJECT_DIR_LEN else None

    def move_target(self, session: Session, entered: str, complete: bool) -> tuple[str, Path] | None:
        """Validates a new working directory typed by the user.

        Returns:
            The normalized directory and its project folder, or None when there is
            nothing to do (the same directory for a plain change).

        Raises:
            ValueError: If the session has no directory, or the new one is unusable.
        """
        if not session.cwd:
            raise ValueError("this session has no recorded working directory")
        new_cwd = os.path.normpath(entered.strip('"'))
        # A complete change may keep the directory: it then unifies leftover values.
        if new_cwd == session.cwd and not complete:
            return None
        if not Path(new_cwd).is_dir():
            raise ValueError(f"the directory does not exist: {new_cwd}")
        target = self.project_dir_for(new_cwd)
        if target is None:
            raise ValueError("the path is too long to derive the project folder safely")
        return new_cwd, target

    def moved(self, old_key: str, session: Session, new_path: Path, new_cwd: str) -> None:
        """Records that a session was moved (see ``operations.change_directory``)."""
        self.sessions.pop(old_key, None)
        session.path = new_path
        session.cwd = new_cwd
        session.cwd_exists = True
        self.sessions[str(new_path)] = session

    def cwd_shared(self, session: Session) -> bool:
        """Whether another session uses the same working directory."""
        return any(
            other.cwd == session.cwd and other.session_id != session.session_id
            for other in self.sessions.values()
        )

    def forget(self, session_id: str) -> list[str]:
        """Drops a deleted session, including its pin and archive entry.

        Returns:
            Errors from saving the settings (the session is dropped regardless).
        """
        for key in [k for k, s in self.sessions.items() if s.session_id == session_id]:
            del self.sessions[key]
        if session_id not in self.pinned and session_id not in self.archived:
            return []
        self.pinned.discard(session_id)
        self.archived.discard(session_id)
        try:
            update_settings(pinned=sorted(self.pinned), archived=sorted(self.archived))
        except (OSError, ValueError) as e:
            return [f"{SETTINGS_FILE.name}: {e}"]
        return []


def default_session_dir() -> Path:
    """Returns the ``default_session_dir`` setting as an existing absolute directory.

    The file is read on every call, so the setting can change while the UI runs.

    Raises:
        ValueError: If the setting is missing, empty, not text or not a directory, or the
            settings file is corrupt.
        OSError: If the settings file cannot be read.
    """
    raw = load_settings().get("default_session_dir")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            f'the "default_session_dir" key is empty, not text, or missing. Set a directory in it in {SETTINGS_FILE}.'
        )
    # Absolute, so a terminal resolves it the same way regardless of its own cwd.
    directory = Path(os.path.abspath(os.path.expanduser(raw.strip().strip('"'))))
    if not directory.is_dir():
        raise ValueError(f'the directory from the "default_session_dir" key does not exist: {directory}')
    return directory
