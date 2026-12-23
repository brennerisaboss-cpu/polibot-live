"""Bluesky collector (AT Protocol): the comment sections of political posts.

Searches for each topic find posts that people are replying to; the busiest political
ones are then opened and every reply under them is read. Replies that the searches turn up
directly are kept too. Standalone posts are only used to find threads.

Without credentials it uses the public AppView (one page per search). With an app
password (BSKY_HANDLE + BSKY_APP_PASSWORD) it logs in and sends requests through the
account's server, which Bluesky documents as the normal authenticated route.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from ..http import HttpError
from ..models import Account, Post, iso, parse_time
from ..relevance import TopicFilter
from ..text import URL_RE
from .base import CollectionPlan, Deadline, Source, SourceStatus

PUBLIC_SEARCH_BASE = "https://api.bsky.app/xrpc"
PUBLIC_PROFILE_BASE = "https://public.api.bsky.app/xrpc"
DEFAULT_ENTRYWAY = "https://bsky.social"


class BlueskySource(Source):
    name = "bluesky"
    label = "Bluesky"

    def __init__(self, *args: Any, topic_filter: TopicFilter | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.topic_filter = topic_filter
        self._token: str | None = None
        self._auth_base: str | None = None

    @property
    def has_credentials(self) -> bool:
        return bool(self.env.get("BSKY_HANDLE") and self.env.get("BSKY_APP_PASSWORD"))

    def _login(self, status: SourceStatus) -> None:
        host = (self.env.get("BSKY_PDS_HOST") or DEFAULT_ENTRYWAY).rstrip("/")
        if not host.startswith("http"):
            host = "https://" + host
        status.requests += 1
        data = self.http.post_json(
            f"{host}/xrpc/com.atproto.server.createSession",
            json={"identifier": self.env["BSKY_HANDLE"], "password": self.env["BSKY_APP_PASSWORD"]},
        )
        self._token = data.get("accessJwt")
        endpoint = host
        for svc in (data.get("didDoc") or {}).get("service", []) or []:
            if str(svc.get("id", "")).endswith("#atproto_pds") and svc.get("serviceEndpoint"):
                endpoint = str(svc["serviceEndpoint"]).rstrip("/")
                break
        self._auth_base = f"{endpoint}/xrpc"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        if self.has_credentials:
            try:
                self._login(status)
            except HttpError as exc:
                status.error(f"Login failed ({exc}); continuing without logging in")
                self._token = None
        logged_in = bool(self._token)
        search_base = self._auth_base if logged_in else PUBLIC_SEARCH_BASE
        per_cat = int(self.settings.get("queries_per_category", 3))
        limit = max(1, min(int(self.settings.get("results_per_query", 100)), 100))
        pages = int(self.settings.get("pages_per_query", 2)) if logged_in else 1

        posts: dict[str, Post] = {}
        # Post uri -> (replies, topics, text, topic it was found under)
        threads: dict[str, tuple[int, list[str], str, str]] = {}
        # Yesterday's posts still collect replies; those are filtered by date afterwards.
        thread_since = plan.since - timedelta(hours=float(self.settings.get("thread_age_hours", 24)))
        min_replies = int(self.settings.get("min_replies", 5))
        refusals = 0
        for cat in plan.categories:
            for term, sort in [(t, s) for t in cat.search_terms[:per_cat] for s in ("top", "latest")]:
                if deadline.passed() or refusals >= 3:
                    break
                cursor: str | None = None
                for _ in range(pages):
                    params: dict[str, Any] = {
                        "q": term,
                        "sort": sort,
                        "since": iso(thread_since if sort == "top" else plan.since),
                        "limit": limit,
                    }
                    if plan.language:
                        params["lang"] = plan.language
                    if cursor:
                        params["cursor"] = cursor
                    status.requests += 1
                    try:
                        data = self.http.get_json(
                            f"{search_base}/app.bsky.feed.searchPosts", params=params, headers=self._headers()
                        )
                    except HttpError as exc:
                        status.error(f"search {term!r}: {exc}")
                        if exc.status in (401, 403):
                            refusals += 1
                        break
                    for pv in data.get("posts", []) or []:
                        post = self._parse_post(pv, cat.slug, term)
                        if post is None:
                            continue
                        if not post.is_comment:
                            replies = _int(pv.get("replyCount")) or 0
                            topics = self._topics(post)
                            if replies >= min_replies and topics and post.id not in threads:
                                threads[post.id] = (replies, topics, quotable(pv), cat.slug)
                            continue
                        if post.created_at < plan.since:
                            continue
                        existing = posts.get(post.key)
                        if existing:
                            if cat.slug not in existing.categories:
                                existing.categories.append(cat.slug)
                        else:
                            posts[post.key] = post
                    cursor = data.get("cursor")
                    if not cursor:
                        break
        if refusals >= 3 and not logged_in:
            status.message = (
                "Bluesky refused anonymous searches from this server. Add the BSKY_HANDLE and "
                "BSKY_APP_PASSWORD repository secrets to fix this."
            )
        place_in_threads(self.http, list(posts.values()), self.topic_filter, len(posts), deadline, status)
        found = len(posts)
        opened = self._read_threads(threads, plan, posts, deadline, status)
        if opened:
            status.message = (f"Opened {opened:,} political threads and read {len(posts) - found:,} comments in them, "
                              f"plus {found:,} replies from searches")
        self._enrich_profiles(list(posts.values()), deadline, status)
        return list(posts.values())

    def _topics(self, post: Post) -> list[str]:
        if self.topic_filter is None:
            return []
        return self.topic_filter.categories(f"{post.text} {post.link_title}".strip())

    # ---------- comment sections ----------
    def _read_threads(
        self, threads: dict[str, tuple[int, list[str], str, str]], plan: CollectionPlan, posts: dict[str, Post],
        deadline: Deadline, status: SourceStatus,
    ) -> int:
        """Reads every reply under the busiest threads, sharing them out between topics.
        Returns how many threads were opened."""
        by_topic: dict[str, list[str]] = {}
        for uri, (_, _, _, slug) in sorted(threads.items(), key=lambda t: -t[1][0]):
            by_topic.setdefault(slug, []).append(uri)
        order = [uris[i] for i in range(max(map(len, by_topic.values()), default=0))
                 for uris in by_topic.values() if i < len(uris)]
        chosen = order[: int(self.settings.get("threads", 200))]

        def read(uri: str) -> list[Post]:
            if deadline.passed():
                return []
            status.requests += 1
            try:
                data = self.http.get_json(f"{PUBLIC_PROFILE_BASE}/app.bsky.feed.getPostThread",
                                          params={"uri": uri, "depth": 10, "parentHeight": 0})
            except HttpError:
                return []                # deleted, or hidden from people who aren't logged in
            _, topics, text, _ = threads[uri]
            out = []
            for pv in thread_replies(data.get("thread") or {}):
                post = self._parse_post(pv, topics[0], "comment section")
                if post is None or not post.is_comment or post.created_at < plan.since:
                    continue
                if plan.language and post.lang and not post.lang.lower().startswith(plan.language.lower()):
                    continue
                post.reply_to(text, topics)
                out.append(post)
            return out

        with ThreadPoolExecutor(max_workers=6) as pool:
            for found in pool.map(read, chosen):
                for post in found:
                    posts[post.key] = post       # knows its thread, so better than a search hit
        return len(chosen)

    def _parse_post(self, pv: dict[str, Any], category: str, term: str) -> Post | None:
        record = pv.get("record") or {}
        author = pv.get("author") or {}
        uri = str(pv.get("uri", ""))
        did = str(author.get("did", ""))
        text = str(record.get("text", "") or "")
        created = parse_time(record.get("createdAt") or pv.get("indexedAt"))
        if not uri or not did or not text.strip() or created is None:
            return None
        rkey = uri.rsplit("/", 1)[-1]
        labels = {str(lab.get("val", "")).lower() for lab in (author.get("labels") or []) if isinstance(lab, dict)}
        account = Account(
            platform=self.name,
            id=did,
            handle=author.get("handle"),
            created_at=parse_time(author.get("createdAt")),
            # The API leaves "avatar" out entirely when an account has none.
            has_avatar=bool(author.get("avatar")),
            declared_bot=True if labels & {"bot", "automated"} else None,
        )
        langs = record.get("langs") or []
        embed_type = str((record.get("embed") or {}).get("$type", ""))
        link_facet = any(
            "#link" in str(f.get("$type", ""))
            for facet in (record.get("facets") or []) for f in (facet.get("features") or [])
        )
        return Post(
            platform=self.name,
            id=uri,
            url=f"https://bsky.app/profile/{did}/post/{rkey}",
            text=text,
            created_at=created,
            account=account,
            categories=[category],
            query=term,
            context="reply" if replies_to_others(record, did) else "post",
            thread=str(((record.get("reply") or {}).get("root") or {}).get("uri") or ""),
            lang=langs[0] if langs else None,
            has_link=link_facet or "external" in embed_type or bool(URL_RE.search(text)),
            link_title=embed_title(record),
        )

    def _enrich_profiles(self, posts: list[Post], deadline: Deadline, status: SourceStatus) -> None:
        base = self._auth_base if self._token else PUBLIC_PROFILE_BASE
        enrich_profiles(self.http, posts, base, self._headers(), int(self.settings.get("max_profiles", 2500)),
                        deadline, status)


def replies_to_others(record: dict[str, Any], did: str) -> bool:
    """True for a reply, except when someone continues their own thread."""
    reply = record.get("reply") or {}
    if not reply:
        return False
    uris = [str((reply.get(k) or {}).get("uri") or "") for k in ("root", "parent")]
    return not all(u.startswith(f"at://{did}/") for u in uris)


def thread_replies(thread: dict[str, Any]) -> list[dict[str, Any]]:
    """Every reply in a getPostThread answer, however deep."""
    out: list[dict[str, Any]] = []
    todo = list(thread.get("replies") or [])
    while todo:
        node = todo.pop()
        if isinstance(node, dict) and isinstance(node.get("post"), dict):      # not blocked or deleted
            out.append(node["post"])
            todo += node.get("replies") or []
    return out


def fetch_posts(
    http: Any, uris: list[str], deadline: Deadline, status: SourceStatus,
) -> dict[str, dict[str, Any]]:
    """Public post views by uri, 25 per request."""
    def batch(i: int) -> list[dict[str, Any]]:
        if deadline.passed():
            return []
        status.requests += 1
        try:
            data = http.get_json(f"{PUBLIC_PROFILE_BASE}/app.bsky.feed.getPosts", params={"uris": uris[i:i + 25]})
        except HttpError as exc:
            status.error(f"posts: {exc}")
            return []
        return [p for p in data.get("posts") or [] if isinstance(p, dict)]

    with ThreadPoolExecutor(max_workers=6) as pool:
        return {str(p.get("uri")): p for found in pool.map(batch, range(0, len(uris), 25)) for p in found}


def quotable(pv: dict[str, Any]) -> str:
    """The text of a post that a comment answers, or "" when its author asks not to be shown
    to people who aren't logged in (a Bluesky privacy setting)."""
    labels = {str(lab.get("val", "")) for lab in ((pv.get("author") or {}).get("labels") or []) if isinstance(lab, dict)}
    return "" if "!no-unauthenticated" in labels else str((pv.get("record") or {}).get("text") or "")


