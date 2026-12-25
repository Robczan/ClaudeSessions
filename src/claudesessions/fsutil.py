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
