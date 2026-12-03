"""
Detection of CAPTCHAs and verification pages (2FA code, checkpoint, bot check).

A simple "I'm not a robot" checkbox is clicked (try_solve_human_check), also when it sits
in frames nested in the page. Anything else (image challenges, 2FA codes, hard bot blocks)
is left to the operator: actions pause while one shows (see cancellation.hold_actions and
the DOM observer) and resume once it is solved.
"""

import atexit
import json
import logging
import os
import random
import threading
import time
from typing import Optional, Tuple
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.remote.webdriver import WebDriver

from ..cancellation import is_cancel_requested
from ..config import (
    CAPTCHA_AUTO_CLICK,
    CAPTCHA_AUTO_CLICK_LOOKUP,
    CAPTCHA_AUTO_CLICK_WAIT,
    CAPTCHA_LOG_PATH,
    CAPTCHA_SPECIFIC_CLASSES,
    CAPTCHA_SPECIFIC_IDS,
)
from ..humanize import draw
from .focus import ensure_focus

__all__ = [
    "BOT_BLOCK",
    "checks_solved",
    "close_helper",
    "find_human_check",
    "is_bot_block",
    "present_human_check",
    "try_solve_human_check",
]

logger = logging.getLogger(__name__)

# Prefix of the description of a block nobody can solve (DataDome "blocked" page): the
# browser itself is refused, waiting for the operator would only waste the hold timeout
BOT_BLOCK = "bot block"


def is_bot_block(description: str) -> bool:
    return description.startswith(BOT_BLOCK)


# Checks cleared by the automatic attempt, so that a login in progress can tell that one
# was passed under its feet (see engagement.login)
_solved = 0
_solved_lock = threading.Lock()


def checks_solved() -> int:
    """How many checks the automatic attempt cleared so far, in this process."""
    return _solved


def _mark_solved() -> bool:
    global _solved
    with _solved_lock:
        _solved += 1
    return True


_NOT_A_ROBOT = r"i'?m not a robot|je ne suis pas un robot|ik ben geen robot|ich bin kein roboter"

# Label of a checkbox, from its <label>, its aria-label or the block around it
_LABEL_OF_JS = r"""
const labelOf = el => ((el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute('aria-label')
    || (el.closest('label') || el.parentElement || {}).innerText || '').slice(0, 200);
"""

# Visible challenge widgets and pages, in the current document. Invisible
# reCAPTCHA (score only, nothing to solve) is ignored, and so is a widget whose
# response token is filled, or an "I'm not a robot" box ticked: solved, waiting for
# the page to go on.
# Returns a description or null.
_FIND_HUMAN_CHECK_JS = _LABEL_OF_JS + r"""
const [frameRe, urlRe, textRe, classes, ids, robotRe] = arguments;
const solved = [...document.querySelectorAll(
    '[name="g-recaptcha-response"], [name="h-captcha-response"], [name="cf-turnstile-response"]'
)].some(el => el.value);
if (solved) return null;
const robot = new RegExp(robotRe, 'i');
if ([...document.querySelectorAll('input[type="checkbox"]:checked, [role="checkbox"][aria-checked="true"]')]
        .some(box => robot.test(labelOf(box)))) return null;
const vis = el => { const r = el.getBoundingClientRect(); return r.width > 40 && r.height > 40 && getComputedStyle(el).visibility !== 'hidden'; };
// DataDome's "blocked" page (t=bv), as opposed to its solvable challenge (t=fe)
const blocked = /captcha-delivery\.com\/.*[?&]t=bv\b/;
if (blocked.test(location.href) || [...document.querySelectorAll('iframe')].some(f => blocked.test(f.src))) return 'bot block (DataDome)';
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
# Google's /challenge/pwd is the ordinary password step of the sign-in, not a check
_HUMAN_CHECK_URLS = (
    r"/(?:auth_platform/)?(?:re)?captcha|/challenge(?!/pwd)|/checkpoint|/two_step_verification"
    r"|/signin/v\d/challenge(?!/pwd)"
)
_HUMAN_CHECK_TEXTS = (
    _NOT_A_ROBOT
    + r"|verify (?:you are|you're) (?:a )?human|vérifiez que vous êtes (?:un )?humain|confirm you'?re human"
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
        _NOT_A_ROBOT,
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
# left alone. Failing that, a plain checkbox labelled "I'm not a robot". Returns the
# element or null.
_FIND_CHECKBOX_JS = _LABEL_OF_JS + r"""
const [robotRe] = arguments;
const ok = (el, maxWidth) => { const r = el.getBoundingClientRect(); return r.width > 40 && r.width < maxWidth && r.height > 40 && r.height < 120; };
const frames = [...document.querySelectorAll('iframe')].filter(f => ok(f, 420)
    && /recaptcha\/(?:api2|enterprise)\/anchor|hcaptcha\.com\/captcha\/.*checkbox|challenges\.cloudflare\.com/.test(f.src)
    && !/size=invisible/.test(f.src));
