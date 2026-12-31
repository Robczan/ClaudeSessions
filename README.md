# claudesessions

A terminal browser and manager for [Claude Code](https://claude.com/claude-code) sessions.

It lists every session stored under `~/.claude/projects` in a split view: the session list
on the left, the selected conversation on the right. From there you can resume a session
in a new terminal tab and pin, archive, rename, move or permanently delete it.

Runs on macOS and Windows.

## Features

- **Session list**: newest first. Pinned sessions (★) are at the top and archived ones at
  the bottom. Side chats from the Claude desktop app are nested under their parent chat.
  Sessions you named are shown in white, auto-titled ones in grey, and a green dot marks a
  session that was modified in the last two minutes.
- **Preview**: metadata (id, directory, project folder, size, last use) followed by the
  conversation.
- **Resume**: opens `claude --resume <id>` in the session's working directory, in a new
  terminal tab.
- **Rename**: works the same way as Claude Code's `/rename`, and also renames the session
  in the desktop app.
- **Change directory**: points a session at a new working directory and moves its files to
  the matching project folder, so `claude --resume` finds them there. There are two modes;
  see [Changing the working directory](#changing-the-working-directory).
- **Delete**: removes the session and every local trace of it. Before anything is deleted,
  a backup is made.
- **Clean up**: removes project folders under `~/.claude/projects` that no longer serve
  anything, and lets you move or delete notes left without a project; see [Cleaning up project folders](#cleaning-up-project-folders).
- **New session**: starts `claude` in `~/ClaudeSessions`, creating the directory if it
  does not exist.

## Installation

Requirements: [uv](https://docs.astral.sh/uv/) and Git. uv downloads Python 3.13
automatically if needed.

### macOS

```sh
brew install uv            # or: curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install git+https://github.com/Robczan/ClaudeSessions.git
uv tool update-shell       # only if ~/.local/bin is not on PATH yet
```

### Windows (PowerShell)

```powershell
winget install astral-sh.uv
winget install Git.Git
# reopen the terminal, then:
uv tool install git+https://github.com/Robczan/ClaudeSessions.git
uv tool update-shell       # then reopen the terminal
```

### Updating and removing

```sh
uv tool upgrade claudesessions                 # latest commit on main
uv tool install --reinstall git+https://github.com/Robczan/ClaudeSessions.git@v0.3.0   # a specific version
uv tool uninstall claudesessions
```

Settings and backups live outside the tool's environment, so they survive upgrades and
uninstalling.

## Usage

```sh
claudesessions
```

Actions are available from the right-click menu on a session, or with the keyboard:

| Key | Action |
|---|---|
| `↑` / `↓` | Navigate |
| `Enter`, double click | Open the session in Claude Code (new tab) |
| `m`, `Shift+F10`, right click | Action menu |
| `n` | New session in `~/ClaudeSessions` (created if missing) |
| `u` | Clean up project folders (asks first) |
| `p` or `f` | Pin / unpin |
| `a` | Archive / unarchive (archiving removes the pin) |
| `r` | Rename |
| `c` | Change working directory |
| `C` (`Shift+C`) | Change working directory completely |
| `Delete`, `Backspace` (Mac "delete"), `x` | Delete permanently (asks first) |
| `F5` | Rescan |
| `Tab` | Switch focus between the list and the preview |
| `q` | Quit |

### Changing the working directory

- **`c` (plain)**: rewrites only the `cwd` fields that equal the session's current
  directory. The rest of the history stays as recorded. This is enough after moving a
  project folder.
- **`C` (complete)**: first makes a backup. It then rewrites every directory field: all
  `cwd` values (including other directories, e.g. history inherited by a fork), the
  subagent transcripts, the environment snapshots and the desktop app's record. Use it
  when Claude keeps referring to the old directory after resuming. You can enter the
  current directory to clean up leftover old paths without moving anything.

Neither mode touches the text of messages or tool results.

Both modes also:

- **carry the project memory** (`memory/`) over to the new project folder. It is moved
  when no other session stays in the old folder, and copied when other sessions there
  still use it. If the new folder already has a memory, the two are merged: missing files
  are added and missing `MEMORY.md` lines appended. A file that exists in both with
  different content keeps the target's version, and the incoming one is saved next to it
  as `<name>-merged.md`.
- **update the memory folder in the session's saved instructions**. Claude Code stores the
  session's system prompt in the transcript and reuses it on resume; without this a moved
  session would keep writing its notes to the old project. For a session moved with a
  version before 0.6.0, run `C` again with its current directory.
- **remove the old project folder** when nothing is left in it.
- **re-point the session's prompt history** (`history.jsonl`, the Up-arrow history) at
  the new directory.

The complete mode's backup includes both project memories. Inside a git repository Claude
Code uses one memory for the whole repository, worktrees included, so notes are carried to
the repository's project folder.

### Cleaning up project folders

`u` looks for folders under `~/.claude/projects` that hold no session. What happens to
them depends on whether they hold notes, that is, files in the project memory (`memory/`)
other than those the OS adds (`.DS_Store`, `Thumbs.db`, `desktop.ini`):

- **Without notes**: removed after you confirm. They are empty, or hold only an empty
  memory or leftover folders of deleted sessions.
- **With notes, project directory gone**: Claude Code never reads these notes again, but
  you may want them. They are listed separately, each by name and with the number of
  notes, and are **kept unless you decide otherwise**: `m` moves the notes to another
  project (merged as described above), `d` deletes them, `k` keeps them.
- **With notes, project directory still there**: left alone and not listed.

Folders with anything the tool does not recognize are left alone too, so files that newer
Claude Code versions may add are never deleted. Folders changed in the last two minutes
are skipped, because a session may be starting there. Everything removed or merged is
backed up first, in `<backup dir>/<timestamp>_cleanup/projects/`.

### What deletion removes

- the transcript in every project folder, with its subagent files and other files of the
  same session,
- the project folder itself once it holds nothing but an empty memory. Project notes are
  kept, and so is the folder that holds them. If the session's working directory no longer
  exists and no other session is stored there, you can choose to delete the notes too
  (`d` in the dialog); they are then included in the backup,
- `file-history`, `todos`, `debug`, `session-env` and similar entries named after the
  session,
- the session's lines in `history.jsonl`,
- references in `.claude.json` and its backups,
- the desktop app's session record and its scratch workspace (unless another session
  uses that workspace),
- MCP logs in the CLI cache, and temporary scratchpad folders.

The backup covers everything except regenerable data: MCP logs, the scratch workspace and
the `.claude.json` references. Its folder mirrors the original layout, so restoring is a
plain copy back.

## Configuration

The settings file is created on first start.

| Platform | Location |
|---|---|
| macOS | `~/.config/claudesessions/settings.json` (or `$XDG_CONFIG_HOME/claudesessions/`) |
| Windows | `%APPDATA%\claudesessions\settings.json` |

```json
{
  "pinned": [],
  "archived": []
}
```

`pinned` and `archived` are lists of session ids, managed by the app. They are not
synchronized with the Claude desktop app.

### Data locations

| What | macOS | Windows |
|---|---|---|
| New sessions | `~/ClaudeSessions` | `%USERPROFILE%\ClaudeSessions` |
| Backups | `~/ClaudeSessions/ClaudeSessionBackups` | `%USERPROFILE%\ClaudeSessionBackups` |
| Claude Code data | `~/.claude` | `%USERPROFILE%\.claude` |
| Desktop app data | `~/Library/Application Support/Claude` | `%LOCALAPPDATA%\Claude-Data` |

### Environment variables

| Variable | Effect |
|---|---|
| `CLAUDE_CONFIG_DIR` | Claude Code's config directory (same meaning as in Claude Code) |
| `CLAUDESESSIONS_CONFIG_DIR` | Directory of this tool's `settings.json` |
| `CLAUDE_SESSION_BACKUP_DIR` | Backup directory |

## Terminal notes

- **Windows**: sessions open in a new tab of the current Windows Terminal window. Without
  Windows Terminal, a new console window is used.
- **macOS, iTerm2**: sessions open in a new tab of the current window.
- **macOS, Terminal.app**: Terminal.app cannot open tabs from a script. Sessions open in a
  new window, which joins the current one as a tab once you run:

  ```sh
  defaults write com.apple.Terminal AppleWindowTabbingMode -string always
  ```

  Then restart Terminal. This affects every new Terminal window. To undo it:
  `defaults delete com.apple.Terminal AppleWindowTabbingMode`.
- The first time a session is opened, macOS asks for permission to control the terminal
  app (System Settings → Privacy & Security → Automation).
- If a right click shows the terminal's own menu instead of the app's, press `m`.

## Development

```sh
git clone https://github.com/Robczan/ClaudeSessions.git
cd ClaudeSessions
uv run claudesessions                 # run from the working tree
uv run pytest                         # tests, on throwaway folders only
uv tool install --editable .          # make the installed command use the working tree
```

The code is split into a core that does not depend on any UI, and a Textual front end:

| Module | Responsibility |
|---|---|
| `paths.py` | Where Claude Code, the desktop app and this tool keep their data (per platform) |
| `settings.py` | This tool's settings file |
| `sessions.py` | Session model, transcript scanning and reading |
| `catalog.py` | Known sessions with pins and archive, display order, pre-action checks |
| `memory.py` | Project notes: what counts as notes, merging them |
| `operations.py` | Renaming and moving sessions |
| `purge.py` | Backups and permanent deletion |
| `cleanup.py` | Finding and removing unneeded project folders |
| `terminal.py` | Opening Claude Code in a terminal, terminal title |
| `fsutil.py` | Atomic writes and forced removal |
| `tui.py` | The Textual UI and the `claudesessions` entry point |

Only `tui.py` imports Textual and Rich, so another front end can reuse the core as is.

### Releasing

```sh
uv version --bump patch               # or minor / major
git commit -am "..." && git tag v$(uv version --short)
git push origin main --tags
```

## License

[MIT](LICENSE)
