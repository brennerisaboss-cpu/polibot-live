"""Nostr and Hacker News collectors, the wider Mastodon and Lemmy reads, and what the
rest of the pipeline does with them. All against fake servers."""

import json
from datetime import timedelta

from polibot.config import load_config
from polibot.http import HttpError
from polibot.models import Account
from polibot.phrases import features, top_phrases
from polibot.relevance import TopicFilter
from polibot.scoring import Scorer
from polibot.sources import (CategoryPlan, CollectionPlan, Deadline, HackerNewsSource, LemmySource, MastodonSource,
                             NostrSource)
from polibot.sources.nostr import bech32, note_link
from polibot.store import Store
from polibot.text import KeywordMatcher, fingerprint, looks_english, mask_mentions

from .conftest import NOW, make_account, make_post
from .test_keyless_sources import matchers, topic_filter, v3_view, v4_view
from .test_sources import masto_status

T = int(NOW.timestamp())


def plan(hours=6):
    cats = [CategoryPlan("immigration", ["immigration"], ["immigration", "border"], [], []),
            CategoryPlan("courts-justice", ["court"], ["SCOTUS"], [])]
    return CollectionPlan(cats, run_slot=0, since=NOW - timedelta(hours=hours), now=NOW, language="en")


# ---------------- Nostr ----------------
def note(n, text, minutes_ago=30, author="a", kind=1, tags=()):
    return {"id": f"{n:064x}", "pubkey": author * 64, "kind": kind, "created_at": T - minutes_ago * 60,
            "tags": [list(t) for t in tags], "content": text}


class FakeRelay:
    """Answers NIP-01 queries from a list of events, newest first."""

    def __init__(self, relays, broken=(), drop_after=None):
        self.relays, self.broken, self.drop_after = relays, set(broken), drop_after
        self.queries = []

    def __call__(self, url):
        host = url.removeprefix("wss://")
        if host in self.broken:
            raise OSError("connection refused")
        return FakeRelaySocket(self, host)


class FakeRelaySocket:
    def __init__(self, server, host):
        self.server, self.host, self.queue, self.asked = server, host, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, raw):
        msg = json.loads(raw)
        if msg[0] != "REQ":
            return
        self.asked += 1
        if self.server.drop_after is not None and self.asked > self.server.drop_after:
            raise ConnectionResetError("dropped")
        _, sub, q = msg
        self.server.queries.append((self.host, q))
        hits = [e for e in self.server.relays[self.host] if e["kind"] in q["kinds"]
                and e["created_at"] >= q.get("since", 0) and e["created_at"] <= q.get("until", T + 9999)
                and ("authors" not in q or e["pubkey"] in q["authors"])
                and ("#t" not in q or any(t[0] == "t" and t[1] in q["#t"] for t in e["tags"]))
                and ("#e" not in q or any(t[0] == "e" and t[1] in q["#e"] for t in e["tags"]))]
        hits = sorted(hits, key=lambda e: -e["created_at"])[: q.get("limit", 500)]
        self.queue = [["NOTICE", "hello"], *(["EVENT", sub, e] for e in hits), ["EOSE", sub]]

    def recv(self, timeout=None):
        if not self.queue:
            raise TimeoutError
        return json.dumps(self.queue.pop(0))


def nostr(relay, **settings):
    cfg = {"relays": sorted(relay.relays), "slices": 3, "tag_pages": 3, "notes_per_request": 50, "retry_wait_seconds": 0,
           **settings}
    return NostrSource(None, cfg, {}, topic_filter=topic_filter(), connect=relay)


def test_nostr_links_follow_the_standard():
    # The example in NIP-19.
    key = bytes.fromhex("3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d")
    assert bech32("npub", key) == "npub180cvv07tjdrrgpa0j7j7tmnyl2yr6yr7l8j4s3evf6u64th6gkwsyjh6w6"
    assert note_link("ab" * 32, "nos.lol").startswith("https://njump.me/nevent1")


