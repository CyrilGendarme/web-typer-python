"""
Settings.

Behaviour numbers are `Humanized(mean, max, min=0)`: a fresh random value is
drawn at every use, averaging `mean` and never above `max` (see humanize.py).
Technical limits (timeouts, error thresholds) are plain numbers.
"""

import logging
import os

from .humanize import Humanized

DEBUG = True
DEBUG_DELAY = Humanized(2.0, 4.0, min=0.5)  # pause between queued tasks (DEBUG only)
LOG_LEVEL = logging.DEBUG if DEBUG else logging.INFO

# DOM observer: one JS round trip per poll, so sub-second polling is cheap enough
MUTATION_OBSERVER_BASE_POLL_INTERVAL = Humanized(0.5, 0.9, min=0.2)
# Consecutive WebDriver errors after which the observer assumes the browser is gone
MUTATION_OBSERVER_MAX_CONSECUTIVE_ERRORS = 5

DEFAULT_ELEMENT_WAIT_TIME = 10

# Elements revealing a CAPTCHA (reCAPTCHA, hCaptcha, Cloudflare Turnstile / challenge)
CAPTCHA_SPECIFIC_CLASSES = ["g-recaptcha", "h-captcha", "cf-turnstile"]
CAPTCHA_SPECIFIC_IDS = ["captcha-form", "recaptcha", "challenge-form"]

# Click a simple "I'm not a robot" checkbox before leaving the CAPTCHA to the operator,
# then wait this many seconds for it to pass
CAPTCHA_AUTO_CLICK = True
CAPTCHA_AUTO_CLICK_WAIT = Humanized(5.0, 8.0, min=3.0)
# Seconds the checkbox gets to show up (the verification page is detected before its
# widget is drawn); the operator is only asked for help once this ran out
CAPTCHA_AUTO_CLICK_LOOKUP = 10
# One line per CAPTCHA / verification met (site, kind, what the automatic attempt did):
# shows which kinds still need the operator, to improve the handling site by site
CAPTCHA_LOG_PATH = os.path.join(os.path.expanduser("~"), ".python_web_typer", "captcha_log.jsonl")

# Seconds a CAPTCHA / verification may hold an action before it is abandoned (the
# next platform runs). Also ends automatic checks that never let the browser through.
HUMAN_CHECK_HOLD_TIMEOUT = 300
# The same when nobody is at the browser (CLI --unattended, scheduled runs): only
# long enough for the automatic attempt and for a check that passes by itself
UNATTENDED_HOLD_TIMEOUT = 45
# Checks met by one action (one platform) after which it is abandoned for this run:
# a site that keeps checking the browser won't give results, insisting only makes
# its suspicion grow
HUMAN_CHECK_MAX_PER_TASK = 3

# After each real action, the page is left alone until it stopped changing for
# ACTION_SETTLE seconds (a redirect, an error toast or a dialog shows meanwhile),
# ACTION_SETTLE_MAX seconds at most. A redirect is always logged.
ACTION_SETTLE = Humanized(1.5, 2.0, min=1.0)
ACTION_SETTLE_MAX = 10
# Testing real actions (CLI --limit / --watch): at most this many actions per
# platform and run (None: the configured quotas); with ACTION_WATCH (seconds) the
# settle wait may last that long and what the page did is logged in full
ACTION_LIMIT = None
ACTION_WATCH = 0

# Seconds between two typed characters
TYPING_DELAY = Humanized(0.08, 0.2, min=0.03)
# Seconds waited after each scroll (lets lazy content load, reading time)
SCROLL_PAUSE = Humanized(1.0, 2.5, min=0.4)

# Browsers tried in this order, first installed one is used
# (values of webpage_interactions.browsers.Browser)
BROWSER_PRIORITY = ("chromium", "firefox", "chrome", "edge")

# Dedicated browser profiles for automation (one sub-folder per browser):
# keeps logins/cookies between runs
BROWSER_PROFILES_DIR = os.path.join(
    os.path.expanduser("~"), ".python_web_typer", "profiles"
)

