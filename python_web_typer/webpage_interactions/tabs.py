"""
One tab per website, in the automation browser.

A website is looked for in the tabs already open (left by a previous run): the
one showing it is taken over and refreshed. Otherwise a blank tab is used, else a
new one. Tabs showing anything else are left alone.

The driver only ever sees the tabs of the browser it drives: the automation
browser has its own profile and window, apart from your everyday browser.
"""

import logging
from typing import Dict, Optional
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.webdriver import WebDriver

__all__ = ["open_site_tab"]

logger = logging.getLogger(__name__)

_BLANK_PREFIXES = ("about:blank", "chrome://newtab", "chrome://new-tab-page", "edge://newtab", "data:,")

# Per driver: site key -> window handle of its tab, for this run
_claims: "WeakKeyDictionary[WebDriver, Dict[str, str]]" = WeakKeyDictionary()


def _domain(url: str) -> Optional[str]:
    """Site of a URL: its last two host labels (www.facebook.com -> facebook.com)."""
    host = (urlparse(url).hostname or "").lower()
    return ".".join(host.split(".")[-2:]) if host else None


def _is_blank(url: str) -> bool:
    return not url or url.startswith(_BLANK_PREFIXES)


def open_site_tab(driver: WebDriver, key: str, site_url: str) -> None:
    """
    Switches to the tab of the website `site_url` belongs to; `key` names it (a
    platform). The first time in a run, an already open tab is refreshed, as the
    first action; later calls only switch to it.
    """
    domain = _domain(site_url)
    claims = _claims.setdefault(driver, {})
    handles = driver.window_handles

    mine = claims.get(key)
    if mine in handles:
        driver.switch_to.window(mine)
        return

    taken = set(claims.values())
    blank = None
    for handle in handles:
        if handle in taken:
            continue
        try:
            driver.switch_to.window(handle)
            current = driver.current_url
        except WebDriverException as e:
            logger.debug("Tab %s unreadable, skipped: %s", handle, str(e).splitlines()[0])
            continue
        if domain and _domain(current) == domain:
            claims[key] = handle
            logger.info("[%s] Tab found again (%s), refreshing it", key, current)
            try:
                driver.refresh()
            except WebDriverException as e:
                logger.debug("[%s] Refresh failed: %s", key, str(e).splitlines()[0])
            return
        if blank is None and _is_blank(current):
            blank = handle

    if blank is not None:
        driver.switch_to.window(blank)
    else:
        driver.switch_to.new_window("tab")
    claims[key] = driver.current_window_handle
    logger.debug("[%s] Tab opened", key)
