"""Collectors against recorded-shape API responses (documented formats), no network."""

from datetime import timedelta

from polibot.http import HttpError
from polibot.sources import (BlueskySource, CategoryPlan, CollectionPlan, Deadline, MastodonSource,
                             RedditSource, XSource, YouTubeSource)
from polibot.text import KeywordMatcher

from .conftest import NOW
from .test_keyless_sources import topic_filter


def plan(**overrides):
    cats = [CategoryPlan("immigration", ["immigration", "border"], ["immigration"], ["immigration"]),
            CategoryPlan("economy", ["tariffs"], ["economy"], ["Economics"])]
    p = CollectionPlan(cats, run_slot=0, since=NOW - timedelta(hours=6), now=NOW, language="en")
    for k, v in overrides.items():
        setattr(p, k, v)
    return p


def iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ---------------- Bluesky ----------------
def bsky_post(n, did="did:plc:abc", minutes_ago=20, reply=False):
    rec = {"$type": "app.bsky.feed.post", "text": f"Post number {n} about the border", "createdAt": iso(minutes_ago),
           "langs": ["en"]}
    if reply:
        above = {"uri": reply if isinstance(reply, str) else "at://did:plc:other/app.bsky.feed.post/1"}
        rec["reply"] = {"root": above, "parent": above}
    return {"uri": f"at://{did}/app.bsky.feed.post/3k{n}", "cid": "bafy", "record": rec, "indexedAt": iso(minutes_ago),
            "author": {"did": did, "handle": "someone.bsky.social", "displayName": "S", "createdAt": iso(60 * 24 * 400)}}


def test_bluesky_anonymous(fake_http):
    calls = {}

    def search(url, kw):
        calls.setdefault("search", []).append(kw["params"])
        assert url.startswith("https://api.bsky.app/")
        return {"posts": [bsky_post(1), bsky_post(2, reply=True), bsky_post(3, minutes_ago=60 * 10, reply=True),
                          bsky_post(4, reply="at://did:plc:abc/app.bsky.feed.post/3k1")]}

    def profiles(url, kw):
        assert url.startswith("https://public.api.bsky.app/")
        return {"profiles": [{"did": "did:plc:abc", "handle": "someone.bsky.social", "followersCount": 5,
                              "followsCount": 900, "postsCount": 12000, "createdAt": iso(60 * 24 * 10),
                              "description": ""}]}

    http = fake_http({"searchPosts": search, "getProfiles": profiles})
    src = BlueskySource(http, {"queries_per_category": 1, "results_per_query": 100}, {})
    posts, status = src.collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    # Not kept: a standalone post, a 10-hour-old reply, and someone continuing their own thread.
    assert [p.id.rsplit("/", 1)[-1] for p in posts] == ["3k2"]
    p = posts[0]
    assert p.url.startswith("https://bsky.app/profile/did:plc:abc/post/")
    assert p.account.followers == 5 and p.account.posts == 12000 and p.account.has_avatar is False
    assert p.account.has_bio is False
    assert all("cursor" not in params for params in calls["search"])  # no paging when anonymous
    assert {(params["lang"], params["sort"]) for params in calls["search"]} == {("en", "top"), ("en", "latest")}


