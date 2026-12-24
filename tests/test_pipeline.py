"""End-to-end runs with fake sources: storage, de-duplication across runs, site files."""

import json
from datetime import timedelta

from polibot.pipeline import build_plan, remember_names, run
from polibot.sources.base import Source
from polibot.topics import Headline, TopicSnapshot

from .conftest import NOW, make_account, make_post

CAMPAIGN = "The open borders crowd will never admit what this is doing to our towns. Wake up people!"


class ListSource(Source):
    name = "listsrc"
    label = "List"

    def __init__(self, posts):
        super().__init__(None, {"enabled": True}, {})
        self.posts = posts

    def _collect(self, plan, deadline, status):
        return [p for p in self.posts if p.created_at >= plan.since]


def snapshot(now):
    return TopicSnapshot(now, {"immigration": [Headline("Border bill passes", "https://example.com/n", "Outlet", now)]},
                         {"immigration": [{"term": "border bill", "outlets": 3, "headlines": 3}]},
                         [{"name": "Feed", "ok": True, "items": 1, "error": ""}])


def batch(now, start):
    humans = [make_post(f"h{start + i}", f"Honest question number {start + i} about the asylum backlog and the courts",
                        make_account(f"h{start + i}"), minutes_ago=20 + i) for i in range(12)]
    bots = [make_post(f"b{start + i}", CAMPAIGN, make_account(f"b{i}", bot=True), minutes_ago=10 + i) for i in range(5)]
    for p in humans + bots:
        p.created_at = now - (NOW - p.created_at)
    return humans + bots


def test_build_plan_puts_trending_terms_in_searches(cfg):
    plan, matchers = build_plan(cfg, snapshot(NOW), NOW)
    imm = next(c for c in plan.categories if c.slug == "immigration")
    assert "border bill" in imm.search_terms[:3]
    assert matchers["immigration"].matches("the new border bill")
    other = next(c for c in plan.categories if c.slug == "other")
    assert other.search_terms == []


def test_two_overlapping_runs(cfg, tmp_path):
    state, out = tmp_path / "state", tmp_path / "out"
    first = batch(NOW, 0)
    e1 = run(cfg, state, out, env={}, now=NOW, sources=[ListSource(first)], snapshot=snapshot(NOW))
    assert e1["collected"] == 17 and e1["new"] == 17
    assert e1["flagged"] == 5 and e1["flagged_new"] == 5

    # Three hours later the same posts come back (overlapping window) plus new ones.
    later = NOW + timedelta(hours=3)
    second = first + batch(later, 100)
    e2 = run(cfg, state, out, env={}, now=later, sources=[ListSource(second)], snapshot=snapshot(later))
    assert e2["new"] == 17, "posts seen in the first run must not be counted again"
    assert e2["flagged_new"] == 5

    idx = json.loads((out / "index.json").read_text())
    assert idx["demo"] is False
    assert idx["totals"]["flagged_7d"] == 10
    assert idx["totals"]["collected_2d"] == 34
    assert len(idx["runs"]) == 2
    imm = next(c for c in idx["categories"] if c["slug"] == "immigration")
    assert imm["stats"]["flagged_2d"] == 10
    assert imm["top_phrases"] and imm["top_phrases"][0]["phrase"] == "open borders"

    detail = json.loads((out / "categories" / "immigration.json").read_text())
    assert detail["campaigns"][0]["accounts"] == 5 and detail["campaigns"][0]["posts"] == 10
    assert idx["campaigns"][0]["text"].startswith("The open borders crowd")
    # The same 5 bot accounts posted the same message in both runs: one row each, marked x2.
    assert len(detail["comments"]) == 5 and all(c["repeats"] == 2 for c in detail["comments"])
    c = detail["comments"][0]
    assert c["lean"] == "right" and c["url"].startswith("https://")
    dumped = json.dumps(detail)
    assert "patriot" not in dumped and "person" not in dumped   # usernames never leave memory
    assert '"handle"' not in dumped
    assert detail["headlines"][0]["title"] == "Border bill passes"
    for slug in [cat.slug for cat in cfg.categories]:
        assert (out / "categories" / f"{slug}.json").exists()
    assert json.loads((out / "phrases.json").read_text())["phrases"]


