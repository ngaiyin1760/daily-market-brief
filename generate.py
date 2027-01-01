#!/usr/bin/env python3
"""Daily Market Brief generator.

Fetches news from Google News RSS feeds, summarizes/rates the top stories
(Google Gemini API when GEMINI_API_KEY is set, heuristic fallback otherwise),
fetches market indicators via yfinance (+ FRED for the US 2Y yield), and
renders static HTML pages into docs/ from a Jinja2 template.

Designed to be run daily by GitHub Actions (9:00 AM Hong Kong time).
Exit code is 0 on success even if individual sources fail; non-zero only on
unrecoverable errors (e.g. template rendering / writing output fails).
"""

import argparse
import base64
import calendar
import difflib
import json
import logging
import os
import random
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html import unescape
from markupsafe import Markup, escape
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests

import brief_v7

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("market-brief")

ROOT = Path(__file__).resolve().parent
DOCS_DIR = ROOT / "docs"
DAYS_DIR = DOCS_DIR / "days"
DATA_DIR = DOCS_DIR / "data"
TEMPLATE_PATH = ROOT / "templates" / "dashboard.html.j2"

HK_TZ = ZoneInfo("Asia/Hong_Kong")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
# Cloudflare Worker proxy URL for browser-side Gemini calls (bypasses the HK
# geo-block without a VPN). Set WORKER_URL in the workflow env; empty = the
# Search page has no semantic mode.
WORKER_URL = os.environ.get("WORKER_URL", "").strip()
# Embedding model for semantic search (server-side precompute).
GEMINI_EMBED_MODEL = os.environ.get("GEMINI_EMBED_MODEL",
                                    "gemini-embedding-001").strip()
# Default: gemini-3.1-flash-lite — the current low-tier flash-lite class.
# Its free tier (~500 req/day) comfortably covers the 12 calls/run, whereas
# gemini-2.5-flash's free tier is only 20 req/day on this account (exhausted
# by a single scheduled + manual run) and gemini-2.5-flash-lite was retired
# (404 "no longer available to new users" as of 2026-08-03).
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
# "vertex" | "aistudio" | "" (auto-detect from the key format)
GEMINI_PROVIDER = os.environ.get("GEMINI_PROVIDER", "").strip().lower()

HTTP_TIMEOUT = 20

# Google News RSS throttles datacenter egress IPs in bursts: on 2026-10-04 all
# 26 requests from a westus runner returned 503 inside 9 minutes while the same
# feed answered 200 from elsewhere. One attempt cannot tell that throttle apart
# from a dead feed, and a feed that never answers silently empties a category.
RSS_FETCH_ATTEMPTS = 3
RSS_BACKOFF_BASE = 3          # seconds; doubles per attempt, plus jitter
RSS_RETRY_STATUSES = {429, 500, 502, 503, 504}

# Second news source for the all-or-nothing Google outage above. Retrying
# inside the same job reuses the same throttled runner IP (on 2026-10-07 all
# 39 requests across 3 attempts and 37 minutes still returned 503), so the only
# way to publish is a different upstream. Bing News RSS is free and keyless,
# but its query language differs: it has no OR operator and answers an OR query
# with its generic trending set (football scores, restaurant openings) rather
# than the category's beat, and a multi-term query is only honoured when asked
# to sort by date. So each query is rewritten as a leading-clauses implicit AND
# and sent with qft=sortbydate — more clauses narrow the match set to nothing
# inside 24h, which is exactly what the downstream cutoff discards.
FALLBACK_NEWS_URL = "https://www.bing.com/news/search"
FALLBACK_QUERY_CLAUSES = 2


def gemini_provider():
    """Which Gemini endpoint to use. Vertex AI express-mode keys start with
    "AQ."; classic AI Studio keys start with "AIza". GEMINI_PROVIDER env var
    overrides auto-detection."""
    if GEMINI_PROVIDER in ("vertex", "aistudio"):
        return GEMINI_PROVIDER
    if GEMINI_API_KEY.startswith("AQ."):
        return "vertex"
    return "aistudio"


def gemini_generate(payload):
    """POST a generateContent request to the appropriate Gemini endpoint.
    Always sends contents with an explicit role (Vertex rejects role-less
    requests; AI Studio accepts them). On HTTP 429 (rate limit) or transient
    server errors (5xx) / connection blips, waits and retries up to 2 times —
    a transient per-minute spike shouldn't cost the AI summaries. Raises on
    any final failure, including the quota detail from Google's error body so
    the logs show WHICH cap was hit."""
    provider = gemini_provider()
    if provider == "vertex":
        url = ("https://aiplatform.googleapis.com/v1/publishers/google/models/"
               f"{GEMINI_MODEL}:generateContent")
        headers = {"x-goog-api-key": GEMINI_API_KEY}
    else:
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}")
        headers = {}
    for attempt in range(3):
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=60)
        except requests.exceptions.RequestException as exc:
            if attempt < 2:
                wait = 5 * (attempt + 1)
                log.warning("Gemini request error (%s); retry %d/2 in %ds",
                            exc.__class__.__name__, attempt + 1, wait)
                time.sleep(wait)
                continue
            raise
        if resp.status_code == 429:
            if attempt < 2:
                wait = 65 * (attempt + 1)
                log.warning("Gemini rate-limited (429); retry %d/2 in %ds",
                            attempt + 1, wait)
                time.sleep(wait)
                continue
            raise requests.HTTPError(
                f"429 Too Many Requests: {resp.text[:500]}", response=resp)
        # Transient 5xx (503/502/500) from Gemini is common under load — retry
        # before falling back, so one bad call doesn't degrade the whole batch.
        if resp.status_code >= 500:
            if attempt < 2:
                wait = 5 * (attempt + 1)
                log.warning("Gemini server error (%s); retry %d/2 in %ds",
                            resp.status_code, attempt + 1, wait)
                time.sleep(wait)
                continue
            resp.raise_for_status()
        resp.raise_for_status()
        return resp.json()


def gemini_json(prompt, temperature=0.2):
    """One Gemini call that must return a JSON object; returns the parsed
    dict. Strips markdown fences (```json ... ```) the model sometimes wraps
    JSON in. Raises on any failure (callers decide whether to fall back)."""
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"response_mime_type": "application/json",
                             "temperature": temperature},
    }
    data = gemini_generate(payload)
    text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    # Prefer the raw text when it's already a bare JSON object (Gemini's JSON
    # mode sometimes returns it without prose or fences).
    parsed = None
    try:
        parsed = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                parsed = json.loads(m.group(0))
            except Exception:
                parsed = None
    if not isinstance(parsed, dict):
        raise ValueError(f"Gemini response is not a JSON object: {text[:200]}")
    return parsed

EDITORIAL_PROMPT = """You are the editor of a daily Investment AI brief for an \
Investment AI Solution Analyst at a large asset manager. The reader wants one \
page a day: mostly role-relevant AI intelligence, with a smaller macro slice.
Write concise, specific, non-promotional copy grounded ONLY in the text below.
Lead story:
{lead}
Also worth reading:
{also}
Return STRICT JSON with keys:
"lead_body": a 2-sentence paragraph (what happened / the evidence, then why it \
matters for an investment-AI team);
"question": {{"title": one short question, "input": what to gather or map, \
"check": what to verify, "fails": what failure looks like}};
"also_why": an object mapping each also item's URL to one sentence on why it \
matters.
"""


def gemini_editorial(lead, also_items, page_date):
    """Optional one-call editorial polish (lead paragraph + question + why)."""
    if not GEMINI_API_KEY:
        raise RuntimeError("no GEMINI_API_KEY")
    lead_txt = (
        f"URL: {lead.get('url')}\nTitle: {lead.get('title')}\n"
        f"Desk: {lead.get('desk_label')}\nSource: {lead.get('source')}\n"
        f"Bullets: {' | '.join(lead.get('bullets') or [])}")
    also = []
    for it in also_items or []:
        also.append(f"URL: {it.get('url')}\nTitle: {it.get('title')}\n"
                    f"Desk: {it.get('desk_label')}\n"
                    f"Source: {it.get('source')}\n"
                    f"Bullets: {' | '.join(it.get('bullets') or [])}")
    prompt = EDITORIAL_PROMPT.format(lead=lead_txt, also="\n\n".join(also))
    data = gemini_json(prompt, temperature=0.3)
    out = {}
    if isinstance(data.get("lead_body"), str) and data["lead_body"].strip():
        out["lead_body"] = data["lead_body"].strip()
    q = data.get("question")
    if isinstance(q, dict):
        qq = {k: str(q.get(k) or "").strip()
              for k in ("title", "input", "check", "fails")}
        if all(qq.values()):
            out["question"] = qq
    aw = data.get("also_why")
    if isinstance(aw, dict):
        out["also_why"] = {str(k): str(v).strip()
                           for k, v in aw.items() if str(v).strip()}
    return out


# ---------------------------------------------------------------------------
# News categories
# ---------------------------------------------------------------------------

CATEGORIES = [
    {"id": "ai-launches", "label": "AI Launches, Tools & Research",
     "kind": "role",
     "query": '(OpenAI OR Anthropic OR DeepMind OR Gemini OR Claude OR '
              'ChatGPT OR DeepSeek OR "Meta AI" OR Mistral OR xAI) '
              '(launches OR releases OR unveils OR introduces OR announces '
              'OR "new model" OR "new tool" OR "open source" OR paper OR '
              'breakthrough)',
     "extra_feeds": [
         ("OpenAI", "https://openai.com/news/rss.xml"),
         ("Google AI Blog", "https://blog.google/technology/ai/rss/"),
         ("Google DeepMind", "https://deepmind.google/blog/rss.xml"),
         ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
     ],
     "prefer_tech": True,
     "top_n": 3},
    {"id": "ai-asset-mgmt", "label": "AI in Asset Management", "kind": "role",
     "query": '"AI asset management" OR "AI investment research" OR '
              '"AI wealth management" OR "AI analyst" OR '
              '"AI governance" OR AlphaSense OR Hebbia OR Rogo',
     "top_n": 2},
    {"id": "ai-investments", "label": "AI Investments & Earnings",
     "kind": "role",
     "query": '"AI capex" OR "AI infrastructure" credit OR '
              '"AI earnings" OR "AI bubble" OR "AI financing" OR '
              '"AI revenue" OR "data center" credit',
     "top_n": 2},
    {"id": "ai-research", "label": "AI Research & Evaluation",
     "kind": "role",
     "query": '"AI benchmark" OR "LLM evaluation" OR "AI evaluation" OR '
              '"AI research paper" OR "AI hallucination" OR '
              '"AI agents" study OR "financial benchmark" AI when:2d',
     "top_n": 2},
    {"id": "models-tools", "label": "Models & Developer Tools",
     "kind": "role",
     "query": 'OpenAI OR Anthropic OR Claude OR Gemini OR "AI agent" OR '
              'MCP OR "AI developer tools" OR "LLM pricing"',
     "top_n": 2},
    {"id": "chips-infra", "label": "Chips & AI Infrastructure",
     "kind": "role",
     "query": '"AI chips" OR semiconductors OR Nvidia OR '
              '"chip packaging" OR "data center" OR "AI power" OR '
              'hyperscale',
     "top_n": 2},
    # Macro is the 20% slice of the edition (3 stories), separate from the
    # 12 role items (5 desks x 2 + 1 blog + 1 repo).
    {"id": "macro", "label": "Macro & markets", "kind": "macro",
     "query": '"global economy" OR "central bank" OR inflation OR '
              '"stock market" OR "bond yields" OR "China economy" OR '
              '"Hong Kong economy"',
     "top_n": 3},
]

DEFAULT_TOP_N = 2

# Google News RSS sorts by RELEVANCE, not recency, so an unfiltered query
# returns evergreen analysis — KPMG economic monitors, Foreign Affairs
# essays, months-old columns — that the 24h cutoff then drops, leaving the
# desk with nothing to show. Every query therefore carries a `when:` recency
# operator (a category can override it in its own query string); the operator
# applies to the whole query even when appended after the last OR clause.
DEFAULT_QUERY_WINDOW = "1d"


# British -> American spellings canonicalized by normalize_title so the same
# wire story filed from two bureaus still dedups. Deliberately short: every
# entry must be an unambiguous spelling of ONE word, or genuinely different
# headlines could collide — a false merge silently drops a real story.
_TITLE_VARIANTS = {
    "centre": "center", "colour": "color", "labour": "labor",
    "defence": "defense", "programme": "program",
    "organisation": "organization", "metre": "meter", "licence": "license",
}


def normalize_title(title):
    """Normalize a headline into its dedup key (also used for the NEW tag).

    Lowercase; strip the trailing " - <Source>" suffix Google News appends,
    in any separator form (" - ", " – ", " — ", " | "); fold "&" to "and";
    drop apostrophes outright ("Intel's" -> "intels", matching what the
    summarizer echoes back); remove the remaining punctuation; and map the
    short, unambiguous British->American list above so "Defence" and
    "Defense" copies of one story compare equal. Conservative by design —
    this is a same-story key, so a false merge costs a real story.
    """
    t = title.lower()
    t = re.sub(r"\s+[-–—|]\s+[^-–—|]{1,80}$", "", t)  # trailing " - Source"
    t = t.replace("&", " and ")
    t = t.replace("'", "").replace("’", "")
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return " ".join(_TITLE_VARIANTS.get(w, w) for w in t.split())


def article_link_key(link):
    """Story-identity key from a candidate's link: the Google News article
    token (the /articles/<token> fragment), which is stable for one story
    across every category feed it appears in — stronger identity than the
    title. Falls back to the whole URL when there is no token (Bing fallback
    or publisher links). Empty string for an empty link.

    The token is only read off a Google News link. A PUBLISHER url can
    itself contain "/articles/<date>/" (Bloomberg, Yahoo, BBC), and reading
    a date as a token would collapse every story that publisher filed that
    day to one key — silently hiding real stories as "already published"."""
    link = (link or "").strip()
    if not link:
        return ""
    if urllib.parse.urlparse(link).netloc.endswith("news.google.com"):
        m = re.search(r"/articles/([^/?#]+)", link)
        if m:
            return m.group(1)
    return link


# Similarity floor for treating two normalized titles as the same story.
# Strict on purpose: a false positive silently drops a real, distinct story,
# while a false negative only lets a differently-worded repeat through.
NEAR_DUP_RATIO = 0.92


def _near_duplicate(key, keys):
    """The first key in `keys` that is a conservative near-duplicate of
    `key` (wording/spelling variants of one story), else None. Cheap
    prefilters run before SequenceMatcher.ratio(): a length gate, then the
    real_quick_ratio()/quick_ratio() upper bounds, so scanning the ~100
    claimed keys per candidate stays fast."""
    for other in keys:
        if abs(len(key) - len(other)) > 0.25 * max(len(key), len(other), 1):
            continue
        matcher = difflib.SequenceMatcher(None, key, other)
        if matcher.real_quick_ratio() < NEAR_DUP_RATIO:
            continue
        if matcher.quick_ratio() < NEAR_DUP_RATIO:
            continue
        if matcher.ratio() >= NEAR_DUP_RATIO:
            return other
    return None


def is_claimed(item, claimed_keys, claimed_links=frozenset()):
    """True when `item` is the same story as something already claimed:
    its Google News article token is in `claimed_links`, its normalized
    title is exactly in `claimed_keys`, or its title is a conservative
    near-duplicate of a claimed key (see NEAR_DUP_RATIO — erring strict,
    since a false positive silently drops a real story)."""
    token = article_link_key(item.get("link", ""))
    if token and token in claimed_links:
        return True
    key = item.get("_key") or normalize_title(item.get("title", ""))
    if not key:
        return False
    if key in claimed_keys:
        return True
    return _near_duplicate(key, claimed_keys) is not None


# Hard freshness cutoff: the brief only ever shows stories published within
# the past 24 hours. If a category can't fill its slots from that window it
# runs short — stale news is never shown, by design.
MAX_NEWS_AGE_SECONDS = 24 * 3600


# Source tiers. Google News search returns everything from wire services to
# content farms, so publishers are grouped into tiers and a story's tier
# RANKS ABOVE ITS TIMELINESS: a Tier 1 story published 23h ago outranks a
# Tier 2 story published minutes ago. Within the same tier, recency decides.
# Matching is on the normalized publisher name (lowercase, alphanumerics
# only) so "Bloomberg.com" matches "bloomberg". The full ranking is
# documented in NEWS_SOURCES.md — keep the two in sync.
TIER_1_SOURCES = {
    # Global wires & top-tier financial press
    "reuters", "reuterscom",
    "bloomberg", "bloombergcom",
    "apnews", "associatedpress",
    "financialtimes", "ftcom",
    "thewallstreetjournal", "wsj", "wsjcom",
    "cnbc", "barrons", "marketwatch", "theeconomist",
    "nikkeiasia", "asianikkei", "nikkei",
}
TIER_2_SOURCES = {
    # Quality business press & general press with strong business desks
    "yahoofinance", "yahoofinanceuk", "investingcom", "fortune",
    "thebusinesstimes",
    "bbc", "bbcnews", "cnn", "abcnews", "abcnewscom", "cbsnews",
    "npr", "nprorg",
    "theguardian", "theguardiancom",
    "thenewyorktimes", "nytimes", "washingtonpost",
    "axios", "semafor", "globalnews", "globalnewsca", "financialpost",
    "theglobeandmail", "thetelegraph",
    "straitstimes", "thejapantimes", "taipeitimes",
    # Greater China / HK
    "southchinamorningpost", "scmp", "scmpcom",
    "caixinglobal", "caixin",
    "hongkongeconomictimes", "hket", "aastocks", "thestandard",
}
TIER_3_SOURCES = {
    # Sector trade press (tech / AI / semis / EV / space / data centers)
    "techcrunch", "theinformation", "venturebeat", "mittechnologyreview",
    "tomshardware", "trendforce", "digitimes",
    "insideevs", "cleantechnica", "electrek",
    "spacenews", "spacenewscom", "spaceflightnow", "nasaspaceflight",
    "nasaspaceflightcom", "spacecom", "payloadspace",
    "datacenterdynamics", "datacenterknowledge",
    # Official AI labs & tech press
    "openai", "anthropic", "googleaiblog", "bloggoogle",
    "googledeepmind", "deepmind", "huggingface",
    "theverge", "wired", "arstechnica", "siliconangle",
    "thedecoder", "zdnet", "devopscom", "helpnetsecurity",
    # Specialized analysts & state-owned national press
    "chinadaily", "chinadailyglobaledition",
    "seekingalpha", "foxbusiness", "councilonforeignrelations",
}

# tier index = rank; anything not listed is unranked (ranks last).
SOURCE_TIERS = (TIER_1_SOURCES, TIER_2_SOURCES, TIER_3_SOURCES)

# Elevated to Tier 1 inside tech/launch-focused categories (prefer_tech=True)
# so official lab announcements and premier tech press aren't buried behind
# financial commentary during full-text extraction and ranking.
LAUNCH_TIER_1_SOURCES = {
    "openai", "anthropic", "googleaiblog", "bloggoogle",
    "googledeepmind", "deepmind", "huggingface",
    "techcrunch", "theverge", "wired", "arstechnica",
    "venturebeat", "theinformation", "mittechnologyreview",
    "siliconangle", "thedecoder",
}


def normalize_source(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def source_tier(item, prefer_tech=False):
    """Tier of an item's publisher: 0 = Tier 1, 1 = Tier 2, 2 = Tier 3,
    99 = unranked (any outlet not in the tier lists). Lower is better.
    A ranking signal only — never a hard filter, so a category can still
    fill from unranked outlets when no tiered source covered the topic
    within the 24h window. When prefer_tech is True, official AI labs and
    premier tech press are elevated to Tier 1 (0)."""
    name = normalize_source(item.get("source"))
    if prefer_tech and name in LAUNCH_TIER_1_SOURCES:
        return 0
    for tier, sources in enumerate(SOURCE_TIERS):
        if name in sources:
            return tier
    return 99


def is_fresh(item, now):
    """True only when the item carries a publish timestamp within the past
    24 hours. Undated items and anything older are excluded outright — the
    brief runs a category short rather than showing stale news. Epoch
    comparisons are timezone-safe (both sides are absolute UTC)."""
    ts = item.get("_ts") or 0
    return bool(ts) and now - ts <= MAX_NEWS_AGE_SECONDS


def prepare_candidates(candidates, claimed, now, prefer_tech=False):
    """Order a category's candidates for selection.

    HARD freshness cutoff: items older than 24 hours, or with no parseable
    publish time, are dropped outright — a category runs short rather than
    showing stale news. Within the 24h window:
    - Within-category dedup: merge exact AND near-duplicate normalized-title
      repeats (Google News clusters the same story across outlets, sometimes
      with wording variants), keeping the copy from the best-tier outlet
      (newest copy breaks ties). Items with empty/missing titles BYPASS
      dedup and are never dropped.
    - Cross-day dedup: titles claimed by a previous day's brief (`claimed`)
      are DEMOTED, not dropped — preference order is non-duplicates before
      duplicates, then source tier (Tier 1 -> 2 -> 3 -> unranked), then
      recency. A dupe is only used when nothing unique can fill the
      category's slots. (Same-day repeats are handled separately: main()
      hard-drops them unconditionally AFTER this ordering, so a category
      runs short rather than repeating a story already published today.)
    Returns (ordered_candidates, stats_dict).
    """
    seen_local = {}
    unique = []
    stale_dropped = 0
    within_dropped = 0
    for item in candidates:
        if not is_fresh(item, now):
            stale_dropped += 1
            continue
        key = normalize_title(item["title"])
        if key:
            idx = seen_local.get(key)
            if idx is None:
                near = _near_duplicate(key, seen_local)
                if near is not None:
                    idx = seen_local[near]
            if idx is not None:
                # Same story from another outlet — keep the copy from the
                # best-tier source (newer copy breaks a tie), not just the
                # first one the feed happened to list.
                kept = unique[idx]
                if (source_tier(item, prefer_tech=prefer_tech), -item["_ts"]) < \
                        (source_tier(kept, prefer_tech=prefer_tech), -kept["_ts"]):
                    item["_key"] = key
                    unique[idx] = item
                within_dropped += 1
                continue
            seen_local[key] = len(unique)
        item["_key"] = key
        unique.append(item)

    cross_dupes = 0
    ranked = []
    for item in unique:
        is_dupe = bool(item["_key"]) and item["_key"] in claimed
        if is_dupe:
            cross_dupes += 1
        ranked.append((1 if is_dupe else 0,
                       source_tier(item, prefer_tech=prefer_tech),
                       -item["_ts"], item))
    ranked.sort(key=lambda r: (r[0], r[1], r[2]))

    stats = {
        "candidates": len(unique),
        "stale_dropped": stale_dropped,
        "tier1": sum(1 for i in unique if source_tier(i, prefer_tech=prefer_tech) == 0),
        "tier2": sum(1 for i in unique if source_tier(i, prefer_tech=prefer_tech) == 1),
        "tier3": sum(1 for i in unique if source_tier(i, prefer_tech=prefer_tech) == 2),
        "cross_dupes": cross_dupes,
        "within_dropped": within_dropped,
    }
    return [r[3] for r in ranked], stats


CROSS_DAY_DEDUP_DAYS = 3


def load_recent_titles(page_date_str, days=CROSS_DAY_DEDUP_DAYS):
    """Normalized titles from the previous `days` daily briefs. Used to seed
    cross-day dedup so a story already covered on an earlier day ranks
    below anything fresh — it can still fill a slot as a last resort, so a
    category never goes empty over a repeat from a previous day, but routine
    repeats across days are avoided. Title-only on purpose: published items
    carry resolved PUBLISHER urls, so their Google News article tokens are
    not recoverable for a link-key claim set. Today's own file is
    deliberately NOT loaded: re-running the same day regenerates that day's
    brief and must not exclude its own picks."""
    titles = set()
    try:
        base = datetime.strptime(page_date_str, "%Y-%m-%d")
    except ValueError:
        return titles
    for offset in range(1, days + 1):
        day = (base - timedelta(days=offset)).strftime("%Y-%m-%d")
        path = DATA_DIR / f"{day}.json"
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Cross-day dedup: could not read %s: %s", path, exc)
            continue
        for cat in data.get("categories", []):
            for item in cat.get("items", []):
                key = normalize_title(item.get("title", ""))
                if key:
                    titles.add(key)
    log.info("Cross-day dedup: seeded %d title(s) from previous %d day(s)",
             len(titles), days)
    return titles

# ---------------------------------------------------------------------------
# Daily key takeaways
# ---------------------------------------------------------------------------

TAKEAWAYS_PROMPT = """You are a financial news analyst writing the lead summary of a daily market brief.

Below are the day's selected top stories across all coverage categories, with their importance ratings and the key points digested from each article.

Write exactly 3 concise analyst-style bullet points synthesizing the day's most important cross-market findings — connect themes across categories where relevant. Synthesize insights from the key points; do NOT just list or restate headlines. Keep each bullet tight (max ~30 words).

Return STRICT JSON only: an object with one key "takeaways", an array of exactly 3 bullet strings.

Top stories:
{items}
"""


def heuristic_takeaways(news):
    """Fallback: 3 highest-rated items across all categories (ties broken
    by category order), prefixed with the category label. Uses the best
    available text (digested bullet) rather than the bare title."""
    ranked = []
    for cat in news:
        for item in cat["items"]:
            text = ""
            for b in item.get("bullets", []):
                if b and b != "Summary not available.":
                    text = b
                    break
            if not text:
                text = item["title"]
            ranked.append((item["rating"], cat["label"], text))
    # Stable sort by rating desc keeps category order for ties.
    ranked.sort(key=lambda x: x[0], reverse=True)
    return [f"[{label}] {text}" for _, label, text in ranked[:3]]


def gemini_takeaways(news):
    """One extra Gemini call for cross-market takeaways. Raises on failure."""
    lines = []
    for cat in news:
        for item in cat["items"]:
            bullets = " | ".join(item.get("bullets", []))
            lines.append(
                f"[{cat['label']}] (rating {item['rating']}/5) {item['title']}\n"
                f"    Key points: {bullets}"
            )
    prompt = TAKEAWAYS_PROMPT.format(items="\n".join(lines))
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "response_mime_type": "application/json",
            "temperature": 0.2,
        },
    }
    data = gemini_generate(payload)
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    takeaways = parsed.get("takeaways")
    if not isinstance(takeaways, list) or not takeaways:
        raise ValueError("Gemini takeaways missing or not a list")
    return [str(t) for t in takeaways][:3]


def build_takeaways(news):
    if GEMINI_API_KEY:
        try:
            log.info("Generating takeaways with Gemini")
            return gemini_takeaways(news)
        except Exception as exc:
            log.warning("Gemini takeaways failed (%s); using heuristic", exc)
    else:
        log.info("No GEMINI_API_KEY; heuristic takeaways")
    return heuristic_takeaways(news)


# ---------------------------------------------------------------------------
# Day importance rating (1-5) — "how hard should I read today?"
# ---------------------------------------------------------------------------

DAY_IMPORTANCE_PROMPT = """You are a market editor deciding how significant today's news day is for a finance/tech professional.

Below are today's top stories (with ratings) and the day's biggest market moves. Assess how important TODAY is overall, on a 1-5 scale where:
1 = routine, nothing major — skim
2 = light
3 = moderate
4 = significant — several meaningful developments
5 = major — market-moving events (big policy, crisis, major earnings/CPI)

Also give a one-sentence "verdict" that tells the reader at a glance whether today is a skim day or a read-carefully day, and WHY (mention the 1-2 biggest drivers).

Return STRICT JSON only: {{"importance": <1-5 int>, "verdict": "<one sentence>"}}.

Today's stories:
{stories}

Market moves (daily):
{moves}
"""