if (frames.length) return frames[0];
for (const field of document.querySelectorAll('[name="cf-turnstile-response"], [name="h-captcha-response"]')) {
    if (!field.value && field.parentElement && ok(field.parentElement, 2000)) return field.parentElement;
}
const robot = new RegExp(robotRe, 'i');
const shown = el => { const r = el.getBoundingClientRect(); return r.width >= 8 && r.height >= 8 && getComputedStyle(el).visibility !== 'hidden'; };
for (const box of document.querySelectorAll('input[type="checkbox"], [role="checkbox"]')) {
    if (box.checked || box.getAttribute('aria-checked') === 'true' || !robot.test(labelOf(box))) continue;
    // A styled checkbox is often invisible itself, its label is what shows
    const target = shown(box) ? box : (box.labels && box.labels[0]);
    if (target && shown(target)) return target;
}
return null;
"""

_CHECKBOX_LEFT_OFFSET = 26  # px between the widget's left edge and the middle of its checkbox
_WIDGET_MID_HEIGHT = 33  # px between the widget's top edge and the middle of its checkbox
# An opaque widget (Turnstile) starts with an automatic check, then shows its
# checkbox: it gets this long to pass on its own before being clicked
_AUTO_PHASE_WAIT = (7.0, 9.0)


def _wait_cleared(session: "_Session", seconds: float) -> bool:
    """Polls until the check is gone (True), `seconds` elapsed or cancel requested."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not is_cancel_requested():
        time.sleep(0.5)
        if not find_human_check(session.top()):
            return True
    return False


def _find_checkbox(driver: WebDriver):
    return driver.execute_script(_FIND_CHECKBOX_JS, _NOT_A_ROBOT)


def _is_widget(box) -> bool:
    """A reCAPTCHA / hCaptcha / Turnstile widget (box at its left), not a plain checkbox."""
    return box.tag_name in ("iframe", "div") and box.get_attribute("role") != "checkbox"


# Once inside a frame: reCAPTCHA's anchor box, hCaptcha's checkbox, or a plain checkbox
# labelled "I'm not a robot". Returns the element or null.
_FIND_IN_FRAME_JS = _LABEL_OF_JS + r"""
const [robotRe] = arguments;
const shown = el => { const r = el.getBoundingClientRect(); return r.width >= 8 && r.height >= 8 && getComputedStyle(el).visibility !== 'hidden'; };
for (const el of document.querySelectorAll('#recaptcha-anchor, div#checkbox[role="checkbox"]')) {
    if (shown(el) && el.getAttribute('aria-checked') !== 'true') return el;
}
const robot = new RegExp(robotRe, 'i');
for (const box of document.querySelectorAll('input[type="checkbox"], [role="checkbox"]')) {
    if (box.checked || box.getAttribute('aria-checked') === 'true' || !robot.test(labelOf(box))) continue;
    const target = shown(box) ? box : (box.labels && box.labels[0]);
    if (target && shown(target)) return target;
}
return null;
"""

_MAX_FRAME_DEPTH = 3


def _move_and_click(view: WebDriver, box, dx: float = 0.0, dy: float = 0.0) -> None:
    """
    Brings the pointer to the point (`dx`, `dy`) from the centre of `box` along a short,
    slightly wandering path that slows down on arrival, then clicks: a hand doesn't
    teleport, and CAPTCHAs score the movement.
    """
    tx, ty = round(dx), round(dy)
    sx, sy = tx + round(random.uniform(-140, 140)), ty + round(random.uniform(-80, 80))
    try:
        actions = ActionChains(view).move_to_element_with_offset(box, sx, sy).pause(random.uniform(0.05, 0.15))
        steps = random.randint(4, 7)
        x, y = sx, sy
        for i in range(1, steps + 1):
            ease = 1 - (1 - i / steps) ** 2
            last = i == steps
            nx = tx if last else round(sx + (tx - sx) * ease + random.uniform(-3, 3))
            ny = ty if last else round(sy + (ty - sy) * ease + random.uniform(-3, 3))
            actions.move_by_offset(nx - x, ny - y).pause(random.uniform(0.02, 0.09))
            x, y = nx, ny
        actions.pause(random.uniform(0.15, 0.45)).click().perform()
    except WebDriverException as e:  # the starting point may fall outside the window
        logger.debug("Wandering path refused (%s), moving straight", str(e).splitlines()[0])
        ActionChains(view).move_to_element_with_offset(box, tx, ty).pause(random.uniform(0.2, 0.5)).click().perform()


