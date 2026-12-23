"""Mastodon collector: reads public hashtag timelines, no credentials needed.

The same post shows up on many servers (federation), so posts are identified by their
canonical ActivityPub URI, not by each server's local id.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from ..http import HttpError
from ..models import Account, Post, parse_time
from ..text import html_to_text
from .base import CollectionPlan, Deadline, Source, SourceStatus


class MastodonSource(Source):
    name = "mastodon"
    label = "Mastodon"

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
        for idx, (category, tag) in enumerate(pairs):
            # Spread tags across servers so each server gets a share of the requests,
            # while every tag is still read from at least one server.
            order = instances[idx % len(instances):] + instances[: idx % len(instances)]
            for instance in order[:2]:
                if deadline.passed():
                    return list(posts.values())
                if instance in refusing:
                    continue
                self._read_tag(instance, tag, category, pages, plan, posts, refusing, status)
        if refusing and len(refusing) == len(instances):
            status.message = "Every listed Mastodon server refused anonymous hashtag reads"
        elif refusing:
            status.message = f"Skipped servers that refuse anonymous reads: {', '.join(sorted(refusing))}"
        return list(posts.values())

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
                post = self._parse_status(st, created, category, tag, plan.language)
                if post is None:
                    continue
                existing = posts.get(post.key)
                if existing:
                    if category not in existing.categories:
                        existing.categories.append(category)
                else:
                    posts[post.key] = post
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
            context="reply" if st.get("in_reply_to_id") else "post",
            lang=lang,
        )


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
