import json
from datetime import timedelta
from types import SimpleNamespace

from polibot.llm import due_categories, summarize_category
from polibot.store import Store, post_record
from polibot.text import KeywordMatcher
from polibot.topics import Headline, discover, parse_feed, trending_terms

from .conftest import NOW, make_account, make_post

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Google News</title>
<item><title>Senate votes on border bill - Reuters</title><link>https://news.google.com/a</link>
<pubDate>Fri, 18 Dec 2026 10:00:00 GMT</pubDate><source url="https://www.reuters.com">Reuters</source></item>
<item><title>Border bill heads to House - Fox News</title><link>https://news.google.com/b</link>
<pubDate>Fri, 18 Dec 2026 09:00:00 GMT</pubDate><source url="https://www.foxnews.com">Fox News</source></item>
<item><title>Old story about tariffs</title><link>https://x/c</link><pubDate>Mon, 01 Dec 2026 09:00:00 GMT</pubDate></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>T</title>
<entry><title>Border bill passes Senate</title><link href="https://example.com/1"/><updated>2026-12-18T08:00:00Z</updated></entry>
</feed>"""


def test_parse_rss_strips_outlet_suffix():
    items = parse_feed(RSS, "Google News")
    assert items[0].title == "Senate votes on border bill"
    assert items[0].outlet == "Reuters"
    assert items[0].published.hour == 10
    assert items[2].outlet == "Google News"


def test_parse_atom():
    items = parse_feed(ATOM, "Example")
    assert items[0].title == "Border bill passes Senate" and items[0].link == "https://example.com/1"


def test_parse_rejects_garbage():
    import pytest

    with pytest.raises(ValueError):
        parse_feed(b"<html><body>not a feed", "x")


def test_trending_requires_two_outlets_and_names():
    heads = [Headline("Senators clash as border bill stalls again", "", "Reuters", NOW),
             Headline("Why the border bill stalled in the Senate", "", "Fox News", NOW),
             Headline("The border bill fight continues this week", "", "NPR", NOW),
             Headline("Greenland purchase talk returns to the agenda", "", "Reuters", NOW),
             Headline("Officials meet on rates as markets hold steady", "", "NPR", NOW),
             Headline("Treasury officials meet again before markets open", "", "Fox News", NOW),
             Headline("Lawmakers grill Warsh over the rate path today", "", "AP", NOW),
             Headline("What Warsh told the committee about inflation", "", "NBC", NOW)]
    terms = [t["term"] for t in trending_terms(heads, KeywordMatcher(["border"]), known={"border", "senate"})]
    assert "border bill" in terms          # three outlets
    assert "warsh" in terms                # a name, two outlets
    assert "greenland" not in terms        # one outlet only
    assert "meet" not in terms and "officials" not in terms and "markets" not in terms   # generic words
    assert "border" not in terms


def test_trending_collapses_one_story_and_skips_broad_names():
    outlets = ["Reuters", "AP", "NPR", "Fox News", "NBC", "CBS"]
    heads = [Headline(f"House overrides Trump's veto of Epstein files bill, report {i}", "", o, NOW)
             for i, o in enumerate(outlets)]
    heads += [Headline("Lawmakers grill Warsh over the rate path today", "", "AP", NOW),
              Headline("What Warsh told the committee about inflation", "", "NBC", NOW)]
    terms = [t["term"] for t in trending_terms(heads, None, known={"house"}, broad={"trump"})]
    assert terms[0] == "epstein files"
    assert "warsh" in terms
    assert not any("veto" in t for t in terms)       # same story, different wording
    assert "trump" not in terms and "trump's" not in terms


def test_discover_with_failing_feed_keeps_previous(cfg, fake_http):
    cfg.feeds = [{"name": "A", "url": "https://a.example/rss"}, {"name": "B", "url": "https://b.example/rss"}]
    http = fake_http({"a.example": RSS, "b.example": ATOM})
    snap = discover(http, cfg, NOW)
    assert all(f["ok"] for f in snap.feed_status)
    assert any(h.title == "Senate votes on border bill" for h in snap.headlines["immigration"])
    assert not any("tariffs" in h.title for hs in snap.headlines.values() for h in hs)  # too old

    broken = fake_http({})
    again = discover(broken, cfg, NOW, previous=snap)
    assert again.headlines == snap.headlines
    assert not any(f["ok"] for f in again.feed_status)


def test_store_roundtrip_and_prune(tmp_path, now):
    s = Store(tmp_path)
    old = make_post("old", "old flagged text", make_account(1, bot=True))
    old.created_at = now - timedelta(days=20)
    new = make_post("new", "new flagged text", make_account(2, bot=True))
    s.upsert_flagged(old, now)
    s.upsert_flagged(new, now)
    s.mark_seen([old.key], now - timedelta(days=3))
    s.mark_seen([new.key], now)
    s.add_baseline(new, {"flagged text", "text"})
    s.count_collected(new)
    s.prune(now, retention_days=14, history_days=120, seen_hours=30)
    s.save()
    t = Store.load(tmp_path)
    assert set(t.flagged) == {new.key}
    assert set(t.seen) == {new.key}
    day = new.created_at.strftime("%Y-%m-%d")
    assert t.baseline[day]["immigration"]["docs"] == 1
    assert t.history["days"][day]["immigration"]["collected"] == 1
    assert t.history["days"][day]["__all__"]["flagged"] == 1
    # Handles are never written to disk.
    raw = (tmp_path / "flagged.jsonl.gz").read_bytes()
    import gzip

    assert b"patriot" not in gzip.decompress(raw)


def test_upsert_keeps_higher_score(tmp_path, now):
    s = Store(tmp_path)
    p = make_post(1, "text", make_account(1, bot=True))
    p.score, p.reasons = 80, [{"code": "coordinated", "label": "x", "points": 80}]
    s.upsert_flagged(p, now)
    p.score, p.reasons = 55, [{"code": "no_avatar", "label": "y", "points": 55}]
    assert s.upsert_flagged(p, now + timedelta(hours=3)) is False
    assert s.flagged[p.key]["score"] == 80
    assert s.flagged[p.key]["collected_at"] == "2026-12-18T12:00:00Z"


def test_due_categories(now):
    flagged = {}
    for i in range(20):
        rec = post_record(make_post(i, f"t{i}", make_account(i, bot=True)), now)
        flagged[rec["key"]] = rec
    settings = {"min_hours_between_summaries": 24, "min_flagged_comments": 15, "max_topics_per_run": 4}
    assert due_categories(flagged, {}, settings, now) == ["immigration"]
    recent = {"immigration": {"generated_at": "2026-12-18T00:00:00Z"}}
    assert due_categories(flagged, recent, settings, now) == []


class FakeMessages:
    def __init__(self, response):
        self.response = response
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def fake_client(content, stop_reason="end_turn"):
    resp = SimpleNamespace(content=content, stop_reason=stop_reason, model="claude-opus-5-5")
    return SimpleNamespace(beta=SimpleNamespace(messages=FakeMessages(resp)))


def test_summarize_category_maps_ids_and_reads_after_fallback(now):
    recs = [post_record(make_post(i, f"Open borders text {i}", make_account(i, bot=True)), now) for i in range(3)]
    payload = {"overview": "Accounts push border fear.",
               "narratives": [{"title": "Invasion", "lean": "right", "summary": "s", "apparent_goal": "inflame",
                               "key_phrases": ["open borders"], "example_ids": ["c0", "c9"]}],
               "comment_leans": [{"id": "c0", "lean": "right"}, {"id": "c1", "lean": "unclear"}]}
    content = [SimpleNamespace(type="text", text="partial from first model"),
               SimpleNamespace(type="fallback"),
               SimpleNamespace(type="thinking", thinking=""),
               SimpleNamespace(type="text", text=json.dumps(payload))]
    client = fake_client(content)
    out = summarize_category(client, {"model": "claude-opus-5-5", "effort": "medium"}, "Immigration", recs, [])
    assert out["overview"] == "Accounts push border fear."
    assert out["narratives"][0]["example_ids"] == [recs[0]["key"]]   # unknown id dropped
    assert out["comment_leans"] == {recs[0]["key"]: "right", recs[1]["key"]: "unclear"}
    kw = client.beta.messages.kwargs
    assert kw["model"] == "claude-opus-5-5"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert "thinking" not in kw and "temperature" not in kw


def test_summarize_category_handles_refusal(now):
    recs = [post_record(make_post(1, "x y z", make_account(1, bot=True)), now)]
    assert summarize_category(fake_client([], stop_reason="refusal"), {}, "X", recs, []) is None