def day_importance_input(news, groups):
    """Compact text inputs for the day-importance call."""
    story_lines = []
    for cat in news:
        for item in cat["items"]:
            story_lines.append(
                f"- [{cat['label']}] ({item['rating']}/5) {item['title']}")
    move_lines = []
    for grp in groups:
        for it in grp["items"]:
            if it["last"] is None:
                continue
            if it["kind"] == "yield" and it.get("change_bp") is not None:
                move_lines.append(
                    f"- {it['label']}: {it['last']}% ({it['change_bp']:+.1f} bp)")
            elif it.get("change") is not None:
                move_lines.append(
                    f"- {it['label']}: {it['last']:,.2f} ({it['change']:+.2f}%)")
    return "\n".join(story_lines) or "(no stories)", "\n".join(move_lines) or "(no moves)"


def gemini_day_importance(news, groups):
    """One Gemini call -> (importance int 1-5, verdict string). Raises on fail."""
    stories, moves = day_importance_input(news, groups)
    prompt = DAY_IMPORTANCE_PROMPT.format(stories=stories, moves=moves)
    parsed = gemini_json(prompt)
    imp_raw = parsed.get("importance", parsed.get("importance_rating", 3))
    try:
        imp = int(float(imp_raw))
    except (TypeError, ValueError):
        imp = 3
    imp = max(1, min(5, imp))
    verdict = str(parsed.get("verdict", "")).strip()
    if not verdict:
        raise ValueError("Gemini day importance missing verdict: "
                         f"{json.dumps(parsed, ensure_ascii=False)[:200]}")
    return imp, verdict


def heuristic_day_importance(news, groups):
    """Fallback day-importance (1-5) from objective signal counts.

    Uses the count of top-rated (5★) stories, the number of market moves
    beyond ~1.5%, and the single largest move. The average story rating is
    deliberately NOT used — Gemini rates most stories 4-5, so a mean-based
    score saturates at 5 every day and tells the reader nothing."""
    ratings = [it["rating"] for cat in news for it in cat["items"]]
    top5 = sum(1 for r in ratings if r >= 5)

    big_moves = 0
    max_move = 0.0
    for grp in groups:
        for it in grp["items"]:
            if it.get("last") is None:
                continue
            chg = it.get("change_bp") if it["kind"] == "yield" else it.get("change")
            if chg is None:
                continue
            a = abs(chg)
            max_move = max(max_move, a)
            if a >= 1.5:
                big_moves += 1

    score = 1.0
    if top5 >= 3:
        score += 1.0          # a few market-moving stories
    if top5 >= 6:
        score += 1.0          # many major stories
    if big_moves >= 4:
        score += 1.0          # broad market moves
    if big_moves >= 7:
        score += 1.0          # heavy market-wide action
    if max_move >= 6.0:
        score += 0.5          # a very large single move
    imp = max(1, min(5, round(score)))
    labels = {1: "Quiet day — nothing major moved; skim today.",
              2: "Light day — a few items worth a look.",
              3: "Moderate day — some meaningful developments.",
              4: "Significant day — several important developments.",
              5: "Major day — market-moving events; read carefully."}
    return imp, labels[imp]


def build_day_importance(news, groups):
    if GEMINI_API_KEY:
        try:
            log.info("Generating day importance with Gemini")
            return gemini_day_importance(news, groups)
        except Exception:
            log.exception("Gemini day importance failed; using heuristic")
    else:
        log.info("No GEMINI_API_KEY; heuristic day importance")
    return heuristic_day_importance(news, groups)


# ---------------------------------------------------------------------------
# Day-level overall trends (-2 to +2) — genuine day trend, NOT a story average
# ---------------------------------------------------------------------------

DAY_TRENDS_PROMPT = """You are a senior investment-AI and markets strategist assessing TODAY's overall macro and AI environment on a 5-point directional scale from -2 to +2:
-2 = strong negative
-1 = negative
 0 = neutral / mixed
+1 = positive
+2 = strong positive

Judge TODAY's genuine overall day trend for each of the three dimensions below:
- "market": Overall Financial Market trend today (risk assets, equities, yields, VIX, credit, central bank tone).
- "ai_dev": Overall AI Development momentum today (real technical progress, model/tool launches, research breakthroughs, infra/supply progress vs. setbacks, bans, or safety failures).
- "ai_econ": Overall AI Economics & Monetization trend today (revenue/ROI proof, enterprise adoption spend, sustainable capex and financing health vs. valuation compression, funding crunches, bubble fears, or margin pressure).

CRITICAL: Do NOT simply average the summarized stories below. Assess the true day-level trend from the actual market moves, central bank policy results, and the FULL day's broader headline flow — especially for "market" and "ai_econ".

Market moves (daily):
{moves}

Central bank results (if any):
{cb}

Broader 24h candidate headlines across all desks:
{broader}

Selected brief stories & featured blog posts:
{stories}

Return STRICT JSON only: {{"market": <-2 to +2 int>, "ai_dev": <-2 to +2 int>, "ai_econ": <-2 to +2 int>}}.
"""


def day_trends_input(news, groups, broader_headlines=None, cb_results=None,
                     analytics_blogs=None):
    """Build compact day-level context for the genuine daily trends call."""
    move_lines = []
    for grp in groups or []:
        for it in grp.get("items") or []:
            if it.get("last") is None:
                continue
            if it.get("kind") == "yield" and it.get("change_bp") is not None:
                move_lines.append(
                    f"- {it['label']}: {it['last']}% ({it['change_bp']:+.1f} bp)")
            elif it.get("change") is not None:
                move_lines.append(
                    f"- {it['label']}: {it['last']:,.2f} ({it['change']:+.2f}%)")

    cb_lines = []
    for c in cb_results or []:
        if not isinstance(c, dict):
            continue
        bits = [str(c.get("headline") or c.get("bank") or "").strip(),
                str(c.get("outcome") or "").strip(),
                str(c.get("tone") or "").strip()]
        line = " — ".join(b for b in bits if b)
        if line:
            cb_lines.append(f"- {line}")

    broader_lines = []
    if isinstance(broader_headlines, dict):
        for label, titles in broader_headlines.items():
            if not titles:
                continue
            broader_lines.append(f"[{label}]")
            for t in titles[:12]:
                broader_lines.append(f"  - {t}")

    story_lines = []
    for cat in news or []:
        for item in cat.get("items") or []:
            story_lines.append(f"- [{cat.get('label', '')}] {item.get('title', '')}")
    for blog in analytics_blogs or []:
        for post in blog.get("posts") or []:
            if post.get("title"):
                story_lines.append(
                    f"- [Blog: {blog.get('name', '')}] {post['title']}")

    return (
        "\n".join(move_lines) or "(no moves)",
        "\n".join(cb_lines) or "(none)",
        "\n".join(broader_lines) or "(no broader headlines)",
        "\n".join(story_lines) or "(no stories)",
    )


def _clamp_trend(value, default=0):
    try:
        return max(-2, min(2, int(round(float(value)))))
    except (TypeError, ValueError):
        return default


TREND_POS_MARKET = (
    "rally", "rallies", "surge", "surges", "jumps", "soars", "rebounds",
    "rate cut", "easing", "beats", "record high", "bullish", "boom", "inflows",
    "optimism", "upgrade",
)
TREND_NEG_MARKET = (
    "selloff", "sell-off", "plunge", "plunges", "crash", "tumbles", "drops",
    "slides", "rate hike", "hawkish", "tariff", "tariffs", "sanction",
    "sanctions", "recession", "default", "misses", "downgrade", "outflows",
    "crisis", "warning", "slump",
)
TREND_POS_AI_DEV = (
    "launch", "launches", "unveils", "releases", "breakthrough", "open-source",
    "open source", "outperforms", "benchmark", "state-of-the-art", "new model",
    "upgrade", "faster", "cheaper", "efficiency", "partnership", "expands",
    "approval", "adoption", "certification", "audit",
)
TREND_NEG_AI_DEV = (
    "ban", "bans", "export control", "restrict", "restriction", "pause",
    "pauses", "delay", "delays", "halt", "halts", "bug", "flaw", "breach",
    "hallucination", "backlash", "lawsuit", "smuggled", "diversion", "risk",
    "safety", "bottleneck", "shortage", "grid gap", "bureaucracy",
)
TREND_POS_AI_ECON = (
    "revenue", "beats", "profit", "profitable", "roi", "orders", "backlog",
    "demand", "monetization", "monetize", "funding", "raises", "contract",
    "contracts", "deal", "deals", "growth", "guidance", "subscription",
    "enterprise adoption", "margin", "margins", "upside",
)
TREND_NEG_AI_ECON = (
    "bubble", "funding wall", "liquidity crunch", "crunch", "losses", "loss",
    "burn", "overvalued", "capex concern", "debt", "credit risk", "default",
    "layoffs", "cuts", "slowdown", "misses", "margin pressure", "write-down",
    "writedown", "cost", "costs", "stalls", "stalled", "pause construction",
    "struggle", "tariff", "export control",
)


def _kw_trend_score(text, pos_words, neg_words):
    low = str(text or "").lower()
    pos = sum(1 for w in pos_words if w in low)
    neg = sum(1 for w in neg_words if w in low)
    diff = pos - neg
    if diff >= 2:
        return 2
    if diff == 1:
        return 1
    if diff <= -2:
        return -2
    if diff == -1:
        return -1
    return 0


def heuristic_indicators(text, kind="role"):
    """Keyword fallback for per-story directional indicators (-2..+2)."""
    low = str(text or "").lower()
    market = _kw_trend_score(low, TREND_POS_MARKET, TREND_NEG_MARKET)
    if kind == "macro":
        ai_mentions = any(k in low for k in (
            "ai", "artificial intelligence", "nvidia", "chip", "semiconductor",
            "openai", "anthropic", "data center", "datacenter", "llm", "gpu"))
        ai_dev = _kw_trend_score(low, TREND_POS_AI_DEV, TREND_NEG_AI_DEV) if ai_mentions else 0
        ai_econ = _kw_trend_score(low, TREND_POS_AI_ECON, TREND_NEG_AI_ECON) if ai_mentions else 0
    else:
        ai_dev = _kw_trend_score(low, TREND_POS_AI_DEV, TREND_NEG_AI_DEV)
        ai_econ = _kw_trend_score(low, TREND_POS_AI_ECON, TREND_NEG_AI_ECON)
    return {"market": market, "ai_dev": ai_dev, "ai_econ": ai_econ}


def parse_indicators(raw, fallback_text="", kind="role"):
    """Validate/clamp a model-supplied indicators dict (-2..+2)."""
    if not isinstance(raw, dict):
        return heuristic_indicators(fallback_text, kind=kind)
    base = heuristic_indicators(fallback_text, kind=kind)
    return {
        key: _clamp_trend(raw.get(key), base[key])
        if key in raw and raw.get(key) is not None
        else base[key]
        for key in ("market", "ai_dev", "ai_econ")
    }


def _find_move_pct(groups, label):
    for grp in groups or []:
        for it in grp.get("items") or []:
            if it.get("label") == label and it.get("last") is not None:
                return it.get("change")
    return None


def _score_pct_bucket(val, step=0.6):
    if val is None:
        return 0.0
    return max(-2.0, min(2.0, val / step))


def heuristic_day_trends(news, groups, broader_headlines=None, cb_results=None,
                         analytics_blogs=None):
    """Fallback genuine day-level trends (-2..+2) from market moves and
    broader 24h candidate headlines (not a story-score average)."""
    sp = _find_move_pct(groups, "S&P 500")
    ndx = _find_move_pct(groups, "Nasdaq")
    hsi = _find_move_pct(groups, "Hang Seng")
    vix = _find_move_pct(groups, "VIX")

    mkt_parts = []
    if sp is not None:
        mkt_parts.append(_score_pct_bucket(sp, 0.7))
    if ndx is not None:
        mkt_parts.append(_score_pct_bucket(ndx, 0.9))
    if hsi is not None:
        mkt_parts.append(_score_pct_bucket(hsi, 1.0))
    if vix is not None:
        mkt_parts.append(_score_pct_bucket(-vix, 5.0))
    market = _clamp_trend(sum(mkt_parts) / len(mkt_parts)) if mkt_parts else 0

    def _headline_net(labels, pos_words, neg_words):
        texts = []
        if isinstance(broader_headlines, dict):
            for lbl, titles in broader_headlines.items():
                if labels is None or lbl in labels:
                    texts.extend(titles)
        if not texts:
            for cat in news or []:
                if labels is None or cat.get("label") in labels:
                    texts.extend(it.get("title", "") for it in cat.get("items") or [])
        if not texts:
            return 0.0
        pos = sum(sum(1 for w in pos_words if w in t.lower()) for t in texts)
        neg = sum(sum(1 for w in neg_words if w in t.lower()) for t in texts)
        total = pos + neg
        if not total:
            return 0.0
        return max(-2.0, min(2.0, 2.5 * (pos - neg) / total))

    ai_labels = {
        "AI Launches, Tools & Research",
        "AI in Asset Management",
        "AI Investments & Earnings",
        "AI Research & Evaluation",
        "Models & Developer Tools",
        "Chips & AI Infrastructure",
    }
    econ_labels = {
        "AI Investments & Earnings",
        "Chips & AI Infrastructure",
        "AI in Asset Management",
    }
    ai_dev = _clamp_trend(_headline_net(ai_labels, TREND_POS_AI_DEV, TREND_NEG_AI_DEV))
    econ_news = _headline_net(econ_labels, TREND_POS_AI_ECON, TREND_NEG_AI_ECON)
    if ndx is not None:
        ai_econ = _clamp_trend(0.45 * _score_pct_bucket(ndx, 1.0) + 0.55 * econ_news)
    else:
        ai_econ = _clamp_trend(econ_news)
    return {"market": market, "ai_dev": ai_dev, "ai_econ": ai_econ}


def gemini_day_trends(news, groups, broader_headlines=None, cb_results=None,
                      analytics_blogs=None):
    """One Gemini call -> {"market": int, "ai_dev": int, "ai_econ": int}."""
    moves, cb, broader, stories = day_trends_input(
        news, groups, broader_headlines=broader_headlines,
        cb_results=cb_results, analytics_blogs=analytics_blogs)
    prompt = DAY_TRENDS_PROMPT.format(
        moves=moves, cb=cb, broader=broader, stories=stories)
    parsed = gemini_json(prompt, temperature=0.2)
    out = {}
    for key in ("market", "ai_dev", "ai_econ"):
        if key not in parsed or parsed.get(key) is None:
            raise ValueError(f"Gemini day trends missing '{key}': {parsed}")
        out[key] = _clamp_trend(parsed.get(key), 0)
    return out


def build_day_trends(news, groups, broader_headlines=None, cb_results=None,
                     analytics_blogs=None):
    if GEMINI_API_KEY:
        try:
            log.info("Generating day trends with Gemini")
            return gemini_day_trends(
                news, groups, broader_headlines=broader_headlines,
                cb_results=cb_results, analytics_blogs=analytics_blogs)
        except Exception:
            log.exception("Gemini day trends failed; using heuristic")
    else:
        log.info("No GEMINI_API_KEY; heuristic day trends")
    return heuristic_day_trends(
        news, groups, broader_headlines=broader_headlines,
        cb_results=cb_results, analytics_blogs=analytics_blogs)


# ---------------------------------------------------------------------------
# Weekly "5 things that mattered" (Fridays)
# ---------------------------------------------------------------------------

WEEKLY_ISOWEEKDAY = 5   # Friday

WEEKLY_PROMPT = """You are a market editor writing the Friday wrap-up. Below are the week's top stories, numbered 1..N across all days ({n_days} days: {dates}).

Pick the 5 most important STORIES this week for a finance/tech professional — the things that will still matter next week. Prioritize the biggest stories by their rating and impact; if several of the biggest all happened on one day, that's fine — importance wins over day diversity. Do NOT write your own text; simply return the numbers (indices) of the 5 stories you pick, in order of importance.

Return STRICT JSON only: {{"week": "<YYYY-MM-DD to YYYY-MM-DD>", "items": [5 integers, the indices of the chosen stories]}}.

This week's data:
{data}
"""


def gemini_weekly(news_days, dates_str, week_label):
    """One Gemini call for the weekly 5. Raises on failure.

    Gemini selects by index (1-based across all week items); each returned
    entry is mapped back to its source item so it carries title, url, and
    the digest bullet."""
    lines = []
    idx = 1
    index_map = {}   # idx -> {date, label, item}
    for day in news_days:
        lines.append(f"== {day['date']} ==")
        for cat in day["categories"]:
            for it in cat["items"]:
                lines.append(f"{idx}. [{cat['label']}] ({it.get('rating',0)}/5) {it.get('title','')}")
                index_map[idx] = {"date": day["date"], "label": cat.get("label", ""),
                                  "item": it}
                idx += 1
    prompt = WEEKLY_PROMPT.format(n_days=len(news_days), dates=dates_str,
                                  data="\n".join(lines))
    parsed = gemini_json(prompt)
    items = parsed.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("Gemini weekly items missing or not a list")

    out = []
    for entry in items[:5]:
        # entry may be an index (int) or a short text containing the index.
        sel = None
        if isinstance(entry, (int, float)):
            sel = int(entry)
        elif isinstance(entry, str):
            m = re.match(r"^\s*(\d+)", entry)
            if m:
                sel = int(m.group(1))
        src = index_map.get(sel) if sel else None
        if not src:
            continue
        bullets = src["item"].get("bullets") or []
        out.append({
            "day": datetime.strptime(src["date"], "%Y-%m-%d").strftime("%a"),
            "label": src["label"],
            "title": src["item"].get("title", ""),
            "url": src["item"].get("url", ""),
            "bullet": bullets[0] if bullets else "",
        })
    if len(out) < 2:
        raise ValueError("Gemini weekly didn't map to enough source items")
    return {"week": str(parsed.get("week", week_label)), "items": out}


def heuristic_weekly(news_days, week_label):
    """Fallback: the 5 highest-rated items across the whole week, period.

    Importance is the only signal — if all 5 most important events happened
    on Monday, all 5 are Monday. Day diversity is deliberately NOT enforced:
    the point is the week's most important 5, not one-per-day. Ties break by
    the day order given (news_days is oldest-first, so earlier days win a
    rating tie).

    Each selected item carries its title, url (hyperlink), and first bullet
    from the daily digest, so the weekly shows substance + a link, not just
    a headline."""
    all_items = []
    for day in news_days:
        for cat in day["categories"]:
            for it in cat["items"]:
                all_items.append({
                    "rating": it.get("rating", 0),
                    "date": day["date"],
                    "label": cat.get("label", ""),
                    "title": it.get("title", ""),
                    "url": it.get("url", ""),
                    "bullets": it.get("bullets") or [],
                })
    all_items.sort(key=lambda x: x["rating"], reverse=True)
    out = []
    for it in all_items[:5]:
        dow = datetime.strptime(it["date"], "%Y-%m-%d").strftime("%a")
        out.append({
            "day": dow,
            "label": it["label"],
            "title": it["title"],
            "url": it["url"],
            "bullet": it["bullets"][0] if it["bullets"] else "",
        })
    return {"week": week_label, "items": out}


def load_week_days(end_date_str, days=5):
    """Load the previous `days` daily briefs (including end_date), newest
    first; skips missing dates. Returns [{date, categories}]."""
    out = []
    try:
        end = datetime.strptime(end_date_str, "%Y-%m-%d")
    except ValueError:
        return out
    for offset in range(days - 1, -1, -1):
        day = (end - timedelta(days=offset)).strftime("%Y-%m-%d")
        path = DATA_DIR / f"{day}.json"
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            out.append({"date": day, "categories": data.get("categories", [])})
        except Exception as exc:
            log.warning("Weekly: could not read %s: %s", path, exc)
    return out


def build_weekly(page_date, news_days):
    """Build the weekly-5 block. Returns None when not a Friday or when
    fewer than 3 days of briefs are available (not enough signal)."""
    try:
        dt = datetime.strptime(page_date, "%Y-%m-%d")
    except ValueError:
        return None
    if dt.isoweekday() != WEEKLY_ISOWEEKDAY or not news_days:
        return None
    if len(news_days) < 3:
        log.info("Weekly: only %d day(s) of briefs; skipping", len(news_days))
        return None
    monday = (dt - timedelta(days=4)).strftime("%Y-%m-%d")
    week_label = f"{monday} to {page_date}"
    dates_str = ", ".join(d["date"] for d in news_days)
    if GEMINI_API_KEY:
        try:
            log.info("Generating weekly 5 with Gemini")
            return gemini_weekly(news_days, dates_str, week_label)
        except Exception as exc:
            log.warning("Gemini weekly failed (%s); heuristic", exc)
    else:
        log.info("No GEMINI_API_KEY; heuristic weekly 5")
    return heuristic_weekly(news_days, week_label)
# kind: "price" -> % change; "yield" -> bp change. yf=False -> FRED source.

INDICATOR_GROUPS = [
    {
        "name": "Equity Indices",
        "items": [
            {"label": "S&P 500", "ticker": "^GSPC", "kind": "price"},
            {"label": "Nasdaq", "ticker": "^IXIC", "kind": "price"},
            {"label": "Dow Jones", "ticker": "^DJI", "kind": "price"},
            {"label": "FTSE 100", "ticker": "^FTSE", "kind": "price"},
            {"label": "STOXX 600", "ticker": "^STOXX", "kind": "price"},
            {"label": "Nikkei 225", "ticker": "^N225", "kind": "price"},
            {"label": "Hang Seng", "ticker": "^HSI", "kind": "price"},
            {"label": "CSI 300", "ticker": "000300.SS", "kind": "price"},
        ],
    },
    {
        "name": "Bond Yields",
        "items": [
            {"label": "US 10Y", "ticker": "^TNX", "kind": "yield"},
            {"label": "US 30Y", "ticker": "^TYX", "kind": "yield"},
            {"label": "US 2Y", "ticker": "DGS2", "kind": "yield", "fred": True},
        ],
    },
    {
        "name": "FX",
        "items": [
            {"label": "US Dollar Index", "ticker": "DX-Y.NYB", "kind": "price"},
            {"label": "EUR/USD", "ticker": "EURUSD=X", "kind": "price"},
            {"label": "USD/JPY", "ticker": "JPY=X", "kind": "price"},
            {"label": "USD/CNY", "ticker": "CNY=X", "kind": "price"},
            {"label": "USD/HKD", "ticker": "HKD=X", "kind": "price"},
            {"label": "HKD/CNY", "ticker": "HKDCNY=X", "kind": "price"},
            # JPY/HKD quoted per 100 JPY (1 JPY ~ 0.05 HKD would be unreadable);
            # mult scales the raw cross rate into "100 JPY = X HKD".
            {"label": "JPY/HKD (¥100)", "ticker": "JPYHKD=X", "kind": "price", "mult": 100},
        ],
    },
    {
        "name": "Commodities",
        "items": [
            {"label": "Gold", "ticker": "GC=F", "kind": "price"},
            {"label": "WTI Crude", "ticker": "CL=F", "kind": "price"},
            {"label": "Brent", "ticker": "BZ=F", "kind": "price"},
            {"label": "Copper", "ticker": "HG=F", "kind": "price"},
        ],
    },
    {
        "name": "Volatility & Crypto",
        "items": [
            {"label": "VIX", "ticker": "^VIX", "kind": "price"},
            {"label": "Bitcoin", "ticker": "BTC-USD", "kind": "price"},
        ],
    },
]

CHART_MAX_POINTS = 2600  # ~10 years of trading days — Markets tab charts use up to a 10y window

# ---------------------------------------------------------------------------
# News fetching
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# Bound the per-category extraction cost: only the top N candidates get full
# article text, each with a short timeout, fetched concurrently.
ARTICLE_EXTRACT_TOP_N = 8
MAX_SUMMARY_CANDIDATES = 30
ARTICLE_EXTRACT_WORKERS = 6
ARTICLE_TIMEOUT = 10


def strip_html(text):
    if not text:
        return ""
    return unescape(_TAG_RE.sub("", text)).strip()


def read_time_minutes(*texts):
    """Estimate reading time in minutes from the combined word count of the
    given texts. ~200 words/min; a "skim" is flagged when it's under ~15
    seconds. Returns an int (0 = quick skim)."""
    words = sum(len(re.findall(r"[A-Za-z0-9]+", t or "")) for t in texts)
    return max(1, round(words / 200)) if words else 0


_RESOLVE_WARNED = False


def resolve_article_url(link):
    """Resolve a news.google.com/rss/articles URL to the publisher URL.

    Google News links no longer plain-redirect, so first try decoding via the
    googlenewsdecoder package; fall back to following HTTP redirects.
    Returns the publisher URL, or None on failure.
    """
    global _RESOLVE_WARNED
    reason = None
    try:
        from googlenewsdecoder import gnewsdecoder
        result = gnewsdecoder(link)
        # The decoded URL itself is the only success signal that survives
        # library releases: 0.1.x flags it as "status", 0.2.x renamed that key
        # to "success", and gating on a name silently zeroed out extraction
        # for every category for two weeks (2026-09-21 -> 2026-10-07).
        if result.get("decoded_url"):
            return result["decoded_url"]
        reason = result.get("message") or f"no decoded_url in {sorted(result)}"
    except Exception as exc:
        # Includes ImportError from googlenewsdecoder's own selectolax.parser
        # import. selectolax 1.0 still ships that module but its import raises
        # unconditionally, so there is nothing to restore or shim: the fix is
        # either pinning selectolax below 1 (what requirements.txt does) or
        # moving googlenewsdecoder to the lexbor backend.
        reason = f"{type(exc).__name__}: {exc}"
    try:
        resp = requests.get(link, timeout=ARTICLE_TIMEOUT, allow_redirects=True,
                            headers={"User-Agent": BROWSER_UA})
        if resp.url and "news.google.com" not in urllib.parse.urlparse(resp.url).netloc:
            return resp.url
    except Exception as exc:
        reason = reason or f"redirect probe failed: {type(exc).__name__}: {exc}"
    # Both resolution paths failed, so this link (and any other that fails)
    # keeps its RSS blurb as content; log the cause once, since the zeroed
    # extraction count was otherwise the only symptom, with no reason attached.
    if not _RESOLVE_WARNED:
        _RESOLVE_WARNED = True
        log.warning("Article URL resolution failed, those articles keep their "
                    "RSS blurb: %s", reason)
    return None


def extract_article_text(link):
    """Resolve a (Google News) link and extract the main article text with
    trafilatura. Returns (text, resolved_url) — each is None when that half
    alone failed, since the two fail independently (paywall, 404, JS-only
    page, timeout): a paywalled article still has a perfectly good publisher
    URL, and that URL is what readers should be sent to instead of the Google
    News redirect. Callers must degrade gracefully."""
    try:
        url = resolve_article_url(link)
    except Exception:
        url = None
    if not url:
        return None, None
    try:
        resp = requests.get(url, timeout=ARTICLE_TIMEOUT,
                            headers={"User-Agent": BROWSER_UA})
        if not resp.ok or not resp.content:
            return None, url
        import trafilatura
        # Pass raw bytes so trafilatura handles charset detection itself
        # (requests' guessed encoding can mangle UTF-8 pages).
        text = trafilatura.extract(resp.content)
        # Very short "extractions" are usually consent walls or nav junk.
        if text and len(text) > 200:
            return text, url
    except Exception:
        pass
    return None, url


