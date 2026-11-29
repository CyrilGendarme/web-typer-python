import logging
import os
import subprocess
import time
import urllib.request
from typing import Iterable, Optional, Set

import psutil
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.chromium.options import ChromiumOptions
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.firefox.service import Service as FirefoxService
from selenium.webdriver.remote.webdriver import WebDriver

from ..config import BROWSER_DEBUG_PORT, BROWSER_PRIORITY, BROWSER_PROFILES_DIR, KEEP_BROWSER_OPEN
from .browsers import Browser, InstalledBrowser, detect_available_browsers, pick_browser

__all__ = [
    "USE_DEFAULT_PROFILE",
    "get_webdriver",
    "get_headless_webdriver",
    "release_webdriver",
    "automation_browser_pids",
    "close_automation_browser",
    "attach_to_open_chrome",
    "launch_chrome_with_debugging",
    "open_profile_browser",
    "wait_profile_free",
    "close_driver_and_chrome_by_port",
]

logger = logging.getLogger(__name__)

# Sentinel: use the dedicated per-browser profile from config
USE_DEFAULT_PROFILE = "default"


# ---------------------------
# Quiet settings: no automation banner, no pop-ups
# ---------------------------

# Chromium-family UI nags that get in the way of an operator watching the run
_QUIET_CHROMIUM_ARGS = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-search-engine-choice-screen",
    "--disable-notifications",
    "--password-store=basic",  # no OS keyring unlock prompt on Linux
    # Keep rendering when the window is behind others: some sites (YouTube) only
    # build their content while frames are drawn
    "--disable-renderer-backgrounding",
)

_QUIET_CHROMIUM_PREFS = {
    # "Save password?" / "Change your password" bubbles
    "credentials_enable_service": False,
    "profile.password_manager_enabled": False,
    "profile.password_manager_leak_detection": False,
    "autofill.profile_enabled": False,
    "autofill.credit_card_enabled": False,
    # "Translate this page?" bubble
    "translate.enabled": False,
    # Site permission prompts (notifications, geolocation)
    "profile.default_content_setting_values.notifications": 2,
    "profile.default_content_setting_values.geolocation": 2,
}

# Firefox always shows a robot icon / striped URL bar under automation (not
# removable), but the pop-ups below are.
_QUIET_FIREFOX_PREFS = {
    "signon.rememberSignons": False,
    "extensions.formautofill.addresses.enabled": False,
    "extensions.formautofill.creditCards.enabled": False,
    "browser.translations.automaticallyPopup": False,
    "browser.shell.checkDefaultBrowser": False,
    "browser.aboutwelcome.enabled": False,
    "datareporting.policy.dataSubmissionPolicyBypassNotification": True,
    "permissions.default.desktop-notification": 2,
    "permissions.default.geo": 2,
}

# Snap packages (Ubuntu) can't access hidden dirs in $HOME and ship their own driver
_SNAP_DRIVERS = {
    Browser.CHROMIUM: ("/snap/bin/chromium.chromedriver",),
    Browser.FIREFOX: ("/snap/bin/geckodriver", "/snap/bin/firefox.geckodriver"),
}


def _profile_dir(installed: InstalledBrowser, user_data_dir: Optional[str]) -> Optional[str]:
    if user_data_dir != USE_DEFAULT_PROFILE:
        return user_data_dir
    if installed.is_snap:
        snap_name = os.path.basename(installed.binary)
        return os.path.join(
            os.path.expanduser("~"), "snap", snap_name, "common", "python_web_typer-profile"
        )
    return os.path.join(BROWSER_PROFILES_DIR, installed.browser.value)


def _profile_in_use(profile_dir: str) -> bool:
    """True if a browser process already runs on `profile_dir` (only one may)."""
    for proc in psutil.process_iter(["cmdline"]):
        cmdline = proc.info["cmdline"] or []
        if any(profile_dir in arg for arg in cmdline) and not any("driver" in arg for arg in cmdline[:1]):
            return True
    return False


def _check_profile_free(profile_dir: Optional[str]) -> None:
    # Otherwise the new browser hands over to the open one and exits, which
    # WebDriver only reports as "Chrome instance exited"
    if profile_dir and _profile_in_use(profile_dir):
        raise RuntimeError(
            f"The automation browser profile is already open ({profile_dir}): "
            "close that browser window (e.g. a \"Log in by hand\" one) and retry"
        )


def wait_profile_free(timeout: float = 15, priority: Iterable = BROWSER_PRIORITY) -> bool:
    """
    Waits until no browser runs on the automation profile (a closed window takes
    a moment to shut its processes down). True once free.
    """
    installed = pick_browser(priority)
    if installed is None:
        return True
    profile_dir = _profile_dir(installed, USE_DEFAULT_PROFILE)
    deadline = time.monotonic() + timeout
    while _profile_in_use(profile_dir):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True


