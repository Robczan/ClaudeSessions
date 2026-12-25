"""User settings of this tool (``SETTINGS_FILE``): pins, archive and the new-session directory."""

import json
import os

from claudesessions.fsutil import atomic_write
from claudesessions.paths import SETTINGS_FILE

# Written for every key missing from the file at startup. An empty "default_session_dir"
# means "not configured": the new-session command then refuses to start.
DEFAULT_SETTINGS: dict[str, object] = {"pinned": [], "archived": [], "default_session_dir": ""}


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
    atomic_write(SETTINGS_FILE, json.dumps(settings, indent=2, ensure_ascii=False).encode("utf-8"))