def _click_in_frames(session: WebDriver, depth: int = 0) -> bool:
    """Clicks the checkbox in the frame `session` is in, else in the frames inside it (depth first)."""
    box = session.execute_script(_FIND_IN_FRAME_JS, _NOT_A_ROBOT)
    if box is not None:
        _move_and_click(session, box)
        return True
    if depth >= _MAX_FRAME_DEPTH:
        return False
    for index in range(min(len(session.find_elements(By.TAG_NAME, "iframe")), 10)):
        try:
            frame = session.find_elements(By.TAG_NAME, "iframe")[index]
            if frame.size["width"] < 20 or frame.size["height"] < 20:
                continue
            session.switch_to.frame(frame)
        except (WebDriverException, IndexError):
            continue
        try:
            if _click_in_frames(session, depth + 1):
                return True
        finally:
            session.switch_to.parent_frame()
    return False


class _Session:
    """
    Where the CAPTCHA is looked for and clicked: a second WebDriver session on the same
    browser. It has its own frame context, so the thread driving the page (a login moving
    between iframes) can't pull the document from under it, and the frames nested in the
    page can be walked into (Facebook / Instagram nest their reCAPTCHA two cross-origin
    frames deep). Without one (Firefox), the first session is used, current frame included.
    """

    def __init__(self, driver: WebDriver):
        self.driver = driver

    def _open(self) -> Optional[WebDriver]:
        caps = self.driver.capabilities
        edge = "ms:edgeOptions" in caps
        address = (caps.get("ms:edgeOptions") or caps.get("goog:chromeOptions") or {}).get("debuggerAddress")
        if not address:  # Firefox
            return None
        options = EdgeOptions() if edge else ChromeOptions()
        options.debugger_address = address
        return webdriver.Edge(options=options) if edge else webdriver.Chrome(options=options)

    def _helper(self) -> Optional[WebDriver]:
        with _helpers_lock:
            if self.driver not in _helpers:
                try:
                    _helpers[self.driver] = self._open()
                except WebDriverException as e:
                    logger.debug("No second session, using the main one: %s", str(e).splitlines()[0])
                    _helpers[self.driver] = None
            return _helpers[self.driver]

    def top(self) -> WebDriver:
        """A session on the top document of the tab the driver works in."""
        helper = self._helper()
        if helper is None:
            return self.driver
        try:
            helper.switch_to.window(self.driver.current_window_handle)
            helper.switch_to.default_content()
        except WebDriverException:  # the kept session died (browser restarted): open another
            close_helper(self.driver)
            helper = self._helper()
            if helper is None:
                return self.driver
            helper.switch_to.window(self.driver.current_window_handle)
        return helper


# One second session per driver, kept for the run: starting a driver takes seconds
_helpers: "WeakKeyDictionary[WebDriver, Optional[WebDriver]]" = WeakKeyDictionary()
_helpers_lock = threading.Lock()


def close_helper(driver: WebDriver) -> None:
    """Ends the second session of `driver`, if any (the browser isn't touched)."""
    with _helpers_lock:
        helper = _helpers.pop(driver, None)
    if helper is not None:
        try:
            helper.service.stop()
        except Exception:
            pass


@atexit.register
def _close_all_helpers() -> None:
    """A second driver left running would outlive the program."""
    for driver in list(_helpers):
        close_helper(driver)


def _click_checkbox(session: _Session) -> Optional[bool]:
    """
    Clicks the checkbox if one shows. Returns None when there is none, True when
    the check passed by itself first, False once clicked.
    """
    view = session.top()
    box = _find_checkbox(view)
    if box is None:
        if not view.execute_script("return document.querySelector('iframe') !== null"):
            return None
        ensure_focus(session.driver)
        return False if _click_in_frames(view) else None
    if box.tag_name == "div" and _is_widget(box):
        if _wait_cleared(session, random.uniform(*_AUTO_PHASE_WAIT)):
            return True
        view = session.top()
        box = _find_checkbox(view)
        if box is None:
            return None
    ensure_focus(session.driver)
    if _is_widget(box):
        size = box.size
        # Offsets are from the element's centre (Selenium 4)
        dx = _CHECKBOX_LEFT_OFFSET - size["width"] / 2 + random.uniform(-4, 4)
        dy = (_WIDGET_MID_HEIGHT - size["height"] / 2 if box.tag_name != "iframe" else 0) + random.uniform(-5, 5)
        _move_and_click(view, box, dx, dy)
    else:
        _move_and_click(view, box)
    return False