def attach_article_texts(category, items):
    """Extract full article text for the top candidates, concurrently.
    Sets item['content'] (None when extraction failed), item['resolved_url']
    (the publisher URL resolve_article_url recovered, None when it could not)
    and item['read_time'] estimated from the FULL article text when available
    (so the chip reflects how long the original article is, not the ~1-min
    digest)."""
    for item in items:
        item["content"] = None
        item["resolved_url"] = None
    top = items[:ARTICLE_EXTRACT_TOP_N]
    if not top:
        return
    extracted = 0
    resolved = 0
    with ThreadPoolExecutor(max_workers=ARTICLE_EXTRACT_WORKERS) as pool:
        futures = {pool.submit(extract_article_text, i["link"]): i
                   for i in top if i["link"]}
        for fut in as_completed(futures):
            item = futures[fut]
            try:
                text, resolved_url = fut.result()
            except Exception:
                text, resolved_url = None, None
            item["content"] = text
            item["resolved_url"] = resolved_url
            if resolved_url:
                resolved += 1
            if text:
                extracted += 1
                # Full article available: reading time reflects the ORIGINAL
                # article length, not the digest.
                item["read_time"] = read_time_minutes(text)
    # Items with no extracted text keep their digest-based estimate (set
    # later in summarize_category), which is all we can know.
    ARTICLE_EXTRACT_STATS["attempted"] += len(futures)
    ARTICLE_EXTRACT_STATS["extracted"] += extracted
    log.info("%s: extracted %d/%d articles, resolved %d/%d publisher links",
             category["label"], extracted, len(futures), resolved, len(futures))


# A category Google News would not serve, split by how it failed so
# check_outputs can name the real cause (an HTTP error or timeout is not the
# same thing as a 200 carrying a captcha page). Both sets trigger the fallback.
RSS_FAILED_CATEGORIES = set()   # error status or timeout on every attempt
RSS_EMPTY_CATEGORIES = set()    # HTTP 200, but nothing parseable came back
# Categories whose items came from the fallback feed rather than Google News.
# Reported by print_summary and check_outputs so a degraded source is visible
# instead of looking identical to a healthy run. Recorded in main() after
# selection, so a category the fallback could only answer with stale items is
# not counted as served.
RSS_FALLBACK_CATEGORIES = set()
# Article-extraction coverage across the run (attempted -> extracted). Read by
# print_summary only; deliberately not enforced anywhere.
ARTICLE_EXTRACT_STATS = {"attempted": 0, "extracted": 0}
# Publisher-link coverage of the headlines actually published (attempted ->
# resolved to a non-Google URL). A headline still carrying a news.google.com
# URL is the case this exists to expose: that link bounces through Google
# instead of going to the article. Read by print_summary only; deliberately
# not enforced anywhere.
PUBLISHER_LINK_STATS = {"attempted": 0, "resolved": 0}


def _published_link(url):
    """Record and return the link a story will actually be published with."""
    PUBLISHER_LINK_STATS["attempted"] += 1
    if "news.google.com" not in url:
        PUBLISHER_LINK_STATS["resolved"] += 1
    return url


def fallback_query(query):
    """Rewrite a Google News category query for the fallback feed: drop the
    Google-only `when:` recency operator and join the leading OR clauses with
    spaces (Bing has no OR; see FALLBACK_NEWS_URL)."""
    query = re.sub(r"\bwhen:\S+", " ", query)
    clauses = [c.strip() for c in query.split(" OR ") if c.strip()]
    return " ".join(clauses[:FALLBACK_QUERY_CLAUSES])


def fallback_link(link):
    """Unwrap Bing's apiclick redirect so article extraction and the reader's
    browser reach the publisher directly instead of through Bing."""
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
        target = (query.get("url") or [""])[0]
        if target.startswith("http"):
            return target
    except Exception:
        pass
    return link


def entry_timestamp(entry):
    """(unix seconds, display label) for a feed entry, or (None, "") when it
    has no usable date. feedparser returns UTC struct_times, and it happily
    parses a pubDate far outside datetime's range (a year-9999 value), which
    makes datetime.utcfromtimestamp raise. An unformattable timestamp is
    therefore treated as no timestamp — the item then falls to the same 24h
    cutoff as any undated entry instead of taking the whole run down."""
    parsed = getattr(entry, "published_parsed", None) or getattr(
        entry, "updated_parsed", None)
    if not parsed:
        return None, ""
    try:
        ts = calendar.timegm(parsed)
        return ts, datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M UTC")
    except (OSError, OverflowError, ValueError):
        return None, ""


