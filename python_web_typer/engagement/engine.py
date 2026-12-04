"""Platform definition and follow strategies (search mode, listing mode)."""

import logging
import random
import re
from dataclasses import dataclass
from typing import Callable, FrozenSet, Iterator, List, Optional, Tuple
from urllib.parse import quote, quote_plus

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement

from ..cancellation import cancellable_sleep
from ..config import (
    AUTO_FOLLOW_BROWSE_DELAY,
    AUTO_FOLLOW_FOLLOW_DELAY,
    AUTO_FOLLOW_IDLE_SCROLLS,
    AUTO_FOLLOW_PROFILE_VISITS_PER_TERM,
    SCROLL_PAUSE,
)
from ..humanize import draw, upper_bound
from ..task_engine_extension.tasks import scroll_to_bottom
from ..webpage_interactions.simulate_click import simulate_click
from ..webpage_interactions.tabs import open_site_tab
from .counts import find_follower_count
from .dom import (
    collect_profile_links,
    find_follow_button,
    find_follow_buttons_with_profiles,
    has_follow_label,
    open_list_dialog,
    read_text,
    sent_to_login,
    scroll_scope,
    wait_for,
    wait_until_label_changes,
)
from .chat import ChatSpec
from .comment_likes import CommentLikeSpec
from .review_comments import CommentReplySpec
from .like import LikeSpec
from .own_posts import OwnPostsSpec
from .session import ActionSession
from .store import FOLLOWED, SKIPPED
from .unfollow import UnfollowSpec

__all__ = [
    "FOLLOW_LABELS",
    "PlatformSpec",
    "FollowSession",
    "browse_pause",
    "run_search",
    "run_listing",
]

logger = logging.getLogger(__name__)

# Normalised (lowercase, single spaces) button labels meaning "follow this account"
FOLLOW_LABELS = (
    "follow",
    "follow back",
    "subscribe",
    "suivre",
    "suivre en retour",
    "s'abonner",
    "volgen",
    "abonneren",
    "folgen",
    "abonnieren",
)


@dataclass(frozen=True)
class PlatformSpec:
    """
    How to find and follow accounts on one platform.

    Search mode (search_url set): search -> profiles -> follow those under
    `max_followers`. Listing mode (listing_pages set): pages listing accounts
    with a follow button on each card (followers list, friend list).
    """

    name: str
    login_url: str
    # Matches a profile URL, group 1 = account id (must also be a valid JS regex)
    profile_url_re: str
    # Profile URL from an account id ({id}), inverse of profile_url_re
    profile_url: str
    reserved_ids: FrozenSet[str] = frozenset()
    follow_labels: Tuple[str, ...] = FOLLOW_LABELS
    # Search mode
    search_url: Optional[str] = None  # contains {query}
    # Live directory of one category (contains {category}), browsed like a search;
    # `categories` are the (slug, label) choices offered in the GUI
    category_url: Optional[str] = None
    categories: Tuple[Tuple[str, str], ...] = ()
    # (driver, account_id) -> follower count, when the profile page doesn't show it
    # (Kick hides it while the channel is live)
    follower_count: Optional[Callable[[WebDriver, str], Optional[int]]] = None
    results_scope_css: Optional[str] = "main"
    profile_header_css: Optional[str] = "main"
    # Where the profile's own follow button is, when not in profile_header_css (the
    # first element matching it is searched, never the whole page: sidebars carry
    # follow buttons of other accounts)
    follow_button_css: Optional[str] = None
    # Check the follow button again 2s after it switched: the site may undo a follow
    # it refuses (SoundCloud does when its bot protection steps in)
    recheck_follow: bool = False
    # Listing mode: (driver, spec, settings) -> URLs of pages listing accounts
    listing_pages: Optional[Callable[..., Iterator[str]]] = None
    listing_scope_css: Optional[str] = None
    # Text of the link opening the list when listing_scope_css isn't on the page once
    # loaded (Instagram's followers dialog); a JS regex, matched case-insensitively
    listing_open_re: Optional[str] = None
    # How to undo follows (unfollow.UnfollowSpec)
    unfollow: Optional[UnfollowSpec] = None
    # How to find and like posts (like.LikeSpec)
    like: Optional[LikeSpec] = None
    # How to like comments under those posts (comment_likes.CommentLikeSpec)
    comment_like: Optional["CommentLikeSpec"] = None
    # How to reply to a comment of a post, reviewed (review_comments.CommentReplySpec)
    comment_reply: Optional["CommentReplySpec"] = None
    # Where your own live chat is (chat.ChatSpec)
    chat: Optional[ChatSpec] = None
    # Where your own posts are and how to comment them (own_posts.OwnPostsSpec)
    own_posts: Optional[OwnPostsSpec] = None

    @property
    def button_scope(self) -> Optional[str]:
        """CSS of the area holding a profile's own follow / unfollow button."""
        return self.follow_button_css or self.profile_header_css

    def open_tab(self, driver: WebDriver) -> None:
        """
        Switches to this platform's tab in the automation browser: the one already
        open on the site (refreshed the first time of a run), else a new one.
        """
        open_site_tab(driver, self.name, self.profile_url.format(id=""))
        # Another login of this platform selected since: its session goes in
        from .account_switch import ensure_account

        if ensure_account(driver, self):
            driver.refresh()

    def account_id(self, url: str) -> Optional[str]:
        match = re.match(self.profile_url_re, url, re.IGNORECASE)
        if not match:
            return None
        account_id = match.group(1).lower()
        return None if account_id in self.reserved_ids else account_id

    def resolve_account(self, entry: str) -> Optional[str]:
        """Account id from a config entry: "@name", "name" or a profile URL."""
        entry = entry.strip()
        if entry.lower().startswith("http"):
            return self.account_id(entry)
        name = entry.strip("/")
        # "@name" is the id itself on YouTube, a decoration elsewhere: try both
        for candidate in (name, name.lstrip("@"), "@" + name.lstrip("@")):
            account_id = self.account_id(self.profile_url.format(id=candidate))
            if account_id:
                return account_id
        return None


