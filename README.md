# Polibot

**A self-updating website that shows what bot-like and coordinated accounts are saying in political comment sections, by topic.**

Every few hours, on its own, and with no API keys required:

1. It reads political news feeds from outlets across the spectrum to work out what's trending.
2. It collects public posts and comments on each topic from Bluesky (its search and its public live stream of every new post), Mastodon, Nostr, Lemmy and Hacker News, plus Reddit, YouTube and X if you add keys for them, and keeps only the ones that are clearly political.
3. It scores every comment for bot-like behaviour: new accounts, inhuman posting rates, missing profiles, and above all the **same message posted by many different accounts**.
4. It finds **copied messages** (the same text from several accounts, even spread over days) and the **phrases** that accounts with bot-like signals use far more than everyone else, and tags each comment's **lean** (left, right, other) and **persuasion tactic** (discouraging voting, identity claims, dehumanizing language, conspiracy framing…), with a short note on the motive behind each tactic.
5. Optionally, Claude writes a short, neutral summary of the narratives on each busy topic and their apparent goals.
6. It publishes the results as a static website: a grid of topics, and a dashboard per topic with phrases, copied messages, charts and the flagged comments themselves.

Nothing needs to be run by hand once it's set up. It runs entirely on GitHub Actions and GitHub Pages.

---

## Set it up (about 10 minutes)

### 1. Turn on the website

**Settings → Pages → Build and deployment → Source: GitHub Actions.**

> GitHub Pages on a **private** repository needs a paid GitHub plan (Pro, Team or Enterprise). On the free plan, make the repository public first (Settings → General → Danger Zone → Change visibility). Either way, the published site is public.

### 2. Optional: add a Bluesky app password (free)

Not needed: Bluesky's public live stream works without it. Logging in makes Bluesky's *search* return twice as much and protects against Bluesky refusing anonymous searches from cloud servers.

1. In Bluesky: **Settings → Privacy and security → App passwords → Add app password**. Use any account (a new one is fine).
2. In GitHub: **Settings → Secrets and variables → Actions → New repository secret**, add:
   - `BSKY_HANDLE`, e.g. `yourname.bsky.social`
   - `BSKY_APP_PASSWORD`, the app password (not your real password)

### 3. Optional extra sources

| Secret | What it adds | Cost / access |
|---|---|---|
| `YOUTUBE_API_KEY` | Comments on recent YouTube videos about each topic | Free. Google Cloud console → enable *YouTube Data API v3* → create an API key. Default settings use about 3,500 of the 10,000 free daily units. |
| `ANTHROPIC_API_KEY` | AI summaries of the narratives on each topic, and better lean labels | Pay per use. Defaults: each busy topic is summarised at most once a day (13 topics), roughly $0.10–$0.20 each, so about $1–3 a day. Set `llm.model` in `config/settings.yaml` to `claude-haiku-5-5` to cut that by about 40×, or `llm.enabled: false` to turn it off. |
| `X_BEARER_TOKEN` | Posts from X (Twitter) | Paid: X bills per post read. Capped at 300 posts per run by default (`sources.x.max_posts_per_run`). |
| `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` (and optionally `REDDIT_USER_AGENT`) | Newest comments in the political subreddits listed per topic | Needs an **approved** Reddit API app. Reddit now requires approval for API access and reportedly stopped accepting new requests in late 2026, so this is mainly useful if you already have access. |

Bluesky's live stream, Mastodon, Nostr, Lemmy and Hacker News need nothing.

| Network | What is read |
|---|---|
| Bluesky | Searches for each topic, and slices of the live stream of every new post |
| Mastodon | Topic hashtags, samples of public timelines, and the replies under trending political posts |
| Nostr | Topic hashtags and samples of all notes on several public relays |
| Lemmy | The newest comments across the whole network of forums |
| Hacker News | Every new comment |

Facebook, Instagram, Threads, TikTok and Truth Social have no open, permitted way to read public comments, so they aren't covered.

### What to expect