def test_run_survives_a_crashing_source(cfg, tmp_path):
    class Boom(ListSource):
        name = "boom"

        def _collect(self, plan, deadline, status):
            raise RuntimeError("unexpected API change")

    entry = run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW,
                sources=[Boom([]), ListSource(batch(NOW, 0))], snapshot=snapshot(NOW))
    assert entry["collected"] == 17
    idx = json.loads((tmp_path / "o" / "index.json").read_text())
    boom = next(s for s in idx["sources"] if s["platform"] == "boom")
    assert boom["status"] == "error" and "unexpected API change" in boom["message"]


def test_sources_run_side_by_side(cfg, tmp_path):
    import threading

    meet = threading.Barrier(2, timeout=5)      # breaks unless both sources run at once

    class Meets(ListSource):
        def _collect(self, plan, deadline, status):
            meet.wait()
            return super()._collect(plan, deadline, status)

    a, b = Meets(batch(NOW, 0)), Meets(batch(NOW, 100))
    a.name, b.name = "first", "second"
    entry = run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW, sources=[a, b], snapshot=snapshot(NOW))
    assert entry["collected"] == 34 and list(entry["sources"]) == ["first", "second"]


def test_trending_name_alone_is_not_political(cfg):
    """Political outlets also cover film stars: a Clint Eastwood quiz reached the live site."""
    from polibot.relevance import TopicFilter
    from polibot.text import KeywordMatcher

    words = {c.slug: c.keywords + (["clint eastwood", "eastwood"] if c.slug == "other" else []) for c in cfg.categories}
    f = TopicFilter(cfg, {k: KeywordMatcher(v) for k, v in words.items()}, ["clint eastwood", "eastwood"])
    assert f.categories("Post your favourite Clint Eastwood role, no spaghetti westerns allowed.") == []
    assert f.categories("Clint Eastwood says most politicians have never done an honest day of work") == ["other"]


def test_bot_like_copied_messages_come_first(cfg, tmp_path):
    people = [make_post(f"h{i}", "Please sign the petition asking Congress to protect the national parks this winter",
                        make_account(f"h{i}")) for i in range(5)]
    bots = [make_post(f"b{i}", CAMPAIGN, make_account(f"b{i}", bot=True)) for i in range(3)]
    run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW, sources=[ListSource(people + bots)], snapshot=snapshot(NOW))
    camps = json.loads((tmp_path / "o" / "index.json").read_text())["campaigns"]
    assert [(c["accounts"], c["suspicious"]) for c in camps] == [(3, 3), (5, 0)]


def test_ai_adverts_are_not_political(cfg):
    from polibot.relevance import TopicFilter
    from polibot.text import KeywordMatcher

    f = TopicFilter(cfg, {c.slug: KeywordMatcher(c.keywords) for c in cfg.categories})
    for ad in ("Learn about AI tools for making images for your business and social media in this article. #AI",
               "Artificial intelligence changed a lot recently. Ten new charts show all the major shifts.",):
        assert f.categories(ad) == []
    for post in ("We need AI regulation before these companies wreck everything we have built",
                 "Congress keeps letting AI companies write the rules for all of us",
                 "AI is driving unemployment up and nobody in charge of this country seems to care"):
        assert "tech-media" in f.categories(post), post


def test_news_names_are_remembered_after_they_leave_the_headlines():
    old = {"red cross": (NOW - timedelta(days=3)).strftime("%Y-%m-%d"), "stale": "2020-01-01"}
    assert set(remember_names(old, snapshot(NOW), NOW)) == {"red cross", "border bill"}


def test_llm_skipped_without_key(cfg, tmp_path):
    entry = run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW, sources=[ListSource(batch(NOW, 0))],
                snapshot=snapshot(NOW))
    assert entry["llm"] == ["AI summaries skipped: no ANTHROPIC_API_KEY secret"]


