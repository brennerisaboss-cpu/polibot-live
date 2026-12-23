"""Plain data objects shared by the sources and the analysis steps."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .text import clean_display, mask_mentions


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: Any) -> datetime | None:
    """Parses ISO-8601 strings and unix timestamps into aware UTC datetimes."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        # Mastodon returns dates like "2024-01-01" for account creation; fromisoformat
        # handles those. Anything else unparseable is treated as unknown.
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def account_ref(platform: str, account_id: str) -> str:
    """A short, stable pseudonym for an account. Handles are never stored or shown."""
    digest = hashlib.sha256(f"{platform}:{account_id}".encode("utf-8")).hexdigest()
    return digest[:10]


def post_key(platform: str, post_id: str) -> str:
    """A one-way id for a post. Platform ids contain the author's name or account id, so
    they are never written to disk; this is enough to recognise a post seen before."""
    digest = hashlib.sha256(f"{platform}:{post_id}".encode("utf-8")).hexdigest()
    return f"{platform}:{digest[:16]}"


@dataclass
class Account:
    platform: str
    id: str
    # The handle is kept in memory only (for the generated-handle check) and is
    # never written to disk or to the site.
    handle: str | None = None
    created_at: datetime | None = None
    followers: int | None = None
    following: int | None = None
    posts: int | None = None
    # Posts in the last 24 hours, for networks that don't give a sign-up date (Nostr).
    posts_24h: int | None = None
    has_avatar: bool | None = None
    has_bio: bool | None = None
    declared_bot: bool | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ref(self) -> str:
        return account_ref(self.platform, self.id)

    def age_days(self, now: datetime) -> float | None:
        if self.created_at is None:
            return None
        return max((now - self.created_at).total_seconds() / 86400.0, 0.0)

    def posts_per_day(self, now: datetime) -> float | None:
        age = self.age_days(now)
        if age is None or self.posts is None:
            return float(self.posts_24h) if self.posts_24h is not None else None
        return self.posts / max(age, 1.0)


REPLY_PREFIX = "Reply to: "


def is_comment(context: str) -> bool:
    """True for anything written under something else: a reply, or a comment on a story or
    video. Collectors mark everything that stands on its own with the context "post"."""
    return context != "post"


@dataclass
class Post:
    platform: str
    id: str
    url: str
    text: str
    created_at: datetime
    account: Account
    categories: list[str] = field(default_factory=list)
    query: str = ""
    context: str = ""
    lang: str | None = None
    # True when the post carries a link (in its text, a link card or an embed).
    has_link: bool = False
    # Title of the linked page, when the platform provides it (link cards).
    link_title: str = ""
    # For replies: the id of the post that started the thread, and that post's topics. A
    # reply under a political post is political even if it only says "lock him up".
    thread: str = ""
    thread_topics: list[str] = field(default_factory=list)

    # Filled in by the analysis steps.
    score: int = 0
    reasons: list[dict[str, Any]] = field(default_factory=list)
    lean: str = "unclear"
    lean_terms: list[str] = field(default_factory=list)
    tactics: list[str] = field(default_factory=list)
    cluster_accounts: int = 1
    # Non-empty when a bot-like post is set aside instead of flagged (see scoring.py).
    set_aside: str = ""
    # What the set-aside decision was based on, kept so it can be repeated later.
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return post_key(self.platform, self.id)

    @property
    def is_comment(self) -> bool:
        return is_comment(self.context)

    def reply_to(self, text: str, topics: list[str]) -> None:
        """Marks this as a reply under a post with this text and these topics."""
        excerpt = clean_display(mask_mentions(text), 120)
        self.context = REPLY_PREFIX + excerpt if excerpt else "reply"
        self.thread_topics = list(topics)
