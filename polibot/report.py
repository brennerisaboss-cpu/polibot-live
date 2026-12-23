"""Turns the stored state into the JSON files the website reads."""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Config
from .dedupe import near_duplicate_groups
from .models import iso
from .phrases import top_phrases
from .store import Store

PLATFORM_LABELS = {
    "bluesky": "Bluesky",
    "mastodon": "Mastodon",
    "nostr": "Nostr",
    "lemmy": "Lemmy",
    "hackernews": "Hacker News",
    "reddit": "Reddit",
    "youtube": "YouTube",
    "x": "X",
}
WINDOWS = {"2d": 2, "7d": 7}


def _days(now: datetime, n: int) -> list[str]:
    return [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n - 1, -1, -1)]


def _safe_url(url: str) -> str:
    return url if isinstance(url, str) and url.startswith(("https://", "http://")) else ""


def _in_days(rec: dict[str, Any], days: set[str]) -> bool:
    return (rec.get("created_at") or "")[:10] in days


def _names(store: Store, cfg: Config) -> set[str]:
    """Recent news names, plus the keywords written as names in config/topics.yaml: the ones
    with a capital on every word ("White House"), not subjects like "border wall"."""
    listed = [k for c in cfg.categories for k in c.keywords] + list(cfg.anchors)
    return ({k.lstrip("=") for k in listed if all(w[:1].isupper() for w in k.lstrip("=").split())}
            | set((store.topics or {}).get("names") or {}) | set(cfg.get("phrases.names", []) or []))


def compute_phrases(store: Store, cfg: Config, now: datetime) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """category -> window -> phrase rows ("__all__" = every topic). Updates the phrase log."""
    p = cfg.get("phrases", {}) or {}
    kwargs = dict(
        min_accounts=int(p.get("min_accounts", 3)),
        min_uses=int(p.get("min_uses", 3)),
        min_lift=float(p.get("min_lift", 1.5)),
        min_z=float(p.get("min_z", 2.0)),
        top_n=int(p.get("top_n", 30)),
        lexicon_terms=[t for terms in cfg.lexicon.leans.values() for t in terms],
        tactic_patterns=[pat for t in cfg.lexicon.tactics.values() for pat in t.patterns],
        names=_names(store, cfg),
    )
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for cat in [c.slug for c in cfg.categories] + ["__all__"]:
        out[cat] = {
            win: top_phrases(store.signals, store.baseline, cat, _days(now, n_days), now, **kwargs)
            for win, n_days in WINDOWS.items()
        }

    stamp = iso(now)
    for cat, wins in out.items():
        for row in wins.get("7d", []):
            entry = store.phrase_log.setdefault(f"{cat}|{row['phrase']}", {
                "v": 2, "phrase": row["phrase"], "category": cat, "first_seen": row["first_day"] or stamp,
                "peak_accounts": 0,
            })
            entry["last_seen"] = stamp
            entry["peak_accounts"] = max(entry["peak_accounts"], row["accounts"])
    return out


def _attach_tracking(rows: list[dict[str, Any]], store: Store, cat: str, now: datetime) -> list[dict[str, Any]]:
    """Adds when a phrase was first tracked. "New" needs some history to compare with."""
    new_cut = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    history = min(store.signals, default=new_cut) < (now - timedelta(days=4)).strftime("%Y-%m-%d")
    for row in rows:
        first = (store.phrase_log.get(f"{cat}|{row['phrase']}") or {}).get("first_seen") or row["first_day"]
        row["tracked_since"] = first
        row["is_new"] = bool(history and first and first[:10] >= new_cut)
    return rows


def _comment_view(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "platform": rec.get("platform"),
        "url": _safe_url(rec.get("url", "")),
        "text": rec.get("text", ""),
        "created_at": rec.get("created_at"),
        "score": rec.get("score", 0),
        "reasons": rec.get("reasons", []),
        "lean": rec.get("lean", "unclear"),
        "llm_lean": rec.get("llm_lean"),
        "lean_terms": rec.get("lean_terms", []),
        "tactics": rec.get("tactics", []),
        "cluster_accounts": rec.get("cluster_accounts", 1),
        "account": rec.get("account", {}),
        "context": rec.get("context", ""),
        "repeats": rec.get("repeats", 1),
    }


