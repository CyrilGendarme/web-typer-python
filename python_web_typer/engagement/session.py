"""Quota, pacing and failure tracking shared by the follow / unfollow / like runs."""

import logging
import time
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional

from selenium.webdriver.remote.webdriver import WebDriver

from .. import config
from ..cancellation import cancellable_sleep
from ..humanize import Number, draw
from .store import FollowedStore

__all__ = ["ActionSession", "limited"]

logger = logging.getLogger(__name__)

# Actions not confirmed by the page, in a row, before giving up on a platform
# (usually: logged out, rate limited or action blocked)
_MAX_CONSECUTIVE_FAILURES = 3


@dataclass
class ActionSession:
    """
    One run of an action on one platform. Subclasses set `verb`, `past_tense`
    and `delay` (pause after each successful action).
    """

    verb: ClassVar[str] = "action"
    past_tense: ClassVar[str] = "Done"
    delay: ClassVar[Number] = 0

    driver: WebDriver
    store: FollowedStore
    spec: Any  # engine.PlatformSpec
    quota: int
    dry_run: bool = False
    count: int = 0
    aborted: bool = False
    # Accounts never acted on (follow: yours and the unfollow keep list)
    excluded: frozenset = frozenset()
    _failures: int = field(default=0, repr=False)

    @property
    def done(self) -> bool:
        return self.aborted or self.count >= self.quota

    def failed(self, target: str) -> None:
        name = self.spec.name
        self._failures += 1
        logger.warning("[%s] %s of %s not confirmed", name, self.verb.capitalize(), target)
        self.settle(f"{self.verb} of {target} not confirmed")
        if self._failures >= _MAX_CONSECUTIVE_FAILURES:
            self.aborted = True
            logger.error(
                "[%s] %d %ss in a row failed, stopping. Logged in? "
                "(python main.py login %s) Rate limited?",
                name,
                self._failures,
                self.verb,
                name,
            )

    def succeeded(self, target: str, details: str = "") -> None:
        self._failures = 0
        self.count += 1
        logger.info(
            "[%s] %s%s %s (%d/%d)%s",
            self.spec.name,
            "[dry-run] Would have " if self.dry_run else "",
            self.past_tense.lower() if self.dry_run else self.past_tense,
            target,
            self.count,
            self.quota,
            details,
        )
        if not self.dry_run:
            self.settle(f"{self.past_tense.lower()} {target}")
        if not self.done and not self.dry_run:
            cancellable_sleep(draw(self.delay))

    def settle(self, what: str) -> None:
        """
        Leaves the page as the action left it until it stopped changing for
        config.ACTION_SETTLE seconds (config.ACTION_SETTLE_MAX at most, or
        config.ACTION_WATCH when testing), then logs where it ended up: a redirect
        (login wall, checkpoint) or a check showing tells why an action failed.
        """
        if self.dry_run:
            return
        name, watching = self.spec.name, bool(config.ACTION_WATCH)
        quiet = draw(config.ACTION_SETTLE)
        limit = max(config.ACTION_WATCH or config.ACTION_SETTLE_MAX, quiet)
        start_url = _url(self.driver)
        if watching:
            logger.info("[%s] Watching the page after: %s (%s)", name, what, start_url)

        started = last_change = time.monotonic()
        signature = _signature(self.driver)
        changes = 0
        while True:
            now = time.monotonic()
            if now - last_change >= quiet or now - started >= limit:
                break
            cancellable_sleep(0.3)
            current = _signature(self.driver)
            if current != signature:
                signature, last_change = current, time.monotonic()
                changes += 1

        end_url = _url(self.driver)
        check = _check_showing(self.driver)
        elapsed = time.monotonic() - started
        if end_url != start_url:
            logger.warning("[%s] Redirected after %s: %s -> %s", name, what, start_url, end_url)
        if check:
            logger.warning("[%s] Showing after %s: %s", name, what, check)
        if watching:
            logger.info(
                "[%s] Page %s after %.1fs (%d changes)",
                name,
                "settled" if time.monotonic() - last_change >= quiet else "still changing",
                elapsed,
                changes,
            )


# What the page looks like, cheaply: URL, amount of text and of elements, open dialogs
_SIGNATURE_JS = r"""
const body = document.body;
return [location.href, body ? body.innerText.length : 0, document.getElementsByTagName('*').length,
        document.querySelectorAll('[role="dialog"], [role="alert"], [aria-live="assertive"]').length].join('|');
"""


def _signature(driver: WebDriver) -> str:
    try:
        return driver.execute_script(_SIGNATURE_JS)
    except Exception as e:  # mid-navigation: a change in itself
        return f"unreadable {type(e).__name__} {time.monotonic()}"


def _url(driver: WebDriver) -> str:
    try:
        return driver.current_url
    except Exception:
        return "?"


def _check_showing(driver: WebDriver) -> Optional[str]:
    from ..webpage_interactions.human_check import find_human_check

    try:
        return find_human_check(driver)
    except Exception:
        return None


def limited(quota: int) -> int:
    """`quota` capped by config.ACTION_LIMIT (CLI --limit)."""
    limit = config.ACTION_LIMIT
    return quota if limit is None else min(quota, limit)
