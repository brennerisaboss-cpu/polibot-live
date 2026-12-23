"""Reddit collector, using Reddit's official OAuth API (application-only access).

Needs REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET from an approved Reddit API app.
Reads the newest comments in the subreddits listed in config/topics.yaml.
"""

from __future__ import annotations

from typing import Any

from ..http import HttpError
from ..models import Account, Post, parse_time
from ..text import URL_RE, KeywordMatcher
from .base import CollectionPlan, Deadline, Source, SourceStatus

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API = "https://oauth.reddit.com"

# Service bots that post in every thread; they are not political accounts.
SERVICE_ACCOUNTS = {
    "automoderator", "[deleted]", "remindmebot", "sneakpeekbot", "wikisummarizerbot",
    "savevideo", "auto-summarizer", "repostsleuthbot", "b0trank", "converter-bot",
}


class RedditSource(Source):
    name = "reddit"
    label = "Reddit"

    def __init__(self, *args: Any, matchers: dict[str, KeywordMatcher] | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.matchers = matchers or {}
        self._token: str | None = None

    def available(self) -> tuple[bool, str]:
        if not (self.env.get("REDDIT_CLIENT_ID") and self.env.get("REDDIT_CLIENT_SECRET")):
            return False, "Add REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET secrets (an approved Reddit API app) to enable"
        return True, ""

    def _headers(self) -> dict[str, str]:
        h = {"Authorization": f"bearer {self._token}"}
        ua = self.env.get("REDDIT_USER_AGENT")
        if ua:
            h["User-Agent"] = ua
        return h

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        status.requests += 1
        headers = {"User-Agent": self.env["REDDIT_USER_AGENT"]} if self.env.get("REDDIT_USER_AGENT") else {}
        tok = self.http.post_json(
            TOKEN_URL,
            auth=(self.env["REDDIT_CLIENT_ID"], self.env["REDDIT_CLIENT_SECRET"]),
            data={"grant_type": "client_credentials"},
            headers=headers,
        )
        self._token = tok.get("access_token")
        if not self._token:
            raise HttpError(f"Reddit did not return an access token: {str(tok)[:200]}")

        # subreddit -> categories that list it
        sub_cats: dict[str, list[str]] = {}
        for cat in plan.categories:
            for sub in cat.subreddits:
                sub_cats.setdefault(sub.lower(), []).append(cat.slug)
        subs = plan.rotated(sorted(sub_cats), int(self.settings.get("max_subreddits_per_run", 12)))
        limit = max(1, min(int(self.settings.get("comments_per_subreddit", 100)), 100))

        posts: dict[str, Post] = {}
        for sub in subs:
            if deadline.passed():
                break
            status.requests += 1
            try:
                data = self.http.get_json(
                    f"{API}/r/{sub}/comments", params={"limit": limit, "raw_json": 1}, headers=self._headers()
                )
            except HttpError as exc:
                status.error(f"r/{sub}: {exc}")
                continue
            for child in (data.get("data") or {}).get("children", []) or []:
                post = self._parse_comment(child.get("data") or {}, sub, sub_cats.get(sub, []), plan)
                if post is not None:
                    posts.setdefault(post.key, post)
        self._enrich(list(posts.values()), deadline, status)
        return list(posts.values())

    def _parse_comment(self, c: dict[str, Any], sub: str, sub_categories: list[str], plan: CollectionPlan) -> Post | None:
        author = str(c.get("author") or "")
        fullname = str(c.get("author_fullname") or "")
        body = str(c.get("body") or "")
        created = parse_time(c.get("created_utc"))
        if not author or author.lower() in SERVICE_ACCOUNTS or not fullname or created is None:
            return None
        if body in ("[deleted]", "[removed]") or not body.strip() or created < plan.since:
            return None
        context_text = f"{c.get('link_title') or ''} {body}"
        categories = [slug for slug, m in self.matchers.items() if slug != "other" and m.matches(context_text)]
        if not categories:
            # A subreddit listed under exactly one topic (e.g. r/prolife) implies that topic.
            only = [s for s in sub_categories if s != "other"]
            if len(only) == 1:
                categories = only
            elif "other" in self.matchers and self.matchers["other"].matches(context_text):
                categories = ["other"]
            else:
                return None
        permalink = str(c.get("permalink") or "")
        return Post(
            platform=self.name,
            id=str(c.get("name") or c.get("id")),
            url=f"https://www.reddit.com{permalink}" if permalink else f"https://www.reddit.com/r/{sub}",
            text=body,
            created_at=created,
            account=Account(platform=self.name, id=fullname, handle=author),
            categories=categories[:3],
            query=f"r/{sub}",
            context=f"r/{c.get('subreddit') or sub}: {c.get('link_title') or ''}".strip(),
            has_link=bool(URL_RE.search(body)),
        )

    def _enrich(self, posts: list[Post], deadline: Deadline, status: SourceStatus) -> None:
        by_id: dict[str, list[Post]] = {}
        for p in posts:
            by_id.setdefault(p.account.id, []).append(p)
        ids = list(by_id)[: int(self.settings.get("max_profiles", 1000))]
        for i in range(0, len(ids), 100):
            if deadline.passed():
                return
            status.requests += 1
            try:
                data = self.http.get_json(
                    f"{API}/api/user_data_by_account_ids", params={"ids": ",".join(ids[i : i + 100])},
                    headers=self._headers(),
                )
            except HttpError as exc:
                status.error(f"account details: {exc}")
                continue
            if not isinstance(data, dict):
                continue
            for fullname, info in data.items():
                if not isinstance(info, dict):
                    continue
                for p in by_id.get(fullname, []):
                    a = p.account
                    a.created_at = parse_time(info.get("created_utc"))
                    img = str(info.get("profile_img") or "")
                    a.has_avatar = bool(img) and "avatar_default" not in img
                    link_k, comment_k = _int(info.get("link_karma")), _int(info.get("comment_karma"))
                    a.extra["comment_karma"] = comment_k
                    a.extra["link_karma"] = link_k


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
