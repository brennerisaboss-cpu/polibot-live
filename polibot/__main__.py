"""Command line: python -m polibot <command>

  run            collect, analyse and write the website data (used by the workflow)
  check-sources  test every news feed and platform connection and print a report
  demo           build a local preview of the site from synthetic data
  health         exit with an error if recent runs collected nothing
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from .config import load_config


def _cmd_run(args: argparse.Namespace) -> int:
    from .pipeline import run

    cfg = load_config(args.config)
    entry = run(cfg, args.state, args.out)
    print(json.dumps(entry, indent=2))
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    import shutil
    import tempfile

    from .demo import build_demo

    cfg = load_config(args.config)
    state = Path(tempfile.mkdtemp(prefix="polibot-demo-"))
    try:
        build_demo(cfg, state, args.out, days=args.days)
    finally:
        shutil.rmtree(state, ignore_errors=True)
    print(f"Demo data written to {args.out}. Preview with:  python -m http.server -d site 8000")
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    path = Path(args.state) / "history.json"
    if not path.exists():
        print("No history yet.")
        return 0
    runs = json.loads(path.read_text(encoding="utf-8")).get("runs", [])
    recent = runs[-args.runs:]
    if len(recent) >= args.runs and all(r.get("collected", 0) == 0 for r in recent):
        print(f"UNHEALTHY: the last {args.runs} runs collected nothing. Check the source status on the site "
              "or run `python -m polibot check-sources`.")
        return 1
    last = runs[-1] if runs else {}
    print(f"OK: last run collected {last.get('collected', 0)} posts, flagged {last.get('flagged', 0)}.")
    return 0


def _excerpt(text: str) -> str:
    from .text import mask_mentions

    return " ".join(mask_mentions(text).split())[:150]


def _cmd_check(args: argparse.Namespace) -> int:
    from datetime import timedelta

    from .http import Http
    from .models import utcnow
    from .pipeline import build_plan, default_sources, topic_filter_for
    from .sources.base import Deadline
    from .topics import discover

    cfg = load_config(args.config)
    http = Http()
    now = utcnow()
    print("== News feeds ==")
    snap = discover(http, cfg, now)
    for f in snap.feed_status:
        mark = "OK " if f["ok"] else "ERR"
        print(f"  [{mark}] {f['name']}: {f['items']} recent headlines {f['error']}")
    print("\n== Sample headlines per category ==")
    for slug, heads in snap.headlines.items():
        for hl in heads[:3]:
            print(f"  {slug}: {hl.title} ({hl.outlet})")
    print("\n== Trending terms per category ==")
    for slug, terms in snap.trending.items():
        listed = ", ".join(f"{t['term']} ({t['outlets']} outlets)" for t in terms)
        print(f"  {slug}: {listed or '-'}")

    print("\n== Platforms (small test collection) ==")
    plan, matchers = build_plan(cfg, snap, now)
    if not args.full:
        # Keep the test cheap: two categories, short window.
        plan.categories = plan.categories[:2]
        plan.since = now - timedelta(hours=2)
    env = dict(os.environ)
    small = {
        "bluesky": {"queries_per_category": 1, "results_per_query": 10, "pages_per_query": 1, "threads": 5,
                    "max_profiles": 25},
        "mastodon": {"hashtags_per_category": 1, "pages_per_hashtag": 1, "threads": 3, "public_samples": 1},
        "nostr": {"slices": 2, "tag_pages": 1, "notes_per_request": 100, "max_profiles": 40},
        "hackernews": {"max_pages": 1, "max_profiles": 20},
        "bluesky_live": {"slices": 1, "slice_minutes": 2, "max_seconds_per_slice": 45, "max_thread_lookups": 250,
                         "max_profiles": 100},
        "lemmy": {"pages_per_community": 1, "comments_per_page": 20, "network_pages": 4, "max_profiles": 10},
        "reddit": {"max_subreddits_per_run": 1, "comments_per_subreddit": 10, "max_profiles": 20},
        "youtube": {"categories_per_run": 1, "videos_per_category": 1, "comments_per_video": 10},
        "x": {"max_posts_per_run": 10, "queries_per_category": 1},
    }
    sample = []
    tfilter = topic_filter_for(cfg, plan, matchers)
    for src in default_sources(cfg, http, env, matchers, tfilter):
        if not args.full:
            src.settings = {**src.settings, **small.get(src.name, {})}
        posts, st = src.collect(plan, Deadline(120 if not args.full else 600))
        sample.extend(posts)
        print(f"  {src.label:12s} {st.status:8s} posts={len(posts):4d} requests={st.requests:3d} {st.message}")
        for e in st.errors[:3]:
            print(f"      error: {e}")
        with_age = sum(1 for p in posts if p.account.created_at is not None)
        if posts:
            print(f"      {with_age}/{len(posts)} posts have account details")

    # Score the sample exactly as a real run would, and show the highest scores.
    from .lean import LeanTagger
    from .pipeline import categorize
    from .scoring import Scorer

    before = len(sample)
    sample = categorize(sample, tfilter)
    print(f"\n{before - len(sample)} of {before} sampled posts dropped as not clearly political")
    tagger = LeanTagger(cfg.lexicon)
    for p in sample:
        p.lean, p.lean_terms = tagger.lean(p.text)
        p.tactics = tagger.tactics(p.text)
    scorer = Scorer(cfg.get("scoring", {}), {k: t.label for k, t in cfg.lexicon.tactics.items()})
    scorer.score_all(sample, now, headlines=snap.all_titles)
    print(f"\n== Same message from several accounts: {len(scorer.campaigns)} counted, {len(scorer.not_counted)} not ==")
    for c in scorer.campaigns[: args.show]:
        n = {k: len(v) for k, v in c["accounts"].items()}
        print(f"  COUNTED {n}, {len(c['suspicious'])} look bot-like: {_excerpt(c['posts'][0].text)}")
    for c in sorted(scorer.not_counted, key=lambda c: -c["accounts"])[: args.show]:
        print(f"  not counted, {c['why']} ({c['accounts']} accounts): {_excerpt(c['text'])}")
        if c["title"]:
            print(f"        page title: {_excerpt(c['title'])}")
    threshold = int(cfg.get("scoring.flag_threshold", 50))
    top = sorted(sample, key=lambda p: -p.score)[: args.show]
    print(f"\n== Highest-scoring posts in this sample ({len(sample)} posts; flagged at {threshold}) ==")
    for p in top:
        verdict = "SET ASIDE: " + p.set_aside if p.set_aside else ("FLAGGED" if p.score >= threshold else "below bar")
        text = _excerpt(p.text)
        print(f"  [{p.score:3d}] {p.platform:8s} {verdict} | lean={p.lean} tactics={p.tactics}")
        print(f"        signals: {', '.join(r['code'] for r in p.reasons) or '-'}")
        print(f"        {text}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=os.environ.get("POLIBOT_LOG", "INFO"), format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="polibot", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=None, help="config directory (default: ./config)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="collect, analyse and write website data")
    p.add_argument("--state", default=".state", help="state directory (default: .state)")
    p.add_argument("--out", default="site/data", help="website data directory (default: site/data)")
    p.set_defaults(func=_cmd_run)

    p = sub.add_parser("check-sources", help="test feeds and platform connections")
    p.add_argument("--full", action="store_true", help="collect as much as a real run (all topics)")
    p.add_argument("--show", type=int, default=15, help="how many top-scoring posts to print")
    p.set_defaults(func=_cmd_check)

    p = sub.add_parser("demo", help="build a local preview from synthetic data")
    p.add_argument("--out", default="site/data")
    p.add_argument("--days", type=int, default=10)
    p.set_defaults(func=_cmd_demo)

    p = sub.add_parser("health", help="fail if recent runs collected nothing")
    p.add_argument("--state", default=".state")
    p.add_argument("--runs", type=int, default=3)
    p.set_defaults(func=_cmd_health)

    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
