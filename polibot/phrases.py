"""Finds the phrases that accounts with bot-like signals use much more than everyone else.

For a topic and a time window it compares how often a phrase appears in posts from
accounts with bot-like signals against all other posts on that topic, using a smoothed
log-odds ratio with a z-score. A phrase must be used by several different accounts, so one
prolific account can't make a phrase "trend" on its own.

Networks have their own vocabulary ("bitcoin" is everywhere on Nostr), so "everyone else"
is weighted to the same mix of platforms as the accounts it is compared with.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Iterable

from .text import ngrams, normalize, tokens

ALPHA = 0.5
# Preference by phrase length when two phrases come from the same comments.
LENGTH_PREF = {2: 3, 3: 2, 1: 1}
# Hashtags that say nothing about a message.
GENERIC_TAGS = frozenset("#news #politics #uspolitics #uspol #usnews #breaking #breakingnews #usa #us #bluesky "
                         "#worldnews #press #media #latest #update".split())


def features(text: str, max_n: int = 3, patterns: Iterable[re.Pattern] = ()) -> set[str]:
    """Phrase features of one comment: word n-grams plus any text matched by a tactic
    pattern ("do your own research"), which would otherwise be split up by stopwords."""
    out = ngrams(tokens(text), max_n)
    if patterns:
        norm = normalize(text)
        for pat in patterns:
            for m in pat.finditer(norm):
                span = " ".join(re.findall(r"[a-z0-9#']+", m.group(0).lower()))
                if 1 < span.count(" ") + 1 <= 7:
                    out.add(span)
    return out


def _dedupe_related(main: str, related: list[str]) -> list[str]:
    """Drops related phrases that are just longer or shorter versions of another one."""
    out: list[str] = []
    for r in sorted(set(related) - {main}, key=lambda x: (x.count(" "), x)):
        if any(_contains(r, o) or _contains(o, r) for o in out + [main]):
            continue
        out.append(r)
    return out


def log_odds_z(f: float, n_f: float, r: float, n_r: float) -> float:
    """z-score of the log-odds ratio between two groups (Haldane-Anscombe smoothing)."""
    a, b = f + ALPHA, max(n_f - f, 0) + ALPHA
    c, d = r + ALPHA, max(n_r - r, 0) + ALPHA
    delta = math.log(a / b) - math.log(c / d)
    return delta / math.sqrt(1 / a + 1 / b + 1 / c + 1 / d)


def _contains(longer: str, shorter: str) -> bool:
    return f" {shorter} " in f" {longer} "


class Names:
    """People, places and institutions. "White House" or "Red Cross" says what a post is
    about, not what it is pushing, so a phrase made only of names is not listed."""

    def __init__(self, names: Iterable[str] = ()):
        split = {tuple(re.findall(r"[a-z0-9#']+", n.lower())) for n in names}
        self.single = {n[0] for n in split if len(n) == 1}
        self.multi = sorted((n for n in split if len(n) > 1), key=lambda n: (-len(n), n))

    def only(self, phrase: str) -> bool:
        left = f" {phrase} ".replace("'s ", " ")
        for n in self.multi:
            left = left.replace(f" {' '.join(n)} ", " ")
        return all(w in self.single for w in left.split())

    def cuts(self, phrase: str, uses: dict[str, int]) -> bool:
        """True for the tail of a name: "cross headquarters" when nearly every use is
        "red cross headquarters"."""
        words = tuple(phrase.split())
        if len(words) < 2 or any(_contains(phrase, " ".join(n)) for n in self.multi):
            return False
        for n in self.multi:
            whole = [(n + words[1:])[:3]] if words[0] == n[-1] else []
            whole += [(words[:-1] + n)[-3:]] if words[-1] == n[0] else []
            if any(uses.get(" ".join(w), 0) >= 0.8 * uses[phrase] for w in whole):
                return True
        return False


def top_phrases(
    signals: dict[str, dict[str, dict[str, Any]]],
    baseline: dict[str, dict[str, dict[str, Any]]],
    category: str,
    days: list[str],
    now: datetime,
    *,
    min_accounts: int = 3,
    min_uses: int = 3,
    min_lift: float = 1.5,
    min_z: float = 2.0,
    top_n: int = 30,
    spark_days: int = 14,
    lexicon_terms: Iterable[str] = (),
    tactic_patterns: Iterable[re.Pattern] = (),
    names: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Phrases that accounts with bot-like signals use much more than everyone else.

    `signals` and `baseline` hold per-day phrase counts (see store.py); only days present
    in both are compared. Returns rows sorted by how surprising the difference is.
    """
    lex = {t.lstrip("#").lower() for t in lexicon_terms if t}
    patterns = list(tactic_patterns)
    known = Names(names)
    uses: Counter = Counter()
    accounts: dict[str, set[str]] = {}
    leans: dict[str, Counter] = {}
    base: Counter = Counter()
    sig_docs: Counter = Counter()                  # platform -> posts, for each side
    rest_docs: Counter = Counter()
    rest_by: dict[str, Counter] = {}               # platform -> phrase -> posts by others
    n_sig = n_all = 0
    for day in days:
        sig, bas = signals.get(day, {}).get(category), baseline.get(day, {}).get(category)
        if not sig or not bas:
            continue
        n_sig += int(sig["docs"])
        n_all += int(bas["docs"])
        base.update(bas["df"])
        for platform, on in bas.get("by", {}).items():
            mine = sig.get("by", {}).get(platform, {"docs": 0, "df": {}})
            sig_docs[platform] += mine["docs"]
            rest_docs[platform] += on["docs"] - mine["docs"]
            others = rest_by.setdefault(platform, Counter())
            others.update(on["df"])
            others.subtract(mine["df"])
        for ph, (n, refs, by_lean) in sig["df"].items():
            uses[ph] += n
            accounts.setdefault(ph, set()).update(refs)
            leans.setdefault(ph, Counter()).update(by_lean)
    n_rest = max(n_all - n_sig, 1)

    def expected(ph: str) -> float:
        """How many of the others' posts would hold the phrase if they came from the same
        mix of platforms as the accounts with bot-like signals."""
        rest = max(int(base.get(ph, 0)) - uses[ph], 0)
        known_docs = sum(n for pl, n in sig_docs.items() if rest_docs[pl] >= 20)
        if not known_docs:
            return rest                            # too little to weigh by platform
        return n_rest * sum(n / known_docs * max(rest_by[pl][ph], 0) / rest_docs[pl]
                            for pl, n in sig_docs.items() if n and rest_docs[pl] >= 20)

    def loaded(ph: str) -> bool:
        return any(_contains(ph, t) for t in lex) or any(p.fullmatch(ph) for p in patterns)

    candidates = []
    for ph, n in uses.items():
        if n < min_uses or len(accounts[ph]) < min_accounts or ph in GENERIC_TAGS:
            continue
        # A single ordinary word ("winter", "secretary") says nothing about a message.
        is_loaded = loaded(ph)
        if " " not in ph and not ph.startswith("#") and not is_loaded:
            continue
        if not is_loaded and (known.only(ph) or known.cuts(ph, uses)):
            continue
        rest = expected(ph)
        z = log_odds_z(n, n_sig, rest, n_rest)
        lift = (n / n_sig) / (rest / n_rest) if rest else None
        if z < min_z or (lift is not None and lift < min_lift):
            continue
        candidates.append((z, ph, n, rest, lift, is_loaded))
    candidates.sort(key=lambda c: (-c[0], -len(accounts[c[1]]), c[1]))

    # One copied message yields many overlapping phrases from the same accounts. Keep the
    # most telling one (a loaded term, then two or three words) and list loaded others.
    def pref(c: tuple) -> tuple[bool, int, float]:
        return c[5], LENGTH_PREF.get(min(c[1].count(" ") + 1, 3), 0), c[0]

    chosen: list[list[Any]] = []       # [candidate, related phrases]
    for c in candidates:
        mine = accounts[c[1]]
        clash = next(
            (item for item in chosen
             if len(mine & accounts[item[0][1]]) >= 0.8 * min(len(mine), len(accounts[item[0][1]]))
             and (_contains(c[1], item[0][1]) or _contains(item[0][1], c[1])
                  or 0.8 <= c[2] / item[0][2] <= 1.25)),
            None,
        )
        if clash is None:
            chosen.append([c, []])
        elif pref(c) > pref(clash[0]):
            if clash[0][5]:
                clash[1].append(clash[0][1])
            clash[0] = c
        elif c[5]:
            clash[1].append(c[1])

    day_keys = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(spark_days - 1, -1, -1)]
    out = []
    for (z, ph, n, rest, lift, _), related in chosen[:top_n]:
        daily = [signals.get(d, {}).get(category, {}).get("df", {}).get(ph, [0])[0] for d in day_keys]
        lean, count = leans[ph].most_common(1)[0]
        out.append({
            "phrase": ph,
            "uses": n,
            "accounts": len(accounts[ph]),
            "share": round(n / n_sig, 4),
            "baseline_share": round(rest / n_rest, 4),
            "lift": round(lift, 1) if lift is not None else None,
            "z": round(z, 2),
            "lean": lean if count / n >= 0.6 else "mixed",
            "daily": daily,
            "first_day": next((d for d, v in zip(day_keys, daily) if v), None),
            "related": _dedupe_related(ph, related)[:4],
        })
    return out
