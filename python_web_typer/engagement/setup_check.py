"""
What each action still needs before it can run, per platform, from the settings
alone (no browser): credentials, your account, search terms, seed accounts, chat
channel, messages, keep list... `python main.py setup` and the GUI's "Check setup".
"""

from dataclasses import dataclass
from typing import List, Optional

from ..config import AUTO_CHAT, AUTO_COMMENT_LIKE, AUTO_LIKE, AUTO_OWN_POSTS, AUTO_REVIEW_COMMENT
from .chat import chat_page_url
from .platforms import PLATFORMS

__all__ = ["READY", "WARNING", "MISSING", "SetupRow", "check_setup", "format_setup"]

READY, WARNING, MISSING = "ready", "warning", "missing"


@dataclass(frozen=True)
class SetupRow:
    platform: str
    action: str
    state: str  # READY / WARNING (runs, maybe not as wanted) / MISSING (can't run)
    note: str = ""


def _own(platform: str, override: str = "") -> Optional[str]:
    """Your account id, None if unset; raises ValueError on an invalid one."""
    from . import own_account

    return own_account(platform, override)


def _check_platform(name: str) -> List[SetupRow]:
    from . import (
        chat_settings,
        comment_like_settings,
        credentials,
        keep_list,
        like_settings,
        own_posts_settings,
        platform_settings,
        review_comment_settings,
        unfollow_settings,
    )
    from .login import LOGIN_SPECS

    spec = PLATFORMS[name]
    rows: List[SetupRow] = []

    def add(action: str, state: str, note: str = "") -> None:
        rows.append(SetupRow(name, action, state, note))

    # Login
    if name in LOGIN_SPECS:
        if all(credentials(name).values()):
            add("login", READY, "credentials saved (python main.py status: accepted?)")
        else:
            add("login", WARNING, "no login / password saved: log in by hand (login --by-hand)")

    # Your account (unfollow, own posts, chat)
    try:
        me = _own(name)
        me_error = None
    except ValueError as e:
        me, me_error = None, str(e)

    # Follow
    follow = platform_settings(name)
    if not follow.get("enabled"):
        add("follow", WARNING, "disabled (AUTO_FOLLOW enabled = False)")
    elif spec.listing_pages and name == "instagram" and not follow.get("seed_accounts"):
        add("follow", MISSING, "set 'Follow followers of' (seed_accounts)")
    elif spec.search_url and not (follow.get("search_terms") or follow.get("categories")):
        add("follow", MISSING, "set search requests" + (" or live categories" if spec.category_url else ""))
    else:
        add("follow", READY)

    # Unfollow
    if spec.unfollow:
        settings = unfollow_settings(name)
        try:
            keep = keep_list(name)
        except ValueError as e:
            add("unfollow", MISSING, f"keep list: {e}")
        else:
            if "{me}" in spec.unfollow.following_url and not me:
                add("unfollow", MISSING, me_error or "set your account (OWN_ACCOUNTS)")
            elif settings.get("bot_followed_only"):
                add("unfollow", READY, "only accounts the bot followed")
            elif len(keep) <= (1 if me else 0):
                add("unfollow", WARNING, "keep list empty: every account you follow would be unfollowed")
            else:
                add("unfollow", READY, f"keeping {len(keep)}")

    # Like
    if spec.like and name in AUTO_LIKE:
        if like_settings(name).get("search_terms"):
            add("like", READY)
        else:
            add("like", MISSING, "set search requests")

    # Like comments
    if spec.comment_like and name in AUTO_COMMENT_LIKE:
        if comment_like_settings(name).get("search_terms"):
            add("like-comments", READY)
        else:
            add("like-comments", MISSING, "set search requests")

    # Reviewed comments
    if spec.like and spec.own_posts and name in AUTO_REVIEW_COMMENT:
        review = review_comment_settings(name)
        if not review.get("search_terms"):
            add("review-comments", MISSING, "set search requests")
        elif not [m for m in review.get("messages") or () if m.strip()]:
            add("review-comments", MISSING, "set draft comments")
        else:
            add("review-comments", READY, "you approve each comment")

    # Own posts
    if spec.own_posts and name in AUTO_OWN_POSTS:
        own = own_posts_settings(name)
        try:
            mine = _own(name, own.get("account", ""))
        except ValueError as e:
            add("own-posts", MISSING, str(e))
        else:
            if not mine:
                add("own-posts", MISSING, "set your account (OWN_ACCOUNTS)")
            elif not (own.get("like") or own.get("comment")):
                add("own-posts", WARNING, "neither 'like' nor 'comment' is on")
            elif own.get("comment") and not own.get("messages"):
                add("own-posts", MISSING, "set comments")
            else:
                add("own-posts", READY)

    # Chat
    if spec.chat and name in AUTO_CHAT:
        chat = chat_settings(name)
        try:
            url = chat_page_url(spec, chat)
        except ValueError as e:
            add("chat", MISSING, str(e))
        else:
            if not url:
                hint = "set chat_url (the live's URL, it changes every stream)" if not spec.chat.chat_url else "set your account or a channel"
                add("chat", MISSING, hint)
            elif not chat.get("messages"):
                add("chat", MISSING, "set messages")
            else:
                add("chat", READY, "needs a live stream running")
    return rows


_MARKS = {READY: "ok ", WARNING: "!  ", MISSING: "-- "}


def format_setup(rows: List[SetupRow]) -> str:
    """Plain text, one block per platform: "ok" ready, "!" to check, "--" missing."""
    lines, platform = [], None
    for row in rows:
        if row.platform != platform:
            platform = row.platform
            lines.append(platform)
        note = f"  ({row.note})" if row.note else ""
        lines.append(f"  {_MARKS[row.state]}{row.action:<16}{note}")
    missing = sum(1 for r in rows if r.state == MISSING)
    warnings = sum(1 for r in rows if r.state == WARNING)
    lines.append(f"\n{missing} missing, {warnings} to check, {len(rows) - missing - warnings} ready")
    return "\n".join(lines)


def check_setup(platforms: Optional[List[str]] = None) -> List[SetupRow]:
    """One row per platform and action: ready, warning or missing (with what to set)."""
    rows: List[SetupRow] = []
    for name in platforms or list(PLATFORMS):
        rows += _check_platform(name)
    return rows