def test_demo_build(cfg, tmp_path):
    from polibot.demo import build_demo

    build_demo(cfg, tmp_path / "s", tmp_path / "o", days=2)
    idx = json.loads((tmp_path / "o" / "index.json").read_text())
    assert idx["demo"] is True and idx["totals"]["flagged_7d"] > 0


def test_health_command(tmp_path):
    from polibot.__main__ import main

    state = tmp_path / "s"
    state.mkdir()
    (state / "history.json").write_text(json.dumps({"days": {}, "runs": [{"collected": 0}] * 3}))
    assert main(["health", "--state", str(state)]) == 1
    (state / "history.json").write_text(json.dumps({"days": {}, "runs": [{"collected": 0}, {"collected": 5}]}))
    assert main(["health", "--state", str(state)]) == 0


def test_lookback_reaches_back_to_previous_run(cfg):
    from polibot.pipeline import lookback_hours

    assert lookback_hours(cfg, NOW, None) == 6                                  # first run
    assert lookback_hours(cfg, NOW, NOW - timedelta(hours=3)) == 6              # on schedule
    assert lookback_hours(cfg, NOW, NOW - timedelta(hours=7)) == 7.5            # GitHub ran late
    assert lookback_hours(cfg, NOW, NOW - timedelta(days=2)) == 12              # capped


def _stored(tmp_path, *posts, rules="old"):
    from polibot.store import Store

    store = Store(tmp_path / "s")
    for p in posts:
        store.upsert_flagged(p, NOW)
    store.history["rules"] = rules
    store.save()
    return tmp_path / "s"


def _later(cfg, tmp_path, posts=(), hours=1, snap=None):
    at = NOW + timedelta(hours=hours)
    return run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=at, sources=[ListSource(list(posts))],
               snapshot=snap or snapshot(at))


def _flagged_bot_post(key, text, **facts):
    p = make_post(key, text, make_account(key, bot=True))
    p.score, p.facts = 75, facts
    p.reasons = [{"code": "new_account_30d", "label": "", "points": 20},
                 {"code": "very_high_volume", "label": "", "points": 30},
                 {"code": "tactic:spam_promo", "label": "", "points": 5}]
    return p


def test_rule_change_rechecks_stored_posts_once(cfg, tmp_path):
    from polibot.store import Store

    spam = _flagged_bot_post("spam", "I Sacrificed Everything to Save His Life | DramaBox https://film.example/x")
    keep = _flagged_bot_post("keep", CAMPAIGN)
    state = _stored(tmp_path, spam, keep)
    assert _later(cfg, tmp_path)["removed_by_recheck"] == 1
    left = Store.load(state).flagged
    assert list(left) == [keep.key] and left[keep.key]["lean"] == "right"
    # Points for a tactic the text no longer matches are gone; the one it does match counts.
    assert [r["code"] for r in left[keep.key]["reasons"]] == ["new_account_30d", "very_high_volume", "tactic:conspiracy"]
    assert left[keep.key]["score"] == 55
    assert _later(cfg, tmp_path, hours=2)["removed_by_recheck"] == 0


def test_recheck_judges_replies_by_their_thread_and_their_own_words(cfg, tmp_path):
    from polibot.store import Store

    def reply(key, text, about, topics):
        p = _flagged_bot_post(key, text)
        p.reply_to(about, topics)
        p.categories = topics or ["elections"]
        return p

    emoji = reply("emoji", "👍😨🤔🤫", "The Supreme Court ruled today", ["courts-justice"])
    old_emoji = reply("old", "👍😨", "The Supreme Court ruled today", [])       # saved without its thread's topics
    hidden = reply("hidden", "He should resign today", "", ["other"])             # may not be quoted
    quoted = reply("quoted", "Lock him up", "The Supreme Court ruled today", ["courts-justice"])
    state = _stored(tmp_path, emoji, old_emoji, hidden, quoted)
    assert _later(cfg, tmp_path)["removed_by_recheck"] == 2
    left = Store.load(state).flagged
    assert {k: left[k]["categories"] for k in left} == {hidden.key: ["other"], quoted.key: ["courts-justice"]}


