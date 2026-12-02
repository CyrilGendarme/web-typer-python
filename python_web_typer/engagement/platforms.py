"""
Per-platform definitions. Selectors rely on URLs and button labels (see dom.py);
the CSS scopes only narrow the search and fall back to the whole page.
"""

import logging
import random
from typing import Dict, Iterator, Optional

from selenium.webdriver.remote.webdriver import WebDriver

from ..task_engine_extension.tasks import scroll_to_bottom
from .dom import collect_profile_links, wait_for
from .engine import FOLLOW_LABELS, PlatformSpec
from .chat import ChatSpec, youtube_live_chat_url
from .like import LikeSpec
from .own_posts import OwnPostsSpec
from .unfollow import UnfollowSpec

__all__ = ["PLATFORMS"]

logger = logging.getLogger(__name__)

# Trailing part of a profile URL: optional slash, optional query/fragment, nothing else
_END = r"/?(?:[?&#].*)?$"

# Like button labels (normalised, see dom.py)
_LIKE_LABELS = ("like", "j'aime", "vind ik leuk", "gefällt mir", "me gusta")

# Comment submit button labels (normalised, see dom.py)
_COMMENT_SUBMIT_LABELS = ("comment", "ajouter un commentaire", "commenter", "reageren", "kommentieren")


def _soundcloud_own_track(post_id: str, me: str) -> bool:
    """Track ids are "user/track": only keep tracks uploaded by `me`."""
    return post_id.split("/", 1)[0].lower() == me.lower()


# Unfollow button labels (normalised, see dom.py)
_FOLLOWING_LABELS = (
    "following",
    "unfollow",
    "abonné",
    "abonnée",
    "abonné(e)",
    "suivi",
    "suivie",
    "suivi(e)",
    "gevolgd",
    "volgend",
    "abonniert",
    "gefolgt",
)
_UNFOLLOW_LABELS = (
    "unfollow",
    "ne plus suivre",
    "se désabonner",
    "niet meer volgen",
    "nicht mehr folgen",
    "entfolgen",
)


# ---------------------------
# Facebook: friends of a random friend -> "Add friend"
# ---------------------------

_FACEBOOK_ADD_FRIEND_LABELS = (
    "add friend",
    "ajouter",
    "ajouter en ami",
    "ajouter en ami(e)",
    "ajouter comme ami(e)",
    "vriend toevoegen",
    "als vriend toevoegen",
    "freund/in hinzufügen",
    "als freund/in hinzufügen",
)


def _facebook_friends_url(account_id: str) -> str:
    if account_id.startswith("profile.php?id="):
        return f"https://www.facebook.com/{account_id}&sk=friends"
    return f"https://www.facebook.com/{account_id}/friends"


def _facebook_listing_pages(driver: WebDriver, spec: PlatformSpec, settings: dict) -> Iterator[str]:
    """Friend lists of your own friends, in random order."""
    driver.get("https://www.facebook.com/me/friends")

    def friends(d):
        return collect_profile_links(d, spec.profile_url_re, 'div[role="main"]')

    if not wait_for(driver, friends, timeout=15):
        logger.warning("[facebook] Your friend list could not be read (logged in?)")
        return
    scroll_to_bottom(driver, max_rounds=settings["search_scrolls"])

    own_friends = {spec.account_id(url) for url, _ in friends(driver)} - {None}
    logger.info("[facebook] %d friends found", len(own_friends))
    for account_id in random.sample(sorted(own_friends), len(own_friends)):
        yield _facebook_friends_url(account_id)


FACEBOOK = PlatformSpec(
    name="facebook",
    profile_url="https://www.facebook.com/{id}",
    # Friend's profile: "Friends" -> "Unfriend" -> "Confirm"
    unfollow=UnfollowSpec(
        following_url="https://www.facebook.com/me/friends",
        steps=(
            ("friends", "amis", "ami(e)s", "vrienden", "freunde", "freund/innen"),
            (
                "unfriend",
                "retirer de la liste d'amis",
                "retirer des amis",
                "vriendschap verbreken",
                "als freund/in entfernen",
            ),
            ("confirm", "confirmer", "bevestigen", "bestätigen"),
        ),
        scope_css='div[role="main"]',
        on_profile=True,
    ),
    login_url="https://www.facebook.com/login",
    profile_url_re=r"^https://(?:www|web|m)\.facebook\.com/(profile\.php\?id=\d+|[a-z0-9.]{5,})" + _END,
    reserved_ids=frozenset(
        "friends groups pages watch marketplace events gaming messages notifications "
        "settings help policies privacy login reel reels stories story.php photo.php "
        "photos permalink.php hashtag search bookmarks saved ads business home.php "
        "memories fundraisers people profile.php".split()
    ),
    follow_labels=_FACEBOOK_ADD_FRIEND_LABELS,
    listing_pages=_facebook_listing_pages,
    listing_scope_css='div[role="main"]',
)