# The automation browser (dedicated profile, Chromium family) stays open when a run
# ends: the next run finds it again through this local debugging port and re-uses its
# tabs. Only that browser is ever touched, never your everyday one.
KEEP_BROWSER_OPEN = True
BROWSER_DEBUG_PORT = 9333

# Your own account per platform: "@name", "name" or profile URL. Used to find your
# following list (unfollow), your live chat (chat) and your posts (own-posts).
OWN_ACCOUNTS = {
    "facebook": "",
    "instagram": "",
    "soundcloud": "",
    "mixcloud": "",
    "youtube": "",  # "@handle"
    "rumble": "",
    "kick": "",
    "twitch": "",
    "tiktok": "",  # "@handle"
    "x": "",  # "@handle"
}

# Login per platform, used by "login" (python main.py login, GUI "Log in").
# Edited in the GUI; saved in plain text in USER_SETTINGS_PATH.
CREDENTIALS = {
    name: {"login": "", "password": ""}
    for name in ("facebook", "instagram", "soundcloud", "mixcloud", "youtube", "rumble", "kick", "twitch", "tiktok", "x")
}
# Seconds waited for the session after submitting the credentials
LOGIN_VERIFICATION_TIMEOUT = 60
# Seconds left to the operator to solve a CAPTCHA / verification (2FA code, checkpoint)
LOGIN_HUMAN_CHECK_TIMEOUT = 300
# Screenshot + visible controls of the page where a login got blocked
LOGIN_DEBUG_DIR = os.path.join(os.path.expanduser("~"), ".python_web_typer", "login_debug")

# ---------------------------
# Auto-follow
# ---------------------------

# SQLite file listing every account already followed (or skipped), per platform
AUTO_FOLLOW_DB_PATH = os.path.join(
    os.path.expanduser("~"), ".python_web_typer", "followed_accounts.sqlite3"
)

# Pause (seconds) after each follow / after each page load.
# Platforms flag accounts that follow in fast bursts: keep these generous.
AUTO_FOLLOW_FOLLOW_DELAY = Humanized(15.0, 35.0, min=6.0)
AUTO_FOLLOW_BROWSE_DELAY = Humanized(3.5, 8.0, min=1.5)
# Profiles opened per search request
AUTO_FOLLOW_PROFILE_VISITS_PER_TERM = Humanized(20, 30, min=5)
# Scrolls without any new account before leaving a list (friends, followers)
AUTO_FOLLOW_IDLE_SCROLLS = Humanized(3, 5, min=2)

# Search requests, one is picked at random per round (search-based platforms)
AUTO_FOLLOW_SEARCH_TERMS = ["deep house", "techno mix", "lofi beats", "dj set"]

# Defaults for every platform, overridden per platform in AUTO_FOLLOW below
AUTO_FOLLOW_DEFAULTS = {
    "enabled": True,
    "max_follows": Humanized(4, 6, min=1),  # accounts to follow per run
    "max_follows_per_24h": Humanized(12, 15),  # cap over a rolling 24h window
    # Search platforms: only follow accounts below this many followers
    "max_followers": Humanized(1000, 1500),
    "search_terms": AUTO_FOLLOW_SEARCH_TERMS,
    # Twitch / Kick: live categories browsed besides the searches (slugs, see the
    # platform's `categories` in engagement/platforms.py; picked in the GUI)
    "categories": [],
    # Result pages loaded per search (Facebook: of your own friend list)
    "search_scrolls": Humanized(3, 6, min=1),
}

