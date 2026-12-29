"""Terminal integration: window title, opening a new tab and resuming in place."""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys

from claudesessions.paths import IS_WINDOWS
from claudesessions.sessions import Session


def set_terminal_title(title: str, save: bool = True) -> str | None:
    """Sets the title of the terminal window or tab this program runs in.

    Textual does not touch the title, so a Windows Terminal tab would keep showing the
    shell's name ("PowerShell"). Windows: the console API, which ConPTY forwards to Windows
    Terminal as a title change. Elsewhere: xterm escape sequences, saving the previous
    title on the terminal's title stack. The title is not shown when the terminal
    profile suppresses application titles (``suppressApplicationTitle`` in Windows
    Terminal).

    Args:
        title: New title.
        save: Whether to save the current title first (non-Windows: push it on the
            title stack). Pass False when setting it again, so the stack does not grow.

    Returns:
        The previous title to pass to ``restore_terminal_title``, or None when it is
        unknown (non-Windows: the terminal restores it from its title stack).
    """
    if IS_WINDOWS:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        buffer = ctypes.create_unicode_buffer(1024)
        length = kernel32.GetConsoleTitleW(buffer, len(buffer))
        kernel32.SetConsoleTitleW(title)
        return buffer.value if length else None
    if sys.stdout.isatty():
        # CSI 22;0t pushes the current title; OSC 2 sets a new one.
        sys.stdout.write(("\x1b[22;0t" if save else "") + f"\x1b]2;{title}\x07")
        sys.stdout.flush()
    return None


def restore_terminal_title(previous: str | None) -> None:
    """Undoes ``set_terminal_title``, given the value it returned."""
    if IS_WINDOWS:
        if previous is not None:
            import ctypes

            ctypes.windll.kernel32.SetConsoleTitleW(previous)
    elif sys.stdout.isatty():
        sys.stdout.write("\x1b[23;0t")  # pops the title saved by set_terminal_title
        sys.stdout.flush()


def open_in_terminal(cwd: str, command: str) -> None:
    """Runs a shell command, e.g. ``claude --resume <id>``, in ``cwd`` in a new tab.

    Windows: a new tab in the most recently used Windows Terminal window (``wt -w 0``),
    which is the one this manager runs in, since the user has just pressed a key there;
    ``wt`` opens a new window when none exists. Without ``wt`` a tab is impossible and a
    new console window is used. PowerShell runs with ``-NoExit``, so the tab stays open
    after the command exits.

    macOS: a new tab in the current iTerm2 window when this manager runs in iTerm2,
    otherwise a new Terminal.app window. Terminal.app has no scripting command for tabs
    and recent macOS no longer lets Terminal be granted the Accessibility access needed to
    send Cmd+T, so a tab there comes from the window tabbing preference instead:
    ``defaults write com.apple.Terminal AppleWindowTabbingMode -string always`` (read at
    Terminal's launch) makes the new window join the current one as a tab. The first
    launch asks for permission to control the terminal app (System Settings > Privacy &
    Security > Automation).

    Args:
        cwd: Existing directory to start in (not checked here).
        command: Command line for the shell; must come from this program, not from input.

    Raises:
        NotImplementedError: On other platforms.
        OSError: If the terminal cannot be started.
    """
    if IS_WINDOWS:
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        args = [shell, "-NoExit", "-Command", command]
        if wt := shutil.which("wt"):
            # wt splits its command line on ";", so a literal one in the path is escaped.
            subprocess.Popen([wt, "-w", "0", "new-tab", "-d", cwd.replace(";", r"\;"), *args])
        else:
            subprocess.Popen(args, cwd=cwd, creationflags=subprocess.CREATE_NEW_CONSOLE)
    elif sys.platform == "darwin":
        # json.dumps yields a double-quoted string with backslash escapes, which is also
        # valid AppleScript string syntax (non-ASCII kept as-is, AppleScript lacks \u).
        script = json.dumps(f"cd {shlex.quote(cwd)} && {command}", ensure_ascii=False)
        if os.environ.get("TERM_PROGRAM") == "iTerm.app":
            lines = [
                'tell application "iTerm2"',
                "if (count of windows) = 0 then create window with default profile",
                "tell current window to create tab with default profile",
                f"tell current session of current window to write text {script}",
                "activate",
                "end tell",
            ]
        else:
            # Becomes a tab only with the AppleWindowTabbingMode preference (see above).
            lines = [f'tell application "Terminal" to do script {script}', 'tell application "Terminal" to activate']
        subprocess.Popen(["osascript", *(arg for line in lines for arg in ("-e", line))])
    else:
        raise NotImplementedError(sys.platform)


def resume_in_claude(session: Session) -> None:
    """Runs ``claude --resume <id>`` in the session's working directory and waits for it.

    Fallback for platforms where ``open_in_terminal`` cannot open a new terminal.

    Ctrl+C is ignored in this process meanwhile: the console delivers it to both
    processes, and Claude uses it to interrupt a response, not to quit.
    """
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        subprocess.run([shutil.which("claude") or "claude", "--resume", session.session_id], cwd=session.cwd)
    except OSError as e:
        print(f"Could not start Claude Code: {e}")
        input("Press Enter to return to the session list…")
    finally:
        signal.signal(signal.SIGINT, previous)
