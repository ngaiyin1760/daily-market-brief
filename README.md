# Daily Market Brief

A self-contained static dashboard that gives you a daily snapshot of markets and
news for an Investment AI Solution Analyst. The daily edition is organised as
an **80/20 brief**: 12 role-relevant AI stories (5 role desks x 2, plus one
featured Research & blogs post and one Repo Radar pick) and 3 Macro & markets
stories (20%).

The default page is a 3-minute quick read: a lead story, one question to test
(input / check / what failure looks like), up to three "Also worth reading"
cards, a compact market strip (S&P 500, Nasdaq, Hang Seng, US 10Y with
last-close dates and sparklines), "Also moving" metrics, an upcoming
calendar line and the three macro cards. A Quick read / Full edition toggle
reveals every story grouped by desk (AI in Asset Management, AI Investments &
Earnings, AI Research & Evaluation, Models & Developer Tools, Chips & AI
Infrastructure, Repo Radar, plus Macro & markets). A persistent section tab bar
under the top bar links every page to Brief, Markets, Research & blogs,
Repo Radar, Calendar, Search, and Saved archive, and a Library modal links to the
same collections plus Saved and Outlook Autopilot. All pages — the latest brief,
every historical `days/*.html` edition, and all collection pages — share the same
v7 shell (`templates/partials/v7/`): top bar with date picker and reading-status
dots, Library modal with the current section highlighted, Saved drawer, Saved
archive page backed by the shared `dmb_saved` store, dark mode, and Firebase sync.
Edition context carries over within a tab on every collection page: the Brief tab,
Library's "Back to the brief you're reading" row and colophon brief links return to
the brief you were reading. On Research & blogs and Repo Radar the matching day's
section opens too, `#day-jump` / `‹` `›` / date popover step through days in place
(`?date=YYYY-MM-DD` and `#day-YYYY-MM-DD` deep links supported), and `‹` `›` on
other collections step through brief editions. Brief links deep-link into
`markets.html`, `calendar.html?date=YYYY-MM-DD`, `repo-radar.html#day-YYYY-MM-DD`
and `analytics.html#day-YYYY-MM-DD` (falling back to the collection root when a
given date has no collection history). Search accepts `?q=` and links each result
back to its source brief or collection day; keyword search runs locally without
fetching embeddings, and semantic mode falls back to keyword results with a clear
notice when the proxy/AI service is unreachable.

Daily pages are static HTML in `docs/` hosted on GitHub Pages and regenerated
by GitHub Actions. News summaries use the Google Gemini API (free tier); without
a key the generator falls back to built-in heuristics. An optional Gemini
editorial call polishes the lead paragraph and analyst question, falling back
to deterministic copy.

Run `python generate.py --check` as part of a daily run to validate outputs. To
re-render archived editions in the v7 layout offline (no network, no model calls),
run `python generate.py --rebuild-from 2026-08-01` (or any start date); it rebuilds
`docs/days/` for dates >= the given date from archived day JSON + histories and
refreshes `docs/index.html` and all collection pages. To re-render only the seven
collection pages offline without touching day pages or histories, run
`python generate.py --rebuild-collections`.



1. **Get a free Gemini API key.** Two kinds work — `generate.py` auto-detects
   from the key format:
   - **AI Studio key** (starts with `AIza`) from <https://aistudio.google.com/apikey>.
   - **Google Cloud Vertex AI "express mode" key** (starts with `AQ.`) — use this
     if AI Studio isn't available in your region (e.g. Hong Kong). Create one in
     Google Cloud console (Vertex AI express mode); calls go to
     `aiplatform.googleapis.com` with the key in the `x-goog-api-key` header.
   Set `GEMINI_PROVIDER=vertex|aistudio` only if you ever need to override
   auto-detection.
2. **Create a public GitHub repo** named `daily-market-brief` and push this code.
3. **Add the secret**: repo Settings → Secrets and variables → Actions →
   New repository secret → name `GEMINI_API_KEY`, paste the key.
   (Optional — the workflow still succeeds without it, using heuristic summaries.)
4. **Enable Pages**: Settings → Pages → Build and deployment → Deploy from a
   branch → branch `main`, folder `/docs`.
5. **Run it once manually**: Actions → Daily Market Brief → Run workflow.
   After that it runs automatically every day at 7:00 AM HKT (23:00 UTC).

The site will be public at `https://<your-username>.github.io/daily-market-brief/`.

## Local run

```bash
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash
# source .venv/bin/activate     # macOS/Linux
pip install -r requirements.txt
python generate.py
```

Then open `docs/index.html` in a browser. Set `GEMINI_API_KEY` in the
environment first if you want AI summaries locally; `GEMINI_MODEL` overrides
the model (default `gemini-3.1-flash-lite`).

## How it works

