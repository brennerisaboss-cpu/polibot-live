"""Bluesky live stream (Jetstream): every new public post on Bluesky, no credentials.

Jetstream's `/subscribe` endpoint streams the network's records as JSON and can replay
recent history (up to about 36 hours) from a timestamp cursor. Instead of listening only
to the last few minutes, each run replays several short slices spread across the time
since the previous run, so the sample covers the whole gap. Only English replies are kept,
when they are clearly political (polibot/relevance.py) or sit under a post that is. The
posts they answer and their authors' public profiles are then looked up (no login needed).

Protocol reference: https://github.com/bluesky-social/jetstream (the v1 `/subscribe`
JSON wire, which the project keeps frozen for existing clients).
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..http import USER_AGENT
from ..models import Account, Post, parse_time
from ..relevance import TopicFilter
from ..text import URL_RE
from .base import CollectionPlan, Deadline, Source, SourceStatus
from .bluesky import PUBLIC_PROFILE_BASE, embed_title, enrich_profiles, place_in_threads, replies_to_others

COLLECTION = "app.bsky.feed.post"
DEFAULT_HOSTS = [
    "jetstream2.us-east.bsky.network",
    "jetstream1.us-east.bsky.network",
    "jetstream1.us-west.bsky.network",
    "jetstream2.us-west.bsky.network",
]


def _default_connect(url: str):  # pragma: no cover - exercised live, not in unit tests
    from websockets.sync.client import connect

    return connect(url, open_timeout=20, close_timeout=5, max_size=2**21, user_agent_header=USER_AGENT)


class BlueskyFirehoseSource(Source):
    name = "bluesky_live"
    label = "Bluesky (live stream)"

    def __init__(
        self,
        *args: Any,
        topic_filter: TopicFilter | None = None,
        connect: Callable[[str], Any] | None = None,
        **kwargs: Any,
    ):
        super().__init__(*args, **kwargs)
        self.topic_filter = topic_filter
        self.connect = connect or _default_connect

    def available(self) -> tuple[bool, str]:
        if self.connect is _default_connect:
            try:
                import websockets  # noqa: F401
            except ImportError:
                return False, "The websockets package is not installed (pip install -r requirements.txt)"
        if self.topic_filter is None:
            return False, "No topic filter to select posts from the stream with"
        return True, ""

    # ---------- collection ----------
    def slices(self, plan: CollectionPlan) -> list[tuple[int, int]]:
        """(start_us, end_us) windows spread evenly from plan.since to a minute ago."""
        n = max(int(self.settings.get("slices", 6)), 1)
        length = max(float(self.settings.get("slice_minutes", 3)), 0.25) * 60
        end = plan.now - timedelta(seconds=60)
        span = (end - plan.since).total_seconds()
        if span <= 0:
            return []
        if span < n * length:
            n = max(int(span // length), 1)
            length = min(length, span)
        step = (span - length) / (n - 1) if n > 1 else 0
        out = []
        for i in range(n):
            start = plan.since + timedelta(seconds=i * step)
            out.append((_us(start), _us(start + timedelta(seconds=length))))
        return out

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        hosts = [str(h).strip() for h in self.settings.get("hosts", DEFAULT_HOSTS) if str(h).strip()] or DEFAULT_HOSTS
        max_posts = int(self.settings.get("max_posts", 5000))
        per_slice_s = float(self.settings.get("max_seconds_per_slice", 90))

        windows = self.slices(plan)
        # Leave time to look up the threads and the authors.
        reading = Deadline((deadline.end - time.monotonic()) * 0.6)

        def read(job: tuple[int, tuple[int, int]]) -> tuple[int, dict[str, Post]]:
            i, (start, end) = job
            found: dict[str, Post] = {}
            if reading.passed():
                return 0, found
            first = (plan.run_slot + i) % len(hosts)
            order = hosts[first:] + hosts[:first]
            return self._read_slice(start, end, order, plan, found, status, reading, per_slice_s), found

        # One connection per server at a time.
        with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
            results = list(pool.map(read, enumerate(windows)))
        scanned = sum(n for n, _ in results)
        replies = {key: p for _, found in results for key, p in found.items()}
        posts = self._political(replies, deadline, status)[:max_posts]
        status.message = (
            f"Read {scanned:,} new English posts in {len(windows)} slices of the live stream; {len(replies):,} were "
            f"replies, {len(posts):,} of them political or under a political post"
        )
        if posts:
            enrich_profiles(self.http, posts, PUBLIC_PROFILE_BASE, {}, int(self.settings.get("max_profiles", 3000)),
                            deadline, status)
        return posts

    def _political(self, replies: dict[str, Post], deadline: Deadline, status: SourceStatus) -> list[Post]:
        """The replies that are political themselves or sit under a political post."""
        place_in_threads(self.http, list(replies.values()), self.topic_filter,
                         int(self.settings.get("max_thread_lookups", 5000)), deadline, status)
        kept = []
        for p in replies.values():
            if p.thread_topics:
                p.categories = self.topic_filter.reply_categories(p.text, p.thread_topics)
            else:
                p.categories = self.topic_filter.categories(p.text)
            if p.categories:
                kept.append(p)
        # Comments in quieter threads, which were political by themselves: what do they answer?
        unplaced = [p for p in kept if p.context == "reply" and not p.thread_topics]
        place_in_threads(self.http, unplaced, self.topic_filter, len(unplaced), deadline, status)
        for p in unplaced:
            if p.thread_topics:
                p.categories = self.topic_filter.reply_categories(p.text, p.thread_topics) or p.categories
        return kept

    def _read_slice(
        self,
        start: int,
        end: int,
        hosts: list[str],
        plan: CollectionPlan,
        kept: dict[str, Post],
        status: SourceStatus,
        deadline: Deadline,
        per_slice_s: float,
    ) -> int:
        """Reads events from `start` until `end` (unix µs). Returns posts scanned. If a
        connection fails, the next host is tried from the last position reached."""
        cursor = start
        scanned = 0
        began = time.monotonic()
        for host in hosts:
            url = f"wss://{host}/subscribe?wantedCollections={COLLECTION}&cursor={cursor}"
            status.requests += 1
            try:
                with self.connect(url) as ws:
                    while True:
                        if deadline.passed() or time.monotonic() - began > per_slice_s:
                            return scanned
                        try:
                            raw = ws.recv(timeout=20)
                        except TimeoutError:
                            return scanned  # the stream went quiet; move on
                        try:
                            event = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        t_us = event.get("time_us")
                        if isinstance(t_us, int):
                            if t_us >= end:
                                return scanned
                            cursor = t_us
                        post = self._parse(event, plan)
                        if post is None:
                            continue
                        scanned += 1
                        if post.is_comment and post.key not in kept:
                            kept[post.key] = post
            except Exception as exc:  # network errors, handshake refusals, closed sockets
                status.error(f"{host}: {type(exc).__name__}: {str(exc)[:160]}")
                continue
        return scanned

    def _parse(self, event: dict[str, Any], plan: CollectionPlan) -> Post | None:
        """A Post for a newly created English post, else None. Its topics are set later."""
        if event.get("kind") != "commit":
            return None  # #account / #identity events arrive whatever the filter
        commit = event.get("commit") or {}
        if commit.get("operation") != "create" or commit.get("collection") != COLLECTION:
            return None
        record = commit.get("record") or {}
        text = str(record.get("text") or "")
        did = str(event.get("did") or "")
        rkey = str(commit.get("rkey") or "")
        if not text.strip() or not did or not rkey:
            return None
        langs = [str(x).lower() for x in (record.get("langs") or [])]
        if plan.language and not any(x.startswith(plan.language.lower()) for x in langs):
            return None
        created = parse_time(record.get("createdAt"))
        t_us = event.get("time_us")
        seen_at = datetime.fromtimestamp(t_us / 1e6, tz=timezone.utc) if isinstance(t_us, int) else None
        # createdAt is set by the author's app and can be wrong; fall back to when the
        # network saw the post, and never accept a time in the future.
        if created is None or (seen_at and created > seen_at + timedelta(minutes=5)):
            created = seen_at
        if created is None:
            return None
        embed_type = str((record.get("embed") or {}).get("$type", ""))
        link_facet = any(
            "#link" in str(f.get("$type", ""))
            for facet in (record.get("facets") or []) for f in (facet.get("features") or [])
        )
        return Post(
            platform="bluesky",
            id=f"at://{did}/{COLLECTION}/{rkey}",
            url=f"https://bsky.app/profile/{did}/post/{rkey}",
            text=text,
            created_at=created,
            account=Account(platform="bluesky", id=did),
            query="live stream",
            context="reply" if replies_to_others(record, did) else "post",
            thread=str(((record.get("reply") or {}).get("root") or {}).get("uri") or ""),
            lang=langs[0] if langs else None,
            has_link=link_facet or "external" in embed_type or bool(URL_RE.search(text)),
            link_title=embed_title(record),
        )


def _us(dt: datetime) -> int:
    return int(dt.timestamp() * 1_000_000)