def fetch_fallback_news(category):
    """Fetch a category's items from the fallback feed, in the same item shape
    fetch_category_news builds, so the 24h cutoff, cross-category dedup and
    tier ranking downstream consume it unchanged. An empty list means the
    fallback had nothing either. Items are marked `_fallback` so main() can
    tell which categories the published brief actually owes to this feed."""
    url = (
        FALLBACK_NEWS_URL
        + "?q=" + urllib.parse.quote(fallback_query(category["query"]))
        + "&format=RSS&setmkt=en-US&setlang=en-US&qft="
        + urllib.parse.quote('sortbydate="1"')
    )
    try:
        resp = requests.get(url, timeout=HTTP_TIMEOUT,
                            headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
    except Exception as exc:
        log.warning("Fallback news fetch failed for %s: %s",
                    category["label"], exc)
        return []
    items = []
    for entry in feed.entries[:40]:
        try:
            ts, published = entry_timestamp(entry)
            items.append({
                "title": strip_html(getattr(entry, "title", "")),
                "link": fallback_link(getattr(entry, "link", "")),
                "source": strip_html(getattr(entry, "news_source", "")),
                "published": published,
                "summary": strip_html(getattr(entry, "summary", "")),
                "_ts": ts or 0,
                "_fallback": True,
            })
        except Exception as exc:
            # A single unreadable entry must not cost the whole day's brief:
            # this code path only runs on a day Google served nothing.
            log.warning("Skipping unreadable fallback entry for %s: %s",
                        category["label"], exc)
    items.sort(key=lambda i: i["_ts"], reverse=True)
    return items[:25]


def fallback_news(category, reason):
    """Serve a category from the fallback feed when Google News yielded
    nothing. main() records the category in RSS_FALLBACK_CATEGORIES once its
    items survive the 24h cutoff into the brief, so that count means "actually
    served", not "fetched" — the fallback alone cannot know which items the
    freshness cutoff will keep."""
    log.warning("Falling back to Bing News for %s (%s)",
                category["label"], reason)
    items = fetch_fallback_news(category)
    if not items:
        log.warning("Fallback news also empty for %s", category["label"])
        return []
    log.info("Fallback news: %d item(s) for %s", len(items),
             category["label"])
    return items


def fetch_extra_feeds(extra_feeds):
    """Fetch direct RSS feeds (e.g. official AI lab blogs) and normalize
    entries into candidate dicts. Failures are non-fatal per feed."""
    items = []
    for source_name, feed_url in extra_feeds or []:
        log.info("Fetching extra RSS: %s (%s)", source_name, feed_url)
        try:
            resp = requests.get(feed_url, timeout=HTTP_TIMEOUT,
                                headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as exc:
            log.warning("Extra RSS fetch failed for %s (%s): %s",
                        source_name, feed_url, exc)
            continue
        for entry in feed.entries[:15]:
            try:
                title = strip_html(getattr(entry, "title", ""))
                link = (getattr(entry, "link", "") or "").strip()
                if not title or not link:
                    continue
                ts, published = entry_timestamp(entry)
                items.append({
                    "title": title,
                    "link": link,
                    "resolved_url": link,
                    "source": source_name,
                    "published": published,
                    "summary": strip_html(getattr(entry, "summary", "")),
                    "_ts": ts or 0,
                })
            except Exception as exc:
                log.warning("Skipping unreadable extra RSS entry for %s: %s",
                            source_name, exc)
    return items


def fetch_category_news(category):
    """Fetch up to 80 RSS items for a category (plus any configured direct
    extra_feeds such as official AI lab blogs), sorted by recency.
    The query always carries a recency operator (DEFAULT_QUERY_WINDOW unless
    the category's own query sets its own): without one Google News ranks by
    relevance across all time and the feed fills with evergreen analysis that
    the 24h cutoff then discards. The 24h cutoff and source-quality ranking
    happen later in prepare_candidates; a wider pool gives trusted outlets
    more chances to be represented without slicing off earlier-day launches.
    Transient failures are retried; a category Google still will not serve —
    an error status or timeout, a 200 that parses to an empty feed, or a feed
    that fails to parse — is retried against the fallback feed instead (see
    fallback_news). Every Google failure is recorded, so check_outputs can
    tell an upstream outage apart from a Gemini outage: an error/timeout in
    RSS_FAILED_CATEGORIES, a 200 that yielded nothing parseable in
    RSS_EMPTY_CATEGORIES. Categories the fallback actually served land in
    RSS_FALLBACK_CATEGORIES (recorded in main(), after the 24h cutoff)."""
    extra_items = fetch_extra_feeds(category.get("extra_feeds") or [])
    query = category["query"]
    if "when:" not in query:
        query = f"{query} when:{DEFAULT_QUERY_WINDOW}"
    url = (
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote(query)
        + "&hl=en-US&gl=US&ceid=US:en"
    )
    log.info("Fetching RSS: %s", category["label"])
    resp = None
    error = None
    for attempt in range(RSS_FETCH_ATTEMPTS):
        try:
            resp = requests.get(url, timeout=HTTP_TIMEOUT,
                                headers={"User-Agent": "Mozilla/5.0"})
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as exc:
            error = exc
        else:
            error = None if resp.status_code < 400 else requests.HTTPError(
                f"{resp.status_code} {resp.reason}", response=resp)
        if error is None:
            break
        # Only a transient status is worth another attempt: a 404 means the
        # query itself is wrong, and retrying it just delays the brief.
        if resp is not None and resp.status_code not in RSS_RETRY_STATUSES:
            log.warning("RSS fetch failed for %s: %s",
                        category["label"], error)
            break
        if attempt == RSS_FETCH_ATTEMPTS - 1:
            log.warning("RSS fetch failed for %s after %d attempts: %s",
                        category["label"], RSS_FETCH_ATTEMPTS, error)
            break
        wait = RSS_BACKOFF_BASE * (2 ** attempt) + random.uniform(0, 1)
        log.warning("RSS fetch failed for %s (%s); retry %d/%d in %.1fs",
                    category["label"], error, attempt + 1,
                    RSS_FETCH_ATTEMPTS - 1, wait)
        time.sleep(wait)
    if error is not None:
        RSS_FAILED_CATEGORIES.add(category["label"])
        return fallback_news(category, error) + extra_items

    try:
        feed = feedparser.parse(resp.content)
    except Exception as exc:  # a malformed feed is non-fatal
        log.warning("RSS fetch failed for %s: %s", category["label"], exc)
        RSS_EMPTY_CATEGORIES.add(category["label"])
        return fallback_news(category, exc) + extra_items

    items = []
    for entry in feed.entries[:80]:
        try:
            ts, published = entry_timestamp(entry)
            source = ""
            src = getattr(entry, "source", None)
            if src is not None and getattr(src, "title", None):
                source = src.title
            elif getattr(feed.feed, "title", None):
                source = feed.feed.title
            items.append({
                "title": strip_html(getattr(entry, "title", "")),
                "link": getattr(entry, "link", ""),
                "source": source,
                "published": published,
                "summary": strip_html(getattr(entry, "summary", "")),
                "_ts": ts or 0,
            })
        except Exception as exc:
            # Same guard as the fallback loop: one unreadable entry must not
            # kill the run.
            log.warning("Skipping unreadable feed entry for %s: %s",
                        category["label"], exc)

    if not items:
        # An HTTP 200 that parses to nothing is Google's other silent failure
        # mode: a captcha/consent page served in place of the feed. Same
        # all-or-nothing outage, so the same fallback applies.
        RSS_EMPTY_CATEGORIES.add(category["label"])
        return fallback_news(category, "empty feed") + extra_items

    # Sort by recency; the 24h cutoff, dedup, and source-quality ranking
    # happen at selection time (see prepare_candidates) before capping to
    # MAX_SUMMARY_CANDIDATES so busy days don't slice off launches >3h old.
    combined = items[:80] + extra_items
    combined.sort(key=lambda i: i["_ts"], reverse=True)
    return combined


# ---------------------------------------------------------------------------
# Summarization / rating
# ---------------------------------------------------------------------------

RATING_STRONG = ["crash", "plunge", "record", "fed", "rate cut", "default",
                 "crisis", "surge", "ban", "tariff", "sanction", "bailout",
                 "recession"]
RATING_MILD = ["rises", "falls", "beats", "misses", "warns", "cuts", "hikes",
               "ipo", "deal", "probe"]


def heuristic_rating(text):
    score = 2
    low = text.lower()
    score += 2 * sum(1 for w in RATING_STRONG if w in low)
    score += 1 * sum(1 for w in RATING_MILD if w in low)
    return max(1, min(5, score))


def condense_text(text, max_chars=220, max_sentences=2):
    """Condense extracted text to the first 1-2 sentences, truncated."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    out = " ".join(sentences[:max_sentences]).strip()
    if len(out) > max_chars:
        out = out[:max_chars - 3].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    return out


def _publisher_link(cand, fallback):
    """The link to publish for one story: the publisher URL when it can be
    recovered, else whatever the source handed us.

    attach_article_texts resolves only its extraction window (the top
    ARTICLE_EXTRACT_TOP_N candidates), but the model picks from the whole
    ranked list, so a published story often sits outside that window and has
    no resolved_url. Resolve it here, on demand, for the handful of stories
    that are actually published instead of fetching a URL for all 25
    candidates in every category — which is also what triggers Google's
    rate limiting.
    """
    if cand.get("resolved_url"):
        return cand["resolved_url"]
    if cand.get("link"):
        url = resolve_article_url(cand["link"])
        if url:
            return url
    return fallback


def heuristic_summarize(candidates, top_n=DEFAULT_TOP_N, kind="role"):
    """Fallback: top N by the ranked order. Bullets come from the best
    available text (extracted article content, else cleaned RSS summary) —
    never the title. Each item links to the publisher URL, resolved on
    demand when the story sits outside the extraction window, else to the
    Google News link.
    Publisher diversity is a preference, not a cap: when enough distinct
    publishers exist to fill the slots, a second story from an already-used
    outlet is skipped in favour of the next distinct one; a beat one outlet
    legitimately dominates still fills from it."""
    picked = []
    used_sources = set()
    distinct = {normalize_source(c.get("source")) for c in candidates}
    prefer_distinct = len(distinct) >= top_n
    for item in candidates:
        if len(picked) >= top_n:
            break
        src = normalize_source(item.get("source"))
        if prefer_distinct and src and src in used_sources:
            continue
        picked.append(item)
        used_sources.add(src)
    if len(picked) < min(top_n, len(candidates)):
        picked = list(candidates[:top_n])
    out = []
    for item in picked:
        if item.get("content"):
            bullets = [condense_text(item["content"])]
        elif item["summary"]:
            summary = item["summary"]
            bullets = [summary[:197] + "..." if len(summary) > 200 else summary]
        else:
            bullets = ["Summary not available."]
        out.append({
            "title": item["title"],
            "url": _published_link(_publisher_link(item, item["link"])),
            "source": item["source"],
            "published": item["published"],
            "bullets": bullets,
            "rating": heuristic_rating(
                item["title"] + " " + (item.get("content") or item["summary"])),
            "indicators": heuristic_indicators(
                item["title"] + " " + (item.get("content") or item["summary"]),
                kind=kind),
            "reason": "Heuristic rating (no AI summary).",
            "read_time": item.get("read_time"),
        })
    return out


GEMINI_PROMPT = """You are a financial news analyst. Below are candidate news items for the category "{label}". Each candidate includes the article content (extracted full text where available, otherwise the RSS snippet).

Pick the {n} most important stories for a finance professional. For each, write exactly 2 bullet points, assign an importance rating from 1 (minor) to 5 (market-moving), and score 3 directional indicators on a -2 to +2 integer scale (-2 strong negative, -1 negative, 0 neutral/unrelated, +1 positive, +2 strong positive):
- "market": directional impact on financial markets, risk assets, valuations, or credit.
- "ai_dev": directional impact on AI technical progress, capability, tooling, or ecosystem momentum.
- "ai_econ": directional signal for AI economics & monetization (revenue, ROI, margins, capex sustainability, financing health vs. bubble/funding crunch/margin pressure).

When two candidates are of comparable importance, prefer a different publisher over a second story from one you have already chosen — this is a tie-breaker only, never a reason to drop a genuinely more important story.

The bullet points MUST be digested from the provided article content: capture key facts, numbers, and implications for investors. They must add value beyond the headline — NEVER merely rephrase or restate the title. Each bullet should be one to two full sentences (roughly 25-40 words): substantive enough to stand on its own, but no padding or repetition.

Return STRICT JSON only: an array of exactly {n} objects, each with keys:
"title" (string), "url" (string, use the item's link), "source" (string),
"published" (string), "bullets" (array of exactly 2 bullet strings),
"rating" (integer 1-5), "reason" (one short phrase justifying the rating),
"indicators" (object with integer keys "market", "ai_dev", "ai_econ" each -2 to +2).

Candidate items:
{items}
"""


LAUNCHES_PROMPT = """You are an AI product, tooling, and research analyst. Below are candidate news items for the category "{label}". Each candidate includes the article content (extracted full text where available, otherwise the RSS snippet).

Pick the {n} most important NEW AI launches, product or feature releases, developer tools, open-source drops, or research breakthroughs. Strongly prioritize concrete releases (e.g., new models, computer-use/voice/coding agents, developer tools/languages/APIs, notable research breakthroughs) and deprioritize or skip pure stock-price moves, IPO/index-inclusion chatter, fundraising rumors, earnings commentary, or lawsuits unless directly tied to a major product or model launch.

Pick {n} DISTINCT announcements or topics — NEVER pick two articles covering the same launch. When two candidates cover the same announcement or are of comparable importance, prefer the primary announcement or a different publisher as a tie-breaker.

For each selected item, write exactly 2 bullet points, assign an importance rating from 1 (minor) to 5 (major release/breakthrough), and score 3 directional indicators on a -2 to +2 integer scale (-2 strong negative, -1 negative, 0 neutral/unrelated, +1 positive, +2 strong positive):
- "market": directional impact on financial markets, risk assets, valuations, or credit.
- "ai_dev": directional impact on AI technical progress, capability, tooling, or ecosystem momentum.
- "ai_econ": directional signal for AI economics & monetization (revenue, ROI, margins, capex sustainability, financing health vs. bubble/funding crunch/margin pressure).

The bullet points MUST be digested from the provided article content: capture concrete capabilities, availability/pricing, benchmarks, and practical implications. They must add value beyond the headline — NEVER merely rephrase or restate the title. Each bullet should be one to two full sentences (roughly 25-40 words): substantive enough to stand on its own, but no padding or repetition.

Return STRICT JSON only: an array of exactly {n} objects, each with keys:
"title" (string), "url" (string, use the item's link), "source" (string),
"published" (string), "bullets" (array of exactly 2 bullet strings),
"rating" (integer 1-5), "reason" (one short phrase justifying the rating),
"indicators" (object with integer keys "market", "ai_dev", "ai_econ" each -2 to +2).

Candidate items:
{items}
"""


def _title_key(title, source=None):
    """Normalised title for matching a model's echo back to its candidate.

    Google News titles carry a " - Publisher" suffix that the model drops, so
    strip it first (only when it really is the item's own source, since a
    headline may legitimately contain a dash). Then drop apostrophes outright
    rather than turning them into a separator, or "Intel's" becomes "intel s"
    and stops matching the "Intels" the model returned.
    """
    text = str(title or "")
    suffix = f" - {source}"
    if source and text.lower().endswith(suffix.lower()):
        text = text[: -len(suffix)]
    text = text.lower().replace("'", "").replace("\u2019", "")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def gemini_summarize(category, candidates, top_n=DEFAULT_TOP_N):
    """One Gemini call per category. Raises on any failure."""
    lines = []
    for i, item in enumerate(candidates, 1):
        content = (item.get("content") or item["summary"])[:2500]
        lines.append(
            f"{i}. {item['title']}\n"
            f"   Source: {item['source']} | Date: {item['published']}\n"
            f"   Link: {item['link']}\n"
            f"   Content: {content}"
        )
    template = LAUNCHES_PROMPT if category.get("id") == "ai-launches" else GEMINI_PROMPT
    prompt = template.format(label=category["label"], n=top_n,
                             items="\n".join(lines))
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "response_mime_type": "application/json",
            "temperature": 0.2,
        },
    }
    data = gemini_generate(payload)
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    if not isinstance(parsed, list):
        raise ValueError("Gemini response is not a JSON array")

    # Map candidates by link/url so we can carry over the extracted full-article
    # reading time (set in attach_article_texts) — the AI response only gives
    # title/url/bullets/rating. Candidates use "link"; the AI echoes it as "url".
    # The same lookup also decides the published link: the candidate's resolved
    # publisher URL beats the URL the AI echoed back (an unverified copy of its
    # own input), for the same reason the reading time is taken from the
    # candidate rather than from the response.
    # The model does not always echo the URL byte-for-byte (it rewrites titles
    # the same way), and a miss used to publish the echo verbatim — which is an
    # unverified URL, and the raw Google News one when it missed. Fall back to
    # the title, normalised so punctuation and apostrophe mangling still match.
    cand_by_url = {c.get("link") or c.get("url"): c for c in candidates}
    # Index each candidate under both title forms, with the " - Publisher"
    # suffix and without it: the model usually drops the suffix but not always.
    cand_by_title = {}
    for c in candidates:
        for key in (_title_key(c.get("title")),
                    _title_key(c.get("title"), c.get("source"))):
            if key:
                cand_by_title.setdefault(key, c)

    out = []
    for entry in parsed[:top_n]:
        bullets = entry.get("bullets") or []
        if isinstance(bullets, str):
            bullets = [bullets]
        bullets = [str(b) for b in bullets][:2] or ["Summary not available."]
        try:
            rating = int(entry.get("rating", 3))
        except (TypeError, ValueError):
            rating = 3
        entry_url = str(entry.get("url", ""))
        entry_title = entry.get("title")
        cand = (cand_by_url.get(entry_url)
                or cand_by_title.get(_title_key(entry_title, entry.get("source")))
                or cand_by_title.get(_title_key(entry_title)) or {})
        out.append({
            "title": str(entry.get("title", "")),
            "url": _published_link(_publisher_link(cand, entry_url)),
            "source": str(entry.get("source", "")),
            "published": str(entry.get("published", "")),
            "bullets": bullets,
            "rating": max(1, min(5, rating)),
            "indicators": parse_indicators(
                entry.get("indicators"),
                fallback_text=" ".join([str(entry.get("title", ""))] + bullets),
                kind=category.get("kind", "role")),
            "reason": str(entry.get("reason", "")),
            "read_time": cand.get("read_time"),
        })
    if not out:
        raise ValueError("Gemini returned no usable items")
    return out


AI_SUMMARIES = {"ok": 0, "heuristic": 0}


def summarize_category(category, candidates):
    top_n = category.get("top_n", DEFAULT_TOP_N)
    if not candidates:
        log.warning("No candidates for %s", category["label"])
        return []
    if GEMINI_API_KEY:
        try:
            log.info("Summarizing with Gemini: %s", category["label"])
            out = gemini_summarize(category, candidates, top_n)
        except Exception as exc:
            log.warning("Gemini failed for %s (%s); using heuristic fallback",
                        category["label"], exc)
            AI_SUMMARIES["heuristic"] += 1
            out = heuristic_summarize(candidates, top_n, kind=category.get("kind", "role"))
        else:
            AI_SUMMARIES["ok"] += 1
    else:
        log.info("No GEMINI_API_KEY; heuristic summary: %s", category["label"])
        AI_SUMMARIES["heuristic"] += 1
        out = heuristic_summarize(candidates, top_n, kind=category.get("kind", "role"))
    # Reading-time chip: prefer the FULL-article estimate (set in
    # attach_article_texts); fall back to the digest length when the article
    # text wasn't extractable.
    for it in out:
        if not it.get("read_time"):
            it["read_time"] = read_time_minutes(it.get("title", ""),
                                                *it.get("bullets", []))
    return out


# ---------------------------------------------------------------------------
# Market indicators
# ---------------------------------------------------------------------------

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def short_date(year, month, day, with_year=False):
    """Short, locale-independent date label, e.g. 'Jul 15' or "Jul 15 '25"."""
    s = f"{_MONTHS[month - 1]} {day}"
    return f"{s} '{year % 100:02d}" if with_year else s


def fetch_fred_2y():
    """US 2Y yield from FRED csv (no API key needed)."""
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS2"
    resp = requests.get(url, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    lines = [l for l in resp.text.strip().splitlines() if l][1:]  # skip header
    points = []  # (label, value)
    for line in lines:
        parts = line.split(",")
        if len(parts) == 2 and parts[1] not in ("", "."):
            try:
                y, m, d = (int(x) for x in parts[0].split("-"))
                points.append((short_date(y, m, d, with_year=True), float(parts[1])))
            except ValueError:
                continue
    if not points:
        raise ValueError("no data in FRED csv")
    points = points[-CHART_MAX_POINTS:]
    labels = [p[0] for p in points]
    closes = [p[1] for p in points]
    last = closes[-1]
    prev = closes[-2] if len(closes) > 1 else None
    change_bp = round((last - prev) * 100, 1) if prev is not None else None
    return {"last": last, "change_bp": change_bp, "closes": closes,
            "labels": labels}


def _yf_history(ticker, period="10y"):
    """yfinance daily history with a short retry for SQLite lock contention.

    On a cold CI runner yfinance lazily creates its tz/cookie SQLite caches on
    first use, so parallel workers hit "sqlite3.OperationalError: database is
    locked" — which the indicator try/except turned into silent nulls for
    S&P 500 and Dow Jones. The first call is warmed up single-threaded in
    fetch_indicators(); this retry absorbs any residual contention. Other
    errors still fail immediately."""
    import yfinance as yf
    for attempt in range(3):
        try:
            return yf.Ticker(ticker).history(period=period)
        except Exception as exc:
            if "database is locked" not in str(exc).lower() or attempt == 2:
                raise
            time.sleep(0.5 * (attempt + 1))


def fetch_indicator(item):
    """Fetch one indicator. Returns a dict; failures yield status n/a."""
    result = {
        "label": item["label"],
        "kind": item["kind"],
        "last": None,
        "change": None,      # % for prices
        "change_bp": None,   # bp for yields
        "closes": [],
        "labels": [],
    }
    try:
        if item.get("fred"):
            result.update(fetch_fred_2y())
            return result
        hist = _yf_history(item["ticker"])
        if hist is None or hist.empty:
            raise ValueError("empty history")
        series = hist["Close"].dropna()
        series = series[-CHART_MAX_POINTS:]
        if series.empty:
            raise ValueError("no closes")
        closes = [round(float(c) * item.get("mult", 1), 4)
                  for c in series.tolist()]
        labels = [short_date(ts.year, ts.month, ts.day, with_year=True)
                  for ts in series.index]
        result["closes"] = closes
        result["labels"] = labels
        result["last"] = closes[-1]
        if len(closes) > 1 and closes[-2]:
            prev = closes[-2]
            if item["kind"] == "yield":
                result["change_bp"] = round((closes[-1] - prev) * 100, 1)
            else:
                result["change"] = round((closes[-1] - prev) / prev * 100, 2)
        return result
    except Exception as exc:
        # yfinance can rate-limit (HTTP 429); failures must be non-fatal.
        log.warning("Indicator failed: %s (%s): %s",
                    item["label"], item["ticker"], exc)
        return result


def fetch_indicators():
    # The first yfinance call must run single-threaded, before any pool is
    # created: a fresh runner has no yfinance SQLite caches yet, and eight
    # workers initializing them at once lose with "database is locked" (this
    # silently zeroed S&P 500 and Dow Jones in CI). Fetch the first real
    # yfinance item alone and reuse that result in the group loop, so no
    # extra request is made; the rest of each group stays concurrent.
    warm_item = None
    for group in INDICATOR_GROUPS:
        warm_item = next((i for i in group["items"] if not i.get("fred")), None)
        if warm_item is not None:
            break
    prefetched = {}
    if warm_item is not None:
        prefetched[warm_item["label"]] = fetch_indicator(warm_item)

    groups = []
    for group in INDICATOR_GROUPS:
        log.info("Fetching indicators: %s", group["name"])
        results = {item["label"]: prefetched[item["label"]]
                   for item in group["items"] if item["label"] in prefetched}
        pending = [item for item in group["items"]
                   if item["label"] not in prefetched]
        if pending:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = {pool.submit(fetch_indicator, item): item
                           for item in pending}
                for fut in as_completed(futures):
                    item = futures[fut]
                    results[item["label"]] = fut.result()
        groups.append({
            "name": group["name"],
            "items": [results[i["label"]] for i in group["items"]],
        })
    return groups


def build_snapshot(groups):
    """Snapshot ticker items for the page header: list of {"text", "cls"}
    where cls is pos/neg/flat based on the daily change sign."""
    wanted = {"S&P 500": "S&P", "Nasdaq": "Nasdaq", "Hang Seng": "HSI",
              "US 10Y": "US10Y", "USD/HKD": "USD/HKD", "HKD/CNY": "HKD/CNY",
              "JPY/HKD (¥100)": "JPY/HKD(¥100)", "Gold": "Gold", "Bitcoin": "BTC"}
    parts = []
    for group in groups:
        for item in group["items"]:
            short = wanted.get(item["label"])
            if not short:
                continue
            if item["kind"] == "yield" and item["last"] is not None:
                text = f"{short} {item['last']:.2f}%"
                chg = item["change_bp"]
            elif item["change"] is not None:
                text = f"{short} {item['change']:+.1f}%"
                chg = item["change"]
            elif item["last"] is not None:
                text = f"{short} {item['last']:,.1f}"
                chg = None
            else:
                continue
            if chg is None or round(chg, 1) == 0:
                cls = "flat"
            else:
                cls = "pos" if chg > 0 else "neg"
            # Arrow follows the DAILY change (same direction/color as the %
            # text) so the ticker reads consistently — no 1-month trend that
            # can contradict today's move. (1-month info lives on the hero
            # sparklines and the Markets card chips instead.)
            m1 = {"pos": "up", "neg": "down", "flat": "flat"}[cls]
            parts.append({"text": text, "cls": cls, "m1": m1})
    return parts


def write_indicators_json(groups, generated_at):
    """Full indicator history (up to 10y) for the Markets tab. Written fresh
    on every run so the tab always shows the latest data; the file is
    replaced, not appended, so repo size stays bounded once 10y fills in."""
    payload = {
        "generated_at": generated_at,
        "groups": [
            {
                "name": group["name"],
                "items": [
                    {
                        "label": item["label"],
                        "kind": item["kind"],
                        "last": item["last"],
                        "change": item["change"],
                        "change_bp": item["change_bp"],
                        "closes": item["closes"],
                        "labels": item["labels"],
                    }
                    for item in group["items"]
                ],
            }
            for group in groups
        ],
    }
    path = DATA_DIR / "indicators.json"
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False),
                    encoding="utf-8")
    log.info("Wrote %s", path)


def indicator_summary(groups):
    """Per-day JSON keeps only the headline numbers (no 10y closes/labels —
    those live in data/indicators.json for the Markets tab)."""
    return [
        {
            "name": group["name"],
            "items": [
                {
                    "label": item["label"],
                    "kind": item["kind"],
                    "last": item["last"],
                    "change": item["change"],
                    "change_bp": item["change_bp"],
                }
                for item in group["items"]
            ],
        }
        for group in groups
    ]


# ---------------------------------------------------------------------------
# "What changed" helpers: NEW story tags and the hero snapshot card.
# ---------------------------------------------------------------------------

def load_day_titles(page_date_str, offset):
    """Normalized titles from exactly ONE previous daily brief (offset days
    back). Used to tag today's stories as NEW (absent from yesterday's brief)."""
    titles = set()
    try:
        base = datetime.strptime(page_date_str, "%Y-%m-%d")
    except ValueError:
        return titles
    day = (base - timedelta(days=offset)).strftime("%Y-%m-%d")
    path = DATA_DIR / f"{day}.json"
    if not path.exists():
        return titles
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return titles
    for cat in data.get("categories", []):
        for item in cat.get("items", []):
            key = normalize_title(item.get("title", ""))
            if key:
                titles.add(key)
    return titles


def load_day_indicators(page_date_str, offset=1):
    """label -> {"last", "kind"} from a previous day's brief (for the
    "Δ vs yesterday" deltas on the hero card)."""
    try:
        base = datetime.strptime(page_date_str, "%Y-%m-%d")
    except ValueError:
        return {}
    day = (base - timedelta(days=offset)).strftime("%Y-%m-%d")
    path = DATA_DIR / f"{day}.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for gr in data.get("indicator_groups", []):
        for it in gr.get("items", []):
            out[it.get("label")] = {
                "last": it.get("last"),
                "kind": it.get("kind"),
            }
    return out


# Hero card instruments: (indicator label, short display name).
HERO_ITEMS = [
    ("S&P 500", "S&P 500"), ("Nasdaq", "Nasdaq"), ("Hang Seng", "HSI"),
    ("US 10Y", "US10Y"), ("USD/HKD", "USD/HKD"), ("HKD/CNY", "HKD/CNY"),
    ("JPY/HKD (¥100)", "JPY/HKD"), ("Gold", "Gold"), ("Bitcoin", "BTC"),
]


def build_sparkline(closes, width=100, height=32):
    """SVG polyline path for a ~1-month sparkline. Returns None if too short."""
    if len(closes) < 2:
        return None
    lo, hi = min(closes), max(closes)
    span = (hi - lo) or 1.0
    n = len(closes)
    pts = []
    for i, c in enumerate(closes):
        x = round(i / (n - 1) * (width - 2) + 1, 1)
        y = round(height - 2 - (c - lo) / span * (height - 4), 1)
        pts.append(f"{x},{y}")
    return "M" + " L".join(pts)


def build_hero(groups, prev_indicators):
    """Structured at-a-glance data for the daily-page snapshot card."""
    by_label = {}
    for gr in groups:
        for it in gr["items"]:
            by_label[it["label"]] = it
    hero = []
    for label, short in HERO_ITEMS:
        item = by_label.get(label)
        if not item or item.get("last") is None:
            continue
        kind = item["kind"]
        last = item["last"]
        chg = item.get("change_bp") if kind == "yield" else item.get("change")
        # Delta vs yesterday's brief (bp for yields, % for prices).
        delta = None
        prev = prev_indicators.get(label)
        if prev and prev.get("last") is not None and prev["last"]:
            if kind == "yield":
                delta = round((last - prev["last"]) * 100, 1)
            else:
                delta = round((last - prev["last"]) / prev["last"] * 100, 2)
        if kind == "yield":
            last_display = f"{last:,.2f}%"
            chg_display = (f"{chg:+.1f} bp" if chg is not None else "—")
            delta_display = (f"{delta:+.1f} bp" if delta is not None else None)
        else:
            last_display = f"{last:,.2f}"
            chg_display = (f"{chg:+.2f}%" if chg is not None else "—")
            delta_display = (f"{delta:+.2f}%" if delta is not None else None)
        closes = (item.get("closes") or [])[-30:]
        m1 = None
        if len(closes) >= 22 and closes[-22]:
            m1_chg = (closes[-1] - closes[-22]) / closes[-22]
            m1 = ("up" if m1_chg > 0.001
                  else "down" if m1_chg < -0.001 else "flat")
        if chg is None or round(chg, 1) == 0:
            cls = "flat"
        else:
            cls = "pos" if chg > 0 else "neg"
        hero.append({
            "short": short,
            "label": label,
            "kind": kind,
            "last_display": last_display,
            "chg_display": chg_display,
            "chg": chg,
            "cls": cls,
            "delta": delta,
            "delta_display": delta_display,
            "spark": build_sparkline(closes),
            "m1": m1,
        })
    return hero


# ---------------------------------------------------------------------------
# Analytics (blog digest) & Repo Radar (GitHub trending) tabs
# ---------------------------------------------------------------------------

ANALYTICS_SOURCES_PATH = ROOT / "analytics_sources.md"
ANALYTICS_STATE_PATH = DATA_DIR / "analytics_state.json"
ANALYTICS_DATA_PATH = DATA_DIR / "analytics.json"
ANALYTICS_HISTORY_PATH = DATA_DIR / "analytics_history.json"
REPO_RADAR_CONFIG_PATH = ROOT / "repo_radar.md"
REPO_RADAR_DATA_PATH = DATA_DIR / "repo_radar.json"
REPO_RADAR_HISTORY_PATH = DATA_DIR / "repo_radar_history.json"
SEARCH_INDEX_PATH = DATA_DIR / "search_index.json"

ANALYTICS_DAILY_MAX = 5               # max posts shown per day (top-N by importance)
ANALYTICS_BACKLOG_MAX_AGE_DAYS = 7    # carried-forward posts older than this are dropped
ANALYTICS_FETCH_WORKERS = 8
ANALYTICS_MAX_PER_FEED = 30    # recent entries considered per blog per run
ANALYTICS_EXTRACT_TOP_N = 8    # fresh posts per blog that get full-text extraction
ANALYTICS_MAX_NEW_TOTAL = 60   # global cap on fresh posts summarized in one run
ANALYTICS_MAX_PER_BLOG_CALL = 10  # token safeguard: cap posts sent per AI call

REPO_RADAR_DAYS = 30           # repos created within the last N days
REPO_RADAR_MIN_STARS = 50
REPO_RADAR_PER_TOPIC = 10
REPO_RADAR_PICK = 5
REPO_RADAR_TRENDSHIFT_MAX = 40   # cap on trendshift candidates enriched per run

# trendshift.io serves a client-rendered app; a browser-like UA avoids 403s.
TRENDSHIFT_URL = "https://trendshift.io/"
TRENDSHIFT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) "
                 "Chrome/124.0 Safari/537.36")

# Derivative suffixes stripped when grouping near-duplicate repos (clones /
# forks of the same project) so the radar doesn't show the whole family.
_REPO_SUFFIXES = ("-extended", "-easy", "-desktop", "-clone", "-deploy",
                  "-enhanced", "-improved", "-cracked", "-pro", "-ui",
                  "-web", "-app", "-desktop-app", "-ai")
REPO_RADAR_DEFAULT_TOPICS = [
    ("fintech", "fintech OR quant OR trading OR defi"),
    ("ai-llm", "llm OR ai-agent"),
    ("infra", "infrastructure OR devtools"),
]

GH_TOKEN = os.environ.get("GH_TOKEN", "").strip()


# --- Analytics: sources + feed discovery ------------------------------------

def load_analytics_sources():
    """Parse analytics_sources.md -> [(name, url)]. Lines must be
    '- Name — https://url' (em/en dash or spaced hyphen). Blank lines,
    comments (#), and table rows (|) are ignored. Missing file -> []."""
    sources = []
    try:
        lines = ANALYTICS_SOURCES_PATH.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("Analytics sources missing: %s", exc)
        return sources
    for line in lines:
        s = line.strip()
        if not s or s.startswith(("#", "|")):
            continue
        m = re.match(r"^-\s+(.+?)\s+[—-]\s+(\S+)\s*$", s)
        if m and m.group(2).startswith("http"):
            sources.append((m.group(1).strip(), m.group(2).strip()))
    return sources


_ALT_LINK_RE = re.compile(r"<link[^>]+rel=[\"']?alternate[\"']?[^>]*>", re.I)
_ALT_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.I)
_ALT_TYPE_RE = re.compile(r'type=["\']application/(rss|atom)\+xml["\']', re.I)


def _alternate_feed_urls(html, page_url):
    """Feed URLs advertised by <link rel=alternate type=...rss/atom> tags."""
    out = []
    for tag in _ALT_LINK_RE.findall(html or ""):
        if not _ALT_TYPE_RE.search(tag):
            continue
        m = _ALT_HREF_RE.search(tag)
        if m:
            out.append(urllib.parse.urljoin(page_url, m.group(1)))
    return out


def _check_feed_url(feed_url):
    """Return feed_url when it parses as a feed with entries, else None."""
    try:
        resp = requests.get(feed_url, timeout=HTTP_TIMEOUT,
                            headers={"User-Agent": BROWSER_UA})
        if not resp.ok:
            return None
        parsed = feedparser.parse(resp.content)
        return feed_url if getattr(parsed, "entries", None) else None
    except Exception:
        return None


def discover_feed(url):
    """Find a usable feed URL for a source page, or None. Order:
    1) the URL itself if it parses as a feed, 2) <link rel=alternate> tags
    advertised by the page, 3) conventional /feed, /rss, /atom.xml paths."""
    direct = _check_feed_url(url)
    if direct:
        return direct
    try:
        resp = requests.get(url, timeout=HTTP_TIMEOUT,
                            headers={"User-Agent": BROWSER_UA})
        if resp.ok:
            for alt in _alternate_feed_urls(resp.text, url):
                found = _check_feed_url(alt)
                if found:
                    return found
    except Exception:
        pass
    base = url.rstrip("/")
    for candidate in (base + "/feed", base + "/rss", base + "/atom.xml",
                      base + "/feed/"):
        found = _check_feed_url(candidate)
        if found:
            return found
    return None


def fetch_feed_entries(feed_url, max_items=ANALYTICS_MAX_PER_FEED):
    """Fetch one feed; up to max_items entries: title/link/summary/published/_ts."""
    try:
        resp = requests.get(feed_url, timeout=HTTP_TIMEOUT,
                            headers={"User-Agent": BROWSER_UA})
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
    except Exception as exc:
        log.warning("Feed fetch failed for %s: %s", feed_url, exc)
        return []
    items = []
    for entry in parsed.entries[:max_items]:
        ts = None
        p = getattr(entry, "published_parsed", None) or getattr(
            entry, "updated_parsed", None)
        if p:
            ts = calendar.timegm(p)
        items.append({
            "title": strip_html(getattr(entry, "title", "")),
            "link": getattr(entry, "link", "") or "",
            "summary": strip_html(getattr(entry, "summary", "") or ""),
            "published": (datetime.utcfromtimestamp(ts)
                          .strftime("%Y-%m-%d %H:%M UTC")) if ts else "",
            "_ts": ts or 0,
        })
    return items


def analytics_post_key(blog_name, post):
    """Stable per-post identity for never-repeat dedup: blog + link (or title)."""
    link = post.get("link") or ""
    if link:
        return f"{blog_name}|{link}"
    title = normalize_title(post.get("title", ""))
    return f"{blog_name}|{title}" if title else f"{blog_name}|{post.get('title','')}"


def _sanitize_post(post):
    """Drop bulky internal fields (article text) before persisting/rendering."""
    keys = ["_key", "blog", "title", "link", "summary", "published", "_ts",
            "preview", "bullets", "rating", "read_time"]
    return {k: post.get(k) for k in keys if k in post}


# --- Analytics: carry-forward backlog ----------------------------------------

def load_analytics_backlog():
    """Backlog of posts not yet shown, from docs/data/analytics_state.json.
    Missing/corrupt -> empty list."""
    try:
        data = json.loads(ANALYTICS_STATE_PATH.read_text(encoding="utf-8"))
        return [p for p in data.get("backlog", []) if isinstance(p, dict)]
    except Exception:
        return []


def save_analytics_backlog(backlog):
    """Persist the backlog. Non-fatal: a write failure loses the backlog for
    one run, not more."""
    try:
        ANALYTICS_STATE_PATH.write_text(
            json.dumps({"backlog": backlog}, indent=1, ensure_ascii=False),
            encoding="utf-8")
    except OSError as exc:
        log.warning("Could not write analytics backlog: %s", exc)


# --- Analytics: cumulative history ------------------------------------------

def update_analytics_history(page_date, generated_at, blogs_meta):
    """Append today's selected posts to the cumulative history file.

    The history is a durable, queryable record of every day's shown posts
    (title, link, bullets, rating, source, preview flag) — for future use
    (RAG, analysis). Newest first; re-running the same day overwrites that
    day's entry (idempotent). Zero-post days are recorded too, so a missing
    date means the pipeline didn't run, not that nothing was found."""
    days = []
    try:
        data = json.loads(ANALYTICS_HISTORY_PATH.read_text(encoding="utf-8"))
        days = data.get("days", []) if isinstance(data, dict) else []
    except Exception:
        days = []
    posts = []
    for blog in blogs_meta:
        posts.extend(blog.get("posts", []))
    days = [d for d in days if d.get("date") != page_date]
    days.insert(0, {"date": page_date, "generated_at": generated_at,
                    "posts": posts})
    days.sort(key=lambda d: d.get("date", ""), reverse=True)
    try:
        ANALYTICS_HISTORY_PATH.write_text(
            json.dumps({"days": days}, indent=1, ensure_ascii=False),
            encoding="utf-8")
    except OSError as exc:
        log.warning("Could not write analytics history: %s", exc)


# --- Repo Radar: cumulative history -----------------------------------------

def update_repo_radar_history(page_date, generated_at, repos):
    """Append today's selected repos to the cumulative history file, newest
    first; re-running the same day overwrites that day's entry. Zero-repo
    days are recorded too (a missing date means the pipeline didn't run)."""
    days = []
    try:
        data = json.loads(REPO_RADAR_HISTORY_PATH.read_text(encoding="utf-8"))
        days = data.get("days", []) if isinstance(data, dict) else []
    except Exception:
        days = []
    days = [d for d in days if d.get("date") != page_date]
    days.insert(0, {"date": page_date, "generated_at": generated_at,
                    "repos": repos})
    days.sort(key=lambda d: d.get("date", ""), reverse=True)
    try:
        REPO_RADAR_HISTORY_PATH.write_text(
            json.dumps({"days": days}, indent=1, ensure_ascii=False),
            encoding="utf-8")
    except OSError as exc:
        log.warning("Could not write repo radar history: %s", exc)


# Star tiers in page display order (top bucket first). Buckets are inclusive at
# the bottom: 20000+ / 10000-19999 / 5000-9999 / 1000-4999 / under 1000.
REPO_RADAR_STAR_TIERS = ("20k+", "10k-20k", "5k-10k", "1k-5k", "under-1k")


def _repo_star_tier(stars):
    """Bucket a star count into one of REPO_RADAR_STAR_TIERS."""
    try:
        n = int(stars)
    except (TypeError, ValueError):
        n = 0
    if n >= 20000:
        return "20k+"
    if n >= 10000:
        return "10k-20k"
    if n >= 5000:
        return "5k-10k"
    if n >= 1000:
        return "1k-5k"
    return "under-1k"


def _repo_category(repo):
    """A repo's category is its first keyword. Repos with no keyword at all
    fall into 'Uncategorised', so no card can escape the Category facet."""
    for kw in repo.get("keywords") or []:
        if kw:
            return str(kw)
    return "Uncategorised"


def _group_repos_by_category(repos):
    """Group a flat repo list by category, categories ordered by size then
    name (a day is only ~5 repos, so the biggest category leads)."""
    by_cat = {}
    for repo in repos:
        by_cat.setdefault(_repo_category(repo), []).append(repo)
    return [{"name": name, "repos": by_cat[name]}
            for name in sorted(by_cat,
                               key=lambda n: (-len(by_cat[n]), n))]


def build_repo_radar_context():
    """Read the repo radar history and build everything the page renders from:
    (history_days, categories, languages, star_tiers, total_repos).

    history_days is the per-day view model: a day keeps its repos grouped into
    one section per category, and every repo carries its normalised language
    and star tier so the template can emit the facet attributes. categories /
    languages / star_tiers are the aggregates behind the three selects; they
    cover the whole history rather than today only, because the page renders
    every day at once and the filters apply across all of them."""
    history_days = []
    try:
        data = json.loads(REPO_RADAR_HISTORY_PATH.read_text(encoding="utf-8"))
        raw_days = data.get("days", []) if isinstance(data, dict) else []
    except Exception:
        raw_days = []

    category_counts, language_counts, tier_counts = {}, {}, {}
    total_repos = 0
    for d in raw_days:
        items = []
        for repo in d.get("repos") or []:
            item = dict(repo)
            # "—" is the placeholder the card already shows for a repo with no
            # detected language; normalising here keeps the card, the chip and
            # the select's option value in agreement.
            item["language"] = repo.get("language") or "—"
            item["star_tier"] = _repo_star_tier(repo.get("stars"))
            items.append(item)
            category = _repo_category(repo)
            category_counts[category] = category_counts.get(category, 0) + 1
            language_counts[item["language"]] = \
                language_counts.get(item["language"], 0) + 1
            tier_counts[item["star_tier"]] = \
                tier_counts.get(item["star_tier"], 0) + 1
        total_repos += len(items)
        history_days.append({
            "date": d.get("date", ""),
            "generated_at": d.get("generated_at", ""),
            "repos": items,
            "repo_count": len(items),
            "categories": _group_repos_by_category(items),
        })

    categories = [{"name": name, "count": category_counts[name]}
                  for name in sorted(category_counts,
                                     key=lambda n: (-category_counts[n], n))]
    languages = [{"name": name, "count": language_counts[name]}
                 for name in sorted(language_counts,
                                    key=lambda n: (-language_counts[n], n))]
    # Tiers keep their display order (they are ordered buckets, not ranked by
    # count); an empty tier is left out so the select has no dead option.
    star_tiers = [{"name": tier, "count": tier_counts[tier]}
                  for tier in REPO_RADAR_STAR_TIERS if tier in tier_counts]
    return history_days, categories, languages, star_tiers, total_repos


def _group_posts_by_blog(posts):
    """Group a flat post list by blog, blogs ordered by best-rated post,
    posts within a blog ordered by rating desc."""
    by_blog = {}
    for post in posts:
        by_blog.setdefault(post.get("blog") or "Other", []).append(post)
    return [
        {"name": name,
         "posts": sorted(by_blog[name], key=lambda p: -(p.get("rating") or 0))}
        for name in sorted(by_blog,
                           key=lambda n: -max(p.get("rating", 0)
                                              for p in by_blog[n]))
    ]


def build_analytics_context():
    """Read the analytics history and build everything the page renders from:
    (history_days, sources, ratings, total_posts).

    history_days is the per-day view model. sources and ratings are the
    aggregates behind the Source / Importance selects; they cover the whole
    history rather than today only, because the page renders every day at once
    and the filters apply across all of them."""
    history_days = []
    try:
        data = json.loads(ANALYTICS_HISTORY_PATH.read_text(encoding="utf-8"))
        raw_days = data.get("days", []) if isinstance(data, dict) else []
    except Exception:
        raw_days = []

    source_counts, source_days, rating_counts = {}, {}, {}
    total_posts = 0
    for d in raw_days:
        posts = d.get("posts") or []
        total_posts += len(posts)
        seen_sources = set()
        for post in posts:
            # "Other" matches what _group_posts_by_blog does with a missing
            # blog name, so option values line up with the rendered desks.
            name = post.get("blog") or "Other"
            source_counts[name] = source_counts.get(name, 0) + 1
            seen_sources.add(name)
            rating = post.get("rating")
            if rating is not None:
                rating_counts[rating] = rating_counts.get(rating, 0) + 1
        for name in seen_sources:
            source_days[name] = source_days.get(name, 0) + 1
        history_days.append({
            "date": d.get("date", ""),
            "generated_at": d.get("generated_at", ""),
            "blogs": _group_posts_by_blog(posts),
            "post_count": len(posts),
        })

    sources = [{"name": name, "count": source_counts[name],
                "days": source_days.get(name, 0)}
               for name in sorted(source_counts,
                                  key=lambda n: (-source_counts[n], n))]
    ratings = [{"rating": r, "count": rating_counts[r]}
               for r in sorted(rating_counts, reverse=True)]
    return history_days, sources, ratings, total_posts


# ---------------------------------------------------------------------------
# Search index (keyword + semantic embeddings) for the Search page
# ---------------------------------------------------------------------------

SEARCH_INDEX_VERSION = 3   # bump = re-embed all items (embed input/format changed)

# Embeddings are stored 768-dim (Matryoshka truncation of gemini-embedding-001)
# and quantized to int8 + base64. Writing 3072-dim floats as JSON cost ~42 KB
# per item, which drove the index past GitHub's 100 MB per-file push limit on
# 2026-09-30 and silently blocked every subsequent brief. At ~1.9 KB per item
# the index now grows ~0.08 MB/day instead of ~1.95 MB/day.
SEARCH_EMBED_DIM = 768
# batchEmbedContents caps the number of requests per call; the first run after
# a version bump re-embeds the whole index, which is far more than one batch.
SEARCH_EMBED_BATCH = 50
# Retries per batch, and how many batches may fail back-to-back before the
# phase is abandoned. The embedding quota is finite (~1000 embeddings/day was
# observed on 2026-10-01), so a full re-embed cannot finish in one run; giving
# up early beats grinding through every remaining batch. Unembedded items are
# picked up by the next run, so the index fills in over subsequent days.
SEARCH_EMBED_ATTEMPTS = 3
SEARCH_EMBED_MAX_FAILED_BATCHES = 3
# Byte budget for the committed index. It is trimmed oldest-first, so the file
# plateaus instead of growing without bound (the previous 50k-item cap would
# have allowed a multi-GB file and never protected the push). 16 MB keeps
# roughly seven months of history and stays loadable on a phone.
SEARCH_INDEX_MAX_BYTES = 16 * 1024 * 1024
# --check fails above this, well clear of GitHub's hard 100 MB reject.
SEARCH_INDEX_HARD_LIMIT = 60 * 1024 * 1024
# A single item this big is not real content (real ones are ~2 KB); dropping
# such an item keeps the byte budget provably reachable instead of letting one
# pathological item crowd out — or, worse, clear — the whole index.
SEARCH_ITEM_MAX_BYTES = 1024 * 1024


def embed_texts(texts):
    """Batch-embed a list of strings with Gemini's embedding model, using the
    server-side key. Returns a list of vectors aligned with `texts`, with None
    where a batch failed (caller decides whether to degrade to keyword-only).
    Chunked because batchEmbedContents rejects oversized batches."""
    if not GEMINI_API_KEY:
        raise RuntimeError("No GEMINI_API_KEY for embeddings")
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_EMBED_MODEL}:batchEmbedContents?key={GEMINI_API_KEY}")
    out, consecutive = [], 0
    for start in range(0, len(texts), SEARCH_EMBED_BATCH):
        chunk = texts[start:start + SEARCH_EMBED_BATCH]
        vals, reason = [], "no attempt made"
        for attempt in range(SEARCH_EMBED_ATTEMPTS):
            payload = {"requests": [
                {"model": f"models/{GEMINI_EMBED_MODEL}",
                 "content": {"parts": [{"text": t}]},
                 "outputDimensionality": SEARCH_EMBED_DIM}
                for t in chunk]}
            try:
                resp = requests.post(url, json=payload, headers={}, timeout=120)
            except Exception as exc:
                resp, reason = None, f"request error: {exc}"

            if resp is not None:
                if resp.status_code >= 400:
                    # 429 (rate/quota) and 5xx are worth another try; anything
                    # else will not improve by asking again.
                    reason = f"HTTP {resp.status_code}"
                    if resp.status_code != 429 and resp.status_code < 500:
                        log.warning("Search: embed batch %d-%d %s",
                                    start, start + len(chunk), reason)
                        break
                else:
                    try:
                        body = resp.json()
                    except Exception:
                        body = {}
                    # Alignment is positional: never let a longer-than-asked
                    # response shift every later item's vector.
                    vals = [e.get("values") or []
                            for e in (body.get("embeddings") or [])][:len(chunk)]
                    if len(vals) == len(chunk) and all(vals):
                        break
                    # A 200 carrying a short or empty embeddings list happens
                    # once the quota is spent. Silently padding with None here
                    # is what stranded 923 of 1923 items on the 2026-10-01 run.
                    reason = (f"HTTP 200 with {len(vals)}/{len(chunk)} vectors: "
                              f"{str(body)[:120]}")
                    vals = []
            log.warning("Search: embed batch %d-%d attempt %d/%d failed (%s)",
                        start, start + len(chunk), attempt + 1,
                        SEARCH_EMBED_ATTEMPTS, reason)
            time.sleep(min(5 * 2 ** attempt, 60))
        ok = len(vals) == len(chunk) and all(vals)
        out.extend(vals + [None] * (len(chunk) - len(vals)))
        consecutive = 0 if ok else consecutive + 1
        if not ok:
            log.warning("Search: batch %d-%d gave up after %d attempt(s) (%s)",
                        start, start + len(chunk), SEARCH_EMBED_ATTEMPTS, reason)
        if consecutive >= SEARCH_EMBED_MAX_FAILED_BATCHES:
            remaining = len(texts) - (start + len(chunk))
            log.warning("Search: %d consecutive batches failed; abandoning the "
                        "embedding phase with %d item(s) left unembedded — "
                        "these are retried on the next run",
                        consecutive, remaining)
            out.extend([None] * remaining)
            break
    return out


def quantize_embedding(vec):
    """int8 + base64 for one embedding vector. Cosine similarity is
    scale-invariant, so each vector is scaled by its own max-abs component and
    the scale never needs storing (the client rescales implicitly)."""
    if not vec:
        return None
    peak = max(abs(x) for x in vec) or 1.0
    scale = 127.0 / peak
    raw = bytes((max(-127, min(127, int(round(x * scale)))) & 0xFF) for x in vec)
    return base64.b64encode(raw).decode("ascii")


def serialize_search_index(items):
    return json.dumps({"version": SEARCH_INDEX_VERSION, "items": items},
                      indent=1, ensure_ascii=False)


def write_search_index(items):
    """Write the index atomically: a crash mid-write would otherwise leave
    invalid JSON, and the next run treats an unreadable index as empty —
    silently discarding the whole search history."""
    tmp = SEARCH_INDEX_PATH.with_name(SEARCH_INDEX_PATH.name + ".tmp")
    tmp.write_text(serialize_search_index(items), encoding="utf-8")
    os.replace(tmp, SEARCH_INDEX_PATH)


def trim_search_index(items, max_bytes=None):
    """Keep the newest items that fit the byte budget.

    Sized in UTF-8 bytes, not characters: non-ASCII text runs to 3-4 bytes per
    character, so a character count would let the file overshoot by ~4x. Items
    that cannot fit are skipped rather than ending the walk, so a single huge
    item never discards the history behind it, and the list is append-ordered
    so whichever of the oldest survivors do not fit are shed from the front.
    """
    budget = SEARCH_INDEX_MAX_BYTES if max_bytes is None else max_bytes
    kept, used = [], 128   # leave room for the JSON envelope
    for it in reversed(items):
        size = len(json.dumps(it, ensure_ascii=False).encode("utf-8")) + 2
        if size > SEARCH_ITEM_MAX_BYTES or used + size > budget:
            continue
        used += size
        kept.append(it)
    kept.reverse()
    # The greedy pass measures compact JSON, which understates the indented
    # envelope; shed the remainder proportionally until the real serialization
    # fits. Items are capped at SEARCH_ITEM_MAX_BYTES, so this converges.
    for _ in range(8):
        body = serialize_search_index(kept).encode("utf-8")
        if len(body) <= budget or not kept:
            break
        excess = len(body) - budget
        drop = max(1, int(len(kept) * excess / len(body)) + 1)
        kept = kept[drop:]
    return kept


def search_item(text, kind, date, title, url, source, rating):
    """One normalized entry for the search index."""
    return {
        "kind": kind,          # news | analytics | repo
        "date": date,
        "title": title,
        "url": url,
        "source": source,
        "rating": rating,
        "text": text,          # searchable body (bullets/one-liner/etc.)
    }


def build_search_index(page_date, news, analytics_blogs, repos):
    """Append this day's items (news + analytics + repos) to the search index,
    deduped by (kind, url). Returns the items added this run. Non-fatal: on
    any failure the index is left as-is and search falls back to keyword-only."""
    items = []
    for cat in news:
        for it in cat["items"]:
            body = " ".join(it.get("bullets") or [])
            items.append(search_item(
                body or it.get("title", ""), "news", page_date,
                it.get("title", ""), it.get("url", ""),
                it.get("source", ""), it.get("rating", 0)))
    for blog in analytics_blogs:
        for p in blog.get("posts", []):
            body = " ".join(p.get("bullets") or [])
            items.append(search_item(
                body or p.get("title", ""), "analytics", page_date,
                p.get("title", ""), p.get("link", ""),
                p.get("blog", ""), p.get("rating", 0)))
    for r in repos:
        body = " ".join(r.get("bullets") or []) + " " + (r.get("one_liner") or "")
        items.append(search_item(
            body.strip() or r.get("name", ""), "repo", page_date,
            r.get("name", ""), r.get("url", ""),
            r.get("language", ""), 0))
    if not items:
        return []

    # Load existing index, dedupe by (kind, url).
    existing = []
    try:
        data = json.loads(SEARCH_INDEX_PATH.read_text(encoding="utf-8"))
        existing = data.get("items", []) if isinstance(data, dict) else []
    except Exception:
        existing = []
    seen = {(i.get("kind"), i.get("url")) for i in existing}
    new_items = [i for i in items if (i.get("kind"), i.get("url")) not in seen]

    # Embed anything lacking an embedding OR carrying an embedding from a
    # previous embed format (version bump forces a full re-embed, so semantic
    # search always uses the current input format).
    # Stale vectors are stripped up front: they are the wrong dimension, and
    # dropping them keeps the index small even if re-embedding fails. Items are
    # retried on later runs because embed_ver is only stamped on success.
    for i in existing:
        if i.get("embed_ver") != SEARCH_INDEX_VERSION:
            i["embedding"] = None

    # Embed newest-first: when a run is cut short (rate limit, quota) the
    # recent items — the ones actually being searched — are the ones that get
    # done. The index itself stays append-ordered for trim_search_index().
    to_embed = [i for i in reversed(existing + new_items)
                if not i.get("embedding")]
    if to_embed:
        # Everything that can raise lives inside this try: the caller treats
        # the search index as non-fatal, so an escaped exception here would
        # take the whole daily brief down with it.
        try:
            texts = [f"{i['title']}\n{i['text']}\nSource: {i.get('source','')}"
                     for i in to_embed]
            vectors = embed_texts(texts)
            done = 0
            for i, v in zip(to_embed, vectors):
                if v and len(v) == SEARCH_EMBED_DIM:
                    i["embedding"] = quantize_embedding(v)
                    i["embed_ver"] = SEARCH_INDEX_VERSION
                    done += 1
                elif v:
                    log.warning("Search: embedding of width %d (expected %d) "
                                "for %r; leaving item keyword-only",
                                len(v), SEARCH_EMBED_DIM, i.get("title", "")[:60])
            log.info("Search: embedded %d/%d item(s) (%d new, %d re-embedded)",
                     done, len(to_embed), len(new_items),
                     max(0, len(to_embed) - len(new_items)))
        except Exception as exc:
            log.warning("Search embeddings failed (%s); keyword-only index", exc)
    else:
        log.info("Search: all %d item(s) already embedded", len(existing))

    all_items = trim_search_index(existing + new_items)
    if len(all_items) < len(existing) + len(new_items):
        log.info("Search: trimmed index to %d item(s) (byte budget)",
                 len(all_items))
    write_search_index(all_items)
    log.info("Wrote %s (%d items, %.1f MB)", SEARCH_INDEX_PATH, len(all_items),
             SEARCH_INDEX_PATH.stat().st_size / 1048576)
    return new_items


# --- Analytics: AI summaries (3-5 bullets per post) -------------------------

ANALYTICS_PROMPT = """You are a technology and finance analyst. Below are new posts from the blog "{blog}". For EACH post write an AI digest of exactly 3 to 5 bullets (never more than 5, never fewer than 3).

The bullets MUST be digested from the provided content: capture key facts, numbers, and implications. NEVER merely rephrase the headline. Each bullet should be one to two full sentences, substantive but tight.

Also assign each post an importance rating from 1 (minor) to 5 (major) — how significant is this for a finance/tech professional — and 3 directional indicators on a -2 to +2 integer scale (-2 strong negative, -1 negative, 0 neutral/unrelated, +1 positive, +2 strong positive): "market" (financial markets), "ai_dev" (AI technical progress/ecosystem), "ai_econ" (AI economics & monetization).

Return STRICT JSON only: an array of exactly {n} objects, each with keys:
"key" (the post's dedup key, verbatim), "rating" (integer 1-5), "bullets" (array of 3-5 bullet strings), "indicators" (object with integer keys "market", "ai_dev", "ai_econ" each -2 to +2).

Posts:
{posts}
"""


def gemini_summarize_analytics(blog_name, posts):
    """One batched Gemini call for a blog's new posts. Raises on failure."""
    lines = []
    for i, post in enumerate(posts, 1):
        content = (post.get("content") or post.get("summary") or "")[:2500]
        lines.append(
            f"{i}. KEY: {post['_key']}\n"
            f"   Title: {post['title']}\n"
            f"   Link: {post['link']}\n"
            f"   Content: {content}"
        )
    prompt = ANALYTICS_PROMPT.format(blog=blog_name, n=len(posts),
                                     posts="\n".join(lines))
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"response_mime_type": "application/json",
                             "temperature": 0.2},
    }
    data = gemini_generate(payload)
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    if not isinstance(parsed, list):
        raise ValueError("Gemini analytics response is not an array")
    by_key = {}
    for entry in parsed:
        bullets = entry.get("bullets") or []
        if isinstance(bullets, str):
            bullets = [bullets]
        bullets = [str(b) for b in bullets if str(b).strip()][:5]
        try:
            rating = max(1, min(5, int(entry.get("rating", 3))))
        except (TypeError, ValueError):
            rating = 3
        by_key[str(entry.get("key", ""))] = (bullets, rating, entry.get("indicators"))
    out = []
    for post in posts:
        got = by_key.get(post["_key"])
        if not got or len(got[0]) < 3:
            raise ValueError(f"Gemini missing 3-5 bullets for {post['_key']}")
        post["bullets"] = got[0]
        post["rating"] = got[1]
        post["indicators"] = parse_indicators(
            got[2], fallback_text=post["title"] + " " + " ".join(got[0]))
        out.append(post)
    return out


