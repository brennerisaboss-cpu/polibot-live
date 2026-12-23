"""Text cleanup, tokenising, n-grams and keyword matching."""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from html.parser import HTMLParser
from typing import Iterable

# Links, including the shortened form apps display ("apnews.com/article/nvid...").
URL_RE = re.compile(r"https?://\S+|www\.\S+|(?<![\w@#.])(?:[a-z0-9-]+\.)+[a-z]{2,}/\S*", re.IGNORECASE)
MENTION_RE = re.compile(r"(?<![\w@])@[\w.\-]+(?:@[\w.\-]+)?")
# Nostr's codes for people (npub, nprofile) and for posts (note, nevent, naddr).
NOSTR_PERSON_RE = re.compile(r"@?(?:nostr:)?\b(?:npub|nprofile)1[02-9ac-hj-np-z]{20,}", re.IGNORECASE)
NOSTR_POST_RE = re.compile(r"(?:nostr:)?\b(?:note|nevent|naddr)1[02-9ac-hj-np-z]{20,}", re.IGNORECASE)
HASHTAG_RE = re.compile(r"(?<![\w#])#(\w{2,})")
TOKEN_RE = re.compile(r"#?[a-z0-9]+(?:['’\-][a-z0-9]+)*")
WS_RE = re.compile(r"\s+")

# English stopwords plus a few social-media fillers. Kept short on purpose: phrases
# may contain stopwords in the middle ("stop the steal"), just not at the ends.
STOPWORDS = frozenset(
    """
    a about above after again against all also am an and any are aren't as at be because been
    before being below between both but by can can't cannot could couldn't did didn't do does
    doesn't doing don't down during each even ever every few for from further get gets got had
    hadn't has hasn't have haven't having he he'd he'll he's her here here's hers herself him
    himself his how how's i i'd i'll i'm i've if in into is isn't it it's its itself just let's
    like me more most much must mustn't my myself no nor not now of off on once only or other
    ought our ours ourselves out over own really same say says said shan't she she'd she'll
    she's should shouldn't so some still such than that that's the their theirs them themselves
    then there there's these they they'd they'll they're they've this those though through to
    too under until up upon us very was wasn't we we'd we'll we're we've were weren't what
    what's when when's where where's which while who who's whom why why's will with won't would
    wouldn't yes yet you you'd you'll you're you've your yours yourself yourselves
    lol lmao omg yeah yep nope ok okay oh u ur im dont doesnt didnt cant wont isnt thats
    gonna gotta wanna amp rt via one two also way thing things lot lots
    """.split()
)


# Common words that are never useful as a one-word "phrase" (they can still appear
# inside longer phrases).
GENERIC_UNIGRAMS = frozenset(
    """
    know want think need see look make take going time good bad great better best many every
    everyone anyone someone something nothing anything everything always never already another
    right left new old first last next back well sure years year day days today tomorrow
    yesterday said tell told come came give gave keep kept put seem seems try use used work
    works people guy guys man woman thank thanks please person stuff point pretty literally
    actually totally exactly absolutely agree true false bit kind sort part whole
    """.split()
)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(markup: str) -> str:
    """Converts post HTML (Mastodon) into plain text."""
    if not markup:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # malformed HTML: fall back to a crude strip
        return WS_RE.sub(" ", html.unescape(re.sub(r"<[^>]+>", " ", markup))).strip()
    return WS_RE.sub(" ", "".join(parser.parts)).strip()


_QUOTED_RE = re.compile(r"[\"“”‘][^\"“”‘’]{0,300}[\"“”’]")
_PERSON_RE = re.compile(r"\b(I|I'm|I've|I'd|I'll)\b|\b(my|me|mine|you|your|you're|y'all)\b")
_LOADED_RE = re.compile(
    r"\b(guilty|traitors?|disgrace(ful)?|shameful|corrupt|liars?|evil|idiots?|stupid|pathetic|clowns?|"
    r"treason|disgusting|outrageous|unbelievable|good riddance|lol|lmao|wtf|smh)\b",
    re.IGNORECASE,
)
_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF]")


