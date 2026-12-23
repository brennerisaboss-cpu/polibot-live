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
is probably just ice, so acronyms count as everyday words there.
"""

from __future__ import annotations

import re
from typing import Iterable

from .config import Config
from .lean import LeanTagger
from .text import KeywordMatcher, hashtags, looks_english


LONG_TEXT = 100      # words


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
        self.acronyms = {k.lower() for c in cfg.categories for k in c.keywords if k.isupper()}
        self.weak |= {t for t in trending if " " not in t}
        # Trending words that aren't topic keywords themselves ("clint", "california").
        self.names = trending - _plain(k for c in cfg.categories for k in c.keywords)
        self.tagger = LeanTagger(cfg.lexicon)

    def categories(self, text: str) -> list[str]:
        """Topics for a post (at most 3), or [] if it isn't clearly political."""
        if not looks_english(text):
            return []
        anchored = self.anchor.matches(text)
        if not anchored and (self.adult.matches(text) or self.adult_tags & set(hashtags(text))):
            return []
        hits_by_cat = {slug: set(m.find(text)) for slug, m in self.matchers.items()}
        hits: set[str] = set().union(*hits_by_cat.values()) if hits_by_cat else set()
        cats = [slug for slug, h in hits_by_cat.items() if h and slug != "other"]
        if not cats and hits_by_cat.get("other"):
            cats = ["other"]
        if hits:
            # "other" matches only on what's trending, and political outlets also cover film
            # stars and storms, so there a trending name needs political words beside it.
            finance = self.finance.matches(text)
            weak = self.weak | (self.acronyms if _all_capitals(text) else set()) | ({"doge"} if finance else set())
            specific = any(h in self.trending or h not in weak for h in hits)
            others = hits - self.product
            clear = others - self.ambiguous - self.names
            pair = (len(others) >= 2 and (clear or len(text.split()) <= LONG_TEXT)) or (hits & self.product and clear)
            pair = pair and not finance
            if anchored or (cats != ["other"] and (specific or pair)):
                return cats[:3]
        lean, _ = self.tagger.lean(text)
        roles = {self.tagger.lexicon.tactics[t].role for t in self.tagger.tactics(text)}
        if lean != "unclear" or "political" in roles:
            return cats[:3] or ["other"]
        return cats[:3] if hits and roles - {"promo"} else []
