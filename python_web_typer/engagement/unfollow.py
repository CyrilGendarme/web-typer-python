"""Unfollow every followed account except the ones in the keep list."""

import logging
from dataclasses import dataclass
from typing import Iterable, Optional, Set, Tuple
from urllib.parse import urlparse

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.webelement import WebElement

from ..cancellation import cancellable_sleep
from ..config import AUTO_FOLLOW_IDLE_SCROLLS, AUTO_UNFOLLOW_DELAY, SCROLL_PAUSE
from ..humanize import draw
from ..task_engine_extension.tasks import scroll_to_bottom
from ..webpage_interactions.simulate_click import simulate_click
from .dom import (
    collect_profile_links,
    find_follow_button,
    find_visible,
    open_list_dialog,
    find_follow_buttons_with_profiles,
    scroll_scope,
    wait_for,
    wait_until_label_changes,
)
from .session import ActionSession
from .store import FOLLOWED, UNFOLLOWED

__all__ = ["UnfollowSpec", "UnfollowSession", "normalize_keep_list", "run_unfollow"]

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class UnfollowSpec:
    """
    Where the followed accounts are listed and which buttons undo a follow.

    steps: label sets clicked in order. The first one is the account's own
        button ("Following", "Subscribed"...), the next ones are menu entries or
        confirmation dialogs ("Unfollow", "Unfriend", "Confirm"...).
    on_profile: False = the first button sits on each card of the following
        list. True = the list only links to profiles, each profile is opened.
    """

    following_url: str  # may contain {me} (config own_account)
    steps: Tuple[Tuple[str, ...], ...]
    scope_css: Optional[str] = None
    on_profile: bool = False
    # Text of the link clicked when scope_css isn't on the page once loaded (a list
    # opening in a dialog); a JS regex, matched case-insensitively
    open_list_re: Optional[str] = None
    # The account's own button found by CSS instead of steps[0]'s labels, for a
    # button whose label isn't fixed (Rumble's notification bell, whose menu holds
    # "Unfollow"). The unfollow is then confirmed once nothing matches it any more.
    button_css: Optional[str] = None


def normalize_keep_list(spec, entries: Iterable[str]) -> Set[str]:
    """
    Account ids of the keep list. "@name", "name" and profile URLs are accepted.

    Raises:
        ValueError: on an entry that doesn't resolve to an account id, so a typo
            can't silently cause a wanted account to be unfollowed.
    """
    keep = set()
    for entry in entries:
        account_id = spec.resolve_account(entry)
        if account_id is None:
            raise ValueError(f"[{spec.name}] keep list entry not recognised: {entry!r}")
        keep.add(account_id)
    return keep


class UnfollowSession(ActionSession):
    verb = "unfollow"
    past_tense = "Unfollowed"
    delay = AUTO_UNFOLLOW_DELAY

    def _click_steps(self, first_button: WebElement) -> bool:
        steps = self.spec.unfollow.steps
        if not simulate_click(self.driver, first_button, wait_time=5):
            return False
        previous = first_button
        for labels in steps[1:]:
            button = wait_for(
                self.driver,
                lambda d: find_follow_button(d, labels, exclude=previous),
                timeout=6,
            )
            if button is None or not simulate_click(
                self.driver, button, shall_scroll=False, wait_time=5
            ):
                return False
            previous = button
        unfollow = self.spec.unfollow
        if unfollow.button_css:
            # Done once the followed state (the bell) is gone from the page
            return bool(wait_for(self.driver, lambda d: find_visible(d, unfollow.button_css) is None, timeout=8))
        # Done once the account's button no longer reads "Following"
        return wait_until_label_changes(self.driver, first_button, steps[0])

    def unfollow(self, button: WebElement, account_id: str, url: str) -> bool:
        if self.dry_run:
            self.succeeded(account_id, f", button {_label(button)!r}")
            return True

        if not self._click_steps(button):
            self.failed(account_id)
            return False

        self.store.mark(self.spec.name, account_id, UNFOLLOWED, url)
        self.succeeded(account_id)
        return True


def _label(button: WebElement) -> str:
    """Visible text or aria-label of a button, for dry-run logs."""
    try:
        return (button.text or button.get_attribute("aria-label") or "").strip()[:40]
    except WebDriverException:
        return "?"