_ENGLISH_COMMON = frozenset(
    """the a an of to and in is are was were be been it its that this these those for on with as at
    by from or but not no if so than then there their they them he she his her we our you your i my me
    have has had do does did will would can could should just about into over after what who which
    when where why how all any some more most very also only out up
    says said new first before against because while now people""".split()
)
# Everyday words of other languages written in the Latin alphabet.
_FOREIGN_COMMON = frozenset(
    """de la el los las en que del por con para una un es se su al como más pero est le les des du et une dans
    pour pas sur qui ce au aux avec sont der die das und ist nicht ein eine mit von zu auf den dem auch sich il di
    che non per sono della nel da os um uma não em na het een van niet op voor zijn och att det som är på
    w z na nie się jest ve bir bu için""".split()
) - _ENGLISH_COMMON
_WORD_RE = re.compile(r"[^\W\d_](?:[^\W\d_]|['’])*")


def has_words(text: str) -> bool:
    """False for comments of only emoji, links or @names: they say nothing by themselves."""
    return bool(re.search(r"[^\W\d_]{2}", MENTION_RE.sub(" ", URL_RE.sub(" ", text or ""))))


def looks_english(text: str) -> bool:
    """False for text that clearly isn't English: mostly another alphabet, or among 8 or more
    words, under 1 in 10 is a common English word (English prose runs at 30-50%) or
    another language's common words are more frequent. Shorter posts and hashtag strings are
    given the benefit of the doubt unless they hold two such words and fewer English ones."""
    # NFKC turns fancy "bold" letters into plain ones.
    plain = unicodedata.normalize("NFKC", URL_RE.sub(" ", HASHTAG_RE.sub(" ", text or "")))
    letters = [c for c in plain if c.isalpha()]
    if sum(1 for c in letters if c > "\u024f") > len(letters) / 2:
        return False
    words = [w.lower() for w in _WORD_RE.findall(plain)]
    english = sum(1 for w in words if w in _ENGLISH_COMMON)
    foreign = sum(1 for w in words if w in _FOREIGN_COMMON)
    if len(words) < 8:
        return foreign < 2 or english >= foreign
    return english / len(words) >= 0.10 and english >= foreign


def opinion_cues(text: str) -> list[str]:
    """Strong signs that a post voices an opinion rather than relaying news: an
    exclamation mark, I/my/you, a loaded word, or a string of emoji. Links and quoted
    speech are ignored. Deliberately narrow: "US" is not "us", capitals are not shouting."""
    t = URL_RE.sub(" ", text or "")
    t = _QUOTED_RE.sub(" ", t)
    cues = []
    if "!" in t:
        cues.append("exclamation")
    if _PERSON_RE.search(t):
        cues.append("first or second person")
    if _LOADED_RE.search(t):
        cues.append("loaded word")
    if len(_EMOJI_RE.findall(t)) >= 4:
        cues.append("emoji")
    return cues


def mask_mentions(text: str) -> str:
    """Replaces @usernames, so other people's names aren't stored or shown."""
    text = NOSTR_POST_RE.sub("[quoted post]", NOSTR_PERSON_RE.sub("@user", text or ""))
    return MENTION_RE.sub("@user", text)


def fingerprint(text: str, min_words: int = 8) -> str:
    """One-way id of a message's wording (links, mentions, case and punctuation ignored),
    or "" for messages too short to say anything about coordination."""
    words = [t.lstrip("#") for t in tokens(text)]
    if len(words) < min_words:
        return ""
    return hashlib.sha256(" ".join(words).encode("utf-8")).hexdigest()[:12]


def repeats_headline(text: str, title: str) -> bool:
    """True when a post is essentially the headline of the page it links to. Share buttons
    fill in the headline, so many unrelated people post the same words."""
    title_words = {t.lstrip("#") for t in tokens(title)}
    if len(title_words) < 4:
        return False
    words = [t.lstrip("#") for t in tokens(text)]
    if len(title_words & set(words)) / len(title_words) < 0.7:
        return False
    own = [w for w in words if w not in title_words and w not in STOPWORDS]
    return len(own) <= 8


def clean_display(text: str, limit: int = 1000) -> str:
    """Tidies text for display: collapses whitespace and truncates."""
    text = WS_RE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def normalize(text: str) -> str:
    """Lowercased text with links and @mentions replaced, used for analysis."""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("’", "'").replace("‘", "'")
    text = URL_RE.sub(" ", text)
    text = NOSTR_POST_RE.sub(" ", NOSTR_PERSON_RE.sub(" ", text))
    text = MENTION_RE.sub(" ", text)
    return WS_RE.sub(" ", text.lower()).strip()


