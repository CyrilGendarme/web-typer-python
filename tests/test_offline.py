"""
Offline checks (no browser): page-text parsing, URL filters, and how a CAPTCHA
hold moves between tasks. Run with: python -m pytest tests
"""

import re
import threading
import time

import pytest

from python_web_typer import cancellation, config
from python_web_typer.engagement.counts import find_follower_count
from python_web_typer.engagement.engine import _sources
from python_web_typer.engagement.platforms import PLATFORMS
from python_web_typer.task_engine_extension import runner
from python_web_typer.webpage_interactions.mutation_observer import observe_dom_changes_with_trigger


# Texts as the platforms showed them (2026-11), with their real non-breaking spaces
@pytest.mark.parametrize(
    "text, expected",
    [
        ("@LofiGirl\n•\n15,8 M d’abonnés\n•\n493 vidéos", 15_800_000),  # YouTube FR
        ("Concernant House\n62,9 k\nfollowers", 62_900),  # Twitch, word on the next line
        ("DeepHousee\n0 follower\nSuivre", 0),  # Kick
        ("Followers\n381\n\t\nFollowing\n76", 381),  # SoundCloud, word first
        ("60,418 followers\n60.4K followers", 60_418),
        ("1,2 k abonnés", 1_200),
        ("1 234 abonnés", 1_234),
        ("12\n30 followers", 30),  # two numbers, not 1230
        ("Into The Deep We Go | Deep Dish Dungeon", None),
    ],
)
def test_follower_count(text, expected):
    assert find_follower_count(text) == expected


@pytest.mark.parametrize(
    "platform, url, account",
    [
        ("soundcloud", "https://soundcloud.com/deep-house-siberia", "deep-house-siberia"),
        ("soundcloud", "https://soundcloud.com/topic", None),  # footer
        ("soundcloud", "https://soundcloud.com/transparency-reports", None),
        ("kick", "https://kick.com/wolfgod2471", "wolfgod2471"),
        ("kick", "https://kick.com/applications", None),
        ("twitch", "https://www.twitch.tv/djospydjo", "djospydjo"),
        ("twitch", "https://www.twitch.tv/djospydjo/videos", None),
        ("twitch", "https://www.twitch.tv/directory", None),
    ],
)
def test_account_id(platform, url, account):
    assert PLATFORMS[platform].account_id(url) == account


@pytest.mark.parametrize(
    "url, is_track",
    [
        ("https://soundcloud.com/tom-524599327/appa-yip-yip-techno-mix", True),
        ("https://soundcloud.com/gostarr/track", True),
        ("https://soundcloud.com/getstarted/getheard", False),
        ("https://soundcloud.com/company/newsroom", False),
        ("https://soundcloud.com/someone/sets", False),
    ],
)
def test_soundcloud_track_urls(url, is_track):
    assert bool(re.match(PLATFORMS["soundcloud"].like.post_url_re, url, re.IGNORECASE)) == is_track


def test_instagram_following_link():
    pattern = PLATFORMS["instagram"].unfollow.open_list_re
    for text in ("1 suivi(e)", "12 following", "1,234 following", "3 abonnements"):
        assert re.search(pattern, text, re.IGNORECASE), text
    for text in ("5 followers", "2 publications", "Suivi(e)"):
        assert not re.search(pattern, text, re.IGNORECASE), text


def test_sources_searches_and_categories():
    settings = {"search_terms": ["deep house"], "categories": ["djs", " Music "]}
    assert _sources(PLATFORMS["twitch"], settings) == [
        ("deep house", "https://www.twitch.tv/search?term=deep+house&type=channels"),
        ("category djs", "https://www.twitch.tv/directory/category/djs?sort=VIEWER_COUNT_ASC"),
        ("category music", "https://www.twitch.tv/directory/category/music?sort=VIEWER_COUNT_ASC"),
    ]
    # No category page on YouTube: categories ignored
    assert [label for label, _ in _sources(PLATFORMS["youtube"], settings)] == ["deep house"]