AUTO_FOLLOW = {
    # Friends of a random friend of yours -> "Add friend"
    "facebook": {
        "max_follows": Humanized(2, 3, min=1),
        "max_follows_per_24h": Humanized(5, 8),
    },
    # Followers of these accounts -> "Follow"
    "instagram": {"max_follows_per_24h": Humanized(10, 15), "seed_accounts": []},
    "soundcloud": {"max_followers": Humanized(500, 750)},
    "mixcloud": {"max_followers": Humanized(500, 750)},
    "youtube": {"max_followers": Humanized(1000, 1500)},
    "rumble": {"max_followers": Humanized(1000, 1500)},
    "kick": {"max_followers": Humanized(1000, 1500)},
    "twitch": {"max_followers": Humanized(1000, 1500)},
    "tiktok": {"max_followers": Humanized(1000, 1500)},
    "x": {"max_followers": Humanized(1000, 1500)},
}

# ---------------------------
# Auto-unfollow: unfollows every followed account except the "keep" list
# ---------------------------

# Pause (seconds) after each unfollow
AUTO_UNFOLLOW_DELAY = Humanized(12.0, 30.0, min=4.0)

AUTO_UNFOLLOW_DEFAULTS = {
    "max_unfollows": Humanized(5, 8, min=1),  # accounts to unfollow per run
    "max_unfollows_per_24h": Humanized(15, 20),  # cap over a rolling 24h window
    # Accounts never unfollowed: usernames ("@name" or "name") or profile URLs.
    # An entry that can't be recognised aborts the platform (nothing unfollowed).
    "keep": [],
    # Overrides OWN_ACCOUNTS (required for instagram, soundcloud, mixcloud)
    "own_account": "",
    # Only unfollow accounts the bot followed itself (recorded in AUTO_FOLLOW_DB_PATH):
    # the ones you followed by hand stay, keep list or not
    "bot_followed_only": False,
}

AUTO_UNFOLLOW = {
    # Facebook: REMOVES FRIENDS (only undone by a new friend request)
    "facebook": {"max_unfollows": Humanized(2, 3, min=1), "max_unfollows_per_24h": Humanized(5, 8)},
    "instagram": {},
    "soundcloud": {},
    "mixcloud": {},
    "youtube": {},
    "rumble": {},
    "kick": {},
    "twitch": {},
    "tiktok": {},
    "x": {},
}

# ---------------------------
# Auto-like: posts found by search requests, never liked twice
# ---------------------------

# Seconds spent on a post before liking it (watching / listening / reading)
AUTO_LIKE_VIEW_DELAY = Humanized(10.0, 30.0, min=3.0)
# Pause (seconds) after each like
AUTO_LIKE_DELAY = Humanized(10.0, 25.0, min=4.0)
# Posts opened per search request
AUTO_LIKE_POSTS_PER_TERM = Humanized(8, 12, min=2)

AUTO_LIKE_DEFAULTS = {
    "max_likes": Humanized(5, 8, min=1),  # posts to like per run
    "max_likes_per_24h": Humanized(20, 30),  # cap over a rolling 24h window
    "search_terms": AUTO_FOLLOW_SEARCH_TERMS,  # Instagram: used as hashtags
    "search_scrolls": Humanized(2, 4, min=1),  # result pages loaded per search
    "shorts": False,  # YouTube: Shorts instead of videos
}

# Comments liked under the videos found by AUTO_LIKE's searches (YouTube)
AUTO_COMMENT_LIKE_DEFAULTS = {
    "max_likes": Humanized(3, 5, min=1),  # comments to like per run
    "max_likes_per_24h": Humanized(12, 15),  # cap over a rolling 24h window
    "comments_per_post": Humanized(1, 2, min=1),  # comments liked under one video
    "search_terms": AUTO_FOLLOW_SEARCH_TERMS,
    "shorts": False,  # YouTube: under Shorts instead of videos
}

AUTO_COMMENT_LIKE = {
    "youtube": {},
}

