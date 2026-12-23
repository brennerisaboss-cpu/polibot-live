"""Nostr: an open network of public relays. No accounts, company or keys needed to read it.

Each relay is asked, over a websocket, for text notes (kind 1) and comments (kind 1111):

- notes carrying one of our topic hashtags, over the whole window;
- every note, in evenly spaced slices of the window, kept only when clearly political.

Authors' profiles (kind 0) and how much each posted in the last 24 hours are then looked
up. Nostr has no sign-up date or follower count, so the scoring relies on posting rate,
repetition and the profile.

Notes copied in from other networks (a "proxy" tag, NIP-48) are skipped, because those
networks are read directly. Relays check signatures before accepting a note.

Specs: https://github.com/nostr-protocol/nips (01 basics, 19 links, 24 "bot" flag,
36 content warnings, 48 proxied notes).
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, Callable

from ..http import USER_AGENT
from ..models import Account, Post, parse_time
from ..relevance import TopicFilter
from ..text import URL_RE
from .base import CollectionPlan, Deadline, Source, SourceStatus

KINDS = [1, 1111]
MAX_TEXT = 3000
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_RE = re.compile(r"https?://\S+\.(?:jpe?g|png|gif|webp|mp4|mov|webm|m3u8|mp3)(?:[?#]\S*)?", re.IGNORECASE)
_BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _default_connect(url: str):  # pragma: no cover - exercised live, not in unit tests
    from websockets.sync.client import connect

    return connect(url, open_timeout=15, close_timeout=3, max_size=2**23, user_agent_header=USER_AGENT)


# ---------- NIP-19 links ----------
def _polymod(values: list[int]) -> int:
    chk = 1
    for v in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i, gen in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
            chk ^= gen if (top >> i) & 1 else 0
    return chk


def bech32(prefix: str, data: bytes) -> str:
    bits = "".join(f"{b:08b}" for b in data)
    bits += "0" * (-len(bits) % 5)
    words = [int(bits[i:i + 5], 2) for i in range(0, len(bits), 5)]
    head = [ord(c) >> 5 for c in prefix] + [0] + [ord(c) & 31 for c in prefix]
    check = _polymod(head + words + [0] * 6) ^ 1
    words += [(check >> 5 * (5 - i)) & 31 for i in range(6)]
    return f"{prefix}1" + "".join(_BECH32[w] for w in words)


def note_link(event_id: str, relay: str) -> str:
    """A web link to a note. njump.me shows any Nostr note without an account."""
    hint = f"wss://{relay}".encode("ascii")
    data = bytes([0, 32]) + bytes.fromhex(event_id) + bytes([1, len(hint)]) + hint
    return f"https://njump.me/{bech32('nevent', data)}"


class NostrSource(Source):
    name = "nostr"
    label = "Nostr"

    def __init__(
        self, *args: Any, topic_filter: TopicFilter | None = None, connect: Callable[[str], Any] | None = None,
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
            return False, "No topic filter to select posts with"
        return True, ""

    # ---------- one relay ----------
    def _ask(self, ws: Any, query: dict[str, Any], status: SourceStatus, wait: float = 20.0) -> list[dict[str, Any]]:
        """Sends one query and returns its stored events."""
        status.requests += 1
        sub = f"p{status.requests}-{time.monotonic_ns() % 10**9}"
        ws.send(json.dumps(["REQ", sub, query]))
        out: list[dict[str, Any]] = []
        end = time.monotonic() + wait
        while (left := end - time.monotonic()) > 0:
            try:
                msg = json.loads(ws.recv(timeout=left))
            except TimeoutError:
                break
            except ValueError:
                continue
            if not isinstance(msg, list) or len(msg) < 2 or msg[1] != sub:
                continue        # NOTICE / AUTH, or a late event of an earlier query
            if msg[0] == "EVENT" and len(msg) > 2 and isinstance(msg[2], dict):
                out.append(msg[2])
            elif msg[0] == "EOSE":
                ws.send(json.dumps(["CLOSE", sub]))
                break
            elif msg[0] == "CLOSED":
                break
        return out

    def _read_relay(
        self, relay: str, tags: list[str], plan: CollectionPlan, deadline: Deadline, status: SourceStatus
    ) -> tuple[dict[str, Post], set[str], str]:
        """(posts by note id, ids of all notes read, error)"""
        since, now = int(plan.since.timestamp()), int(plan.now.timestamp())
        limit = int(self.settings.get("notes_per_request", 500))
        slices = max(int(self.settings.get("slices", 36)), 1)
        found: dict[str, Post] = {}
        read: set[str] = set()

        def take(events: list[dict[str, Any]], query: str) -> None:
            for ev in events:
                eid = str(ev.get("id") or "")
                if eid in read:
                    continue
                read.add(eid)
                post = self._parse(ev, relay, plan, query)
                if post is not None:
                    found[eid] = post

        try:
            with self.connect(f"wss://{relay}") as ws:
                until = now
                for _ in range(max(int(self.settings.get("tag_pages", 4)), 0)):
                    if deadline.passed():
                        break
                    events = self._ask(ws, {"kinds": KINDS, "#t": tags, "since": since, "until": until,
                                            "limit": limit}, status)
                    take(events, "hashtag")
                    oldest = min((int(e.get("created_at") or until) for e in events), default=since)
                    if not events or oldest <= since or oldest >= until:
                        break
                    until = oldest
                step = max((now - since) / slices, 1)
                for i in range(slices):
                    if deadline.passed():
                        break
                    end = now - int(i * step)
                    take(self._ask(ws, {"kinds": KINDS, "since": max(int(end - step), since), "until": end,
                                        "limit": limit}, status), "all notes")
        except Exception as exc:  # refused, dropped or timed out: keep what was read
            return found, read, f"{relay}: {type(exc).__name__}: {str(exc)[:120]}"
        return found, read, ""

    def _read_authors(
        self, relay: str, authors: list[str], count: bool, plan: CollectionPlan, deadline: Deadline,
        status: SourceStatus,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
        """Profiles, and (if `count`) how many notes each author posted in the last 24 hours."""
        profiles: dict[str, dict[str, Any]] = {}
        counts: dict[str, int] = {}
        day_ago = int((plan.now - timedelta(hours=24)).timestamp())
        try:
            with self.connect(f"wss://{relay}") as ws:
                for i in range(0, len(authors), 100):
                    if deadline.passed():
                        break
                    for ev in self._ask(ws, {"kinds": [0], "authors": authors[i:i + 100]}, status):
                        pk = str(ev.get("pubkey") or "")
                        if int(ev.get("created_at") or 0) >= profiles.get(pk, {}).get("_at", 0):
                            try:
                                data = json.loads(ev.get("content") or "{}")
                            except ValueError:
                                continue
                            if isinstance(data, dict):
                                profiles[pk] = {**data, "_at": int(ev.get("created_at") or 0)}
                for pk in authors if count else []:
                    if deadline.passed():
                        break
                    events = self._ask(ws, {"kinds": KINDS, "authors": [pk], "since": day_ago, "limit": 300},
                                       status, wait=8.0)
                    counts[pk] = len({e.get("id") for e in events})
        except Exception:  # noqa: BLE001 - details are optional; the posts are kept without them
            pass
        return profiles, counts

    # ---------- collection ----------
    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        relays = [str(r).removeprefix("wss://").strip("/ ") for r in self.settings.get("relays", [])]
        if not relays:
            status.message = "No Nostr relays listed in config/settings.yaml"
            return []
        tags = sorted({t.lower() for c in plan.categories for t in c.hashtags}
                      | {str(t).lower() for t in self.settings.get("extra_hashtags", [])})

        def read(relay: str) -> tuple[dict[str, Post], set[str], str]:
            result = self._read_relay(relay, tags, plan, deadline, status)
            if result[2] and not result[1] and not deadline.passed():
                time.sleep(float(self.settings.get("retry_wait_seconds", 5)))     # often a passing overload
                result = self._read_relay(relay, tags, plan, deadline, status)
            return result

        with ThreadPoolExecutor(max_workers=len(relays)) as pool:
            results = list(pool.map(read, relays))

        posts: dict[str, Post] = {}
        home: dict[str, str] = {}          # author -> a relay that has their notes
        failed = [err for _, _, err in results if err]
        for relay, (found, _, _) in zip(relays, results):
            for eid, post in found.items():
                if eid not in posts:
                    posts[eid] = post
                home.setdefault(post.account.id, relay)
        working = len(relays) - len(failed)
        if failed and not posts:
            for err in failed:
                status.error(err)
            status.message = "No Nostr relay answered"
            return []

        self._add_details(posts, home, relays, plan, deadline, status)
        status.message = (f"Read {len(set().union(*(ids for _, ids, _ in results))):,} notes from {working} of {len(relays)} relays; "
                          f"{len(posts):,} matched a topic")
        return list(posts.values())

    def _add_details(
        self, posts: dict[str, Post], home: dict[str, str], relays: list[str], plan: CollectionPlan,
        deadline: Deadline, status: SourceStatus,
    ) -> None:
        authors = list(home)[: int(self.settings.get("max_profiles", 1200))]
        jobs = [(r, [a for a in authors if home[a] == r], True) for r in relays]
        jobs += [(str(r), authors, False) for r in self.settings.get("profile_relays", [])]
        jobs = [j for j in jobs if j[1]]
        if not jobs:
            return
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            answers = list(pool.map(lambda j: self._read_authors(*j, plan, deadline, status), jobs))
        profiles: dict[str, dict[str, Any]] = {}
        counts: dict[str, int] = {}
        for prof, cnt in answers:
            counts.update(cnt)
            for pk, data in prof.items():
                if data["_at"] >= profiles.get(pk, {}).get("_at", 0):
                    profiles[pk] = data
        for post in posts.values():
            a = post.account
            a.posts_24h = counts.get(a.id)
            data = profiles.get(a.id)
            if data is None:
                continue               # not found on these relays: unknown, not suspicious
            a.handle = str(data.get("name") or "") or None
            a.has_avatar = bool(str(data.get("picture") or "").strip())
            a.has_bio = bool(str(data.get("about") or "").strip())
            a.declared_bot = bool(a.declared_bot) or data.get("bot") is True

    def _parse(self, ev: dict[str, Any], relay: str, plan: CollectionPlan, query: str) -> Post | None:
        eid, author = str(ev.get("id") or ""), str(ev.get("pubkey") or "")
        if ev.get("kind") not in KINDS or not _HEX64.match(eid) or not _HEX64.match(author):
            return None
        created = parse_time(ev.get("created_at"))
        if created is None or created < plan.since or created > plan.now + timedelta(minutes=5):
            return None
        tags = [t for t in (ev.get("tags") or []) if isinstance(t, list) and t]
        names = {str(t[0]) for t in tags}
        proxied = {str(t[2]).lower() for t in tags if t[0] == "proxy" and len(t) > 2}
        if "content-warning" in names or proxied - {"rss"}:
            return None
        text = _MEDIA_RE.sub(" ", str(ev.get("content") or ""))[:MAX_TEXT].strip()
        if not text or text[0] in "{[":
            return None             # machine data, not a message
        cats = self.topic_filter.categories(text) if self.topic_filter else []
        if not cats:
            return None
        return Post(
            platform=self.name,
            id=eid,
            url=note_link(eid, relay),
            text=text,
            created_at=created,
            account=Account(platform=self.name, id=author, declared_bot=True if proxied else None),
            categories=cats,
            query=query,
            context="reply" if names & {"e", "E"} else "post",
            has_link=bool(URL_RE.search(text)),
        )
