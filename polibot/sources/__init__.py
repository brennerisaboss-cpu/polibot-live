"""Platform collectors."""

from .base import CategoryPlan, CollectionPlan, Deadline, Source, SourceStatus
from .bluesky import BlueskySource
from .bluesky_firehose import BlueskyFirehoseSource
from .lemmy import LemmySource
from .mastodon import MastodonSource
from .reddit import RedditSource
from .x import XSource
from .youtube import YouTubeSource

ALL_SOURCES = [BlueskySource, BlueskyFirehoseSource, MastodonSource, LemmySource, RedditSource, YouTubeSource, XSource]

__all__ = [
    "ALL_SOURCES",
    "BlueskyFirehoseSource",
    "BlueskySource",
    "CategoryPlan",
    "CollectionPlan",
    "Deadline",
    "LemmySource",
    "MastodonSource",
    "RedditSource",
    "Source",
    "SourceStatus",
    "XSource",
    "YouTubeSource",
]
