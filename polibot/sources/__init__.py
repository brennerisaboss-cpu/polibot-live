"""Platform collectors."""

from .base import CategoryPlan, CollectionPlan, Deadline, Source, SourceStatus
from .bluesky import BlueskySource
from .bluesky_firehose import BlueskyFirehoseSource
from .hackernews import HackerNewsSource
from .lemmy import LemmySource
from .mastodon import MastodonSource
from .nostr import NostrSource
from .reddit import RedditSource
from .x import XSource
from .youtube import YouTubeSource

# The first six need no keys.
ALL_SOURCES = [BlueskySource, BlueskyFirehoseSource, MastodonSource, NostrSource, LemmySource, HackerNewsSource,
               RedditSource, YouTubeSource, XSource]

__all__ = [
    "ALL_SOURCES",
    "BlueskyFirehoseSource",
    "BlueskySource",
    "CategoryPlan",
    "CollectionPlan",
    "Deadline",
    "HackerNewsSource",
    "LemmySource",
    "MastodonSource",
    "NostrSource",
    "RedditSource",
    "Source",
    "SourceStatus",
    "XSource",
    "YouTubeSource",
]
