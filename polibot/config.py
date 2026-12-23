"""Loads the YAML configuration files into plain Python structures."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_DIR = ROOT / "config"
# Raise this when code changes what gets flagged, so stored flags are re-checked once.
RULES_VERSION = 5


@dataclass
class Category:
    slug: str
    name: str
    description: str
    keywords: list[str]
    search_terms: list[str]
    hashtags: list[str]
    subreddits: list[str]


@dataclass
class Tactic:
    code: str
    label: str
    motive: str
    patterns: list[re.Pattern]
    # "political": political on its own; "promo": self-promotion or scams, never political
    # on its own; "": counts only together with a topic keyword.
    role: str = ""


@dataclass
class Lexicon:
    # lean -> list of (lowercased) terms
    leans: dict[str, list[str]]
    lean_labels: dict[str, str]
    tactics: dict[str, Tactic]
    # "words" (what is said) and, per lean, the figures it is said about.
    attacks: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class Config:
    settings: dict[str, Any]
    categories: list[Category]
    lexicon: Lexicon
    feeds: list[dict[str, str]]
    config_dir: Path = field(default=DEFAULT_CONFIG_DIR)
    anchors: list[str] = field(default_factory=list)
    weak_terms: list[str] = field(default_factory=list)
    product_terms: list[str] = field(default_factory=list)
    ambiguous_terms: list[str] = field(default_factory=list)
    finance_terms: list[str] = field(default_factory=list)
    adult_terms: list[str] = field(default_factory=list)

    @property
    def rules_id(self) -> str:
        """Changes whenever a rule that decides what is flagged changes (word lists, topics,
        scoring, or RULES_VERSION for changes in code)."""
        parts = [str(RULES_VERSION), json.dumps(self.settings.get("scoring") or {}, sort_keys=True)]
        for name in ("lexicon.yaml", "topics.yaml"):
            parts.append((self.config_dir / name).read_text(encoding="utf-8"))
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]

    def category(self, slug: str) -> Category | None:
        for c in self.categories:
            if c.slug == slug:
                return c
        return None

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.settings
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


def _str_list(value: Any) -> list[str]:
    if not value:
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def load_config(config_dir: str | os.PathLike | None = None) -> Config:
    base = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
    settings = yaml.safe_load((base / "settings.yaml").read_text(encoding="utf-8")) or {}
    topics = yaml.safe_load((base / "topics.yaml").read_text(encoding="utf-8")) or {}
    lex = yaml.safe_load((base / "lexicon.yaml").read_text(encoding="utf-8")) or {}

    categories: list[Category] = []
    seen: set[str] = set()
    for raw in topics.get("categories", []):
        slug = str(raw["slug"]).strip()
        if not re.fullmatch(r"[a-z0-9-]+", slug):
            raise ValueError(f"Category slug {slug!r} must be lowercase letters, digits and dashes")
        if slug in seen:
            raise ValueError(f"Duplicate category slug {slug!r}")
        seen.add(slug)
        categories.append(
            Category(
                slug=slug,
                name=str(raw.get("name", slug)),
                description=str(raw.get("description", "")),
                keywords=_str_list(raw.get("keywords")),
                search_terms=_str_list(raw.get("search_terms")),
                hashtags=[h.lstrip("#") for h in _str_list(raw.get("hashtags"))],
                subreddits=[s.removeprefix("r/") for s in _str_list(raw.get("subreddits"))],
            )
        )
    if "other" not in seen:
        categories.append(Category("other", "Other Trending", "", [], [], [], []))

    leans: dict[str, list[str]] = {}
    lean_labels: dict[str, str] = {}
    for lean, spec in (lex.get("leans") or {}).items():
        leans[lean] = [t.lower() for t in _str_list(spec.get("terms"))]
        lean_labels[lean] = str(spec.get("label", lean))
    tactics: dict[str, Tactic] = {}
    for code, spec in (lex.get("tactics") or {}).items():
        tactics[code] = Tactic(
            code=code,
            label=str(spec.get("label", code)),
            motive=" ".join(str(spec.get("motive", "")).split()),
            patterns=[re.compile(p, re.IGNORECASE) for p in _str_list(spec.get("patterns"))],
            role=str(spec.get("role", "")),
        )

    feeds_file = (settings.get("news") or {}).get("feeds_file", "config/news_feeds.yaml")
    feeds_path = Path(feeds_file)
    if not feeds_path.is_absolute():
        # feeds_file is written relative to the repo root; fall back to the config dir.
        candidate = base.parent / feeds_path
        feeds_path = candidate if candidate.exists() else base / feeds_path.name
    feeds: list[dict[str, str]] = []
    if feeds_path.exists():
        for f in (yaml.safe_load(feeds_path.read_text(encoding="utf-8")) or {}).get("feeds", []):
            if f.get("url"):
                feeds.append({"name": str(f.get("name") or f["url"]), "url": str(f["url"])})

    return Config(
        settings=settings,
        categories=categories,
        lexicon=Lexicon(leans=leans, lean_labels=lean_labels, tactics=tactics,
                        attacks={k: [t.lower() for t in _str_list(v)] for k, v in (lex.get("attacks") or {}).items()}),
        feeds=feeds,
        config_dir=base,
        anchors=_str_list(topics.get("political_anchors")),
        weak_terms=_str_list(topics.get("weak_terms")),
        product_terms=_str_list(topics.get("product_terms")),
        ambiguous_terms=_str_list(topics.get("ambiguous_terms")),
        finance_terms=_str_list(topics.get("finance_terms")),
        adult_terms=_str_list(topics.get("adult_terms")),
    )
