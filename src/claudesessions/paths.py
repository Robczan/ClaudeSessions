"""Filesystem locations used by Claude Code, its desktop app and this tool.

Everything platform-specific about *where* data lives is decided here, once, at import.
"""

import os
import re
import sys
import tempfile
from pathlib import Path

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


# New sessions start here; created on first use (see ``catalog.new_session_dir``).
SESSIONS_HOME = Path.home() / "ClaudeSessions"
# Every deletion first copies the session here (override with CLAUDE_SESSION_BACKUP_DIR).
# It must stay outside the folders `purge_session` cleans, or the copy would be deleted too.
# On macOS the default sits in ~/ClaudeSessions, the folder that holds the session workspaces.
DEFAULT_BACKUP_DIR = Path.home() / "ClaudeSessionBackups" if IS_WINDOWS else SESSIONS_HOME / "ClaudeSessionBackups"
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


# Claude Code shortens very long project directory names in a way this tool does not
# replicate, so moving a session to such a path is refused instead of guessed.
MAX_PROJECT_DIR_LEN = 200

NON_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]")


def project_dir_name(cwd: str) -> str:
    """Returns the project folder name Claude Code derives from a working directory."""
    return NON_ALNUM_RE.sub("-", cwd)
