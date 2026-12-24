"""Persistent state between runs, kept as small gzipped JSON files.

Layout (inside the state directory, which the GitHub workflow keeps on a separate
`data` branch):

    flagged.jsonl.gz        flagged comments, one JSON object per line (retention_days)
    campaigns.json.gz       messages posted by several accounts
    seen.json.gz            one-way ids of posts already processed, so overlapping runs
                            don't double count
    texts.json.gz           one-way fingerprints of recent messages and the account codes
                            that posted them, to spot copies across runs
    baseline/<date>.json.gz per-category phrase counts over all collected comments
    signals/<date>.json.gz  the same for accounts with bot-like signals, with account codes
    history.json            daily per-category counts + log of recent runs
    phrase_log.json         when each tracked phrase was first/last seen
    topics.json             latest trending-news snapshot
    llm.json                latest AI narrative summaries

Only flagged comments and campaign messages keep their text, with @mentions masked.
Everything else is reduced to phrase counts and one-way ids: no usernames, no account ids
and no post addresses are written for posts that aren't shown on the site.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from .models import Post, is_comment, iso, parse_time
from .text import clean_display, fingerprint, mask_mentions, shingles

BASELINE_KEEP_DAYS = 8
BASELINE_TOP_N = 6000
MAX_RUN_LOG = 60
MAX_LISTED = 400          # accounts / posts remembered per campaign
_HASHED_KEY = re.compile(r"^[a-z]+:[0-9a-f]{16}$")


def _hashed(key: str) -> str:
    """Upgrades a plain "platform:id" key written by older versions to the one-way form."""
    if _HASHED_KEY.match(key):
        return key
    return f"{key.split(':', 1)[0]}:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    opener = gzip.open if path.suffix == ".gz" else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if path.suffix == ".gz":
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as fh:
            json.dump(data, fh, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    else:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, path)


def post_record(post: Post, now: datetime) -> dict[str, Any]:
    a = post.account
    age = a.age_days(now)
    ppd = a.posts_per_day(now)
    return {
        "key": post.key,
        "platform": post.platform,
        "url": post.url,
        "text": clean_display(mask_mentions(post.text), 1000),
        "created_at": iso(post.created_at),
        "collected_at": iso(now),
        "categories": sorted(set(post.categories)),
        "thread_topics": post.thread_topics,
        "query": post.query,
        "context": clean_display(mask_mentions(post.context), 160),
        "account": {
            "ref": a.ref,
            "age_days": round(age, 1) if age is not None else None,
            "followers": a.followers,
            "following": a.following,
            "posts": a.posts,
            "posts_per_day": round(ppd, 1) if ppd is not None else None,
            "has_avatar": a.has_avatar,
            "declared_bot": a.declared_bot,
        },
        "score": post.score,
        "reasons": post.reasons,
        "lean": post.lean,
        "lean_terms": post.lean_terms,
        "tactics": post.tactics,
        "cluster_accounts": post.cluster_accounts,
        "facts": post.facts,
    }


def _keep_days(data: dict[str, Any], now: datetime, days: int) -> dict[str, Any]:
    keep = {(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)}
    return {d: v for d, v in data.items() if d in keep}


def _match_platforms(entry: dict[str, Any]) -> None:
    """Drops from the per-platform counts the phrases no longer in the overall ones."""
    for on in entry.get("by", {}).values():
        on["df"] = {p: n for p, n in on["df"].items() if p in entry["df"]}


class Store:
    def __init__(self, root: str | os.PathLike):
        self.dir = Path(root)
        self.flagged: dict[str, dict[str, Any]] = {}
        self.seen: dict[str, str] = {}
        self.baseline: dict[str, dict[str, dict[str, Any]]] = {}   # date -> cat -> {docs, df}
        self.history: dict[str, Any] = {"days": {}, "runs": []}
        self.phrase_log: dict[str, dict[str, Any]] = {}
        self.topics: dict[str, Any] = {}
        self.llm: dict[str, Any] = {}
        # fingerprint -> [last seen, {platform: [account codes]}]
        self.texts: dict[str, list[Any]] = {}
        self.campaigns: dict[str, dict[str, Any]] = {}
        # date -> cat -> {accounts: n, df: {phrase: [uses, [account codes], {lean: uses}]}}
        self.signals: dict[str, dict[str, dict[str, Any]]] = {}

    # ---------- loading / saving ----------
    @classmethod
    def load(cls, root: str | os.PathLike) -> "Store":
        s = cls(root)
        path = s.dir / "flagged.jsonl.gz"
        if path.exists():
            try:
                with gzip.open(path, "rt", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if line:
                            rec = json.loads(line)
                            rec["key"] = _hashed(rec["key"])
                            rec["text"] = mask_mentions(rec.get("text", ""))
                            rec["context"] = mask_mentions(rec.get("context", ""))
                            s.flagged[rec["key"]] = rec
            except (OSError, ValueError, KeyError):
                s.flagged = {}
        s.seen = {_hashed(k): v for k, v in _read_json(s.dir / "seen.json.gz", {}).items()}
        s.texts = _read_json(s.dir / "texts.json.gz", {})
        s.campaigns = _read_json(s.dir / "campaigns.json.gz", {})
        for name, target in (("baseline", s.baseline), ("signals", s.signals)):
            if (s.dir / name).exists():
                for f in sorted((s.dir / name).glob("*.json.gz")):
                    target[f.name.split(".")[0]] = _read_json(f, {})
        s.history = _read_json(s.dir / "history.json", {"days": {}, "runs": []})
        s.history.setdefault("days", {})
        s.history.setdefault("runs", [])
        # Entries without "v" came from the first phrase method, which let chance through.
        s.phrase_log = {k: v for k, v in _read_json(s.dir / "phrase_log.json", {}).items() if v.get("v") == 2}
        s.topics = _read_json(s.dir / "topics.json", {})
        s.llm = _read_json(s.dir / "llm.json", {})
        return s

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / "flagged.jsonl.gz.tmp"
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as fh:
            for key in sorted(self.flagged):
                fh.write(json.dumps(self.flagged[key], sort_keys=True, ensure_ascii=False) + "\n")
        os.replace(tmp, self.dir / "flagged.jsonl.gz")
        _write_json(self.dir / "seen.json.gz", self.seen)
        _write_json(self.dir / "texts.json.gz", self.texts)
        _write_json(self.dir / "campaigns.json.gz", self.campaigns)
        for name, source in (("baseline", self.baseline), ("signals", self.signals)):
            folder = self.dir / name
            folder.mkdir(exist_ok=True)
            for f in folder.glob("*.json.gz"):
                if f.name.split(".")[0] not in source:
                    f.unlink()
            for day, data in source.items():
                _write_json(folder / f"{day}.json.gz", data)
        _write_json(self.dir / "history.json", self.history)
        _write_json(self.dir / "phrase_log.json", self.phrase_log)
        _write_json(self.dir / "topics.json", self.topics)
        _write_json(self.dir / "llm.json", self.llm)

    def keep_only_comments(self) -> int:
        """Early versions also counted standalone posts. Their counts can't be separated
        from the comments', so on the first run after the change everything but the flagged
        comments starts again. Returns how many flagged posts were removed."""
        if self.history.get("counts") == "comments":
            return 0
        before = len(self.flagged)
        self.flagged = {k: r for k, r in self.flagged.items() if is_comment(r.get("context", ""))}
        for data in (self.seen, self.texts, self.campaigns, self.baseline, self.signals, self.phrase_log):
            data.clear()
        self.history["days"] = {}
        self.history["counts"] = "comments"
        return before - len(self.flagged)

    # ---------- updates ----------
    def is_seen(self, key: str) -> bool:
        return key in self.seen

    def mark_seen(self, keys: Iterable[str], now: datetime) -> None:
        stamp = iso(now)
        for k in keys:
            self.seen[k] = stamp  # type: ignore[assignment]

    def add_baseline(self, post: Post, phrases: set[str]) -> None:
        day = post.created_at.strftime("%Y-%m-%d")
        bucket = self.baseline.setdefault(day, {})
        for cat in set(post.categories) | {"__all__"}:
            entry = bucket.setdefault(cat, {"docs": 0, "df": {}})
            entry["docs"] += 1
            on = entry.setdefault("by", {}).setdefault(post.platform, {"docs": 0, "df": {}})
            on["docs"] += 1
            for df in (entry["df"], on["df"]):
                for ph in phrases:
                    df[ph] = df.get(ph, 0) + 1

    def add_signal(self, post: Post, phrases: set[str]) -> None:
        """Counts the phrases of a post from an account with bot-like signals."""
        day = post.created_at.strftime("%Y-%m-%d")
        bucket = self.signals.setdefault(day, {})
        ref = post.account.ref
        for cat in set(post.categories) | {"__all__"}:
            entry = bucket.setdefault(cat, {"docs": 0, "df": {}})
            entry["docs"] += 1
            on = entry.setdefault("by", {}).setdefault(post.platform, {"docs": 0, "df": {}})
            on["docs"] += 1
            for ph in phrases:
                on["df"][ph] = on["df"].get(ph, 0) + 1
                row = entry["df"].setdefault(ph, [0, [], {}])
                row[0] += 1
                if ref not in row[1] and len(row[1]) < 200:
                    row[1].append(ref)
                row[2][post.lean] = row[2].get(post.lean, 0) + 1

    def forget_phrases(self, phrases: set[str]) -> None:
        """Takes phrases out of the counts for bot-like accounts, after a message that they
        came from turned out to be an advert."""
        for cats in self.signals.values():
            for entry in cats.values():
                entry["df"] = {p: v for p, v in entry["df"].items() if p not in phrases}
                _match_platforms(entry)
        self.phrase_log = {p: v for p, v in self.phrase_log.items() if p not in phrases}

    # ---------- the same message across runs ----------
    def known_accounts(self, fp: str) -> dict[str, set[str]]:
        entry = self.texts.get(fp)
        return {k: set(v) for k, v in entry[1].items()} if entry else {}

    def remember_text(self, post: Post, now: datetime) -> None:
        fp = fingerprint(post.text)
        if not fp:
            return
        entry = self.texts.setdefault(fp, [iso(now), {}])
        entry[0] = iso(now)
        refs = entry[1].setdefault(post.platform, [])
        if post.account.ref not in refs and len(refs) < MAX_LISTED:
            refs.append(post.account.ref)

    def add_campaign(self, found: dict[str, Any], now: datetime) -> dict[str, Any]:
        """Merges a campaign found in this run into the stored ones."""
        posts: list[Post] = sorted(found["posts"], key=lambda p: p.created_at)
        text = clean_display(mask_mentions(posts[-1].text), 600)
        words = set(shingles(text))
        match = None
        for camp in self.campaigns.values():
            other = set(shingles(camp["text"]))
            if set(found["prints"]) & set(camp["prints"]) or len(words & other) >= 0.6 * max(len(words | other), 1):
                match = camp
                break
        if match is None:
            cid = hashlib.sha256((found["prints"][0] if found["prints"] else text).encode("utf-8")).hexdigest()[:12]
            match = self.campaigns[cid] = {
                "id": cid, "text": text, "prints": [], "accounts": {}, "suspicious": [], "automated": [],
                "posts": [], "links": [], "first_seen": iso(posts[0].created_at), "last_seen": "",
            }
        match["prints"] = sorted(set(match["prints"]) | set(found["prints"]))[:50]
        for platform, refs in found["accounts"].items():
            match["accounts"][platform] = sorted(set(match["accounts"].get(platform, [])) | refs)[:MAX_LISTED]
        for name in ("suspicious", "automated"):
            match[name] = sorted(set(match[name]) | found[name])[:MAX_LISTED]
        for p in posts:
            if p.key not in match["posts"] and len(match["posts"]) < MAX_LISTED:
                match["posts"].append(p.key)
                if len(match["links"]) < 8:
                    match["links"].append(p.url)
        match["first_seen"] = min(match["first_seen"], iso(posts[0].created_at) or match["first_seen"])
        match["last_seen"] = max(match["last_seen"], iso(posts[-1].created_at) or "")
        newest = posts[-1]
        match.update(lean=newest.lean, lean_terms=newest.lean_terms, tactics=newest.tactics,
                     categories=sorted({c for p in posts for c in p.categories})[:3])
        return match

    def count_collected(self, post: Post) -> None:
        day = post.created_at.strftime("%Y-%m-%d")
        days = self.history["days"].setdefault(day, {})
        # "__all__" counts each post once, however many categories it belongs to.
        for cat in set(post.categories) | {"__all__"}:
            entry = days.setdefault(cat, {})
            entry["collected"] = entry.get("collected", 0) + 1
            plats = entry.setdefault("collected_by_platform", {})
            plats[post.platform] = plats.get(post.platform, 0) + 1

    def upsert_flagged(self, post: Post, now: datetime) -> bool:
        """Adds or refreshes a flagged post. Returns True if it is new."""
        rec = post_record(post, now)
        old = self.flagged.get(post.key)
        if old is None:
            self.flagged[post.key] = rec
            return True
        # Keep the first collection time; take the newest analysis, never lowering the score
        # just because a later window saw fewer copies of a campaign.
        rec["collected_at"] = old.get("collected_at", rec["collected_at"])
        rec["categories"] = sorted(set(old.get("categories", [])) | set(rec["categories"]))
        if old.get("score", 0) > rec["score"]:
            for name in ("score", "reasons", "facts"):
                rec[name] = old.get(name, rec[name])
            rec["cluster_accounts"] = max(old.get("cluster_accounts", 1), rec["cluster_accounts"])
        if old.get("llm_lean"):
            rec["llm_lean"] = old["llm_lean"]
        self.flagged[post.key] = rec
        return False

    def log_run(self, entry: dict[str, Any]) -> None:
        self.history["runs"].append(entry)
        self.history["runs"] = self.history["runs"][-MAX_RUN_LOG:]

    # ---------- maintenance ----------
    def prune(
        self,
        now: datetime,
        retention_days: int,
        history_days: int,
        seen_hours: float,
        match_hours: float = 72,
        campaign_days: int = 14,
        signal_days: int = 14,
    ) -> None:
        def cut(**kw: float) -> str:
            return iso(now - timedelta(**kw)) or ""

        cutoff = now - timedelta(days=retention_days)
        self.flagged = {
            k: v for k, v in self.flagged.items()
            if (parse_time(v.get("created_at")) or now) >= cutoff
        }
        self.seen = {k: v for k, v in self.seen.items() if v >= cut(hours=seen_hours)}
        self.texts = {k: v for k, v in self.texts.items() if v[0] >= cut(hours=match_hours)}
        self.campaigns = {k: v for k, v in self.campaigns.items() if v["last_seen"] >= cut(days=campaign_days)}

        self.signals = _keep_days(self.signals, now, signal_days)
        self.baseline = _keep_days(self.baseline, now, BASELINE_KEEP_DAYS)
        today = now.strftime("%Y-%m-%d")
        for day, cats in self.signals.items():
            if day < today:
                # A finished day's phrases used once can't matter unless they recur; keep
                # the ones used by two accounts or also seen on another day.
                for cat, entry in cats.items():
                    others = [c[cat]["df"] for d, c in self.signals.items() if d != day and cat in c]
                    entry["df"] = {p: v for p, v in entry["df"].items()
                                   if len(v[1]) > 1 or any(p in o for o in others)}
                    _match_platforms(entry)
        for day, cats in self.baseline.items():
            for cat, entry in cats.items():
                df = entry.get("df", {})
                if len(df) > BASELINE_TOP_N:
                    keep = set(sorted(df, key=lambda p: (-df[p], p))[:BASELINE_TOP_N])
                    for c in self.signals.values():
                        keep |= {p for p, v in c.get(cat, {}).get("df", {}).items() if len(v[1]) > 1}
                    entry["df"] = {p: c for p, c in df.items() if p in keep}
                    _match_platforms(entry)

        oldest = (now - timedelta(days=history_days)).strftime("%Y-%m-%d")
        self.history["days"] = {d: v for d, v in self.history["days"].items() if d >= oldest}
        self._refresh_flagged_history(now, retention_days)
        self.phrase_log = {p: v for p, v in self.phrase_log.items()
                           if (v.get("last_seen") or "") >= cut(days=max(history_days, 30))}

    def _refresh_flagged_history(self, now: datetime, retention_days: int) -> None:
        """Recomputes daily flagged counts for days still covered by the flagged store."""
        counts: dict[str, dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        for rec in self.flagged.values():
            day = (rec.get("created_at") or "")[:10]
            for cat in set(rec.get("categories", [])) | {"__all__"}:
                c = counts[day][cat]
                c["flagged"] += 1
                c["lean_" + (rec.get("llm_lean") or rec.get("lean", "unclear"))] += 1
                c["platform_" + rec.get("platform", "?")] += 1
        for i in range(retention_days):
            day = (now - timedelta(days=i)).strftime("%Y-%m-%d")
            days = self.history["days"].setdefault(day, {})
            cats = set(days) | set(counts.get(day, {}))
            for cat in cats:
                entry = days.setdefault(cat, {})
                c = counts.get(day, {}).get(cat, Counter())
                entry["flagged"] = c.get("flagged", 0)
                entry["flagged_by_lean"] = {k[5:]: v for k, v in c.items() if k.startswith("lean_")}
                entry["flagged_by_platform"] = {k[9:]: v for k, v in c.items() if k.startswith("platform_")}
            if not days:
                del self.history["days"][day]
