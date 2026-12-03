"""
Comments on other people's posts, each one reviewed by the operator before it is
posted: the bot finds posts with the search terms, opens each and prepares a
draft; the operator posts it as is, rewrites it, skips the post or stops. Nothing
is posted without an answer, so the action needs someone at the screen.
"""

import logging
import random
from dataclasses import dataclass
from typing import Callable, Optional

from ..cancellation import cancellable_sleep
from ..config import AUTO_LIKE_POSTS_PER_TERM, AUTO_LIKE_VIEW_DELAY, AUTO_OWN_POSTS_DELAY
from ..humanize import draw
from .chat import type_and_submit
from .dom import collect_profile_links, find_editable, sent_to_login, wait_for
from .messages import pick_message, recent_messages
from .own_posts import _comment_field
from ..webpage_interactions.simulate_click import simulate_click
from .session import ActionSession

__all__ = [
    "COMMENTED",
    "CommentReplySpec",
    "ReviewItem",
    "ReviewCommentSession",
    "StopReview",
    "review_comments_store_key",
    "run_review_comments",
]

logger = logging.getLogger(__name__)

COMMENTED = "commented"
REVIEW_SKIPPED = "skipped"


def review_comments_store_key(platform: str) -> str:
    """Posts commented (or skipped) by review, apart from accounts and likes."""
    return f"{platform}:comments"


@dataclass(frozen=True)
class ReviewItem:
    """What the operator is shown: the post, and the draft to post, edit or skip."""

    platform: str
    post_id: str
    url: str
    title: str
    draft: str


@dataclass(frozen=True)
class CommentReplySpec:
    """
    How to reply to one comment of a post (reviewed like the comments):
    comment_link_css: each comment's own link, holding its id (group 1 of id_re).
    reply_labels: the comment's "Reply" button; the post's comment field then
        addresses the reply (Instagram prefills "@author ").
    """

    comment_link_css: str
    id_re: str
    reply_labels: tuple


# [[reply_button, comment_id, author, text], ...] for the comments of the post
_COMMENTS_TO_REPLY_JS = r"""
const [linkCss, idRe, labels] = arguments;
const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
const wanted = new Set(labels), re = new RegExp(idRe);
const shown = el => el.checkVisibility ? el.checkVisibility() : !!el.offsetParent;
const out = [];
for (const button of document.querySelectorAll('button, [role="button"]')) {
    if (!shown(button) || !wanted.has(norm(button.innerText))) continue;
    let block = button;
    for (let i = 0; i < 8 && block && !block.querySelector(linkCss); i++) block = block.parentElement;
    const link = block && block.querySelector(linkCss);
    const match = link && new URL(link.href, location.href).pathname.match(re);
    if (!match) continue;
    const author = [...block.querySelectorAll('a[href]')].map(a => new URL(a.href, location.href).pathname)
        .map(p => (p.match(/^\/([A-Za-z0-9._]+)\/?$/) || [])[1]).find(Boolean) || '';
    const lines = (block.innerText || '').split(/\n/).map(s => s.trim()).filter(Boolean);
    const text = lines.filter(l => l !== author && !wanted.has(norm(l)) && !/^\d+\s*(sem|j|h|min|w|d|m|s)(\s|$)/i.test(l) && !/j.aime|likes?$/i.test(l) && !/^(voir la traduction|see translation|übersetzung anzeigen|vertaling bekijken)$/i.test(l)).join(' ').slice(0, 200);
    out.push([button, match[1], author, text]);
}
return out;
"""


def review_replies_store_key(platform: str) -> str:
    """Comments replied to (or skipped), by comment id."""
    return f"{platform}:replies"


class StopReview(Exception):
    """Raised by an approver when the operator wants to stop the review."""


# item -> text to post (the draft or the operator's own), None to skip the post
Approver = Callable[[ReviewItem], Optional[str]]


class ReviewCommentSession(ActionSession):
    verb = "comment"
    past_tense = "Commented"
    delay = AUTO_OWN_POSTS_DELAY


