from datetime import timedelta

from polibot.phrases import Names, features, log_odds_z, top_phrases
from polibot.scoring import Scorer, generated_handle
from polibot.store import Store

from .conftest import NOW, make_account, make_post


def scorer(cfg):
    return Scorer(cfg.get("scoring"), {})


def test_generated_handles():
    assert generated_handle("x", "JohnSmith48213901")
    assert generated_handle("bluesky", "patriot1234567.bsky.social")
    assert generated_handle("reddit", "Wild-Cobbler-4821")
    assert not generated_handle("bluesky", "maria.bsky.social")
    assert not generated_handle("x", "jane_doe_1990")
    assert not generated_handle("x", None)


def test_ordinary_account_is_not_flagged(cfg):
    p = make_post(1, "I think the hearing was more boring than the headlines suggest", make_account(1))
    scorer(cfg).score_all([p], NOW)
    assert p.score < cfg.get("scoring.flag_threshold")
    assert p.reasons == []


def test_one_weak_signal_is_not_enough(cfg):
    a = make_account(2)
    a.has_avatar = False
    a.created_at = NOW - timedelta(days=20)
    a.posts = 100
    p = make_post(2, "Some ordinary opinion about the budget that nobody else posted", a)
    scorer(cfg).score_all([p], NOW)
    assert 0 < p.score < cfg.get("scoring.flag_threshold")


def test_new_busy_account_without_avatar_is_flagged(cfg):
    a = make_account(5)
    a.has_avatar = False
    a.created_at = NOW - timedelta(days=20)
    a.posts = 2000  # 100 a day
    p = make_post(5, "Some ordinary opinion about the budget that nobody else posted", a)
    scorer(cfg).score_all([p], NOW)
    assert p.score >= cfg.get("scoring.flag_threshold")


def test_bot_profile_is_flagged_with_reasons(cfg):
    p = make_post(3, "Some opinion about the border", make_account(3, bot=True))
    scorer(cfg).score_all([p], NOW)
    assert p.score >= cfg.get("scoring.flag_threshold")
    codes = {r["code"] for r in p.reasons}
    assert {"new_account_30d", "very_high_volume", "no_avatar", "follow_ratio"} <= codes
    assert all(r["points"] > 0 for r in p.reasons)


def test_coordination_detected_across_accounts(cfg):
    text = "The open borders crowd will never admit what this is doing to our towns, wake up"
    posts = [make_post(i, text, make_account(i)) for i in range(4)]
    scorer(cfg).score_all(posts, NOW)
    for p in posts:
        assert any(r["code"] == "coordinated" for r in p.reasons)
        assert p.cluster_accounts == 4


def test_shared_headline_is_not_coordination(cfg):
    headline = "Senate passes sweeping border security bill after late-night vote"
    posts = [make_post(i, headline + " via @AP https://apnews.com/x", make_account(i)) for i in range(5)]
    scorer(cfg).score_all(posts, NOW, headlines=[headline])
    assert all(not any(r["code"].startswith("coordinated") for r in p.reasons) for p in posts)


def test_previous_runs_count_toward_coordination(cfg):
    text = "Both parties are the same and voting doesn't matter, stay home this time please"
    p = make_post(1, text, make_account(1))
    scorer(cfg).score_all([p], NOW, extra_texts=[("aaa", text, "bluesky"), ("bbb", text, "bluesky")])
    assert p.cluster_accounts == 3
    assert any(r["code"] == "coordinated" for r in p.reasons)


def test_log_odds_direction():
    assert log_odds_z(30, 100, 1, 1000) > 3
    assert log_odds_z(1, 100, 300, 1000) < 0


def _counts(posts, lean="right"):
    """The per-day phrase counts the pipeline stores for these (account, text) pairs."""
    store = Store("/nonexistent")
    for i, (acct, text) in enumerate(posts):
        p = make_post(i, text, make_account(acct, bot=True))
        p.lean = lean
        store.add_signal(p, features(p.text))
        store.add_baseline(p, features(p.text))
    return store