def heuristic_summarize_analytics(blog_name, posts):
    """Fallback: 3-5 bullets per post from the best available text, rated
    by the keyword heuristic."""
    for post in posts:
        text = post.get("content") or post.get("summary") or post["title"]
        sentences = re.split(r"(?<=[.!?])\s+", text.strip())
        bullets = []
        for s in sentences:
            s = s.strip()
            if len(s) < 20:
                continue
            if len(s) > 220:
                s = s[:217].rsplit(" ", 1)[0] + "..."
            bullets.append(s)
            if len(bullets) >= 5:
                break
        while len(bullets) < 3:
            bullets.append("Summary from feed preview (full text unavailable).")
        post["bullets"] = bullets[:5]
        post["rating"] = heuristic_rating(
            post["title"] + " " + (post.get("content") or post.get("summary") or ""))
        post["indicators"] = heuristic_indicators(
            post["title"] + " " + (post.get("content") or post.get("summary") or ""))
    return posts


def fetch_analytics():
    """Scan all configured blogs; capture posts published within the last 24h,
    rank them by importance, and show at most ANALYTICS_DAILY_MAX per day.

    Selection rule (per user spec):
    - If 10 blogs update, only the top 5 most important posts are shown.
    - Posts not shown are carried forward in a backlog (7-day expiry).
    - If only 3 blogs update today, the remaining 2 slots are filled from the
      backlog (by importance), so the day still shows up to 5.
    - Zero updates and an empty backlog -> the page shows nothing.

    Returns a list of {name, status, posts} — one entry per blog that has a
    selected post, ordered by the highest-rated post. Non-fatal: failures
    degrade per blog."""
    sources = load_analytics_sources()
    if not sources:
        log.warning("Analytics: no sources configured")
        return []
    cutoff = time.time() - MAX_NEWS_AGE_SECONDS
    backlog = load_analytics_backlog()
    backlog_keys = {p.get("_key") for p in backlog if p.get("_key")}

    # Discover feeds (sequential; cheap).
    feed_urls = {}
    for name, url in sources:
        feed = discover_feed(url)
        if feed:
            feed_urls[name] = feed
            log.info("Analytics %s: feed %s", name, feed)
        else:
            log.warning("Analytics %s: no feed discovered for %s", name, url)

    # Fetch entries concurrently.
    entries_by_blog = {}
    with ThreadPoolExecutor(max_workers=ANALYTICS_FETCH_WORKERS) as pool:
        futures = {pool.submit(fetch_feed_entries, u): n
                   for n, u in feed_urls.items()}
        for fut in as_completed(futures):
            name = futures[fut]
            try:
                entries_by_blog[name] = fut.result()
            except Exception as exc:
                log.warning("Analytics %s: fetch failed: %s", name, exc)
                entries_by_blog[name] = []

    # Keep only posts published within the last 24h (title + link required —
    # the promise is "every post always has a URL"). Posts already sitting in
    # the backlog are skipped (they were captured before and will be shown
    # when a slot opens).
    fresh_by_blog = {}
    for name, entries in entries_by_blog.items():
        fresh = []
        for entry in entries:
            if not entry.get("_ts") or entry["_ts"] < cutoff:
                continue
            if not entry.get("title") or not entry.get("link"):
                log.warning("Analytics %s: skipping entry without title/link",
                            name)
                continue
            entry["_key"] = analytics_post_key(name, entry)
            if entry["_key"] in backlog_keys:
                continue
            fresh.append(entry)
        if fresh:
            fresh.sort(key=lambda p: p["_ts"], reverse=True)
            fresh_by_blog[name] = fresh

    # Global cap: only the freshest MAX_NEW_TOTAL posts get summarized/rated.
    total_fresh = sum(len(v) for v in fresh_by_blog.values())
    if total_fresh > ANALYTICS_MAX_NEW_TOTAL:
        flat = sorted(
            ((n, p) for n, v in fresh_by_blog.items() for p in v),
            key=lambda t: t[1]["_ts"], reverse=True)
        keep = {}
        for name, p in flat[:ANALYTICS_MAX_NEW_TOTAL]:
            keep.setdefault(name, []).append(p)
        fresh_by_blog = keep

    # Bound per-blog input size for the AI call (token-budget safeguard):
    # only the most recent MAX_PER_BLOG_CALL posts per blog get summarized.
    for name in list(fresh_by_blog):
        if len(fresh_by_blog[name]) > ANALYTICS_MAX_PER_BLOG_CALL:
            fresh_by_blog[name] = fresh_by_blog[name][:ANALYTICS_MAX_PER_BLOG_CALL]

    # Extract full article text for the top few fresh posts per blog. Blog
    # feeds already link to the publisher, so only the text half of
    # extract_article_text's (text, resolved_url) pair is used here.
    targets = []
    for name, posts in fresh_by_blog.items():
        for post in posts[:ANALYTICS_EXTRACT_TOP_N]:
            post["content"] = None
            if post["link"]:
                targets.append((name, post))
    with ThreadPoolExecutor(max_workers=ARTICLE_EXTRACT_WORKERS) as pool:
        futures = {pool.submit(extract_article_text, p["link"]): (n, p)
                   for n, p in targets}
        for fut in as_completed(futures):
            _, post = futures[fut]
            try:
                post["content"] = fut.result()[0]
            except Exception:
                post["content"] = None
            if post.get("content"):
                # Full post text available: reading time reflects the original
                # article, not the digest.
                post["read_time"] = read_time_minutes(post["content"])

    # Summarize + rate per blog (one Gemini call per blog with fresh posts).
    all_fresh = []
    for name, posts in fresh_by_blog.items():
        if not posts:
            continue
        try:
            if GEMINI_API_KEY:
                try:
                    posts = gemini_summarize_analytics(name, posts)
                except Exception as exc:
                    log.warning("Gemini analytics failed for %s (%s); heuristic",
                                name, exc)
                    posts = heuristic_summarize_analytics(name, posts)
            else:
                posts = heuristic_summarize_analytics(name, posts)
        except Exception as exc:
            log.warning("Analytics summary failed for %s: %s", name, exc)
            posts = heuristic_summarize_analytics(name, posts)
        for post in posts:
            post["preview"] = not bool(post.get("content"))
            post["blog"] = name
            if not post.get("read_time"):
                post["read_time"] = read_time_minutes(post.get("title", ""),
                                                      *post.get("bullets", []))
            all_fresh.append(_sanitize_post(post))
        log.info("Analytics %s: %d post(s) within 24h (%d preview-only)",
                 name, len(posts), sum(1 for p in posts if p.get("preview")))

    # Rank: fresh by importance desc (tie: recency desc), then backlog by
    # importance desc (tie: oldest first, so nothing waits forever).
    all_fresh.sort(key=lambda p: (-(p.get("rating") or 0), -(p.get("_ts") or 0)))
    backlog.sort(key=lambda p: (-(p.get("rating") or 0), (p.get("_ts") or 0)))

    # Select up to the daily max: fresh first, backlog fills the rest.
    selected = all_fresh[:ANALYTICS_DAILY_MAX]
    room = ANALYTICS_DAILY_MAX - len(selected)
    if room > 0:
        selected += backlog[:room]

    # New backlog = old backlog minus shown/expired + fresh not shown.
    shown_keys = {p.get("_key") for p in selected}
    old_cutoff = time.time() - ANALYTICS_BACKLOG_MAX_AGE_DAYS * 86400
    new_backlog = [
        p for p in backlog
        if p.get("_key") not in shown_keys and (p.get("_ts") or 0) >= old_cutoff
    ]
    fresh_selected = {p["_key"] for p in selected if (p.get("_ts") or 0) >= cutoff}
    new_backlog += [p for p in all_fresh if p.get("_key") not in fresh_selected]
    save_analytics_backlog(new_backlog)

    n_fresh = sum(1 for p in selected if (p.get("_ts") or 0) >= cutoff)
    n_carried = len(selected) - n_fresh
    log.info("Analytics: showing %d post(s) (%d fresh + %d carried from "
             "backlog; %d in backlog)",
             len(selected), n_fresh, n_carried, len(new_backlog))

    # Group selected posts by blog, blogs ordered by their best-rated post.
    by_blog = {}
    for post in selected:
        by_blog.setdefault(post["blog"], []).append(post)
    blogs_meta = [
        {"name": name, "status": "ok",
         "posts": sorted(by_blog[name], key=lambda p: -(p.get("rating") or 0))}
        for name in sorted(by_blog,
                           key=lambda n: -max(p.get("rating", 0) for p in by_blog[n]))
    ]
    return blogs_meta


# --- Repo Radar: GitHub trending candidates ---------------------------------

def load_repo_topics():
    """Parse repo_radar.md '## Topics' section -> [(name, query)]. Falls back
    to defaults when the section is missing/empty or the file is absent."""
    try:
        lines = REPO_RADAR_CONFIG_PATH.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("Repo radar config missing (%s); using default topics", exc)
        return list(REPO_RADAR_DEFAULT_TOPICS)
    topics = []
    in_section = False
    for line in lines:
        s = line.strip()
        if s.lower().startswith("## topics"):
            in_section = True
            continue
        if s.startswith("##") and in_section:
            break
        if not in_section:
            continue
        m = re.match(r"^-\s+([^:]+):\s*(.+)$", s)
        if m and m.group(2).strip():
            topics.append((m.group(1).strip(), m.group(2).strip()))
    return topics or list(REPO_RADAR_DEFAULT_TOPICS)


def _gh_headers():
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "daily-market-brief"}
    if GH_TOKEN:
        headers["Authorization"] = f"Bearer {GH_TOKEN}"
    return headers


def fetch_repo_candidates():
    """Pick the day's repo candidates.

    PRIMARY source: trendshift.io's live momentum (velocity) ranking, so repos
    that are rising fast right now surface even if they're old or don't match a
    keyword bucket (e.g. MoneyPrinterTurbo, deepseek-harness). Candidates are
    enriched with GitHub stars/language/fork, repos already shown before are
    excluded, and near-duplicate clones/forks are collapsed to the one that best
    matches the user's topics.

    FALLBACK: GitHub Search API keyword search (see
    fetch_repo_candidates_via_github_search) when trendshift is unreachable.
    """
    seen_before = _load_seen_repos()
    topics = load_repo_topics()

    candidates = fetch_trendshift_candidates()
    if not candidates:
        log.warning("Repo Radar: trendshift empty; falling back to GitHub search")
        return fetch_repo_candidates_via_github_search(topics, seen_before)

    candidates = [c for c in candidates if c["name"] not in seen_before]
    log.info("Repo Radar: %d trendshift candidate(s) after excluding seen repos",
             len(candidates))
    candidates = dedupe_similar_repos(candidates, topics)
    ranked = sorted(candidates, key=lambda r: r.get("trendshift_pos") or 10 ** 9)
    log.info("Repo Radar: %d candidate(s) after similar-repo dedupe", len(ranked))
    return ranked


def _load_seen_repos():
    """Full names of repos already shown in previous days' Repo Radar."""
    seen = set()
    try:
        data = json.loads(REPO_RADAR_HISTORY_PATH.read_text(encoding="utf-8"))
        for day in data.get("days", []):
            for r in day.get("repos", []):
                name = r.get("name")
                if name:
                    seen.add(name)
    except Exception:
        seen = set()
    log.info("Repo Radar: %d repo(s) already shown before; excluding", len(seen))
    return seen


def fetch_trendshift_candidates():
    """Parse trendshift.io's daily velocity ranking (JSON-LD ItemList) into raw
    candidate dicts, enriched with GitHub stars/language/fork/parent.

    Non-fatal: returns [] if trendshift or GitHub enrichment fails, so the
    caller can fall back. Descriptions and languages are filled from the GitHub
    repo when trendshift's JSON-LD omits them."""
    try:
        resp = requests.get(TRENDSHIFT_URL,
                            headers={"User-Agent": TRENDSHIFT_UA},
                            timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        html = resp.text
    except Exception as exc:
        log.warning("Repo Radar: trendshift fetch failed (%s)", exc)
        return []

    try:
        m = re.search(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)'
                      r'</script>', html, re.S)
        if not m:
            log.warning("Repo Radar: no ld+json script in trendshift page")
            return []
        data = json.loads(m.group(1))
        elems = ((data or {}).get("itemListElement") or [])
    except Exception as exc:
        log.warning("Repo Radar: trendshift JSON-LD parse failed (%s)", exc)
        return []

    raw = []
    for e in elems[:REPO_RADAR_TRENDSHIFT_MAX]:
        item = ((e or {}).get("item") or {}) or {}
        name = (item.get("name") or "").strip()
        if not name or "/" not in name:
            continue
        raw.append({
            "name": name,
            "url": (item.get("codeRepository") or item.get("url") or ""),
            "language": (item.get("programmingLanguage") or "—"),
            "description": (item.get("description") or "").strip(),
            "keywords": item.get("keywords") or [],
            "trendshift_pos": e.get("position"),
        })
    if not raw:
        log.warning("Repo Radar: trendshift page had no ranked repos")
        return []

    enriched = []
    for c in raw:
        try:
            rr = requests.get(f"https://api.github.com/repos/{c['name']}",
                              headers=_gh_headers(), timeout=HTTP_TIMEOUT)
            if rr.status_code == 403:
                log.warning("Repo Radar: GitHub rate-limited (403) enriching %s",
                            c["name"])
                continue
            if rr.status_code == 404:
                continue
            rr.raise_for_status()
            j = rr.json()
        except Exception as exc:
            log.warning("Repo Radar: GitHub enrich failed for %s: %s",
                        c["name"], exc)
            continue
        c["stars"] = j.get("stargazers_count", 0)
        if not c["language"] or c["language"] == "—":
            c["language"] = j.get("language") or "—"
        if not c["description"]:
            c["description"] = (j.get("description") or "").strip()
        c["fork"] = bool(j.get("fork"))
        parent = (j.get("parent") or {}) if c["fork"] else {}
        c["parent_name"] = (parent.get("full_name") or "") if c["fork"] else ""
        enriched.append(c)
    log.info("Repo Radar: %d trendshift candidate(s) enriched from GitHub",
             len(enriched))
    return enriched


def _repo_stem(full_name):
    """Normalized identity stem used to group near-duplicate repos (forks /
    clones of the same project) so the radar shows one representative, not the
    whole family."""
    repo = (full_name or "").split("/")[-1].lower()
    for suf in _REPO_SUFFIXES:
        if repo.endswith(suf):
            repo = repo[: -len(suf)]
            break
    return repo.strip("-_")


def _topic_score(candidate, topics):
    """How many of the user's topic groups match a repo's name/description/
    keywords. Each group contributes at most 1 (0..len(topics))."""
    hay = " ".join(filter(None, [
        candidate.get("name", ""),
        candidate.get("description", ""),
        " ".join(candidate.get("keywords") or []),
    ])).lower()
    score = 0
    for _label, query in topics:
        tokens = [t.strip().lower()
                  for t in re.split(r"\s+or\s+", query or "") if t.strip()]
        if any(tok in hay for tok in tokens):
            score += 1
    return score


def dedupe_similar_repos(candidates, topics):
    """Collapse groups of very similar repos (same normalized stem or fork of
    the same parent) to a single representative.

    Within a group, the repo with the highest topic-priority score wins;
    ties break by trendshift position (canonical/original usually ranks first),
    then by stars. Single-member groups pass through unchanged."""
    groups = {}
    for c in candidates:
        key = _repo_stem(c.get("parent_name") or c["name"])
        groups.setdefault(key, []).append(c)

    out = []
    for key, members in groups.items():
        if len(members) == 1:
            out.append(members[0])
            continue
        members.sort(key=lambda c: (-_topic_score(c, topics),
                                    c.get("trendshift_pos") or 10 ** 9,
                                    -c.get("stars", 0)))
        out.append(members[0])
        log.info("Repo Radar dedupe: kept %s over %s (similar)",
                 members[0]["name"],
                 ", ".join(m["name"] for m in members[1:]))
    return out


def fetch_repo_candidates_via_github_search(topics=None, seen_before=None):
    """GitHub Search API per topic -> deduped, star-ranked candidate repos.
    Used as a FALLBACK when trendshift is unreachable. Repos already shown in
    previous days' Repo Radar are EXCLUDED. Rate limits (403) are non-fatal —
    the topic is skipped and the radar may run short rather than fail."""
    topics = topics or load_repo_topics()
    if seen_before is None:
        seen_before = _load_seen_repos()
    created_after = (datetime.now(timezone.utc) - timedelta(days=REPO_RADAR_DAYS)) \
        .strftime("%Y-%m-%d")

    candidates = {}
    for name, query in topics:
        q = f"{query} created:>{created_after} stars:>{REPO_RADAR_MIN_STARS}"
        params = {"q": q, "sort": "stars", "order": "desc",
                  "per_page": REPO_RADAR_PER_TOPIC}
        try:
            resp = requests.get(
                "https://api.github.com/search/repositories",
                params=params, headers=_gh_headers(), timeout=HTTP_TIMEOUT)
            if resp.status_code == 403:
                log.warning("GitHub search rate-limited (403) for topic %s",
                            name)
                continue
            resp.raise_for_status()
            items = resp.json().get("items", [])
        except Exception as exc:
            log.warning("GitHub search failed for topic %s: %s", name, exc)
            continue
        for it in items:
            full = it.get("full_name") or ""
            if it.get("fork") or not (it.get("description") or "").strip():
                continue
            if full in seen_before:
                continue   # already shown in a previous day's radar
            candidates[full] = {
                "name": full,
                "url": it.get("html_url", ""),
                "language": it.get("language") or "—",
                "stars": it.get("stargazers_count", 0),
                "description": (it.get("description") or "").strip(),
            }
    ranked = sorted(candidates.values(), key=lambda r: -r["stars"])
    log.info("Repo Radar: %d candidate(s) from %d topic(s)",
             len(ranked), len(topics))
    return ranked


# --- Repo Radar: AI curation -------------------------------------------------