def test_bluesky_opens_comment_sections(fake_http):
    root = "at://did:plc:news/app.bsky.feed.post/3k50"
    big = {**bsky_post(50, did="did:plc:news", minutes_ago=60 * 20), "replyCount": 40}      # older, still busy
    big["record"]["text"] = "ICE raids in Ohio"
    quiet = {**bsky_post(51), "replyCount": 2}
    quiet["record"]["text"] = "ICE raids in Iowa"
    cats = {**bsky_post(52), "replyCount": 900}
    cats["record"]["text"] = "Cute cat"

    def answer(n, text, replies=(), **kw):
        post = bsky_post(n, did=f"did:plc:u{n}", reply=root, **kw)
        post["record"]["text"] = text
        return {"$type": "app.bsky.feed.defs#threadViewPost", "post": post, "replies": list(replies)}

    own = answer(60, "Update from me")
    own["post"] = {**bsky_post(60, did="did:plc:news", reply=root)}
    spanish = answer(61, "Qué vergüenza")
    spanish["post"]["record"]["langs"] = ["es"]
    opened = []

    def thread(url, kw):
        opened.append(kw["params"]["uri"])
        return {"thread": {"post": big, "replies": [
            answer(53, "Shameful", [answer(54, "Cry more", [answer(55, "Both of you stop")])]),
            answer(56, "too old", minutes_ago=60 * 9), own, spanish,
            {"$type": "app.bsky.feed.defs#blockedPost", "uri": "at://x", "blocked": True}]}}

    http = fake_http({"searchPosts": {"posts": [big, quiet, cats]}, "getPostThread": thread,
                      "getProfiles": {"profiles": [{"did": "did:plc:u54", "postsCount": 7}]}})
    posts, status = BlueskySource(http, {"queries_per_category": 1}, {}, topic_filter=topic_filter()).collect(
        plan(), Deadline(60))
    assert status.status == "ok", status.errors
    assert opened == [root]                                 # political, and busy enough
    by_text = {p.text: p for p in posts}
    assert set(by_text) == {"Shameful", "Cry more", "Both of you stop"}
    deep = by_text["Cry more"]
    assert deep.context == "Reply to: ICE raids in Ohio" and deep.thread_topics == ["immigration"]
    assert deep.account.posts == 7
    assert "Opened 1 political threads and read 3 comments in them" in status.message


def test_bluesky_login_uses_pds_and_reports_refusal(fake_http):
    def session(url, kw):
        assert kw["json"]["identifier"] == "me.bsky.social"
        return {"accessJwt": "TOKEN", "did": "did:plc:me", "didDoc": {"service": [
            {"id": "#atproto_pds", "type": "AtprotoPersonalDataServer", "serviceEndpoint": "https://pds.example"}]}}

    def search(url, kw):
        assert url.startswith("https://pds.example/xrpc/")
        assert kw["headers"]["Authorization"] == "Bearer TOKEN"
        return {"posts": [bsky_post(1, reply=True)], "cursor": None}

    http = fake_http({"createSession": session, "searchPosts": search, "getProfiles": {"profiles": []}})
    src = BlueskySource(http, {}, {"BSKY_HANDLE": "me.bsky.social", "BSKY_APP_PASSWORD": "x"})
    posts, status = src.collect(plan(), Deadline(60))
    assert len(posts) == 1 and status.status == "ok"

    refused = fake_http({"searchPosts": HttpError("HTTP 403", 403), "getProfiles": {"profiles": []}})
    posts, status = BlueskySource(refused, {}, {}).collect(plan(), Deadline(60))
    assert posts == [] and status.status == "error"
    assert "BSKY_APP_PASSWORD" in status.message


# ---------------- Mastodon ----------------
def masto_status(n, minutes_ago=10, lang="en", reblog=None, bot=False, uri_host="a.social"):
    return {
        "id": str(1000 - n), "created_at": iso(minutes_ago), "language": lang, "reblog": reblog,
        "uri": f"https://{uri_host}/users/u{n}/statuses/{n}", "url": f"https://{uri_host}/@u{n}/{n}",
        "content": f"<p>Toot {n} about <a href='#'>#immigration</a> policy</p>", "spoiler_text": "",
        "in_reply_to_id": None, "in_reply_to_account_id": None,
        "account": {"id": str(n), "username": f"u{n}", "acct": f"u{n}@{uri_host}", "url": f"https://{uri_host}/@u{n}",
                    "created_at": "2025-01-01T00:00:00.000Z", "followers_count": 10, "following_count": 20,
                    "statuses_count": 300, "avatar": "https://a.social/avatars/original/missing.png",
                    "note": "<p>hi</p>", "bot": bot, "group": False},
    }