def test_nostr_reads_comments_on_political_notes_and_skips_the_rest():
    profile = note(90, json.dumps({"name": "Bot Bob", "picture": "", "about": "hi", "bot": True}), kind=0)
    old_profile = note(91, json.dumps({"name": "Older", "picture": "https://x/y.png"}), minutes_ago=900, kind=0)
    on = [("e", "f" * 64, "", "root")]
    raid = f"{10:064x}"
    events = [
        note(10, "ICE raids in Ohio", 100, author="d", tags=[("t", "immigration")]),              # starts a thread
        note(1, "ICE raids again https://img.example/a.jpg", tags=on),
        note(2, "The Supreme Court ruled on it, see https://n.example/story", 200, author="b", tags=on),
        note(3, "gm everyone, coffee time", tags=on),
        note(4, "Deportation numbers", tags=[*on, ("proxy", "https://m.example/1", "activitypub")]),   # Mastodon copy
        note(5, "Deportation story from a feed", author="c", tags=[*on, ("proxy", "https://f.example", "rss")]),
        note(6, "ICE picture", tags=[*on, ("content-warning", "nsfw")]),
        note(7, '{"ICE": "Supreme Court"}', tags=on),
        note(8, "ICE too old", 60 * 9, tags=on),
        note(9, "ICE from the future", -60, tags=on),
        note(11, "Shameful, all of it", 90, author="b", tags=[("e", raid, "", "root"), ("p", "d" * 64)]),
        note(12, "More on this", 95, author="d", tags=[("e", raid, "", "root")]),            # their own thread
        note(13, "ICE raids, see also", 95, author="b", tags=[("e", raid, "", "mention")]),  # only mentions it
        profile, old_profile,
    ]
    relay = FakeRelay({"one.example": events, "two.example": events[:2]})
    posts, status = nostr(relay).collect(plan(), Deadline(60))
    by_text = {p.text: p for p in posts}
    assert status.status == "ok", status.errors
    assert len(posts) == 4                                   # the copy on the second relay is the same note
    shame = by_text["Shameful, all of it"]
    assert shame.categories == ["immigration"] and shame.context == "Reply to: ICE raids in Ohio"
    assert shame.thread == raid
    raids = by_text["ICE raids again"]                       # picture address dropped
    assert raids.categories == ["immigration"] and not raids.has_link and raids.context == "reply"
    court = next(p for p in posts if p.text.startswith("The Supreme"))
    assert court.has_link and court.context == "reply" and court.categories == ["courts-justice"]
    assert by_text["Deportation story from a feed"].account.declared_bot is True
    # The newest profile wins; an author without one stays unknown rather than suspicious.
    a = raids.account
    assert (a.handle, a.has_avatar, a.has_bio, a.declared_bot) == ("Bot Bob", False, True, True)
    assert court.account.has_avatar is None and court.account.has_bio is None
    assert a.created_at is None and a.posts_24h == 7         # all this author's notes of the last day
    assert "2 of 2 relays" in status.message
    asked = [q["#t"] for _, q in relay.queries if "#t" in q]
    assert asked[0] == ["border", "immigration", "scotus"]   # hashtags are stored in lower case


def test_nostr_pages_back_through_busy_hashtags():
    events = [note(i, f"ICE story number {i}", i, tags=[("t", "border"), ("e", "f" * 64)]) for i in range(1, 121)]
    posts, _ = nostr(FakeRelay({"one.example": events}), slices=1).collect(plan(), Deadline(60))
    assert len(posts) == 120


def test_nostr_relays_failing():
    events = [note(1, "ICE raids again", tags=[("t", "border"), ("e", "f" * 64)])]
    down = FakeRelay({"one.example": events, "two.example": events}, broken=["two.example"])
    posts, status = nostr(down).collect(plan(), Deadline(60))
    assert len(posts) == 1 and status.status == "ok" and "1 of 2 relays" in status.message
    # A dropped connection keeps what was already read.
    posts, status = nostr(FakeRelay({"one.example": events}, drop_after=1)).collect(plan(), Deadline(60))
    assert len(posts) == 1
    gone = FakeRelay({"one.example": events}, broken=["one.example"])
    posts, status = nostr(gone).collect(plan(), Deadline(60))
    assert posts == [] and status.status == "error" and status.message == "No Nostr relay answered"


def test_posting_rate_counts_when_there_is_no_sign_up_date():
    scorer = Scorer(load_config().get("scoring"))
    def codes(n):
        p = make_post(1, "ICE raids again", Account("nostr", "z", posts_24h=n))
        scorer.score_all([p], NOW)
        return {r["code"]: r["label"] for r in p.reasons}
    assert codes(20) == {} and codes(None) == {}
    assert "high_volume" in codes(100)
    assert codes(300)["very_high_volume"] == "At least 300 posts in the last 24 hours"


def test_nostr_codes_for_people_are_hidden():
    npub = "npub180cvv07tjdrrgpa0j7j7tmnyl2yr6yr7l8j4s3evf6u64th6gkwsyjh6w6"
    link = note_link("ab" * 32, "nos.lol").rsplit("/", 1)[1]
    assert mask_mentions(f"nostr:{npub} is right, @{npub} too") == "@user is right, @user too"
    assert mask_mentions(f"Look: nostr:{link}") == "Look: [quoted post]"
    words = "this is the very same message about the border bill"
    assert fingerprint(f"nostr:{npub} {words}") == fingerprint(words) != ""


