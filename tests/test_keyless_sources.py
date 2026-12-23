"""Bluesky live stream (Jetstream) and Lemmy collectors, against fake servers."""

import json
from datetime import timedelta

from polibot.config import load_config
from polibot.http import HttpError
from polibot.relevance import TopicFilter
from polibot.sources import BlueskyFirehoseSource, CategoryPlan, CollectionPlan, Deadline, LemmySource
from polibot.text import KeywordMatcher

from .conftest import NOW


def plan(hours=6, trending=None):
    cats = [CategoryPlan("immigration", ["immigration"], [], [], trending or []),
            CategoryPlan("courts-justice", ["court"], [], []),
            CategoryPlan("other", [], [], [])]
    return CollectionPlan(cats, run_slot=0, since=NOW - timedelta(hours=hours), now=NOW, language="en")


def matchers(trending=()):
    return {"immigration": KeywordMatcher(["immigration", "ICE", "border", "deportation", *trending]),
            "courts-justice": KeywordMatcher(["court", "Supreme Court", "judge"]),
            "other": KeywordMatcher([])}


def topic_filter(trending=()):
    m = matchers(trending)
    return TopicFilter(load_config(), m, trending)


# ---------------- Bluesky live stream ----------------
def us(minutes_ago):
    return int((NOW - timedelta(minutes=minutes_ago)).timestamp() * 1_000_000)


