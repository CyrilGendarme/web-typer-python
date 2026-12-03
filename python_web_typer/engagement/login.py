"""
Automatic login from config.CREDENTIALS, one declarative step list per platform.

Steps were written from the real pages (cookie banner, iframe, one- or two-step
forms). When a required step can't be done, the page is dumped (screenshot +
visible fields and buttons) to config.LOGIN_DEBUG_DIR so the step list can be
fixed. CAPTCHAs and verification pages (2FA code, checkpoint, bot check) are left
to the operator: the login pauses while one shows (up to
config.LOGIN_HUMAN_CHECK_TIMEOUT), then goes on.
A page saying the login or password is wrong stops the login at once
(BadCredentials), with the message shown by the platform.
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse
from typing import Callable, Dict, List, Optional, Tuple

from selenium.common.exceptions import (
    ElementNotInteractableException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement

from ..cancellation import cancellable_sleep
from ..config import (
    CREDENTIALS,
    LOGIN_DEBUG_DIR,
    LOGIN_HUMAN_CHECK_TIMEOUT,
    LOGIN_VERIFICATION_TIMEOUT,
)
from ..humanize import Humanized, draw
from ..webpage_interactions.focus import ensure_focus
from ..webpage_interactions.human_check import checks_solved, find_human_check
from ..webpage_interactions.simulate_click import simulate_click
from ..webpage_interactions.simulate_typing import simulate_typing
from .dom import find_follow_button, find_visible, wait_for
from .platforms import PLATFORMS

__all__ = ["LOGIN_SPECS", "BadCredentials", "BotBlocked", "HumanCheckCallback", "check_session", "credentials", "login_platforms", "auto_login", "is_logged_in", "dump_page"]

logger = logging.getLogger(__name__)

# Pause between two steps (reading the page, moving to the next field)
_STEP_PAUSE = Humanized(1.2, 2.5, min=0.5)
# Seconds a site gets to go on by itself once its check was passed, before the credentials
# are submitted again
_RESUBMIT_AFTER_CHECK = 15

# (platform, description) called when a CAPTCHA / verification waits for the operator
HumanCheckCallback = Callable[[str, str], None]


class LoginFailed(Exception):
    pass


class BotBlocked(Exception):
    """
    The platform's bot protection refused the automated browser (no CAPTCHA to
    solve). Retrying only prolongs the block: log in by hand instead.
    """

    def __init__(self, platform: str, message: str):
        super().__init__(f"[{platform}] Automated browser blocked by the site's bot protection: \"{message}\"")
        self.platform = platform
        self.message = message


class BadCredentials(ValueError):
    """The platform refused the login or the password. `message` is its own wording."""

    def __init__(self, platform: str, message: str):
        super().__init__(f"[{platform}] Login refused, check the login / password: \"{message}\"")
        self.platform = platform
        self.message = message


# ---------------------------
# Steps
# ---------------------------


@dataclass(frozen=True)
class Step:
    """
    kind: "click" (css or button labels), "fill" (field = "login"/"password"),
    "frame" (enter the iframe matching css), "submit" (Enter in the last filled
    field, or click css / labels). Optional steps are skipped when nothing
    matches within `timeout` (cookie banners only shown once per profile).
    """

    kind: str
    css: Optional[str] = None
    labels: Tuple[str, ...] = ()
    field: Optional[str] = None
    optional: bool = False
    # Generous: the page after a submit can take a while (Mixcloud sends an email first)
    timeout: float = 30

    def describe(self) -> str:
        target = self.field or self.css or "/".join(self.labels[:3]) or "Enter"
        return f"{self.kind} {target}"


def dismiss(css: Optional[str] = None, *labels: str, timeout: float = 6) -> Step:
    return Step("click", css, tuple(labels), optional=True, timeout=timeout)


def click(css: Optional[str] = None, *labels: str) -> Step:
    return Step("click", css, tuple(labels))


def maybe_click(css: Optional[str] = None, *labels: str, timeout: float = 8) -> Step:
    """A click only some variants of the page need (A/B tests, flows that change)."""
    return Step("click", css, tuple(labels), optional=True, timeout=timeout)


def fill(field: str, css: str, timeout: float = 30) -> Step:
    return Step("fill", css, field=field, timeout=timeout)


def frame(css: str) -> Step:
    return Step("frame", css)


def submit(css: Optional[str] = None, *labels: str) -> Step:
    return Step("submit", css, tuple(labels))


# Cookie banners: refuse what can be refused (normalised labels, see dom.py)
_REFUSE_OPTIONAL_COOKIES = (
    "refuser les cookies optionnels",
    "decline optional cookies",
    "only allow essential cookies",
    "optionele cookies weigeren",
    "optionale cookies ablehnen",
)
# "Next step" buttons of multi-step forms (normalised labels, see dom.py)
_CONTINUE_LABELS = ("continue", "continuer", "doorgaan", "weiter", "next", "suivant")

# Buttons offered by error pages ("Sorry, something went wrong")
_TRY_AGAIN_LABELS = (
    "click here to try that again",
    "try again",
    "retry",
    "réessayer",
    "cliquez ici pour réessayer",
    "opnieuw proberen",
    "erneut versuchen",
)
_REJECT_ALL = ("reject all", "tout refuser", "rejeter", "reject", "alles weigeren", "alle ablehnen")


# Buttons skipping an offer met after login (normalised labels, see dom.py)
_NOT_NOW = (
    "not now", "pas maintenant", "skip", "passer", "ignorer", "plus tard", "later",
    "nu niet", "overslaan", "jetzt nicht", "überspringen",
)


@dataclass(frozen=True)
class LoginSpec:
    url: str
    steps: Tuple[Step, ...]
    # Session cookie set once logged in, on the domain reached after login
    session_cookie: Optional[str] = None
    # Element only shown to logged-out visitors (login button, password field)
    logged_out_css: str = 'input[type="password"]'
    # Pages met once the credentials passed, before the site's session is set
    # (Google's passkey offer): URL regex -> labels of the button that skips them.
    # Without such a button, the page's "continue" URL parameter is followed.
    interstitials: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()


LOGIN_SPECS: Dict[str, LoginSpec] = {
    "facebook": LoginSpec(
        url="https://www.facebook.com/login",
        steps=(
            dismiss(None, *_REFUSE_OPTIONAL_COOKIES),
            fill("login", 'input[name="email"]'),
            fill("password", 'input[name="pass"]'),
            submit(),
        ),
        session_cookie="c_user",
    ),
    "instagram": LoginSpec(
        url="https://www.instagram.com/accounts/login/",
        steps=(
            dismiss(None, *_REFUSE_OPTIONAL_COOKIES),
            # A profile remembered by the browser gets a "Continue as <name>" chooser first
            maybe_click(None, "utiliser un autre profil", "use another profile", "gebruik een ander profiel",
                        "anderes profil verwenden", timeout=5),
            fill("login", 'input[name="email"], input[name="username"]'),
            fill("password", 'input[name="pass"], input[name="password"]'),
            submit(),
        ),
        session_cookie="sessionid",
    ),
    # Form in an iframe: email -> Continue -> password
    "soundcloud": LoginSpec(
        url="https://soundcloud.com/signin",
        steps=(
            dismiss("#onetrust-reject-all-handler"),
            frame('iframe[src*="secure.soundcloud.com"]'),
            fill("login", "#sign_in_up_email"),
            click('#sign_in_up_submit, [data-testid="sign_in_up_submit"]'),
            fill("password", 'input[type="password"]'),
            submit(),
        ),
        session_cookie="oauth_token",
        # The form is in an iframe, only loaded for logged-out visitors
        logged_out_css='iframe[src*="secure.soundcloud.com"]',
    ),
    # /login/ opens the login modal: email -> Continue -> "with your password" -> password
    "mixcloud": LoginSpec(
        url="https://www.mixcloud.com/login/",
        steps=(
            # Old top banner ("OK") or newer consent box ("Reject all")
            dismiss(None, *_REJECT_ALL, "ok"),
            fill("login", 'input[name="email"][autocomplete="username"], input[name="email"]'),
            submit(),
            # Some variants email a one-time code first, others ask the password directly
            maybe_click(None, "log in with your password", "se connecter avec votre mot de passe"),
            fill("password", 'input[type="password"]'),
            # Enter in the password field doesn't always submit
            submit(None, *_CONTINUE_LABELS),
        ),
        # The top bar's login button, or any link to the login page (2026-11 layout)
        logged_out_css=(
            '[data-testid="top-nav-login-button"], [data-testid="top-nav-login-button-your-account"], '
            'a[href="/login/"], a[href="https://www.mixcloud.com/login/"]'
        ),
    ),
    # Google account: email -> Next -> password
    "youtube": LoginSpec(
        url="https://accounts.google.com/ServiceLogin?service=youtube&continue=https://www.youtube.com/",
        steps=(
            fill("login", "#identifierId"),
            submit(),
            fill("password", 'input[name="Passwd"]'),
            submit(),
        ),
        session_cookie="LOGIN_INFO",
        logged_out_css="#identifierId, input[name='Passwd']",
        # "Create a passkey?", "Set a home address" and other offers after the
        # password (accounts.google.com speedbumps, gds.google.com account setup):
        # LOGIN_INFO is only set back on youtube.com
        interstitials=(
            (r"^https://accounts\.google\.com/.*/speedbump/", _NOT_NOW),
            (r"^https://gds\.google\.com/", _NOT_NOW),
        ),
    ),
    "rumble": LoginSpec(
        url="https://rumble.com/login.php",
        steps=(
            dismiss("#ketch-banner-button-secondary", *_REJECT_ALL),
            fill("login", 'input[name="username"]'),
            fill("password", 'input[name="password"]'),
            submit(),
        ),
        # The login form (auth.rumble.com), or the top bar's "Sign in" link on any page
        logged_out_css='input[type="password"], a[href="/login.php"], a[href="https://rumble.com/login.php"]',
    ),
    # Modal opened from the top bar. Kasada bot protection (KP_UIDz cookie) may
    # silently ignore the submit of an automated browser: "Log in by hand" then.
    "kick": LoginSpec(
        url="https://kick.com/",
        steps=(
            dismiss(None, *_REJECT_ALL),
            click('[data-testid="login"]'),
            fill("login", 'input[name="emailOrUsername"]'),
            fill("password", 'input[name="password"]'),
            # Enter doesn't submit; a tab above the form has the same "Log in" label
            submit('form button[type="submit"]'),
        ),
        logged_out_css='[data-testid="login"]',
    ),
    # Email login form; TikTok often follows with a puzzle CAPTCHA (left to the operator)
    "tiktok": LoginSpec(
        url="https://www.tiktok.com/login/phone-or-email/email",
        steps=(
            dismiss(None, *_REJECT_ALL),
            fill("login", 'input[name="username"]'),
            fill("password", 'input[type="password"]'),
            submit('button[data-e2e="login-button"]'),
        ),
        session_cookie="sessionid",
    ),
    # Two steps: username / email -> Next -> password -> Log in. An "unusual
    # activity" step asking the username or phone again is left to the operator
    "x": LoginSpec(
        url="https://x.com/i/flow/login",
        steps=(
            dismiss(None, *_REJECT_ALL),
            fill("login", 'input[name="username_or_email"], input[autocomplete="username"], input[name="text"]'),
            # The password field is already in the page, hidden: "Continue" shows it
            # (Enter in the username field doesn't)
            submit('button[type="submit"]', *_CONTINUE_LABELS),
            fill("password", 'input[name="password"]:not([aria-hidden="true"])'),
            submit(None, "log in", "se connecter", "connexion", "inloggen", "anmelden"),
        ),
        session_cookie="auth_token",
    ),
    "twitch": LoginSpec(
        url="https://www.twitch.tv/login",
        steps=(
            dismiss(None, *_REJECT_ALL),
            fill("login", "#login-username"),
            # Newer flow: email -> "Continue" -> password (older: both fields at once)
            maybe_click(None, *_CONTINUE_LABELS),
            fill("password", '#password-input, input[type="password"]'),
            submit('[data-a-target="passport-login-button"]', "log in", "se connecter", *_CONTINUE_LABELS),
        ),
        session_cookie="auth-token",
        # The two-step form shows the email field alone at first
        logged_out_css='#login-username, input[type="password"]',
    ),
}


# ---------------------------
# Running the steps
# ---------------------------

# Visible fields and buttons, for the debug dump of a blocked login
_DUMP_PAGE_JS = r"""
const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
const t = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 80);
const attrs = el => Object.fromEntries(['type', 'name', 'id', 'autocomplete', 'aria-label', 'placeholder', 'data-testid', 'data-a-target']
    .map(a => [a, el.getAttribute(a)]).filter(([, v]) => v));
