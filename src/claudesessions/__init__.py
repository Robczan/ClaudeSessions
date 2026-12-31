"""Browser and manager for Claude Code sessions stored as JSONL transcripts.

The package is split into a UI-independent core and a front end:

* ``paths`` – where Claude Code, its desktop app and this tool keep their data,
* ``settings`` – this tool's settings file (pins, archive, new-session directory),
* ``sessions`` – the session model and read-only access to transcripts,
* ``catalog`` – known sessions with pins and archive, display order and checks,
* ``memory`` – project notes: what counts as notes, merging them,
* ``operations`` – renaming and moving sessions,
* ``purge`` – backups and permanent deletion,
* ``cleanup`` – removing unneeded project folders,
* ``terminal`` – opening Claude Code in a terminal,
* ``tui`` – the Textual front end and the ``claudesessions`` command.

Only ``tui`` imports Textual and Rich, so another front end can reuse the core as is.
"""
