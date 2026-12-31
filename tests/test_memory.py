"""Project notes must survive moving, deleting and cleaning up."""

import json
from pathlib import Path

import pytest
from conftest import age

from claudesessions import cleanup
from claudesessions.catalog import Catalog
from claudesessions.cleanup import clean_up, find_cleanup_candidates
from claudesessions.memory import describe_notes, memory_dir_for, merge_memory
from claudesessions.operations import change_directory
from claudesessions.paths import PROJECTS_DIR, project_dir_name
from claudesessions.purge import delete_session, orphaned_memory
from claudesessions.sessions import Session, scan_all

SID = "11111111-0000-4000-8000-000000000001"
SID2 = "11111111-0000-4000-8000-000000000002"
NOTES = {"MEMORY.md": "- [a](a.md)\n", "a.md": "note a"}


def session(sid: str = SID) -> Session:
    return next(s for s in scan_all() if s.session_id == sid)


def move(new_cwd: Path, complete: bool = False, sid: str = SID) -> tuple[Path, Path | None, list[str], list[str]]:
    catalog = Catalog()
    catalog.set_sessions(scan_all())
    moved = session(sid)
    cwd, target = catalog.move_target(moved, str(new_cwd), complete)  # type: ignore[misc]
    return change_directory(moved, cwd, target, complete, False)


