# -*- coding: utf-8 -*-
"""Edition builder for the v7 "Investment AI daily" brief layout.

Pure, offline-safe helpers shared by the daily generator (generate.py) and
the archived-day rebuild command. It turns either fresh pipeline output or an
archived docs/data/<date>.json file into the context rendered by
templates/brief_v7.html.j2:

  * 5 role desks (2 news stories each) + 1 featured Repo Radar pick +
    1 featured Research & blogs post = 12 role items (80%)
  * 3 Macro & markets stories (20%)
  * a lead, one analyst question, 3 "also worth reading" picks
  * 4 market cards with sparklines, "also moving" metrics, calendar line

Nothing here performs network or model calls. The optional Gemini editorial
call lives in generate.py and its result is passed in as `editorial`.
"""

import html
import re
from datetime import date, datetime

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTHS_FULL = ["January", "February", "March", "April", "May", "June",
               "July", "August", "September", "October", "November", "December"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
            "Saturday", "Sunday"]

# (key, label, colour, description) — order is the desk order on the page.
ROLE_DESKS = [
    ("launches", "AI Launches, Tools & Research", "#db2777",
     "Latest model launches, AI products, developer tools and research breakthroughs"),
    ("am", "AI in Asset Management", "#c026d3",
     "Adoption, workflow, vendor and governance moves"),
    ("invest", "AI Investments & Earnings", "#047857",
     "AI economics, credit exposure and earnings"),
    ("research", "AI Research & Evaluation", "#0369a1",
     "Applied research, benchmarks and evaluation design"),
    ("tools", "Models & Developer Tools", "#7c3aed",
     "Models, developer tooling and platform choices"),
    ("infra", "Chips & AI Infrastructure", "#0e7490",
     "Chips, supply chain and data-center buildout"),
    ("repo", "Repo Radar", "#0f766e", "Open-source tools to evaluate"),
]
DESK_META = {k: (label, color, desc) for k, label, color, desc in ROLE_DESKS}
TOPIC_DESK_KEYS = [k for k, _, _, _ in ROLE_DESKS if k != "repo"]
MACRO_KEY = "macro"
MACRO_LABEL = "Macro & markets"
MACRO_COLOR = "#a16207"
MACRO_DESC = "Macro context — 20% of today's edition"

# New pipeline category id -> role desk key.
CATEGORY_DESK = {
    "ai-launches": "launches",
    "ai-asset-mgmt": "am",
    "ai-investments": "invest",
    "ai-research": "research",
    "models-tools": "tools",
    "chips-infra": "infra",
}
NEW_CATEGORY_IDS = set(CATEGORY_DESK) | {"macro"}

DEFAULT_BEAT = {
    "launches": "Launch & release",
    "am": "Workflow & adoption",
    "invest": "AI economics",
    "research": "Evaluation",
    "tools": "Tooling",
    "infra": "Chips & supply",
    "repo": "Tooling",
    "macro": "Macro",
}

PAYWALL_HINTS = ("bloomberg", "wall street journal", "wsj", "financial times",
                 "ft.com", "barron", "seeking alpha", "the information")

# Lead priority: desk importance breaks a rating tie. News desks outrank the
# blog digest and Repo Radar so a repo/tool roundup is never the day's lead
# while substantive news exists.
LEAD_PRIORITY = {"am": 7, "research": 6, "invest": 5, "tools": 4,
                 "infra": 3, "launches": 2, "repo": 1}
DESK_ORDER = {k: i for i, (k, _, _, _) in enumerate(ROLE_DESKS)}

# Keyword vocabulary used for heuristic desk classification (archived-day
# rebuild and blog-post routing).
DESK_KEYWORDS = {
    "launches": ["launch", "launches", "launched", "release", "releases",
                 "released", "unveil", "unveils", "introduces", "announces",
                 "new model", "new tool", "new feature", "open source",
                 "open-source", "skydive", "voyager", "chatgpt", "claude",
                 "gemini", "deepmind", "openai", "anthropic", "deepseek",
                 "breakthrough", "paper"],
    "am": ["asset management", "asset manager", "wealth", "portfolio manager",
           "investment research", "analyst", "survey", "adoption",
           "governance", "regulatory", "compliance", "model risk", "vendor",
           "due diligence", "bank", "banks", "research workflow",
           "enterprise ai", "ai platform", "hallucination", "peer review",
           "investment team", "document analysis", "sovereignty"],
    "invest": ["earnings", "revenue", "guidance", "backlog", "orders",
               "credit", "debt", "financing", "capex", "valuation", "etf",
               "fund", "securitization", "bond", "monetization", "selloff",
               "investment", "spending", "raise", "raises", "funding",
               "customer", "demand", "pricing", "outlook", "stock", "shares",
               "market", "lease", "leasing", "yield", "investors", "capital"],
    "research": ["research", "researchers", "study", "paper", "benchmark",
                 "evaluation", "eval", "accuracy", "dataset", "hallucination",
                 "rerun", "reproduce", "peer review", "preprint",
                 "methodology", "experiment", "scientific", "quantum",
                 "molecule", "medical", "model performance", "agents share"],
    "tools": ["openai", "anthropic", "claude", "gemini", "chatgpt", "model",
              "llm", "agent", "agents", "developer", "api", "mcp", "tool",
              "pricing", "enterprise", "copilot", "platform", "assistant",
              "coding", "open-source", "workflow", "apps", "device"],
    "infra": ["chip", "chips", "semiconductor", "nvidia", "amd", "broadcom",
              "tsmc", "foundry", "packaging", "data center", "data-center",
              "datacenter", "cooling", "power", "grid", "hyperscale",
              "capacity", "wafer", "memory", "hbm", "infrastructure",
              "ascend", "gpu", "compute", "leasing", "lease"],
}