REPO_CURATE_PROMPT = """You are a developer scanning a daily "trending by velocity" ranking of GitHub repositories (trendshift.io). These repos are rising fast right now — they are NOT necessarily brand-new. Below are candidate repos. Pick the {k} most interesting for a finance/tech professional.

The user's priority topics (higher emphasis):
{topics}

Weight your picks toward these topics, but stay open to anything genuinely notable.

Rules:
- If several candidates are near-duplicates (forks/clones/variants of the same project), prefer the original/canonical repo.

For each chosen repo provide:
- "name": the exact full_name (verbatim)
- "one_liner": one sentence on what it is
- "bullets": exactly 3-4 bullets covering TECH STRUCTURE (stack/components), PURPOSE, and USE CASES.
- "indicators": object with integer keys "market", "ai_dev", "ai_econ" each from -2 (strong negative) to +2 (strong positive), 0 if neutral/unrelated.

Return STRICT JSON only: an array of exactly {k} objects with keys "name", "one_liner", "bullets", "indicators".

Candidates:
{candidates}
"""


def heuristic_curate_repos(candidates):
    """Fallback: top N by stars with a generic structure/purpose framing."""
    out = []
    for c in candidates[:REPO_RADAR_PICK]:
        bullets = [
            f"Tech structure: primary language {c['language']}.",
            "Purpose: new open-source project (see description).",
            "Use case: evaluate in your stack if the description fits.",
        ]
        out.append({
            **c,
            "one_liner": c["description"],
            "bullets": bullets,
            "indicators": heuristic_indicators(c["name"] + " " + c["description"]),
        })
    return out


def curate_repos(candidates):
    """Pick the day's 5 repos with AI summaries (heuristic fallback)."""
    if not candidates:
        return []
    if GEMINI_API_KEY:
        try:
            topics = load_repo_topics()
            topics_str = ("\n".join(f"- {label}: {query}"
                                    for label, query in topics)
                          if topics
                          else "- (no explicit topics — open to anything)")
            lines = [f"- {c['name']} ({c['language']}, {c['stars']}★): "
                     f"{c['description'][:200]}"
                     for c in candidates]
            prompt = REPO_CURATE_PROMPT.format(
                k=REPO_RADAR_PICK, topics=topics_str,
                candidates="\n".join(lines))
            payload = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"response_mime_type": "application/json",
                                     "temperature": 0.2},
            }
            data = gemini_generate(payload)
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text)
            if not isinstance(parsed, list):
                raise ValueError("Gemini repo response is not an array")
            by_name = {c["name"]: c for c in candidates}
            out = []
            for entry in parsed:
                base = by_name.get(str(entry.get("name", "")))
                if not base:
                    continue
                bullets = entry.get("bullets") or []
                if isinstance(bullets, str):
                    bullets = [bullets]
                bullets = [str(b) for b in bullets if str(b).strip()][:4]
                if not bullets:
                    continue
                out.append({
                    **base,
                    "one_liner": str(entry.get("one_liner", "")
                                     or base["description"]),
                    "bullets": bullets,
                    "indicators": parse_indicators(
                        entry.get("indicators"),
                        fallback_text=base["name"] + " " + " ".join(bullets)),
                })
                if len(out) >= REPO_RADAR_PICK:
                    break
            if len(out) >= 2:
                return out
            log.warning("Gemini curated only %d repos; using heuristic",
                        len(out))
        except Exception as exc:
            log.warning("Gemini repo curation failed (%s); heuristic", exc)
    return heuristic_curate_repos(candidates)


# --- Repo Radar: README images ----------------------------------------------

REPO_RADAR_IMG_DIR = DATA_DIR / "repo-radar-img"
REPO_IMG_PER_REPO = 3         # max images embedded per repo card
REPO_IMG_CANDIDATES = 6       # candidate images pulled from the README
REPO_IMG_MAX_WIDTH = 1000     # downscale to this max width (keeps clarity)
REPO_IMG_QUALITY = 80         # JPEG quality
REPO_IMG_MIN_BYTES = 8000     # skip tiny images (usually logos/1px spacers)
REPO_IMG_MAX_SRC_BYTES = 5 * 1024 * 1024  # skip huge sources
_IMG_EXT_RE = re.compile(r"\.(png|jpe?g|gif|webp)$", re.I)
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+[^)]*)?\)")


def fetch_repo_readme(full_name):
    """Raw README markdown for a repo via the GitHub API (raw accept header),
    or None. Rate limits are non-fatal."""
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{full_name}/readme",
            headers={**_gh_headers(),
                     "Accept": "application/vnd.github.raw+json"},
            timeout=HTTP_TIMEOUT)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.text
    except Exception as exc:
        log.warning("Repo Radar %s: README fetch failed: %s", full_name, exc)
        return None


def extract_readme_images(markdown, full_name):
    """Absolute URLs of the first REPO_IMG_CANDIDATES raster images in the
    README. Relative paths resolve against the repo's raw HEAD, so
    'docs/img.png' and './assets/chart.png' work. SVGs are skipped (logos /
    untrusted content); only png/jpg/gif/webp are returned."""
    urls = []
    for alt, url in _MD_IMG_RE.findall(markdown or ""):
        url = url.strip()
        if not url:
            continue
        if url.lower().startswith("data:"):
            continue
        if _IMG_EXT_RE.search(url):
            if url.startswith("http://") or url.startswith("https://"):
                urls.append((alt.strip(), url))
            else:
                path = url.lstrip("./")
                urls.append((alt.strip(),
                             f"https://raw.githubusercontent.com/"
                             f"{full_name}/HEAD/{path}"))
        if len(urls) >= REPO_IMG_CANDIDATES:
            break
    return urls


def _fetch_and_downscale(image_url):
    """Fetch an image URL; downscale + re-encode as JPEG bytes (RGB).
    Returns (bytes, None) on success, (None, reason) on failure."""
    try:
        resp = requests.get(image_url, timeout=ARTICLE_TIMEOUT,
                            headers={"User-Agent": BROWSER_UA})
        if not resp.ok:
            return None, f"HTTP {resp.status_code}"
        data = resp.content
        if len(data) < REPO_IMG_MIN_BYTES:
            return None, "too small"
        if len(data) > REPO_IMG_MAX_SRC_BYTES:
            return None, "too large"
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(data))
        img.load()
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[-1])
            img = bg
        else:
            img = img.convert("RGB")
        if img.width > REPO_IMG_MAX_WIDTH:
            h = max(1, round(img.height * REPO_IMG_MAX_WIDTH / img.width))
            img = img.resize((REPO_IMG_MAX_WIDTH, h), Image.LANCZOS)
        out = BytesIO()
        img.save(out, format="JPEG", quality=REPO_IMG_QUALITY, optimize=True)
        return out.getvalue(), None
    except Exception as exc:
        return None, str(exc)[:80]


def attach_repo_images(repos, page_date):
    """Attach downscaled README images to the day's curated repos, stored
    under docs/data/repo-radar-img/<date>/. Sets repo['img'] = filename and
    repo['img_alt'] = alt text; failures leave the card text-only."""
    if not repos:
        return repos
    day_dir = REPO_RADAR_IMG_DIR / page_date
    try:
        day_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("Repo Radar: cannot create image dir: %s", exc)
        return repos
    for repo in repos:
        full_name = repo.get("name", "")
        if not full_name:
            continue
        readme = fetch_repo_readme(full_name)
        candidates = extract_readme_images(readme, full_name) if readme else []
        picked = []
        for alt, img_url in candidates:
            if len(picked) >= REPO_IMG_PER_REPO:
                break
            jpeg, reason = _fetch_and_downscale(img_url)
            if jpeg is None:
                log.info("Repo Radar %s: skip image %s (%s)",
                         full_name, img_url, reason)
                continue
            fname = full_name.replace("/", "_") + f"_{len(picked)}.jpg"
            try:
                (day_dir / fname).write_bytes(jpeg)
            except OSError as exc:
                log.warning("Repo Radar %s: cannot write image: %s",
                            full_name, exc)
                break
            picked.append({"file": fname, "alt": alt or full_name})
        if picked:
            repo["img"] = picked[0]["file"]
            repo["img_alt"] = picked[0]["alt"]
            if len(picked) > 1:
                repo["img2"] = picked[1]["file"]
                repo["img2_alt"] = picked[1]["alt"]
        else:
            log.info("Repo Radar %s: no README images found", full_name)
    return repos


# ---------------------------------------------------------------------------
# Central Bank Watch: heads-up on upcoming decisions + key results
# ---------------------------------------------------------------------------
# Built from the public TradingView economic calendar (no API key). One
# scheduled "decision" per whitelisted central bank is watched; for China the
# 1Y and 5Y Loan Prime Rate rows are merged into a single entry. Numeric
# outcomes (actual/forecast/previous) come straight from the calendar so a
# decision is reported even when the day's news categories miss it. A tone
# line is only ever written by AI when today's own news stories mention the
# bank, so it is grounded in real coverage — never invented. All of it is
# non-fatal: a calendar failure keeps the last committed store and the page
# just runs short (same rule as indicators/analytics).

CB_WATCH_PATH = DATA_DIR / "cb_watch.json"

CB_CALENDAR_URL = "https://economic-calendar.tradingview.com/events"
# The endpoint 403s without browser-like headers (observed from HK IPs); the
# Origin/Referer pair makes it behave like a real widget request.
CB_CALENDAR_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0 Safari/537.36"),
    "Origin": "https://www.tradingview.com",
    "Referer": "https://www.tradingview.com/",
}

CB_PAST_DAYS = 14      # look back for actuals of decisions since the last briefs
CB_FUTURE_DAYS = 35    # look ahead for scheduled decisions
CB_ALERT_HOURS = 48    # events inside this window go in the top alert strip
CB_ALERT_MAX = 2       # strip shows at most this many imminent events
CB_UPCOMING_DAYS = 7   # watch-box horizon for upcoming decisions
CB_UPCOMING_MAX = 4
CB_RESULT_DAYS = 5     # results stay visible this long — a Thursday Fed call
                       # must still be on the Monday brief
CB_RESULT_MAX = 3
CB_TONE_LOOKBACK_DAYS = 4  # only this fresh a decision gets a tone attempt

# Whitelisted major central banks, keyed by calendar currency. Each bank has
# one or more "needles": title substrings identifying its decision row(s), in
# priority order (first matching row wins — ECB has a deposit-rate row plus a
# main-refinancing row at the same meeting; the deposit rate is the one
# headlines quote). "tokens" are word-boundary matches used to spot the bank
# in the day's news headlines. The needle label becomes the gauge shown in
# the headline (e.g. "BoE rate decision (Bank Rate)"); an empty label keeps
# the plain headline (Fed numbers are rendered as an explicit target range,
# China LPR rows are already 1Y/5Y-labelled).
CB_BANKS = {
    "USD": {"id": "fed", "short": "Fed", "label": "Federal Reserve",
            "needles": [("interest rate decision", "")],
            "range_top": True,   # calendar figure is the TOP of the 25bp band
            "tokens": ["fed", "fomc", "powell", "federal reserve"]},
    "EUR": {"id": "ecb", "short": "ECB", "label": "European Central Bank",
            "needles": [("deposit facility rate", "deposit rate"),
                        ("interest rate decision", "main refinancing rate")],
            "tokens": ["ecb", "lagarde"]},
    "GBP": {"id": "boe", "short": "BoE", "label": "Bank of England",
            "needles": [("interest rate decision", "Bank Rate")],
            "tokens": ["bank of england", "boe", "bailey"]},
    "JPY": {"id": "boj", "short": "BoJ", "label": "Bank of Japan",
            "needles": [("interest rate decision", "policy rate")],
            "tokens": ["bank of japan", "boj", "ueda"]},
    "CHF": {"id": "snb", "short": "SNB", "label": "Swiss National Bank",
            "needles": [("interest rate decision", "policy rate")],
            "tokens": ["snb", "swiss national bank"]},
    "CAD": {"id": "boc", "short": "BoC", "label": "Bank of Canada",
            "needles": [("interest rate decision", "overnight rate")],
            "tokens": ["bank of canada", "boc", "macklem"]},
    "AUD": {"id": "rba", "short": "RBA", "label": "Reserve Bank of Australia",
            "needles": [("interest rate decision", "cash rate")],
            "tokens": ["rba", "reserve bank of australia"]},
    "CNY": {"id": "pboc", "short": "PBoC", "label": "People's Bank of China",
            "needles": [("loan prime rate", "")],
            "tokens": ["pboc", "people's bank of china", "lpr",
                       "loan prime rate"]},
}

# FOMC target ranges are 25bp wide; the calendar stores the top of the band,
# so the displayed range is (figure − 0.25, figure).
CB_FED_RANGE_WIDTH = 0.25
CB_BANK_BY_ID = {spec["id"]: spec for spec in CB_BANKS.values()}


def _cb_num(value):
    """Calendar cells come as numbers or strings ('3.75', 'None', '%') —
    tolerate both; return float or None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace("%", "").replace(",", "")
    if not s or s.lower() in ("none", "null", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def cb_row_info(row):
    """Map one calendar row to a candidate or None if it is not one of the
    whitelisted decision rows. For banks with several rows per meeting the
    lowest priority number wins (see CB_BANKS)."""
    low = (row.get("title") or "").lower()
    spec = CB_BANKS.get(row.get("currency") or "")
    if not spec:
        return None
    if any(w in low for w in ("minutes", "press conference", " speech ",
                              "testimony", "presser")):
        return None
    gauge, priority = None, None
    for i, (needle, label) in enumerate(spec["needles"]):
        if needle in low:
            priority, gauge = i, label
            break
    if priority is None:
        return None
    ts = row.get("date")
    if not ts:
        return None
    secondary = "5y" in low  # China LPR publishes 1Y + 5Y together
    return {"key": f"{spec['id']}-{ts[:10]}", "row": row, "ts": ts,
            "gauge": gauge or "", "secondary": secondary,
            "priority": priority}


def _fmt_rate(level, bank):
    """Render one rate level for display. Fed figures are the top of the
    25bp target band, so they read as an explicit range ('3.50–3.75%');
    every other bank quotes a single rate ('2.25%')."""
    if bank == "fed":
        floor = round(level - CB_FED_RANGE_WIDTH, 2)
        return f"{floor:.2f}–{level:.2f}%"
    return f"{level:.2f}%"


def _cb_action_text(actual, previous, label, bank):
    """One decision in plain words, from calendar numbers only. Direction
    first, with the previous level as a parenthetical: 'hiked 25bp to
    3.75–4.00% (was 3.50–3.75%)'."""
    prefix = f"{label} " if label else ""
    if previous is None:
        return f"{prefix}policy rate now {_fmt_rate(actual, bank)}"
    bps = int(round((actual - previous) * 100))
    if bps == 0:
        return f"{prefix}held at {_fmt_rate(actual, bank)}"
    verb = "cut" if bps < 0 else "hiked"
    return (f"{prefix}{verb} {abs(bps)}bp to {_fmt_rate(actual, bank)} "
            f"(was {_fmt_rate(previous, bank)})")


def cb_outcome_text(event):
    """Plain-language result line for a store event (1Y + 5Y for China)."""
    actual = event.get("actual")
    if actual is None:
        return None
    bank = event.get("bank")
    if bank == "pboc":
        parts = [_cb_action_text(actual, event.get("previous"), "1Y", bank)]
        if event.get("actual5y") is not None:
            parts.append(_cb_action_text(event["actual5y"],
                                         event.get("previous5y"), "5Y", bank))
        return " · ".join(parts)
    return _cb_action_text(actual, event.get("previous"), None, bank)


def merge_cb_events(store, rows):
    """Upsert whitelisted decision rows into the store by bank-date id.
    Where a meeting has several calendar rows (ECB deposit vs refinancing),
    the highest-priority row supplies the numbers; the chosen gauge is kept.
    Updates forecast/previous; the first time an actual arrives the outcome
    line is computed. Returns the events that still need an AI tone line."""
    events = store.setdefault("events", [])
    by_id = {}
    for ev in events:
        if isinstance(ev, dict) and ev.get("id"):
            by_id[ev["id"]] = ev
    # One row per meeting: the lowest priority index wins, whatever the feed
    # order (ECB: deposit rate before main refinancing rate).
    chosen = {}
    for row in rows:
        info = cb_row_info(row)
        if not info:
            continue
        if info["key"] not in chosen or info["priority"] < \
                chosen[info["key"]]["priority"]:
            chosen[info["key"]] = info
    for key, info in sorted(chosen.items()):
        row = info["row"]
        ev = by_id.get(key)
        if ev is None:
            ev = {"id": key, "bank": key.split("-", 1)[0],
                  "ts": info["ts"], "gauge": info["gauge"],
                  "forecast": None, "previous": None,
                  "actual": None, "forecast5y": None, "previous5y": None,
                  "actual5y": None, "outcome": None, "tone": None,
                  "tone_source": None, "link": None, "link_title": None,
                  "verdict_at": None}
            by_id[key] = ev
            events.append(ev)
        ev["gauge"] = info["gauge"]
        if info["secondary"]:
            for k, field in (("forecast", "forecast5y"),
                             ("previous", "previous5y"),
                             ("actual", "actual5y")):
                val = _cb_num(row.get(k))
                if val is not None:
                    ev[field] = val
        else:
            for k in ("forecast", "previous", "actual"):
                val = _cb_num(row.get(k))
                if val is not None:
                    ev[k] = val
            ev["ts"] = info["ts"]
    # Outcome lines are cheap and purely numeric — recompute for every
    # decided event so late/revision actuals (e.g. 5Y LPR landing a day
    # later) stay correct.
    for ev in events:
        if ev.get("actual") is not None:
            ev["outcome"] = cb_outcome_text(ev)
    return [ev for ev in events
            if ev.get("actual") is not None and not ev.get("verdict_at")]


def fetch_cb_events():
    """Pull the calendar window around today. Raises on any failure; the
    caller keeps the last committed store untouched."""
    now = datetime.now(timezone.utc)
    params = {
        "from": (now - timedelta(days=CB_PAST_DAYS)).strftime("%Y-%m-%d"),
        "to": (now + timedelta(days=CB_FUTURE_DAYS)).strftime("%Y-%m-%d"),
    }
    resp = requests.get(CB_CALENDAR_URL, params=params,
                        headers=CB_CALENDAR_HEADERS, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("result"),
                                                       list):
        raise ValueError(f"unexpected calendar payload: {str(payload)[:120]}")
    return payload["result"]


def load_cb_store():
    """docs/data/cb_watch.json -> {updated, events}. Missing/corrupt ->
    a fresh empty store (same tolerance as analytics backlog). Entries are
    deduped by id so legacy double-writes can never double-render."""
    try:
        data = json.loads(CB_WATCH_PATH.read_text(encoding="utf-8"))
        events, seen = [], set()
        for ev in data.get("events", []):
            if not isinstance(ev, dict):
                continue
            ev_id = ev.get("id")
            if ev_id and ev_id in seen:
                continue
            if ev_id:
                seen.add(ev_id)
            events.append(ev)
        return {"updated": data.get("updated"), "events": events}
    except Exception:
        return {"updated": None, "events": []}


def save_cb_store(store, generated_at):
    """Persist the watch store. Non-fatal on write failure (one run lost)."""
    try:
        store["updated"] = generated_at
        CB_WATCH_PATH.write_text(
            json.dumps(store, indent=1, ensure_ascii=False),
            encoding="utf-8")
    except OSError as exc:
        log.warning("Could not write cb_watch store: %s", exc)


