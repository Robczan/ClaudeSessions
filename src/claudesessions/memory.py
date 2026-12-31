"""Project memory: the notes Claude Code keeps in ``<project folder>/memory``.

The single definition of "this project has notes" lives here (see ``memory_notes``), so
moving, deleting and cleaning up all treat an empty memory folder and real notes alike.
"""

import os
import shutil
from pathlib import Path

from claudesessions.fsutil import OS_JUNK_FILES, atomic_write, force_remove
from claudesessions.paths import MAX_PROJECT_DIR_LEN, PROJECTS_DIR, project_dir_name

MEMORY_DIR_NAME = "memory"
# The index Claude Code loads at session start; the notes themselves are separate files.
MEMORY_INDEX = "MEMORY.md"


def memory_notes(memory: Path) -> list[Path]:
    """Lists the files that make up a project memory; empty when there is nothing to keep.

    A missing folder, an empty one, and one with nothing but ``OS_JUNK_FILES`` hold no notes.

    Raises:
        OSError: If a folder cannot be listed. An unreadable memory must not pass for an
            empty one, since empty ones get deleted.
    """
    if not memory.is_dir():
        return []

    def fail(error: OSError) -> None:
        raise error

    notes: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(memory, onerror=fail):
        current = Path(dirpath)
        # A linked folder is not walked into, but it is something the user would lose.
        notes += [current / name for name in dirnames if (current / name).is_symlink()]
        notes += [current / name for name in filenames if name not in OS_JUNK_FILES]
    return sorted(notes)


def describe_notes(memory: Path) -> str | None:
    """Returns the size of a project memory for the user, e.g. ``4 notes``; None without notes.

    The index is not counted, as it only lists the other files.

    Raises:
        OSError: If the memory cannot be listed.
    """
    notes = memory_notes(memory)
    if not notes:
        return None
    count = sum(note != memory / MEMORY_INDEX for note in notes)
    if not count:
        return f"only {MEMORY_INDEX}"
    return "1 note" if count == 1 else f"{count} notes"


def remove_if_unneeded(folder: Path) -> bool:
    """Removes a project folder with nothing in it but OS junk and a memory without notes.

    Returns:
        Whether the folder was removed.

    Raises:
        OSError: If the folder cannot be listed or removed.
    """
    for entry in folder.iterdir():
        junk = entry.is_file() and entry.name in OS_JUNK_FILES
        empty_memory = entry.is_dir() and entry.name == MEMORY_DIR_NAME and not memory_notes(entry)
        if not junk and not empty_memory:
            return False
    force_remove(folder)
    return True


def _memory_root(cwd: Path) -> Path:
    """Returns the directory whose project folder holds the memory of sessions in ``cwd``.

    Claude Code shares one memory across a git repository, its subdirectories and its
    worktrees; outside a repository the directory itself counts.
    """
    for directory in (cwd, *cwd.parents):
        git = directory / ".git"
        if git.is_dir():
            return directory
        if git.is_file():
            # A worktree: "gitdir: <main repository>/.git/worktrees/<name>". A submodule has
            # ".git/modules/" there instead and is a repository of its own.
            try:
                text = git.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                return directory
            git_dir = Path(os.path.normpath(directory / text.removeprefix("gitdir:").strip()))
            if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
                return git_dir.parent.parent.parent
            return directory
    return cwd


def memory_dir_for(cwd: str, project_dir: Path) -> Path:
    """Returns the memory folder Claude Code uses for sessions in ``cwd``.

    Args:
        cwd: Working directory.
        project_dir: Project folder that stores the transcripts of ``cwd``.
    """
    root = _memory_root(Path(cwd))
    name = project_dir_name(str(root))
    if root == Path(cwd) or len(name) > MAX_PROJECT_DIR_LEN:
        return project_dir / MEMORY_DIR_NAME
    return PROJECTS_DIR / name / MEMORY_DIR_NAME


def _free_name(target: Path, content: bytes) -> Path | None:
    """Returns a free ``-merged`` name next to ``target``, or None if one has ``content`` already."""
    number = 1
    while True:
        suffix = "-merged" if number == 1 else f"-merged-{number}"
        candidate = target.with_name(f"{target.stem}{suffix}{target.suffix}")
        if not candidate.exists():
            return candidate
        if candidate.read_bytes() == content:
            return None
        number += 1


def merge_memory(src: Path, dst: Path, move: bool) -> list[str]:
    """Copies or moves a project memory folder into another, merging with what is there.

    Missing files are copied. Lines of ``MEMORY.md`` that the target lacks are appended. A
    file that exists in both with different content is kept as is in the target and the
    incoming version is saved next to it with a ``-merged`` suffix, so nothing is lost.
    With ``move`` the source is removed once everything has been copied.

    Returns:
        Warnings about such conflicting files.

    Raises:
        OSError: If a file cannot be read, written or removed.
    """
    warnings: list[str] = []
    for file in memory_notes(src):
        target = dst / file.relative_to(src)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            if file.is_dir():
                shutil.copytree(file, target)
            else:
                shutil.copy2(file, target)
            continue
        if file.is_dir() or target.is_dir():
            raise FileExistsError(f"{target} already exists and cannot be merged")
        incoming = file.read_bytes()
        current = target.read_bytes()
        if incoming == current:
            continue
        if file == src / MEMORY_INDEX:
            present = set(current.decode("utf-8", "replace").splitlines())
            extra = [
                line for line in incoming.decode("utf-8", "replace").splitlines()
                if line.strip() and line not in present
            ]
            if extra:
                prefix = "" if current.endswith(b"\n") or not current else "\n"
                atomic_write(target, current + (prefix + "\n".join(extra) + "\n").encode("utf-8"))
            continue
        copy = _free_name(target, incoming)
        if copy:
            shutil.copy2(file, copy)
            warnings.append(f"memory file {target.name} differed in the new project; the moved version is {copy.name}")
    if move and src.is_dir():
        force_remove(src)
    return warnings
