from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polibot.config import load_config  # noqa: E402
from polibot.http import HttpError  # noqa: E402
from polibot.models import Account, Post  # noqa: E402

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def cfg():
    return load_config()


@pytest.fixture
def now():
    return NOW


class FakeHttp:
    """Stands in for polibot.http.Http. `routes` maps a URL substring to a handler
    (url, kwargs) -> data, or to data directly. Unmatched URLs raise HttpError(404)."""

    def __init__(self, routes: dict[str, Any]):
        self.routes = routes
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def _handle(self, method: str, url: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((method, url, kwargs))
        for frag, handler in self.routes.items():
            if frag in url:
                result = handler(url, kwargs) if callable(handler) else handler
                if isinstance(result, HttpError):
                    raise result
                return result
        raise HttpError(f"HTTP 404 from test: {url}", 404, url)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        return self._handle("GET", url, kwargs)

    def post_json(self, url: str, **kwargs: Any) -> Any:
        return self._handle("POST", url, kwargs)

    def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        data = self._handle("GET", url, kwargs)
        return data if isinstance(data, bytes) else str(data).encode()


@pytest.fixture
def fake_http() -> Callable[[dict[str, Any]], FakeHttp]:
    return FakeHttp


def make_account(i: int | str, *, bot: bool = False, platform: str = "bluesky") -> Account:
    if bot:
        return Account(platform, f"bot-{i}", handle=f"patriot{48213900 + hash(str(i)) % 1000000:08d}",
                       created_at=NOW - timedelta(days=10), followers=2, following=1500, posts=6000,
                       has_avatar=False, has_bio=False)
    return Account(platform, f"human-{i}", handle=f"person{i}", created_at=NOW - timedelta(days=900),
                   followers=300, following=200, posts=2000, has_avatar=True, has_bio=True)


def make_post(i: int | str, text: str, account: Account, category: str = "immigration",
              minutes_ago: int = 30) -> Post:
    return Post(platform=account.platform, id=f"p{i}", url=f"https://example.com/{i}", text=text,
                created_at=NOW - timedelta(minutes=minutes_ago), account=account, categories=[category])
