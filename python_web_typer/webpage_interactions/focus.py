"""
Focus check before an action on a page.

The laptop is used for other things while the automation runs: the operator can
select another tab of the automation browser, or minimize it. An action on a tab
that isn't the one showing runs on a throttled, not drawn page (lazy content never
loads, clicks land on stale layouts), so the tab the driver works in is brought
back in front of its browser window first.

Only the tabs of the automation browser are ever switched. Its window isn't
raised above the operator's other applications: key and mouse events of the
actions are sent to the page through the driver, not through the keyboard and the
mouse of the laptop.
"""

import logging
import time
from weakref import WeakSet

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.webdriver import WebDriver

from ..cancellation import is_cancel_requested

__all__ = ["ensure_focus"]

logger = logging.getLogger(__name__)

_IS_SHOWING_JS = "return document.visibilityState === 'visible';"

# Seconds given to the browser to show the tab it was asked to activate
_ACTIVATE_TIMEOUT = 3.0

_warned: "WeakSet[WebDriver]" = WeakSet()


def _is_showing(driver: WebDriver) -> bool:
    return bool(driver.execute_script(_IS_SHOWING_JS))


def _activate(driver: WebDriver, handle: str) -> None:
    """Selects the tab in its browser window (Chromium: window handle = DevTools target id)."""
    try:
        driver.execute_cdp_cmd("Target.activateTarget", {"targetId": handle})
    except (WebDriverException, AttributeError):  # Firefox: no DevTools commands
        driver.switch_to.window(handle)


def ensure_focus(driver: WebDriver) -> bool:
    """
    Makes sure the tab the driver works in is the one showing in its browser window,
    selecting it again if the operator went to another tab. Call it right before an
    action. True if the tab is showing.

    A closed tab raises the driver's NoSuchWindowException, as any action would.
    """
    handle = driver.current_window_handle
    if _is_showing(driver):
        return True

    logger.info("Tab not in front (another tab selected?), selecting it again")
    _activate(driver, handle)
    deadline = time.monotonic() + _ACTIVATE_TIMEOUT
    while time.monotonic() < deadline and not is_cancel_requested():
        if _is_showing(driver):
            return True
        time.sleep(0.2)

    if driver not in _warned:  # once, e.g. browser window minimized
        _warned.add(driver)
        logger.warning("The page is still hidden (browser window minimized?): acting anyway")
    return False