def _snap_driver(installed: InstalledBrowser) -> Optional[str]:
    if not installed.is_snap:
        return None
    return next((p for p in _SNAP_DRIVERS.get(installed.browser, ()) if os.path.exists(p)), None)


def _chromium_options(
    installed: InstalledBrowser, headless: bool, profile_dir: Optional[str]
) -> ChromiumOptions:
    options = EdgeOptions() if installed.browser is Browser.EDGE else ChromeOptions()
    # The snap chromedriver runs confined and can't exec /snap/bin/chromium;
    # left unset, it launches the browser bundled in its own snap
    if not installed.is_snap:
        options.binary_location = installed.binary
    if headless:
        options.add_argument("--headless=new")

    # Removes the "<browser> is being controlled by automated test software" bar
    options.add_experimental_option(
        "excludeSwitches", ["enable-automation", "enable-logging"]
    )
    options.add_argument("--disable-blink-features=AutomationControlled")
    # A window covered by the operator's other applications keeps running, undrawn
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-features=CalculateNativeWinOcclusion")

    for arg in _QUIET_CHROMIUM_ARGS:
        options.add_argument(arg)
    options.add_experimental_option("prefs", _QUIET_CHROMIUM_PREFS)

    if profile_dir:
        options.add_argument(f"--user-data-dir={profile_dir}")
    return options


def _firefox_options(
    installed: InstalledBrowser, headless: bool, profile_dir: Optional[str]
) -> FirefoxOptions:
    options = FirefoxOptions()
    options.binary_location = installed.binary
    if headless:
        options.add_argument("-headless")

    for name, value in _QUIET_FIREFOX_PREFS.items():
        options.set_preference(name, value)

    if profile_dir:
        options.add_argument("-profile")
        options.add_argument(profile_dir)
    return options


# ---------------------------
# Driver creation
# ---------------------------


def _debug_port_owner(port: int, profile_dir: str) -> Optional[bool]:
    """
    Who listens on the local debugging `port`: None nobody, True the automation
    browser (it runs on the dedicated `profile_dir`), False something else.
    """
    try:
        pid = _find_pid_listening_on(port)
        if pid is None:
            return None
        cmdline = psutil.Process(pid).cmdline()
    except psutil.Error:
        return False
    wanted = os.path.normcase(os.path.normpath(profile_dir))
    prefix = "--user-data-dir="
    return any(
        arg.startswith(prefix) and os.path.normcase(os.path.normpath(arg[len(prefix):].strip('"'))) == wanted
        for arg in cmdline
    )


def _attach(installed: InstalledBrowser, port: int) -> WebDriver:
    """A WebDriver on the automation browser already running on the debugging `port`."""
    if installed.browser is Browser.EDGE:
        options = EdgeOptions()
        options.debugger_address = f"127.0.0.1:{port}"
        return webdriver.Edge(options=options)
    options = ChromeOptions()
    options.debugger_address = f"127.0.0.1:{port}"
    return webdriver.Chrome(options=options)


def _persistent_driver(installed: InstalledBrowser, profile_dir: str, port: int) -> Optional[WebDriver]:
    """
    The automation browser left open by a previous run, attached again; started
    (so that it outlives this run and can be attached again) if none is running.
    None if the port is taken by another program.
    """
    owner = _debug_port_owner(port, profile_dir)
    if owner is False:
        logger.warning("Debug port %d is used by another program (config.BROWSER_DEBUG_PORT): browser not kept open", port)
        return None

    if owner:
        logger.info("Re-using the automation browser left open (profile %s)", profile_dir)
        driver = _attach(installed, port)
    else:
        _check_profile_free(profile_dir)
        os.makedirs(profile_dir, exist_ok=True)
        options = _chromium_options(installed, False, profile_dir)
        options.add_experimental_option("detach", True)  # survives the driver ending
        options.add_argument(f"--remote-debugging-port={port}")
        driver = webdriver.Edge(options=options) if installed.browser is Browser.EDGE else webdriver.Chrome(options=options)
    driver._pwt_keeps_browser = True
    return driver