# Legacy (pre-v7) news category -> base relevance per role desk.
LEGACY_BASE = {
    "tech": {"am": 1, "tools": 2, "invest": 1},
    "ai": {"tools": 3, "am": 1, "invest": 1},
    "china-ai": {"infra": 2, "tools": 2, "invest": 1},
    "ai-research": {"research": 5, "tools": 1},
    "semis": {"infra": 5},
    "data-center": {"infra": 4, "invest": 2},
    "equity": {"invest": 2},
    "fixed-income": {"invest": 2},
}
LEGACY_MACRO = {"global-macro": 4, "china": 3, "hk": 2,
                "fixed-income": 2, "equity": 1}


# ---------------------------------------------------------------------------
# small formatting helpers
# ---------------------------------------------------------------------------

def _esc(s):
    return html.escape(str(s), quote=True)


def _clamp_rating(value, default=3):
    try:
        return max(1, min(5, int(value)))
    except (TypeError, ValueError):
        return default


INDICATOR_DEFS = [
    ("market", "Financial Market", "Market"),
    ("ai_dev", "AI Development", "AI Dev"),
    ("ai_econ", "AI Economics & Monetization", "AI Econ"),
]
TREND_LABELS = {
    -2: "Strong negative",
    -1: "Negative",
    0: "Neutral",
    1: "Positive",
    2: "Strong positive",
}


def _clamp_trend(value, default=0):
    try:
        return max(-2, min(2, int(round(float(value)))))
    except (TypeError, ValueError):
        return default


def format_signed(score):
    return f"+{score}" if score > 0 else str(score)


def normalize_indicators(raw):
    """Normalize a {market, ai_dev, ai_econ} dict (-2..+2) into display dicts.

    Returns None when raw is missing or carries none of the three keys so
    archived pre-indicator days render cleanly without fake scores.
    """
    if not isinstance(raw, dict):
        return None
    if not any(k in raw and raw.get(k) is not None
               for k, _, _ in INDICATOR_DEFS):
        return None
    out = []
    for key, label, short in INDICATOR_DEFS:
        score = _clamp_trend(raw.get(key), 0)
        out.append({
            "key": key,
            "label": label,
            "short": short,
            "score": score,
            "signed": format_signed(score),
            "word": TREND_LABELS[score],
            "idx": score + 2,
        })
    return out


def fmt_pub(value):
    """'2026-12-14 11:57 UTC' -> '14 Dec, 11:57 UTC' (other forms pass through)."""
    s = str(value or "").strip()
    if not s:
        return ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}) UTC", s)
    if m:
        return (f"{int(m.group(3))} {MONTHS[int(m.group(2)) - 1]}, "
                f"{m.group(4)}:{m.group(5)} UTC")
    return s


def _read_display(value):
    if value in (None, ""):
        return ""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{n} min read" if n > 0 else ""


def _is_paywalled(source):
    sl = str(source or "").lower()
    return any(h in sl for h in PAYWALL_HINTS)


def _evidence_label(raw):
    source = str(raw.get("source") or "")
    sl = source.lower()
    url = str(raw.get("url") or raw.get("link") or "").lower()
    title = str(raw.get("title") or "").lower()
    bullets = " ".join(str(b) for b in (raw.get("bullets") or [])).lower()
    text = title + " " + bullets
    if source == "GitHub" or "github.com" in url:
        return "Open source"
    if any(d in url for d in ("arxiv.org", "doi.org", "nature.com",
                              "science.org", "ssrn.com")):
        return "Paper"
    if "survey" in text or "survey" in sl:
        return "Survey"
    if "researchers" in text or "study" in text or "benchmark" in text:
        return "Paper coverage"
    if any(b in sl for b in ("openai", "anthropic", "google", "nvidia",
                             "microsoft", "meta")) and "blog" in url:
        return "Vendor claim"
    if any(k in text for k in ("semianalysis", "analyst estimate",
                               "projected", "forecast")):
        return "Analyst estimate"
    return "Reporting"


