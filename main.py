"""
Usage:
    python main.py login [platform ...]    log in once (config.CREDENTIALS), kept in the browser profile;
                                           sites whose bot protection refuses it get a plain window at the end
    python main.py login --by-hand platform ...
                                           log in yourself in a plain (not automated) window
    python main.py status [platform ...]   login state per platform, and what was recorded
    python main.py follow [platform ...]   auto-follow (default: enabled platforms; Twitch / Kick
                                           also browse the live categories picked in the GUI)
    python main.py unfollow platform ... [--yes] [--bot-followed-only]
                                           unfollow everyone except the keep list (or only the
                                           accounts the bot followed itself)
    python main.py like [platform ...]     like posts found by search (YouTube: Shorts with the "shorts" setting)
    python main.py like-comments [platform ...]
                                           like comments under the posts found by search (YouTube)
    python main.py review-comments [platform ...]
                                           comment others' posts (Instagram: or reply to a comment),
                                           each comment approved by you in the terminal first
    python main.py chat [platform ...]     timed messages in your own live chats
    python main.py own-posts [platform ...]
                                           like / comment your own latest posts
    python main.py setup [platform ...]    what each action still needs (settings), no browser
    python main.py routine [NAME]          run a routine (a saved list of actions), or list them
    python main.py accounts [use PLATFORM LABEL]
                                           logins per platform (several possible), select one
    python main.py stats                   what was recorded per platform and action
    python main.py gui                     control panel (settings, actions, logs)
    python main.py demo                    Google search demo

  Options of the actions (follow, unfollow, like, like-comments, review-comments, chat, own-posts):
    --dry-run       goes through the pages and finds the buttons, clicks / types / records nothing
    --limit N       at most N actions per platform this run (testing)
    --watch SECS    after each real action, leave the page up to SECS and log what it did
    --unattended    nobody at the browser: an unsolved CAPTCHA ends the platform's action
                    after config.UNATTENDED_HOLD_TIMEOUT (not for review-comments)

  After each real action the page is left alone until it settles (redirects, checks
  showing are logged); an action meeting config.HUMAN_CHECK_MAX_PER_TASK checks is
  abandoned for the run; the computer is kept awake while a command runs.

The automation browser (its own profile, apart from your everyday browser) stays open
when a command ends: each website has its own tab, found again and refreshed by the
next run (config.KEEP_BROWSER_OPEN, config.BROWSER_DEBUG_PORT). Before each action the
tab it works in is put back in front if you selected another one meanwhile; the file
selector of an upload is only typed into while it keeps the focus.
"""

import argparse
import logging
import queue
import signal
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import List, Optional

# Shared UI kit (qt_ui_kit) lives in the libs/tkinter-ui-kit git submodule. Make it
# importable even when it was not pip-installed (pip install -e "libs/tkinter-ui-kit[qt]").
_UI_KIT_DIR = Path(__file__).resolve().parent / "libs" / "tkinter-ui-kit"
if _UI_KIT_DIR.is_dir() and str(_UI_KIT_DIR) not in sys.path:
    sys.path.insert(0, str(_UI_KIT_DIR))

from selenium.common.exceptions import WebDriverException

from python_web_typer.engagement import (
    PLATFORMS,
    BadCredentials,
    BotBlocked,
    check_session,
    FollowedStore,
    auto_login,
    credentials,
    chat_platforms,
    check_chat_settings,
    enabled_platforms,
    keep_list,
    like_platforms,
    own_account,
    own_posts_platforms,
    comment_like_platforms,
    review_comment_platforms,
    ReviewItem,
    StopReview,
    unfollow_settings,
)
from python_web_typer.cancellation import (
    Cancelled,
    cancellable_sleep,
    hold_actions,
    is_held,
    set_location_probe,
    release_actions,
    request_cancel,
)
from python_web_typer import config
from python_web_typer.keep_awake import keep_awake
from python_web_typer.config import (
    AUTO_FOLLOW_DB_PATH,
    DEBUG,
    DEBUG_DELAY,
    LOG_LEVEL,
)
from python_web_typer.task_engine_extension.enums_and_mappings import (
    CommonTasks,
    WebpageInteraction,
    common_func_map,
    ui_func_map,
    webpage_interaction_func_map,
)
from python_web_typer.task_engine_extension.runner import run_all_tasks
from python_web_typer.webpage_interactions.consent import start_consent_refuser
from python_web_typer.webpage_interactions.human_check import (
    find_human_check,
    is_bot_block,
    present_human_check,
    try_solve_human_check,
)
from python_web_typer.webpage_interactions.mutation_observer import (
    start_dom_observer_thread,
)
from python_web_typer.webpage_interactions.pick_webdriver import (
    get_webdriver,
    open_profile_browser,
    release_webdriver,
    wait_profile_free,
)
from python_web_typer.webpage_interactions.tabs import open_site_tab

