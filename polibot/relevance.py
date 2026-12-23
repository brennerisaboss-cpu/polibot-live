"""Decides whether a post is clearly political, and which topics it belongs to.

Every collected post passes through this filter. Search results and hashtag feeds contain
plenty of off-topic posts ("basketball court", "Gingerbread House", "Vice President of
Sales"), and the Bluesky live stream contains everything, so a single everyday word is
not enough. A post is kept when it matches a topic keyword AND at least one of:

- a specific keyword: any keyword not listed under `weak_terms` in config/topics.yaml
  (e.g. "deportation", "Supreme Court", "ICE"), or one of this run's trending news
  phrases (a single trending word like "California" counts as weak);
- two different topic keywords ("judge" + "border"), not both product names ("AI" +
  "social media", see `product_terms`);
- a political anchor word (`political_anchors`: Trump, Congress, Democrats...);
- political framing or a persuasion tactic from config/lexicon.yaml (self-promotion and
  scam tactics don't count: "message me directly" is not politics).

A trending name that belongs to no topic ("other") always needs an anchor word or framing.

With no topic keyword at all, a post is kept only for political framing or a tactic marked
`role: political` (discouraging voting), and goes to "other". Posts that don't look like
English are dropped (the word lists are English).
"""

from __future__ import annotations

import re
from typing import Iterable

from .config import Config
from .lean import LeanTagger
from .text import KeywordMatcher, looks_english


class TopicFilter:
    def __init__(self, cfg: Config, matchers: dict[str, KeywordMatcher], trending: Iterable[str] = ()):
        self.matchers = matchers
        self.anchor = KeywordMatcher(cfg.anchors)
        self.weak = {re.sub(r"[\s\-]+", " ", w.lstrip("=").lower()) for w in cfg.weak_terms}
        self.product = {re.sub(r"[\s\-]+", " ", w.lstrip("=").lower()) for w in cfg.product_terms}
        trending = {re.sub(r"[\s\-]+", " ", t.lower()) for t in trending}
        # A trending phrase ("epstein files") is specific; a trending single word
        # ("california", "christmas") is as everyday as any weak term.
        self.trending = {t for t in trending if " " in t}
        self.weak |= {t for t in trending if " " not in t}
        self.tagger = LeanTagger(cfg.lexicon)

    def categories(self, text: str) -> list[str]:
        """Topics for a post (at most 3), or [] if it isn't clearly political."""
        if not looks_english(text):
            return []
        hits_by_cat = {slug: set(m.find(text)) for slug, m in self.matchers.items()}
        hits: set[str] = set().union(*hits_by_cat.values()) if hits_by_cat else set()
        cats = [slug for slug, h in hits_by_cat.items() if h and slug != "other"]
        if not cats and hits_by_cat.get("other"):
            cats = ["other"]
        if hits:
            # "other" matches only on what's trending, and political outlets also cover film
            # stars and storms, so there a trending name needs political words beside it.
            specific = any(h in self.trending or h not in self.weak for h in hits)
            if self.anchor.matches(text) or (cats != ["other"] and (specific or (len(hits) >= 2 and hits - self.product))):
                return cats[:3]
        lean, _ = self.tagger.lean(text)
        roles = {self.tagger.lexicon.tactics[t].role for t in self.tagger.tactics(text)}
        if lean != "unclear" or "political" in roles:
            return cats[:3] or ["other"]
        return cats[:3] if hits and roles - {"promo"} else []