return {
    url: location.href,
    title: document.title,
    inputs: [...document.querySelectorAll('input, textarea')].filter(el => vis(el) && el.type !== 'hidden').map(attrs),
    buttons: [...document.querySelectorAll('button, [role="button"], a, input[type=submit]')].filter(vis)
        .map(el => [el.tagName, t(el.innerText || el.value || el.getAttribute('aria-label')), attrs(el)]).filter(b => b[1]).slice(0, 80),
    iframes: [...document.querySelectorAll('iframe')].filter(vis).map(f => f.src.slice(0, 200)),
    text: (document.body.innerText || '').slice(0, 2000),
};
"""


def dump_page(driver: WebDriver, platform: str, reason: str) -> Optional[str]:
    """Saves a screenshot and the visible controls of the current page. Returns the file prefix."""
    os.makedirs(LOGIN_DEBUG_DIR, exist_ok=True)
    prefix = os.path.join(LOGIN_DEBUG_DIR, f"{platform}-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        driver.save_screenshot(prefix + ".png")
        page = driver.execute_script(_DUMP_PAGE_JS)
        with open(prefix + ".json", "w", encoding="utf-8") as f:
            json.dump({"reason": reason, **page}, f, indent=1, ensure_ascii=False)
    except (WebDriverException, OSError) as e:
        logger.warning("[%s] Page dump failed: %s", platform, e)
        return None
    return prefix


# A field that can be typed into now: drawn with a size, not see-through or
# disabled (X keeps its password field in the page, hidden, until "Next")
_FIND_USABLE_FIELD_JS = r"""
for (const el of document.querySelectorAll(arguments[0])) {
    if (!el.offsetParent || el.disabled || el.readOnly) continue;
    const rect = el.getBoundingClientRect(), style = getComputedStyle(el);
    if (rect.width < 2 || rect.height < 2 || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) continue;
    return el;
}
return null;
"""


def _find(driver: WebDriver, step: Step) -> Optional[WebElement]:
    if step.kind == "fill":
        return driver.execute_script(_FIND_USABLE_FIELD_JS, step.css)
    if step.css:
        element = find_visible(driver, step.css)
        if element is not None:
            return element
    if step.labels:
        return find_follow_button(driver, step.labels)
    return None


class _LoginRun:
    """One login attempt: runs the steps, remembering the iframe they work in."""

    def __init__(self, driver: WebDriver, platform: str, creds: dict, on_human_check: Optional[HumanCheckCallback]):
        self.driver = driver
        self.platform = platform
        self.creds = creds
        self.on_human_check = on_human_check
        self.frame_css: Optional[str] = None
        self.last_field: Optional[WebElement] = None
        self._alerted: Optional[str] = None
        self.checks_passed = 0
        self.solved_at_start = checks_solved()

    # ----- iframe -----

    def _enter_frame(self) -> bool:
        self.driver.switch_to.default_content()
        element = find_visible(self.driver, self.frame_css)
        if element is None:
            return False
        # Cross-origin frames don't scroll the outer page: their fields would sit off screen
        self.driver.execute_script("arguments[0].scrollIntoView({block: 'start'});", element)
        self.driver.switch_to.frame(element)
        return True

    def _reenter_frame(self) -> None:
        """After an error: the iframe may have been reloaded, leaving us in a dead document."""
        if self.frame_css:
            try:
                self._enter_frame()
            except WebDriverException:
                pass

    # ----- waiting, with CAPTCHA / verification pauses -----

    def human_check(self) -> Optional[str]:
        """Description of a CAPTCHA or verification page showing (page or login iframe), else None."""
        try:
            self.driver.switch_to.default_content()
            found = find_human_check(self.driver)
            if not found and self.frame_css:
                found = self._enter_frame() and find_human_check(self.driver)
            return found or None
        except WebDriverException:
            return None
        finally:
            self._reenter_frame()

    def pause_for_human_check(self) -> bool:
        """
        If a CAPTCHA / verification shows, alerts once and waits until it's gone
        (solved by the operator). Returns True if there was one.
        """
        _check_page(self.driver, self.platform)  # unsolvable block / refused login: no point waiting
        self._reenter_frame()
        found = self.human_check()
        if not found:
            return False
        if found != self._alerted:
            self._alerted = found
            logger.warning("[%s] %s: solve it in the browser, the login goes on afterwards", self.platform, found)
            if self.on_human_check:
                self.on_human_check(self.platform, found)
        deadline = time.monotonic() + LOGIN_HUMAN_CHECK_TIMEOUT
        while time.monotonic() < deadline:
            cancellable_sleep(2)
            _check_page(self.driver, self.platform)
            self._reenter_frame()
            if not self.human_check():
                logger.info("[%s] Check passed, resuming", self.platform)
                self.checks_passed += 1
                return True
        raise LoginFailed(f"{found}: not solved within {LOGIN_HUMAN_CHECK_TIMEOUT}s")

    def wait_for(self, condition, timeout: float):
        """
        dom.wait_for, pausing (without consuming the timeout) while a human check
        shows. If the page shows an error with a "try again" button, it is
        clicked once and the wait starts over.
        """
        retried = False
        while True:
            result = wait_for(self.driver, condition, timeout)
            if result is not None:
                return result
            if self.pause_for_human_check():
                continue
            if retried or not self._click_try_again():
                return None
            retried = True

    def _click_try_again(self) -> bool:
        try:
            button = find_follow_button(self.driver, _TRY_AGAIN_LABELS)
            if button is None:
                return False
            logger.info("[%s] Page error, clicking \"%s\"", self.platform, button.text.strip())
            simulate_click(self.driver, button, wait_time=3)
        except WebDriverException:
            return False
        cancellable_sleep(3)
        return True

    # ----- steps -----

    def run(self, step: Step) -> None:
        try:
            self._run(step)
        except (StaleElementReferenceException, ElementNotInteractableException) as e:
            # The page re-rendered under us (SoundCloud reloads its iframe): retry once
            logger.debug("[%s] %s: %s, retrying", self.platform, step.describe(), type(e).__name__)
            cancellable_sleep(1.5)
            self._reenter_frame()
            self._run(step)

    def _run(self, step: Step) -> None:
        driver = self.driver
        if step.kind == "frame":
            self.frame_css = step.css
            if not self.wait_for(lambda d: self._enter_frame(), step.timeout):
                raise LoginFailed(f"iframe {step.css} not found")
            return

        if step.kind == "submit" and not (step.css or step.labels):
            if self.last_field is None:
                raise LoginFailed("nothing to submit")
            ensure_focus(driver)
            self.last_field.send_keys(Keys.ENTER)
            return

        def find(d):
            # The operator may pick another tab meanwhile: a hidden page stops drawing
            # (Google's password step froze mid-transition), so keep ours in front
            ensure_focus(d)
            return _find(d, step)

        element = self.wait_for(find, step.timeout)
        if element is None:
            raise LoginFailed(f"{step.describe()}: not found")

        if step.kind == "fill":
            simulate_click(driver, element, wait_time=3)
            simulate_typing(driver, element, self.creds[step.field])
            self.last_field = element
            return
        if not simulate_click(driver, element, wait_time=5):
            raise LoginFailed(f"{step.describe()}: click failed")


# ---------------------------
# Refused credentials
# ---------------------------

# A short line of the page combining a failure word with a credential word, e.g.
# "The password that you've entered is incorrect", "Impossible de trouver ce compte"
_FAILURE_RE = re.compile(
    r"incorrect|invalid|wrong|isn't connected|doesn't belong|does not (?:exist|belong|match)"
    r"|(?:couldn't|could not|can't|cannot) find|not recogni[sz]ed|no account"
    r"|not valid|non[- ]valide|pas valide|invalide|erron[ée]|introuvable|impossible de trouver|n'est associ[ée]|n'appartient|n'existe pas|aucun compte"
    r"|onjuist|ongeldig|niet gevonden|bestaat niet|falsch|ungültig|nicht gefunden|existiert nicht"
)
_CREDENTIAL_RE = re.compile(
    r"password|username|e-?mail|phone|account|credentials|login"
    r"|mot de passe|identifiant|nom d'utilisateur|adresse|num[ée]ro|compte"
    r"|wachtwoord|gebruikersnaam|passwort|benutzername|konto"
)
_MAX_ERROR_LINE = 200


def find_credential_error(text: str) -> Optional[str]:
    """First line of `text` saying the login or password is wrong, else None."""
    for line in text.splitlines():
        line = line.strip()
        normalized = re.sub(r"\s+", " ", line.replace("\u2019", "'")).lower()
        if (
            len(normalized) <= _MAX_ERROR_LINE
            and _FAILURE_RE.search(normalized)
            and _CREDENTIAL_RE.search(normalized)
        ):
            return line
    return None


# Bot protection pages that can't be solved (DataDome "t=bv", Cloudflare / Akamai blocks)
_BOT_BLOCK_RE = re.compile(
    r"accès temporairement restreint|pourquoi ce blocage|access (?:is )?temporarily (?:restricted|blocked)"
    r"|you(?:'ve| have) been blocked|why (?:have i|was i) been blocked|toegang tijdelijk beperkt|zugriff vorübergehend",
    re.IGNORECASE,
)
_BOT_BLOCK_FRAME_RE = re.compile(r"captcha-delivery\.com/.*[?&]t=bv\b")

_VISIBLE_FRAMES_JS = """
return [...document.querySelectorAll('iframe')].filter(f => {
    const r = f.getBoundingClientRect();
    return r.width > 40 && r.height > 40;
});
"""


def _page_texts(driver: WebDriver, depth: int = 2) -> List[Tuple[str, str]]:
    """
    [(url, innerText)] of the current document and of its visible iframes, nested
    ones included (block pages and errors often sit in a frame). Leaves the
    top-level page selected.
    """
    found: List[Tuple[str, str]] = []

    def scan(level: int) -> None:
        try:
            found.append(driver.execute_script("return [location.href, document.body ? document.body.innerText : '']"))
            frames = driver.execute_script(_VISIBLE_FRAMES_JS) if level < depth else []
        except WebDriverException:
            return
        for element in frames:
            try:
                src = element.get_attribute("src") or ""
                driver.switch_to.frame(element)
            except WebDriverException:
                continue
            found.append((src, ""))  # cross-origin src known even if the frame can't be read
            scan(level + 1)
            driver.switch_to.parent_frame()

    try:
        driver.switch_to.default_content()
        scan(0)
    finally:
        driver.switch_to.default_content()
    return found


def _check_page(driver: WebDriver, platform: str) -> None:
    """
    Raises BotBlocked / BadCredentials if the page or one of its frames shows a
    bot-protection block or says the login or password is wrong.
    """
    texts = _page_texts(driver)
    for url, text in texts:
        if _BOT_BLOCK_FRAME_RE.search(url):
            raise BotBlocked(platform, "DataDome block page")
        match = _BOT_BLOCK_RE.search(text)
        if match:
            raise BotBlocked(platform, match.group(0))
    for _url, text in texts:
        message = find_credential_error(text)
        if message:
            raise BadCredentials(platform, message)


def is_logged_in(driver: WebDriver, platform: str) -> Optional[bool]:
    """True / False when the page tells, None while it can't tell (still loading)."""
    spec = LOGIN_SPECS[platform]
    try:
        if spec.session_cookie and driver.get_cookie(spec.session_cookie):
            return True
        if find_visible(driver, spec.logged_out_css) is not None:
            return False
    except WebDriverException:
        return None
    if spec.session_cookie:
        return None
    # Without a session cookie to check, the absence of the login control is the sign,
    # but only on a loaded page that isn't a check: a security check page (Rumble)
    # or a half-drawn one (Mixcloud) has no login control either
    try:
        if driver.execute_script("return document.readyState") != "complete" or find_human_check(driver):
            return None
    except WebDriverException:
        return None
    return True