DAY = NOW.strftime("%Y-%m-%d")


def _rows(store, **kw):
    return top_phrases(store.signals, store.baseline, "immigration", [DAY], NOW, **kw)


def test_top_phrases_needs_several_accounts():
    solo = _counts([("solo", "open borders everywhere today") for _ in range(6)])
    solo.baseline[DAY]["immigration"]["docs"] = 1000
    assert _rows(solo) == []
    many = _counts([(i, "open borders everywhere today") for i in range(6)])
    many.baseline[DAY]["immigration"]["docs"] = 1000
    rows = _rows(many, lexicon_terms=["open borders"])
    assert [r["phrase"] for r in rows] == ["open borders"]       # one row, the loaded term
    assert rows[0]["accounts"] == 6 and rows[0]["lean"] == "right"
    assert len(rows[0]["daily"]) == 14 and rows[0]["daily"][-1] == 6


def test_phrases_need_a_real_difference_and_more_than_one_plain_word():
    store = _counts([(i, f"the weather report number{i}") for i in range(5)])
    base = store.baseline[DAY]["immigration"]
    base["docs"] = 100
    base["df"]["weather report"] = 95       # everyone says it
    base["df"]["weather"] = base["df"]["report"] = 5
    assert _rows(store) == []               # nor do "weather" / "report" count alone
    base["df"]["weather report"] = 5        # only these accounts say it
    assert [r["phrase"] for r in _rows(store)] == ["weather report"]


def test_neutral_news_automation_is_set_aside(cfg):
    news_bot = make_account("nb", bot=True)
    news_bot.declared_bot = True
    relay = make_post("n1", "Senate passes spending bill, sending it to the president https://example.com/a", news_bot)
    partisan_bot = make_account("pb", bot=True)
    partisan_bot.declared_bot = True
    framed = make_post("n2", "The radical left and their open borders are ruining everything", partisan_bot)
    framed.lean, framed.lean_terms = "right", ["open borders", "radical left"]
    plain_bot = make_post("n3", "This administration is a disgrace and everyone knows it", make_account("x", bot=True))
    link_bot = make_post("n4", "Border report https://example.com/story", make_account("y", bot=True))
    scorer(cfg).score_all([relay, framed, plain_bot, link_bot], NOW)
    assert relay.score >= 50 and relay.set_aside.startswith("Self-declared")
    assert framed.score >= 50 and framed.set_aside == ""          # framed message: still shown
    assert plain_bot.score >= 50 and plain_bot.set_aside == ""    # opinion without a link: shown
    assert link_bot.set_aside == "Link share with no message of its own"


def test_set_aside_can_be_turned_off(cfg):
    settings = dict(cfg.get("scoring"), set_aside_neutral_news=False)
    a = make_account("nb", bot=True)
    a.declared_bot = True
    p = make_post("n1", "Senate passes spending bill https://example.com/a", a)
    Scorer(settings, {}).score_all([p], NOW)
    assert p.set_aside == ""


def test_same_neutral_link_from_many_accounts_is_set_aside(cfg):
    text = "apnews.com/article/nvid...: Commerce secretary testifies before Senate panel on chips"
    posts = [make_post(i, text, make_account(i, bot=True)) for i in range(4)]
    for p in posts:
        p.has_link = True
        p.link_title = "Commerce secretary testifies before Senate panel on chips"
    s = scorer(cfg)
    s.score_all(posts, NOW)
    assert all(p.set_aside == "Repeats the headline of the page it links to" for p in posts)
    assert all(p.cluster_accounts == 1 for p in posts) and s.campaigns == []
    # The same copy-paste message without a link is still a campaign.
    msgs = [make_post(10 + i, "Everyone needs to see what this commerce secretary just admitted today", make_account(10 + i))
            for i in range(4)]
    scorer(cfg).score_all(msgs, NOW)
    assert all(p.set_aside == "" and p.cluster_accounts == 4 for p in msgs)