def test_mastodon_dedupes_federated_copies_and_filters(fake_http):
    page = [masto_status(1), masto_status(2, lang="de"), masto_status(3, reblog={"id": "9"}),
            masto_status(4, bot=True), masto_status(5, minutes_ago=60 * 12)]
    for st in page:
        st.update(in_reply_to_id="1", in_reply_to_account_id="99")
    page += [masto_status(6), {**masto_status(7), "in_reply_to_id": "2", "in_reply_to_account_id": "7"}]

    def tag(url, kw):
        if "refuses.example" in url:
            raise HttpError("HTTP 401", 401, url)
        return page

    http = fake_http({"/api/v1/timelines/tag/": tag})
    src = MastodonSource(http, {"instances": ["one.example", "refuses.example"], "hashtags_per_category": 1,
                                "pages_per_hashtag": 2}, {})
    posts, status = src.collect(plan(), Deadline(60))
    texts = sorted(p.text for p in posts)
    assert texts == ["Toot 1 about #immigration policy", "Toot 4 about #immigration policy"]
    by_id = {p.text: p for p in posts}
    assert by_id["Toot 4 about #immigration policy"].account.declared_bot is True
    assert by_id["Toot 1 about #immigration policy"].account.has_avatar is False
    # Same post read for two categories/servers is one post with both categories.
    assert set(by_id["Toot 1 about #immigration policy"].categories) == {"immigration", "economy"}
    assert "refuses.example" in status.message


# ---------------- Reddit ----------------
def test_reddit(fake_http):
    comments = {"data": {"children": [
        {"kind": "t1", "data": {"author": "Wild-Cobbler-4821", "author_fullname": "t2_aaa", "body": "Deport them all, open borders failed",
                                "created_utc": (NOW - timedelta(minutes=5)).timestamp(), "permalink": "/r/immigration/comments/x/y/z/",
                                "link_title": "New border rule", "subreddit": "immigration", "name": "t1_z", "id": "z"}},
        {"kind": "t1", "data": {"author": "AutoModerator", "author_fullname": "t2_mod", "body": "Rules...",
                                "created_utc": NOW.timestamp(), "permalink": "/r/x/", "name": "t1_m"}},
        {"kind": "t1", "data": {"author": "someone", "author_fullname": "t2_bbb", "body": "[removed]",
                                "created_utc": NOW.timestamp(), "permalink": "/r/x/", "name": "t1_r"}},
    ]}}
    http = fake_http({
        "access_token": {"access_token": "TOK", "token_type": "bearer"},
        "/comments": comments,
        "user_data_by_account_ids": {"t2_aaa": {"name": "Wild-Cobbler-4821", "created_utc": (NOW - timedelta(days=3)).timestamp(),
                                                "comment_karma": -4, "link_karma": 1,
                                                "profile_img": "https://www.redditstatic.com/avatars/avatar_default_02.png"}},
    })
    matchers = {"immigration": KeywordMatcher(["border", "deport"]), "economy": KeywordMatcher(["tariffs"]),
                "other": KeywordMatcher([])}
    src = RedditSource(http, {"max_subreddits_per_run": 5}, {"REDDIT_CLIENT_ID": "id", "REDDIT_CLIENT_SECRET": "s"},
                       matchers=matchers)
    posts, status = src.collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    assert len(posts) == 1
    p = posts[0]
    assert p.categories == ["immigration"]
    assert p.url == "https://www.reddit.com/r/immigration/comments/x/y/z/"
    assert p.account.extra["comment_karma"] == -4 and p.account.has_avatar is False
    assert abs(p.account.age_days(NOW) - 3) < 0.01
    token_call = http.calls[0]
    assert token_call[0] == "POST" and token_call[2]["data"] == {"grant_type": "client_credentials"}


def test_reddit_skipped_without_credentials(fake_http):
    posts, status = RedditSource(fake_http({}), {}, {}).collect(plan(), Deadline(60))
    assert posts == [] and status.status == "skipped"


