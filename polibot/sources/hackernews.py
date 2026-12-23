"""Hacker News: every new comment, through two public services that need no key.

- the HN Search API (hn.algolia.com) lists comments by time, with the title of the story
  they are under;
- the official HN API (hacker-news.firebaseio.com) gives each author's sign-up date and
  how much they have posted.

Most of the site is about technology, so only clearly political comments are kept.
References: https://hn.algolia.com/api and https://github.com/HackerNews/API
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import quote

from ..http import HttpError
from ..models import Account, Post, parse_time
from ..relevance import TopicFilter
from ..text import URL_RE, html_to_text
from .base import CollectionPlan, Deadline, Source, SourceStatus

SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
USER = "https://hacker-news.firebaseio.com/v0/user/{}.json"


class HackerNewsSource(Source):
    name = "hackernews"
    label = "Hacker News"

    def __init__(self, *args: Any, topic_filter: TopicFilter | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.topic_filter = topic_filter

    def available(self) -> tuple[bool, str]:
        if self.topic_filter is None:
            return False, "No topic filter to select comments with"
        return True, ""

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        since, until = int(plan.since.timestamp()), int(plan.now.timestamp())
        read: set[str] = set()
        posts: list[Post] = []
        for _ in range(max(int(self.settings.get("max_pages", 8)), 1)):
            if deadline.passed():
                break
            status.requests += 1
            try:
                data = self.http.get_json(SEARCH, params={
                    "tags": "comment", "hitsPerPage": 1000,
                    "numericFilters": f"created_at_i>={since},created_at_i<={until}",
                })
            except HttpError as exc:
                status.error(f"comment search: {exc}")
                break
            fresh = [h for h in (data.get("hits") or []) if str(h.get("objectID") or "") not in read]
            for hit in fresh:
                read.add(str(hit.get("objectID") or ""))
                post = self._parse(hit)
                if post is not None:
                    posts.append(post)
            if not fresh or len(data["hits"]) < 1000:
                break
            until = int(data["hits"][-1].get("created_at_i") or since)
        self._add_authors(posts, deadline, status)
        status.message = f"Read {len(read):,} comments; {len(posts):,} matched a topic"
        return posts

    def _parse(self, hit: dict[str, Any]) -> Post | None:
        cid, author = str(hit.get("objectID") or ""), str(hit.get("author") or "")
        markup = str(hit.get("comment_text") or "")
        text = html_to_text(markup)
        created = parse_time(hit.get("created_at_i"))
        if not cid or not author or not text or created is None:
            return None
        title = html_to_text(str(hit.get("story_title") or ""))
        cats = self.topic_filter.categories(f"{title} {text}".strip()) if self.topic_filter else []
        if not cats:
            return None
        return Post(
            platform=self.name,
            id=cid,
            url=f"https://news.ycombinator.com/item?id={quote(cid)}",
            text=text,
            created_at=created,
            account=Account(platform=self.name, id=author, handle=author),
            categories=cats,
            query="new comments",
            context=title,
            has_link="<a " in markup.lower() or bool(URL_RE.search(text)),
        )

    def _add_authors(self, posts: list[Post], deadline: Deadline, status: SourceStatus) -> None:
        by_author: dict[str, list[Post]] = {}
        for p in posts:
            by_author.setdefault(p.account.id, []).append(p)

        def look_up(name: str) -> None:
            if deadline.passed():
                return
            status.requests += 1
            try:
                user = self.http.get_json(USER.format(quote(name, safe="")))
            except HttpError:
                return
            if not isinstance(user, dict):
                return
            for p in by_author[name]:
                p.account.created_at = parse_time(user.get("created"))
                p.account.posts = len(user.get("submitted") or [])
                p.account.has_bio = bool(str(user.get("about") or "").strip())

        names = list(by_author)[: int(self.settings.get("max_profiles", 400))]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(look_up, names))