def prune_cb_store(store, now_utc):
    """Keep the store small: drop decided events older than a month and
    scheduled events that never materialised within the past lookback."""
    events = store.setdefault("events", [])
    kept = []
    for ev in events:
        try:
            ts = datetime.fromisoformat(ev["ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        age = (now_utc - ts).total_seconds()
        if ev.get("actual") is not None:
            if age <= 30 * 86400:
                kept.append(ev)
        else:
            if age > -CB_FUTURE_DAYS * 86400 - 86400:
                kept.append(ev)
    store["events"] = kept


def cb_time_label(dt_hk, today):
    """Relative HKT label for an event on/after today: 'Today 02:00 HKT',
    'Tomorrow 02:00 HKT', or 'Thu 02:00 HKT · in 3d'."""
    delta = (dt_hk.date() - today).days
    hm = dt_hk.strftime("%H:%M")
    if delta == 0:
        return f"Today {hm} HKT"
    if delta == 1:
        return f"Tomorrow {hm} HKT"
    if 2 <= delta <= 7:
        return f"{dt_hk.strftime('%a')} {hm} HKT · in {delta}d"
    return dt_hk.strftime("%a %d %b %H:%M HKT")


def cb_event_headline(event):
    """Short human title for an event, e.g. 'Fed rate decision' or
    'ECB rate decision (deposit rate)'."""
    spec = CB_BANK_BY_ID.get(event.get("bank"))
    if not spec:
        return (event.get("title") or "Central bank decision")
    if spec["id"] == "pboc":
        return "China LPR decision"
    gauge = event.get("gauge")
    head = f"{spec['short']} rate decision"
    return f"{head} ({gauge})" if gauge else head


def cb_expect_text(event):
    """Preview line from the calendar, direction first:
    'Consensus hike 25bp (2.25% → 2.50%)' / 'Consensus: hold at 3.50–3.75%' /
    'Current rate 2.25%'."""
    f, p = event.get("forecast"), event.get("previous")
    bank = event.get("bank")
    if f is None:
        return f"Current rate {_fmt_rate(p, bank)}" if p is not None else None
    if p is None:
        return f"Consensus {_fmt_rate(f, bank)}"
    bp = int(round((f - p) * 100))
    if bp == 0:
        return f"Consensus: hold at {_fmt_rate(p, bank)}"
    verb = "hike" if bp > 0 else "cut"
    return (f"Consensus {verb} {abs(bp)}bp "
            f"({_fmt_rate(p, bank)} → {_fmt_rate(f, bank)})")


def cb_expected_text(event):
    """Result-context line: consensus vs what actually happened. Only shown
    when they differ — an 'as expected' outcome needs no extra words."""
    f, a = event.get("forecast"), event.get("actual")
    if f is None or a is None or abs(f - a) < 0.005:
        return None
    return f"market expected {_fmt_rate(f, event.get('bank'))}"


def grounded_stories(bank_id, news):
    """Today's own news items whose headline mentions the bank (word-
    boundary match on the bank's tokens) — the only grounding the AI tone
    line is allowed to use. At most two."""
    spec = CB_BANK_BY_ID.get(bank_id)
    if not spec:
        return []
    pattern = re.compile(r"\b(?:" + "|".join(re.escape(t)
                                             for t in spec["tokens"]) + r")\b",
                         re.IGNORECASE)
    hits = []
    for group in news:
        for item in group.get("items", []):
            if pattern.search(item.get("title") or ""):
                hits.append(item)
                if len(hits) >= 2:
                    return hits
    return hits


def cb_tone_line(spec, event, stories):
    """One grounded Gemini call -> a single tone/guidance line about the
    decision, derived ONLY from the headline coverage + calendar numbers.
    Raises on failure; returns None when coverage says nothing."""
    story_lines = []
    for s in stories[:2]:
        bullets = (s.get("bullets") or [])
        story_lines.append(f"- {s.get('title') or ''}"
                           + (f" — {bullets[0]}" if bullets else ""))
    f = event.get("forecast")
    forecast = f"{f:.2f}" if f is not None else "n/a"
    prompt = (
        f"Central bank decision digest. Bank: {spec['label']}. Policy rate "
        f"(%, economic calendar): actual {event['actual']:.2f}, previous "
        f"{event['previous']:.2f}, consensus forecast {forecast}. Headlines "
        f"published right after the decision:\n"
        + "\n".join(story_lines)
        + "\n\nWrite the statement tone / guidance for an investor in ONE "
          "line of at most 18 words, using only what those headlines "
          'support. Respond as JSON {"tone": "..."}. If the headlines do '
          'not describe tone or guidance, set "tone" to an empty string.'
    )
    data = gemini_json(prompt, temperature=0.2)
    tone = (data.get("tone") or "").strip()
    return tone or None


def refresh_cb_store(store, news, generated_at, now_utc):
    """Fetch the calendar, merge, and try AI tone lines for decisions that
    just landed (fresh enough, covered by today's stories)."""
    merge_cb_events(store, fetch_cb_events())
    if not GEMINI_API_KEY:
        return
    for ev in store.get("events", []):
        if ev.get("actual") is None or ev.get("verdict_at"):
            continue
        try:
            ts = datetime.fromisoformat(ev["ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        if (now_utc - ts).total_seconds() > CB_TONE_LOOKBACK_DAYS * 86400:
            continue
        spec = CB_BANK_BY_ID.get(ev.get("bank"))
        stories = grounded_stories(ev.get("bank"), news) if spec else []
        if not stories:
            continue
        try:
            tone = cb_tone_line(spec, ev, stories)
        except Exception as exc:
            log.warning("Central Bank Watch tone failed for %s: %s",
                        ev.get("id"), exc)
            tone = None
        ev["link"] = stories[0].get("url")
        ev["link_title"] = stories[0].get("title")
        ev["tone_source"] = [s.get("title") for s in stories]
        if tone:
            ev["tone"] = tone
            ev["verdict_at"] = generated_at


def build_cb_watch(store, page_date, now_hk):
    """Turn the store into the three display lists for the template:
    (alert strip, upcoming list, recent results). Strings are pre-formatted
    here so the template stays dumb."""
    today = datetime.strptime(page_date, "%Y-%m-%d").date()
    now_utc = now_hk.astimezone(timezone.utc)
    alert_cand, upcoming_cand, result_cand = [], [], []
    for ev in store.get("events", []):
        try:
            dt = datetime.fromisoformat(ev["ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        spec = CB_BANK_BY_ID.get(ev.get("bank"))
        if not spec:
            continue
        hk = dt.astimezone(HK_TZ)
        secs = (dt - now_utc).total_seconds()
        if 0 < secs <= CB_ALERT_HOURS * 3600:
            alert_cand.append((ev, hk))
        if 0 < secs <= CB_UPCOMING_DAYS * 86400:
            upcoming_cand.append((ev, hk))
        if ev.get("actual") is not None and -CB_RESULT_DAYS * 86400 \
                <= secs <= 0:
            result_cand.append((ev, hk))
    alert_cand.sort(key=lambda p: p[1])
    upcoming_cand.sort(key=lambda p: p[1])
    result_cand.sort(key=lambda p: p[1], reverse=True)

    alert = [{"when": cb_time_label(hk, today),
              "headline": cb_event_headline(ev)}
             for ev, hk in alert_cand[:CB_ALERT_MAX]]
    upcoming = [{"when": cb_time_label(hk, today),
                 "headline": cb_event_headline(ev),
                 "expect": cb_expect_text(ev) or None}
                for ev, hk in upcoming_cand[:CB_UPCOMING_MAX]]
    results = []
    for ev, hk in result_cand[:CB_RESULT_MAX]:
        spec = CB_BANK_BY_ID.get(ev.get("bank"))
        results.append({
            "bank": spec["short"] if spec else ev.get("bank"),
            "headline": cb_event_headline(ev),
            "date": hk.strftime("%b %d") + f" {hk.strftime('%H:%M')} HKT",
            "outcome": ev.get("outcome") or "Decided",
            "expected": cb_expected_text(ev),
            "tone": ev.get("tone"),
            "link": ev.get("link"),
            "link_title": ev.get("link_title"),
        })
    return alert, upcoming, results


# ---------------------------------------------------------------------------
# Economic Calendar tab: medium/high events in per-month files
# ---------------------------------------------------------------------------
# Same public TradingView calendar feed as Central Bank Watch, but here we
# keep the medium (0) and high (1) importance rows and store them one JSON
# file per month so the calendar page can lazily load just the month on
# screen. The feed caps at 2,000 rows per request, so each month is fetched in
# 15-day chunks. A month file is rewritten only when its content actually
# changes — a normal daily run touches just the refreshed months, keeping git
# history quiet. Non-fatal throughout: on any failure the existing files stay
# and the page renders from disk.

ECON_DIR = DATA_DIR / "econ"
ECON_INDEX_PATH = DATA_DIR / "econ_index.json"

ECON_MONTHS_BACK = 12        # stored history, in months
ECON_MONTHS_FORWARD = 12     # stored future, in months (25-month window)
ECON_CHUNK_DAYS = 15         # feed caps at 2000 rows; ~900 rows per 15 days
ECON_MIN_IMPORTANCE = 0      # 1 = high, 0 = medium, -1 = low (dropped)
ECON_REFRESH_BACK = 1        # months before the current one refetched daily
ECON_REFRESH_FORWARD = 1     # months after the current one refetched daily
ECON_MAX_MONTHS_PER_RUN = 30  # bounds the first-run seed (~50 requests)
ECON_FETCH_PAUSE = 0.4       # seconds between months — keeps the feed happy


def econ_month_range(page_date):
    """The stored window: page month −12 … +12, oldest first."""
    y, m = int(page_date[:4]), int(page_date[5:7])
    months = []
    for delta in range(-ECON_MONTHS_BACK, ECON_MONTHS_FORWARD + 1):
        yy = y + (m - 1 + delta) // 12
        mm = (m - 1 + delta) % 12 + 1
        months.append(f"{yy:04d}-{mm:02d}")
    return months


def fetch_econ_chunk(start, end):
    """One calendar request (YYYY-MM-DD … YYYY-MM-DD). Retries transient
    throttling (429/403/5xx) so a burst of month requests doesn't leave
    holes. An ok-but-empty payload ({"status":"ok"} with no "result" key)
    means "no events in range" and yields []."""
    last = None
    for attempt in range(4):
        try:
            resp = requests.get(CB_CALENDAR_URL, params={"from": start,
                                                         "to": end},
                                headers=CB_CALENDAR_HEADERS,
                                timeout=HTTP_TIMEOUT)
            if resp.status_code in (403, 429) or resp.status_code >= 500:
                last = f"HTTP {resp.status_code}"
                if attempt < 3:
                    wait = 5 * (attempt + 1)
                    log.warning("Economic calendar throttled (%s) for %s; "
                                "retry in %ds", last, start, wait)
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError("unexpected calendar payload type")
            result = payload.get("result")
            if result is None and payload.get("status") == "ok":
                return []          # valid empty range
            if not isinstance(result, list):
                raise ValueError(f"unexpected calendar payload: "
                                 f"{str(payload)[:120]}")
            return result
        except requests.exceptions.RequestException as exc:
            last = exc
            if attempt < 3:
                wait = 5 * (attempt + 1)
                log.warning("Economic calendar request error for %s (%s); "
                            "retry in %ds", start, exc.__class__.__name__, wait)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError(f"calendar request failed for {start}: {last}")


def fetch_econ_month(month):
    """All medium/high events of one YYYY-MM month, trimmed and sorted."""
    y, m = int(month[:4]), int(month[5:7])
    last_day = calendar.monthrange(y, m)[1]
    rows = []
    for day in range(1, last_day + 1, ECON_CHUNK_DAYS):
        end = min(day + ECON_CHUNK_DAYS - 1, last_day)
        rows += fetch_econ_chunk(f"{month}-{day:02d}", f"{month}-{end:02d}")
    events = []
    for r in rows:
        try:
            imp = int(r.get("importance"))
        except (TypeError, ValueError):
            continue
        if imp < ECON_MIN_IMPORTANCE:
            continue
        events.append({
            "ts": r.get("date"),
            "title": r.get("title") or "",
            "country": r.get("country") or "",
            "currency": r.get("currency") or "",
            "importance": imp,
            "actual": _cb_num(r.get("actual")),
            "forecast": _cb_num(r.get("forecast")),
            "previous": _cb_num(r.get("previous")),
            "category": r.get("category") or "",
        })
    events.sort(key=lambda e: e.get("ts") or "")
    return events


def read_econ_month(month):
    """Stored events for a month, or None when the file is missing/unreadable."""
    path = ECON_DIR / f"{month}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [e for e in data.get("events", []) if isinstance(e, dict)]
    except Exception as exc:
        log.warning("Economic calendar: unreadable %s (%s)", path.name, exc)
        return None


def write_econ_month(month, events, generated_at):
    """Write a month file, but only when its events actually changed.
    Returns True when the file was (re)written."""
    existing = read_econ_month(month)
    if existing == events:
        return False
    ECON_DIR.mkdir(parents=True, exist_ok=True)
    (ECON_DIR / f"{month}.json").write_text(
        json.dumps({"month": month, "updated": generated_at, "events": events},
                   indent=1, ensure_ascii=False),
        encoding="utf-8")
    return True


def write_econ_index(months, generated_at):
    ECON_INDEX_PATH.write_text(
        json.dumps({"updated": generated_at, "months": months}, indent=1),
        encoding="utf-8")


def read_econ_index():
    try:
        data = json.loads(ECON_INDEX_PATH.read_text(encoding="utf-8"))
        return [m for m in data.get("months", []) if isinstance(m, str)]
    except Exception:
        return []


def update_econ_calendar(page_date, generated_at):
    """Refresh the near months, seed any missing month in the window, then
    rewrite the index. Returns {"months", "changed", "events", "current"}."""
    window = econ_month_range(page_date)
    y, m = int(page_date[:4]), int(page_date[5:7])

    def shift(delta):
        yy = y + (m - 1 + delta) // 12
        mm = (m - 1 + delta) % 12 + 1
        return f"{yy:04d}-{mm:02d}"

    refresh = [shift(d) for d in range(-ECON_REFRESH_BACK,
                                       ECON_REFRESH_FORWARD + 1)]
    missing = [mm for mm in window if not (ECON_DIR / f"{mm}.json").exists()]
    ordered = []
    for mm in refresh + missing:
        if mm in window and mm not in ordered:
            ordered.append(mm)
    ordered = ordered[:ECON_MAX_MONTHS_PER_RUN]

    changed = fetched = 0
    for mm in ordered:
        try:
            events = fetch_econ_month(mm)
        except Exception as exc:
            log.warning("Economic calendar: %s fetch failed (%s)", mm, exc)
            continue
        fetched += len(events)
        if write_econ_month(mm, events, generated_at):
            changed += 1
        time.sleep(ECON_FETCH_PAUSE)

    available = [mm for mm in window if (ECON_DIR / f"{mm}.json").exists()]
    write_econ_index(available, generated_at)
    return {"months": len(available), "changed": changed, "events": fetched,
            "current": shift(0)}


def _econ_time_hkt(ts):
    try:
        dt = datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
    except Exception:
        return None
    return dt.astimezone(HK_TZ)


def _econ_values(event):
    """Value chips for one event, unit-free on purpose: the calendar mixes
    percent prints, indices and job counts, and the event title carries the
    unit. Only fields that exist are returned."""
    chips = []
    for key, label in (("actual", "Act"), ("forecast", "Est"),
                       ("previous", "Prev")):
        val = event.get(key)
        if val is not None:
            chips.append([label, f"{val:g}"])
    return chips


def econ_hkt_day_groups(events):
    """Server-side grouping by HKT date — used for the no-JS fallback."""
    groups = {}
    for ev in events:
        dt = _econ_time_hkt(ev.get("ts"))
        if dt is None:
            continue
        key = dt.strftime("%Y-%m-%d")
        group = groups.setdefault(key, {"date": key,
                                        "label": dt.strftime("%a, %b %d"),
                                        "events": []})
        group["events"].append({
            "time": dt.strftime("%H:%M"),
            "title": ev.get("title") or "",
            "country": ev.get("country") or "",
            "currency": ev.get("currency") or "",
            "importance": ev.get("importance"),
            "vals": _econ_values(ev),
        })
    return [groups[k] for k in sorted(groups)]


def render_econ_page(generated_at, page_date):
    """Render the interactive Economic Calendar page (data fetched by JS;
    the current month is also rendered server-side for no-JS/crawlers)."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    months = read_econ_index()
    current = page_date[:7]
    groups = econ_hkt_day_groups(load_econ_current(months, current))
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    cctx = _collection_ctx(".", page_date, generated_at, "calendar")
    cctx.update({
        "months": months, "current_month": current,
        "noscript_groups": groups, "is_calendar": True,
    })
    html = env.get_template("calendar.html.j2").render(**cctx)
    (DOCS_DIR / "calendar.html").write_text(html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "calendar.html")


def load_econ_current(months, current):
    """Current month's events if available, else the newest month we have —
    so the page always opens with something meaningful."""
    if current in months:
        return read_econ_month(current) or []
    for mm in reversed(months):
        if mm <= current:
            return read_econ_month(mm) or []
    return []


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _load_manifest_dates():
    """Return the dates list from docs/manifest.json, falling back to the
    archive of per-day JSON files (newest first)."""
    try:
        data = json.loads((DOCS_DIR / "manifest.json").read_text(encoding="utf-8"))
        dates = data.get("dates", [])
        if isinstance(dates, list):
            return dates
    except Exception:
        pass
    return sorted({p.stem for p in DATA_DIR.glob("????-??-??.json")},
                  reverse=True)


def _collection_ctx(base, page_date, generated_at, active_page):
    """Shared render context for the v7 shell on collection pages."""
    dates = list(_load_manifest_dates())
    if page_date:
        if page_date not in dates:
            dates.append(page_date)
    elif dates:
        page_date = dates[0]
    else:
        page_date = datetime.now(HK_TZ).strftime("%Y-%m-%d")
        dates = [page_date]
    dates = sorted(set(dates), reverse=True)
    entries, older_url, newer_url = _brief_dates_context(dates, page_date,
                                                         base)
    return {
        "base": base,
        "page_date": page_date,
        "dates": entries,
        "older_url": older_url,
        "newer_url": newer_url,
        "generated_at": generated_at,
        "gen_label": generated_at,
        "active_page": active_page,
    }


def _brief_dates_context(dates, page_date, base):
    entries = []
    for d in dates:
        try:
            dt = datetime.strptime(d, "%Y-%m-%d").date()
            label = f"{dt.strftime('%a')} {dt.day} {_MONTHS[dt.month - 1]}"
        except Exception:
            label = d
        entries.append({"date": d, "label": label,
                        "url": f"{base}/days/{d}.html"})
    try:
        idx = dates.index(page_date)
    except ValueError:
        idx = 0
    older_url = (f"{base}/days/{dates[idx + 1]}.html"
                 if idx + 1 < len(dates) else None)
    newer_url = (f"{base}/days/{dates[idx - 1]}.html"
                 if idx > 0 else None)
    return entries, older_url, newer_url


_COLL_DAY_SETS_CACHE = None


def _email_wbr(value):
    """Escape an email address and insert real <wbr> break hints after '@' and
    '-' and before '.' so '.com' never splits from its dot on narrow screens."""
    text = str(value or "")
    out = []
    first = True
    for tok in re.split(r"(?<=[@-])|(?=\.)", text):
        if not tok:
            continue
        if not first:
            out.append("<wbr>")
        out.append(str(escape(tok)))
        first = False
    return Markup("".join(out))


def _brief_collection_day_sets():
    """Dates that actually have day sections on Analytics / Repo Radar so
    brief deep links never point to a non-existent #day-YYYY-MM-DD anchor."""
    global _COLL_DAY_SETS_CACHE
    if _COLL_DAY_SETS_CACHE is None:
        analytics_days = _load_history_days(ANALYTICS_HISTORY_PATH)
        repo_days = _load_history_days(REPO_RADAR_HISTORY_PATH)
        _COLL_DAY_SETS_CACHE = {
            "analytics": set(analytics_days.keys()),
            "repo_radar": set(repo_days.keys()),
        }
    return _COLL_DAY_SETS_CACHE


def render_brief_page(tpl, page_date, base, edition, dates):
    entries, older_url, newer_url = _brief_dates_context(dates, page_date,
                                                         base)
    gen_label = (edition.get("generated_label", "")
                 if isinstance(edition, dict) else "")
    return tpl.render(page_date=page_date, base=base, edition=edition,
                      dates=entries, older_url=older_url,
                      newer_url=newer_url, gen_label=gen_label,
                      collection_dates=_brief_collection_day_sets())


def build_live_brief_inputs(news, analytics_blogs, repos, page_date):
    """Turn today's pipeline output into v7 role desks + macro items."""
    role_by = {d: [] for d in brief_v7.TOPIC_DESK_KEYS}
    macro = []
    for cat in news or []:
        desk = brief_v7.CATEGORY_DESK.get(cat.get("id"))
        if desk:
            for it in cat.get("items") or []:
                role_by[desk].append(
                    brief_v7.make_news_item(it, desk, page_date))
        elif cat.get("id") == "macro":
            for it in cat.get("items") or []:
                macro.append(brief_v7.make_macro_item(it, page_date))
    posts = []
    for blog in analytics_blogs or []:
        posts.extend(blog.get("posts") or [])
    post = brief_v7._top_post(posts)
    if post:
        desk = brief_v7.classify_blog_desk(post)
        role_by[desk].append(brief_v7.make_blog_item(post, page_date, desk))
    repo = brief_v7.pick_featured_repo(repos or [])
    repo_item = brief_v7.make_repo_item(repo, page_date) if repo else None
    return role_by, macro, repo_item


def render_pages(template, page_date, generated_at, snapshot, takeaways,
                 news, groups, hero=None, new_count=0, day_importance=None,
                 day_verdict=None, weekly=None, weekly_obj=None,
                 cb_alert=None, cb_upcoming=None, cb_results=None,
                 run_health=None, edition=None, day_trends=None):
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    global _COLL_DAY_SETS_CACHE
    _COLL_DAY_SETS_CACHE = None
    tpl = env.get_template(template)

    DOCS_DIR.mkdir(exist_ok=True)
    DAYS_DIR.mkdir(exist_ok=True)
    DATA_DIR.mkdir(exist_ok=True)
    # Skip GitHub Pages' Jekyll build (static site; the build was timing out).
    (DOCS_DIR / ".nojekyll").touch(exist_ok=True)

    # Manifest first: it drives the date select and prev/next links.
    manifest_path = DOCS_DIR / "manifest.json"
    dates = []
    if manifest_path.exists():
        try:
            dates = json.loads(manifest_path.read_text(encoding="utf-8")).get("dates", [])
        except Exception as exc:
            log.warning("Could not read existing manifest (%s); rebuilding", exc)
            dates = []
    if page_date in dates:
        dates.remove(page_date)
    dates.insert(0, page_date)
    dates.sort(reverse=True)
    manifest_path.write_text(json.dumps({"dates": dates}, indent=2),
                             encoding="utf-8")
    log.info("Wrote %s (%d dates)", manifest_path, len(dates))

    ctx = {
        "page_date": page_date,
        "generated_at": generated_at,
        "snapshot": snapshot,
        "takeaways": takeaways,
        "categories": news,
        "indicator_groups": groups,
        "hero": hero or [],
        "new_count": new_count,
        "day_importance": day_importance,
        "day_verdict": day_verdict,
        "day_trends": day_trends,
        "weekly": weekly_obj,
        "cb_alert": cb_alert or [],
        "cb_upcoming": cb_upcoming or [],
        "cb_results": cb_results or [],
        "edition": edition,
    }

    if edition is not None:
        index_html = render_brief_page(tpl, page_date, ".", edition, dates)
    else:
        index_html = tpl.render(**ctx, base=".")
    (DOCS_DIR / "index.html").write_text(index_html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "index.html")

    if edition is not None:
        day_html = render_brief_page(tpl, page_date, "..", edition, dates)
    else:
        day_html = tpl.render(**ctx, base="..")
    day_path = DAYS_DIR / f"{page_date}.html"
    day_path.write_text(day_html, encoding="utf-8")
    log.info("Wrote %s", day_path)

    # Standalone saved-news archive page (static shell; content is
    # client-side from localStorage/Firebase).
    archive_tpl = env.get_template("archive.html.j2")
    cctx = _collection_ctx(".", page_date, generated_at, "archive")
    cctx["categories"] = news
    archive_html = archive_tpl.render(**cctx)
    (DOCS_DIR / "archive.html").write_text(archive_html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "archive.html")

    # Markets tab: all indicator charts + figures, loaded client-side from
    # data/indicators.json so every page share one 10y dataset.
    markets_tpl = env.get_template("markets.html.j2")
    cctx = _collection_ctx(".", page_date, generated_at, "markets")
    cctx.update({"categories": [], "is_markets": True})
    markets_html = markets_tpl.render(**cctx)
    (DOCS_DIR / "markets.html").write_text(markets_html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "markets.html")

    # Raw structured data for debugging. Indicator series are NOT included
    # (they live in data/indicators.json) so day files stay small.
    # run_health records how degraded the run was (short/empty categories,
    # repeats refused, fallback coverage, extraction/link coverage) — the
    # step summary is ephemeral, so without this a thin day is undiagnosable
    # after the fact.
    raw = {
        "date": page_date,
        "generated_at": generated_at,
        "snapshot": snapshot,
        "takeaways": takeaways,
        "day_importance": day_importance,
        "day_verdict": day_verdict,
        "day_trends": day_trends,
        "weekly": weekly_obj,
        "cb_alert": cb_alert or [],
        "cb_upcoming": cb_upcoming or [],
        "cb_results": cb_results or [],
        "categories": news,
        "indicator_groups": indicator_summary(groups),
        "run_health": run_health or {},
        "editorial": (brief_v7.editorial_record(edition)
                      if edition is not None else None),
    }
    data_path = DATA_DIR / f"{page_date}.json"
    data_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False),
                         encoding="utf-8")
    log.info("Wrote %s", data_path)

    write_indicators_json(groups, generated_at)


def _load_history_days(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return {d.get("date"): d for d in data.get("days", [])
                if isinstance(d, dict) and d.get("date")}
    except Exception:
        return {}


def rebuild_briefs(from_date):
    """Offline rebuild: re-render brief pages >= from_date from archived day
    JSON + histories (no network, no model calls), then index.html."""
    global _COLL_DAY_SETS_CACHE
    _COLL_DAY_SETS_CACHE = None
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    tpl = env.get_template("brief_v7.html.j2")

    manifest_path = DOCS_DIR / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        dates = manifest.get("dates", [])
    except Exception:
        dates = []
    have_data = sorted({p.stem for p in DATA_DIR.glob("????-??-??.json")},
                       reverse=True)
    dates = sorted({d for d in dates
                    if (DATA_DIR / f"{d}.json").exists()},
                   reverse=True)
    if not dates:
        dates = have_data
    analytics_days = _load_history_days(ANALYTICS_HISTORY_PATH)
    repo_days = _load_history_days(REPO_RADAR_HISTORY_PATH)
    try:
        indicators_doc = json.loads(
            (DATA_DIR / "indicators.json").read_text(encoding="utf-8"))
    except Exception:
        indicators_doc = None

    def build_one(page_date):
        day_json = json.loads(
            (DATA_DIR / f"{page_date}.json").read_text(encoding="utf-8"))
        role_by, macro, repo_item = brief_v7.archive_day_to_inputs(
            day_json, page_date, analytics_days.get(page_date),
            repo_days.get(page_date))
        editorial = day_json.get("editorial")
        if isinstance(editorial, dict) and editorial:
            editorial = dict(editorial)
            if not editorial.get("also_why"):
                editorial["also_why"] = {
                    a["url"]: a["why"]
                    for a in editorial.get("also") or []
                    if isinstance(a, dict) and a.get("url") and a.get("why")
                }
        return brief_v7.build_edition(
            page_date, day_json.get("generated_at", ""), role_by, macro,
            repo_item, summary=day_json.get("indicator_groups"),
            indicators_doc=indicators_doc,
            cb_upcoming=day_json.get("cb_upcoming"),
            editorial=editorial if isinstance(editorial, dict) else None,
            day_trends=day_json.get("day_trends"))

    built = 0
    latest = None
    for page_date in [d for d in dates if d >= from_date]:
        try:
            edition = build_one(page_date)
        except Exception:
            log.exception("Rebuild failed for %s", page_date)
            continue
        html = render_brief_page(tpl, page_date, "..", edition, dates)
        (DAYS_DIR / f"{page_date}.html").write_text(html, encoding="utf-8")
        if latest is None:
            latest = (page_date, edition)
        built += 1
        log.info("Rebuilt %s", page_date)

    if latest is None and dates:
        latest_date = dates[0]
        latest = (latest_date, build_one(latest_date))
    if latest is not None:
        page_date, edition = latest
        index_html = render_brief_page(tpl, page_date, ".", edition, dates)
        (DOCS_DIR / "index.html").write_text(index_html, encoding="utf-8")
        log.info("Wrote index.html from %s", page_date)

    rebuild_collection_pages(dates[0] if dates else from_date)
    return built


def _archive_worker_url():
    """WORKER_URL, or the value already embedded in docs/search.html so an
    offline rebuild keeps the Cloudflare proxy URL when the env var is unset."""
    if WORKER_URL:
        return WORKER_URL
    try:
        text = (DOCS_DIR / "search.html").read_text(encoding="utf-8")
    except Exception:
        return ""
    m = re.search(r'var\s+WORKER_URL\s*=\s*"([^"]*)"', text)
    return m.group(1) if m else ""


def rebuild_collection_pages(page_date=None, generated_at=None):
    """Offline: re-render every collection page from local data/histories.
    Pure local file reads; never touches histories, day pages or the network."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    if not page_date:
        dates = _load_manifest_dates()
        page_date = (dates or [datetime.now(HK_TZ).strftime("%Y-%m-%d")])[0]
    if generated_at is None:
        generated_at = ""
        try:
            day_json = json.loads(
                (DATA_DIR / f"{page_date}.json").read_text(encoding="utf-8"))
            generated_at = day_json.get("generated_at", "") or ""
        except Exception:
            generated_at = ""

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    written = []

    def emit(name, html):
        path = DOCS_DIR / name
        path.write_text(html, encoding="utf-8")
        log.info("Wrote %s", path)
        written.append(path)

    cctx = _collection_ctx(".", page_date, generated_at, "archive")
    cctx["categories"] = []
    emit("archive.html", env.get_template("archive.html.j2").render(**cctx))

    cctx = _collection_ctx(".", page_date, generated_at, "markets")
    cctx.update({"categories": [], "is_markets": True})
    emit("markets.html", env.get_template("markets.html.j2").render(**cctx))

    history_days, sources, ratings, total_posts = build_analytics_context()
    cctx = _collection_ctx(".", page_date, generated_at, "analytics")
    cctx.update({
        "days": history_days, "sources": sources, "ratings": ratings,
        "total_posts": total_posts, "daily_max": ANALYTICS_DAILY_MAX,
        "is_analytics": True,
    })
    emit("analytics.html",
         env.get_template("analytics.html.j2").render(**cctx))

    (history_days, categories, languages,
     star_tiers, total_repos) = build_repo_radar_context()
    cctx = _collection_ctx(".", page_date, generated_at, "repo_radar")
    cctx.update({
        "days": history_days, "facet_categories": categories,
        "facet_languages": languages, "facet_star_tiers": star_tiers,
        "total_repos": total_repos, "is_repo_radar": True,
    })
    emit("repo-radar.html",
         env.get_template("repo_radar.html.j2").render(**cctx))

    cctx = _collection_ctx(".", page_date, generated_at, "search")
    cctx.update({"is_search": True, "worker_url": _archive_worker_url()})
    emit("search.html", env.get_template("search.html.j2").render(**cctx))

    rules = None
    if AUTOPILOT_DATA.exists():
        try:
            rules = json.loads(AUTOPILOT_DATA.read_text(encoding="utf-8"))
        except Exception:
            log.warning("autopilot_rules.json unreadable; rendering empty page")
            rules = None
    cctx = _collection_ctx(".", page_date, generated_at, "autopilot")
    cctx.update({"autopilot_rules": rules, "is_autopilot": True})
    env.filters["email_wbr"] = _email_wbr
    emit("autopilot.html",
         env.get_template("autopilot.html.j2").render(**cctx))

    render_econ_page(generated_at, page_date)
    written.append(DOCS_DIR / "calendar.html")

    return written


def render_analytics_page(page_date, generated_at, blogs_meta):
    """Render the Analytics (blog digest) page + raw debug JSON.

    The page shows the cumulative history as collapsible per-day sections
    (today open by default, newest first) plus Source / Importance filters
    over that history; today's run is also appended to the history store."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    update_analytics_history(page_date, generated_at, blogs_meta)

    history_days, sources, ratings, total_posts = build_analytics_context()

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    cctx = _collection_ctx(".", page_date, generated_at, "analytics")
    cctx.update({
        "days": history_days, "sources": sources, "ratings": ratings,
        "total_posts": total_posts, "daily_max": ANALYTICS_DAILY_MAX,
        "is_analytics": True,
    })
    html = env.get_template("analytics.html.j2").render(**cctx)
    (DOCS_DIR / "analytics.html").write_text(html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "analytics.html")
    payload = {"generated_at": generated_at, "blogs": blogs_meta}
    ANALYTICS_DATA_PATH.write_text(
        json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    log.info("Wrote %s", ANALYTICS_DATA_PATH)


def render_repo_radar_page(page_date, generated_at, repos):
    """Render the Repo Radar page + raw debug JSON.

    Like Analytics: cumulative per-day history as collapsible sections
    (today open by default) with Category / Language / Stars filters over that
    history, and today's run is appended to the history."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    update_repo_radar_history(page_date, generated_at, repos)

    (history_days, categories, languages,
     star_tiers, total_repos) = build_repo_radar_context()

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    # Prefixed facet names on purpose: the Category facet aggregates are bound
    # to `facet_categories` so they never collide with the brief's `categories`
    # context variable (used for category labels/ordering).
    cctx = _collection_ctx(".", page_date, generated_at, "repo_radar")
    cctx.update({
        "days": history_days, "facet_categories": categories,
        "facet_languages": languages, "facet_star_tiers": star_tiers,
        "total_repos": total_repos, "is_repo_radar": True,
    })
    html = env.get_template("repo_radar.html.j2").render(**cctx)
    (DOCS_DIR / "repo-radar.html").write_text(html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "repo-radar.html")
    payload = {"generated_at": generated_at, "repos": repos}
    REPO_RADAR_DATA_PATH.write_text(
        json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    log.info("Wrote %s", REPO_RADAR_DATA_PATH)


def render_search_page(generated_at, page_date=None):
    """Render the Search page (keyword + semantic RAG)."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    cctx = _collection_ctx(".", page_date, generated_at, "search")
    cctx.update({"is_search": True, "worker_url": _archive_worker_url()})
    html = env.get_template("search.html.j2").render(**cctx)
    (DOCS_DIR / "search.html").write_text(html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "search.html")


AUTOPILOT_DATA = ROOT / "data" / "autopilot_rules.json"


def render_autopilot_page(generated_at, page_date=None):
    """Render the Outlook Autopilot rules page (auto-read list + whitelist).

    Data comes from `data/autopilot_rules.json`, refreshed by
    `scripts/sync_autopilot.py` from the outlook-autopilot repo. If the file is
    missing, the page renders an empty note instead of failing (non-fatal).
    """
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_PATH.parent)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    rules = None
    if AUTOPILOT_DATA.exists():
        try:
            rules = json.loads(AUTOPILOT_DATA.read_text(encoding="utf-8"))
        except Exception:
            log.warning("autopilot_rules.json unreadable; rendering empty page")
            rules = None
    cctx = _collection_ctx(".", page_date, generated_at, "autopilot")
    cctx.update({"autopilot_rules": rules, "is_autopilot": True})
    env.filters["email_wbr"] = _email_wbr
    html = env.get_template("autopilot.html.j2").render(**cctx)
    (DOCS_DIR / "autopilot.html").write_text(html, encoding="utf-8")
    log.info("Wrote %s", DOCS_DIR / "autopilot.html")


# ---------------------------------------------------------------------------

def check_outputs(page_date, generated_at, news, groups):
    """Validate what was generated. Returns a list of problems (empty = ok)."""
    problems = []
    required = [
        DOCS_DIR / "index.html",
        DOCS_DIR / "markets.html",
        DOCS_DIR / "archive.html",
        DOCS_DIR / "analytics.html",
        DOCS_DIR / "repo-radar.html",
        DOCS_DIR / "calendar.html",
        DOCS_DIR / "search.html",
        DOCS_DIR / "autopilot.html",
        DATA_DIR / f"{page_date}.json",
        DATA_DIR / "indicators.json",
        DATA_DIR / "analytics.json",
        DATA_DIR / "repo_radar.json",
    ]
    for p in required:
        if not p.exists() or p.stat().st_size == 0:
            problems.append(f"missing or empty output: {p.name}")

    # Every page (brief + collections) must use the shared v7 shell.
    for html_name in ("index.html", "markets.html", "archive.html",
                      "analytics.html", "repo-radar.html", "calendar.html",
                      "search.html", "autopilot.html"):
        p = DOCS_DIR / html_name
        if p.exists() and p.stat().st_size:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if 'class="topbar"' not in txt:
                problems.append(f"{html_name} is missing the v7 topbar")
            if 'id="library-modal"' not in txt:
                problems.append(f"{html_name} is missing the v7 library modal")
            if 'class="section-nav"' not in txt:
                problems.append(f"{html_name} is missing the v7 section nav")
            if 'class="sidebar"' in txt:
                problems.append(f"{html_name} still contains the legacy sidebar")

    # The v7 brief page must be the real layout, not a stale/fallback page.
    for html_name in ("index.html", f"days/{page_date}.html"):
        p = DOCS_DIR / html_name
        if p.exists() and p.stat().st_size:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if 'class="edition-head"' not in txt or 'class="full-edition"' not in txt:
                problems.append(
                    f"{html_name} does not contain the v7 brief layout")
            if 'class="trend-box"' not in txt:
                problems.append(
                    f"{html_name} is missing the daily trend box")

    # Per-day JSON structure.
    try:
        raw = json.loads((DATA_DIR / f"{page_date}.json")
                         .read_text(encoding="utf-8"))
    except Exception as exc:
        problems.append(f"day json unreadable: {exc}")
    else:
        if raw.get("generated_at") != generated_at:
            problems.append("day json generated_at mismatch")
        if not raw.get("categories"):
            problems.append("day json has no categories")
        for cat in raw.get("categories") or []:
            # A category MAY have no items: with a hard 24h cutoff, running
            # short is the intended behavior when nothing fresh exists.
            if not isinstance(cat.get("items"), list):
                problems.append(f"category '{cat.get('id')}' items not a list")
        if not isinstance(raw.get("takeaways"), list) or not raw["takeaways"]:
            problems.append("no takeaways generated")
        if not raw.get("snapshot"):
            problems.append("snapshot empty")
        dt = raw.get("day_trends")
        if not isinstance(dt, dict):
            problems.append("day_trends missing or not an object")
        else:
            for k in ("market", "ai_dev", "ai_econ"):
                v = dt.get(k)
                if not isinstance(v, int) or isinstance(v, bool) or v < -2 or v > 2:
                    problems.append(f"day_trends[{k}] invalid: {v!r}")

    # indicators.json completeness.
    try:
        ind = json.loads((DATA_DIR / "indicators.json")
                         .read_text(encoding="utf-8"))
    except Exception as exc:
        problems.append(f"indicators json unreadable: {exc}")
    else:
        have = set()
        for gr in ind.get("groups") or []:
            for it in gr.get("items") or []:
                have.add(it.get("label"))
        for gr in INDICATOR_GROUPS:
            for item in gr["items"]:
                if item["label"] not in have:
                    problems.append(f"missing indicator: {item['label']}")

    # AI coverage: with a key set, a fully-heuristic run is a systemic
    # failure (retired model, wrong key, location block) — fail loudly rather
    # than silently publishing a degraded brief. That only holds when news
    # actually arrived: zero collected stories is an upstream RSS failure, and
    # blaming Gemini for it (as this check used to) hides the real cause.
    collected = sum(len(c.get("items") or []) for c in (news or []))
    if news and not collected:
        # Name the actual failure, since it decides what the operator does: a
        # category Google errored on (including a 4xx bad query, which is
        # never retried) needs a different response from one Google answered
        # with a 200 that parsed to nothing (a captcha/consent page).
        errored = len(RSS_FAILED_CATEGORIES)
        unparseable = len(RSS_EMPTY_CATEGORIES)
        failed = errored + unparseable
        if failed >= len(news):
            causes = []
            if errored:
                causes.append(f"{errored} unreachable/erroring "
                              "(HTTP error or timeout)")
            if unparseable:
                causes.append(f"{unparseable} returned nothing parseable "
                              "(HTTP 200 with an empty or malformed feed)")
            problems.append(
                f"all {len(news)} news feeds failed: {'; '.join(causes)} — "
                "nothing published")
        elif failed:
            causes = []
            if errored:
                causes.append(f"{errored} unreachable/erroring")
            if unparseable:
                causes.append(f"{unparseable} returned nothing parseable")
            problems.append(
                f"{failed} of {len(news)} news feeds failed "
                f"({', '.join(causes)}) and no news items collected at all — "
                "nothing published")
        else:
            problems.append(
                "no news items collected at all (every reachable feed had "
                "nothing inside the 24h window) — nothing published")
    elif GEMINI_API_KEY and collected and AI_SUMMARIES["ok"] == 0:
        problems.append(
            "no AI summaries at all despite GEMINI_API_KEY "
            f"({AI_SUMMARIES['heuristic']} categories heuristic) — "
            "systemic Gemini failure")

    # A run partly served by the fallback feed is degraded, not failed: the
    # brief is still publishable, so this stays a warning — --check must
    # never withhold the day's brief over a second-choice news source.
    if RSS_FALLBACK_CATEGORIES:
        log.warning("%d of %d news categories were served by the fallback "
                    "feed: %s", len(RSS_FALLBACK_CATEGORIES), len(news or []),
                    ", ".join(sorted(RSS_FALLBACK_CATEGORIES)))

    # Analytics + Repo Radar pages must be structurally valid when present;
    # empty source sets are fine (pages render with an empty-note).
    try:
        ana = json.loads(ANALYTICS_DATA_PATH.read_text(encoding="utf-8"))
        if not isinstance(ana.get("blogs"), list):
            problems.append("analytics.json blogs not a list")
    except Exception as exc:
        problems.append(f"analytics json unreadable: {exc}")
    try:
        hist = json.loads(ANALYTICS_HISTORY_PATH.read_text(encoding="utf-8"))
        if not isinstance(hist.get("days"), list):
            problems.append("analytics history days not a list")
        # today's run must have written its entry
        elif not any(d.get("date") == page_date for d in hist["days"]):
            problems.append(f"analytics history missing entry for {page_date}")
    except Exception as exc:
        problems.append(f"analytics history unreadable: {exc}")
    try:
        rr = json.loads(REPO_RADAR_DATA_PATH.read_text(encoding="utf-8"))
        if not isinstance(rr.get("repos"), list):
            problems.append("repo_radar.json repos not a list")
    except Exception as exc:
        problems.append(f"repo radar json unreadable: {exc}")
    try:
        rrh = json.loads(REPO_RADAR_HISTORY_PATH.read_text(encoding="utf-8"))
        if not isinstance(rrh.get("days"), list):
            problems.append("repo radar history days not a list")
        elif not any(d.get("date") == page_date for d in rrh["days"]):
            problems.append(f"repo radar history missing entry for {page_date}")
    except Exception as exc:
        problems.append(f"repo radar history unreadable: {exc}")
    try:
        si = json.loads(SEARCH_INDEX_PATH.read_text(encoding="utf-8"))
        if not isinstance(si.get("items"), list):
            problems.append("search index items not a list")
        elif si.get("version") != SEARCH_INDEX_VERSION:
            # Only reachable if build_search_index never wrote (it is called
            # from a non-fatal block) — that must not block the whole brief.
            log.warning("Search index is version %s, expected %s "
                        "(semantic search may be degraded)",
                        si.get("version"), SEARCH_INDEX_VERSION)
        # A missing-embedding index only degrades search to keyword-only,
        # which is an explicit fallback — warn rather than block the push.
        items = si.get("items")
        if isinstance(items, list) and items and \
                not any(i.get("embedding") for i in items):
            log.warning("Search index carries no embeddings; "
                        "semantic search is keyword-only until re-embedded")
        # GitHub rejects any file over 100 MB, which silently blocked every
        # brief from 2026-09-30 until the index was slimmed down. Checked
        # regardless of version: a stale index is exactly the oversized case.
        size = SEARCH_INDEX_PATH.stat().st_size
        if size > SEARCH_INDEX_HARD_LIMIT:
            problems.append(
                f"search index {size / 1048576:.1f} MB exceeds the "
                f"{SEARCH_INDEX_HARD_LIMIT / 1048576:.0f} MB safety limit")
    except Exception as exc:
        problems.append(f"search index unreadable: {exc}")
    try:
        cb = json.loads(CB_WATCH_PATH.read_text(encoding="utf-8"))
        if not isinstance(cb.get("events"), list):
            problems.append("cb_watch.json events not a list")
    except Exception as exc:
        problems.append(f"cb watch json unreadable: {exc}")
    try:
        econ = json.loads(ECON_INDEX_PATH.read_text(encoding="utf-8"))
        months = econ.get("months")
        if not isinstance(months, list) or not months:
            problems.append("econ_index.json months missing/empty")
        else:
            cur = page_date[:7]
            month_file = ECON_DIR / f"{cur}.json"
            if not month_file.exists():
                problems.append(f"econ month file missing for {cur}")
            else:
                data = json.loads(month_file.read_text(encoding="utf-8"))
                if not isinstance(data.get("events"), list):
                    problems.append(f"econ {cur} events not a list")
    except Exception as exc:
        problems.append(f"econ calendar json unreadable: {exc}")
    return problems


def print_summary(page_date, generated_at, news, takeaways, groups, snapshot,
                  problems, analytics_blogs=None, repos=None,
                  cb_alert=None, cb_upcoming=None, cb_results=None,
                  econ_stats=None, run_health=None):
    """Console + GitHub Actions step-summary report of the run."""
    ind_ok = sum(1 for gr in groups for it in gr["items"]
                 if it["last"] is not None)
    ind_total = sum(len(gr["items"]) for gr in groups)
    ok, heur = AI_SUMMARIES["ok"], AI_SUMMARIES["heuristic"]
    ai_line = f"{ok}/{ok + heur} AI" + (f", {heur} heuristic" if heur else "")
    ex_att, ex_ok = (ARTICLE_EXTRACT_STATS["attempted"],
                     ARTICLE_EXTRACT_STATS["extracted"])
    link_att, link_ok = (PUBLISHER_LINK_STATS["attempted"],
                         PUBLISHER_LINK_STATS["resolved"])
    # Extraction coverage is reported, never enforced. Failing extraction
    # degrades the bullets — they fall back to the RSS blurb — but the brief
    # itself is still useful, and withholding the whole day's output over
    # digest-only summaries would be the worse outcome. Zero coverage is still
    # worth flagging, since it means the extraction path has died again.
    if ex_att and not ex_ok:
        log.warning("Article extraction yielded 0/%d articles across every "
                    "category (all summaries are digest-only)", ex_att)
    # Publisher-link coverage is reported for the same reason, and is a
    # different number on purpose: a paywalled or JS-only article resolves
    # without extracting. Zero means every headline still links through
    # Google's redirect, which is the failure this metric exists to show.
    if link_att and not link_ok:
        log.warning("Publisher link resolution yielded 0/%d links across "
                    "every category (every headline keeps its Google News "
                    "redirect URL)", link_att)
    analytics_posts = sum(len(b.get("posts", [])) for b in (analytics_blogs or []))
    lines = [
        f"## Daily Market Brief — {page_date}",
        "",
        f"- **Generated:** {generated_at}",
        f"- **AI summaries:** {ai_line}",
        f"- **Takeaways:** {len(takeaways)}",
        f"- **Indicators:** {ind_ok}/{ind_total} ok",
        f"- **Snapshot items:** {len(snapshot)}",
        f"- **Article extraction:** {ex_ok}/{ex_att} extracted",
        f"- **Publisher links:** {link_ok}/{link_att} resolved",
        f"- **Analytics:** {analytics_posts} new post(s) "
        f"from {len(analytics_blogs or [])} blog(s)",
        f"- **Repo Radar:** {len(repos or [])} repo(s)",
        f"- **Central Bank Watch:** {len(cb_alert or [])} alert · "
        f"{len(cb_upcoming or [])} upcoming · {len(cb_results or [])} result(s)",
        f"- **Economic Calendar:** {(econ_stats or {}).get('months', 0)} month "
        f"file(s) · {(econ_stats or {}).get('changed', 0)} refreshed · "
        f"{(econ_stats or {}).get('events', 0)} events",
    ]
    if RSS_FALLBACK_CATEGORIES:
        # Only on a degraded day, so a healthy run's summary reads as before.
        lines.append(
            f"- **Fallback news:** {len(RSS_FALLBACK_CATEGORIES)} of "
            f"{len(news or [])} categories served by Bing News")
    # Same rule for the run-health lines: appended only when non-zero, so a
    # healthy run's summary reads exactly as it did before run_health existed.
    rh = run_health or {}
    if rh.get("repeats_refused"):
        refused = rh["repeats_refused"]
        detail = ", ".join(f"{cid}: {n}" for cid, n in refused.items())
        lines.append(f"- **Repeats refused:** {sum(refused.values())} "
                     f"candidate(s) dropped as already published today "
                     f"({detail})")
    if rh.get("short"):
        detail = ", ".join(f"{cid}: {n}" for cid, n in rh["short"].items())
        lines.append(f"- **Short categories:** {detail}")
    if rh.get("empty"):
        lines.append(f"- **Empty categories:** {', '.join(rh['empty'])}")
    lines.append(f"- **Check:** {'FAILED' if problems else 'PASS'}")
    if problems:
        lines.append("")
        lines.append("Problems:")
        lines += [f"  - {p}" for p in problems]
    text = "\n".join(lines)
    print("\n===== RUN SUMMARY =====")
    print(text)
    print("========================")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except Exception as exc:
            log.warning("Could not write step summary: %s", exc)


def main():
    global _RESOLVE_WARNED
    parser = argparse.ArgumentParser(description="Generate the Daily Market Brief site.")
    parser.add_argument("--check", action="store_true",
                        help="validate outputs and exit non-zero on problems")
    parser.add_argument("--rebuild-from", metavar="YYYY-MM-DD", default=None,
                        help="offline: re-render brief pages from archived "
                             "data for dates >= this, plus index.html and "
                             "the collection pages")
    parser.add_argument("--rebuild-collections", action="store_true",
                        help="offline: re-render collection pages from local "
                             "data/histories without touching histories or "
                             "day pages")
    args = parser.parse_args()

    if args.rebuild_collections:
        written = rebuild_collection_pages()
        log.info("Rebuilt %d collection page(s)", len(written))
        return 0

    if args.rebuild_from:
        built = rebuild_briefs(args.rebuild_from)
        log.info("Rebuilt %d day page(s), index.html and collection pages from %s",
                 built, args.rebuild_from)
        return 0

    now_hk = datetime.now(HK_TZ)
    page_date = now_hk.strftime("%Y-%m-%d")
    generated_at = now_hk.strftime("%Y-%m-%d %H:%M HKT")
    log.info("Daily Market Brief for %s (Gemini: %s)", page_date,
             f"enabled, {gemini_provider()} provider" if GEMINI_API_KEY
             else "disabled, heuristic fallback")

    news = []
    broader_headlines = {}
    # Cross-day dedup: titles from the previous days' briefs are "claimed"
    # up front, so repeat stories rank below fresh ones in every category
    # and fill a slot only as the last resort.
    claimed_recent = load_recent_titles(page_date)
    # Same-day dedup is a hard guarantee instead: a story published by an
    # earlier category of THIS run is never repeated — the category runs
    # short (even empty) instead. Identity is checked on the normalized
    # title (plus a conservative near-duplicate fallback) AND the Google
    # News article token, which is stable for one story across categories.
    claimed_today = set()        # normalized title keys published today
    claimed_today_links = set()  # article tokens published today
    repeats_refused = {}         # category id -> candidates hard-dropped
    cross_day_demoted = 0        # candidates demoted as previous-day repeats
    # Yesterday's titles only — for the "NEW" tag on first-appearance stories.
    yesterday_titles = load_day_titles(page_date, offset=1)
    new_count = 0
    now = time.time()
    # A second main() in one process must not inherit the previous run's
    # fetch failures, coverage counters or one-shot warnings.
    RSS_FAILED_CATEGORIES.clear()
    RSS_EMPTY_CATEGORIES.clear()
    RSS_FALLBACK_CATEGORIES.clear()
    ARTICLE_EXTRACT_STATS["attempted"] = 0
    ARTICLE_EXTRACT_STATS["extracted"] = 0
    PUBLISHER_LINK_STATS["attempted"] = 0
    PUBLISHER_LINK_STATS["resolved"] = 0
    _RESOLVE_WARNED = False
    for category in CATEGORIES:
        top_n = category.get("top_n", DEFAULT_TOP_N)
        candidates = fetch_category_news(category)
        candidates, stats = prepare_candidates(
            candidates, claimed_recent, now,
            prefer_tech=bool(category.get("prefer_tech")))
        cross_day_demoted += stats["cross_dupes"]
        # Same-day dedup is unconditional: drop every candidate already
        # published by an earlier category of this run, however thin the
        # pool gets — a category runs short rather than repeating a story.
        fresh = [c for c in candidates
                 if not is_claimed(c, claimed_today, claimed_today_links)]
        refused = len(candidates) - len(fresh)
        if refused:
            repeats_refused[category["id"]] = refused
            log.warning("%s: refused %d candidate(s) already published by an "
                        "earlier category today — running short rather than "
                        "repeating a story", category["label"], refused)
        candidates = fresh
        # Cross-day repeats stay a last resort: drop them only when enough
        # non-repeats remain to fill the category's slots.
        unique_candidates = [c for c in candidates
                             if not (c["_key"] and c["_key"] in claimed_recent)]
        if len(unique_candidates) >= top_n:
            candidates = unique_candidates
        candidates = candidates[:MAX_SUMMARY_CANDIDATES]
        broader_headlines[category["label"]] = [
            c["title"] for c in candidates[:12] if c.get("title")
        ]
        log.info(
            "%s: %d candidates within 24h (%d stale/undated dropped, "
            "tier1/2/3: %d/%d/%d); "
            "%d cross-day dupe(s) demoted, %d within-category dupe(s) dropped",
            category["label"], stats["candidates"], stats["stale_dropped"],
            stats["tier1"], stats["tier2"], stats["tier3"],
            stats["cross_dupes"], stats["within_dropped"])
        # Index candidates by both title forms so each published item can be
        # matched back to its candidate — the article token lives on the
        # candidate's link, and the model's echoed title differs from the
        # candidate's only by the Google " - Publisher" suffix.
        cand_by_title = {}
        for c in candidates:
            for k in (_title_key(c.get("title")),
                      _title_key(c.get("title"), c.get("source"))):
                if k:
                    cand_by_title.setdefault(k, c)
        attach_article_texts(category, candidates)
        items = summarize_category(category, candidates)
        if items and any(c.get("_fallback") for c in candidates):
            # Recorded only now, after the 24h cutoff: the fallback can return
            # nothing but stale items, and a category that ships zero items
            # must not be reported as "served by Bing News".
            RSS_FALLBACK_CATEGORIES.add(category["label"])
        for item in items:
            key = normalize_title(item["title"])
            item["is_new"] = bool(key) and key not in yesterday_titles
            if item["is_new"]:
                new_count += 1
            if key:
                claimed_today.add(key)
            cand = (cand_by_title.get(
                        _title_key(item["title"], item.get("source")))
                    or cand_by_title.get(_title_key(item["title"])))
            token = article_link_key(cand.get("link", "")) if cand else ""
            if token:
                claimed_today_links.add(token)
        # All selected items are within the 24h window by construction.
        log.info("%s: selected %d/%d items (all within 24h)",
                 category["label"], len(items), top_n)
        if len(items) < top_n:
            log.warning("%s: only %d of %d slots filled "
                        "(no more news within the 24h window)",
                        category["label"], len(items), top_n)
        news.append({
            "id": category["id"],
            "label": category["label"],
            "kind": category.get("kind", "role"),
            "items": items,
        })

    # Health record of the run, committed into the day JSON (render_pages)
    # and echoed in the step summary — the only durable answer to "why was
    # this day thin?". Degraded means: Bing served any category, any
    # category ran short or empty, any same-day repeat was refused, or
    # article extraction yielded nothing.
    ex_att, ex_ok = (ARTICLE_EXTRACT_STATS["attempted"],
                     ARTICLE_EXTRACT_STATS["extracted"])
    link_att, link_ok = (PUBLISHER_LINK_STATS["attempted"],
                         PUBLISHER_LINK_STATS["resolved"])
    ai_ok, ai_heur = AI_SUMMARIES["ok"], AI_SUMMARIES["heuristic"]
    top_n_of = {c["id"]: c.get("top_n", DEFAULT_TOP_N) for c in CATEGORIES}
    run_health = {
        "items": sum(len(c["items"]) for c in news),
        "categories": len(news),
        "short": {c["id"]: len(c["items"]) for c in news
                  if 0 < len(c["items"]) < top_n_of.get(c["id"], 0)},
        "empty": [c["id"] for c in news if not c["items"]],
        "repeats_refused": repeats_refused,
        "cross_day_demoted": cross_day_demoted,
        "fallback_categories": sorted(RSS_FALLBACK_CATEGORIES),
        "extraction": f"{ex_ok}/{ex_att}",
        "publisher_links": f"{link_ok}/{link_att}",
        "ai_summaries": f"{ai_ok}/{ai_ok + ai_heur} AI"
                        + (f", {ai_heur} heuristic" if ai_heur else ""),
    }
    run_health["degraded"] = bool(
        run_health["fallback_categories"] or run_health["empty"]
        or run_health["short"] or repeats_refused
        or (ex_att > 0 and ex_ok == 0))
    if run_health["degraded"]:
        log.warning("Run health: DEGRADED (%s)",
                    json.dumps(run_health, ensure_ascii=False))

    takeaways = build_takeaways(news)
    log.info("Takeaways: %d bullets", len(takeaways))

    groups = fetch_indicators()
    snapshot = build_snapshot(groups)
    log.info("Snapshot: %s", " · ".join(t["text"] for t in snapshot)
             if snapshot else "(empty)")

    day_importance, day_verdict = build_day_importance(news, groups)
    log.info("Day importance: %d/5 — %s", day_importance, day_verdict)

    weekly = build_weekly(page_date, load_week_days(page_date))
    if weekly:
        log.info("Weekly 5: %d items (%s)", len(weekly["items"]),
                 weekly["week"])

    hero = build_hero(groups, load_day_indicators(page_date, offset=1))
    log.info("Hero: %d cells; %d new story(ies)", len(hero), new_count)

    # ---- Analytics (blog digest) — non-fatal -----------------------------
    analytics_blogs = []
    try:
        analytics_blogs = fetch_analytics()
        log.info("Analytics: %d blog(s) with posts in the last 24h",
                 len(analytics_blogs))
    except Exception:
        log.exception("Analytics failed; continuing without it")

    # ---- Repo Radar — non-fatal ------------------------------------------
    repos = []
    try:
        repos = curate_repos(fetch_repo_candidates())
        log.info("Repo Radar: %d repo(s) curated", len(repos))
        attach_repo_images(repos, page_date)
    except Exception:
        log.exception("Repo Radar failed; continuing without it")

    # ---- Search index (keyword + semantic) — non-fatal -------------------
    try:
        build_search_index(page_date, news, analytics_blogs, repos)
    except Exception:
        log.exception("Search index build failed; continuing")

    # ---- Central Bank Watch — non-fatal ----------------------------------
    cb_alert, cb_upcoming, cb_results = [], [], []
    try:
        cb_store = load_cb_store()
        try:
            refresh_cb_store(cb_store, news, generated_at,
                             now_hk.astimezone(timezone.utc))
        except Exception as exc:
            log.warning("Central Bank Watch calendar refresh failed; using "
                        "the last committed store (%s)", exc)
        prune_cb_store(cb_store, now_hk.astimezone(timezone.utc))
        cb_alert, cb_upcoming, cb_results = build_cb_watch(cb_store,
                                                           page_date, now_hk)
        save_cb_store(cb_store, generated_at)
        log.info("Central Bank Watch: %d alert · %d upcoming · %d results",
                 len(cb_alert), len(cb_upcoming), len(cb_results))
    except Exception:
        log.exception("Central Bank Watch failed; continuing without it")

    # ---- Economic Calendar tab — non-fatal -------------------------------
    econ_stats = {"months": 0, "changed": 0, "events": 0, "current": ""}
    try:
        econ_stats = update_econ_calendar(page_date, generated_at)
        log.info("Economic Calendar: %d month file(s) (%d refreshed, %d events)",
                 econ_stats["months"], econ_stats["changed"],
                 econ_stats["events"])
    except Exception:
        log.exception("Economic Calendar update failed; rendering existing data")
    try:
        render_econ_page(generated_at, page_date)
    except Exception:
        log.exception("Economic Calendar page render failed; continuing")

    # ---- v7 brief edition: 80% role desks / 20% macro ----
    day_trends = build_day_trends(
        news, groups, broader_headlines=broader_headlines,
        cb_results=cb_results, analytics_blogs=analytics_blogs)
    log.info("Day trends: Market %+d · AI Dev %+d · AI Econ %+d",
             day_trends["market"], day_trends["ai_dev"], day_trends["ai_econ"])

    role_by_desk, macro_items, repo_item = build_live_brief_inputs(
        news, analytics_blogs, repos, page_date)
    edition = brief_v7.build_edition(
        page_date, generated_at, role_by_desk, macro_items, repo_item,
        groups=groups, cb_upcoming=cb_upcoming, day_trends=day_trends)
    if GEMINI_API_KEY and edition.get("lead"):
        try:
            ed = gemini_editorial(edition["lead"],
                                  [a["item"] for a in edition.get("also", [])],
                                  page_date)
            if ed:
                edition = brief_v7.build_edition(
                    page_date, generated_at, role_by_desk, macro_items,
                    repo_item, groups=groups, cb_upcoming=cb_upcoming,
                    editorial=ed, day_trends=day_trends)
                log.info("Editorial: Gemini copy applied")
        except Exception as exc:
            log.warning("Editorial Gemini failed (%s); using heuristic", exc)

    render_pages("brief_v7.html.j2", page_date, generated_at, snapshot,
                 takeaways, news, groups, hero=hero, new_count=new_count,
                 day_importance=day_importance, day_verdict=day_verdict,
                 weekly_obj=weekly, cb_alert=cb_alert,
                 cb_upcoming=cb_upcoming, cb_results=cb_results,
                 run_health=run_health, edition=edition,
                 day_trends=day_trends)
    render_analytics_page(page_date, generated_at, analytics_blogs)
    render_repo_radar_page(page_date, generated_at, repos)
    render_search_page(generated_at, page_date)
    render_autopilot_page(generated_at, page_date)

    problems = check_outputs(page_date, generated_at, news, groups)
    print_summary(page_date, generated_at, news, takeaways, groups, snapshot,
                  problems, analytics_blogs, repos, cb_alert=cb_alert,
                  cb_upcoming=cb_upcoming, cb_results=cb_results,
                  econ_stats=econ_stats, run_health=run_health)
    if problems:
        for p in problems:
            log.error("CHECK FAIL: %s", p)
        if args.check:
            return 1
    log.info("Done.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("Unrecoverable error")
        sys.exit(1)