def run_review_comments(session: ReviewCommentSession, settings: dict, approve: Approver, me: Optional[str] = None) -> None:
    driver, spec, store = session.driver, session.spec, session.store
    like, own = spec.like, spec.own_posts
    store_key = review_comments_store_key(spec.name)
    terms = list(settings.get("search_terms") or ())
    messages = [m for m in settings.get("messages") or () if m.strip()]
    if not terms or not messages:
        logger.warning("[%s] Set search_terms and messages (drafts) first", spec.name)
        return
    random.shuffle(terms)
    recent = recent_messages(messages)

    def posts(d):
        return collect_profile_links(d, like.post_url_re, like.results_scope_css)

    for term in terms:
        if session.done:
            return
        driver.get(like.search_page(term, bool(settings.get("shorts"))))
        if sent_to_login(driver.current_url):
            logger.error("[%s] Search sent to the login page (%s): log in first", spec.name, driver.current_url)
            return
        if not wait_for(driver, posts, timeout=15):
            logger.info("[%s] No posts for %r", spec.name, term)
            continue
        candidates = [(like.post_id(url), url) for url, _ in posts(driver)]
        candidates = [
            (p, u)
            for p, u in candidates
            if p
            and not store.is_known(store_key, p)
            # Your own posts are the own-posts action's business
            and not (me and own.is_own_post and own.is_own_post(p, me))
        ]
        random.shuffle(candidates)
        logger.info("[%s] %r: %d posts to review", spec.name, term, len(candidates))

        for post_id, url in candidates[: draw(AUTO_LIKE_POSTS_PER_TERM)]:
            if session.done:
                return
            page = like.post_page(post_id, url)
            driver.get(page)
            cancellable_sleep(draw(AUTO_LIKE_VIEW_DELAY))
            if settings.get("replies") and spec.comment_reply:
                try:
                    _review_reply(session, post_id, url, pick_message(messages, recent), approve, me)
                except StopReview:
                    logger.info("[%s] Review stopped by the operator", spec.name)
                    session.aborted = True
                    return
                continue
            item = ReviewItem(spec.name, post_id, driver.current_url, driver.title.strip(), pick_message(messages, recent))
            try:
                text = approve(item)
            except StopReview:
                logger.info("[%s] Review stopped by the operator", spec.name)
                session.aborted = True
                return
            text = (text or "").strip()
            if not text:
                logger.info("[%s] Skipped %s", spec.name, post_id)
                store.mark(store_key, post_id, REVIEW_SKIPPED, url)
                continue
            if session.dry_run:
                session.succeeded(post_id, f": would have posted {text!r}")
                continue

            field = _comment_field(driver, own, open_box=True)
            if field is None:
                logger.info("[%s] No comment field on %s (comments off?)", spec.name, post_id)
                continue
            refind = lambda: find_editable(driver, own.comment_input_css)  # noqa: E731
            if not type_and_submit(driver, field, text, own.comment_submit_labels, refind):
                session.failed(post_id)
                continue
            store.mark(store_key, post_id, COMMENTED, url)
            session.succeeded(post_id, f": {text!r}")


def _review_reply(session: ReviewCommentSession, post_id: str, url: str, draft: str, approve: Approver, me: Optional[str]) -> None:
    """One comment of the post (not yours, not replied to yet) offered for a reply."""
    driver, spec, store = session.driver, session.spec, session.store
    reply, own = spec.comment_reply, spec.own_posts
    key = review_replies_store_key(spec.name)
    found = wait_for(
        driver,
        lambda d: d.execute_script(_COMMENTS_TO_REPLY_JS, reply.comment_link_css, reply.id_re, list(reply.reply_labels)),
        timeout=10,
    ) or []
    mine = (me or "").lstrip("@").lower()
    fresh = [c for c in found if not store.is_known(key, c[1]) and c[2].lower() != mine]
    if not fresh:
        logger.info("[%s] No comment to reply to on %s", spec.name, post_id)
        return
    button, comment_id, author, text = random.choice(fresh)
    item = ReviewItem(spec.name, comment_id, url, f"Reply to @{author}: {text}", draft)
    answer = (approve(item) or "").strip()  # StopReview goes up to the caller
    if not answer:
        logger.info("[%s] Skipped comment %s", spec.name, comment_id)
        store.mark(key, comment_id, REVIEW_SKIPPED, url)
        return
    if session.dry_run:
        session.succeeded(comment_id, f": would have replied {answer!r} to @{author}")
        return
    if not simulate_click(driver, button, wait_time=5):
        session.failed(comment_id)
        return
    field = wait_for(driver, lambda d: find_editable(d, own.comment_input_css), timeout=8)
    if field is None:
        session.failed(comment_id)
        return
    refind = lambda: find_editable(driver, own.comment_input_css)  # noqa: E731
    # The field may hold "@author " already: the reply is typed after it
    if not type_and_submit(driver, field, answer, own.comment_submit_labels, refind):
        session.failed(comment_id)
        return
    store.mark(key, comment_id, COMMENTED, url)
    session.succeeded(comment_id, f": replied {answer!r} to @{author}")
