"""Mastodon collector: the comment sections of political posts. No credentials needed.

Political posts with replies are found in three places on public servers: hashtag timelines
for each topic, trending posts, and short samples of the public timeline spread over the
time since the last run. The replies under the busiest ones are then read. Replies that
carry a topic hashtag are kept too.

The same post shows up on many servers (federation), so posts are identified by their
canonical ActivityPub URI, not by each server's local id.
"""

from __future__ import annotations

import threading
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from urllib.parse import quote

from ..http import HttpError
from ..models import Account, Post, parse_time
from ..relevance import TopicFilter
from ..text import html_to_text
from .base import CollectionPlan, Deadline, Source, SourceStatus


class MastodonSource(Source):
    name = "mastodon"
    label = "Mastodon"

    def __init__(self, *args: Any, topic_filter: TopicFilter | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.topic_filter = topic_filter
        self._lock = threading.Lock()
        # Post uri -> (replies, server, post, topics, text)
        self._threads: dict[str, tuple[int, str, dict[str, Any], list[str], str]] = {}

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        instances = [str(i).strip().removeprefix("https://").strip("/") for i in self.settings.get("instances", [])]
        per_cat = int(self.settings.get("hashtags_per_category", 2))
        pages = int(self.settings.get("pages_per_hashtag", 2))
        if not instances:
            status.message = "No Mastodon servers listed in config/settings.yaml"
            return []

        # Work out the (category, tag) pairs once; the same tag can belong to two categories.
        pairs: list[tuple[str, str]] = []
        for cat in plan.categories:
            for tag in plan.rotated(cat.hashtags, per_cat):
                pairs.append((cat.slug, tag.lower()))

        posts: dict[str, Post] = {}
        refusing: set[str] = set()

        def read_pair(job: tuple[int, tuple[str, str]]) -> None:
            # Spread tags across servers so each server gets a share of the requests,
            # while every tag is still read from at least one server.
            idx, (category, tag) = job
            order = instances[idx % len(instances):] + instances[: idx % len(instances)]
            for instance in order[:2]:
                if not deadline.passed() and instance not in refusing:
                    self._read_tag(instance, tag, category, pages, plan, posts, refusing, status)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(read_pair, enumerate(pairs)))
        tagged = len(posts)
        self._find_trending(instances, plan, deadline, status)
        self._sample_public(instances, plan, deadline, status)
        opened = self._read_threads(plan, posts, deadline, status)
        status.message = (f"Opened {opened:,} political threads and read {len(posts) - tagged:,} comments in them, "
                          f"plus {tagged:,} replies with topic hashtags")
        if refusing and len(refusing) == len(instances):
            status.message += ". Every listed server refused anonymous hashtag reads"
        elif refusing:
            status.message += f". No anonymous hashtag reads on {', '.join(sorted(refusing))}"
        return list(posts.values())

    # ---------- political threads ----------
    def _add_thread(self, instance: str, st: dict[str, Any], plan: CollectionPlan) -> None:
        """Remembers a political post that has replies, to read its comment section later."""
        uri, replies = str(st.get("uri") or ""), _int(st.get("replies_count")) or 0
        if not uri or replies < 1 or self.topic_filter is None:
            return
        top = self._parse_status(st, parse_time(st.get("created_at")), "", "", plan.language)
        title = str((st.get("card") or {}).get("title") or "")
        topics = self.topic_filter.categories(f"{top.text} {title}".strip()) if top and not top.is_comment else []
        if topics:
            with self._lock:
                if replies > self._threads.get(uri, (0,))[0]:
                    self._threads[uri] = (replies, instance, st, topics, top.text)

    def _find_trending(self, instances: list[str], plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> None:
        def read(instance: str) -> None:
            if deadline.passed():
                return
            status.requests += 1
            try:
                data = self.http.get_json(f"https://{instance}/api/v1/trends/statuses", params={"limit": 40})
            except HttpError:
                return              # trends are switched off on some servers
            for st in data if isinstance(data, list) else []:
                self._add_thread(instance, st, plan)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(read, instances))

    def _sample_public(self, instances: list[str], plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> None:
        """Looks for more threads in each server's public timeline, at evenly spaced times."""
        samples = int(self.settings.get("public_samples", 10))
        step = (plan.now - plan.since) / max(samples, 1)

        def read(instance: str) -> None:
            for i in range(samples):
                if deadline.passed():
                    return
                status.requests += 1
                try:
                    data = self.http.get_json(f"https://{instance}/api/v1/timelines/public", params={
                        "limit": 40, "max_id": _id_at(plan.now - i * step)})
                except HttpError:
                    return          # many servers only show this to people who are logged in
                if not isinstance(data, list) or not data:
                    return
                for st in data:
                    self._add_thread(instance, st, plan)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(read, instances))

    def _read_threads(
        self, plan: CollectionPlan, posts: dict[str, Post], deadline: Deadline, status: SourceStatus,
    ) -> int:
        """Reads the replies under the busiest threads. Without an account, a server
        returns at most 60 replies per post. Returns how many threads were opened."""
        chosen = sorted(self._threads.values(), key=lambda t: -t[0])[: int(self.settings.get("threads", 150))]

        def replies(thread: tuple[int, str, dict[str, Any], list[str], str]) -> list[Post]:
            _, instance, st, topics, text = thread
            if deadline.passed():
                return []
            status.requests += 1
            try:
                data = self.http.get_json(f"https://{instance}/api/v1/statuses/{quote(str(st.get('id')))}/context")
            except HttpError:
                return []
            starter = (st.get("account") or {}).get("id")
            out = []
            for reply in (data or {}).get("descendants") or []:
                created = parse_time(reply.get("created_at"))
                author = (reply.get("account") or {}).get("id")
                own_thread = author == starter and reply.get("in_reply_to_account_id") == starter
                if created is None or created < plan.since or own_thread:
                    continue
                post = self._parse_status(reply, created, topics[0], "", plan.language)
                if post is not None:
                    post.query = "comment section"
                    post.thread = str(st.get("uri"))
                    post.reply_to(text, topics)
                    out.append(post)
            return out

        with ThreadPoolExecutor(max_workers=8) as pool:
            for found in pool.map(replies, chosen):
                for post in found:
                    posts[post.key] = post
        return len(chosen)

    def _read_tag(
        self,
        instance: str,
        tag: str,
        category: str,
        pages: int,
        plan: CollectionPlan,
        posts: dict[str, Post],
        refusing: set[str],
        status: SourceStatus,
    ) -> None:
        max_id: str | None = None
        for _ in range(max(pages, 1)):
            params: dict[str, Any] = {"limit": 40}
            if max_id:
                params["max_id"] = max_id
            status.requests += 1
            try:
                data = self.http.get_json(
                    f"https://{instance}/api/v1/timelines/tag/{quote(tag, safe='')}", params=params
                )
            except HttpError as exc:
                if exc.status in (401, 403, 422):
                    refusing.add(instance)
                else:
                    status.error(f"{instance} #{tag}: {exc}")
                return
            if not isinstance(data, list) or not data:
                return
            reached_old = False
            for st in data:
                created = parse_time(st.get("created_at"))
                if created is None:
                    continue
                if created < plan.since:
                    reached_old = True
                    continue
                self._add_thread(instance, st, plan)
                post = self._parse_status(st, created, category, tag, plan.language)
                if post is None or not post.is_comment:
                    continue
                with self._lock:
                    existing = posts.setdefault(post.key, post)
                    if category not in existing.categories:
                        existing.categories.append(category)
            if reached_old:
                return
            max_id = str(data[-1].get("id", "")) or None
            if not max_id:
                return

    def _parse_status(self, st: dict[str, Any], created, category: str, tag: str, language: str) -> Post | None:  # noqa: ANN001
        if st.get("reblog"):
            return None
        lang = st.get("language")
        if language and lang and not str(lang).lower().startswith(language.lower()):
            return None
        acct = st.get("account") or {}
        if acct.get("group"):
            return None
        text = html_to_text(st.get("content") or "")
        if st.get("spoiler_text"):
            text = f"{st['spoiler_text']} — {text}"
        uri = str(st.get("uri") or st.get("url") or "")
        acct_url = str(acct.get("url") or acct.get("uri") or acct.get("acct") or "")
        if not text.strip() or not uri or not acct_url:
            return None
        avatar = str(acct.get("avatar_static") or acct.get("avatar") or "")
        account = Account(
            platform=self.name,
            id=acct_url,
            handle=acct.get("username"),
            created_at=parse_time(acct.get("created_at")),
            followers=_int(acct.get("followers_count")),
            following=_int(acct.get("following_count")),
            posts=_int(acct.get("statuses_count")),
            has_avatar=bool(avatar) and "missing.png" not in avatar,
            has_bio=bool(html_to_text(acct.get("note") or "").strip()),
            declared_bot=bool(acct.get("bot")),
        )
        return Post(
            has_link=bool(st.get("card")) or _has_web_link(st.get("content") or ""),
            link_title=str((st.get("card") or {}).get("title") or ""),
            platform=self.name,
            id=uri,
            url=str(st.get("url") or uri),
            text=text,
            created_at=created,
            account=account,
            categories=[category],
            query=f"#{tag}",
            # People continuing their own post are not commenting on anything.
            context="reply" if st.get("in_reply_to_id") and st.get("in_reply_to_account_id") != acct.get("id") else "post",
            lang=lang,
        )


def _id_at(when: datetime) -> str:
    """The status id a Mastodon server would give at that moment (ids hold the time)."""
    return str(int(when.timestamp() * 1000) << 16)


_ANCHOR_RE = re.compile(r"<a\s[^>]*>", re.IGNORECASE)


def _has_web_link(content: str) -> bool:
    """True if the post HTML links to a web page (mentions and hashtags don't count)."""
    for tag in _ANCHOR_RE.findall(content):
        if 'href="http' in tag and "mention" not in tag and "hashtag" not in tag:
            return True
    return False


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
