"""Small filesystem helpers shared by the settings and the session operations."""

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path


def atomic_write(path: Path, data: bytes) -> None:
    """Replaces a file's content via a temporary file so a crash never leaves it truncated."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def force_remove(path: Path) -> None:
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


# Files the OS file managers drop into folders on their own; they do not keep a folder alive.
OS_JUNK_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def remove_if_empty(folder: Path) -> bool:
    """Removes a folder that holds nothing but ``OS_JUNK_FILES``.

    Anything else keeps the folder in place. For project folders, which may also hold an
    empty memory, use ``memory.remove_if_unneeded``.

    Returns:
        Whether the folder was removed.

    Raises:
        OSError: If the folder cannot be listed or removed.
    """
    entries = list(folder.iterdir())
    if any(entry.name not in OS_JUNK_FILES or not entry.is_file() for entry in entries):
        return False
    for entry in entries:
        entry.unlink()
    folder.rmdir()
    return True
