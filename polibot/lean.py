"""Labels the political framing (lean) and persuasion tactics of a message."""

from __future__ import annotations

import re

from .config import Lexicon
from .text import normalize

LEANS = ("left", "right", "other", "unclear")


def _term_regex(term: str) -> str:
    """Regex for a lexicon term: flexible about spaces, hyphens and apostrophes."""
    escaped = re.escape(term.lstrip("#"))
    escaped = escaped.replace(r"\-", "\x00").replace(r"\ ", "\x01").replace("'", "['’]?")
    return escaped.replace("\x00", r"[\s\-]?").replace("\x01", r"[\s\-]+")


class LeanTagger:
    def __init__(self, lexicon: Lexicon):
        self.lexicon = lexicon
        self._patterns: dict[str, re.Pattern] = {}
        for lean, terms in lexicon.leans.items():
            # Hashtag entries ("#maga") only match the hashtag itself, so a left-leaning
            # "maga cult" is not also counted as the right-leaning "#maga".
            tags = sorted({_term_regex(t) for t in terms if t.startswith("#")}, key=len, reverse=True)
            words = sorted({_term_regex(t) for t in terms if not t.startswith("#")}, key=len, reverse=True)
            parts = []
            if words:
                parts.append(r"(?<![\w])#?(?:" + "|".join(words) + r")(?![\w])")
            if tags:
                parts.append(r"(?<![\w#])#(?:" + "|".join(tags) + r")(?![\w])")
            if parts:
                self._patterns[lean] = re.compile("|".join(parts), re.IGNORECASE)

    def lean(self, text: str) -> tuple[str, list[str]]:
        """Returns (lean, matched_terms). A lean needs more matches than any other lean."""
        norm = normalize(text)
        hits: dict[str, list[str]] = {}
        for lean, pat in self._patterns.items():
            found = [m.group(0).lower() for m in pat.finditer(norm)]
            if found:
                hits[lean] = found
        if not hits:
            return "unclear", []
        ranked = sorted(hits.items(), key=lambda kv: len(kv[1]), reverse=True)
        best, best_terms = ranked[0]
        if len(ranked) > 1 and len(ranked[1][1]) == len(best_terms):
            terms = sorted({t for _, ts in ranked for t in ts})
            return "unclear", terms[:6]
        return best, sorted(set(best_terms))[:6]

    def tactics(self, text: str) -> list[str]:
        found = []
        norm = normalize(text)
        for code, tactic in self.lexicon.tactics.items():
            if any(p.search(norm) for p in tactic.patterns):
                found.append(code)
        return found