def _label(button: WebElement) -> str:
    """Visible text or aria-label of a button, for dry-run logs."""
    try:
        return (button.text or button.get_attribute("aria-label") or "").strip()[:40]
    except WebDriverException:
        return "?"


def browse_pause() -> None:
    cancellable_sleep(draw(AUTO_FOLLOW_BROWSE_DELAY))


class FollowSession(ActionSession):
    verb = "follow"
    past_tense = "Followed"
    delay = AUTO_FOLLOW_FOLLOW_DELAY

    def browse_pause(self) -> None:
        browse_pause()

    def click_follow(
        self,
        button: WebElement,
        account_id: str,
        url: str,
        follower_count: Optional[int] = None,
    ) -> bool:
        """Clicks `button` and records the follow once the button state changed."""
        details = f", {follower_count} followers" if follower_count is not None else ""
        if self.dry_run:
            self.succeeded(account_id, details + f", button {_label(button)!r}")
            return True
        labels = self.spec.follow_labels
        if not (
            simulate_click(self.driver, button, wait_time=5)
            and wait_until_label_changes(self.driver, button, labels)
        ):
            self.failed(account_id)
            return False
        # Pages switch the button at once, then undo it if the site refuses the follow
        # (SoundCloud, blocked by its bot protection right after): still switched?
        # Only where asked: some followed buttons keep a hidden "Follow" text (Rumble)
        if self.spec.recheck_follow:
            cancellable_sleep(2)
        if self.spec.recheck_follow and has_follow_label(self.driver, button, labels):
            logger.warning("[%s] Follow of %s undone by the site (refused, or blocked)", self.spec.name, account_id)
            self.failed(account_id)
            return False

        self.store.mark(self.spec.name, account_id, FOLLOWED, url, follower_count)
        self.succeeded(account_id, details)
        return True


# ---------------------------
# Search mode
# ---------------------------


def _sources(spec: PlatformSpec, settings: dict) -> List[Tuple[str, str]]:
    """(label for the log, URL) of the result pages to go through: searches and categories."""
    sources = []
    if spec.search_url:
        sources += [(term, spec.search_url.format(query=quote_plus(term))) for term in settings.get("search_terms") or ()]
    if spec.category_url:
        slugs = [slug.strip().lower() for slug in settings.get("categories") or ()]
        sources += [
            (f"category {slug}", spec.category_url.format(category=quote(slug))) for slug in slugs if slug
        ]
    return sources