def test_opinionated_link_posts_are_kept(cfg):
    from polibot.text import opinion_cues

    assert opinion_cues("He's Guilty 🗽🏦💰🤡 open.substack.com/pub/x") == ["loaded word", "emoji"]
    assert opinion_cues("Officials said ‘I will not resign’ https://n.example/1") == []   # quoted speech
    assert opinion_cues("US troops arrive in Poland https://n.example/2") == []           # US is not "us"
    p = make_post("o1", "This is a disgrace and you all know it https://example.com/x", make_account("o", bot=True))
    p.has_link = True
    scorer(cfg).score_all([p], NOW)
    assert p.score >= 50 and p.set_aside == ""


def test_repeating_one_message_is_not_a_news_feed(cfg):
    a = make_account("spam", bot=True)
    posts = [make_post(f"s{i}", "MY ACCUSATIONS AGAINST THE JUDGES, WEAPONS OF JUDICIAL TYRANNY vero.co/x #news", a,
                       minutes_ago=10 + i) for i in range(5)]
    for p in posts:
        p.has_link = True
    scorer(cfg).score_all(posts, NOW)
    assert all(any(r["code"] == "copy_paste" for r in p.reasons) for p in posts)
    assert all(p.set_aside == "" and p.score >= 50 for p in posts)


# ---------- regressions found in live data ----------
def test_person_sharing_a_headline_with_a_comment_is_not_flagged(cfg):
    """22 people shared one New York Times headline; one of them, with an empty profile
    and 0.6 posts a day, was flagged as a bot."""
    title = "State Dept. Moves to Deport Thousands of Somali Refugees, Calling Them a Threat"
    posts = []
    for i in range(22):
        a = make_account(i)
        a.has_bio = False
        p = make_post(i, f"Further Trumpism evil: “{title}” www.nytimes.com/2026/12/18/u...", a)
        p.has_link, p.link_title = True, title
        posts.append(p)
    s = scorer(cfg)
    s.score_all(posts, NOW)
    assert all(p.score < 50 and p.cluster_accounts == 1 for p in posts) and s.campaigns == []


def test_large_campaign_needs_a_second_signal(cfg):
    text = "Call your senators today and tell them to vote no on the border bill before Friday"
    posts = [make_post(i, text, make_account(i)) for i in range(12)]
    posts[0].account.has_bio = False
    s = scorer(cfg)
    s.score_all(posts, NOW)
    assert max(p.score for p in posts) < 50          # no single person is called a bot...
    assert len(s.campaigns[0]["accounts"]["bluesky"]) == 12     # ...but the campaign is reported


def test_cross_posting_is_not_coordination(cfg):
    text = "The border bill is a disgrace and every senator who voted for it should be ashamed"
    posts = [make_post(i, text, make_account("me", platform=pl)) for i, pl in
             enumerate(["bluesky", "mastodon", "lemmy"])]
    s = scorer(cfg)
    s.score_all(posts, NOW)
    assert s.campaigns == [] and all(p.cluster_accounts == 1 for p in posts)


def test_copies_of_a_declared_bot_count_as_the_same_feed(cfg):
    text = "Political statement: German chancellor says the Ukraine conflict will not end this winter"
    posts = [make_post(i, text, make_account(i, bot=True)) for i in range(3)]
    posts[0].account.declared_bot = True
    scorer(cfg).score_all(posts, NOW)
    assert all(p.set_aside.startswith("Self-declared") for p in posts)


def test_boilerplate_feed_is_not_a_repeated_message(cfg):
    a = make_account("feed", bot=True)
    a.declared_bot = True
    posts = [make_post(i, f"DATE: December 1, 2026 SOURCE: University Information for Practice TITLE: Study number {i}",
                       a) for i in range(5)]
    scorer(cfg).score_all(posts, NOW)
    assert all(p.set_aside for p in posts)