def test_category_choices_are_valid_slugs():
    for name in ("twitch", "kick"):
        spec = PLATFORMS[name]
        assert spec.categories
        for slug, label in spec.categories:
            assert re.fullmatch(r"[a-z0-9-]+", slug) and label


# ---------------------------
# CAPTCHA holds and the task runner
# ---------------------------


class _Queue:
    def __init__(self, *tasks):
        self.tasks = [(task,) for task in tasks]

    def get_next_task(self, remove=True):
        return self.tasks.pop(0) if self.tasks else None


@pytest.fixture(autouse=True)
def _clean_hold(monkeypatch):
    monkeypatch.setattr(config, "HUMAN_CHECK_HOLD_TIMEOUT", 1)
    cancellation.reset_cancel()
    yield
    cancellation.reset_cancel()


def test_hold_left_by_a_task_doesnt_block_the_next():
    ran = []
    runner.run_all_tasks(
        _Queue(lambda: (ran.append("rumble"), cancellation.hold_actions("check")), lambda: ran.append("kick"))
    )
    assert ran == ["rumble", "kick"]
    assert not cancellation.is_held()


def test_hold_during_the_pause_between_tasks_doesnt_wait():
    ran, start = [], time.monotonic()

    def first():
        ran.append("first")
        threading.Timer(0.05, cancellation.hold_actions, ["check on the old tab"]).start()

    runner.run_all_tasks(_Queue(first, lambda: ran.append(time.monotonic() - start)), pause_between_tasks=0.3)
    assert ran[0] == "first" and ran[1] < 0.9  # not the hold timeout


def test_observer_rearms_after_an_outside_release():
    showing = {"value": "check"}
    events = []
    stop = threading.Event()
    thread = threading.Thread(
        target=observe_dom_changes_with_trigger,
        args=(None,),
        kwargs=dict(
            detector=lambda _: showing["value"],
            on_detected=lambda m: (events.append("hold"), cancellation.hold_actions(m)),
            on_cleared=lambda: (events.append("cleared"), cancellation.release_actions()),
            still_active=cancellation.is_held,
            poll_interval=0.05,
            stop_event=stop,
            clear_after_polls=2,
        ),
        daemon=True,
    )
    thread.start()
    time.sleep(0.3)
    cancellation.release_actions()  # the runner drops the hold, the check still shows
    time.sleep(0.3)
    showing["value"] = None
    time.sleep(0.3)
    stop.set()
    thread.join(2)
    assert events == ["hold", "hold", "cleared"]


def test_a_task_meeting_checks_again_and_again_is_abandoned(monkeypatch):
    monkeypatch.setattr(config, "HUMAN_CHECK_MAX_PER_TASK", 3)
    steps = []

    def keeps_getting_checked():
        for step in range(10):
            cancellation.hold_actions("security check")
            if step < 2:  # solved by the operator
                cancellation.release_actions()
            cancellation.cancellable_sleep(0)
            steps.append(step)

    runner.run_all_tasks(_Queue(keeps_getting_checked, lambda: steps.append("next platform")))
    assert steps == [0, 1, "next platform"]
    assert not cancellation.is_held()


def test_check_limit_only_applies_inside_runner_tasks(monkeypatch):
    monkeypatch.setattr(config, "HUMAN_CHECK_MAX_PER_TASK", 1)
    for _ in range(3):  # a login outside the runner: every check still waited for
        cancellation.hold_actions("check")
        cancellation.release_actions()
        cancellation.cancellable_sleep(0)


def test_instagram_followers_link():
    pattern = PLATFORMS["instagram"].listing_open_re
    for text in ("5 followers", "1 234 abonnés", "123 abonné(e)s", "2,5 k followers"):
        assert re.search(pattern, text, re.IGNORECASE), text
    for text in ("1 suivi(e)", "12 following", "2 publications"):
        assert not re.search(pattern, text, re.IGNORECASE), text