_BEAT_RULES = [
    ("Evaluation", ("evaluation", "benchmark", "hallucination", "accuracy",
                    "rerun", "peer review", "reproduc", "dataset",
                    "methodology", "eval")),
    ("Policy & export", ("export control", "export", "sanction", "tariff",
                         "regulat", "lawmakers", "bill", "court", "subpoena",
                         "restrict", "compliance", "ban")),
    ("Launch & release", ("launches", "launched", "releases", "released",
                          "unveils", "unveiled", "introduces", "introduced",
                          "announces", "new model", "new tool", "new feature",
                          "open-source model", "early access")),
    ("Vendor & platform", ("vendor", "platform", "partnership", "pricing",
                           "enterprise", "openai", "anthropic", "gemini",
                           "claude", "subscription", "api")),
    ("AI economics", ("earnings", "revenue", "credit", "debt", "financing",
                      "capex", "valuation", "etf", "fund", "bond", "backlog",
                      "monetization", "investor", "stock", "market", "spend",
                      "leases", "lease", "leasing")),
    ("Chips & supply", ("chip", "semiconductor", "packaging", "data center",
                        "data-center", "power", "cooling", "capacity",
                        "wafer", "hbm", "gpu", "foundry", "nvidia")),
    ("Research", ("paper", "study", "researchers", "research", "quantum",
                  "experiment", "scientific")),
    ("Workflow & adoption", ("adoption", "survey", "workflow", "analyst",
                             "portfolio", "productivity")),
]


def _beat_for(desk, raw):
    text = " ".join([
        str(raw.get("title") or ""),
        str(raw.get("reason") or ""),
        " ".join(str(b) for b in (raw.get("bullets") or [])),
    ]).lower()
    for label, keys in _BEAT_RULES:
        if any(k in text for k in keys):
            return label
    return DEFAULT_BEAT.get(desk, "Workflow & adoption")


def _region_for(raw):
    text = (str(raw.get("title") or "") + " "
            + " ".join(str(b) for b in (raw.get("bullets") or []))).lower()
    if any(k in text for k in ("china", "chinese", "huawei", "beijing",
                               "alibaba", "deepseek")):
        return "China"
    return ""


def _finish_item(item, desk):
    label, color, _desc = DESK_META.get(desk, (MACRO_LABEL, MACRO_COLOR, ""))
    item["desk"] = desk
    item["desk_label"] = label
    item["desk_color"] = color
    item["stars_filled"] = "★" * item["rating"]
    item["stars_empty"] = "☆" * (5 - item["rating"])
    item["featured"] = False
    return item


# ---------------------------------------------------------------------------
# item factories
# ---------------------------------------------------------------------------

def make_news_item(raw, desk, page_date):
    rating = _clamp_rating(raw.get("rating"), 3)
    bullets = [str(b) for b in (raw.get("bullets") or []) if str(b).strip()]
    item = {
        "title": str(raw.get("title") or ""),
        "url": str(raw.get("url") or ""),
        "source": str(raw.get("source") or ""),
        "pub": fmt_pub(raw.get("published") or raw.get("pub") or ""),
        "rating": rating,
        "bullets": bullets,
        "read": _read_display(raw.get("read_time")),
        "beat": _beat_for(desk, raw),
        "evidence": _evidence_label(raw),
        "region": _region_for(raw),
        "paywall": _is_paywalled(raw.get("source")),
        "summary": " ".join(bullets[:2]),
        "repo_meta": "",
        "indicators": normalize_indicators(raw.get("indicators")),
    }
    return _finish_item(item, desk)


def make_macro_item(raw, page_date):
    rating = _clamp_rating(raw.get("rating"), 3)
    bullets = [str(b) for b in (raw.get("bullets") or []) if str(b).strip()]
    item = {
        "title": str(raw.get("title") or ""),
        "url": str(raw.get("url") or ""),
        "source": str(raw.get("source") or ""),
        "pub": fmt_pub(raw.get("published") or raw.get("pub") or ""),
        "rating": rating,
        "bullets": bullets,
        "read": _read_display(raw.get("read_time")),
        "beat": "Macro",
        "evidence": _evidence_label(raw),
        "region": "",
        "paywall": _is_paywalled(raw.get("source")),
        "summary": " ".join(bullets[:2]),
        "repo_meta": "",
        "indicators": normalize_indicators(raw.get("indicators")),
    }
    label, color = MACRO_LABEL, MACRO_COLOR
    item["desk"] = MACRO_KEY
    item["desk_label"] = label
    item["desk_color"] = color
    item["stars_filled"] = "★" * rating
    item["stars_empty"] = "☆" * (5 - rating)
    item["featured"] = False
    return item


