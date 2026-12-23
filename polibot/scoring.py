"""Bot-likeness scoring.

Each post gets 0-100 points from independent signals about the account and about how
the message was posted. No single signal is enough to be flagged on its own, except
pasting the same comment again and again; otherwise a post needs several to cross the
threshold. Every point is recorded with a plain-language reason.

Scoring also finds campaigns: the same message from several accounts. A campaign is
reported whether or not the individual accounts look automated, because the repetition
itself is the evidence.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable

from .dedupe import near_duplicate_groups
from .models import Post
from .text import URL_RE, fingerprint, hashtags, opinion_cues, repeats_headline, shingles

# name + 6 or more digits (x.com/user84736251), or long random-looking strings.
_DIGITS_RE = re.compile(r"^[a-z_.\-]*?[a-z][a-z_.\-]*\d{6,}$", re.IGNORECASE)
_RANDOM_RE = re.compile(r"^[a-z0-9]{14,}$", re.IGNORECASE)
# Reddit's suggested usernames: Word-Word-1234 / Word_Word_1234
_REDDIT_GEN_RE = re.compile(r"^[A-Z][a-z]+[-_][A-Z][a-z]+[-_]?\d{2,4}$")


def generated_handle(platform: str, handle: str | None) -> bool:
    if not handle:
        return False
    h = handle.split(".")[0] if platform == "bluesky" else handle  # drop ".bsky.social"
    h = h.lstrip("@")
    if _DIGITS_RE.match(h):
        return True
    if platform == "reddit" and _REDDIT_GEN_RE.match(h):
        return True
    if _RANDOM_RE.match(h):
        digits = sum(c.isdigit() for c in h)
        vowels = sum(c in "aeiou" for c in h.lower())
        return digits >= 3 and vowels <= len(h) // 5
    return False


# Signals about the account itself (as opposed to how a message was posted).
ACCOUNT_SIGNALS = {
    "new_account_30d", "new_account_90d", "very_high_volume", "high_volume", "follow_ratio",
    "no_avatar", "no_bio", "generated_handle", "declared_bot", "negative_karma", "established",
}
PROMO_TACTICS = {"spam_promo", "engagement_bait"}
BURST_POSTS, BURST_WINDOW = 12, timedelta(hours=6)
# An account's comments that are copies of another of its own: more than a person repeating
# a point, and what reply spam looks like.
PASTE_MANY, PASTE_FLOOD = 6, 10
# How often one account must repeat a link before it counts as pushing it.
LINK_REPEATS = 5

Known = Callable[[str], dict[str, set[str]]]


class Scorer:
    def __init__(self, settings: dict[str, Any], tactic_labels: dict[str, str] | None = None):
        self.w: dict[str, int] = {k: int(v) for k, v in (settings.get("weights") or {}).items()}
        self.coord_min = int(settings.get("coordination_min_accounts", 3))
        self.set_aside_news = bool(settings.get("set_aside_neutral_news", True))
        self.tactic_labels = tactic_labels or {}
        self.campaigns: list[dict[str, Any]] = []
        # Same-message groups that were not counted, for the check-sources report.
        self.not_counted: list[dict[str, Any]] = []

    def _add(self, post: Post, code: str, label: str) -> None:
        pts = self.w.get(code, 0)
        if pts:
            post.reasons.append({"code": code, "label": label, "points": pts})

    def score_all(
        self,
        posts: list[Post],
        now: datetime,
        extra_texts: list[tuple[str, str, str]] | None = None,
        headlines: list[str] | None = None,
        known: Known | None = None,
    ) -> None:
        """Scores posts in place and fills self.campaigns.

        `extra_texts` are (account_ref, text, platform) of recently flagged posts from
        earlier runs. `known(fingerprint)` returns the accounts, by platform, that posted
        that exact message in the last days, so a campaign spread over many runs is still
        recognised. `headlines` are current news headlines.
        """
        extra_texts = extra_texts or []
        texts = [p.text for p in posts] + [t for _, t, _ in extra_texts]
        refs = [p.account.ref for p in posts] + [r for r, _, _ in extra_texts]
        platforms = [p.platform for p in posts] + [pl for _, _, pl in extra_texts]
        prints = [fingerprint(t) for t in texts]
        groups = near_duplicate_groups(texts, min_tokens=8)
        group_of: dict[int, list[int]] = {i: g for g in groups for i in g}

        headline_sets = [h for h in (set(shingles(t)) for t in (headlines or [])) if len(h) >= 3]
        is_headline = [repeats_headline(p.text, p.link_title) for p in posts]
        # If one copy of a message is the headline of the page it links to, they all are.
        for g in groups:
            if any(i < len(posts) and is_headline[i] for i in g) or _is_news_share(texts[g[0]], headline_sets):
                for i in g:
                    if i < len(posts):
                        is_headline[i] = True

        per_account: dict[str, list[Post]] = defaultdict(list)
        for p in posts:
            per_account[p.account.ref].append(p)
        link_share = {
            ref: sum(1 for p in mine if _has_link(p)) / len(mine) for ref, mine in per_account.items()
        }
        bursts = {ref: b for ref, mine in per_account.items() if (b := _burst(mine))}
        pasted: Counter = Counter()        # account -> its comments that it posted 3+ times
        for g in groups:
            pasted.update({ref: n for ref, n in Counter(refs[i] for i in g).items() if n >= 3})
        declared = {p.account.ref for p in posts if p.account.declared_bot}
        account_points: dict[str, int] = {}
        crowds: dict[int, dict[str, set[str]]] = {}

        for i, post in enumerate(posts):
            post.reasons = []
            a = post.account
            self._account_signals(post, now)
            account_points[a.ref] = sum(r["points"] for r in post.reasons)

            group = group_of.get(i, [i])
            # Accounts posting this message, by platform. The largest single-platform count
            # is used: one person cross-posting to three networks is not three people.
            crowd: dict[str, set[str]] = defaultdict(set)
            for j in group:
                crowd[platforms[j]].add(refs[j])
            if known is not None:
                for fp in {prints[j] for j in group if prints[j]}:
                    for platform, accounts in known(fp).items():
                        crowd[platform] |= accounts
            n_acc = max(len(accts) for accts in crowd.values())
            repeats = sum(1 for j in group if refs[j] == a.ref)
            coordinated = n_acc >= self.coord_min and not is_headline[i]
            if coordinated:
                code = "coordinated_large" if n_acc >= 10 else "coordinated"
                self._add(post, code, f"Same message posted by {n_acc} different accounts")
                crowds[i] = crowd
            post.cluster_accounts = n_acc if coordinated else 1
            if repeats >= 3:
                n = pasted[a.ref]
                self._add(post, "copy_paste_flood" if n >= PASTE_FLOOD else "copy_paste_many" if n >= PASTE_MANY
                          else "copy_paste", f"This account posted near-identical text {repeats} times"
                          + (f" ({n} pasted comments in all)" if n > repeats else ""))
            if a.ref in bursts:
                count, span = bursts[a.ref]
                self._add(post, "burst", f"{count} posts from this account within {_fmt_span(span)}")
            if len(hashtags(post.text)) >= 5:
                self._add(post, "hashtag_stuffing", f"{len(hashtags(post.text))} hashtags in one post")
            post.reasons += self.tactic_reasons(post.tactics)
            post.score = total(post.reasons)
            post.facts = {
                "link": _has_link(post),
                "headline": is_headline[i],
                # Accounts posting a self-declared bot's exact message are the same feed.
                "automated": bool(a.declared_bot) or any(refs[j] in declared for j in group),
                "feed": len(per_account[a.ref]) >= 3 and link_share[a.ref] >= 0.7,
                "repeats": repeats,
                "coordinated": coordinated,
            }
            post.set_aside = self.set_aside_reason(
                lean=post.lean, lean_terms=post.lean_terms, tactics=post.tactics, text=post.text, **post.facts)

        self.campaigns = self._campaigns(posts, group_of, crowds, prints, account_points)
        self.not_counted = []
        for g in groups:
            here = [i for i in g if i < len(posts)]
            accounts = {(platforms[i], refs[i]) for i in here}
            if len(accounts) >= self.coord_min and not any(i in crowds for i in here):
                self.not_counted.append({
                    "accounts": len(accounts), "text": posts[here[0]].text,
                    "title": next((posts[i].link_title for i in here if posts[i].link_title), ""),
                    "why": "headline share" if is_headline[here[0]] else "too few accounts on one platform",
                })

    def _account_signals(self, post: Post, now: datetime) -> None:
        a = post.account
        age = a.age_days(now)
        if age is not None:
            if age < 30:
                self._add(post, "new_account_30d", f"Account is {_days(age)} old")
            elif age < 90:
                self._add(post, "new_account_90d", f"Account is {_days(age)} old")
        ppd = a.posts_per_day(now)
        if age is None and a.posts_24h is not None:
            if a.posts_24h > 72:
                self._add(post, "very_high_volume" if a.posts_24h > 144 else "high_volume",
                          f"At least {a.posts_24h} posts in the last 24 hours")
        elif ppd is not None and age is not None and age >= 1:
            if ppd > 144:
                self._add(post, "very_high_volume", f"Averages {ppd:,.0f} posts a day (one every {1440 / ppd:.0f} min)")
            elif ppd > 72:
                self._add(post, "high_volume", f"Averages {ppd:,.0f} posts a day")
        if a.following is not None and a.followers is not None and a.following >= 500:
            if a.followers < a.following * 0.05:
                self._add(post, "follow_ratio", f"Follows {a.following:,} accounts but has {a.followers:,} followers")
        if a.has_avatar is False:
            self._add(post, "no_avatar", "No profile picture")
        if a.has_bio is False:
            self._add(post, "no_bio", "Empty profile description")
        if generated_handle(a.platform, a.handle):
            self._add(post, "generated_handle", "Username looks auto-generated")
        if a.declared_bot:
            self._add(post, "declared_bot", "Account says it is automated")
        karma = a.extra.get("comment_karma")
        if isinstance(karma, int) and karma < 0:
            self._add(post, "negative_karma", "Negative comment karma")
        # A large audience built over time is a sign of a real publisher or person.
        if a.followers is not None and a.followers >= 5000 and age is not None and age >= 180 and not a.declared_bot:
            self._add(post, "established", f"Established account with {a.followers:,} followers")

    def tactic_reasons(self, tactics: list[str]) -> list[dict[str, Any]]:
        pts = self.w.get("tactic", 0)
        if not pts:
            return []
        return [{"code": f"tactic:{c}", "label": f"Uses a known tactic: {self.tactic_labels.get(c, c)}", "points": pts}
                for c in tactics[:2]]

    def _campaigns(
        self, posts: list[Post], group_of: dict[int, list[int]], crowds: dict[int, dict[str, set[str]]],
        prints: list[str], account_points: dict[str, int],
    ) -> list[dict[str, Any]]:
        """One entry per message posted by at least coord_min accounts on one platform,
        except items that only news relays carry (the same rule as for single posts)."""
        out = []
        done: set[int] = set()
        for i, crowd in crowds.items():
            if i in done:
                continue
            members = [j for j in group_of.get(i, [i]) if j < len(posts)]
            done.update(members)
            mine = [posts[j] for j in members]
            # News bots and link feeds carrying the same item, with no message of their own.
            if all(p.set_aside for p in mine) and any(p.facts["automated"] or p.facts["feed"] for p in mine):
                continue
            suspicious = {p.account.ref for p in mine if account_points.get(p.account.ref, 0) >= 20}
            out.append({
                "posts": mine,
                "prints": sorted({prints[j] for j in members if prints[j]}),
                "accounts": {k: set(v) for k, v in crowd.items()},
                "suspicious": suspicious,
                "automated": {p.account.ref for p in mine if p.account.declared_bot},
            })
        return out

    def set_aside_reason(
        self, *, lean: str, lean_terms: list[str], tactics: list[str], text: str, link: bool = False,
        headline: bool = False, automated: bool = False, feed: bool = False, repeats: int = 1,
        coordinated: bool = False,
    ) -> str:
        """Most accounts that score as bots only relay the news (headline bots, RSS mirrors,
        bill trackers). Returns why a bot-like post is set aside (counted, not shown), or ""
        to show it.

        - Repeating a page's headline is set aside, whatever words the headline contains,
          unless one account pushes the same link LINK_REPEATS times.
        - Self-declared bots, and accounts posting the same message as one, are shown only
          when they push a message: a persuasion tactic, or two different loaded terms.
        - Accounts that mostly post links follow the same rule, unless they repeat a link.
        - Everyone else is shown, except for link posts with no sign of a message.
        """
        if not self.set_aside_news:
            return ""
        pushes = bool(set(tactics) - PROMO_TACTICS) or len(set(lean_terms)) >= 2
        if headline and repeats < LINK_REPEATS:
            return "Repeats the headline of the page it links to"
        if automated:
            return "" if pushes else "Self-declared automated account (no clear political messaging)"
        if feed:
            return "" if pushes or repeats >= LINK_REPEATS else "Account mostly posts links (news feed)"
        if lean != "unclear" or tactics or (coordinated and not link):
            return ""
        if link and repeats < LINK_REPEATS and not opinion_cues(text):
            return "Link share with no message of its own"
        return ""


def total(reasons: list[dict[str, Any]]) -> int:
    return max(0, min(100, sum(int(r["points"]) for r in reasons)))


def _days(age: float) -> str:
    n = int(age)
    return "less than a day" if n < 1 else "1 day" if n == 1 else f"{n} days"


def _burst(mine: list[Post]) -> tuple[int, timedelta] | None:
    """The busiest BURST_WINDOW of an account, if it holds at least BURST_POSTS posts."""
    times = sorted(p.created_at for p in mine)
    best: tuple[int, timedelta] | None = None
    start = 0
    for end, t in enumerate(times):
        while t - times[start] > BURST_WINDOW:
            start += 1
        n = end - start + 1
        if n >= BURST_POSTS and (best is None or n > best[0]):
            best = (n, t - times[start])
    return best


def _has_link(post: Post) -> bool:
    return post.has_link or bool(URL_RE.search(post.text))


def _is_news_share(text: str, headline_sets: list[set[str]]) -> bool:
    words = set(shingles(text))
    if not words:
        return False
    for h in headline_sets:
        overlap = len(h & words)
        if overlap / len(h) >= 0.7 or overlap / len(words) >= 0.5:
            return True
    return False


def _fmt_span(span: timedelta) -> str:
    minutes = int(span.total_seconds() // 60)
    if minutes < 60:
        return f"{max(minutes, 1)} min"
    return f"{minutes // 60} h {minutes % 60} min"
