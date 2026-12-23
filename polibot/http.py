"""One shared HTTP client with timeouts, retries and polite rate limiting."""

from __future__ import annotations

import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import __version__

# Some APIs ask for a contact address in the User-Agent. Set POLIBOT_CONTACT (for
# example the URL of your published dashboard) to add one; nothing is added otherwise.
_CONTACT = os.environ.get("POLIBOT_CONTACT", "").strip()
USER_AGENT = f"polibot/{__version__} (research dashboard on political bot activity" + (
    f"; +{_CONTACT})" if _CONTACT else ")"
)

# Never wait longer than this for a server's Retry-After, so one throttled source
# cannot stall the whole run.
MAX_RETRY_AFTER_SECONDS = 30.0


class _CappedRetry(Retry):
    def get_retry_after(self, response):  # type: ignore[override]
        value = super().get_retry_after(response)
        if value is None:
            return None
        return min(value, MAX_RETRY_AFTER_SECONDS)


class HttpError(Exception):
    """An HTTP request failed. `status` is the HTTP status, or None for network errors."""

    def __init__(self, message: str, status: int | None = None, url: str = ""):
        super().__init__(message)
        self.status = status
        self.url = url


class Http:
    def __init__(self, min_interval: float = 0.25, timeout: float = 30.0):
        self.session = requests.Session()
        retry = _CappedRetry(
            total=3,
            connect=3,
            read=2,
            status=3,
            backoff_factor=1.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers["User-Agent"] = USER_AGENT
        self.timeout = timeout
        self.min_interval = min_interval
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def _throttle(self, url: str) -> None:
        """Spaces out requests to one host. Reserves a slot under the lock but waits outside
        it, so sources running side by side don't hold each other up."""
        host = urlparse(url).netloc
        with self._lock:
            slot = max(self._last.get(host, 0.0) + self.min_interval, time.monotonic())
            self._last[host] = slot
        time.sleep(max(slot - time.monotonic(), 0))

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self._throttle(url)
        kwargs.setdefault("timeout", self.timeout)
        try:
            resp = self.session.request(method, url, **kwargs)
        except requests.RequestException as exc:
            raise HttpError(f"{type(exc).__name__}: {exc}", None, url) from exc
        if resp.status_code >= 400:
            snippet = resp.text[:300].replace("\n", " ") if resp.text else ""
            raise HttpError(f"HTTP {resp.status_code} from {urlparse(url).netloc}: {snippet}",
                            resp.status_code, url)
        return resp

    def get_json(self, url: str, **kwargs: Any) -> Any:
        resp = self.request("GET", url, **kwargs)
        try:
            return resp.json()
        except ValueError as exc:
            raise HttpError(f"Invalid JSON from {urlparse(url).netloc}", resp.status_code, url) from exc

    def post_json(self, url: str, **kwargs: Any) -> Any:
        resp = self.request("POST", url, **kwargs)
        try:
            return resp.json()
        except ValueError as exc:
            raise HttpError(f"Invalid JSON from {urlparse(url).netloc}", resp.status_code, url) from exc

    def get_text(self, url: str, **kwargs: Any) -> str:
        return self.request("GET", url, **kwargs).text

    def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        return self.request("GET", url, **kwargs).content
