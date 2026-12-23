"""Works out which political stories are trending, from a balanced set of news feeds.

For every category it returns recent headlines plus "trending terms": phrases that at
least two different outlets are using right now. Those terms are added to the
category's social-media searches, so collection follows the news automatically.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from defusedxml import ElementTree as SafeET

from .config import Config
from .http import Http, HttpError
from .models import iso, parse_time
from .text import STOPWORDS, KeywordMatcher, _is_content_word, html_to_text, tokens

ATOM = "{http://www.w3.org/2005/Atom}"

# Words that show up in headlines but say nothing about the story.
HEADLINE_NOISE = frozenset(
    """
    says said say new news report reports reported live updates update watch video videos
    breaking first after amid week weeks day days year years today tonight latest what know
    how why who when where here could would may might will just big top more most best
    time times back make makes made take takes takes call calls called set sets plan plans
    look looks get gets going goes comes come move moves push pushes key full exclusive
    analysis opinion editorial podcast newsletter photos photo pictures read listen
    us u.s american americans america people state states official officials
    monday tuesday wednesday thursday friday saturday sunday morning evening night
    politics political actively aim aims aimed meet meets meeting hold holds held urge urges
    urged blame blames blamed pass passes passed seek seeks warn warns slam slams claim claims
    ask asks win wins lose loses hit hits face faces amid ahead source sources reportedly
    issue issues deal deals move moves story stories talk talks year's latest's killing
    area areas public rate rates group groups case cases man woman men women life lives
    home world nation national country city county leader leaders member members rule rules
    rep reps sen sens gov govt takeaway takeaways point points one two three four five six seven
    eight nine ten dozens hundreds thousands millions memo exclusive explainer opinion analysis
    republican democrat democratic conservative conservatives liberal liberals progressive
    progressives law laws lawmaker lawmakers
    january february march april may june july august september october november december
    """.split()
)


@dataclass
class Headline:
    title: str
    link: str
    outlet: str
    published: datetime | None
    categories: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "link": self.link, "outlet": self.outlet, "published": iso(self.published)}


@dataclass
class TopicSnapshot:
    generated_at: datetime
    headlines: dict[str, list[Headline]]           # category -> headlines (newest first)
    trending: dict[str, list[dict[str, Any]]]      # category -> [{term, outlets, headlines}]
    feed_status: list[dict[str, Any]]
    # Every headline title fetched this run (not saved): used to recognise news shares.
    all_titles: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": iso(self.generated_at),
            "headlines": {k: [h.to_dict() for h in v] for k, v in self.headlines.items()},
            "trending": self.trending,
            "feed_status": self.feed_status,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TopicSnapshot":
        heads = {
            k: [Headline(h["title"], h.get("link", ""), h.get("outlet", ""), parse_time(h.get("published")), [k])
                for h in v]
            for k, v in (d.get("headlines") or {}).items()
        }
        return cls(parse_time(d.get("generated_at")) or datetime.min, heads, d.get("trending") or {},
                   d.get("feed_status") or [])


def _text(el: Any) -> str:
    return (el.text or "").strip() if el is not None else ""


def _parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        return parse_time(dt)
    except (TypeError, ValueError, IndexError):
        return parse_time(value)


def parse_feed(xml: bytes | str, feed_name: str) -> list[Headline]:
    """Parses RSS 2.0 or Atom into headlines. Raises ValueError on unreadable XML."""
    try:
        root = SafeET.fromstring(xml)
    except Exception as exc:  # defusedxml raises several exception types
        raise ValueError(f"not a readable RSS/Atom feed ({type(exc).__name__})") from exc
    items: list[Headline] = []
    for item in root.iter("item"):
        title = html_to_text(_text(item.find("title")))
        link = _text(item.find("link"))
        source_el = item.find("source")
        outlet = _text(source_el) or feed_name
        if source_el is not None and title.endswith(" - " + outlet):
            title = title[: -len(" - " + outlet)]
        published = _parse_date(_text(item.find("pubDate"))) or parse_time(
            _text(item.find("{http://purl.org/dc/elements/1.1/}date"))
        )
        if title:
            items.append(Headline(title, link, outlet, published))
    for entry in root.iter(ATOM + "entry"):
        title = html_to_text(_text(entry.find(ATOM + "title")))
        link_el = entry.find(ATOM + "link")
        link = link_el.get("href", "") if link_el is not None else ""
        published = parse_time(_text(entry.find(ATOM + "published")) or _text(entry.find(ATOM + "updated")))
        if title:
            items.append(Headline(title, link, feed_name, published))
    return items


def fetch_headlines(http: Http, cfg: Config, now: datetime) -> tuple[list[Headline], list[dict[str, Any]]]:
    max_age = timedelta(hours=float(cfg.get("news.max_age_hours", 48)))
    headlines: list[Headline] = []
    status: list[dict[str, Any]] = []
    seen: set[str] = set()
    for feed in cfg.feeds:
        try:
            raw = http.get_bytes(feed["url"])
            items = parse_feed(raw, feed["name"])
        except (HttpError, ValueError) as exc:
            status.append({"name": feed["name"], "ok": False, "items": 0, "error": str(exc)[:200]})
            continue
        kept = 0
        for h in items:
            if h.published and (now - h.published > max_age or h.published - now > timedelta(hours=2)):
                continue
            key = re.sub(r"\W+", " ", h.title.lower()).strip()
            if key in seen:
                continue
            seen.add(key)
            headlines.append(h)
            kept += 1
        status.append({"name": feed["name"], "ok": True, "items": kept, "error": ""})
    return headlines, status


LENGTH_BONUS = {1: 1.0, 2: 1.35, 3: 1.2}
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*|\d+")


def _base(word: str) -> str:
    w = word.lower().replace("’", "'")
    return w[:-2] if w.endswith("'s") else w


def proper_words(headlines: list[Headline]) -> set[str]:
    """Words written with a capital letter mid-sentence in sentence-case headlines
    ("Senate confirms Warsh as Fed chair" -> warsh, senate, fed). Title Case headlines
    are skipped: there, capitals say nothing about names."""
    proper: set[str] = set()
    for h in headlines:
        words = _WORD_RE.findall(h.title)
        alpha = [w for w in words if w[0].isalpha()]
        if len(alpha) < 4:
            continue
        if sum(1 for w in alpha if w[0].isupper()) / len(alpha) > 0.6:
            continue
        for i, w in enumerate(words):
            if i > 0 and w[0].isupper() and len(w) > 1:
                proper.add(_base(w))
    return proper


def _distinctive(phrase: str, known: set[str]) -> set[str]:
    return {
        w for w in (_base(x) for x in phrase.split())
        if w not in STOPWORDS and w not in HEADLINE_NOISE and w not in known
    }


def broad_words(headlines: list[Headline], share: float = 0.06) -> set[str]:
    """Words in so many headlines (a president's name, say) that alone they say nothing."""
    if len(headlines) < 30:
        return set()
    seen: dict[str, int] = defaultdict(int)
    for h in headlines:
        for w in {_base(t) for t in tokens(h.title)}:
            seen[w] += 1
    return {w for w, n in seen.items() if n / len(headlines) >= share}


def keyword_vocabulary(keywords: list[str]) -> set[str]:
    vocab: set[str] = set()
    for kw in keywords:
        for w in re.findall(r"[a-z0-9']+", str(kw).lstrip("=").lower()):
            vocab.add(_base(w))
    return vocab


def _candidate_phrases(title: str) -> set[str]:
    toks = [t for t in tokens(title) if not t.startswith("#")]
    out: set[str] = set()
    for i in range(len(toks)):
        for n in (1, 2, 3):
            j = i + n
            if j > len(toks):
                break
            first, last = toks[i], toks[j - 1]
            if not (_is_content_word(first) and _is_content_word(last)):
                continue
            if _base(first) in HEADLINE_NOISE or _base(last) in HEADLINE_NOISE:
                continue
            if n == 1 and len(first) < 3:
                continue
            if n > 1 and (last.endswith("'s") or last.endswith("’s")):
                continue  # "overrides trump's" is a fragment
            out.add(_base(first) if n == 1 else " ".join(toks[i:j]))
    return out


def trending_terms(
    headlines: list[Headline],
    exclude: KeywordMatcher | None,
    limit: int = 8,
    min_outlets: int = 2,
    proper: set[str] | None = None,
    known: set[str] | None = None,
    broad: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Story terms used by at least `min_outlets` different outlets, best first.

    A single word only counts if it is a name (see proper_words). Longer phrases need a
    name in them or at least three outlets. Phrases made only of words the topic
    keywords already cover (`known`) add nothing to the searches and are skipped.
    """
    proper = proper if proper is not None else proper_words(headlines)
    known = known or set()
    broad = broad or set()
    outlets: dict[str, set[str]] = defaultdict(set)
    count: dict[str, int] = defaultdict(int)
    stories: dict[str, set[int]] = defaultdict(set)
    for i, h in enumerate(headlines):
        for ph in _candidate_phrases(h.title):
            outlets[ph].add(h.outlet.lower())
            count[ph] += 1
            stories[ph].add(i)
    scored = []
    for ph, outs in outlets.items():
        if len(outs) < min_outlets:
            continue
        if exclude is not None and exclude.find(ph) and " ".join(exclude.find(ph)) == ph:
            continue  # the phrase is just one of the category's own keywords
        words = [_base(w) for w in ph.split()]
        content = [w for w in words if w not in STOPWORDS]
        if all(w in known or w in HEADLINE_NOISE for w in content):
            continue
        has_name = any(w in proper and w not in known and w not in broad for w in content)
        if len(words) == 1 and not has_name:
            continue
        if len(words) > 1 and not has_name and len(outs) < 3:
            continue
        # Two-word phrases ("kamala harris") beat single words; three words get less, since
        # the shorter phrase inside them is the better search ("epstein files" > "epstein files bill").
        score = len(outs) * LENGTH_BONUS.get(len(words), 1.0) * (1.3 if has_name else 1.0)
        scored.append((score, count[ph], ph))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    chosen: list[tuple[float, int, str]] = []
    for item in scored:
        ph = item[2]
        # Skip a phrase that is part of (or contains) one already chosen, or that mostly
        # comes from the same headlines (another wording of the same story).
        if any(f" {ph} " in f" {c[2]} " or f" {c[2]} " in f" {ph} " for c in chosen):
            continue
        mine = stories[ph]
        if any(len(mine & stories[c[2]]) >= 0.5 * min(len(mine), len(stories[c[2]])) for c in chosen):
            continue
        # ...or that repeats a key word of a chosen story ("trump's epstein" after
        # "epstein files"). Broad words count here: they still mark the same story.
        key_words = _distinctive(ph, known)
        if any(key_words & _distinctive(c[2], known) for c in chosen):
            continue
        chosen.append(item)
        if len(chosen) >= limit:
            break
    return [
        {"term": ph, "outlets": len(outlets[ph]), "headlines": count[ph]}
        for _, _, ph in chosen
    ]


def discover(http: Http, cfg: Config, now: datetime, previous: TopicSnapshot | None = None) -> TopicSnapshot:
    headlines, feed_status = fetch_headlines(http, cfg, now)
    if not headlines and previous is not None:
        # Every feed failed: keep using the last good snapshot rather than nothing.
        previous.feed_status = feed_status
        return previous

    matchers = {c.slug: KeywordMatcher(c.keywords) for c in cfg.categories if c.slug != "other"}
    by_cat: dict[str, list[Headline]] = defaultdict(list)
    for h in headlines:
        cats = [slug for slug, m in matchers.items() if m.matches(h.title)]
        h.categories = cats or ["other"]
        for slug in h.categories:
            by_cat[slug].append(h)

    limit = int(cfg.get("site.headlines_per_category", 12))
    proper = proper_words(headlines)
    known = keyword_vocabulary([kw for c in cfg.categories for kw in c.keywords])
    broad = broad_words(headlines)
    candidates: dict[str, list[dict[str, Any]]] = {}
    out_heads: dict[str, list[Headline]] = {}
    oldest = datetime.min.replace(tzinfo=now.tzinfo)
    for cat in cfg.categories:
        items = sorted(by_cat.get(cat.slug, []), key=lambda h: h.published or oldest, reverse=True)
        out_heads[cat.slug] = items[:limit]
        candidates[cat.slug] = trending_terms(items, matchers.get(cat.slug), limit=30, proper=proper, known=known,
                                             broad=broad)

    # A term trending in many categories at once (a president's name, say) is too broad
    # to be a useful search for any one of them.
    spread: dict[str, int] = defaultdict(int)
    for terms in candidates.values():
        for t in terms:
            spread[t["term"]] += 1
    trending = {
        slug: [t for t in terms if spread[t["term"]] < 4][:8] for slug, terms in candidates.items()
    }
    return TopicSnapshot(now, out_heads, trending, feed_status, [h.title for h in headlines])