def get_webdriver(
    browser: Optional[Browser] = None,
    headless: bool = False,
    user_data_dir: Optional[str] = USE_DEFAULT_PROFILE,
    priority: Iterable = BROWSER_PRIORITY,
) -> WebDriver:
    """
    Starts a WebDriver on the first installed browser in `priority` order
    (config.BROWSER_PRIORITY), without automation banner and pop-ups.

    With the dedicated profile on a Chromium-family browser, the browser is meant
    to stay open between runs (config.KEEP_BROWSER_OPEN): an open one is attached
    again instead of starting another. End the run with `release_webdriver`.

    Args:
        browser: Force a specific browser instead of auto-detection.
        headless: Run without a window.
        user_data_dir: Persistent profile folder (keeps logins and cookies between
            runs). USE_DEFAULT_PROFILE = one dedicated folder per browser,
            None = throwaway profile. A profile can only be used by one browser
            instance at a time.
        priority: Browser order for auto-detection.

    Raises:
        RuntimeError: If no supported browser is installed.
    """
    installed = pick_browser([browser] if browser else priority)
    if installed is None:
        raise RuntimeError("No supported browser installed (chromium, firefox, chrome, edge)")

    profile_dir = _profile_dir(installed, user_data_dir)
    if (
        KEEP_BROWSER_OPEN
        and not headless
        and user_data_dir == USE_DEFAULT_PROFILE
        and installed.browser.is_chromium_based
        and not installed.is_snap
    ):
        driver = _persistent_driver(installed, profile_dir, BROWSER_DEBUG_PORT)
        if driver is not None:
            return driver

    if profile_dir:
        _check_profile_free(profile_dir)
        os.makedirs(profile_dir, exist_ok=True)

    driver_path = _snap_driver(installed)

    if installed.browser is Browser.FIREFOX:
        return webdriver.Firefox(
            options=_firefox_options(installed, headless, profile_dir),
            service=FirefoxService(executable_path=driver_path) if driver_path else None,
        )

    options = _chromium_options(installed, headless, profile_dir)
    if installed.browser is Browser.EDGE:
        return webdriver.Edge(options=options)
    return webdriver.Chrome(
        options=options,
        service=ChromeService(executable_path=driver_path) if driver_path else None,
    )


def automation_browser_pids() -> Set[int]:
    """
    Process ids of the automation browser kept open (the browser and its helper
    processes, file dialogs included). Empty if there is none: the windows of
    other applications are never the automation's.
    """
    installed = next(iter(detect_available_browsers()), None)
    if installed is None or not installed.browser.is_chromium_based:
        return set()
    try:
        if _debug_port_owner(BROWSER_DEBUG_PORT, _profile_dir(installed, USE_DEFAULT_PROFILE)) is not True:
            return set()
        main = psutil.Process(_find_pid_listening_on(BROWSER_DEBUG_PORT))
        return {main.pid, *(child.pid for child in main.children(recursive=True))}
    except (psutil.Error, TypeError):
        return set()


def release_webdriver(driver: WebDriver) -> None:
    """
    Ends a run: the automation browser started by `get_webdriver` is left open
    (only the driver stops), any other one is closed.
    """
    from .human_check import close_helper  # imported here: human_check imports the config too

    close_helper(driver)
    try:
        if getattr(driver, "_pwt_keeps_browser", False):
            driver.service.stop()
        else:
            driver.quit()
    except WebDriverException:
        pass  # window already closed


def close_automation_browser(installed: InstalledBrowser, profile_dir: str, timeout: float = 10) -> bool:
    """
    Closes the automation browser left open by a previous run (needed before a plain
    window can use its profile). Only the browser serving the debugging port on the
    dedicated `profile_dir` is touched. True if one was closed.
    """
    port = BROWSER_DEBUG_PORT
    if _debug_port_owner(port, profile_dir) is not True:
        return False
    logger.info("Closing the automation browser left open: its profile is needed")
    try:
        driver = _attach(installed, port)
        driver.execute_cdp_cmd("Browser.close", {})  # asks it to quit properly, tabs and session saved
        driver.service.stop()
    except WebDriverException as e:
        logger.debug("Browser.close failed: %s", str(e).splitlines()[0])
    deadline = time.monotonic() + timeout
    while _debug_port_owner(port, profile_dir) is not None:
        if time.monotonic() >= deadline:
            pid = _find_pid_listening_on(port)
            if pid is not None:
                psutil.Process(pid).kill()
            break
        time.sleep(0.3)
    return True


def get_headless_webdriver() -> WebDriver:
    """Backward-compatible alias, now actually headless."""
    return get_webdriver(headless=True)


# ---------------------------
# Attach to a manually launched Chromium-family browser
# ---------------------------


def attach_to_open_chrome(
    debugger_address: str = "127.0.0.1:9222",
) -> Optional[webdriver.Chrome]:
    """
    Attach Selenium WebDriver to an already open Chromium/Chrome window.

    A browser started by `launch_chrome_with_debugging` (or by hand) shows no
    automation infobar at all, since the driver didn't launch it.
    """
    options = ChromeOptions()
    options.debugger_address = debugger_address  # Connect to the running browser

    try:
        driver = webdriver.Chrome(options=options)
        logger.info("Successfully attached to the existing browser window.")
        return driver
    except WebDriverException as e:
        logger.error("Error attaching to browser: %s", e)
        return None