def place_in_threads(
    http: Any, replies: list[Post], topic_filter: TopicFilter | None, limit: int, deadline: Deadline,
    status: SourceStatus,
) -> None:
    """Looks up the posts that started the busiest threads, so that each reply knows what
    it answers and whether that is political."""
    if topic_filter is None:
        return
    busiest = [uri for uri, _ in Counter(p.thread for p in replies if p.thread).most_common(limit)]
    about: dict[str, tuple[str, list[str]]] = {}
    for uri, pv in fetch_posts(http, busiest, deadline, status).items():
        record = pv.get("record") or {}
        text = str(record.get("text") or "")
        about[uri] = quotable(pv), topic_filter.categories(f"{text} {embed_title(record)}".strip())
    for p in replies:
        if p.is_comment and p.thread in about:
            p.reply_to(*about[p.thread])


def embed_title(record: dict[str, Any]) -> str:
    """Title of the link card attached to a post, if any."""
    embed = record.get("embed") or {}
    external = embed.get("external") or (embed.get("media") or {}).get("external") or {}
    return str(external.get("title") or "")


def enrich_profiles(
    http: Any, posts: list[Post], base: str, headers: dict[str, str], max_profiles: int,
    deadline: Deadline, status: SourceStatus,
) -> None:
    """Fills in account details (age, followers, posts, avatar, bio) from public profiles,
    25 accounts per request."""
    by_did: dict[str, list[Post]] = {}
    for p in posts:
        by_did.setdefault(p.account.id, []).append(p)
    dids = list(by_did)[:max_profiles]

    def batch(i: int) -> list[dict[str, Any]]:
        if deadline.passed():
            return []
        status.requests += 1
        try:
            data = http.get_json(f"{base}/app.bsky.actor.getProfiles", params={"actors": dids[i:i + 25]}, headers=headers)
        except HttpError as exc:
            status.error(f"profiles: {exc}")
            return []
        return data.get("profiles", []) or []

    with ThreadPoolExecutor(max_workers=6) as pool:
        for prof in [p for found in pool.map(batch, range(0, len(dids), 25)) for p in found]:
            for p in by_did.get(str(prof.get("did", "")), []):
                a = p.account
                a.handle = prof.get("handle") or a.handle
                a.created_at = parse_time(prof.get("createdAt")) or a.created_at
                a.followers = _int(prof.get("followersCount"))
                a.following = _int(prof.get("followsCount"))
                a.posts = _int(prof.get("postsCount"))
                a.has_avatar = bool(prof.get("avatar"))
                a.has_bio = bool(str(prof.get("description") or "").strip())
                labels = {str(lab.get("val", "")).lower() for lab in (prof.get("labels") or []) if isinstance(lab, dict)}
                if labels & {"bot", "automated"}:
                    a.declared_bot = True


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
