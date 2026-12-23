"""X (Twitter) collector, using the official API v2 recent-search endpoint.

Needs X_BEARER_TOKEN. X bills per post read, so each run stops at max_posts_per_run.
"""

from __future__ import annotations

from typing import Any

from ..http import HttpError
from ..models import Account, Post, iso, parse_time
from ..text import URL_RE
from .base import CollectionPlan, Deadline, Source, SourceStatus

SEARCH_URL = "https://api.x.com/2/tweets/search/recent"


class XSource(Source):
    name = "x"
    label = "X (Twitter)"

    def available(self) -> tuple[bool, str]:
        if not self.env.get("X_BEARER_TOKEN"):
            return False, "Add an X_BEARER_TOKEN secret (paid X API access) to enable"
        return True, ""

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        budget = int(self.settings.get("max_posts_per_run", 300))
        per_cat = int(self.settings.get("queries_per_category", 1))
        headers = {"Authorization": f"Bearer {self.env['X_BEARER_TOKEN']}"}
        cats = plan.rotated([c for c in plan.categories if c.search_terms], len(plan.categories))
        posts: dict[str, Post] = {}
        for cat in cats:
            for term in cat.search_terms[:per_cat]:
                remaining = budget - len(posts)
                if remaining < 10 or deadline.passed():
                    return list(posts.values())
                quoted = f'"{term}"' if " " in term else term
                query = f"({quoted}) -is:retweet is:reply"
                if plan.language:
                    query += f" lang:{plan.language}"
                params = {
                    "query": query,
                    "max_results": min(100, remaining),
                    "start_time": iso(plan.since),
                    "tweet.fields": "created_at,lang,author_id,in_reply_to_user_id",
                    "expansions": "author_id",
                    "user.fields": "created_at,description,profile_image_url,public_metrics,username",
                }
                status.requests += 1
                try:
                    data = self.http.get_json(SEARCH_URL, params=params, headers=headers)
                except HttpError as exc:
                    status.error(f"search {term!r}: {exc}")
                    if exc.status in (401, 402, 403):  # bad token, out of credits, or no access
                        return list(posts.values())
                    continue
                users = {u.get("id"): u for u in (data.get("includes") or {}).get("users", []) or []}
                for tw in data.get("data", []) or []:
                    post = self._parse(tw, users.get(tw.get("author_id")) or {}, cat.slug, term)
                    if post is None:
                        continue
                    existing = posts.get(post.key)
                    if existing:
                        if cat.slug not in existing.categories:
                            existing.categories.append(cat.slug)
                    else:
                        posts[post.key] = post
        return list(posts.values())

    def _parse(self, tw: dict[str, Any], user: dict[str, Any], category: str, term: str) -> Post | None:
        tid = str(tw.get("id") or "")
        uid = str(tw.get("author_id") or "")
        text = str(tw.get("text") or "")
        created = parse_time(tw.get("created_at"))
        if not tid or not uid or not text.strip() or created is None:
            return None
        metrics = user.get("public_metrics") or {}
        img = str(user.get("profile_image_url") or "")
        account = Account(
            platform=self.name,
            id=uid,
            handle=user.get("username"),
            created_at=parse_time(user.get("created_at")),
            followers=_int(metrics.get("followers_count")),
            following=_int(metrics.get("following_count")),
            posts=_int(metrics.get("tweet_count")),
            has_avatar=(bool(img) and "default_profile_images" not in img) if user else None,
            has_bio=bool(str(user.get("description") or "").strip()) if user else None,
        )
        return Post(
            platform=self.name,
            id=tid,
            # This URL form doesn't contain the username.
            url=f"https://x.com/i/web/status/{tid}",
            text=text,
            created_at=created,
            account=account,
            categories=[category],
            query=term,
            context="reply" if tw.get("in_reply_to_user_id") else "post",
            lang=tw.get("lang"),
            has_link=bool(URL_RE.search(text)),
        )


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