def tokens(text: str) -> list[str]:
    """Tokens of normalised text. Hashtags keep their '#'."""
    return [t.replace("’", "'") for t in TOKEN_RE.findall(normalize(text))]


def hashtags(text: str) -> list[str]:
    return ["#" + h.lower() for h in HASHTAG_RE.findall(text or "")]


def _is_content_word(tok: str) -> bool:
    if tok in STOPWORDS:
        return False
    if tok.startswith("#"):
        return False
    if len(tok) < 3 and not tok.isdigit():
        return tok in {"ai", "us", "uk", "eu", "2a"}
    return not tok.isdigit() or len(tok) == 4  # keep years like 2028


def ngrams(toks: list[str], max_n: int = 4) -> set[str]:
    """Distinct phrases of 1..max_n words that don't start or end with a stopword.

    Hashtags are returned as their own features and never joined into phrases.
    """
    out: set[str] = set()
    words: list[str] = []
    runs: list[list[str]] = []
    for t in toks:
        if t.startswith("#"):
            if len(t) > 2:
                out.add(t)
            if words:
                runs.append(words)
            words = []
        else:
            words.append(t)
    if words:
        runs.append(words)
    for run in runs:
        n_words = len(run)
        for i in range(n_words):
            if not _is_content_word(run[i]):
                continue
            for n in range(1, max_n + 1):
                j = i + n
                if j > n_words:
                    break
                last = run[j - 1]
                if not _is_content_word(last):
                    continue
                if n == 1 and run[i] in GENERIC_UNIGRAMS:
                    continue
                out.add(" ".join(run[i:j]))
    return out


def shingles(text: str, size: int = 3) -> list[str]:
    """Word shingles used for near-duplicate detection."""
    toks = [t.lstrip("#") for t in tokens(text)]
    if len(toks) < size:
        return [" ".join(toks)] if toks else []
    return [" ".join(toks[i : i + size]) for i in range(len(toks) - size + 1)]


class KeywordMatcher:
    """Whole-word keyword matching.

    Keywords are matched case-insensitively, except ALL-CAPS acronyms of up to five
    letters (ICE, DOJ, AI) and keywords written with a leading "=" (=House), which
    must match the exact capitalisation.
    """

    def __init__(self, keywords: Iterable[str]):
        insensitive: list[str] = []
        sensitive: list[str] = []
        for kw in keywords:
            kw = str(kw).strip()
            if not kw:
                continue
            if kw.startswith("="):
                sensitive.append(kw[1:])
            elif kw.isupper() and len(kw.replace(".", "")) <= 5:
                sensitive.append(kw)
            else:
                insensitive.append(kw)
        self.keywords = insensitive + sensitive
        # Lowercased acronyms (ICE, DOJ): matched with exact case.
        self.exact = {k.lower() for k in sensitive if k.isupper()}
        self._ci = self._compile(insensitive, re.IGNORECASE)
        self._cs = self._compile(sensitive, 0)

    @staticmethod
    def _compile(words: list[str], flags: int) -> re.Pattern | None:
        if not words:
            return None
        # Longest first so "tax cuts" wins over "tax". A plural or possessive ending is
        # allowed ("borders", "tariff" -> "tariffs", "Trump's"); only the keyword itself is
        # captured, so find() reports "border" for "borders".
        alts = sorted(
            {re.escape(w).replace(r"\-", "\x00").replace(r"\ ", r"[\s\-]+").replace("\x00", r"[\s\-]?")
             for w in words},
            key=len, reverse=True,
        )
        return re.compile(r"(?<![\w#])#?(?P<kw>" + "|".join(alts) + r")(?:['’]s|es|s)?(?![\w])", flags)

    def find(self, text: str) -> list[str]:
        """The keywords found in text, lowercased, with spaces/hyphens normalised."""
        if not text:
            return []
        found: list[str] = []
        for pat in (self._ci, self._cs):
            if pat is not None:
                found.extend(re.sub(r"[\s\-]+", " ", m.group("kw").lower()) for m in pat.finditer(text))
        return found

    def matches(self, text: str) -> bool:
        if not text:
            return False
        return any(p is not None and p.search(text) for p in (self._ci, self._cs))