def test_typing_goes_on_in_a_replaced_field(monkeypatch):
    from selenium.common.exceptions import StaleElementReferenceException

    from python_web_typer.webpage_interactions import simulate_typing as typing

    monkeypatch.setattr(typing, "ensure_focus", lambda driver: None)

    class Field:
        def __init__(self, stale_after=None):
            self.typed, self.stale_after = "", stale_after

        def send_keys(self, char):
            if self.stale_after is not None and len(self.typed) >= self.stale_after:
                raise StaleElementReferenceException("redrawn")
            self.typed += char

    first, second = Field(stale_after=1), Field()
    last = typing.simulate_typing(None, first, "hello", delay=0, shall_focus_out_after_typing=False,
                                  clear_first=False, refind=lambda: second)
    assert (first.typed, second.typed, last) == ("h", "ello", second)
    with pytest.raises(StaleElementReferenceException):  # no way to find it again
        typing.simulate_typing(None, Field(stale_after=0), "x", delay=0, shall_focus_out_after_typing=False,
                               clear_first=False)


def test_ui_prompt_tasks_keep_the_hold():
    cancellation.hold_actions("CAPTCHA shown to the operator")
    shown = []
    runner.run_next_task(_Queue(lambda: shown.append("prompt")), action=False)
    assert shown == ["prompt"] and cancellation.is_held()


def test_unfollow_spares_kept_and_hand_followed_accounts(tmp_path):
    from types import SimpleNamespace

    from python_web_typer.engagement.store import FOLLOWED, SKIPPED, FollowedStore
    from python_web_typer.engagement.unfollow import _Spared

    with FollowedStore(str(tmp_path / "db.sqlite3")) as store:
        store.mark("instagram", "by_the_bot", FOLLOWED)
        store.mark("instagram", "skipped_once", SKIPPED)
        session = SimpleNamespace(store=store, spec=SimpleNamespace(name="instagram"))

        everyone = _Spared(session, {"popuri.fm"}, bot_followed_only=False)
        assert "popuri.fm" in everyone and "by_hand" not in everyone and "by_the_bot" not in everyone

        bot_only = _Spared(session, {"popuri.fm"}, bot_followed_only=True)
        assert "popuri.fm" in bot_only and "by_hand" in bot_only and "skipped_once" in bot_only
        assert "by_the_bot" not in bot_only


@pytest.mark.parametrize(
    "url, post_id",
    [
        ("https://rumble.com/v7ibroe-modern-groovy-house-mix.html?e9s=src_v1_s%2Csrc_v1_s_o", "v7ibroe"),
        ("https://rumble.com/v7cqfkq-deep-house-vibes-pure-emotional-escape.html", "v7cqfkq"),
        ("https://rumble.com/c/TunifyMusic", None),
        ("https://rumble.com/user/DjGratuit/videos", None),
    ],
)
def test_rumble_video_urls(url, post_id):
    assert PLATFORMS["rumble"].like.post_id(url) == post_id


def test_rumble_sign_in_link_means_logged_out():
    from python_web_typer.engagement.login import LOGIN_SPECS

    assert 'a[href="/login.php"]' in LOGIN_SPECS["rumble"].logged_out_css


@pytest.mark.parametrize(
    "url, login",
    [
        ("https://x.com/i/jf/onboarding/web?redirect_after_login=%2Fsearch&mode=login", True),
        ("https://x.com/i/flow/login", True),
        ("https://www.instagram.com/accounts/login/?next=/explore/", True),
        ("https://x.com/search?q=deep+house&f=user", False),
        ("https://www.tiktok.com/search/user?q=deep%20house", False),
        ("https://soundcloud.com/loginsound", False),  # an account named like it
    ],
)
def test_search_sent_to_login(url, login):
    from python_web_typer.engagement.dom import sent_to_login

    assert sent_to_login(url) == login


