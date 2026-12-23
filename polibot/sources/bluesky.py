"""Bluesky collector (AT Protocol).

Without credentials it uses the public AppView (one page per search). With an app
password (BSKY_HANDLE + BSKY_APP_PASSWORD) it logs in and sends requests through the
account's server, which Bluesky documents as the normal authenticated route.
"""

from __future__ import annotations

from typing import Any

from ..http import HttpError
from ..models import Account, Post, iso, parse_time
from ..text import URL_RE
from .base import CollectionPlan, Deadline, Source, SourceStatus

PUBLIC_SEARCH_BASE = "https://api.bsky.app/xrpc"
PUBLIC_PROFILE_BASE = "https://public.api.bsky.app/xrpc"
DEFAULT_ENTRYWAY = "https://bsky.social"


class BlueskySource(Source):
    name = "bluesky"
    label = "Bluesky"

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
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
        refusals = 0
        for cat in plan.categories:
            for term in cat.search_terms[:per_cat]:
                if deadline.passed() or refusals >= 3:
                    break
                cursor: str | None = None
                for _ in range(pages):
                    params: dict[str, Any] = {
                        "q": term,
                        "sort": "latest",
                        "since": iso(plan.since),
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
                        if post is None or post.created_at < plan.since:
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
        self._enrich_profiles(list(posts.values()), deadline, status)
        return list(posts.values())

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
            context="reply" if record.get("reply") else "post",
            lang=langs[0] if langs else None,
            has_link=link_facet or "external" in embed_type or bool(URL_RE.search(text)),
            link_title=embed_title(record),
        )

    def _enrich_profiles(self, posts: list[Post], deadline: Deadline, status: SourceStatus) -> None:
        base = self._auth_base if self._token else PUBLIC_PROFILE_BASE
        enrich_profiles(self.http, posts, base, self._headers(), int(self.settings.get("max_profiles", 2500)),
                        deadline, status)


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
    for i in range(0, len(dids), 25):
        if deadline.passed():
            break
        batch = dids[i : i + 25]
        status.requests += 1
        try:
            data = http.get_json(f"{base}/app.bsky.actor.getProfiles", params={"actors": batch}, headers=headers)
        except HttpError as exc:
            status.error(f"profiles: {exc}")
            continue
        for prof in data.get("profiles", []) or []:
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