def saved_prompt(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8").splitlines()[0])["attachment"]["systemPrompt"][1]


def names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


# --- what counts as notes


def test_describe_notes(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    assert describe_notes(memory) is None
    memory.mkdir()
    (memory / ".DS_Store").write_text("x")
    (memory / "sub").mkdir()
    (memory / "sub" / ".DS_Store").write_text("x")
    assert describe_notes(memory) is None
    (memory / "MEMORY.md").write_text("- x")
    assert describe_notes(memory) == "only MEMORY.md"
    (memory / "sub" / "a.md").write_text("x")
    assert describe_notes(memory) == "1 note"


def test_unreadable_memory_is_not_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(path: object) -> None:
        raise PermissionError(path)

    monkeypatch.setattr("os.scandir", refuse)
    with pytest.raises(PermissionError):
        describe_notes(tmp_path)


# --- clean-up


def test_cleanup_reports_notes_separately_and_keeps_them(root: Path, make_project) -> None:
    kept = make_project(root / "gone", NOTES)
    empty = make_project(root / "gone-empty", {})
    junk = make_project(root / "gone-junk", {".DS_Store": "x"})
    candidates = find_cleanup_candidates()
    assert {c.folder: c.notes for c in candidates} == {kept: "1 note", empty: None, junk: None}
    result = clean_up([c for c in candidates if not c.notes], [])
    assert sorted(result.removed) == sorted([empty.name, junk.name])
    assert names(kept / "memory") == ["MEMORY.md", "a.md"]


def test_cleanup_ignores_notes_of_existing_directory(root: Path, make_project) -> None:
    make_project(root / "here", NOTES, exists=True)
    assert find_cleanup_candidates() == []


def test_cleanup_deletes_notes_only_when_told_and_backs_them_up(root: Path, make_project) -> None:
    folder = make_project(root / "gone", NOTES)
    result = clean_up(find_cleanup_candidates(), [])
    assert not folder.exists()
    assert (result.backup / "projects" / folder.name / "memory" / "a.md").read_text() == "note a"


def test_cleanup_skips_folder_that_gained_notes(root: Path, make_project) -> None:
    folder = make_project(root / "gone", {})
    candidates = find_cleanup_candidates()
    (folder / "memory" / "late.md").write_text("late")
    result = clean_up(candidates, [])
    assert result.skipped == [folder.name] and result.backup is None
    assert (folder / "memory" / "late.md").exists()


def test_cleanup_moves_notes_and_merges_indexes(root: Path, make_project) -> None:
    old = make_project(root / "gone", {"MEMORY.md": "- common\n- old\n", "a.md": "old a", "b.md": "b"})
    new = make_project(root / "here", {"MEMORY.md": "- common\n- new", "a.md": "new a"}, exists=True)
    result = clean_up([], [(find_cleanup_candidates()[0], new)])
    assert not old.exists() and result.moved == [old.name] and not result.errors
    memory = new / "memory"
    assert (memory / "MEMORY.md").read_text() == "- common\n- new\n- old\n"
    assert (memory / "a.md").read_text() == "new a"
    assert (memory / "a-merged.md").read_text() == "old a"
    assert (memory / "b.md").read_text() == "b"
    assert len(result.warnings) == 1
    saved = result.backup / "projects"
    assert (saved / old.name / "memory" / "a.md").read_text() == "old a"
    assert (saved / new.name / "memory" / "MEMORY.md").read_text() == "- common\n- new"


def test_cleanup_keeps_folder_when_moving_fails(root: Path, make_project, monkeypatch: pytest.MonkeyPatch) -> None:
    old = make_project(root / "gone", NOTES)
    new = make_project(root / "here", exists=True)

    def fail(*args: object, **kwargs: object) -> list[str]:
        raise OSError("disk full")

    monkeypatch.setattr(cleanup, "merge_memory", fail)
    result = clean_up([], [(find_cleanup_candidates()[0], new)])
    assert result.errors and not result.removed
    assert (old / "memory" / "a.md").exists()


def test_cleanup_refuses_to_move_notes_into_a_removed_folder(root: Path, make_project) -> None:
    make_project(root / "gone-a", NOTES)
    make_project(root / "gone-b", {})
    with_notes, empty = find_cleanup_candidates()
    with pytest.raises(ValueError):
        clean_up([empty], [(with_notes, empty.folder)])


def test_merging_twice_adds_nothing(tmp_path: Path) -> None:
    for name, text in (("src", "one"), ("dst", "two")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.md").write_text(text)
    merge_memory(tmp_path / "src", tmp_path / "dst", move=False)
    merge_memory(tmp_path / "src", tmp_path / "dst", move=False)
    assert names(tmp_path / "dst") == ["a-merged.md", "a.md"]


# --- changing the directory


@pytest.mark.parametrize("complete", [False, True])
def test_move_updates_saved_instructions_and_carries_notes(
    root: Path, make_project, make_session, complete: bool
) -> None:
    old = make_project(root / "old", NOTES)
    make_session(root / "old", SID)
    (root / "new").mkdir()
    path, _, _, warnings = move(root / "new", complete)
    assert not old.exists() and not warnings
    assert names(path.parent / "memory") == ["MEMORY.md", "a.md"]
    assert f"`{path.parent / 'memory'}" in saved_prompt(path)
    # The conversation itself is history and keeps the old path.
    assert str(old / "memory") in json.loads(path.read_text().splitlines()[1])["message"]["content"]


def test_only_the_memory_path_changes_in_saved_instructions(root: Path, make_session) -> None:
    path = make_session(root / "old", SID)
    before = path.read_text()
    (root / "new").mkdir()
    new_path, *_ = move(root / "new")
    old_memory, new_memory = PROJECTS_DIR / path.parent.name / "memory", new_path.parent / "memory"
    expected = saved_prompt_from(before).replace(str(old_memory), str(new_memory))
    assert saved_prompt(new_path) == expected


def saved_prompt_from(text: str) -> str:
    return json.loads(text.splitlines()[0])["attachment"]["systemPrompt"][1]


def test_repeating_full_change_repairs_a_session_moved_earlier(root: Path, make_project, make_session) -> None:
    """The reported case: notes written to the old project after the session had moved."""
    stale = make_project(root / "gone", NOTES)
    # Its own memory is both the old and the new one here, and must be backed up once.
    make_project(root / "here", {"own.md": "own"}, exists=True)
    path = make_session(root / "here", SID, memory_of=root / "gone")
    assert str(stale / "memory") in saved_prompt(path)
    new_path, backup, _, warnings = move(root / "here", complete=True)
    assert new_path == path and backup
    assert (backup / "projects" / path.parent.name / "memory" / "own.md").read_text() == "own"
    assert names(path.parent / "memory") == ["own.md"]
    assert str(path.parent / "memory") in saved_prompt(path)
    assert str(stale / "memory") not in saved_prompt(path)
    assert any(str(stale) in w and "1 note" in w for w in warnings)
    assert [c.notes for c in find_cleanup_candidates()] == ["1 note"]


def test_notes_are_copied_when_another_session_stays(root: Path, make_project, make_session) -> None:
    old = make_project(root / "old", NOTES, exists=True)
    make_session(root / "old", SID)
    make_session(root / "old", SID2)
    (root / "new").mkdir()
    path, *_ = move(root / "new")
    assert names(old / "memory") == names(path.parent / "memory") == ["MEMORY.md", "a.md"]


def test_memory_of_a_repository_is_shared(root: Path) -> None:
    repo, sub, tree = root / "repo", root / "repo" / "pkg", root / "tree"
    (repo / ".git" / "worktrees" / "tree").mkdir(parents=True)
    sub.mkdir()
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {repo / '.git' / 'worktrees' / 'tree'}\n")
    shared = PROJECTS_DIR / project_dir_name(str(repo)) / "memory"
    for cwd in (repo, sub, tree):
        project = PROJECTS_DIR / project_dir_name(str(cwd))
        assert memory_dir_for(str(cwd), project) == shared
    plain = root / "plain"
    assert memory_dir_for(str(plain), PROJECTS_DIR / "x") == PROJECTS_DIR / "x" / "memory"


# --- deleting a session


def test_deleting_last_session_keeps_notes_by_default(root: Path, make_project, make_session) -> None:
    folder = make_project(root / "gone", NOTES)
    make_session(root / "gone", SID)
    assert orphaned_memory(session()) == folder / "memory"
    _, _, errors = delete_session(session(), False, False)
    assert not errors and names(folder) == ["memory"]
    age(folder)
    candidates = find_cleanup_candidates()
    clean_up([c for c in candidates if not c.notes], [])
    assert (folder / "memory" / "a.md").exists()


def test_deleting_notes_with_the_session_backs_them_up(root: Path, make_project, make_session) -> None:
    folder = make_project(root / "gone", NOTES)
    make_session(root / "gone", SID)
    backup, _, errors = delete_session(session(), False, False, delete_notes=True)
    assert not errors and not folder.exists()
    assert (backup / "projects" / folder.name / "memory" / "a.md").exists()


def test_deleting_last_session_drops_empty_memory(root: Path, make_project, make_session) -> None:
    folder = make_project(root / "gone", {".DS_Store": "x"})
    make_session(root / "gone", SID)
    assert orphaned_memory(session()) is None
    delete_session(session(), False, False)
    assert not folder.exists()


def test_notes_of_existing_directory_are_not_offered_for_deletion(root: Path, make_project, make_session) -> None:
    folder = make_project(root / "here", NOTES, exists=True)
    make_session(root / "here", SID)
    assert orphaned_memory(session()) is None
    delete_session(session(), False, False, delete_notes=True)
    assert names(folder) == ["memory"]