def classify_blog_desk(post):
    text = (str(post.get("title") or "") + " "
            + " ".join(str(b) for b in (post.get("bullets") or []))).lower()
    scores = {}
    for desk in TOPIC_DESK_KEYS:
        scores[desk] = sum(1 for k in DESK_KEYWORDS[desk] if k in text)
    best = max(TOPIC_DESK_KEYS, key=lambda d: scores[d])
    if scores[best] == 0:
        blog = str(post.get("blog") or "").lower()
        if "semiconductor" in blog or "semiengineering" in blog:
            return "infra"
        if "stratechery" in blog:
            return "tools"
        return "research"
    return best


def make_blog_item(post, page_date, desk=None):
    desk = desk or classify_blog_desk(post)
    bullets = [str(b) for b in (post.get("bullets") or []) if str(b).strip()]
    if not bullets and post.get("summary"):
        bullets = [str(post.get("summary"))[:260]]
    published = post.get("published")
    if not published and post.get("_ts"):
        try:
            published = datetime.utcfromtimestamp(
                float(post["_ts"])).strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            published = ""
    raw = {
        "title": post.get("title") or "",
        "url": post.get("link") or post.get("url") or "",
        "source": post.get("blog") or post.get("source") or "",
        "published": published,
        "bullets": bullets[:2],
        "rating": _clamp_rating(post.get("rating"), 3),
        "reason": "Research & blogs",
        "read_time": post.get("read_time"),
        "indicators": post.get("indicators"),
    }
    item = make_news_item(raw, desk, page_date)
    item["evidence"] = "Analysis"
    item["beat"] = "Research & blogs"
    item["is_blog"] = True
    return item


def pick_featured_repo(repos):
    """Choose the most role-relevant repo from a day's Repo Radar list."""
    if not repos:
        return None
    keywords = [
        ("financ", 5), ("trading", 5), ("quant", 5), ("portfolio", 5),
        ("invest", 4), ("earnings", 4), ("filing", 4), ("sec ", 2),
        ("agent", 4), ("ai", 3), ("llm", 4), ("rag", 4), ("mcp", 4),
        ("research", 3), ("data", 2), ("api", 2), ("document", 3),
        ("spreadsheet", 3), ("table", 2), ("pdf", 2), ("memo", 2),
        ("workflow", 2), ("tool", 1), ("osint", -4), ("game", -4),
        ("phone", -3), ("vpn", -4), ("wallpaper", -4), ("theme", -3),
    ]

    def score(repo):
        text = " ".join([
            str(repo.get("name") or ""),
            str(repo.get("description") or ""),
            str(repo.get("one_liner") or ""),
            " ".join(str(b) for b in (repo.get("bullets") or [])),
        ]).lower()
        return sum(w for k, w in keywords if k in text)

    return max(repos, key=score)


def make_repo_item(repo, page_date):
    d = date.fromisoformat(page_date)
    one = str(repo.get("one_liner") or repo.get("description") or "").strip()
    if not one and repo.get("bullets"):
        one = str(repo["bullets"][0])
    meta_bits = []
    if repo.get("language"):
        meta_bits.append(str(repo["language"]))
    if isinstance(repo.get("stars"), (int, float)):
        meta_bits.append(f"★ {int(repo['stars']):,}")
    item = {
        "title": str(repo.get("name") or repo.get("full_name") or ""),
        "url": str(repo.get("url") or ""),
        "source": "GitHub",
        "pub": f"Repo Radar · {d.day} {MONTHS[d.month - 1]} {d.year}",
        "rating": 4,
        "bullets": [
            one or "An open-source project picked by Repo Radar.",
            ("Run its core workflow on one public filing or dataset; note "
             "setup time, dependencies and whether the output can be "
             "reproduced."),
        ],
        "read": "",
        "beat": "Tooling",
        "evidence": "Open source",
        "region": "",
        "paywall": False,
        "summary": one,
        "repo_meta": " · ".join(meta_bits),
        "is_repo": True,
        "indicators": normalize_indicators(repo.get("indicators")),
    }
    return _finish_item(item, "repo")


def make_bullet_item(raw, desk, page_date):
    """Normalise an item that already carries desk-tagged raw fields."""
    return make_news_item(raw, desk, page_date)


# ---------------------------------------------------------------------------
# archived-day rebuild (legacy 13-category JSON -> v7 desks)
# ---------------------------------------------------------------------------

def _score_legacy(raw, desk):
    title = str(raw.get("title") or "").lower()
    reason = str(raw.get("reason") or "").lower()
    bullets = " ".join(str(b) for b in (raw.get("bullets") or [])).lower()
    total = LEGACY_BASE.get(raw.get("_cat"), {}).get(desk, 0)
    for k in DESK_KEYWORDS[desk]:
        if k in title:
            total += 3
        if k in reason:
            total += 2
        if k in bullets:
            total += 1
    total += (int(raw.get("rating") or 3) - 3)
    return total