from submodules.python_task_queue_scheduler.task_queue.tasks_queue import TasksQueue

logger = logging.getLogger(__name__)

DEMO_WEBSITE = "https://www.google.com"


def _on_browser_gone() -> None:
    logger.info("Browser unreachable (window closed, or the computer slept and the driver session ended), stopping")
    request_cancel()


@contextmanager
def browser_session():
    """
    Yields (driver, tasks_queue) with a CAPTCHA observer running: when a CAPTCHA
    or verification shows up, the running task waits at its next step until it
    is solved in the browser.
    """
    tasks_queue = TasksQueue([webpage_interaction_func_map, common_func_map])
    ui_interaction_queue = TasksQueue([ui_func_map])
    driver = get_webdriver()
    stop_observer = threading.Event()
    set_location_probe(lambda: _tab(driver))

    try:
        start_consent_refuser(driver, stop_observer)
        start_dom_observer_thread(
            driver,
            stop_event=stop_observer,
            detector=find_human_check,
            on_detected=lambda description: _hold_for_human_check(driver, description),
            on_cleared=release_actions,
            still_active=is_held,
            on_browser_gone=_on_browser_gone,
        )
        yield driver, tasks_queue

        run_all_tasks(
            tasks_queue,
            priority_queue=ui_interaction_queue,
            pause_between_tasks=DEBUG_DELAY if DEBUG else 0,
        )
    finally:
        set_location_probe(None)
        stop_observer.set()
        release_webdriver(driver)


def run_demo() -> None:
    with browser_session() as (driver, tasks_queue):
        open_site_tab(driver, "demo", DEMO_WEBSITE)
        driver.get(DEMO_WEBSITE)
        tasks_queue.add_task(WebpageInteraction.CLICK_COOKIE_BTN, driver)
        tasks_queue.add_task(
            WebpageInteraction.TYPE_AND_CLICK_IN_SEARCH,
            driver,
            "Selenium WebDriver Python",
        )
        tasks_queue.add_task(WebpageInteraction.CLICK_ON_FIRST_RESULT, driver)
        tasks_queue.add_task(CommonTasks.SLEEP, 10)


def run_follow(platforms, dry_run: bool = False) -> None:
    with browser_session() as (driver, tasks_queue):
        for platform in platforms:
            tasks_queue.add_task(CommonTasks.AUTO_FOLLOW, driver, platform, dry_run)


def confirm_unfollow(platforms, dry_run: bool, assume_yes: bool) -> bool:
    """Validates the keep lists, then asks for confirmation (unfollows are hard to undo)."""
    for platform in platforms:
        keep = keep_list(platform)  # raises on an invalid entry
        if unfollow_settings(platform).get("bot_followed_only"):
            warning = ", and every account the bot didn't follow itself"
        else:
            warning = "  <- EMPTY: every account will be unfollowed" if not keep else ""
        print(f"{platform:<12} keeping {len(keep)} account(s){warning}")
        if platform == "facebook":
            print(f"{'':<12} Facebook: this REMOVES FRIENDS")
    if dry_run or assume_yes:
        return True
    return input("Type 'unfollow' to proceed: ").strip().lower() == "unfollow"


def run_unfollow(platforms, dry_run: bool) -> None:
    with browser_session() as (driver, tasks_queue):
        for platform in platforms:
            tasks_queue.add_task(CommonTasks.AUTO_UNFOLLOW, driver, platform, dry_run)


def run_like(platforms, dry_run: bool = False) -> None:
    with browser_session() as (driver, tasks_queue):
        for platform in platforms:
            tasks_queue.add_task(CommonTasks.AUTO_LIKE, driver, platform, dry_run)


def run_chat(platforms, dry_run: bool = False) -> None:
    # A single task: the platforms run side by side, one tab each
    with browser_session() as (driver, tasks_queue):
        tasks_queue.add_task(CommonTasks.AUTO_CHAT, driver, platforms, dry_run)


