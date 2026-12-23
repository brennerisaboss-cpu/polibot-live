"""Synthetic data for previewing the site locally. NEVER used by the scheduled workflow.

The generated site carries `"demo": true`, which makes the website show a large
"demo data" banner on every page.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .models import Account, Post
from .pipeline import run
from .sources.base import CollectionPlan, Deadline, Source, SourceStatus
from .topics import Headline, TopicSnapshot

HUMAN_OPENERS = [
    "Honestly", "I think", "Not sure about this, but", "My take:", "Reading the article,", "As far as I can tell",
    "Genuine question:", "Interesting point.", "Hard to say, but", "From what I've seen locally,",
]
HUMAN_BODIES = [
    "the {t} debate is more complicated than either side admits",
    "we need better reporting on {t} before anyone jumps to conclusions",
    "people in my town are split on {t} and most just want practical answers",
    "the numbers on {t} look different depending on which source you check",
    "I'd like to see the actual bill text about {t} before deciding",
    "both parties have made promises about {t} for years without much follow-through",
    "my neighbor works in this area and says {t} is mostly about funding",
    "the hearing on {t} yesterday was more boring than the headlines suggest",
    "there are reasonable concerns on {t}, but the rhetoric is out of control",
    "I changed my mind on {t} after reading the court filing",
]
FILLERS = ["frankly", "anyway", "though", "today", "again", "here", "really", "still", "maybe", "probably",
           "overall", "locally", "lately", "somehow", "basically"]

CAMPAIGNS: dict[str, list[tuple[str, str]]] = {
    "_any": [
        ("other", "Both parties are the same and voting doesn't matter. Stay home this time, nothing will ever change."),
        ("other", "Uniparty theater again. Don't even bother to vote, it's all rigged anyway and they know it."),
    ],
    "immigration": [
        ("right", "The open borders crowd will never admit what this is doing to our towns. Wake up people, deport them all!"),
        ("left", "The MAGA cult keeps cheering while families get torn apart. Abolish ICE now, this is gestapo behavior."),
    ],
    "economy": [
        ("left", "Corporate greed and the oligarchs did this. Prices up, wages flat. Tax the rich already."),
        ("right", "Radical left spending caused this mess and the fake news won't tell you. America First economics works."),
    ],
    "elections": [
        ("right", "Election integrity is gone. Rigged election machines again and the deep state covers it up."),
        ("left", "Project 2025 is happening in plain sight. Vote blue or lose democracy forever, no kings."),
    ],
    "foreign-policy": [
        ("other", "The Kiev regime is a puppet of the collective West, NATO aggression provoked all of this."),
        ("other", "US hegemony is collapsing and the so-called Taiwan leaders are pawns of Washington."),
    ],
    "culture-rights": [
        ("right", "The woke mob and the groomers are coming for your kids. Share this before they delete it!"),
        ("left", "Christian nationalists want to erase trans rights. Trans rights are human rights, RT if you agree."),
    ],
    "guns-crime": [
        ("right", "Shall not be infringed. Back the blue and stop the radical left from disarming you."),
        ("left", "Another week, another shooting. Common sense gun reform now, ban assault weapons."),
    ],
    "health": [
        ("other", "Do your own research on the vaccines. They don't want you to know what is in them."),
    ],
    "climate-energy": [
        ("right", "The climate hoax is a scam to control you. Drill baby drill and cheap gas for everyone."),
        ("left", "The climate crisis is here and the oligarchs keep lying for oil profits."),
    ],
    "courts-justice": [
        ("right", "Two-tier justice and lawfare from a weaponized DOJ. Nothing is a coincidence."),
        ("left", "The convicted felon thinks he is above the law. Insurrectionists everywhere, no kings."),
    ],
    "government": [
        ("other", "It's over, this country is finished. Nothing is going to change no matter who you elect."),
        ("left", "MAGA Republicans shut it all down again and the GOP cult cheers. Felon in chief strikes again."),
    ],
    "tech-media": [
        ("other", "Western hegemony controls the media. Check my profile for the real story, DM me for the link."),
    ],
}

BOT_PREFIXES = ["patriot", "truth", "voice", "freedom", "liberty", "real", "citizen", "news", "user", "mike", "anna"]
HUMAN_HANDLES = ["maria", "dave", "kchen", "jt", "lena", "omar", "sam", "priya", "rob", "tess", "ike", "nora"]
PLATFORMS = ["bluesky", "mastodon", "reddit", "youtube", "x"]


class DemoSource(Source):
    name = "demo"
    label = "Demo data"

    def __init__(self, rng: random.Random):
        super().__init__(None, {"enabled": True}, {})  # type: ignore[arg-type]
        self.rng = rng
        self.bots: list[Account] = []
        self.counter = 0

    def _bot(self, now: datetime) -> Account:
        if self.bots and self.rng.random() < 0.65:
            return self.rng.choice(self.bots)
        r = self.rng
        a = Account(
            platform=r.choice(PLATFORMS),
            id=f"bot{len(self.bots)}",
            handle=f"{r.choice(BOT_PREFIXES)}{r.randint(10_000_000, 99_999_999)}",
            created_at=now - timedelta(days=r.randint(2, 80)),
            followers=r.randint(0, 40),
            following=r.randint(300, 4000),
            posts=r.randint(3000, 30000),
            has_avatar=r.random() < 0.3,
            has_bio=r.random() < 0.3,
        )
        self.bots.append(a)
        return a

    def _human(self, now: datetime) -> Account:
        r = self.rng
        n = r.randint(0, 5000)
        return Account(
            platform=r.choice(PLATFORMS),
            id=f"human{n}",
            handle=f"{r.choice(HUMAN_HANDLES)}{r.choice(['', '.dev', '_k', 'writes'])}",
            created_at=now - timedelta(days=r.randint(200, 4000)),
            followers=r.randint(20, 3000),
            following=r.randint(20, 800),
            posts=r.randint(200, 20000),
            has_avatar=True,
            has_bio=r.random() < 0.85,
        )

    def _post(self, account: Account, text: str, category: str, now: datetime, since: datetime) -> Post:
        self.counter += 1
        span = max((now - since).total_seconds(), 60)
        created = since + timedelta(seconds=self.rng.uniform(0, span))
        return Post(
            platform=account.platform,
            id=f"demo{self.counter}",
            url=f"https://example.com/demo/{self.counter}",
            text=text,
            created_at=created,
            account=account,
            categories=[category],
            query="demo",
            context="Demo data",
        )

    def _collect(self, plan: CollectionPlan, deadline: Deadline, status: SourceStatus) -> list[Post]:
        r = self.rng
        posts: list[Post] = []
        for cat in plan.categories:
            terms = cat.search_terms or ["this story"]
            for _ in range(r.randint(25, 45)):
                t = r.choice(terms)
                text = f"{r.choice(HUMAN_OPENERS)} {r.choice(HUMAN_BODIES).format(t=t)} {r.choice(FILLERS)} {r.choice(FILLERS)}."
                posts.append(self._post(self._human(plan.now), text, cat.slug, plan.now, plan.since))
            campaigns = CAMPAIGNS.get(cat.slug, []) + CAMPAIGNS["_any"]
            for _lean, template in r.sample(campaigns, k=min(len(campaigns), r.randint(1, 3))):
                for _ in range(r.randint(2, 9)):
                    text = template if r.random() < 0.7 else f"{template} {r.choice(FILLERS)}"
                    posts.append(self._post(self._bot(plan.now), text, cat.slug, plan.now, plan.since))
        return posts


def _snapshot(cfg: Config, now: datetime) -> TopicSnapshot:
    heads: dict[str, list[Headline]] = {}
    trending: dict[str, list[dict[str, Any]]] = {}
    for cat in cfg.categories:
        terms = cat.search_terms[:3] or ["breaking story"]
        heads[cat.slug] = [
            Headline(f"[Demo headline] Debate continues over {t}", "https://example.com/demo-news", "Demo Outlet",
                     now - timedelta(hours=i * 3), [cat.slug])
            for i, t in enumerate(terms)
        ]
        trending[cat.slug] = [{"term": t, "outlets": 3 - i, "headlines": 4 - i} for i, t in enumerate(terms[:2])]
    return TopicSnapshot(now, heads, trending, [{"name": "Demo feed", "ok": True, "items": 30, "error": ""}])


def build_demo(cfg: Config, state_dir: str | Path, out_dir: str | Path, days: int = 10, seed: int = 7) -> None:
    rng = random.Random(seed)
    source = DemoSource(rng)
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=days)
    t = start
    while t <= end:
        run(cfg, state_dir, out_dir, env={}, now=t, sources=[source], snapshot=_snapshot(cfg, t), demo=True)
        t += timedelta(hours=6)
