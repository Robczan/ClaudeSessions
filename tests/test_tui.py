"""The dialogs that decide about project notes."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from textual.pilot import Pilot

from claudesessions import tui

SID = "22222222-0000-4000-8000-000000000001"
NOTES = {"MEMORY.md": "- [a](a.md)\n", "a.md": "note a"}


def drive(steps: Callable[[tui.SessionsApp, Pilot], Awaitable[None]], size: tuple[int, int] = (120, 45)) -> None:
    async def run() -> None:
        app = tui.SessionsApp()
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.3)
            await steps(app, pilot)

    asyncio.run(run())


async def press(pilot: Pilot, *keys: str) -> None:
    for key in keys:
        await pilot.press(key)
        await pilot.pause(0.3)


def test_cleanup_keeps_notes_by_default(root: Path, make_project) -> None:
    kept, empty = make_project(root / "gone", NOTES), make_project(root / "gone-empty", {})

    async def steps(app: tui.SessionsApp, pilot: Pilot) -> None:
        await press(pilot, "u")
        assert isinstance(app.screen, tui.CleanupDialog)
        await press(pilot, "enter")

    drive(steps)
    assert (kept / "memory" / "a.md").exists() and not empty.exists()


def test_cleanup_names_every_folder_with_notes(root: Path, make_project) -> None:
    folders = [make_project(root / f"gone{i:02}", NOTES) for i in range(20)]
    for i in range(20):
        make_project(root / f"empty{i:02}", {})

    async def steps(app: tui.SessionsApp, pilot: Pilot) -> None:
        await press(pilot, "u")
        rows = app.screen.query_one("#with-notes", tui.OptionList)
        prompts = [str(rows.get_option_at_index(i).prompt) for i in range(rows.option_count)]
        assert len(prompts) == 20
        assert all(f.name in p and "1 note" in p and "keep" in p for f, p in zip(folders, prompts))
        dialog = app.screen.query_one(".dialog").region
        assert dialog.y >= 0 and dialog.bottom <= app.size.height
        await press(pilot, "escape")

    drive(steps, size=(100, 24))
    assert all(f.exists() for f in folders)


def test_cleanup_deletes_and_moves_chosen_folders(root: Path, make_project, make_session) -> None:
    first, second = make_project(root / "gone-a", NOTES), make_project(root / "gone-b", {"b.md": "b"})
    target = make_project(root / "here", exists=True)
    make_session(root / "here", SID)

    async def steps(app: tui.SessionsApp, pilot: Pilot) -> None:
        await press(pilot, "u", "d", "down", "m")
        assert isinstance(app.screen, tui.ProjectPicker)
        await press(pilot, "enter", "enter")

    drive(steps)
    assert not first.exists() and not second.exists()
    assert (target / "memory" / "b.md").exists() and not (target / "memory" / "a.md").exists()


def test_cleanup_menu_changes_a_decision(root: Path, make_project) -> None:
    folder = make_project(root / "gone", NOTES)

    async def steps(app: tui.SessionsApp, pilot: Pilot) -> None:
        await press(pilot, "u", "space")
        assert isinstance(app.screen, tui.ActionMenu)
        await press(pilot, "down", "down", "enter")
        assert isinstance(app.screen, tui.CleanupDialog)
        await press(pilot, "k", "enter")

    drive(steps)
    assert folder.exists()


def test_delete_offers_to_keep_notes(root: Path, make_project, make_session) -> None:
    for key, kept in (("enter", True), ("d", False)):
        folder = make_project(root / f"gone-{key}", NOTES)
        path = make_session(root / f"gone-{key}", SID)

        async def steps(app: tui.SessionsApp, pilot: Pilot) -> None:
            await press(pilot, "x")
            assert isinstance(app.screen, tui.ConfirmDeleteWithNotes)
            assert "1 note" in str(app.screen.query_one(tui.Static).render())
            await press(pilot, key)
            await pilot.pause(0.5)

        drive(steps)
        assert not path.exists()
        assert folder.exists() is kept