def classify_legacy_categories(categories):
    """Map a legacy 13-category day file into role desks + macro items."""
    items = []
    for cat in categories or []:
        if cat.get("id") in LEGACY_BASE:
            for raw in cat.get("items") or []:
                items.append(dict(raw, _cat=cat["id"]))
    for raw in items:
        raw["_scores"] = {d: _score_legacy(raw, d) for d in TOPIC_DESK_KEYS}

    cap = {d: 2 for d in TOPIC_DESK_KEYS}
    assigned = []
    # The old ai-research category maps 1:1 onto the research desk; keep its
    # best two stories there rather than letting a funding/keyword match
    # carry them off to another desk.
    for raw in sorted([r for r in items if r["_cat"] == "ai-research"],
                      key=lambda r: -int(r.get("rating") or 0)):
        if cap["research"] <= 0:
            break
        raw["_desk"] = "research"
        cap["research"] -= 1
        assigned.append(raw)
    ordered = sorted([r for r in items if "_desk" not in r], key=lambda r: (
        -max(r["_scores"].values()), -int(r.get("rating") or 0)))
    for raw in ordered:
        best = max(TOPIC_DESK_KEYS, key=lambda d: raw["_scores"][d])
        if raw["_scores"][best] >= 3 and cap[best] > 0:
            raw["_desk"] = best
            cap[best] -= 1
            assigned.append(raw)
    for desk in TOPIC_DESK_KEYS:
        while cap[desk] > 0:
            cand = [r for r in items
                    if "_desk" not in r and r["_scores"][desk] >= 1]
            if not cand:
                break
            best = max(cand, key=lambda r: (
                r["_scores"][desk], int(r.get("rating") or 0)))
            best["_desk"] = desk
            cap[desk] -= 1
            assigned.append(best)

    used_urls = {r.get("url") for r in assigned}
    macro_pool = []
    for cat in categories or []:
        if cat.get("id") in LEGACY_MACRO:
            for raw in cat.get("items") or []:
                if raw.get("url") in used_urls:
                    continue
                macro_pool.append(dict(raw, _cat=cat["id"]))
    macro_pool.sort(key=lambda r: (
        -int(r.get("rating") or 0) * 10 - LEGACY_MACRO[r["_cat"]],
        r["_cat"]))
    macro = macro_pool[:3]

    by_desk = {d: [] for d in TOPIC_DESK_KEYS}
    for raw in assigned:
        by_desk[raw["_desk"]].append(raw)
    return by_desk, macro


def _top_post(posts):
    valid = [p for p in (posts or []) if p.get("title") and (p.get("link") or p.get("url"))]
    if not valid:
        return None
    return max(valid, key=lambda p: (
        int(p.get("rating") or 0), float(p.get("_ts") or 0)))


def archive_day_to_inputs(day_json, page_date, analytics_day=None, repo_day=None):
    """Build v7 edition inputs from an archived day JSON + history entries.

    Works for both the legacy 13-category archive and days written by the new
    pipeline (categories already use the v7 ids).
    """
    categories = day_json.get("categories") or []
    ids = {c.get("id") for c in categories}
    role_by_desk = {d: [] for d in TOPIC_DESK_KEYS}
    macro_items = []

    # Legacy files also contain an "ai-research" category (under the old
    # 13-category scheme), so require one of the distinctive v7 ids to tell
    # the new structure apart.
    marker_ids = {"ai-launches", "ai-asset-mgmt", "ai-investments",
                  "models-tools", "chips-infra", "macro"}
    if ids & marker_ids:
        for cat in categories:
            desk = CATEGORY_DESK.get(cat.get("id"))
            if desk:
                for raw in cat.get("items") or []:
                    role_by_desk[desk].append(
                        make_news_item(raw, desk, page_date))
            elif cat.get("id") == "macro":
                for raw in cat.get("items") or []:
                    macro_items.append(make_macro_item(raw, page_date))
    else:
        by_desk, macro_raw = classify_legacy_categories(categories)
        for desk, raws in by_desk.items():
            for raw in raws:
                role_by_desk[desk].append(
                    make_news_item(raw, desk, page_date))
        for raw in macro_raw:
            macro_items.append(make_macro_item(raw, page_date))

    # Featured blog post (Analytics history day entry).
    post = _top_post((analytics_day or {}).get("posts"))
    if post:
        desk = classify_blog_desk(post)
        role_by_desk.setdefault(desk, []).append(
            make_blog_item(post, page_date, desk))

    # Featured repo (Repo Radar history day entry).
    repo = pick_featured_repo((repo_day or {}).get("repos"))
    repo_item = make_repo_item(repo, page_date) if repo else None
    return role_by_desk, macro_items, repo_item