def session_state(driver: WebDriver, platform: str) -> Optional[bool]:
    """
    Logged in or not, told from any page of the site (not only the login page):
    the session cookie decides once the page is loaded, else is_logged_in.
    None while it can't tell.
    """
    spec = LOGIN_SPECS.get(platform)
    if spec is None:
        return True
    if not spec.session_cookie:
        return is_logged_in(driver, platform)
    try:
        if driver.get_cookie(spec.session_cookie):
            return True
        if driver.execute_script("return document.readyState") != "complete" or find_human_check(driver):
            return None
    except WebDriverException:
        return None
    return False


def _skip_interstitial(driver: WebDriver, platform: str) -> None:
    """Gets past an offer shown after the credentials passed (LoginSpec.interstitials)."""
    try:
        url = driver.current_url
    except WebDriverException:
        return
    for url_re, labels in LOGIN_SPECS[platform].interstitials:
        if not re.search(url_re, url):
            continue
        button = wait_for(driver, lambda d: find_follow_button(d, labels), timeout=5)
        if button is not None:
            logger.info("[%s] Skipping %s", platform, urlparse(url).path)
            simulate_click(driver, button, wait_time=5)
            return
        target = parse_qs(urlparse(url).query).get("continue", [None])[0]
        if target and urlparse(target).scheme == "https":
            logger.info("[%s] No way past %s, going on to %s", platform, urlparse(url).path, target)
            driver.get(target)
        return


