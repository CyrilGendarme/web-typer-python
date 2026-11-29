"""
Detection of CAPTCHAs and verification pages (2FA code, checkpoint, bot check).

A simple "I'm not a robot" checkbox is clicked (try_solve_human_check). Anything
else is left to the operator: actions pause while one shows (see
cancellation.hold_actions and the DOM observer) and resume once it is solved.
"""

import logging
import random
import time
from typing import Optional

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.remote.webdriver import WebDriver

from ..cancellation import is_cancel_requested
from ..config import (
    CAPTCHA_AUTO_CLICK,
    CAPTCHA_AUTO_CLICK_WAIT,
    CAPTCHA_SPECIFIC_CLASSES,
    CAPTCHA_SPECIFIC_IDS,
)
from ..humanize import draw
from .focus import ensure_focus
__all__ = ["find_human_check", "present_human_check", "try_solve_human_check"]

logger = logging.getLogger(__name__)

# Visible challenge widgets and pages, in the current document. Invisible
# reCAPTCHA (score only, nothing to solve) is ignored, and so is a widget whose
# response token is filled: solved, waiting for the page to go on.
# Returns a description or null.
_FIND_HUMAN_CHECK_JS = r"""
const [frameRe, urlRe, textRe, classes, ids] = arguments;
const solved = [...document.querySelectorAll(
    '[name="g-recaptcha-response"], [name="h-captcha-response"], [name="cf-turnstile-response"]'
)].some(el => el.value);
if (solved) return null;
const vis = el => { const r = el.getBoundingClientRect(); return r.width > 40 && r.height > 40 && getComputedStyle(el).visibility !== 'hidden'; };
if (new RegExp(urlRe, 'i').test(location.href)) return `verification page (${location.pathname})`;
// Cloudflare Turnstile / hCaptcha draw their frame in a closed shadow root, out of
// reach of querySelectorAll: an empty answer field in a visible widget gives them away.
// (Invisible reCAPTCHA keeps an empty field in its corner badge: skipped.)
for (const field of document.querySelectorAll('[name="cf-turnstile-response"], [name="h-captcha-response"], [name="g-recaptcha-response"]')) {
    const widget = field.parentElement;
    if (!field.value && widget && vis(widget) && !field.closest('.grecaptcha-badge')) {
        return `CAPTCHA (${field.name.replace('-response', '')})`;
    }
}
const frames = new RegExp(frameRe, 'i');
for (const f of document.querySelectorAll('iframe')) {
    if (vis(f) && frames.test(f.src) && !/size=invisible/.test(f.src)) return `CAPTCHA (${new URL(f.src).hostname})`;
}
for (const c of classes) for (const el of document.getElementsByClassName(c)) if (vis(el)) return `CAPTCHA (.${c})`;
for (const i of ids) { const el = document.getElementById(i); if (el && vis(el)) return `CAPTCHA (#${i})`; }
const text = new RegExp(textRe, 'i');
for (const line of (document.body ? document.body.innerText : '').split('\n')) {
    if (line.length < 160 && text.test(line)) return `verification: "${line.trim()}"`;
}
return null;
"""

_HUMAN_CHECK_FRAMES = (
    r"recaptcha|hcaptcha\.com|challenges\.cloudflare\.com|captcha-delivery\.com|arkoselabs\.com"
    r"|funcaptcha\.com|geetest|/captcha"
)
_HUMAN_CHECK_URLS = r"/(?:auth_platform/)?(?:re)?captcha|/challenge|/checkpoint|/two_step_verification|/signin/v\d/challenge"
_HUMAN_CHECK_TEXTS = (
    r"i'?m not a robot|je ne suis pas un robot|ik ben geen robot|ich bin kein roboter"
    r"|verify (?:you are|you're) (?:a )?human|vérifiez que vous êtes (?:un )?humain|confirm you'?re human"
    r"|security check|vérification de sécurité|contrôle de sécurité"
    r"|enter the (?:\d-digit )?code|saisissez le code|entrez le code|two-factor|deux facteurs|authentication code|code d'authentification"
)


def find_human_check(driver: WebDriver) -> Optional[str]:
    """CAPTCHA, bot check or verification (2FA, checkpoint) showing in the current document."""
    return driver.execute_script(
        _FIND_HUMAN_CHECK_JS,
        _HUMAN_CHECK_FRAMES,
        _HUMAN_CHECK_URLS,
        _HUMAN_CHECK_TEXTS,
        list(CAPTCHA_SPECIFIC_CLASSES),
        list(CAPTCHA_SPECIFIC_IDS),
    )