# ---------------------------------------------------------------------------
# editorial assembly
# ---------------------------------------------------------------------------

QUESTION_TITLES = {
    "launches": "Should your team test this release?",
    "am": "Where does this fit in your workflow?",
    "invest": "What would change your estimate?",
    "research": "Can you reproduce the result?",
    "tools": "Does it survive your workflow?",
    "infra": "What does the buildout depend on?",
    "repo": "Is this worth 15 minutes?",
    "macro": "What does this change in your base case?",
}


def _question_check(desk):
    return {
        "launches": "Test the release on one representative workflow or "
                    "filing; measure capability gains, latency, privacy "
                    "boundaries and switching cost.",
        "am": "Trace where prompts, filings and logs live, then test the "
              "workflow on one real research task.",
        "invest": "Compare the claim with the primary filing or dataset, then "
                  "test how it changes one estimate or exposure.",
        "research": "Reproduce the check on a public dataset or filing and "
                    "note where the result holds or breaks.",
        "tools": "Run the workflow on the same filings and compare cost per "
                 "verified answer, including retries.",
        "infra": "Trace the claim to booked capacity, signed contracts or "
                 "disclosed orders before changing an estimate.",
        "repo": "Time-box a 15-minute test on one public filing; note setup "
                "cost, dependencies and repeatability.",
        "macro": "Check the release against consensus and prior, then note "
                 "what it changes for rates or the dollar.",
    }.get(desk, "Verify the claim against the primary source and test it on "
                "one live example.")


def derive_question(lead):
    desk = lead.get("desk", "am") if lead else "am"
    bullets = (lead or {}).get("bullets") or []
    action = bullets[-1] if bullets else ""
    if len(bullets) > 1 and len(action) < 25:
        action = " ".join(bullets)
    return {
        "title": QUESTION_TITLES.get(desk, "What should you test today?"),
        "input": action or f"Use {(lead or {}).get('title', 'the lead')} and "
                           "one live example from your desk.",
        "check": _question_check(desk),
        "fails": "The source does not support the claim, or the check cannot "
                 "be reproduced on a representative example.",
    }


def _lead_score(item):
    return (int(item.get("rating") or 0) * 100
            + LEAD_PRIORITY.get(item.get("desk"), 0) * 10)


def _desk_order(item):
    return DESK_ORDER.get(item.get("desk"), 99)


def _clean_question(q):
    if not isinstance(q, dict):
        return None
    out = {}
    for k in ("title", "input", "check", "fails"):
        v = str(q.get(k) or "").strip()
        if not v:
            return None
        out[k] = v
    return out