def _wait_session(run: "_LoginRun", timeout: float, after_check: Optional[float] = None) -> bool:
    """
    Waits for a logged-in sign, confirmed a moment later (pages flicker while
    redirecting). Time spent on a CAPTCHA / verification doesn't count. With
    `after_check`, a passed check restarts the wait with that many seconds only.
    """
    driver, platform = run.driver, run.platform
    deadline = time.monotonic() + timeout
    seen = checks_solved()
    while time.monotonic() < deadline:
        _check_page(driver, platform)
        _skip_interstitial(driver, platform)
        if is_logged_in(driver, platform):
            cancellable_sleep(3)
            if is_logged_in(driver, platform):
                return True
        paused = run.pause_for_human_check()
        driver.switch_to.default_content()  # the check may have left us in the login iframe
        if checks_solved() != seen:  # cleared by the automatic attempt, maybe before we saw it
            seen = checks_solved()
            paused = True
        if paused:
            deadline = time.monotonic() + (after_check or timeout)
        cancellable_sleep(1)
    return False


def _settled_state(driver: WebDriver, platform: str, probe: Callable, timeout: float) -> Optional[bool]:
    """
    probe(driver, platform) until it tells, None if it didn't within `timeout`. An
    "in" told by an absence only (no session cookie to check) must still hold a
    moment later: single-page sites draw their login control after the load.
    """
    states = {True: "in", False: "out"}
    state = wait_for(driver, lambda d: states.get(probe(d, platform)), timeout=timeout)
    if state == "in" and not LOGIN_SPECS[platform].session_cookie:
        cancellable_sleep(3)
        if probe(driver, platform) is not True:
            state = wait_for(driver, lambda d: states.get(probe(d, platform)), timeout=5)
    return None if state is None else state == "in"