@pytest.mark.parametrize(
    "platform, url, account",
    [
        ("tiktok", "https://www.tiktok.com/@lofigirl", "lofigirl"),
        ("tiktok", "https://www.tiktok.com/@lofigirl/video/7301234567890", None),
        ("x", "https://x.com/lofigirl", "lofigirl"),
        ("x", "https://x.com/home", None),
        ("x", "https://x.com/lofigirl/status/1", None),
    ],
)
def test_tiktok_x_accounts(platform, url, account):
    assert PLATFORMS[platform].account_id(url) == account


def test_tiktok_x_posts_and_counts():
    assert PLATFORMS["x"].like.post_id("https://x.com/LofiGirl/status/1234567890") == "LofiGirl/status/1234567890"
    assert PLATFORMS["x"].own_posts.is_own_post("LofiGirl/status/1", "lofigirl")
    assert not PLATFORMS["x"].own_posts.is_own_post("someone/status/1", "lofigirl")
    assert PLATFORMS["tiktok"].like.post_id("https://www.tiktok.com/@a.b/video/7301234567890") == "7301234567890"
    assert find_follower_count("259,6 k Abonnés") == 259_600  # X followers link
    assert find_follower_count("1.6M\nFollowers") == 1_600_000  # TikTok followers-count + label


def test_hold_from_another_tab_is_dropped():
    tab = {"now": "kick-tab"}
    cancellation.set_location_probe(lambda: tab["now"])
    try:
        # A block left showing on SoundCloud's tab when Kick's action starts
        cancellation.hold_actions("bot block (DataDome)", unsolvable=True, where="soundcloud-tab")
        assert cancellation.wait_if_held() == 0.0  # no HoldTimeout: not Kick's
        assert not cancellation.is_held()
    finally:
        cancellation.set_location_probe(None)


def test_hold_on_the_action_tab_still_waits():
    tab = {"now": "kick-tab"}
    cancellation.set_location_probe(lambda: tab["now"])
    try:
        cancellation.hold_actions("CAPTCHA", where="kick-tab")
        threading.Timer(0.3, cancellation.release_actions).start()
        assert cancellation.wait_if_held() >= 0.25  # waited for the operator
    finally:
        cancellation.set_location_probe(None)


def test_youtube_comment_likes_setup():
    from python_web_typer.engagement import comment_like_platforms, comment_like_settings
    from python_web_typer.engagement.comment_likes import comment_likes_store_key

    assert comment_like_platforms() == ["youtube"]
    spec = PLATFORMS["youtube"].comment_like
    assert spec.id_param == "lc" and "aria-pressed" in spec.like_css
    assert comment_likes_store_key("youtube") == "youtube:comment-likes"  # apart from post likes
    assert {"max_likes", "max_likes_per_24h", "comments_per_post", "search_terms"} <= set(comment_like_settings("youtube"))


def test_terminal_approver_answers():
    import main
    from python_web_typer.engagement import ReviewItem, StopReview

    item = ReviewItem("youtube", "abc", "https://www.youtube.com/watch?v=abc", "A set", "Nice mix")
    main._stdin_reader = object()  # no real stdin reader: lines come from the queue
    for line, expected in (("\n", "Nice mix"), ("s\n", None), ("  Loved it \n", "Loved it")):
        main._typed_lines.put(line)
        assert main._terminal_approver(item) == expected
    main._typed_lines.put("q\n")
    with pytest.raises(StopReview):
        main._terminal_approver(item)
    with pytest.raises(StopReview):  # stopped for good: the next platform isn't asked
        main._terminal_approver(item)
    main._terminal_approver.stopped = False
    main._typed_lines.put(None)  # end of input counts as "q"
    with pytest.raises(StopReview):
        main._terminal_approver(item)
    main._terminal_approver.stopped = False


