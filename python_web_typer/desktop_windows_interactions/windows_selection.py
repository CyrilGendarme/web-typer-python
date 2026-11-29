import logging
import platform
import subprocess
import time
from typing import Collection, Iterable, Optional

__all__ = ["is_file_selector_open", "bring_window_to_front", "has_focus", "refocus"]

logger = logging.getLogger(__name__)

current_platform = platform.system()


def _unsupported_platform() -> NotImplementedError:
    return NotImplementedError(f"Window selection is not supported on {current_platform}")


def _windows_process_id(hwnd: int) -> Optional[int]:
    import ctypes

    pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value or None


def is_file_selector_open(target_window_titles: Iterable[str], owner_pids: Optional[Collection[int]] = None):
    """
    Returns the first window whose title contains one of `target_window_titles`
    (case-insensitive): a pygetwindow Window on Windows, a `wmctrl -l` line on Linux.
    With `owner_pids`, only windows of these processes count (a dialog of another
    application isn't ours to type into).
    """
    targets = [t.lower() for t in target_window_titles]

    if current_platform == "Windows":
        import pygetwindow as gw

        for window in gw.getAllWindows():
            title = window.title.lower()
            if not any(target in title for target in targets):
                continue
            if owner_pids and _windows_process_id(window._hWnd) not in owner_pids:
                continue
            return window
        return None

    if current_platform == "Linux":
        try:
            output = subprocess.check_output(["wmctrl", "-lp"], text=True)
        except (OSError, subprocess.CalledProcessError) as e:
            logger.error("Linux window detection failed (is wmctrl installed?): %s", e)
            return None
        for line in output.splitlines():
            lowered = line.lower()
            if not any(target in lowered for target in targets):
                continue
            fields = line.split(None, 3)  # id, desktop, pid, host + title
            if owner_pids and (len(fields) < 3 or not fields[2].isdigit() or int(fields[2]) not in owner_pids):
                continue
            return line
        return None

    raise _unsupported_platform()


def _force_foreground_windows(hwnd: int) -> None:
    """
    SetForegroundWindow is refused to a process that isn't in the foreground: sharing
    the input queue of the foreground window's thread for a moment lifts the refusal.
    """
    import ctypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    foreground_thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    this_thread = kernel32.GetCurrentThreadId()
    attached = bool(foreground_thread) and foreground_thread != this_thread
    if attached:
        user32.AttachThreadInput(foreground_thread, this_thread, True)
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(foreground_thread, this_thread, False)


def bring_window_to_front(window, maximize: bool = True) -> None:
    if not window:
        return

    if current_platform == "Windows":
        try:
            window.activate()
        except Exception as e:  # pygetwindow raises when Windows refuses the activation
            logger.debug("activate() refused: %s", e)
        if has_focus(window) is False:
            _force_foreground_windows(window._hWnd)
        if maximize:
            window.maximize()  # Optional, ensure visibility
        return

    if current_platform == "Linux":
        window_id = window.split()[0]
        try:
            subprocess.run(["wmctrl", "-i", "-a", window_id], check=True)
        except (OSError, subprocess.CalledProcessError) as e:
            logger.error("Failed to bring window to front on Linux: %s", e)
        return

    raise _unsupported_platform()


def has_focus(window) -> Optional[bool]:
    """Whether `window` is the one receiving the keyboard now; None when it can't be told."""
    try:
        if current_platform == "Windows":
            import ctypes

            return ctypes.windll.user32.GetForegroundWindow() == window._hWnd
        if current_platform == "Linux":
            output = subprocess.check_output(["xprop", "-root", "_NET_ACTIVE_WINDOW"], text=True)
            active = int(output.rsplit("#", 1)[-1].split(",")[0].strip(), 16)
            return active == int(window.split()[0], 16)
    except (OSError, ValueError, subprocess.CalledProcessError, AttributeError) as e:
        logger.debug("Couldn't read the focused window: %s", e)
    return None


def refocus(window, attempts: int = 3, pause: float = 0.3) -> bool:
    """
    Makes sure `window` has the focus, bringing it back in front if the operator
    went elsewhere. False if it still hasn't it: nothing must be typed then.
    Unknown (None from `has_focus`) counts as fine, there is nothing to check with.
    """
    for _ in range(attempts):
        if has_focus(window) is not False:
            return True
        logger.info("Focus is elsewhere, bringing the window back")
        try:
            bring_window_to_front(window, maximize=False)
        except Exception as e:  # pygetwindow raises on a refused activation
            logger.debug("Couldn't bring the window back: %s", e)
        time.sleep(pause)
    return has_focus(window) is not False