# ---------------------------
# Instagram: followers of seed accounts -> "Follow"
# ---------------------------


def _instagram_listing_pages(driver: WebDriver, spec: PlatformSpec, settings: dict) -> Iterator[str]:
    seeds = list(settings.get("seed_accounts") or ())
    if not seeds:
        logger.warning("[instagram] No seed_accounts configured")
        return
    random.shuffle(seeds)
    for seed in seeds:
        # Opens the profile with the followers dialog on top
        yield f"https://www.instagram.com/{seed.strip('@/ ')}/followers/"


INSTAGRAM = PlatformSpec(
    name="instagram",
    # Your profile grid; Enter posts the comment
    own_posts=OwnPostsSpec(
        posts_url="https://www.instagram.com/{me}/",
        comment_input_css="form textarea, textarea[aria-label]",
    ),
    # Hashtag pages -> posts / reels; big heart only (comments have small ones)
    like=LikeSpec(
        search_url="https://www.instagram.com/explore/tags/{tag}/",
        post_url_re=r"^https://www\.instagram\.com/(?:[a-z0-9._]+/)?(?:p|reel)/([a-z0-9_-]+)" + _END,
        labels=_LIKE_LABELS,
        min_button_size=20,
        scope_css="main",
    ),
    profile_url="https://www.instagram.com/{id}/",
    # Following dialog: "Following" -> "Unfollow" (confirmation)
    unfollow=UnfollowSpec(
        following_url="https://www.instagram.com/{me}/following/",
        steps=(_FOLLOWING_LABELS, _UNFOLLOW_LABELS),
        scope_css='div[role="dialog"]',
        # Loaded directly, /following/ shows the profile: the list opens from the
        # "12 following" link (its href is "#" since 2026-11)
        open_list_re=r"^[\d.,\s  ]+[km]?\s*(?:following|suivi\(e\)s?|suivis?|abonnements?|gevolgd|volgend|abonniert)$",
    ),
    login_url="https://www.instagram.com/accounts/login/",
    profile_url_re=r"^https://www\.instagram\.com/([a-z0-9._]+)" + _END,
    reserved_ids=frozenset(
        "explore accounts direct reels reel p stories about legal developer web "
        "challenge emails session directory tv privacy terms".split()
    ),
    follow_labels=FOLLOW_LABELS,
    listing_pages=_instagram_listing_pages,
    listing_scope_css='div[role="dialog"]',
    # Loaded directly, /followers/ shows the profile: the list opens from its
    # "1 234 followers" link (href "#" since 2026-11)
    listing_open_re=r"^[\d.,\s  ]+[km]?\s*(?:followers?|abonné\(e\)s|abonnés|abonné|volgers|follower)$",
)


# ---------------------------
# Search-based platforms: search request -> accounts under max_followers
# ---------------------------

SOUNDCLOUD = PlatformSpec(
    name="soundcloud",
    # Your tracks (reposts excluded by owner check); Enter posts the comment
    own_posts=OwnPostsSpec(
        posts_url="https://soundcloud.com/{me}/tracks",
        posts_scope_css="main, #content",
        comment_input_css="input.commentForm__input, .commentForm input, .commentForm textarea",
        is_own_post=_soundcloud_own_track,
    ),
    # Track search -> track pages (user/track, not user/sets, user/likes...)
    like=LikeSpec(
        search_url="https://soundcloud.com/search/sounds?q={query}",
        post_url_re=(
            r"^https://soundcloud\.com/("
            r"(?!(?:search|discover|you|stream|charts|upload|pages|settings|messages|notifications|tags|stations"
            # Footer pages ("Artist Resources", "Newsroom", "Legal"...)
            r"|getstarted|company|legal|creators|artists|imprint|terms-of-use|jobs|premium|go|help)/)"
            r"[a-z0-9_-]+/"
            r"(?!(?:sets|likes|followers|following|tracks|albums|reposts|popular-tracks|comments|spotlight)(?:[/?#]|$))"
            r"[a-z0-9_-]+)" + _END
        ),
        labels=_LIKE_LABELS,
        button_css="button.sc-button-like",
        scope_css=".listenEngagement, .l-listen-engagement",
        results_scope_css="main, #content",
    ),
    profile_url="https://soundcloud.com/{id}",
    unfollow=UnfollowSpec(
        following_url="https://soundcloud.com/{me}/following",
        steps=(_FOLLOWING_LABELS,),
        scope_css="main, #content",
    ),
    login_url="https://soundcloud.com/signin",
    search_url="https://soundcloud.com/search/people?q={query}",
    profile_url_re=r"^https://soundcloud\.com/([a-z0-9_-]+)" + _END,
    reserved_ids=frozenset(
        "search discover stream upload you feed charts pages people terms-of-use imprint "
        "settings messages notifications signin mobile pro artists popular tags stations "
        "jobs creators premium go topic topics transparency-reports legal newsroom imprint "
        "cookies artist-resources".split()
    ),
    results_scope_css="main, #content",
    profile_header_css=".profileHeader, .infoStats",
    follow_button_css=".userInfoBar__buttons",
)