def test_youtube_shorts():
    like = PLATFORMS["youtube"].like
    assert like.post_id("https://www.youtube.com/shorts/6yhFu-ijbJM") == "6yhFu-ijbJM"
    assert like.post_id("https://www.youtube.com/watch?v=tznaCRj3N5Y&list=RD") == "tznaCRj3N5Y"
    assert like.post_page("6yhFu-ijbJM", "https://www.youtube.com/shorts/6yhFu-ijbJM") == "https://www.youtube.com/watch?v=6yhFu-ijbJM"
    assert like.search_page("deep house", shorts=True) == "https://www.youtube.com/results?search_query=deep+house+%23shorts"
    assert "sp=EgIQAQ" in like.search_page("deep house")  # videos filter by default
    assert PLATFORMS["instagram"].like.search_page("deep house", shorts=True) == PLATFORMS["instagram"].like.search_page("deep house")


def test_instagram_comment_reply_setup():
    reply = PLATFORMS["instagram"].comment_reply
    assert re.search(reply.id_re, "/p/DWOndJoCE7z/c/17957579988079344/").group(1) == "17957579988079344"
    assert "répondre" in reply.reply_labels and "reply" in reply.reply_labels
    from python_web_typer.engagement import review_comment_settings

    assert review_comment_settings("instagram")["replies"] is False  # comments on posts by default


def test_setup_check(monkeypatch):
    from python_web_typer.engagement import setup_check
    from python_web_typer.engagement.setup_check import MISSING, READY, WARNING, check_setup

    monkeypatch.setitem(config.AUTO_FOLLOW, "instagram", {**config.AUTO_FOLLOW["instagram"], "seed_accounts": []})
    monkeypatch.setitem(config.AUTO_CHAT, "rumble", {})
    rows = {(r.platform, r.action): r for r in check_setup(["instagram", "rumble"])}
    assert rows[("instagram", "follow")].state == MISSING and "seed_accounts" in rows[("instagram", "follow")].note
    assert rows[("rumble", "chat")].state == MISSING and "chat_url" in rows[("rumble", "chat")].note
    assert rows[("instagram", "like")].state == READY

    monkeypatch.setitem(config.AUTO_FOLLOW, "instagram", {**config.AUTO_FOLLOW["instagram"], "seed_accounts": ["popuri.fm"]})
    monkeypatch.setitem(config.AUTO_UNFOLLOW, "rumble", {"keep": []})
    rows = {(r.platform, r.action): r for r in check_setup(["instagram", "rumble"])}
    assert rows[("instagram", "follow")].state == READY
    assert rows[("rumble", "unfollow")].state in (WARNING, MISSING)  # nothing kept but your account
    assert "missing" in setup_check.format_setup(list(rows.values()))


@pytest.fixture
def _logins(monkeypatch):
    """A throwaway copy of the logins, so tests never touch the real settings."""
    import copy

    from python_web_typer import accounts

    for name in ("ACCOUNTS", "ACTIVE_ACCOUNT", "CREDENTIALS", "OWN_ACCOUNTS"):
        monkeypatch.setattr(config, name, copy.deepcopy(getattr(config, name)))
    accounts.ensure_defaults()
    return accounts


def test_logins_select_add_remove(_logins):
    accounts = _logins
    accounts.add("instagram", "artist")
    accounts.update("instagram", "login", "artist@example.com")
    accounts.update("instagram", "own_account", "popuri.fm")
    assert config.CREDENTIALS["instagram"]["login"] == "artist@example.com"
    assert config.OWN_ACCOUNTS["instagram"] == "popuri.fm"
    accounts.select("instagram", "default")
    assert config.CREDENTIALS["instagram"]["login"] != "artist@example.com"
    accounts.remove("instagram", "artist")
    assert accounts.labels("instagram") == ["default"]
    with pytest.raises(ValueError):
        accounts.remove("instagram", "default")  # never the last one
    with pytest.raises(ValueError):
        accounts.add("instagram", "a#b")