def _try_solve(driver: WebDriver) -> Tuple[bool, str]:
    """(solved, outcome): what happened, in a word, for the log."""
    session = _Session(driver)
    try:
        deadline = time.monotonic() + CAPTCHA_AUTO_CLICK_LOOKUP
        failure_logged = False
        while True:
            try:
                clicked = _click_checkbox(session)
            except WebDriverException as e:  # page navigating, tab closing...: look again
                clicked = None
                if not failure_logged:
                    failure_logged = True
                    logger.warning("CAPTCHA lookup failed, retrying: %s", str(e).splitlines()[0])
            if clicked is not None:
                break
            if time.monotonic() >= deadline or is_cancel_requested():
                logger.info("No checkbox to click: left to the operator")
                return False, "no-checkbox"
            time.sleep(0.5)
            try:
                gone = not find_human_check(session.top())
            except WebDriverException:
                gone = False
            if gone:
                logger.info("CAPTCHA gone by itself")
                return _mark_solved(), "gone-by-itself"
        if clicked:
            logger.info("CAPTCHA passed by itself")
            return _mark_solved(), "passed-by-itself"
        logger.info("Clicked the \"I'm not a robot\" checkbox, waiting for the result")
        if _wait_cleared(session, draw(CAPTCHA_AUTO_CLICK_WAIT)):
            logger.info("CAPTCHA passed after the click")
            return _mark_solved(), "passed-after-click"
        logger.info("CAPTCHA still there after the click (image challenge?): left to the operator")
        return False, "challenge-after-click"
    except Exception as e:  # whatever fails, the CAPTCHA stays held for the operator
        logger.warning("Couldn't solve the CAPTCHA automatically: %s", str(e).splitlines()[0] if str(e) else type(e).__name__)
        # The second session may be the broken part (its driver died: "Max retries
        # exceeded"): a fresh one is opened next time instead of failing again
        close_helper(driver)
        return False, "error"


def _record(driver: WebDriver, description: str, outcome: str, seconds: float) -> None:
    """One line in config.CAPTCHA_LOG_PATH: site, kind of check and what the attempt did."""
    try:
        line = json.dumps(
            {
                "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "site": urlparse(driver.current_url).hostname,
                "check": description,
                "outcome": outcome,
                "seconds": round(seconds, 1),
            },
            ensure_ascii=False,
        )
        os.makedirs(os.path.dirname(CAPTCHA_LOG_PATH), exist_ok=True)
        with open(CAPTCHA_LOG_PATH, "a", encoding="utf-8") as log:
            log.write(line + "\n")
    except Exception as e:
        logger.debug("CAPTCHA log not written: %s", e)


def try_solve_human_check(driver: WebDriver, description: str = "") -> bool:
    """
    Clicks an "I'm not a robot" checkbox, then waits a bit (config.CAPTCHA_AUTO_CLICK_WAIT)
    for the check to pass. The checkbox gets config.CAPTCHA_AUTO_CLICK_LOOKUP seconds to
    show: a verification page is detected before its widget is drawn. Image challenges
    and the like stay with the operator.

    Looks in the page and in the frames nested in it. Returns True if the check is gone
    afterwards. `description` (what find_human_check said) goes to config.CAPTCHA_LOG_PATH
    with the outcome.
    """
    if not CAPTCHA_AUTO_CLICK:
        return False
    started = time.monotonic()
    solved, outcome = _try_solve(driver)
    _record(driver, description, outcome, time.monotonic() - started)
    return solved


def present_human_check(driver: WebDriver) -> None:
    """
    Puts the challenge in front of the operator: browser window raised, widget
    scrolled into view. Solving it stays a human's job.
    """
    try:
        driver.switch_to.window(driver.current_window_handle)  # activates the tab / window
        driver.execute_script(_SCROLL_TO_CHALLENGE_JS, _HUMAN_CHECK_FRAMES)
    except Exception as e:  # best effort: the operator can still find it themselves
        logger.debug("Couldn't bring the challenge into view: %s", e)