- `generate.py` fetches Google News RSS per v7 desk/macro category
  (2 role stories per desk, 3 macro; one featured blog post + one featured
  repo round out the 12 role items; Gemini or heuristic fallback per category on any failure; same-day cross-category dedup keyed on
  the normalized title and the Google News article token so each story appears
  at most once — repeats from the previous 3 days are only demoted to a last
  resort; a hard 24-hour age cutoff so nothing stale is ever
  shown). Sources are ranked by tier — Tier 1 → 2 → 3 → unranked — and tier
  outranks timeliness (see `NEWS_SOURCES.md`), pulls
  up to 10 years of daily closes per ticker via yfinance (US 2Y yield from
  FRED), and renders `templates/brief_v7.html.j2` into `docs/`.
  It also scans the blogs in `analytics_sources.md` (feed auto-discovery +
  article-text extraction; captures only posts published in the last 24 hours
  and summarizes them with AI, 3–5 bullets per post, grouped by blog), and
  picks 5 trending GitHub repos per the topics in `repo_radar.md`
  (trendshift.io velocity ranking primary, GitHub Search API fallback, one
  Gemini curation call), rendering both
  `analytics.html` and `repo-radar.html`. The rendered Research & blogs page
  (`analytics.html`) carries
  two correlated filters over that day history — **Source** (blog) and
  **Importance** (1–5★), each option labelled with its count, both applied
  together — with a Reset button, a live match count, an empty state ("No
  posts match these filters."), and deep links of the form
  `analytics.html?source=<blog name>&rating=<1-5>` (either parameter
  optional). The rendered Repo Radar page groups its history by **category**
  (the keyword label recorded on each repo — AI agent, MCP, Fintech, …) and
  carries three correlated filters over it — **Category**, **Language** and
  **Stars** (star-count tier), each option labelled with its count, all
  applied together — with the same Reset button, live match count, empty
  state, and deep links of the form
  `repo-radar.html?category=<keyword>&language=<language>&stars=<tier>`
  (any parameter optional).
- Output: `docs/index.html` (latest day), `docs/days/YYYY-MM-DD.html` (one
  standalone page per day), `docs/markets.html` (all indicator charts +
  figures with 10y history and zoom buttons, driven by
  `docs/data/indicators.json`), `docs/archive.html` (saved stories),
  `docs/manifest.json` (date list used by the edition date picker / Editions
  popover on every page, so pages automatically see new days), and `docs/data/YYYY-MM-DD.json` (raw
  structured data for debugging — including a `run_health` block that records
  how the run degraded on a thin day: short/empty categories, repeats refused,
  Bing-fallback categories, extraction and publisher-link coverage; indicator
  closes live only in `data/indicators.json`).
- Indicator fetch failures (e.g. yfinance rate-limiting) are non-fatal and
  render as `n/a`.
- **Central Bank Watch**: pulls the public TradingView economic calendar (no
  API key; browser-like headers required) around today, whitelists the rate
  decisions of the 8 major central banks (China's 1Y + 5Y Loan Prime Rate rows
  are merged into one entry), and keeps a cumulative
  `docs/data/cb_watch.json` so outcomes are recorded and the AI tone line is
  generated once per decision — reruns stay idempotent. Tone lines are only
  written when the day's own news headlines mention the bank (grounded, never
  invented). A calendar failure keeps the last committed store; the page just
  runs short (non-fatal).
- **Economic Calendar**: the same public TradingView calendar feed, filtered to
  medium- and high-importance rows and stored as `docs/data/econ/YYYY-MM.json`
  (indexed by `docs/data/econ_index.json`) across a ±12-month window — note
  the feed only publishes ahead about a month, so far-future months fill in as
  their schedules appear. Each run
  refreshes the current month ±1 and seeds any missing month (capped per run);
  a month file is rewritten only when its events change. Non-fatal: on failure
  the existing files stay and the page renders from disk.

## Cross-device sync (optional)

Saved news (`dmb_saved`) and per-day read status (`dmb_read`) live in browser
localStorage by default — per device. The site also includes an optional
Firebase sync: click **Sign in to sync** in the Saved section header (Google
sign-in) and both maps sync via Firestore between phone and laptop, with
realtime updates. Everything is client-side; if the Firebase CDN is blocked
or you're signed out, the page works exactly as before with localStorage only.
Sign-out keeps local data.

To enable it for your own deployment, create a Firebase project with
Firestore (production mode) and the Google sign-in provider, add your Pages
domain as an authorized domain, replace the config in
`templates/dashboard.html.j2` (`FIREBASE_CONFIG`), and set these Firestore
security rules (Firebase console → Build → Firestore Database → Rules) so
each user can only access their own document:

```
rules_version = '2';
service cloud.firestore {
  match /databases/{database}/documents {
    match /users/{userId} {
      allow read, write: if request.auth != null && request.auth.uid == userId;
    }
  }
}
```

Note: the generated site and everything it displays is public once Pages is
enabled. Don't put private data in the repo.