def test_records_are_kept_per_login(_logins, tmp_path):
    from python_web_typer.engagement.store import FOLLOWED, FollowedStore

    accounts = _logins
    with FollowedStore(str(tmp_path / "db.sqlite3")) as store:
        store.mark("instagram", "someone", FOLLOWED)  # by the default login
        accounts.add("instagram", "artist")
        assert not store.is_known("instagram", "someone")  # the artist login never followed them
        assert store.count_last_24h("instagram") == 0
        accounts.select("instagram", "default")
        assert store.is_known("instagram", "someone") and store.count_last_24h("instagram") == 1


def test_session_swap(_logins, monkeypatch, tmp_path):
    from python_web_typer.engagement import account_switch

    monkeypatch.setattr(account_switch, "SESSIONS_DIR", str(tmp_path))
    monkeypatch.setattr(account_switch, "_LIVE_PATH", str(tmp_path / "live.json"))

    class Browser:
        def __init__(self):
            self.cookies = [
                {"name": "sessionid", "value": "default-session", "domain": ".instagram.com", "path": "/"},
                {"name": "SID", "value": "google", "domain": ".google.com", "path": "/"},
            ]

        def execute_cdp_cmd(self, command, params):
            if command == "Network.getAllCookies":
                return {"cookies": list(self.cookies)}
            if command == "Network.deleteCookies":
                self.cookies = [c for c in self.cookies if not (c["name"] == params["name"] and c["domain"] == params["domain"])]
            if command == "Network.setCookies":
                self.cookies += params["cookies"]
            return {}

    browser, spec = Browser(), PLATFORMS["instagram"]
    accounts = _logins
    assert not account_switch.ensure_account(browser, spec)  # nothing to swap
    accounts.add("instagram", "artist")
    assert account_switch.ensure_account(browser, spec)
    assert [c["name"] for c in browser.cookies] == ["SID"]  # Instagram's session out, Google's untouched
    browser.cookies.append({"name": "sessionid", "value": "artist-session", "domain": ".instagram.com", "path": "/"})
    accounts.select("instagram", "default")
    assert account_switch.ensure_account(browser, spec)
    assert {c["value"] for c in browser.cookies if c["name"] == "sessionid"} == {"default-session"}  # restored
    assert account_switch.live_account("instagram") == "default"
    assert account_switch.cookie_domains(PLATFORMS["youtube"]) == ["youtube.com", "google.com"]


def test_routines(_logins, monkeypatch):
    from python_web_typer.engagement import routines

    steps = [
        {"action": "like", "platforms": ["instagram", "youtube"]},
        {"action": "chat", "platforms": ["kick", "twitch"]},
        {"action": "own-posts", "platforms": ["instagram"], "login": "artist"},
    ]
    assert routines.validate_routine(steps) == ["step 3: instagram has no login named 'artist'"]
    _logins.add("instagram", "artist")
    _logins.select("instagram", "default")
    assert routines.validate_routine(steps) == []
    assert routines.validate_routine([{"action": "like-comments", "platforms": ["instagram"]}]) == [
        "step 1: like-comments isn't available on instagram"
    ]
    tasks = routines.routine_tasks(steps, None, dry_run=True)
    assert [(t[1], t[2]) for t in tasks] == [
        ("like", ["instagram"]), ("like", ["youtube"]), ("chat", ["kick", "twitch"]), ("own-posts", ["instagram"]),
    ]

    seen = []
    monkeypatch.setattr("python_web_typer.engagement.auto_own_posts",
                        lambda d, p, dry: seen.append((p, config.CREDENTIALS[p] is not None and _logins.active(p))))
    routines._step_task("own-posts", ["instagram"], "artist", None, True, None)
    assert seen == [("instagram", "artist")]  # the step ran with its login...
    assert _logins.active("instagram") == "default"  # ...and the selection came back