def run_like_comments(platforms, dry_run: bool = False) -> None:
    with browser_session() as (driver, tasks_queue):
        for platform in platforms:
            tasks_queue.add_task(CommonTasks.AUTO_LIKE_COMMENTS, driver, platform, dry_run)


def _read_line() -> Optional[str]:
    """Next line typed in the terminal (background reader), None once the input ended."""
    global _stdin_reader
    if _stdin_reader is None:
        _stdin_reader = threading.Thread(target=_read_stdin, name="stdin", daemon=True)
        _stdin_reader.start()
    while True:
        try:
            return _typed_lines.get(timeout=1)
        except queue.Empty:
            cancellable_sleep(0, held=False)  # raises Cancelled once a stop was requested


def _terminal_approver(item: ReviewItem) -> Optional[str]:
    """
    Shows the post and the draft; the operator decides. Nothing is posted otherwise.
    "q", or the end of the input, stops the whole review (the next platforms too).
    """
    if _terminal_approver.stopped:
        raise StopReview()
    print(f"\n--- {item.platform}: {item.title or item.post_id}\n    {item.url}\n    draft: {item.draft}")
    print("    Enter: post the draft | other text: post that instead | s: skip | q: stop")
    line = _read_line()
    answer = "q" if line is None else line.strip()
    if answer.lower() == "q":
        _terminal_approver.stopped = True
        raise StopReview()
    if answer.lower() == "s":
        return None
    return answer or item.draft


_terminal_approver.stopped = False


def run_review_comments(platforms, dry_run: bool = False) -> None:
    with browser_session() as (driver, tasks_queue):
        for platform in platforms:
            tasks_queue.add_task(CommonTasks.AUTO_REVIEW_COMMENTS, driver, platform, _terminal_approver, dry_run)


def run_own_posts(platforms, dry_run: bool = False) -> None:
    with browser_session() as (driver, tasks_queue):
        for platform in platforms:
            tasks_queue.add_task(CommonTasks.AUTO_OWN_POSTS, driver, platform, dry_run)


# Lines typed in the terminal, read by a background thread so that waiting for
# Enter can also notice a closed browser
_typed_lines: "queue.Queue[str]" = queue.Queue()
_stdin_reader: Optional[threading.Thread] = None


def _read_stdin() -> None:
    for line in sys.stdin:
        _typed_lines.put(line)
    _typed_lines.put(None)  # end of input: nobody will answer any more


def wait_for_enter(driver, prompt: str) -> bool:
    """True once Enter is pressed, False if the browser window was closed meanwhile."""
    global _stdin_reader
    if _stdin_reader is None:
        _stdin_reader = threading.Thread(target=_read_stdin, name="stdin", daemon=True)
        _stdin_reader.start()
    print(prompt, end="", flush=True)
    while True:
        try:
            _typed_lines.get(timeout=1)
            return True
        except queue.Empty:
            try:
                driver.current_window_handle
            except WebDriverException:
                print()
                return False


def _tab(driver) -> Optional[str]:
    try:
        return driver.current_window_handle
    except WebDriverException:
        return None


def _hold_for_human_check(driver, description: str) -> None:
    """Observer: a CAPTCHA / verification showed. The action waits at its next step until solved."""
    where = _tab(driver)  # only the action working in this tab waits for it
    if is_bot_block(description):
        hold_actions(description, unsolvable=True, where=where)  # the action ends at its next step
        print(f"\n!!! {description}: the site refuses the automated browser, nothing to solve. "
              "Log in by hand (python main.py login --by-hand <platform>).")
        return
    hold_actions(description, where=where)
    if try_solve_human_check(driver, description):
        release_actions()
        return
    present_human_check(driver)
    print(f"\a\n>>> {description}: solve it in the browser, the action goes on afterwards.")


