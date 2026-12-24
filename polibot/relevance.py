"""Decides whether a post is clearly political, and which topics it belongs to.

Every collected post passes through this filter. Search results and hashtag feeds contain
plenty of off-topic posts ("basketball court", "Gingerbread House", "Vice President of
Sales"), and the Bluesky live stream contains everything, so a single everyday word is
not enough. A post is kept when it matches a topic keyword AND at least one of:

- a specific keyword: any keyword not listed under `weak_terms` in config/topics.yaml
  (e.g. "deportation", "Supreme Court", "ICE"), or one of this run's trending news
  phrases (a single trending word like "California" counts as weak);
- two different topic keywords ("judge" + "border"), not both product names ("AI" +
  "social media", see `product_terms`) or a product and an ambiguous word ("AI" +
  "budget", see `ambiguous_terms`). This is not enough in crypto news (`finance_terms`),
  which uses many of the same words, nor for two ambiguous words in a long text;
- a political anchor word (`political_anchors`: Trump, Congress, Democrats...);
- political framing or a persuasion tactic from config/lexicon.yaml (self-promotion and
  scam tactics don't count: "message me directly" is not politics).

A trending name that belongs to no topic ("other") always needs an anchor word or framing.

With no topic keyword at all, a post is kept only for political framing or a tactic marked
`role: political` (discouraging voting), and goes to "other". Adult spam (`adult_terms`)
is dropped unless it holds an anchor word. Posts that don't look like
English are dropped (the word lists are English). In text written all in capitals, "ICE"
may be just ice, so it counts as an everyday word there.
"""

from __future__ import annotations

import re
from typing import Iterable

from .config import Config
from .lean import LeanTagger
from .text import KeywordMatcher, has_words, hashtags, looks_english


LONG_TEXT = 100      # words
# A site's front page with someone's referral code: https://example.cc/?ref=2vox7y
REFERRAL_RE = re.compile(r"https?://[^\s/?#]+/?\?(?:ref|referral|referrer|invite|aff|code|r)=\w+", re.IGNORECASE)


def _plain(terms: Iterable[str]) -> set[str]:
    return {re.sub(r"[\s\-]+", " ", t.lstrip("=").lower()) for t in terms}


def _all_capitals(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 20 and sum(c.isupper() for c in letters) > 0.7 * len(letters)


class TopicFilter:
    def __init__(self, cfg: Config, matchers: dict[str, KeywordMatcher], trending: Iterable[str] = ()):
        self.matchers = matchers
        self.anchor = KeywordMatcher(cfg.anchors)
        self.weak = _plain(cfg.weak_terms)
        self.product = _plain(cfg.product_terms)
        self.ambiguous = _plain(cfg.ambiguous_terms)
        trending = _plain(trending)
        # A trending phrase ("epstein files") is specific; a trending single word
        # ("california", "christmas") is as everyday as any weak term.
        self.trending = {t for t in trending if " " in t}
        self.finance = KeywordMatcher(cfg.finance_terms)
        self.adult = KeywordMatcher([t for t in cfg.adult_terms if not t.startswith("#")])
        self.adult_tags = {t.lower() for t in cfg.adult_terms if t.startswith("#")}
        self.weak |= {t for t in trending if " " not in t}
        # Trending words that aren't topic keywords themselves ("clint", "california").
        self.names = trending - _plain(k for c in cfg.categories for k in c.keywords)
        self.tagger = LeanTagger(cfg.lexicon)

    def readable(self, text: str) -> bool:
        """False for text without a single word (only emoji, links or names), text that isn't
        English, and adult spam."""
        if not has_words(text) or not looks_english(text):
            return False
        adult = self.adult.matches(text) or bool(self.adult_tags & set(hashtags(text)))
        return not adult or self.anchor.matches(text)

    def reply_categories(self, text: str, thread_topics: list[str]) -> list[str]:
        """Topics for a reply under a political post: the thread's, then its own. "Lock him
        up" says nothing by itself, but under a post about the DOJ it is about the DOJ.
        Adverts and crypto scams dropped into political threads aren't about anything."""
        if not self.readable(text):
            return []
        if self.is_advert(text):
            return []
        return list(dict.fromkeys([*thread_topics, *self.categories(text)]))[:3]

    def is_advert(self, text: str) -> bool:
        """True for scams and self-promotion with nothing political of their own. Scams change
        their wording all the time, so a bare referral link counts too."""
        return bool("promo" in self._roles(text) or REFERRAL_RE.search(text)) and not self.categories(text)

    def _roles(self, text: str) -> set[str]:
        return {self.tagger.lexicon.tactics[t].role for t in self.tagger.tactics(text)}

    def categories(self, text: str) -> list[str]:
        """Topics for a post (at most 3), or [] if it isn't clearly political."""
        if not self.readable(text):
            return []
        anchored = self.anchor.matches(text)
        hits_by_cat = {slug: set(m.find(text)) for slug, m in self.matchers.items()}
        hits: set[str] = set().union(*hits_by_cat.values()) if hits_by_cat else set()
        cats = [slug for slug, h in hits_by_cat.items() if h and slug != "other"]
        if not cats and hits_by_cat.get("other"):
            cats = ["other"]
        if hits:
            # "other" matches only on what's trending, and political outlets also cover film
            # stars and storms, so there a trending name needs political words beside it.
            finance = self.finance.matches(text)
            weak = self.weak | ({"ice"} if _all_capitals(text) else set()) | ({"doge"} if finance else set())
            specific = any(h in self.trending or h not in weak for h in hits)
            others = hits - self.product
            clear = others - self.ambiguous - self.names
            pair = (len(others) >= 2 and (clear or len(text.split()) <= LONG_TEXT)) or (hits & self.product and clear)
            pair = pair and not finance
            if anchored or (cats != ["other"] and (specific or pair)):
                return cats[:3]
        lean, _ = self.tagger.lean(text)
        roles = self._roles(text)
        if lean != "unclear" or "political" in roles:
            return cats[:3] or ["other"]
        return cats[:3] if hits and roles - {"promo"} else []