# ---------------- YouTube ----------------
def test_youtube(fake_http):
    http = fake_http({
        "/search": {"items": [{"id": {"kind": "youtube#video", "videoId": "v1"}, "snippet": {"title": "Border news"}},
                              {"id": {"kind": "youtube#video", "videoId": "v2"}, "snippet": {"title": "Other"}}]},
        "/videos": {"items": [{"id": "v1", "statistics": {"commentCount": "50"}},
                              {"id": "v2", "statistics": {"commentCount": "0"}}]},
        "/commentThreads": {"items": [{"id": "t1", "snippet": {"topLevelComment": {"id": "c1", "snippet": {
            "textOriginal": "Open borders are a disaster", "authorDisplayName": "@user84736251",
            "authorChannelId": {"value": "UC1"}, "publishedAt": iso(30)}}}}]},
        "/channels": {"items": [{"id": "UC1", "snippet": {"publishedAt": iso(60 * 24 * 5), "description": "",
                                                          "customUrl": "@user84736251"},
                                 "statistics": {"subscriberCount": "3", "hiddenSubscriberCount": False}}]},
    })
    src = YouTubeSource(http, {"categories_per_run": 1, "videos_per_category": 3}, {"YOUTUBE_API_KEY": "k"})
    posts, status = src.collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    assert len(posts) == 1
    p = posts[0]
    assert p.url == "https://www.youtube.com/watch?v=v1&lc=c1"
    assert p.account.followers == 3 and p.account.has_bio is False
    assert p.context == "Video: Border news"
    # v2 has no comments, so its comment threads were never requested.
    assert not any("videoId" in c[2].get("params", {}) and c[2]["params"]["videoId"] == "v2" for c in http.calls)
    assert all(c[2]["params"]["key"] == "k" for c in http.calls)


# ---------------- X ----------------
def test_x_budget_and_parse(fake_http):
    seen_params = []

    def search(url, kw):
        seen_params.append(kw["params"])
        return {"data": [{"id": "111", "text": "Stop the steal", "author_id": "9", "created_at": iso(15), "lang": "en"}],
                "includes": {"users": [{"id": "9", "username": "JohnSmith48213901", "created_at": iso(60 * 24 * 8),
                                        "description": "", "profile_image_url": "https://pbs.twimg.com/sticky/default_profile_images/x.png",
                                        "public_metrics": {"followers_count": 1, "following_count": 800, "tweet_count": 5000}}]}}

    http = fake_http({"tweets/search/recent": search})
    src = XSource(http, {"max_posts_per_run": 15, "queries_per_category": 1}, {"X_BEARER_TOKEN": "T"})
    posts, status = src.collect(plan(), Deadline(60))
    assert len(posts) == 1
    p = posts[0]
    assert p.url == "https://x.com/i/web/status/111"
    assert p.account.has_avatar is False and p.account.following == 800
    assert seen_params[0]["query"] == "(immigration) -is:retweet is:reply lang:en"
    assert seen_params[0]["max_results"] == 15
    assert len(seen_params) == 2  # second query asks for the remaining 14; then budget < 10 stops


def test_link_detection(fake_http):
    from polibot.sources.mastodon import _has_web_link

    assert _has_web_link('<p>Read <a href="https://news.example/x" rel="nofollow">news.example/x</a></p>')
    assert not _has_web_link('<p><a href="https://a.social/tags/vote" class="mention hashtag">#vote</a> '
                             '<span class="h-card"><a href="https://a.social/@u" class="u-url mention">@u</a></span></p>')
    post = bsky_post(7, reply=True)
    post["record"]["embed"] = {"$type": "app.bsky.embed.external", "external": {"uri": "https://n.example", "title": "Big story"}}
    http = fake_http({"searchPosts": {"posts": [post]}, "getProfiles": {"profiles": []}})
    posts, _ = BlueskySource(http, {"queries_per_category": 1}, {}).collect(plan(), Deadline(60))
    assert posts and all(p.has_link and p.link_title == "Big story" for p in posts)


def test_every_source_setting_is_read_by_a_source(cfg):
    """The live stream's settings were once under a name no source used, so none applied."""
    from polibot.sources import ALL_SOURCES

    assert set(cfg.get("sources")) == {s.name for s in ALL_SOURCES}


def test_every_setting_is_used_by_the_code(cfg):
    from pathlib import Path

    code = "\n".join(p.read_text() for p in (Path(__file__).parent.parent / "polibot").rglob("*.py"))

    def names(node, prefix=""):
        for key, value in node.items():
            yield prefix + key, key
            if isinstance(value, dict):
                yield from names(value, prefix + key + ".")

    unused = [path for path, key in names(cfg.settings) if key not in code]
    assert unused == []