def _initial_state(driver: WebDriver, platform: str) -> Optional[bool]:
    """Logged in or out once the login page told, None if it didn't within a few seconds."""
    return _settled_state(driver, platform, is_logged_in, timeout=10)


def site_session(driver: WebDriver, platform: str, timeout: float = 15) -> Optional[bool]:
    """
    Logged in or not, from the platform's tab (switched to beforehand). A tab that
    isn't on the site yet (new, blank) is sent to its home page first: read there,
    a blank page would look logged out, or logged in. `timeout`: Kick draws its
    login button 10+ seconds after the load.
    """
    if platform not in LOGIN_SPECS:
        return True
    parts = urlparse(PLATFORMS[platform].profile_url.format(id=""))
    home = f"{parts.scheme}://{parts.netloc}/"  # profile_url "https://site/{id}/" gives "//" otherwise
    if _host(driver.current_url) != _host(home):
        driver.get(home)
    return _settled_state(driver, platform, session_state, timeout)


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def check_session(driver: WebDriver, platform: str) -> Optional[bool]:
    """
    Opens the platform's login page: True if the profile is logged in, False if
    the login form shows, None if the page didn't tell (blocked, slow).
    """
    PLATFORMS[platform].open_tab(driver)
    driver.get(LOGIN_SPECS[platform].url)
    return _initial_state(driver, platform)