def run_search(session: FollowSession, settings: dict) -> None:
    driver, spec, store = session.driver, session.spec, session.store
    # Drawn anew for each account; skips above the hard cap are never reconsidered
    max_followers = settings["max_followers"]
    max_followers_cap = upper_bound(max_followers)
    sources = _sources(spec, settings)
    if not sources:
        logger.warning("[%s] No search_terms or categories configured", spec.name)
        return
    random.shuffle(sources)

    def profiles(d: WebDriver):
        return collect_profile_links(d, spec.profile_url_re, spec.results_scope_css)

    for term, source_url in sources:
        if session.done:
            return
        driver.get(source_url)
        if sent_to_login(driver.current_url):
            # X sends logged-out searches to its login page: nothing to find there
            logger.error("[%s] Search sent to the login page (%s): log in first", spec.name, driver.current_url)
            return
        if not wait_for(driver, profiles, timeout=15):
            logger.info("[%s] No results for %r", spec.name, term)
            continue
        session.browse_pause()
        scroll_to_bottom(driver, max_rounds=settings["search_scrolls"])
        candidates = profiles(driver)
        logger.info("[%s] %r: %d accounts found", spec.name, term, len(candidates))

        visits = 0
        max_visits = draw(AUTO_FOLLOW_PROFILE_VISITS_PER_TERM)
        for url, card_text in candidates:
            if session.done or visits >= max_visits:
                break
            account_id = spec.account_id(url)
            if not account_id or account_id in session.excluded:
                continue
            if store.is_known(spec.name, account_id, max_followers_cap):
                continue

            # Skip the profile visit when the search card already shows the count
            threshold = draw(max_followers)
            count = find_follower_count(card_text)
            if count is not None and count >= threshold:
                store.mark(spec.name, account_id, SKIPPED, url, count)
                continue

            driver.get(url)
            visits += 1
            if count is None:
                count = wait_for(
                    driver,
                    lambda d: find_follower_count(read_text(d, spec.profile_header_css)),
                    timeout=10,
                )
            if count is None and spec.follower_count:
                try:
                    count = spec.follower_count(driver, account_id)
                except WebDriverException as e:
                    logger.debug("[%s] Follower count lookup failed: %s", spec.name, str(e).splitlines()[0])
            if count is None:
                logger.info("[%s] Follower count of %s not found", spec.name, account_id)
                continue
            if count >= threshold:
                store.mark(spec.name, account_id, SKIPPED, url, count)
                continue

            button = wait_for(
                driver,
                lambda d: find_follow_button(d, spec.follow_labels, spec.button_scope),
                timeout=8,
            )
            if button is None:
                # Already followed, own account, or page variant without button
                logger.info("[%s] No follow button on %s", spec.name, account_id)
                store.mark(spec.name, account_id, SKIPPED, url, count)
                continue

            session.browse_pause()
            # Pages re-render their header while loading (Twitch): the button found
            # before the pause may be detached by now
            try:
                button = find_follow_button(driver, spec.follow_labels, spec.button_scope) or button
            except WebDriverException:
                pass
            session.click_follow(button, account_id, url, count)


# ---------------------------
# Listing mode
# ---------------------------


def run_listing(session: FollowSession, settings: dict) -> None:
    driver, spec, store = session.driver, session.spec, session.store

    for page_url in spec.listing_pages(driver, spec, settings):
        if session.done:
            return
        driver.get(page_url)
        if spec.listing_open_re and not open_list_dialog(driver, spec.listing_scope_css, spec.listing_open_re):
            logger.info("[%s] Couldn't open the list on %s", spec.name, page_url)
            continue
        if not wait_for(
            driver,
            lambda d: find_follow_buttons_with_profiles(
                d, spec.follow_labels, spec.profile_url_re, spec.listing_scope_css
            ),
            timeout=15,
        ):
            logger.info("[%s] Nothing to follow on %s", spec.name, page_url)
            continue
        session.browse_pause()

        seen = set()
        idle_scrolls = 0
        max_idle_scrolls = draw(AUTO_FOLLOW_IDLE_SCROLLS)
        while not session.done and idle_scrolls < max_idle_scrolls:
            fresh = False
            for button, url in find_follow_buttons_with_profiles(
                driver, spec.follow_labels, spec.profile_url_re, spec.listing_scope_css
            ):
                account_id = spec.account_id(url)
                if not account_id or account_id in seen or account_id in session.excluded:
                    continue
                seen.add(account_id)
                fresh = True
                if store.is_known(spec.name, account_id):
                    continue
                session.click_follow(button, account_id, url)
                if session.done:
                    return

            idle_scrolls = 0 if fresh else idle_scrolls + 1
            scroll_scope(driver, spec.listing_scope_css)
            cancellable_sleep(draw(SCROLL_PAUSE))