def run_login(platforms) -> List[str]:
    """
    Logs in with config.CREDENTIALS, or opens the login page and waits when no
    credentials are set or the automatic login got blocked. The session is
    saved in the browser profile. Returns the platforms whose bot protection
    refused the automated browser (nothing to do in it: see run_login_by_hand).
    """
    blocked: List[str] = []
    driver = get_webdriver()
    stop_observer = threading.Event()
    try:
        # Only watches the browser: closing it stops a running automatic login
        start_consent_refuser(driver, stop_observer)
        start_dom_observer_thread(
            driver,
            stop_event=stop_observer,
            detector=find_human_check,
            on_detected=lambda description: _hold_for_human_check(driver, description),
            on_cleared=release_actions,
            still_active=is_held,
            on_browser_gone=_on_browser_gone,
        )
        for platform in platforms:
            if not all(credentials(platform).values()):
                PLATFORMS[platform].open_tab(driver)
                driver.get(PLATFORMS[platform].login_url)
            else:
                try:
                    if auto_login(driver, platform):
                        continue
                except BadCredentials as e:
                    print(f"\n!!! {e}\n    Fix config.CREDENTIALS (GUI: Login / Password), or log in by hand now.")
                except BotBlocked as e:
                    print(f"\n!!! {e}\n    Retrying in this browser makes it last longer: "
                          "a plain window opens for it at the end")
                    blocked.append(platform)
                    continue
            if not wait_for_enter(driver, f"Log in to {platform} in the browser, then press Enter..."):
                raise Cancelled()
    finally:
        stop_observer.set()
        release_webdriver(driver)
    return blocked


def run_login_by_hand(platforms) -> None:
    """Plain browser windows (not automated), one per platform: for sites refusing automation."""
    for platform in platforms:
        window = open_profile_browser(PLATFORMS[platform].login_url)
        print(f"Log in to {platform} in the browser window, then close it...")
        window.wait()

    # Did it work? Checked in the automated browser, which the actions use
    if not wait_profile_free():
        print("The browser window is still shutting down: run 'python main.py login' to check the sessions.")
        return
    driver = get_webdriver()
    try:
        for platform in platforms:
            state = check_session(driver, platform)
            print(f"{platform:<12} " + {True: "logged in", False: "NOT logged in", None: "couldn't tell"}[state])
    finally:
        release_webdriver(driver)


def show_stats(indent: str = "") -> None:
    with FollowedStore(AUTO_FOLLOW_DB_PATH) as store:
        stats = store.stats()
    if not stats:
        print(f"{indent}No account handled yet.")
    # "youtube:comment-likes" etc. are the other actions' records of a platform
    for platform, counts in sorted(stats.items()):
        print(
            f"{indent}{platform:<24} "
            + ", ".join(f"{s}: {n}" for s, n in sorted(counts.items()))
        )


def run_routine_command(args) -> None:
    """Lists the routines, or runs one (review-comments steps ask in the terminal)."""
    from python_web_typer.engagement.routines import describe_step, run_routine, validate_routine

    if not args.name:
        if not config.ROUTINES:
            print("No routine yet: create one in the GUI (Routines tab), or in config.ROUTINES.")
        for name, steps in config.ROUTINES.items():
            print(name)
            for number, step in enumerate(steps, 1):
                print(f"  {number}. {describe_step(step)}")
        return
    steps = config.ROUTINES.get(args.name)
    if steps is None:
        raise SystemExit(f"No routine named {args.name!r} (known: {', '.join(config.ROUTINES) or 'none'})")
    problems = validate_routine(steps)
    if problems:
        raise SystemExit("Routine not run:\n  " + "\n  ".join(problems))
    approve = _terminal_approver if sys.stdin.isatty() and not args.unattended else None
    with browser_session() as (driver, _tasks_queue):
        run_routine(steps, driver, args.dry_run, approve, pause_between_tasks=DEBUG_DELAY if DEBUG else 0)


def show_or_select_accounts(args) -> None:
    """Lists the logins of each platform (* selected), or selects one and saves it."""
    from python_web_typer import accounts
    from python_web_typer.user_settings import save_user_settings

    if args.use:
        if not (args.platform and args.label):
            raise SystemExit("usage: python main.py accounts use PLATFORM LABEL")
        try:
            accounts.select(args.platform, args.label)
        except ValueError as e:
            raise SystemExit(str(e))
        save_user_settings(config.USER_SETTINGS_PATH, vars(config))
        print(f"{args.platform}: login {args.label!r} selected (its session goes in at the next run)")
        return
    for platform in PLATFORMS:
        names = [("* " if label == accounts.active(platform) else "  ") + label for label in accounts.labels(platform)]
        print(f"{platform:<12} {'   '.join(names)}")


_SESSION_WORDS = {True: "logged in", False: "NOT logged in", None: "can't tell (check page or slow site)"}


