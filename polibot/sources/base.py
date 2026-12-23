"""Shared pieces for the platform collectors."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..http import Http, HttpError
from ..models import Post


@dataclass
class CategoryPlan:
    slug: str
    search_terms: list[str]          # already rotated + trending terms appended
    hashtags: list[str]
    subreddits: list[str]
    trending: list[str] = field(default_factory=list)   # this run's trending news terms


@dataclass
class CollectionPlan:
    categories: list[CategoryPlan]
    run_slot: int
    since: datetime
    now: datetime
    language: str = "en"

    def rotated(self, items: list[Any], count: int, offset: int = 0) -> list[Any]:
        """Picks `count` items, starting at a position that moves every run."""
        if not items or count <= 0:
            return []
        start = (self.run_slot + offset) % len(items)
        ordered = items[start:] + items[:start]
        return ordered[:count]


@dataclass
class SourceStatus:
    platform: str
    status: str = "ok"          # ok | partial | skipped | error
    message: str = ""
    posts: int = 0
    requests: int = 0
    errors: list[str] = field(default_factory=list)

    def error(self, msg: str) -> None:
        if len(self.errors) < 8:
            self.errors.append(msg[:300])

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "status": self.status,
            "message": self.message,
            "posts": self.posts,
            "requests": self.requests,
            "errors": self.errors,
        }


class Deadline:
    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def passed(self) -> bool:
        return time.monotonic() > self.end


class Source:
    """A platform collector. Subclasses implement `available` and `_collect`."""

    name = "base"
    label = "Base"

    def __init__(self, http: Http, settings: dict[str, Any], env: dict[str, str]):
        self.http = http
        self.settings = settings or {}
        self.env = env

    def enabled(self) -> bool:
        return bool(self.settings.get("enabled", True))

    def available(self) -> tuple[bool, str]:
        """Returns (can_run, reason_if_not)."""
        return True, ""

    def collect(self, plan: CollectionPlan, deadline: Deadline) -> tuple[list[Post], SourceStatus]:
        status = SourceStatus(self.name)
        if not self.enabled():
            status.status, status.message = "skipped", "Turned off in config/settings.yaml"
            return [], status
        ok, why = self.available()
        if not ok:
            status.status, status.message = "skipped", why
            return [], status
        try:
            posts = self._collect(plan, deadline, status)
        except HttpError as exc:
            status.error(str(exc))
            posts = []
        except Exception as exc:  # a bug or an unexpected API change must not stop other sources
            status.error(f"{type(exc).__name__}: {exc}")
            posts = []
        status.posts = len(posts)
        if status.errors and not posts:
            status.status = "error"
            if not status.message:
                status.message = status.errors[0]
        elif status.errors:
            status.status = "partial"
            if not status.message:
                status.message = f"{len(status.errors)} request(s) failed; first: {status.errors[0]}"
        if deadline.passed() and status.status == "ok":
            status.status = "partial"
            status.message = "Stopped early: time budget for this source used up"
        return posts, status

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        raise NotImplementedError