MIXCLOUD = PlatformSpec(
    name="mixcloud",
    chat=ChatSpec(chat_url="https://www.mixcloud.com/live/{channel}/"),
    profile_url="https://www.mixcloud.com/{id}/",
    unfollow=UnfollowSpec(
        following_url="https://www.mixcloud.com/{me}/community/following/",
        steps=(_FOLLOWING_LABELS,),
        scope_css="main",
    ),
    login_url="https://www.mixcloud.com/",
    search_url="https://www.mixcloud.com/search/?q={query}&type=user",
    profile_url_re=r"^https://www\.mixcloud\.com/([a-z0-9_-]+)" + _END,
    reserved_ids=frozenset(
        "search discover upload dashboard live select about settings notifications "
        "messages favorites pro tag genres categories privacy terms faq trending signup login "
        "premium upgrade community creator-tools creators blog jobs developers help support "
        "cookies library feed".split()
    ),
)

YOUTUBE = PlatformSpec(
    name="youtube",
    # Your channel's videos; comments load when scrolled to, behind a placeholder
    own_posts=OwnPostsSpec(
        posts_url="https://www.youtube.com/{me}/videos",
        posts_scope_css="ytd-rich-grid-renderer, #contents",
        comment_open_css="#simplebox-placeholder",
        comment_input_css="#contenteditable-root",
        comment_submit_labels=_COMMENT_SUBMIT_LABELS,
    ),
    # /@handle/live redirects to the current live, whose chat is opened as a popout
    chat=ChatSpec(
        chat_url="https://www.youtube.com/{channel}/live",
        input_css='div#input[contenteditable], [contenteditable="true"]',
        resolve_url=youtube_live_chat_url,
    ),
    # Video search -> watch pages; the like button exposes aria-pressed
    like=LikeSpec(
        search_url="https://www.youtube.com/results?search_query={query}&sp=EgIQAQ%253D%253D",
        post_url_re=r"^https://www\.youtube\.com/watch\?v=([a-z0-9_-]{11})(?:[&#].*)?$",
        button_css="like-button-view-model button, #segmented-like-button button",
        scope_css="ytd-watch-metadata, #above-the-fold",
        results_scope_css="ytd-search",
    ),
    profile_url="https://www.youtube.com/{id}",
    # Subscriptions manager: "Subscribed" -> menu "Unsubscribe" -> dialog "Unsubscribe"
    unfollow=UnfollowSpec(
        following_url="https://www.youtube.com/feed/channels",
        steps=(
            ("subscribed", "abonné", "abonné(e)", "geabonneerd", "abonniert"),
            ("unsubscribe", "se désabonner", "abonnement opzeggen", "deabonnieren"),
            ("unsubscribe", "se désabonner", "abonnement opzeggen", "deabonnieren"),
        ),
    ),
    login_url="https://accounts.google.com/ServiceLogin?service=youtube",
    # sp=EgIQAg%3D%3D: "Channels" filter
    search_url="https://www.youtube.com/results?search_query={query}&sp=EgIQAg%253D%253D",
    profile_url_re=r"^https://www\.youtube\.com/(@[^/?#]+|channel/[^/?#]+)" + _END,
    results_scope_css="ytd-search",
    profile_header_css="#page-header, ytd-c4-tabbed-header-renderer",
)

RUMBLE = PlatformSpec(
    name="rumble",
    # Live URLs change every stream: chat_url must be set in config.AUTO_CHAT
    chat=ChatSpec(chat_url=None, input_css="#chat-message-text-input, textarea"),
    # Video search -> video pages (v<id>-<title>.html); the upvote of the video
    # (.rumbles-vote-pill-up), not those of the comments (.rumbles-vote-up). Its
    # label doesn't change once voted: confirmed by its classes / count changing
    like=LikeSpec(
        search_url="https://rumble.com/search/video?q={query}",
        post_url_re=r"^https://rumble\.com/(v[a-z0-9]+)-[^/?#]*\.html(?:[?#].*)?$",
        labels=("votes positifs", "vote positif", "upvote", "like", "j'aime"),
        button_css="button.rumbles-vote-pill-up",
    ),
    # Your channel's videos; the comment box posts with its "Comment" button
    own_posts=OwnPostsSpec(
        posts_url="https://rumble.com/{me}/videos",
        comment_input_css="textarea.comments-create-textarea",
        comment_submit_labels=("commentaire", "comment", "post", "publier"),
    ),
    profile_url="https://rumble.com/{id}",
    unfollow=UnfollowSpec(
        following_url="https://rumble.com/subscriptions",
        steps=(_FOLLOWING_LABELS + ("subscribed",),),
        scope_css="main",
        on_profile=True,
    ),
    login_url="https://rumble.com/login.php",
    search_url="https://rumble.com/search/channel?q={query}",
    profile_url_re=r"^https://rumble\.com/((?:c|user)/[^/?#]+)" + _END,
)