# ---------------- Hacker News ----------------
def test_hackernews(fake_http):
    def hit(n, text, title="Some story", minutes_ago=10, author="ann"):
        return {"objectID": str(n), "author": author, "comment_text": text, "story_title": title,
                "created_at_i": T - minutes_ago * 60}

    def search(url, kw):
        until = int(kw["params"]["numericFilters"].split("<=")[1])
        # A full page, then the rest. The pages overlap by one comment, as they do live.
        hits = [hit(1, "<p>ICE is &quot;out&quot; of control <a href='https://n.example/a'>link</a>"),
                *[hit(100 + i, "I like Rust") for i in range(998)],
                hit(2, "Agreed.", "Supreme Court rules on deportation", 60, "old/bob")]
        return {"hits": hits if until == T else [hits[-1], hit(3, "Border bill and ICE", minutes_ago=90, author="gone")]}

    http = fake_http({"search_by_date": search,
                      "/user/ann.json": {"created": T - 86400 * 10, "submitted": list(range(3000)), "about": ""},
                      "/user/old%2Fbob.json": {"created": T - 86400 * 4000, "submitted": [1], "about": "hello"},
                      "/user/gone.json": lambda u, k: None})
    posts, status = HackerNewsSource(http, {}, {}, topic_filter=topic_filter()).collect(plan(), Deadline(60))
    assert status.status == "ok" and [p.id for p in posts] == ["1", "2", "3"]
    ice, agreed, border = posts
    assert ice.text.startswith('ICE is "out" of control') and ice.has_link
    assert ice.url == "https://news.ycombinator.com/item?id=1"
    assert ice.account.posts == 3000 and ice.account.age_days(NOW) == 10 and ice.account.has_bio is False
    assert ice.account.has_avatar is None                    # there are no pictures on Hacker News
    assert set(agreed.categories) == {"immigration", "courts-justice"}       # a comment on a political story
    assert border.account.created_at is None
    assert "Read 1,001 comments; 3 matched" in status.message

    down = fake_http({"search_by_date": HttpError("HTTP 503", 503)})
    posts, status = HackerNewsSource(down, {}, {}, topic_filter=topic_filter()).collect(plan(), Deadline(60))
    assert posts == [] and status.status == "error"


def test_scams_under_political_posts_are_dropped():
    f = topic_filter()
    for scam in ("🎁 Exclusive ETH Giveaway: Check if your wallet qualifies for the latest reward pool. Scan wallet",
                 "🚨 Wallet Snapshot Ready: Verify your on-chain activity to claim your allocation.",
                 "🔥 ETH Reward Alert: see if you are eligible", "Check my profile for more",
                 "💎 Free ETH Drop is LIVE. See if you are eligible for the distribution. Verify here: https://ai.x.cc/?ref=uagfij",
                 "Instant check for active Ethereum wallets. Participate",
                 # Wording no filter knows yet, but the link gives it away.
                 "Something wonderful is waiting for you 💫 https://ai.example.cc/?ref=2vox7y"):
        assert f.reply_categories(scam, ["elections"]) == [], scam
    for empty in ("👍😨🤔🤫", "😂 https://example.com/a.gif", "@someone.example.com 👏"):       # nothing is said
        assert f.reply_categories(empty, ["elections"]) == [], empty
    for fine in ("Read this https://news.example/2026/12/24/story?ref=social", "They want a free crypto market to elect Trump",
                 "Are you eligible for this?", "Traitor! 😡", "#traitor_trump", "They should airdrop food instead", "Crypto is how they launder it", "Lock him up"):
        assert f.reply_categories(fine, ["elections"])[0] == "elections", fine