def test_recheck_removes_a_copied_advert_and_its_phrases(cfg, tmp_path):
    from polibot.phrases import features
    from polibot.store import Store

    advert = "💎 Free ETH Drop is LIVE. See if you are eligible for the distribution: https://ai.x.cc/?ref=uagfij"
    store = Store(tmp_path / "s")
    for text, topic in ((advert, "elections"), (CAMPAIGN, "other")):
        posts = [make_post((topic, i), text, make_account((topic, i), bot=True)) for i in range(4)]
        for p in posts:
            p.categories = [topic]
            store.add_signal(p, features(p.text))
        camp = store.add_campaign({"posts": posts, "prints": [topic], "accounts": {"bluesky": {p.account.ref for p in posts}},
                                   "suspicious": set(), "automated": set()}, NOW)
        camp["from_news"] = topic == "elections"           # it was read under a political post
    store.phrase_log = {"eth drop": {"last_seen": NOW.isoformat()}}
    store.history["rules"] = "old"
    store.history["counts"] = "comments"
    store.save()
    counted = Store.load(tmp_path / "s").signals
    assert any("eth drop" in e["df"] and "eth drop" in e["by"]["bluesky"]["df"] for d in counted.values() for e in d.values())
    assert _later(cfg, tmp_path)["removed_by_recheck"] == 1
    left = Store.load(tmp_path / "s")
    assert [c["text"] for c in left.campaigns.values()] == [CAMPAIGN]
    entries = [e for d in left.signals.values() for e in d.values()]
    assert entries and not any("eth drop" in e["df"] or "eth drop" in e["by"]["bluesky"]["df"] for e in entries)
    assert any(set(features(CAMPAIGN)) & set(e["df"]) for e in entries) and left.phrase_log.keys().isdisjoint({"eth drop"})


def test_posts_stay_when_their_story_leaves_the_news(cfg, tmp_path):
    """A post kept because "harbor treaty" was trending must not vanish when it isn't."""
    from polibot.store import Store

    snap = snapshot(NOW)
    snap.trending["foreign-policy"] = [{"term": "harbor treaty", "outlets": 3, "headlines": 3}]
    post = make_post("n", "Nobody asked for this harbor treaty and nobody needs it", make_account("n", bot=True))
    run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW, sources=[ListSource([post])], snapshot=snap)
    assert post.key in Store.load(tmp_path / "s").flagged
    cfg.settings["scoring"]["weights"]["hashtag_stuffing"] = 4      # force a re-check
    assert _later(cfg, tmp_path)["removed_by_recheck"] == 0
    assert Store.load(tmp_path / "s").flagged[post.key]["categories"] == ["foreign-policy"]


def test_campaign_spread_over_several_runs_is_found(cfg, tmp_path):
    text = "Every senator who backed the border bill should resign before the new year begins"
    for i in range(3):
        at = NOW + timedelta(hours=6 * i)
        p = make_post(f"c{i}", text, make_account(f"c{i}"))
        p.created_at = at - timedelta(minutes=5)
        entry = run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=at, sources=[ListSource([p])], snapshot=snapshot(at))
    assert entry["campaigns"] == 1 and entry["flagged"] == 0
    idx = json.loads((tmp_path / "o" / "index.json").read_text())
    assert idx["campaigns"][0]["accounts"] == 3 and idx["totals"]["campaigns_7d"] == 1


def test_campaign_numbers_add_up(cfg, tmp_path):
    posts = [make_post(f"{pl}{i}", CAMPAIGN, make_account(f"{pl}{i}", bot=True, platform=pl))
             for pl in ("bluesky", "mastodon") for i in range(3)]
    run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW, sources=[ListSource(posts)], snapshot=snapshot(NOW))
    camp = json.loads((tmp_path / "o" / "index.json").read_text())["campaigns"][0]
    assert camp["accounts"] == 6 and camp["suspicious"] == 6 and camp["platforms"] == {"bluesky": 3, "mastodon": 3}


