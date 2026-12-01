from typing import Callable, Optional

from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement

from ..cancellation import cancellable_sleep
from ..config import TYPING_DELAY
from ..humanize import Number, draw
from .focus import ensure_focus
__all__ = ["simulate_typing"]

_DISPATCH_KEY_EVENTS_JS = """
const eventOptions = { bubbles: true, cancelable: true, key: arguments[1], char: arguments[1] };
['keydown', 'keypress', 'keyup'].forEach(eventType => {
    arguments[0].dispatchEvent(new KeyboardEvent(eventType, eventOptions));
});
"""

_DISPATCH_FOCUS_OUT_JS = """
arguments[0].dispatchEvent(new FocusEvent('focusout', { bubbles: true, cancelable: true }));
arguments[0].dispatchEvent(new FocusEvent('blur', { bubbles: true, cancelable: true }));
arguments[0].dispatchEvent(new Event('change', { bubbles: true, cancelable: true }));
"""


def simulate_typing(
    driver: WebDriver,
    element: WebElement,
    value: str,
    delay: Number = TYPING_DELAY,
    shall_focus_out_after_typing: bool = True,
    javascript_key_events_to_be_mimiced: bool = False,
    clear_first: bool = True,
    refind: Optional[Callable[[], Optional[WebElement]]] = None,
) -> WebElement:
    """
    Simulates typing characters into an input field with delays and triggers related events.

    :param driver: Selenium WebDriver instance
    :param element: WebElement representing the input field
    :param value: String value to type
    :param delay: Time (in seconds) between each keystroke, drawn anew per keystroke
    :param shall_focus_out_after_typing: Whether to trigger focusout, blur, and change events after typing
    :param javascript_key_events_to_be_mimiced: Also dispatch synthetic JS key events per character.
        send_keys already emits trusted key events, so this is only needed for pages that
        listen to events send_keys doesn't reach. Synthetic events have isTrusted=false.
    :param clear_first: Clear the field before typing. Rich chat editors (contenteditable)
        can break on a programmatic clear and are emptied by the page after sending anyway.
    :param refind: Finds the field again when the page replaced it while typing
        (Instagram redraws its comment box at the first keystroke); typing goes on
        from the same character. Without it, the StaleElementReferenceException is raised.
    :return: the field typed into last (a replacement, if the page swapped it)
    """

    ensure_focus(driver)
    if clear_first:
        element.clear()

    for char in value:
        # Mimic natural typing speed
        cancellable_sleep(draw(delay))
        ensure_focus(driver)  # the operator may have moved on during the pause
        try:
            element.send_keys(char)
        except StaleElementReferenceException:
            replacement = refind() if refind else None
            if replacement is None:
                raise
            element = replacement
            element.send_keys(char)

        if javascript_key_events_to_be_mimiced:
            driver.execute_script(_DISPATCH_KEY_EVENTS_JS, element, char)

    if shall_focus_out_after_typing:
        driver.execute_script(_DISPATCH_FOCUS_OUT_JS, element)
    return element