# Scrolls the challenge widget (frame or Turnstile / hCaptcha container) to the middle
# of the screen. Returns true if one was found.
_SCROLL_TO_CHALLENGE_JS = r"""
const [frameRe] = arguments;
const frames = new RegExp(frameRe, 'i');
const target =
    [...document.querySelectorAll('iframe')].find(f => frames.test(f.src) && !/size=invisible/.test(f.src))
    || [...document.querySelectorAll('[name="cf-turnstile-response"], [name="h-captcha-response"]')]
        .map(field => field.parentElement).find(Boolean);
if (!target) return false;
target.scrollIntoView({block: 'center', inline: 'center'});
return true;
"""


# The "I'm not a robot" box: the checkbox frame of reCAPTCHA / hCaptcha, or the container
# of a widget whose frame is hidden in a closed shadow root (Turnstile, hCaptcha). The
# widget is about 300x70 with the box at its left (a container may be wider than the
# widget, which sits at its top left); the image challenge popups are bigger frames,
# left alone. Returns the element or null.
_FIND_CHECKBOX_JS = r"""
const ok = (el, maxWidth) => { const r = el.getBoundingClientRect(); return r.width > 40 && r.width < maxWidth && r.height > 40 && r.height < 120; };
const frames = [...document.querySelectorAll('iframe')].filter(f => ok(f, 420)
    && /recaptcha\/(?:api2|enterprise)\/anchor|hcaptcha\.com\/captcha\/.*checkbox|challenges\.cloudflare\.com/.test(f.src)
    && !/size=invisible/.test(f.src));
if (frames.length) return frames[0];
for (const field of document.querySelectorAll('[name="cf-turnstile-response"], [name="h-captcha-response"]')) {
    if (!field.value && field.parentElement && ok(field.parentElement, 2000)) return field.parentElement;
}
return null;
"""

_CHECKBOX_LEFT_OFFSET = 26  # px between the widget's left edge and the middle of its checkbox
_WIDGET_MID_HEIGHT = 33  # px between the widget's top edge and the middle of its checkbox
# An opaque widget (Turnstile) starts with an automatic check, then shows its
# checkbox: it gets this long to pass on its own before being clicked
_AUTO_PHASE_WAIT = (7.0, 9.0)


def _wait_cleared(driver: WebDriver, seconds: float) -> bool:
    """Polls until the check is gone (True), `seconds` elapsed or cancel requested."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not is_cancel_requested():
        time.sleep(0.5)
        if not find_human_check(driver):
            return True
    return False


def _click_checkbox(driver: WebDriver) -> Optional[bool]:
    """
    Clicks the checkbox if one shows. Returns None when there is none, True when
    the check passed by itself first, False once clicked.
    """
    box = driver.execute_script(_FIND_CHECKBOX_JS)
    if box is None:
        return None
    if box.tag_name != "iframe":
        if _wait_cleared(driver, random.uniform(*_AUTO_PHASE_WAIT)):
            return True
        box = driver.execute_script(_FIND_CHECKBOX_JS)
        if box is None:
            return None
    size = box.size
    ensure_focus(driver)
    # Offsets are from the element's centre (Selenium 4)
    dx = _CHECKBOX_LEFT_OFFSET - size["width"] / 2 + random.uniform(-4, 4)
    dy = (_WIDGET_MID_HEIGHT - size["height"] / 2 if box.tag_name != "iframe" else 0) + random.uniform(-5, 5)
    ActionChains(driver).move_to_element_with_offset(box, dx, dy).pause(random.uniform(0.2, 0.5)).click().perform()
    return False


def try_solve_human_check(driver: WebDriver) -> bool:
    """
    Clicks an "I'm not a robot" checkbox, then waits a bit (config.CAPTCHA_AUTO_CLICK_WAIT)
    for the check to pass. Image challenges and the like stay with the operator.

    Looks in the current document only. Returns True if the check is gone afterwards.
    """
    if not CAPTCHA_AUTO_CLICK:
        return False
    try:
        clicked = _click_checkbox(driver)
        if clicked is None:
            return False
        if clicked:
            logger.info("CAPTCHA passed by itself")
            return True
        logger.info("Clicked the \"I'm not a robot\" checkbox, waiting for the result")
        if _wait_cleared(driver, draw(CAPTCHA_AUTO_CLICK_WAIT)):
            logger.info("CAPTCHA passed after the click")
            return True
        return False
    except Exception as e:  # whatever fails, the CAPTCHA stays held for the operator
        logger.debug("Couldn't click the CAPTCHA checkbox: %s", e)
        return False


def present_human_check(driver: WebDriver) -> None:
    """
    Puts the challenge in front of the operator: browser window raised, widget
    scrolled into view. Solving it stays a human's job.
    """
    try:
        driver.switch_to.window(driver.current_window_handle)  # activates the tab / window
        driver.execute_script(_SCROLL_TO_CHALLENGE_JS, _HUMAN_CHECK_FRAMES)
    except WebDriverException as e:
        logger.debug("Couldn't bring the challenge into view: %s", e)