# Comments on other people's posts, each reviewed before posting (review-comments):
# drafts offered to the operator, who posts them as they are, rewrites or skips
AUTO_REVIEW_COMMENT_MESSAGES = [
    "Great selection, thanks for sharing!",
    "Love the vibe on this one",
    "Nice mix, the transitions are smooth",
]
AUTO_REVIEW_COMMENT_DEFAULTS = {
    "max_comments": Humanized(3, 5, min=1),  # comments posted per run
    "max_comments_per_24h": Humanized(8, 12),  # cap over a rolling 24h window
    "search_terms": AUTO_FOLLOW_SEARCH_TERMS,
    "messages": AUTO_REVIEW_COMMENT_MESSAGES,
    "shorts": False,  # YouTube: Shorts instead of videos
    "replies": False,  # Instagram: reply to one comment of each post instead
}
AUTO_REVIEW_COMMENT = {
    "youtube": {},
    "soundcloud": {},
    "instagram": {},
}

AUTO_LIKE = {
    "instagram": {"max_likes_per_24h": Humanized(15, 20)},
    "youtube": {},
    "soundcloud": {},
    "rumble": {},
    "tiktok": {},
    "x": {},
}

# ---------------------------
# Auto-chat: timed messages in YOUR OWN live chats (one browser tab per platform)
# ---------------------------

# Messages picked at random, never one of the last few sent
AUTO_CHAT_MESSAGES = [
    "Thanks for tuning in!",
    "Enjoying the mix? Drop a follow so you don't miss the next one",
    "Tracklist and next dates on my profile",
]

AUTO_CHAT_DEFAULTS = {
    # Overrides OWN_ACCOUNTS. Or set "chat_url" to the chat page.
    "channel": "",
    "chat_url": "",
    "messages": AUTO_CHAT_MESSAGES,
    "interval": Humanized(600.0, 900.0, min=240.0),  # seconds between two messages
    "max_messages": Humanized(4, 6, min=1),  # messages per run
}

AUTO_CHAT = {
    "mixcloud": {},
    "youtube": {},  # the current live is found from your "@handle"
    "rumble": {},  # chat_url required: the URL of the live (it changes every stream)
    "twitch": {},
    "kick": {},
    "tiktok": {},  # your LIVE, from your "@handle"
}

# ---------------------------
# Own posts: like and comment YOUR OWN latest posts (each post handled once)
# ---------------------------

# Comments picked at random, never one of the last few posted
AUTO_OWN_POSTS_MESSAGES = [
    "Full tracklist in the description",
    "Thanks for listening, more coming soon!",
    "Which track was your favourite?",
]

# Pause (seconds) between two posts
AUTO_OWN_POSTS_DELAY = Humanized(20.0, 45.0, min=8.0)

AUTO_OWN_POSTS_DEFAULTS = {
    "like": True,
    "comment": True,
    "messages": AUTO_OWN_POSTS_MESSAGES,
    "max_posts": Humanized(2, 4, min=1),  # posts handled per run
    "scrolls": Humanized(2, 4, min=1),  # pages of your post list loaded
}

AUTO_OWN_POSTS = {
    "instagram": {},
    "youtube": {},
    "soundcloud": {},
    "rumble": {},
    "tiktok": {},
    "x": {},
}

# ---------------------------
# User overrides (edited and saved by the GUI), applied on top of the above
# ---------------------------

USER_SETTINGS_PATH = os.path.join(
    os.path.expanduser("~"), ".python_web_typer", "settings.json"
)

# Several logins per platform (see accounts.py), picked in the GUI's Account
# dropdown or with "python main.py accounts use": {platform: {label: {"login",
# "password", "own_account"}}} and the selected label per platform. The selected
# login is copied into CREDENTIALS and OWN_ACCOUNTS at start and on every change.
ACCOUNTS = {}
ACTIVE_ACCOUNT = {}

# Routines run with one click (GUI "Routines" tab, python main.py routine NAME):
# {name: [{"action": "like", "platforms": ["instagram"], "login": "artist"}, ...]}
# ("login" optional). Actions: follow, unfollow, like, like-comments,
# review-comments, own-posts, chat (see engagement/routines.py).
ROUTINES = {}

from .user_settings import load_user_settings  # noqa: E402

load_user_settings(USER_SETTINGS_PATH, globals())

from .accounts import ensure_defaults  # noqa: E402

ensure_defaults()