def build_edition(page_date, generated_at, role_by_desk, macro_items,
                  repo_item=None, groups=None, summary=None,
                  indicators_doc=None, cb_upcoming=None, editorial=None,
                  day_trends=None):
    """Assemble the full template context for one daily edition."""
    editorial = editorial if isinstance(editorial, dict) else {}
    role = {k: list(v) for k, v in (role_by_desk or {}).items()}
    for k in TOPIC_DESK_KEYS:
        role.setdefault(k, [])
    role["repo"] = [repo_item] if repo_item else []
    launches_items = list(role.get("launches", []))
    macro_items = list(macro_items or [])

    all_role = [it for k in list(TOPIC_DESK_KEYS) + ["repo"]
                for it in role.get(k, [])]
    if not all_role and macro_items:
        all_role = list(macro_items)
    for it in all_role + macro_items:
        it["featured"] = False

    # Lead: highest rating, desk priority breaks ties. Prefer desks outside
    # launches and repo so the Lead card and dedicated Quick Read Launches
    # section don't duplicate the same story. An editorial override may name
    # a specific lead URL (only if it exists on the page).
    lead = None
    override_lead_url = editorial.get("lead_url")
    if override_lead_url:
        for it in all_role:
            if it.get("url") == override_lead_url:
                lead = it
                break
    if lead is None and all_role:
        lead_pool = [it for it in all_role
                     if it.get("desk") not in ("launches", "repo")] or all_role
        lead = max(lead_pool, key=lambda it: (_lead_score(it),
                                              -_desk_order(it)))
    if lead is not None:
        lead["featured"] = True

    # Also worth reading: up to 3, preferring distinct desks; Repo Radar and
    # Launches are held back for their own dedicated Quick Read sections.
    remaining = [it for it in all_role if it is not lead]
    news_remaining = [it for it in remaining
                      if it.get("desk") not in ("repo", "launches")]
    cand = sorted(news_remaining,
                  key=lambda it: (-_lead_score(it), _desk_order(it)))
    picked = []
    used_desks = {lead.get("desk")} if lead else set()
    for it in cand:
        if it.get("desk") in used_desks:
            continue
        picked.append(it)
        used_desks.add(it.get("desk"))
        if len(picked) == 3:
            break
    if len(picked) < 3:
        for it in cand:
            if it in picked:
                continue
            picked.append(it)
            if len(picked) == 3:
                break
    also_why = editorial.get("also_why") if isinstance(
        editorial.get("also_why"), dict) else {}
    also = []
    for it in picked:
        it["featured"] = True
        why = str(also_why.get(it.get("url")) or "").strip()
        if not why:
            bullets = it.get("bullets") or []
            why = bullets[1] if len(bullets) > 1 else (
                bullets[0] if bullets else "")
        also.append({"item": it, "why": why})
    for it in launches_items:
        it["featured"] = True
    if repo_item:
        repo_item["featured"] = True

    # Question + lead paragraph.
    question = _clean_question(editorial.get("question")) or (
        derive_question(lead) if lead else None)
    lead_body = str(editorial.get("lead_body") or "").strip()
    if not lead_body and lead:
        lead_body = " ".join((lead.get("bullets") or [])[:2]) or lead.get(
            "summary", "")
    if not editorial.get("lead_body") and lead and len(lead.get("bullets") or []) > 1:
        # Keep the fallback a readable paragraph rather than raw bullets when
        # the two bullets are distinct sentences.
        lead_body = " ".join(lead["bullets"][:2])

    # Desks (only non-empty role desks are rendered; macro is separate).
    desks = []
    for key, label, color, desc in ROLE_DESKS:
        items = role.get(key, [])
        if not items:
            continue
        desks.append({"key": key, "label": label, "color": color,
                      "desc": desc, "items": items, "count": len(items)})

    role_count = sum(len(role.get(k, [])) for k in list(TOPIC_DESK_KEYS) + ["repo"])
    macro_count = len(macro_items)
    total = role_count + macro_count
    if total:
        role_pct = round(100 * role_count / total)
        macro_pct = 100 - role_pct
    else:
        role_pct = macro_pct = 0

    d = date.fromisoformat(page_date)
    weekday = WEEKDAYS[d.weekday()]
    long_date = f"{d.day} {MONTHS_FULL[d.month - 1]} {d.year}"
    gen_label = str(generated_at or "")
    m = re.match(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}) HKT", gen_label)
    if m:
        gen_label = (f"{int(m.group(3))} {MONTHS[int(m.group(2)) - 1]} "
                     f"{m.group(1)}, {m.group(4)}:{m.group(5)} HKT")

    mk = build_markets(groups=groups, summary=summary,
                       indicators_doc=indicators_doc, page_date=page_date)
    calendar_bits = []
    for c in cb_upcoming or []:
        if not isinstance(c, dict):
            continue
        txt = f"{c.get('headline', '')} — {c.get('when', '')}".strip(" —")
        if c.get("expect"):
            txt += f" ({c['expect']})"
        calendar_bits.append(txt)

    featured_count = sum(1 for it in all_role if it.get("featured"))
    quick_remaining = max(0, role_count - featured_count)

    return {
        "page_date": page_date,
        "weekday": weekday,
        "long_date": long_date,
        "generated_label": gen_label,
        "total": total,
        "role_count": role_count,
        "macro_count": macro_count,
        "role_pct": role_pct,
        "macro_pct": macro_pct,
        "lead": lead,
        "lead_body": lead_body,
        "also": also,
        "question": question,
        "launches": launches_items,
        "repo": repo_item,
        "markets": mk["cards"],
        "market_more": mk["more"],
        "calendar": calendar_bits,
        "macro": macro_items,
        "desks": desks,
        "macro_desk": {
            "key": MACRO_KEY, "label": MACRO_LABEL, "color": MACRO_COLOR,
            "desc": MACRO_DESC, "items": macro_items,
            "count": len(macro_items),
        },
        "quick_remaining": quick_remaining,
        "day_trends": normalize_indicators(day_trends),
    }


def editorial_record(edition):
    """Compact editorial choices worth persisting in the day JSON."""
    lead = edition.get("lead") or {}
    return {
        "lead_url": lead.get("url", ""),
        "lead_title": lead.get("title", ""),
        "lead_body": edition.get("lead_body", ""),
        "question": edition.get("question"),
        "also": [{"url": a["item"].get("url", ""),
                  "why": a.get("why", "")} for a in edition.get("also", [])],
        "repo_url": (edition.get("repo") or {}).get("url", ""),
    }


# ---------------------------------------------------------------------------
# markets strip
# ---------------------------------------------------------------------------

def _parse_label(label):
    m = re.match(r"([A-Z][a-z]{2}) (\d{1,2}) '(\d{2})$", str(label).strip())
    if not m:
        return None
    try:
        return date(2000 + int(m.group(3)), MONTHS.index(m.group(1)) + 1,
                    int(m.group(2)))
    except ValueError:
        return None