def show_status(platforms) -> None:
    """Login state of each platform (read from its tab), then what the bot recorded."""
    from python_web_typer.engagement.login import site_session

    driver = get_webdriver()
    try:
        print("Sessions:")
        for platform in platforms:
            try:
                PLATFORMS[platform].open_tab(driver)
                state = site_session(driver, platform)
            except WebDriverException as e:
                state = None
                logger.debug("[%s] Session check failed: %s", platform, str(e).splitlines()[0])
            from python_web_typer import accounts

            login = f"[{accounts.active(platform)}]" if accounts.active(platform) else ""
            print(f"  {platform:<12} {login:<14} {_SESSION_WORDS[state]}")
    finally:
        release_webdriver(driver)
    print("Recorded (all time):")
    show_stats(indent="  ")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("login", "follow", "like", "like-comments", "review-comments", "chat", "own-posts"):
        command = commands.add_parser(name)
        command.add_argument(
            "platforms", nargs="*", metavar="platform", help=", ".join(PLATFORMS)
        )
    for name in ("follow", "like", "like-comments", "review-comments", "chat", "own-posts"):
        commands.choices[name].add_argument(
            "--dry-run",
            action="store_true",
            help="go through the pages and find the buttons, but click, type and record nothing",
        )
    commands.choices["login"].add_argument(
        "--by-hand",
        action="store_true",
        help="plain browser window, not automated (for sites blocking automation)",
    )
    unfollow = commands.add_parser("unfollow")
    unfollow.add_argument(
        "platforms", nargs="+", metavar="platform", help=", ".join(PLATFORMS)
    )
    unfollow.add_argument(
        "--dry-run", action="store_true", help="only list who would be unfollowed"
    )
    unfollow.add_argument(
        "--yes", action="store_true", help="skip the confirmation prompt"
    )
    unfollow.add_argument(
        "--bot-followed-only",
        action="store_true",
        help="only unfollow accounts the bot followed itself (this run; the setting is "
        "AUTO_UNFOLLOW bot_followed_only)",
    )
    routine_cmd = commands.add_parser("routine", help="run a routine (list of actions); without a name, list them")
    routine_cmd.add_argument("name", nargs="?", help="the routine to run")
    routine_cmd.add_argument(
        "--dry-run", action="store_true", help="go through the pages and find the buttons, click nothing"
    )
    for name in ("follow", "unfollow", "like", "like-comments", "review-comments", "chat", "own-posts", "routine"):
        commands.choices[name].add_argument(
            "--unattended",
            action="store_true",
            help="nobody at the browser: a CAPTCHA the automatic attempt can't pass ends the "
            "platform's action after config.UNATTENDED_HOLD_TIMEOUT seconds, not HUMAN_CHECK_HOLD_TIMEOUT",
        )
        commands.choices[name].add_argument(
            "--limit", type=int, metavar="N", help="at most N actions per platform this run (testing)"
        )
        commands.choices[name].add_argument(
            "--watch",
            type=float,
            metavar="SECONDS",
            help="after each real action, leave the page as it is for SECONDS and log where it ended up",
        )
    commands.add_parser("stats")
    accounts_cmd = commands.add_parser("accounts", help="logins per platform; 'use PLATFORM LABEL' selects one")
    accounts_cmd.add_argument("use", nargs="?", choices=["use"], help="select a login")
    accounts_cmd.add_argument("platform", nargs="?", help=", ".join(PLATFORMS))
    accounts_cmd.add_argument("label", nargs="?", help="the login's name")
    setup = commands.add_parser("setup", help="what each action still needs, per platform (no browser)")
    setup.add_argument("platforms", nargs="*", metavar="platform", help=", ".join(PLATFORMS))
    status = commands.add_parser("status", help="login state per platform, and what was recorded")
    status.add_argument("platforms", nargs="*", metavar="platform", help=", ".join(PLATFORMS))
    commands.add_parser("demo")
    commands.add_parser("gui")

    args = parser.parse_args()
    allowed = {
        "like": like_platforms(),
        "chat": chat_platforms(),
        "own-posts": own_posts_platforms(),
        "like-comments": comment_like_platforms(),
        "review-comments": review_comment_platforms(),
    }.get(args.command, list(PLATFORMS))
    unknown = set(getattr(args, "platforms", ())) - set(allowed)
    if unknown:
        parser.error(
            f"unsupported platform(s): {', '.join(sorted(unknown))} (choose from {', '.join(allowed)})"
        )
    return args