def credentials(platform: str) -> dict:
    creds = CREDENTIALS.get(platform) or {}
    return {"login": (creds.get("login") or "").strip(), "password": creds.get("password") or ""}


def login_platforms(configured_only: bool = True):
    """Platforms with a login and a password set (all of them if not `configured_only`)."""
    return [p for p in LOGIN_SPECS if not configured_only or all(credentials(p).values())]


def auto_login(driver: WebDriver, platform: str, on_human_check: Optional[HumanCheckCallback] = None) -> bool:
    """
    Logs in to `platform` with config.CREDENTIALS unless already logged in.
    Returns True once logged in. On a blocked step, dumps the page and returns False.

    A CAPTCHA or verification page (2FA code, checkpoint) pauses the login until
    the operator solved it in the browser; `on_human_check(platform, description)`
    is called once when it shows.

    Raises:
        BotBlocked: if the site's bot protection blocks the automated browser
            (log in by hand: open_login_browser).
        BadCredentials: if the platform says the login or the password is wrong
            (also when a two-step form refuses the login before asking the password).
        ValueError: if no login / password is set.
    """
    spec = LOGIN_SPECS[platform]
    creds = credentials(platform)
    if not all(creds.values()):
        raise ValueError(f"[{platform}] set the login and password in config.CREDENTIALS")

    PLATFORMS[platform].open_tab(driver)
    driver.get(spec.url)
    if _initial_state(driver, platform):
        logger.info("[%s] Already logged in", platform)
        return True

    run = _LoginRun(driver, platform, creds, on_human_check)
    if not _submit_credentials(run, spec):
        return False

    logger.info("[%s] Credentials submitted, waiting for the session", platform)
    if _wait_session(run, LOGIN_VERIFICATION_TIMEOUT, after_check=_RESUBMIT_AFTER_CHECK):
        logger.info("[%s] Logged in", platform)
        return True
    if run.checks_passed or checks_solved() != run.solved_at_start:
        # Some sites (Instagram) drop the submit once their check is passed and show the form again
        logger.info("[%s] Check passed but no session: submitting the credentials again", platform)
        if not _submit_credentials(run, spec):
            return False
        if _wait_session(run, LOGIN_VERIFICATION_TIMEOUT):
            logger.info("[%s] Logged in", platform)
            return True
    prefix = dump_page(driver, platform, "no session after submitting")
    logger.error(
        "[%s] Not logged in after submitting (page saved to %s.*). If the form is still there "
        "with no error, the site may silently refuse automated browsers: use \"Log in by hand\"",
        platform,
        prefix,
    )
    return False


def _submit_credentials(run: "_LoginRun", spec: LoginSpec) -> bool:
    """Runs the login steps. False (page dumped) if one of them is blocked."""
    driver, platform = run.driver, run.platform
    try:
        for step in spec.steps:
            cancellable_sleep(draw(_STEP_PAUSE))
            try:
                run.run(step)
                logger.debug("[%s] %s: done", platform, step.describe())
            except LoginFailed as e:
                if not step.optional:
                    raise
                logger.debug("[%s] Skipped optional %s", platform, e)
    except (LoginFailed, WebDriverException) as e:
        driver.switch_to.default_content()
        # Two-step forms: a refused login shows an error instead of the password field
        cancellable_sleep(1)
        _check_page(driver, platform)
        reason = str(e).splitlines()[0] if str(e) else type(e).__name__
        prefix = dump_page(driver, platform, reason)
        logger.error("[%s] Login blocked at %s (page saved to %s.*)", platform, reason, prefix)
        return False
    finally:
        driver.switch_to.default_content()
    return True