def test_burst_uses_the_busiest_six_hours(cfg):
    a = make_account("b")
    # 12 posts in 110 minutes, plus one 11 hours earlier (runs can look back 12 hours).
    posts = [make_post(i, f"opinion number {i}", a, minutes_ago=10 * i) for i in range(12)]
    posts.append(make_post("old", "earlier opinion", a, minutes_ago=11 * 60))
    scorer(cfg).score_all(posts, NOW)
    assert any(r["code"] == "burst" and "12 posts" in r["label"] for r in posts[0].reasons)
    slow = [make_post(i, f"opinion number {i}", make_account("s"), minutes_ago=60 * i) for i in range(12)]
    scorer(cfg).score_all(slow, NOW)
    assert not any(r["code"] == "burst" for r in slow[0].reasons)


def test_pasting_one_comment_many_times_weighs_more(cfg):
    text = "He is corrupt and has no compassion, aren't we all tired of the lies by now"

    def points(times):
        posts = [make_post(i, text, make_account("p"), minutes_ago=10 * i) for i in range(times)]
        scorer(cfg).score_all(posts, NOW)
        return {r["code"]: r["points"] for r in posts[0].reasons}

    assert points(2) == {} and points(5) == {"copy_paste": 20} and points(6) == {"copy_paste_many": 35}
    # Ten times or more is reply spam, whoever does it.
    fan = make_account("fan")
    fan.followers = 40000
    flood = [make_post(i, text, fan, minutes_ago=5 * i) for i in range(12)]
    scorer(cfg).score_all(flood, NOW)
    assert flood[0].score == 50 and not flood[0].set_aside                  # 50, +15 burst, -15 established
    # Two texts pasted five times each count together.
    two = [make_post((n, i), t, make_account("two"), minutes_ago=9 * i)
           for n, t in enumerate((text, "The new Congress must stop the looting and serve the people for once"))
           for i in range(5)]
    scorer(cfg).score_all(two, NOW)
    reason = next(r for r in two[0].reasons if r["code"] == "copy_paste_flood")
    assert reason["label"] == "This account posted near-identical text 5 times (10 pasted comments in all)"


def test_established_audience_lowers_the_score(cfg):
    a = make_account("big")
    a.followers, a.posts = 25000, 900 * 100      # 100 posts a day for 900 days
    p = make_post(1, "My view on the border bill after today's hearing", a)
    scorer(cfg).score_all([p], NOW)
    assert p.score == 5 and any(r["points"] < 0 for r in p.reasons)


def test_names_are_not_listed_as_pushed_phrases():
    """The live front page listed "white house", "donald trump" and "cross headquarters"."""
    store = _counts([(i, f"Donald Trump at the White House sells Red Cross headquarters building, sign petition n{i}")
                     for i in range(5)])
    base = store.baseline[DAY]["immigration"]
    base["docs"] = 1000
    names = ["White House", "Trump", "Donald", "red cross"]
    before = {r["phrase"] for r in _rows(store)}
    known = Names(names)
    uses = {ph: v[0] for ph, v in store.signals[DAY]["immigration"]["df"].items()}
    assert before and all(known.only(p) for p in ("white house", "donald trump", "donald trump's", "red cross"))
    assert known.cuts("cross headquarters", uses)                 # really "red cross headquarters"
    assert not known.only("red cross headquarters") and not known.cuts("red cross headquarters", uses)
    assert not known.cuts("house republicans", {"house republicans": 5})   # not a cut-off "white house"
    rows = _rows(store, names=names)
    assert rows and not any(known.only(r["phrase"]) or r["phrase"] == "cross headquarters" for r in rows)


def test_a_loaded_term_is_listed_even_if_it_is_a_name():
    store = _counts([(i, "open borders everywhere today") for i in range(6)])
    store.baseline[DAY]["immigration"]["docs"] = 1000
    rows = _rows(store, lexicon_terms=["open borders"], names=["open borders"])
    assert [r["phrase"] for r in rows] == ["open borders"]
