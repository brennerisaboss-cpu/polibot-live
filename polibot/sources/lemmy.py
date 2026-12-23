"""Lemmy: federated, Reddit-like communities with real comment threads. No credentials.

Servers copy each other's communities, so any big server lists the newest comments of
the whole network. That list is read back to the previous run, with the pages shared out
between the servers that answer. If none of them offers it, the communities named in the
settings are read instead. Lemmy servers run one of two API generations, and this handles both:

- v4 (Lemmy 1.x):  /api/v4/comment/list  -> {"items": [...], "next_page": cursor}
                   fields: published_at, creator.ap_id, creator.post_count/comment_count
- v3 (Lemmy 0.19): /api/v3/comment/list  -> {"comments": [...]}, page numbers
                   fields: published, creator.actor_id; post counts via /api/v3/user

Type references: https://github.com/LemmyNet/lemmy-js-client (main and release/v0.19).
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..http import HttpError
from ..models import Account, Post, parse_time
from ..relevance import TopicFilter
from ..text import URL_RE, KeywordMatcher
from .base import CollectionPlan, Deadline, Source, SourceStatus

_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")


class LemmySource(Source):
    name = "lemmy"
    label = "Lemmy"

    def __init__(self, *args: Any, matchers: dict[str, KeywordMatcher] | None = None,
                 topic_filter: TopicFilter | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.topic_filter = topic_filter
        self.matchers = matchers or {}
        self.api: dict[str, str] = {}  # instance -> "v4" | "v3"

    def available(self) -> tuple[bool, str]:
        if not self.settings.get("communities") and int(self.settings.get("network_pages", 150)) <= 0:
            return False, "No Lemmy communities listed in config/settings.yaml"
        return True, ""

    # ---------- requests ----------
    def _comments(self, instance: str, community: str, page: Any, status: SourceStatus) -> tuple[list[dict], Any]:
        """One page of newest comments: (comment views, next page token or None). An empty
        community name means the whole network."""
        limit = max(1, min(int(self.settings.get("comments_per_page", 50)), 50))
        versions = [self.api[instance]] if instance in self.api else ["v4", "v3"]
        last_exc: HttpError | None = None
        for ver in versions:
            params: dict[str, Any] = {"limit": limit}
            if community:
                params["community_name"] = community
            if ver == "v4":
                params.update({"sort": "new", "type_": "all"})
                if page:
                    params["page_cursor"] = page
            else:
                params.update({"sort": "New", "type_": "All", "page": page or 1})
            status.requests += 1
            try:
                data = self.http.get_json(f"https://{instance}/api/{ver}/comment/list", params=params)
            except HttpError as exc:
                last_exc = exc
                if _api_error(exc):
                    # A Lemmy error answer (e.g. unknown community) proves this API
                    # generation exists on the server.
                    self.api[instance] = ver
                    raise
                # A bare 404 on the version path: the server speaks the other generation.
                if exc.status == 404 and instance not in self.api:
                    continue
                raise
            self.api[instance] = ver
            if ver == "v4":
                return list(data.get("items") or []), data.get("next_page")
            items = list(data.get("comments") or [])
            return items, ((page or 1) + 1 if items else None)
        assert last_exc is not None
        raise last_exc

    def _post_counts(self, instance: str, person_id: Any, status: SourceStatus) -> int | None:
        """v3 only: the account's total posts + comments."""
        status.requests += 1
        try:
            data = self.http.get_json(f"https://{instance}/api/v3/user", params={"person_id": person_id, "limit": 1})
        except HttpError:
            return None
        counts = ((data.get("person_view") or {}).get("counts")) or {}
        try:
            return int(counts.get("post_count", 0)) + int(counts.get("comment_count", 0))
        except (TypeError, ValueError):
            return None

    # ---------- the whole network ----------
    def _read_network(
        self, instances: list[str], plan: CollectionPlan, deadline: Deadline, status: SourceStatus
    ) -> tuple[dict[str, Post], int, list[str]]:
        """(posts, comments read, servers used)"""
        max_pages = int(self.settings.get("network_pages", 150))
        if max_pages <= 0:
            return {}, 0, []

        def answers(instance: str) -> bool:
            try:
                return bool(self._comments(instance, "", None, status)[0])
            except HttpError:
                return False

        with ThreadPoolExecutor(max_workers=max(len(instances), 1)) as pool:
            up = [i for i, ok in zip(instances, pool.map(answers, instances)) if ok]
        # Older servers (v3) use page numbers, so they can share the work. Newer ones must
        # be read page after page, so there one server does it all.
        numbered = [i for i in up if self.api.get(i) == "v3"]
        servers = numbered or up[:1]

        def read(job: tuple[int, str]) -> tuple[list[tuple[Post, Any]], int]:
            offset, instance = job
            found: list[tuple[Post, Any]] = []
            seen = 0
            page: Any = 1 + offset if numbered else None
            step = len(servers)
            for _ in range(max(max_pages // step, 1)):
                if deadline.passed():
                    break
                try:
                    items, following = self._comments(instance, "", page, status)
                except HttpError as exc:
                    status.error(f"{instance}: {exc}")
                    break
                seen += len(items)
                for view in items:
                    post = self._parse(view, plan)
                    if post is not None:
                        found.append((post, (view.get("creator") or {}).get("id")))
                oldest = min((t for v in items if (t := _published(v))), default=None)
                if not items or oldest is None or oldest < plan.since or not following:
                    break
                page = page + step if numbered else following
            return found, seen

        posts: dict[str, Post] = {}
        people: dict[str, tuple[str, Any]] = {}     # account -> (server, its id there)
        total = 0
        with ThreadPoolExecutor(max_workers=max(len(servers), 1)) as pool:
            for instance, (found, seen) in zip(servers, pool.map(read, enumerate(servers))):
                total += seen
                for post, person in found:
                    if post.key not in posts:
                        posts[post.key] = post
                        if post.account.posts is None and person is not None:
                            people.setdefault(post.account.id, (instance, person))

        def count(account: str) -> tuple[str, int | None]:
            return account, None if deadline.passed() else self._post_counts(*people[account], status)

        with ThreadPoolExecutor(max_workers=max(len(servers), 1)) as pool:
            counts = dict(pool.map(count, list(people)[: int(self.settings.get("max_profiles", 200))]))
        for post in posts.values():
            if post.account.posts is None:
                post.account.posts = counts.get(post.account.id)
        return posts, total, servers

    # ---------- collection ----------
    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        instances = [str(i).strip().removeprefix("https://").strip("/") for i in self.settings.get("instances", [])]
        communities = [str(c).strip().lstrip("!") for c in self.settings.get("communities", [])]
        pages = max(int(self.settings.get("pages_per_community", 2)), 1)
        found, total, servers = self._read_network(instances, plan, deadline, status)
        if found:
            status.message = f"Read {total:,} comments across the network through {', '.join(servers)}"
            return list(found.values())
        if total or not communities:
            status.message = "Nothing political in the newest comments" if total else "No listed Lemmy server answered"
            if not total:
                status.error(status.message)
            return []

        posts: dict[str, Post] = {}
        need_counts: dict[str, list[Post]] = {}
        person_ids: dict[str, Any] = {}
        missing: list[str] = []

        instance = None
        for candidate in instances:
            # Use the first server whose Lemmy API answers; communities hosted elsewhere
            # are read through it (federation), so one server is enough.
            try:
                self._comments(candidate, communities[0], None, status)
                instance = candidate
                break
            except HttpError as exc:
                if _api_error(exc):
                    instance = candidate  # the API works; that community just isn't known there
                    break
                status.error(f"{candidate}: {exc}")
        if instance is None:
            status.message = "No Lemmy server answered"
            return []

        for community in communities:
            page: Any = None
            for _ in range(pages):
                if deadline.passed():
                    break
                try:
                    items, page = self._comments(instance, community, page, status)
                except HttpError as exc:
                    if _api_error(exc):
                        missing.append(community)
                    else:
                        status.error(f"{community}: {exc}")
                    break
                reached_old = False
                for view in items:
                    post = self._parse(view, plan)
                    if post is None:
                        created = parse_time(((view.get("comment") or {}).get("published_at"))
                                             or ((view.get("comment") or {}).get("published")))
                        if created and created < plan.since:
                            reached_old = True
                        continue
                    if post.key in posts:
                        continue
                    posts[post.key] = post
                    if post.account.posts is None:
                        need_counts.setdefault(post.account.id, []).append(post)
                        person_ids[post.account.id] = (view.get("creator") or {}).get("id")
                if reached_old or not page or not items:
                    break

        # Older (v3) servers don't include post counts with each comment.
        if self.api.get(instance) == "v3":
            for acct_id in list(need_counts)[: int(self.settings.get("max_profiles", 200))]:
                if deadline.passed():
                    break
                total = self._post_counts(instance, person_ids.get(acct_id), status)
                for p in need_counts[acct_id]:
                    p.account.posts = total

        notes = [f"read through {instance} (API {self.api.get(instance, '?')})"]
        if missing:
            notes.append(f"communities not found: {', '.join(missing)}")
        status.message = "; ".join(notes)
        return list(posts.values())

    def _parse(self, view: dict[str, Any], plan: CollectionPlan) -> Post | None:
        c = view.get("comment") or {}
        creator = view.get("creator") or {}
        post = view.get("post") or {}
        community = view.get("community") or {}
        if c.get("removed") or c.get("deleted") or creator.get("deleted"):
            return None
        if creator.get("banned") or view.get("creator_banned"):
            return None
        created = parse_time(c.get("published_at") or c.get("published"))
        content = str(c.get("content") or "")
        ap_id = str(c.get("ap_id") or "")
        acct_id = str(creator.get("ap_id") or creator.get("actor_id") or "")
        if created is None or created < plan.since or not content.strip() or not ap_id or not acct_id:
            return None
        text = _MD_LINK_RE.sub(lambda m: f"{m.group(1)} {m.group(2)}", content)
        title = str(post.get("name") or "")
        if self.topic_filter is not None:
            cats = self.topic_filter.categories(f"{title} {text}")
            if not cats:
                return None
        else:
            cats = [slug for slug, m in self.matchers.items() if slug != "other" and m.matches(f"{title} {text}")]
        if not cats:
            if "other" in self.matchers and self.matchers["other"].matches(f"{title} {text}"):
                cats = ["other"]
            else:
                return None
        counts = None
        if "post_count" in creator or "comment_count" in creator:
            try:
                counts = int(creator.get("post_count") or 0) + int(creator.get("comment_count") or 0)
            except (TypeError, ValueError):
                counts = None
        account = Account(
            platform=self.name,
            id=acct_id,
            handle=creator.get("name"),
            created_at=parse_time(creator.get("published_at") or creator.get("published")),
            posts=counts,
            has_avatar=bool(creator.get("avatar")),
            has_bio=bool(str(creator.get("bio") or "").strip()),
            declared_bot=bool(creator.get("bot_account")),
        )
        where = str(community.get("title") or community.get("name") or "")
        return Post(
            platform=self.name,
            id=ap_id,
            url=ap_id,
            text=text,
            created_at=created,
            account=account,
            categories=cats[:3],
            query=f"!{community.get('name', '')}" if community.get("name") else "lemmy",
            context=f"{where}: {title}".strip(": "),
            has_link=bool(URL_RE.search(text)),
        )


def _published(view: dict[str, Any]) -> Any:
    c = view.get("comment") or {}
    return parse_time(c.get("published_at") or c.get("published"))


def _api_error(exc: HttpError) -> bool:
    """True for an error answered by the Lemmy API itself (a JSON {"error": ...} body,
    e.g. couldnt_find_community), as opposed to a missing path or a network failure."""
    return exc.status is not None and 400 <= exc.status < 500 and '"error"' in str(exc)