def _wait_for_debug_port(debug_port: int, timeout: float) -> bool:
    url = f"http://127.0.0.1:{debug_port}/json/version"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def launch_chrome_with_debugging(
    chrome_path: Optional[str] = None,
    user_data_dir: Optional[str] = USE_DEFAULT_PROFILE,
    debug_port: int = 9222,
    startup_timeout: float = 15,
) -> Optional[subprocess.Popen]:
    """
    Launches a Chromium-family browser with remote debugging enabled and waits
    until it accepts connections. Without `chrome_path`, the first installed
    Chromium-based browser in config.BROWSER_PRIORITY is used (Firefox skipped).

    Use with `attach_to_open_chrome`. Prefs (password/translate bubbles) can't be
    passed on the command line: turn them off once in the browser settings,
    they persist in the profile.
    """
    if chrome_path:
        installed = InstalledBrowser(Browser.CHROMIUM, chrome_path)
    else:
        installed = pick_browser(chromium_based_only=True)
        if installed is None:
            return None

    profile_dir = _profile_dir(installed, user_data_dir)
    args = [installed.binary, f"--remote-debugging-port={debug_port}", *_QUIET_CHROMIUM_ARGS]
    if profile_dir:
        os.makedirs(profile_dir, exist_ok=True)
        args.append(f"--user-data-dir={profile_dir}")

    try:
        process = subprocess.Popen(args)
    except OSError as e:
        logger.error("Failed to launch browser: %s", e)
        return None

    if _wait_for_debug_port(debug_port, startup_timeout):
        logger.info("Launched %s with remote debugging on port %d", installed.binary, debug_port)
    else:
        logger.warning(
            "Debug port %d not reachable after %ss", debug_port, startup_timeout
        )
    return process


def open_profile_browser(
    url: str,
    browser: Optional[Browser] = None,
    priority: Iterable = BROWSER_PRIORITY,
) -> subprocess.Popen:
    """
    Opens `url` in the browser and profile `get_webdriver` uses, as a plain
    window: no WebDriver, no debugging port, nothing automated. For logging in by
    hand where bot protections refuse automated browsers; the session lands in
    the profile the automation reuses. Close the window to end the process.

    The profile can't be open in an automated browser at the same time.

    Raises:
        RuntimeError: If no supported browser is installed.
    """
    installed = pick_browser([browser] if browser else priority)
    if installed is None:
        raise RuntimeError("No supported browser installed (chromium, firefox, chrome, edge)")

    profile_dir = _profile_dir(installed, USE_DEFAULT_PROFILE)
    if installed.browser.is_chromium_based:
        close_automation_browser(installed, profile_dir)  # a run left it open: a profile has one browser
    _check_profile_free(profile_dir)
    os.makedirs(profile_dir, exist_ok=True)
    if installed.browser is Browser.FIREFOX:
        args = [installed.binary, "-no-remote", "-profile", profile_dir, url]
    else:
        args = [installed.binary, *_QUIET_CHROMIUM_ARGS, f"--user-data-dir={profile_dir}", url]
    logger.info("Opening %s in %s (not automated)", url, installed.binary)
    return subprocess.Popen(args)


def _find_pid_listening_on(port: int) -> Optional[int]:
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.laddr and conn.laddr.port == port and conn.status == "LISTEN":
                return conn.pid
    except psutil.AccessDenied:
        # macOS requires root for system-wide listing, fall back to per-process scan
        for proc in psutil.process_iter():
            try:
                if any(c.laddr.port == port for c in proc.net_connections("inet")):
                    return proc.pid
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    return None


def close_driver_and_chrome_by_port(driver, debug_port: int = 9222) -> None:
    """Closes Selenium WebDriver and kills the browser process using the specified debug port."""

    if driver:
        try:
            driver.quit()
            logger.info("WebDriver session closed.")
        except WebDriverException as e:
            logger.warning("Error while closing WebDriver: %s", e)

    pid = _find_pid_listening_on(debug_port)
    if pid is None:
        return

    try:
        proc = psutil.Process(pid)
        logger.info("Killing process %d (%s) using port %d", pid, proc.name(), debug_port)
        proc.terminate()  # Try graceful shutdown
        try:
            proc.wait(timeout=5)
        except psutil.TimeoutExpired:
            proc.kill()  # Force kill if terminate didn't work
            logger.info("Process %d force killed.", pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
        logger.warning("Error killing process on port %d: %s", debug_port, e)