# Live categories offered in the GUI, (slug, label): slugs checked on the sites
# (2026-11). Any other slug can be added by hand to AUTO_FOLLOW[...]["categories"].
_TWITCH_CATEGORIES = (
    ("music", "Music"),
    ("djs", "DJs"),
    ("just-chatting", "Just Chatting"),
    ("art", "Art"),
    ("special-events", "Special Events"),
    ("asmr", "ASMR"),
    ("software-and-game-development", "Software & Game Development"),
)
_KICK_CATEGORIES = (
    ("music-stations", "Music Stations"),
    ("live-dj", "Live DJ"),
    ("live-music", "Live Music"),
    ("music-production", "Music Production"),
    ("just-chatting", "Just Chatting"),
    ("irl", "IRL"),
    ("special-events", "Special Events"),
    ("asmr", "ASMR"),
)

# Kick's own channel API, called from the Kick tab (same origin, same cookies)
_KICK_FOLLOWERS_JS = r"""
const [slug, done] = [arguments[0], arguments[arguments.length - 1]];
fetch('/api/v2/channels/' + encodeURIComponent(slug), {headers: {Accept: 'application/json'}})
    .then(r => r.ok ? r.json() : null)
    .then(data => {
        // A string in v2 ("76")
        const count = data ? parseInt(data.followers_count ?? data.followersCount, 10) : NaN;
        done(Number.isFinite(count) ? count : null);
    })
    .catch(() => done(null));
"""


def _kick_follower_count(driver: WebDriver, account_id: str) -> Optional[int]:
    """Kick hides the follower count of a live channel: asked to its API instead."""
    driver.set_script_timeout(10)
    count = driver.execute_async_script(_KICK_FOLLOWERS_JS, account_id)
    return int(count) if count is not None else None


KICK = PlatformSpec(
    name="kick",
    chat=ChatSpec(
        chat_url="https://kick.com/popout/{channel}/chat",
        input_css='[data-input="true"], #message-input, textarea, [contenteditable="true"]',
    ),
    profile_url="https://kick.com/{id}",
    unfollow=UnfollowSpec(
        following_url="https://kick.com/following",
        steps=(_FOLLOWING_LABELS + _UNFOLLOW_LABELS,),
        scope_css="main",
        on_profile=True,
    ),
    login_url="https://kick.com/",
    search_url="https://kick.com/search?query={query}",
    category_url="https://kick.com/category/{category}",
    categories=_KICK_CATEGORIES,
    follower_count=_kick_follower_count,
    profile_url_re=r"^https://kick\.com/([a-z0-9_-]+)" + _END,
    reserved_ids=frozenset(
        "search categories category browse following dashboard terms-of-service "
        "privacy-policy community-guidelines dmca-policy signup login video clips applications".split()
    ),
)

TWITCH = PlatformSpec(
    name="twitch",
    chat=ChatSpec(
        chat_url="https://www.twitch.tv/popout/{channel}/chat",
        input_css='[data-a-target="chat-input"], textarea, [contenteditable="true"]',
    ),
    profile_url="https://www.twitch.tv/{id}",
    unfollow=UnfollowSpec(
        following_url="https://www.twitch.tv/directory/following/channels",
        steps=(_UNFOLLOW_LABELS,),
        scope_css="main",
        on_profile=True,
    ),
    login_url="https://www.twitch.tv/login",
    search_url="https://www.twitch.tv/search?term={query}&type=channels",
    # Live channels of the category, fewest viewers first: the small channels
    # max_followers lets through come before the profile visits run out
    category_url="https://www.twitch.tv/directory/category/{category}?sort=VIEWER_COUNT_ASC",
    categories=_TWITCH_CATEGORIES,
    profile_url_re=r"^https://www\.twitch\.tv/([a-z0-9_]{3,25})" + _END,
    reserved_ids=frozenset(
        "directory search videos settings downloads jobs turbo prime subscriptions "
        "inventory wallet drops friends messages login signup store bits user moderator "
        "popout team collections broadcast creatorcamp following".split()
    ),
)


PLATFORMS: Dict[str, PlatformSpec] = {
    spec.name: spec
    for spec in (FACEBOOK, INSTAGRAM, SOUNDCLOUD, MIXCLOUD, YOUTUBE, RUMBLE, KICK, TWITCH)
}
