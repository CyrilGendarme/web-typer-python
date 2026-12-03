"""
Page helpers driven by visible text rather than CSS classes: social platforms
obfuscate and rotate their class names, but button labels stay stable.
Each helper is a single JS round trip.
"""

import re
import time
from urllib.parse import urlparse
from typing import List, Optional, Sequence, Tuple

from selenium.common.exceptions import (
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement

from ..cancellation import cancellable_sleep, wait_if_held

__all__ = [
    "collect_profile_links",
    "find_follow_buttons_with_profiles",
    "find_editable",
    "find_follow_button",
    "find_like_button",
    "like_looks",
    "open_list_dialog",
    "find_visible",
    "has_follow_label",
    "wait_until_liked",
    "read_text",
    "scroll_scope",
    "sent_to_login",
    "wait_for",
    "wait_until_emptied",
    "wait_until_label_changes",
]

# Shared JS prelude: label normalisation and scope resolution
_PRELUDE = r"""
const norm = s => (s || '').replace(/[’]/g, "'").replace(/\s+/g, ' ').trim().toLowerCase();
const resolveScope = css => (css && document.querySelector(css)) || document.body;
// Drawn on screen. offsetParent alone misses position: fixed elements (popup menus,
// like Rumble's "Unfollow" under its notification bell)
const shown = el => el.checkVisibility ? el.checkVisibility({visibilityProperty: true}) : !!el.offsetParent;
const isFollowButton = (el, wanted) =>
    wanted.has(norm(el.innerText)) || wanted.has(norm(el.getAttribute('aria-label')));
"""

# [[account_href, card_text], ...] for each distinct profile link in scope.
# card_text = text of the largest ancestor that contains only this profile.
_COLLECT_PROFILE_LINKS_JS = _PRELUDE + r"""
const [scopeCss, profileRe] = arguments;
const scope = resolveScope(scopeCss);
const re = new RegExp(profileRe, 'i');
const idOf = a => (a.href.match(re) || [])[1];
const seen = new Map();
for (const a of scope.querySelectorAll('a[href]')) {
    const id = idOf(a);
    if (!id || seen.has(id.toLowerCase())) continue;
    let card = a;
    while (card.parentElement && card.parentElement !== scope) {
        const ids = new Set([...card.parentElement.querySelectorAll('a[href]')].map(idOf).filter(Boolean));
        if (ids.size > 1) break;
        card = card.parentElement;
    }
    seen.set(id.toLowerCase(), [a.href, (card.innerText || '').slice(0, 600)]);
}
return [...seen.values()];
"""

# [[button, profile_href], ...]: visible follow buttons paired with the profile
# link of the card (closest ancestor holding a profile link) they belong to.
_FIND_BUTTONS_WITH_PROFILES_JS = _PRELUDE + r"""
const [scopeCss, labels, profileRe] = arguments;
const scope = resolveScope(scopeCss);
const wanted = new Set(labels);
const re = new RegExp(profileRe, 'i');
const out = [];
for (const btn of scope.querySelectorAll('button, [role="button"]')) {
    if (!shown(btn) || !isFollowButton(btn, wanted)) continue;
    let el = btn, href = null;
    for (let depth = 0; depth < 14 && el && !href; depth++) {
        el = el.parentElement;
        const link = el && [...el.querySelectorAll('a[href]')].find(a => re.test(a.href));
        if (link) href = link.href;
    }
    if (href) out.push([btn, href]);
}
return out;
"""

# Also matches menu entries ("Unfollow" / "Unfriend" in a "..." menu)
_FIND_FOLLOW_BUTTON_JS = _PRELUDE + r"""
const [scopeCss, labels, exclude] = arguments;
const wanted = new Set(labels);
const selector = 'button, [role="button"], [role="menuitem"], [role="option"]';
for (const btn of resolveScope(scopeCss).querySelectorAll(selector)) {
    if (btn !== exclude && shown(btn) && isFollowButton(btn, wanted)) return btn;
}
return null;
"""

_HAS_FOLLOW_LABEL_JS = _PRELUDE + r"""
const [el, labels] = arguments;
return el.isConnected && isFollowButton(el, new Set(labels));
"""

# Like buttons are often icon-only: labels may sit on an inner <svg aria-label>
# or <title>. aria-pressed, when present, is the reliable state.
_LIKE_PRELUDE = _PRELUDE + r"""
const labelsOf = el => [
    el.getAttribute('aria-label'), el.getAttribute('title'), el.innerText,
    ...[...el.querySelectorAll('svg[aria-label], svg title')].map(s => s.getAttribute('aria-label') || s.textContent),
].map(norm);
// likedCss: matches the button once liked, where nothing else tells (Rumble)
const isUnliked = (el, wanted, likedCss) => {
    if (likedCss && el.matches(likedCss)) return false;
    // No labels: the button CSS alone identifies an unliked button (X's "like",
    // whose label carries the count), liked_css the liked one
    return el.hasAttribute('aria-pressed')
        ? el.getAttribute('aria-pressed') === 'false'
        : wanted.size === 0 || labelsOf(el).some(l => wanted.has(l));
};
"""

# First visible, not-yet-liked like button at least `minSize` px large
# (skips the small hearts of comments)
_FIND_LIKE_BUTTON_JS = _LIKE_PRELUDE + r"""
const [scopeCss, labels, buttonCss, minSize, likedCss] = arguments;
const wanted = new Set(labels);
// Strict scope: a page without the post's own like area has no like button to use
// (SoundCloud's player bar likes whatever track plays, not the page's)
const scope = scopeCss ? document.querySelector(scopeCss) : document.body;
if (!scope) return null;
for (const el of scope.querySelectorAll(buttonCss || 'button, [role="button"]')) {
    if (!el.offsetParent) continue;
    const rect = el.getBoundingClientRect();
    if (Math.max(rect.width, rect.height) < minSize) continue;
    if (isUnliked(el, wanted, likedCss)) return el;
}
return null;
"""

_IS_UNLIKED_JS = _LIKE_PRELUDE + r"""
const [el, labels, likedCss] = arguments;
return el.isConnected && isUnliked(el, new Set(labels), likedCss);
"""

# Looks of a like button: its classes and text (vote count). A change after the
# click confirms the like where the label stays the same (Rumble's "Upvote")
_LIKE_LOOKS_JS = "return arguments[0].isConnected ? arguments[0].className + '|' + arguments[0].innerText : null;"

# First visible, enabled text field matching `css` (textarea, input, contenteditable)
_FIND_EDITABLE_JS = r"""
const [css] = arguments;
for (const el of document.querySelectorAll(css)) {
    if (!el.offsetParent) continue;
    if (el.isContentEditable || ((el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') && !el.disabled && !el.readOnly)) return el;
}
return null;
"""

_EDITABLE_TEXT_JS = r"""
const [el] = arguments;
if (!el.isConnected) return null;
return ('value' in el && el.tagName !== 'DIV') ? el.value : el.innerText;
"""

_READ_TEXT_JS = r"""
const [css, maxLength] = arguments;
const nodes = css ? [...document.querySelectorAll(css)] : [];
const text = nodes.length ? nodes.map(n => n.innerText).join('\n') : document.body.innerText;
return text.slice(0, maxLength);
"""

# Scrolls the largest scrollable element in scope (dialogs, nested panes) or the
# window. Returns true if the position moved.
_SCROLL_SCOPE_JS = _PRELUDE + r"""
const [scopeCss] = arguments;
const scope = resolveScope(scopeCss);
let target = null;
for (const el of [scope, ...scope.querySelectorAll('*')]) {
    if (el.scrollHeight <= el.clientHeight + 20) continue;
    const overflowY = getComputedStyle(el).overflowY;
    if ((overflowY === 'auto' || overflowY === 'scroll') && (!target || el.scrollHeight > target.scrollHeight)) target = el;
}
if (!target) {
    const before = window.scrollY;
    window.scrollBy(0, window.innerHeight * 0.9);
    return window.scrollY !== before;
}
const before = target.scrollTop;
target.scrollTop += target.clientHeight * 0.9;
return target.scrollTop !== before;
"""


def collect_profile_links(
    driver: WebDriver, profile_url_re: str, scope_css: Optional[str] = None
) -> List[Tuple[str, str]]:
    """[(profile_href, card_text), ...] in page order."""
    return [tuple(pair) for pair in driver.execute_script(_COLLECT_PROFILE_LINKS_JS, scope_css, profile_url_re)]


def find_follow_buttons_with_profiles(
    driver: WebDriver,
    labels: Sequence[str],
    profile_url_re: str,
    scope_css: Optional[str] = None,
) -> List[Tuple[WebElement, str]]:
    return [
        tuple(pair)
        for pair in driver.execute_script(
            _FIND_BUTTONS_WITH_PROFILES_JS, scope_css, list(labels), profile_url_re
        )
    ]


def find_follow_button(
    driver: WebDriver,
    labels: Sequence[str],
    scope_css: Optional[str] = None,
    exclude: Optional[WebElement] = None,
) -> Optional[WebElement]:
    """First visible button or menu entry labelled with one of `labels`, `exclude` aside."""
    return driver.execute_script(_FIND_FOLLOW_BUTTON_JS, scope_css, list(labels), exclude)


def has_follow_label(driver: WebDriver, element: WebElement, labels: Sequence[str]) -> bool:
    """False once the button switched to "Following"/"Requested" (or was removed)."""
    try:
        return driver.execute_script(_HAS_FOLLOW_LABEL_JS, element, list(labels))
    except StaleElementReferenceException:
        return False


def find_like_button(
    driver: WebDriver,
    labels: Sequence[str],
    scope_css: Optional[str] = None,
    button_css: Optional[str] = None,
    min_size: int = 0,
    liked_css: Optional[str] = None,
) -> Optional[WebElement]:
    return driver.execute_script(
        _FIND_LIKE_BUTTON_JS, scope_css, list(labels), button_css, min_size, liked_css
    )


def like_looks(driver: WebDriver, element: WebElement) -> Optional[str]:
    """Taken before clicking a like button, for wait_until_liked(before=...)."""
    try:
        return driver.execute_script(_LIKE_LOOKS_JS, element)
    except WebDriverException:
        return None


def wait_until_liked(
    driver: WebDriver,
    element: WebElement,
    labels: Sequence[str],
    timeout: float = 5,
    liked_css: Optional[str] = None,
    before: Optional[str] = None,
) -> bool:
    """
    True once the button reads as liked, or, given its looks `before` the click
    (like_looks), once its classes / count changed.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if not driver.execute_script(_IS_UNLIKED_JS, element, list(labels), liked_css):
                return True
            if before is not None and driver.execute_script(_LIKE_LOOKS_JS, element) not in (before, None):
                return True
        except StaleElementReferenceException:
            return True
        cancellable_sleep(0.3)
    return False


# Visible link whose text matches a regex ("12 following", "1 234 followers")
_FIND_LINK_BY_TEXT_JS = r"""
const re = new RegExp(arguments[0], 'i');
for (const el of document.querySelectorAll('a, [role="link"]')) {
    const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
    if (el.offsetParent && re.test(text)) return el;
}
return null;
"""


def open_list_dialog(driver: WebDriver, dialog_css: str, link_re: str) -> bool:
    """
    Makes sure the account list shows in its dialog: loaded directly, Instagram's
    /followers/ and /following/ URLs show the profile only, the list opens from
    the link whose text matches `link_re`. True once the dialog shows.
    """
    from ..webpage_interactions.simulate_click import simulate_click

    if wait_for(driver, lambda d: find_visible(d, dialog_css), timeout=4):
        return True
    link = wait_for(driver, lambda d: d.execute_script(_FIND_LINK_BY_TEXT_JS, link_re), timeout=8)
    if link is None:
        return False
    simulate_click(driver, link, wait_time=5)
    return bool(wait_for(driver, lambda d: find_visible(d, dialog_css), timeout=10))


def sent_to_login(url: str) -> bool:
    """A search URL that landed on a login / sign-up page instead (logged-out visitor)."""
    return bool(re.search(r"^/(?:i/flow/login|i/jf/onboarding|login|signin|sign-in|accounts/login)(?:[/.]|$)", urlparse(url).path))


def find_visible(driver: WebDriver, css: str) -> Optional[WebElement]:
    """First element matching `css` that is rendered."""
    return driver.execute_script(
        "for (const el of document.querySelectorAll(arguments[0])) if (el.offsetParent) return el; return null;",
        css,
    )


def find_editable(driver: WebDriver, css: str) -> Optional[WebElement]:
    return driver.execute_script(_FIND_EDITABLE_JS, css)


def wait_until_emptied(driver: WebDriver, element: WebElement, timeout: float = 6) -> bool:
    """True once the field is empty (chat apps clear their input after sending)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = driver.execute_script(_EDITABLE_TEXT_JS, element)
        except StaleElementReferenceException:
            return True
        if not (text or "").strip():
            return True
        cancellable_sleep(0.3)
    return False


def read_text(driver: WebDriver, css: Optional[str] = None, max_length: int = 5000) -> str:
    """innerText of all elements matching `css` (whole page if none match)."""
    return driver.execute_script(_READ_TEXT_JS, css, max_length) or ""


def scroll_scope(driver: WebDriver, scope_css: Optional[str] = None) -> bool:
    return bool(driver.execute_script(_SCROLL_SCOPE_JS, scope_css))


def wait_for(driver: WebDriver, condition, timeout: float, poll: float = 0.5):
    """
    Polls `condition(driver)` until truthy. Returns its value, or None on timeout.
    Time spent held by a CAPTCHA / verification doesn't count (see cancellation).
    """
    deadline = time.monotonic() + timeout
    while True:
        deadline += wait_if_held()
        try:
            result = condition(driver)
        except WebDriverException:
            result = None
        if result:
            return result
        if time.monotonic() >= deadline:
            return None
        started = time.monotonic()
        cancellable_sleep(poll)
        deadline += max(0.0, time.monotonic() - started - poll)  # held during the sleep

def wait_until_label_changes(
    driver: WebDriver, element: WebElement, labels: Sequence[str], timeout: float = 5
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not has_follow_label(driver, element, labels):
            return True
        cancellable_sleep(0.3)
    return False
