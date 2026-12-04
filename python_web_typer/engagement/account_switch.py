"""
Swaps a platform's browser session when another of its logins is selected
(python_web_typer.accounts): the automation browser holds one session per site, so
the site's cookies are saved under the login that was live and replaced by those
saved for the selected one. A login used for the first time starts logged out:
logging in once (login / login --by-hand) is then enough, its session is kept.

Cookies only: a site keeping its login in localStorage would need a login again
(none of the supported ones does). Chromium browsers only (DevTools commands).
The saved sessions are as sensitive as the browser profile itself: they stay in
~/.python_web_typer/sessions, next to it.
"""

import json
import logging
import os
from typing import Dict, List
from urllib.parse import urlparse

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.webdriver import WebDriver

from .. import accounts

__all__ = ["SESSIONS_DIR", "cookie_domains", "ensure_account", "live_account"]

logger = logging.getLogger(__name__)

SESSIONS_DIR = os.path.join(os.path.expanduser("~"), ".python_web_typer", "sessions")
_LIVE_PATH = os.path.join(SESSIONS_DIR, "live.json")

# Sites whose login lives (also) on another domain
_EXTRA_DOMAINS = {"youtube": ("google.com",)}

# Fields Network.setCookies takes back from Network.getAllCookies
_COOKIE_FIELDS = ("name", "value", "domain", "path", "secure", "httpOnly", "sameSite", "expires", "priority")


def cookie_domains(spec) -> List[str]:
    host = (urlparse(spec.profile_url.format(id="")).hostname or "").lower()
    base = ".".join(host.split(".")[-2:])  # x.com, tiktok.com, twitch.tv...
    return [base, *_EXTRA_DOMAINS.get(spec.name, ())]


def _matches(cookie_domain: str, domains: List[str]) -> bool:
    d = cookie_domain.lstrip(".").lower()
    return any(d == base or d.endswith("." + base) for base in domains)


def _read_live() -> Dict[str, str]:
    try:
        with open(_LIVE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def live_account(platform: str) -> str:
    """The login whose session is in the browser now (DEFAULT if never switched)."""
    return _read_live().get(platform, accounts.DEFAULT)


def _write_live(platform: str, label: str) -> None:
    live = _read_live()
    live[platform] = label
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    with open(_LIVE_PATH, "w", encoding="utf-8") as f:
        json.dump(live, f, indent=2)


def _session_path(platform: str, label: str) -> str:
    return os.path.join(SESSIONS_DIR, platform, f"{label}.json")


def ensure_account(driver: WebDriver, spec) -> bool:
    """
    Puts the selected login's session in the browser for `spec`'s site if another
    login's is there. True if a swap happened (the tab should be reloaded).
    """
    platform = spec.name
    wanted, live = accounts.active(platform), live_account(platform)
    if wanted is None or wanted == live:
        return False
    domains = cookie_domains(spec)
    try:
        everything = driver.execute_cdp_cmd("Network.getAllCookies", {})["cookies"]
    except (WebDriverException, AttributeError) as e:  # Firefox: no DevTools commands
        logger.error(
            "[%s] Can't switch to login %r in this browser (%s): still logged in as %r",
            platform, wanted, type(e).__name__, live,
        )
        return False
    mine = [c for c in everything if _matches(c.get("domain", ""), domains)]

    # Save the live login's session, then take it out of the browser
    path = _session_path(platform, live)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(mine, f)
    for cookie in mine:
        driver.execute_cdp_cmd(
            "Network.deleteCookies", {"name": cookie["name"], "domain": cookie["domain"], "path": cookie.get("path", "/")}
        )

    # Put the selected login's session back, if it has one
    restored = 0
    try:
        with open(_session_path(platform, wanted), encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = []
    if saved:
        params = []
        for cookie in saved:
            param = {k: cookie[k] for k in _COOKIE_FIELDS if k in cookie}
            if param.get("expires", -1) in (-1, 0):  # session cookie
                param.pop("expires", None)
            params.append(param)
        driver.execute_cdp_cmd("Network.setCookies", {"cookies": params})
        restored = len(params)
    _write_live(platform, wanted)
    logger.info(
        "[%s] Switched from login %r to %r (%s)",
        platform, live, wanted,
        f"session restored, {restored} cookies" if restored else "first use: log in once with this login",
    )
    return True