def post_event(n, text, minutes_ago, did="did:plc:a", langs=("en",), reply=False, link=False):
    record = {"$type": "app.bsky.feed.post", "text": text,
              "createdAt": (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
              "langs": list(langs)}
    if reply:
        record["reply"] = {"root": {}, "parent": {}}
    if link:
        record["embed"] = {"$type": "app.bsky.embed.external", "external": {"uri": "https://n.example"}}
    return {"did": did, "time_us": us(minutes_ago), "kind": "commit",
            "commit": {"rev": "r", "operation": "create", "collection": "app.bsky.feed.post",
                       "rkey": f"k{n}", "cid": "c", "record": record}}


class FakeSocket:
    def __init__(self, events, fail_after=None):
        self.events = list(events)
        self.fail_after = fail_after
        self.sent = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def recv(self, timeout=None):
        if self.fail_after is not None and self.sent >= self.fail_after:
            raise ConnectionResetError("dropped")
        if not self.events:
            raise TimeoutError
        self.sent += 1
        return json.dumps(self.events.pop(0))


class FakeStream:
    """Serves events with time_us >= cursor, like Jetstream replay."""

    def __init__(self, events, broken_hosts=(), drop_first_connection_after=None):
        self.events = sorted(events, key=lambda e: e["time_us"])
        self.broken = set(broken_hosts)
        self.urls = []
        self.drop = drop_first_connection_after

    def __call__(self, url):
        self.urls.append(url)
        host = url.split("/")[2]
        if host in self.broken:
            raise OSError("connection refused")
        cursor = int(url.split("cursor=")[1])
        fail = self.drop
        self.drop = None
        return FakeSocket([e for e in self.events if e["time_us"] >= cursor], fail_after=fail)


def firehose(stream, http=None, **settings):
    from .conftest import FakeHttp

    http = http or FakeHttp({"getProfiles": {"profiles": [
        {"did": "did:plc:a", "followersCount": 3, "followsCount": 900, "postsCount": 9000,
         "createdAt": (NOW - timedelta(days=5)).isoformat()}]},
        "getPosts": {"posts": []}})
    cfg = {"hosts": ["h1.example", "h2.example"], "slices": 3, "slice_minutes": 2, **settings}
    return BlueskyFirehoseSource(http, cfg, {}, topic_filter=topic_filter(), connect=stream)


def test_topic_filter_needs_a_political_signal():
    f = topic_filter()
    assert f.categories("ICE agents detained two people today") == ["immigration"]          # specific keyword
    assert f.categories("The Supreme Court ruled on it") == ["courts-justice"]
    assert f.categories("More deportations this week") == ["immigration"]                  # plural of keyword
    assert f.categories("The judge sent the border case back") == ["immigration", "courts-justice"]  # two weak hits
    assert f.categories("Trump at the border again") == ["immigration"]                    # weak hit + anchor
    assert f.categories("Meet me at the basketball court") == []                           # one weak hit
    assert f.categories("crossing the border into France for cheese") == []
    assert f.categories("lovely sunset tonight") == []
    # Framing or a tactic counts as a political signal, even with no strong topic word.
    assert f.categories("Don't even bother to vote, both parties are the same") == ["other"]
    assert f.categories("The radical left will never admit what is happening at the border") == ["immigration"]
    with_trend = topic_filter(trending=["border bill"])
    assert with_trend.categories("the border bill is a mess") == ["immigration"]            # trending term


def test_slices_spread_over_the_window():
    src = firehose(FakeStream([]), slices=4, slice_minutes=3)
    windows = src.slices(plan(hours=6))
    assert len(windows) == 4
    assert windows[0][0] == us(6 * 60)
    assert windows[-1][1] == us(1)                      # last slice ends a minute ago
    assert all(b - a == 3 * 60 * 1_000_000 for a, b in windows)
    # A window shorter than the slices asked for gets fewer, shorter slices.
    short = firehose(FakeStream([]), slices=6, slice_minutes=3).slices(plan(hours=0.1))
    assert 1 <= len(short) <= 2


def test_collects_only_topical_english_replies_and_skips_other_events():
    start = 6 * 60  # first slice starts 6 hours ago
    events = [
        {"did": "did:plc:a", "time_us": us(start - 0.5), "kind": "identity", "identity": {}},
        {"did": "did:plc:a", "time_us": us(start - 0.6), "kind": "account", "account": {}},
        post_event(1, "ICE raids continue in Chicago, Democrats object", start - 0.7, reply=True),
        post_event(2, "ICE raids continúan", start - 0.8, langs=("es",)),
        post_event(3, "what a nice day", start - 0.9, reply=True),
        post_event(4, "Trump says deportation flights will double", start - 1.0, link=True),       # a headline
        post_event(6, "Trump says deportation flights will double", start - 1.05, link=True, reply=True),
        {"did": "did:plc:a", "time_us": us(start - 1.1), "kind": "commit",
         "commit": {"operation": "delete", "collection": "app.bsky.feed.post", "rkey": "k1"}},
        post_event(5, "ICE again", start - 5),  # after this slice ends (2 minutes long)
    ]
    stream = FakeStream(events)
    posts, status = firehose(stream, slices=1).collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    texts = sorted(p.text for p in posts)
    assert texts == ["ICE raids continue in Chicago, Democrats object", "Trump says deportation flights will double"]
    assert "3 were replies, 2 of them political" in status.message
    p1 = next(p for p in posts if p.text.startswith("ICE"))
    assert p1.platform == "bluesky" and p1.context == "reply"
    assert p1.id == "at://did:plc:a/app.bsky.feed.post/k1"
    assert p1.url == "https://bsky.app/profile/did:plc:a/post/k1"
    assert p1.account.posts == 9000 and p1.account.followers == 3       # profile looked up
    assert next(p for p in posts if p.text.startswith("Trump")).has_link
    assert "wantedCollections=app.bsky.feed.post" in stream.urls[0]
    assert f"cursor={us(start)}" in stream.urls[0]


def test_reconnects_on_next_host_from_last_position():
    start = 6 * 60
    events = [post_event(i, f"ICE update number {i}", start - 0.1 * (i + 1), reply=True) for i in range(6)]
    stream = FakeStream(events, broken_hosts={"h1.example"}, drop_first_connection_after=None)
    posts, status = firehose(stream, slices=1).collect(plan(), Deadline(60))
    assert len(posts) == 6
    assert status.status == "partial" and "h1.example" in status.errors[0]
    assert stream.urls[1].split("/")[2] == "h2.example"

    dropping = FakeStream(events, drop_first_connection_after=3)
    posts, status = firehose(dropping, slices=1).collect(plan(), Deadline(60))
    assert len(posts) == 6, "after a dropped connection the next host resumes where it stopped"
    second_cursor = int(dropping.urls[1].split("cursor=")[1])
    assert second_cursor == events[2]["time_us"]


def test_post_with_future_created_at_uses_stream_time():
    ev = post_event(1, "ICE raids reported, Congress silent", 6 * 60 - 0.5, reply=True)
    ev["commit"]["record"]["createdAt"] = "2031-01-01T00:00:00Z"
    posts, _ = firehose(FakeStream([ev]), slices=1).collect(plan(), Deadline(60))
    assert posts[0].created_at < NOW


def test_live_replies_take_the_topic_of_the_post_they_answer():
    def reply(n, text, root, parent=None):
        ev = post_event(n, text, 6 * 60 - 0.1 * n)
        ev["commit"]["record"]["reply"] = {"root": {"uri": root}, "parent": {"uri": parent or root}}
        return ev

    politics, cats = "at://did:plc:z/app.bsky.feed.post/root1", "at://did:plc:z/app.bsky.feed.post/root2"
    mine, shy = "at://did:plc:a/app.bsky.feed.post/k0", "at://did:plc:y/app.bsky.feed.post/root3"
    events = [
        reply(1, "Lock him up already", politics),
        reply(2, "So fluffy", cats),
        reply(3, "ICE raids again, and nobody in Congress cares", cats),
        reply(4, "ICE thread, part two", mine),                       # continuing their own post
        reply(5, "Esto es una vergüenza para todos nosotros", politics),
        reply(7, "He should resign", shy),
    ]
    asked = []

    def get_posts(url, kw):
        asked.extend(kw["params"]["uris"])
        return {"posts": [{"uri": politics, "record": {"text": "The Supreme Court ruled for @someone.example today"}},
                          {"uri": cats, "record": {"text": "Cute cat"}},
                          {"uri": shy, "record": {"text": "The Supreme Court is broken"},
                           "author": {"labels": [{"val": "!no-unauthenticated"}]}}]}

    from .conftest import FakeHttp

    http = FakeHttp({"getPosts": get_posts, "getProfiles": {"profiles": []}})
    posts, status = firehose(FakeStream(events), http, slices=1).collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    by_text = {p.text: p for p in posts}
    assert set(by_text) == {"Lock him up already", "ICE raids again, and nobody in Congress cares", "He should resign"}
    # That author asks not to be shown to people who aren't logged in: used, but not quoted.
    assert by_text["He should resign"].categories == ["courts-justice"]
    assert by_text["He should resign"].context == "reply"
    lock = by_text["Lock him up already"]
    assert lock.categories == ["courts-justice"] and lock.thread == politics
    assert lock.context == "Reply to: The Supreme Court ruled for @user today"
    aside = by_text["ICE raids again, and nobody in Congress cares"]        # political on its own
    assert aside.context == "Reply to: Cute cat" and aside.thread_topics == []
    assert sorted(asked) == sorted({politics, cats, shy})

    # With no room to look up every thread, the busiest go first; afterwards the comments
    # that were political by themselves still find out what they answer.
    quiet = "at://did:plc:q/app.bsky.feed.post/root4"
    known = {politics: "The Supreme Court ruled today", quiet: "Deportation flights again"}
    http = FakeHttp({"getProfiles": {"profiles": []}, "getPosts": lambda url, kw: {
        "posts": [{"uri": u, "record": {"text": known[u]}} for u in kw["params"]["uris"]]}})
    events = [reply(1, "Lock him up already", politics), reply(2, "Shameful", politics),
              reply(3, "The Supreme Court won't stop this", quiet), reply(4, "How sad", quiet + "x")]
    posts, _ = firehose(FakeStream(events), http, slices=1, max_thread_lookups=1).collect(plan(), Deadline(60))
    assert {p.text: p.context for p in posts} == {
        "Lock him up already": "Reply to: The Supreme Court ruled today",
        "Shameful": "Reply to: The Supreme Court ruled today",
        "The Supreme Court won't stop this": "Reply to: Deportation flights again"}
    assert next(p for p in posts if p.thread == quiet).categories == ["immigration", "courts-justice"]


# ---------------- Lemmy ----------------
def v4_view(n, content, minutes_ago, title="Border bill debate", bot=False, removed=False):
    when = (NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    return {
        "comment": {"id": n, "content": content, "removed": removed, "deleted": False, "published_at": when,
                    "ap_id": f"https://lemmy.world/comment/{n}"},
        "creator": {"id": 10 + n, "name": f"user{n}", "ap_id": f"https://lemmy.world/u/user{n}",
                    "published_at": (NOW - timedelta(days=3)).isoformat(), "bot_account": bot,
                    "avatar": None, "post_count": 40, "comment_count": 900, "deleted": False},
        "post": {"name": title}, "community": {"name": "politics", "title": "Politics"},
        "creator_banned": False,
    }


def v3_view(n, content, minutes_ago):
    v = v4_view(n, content, minutes_ago)
    v["comment"]["published"] = v["comment"].pop("published_at")
    c = v["creator"]
    c["actor_id"] = c.pop("ap_id")
    c["published"] = c.pop("published_at")
    c.pop("post_count"), c.pop("comment_count")
    return v


def lemmy(http, communities=("politics@lemmy.world", "nope@lemmy.world")):
    return LemmySource(http, {"instances": ["down.example", "lemmy.world"], "communities": list(communities),
                              "pages_per_community": 2, "network_pages": 0}, {}, matchers=matchers())


def test_lemmy_v4(fake_http):
    calls = []

    def comments(url, kw):
        calls.append((url, dict(kw["params"])))
        if "down.example" in url:
            raise HttpError("HTTP 502 from down.example: bad gateway", 502, url)
        if kw["params"]["community_name"] == "nope@lemmy.world":
            raise HttpError('HTTP 404 from lemmy.world: {"error":"couldnt_find_community"}', 404, url)
        if kw["params"].get("page_cursor"):
            return {"items": [v4_view(9, "Old ICE comment", 60 * 30)]}
        return {"items": [v4_view(1, "ICE is out of control. [source](https://n.example/a)", 10),
                          v4_view(2, "Nice weather in Ohio", 12, title="Weekend plans thread"),
                          v4_view(3, "Deportation numbers are fake", 15, bot=True),
                          v4_view(4, "removed ICE thing", 16, removed=True)],
                "next_page": "CURSOR2"}

    http = fake_http({"/api/v4/comment/list": comments})
    posts, status = lemmy(http).collect(plan(), Deadline(60))
    assert status.status == "partial" and "down.example" in status.errors[0]   # first server down, second used
    assert sorted(p.text.split()[0] for p in posts) == ["Deportation", "ICE"]
    ice = next(p for p in posts if p.text.startswith("ICE"))
    assert ice.text == "ICE is out of control. source https://n.example/a" and ice.has_link
    assert ice.url == "https://lemmy.world/comment/1" and ice.categories == ["immigration"]
    assert ice.account.posts == 940 and ice.account.has_avatar is False and ice.context == "Politics: Border bill debate"
    assert next(p for p in posts if p.text.startswith("Deportation")).account.declared_bot is True
    assert "communities not found: nope@lemmy.world" in status.message and "API v4" in status.message
    used = [c for c in calls if "lemmy.world" in c[0] and c[1]["community_name"] == "politics@lemmy.world"]
    assert used[-1][1]["page_cursor"] == "CURSOR2" and used[0][1]["sort"] == "new"


def test_lemmy_v3_fallback(fake_http):
    seen = []

    def v4(url, kw):
        raise HttpError("HTTP 404 from lemmy.world: ", 404, url)   # bare 404: no v4 API here

    def v3(url, kw):
        seen.append(kw["params"])
        if kw["params"]["page"] > 1:
            return {"comments": []}
        return {"comments": [v3_view(1, "ICE raids again", 5)]}

    http = fake_http({"/api/v4/comment/list": v4, "/api/v3/comment/list": v3,
                      "/api/v3/user": {"person_view": {"counts": {"post_count": 2, "comment_count": 5000}}}})
    src = LemmySource(http, {"instances": ["lemmy.world"], "communities": ["politics@lemmy.world"],
                             "network_pages": 0}, {},
                      matchers=matchers())
    posts, status = src.collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    assert len(posts) == 1 and posts[0].account.posts == 5002
    assert seen[0]["sort"] == "New" and seen[0]["type_"] == "All" and seen[0]["page"] == 1
    assert "API v3" in status.message


def test_real_config_filters_everyday_words():
    cfg = load_config()
    f = TopicFilter(cfg, {c.slug: KeywordMatcher(c.keywords) for c in cfg.categories})
    assert f.categories("AI safety rules only persuade when the rule-maker binds itself first. $ETH") == []
    assert f.categories("The Famichiki Christmas Gingerbread House is finished") == []
    assert f.categories("Big Data Support Engineer Lead - Vice President - Irving Texas") == []
    assert f.categories("These tariffs are killing my small business") == ["economy"]
    assert f.categories("Senate Republicans blocked the Medicaid bill") != []
    assert f.categories("Donate to send a progressive fighter to the Texas Senate!") != []


def test_single_trending_words_need_backing():
    cfg = load_config()
    m = {c.slug: KeywordMatcher(c.keywords + (["california"] if c.slug == "courts-justice" else [])) for c in cfg.categories}
    f = TopicFilter(cfg, m, ["california", "epstein files"])
    assert f.categories("AVP, Wealth Relationship Manager - Selma California United States Job") == []
    assert f.categories("California judge blocks the new law") == ["courts-justice"]     # two hits
    assert f.categories("sunday 3:36am, woke at 3:35 like the alarm knew") == []         # "woke" the verb


def test_scam_tactics_do_not_make_a_post_political():
    cfg = load_config()
    f = TopicFilter(cfg, {c.slug: KeywordMatcher(c.keywords) for c in cfg.categories})
    assert f.categories("hello dear fan thanks for your comment, love and support, message me directly") == []
    assert f.categories("FIRST POST! running so hot. stop performing and follow me") == []
    assert f.categories("Don't even bother to vote this time") == ["elections"]
    assert f.categories("Auto-captions fail on speaker labels, a human pass helps. (AI)") == []
