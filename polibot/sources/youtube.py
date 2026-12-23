"""YouTube collector: comments on recent videos about each topic (YouTube Data API v3).

Quota (free tier: 10,000 units/day): search = 100 units, every other call here = 1.
With the defaults (4 searches per run, 8 runs a day) a day uses about 3,500 units.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..http import HttpError
from ..models import Account, Post, iso, parse_time
from ..text import URL_RE
from .base import CollectionPlan, Deadline, Source, SourceStatus

API = "https://www.googleapis.com/youtube/v3"


class YouTubeSource(Source):
    name = "youtube"
    label = "YouTube"

    def available(self) -> tuple[bool, str]:
        if not self.env.get("YOUTUBE_API_KEY"):
            return False, "Add a YOUTUBE_API_KEY secret (free YouTube Data API key) to enable"
        return True, ""

    def _get(self, path: str, status: SourceStatus, **params: Any) -> Any:
        params["key"] = self.env["YOUTUBE_API_KEY"]
        status.requests += 1
        return self.http.get_json(f"{API}/{path}", params=params)

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        cats = [c for c in plan.categories if c.search_terms]
        cats = plan.rotated(cats, int(self.settings.get("categories_per_run", 4)))
        n_videos = int(self.settings.get("videos_per_category", 3))
        per_video = max(1, min(int(self.settings.get("comments_per_video", 100)), 100))
        # Comments on fresh videos keep arriving for a day or two; look back at least 24h.
        since = min(plan.since, plan.now - timedelta(hours=24))

        posts: dict[str, Post] = {}
        for cat in cats:
            if deadline.passed():
                break
            query = cat.search_terms[0]
            try:
                found = self._get(
                    "search", status, part="snippet", type="video", q=query, order="relevance",
                    publishedAfter=iso(plan.now - timedelta(hours=48)), maxResults=10,
                    regionCode=self.settings.get("region", "US"), relevanceLanguage=plan.language or "en",
                )
            except HttpError as exc:
                status.error(f"search {query!r}: {exc}")
                if exc.status == 403:  # quota used up or key not allowed: stop spending calls
                    break
                continue
            video_ids = [it["id"]["videoId"] for it in found.get("items", []) if (it.get("id") or {}).get("videoId")]
            titles = {
                it["id"]["videoId"]: (it.get("snippet") or {}).get("title", "")
                for it in found.get("items", []) if (it.get("id") or {}).get("videoId")
            }
            if not video_ids:
                continue
            try:
                stats = self._get("videos", status, part="statistics", id=",".join(video_ids))
            except HttpError as exc:
                status.error(f"video stats: {exc}")
                stats = {"items": []}
            counts = {
                v.get("id"): _int((v.get("statistics") or {}).get("commentCount")) or 0
                for v in stats.get("items", [])
            }
            ranked = sorted(video_ids, key=lambda v: counts.get(v, 0), reverse=True)
            for vid in [v for v in ranked if counts.get(v, 1) > 0][:n_videos]:
                if deadline.passed():
                    break
                try:
                    threads = self._get(
                        "commentThreads", status, part="snippet", videoId=vid, maxResults=per_video,
                        order="time", textFormat="plainText",
                    )
                except HttpError as exc:
                    if exc.status != 403:  # 403 here usually means comments are turned off
                        status.error(f"comments {vid}: {exc}")
                    continue
                for item in threads.get("items", []) or []:
                    post = self._parse(item, vid, titles.get(vid, ""), cat.slug, query)
                    if post and post.created_at >= since:
                        existing = posts.get(post.key)
                        if existing:
                            if cat.slug not in existing.categories:
                                existing.categories.append(cat.slug)
                        else:
                            posts[post.key] = post
        self._enrich(list(posts.values()), deadline, status)
        return list(posts.values())

    def _parse(self, item: dict[str, Any], video_id: str, title: str, category: str, query: str) -> Post | None:
        top = (item.get("snippet") or {}).get("topLevelComment") or {}
        sn = top.get("snippet") or {}
        cid = str(top.get("id") or item.get("id") or "")
        channel = str(((sn.get("authorChannelId") or {}).get("value")) or "")
        text = str(sn.get("textOriginal") or sn.get("textDisplay") or "")
        created = parse_time(sn.get("publishedAt"))
        if not cid or not channel or not text.strip() or created is None:
            return None
        handle = str(sn.get("authorDisplayName") or "").lstrip("@") or None
        return Post(
            platform=self.name,
            id=cid,
            url=f"https://www.youtube.com/watch?v={video_id}&lc={cid}",
            text=text,
            created_at=created,
            account=Account(platform=self.name, id=channel, handle=handle),
            categories=[category],
            query=query,
            context=f"Video: {title}" if title else "",
            has_link=bool(URL_RE.search(text)),
        )

    def _enrich(self, posts: list[Post], deadline: Deadline, status: SourceStatus) -> None:
        by_id: dict[str, list[Post]] = {}
        for p in posts:
            by_id.setdefault(p.account.id, []).append(p)
        ids = list(by_id)
        for i in range(0, len(ids), 50):
            if deadline.passed():
                return
            try:
                data = self._get("channels", status, part="snippet,statistics", id=",".join(ids[i : i + 50]),
                                 maxResults=50)
            except HttpError as exc:
                status.error(f"channels: {exc}")
                continue
            for ch in data.get("items", []) or []:
                sn, st = ch.get("snippet") or {}, ch.get("statistics") or {}
                for p in by_id.get(str(ch.get("id")), []):
                    a = p.account
                    a.created_at = parse_time(sn.get("publishedAt"))
                    a.has_bio = bool(str(sn.get("description") or "").strip())
                    if not st.get("hiddenSubscriberCount"):
                        a.followers = _int(st.get("subscriberCount"))
                    custom = str(sn.get("customUrl") or "").lstrip("@")
                    if custom:
                        a.handle = custom


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