def _sparkline(values):
    if not values:
        return ""
    lo, hi = min(values), max(values)
    rng = (hi - lo) or 1
    n = len(values)
    out = []
    for i, v in enumerate(values):
        x = 100 * i / (n - 1) if n > 1 else 0
        y = 31 - 27 * (v - lo) / rng
        out.append(f"{x:.1f},{y:.1f}")
    return " ".join(out)


def build_markets(groups=None, summary=None, indicators_doc=None,
                  page_date=None):
    """Cards for S&P 500 / Nasdaq / Hang Seng / US 10Y + extra metrics.

    Accepts either live `groups` (with closes/labels) or an archived day's
    `indicator_groups` summary plus the shared indicators.json series.
    """
    target = date.fromisoformat(page_date) if page_date else None
    snap, series = {}, {}

    if groups:
        for g in groups:
            for it in g.get("items") or []:
                lab = it.get("label")
                snap[lab] = {
                    "kind": it.get("kind", "price"),
                    "last": it.get("last"),
                    "change": it.get("change"),
                    "change_bp": it.get("change_bp"),
                }
                if it.get("closes"):
                    series[lab] = (it.get("closes") or [],
                                   it.get("labels") or [])
    else:
        if summary:
            for g in summary:
                for it in g.get("items") or []:
                    snap[it.get("label")] = {
                        "kind": it.get("kind", "price"),
                        "last": it.get("last"),
                        "change": it.get("change"),
                        "change_bp": it.get("change_bp"),
                    }
        if indicators_doc:
            for g in indicators_doc.get("groups") or []:
                for it in g.get("items") or []:
                    lab = it.get("label")
                    if it.get("closes"):
                        series[lab] = (it.get("closes") or [],
                                       it.get("labels") or [])
                    if lab not in snap:
                        snap[lab] = {
                            "kind": it.get("kind", "price"),
                            "last": it.get("last"),
                            "change": it.get("change"),
                            "change_bp": it.get("change_bp"),
                        }

    def pairs(label):
        closes, labels = series.get(label, ([], []))
        out = []
        for lbl, val in zip(labels, closes):
            if val is None:
                continue
            d = _parse_label(lbl)
            if target is not None and d is not None and d > target:
                continue
            out.append((d, float(val)))
        return out

    def resolve(label):
        """Return (kind, last, change, change_bp) using summary or series."""
        s = snap.get(label) or {}
        kind = s.get("kind") or ("yield" if "yield" in label.lower() else "price")
        last, chg, bp = s.get("last"), s.get("change"), s.get("change_bp")
        p = pairs(label)
        if last is None and p:
            last = p[-1][1]
            if len(p) > 1:
                prev = p[-2][1]
                if kind == "yield":
                    bp = round((last - prev) * 100, 1)
                elif prev:
                    chg = round((last - prev) / prev * 100, 2)
        return kind, last, chg, bp, p

    def card(label):
        kind, last, chg, bp, p = resolve(label)
        if last is None:
            return None
        if kind == "yield":
            value = f"{last:.3f}%"
            delta = f"1D {bp:+.1f} bp" if bp is not None else "1D —"
            num = bp
        else:
            value = f"{last:,.2f}"
            delta = f"1D {chg:+.2f}%" if chg is not None else "1D —"
            num = chg
        cls = "up" if (num or 0) > 0 else ("down" if (num or 0) < 0 else "flat")
        date_txt = f"{p[-1][0].day} {MONTHS[p[-1][0].month - 1]}" if p and p[-1][0] else ""
        points = _sparkline([v for _, v in p[-24:]])
        return {"label": label, "value": value, "change": delta, "cls": cls,
                "date": date_txt, "points": points}

    cards = []
    for label in ("S&P 500", "Nasdaq", "Hang Seng", "US 10Y"):
        c = card(label)
        if c:
            cards.append(c)

    more = []
    for label in ("Nikkei 225", "VIX", "Gold", "WTI Crude", "USD/CNY"):
        kind, last, chg, bp, p = resolve(label)
        if last is None:
            continue
        if label == "USD/CNY":
            value = f"{last:.4f}"
        elif label in ("Gold", "WTI Crude"):
            value = f"${last:,.2f}"
        elif label == "VIX":
            value = f"{last:.2f}"
        else:
            value = f"{last:,.2f}"
        if chg is not None:
            delta = f"{chg:+.2f}%"
            cls = "up" if chg > 0 else ("down" if chg < 0 else "flat")
        elif bp is not None:
            delta = f"{bp:+.1f} bp"
            cls = "up" if bp > 0 else ("down" if bp < 0 else "flat")
        else:
            delta, cls = "—", "flat"
        more.append({"label": label, "value": value, "delta": delta,
                     "cls": cls})
    return {"cards": cards, "more": more}