def main(args: argparse.Namespace) -> None:
    if getattr(args, "limit", None) is not None:
        if args.limit < 1:
            raise SystemExit("--limit must be 1 or more")
        config.ACTION_LIMIT = args.limit
    if getattr(args, "watch", None):
        config.ACTION_WATCH = args.watch
    if getattr(args, "unattended", False):
        config.HUMAN_CHECK_HOLD_TIMEOUT = config.UNATTENDED_HOLD_TIMEOUT
    if args.command == "gui":
        # Imported here: PyQt6 is only needed for the GUI
        from python_web_typer.ui.control_panel import run_gui

        raise SystemExit(run_gui())
    elif args.command == "demo":
        run_demo()
    elif args.command == "setup":
        from python_web_typer.engagement.setup_check import check_setup, format_setup

        print(format_setup(check_setup(args.platforms or None)))
    elif args.command == "routine":
        run_routine_command(args)
    elif args.command == "accounts":
        show_or_select_accounts(args)
    elif args.command == "status":
        show_status(args.platforms or list(PLATFORMS))
    elif args.command == "stats":
        show_stats()
    elif args.command == "login":
        platforms = args.platforms or list(PLATFORMS)
        if args.by_hand:
            run_login_by_hand(platforms)
        else:
            blocked = run_login(platforms)
            if blocked:
                # Bot protection refuses the automated browser only: a plain window
                # on the same profile gets through, and the session is shared
                print(f"Blocked by bot protection: {', '.join(blocked)}. Opening plain windows to log in by hand.")
                run_login_by_hand(blocked)
    elif args.command == "like":
        run_like(args.platforms or like_platforms(), args.dry_run)
    elif args.command == "chat":
        platforms = args.platforms or chat_platforms(configured_only=True)
        if not platforms:
            raise SystemExit("No channel configured in config.AUTO_CHAT.")
        try:
            check_chat_settings(platforms)
        except ValueError as e:
            raise SystemExit(f"Invalid config.AUTO_CHAT: {e}")
        run_chat(platforms, args.dry_run)
    elif args.command == "review-comments":
        # Every comment is approved by a person: a real run needs a terminal to ask in
        if not args.dry_run and not sys.stdin.isatty():
            raise SystemExit("review-comments asks you to approve every comment: run it in a terminal.")
        if getattr(args, "unattended", False):
            raise SystemExit("review-comments needs you at the screen: --unattended doesn't apply.")
        run_review_comments(args.platforms or review_comment_platforms(), args.dry_run)
    elif args.command == "like-comments":
        run_like_comments(args.platforms or comment_like_platforms(), args.dry_run)
    elif args.command == "own-posts":
        platforms = args.platforms or own_posts_platforms(configured_only=True)
        if not platforms:
            raise SystemExit("No account set in config.OWN_ACCOUNTS.")
        try:
            for platform in platforms:
                if not own_account(platform):
                    raise ValueError(
                        f"[{platform}] set your account in config.OWN_ACCOUNTS"
                    )
        except ValueError as e:
            raise SystemExit(f"Invalid config: {e}")
        run_own_posts(platforms, args.dry_run)
    elif args.command == "unfollow":
        if args.bot_followed_only:  # this run only, not saved
            for platform in args.platforms:
                config.AUTO_UNFOLLOW.setdefault(platform, {})["bot_followed_only"] = True
        try:
            confirmed = confirm_unfollow(args.platforms, args.dry_run, args.yes)
        except ValueError as e:
            raise SystemExit(f"Invalid config.AUTO_UNFOLLOW: {e}")
        if not confirmed:
            raise SystemExit("Aborted, nothing unfollowed.")
        run_unfollow(args.platforms, args.dry_run)
    else:
        run_follow(args.platforms or enabled_platforms(), args.dry_run)


if __name__ == "__main__":
    # Redirected to a file, Windows would write the system code page: labels like
    # "S’abonner" came out garbled
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
    )
    # Selenium/urllib3 are very chatty at DEBUG
    logging.getLogger("selenium").setLevel(logging.INFO)
    logging.getLogger("urllib3").setLevel(logging.INFO)
    # "Connection pool is full": the DOM observer thread shares the driver's
    # single connection, an extra one is opened and dropped. Harmless.
    logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

    # Killed (kill, systemd, timeout): stop cleanly (the automation browser stays open)
    signal.signal(signal.SIGTERM, lambda *_: request_cancel())
    try:
        args = parse_args()
        if args.command == "gui":  # the GUI keeps the computer awake per action
            main(args)
        else:
            with keep_awake():  # a sleep would end the driver session mid-run
                main(args)
    except Cancelled:
        # Browser window closed (or stop requested): not an error
        raise SystemExit("Stopped.")