# ---------------- Mastodon beyond hashtags ----------------
def test_mastodon_opens_the_comment_sections_of_political_posts(fake_http):
    def status_(n, text, minutes_ago=10, **kw):
        return {**masto_status(n, minutes_ago), "content": f"<p>{text}</p>", **kw}

    trending = [status_(1, "ICE raids in Ohio", 60 * 20, replies_count=2),
                status_(2, "Cute cat", replies_count=50),
                status_(3, "Supreme Court news", replies_count=0)]
    sampled = status_(6, "Border bill and ICE", replies_count=1)
    tagged = status_(8, "Deportation flights", replies_count=1)
    more = status_(9, "and another thing", in_reply_to_id="1", in_reply_to_account_id="1")
    more["account"]["id"] = "1"                                            # the thread's author, continuing it
    answers = {
        trending[0]["id"]: [status_(4, "Agreed, shameful", in_reply_to_id="1"), more,
                            status_(5, "old reply", 60 * 9, in_reply_to_id="1")],
        sampled["id"]: [status_(10, "Finally", in_reply_to_id="6")],
        tagged["id"]: [status_(11, "Who pays for it", in_reply_to_id="8")],
    }

    def context(url, kw):
        return {"ancestors": [], "descendants": answers[url.split("/")[-2]]}      # only political posts with replies

    asked = []

    def public(url, kw):
        if "closed.example" in url:
            raise HttpError("HTTP 422", 422, url)
        asked.append(kw["params"]["max_id"])
        return [sampled, status_(7, "lunch", replies_count=9), status_(4, "Agreed, shameful")]

    http = fake_http({"/timelines/tag/": [tagged], "/trends/statuses": trending, "/context": context,
                      "/timelines/public": public})
    src = MastodonSource(http, {"instances": ["open.example", "closed.example"], "public_samples": 3}, {},
                         topic_filter=topic_filter())
    posts, status = src.collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    by_text = {p.text: p for p in posts}
    assert set(by_text) == {"Agreed, shameful", "Finally", "Who pays for it"}
    assert by_text["Agreed, shameful"].categories == ["immigration"]
    assert by_text["Agreed, shameful"].context == "Reply to: ICE raids in Ohio"
    assert "Opened 3 political threads and read 3 comments in them" in status.message
    # Three samples, two hours apart, asked for by the time held in the status id.
    assert [int(i) >> 16 for i in asked] == [(T - h * 3600) * 1000 for h in (0, 2, 4)]


# ---------------- Lemmy, the whole network ----------------
def test_lemmy_shares_pages_between_servers(fake_http):
    asked = []

    def v3(url, kw):
        host, page = url.split("/")[2], kw["params"]["page"]
        assert "community_name" not in kw["params"]
        if host == "down.example":
            raise HttpError("HTTP 502", 502, url)
        asked.append((host, page))
        # 100 minutes of comments per page, so page 4 passes the six hours.
        weather = v3_view(50 + page, "Nice weather", page * 100)
        weather["post"]["name"] = "Weekend plans"
        return {"comments": [v3_view(page, "ICE raids again", page * 100), weather]}

    http = fake_http({"/api/v4/": HttpError("HTTP 404 from x: ", 404), "/api/v3/comment/list": v3,
                      "/api/v3/user": {"person_view": {"counts": {"post_count": 2, "comment_count": 5000}}}})
    src = LemmySource(http, {"instances": ["one.example", "down.example", "two.example"], "network_pages": 20}, {},
                      matchers=matchers(), topic_filter=topic_filter())
    posts, status = src.collect(plan(), Deadline(60))
    assert status.status == "ok", status.errors
    assert sorted(p.id for p in posts) == [f"https://lemmy.world/comment/{n}" for n in (1, 2, 3)]
    assert {p.account.posts for p in posts} == {5002}
    assert "through one.example, two.example" in status.message
    assert max(page for host, page in asked if host == "one.example") == 5      # stops once past the window
    assert ("two.example", 2) in asked and ("two.example", 4) in asked


def test_lemmy_v4_network_follows_the_cursor(fake_http):
    def v4(url, kw):
        assert "community_name" not in kw["params"]
        if kw["params"].get("page_cursor") == "NEXT":
            return {"items": [v4_view(2, "Deportation numbers", 30)]}
        return {"items": [v4_view(1, "ICE raids again", 10)], "next_page": "NEXT"}

    src = LemmySource(fake_http({"/api/v4/comment/list": v4}), {"instances": ["one.example"]}, {},
                      matchers=matchers(), topic_filter=topic_filter())
    posts, status = src.collect(plan(), Deadline(60))
    assert sorted(p.text for p in posts) == ["Deportation numbers", "ICE raids again"]
    assert posts[0].account.posts == 940 and status.status == "ok"


