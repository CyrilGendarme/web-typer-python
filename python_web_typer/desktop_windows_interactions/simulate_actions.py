import logging
import time
from typing import Collection, Optional

import pyautogui

from .simulate_actions_base import press_keys_platform_dependent, type_text
from .windows_selection import bring_window_to_front, is_file_selector_open, refocus

__all__ = [
    "TARGET_WINDOW_TITLES",
    "FocusLost",
    "type_in_directory_field",
    "type_in_filename_field",
    "select_file_window",
]

logger = logging.getLogger(__name__)

TARGET_WINDOW_TITLES = ("Open", "Save As", "Select File", "File Upload", "Ouvrir")


class FocusLost(Exception):
    """The window being typed into lost the focus and couldn't get it back: nothing was typed."""


def _keyboard_is_on(window) -> None:
    """The keyboard goes to the focused window, whichever it is: checked before each input."""
    if window is not None and not refocus(window):
        raise FocusLost("the file selector isn't the focused window")


def type_in_directory_field(folder_path: str, window=None) -> None:
    """With `window`, every input first checks that it is the window with the focus."""
    _keyboard_is_on(window)
    press_keys_platform_dependent({"win": ["ctrl", "l"], "linux": ["shift", "tab"]})
    _keyboard_is_on(window)
    type_text(folder_path)
    _keyboard_is_on(window)
    pyautogui.press("enter")


def type_in_filename_field(filename: str, window=None) -> None:
    _keyboard_is_on(window)
    press_keys_platform_dependent({"win": ["alt", "n"], "linux": ["shift", "tab"]})
    _keyboard_is_on(window)
    type_text(filename)
    _keyboard_is_on(window)
    pyautogui.press("enter")


def select_file_window(
    directory_path: str,
    filename: str,
    timeout: Optional[float] = 60,
    poll_interval: float = 0.5,
    owner_pids: Optional[Collection[int]] = None,
) -> bool:
    """
    Waits for a native file selector window, then types the directory and filename into it.

    The selector must belong to `owner_pids` (the automation browser's processes), when
    given, and keeps the focus all along: if the operator switches to another window
    meanwhile, it is brought back, and if that fails nothing is typed.

    Returns:
        bool: True if a file was selected, False if no selector appeared within `timeout`
        (None = wait forever) or the focus was lost.
    """
    logger.info("Waiting for file selector window to open...")
    deadline = None if timeout is None else time.monotonic() + timeout

    while deadline is None or time.monotonic() < deadline:
        window = is_file_selector_open(TARGET_WINDOW_TITLES, owner_pids)

        if window:
            logger.info(
                "Detected file selector window: %s",
                window if isinstance(window, str) else window.title,
            )
            bring_window_to_front(window)

            try:
                type_in_directory_field(directory_path, window)
                type_in_filename_field(filename, window)
            except FocusLost as e:
                logger.error("Focus lost, file not selected: %s", e)
                return False

            logger.info("File selected successfully!")
            return True

        time.sleep(poll_interval)

    logger.error("No file selector window appeared within %ss", timeout)
    return False


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    select_file_window(
        "C:\\Users\\User\\Desktop\\reels\\AiGen\\BELGAE\\1_something\\final",
        "nova_1_We_took_someone’s_seat_on_the_airplane___10_minecraft_1080x1920.mp4",
    )
