"""
Like comments under posts found by search requests (YouTube): a few top-level
comments per video, never the same comment twice, never a reply, never your own.
"""

import logging
import random
from dataclasses import dataclass
from typing import List, Optional, Tuple

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.webelement import WebElement

from ..cancellation import cancellable_sleep
from ..config import AUTO_LIKE_DELAY, AUTO_LIKE_POSTS_PER_TERM, AUTO_LIKE_VIEW_DELAY, SCROLL_PAUSE
from ..humanize import draw
from ..webpage_interactions.simulate_click import simulate_click
from .dom import collect_profile_links, sent_to_login, wait_for
from .session import ActionSession

__all__ = ["CommentLikeSpec", "CommentLikeSession", "COMMENT_LIKED", "comment_likes_store_key", "run_comment_likes"]

logger = logging.getLogger(__name__)

COMMENT_LIKED = "liked"


def comment_likes_store_key(platform: str) -> str:
    """Liked comments are stored next to accounts, under their own "platform" key."""
    return f"{platform}:comment-likes"


@dataclass(frozen=True)
class CommentLikeSpec:
    """
    thread_css: one top-level comment thread (its replies are inside, left alone).
    comment_css: the top-level comment itself within the thread.
    like_css: the comment's like button within comment_css (exposes aria-pressed).
    id_link_css: link of the comment holding its id in `id_param` (YouTube's "lc").
    author_css: the comment's author link, to skip your own comments.
    Posts are found with the platform's LikeSpec (search page, post URLs).
    """

    thread_css: str
    comment_css: str
    like_css: str
    id_link_css: str
    id_param: str
    author_css: Optional[str] = None


# [[button, comment_id, author], ...] of the not yet liked top-level comments in view
_UNLIKED_COMMENTS_JS = r"""
const [threadCss, commentCss, likeCss, idLinkCss, idParam, authorCss] = arguments;
const out = [];
for (const thread of document.querySelectorAll(threadCss)) {
    const comment = thread.querySelector(commentCss);
    if (!comment) continue;
    const button = comment.querySelector(likeCss);
    const link = comment.querySelector(idLinkCss);
    if (!button || !link || button.getAttribute('aria-pressed') !== 'false') continue;
    if (!(button.checkVisibility ? button.checkVisibility() : button.offsetParent)) continue;
    const id = new URL(link.href, location.href).searchParams.get(idParam);
    const author = authorCss ? ((comment.querySelector(authorCss) || {}).innerText || '').trim() : '';
    if (id) out.push([button, id, author]);
}
return out;
"""

_IS_PRESSED_JS = "return !arguments[0].isConnected || arguments[0].getAttribute('aria-pressed') === 'true';"


class CommentLikeSession(ActionSession):
    verb = "like"
    past_tense = "Liked comment"
    delay = AUTO_LIKE_DELAY

    def like_comment(self, button: WebElement, comment_id: str, url: str) -> bool:
        if self.dry_run:
            self.succeeded(comment_id, " (like button found)")
            return True
        if not simulate_click(self.driver, button, wait_time=5):
            self.failed(comment_id)
            return False
        if not wait_for(self.driver, lambda d: d.execute_script(_IS_PRESSED_JS, button), timeout=5):
            self.failed(comment_id)
            return False
        self.store.mark(comment_likes_store_key(self.spec.name), comment_id, COMMENT_LIKED, url)
        self.succeeded(comment_id)
        return True


def _unliked_comments(driver, spec: CommentLikeSpec) -> List[Tuple[WebElement, str, str]]:
    return [
        tuple(item)
        for item in driver.execute_script(
            _UNLIKED_COMMENTS_JS,
            spec.thread_css,
            spec.comment_css,
            spec.like_css,
            spec.id_link_css,
            spec.id_param,
            spec.author_css,
        )
    ]


def _load_comments(driver, spec: CommentLikeSpec, scrolls: int = 6) -> bool:
    """Comments load once scrolled to: scrolls until threads show. True if some did."""
    for _ in range(scrolls):
        if driver.execute_script("return document.querySelectorAll(arguments[0]).length", spec.thread_css):
            return True
        driver.execute_script("window.scrollBy(0, window.innerHeight * 0.9)")
        cancellable_sleep(draw(SCROLL_PAUSE))
    return bool(wait_for(driver, lambda d: d.execute_script("return document.querySelectorAll(arguments[0]).length", spec.thread_css), timeout=5))


def run_comment_likes(session: CommentLikeSession, settings: dict, me: Optional[str] = None) -> None:
    driver, spec, store = session.driver, session.spec, session.store
    like, comments = spec.like, spec.comment_like
    store_key = comment_likes_store_key(spec.name)
    terms = list(settings.get("search_terms") or ())
    if not terms:
        logger.warning("[%s] No search_terms configured", spec.name)
        return
    random.shuffle(terms)
    own = (me or "").lstrip("@").lower()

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
        videos = [(like.post_id(url), url) for url, _ in posts(driver)]
        videos = [(p, u) for p, u in videos if p]
        random.shuffle(videos)
        logger.info("[%s] %r: %d posts found", spec.name, term, len(videos))

        for post_id, url in videos[: draw(AUTO_LIKE_POSTS_PER_TERM)]:
            if session.done:
                return
            driver.get(like.post_page(post_id, url))
            cancellable_sleep(draw(AUTO_LIKE_VIEW_DELAY))
            if not _load_comments(driver, comments):
                logger.info("[%s] No comments on %s (off, or not loaded)", spec.name, post_id)
                continue
            try:
                found = _unliked_comments(driver, comments)
            except WebDriverException as e:
                logger.debug("[%s] Comments unreadable on %s: %s", spec.name, post_id, str(e).splitlines()[0])
                continue
            fresh = [
                (button, comment_id, author)
                for button, comment_id, author in found
                if not store.is_known(store_key, comment_id) and author.lstrip("@").lower() != own
            ]
            # Not always the top ones
            random.shuffle(fresh)
            for button, comment_id, _ in fresh[: draw(settings["comments_per_post"])]:
                if session.done:
                    return
                cancellable_sleep(draw(SCROLL_PAUSE))
                session.like_comment(button, comment_id, url)
