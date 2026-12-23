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


# Words that break the link between a figure and the word said about them: "lying about Biden",
# "Biden is not a crook", "Trump says the press is corrupt".
_LINK_WORDS = (r"(?:not|never|no|isn['’]?t|aren['’]?t|wasn['’]?t|say|says|said|saying|call|calls|called|calling|claims?|"
               r"claimed|accuses?|accused|accusing|against|den(?:y|ies|ied)|warns?|warned|blames?|blamed|about|to the|"
               r"prosecut\w*|than|or|if|with|by|from|for)\b")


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

        words = "|".join(_term_regex(t) for t in lexicon.attacks.get("words", []))
        self._attacks: dict[str, tuple[re.Pattern, list[re.Pattern]]] = {}
        for lean, figures in lexicon.attacks.items():
            if lean == "words" or not words or not figures:
                continue
            who = "|".join(_term_regex(t) for t in figures)
            self._attacks[lean] = re.compile(rf"\b(?:{who})\b", re.IGNORECASE), [re.compile(p, re.IGNORECASE) for p in (
                # "corrupt Trump", "this lying old Biden", but not "lying about Biden"
                rf"\b(?P<word>{words})\W+(?:(?!{_LINK_WORDS})[\w'’]+\W+)?(?P<who>{who})\b",
                # "Trump's corruption", "Trump and his criminal friends"
                rf"\b(?P<who>{who})(?:['’]s?)?\W+(?:and\W+(?:his|her|their)\W+|(?!{_LINK_WORDS})[\w'’]+\W+)?(?P<word>{words})\b",
                # "Trump is the most dishonest, corrupt...", "Trump has spent a decade trying to destroy our democracy"
                rf"\b(?P<who>{who})\W+(?:is|are|was|were|has\W+(?:been|spent|become|always)|have\W+(?:been|become|always))"
                rf"\W+(?:(?!{_LINK_WORDS})[\w'’]+\W+){{0,6}}?(?P<word>{words})\b",
            )]

    def label(self, text: str) -> tuple[str, list[str]]:
        """The lean to show: from loaded phrases, or else from whom the comment attacks."""
        lean, terms = self.lean(text)
        return (lean, terms) if lean != "unclear" or terms else self.attack(text)

    def attack(self, text: str) -> tuple[str, list[str]]:
        """(lean, [figure, word]) when a comment attacks figures of one side only."""
        norm = normalize(text).replace("_", " ")
        found: dict[str, list[str]] = {}
        for sentence in re.split(r"[.!?\n]+", norm):
            named = [lean for lean, (figures, _) in self._attacks.items() if figures.search(sentence)]
            if len(named) != 1 or named[0] in found:
                continue                # "Trump calls Democrats corrupt": who says what is unclear
            for pattern in self._attacks[named[0]][1]:
                if m := pattern.search(sentence):
                    found[named[0]] = [m.group("who").lower(), m.group("word").lower()]
                    break
        return next(iter(found.items())) if len(found) == 1 else ("unclear", [])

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