With no keys at all, each run scans tens of thousands of posts and comments, mostly from Bluesky, keeps the few thousand that are clearly political, and flags from a few to a few dozen. Most accounts that score as bots on these networks are harmless news relays, which are set aside. What gets flagged is mostly reply-spam (one account pasting the same message into many threads) and brand-new accounts posting far more than a person plausibly would. Phrases need a few days of data before many stand out.

For more volume: a **YouTube API key** (free) adds comment sections where a lot of political bot activity happens, a **Bluesky app password** (free) doubles what Bluesky search returns, and X adds the most but costs money.

The flagging bar is `scoring.flag_threshold` (default 50). Each run's log records how many posts fell in each 10-point score band and which signals fired, so you can see what lowering it would add before you change it.

### 4. Run it once

**Actions → Update dashboard → Run workflow.** It takes a few minutes. After that it runs by itself. It aims for every 3 hours. GitHub starts scheduled runs late and drops many of them, so it is asked twice an hour (a run that comes too soon stops within seconds; you'll see plenty of those in the Actions list), and each update collects everything since the previous one, up to 12 hours back. The site address appears under **Settings → Pages**.

To test every connection without saving anything, run **Actions → Check sources** (tick **full** to also list the 40 highest-scoring posts with the reasons, which is the quickest way to see what a threshold change would do). To wipe the collected history and start over (for example after changing the scoring), run **Update dashboard** with **Start fresh** ticked.

---

## What's on the site

- **Topics:** the phrases being pushed now, the top copied messages (most bot-like accounts first), and a card per topic with flagged-comment counts, a 14-day trend and the lean split.
- **Topic dashboard:**
  - AI summary of the narratives and their apparent goals (if enabled)
  - **Phrases being pushed:** what accounts with bot-like signals say much more than everyone else, with a 14-day trend. Click one to see the flagged comments that use it.
  - **Copied messages:** the same text from several accounts, how many of them look bot-like, and links to examples
  - Daily chart of flagged comments by lean, and the persuasion tactics in use, each with its motive
  - **In the news:** the headlines and trending terms that steered the searches
  - **Flagged comments:** each with its score, every reason it was flagged, its lean and tactics, and a link to the original. Filter by lean, platform, score or text.
- **Phrases:** the top phrases across every topic.
- **How it works:** the full method, scoring table, limits and privacy rules.

Light and dark mode, works on phones, and the page picks up new data on its own while open.

---

## How it decides what's "bot-like"

Each comment gets points; at **50** it is flagged, at **70** it is called *highly bot-like*. No single signal is enough on its own.

| Signal | Points |
|---|---|
| Account under 30 days old (under 90) | 20 (10) |
| Averages more than 144 posts a day (more than 72) | 30 (20) |
| Follows 500+ accounts, with under 5% as many followers | 10 |
| No profile picture / empty description | 10 / 5 |
| Username looks auto-generated | 10 |
| Account says it is automated | 40 |
| Same message from 3+ accounts on one platform (10+) | 35 (40) |
| Same account repeats near-identical text 3+ times | 20 |
| 8+ posts from one account within 6 hours in the sample | 15 |
| 5+ hashtags | 5 |
| Matches a known persuasion tactic (up to 2) | 5 each |
| Negative comment karma (Reddit) | 5 |
| 5,000+ followers and at least 180 days old | −15 |

**Copied messages** are matched across runs for three days. A post that repeats the headline of the page it links to doesn't count, because share buttons fill in the same words for everyone, and neither does one person posting to several networks. Real people copy messages too (petitions, call-your-senator drives), so the site shows how many of the accounts look bot-like.

**Only clearly political posts are kept.** Search results and the live stream are full of off-topic posts ("basketball court", "Gingerbread House", "Vice President of Sales"). A post needs a specific topic keyword, or an everyday one (listed under `weak_terms` in `config/topics.yaml`) backed by a second keyword, a political word like "Congress" or "Democrats", or political framing or a persuasion tactic. Posts that aren't in English are dropped, since the word lists are English.

**News relays are set aside.** Most accounts that score as bots are headline bots, RSS mirrors and bill trackers. Accounts that say they're automated (and accounts posting the same message as one), or that mostly post links, are shown only when they push a message: a persuasion tactic, or two different loaded terms. Headline shares are treated the same way whoever posts them, unless one account pushes the same link 5 or more times. Set-aside posts are counted, not shown. Turn this off with `scoring.set_aside_neutral_news: false`.

When a word list or scoring rule changes, the next run re-checks everything already on the site against the new rules.

**Lean** comes from public word lists (`config/lexicon.yaml`) and describes the *framing* of a message, not its author. A comment needs more matches for one side than the other to get a lean. "Other" covers disengagement messaging ("both parties are the same, don't vote") and phrasing typical of foreign state media.

**Phrases** compare accounts with bot-like signals (30+ points, news relays excluded) against all other posts on the same topic over the same days, with a smoothed log-odds ratio. A phrase must be used by at least 3 different accounts, at least 1.5 times as often as by others, by a margin unlikely to be chance (z ≥ 2). Phrases made only of names ("White House", or a name in the news) are left out, because they say what a post is about, not what it pushes. The 30-point bar is lower than the flagging bar on purpose: it compares groups and accuses nobody. Some listed phrases will still be coincidences.

### Limits

- A flag means *behaves like a bot*, not *is a bot*. Real people get flagged; careful bots get missed.
- It's a sample of what is posted on these networks, not everything.
- Word lists and patterns are English and U.S.-focused.

### Privacy

- The site doesn't show usernames: accounts appear as a short code, and @mentions inside comments are masked.
- Every shown comment links to the original so it can be checked, and that link leads to the account. On Mastodon the address itself contains the username.
- For posts that aren't shown, only phrase counts and one-way codes are stored on the `data` branch: no text, author or address.
- Shown comments are removed after 14 days (`run.retention_days`). The `data` branch is replaced on every run, but GitHub can keep replaced commits for some time.
- On a public repository the Actions logs are public too. **Check sources** prints excerpts of posts to its log.

---

## Changing what it tracks

All of it is in plain files under [`config/`](config/), read fresh on every run:

| File | What it controls |
|---|---|
| `topics.yaml` | The topic categories: names, keywords, search terms, Mastodon and Nostr hashtags, subreddits |
| `lexicon.yaml` | Left / right / other word lists, and the persuasion-tactic patterns with their motives |
| `news_feeds.yaml` | The news feeds used to detect trending stories |
| `settings.yaml` | Scoring weights and thresholds, how much to collect from each platform, retention, AI summary limits |

The schedule is the `cron` line in `.github/workflows/update.yml`.

---

## Running it on your own computer

```bash
python -m venv .venv
```

```bash
source .venv/bin/activate
```

```bash
pip install -r requirements.txt -r requirements-dev.txt
```

Preview the site with synthetic data (clearly marked as demo data on every page):

```bash
python -m polibot demo --out site/data
```

```bash
python -m http.server -d site 8000
```

Then open http://localhost:8000. Other commands:

```bash
python -m polibot check-sources
```

```bash
python -m polibot run --state .state --out site/data
```

```bash
python -m pytest -q
```

---

## How it's built

```
polibot/
  topics.py        news feeds → trending terms per topic
  sources/         Bluesky (search and live stream), Mastodon, Nostr, Lemmy, Hacker News, Reddit, YouTube, X collectors
  relevance.py     keeps only clearly political posts and picks their topics
  scoring.py       bot-likeness signals, copied messages, news relays
  dedupe.py        near-duplicate (copy-paste) detection with MinHash
  lean.py          lean + tactic tagging
  phrases.py       over-used phrase ranking
  llm.py           optional Claude narrative summaries (structured JSON output)
  store.py         state between runs (gzipped JSON on the `data` branch)
  report.py        JSON files for the website
  pipeline.py      runs the steps in order
site/              the website (plain HTML/CSS/JS, no build step)
config/            everything you might want to change
```

Each run restores its state from the `data` branch, runs the pipeline, saves the new state back as a single replacement commit (so the repository doesn't grow), and publishes the site to GitHub Pages. If one platform fails, the others carry on and the site's *Data sources* panel says what went wrong. If three updates in a row collect nothing, a separate check fails so GitHub emails you; the site keeps its last data.
