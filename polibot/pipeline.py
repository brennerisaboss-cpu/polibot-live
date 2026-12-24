"""One full update: news → plan → collect → analyse → store → website data."""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Sequence

from .config import Config
from .http import Http
from .lean import LeanTagger
from .llm import run_summaries
from .models import Post, iso, parse_time, utcnow
from .phrases import features
from .relevance import TopicFilter
from .report import build as build_report, compute_phrases
from .scoring import Scorer, total
from .sources import (ALL_SOURCES, BlueskyFirehoseSource, BlueskySource, CategoryPlan, CollectionPlan, Deadline,
                      HackerNewsSource, LemmySource, MastodonSource, NostrSource, RedditSource, Source)
from .store import Store
from .text import URL_RE, KeywordMatcher, fingerprint
from .topics import TopicSnapshot, discover

log = logging.getLogger(__name__)

RUN_INTERVAL_HOURS = 3  # matches the workflow schedule; only used to rotate queries


def run_slot(now: datetime) -> int:
    return int(now.timestamp() // (RUN_INTERVAL_HOURS * 3600))


def lookback_hours(cfg: Config, now: datetime, last_run_at: datetime | None) -> float:
    """How far back to collect: at least run.lookback_hours, and far enough to reach the
    previous run (GitHub often starts scheduled runs hours late), capped at
    run.max_lookback_hours."""
    base = float(cfg.get("run.lookback_hours", 6))
    cap = float(cfg.get("run.max_lookback_hours", 12))
    if last_run_at is None:
        return base
    since_last = (now - last_run_at).total_seconds() / 3600 + 0.5  # half an hour of overlap
    return max(base, min(since_last, cap))


def build_plan(
    cfg: Config, snapshot: TopicSnapshot, now: datetime, last_run_at: datetime | None = None
) -> tuple[CollectionPlan, dict[str, KeywordMatcher]]:
    slot = run_slot(now)
    n_trend = int(cfg.get("news.trending_terms_per_category", 2))
    since = now - timedelta(hours=lookback_hours(cfg, now, last_run_at))
    plans: list[CategoryPlan] = []
    matchers: dict[str, KeywordMatcher] = {}
    for cat in cfg.categories:
        trending = [t["term"] for t in snapshot.trending.get(cat.slug, [])]
        base = cat.search_terms
        rotated = (base[slot % len(base):] + base[: slot % len(base)]) if base else []
        terms: list[str] = []
        # Order: one standing search term, then what's trending, then the rest.
        for t in rotated[:1] + trending[:n_trend] + rotated[1:]:
            if t.lower() not in {x.lower() for x in terms}:
                terms.append(t)
        if cat.slug == "other":
            terms = trending[: max(n_trend + 1, 3)]
        plans.append(CategoryPlan(cat.slug, terms, cat.hashtags, cat.subreddits, trending[:n_trend]))
        matchers[cat.slug] = KeywordMatcher(cat.keywords + trending[:n_trend])
    plan = CollectionPlan(plans, slot, since, now, str(cfg.get("run.language", "en") or ""))
    return plan, matchers


def topic_filter_for(cfg: Config, plan: CollectionPlan, matchers: dict[str, KeywordMatcher]) -> TopicFilter:
    return TopicFilter(cfg, matchers, [t for c in plan.categories for t in c.trending])


def default_sources(
    cfg: Config, http: Http, env: dict[str, str], matchers: dict[str, KeywordMatcher],
    topic_filter: TopicFilter | None = None,
) -> list[Source]:
    out: list[Source] = []
    for cls in ALL_SOURCES:
        settings = cfg.get(f"sources.{cls.name}", {}) or {}
        if cls is RedditSource:
            out.append(cls(http, settings, env, matchers=matchers))
        elif cls is LemmySource:
            out.append(cls(http, settings, env, matchers=matchers, topic_filter=topic_filter))
        elif cls in (BlueskySource, BlueskyFirehoseSource, HackerNewsSource, MastodonSource, NostrSource):
            out.append(cls(http, settings, env, topic_filter=topic_filter))
        else:
            out.append(cls(http, settings, env))
    return out


def _context_text(context: str) -> str:
    return context if context not in ("post", "reply", "Demo data") else ""


def remember_names(known: dict[str, str], snapshot: TopicSnapshot, now: datetime, days: int = 14) -> dict[str, str]:
    """Trending news terms with the day each was last seen. Phrases cover past days, so a
    name has to be recognised after it leaves the headlines."""
    cut = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")
    fresh = {t["term"].lower(): today for terms in snapshot.trending.values() for t in terms}
    return {**{t: d for t, d in known.items() if d >= cut}, **fresh}


def recheck_stored(store: Store, cfg: Config, tagger: LeanTagger, scorer: Scorer, threshold: int) -> int:
    """Applies the current rules to flagged posts and campaigns saved by earlier runs, so a
    rule change also cleans up what is already on the site. Runs once per rule change.
    Returns how many were removed."""
    # Without trending terms: those change daily and say nothing about the rules.
    static = TopicFilter(cfg, {c.slug: KeywordMatcher(c.keywords) for c in cfg.categories})
    weights = scorer.w
    removed = 0
    feeds = {fingerprint(r.get("text", "")) for r in store.flagged.values()
             if (r.get("account") or {}).get("declared_bot")} - {""}
    for key in list(store.flagged):
        rec = store.flagged[key]
        text = rec.get("text", "")
        if rec.get("thread_topics"):
            cats = static.reply_categories(text, rec["thread_topics"])
        elif not static.readable(text):
            cats = []
        else:
            cats = static.categories(f"{_context_text(rec.get('context', ''))} {text}".strip())
            # A post collected because of that day's news keeps its topics.
            if not cats and rec.get("from_news") and (rec["categories"] != ["other"] or static.anchor.matches(text)):
                cats = rec["categories"]
        rec["lean"], rec["lean_terms"] = tagger.lean(text)
        rec["tactics"] = tagger.tactics(text)
        facts = rec.setdefault("facts", _facts_from_old_record(rec, scorer.coord_min))
        facts["automated"] = facts.get("automated", False) or fingerprint(text) in feeds
        kept = [r for r in rec.get("reasons", []) if not r["code"].startswith("tactic:")]
        if facts.get("headline"):
            kept = [r for r in kept if not r["code"].startswith("coordinated")]
            rec["cluster_accounts"] = 1
        for r in kept:
            r["points"] = weights.get(r["code"], r["points"])
        rec["reasons"] = kept + scorer.tactic_reasons(rec["tactics"])
        rec["score"] = total(rec["reasons"])
        aside = scorer.set_aside_reason(lean=rec["lean"], lean_terms=rec["lean_terms"], tactics=rec["tactics"],
                                        text=text, **facts)
        rec["lean"], rec["lean_terms"] = tagger.label(text)
        if not cats or aside or rec["score"] < threshold:
            del store.flagged[key]
            removed += 1
        else:
            rec["categories"] = cats
    for cid in list(store.campaigns):
        camp = store.campaigns[cid]
        cats = static.categories(camp["text"])
        if static.is_advert(camp["text"]):
            store.forget_phrases(features(camp["text"], int(cfg.get("phrases.max_ngram", 3))))
            del store.campaigns[cid]
            removed += 1
        elif cats or (camp.get("from_news") and (camp["categories"] != ["other"] or static.anchor.matches(camp["text"]))):
            camp["categories"] = cats or camp["categories"]
            camp["lean"], camp["lean_terms"] = tagger.label(camp["text"])
            camp["tactics"] = tagger.tactics(camp["text"])
        else:
            del store.campaigns[cid]
            removed += 1
    return removed


def _facts_from_old_record(rec: dict[str, Any], coord_min: int) -> dict[str, Any]:
    """Best reconstruction of a record saved before `facts` existed. Several accounts
    posting the same link is taken as a shared headline, which is what it almost always is."""
    link = bool(rec.get("has_link")) or bool(URL_RE.search(rec.get("text", "")))
    codes = {r["code"] for r in rec.get("reasons", [])}
    several = int(rec.get("cluster_accounts", 1)) >= coord_min
    return {
        "link": link, "headline": link and several, "feed": False,
        "automated": bool((rec.get("account") or {}).get("declared_bot")),
        "repeats": 3 if "copy_paste" in codes else 1, "coordinated": several and not link,
    }


def categorize(posts: list[Post], topic_filter: TopicFilter) -> list[Post]:
    """Keeps only clearly political comments and sets their topics from what they say and
    what they reply to (the post, story or video). Returns the kept ones."""
    kept = []
    for p in posts:
        if p.thread_topics:
            cats = topic_filter.reply_categories(p.text, p.thread_topics)
        else:
            cats = topic_filter.categories(f"{_context_text(p.context)} {p.text}".strip())
        if cats:
            p.categories = cats
            kept.append(p)
    return kept


def run(
    cfg: Config,
    state_dir: str | os.PathLike,
    out_dir: str | os.PathLike,
    *,
    env: dict[str, str] | None = None,
    now: datetime | None = None,
    sources: Sequence[Source] | None = None,
    http: Http | None = None,
    snapshot: TopicSnapshot | None = None,
    demo: bool = False,
) -> dict[str, Any]:
    started = time.monotonic()
    now = now or utcnow()
    env = dict(os.environ) if env is None else env
    http = http or Http()
    store = Store.load(state_dir)

    # 1. What is in the news right now?
    if snapshot is None:
        previous = TopicSnapshot.from_dict(store.topics) if store.topics else None
        snapshot = discover(http, cfg, now, previous)
    names = remember_names(store.topics.get("names") or {}, snapshot, now)
    store.topics = {**snapshot.to_dict(), "names": names}
    headline_titles = snapshot.all_titles or [h.title for hs in snapshot.headlines.values() for h in hs]

    # 2. Collect.
    runs = store.history.get("runs") or []
    last_run_at = parse_time(runs[-1].get("at")) if runs else None
    plan, matchers = build_plan(cfg, snapshot, now, last_run_at)
    topic_filter = topic_filter_for(cfg, plan, matchers)
    if sources is None:
        sources = default_sources(cfg, http, env, matchers, topic_filter)
    budget = float(cfg.get("run.source_time_budget_seconds", 600))
    merged: dict[str, Post] = {}
    statuses: list[dict[str, Any]] = []
    # Each source mostly waits on its own servers, so they run side by side. Results are
    # taken in the listed order, which keeps runs repeatable.
    with ThreadPoolExecutor(max_workers=max(len(sources), 1)) as pool:
        results = list(pool.map(lambda src: src.collect(plan, Deadline(budget)), sources))
    for src, (posts, status) in zip(sources, results):
        statuses.append({**status.to_dict(), "label": getattr(src, "label", src.name)})
        log.info("%s: %s, %d posts, %d requests %s", src.name, status.status, len(posts), status.requests,
                 status.message)
        for p in posts:
            existing = merged.get(p.key)
            if existing:
                existing.categories = list(dict.fromkeys(existing.categories + p.categories))
            else:
                merged[p.key] = p
    # Only what people write under something else counts. Standalone posts are where the
    # news feeds and headlines are; the collectors read them to find political threads.
    comments = [p for p in merged.values() if p.is_comment]
    collected = len(comments)

    # 3. Analyse: keep only clearly political comments, then label and score them.
    posts = categorize(comments, topic_filter)
    tagger = LeanTagger(cfg.lexicon)
    for p in posts:
        p.lean, p.lean_terms = tagger.lean(p.text)
        p.tactics = tagger.tactics(p.text)
    keys = {p.key for p in posts}
    scoring = cfg.get("scoring", {}) or {}
    threshold = int(scoring.get("flag_threshold", 50))
    scorer = Scorer(scoring, {k: t.label for k, t in cfg.lexicon.tactics.items()})
    rechecked_out = 0 if demo else store.keep_only_comments()
    if store.history.get("rules") != cfg.rules_id:
        rechecked_out += recheck_stored(store, cfg, tagger, scorer, threshold)
        store.history["rules"] = cfg.rules_id
    match_hours = float(cfg.get("campaigns.match_hours", 72))
    recent_cut = iso(now - timedelta(hours=match_hours)) or ""
    recent = [
        (r["account"]["ref"], r["text"], r["platform"]) for r in store.flagged.values()
        if r["key"] not in keys and (r.get("created_at") or "") >= recent_cut
    ]
    scorer.score_all(posts, now, recent, headline_titles, store.known_accounts)
    for p in posts:
        p.lean, p.lean_terms = tagger.label(p.text)       # after scoring: it plays no part in it

    # 4. Store.
    static = TopicFilter(cfg, {c.slug: KeywordMatcher(c.keywords) for c in cfg.categories})
    max_n = int(cfg.get("phrases.max_ngram", 3))
    signal_bar = int(cfg.get("phrases.signal_threshold", 30))
    patterns = [pat for t in cfg.lexicon.tactics.values() for pat in t.patterns]
    new_posts = flagged_new = flagged_now = set_aside = signal_posts = 0
    counted: set[tuple[str, str]] = set()
    for p in posts:
        suspicious = p.score >= signal_bar
        if not store.is_seen(p.key):
            store.count_collected(p)
            new_posts += 1
            # Phrase counts: news relays belong to neither side of the comparison, and one
            # account repeating itself counts once per run.
            once = (p.account.ref, fingerprint(p.text) or p.key)
            if once not in counted and not (suspicious and p.set_aside):
                counted.add(once)
                phrases_in = features(p.text, max_n, patterns)
                store.add_baseline(p, phrases_in)
                if suspicious:
                    store.add_signal(p, phrases_in)
                    signal_posts += 1
        if not p.facts.get("headline"):
            store.remember_text(p, now)
        if p.score >= threshold and p.set_aside:
            set_aside += 1
            # Re-fetched post that the current rules set aside: take it off the site.
            store.flagged.pop(p.key, None)
        elif p.score >= threshold:
            flagged_now += 1
            if store.upsert_flagged(p, now):
                flagged_new += 1
            store.flagged[p.key]["from_news"] = not static.categories(f"{_context_text(p.context)} {p.text}".strip())
    for found in scorer.campaigns:
        camp = store.add_campaign(found, now)
        camp["from_news"] = not static.categories(camp["text"])
    store.mark_seen(keys, now)
    lookback = (now - plan.since).total_seconds() / 3600
    store.prune(
        now,
        retention_days=int(cfg.get("run.retention_days", 14)),
        history_days=int(cfg.get("run.history_days", 120)),
        seen_hours=max(lookback * 2, 30.0),
        match_hours=match_hours,
        campaign_days=int(cfg.get("campaigns.keep_days", 14)),
        signal_days=int(cfg.get("phrases.keep_days", 14)),
    )

    # 5. Phrases, optional AI summaries, website data.
    phrases = compute_phrases(store, cfg, now)
    phrases_for_llm = {
        slug: wins.get("2d") or wins.get("7d", []) for slug, wins in phrases.items() if slug != "__all__"
    }
    llm_messages = [] if demo else run_summaries(store, cfg, now, phrases_for_llm, env)
    # Score spread of everything read this run, for tuning the threshold.
    hist = [0] * 10
    reason_counts: dict[str, int] = {}
    for p in posts:
        hist[min(p.score // 10, 9)] += 1
        for r in p.reasons:
            reason_counts[r["code"]] = reason_counts.get(r["code"], 0) + 1
    run_entry = {
        "at": iso(now),
        "seconds": round(time.monotonic() - started, 1),
        "collected": len(posts),
        "off_topic_dropped": collected - len(posts),
        "standalone_dropped": len(merged) - collected,
        "new": new_posts,
        "flagged": flagged_now,
        "flagged_new": flagged_new,
        "set_aside": set_aside,
        "signal_posts": signal_posts,
        "campaigns": len(scorer.campaigns),
        "removed_by_recheck": rechecked_out,
        "score_histogram": hist,
        "signal_counts": dict(sorted(reason_counts.items(), key=lambda kv: -kv[1])),
        "sources": {s["platform"]: {"status": s["status"], "posts": s["posts"]} for s in statuses},
        "feeds_ok": sum(1 for f in snapshot.feed_status if f.get("ok")),
        "feeds_total": len(snapshot.feed_status),
        "llm": llm_messages,
        "lookback_hours": round(lookback, 1),
    }
    store.log_run(run_entry)
    build_report(store, cfg, out_dir, now, phrases, statuses, demo=demo)
    store.save()
    return run_entry