def test_nothing_identifying_is_stored(cfg, tmp_path):
    import gzip

    p = make_post("https://a.social/users/janedoe/statuses/1", "@janedoe the border bill hearing was long",
                  make_account("https://a.social/@janedoe", platform="mastodon"))
    b = make_post("bot", "@janedoe wake up, the border bill is a scam and everyone knows it",
                  make_account("bot", bot=True))
    run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW, sources=[ListSource([p, b])], snapshot=snapshot(NOW))
    for f in (tmp_path / "s").rglob("*.*"):
        raw = gzip.decompress(f.read_bytes()) if f.suffix == ".gz" else f.read_bytes()
        assert b"janedoe" not in raw, f.name


def test_only_comments_count(cfg, tmp_path):
    headline = make_post("head", "Senate passes border bill after overnight session", make_account("head", bot=True))
    headline.context = "post"
    angry = make_post("angry", "Vote them all out, every last one of them, wake up", make_account("angry", bot=True))
    angry.reply_to("Congress votes on the border bill tonight @jane", ["immigration"])
    chat = make_post("chat", "Lovely photo", make_account("chat"))
    chat.reply_to("My garden", [])
    entry = run(cfg, tmp_path / "s", tmp_path / "o", env={}, now=NOW, sources=[ListSource([headline, angry, chat])],
                snapshot=snapshot(NOW))
    assert (entry["collected"], entry["standalone_dropped"], entry["off_topic_dropped"]) == (1, 1, 1)
    idx = json.loads((tmp_path / "o" / "index.json").read_text())
    assert [c["text"] for c in idx["comments"]] == [angry.text]
    assert idx["comments"][0]["context"] == "Reply to: Congress votes on the border bill tonight @user"
    assert idx["comments"][0]["categories"] == ["immigration"]
    # A later rule change must not drop it for lacking a topic word of its own.
    cfg.settings["scoring"]["weights"]["hashtag_stuffing"] = 4
    assert _later(cfg, tmp_path)["removed_by_recheck"] == 0


def test_counts_from_before_the_change_to_comments_start_again(cfg, tmp_path):
    from polibot.store import Store

    old, reply = _flagged_bot_post("old", CAMPAIGN), _flagged_bot_post("reply", CAMPAIGN)
    old.context, reply.context = "post", "reply"
    state = _stored(tmp_path, old, reply)
    store = Store.load(state)
    store.history["days"] = {"2026-12-18": {"__all__": {"collected": 5000, "flagged": 2}}}
    store.history["runs"] = [{"at": "2026-12-18T10:00:00Z", "collected": 5000}]
    store.campaigns = {"x": {"text": "a headline"}}
    store.save()
    entry = _later(cfg, tmp_path, posts=batch(NOW, 0))
    after = Store.load(state)
    assert entry["removed_by_recheck"] == 1 and old.key not in after.flagged and reply.key in after.flagged
    assert "x" not in after.campaigns and len(after.history["runs"]) == 2
    assert after.history["days"]["2026-12-18"]["__all__"]["collected"] == 17
    assert _later(cfg, tmp_path, hours=2)["removed_by_recheck"] == 0


def test_old_state_is_upgraded(tmp_path):
    from polibot.models import post_key
    from polibot.store import Store

    s = Store(tmp_path)
    s.seen = {"mastodon:https://a.social/users/jane/statuses/1": "2026-12-18T11:00:00Z"}
    s.phrase_log = {"x|winter": {"phrase": "winter", "last_seen": "2026-12-18T11:00:00Z"}}
    s.save()
    t = Store.load(tmp_path)
    assert list(t.seen) == [post_key("mastodon", "https://a.social/users/jane/statuses/1")] and t.phrase_log == {}