def _run_in_list(session: UnfollowSession, keep: "_Spared") -> None:
    driver, spec = session.driver, session.spec
    unfollow = spec.unfollow
    first_labels = unfollow.steps[0]

    def cards(d):
        return find_follow_buttons_with_profiles(d, first_labels, spec.profile_url_re, unfollow.scope_css)

    if not wait_for(driver, cards, timeout=15):
        logger.info("[%s] No followed account found", spec.name)
        return

    seen = set()
    idle_scrolls = 0
    max_idle_scrolls = draw(AUTO_FOLLOW_IDLE_SCROLLS)
    while not session.done and idle_scrolls < max_idle_scrolls:
        fresh = False
        for button, url in cards(driver):
            account_id = spec.account_id(url)
            if not account_id or account_id in seen:
                continue
            seen.add(account_id)
            fresh = True
            if account_id in keep:
                logger.debug("[%s] Keeping %s", spec.name, account_id)
                continue
            session.unfollow(button, account_id, url)
            if session.done:
                return

        idle_scrolls = 0 if fresh else idle_scrolls + 1
        scroll_scope(driver, unfollow.scope_css)
        cancellable_sleep(draw(SCROLL_PAUSE))


def _run_on_profiles(session: UnfollowSession, keep: "_Spared") -> None:
    driver, spec = session.driver, session.spec
    unfollow = spec.unfollow

    def profiles(d):
        return collect_profile_links(d, spec.profile_url_re, unfollow.scope_css)

    if not wait_for(driver, profiles, timeout=15):
        logger.info("[%s] No followed account found", spec.name)
        return
    scroll_to_bottom(driver)  # load the whole list first

    accounts = {}
    for url, _ in profiles(driver):
        account_id = spec.account_id(url)
        if account_id and account_id not in keep:
            accounts.setdefault(account_id, url)
    logger.info("[%s] %d accounts to unfollow (spared ones excluded)", spec.name, len(accounts))

    for account_id, url in accounts.items():
        if session.done:
            return
        # Also in a dry run: only accounts showing an unfollow button are reported
        driver.get(url)
        button = wait_for(
            driver,
            lambda d: (
                find_visible(d, unfollow.button_css)
                if unfollow.button_css
                else find_follow_button(d, unfollow.steps[0], spec.button_scope)
            ),
            timeout=8,
        )
        if button is None:
            # Not followed (e.g. a recommendation shown next to the list)
            logger.debug("[%s] No unfollow button on %s", spec.name, account_id)
            continue
        cancellable_sleep(draw(SCROLL_PAUSE))
        session.unfollow(button, account_id, url)


class _Spared:
    """
    `account_id in spared`: never unfollowed. The keep list, and with
    `bot_followed_only` every account the bot didn't follow itself (followed by
    hand, or before the bot kept records).
    """

    def __init__(self, session: UnfollowSession, keep: Set[str], bot_followed_only: bool):
        self._session, self._keep, self._bot_only = session, keep, bot_followed_only

    def __contains__(self, account_id: str) -> bool:
        if account_id in self._keep:
            return True
        if not self._bot_only:
            return False
        spared = self._session.store.status(self._session.spec.name, account_id) != FOLLOWED
        if spared:
            logger.debug("[%s] %s not followed by the bot, spared", self._session.spec.name, account_id)
        return spared


def run_unfollow(session: UnfollowSession, settings: dict, keep: Set[str]) -> None:
    spec = session.spec
    following_url = spec.unfollow.following_url
    own_account = spec.resolve_account(settings["own_account"]) if settings.get("own_account") else ""
    if "{me}" in following_url and not own_account:
        logger.error("[%s] Set your account in config.OWN_ACCOUNTS", spec.name)
        return

    url = following_url.format(me=own_account)
    session.driver.get(url)
    # Logged out, some sites send the "following" page home, where every featured
    # account would be taken for one you follow
    wanted, landed = urlparse(url).path.rstrip("/"), urlparse(session.driver.current_url).path.rstrip("/")
    if landed != wanted:
        logger.error(
            "[%s] %s redirected to %s (not logged in?), nothing unfollowed",
            spec.name,
            url,
            session.driver.current_url,
        )
        return
    _open_list(session)
    spared = _Spared(session, keep, bool(settings.get("bot_followed_only")))
    (_run_on_profiles if spec.unfollow.on_profile else _run_in_list)(session, spared)


def _open_list(session: UnfollowSession) -> None:
    """Opens the following list when it shows in a dialog behind a link."""
    unfollow = session.spec.unfollow
    if unfollow.open_list_re and unfollow.scope_css:
        if not open_list_dialog(session.driver, unfollow.scope_css, unfollow.open_list_re):
            logger.info("[%s] Couldn't open the following list", session.spec.name)