def _collapse_repeats(recs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per account per message, newest first, with how many times it was posted.
    Slightly reworded copies count as the same message."""
    group_of: dict[int, int] = {}
    for n, g in enumerate(near_duplicate_groups([r.get("text", "") for r in recs])):
        for i in g:
            group_of[i] = n
    out: list[dict[str, Any]] = []
    index: dict[tuple[str, Any], dict[str, Any]] = {}
    for i, r in enumerate(recs):
        key = (r["account"]["ref"], group_of.get(i, " ".join(r.get("text", "").lower().split())))
        if key in index:
            index[key]["repeats"] += 1
            continue
        index[key] = {**r, "repeats": 1}
        out.append(index[key])
    return out


def _campaign_view(camp: dict[str, Any]) -> dict[str, Any]:
    everyone = {ref for refs in camp["accounts"].values() for ref in refs}
    return {
        "text": camp["text"],
        "accounts": len(everyone),
        "posts": max(len(camp["posts"]), len(everyone)),
        "platforms": {k: len(v) for k, v in camp["accounts"].items()},
        "suspicious": len(camp["suspicious"]),
        "automated": len(camp["automated"]),
        "first_seen": camp["first_seen"],
        "last_seen": camp["last_seen"],
        "lean": camp.get("lean", "unclear"),
        "tactics": camp.get("tactics", []),
        "categories": camp.get("categories", []),
        "links": [u for u in map(_safe_url, camp["links"]) if u][:5],
    }


def _campaigns(store: Store, cat: str | None, days: set[str], limit: int) -> list[dict[str, Any]]:
    """Campaigns active in the given days: most bot-like accounts first, then biggest."""
    camps = [_campaign_view(c) for c in store.campaigns.values()
             if c["last_seen"][:10] in days and (cat is None or cat in c.get("categories", []))]
    return sorted(camps, key=lambda c: (-c["suspicious"], -c["accounts"], -c["posts"], c["text"]))[:limit]


def _lean_counts(recs: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(r.get("llm_lean") or r.get("lean", "unclear") for r in recs)
    counts["unclear"] += counts.pop("mixed", 0)
    return dict(counts)


def _daily(store: Store, cat: str, days: list[str]) -> list[dict[str, Any]]:
    """Daily counts for one category, or for everything with cat="__all__"."""
    rows = []
    for day in days:
        e = store.history["days"].get(day, {}).get(cat) or {}
        row = {"date": day, "collected": int(e.get("collected", 0)), "flagged": int(e.get("flagged", 0)),
               "left": 0, "right": 0, "other": 0, "unclear": 0}
        for lean, n in (e.get("flagged_by_lean") or {}).items():
            key = lean if lean in row else "unclear"
            row[key] += int(n)
        rows.append(row)
    return rows


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def build(
    store: Store,
    cfg: Config,
    out_dir: str | os.PathLike,
    now: datetime,
    phrases: dict[str, dict[str, list[dict[str, Any]]]],
    source_status: list[dict[str, Any]],
    demo: bool = False,
) -> None:
    out = Path(out_dir)
    (out / "categories").mkdir(parents=True, exist_ok=True)
    site = cfg.get("site", {}) or {}
    scoring = cfg.get("scoring", {}) or {}
    high = int(scoring.get("high_threshold", 70))
    min_acc = int(scoring.get("coordination_min_accounts", 3))
    max_campaigns = int(site.get("campaigns_per_category", 25))
    days_2 = set(_days(now, 2))
    days_7 = set(_days(now, 7))
    chart_days = _days(now, 30)
    topics = store.topics or {}
    tactic_info = {
        code: {"label": t.label, "motive": t.motive} for code, t in cfg.lexicon.tactics.items()
    }

    summaries = []
    for cat in cfg.categories:
        recs = [r for r in store.flagged.values() if cat.slug in r.get("categories", [])]
        recs_2d = [r for r in recs if _in_days(r, days_2)]
        recs_7d = [r for r in recs if _in_days(r, days_7)]
        daily = _daily(store, cat.slug, chart_days)
        collected_2d = sum(d["collected"] for d in daily if d["date"] in days_2)
        lean_7d = _lean_counts(recs_7d)
        tactics_7d = Counter(t for r in recs_7d for t in r.get("tactics", []))
        platforms_7d = Counter(r.get("platform") for r in recs_7d)
        ph2 = _attach_tracking(phrases.get(cat.slug, {}).get("2d", []), store, cat.slug, now)
        ph7 = _attach_tracking(phrases.get(cat.slug, {}).get("7d", []), store, cat.slug, now)
        comments = _collapse_repeats(sorted(recs, key=lambda r: r.get("created_at", ""), reverse=True))
        comments = comments[: int(site.get("comments_per_category", 300))]
        campaigns = _campaigns(store, cat.slug, days_7, max_campaigns)
        stats = {
            "flagged_2d": len(recs_2d),
            "flagged_7d": len(recs_7d),
            "flagged_total": len(recs),
            "high_7d": sum(1 for r in recs_7d if r.get("score", 0) >= high),
            "collected_2d": collected_2d,
            "flagged_share_2d": round(len(recs_2d) / collected_2d, 4) if collected_2d else None,
            "accounts_7d": len({r["account"]["ref"] for r in recs_7d}),
            "campaigns_7d": len(campaigns),
        }
        trending = (topics.get("trending") or {}).get(cat.slug, [])
        headlines = (topics.get("headlines") or {}).get(cat.slug, [])
        detail = {
            "slug": cat.slug,
            "name": cat.name,
            "description": cat.description,
            "generated_at": iso(now),
            "stats": stats,
            "lean_7d": lean_7d,
            "platforms_7d": dict(platforms_7d),
            "tactics_7d": [
                {"code": k, "count": v, **tactic_info.get(k, {"label": k, "motive": ""})}
                for k, v in tactics_7d.most_common()
            ],
            "daily": daily,
            "phrases": {"2d": ph2, "7d": ph7},
            "campaigns": campaigns,
            "comments": [_comment_view(r) for r in comments],
            "trending_terms": trending,
            "headlines": [{**h, "link": _safe_url(h.get("link", ""))} for h in headlines],
            "narratives": store.llm.get(cat.slug),
        }
        _write(out / "categories" / f"{cat.slug}.json", detail)
        summaries.append({
            "slug": cat.slug,
            "name": cat.name,
            "description": cat.description,
            "stats": stats,
            "lean_7d": lean_7d,
            "top_phrases": [
                {"phrase": r["phrase"], "lean": r["lean"], "accounts": r["accounts"], "is_new": r["is_new"]}
                for r in (ph2 or ph7)[:5]
            ],
            "trending_terms": [t["term"] for t in trending[:4]],
            "spark": [d["flagged"] for d in daily[-14:]],
            "overview": (store.llm.get(cat.slug) or {}).get("overview"),
        })

    all_recs_7d = [r for r in store.flagged.values() if _in_days(r, days_7)]
    global_phr = _attach_tracking(phrases.get("__all__", {}).get("7d", []), store, "__all__", now)
    for row in global_phr:
        uses = Counter({
            c.slug: sum(store.signals.get(d, {}).get(c.slug, {}).get("df", {}).get(row["phrase"], [0])[0] for d in days_7)
            for c in cfg.categories
        })
        row["categories"] = [slug for slug, n in uses.most_common(3) if n]
    _write(out / "phrases.json", {"generated_at": iso(now), "phrases": global_phr})

    # The front page's newest flagged comments: one per account, so nobody fills the list.
    newest: dict[str, dict[str, Any]] = {}
    for r in _collapse_repeats(sorted(all_recs_7d, key=lambda r: r.get("created_at", ""), reverse=True)):
        newest.setdefault(r["account"]["ref"], r)

    runs = store.history.get("runs", [])
    index = {
        "generated_at": iso(now),
        "demo": demo,
        "settings": {
            "flag_threshold": int(scoring.get("flag_threshold", 50)),
            "high_threshold": high,
            "retention_days": int(cfg.get("run.retention_days", 14)),
            "coordination_min_accounts": min_acc,
            "weights": scoring.get("weights") or {},
            "phrase_min_accounts": int(cfg.get("phrases.min_accounts", 3)),
            "signal_threshold": int(cfg.get("phrases.signal_threshold", 30)),
        },
        "platforms": PLATFORM_LABELS,
        "leans": {k: v for k, v in cfg.lexicon.lean_labels.items()},
        "tactics": tactic_info,
        "totals": {
            "flagged_7d": len(all_recs_7d),
            "flagged_2d": sum(1 for r in all_recs_7d if _in_days(r, days_2)),
            "accounts_7d": len({r["account"]["ref"] for r in all_recs_7d}),
            "collected_2d": sum(d["collected"] for d in _daily(store, "__all__", chart_days) if d["date"] in days_2),
            "lean_7d": _lean_counts(all_recs_7d),
            "platforms_7d": dict(Counter(r.get("platform") for r in all_recs_7d)),
            "campaigns_7d": len(_campaigns(store, None, days_7, 10**6)),
        },
        "comments": [{**_comment_view(r), "categories": r["categories"]} for r in list(newest.values())[:6]],
        "phrases": global_phr[:10],
        "campaigns": _campaigns(store, None, days_7, 6),
        "daily": _daily(store, "__all__", chart_days),
        "categories": summaries,
        "sources": source_status,
        "feeds": topics.get("feed_status", []),
        "runs": runs[-20:],
    }
    _write(out / "index.json", index)