# ---------------- phrases across platforms ----------------
def test_a_platforms_own_vocabulary_is_not_a_bot_phrase(tmp_path):
    """Bot-like accounts are mostly on Nostr here. A phrase everyone on Nostr uses is not
    theirs; one that only they use is."""
    store = Store(tmp_path)
    day = NOW.strftime("%Y-%m-%d")

    def add(n, platform, text, bot=False):
        for i in range(n):
            acct = make_account(f"{platform}{text[:9]}{i}", bot=bot, platform=platform)
            p = make_post(f"{platform}{text[:9]}{i}", text, acct)
            store.add_baseline(p, features(p.text))
            if bot:
                store.add_signal(p, features(p.text))

    add(30, "nostr", "honest money fixes this", bot=True)
    add(30, "nostr", "close the border tomorrow", bot=True)
    add(300, "nostr", "honest money fixes this")
    add(300, "nostr", "quiet evening reading")
    add(6000, "bluesky", "quiet evening reading")
    rows = [r["phrase"] for r in top_phrases(store.signals, store.baseline, "immigration", [day], NOW)]
    assert any("border" in r for r in rows)
    assert not any("honest" in r or "money" in r for r in rows)
    # The per-platform counts survive saving and pruning.
    store.prune(NOW, 14, 120, 30)
    store.save()
    again = Store.load(tmp_path)
    assert again.baseline[day]["immigration"]["by"]["nostr"]["docs"] == 660


# ---------------- what these networks taught the filter ----------------
def real_filter(trending=()):
    cfg = load_config()
    return TopicFilter(cfg, {c.slug: KeywordMatcher(c.keywords) for c in cfg.categories}, trending)


def test_off_topic_posts_seen_on_the_new_networks():
    f = real_filter()
    for text in (
        "Undocumented Hacker News Features My favourite has to be the second chance pool",
        "Moonshot Kimi 3.2 Flash Chinese open models are never as good as the best ones",
        "China — Xiaomi unveils updated projector and new smartphone models",
        "AI could very well become the primary interface we have with technology",
        "I compared 268 AI services with their own documents, all within budget",
        "Bitcoin holds near $45K as traders wait on interest rates and inflation data",
        "The $DOGE rally is not over, says this crypto analyst",
        "DEICE PRESS CAUTION LIGHT DURING ICE TEST QRH COMPLETE",
        "#transgender #tgirl #nsfw maybe online tonight",
        "Most people do not fear the dentist. " + "They fear the bill and the wait. " * 20 + "Show prices. Use the right oil.",
    ):
        assert f.categories(text) == [], text
    for text, topic in (
        ("ICE agents detained two people", "immigration"),
        ("STOP ICE NOW! TRUMP IS SENDING THEM TO OUR SCHOOLS", "immigration"),
        ("RFK JR IS SOLELY RESPONSIBLE FOR THIS CATASTROPHE. HE MUST BE IMPEACHED!", "health"),
        ("China weighs export curbs on rare earths", "foreign-policy"),
        ("China sanctions are a joke", "foreign-policy"),
        ("Congress should ban crypto mining", "government"),
        ("Russia is using bitcoin to get around the rules", "foreign-policy"),
        ("Undocumented immigrants pay taxes too", "immigration"),
        ("AI censorship is getting out of hand", "culture-rights"),
        ("Republicans want an OnlyFans tax", "government"),
    ):
        assert topic in f.categories(text), text


def test_other_languages_are_recognised_without_a_language_tag():
    for text in (
        "中国北京市税务部门发布公告 Ukraine",
        "Києву — У Києві відключили електроенергію через пошкодження #Ukraine",
        "Stablecoins en 2027: del trading a los pagos cotidianos, las monedas que no se ven a la venta",
        "Der Präsident hat in Berlin über die Lage in der Ukraine gesprochen und will mehr",
    ):
        assert not looks_english(text), text
    for text in (
        "𝗛𝗼𝘂𝘁𝗵𝗶 𝗿𝗲𝗯𝗲𝗹𝘀 have attacked another ship in the Red Sea",
        "Marine Le Pen and the National Rally lead in the polls ahead of the vote in France",
        "Resident Maria de la Cruz of El Paso said that ICE took her son",
        "Trump greets Israel's Eisenkot before first face-to-face talks",
        "Trump greets Israel’s Eisenkot, vows no retreat",
        "MAGA MAGA MAGA",
    ):
        assert looks_english(text), text


def test_an_item_carried_only_by_news_relays_is_not_a_copied_message():
    scorer = Scorer(load_config().get("scoring"))
    text = "Paraguay plans a two billion dollar bond sale in the next two months, sources in the government say"

    def posts(link):
        out = []
        for i in range(4):
            acct = make_account(f"r{i}", platform="nostr")
            out.append(make_post(f"r{i}", text, acct))
            # The first two accounts are seen posting other links, which shows they are feeds.
            out += [make_post(f"r{i}-{n}", f"Item {n} of account {i} about ICE", acct) for n in range(3 if i < 2 else 0)]
        for p in out:
            p.has_link = link
        return out

    scorer.score_all(posts(link=True), NOW)
    assert scorer.campaigns == []
    scorer.score_all(posts(link=False), NOW)               # the same words from people, not feeds
    assert [len(c["posts"]) for c in scorer.campaigns] == [4]
