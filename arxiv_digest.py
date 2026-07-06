#!/usr/bin/env python3
"""
arXiv cond-mat daily digest
===========================

Every day, fetch new submissions from selected arXiv cond-mat subcategories,
write a bilingual (English + Korean) 3-line summary of each with a local LLM
(Ollama), attach the paper's representative figure and key equations, and email
one digest via Gmail SMTP.

Runs on your own machine on a schedule (cron / launchd / Task Scheduler), since
the LLM is local. The LLM backend is pluggable: LLM_BACKEND=ollama (default) or
=anthropic. Figure/equation extraction lives in enrich.py.

Only the open arXiv version of each paper is used (HTML/ar5iv); paywalled journal
full text is never touched. Figures are copyrighted — personal use is fine, but
redistribution (a product for others) needs CC-licensed papers (check dc:rights).
"""

from __future__ import annotations

import os
import sys
import re
import json
import time
import html
import random
import smtplib
import logging
from datetime import datetime, timezone, timedelta, time as datetime_time
from pathlib import Path
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from urllib.parse import urlencode

import feedparser
import requests

from enrich import enrich_paper

# --------------------------------------------------------------------------- #
# Configuration (override any of these via environment variables)
# --------------------------------------------------------------------------- #

CATEGORIES = [
    "cond-mat.mtrl-sci",   # Materials Science
    "cond-mat.mes-hall",   # Mesoscale & Nanoscale
    "cond-mat.str-el",     # Strongly Correlated Electrons
    "cond-mat.supr-con",   # Superconductivity
]

INCLUDE_ANNOUNCE_TYPES = {"new", "cross"}          # skip "replace" / "replace-cross"

ARXIV_API_BASE = "https://export.arxiv.org/api/query"
ARXIV_REQUEST_DELAY = float(os.environ.get("DIGEST_ARXIV_REQUEST_DELAY", "6.0"))
ARXIV_REQUEST_JITTER = float(os.environ.get("DIGEST_ARXIV_REQUEST_JITTER", "1.5"))
ARXIV_MAX_RETRIES = int(os.environ.get("DIGEST_ARXIV_MAX_RETRIES", "3"))
ARXIV_TIMEOUT = int(os.environ.get("DIGEST_ARXIV_TIMEOUT", "45"))
ARXIV_USER_AGENT = os.environ.get(
    "DIGEST_USER_AGENT",
    "sangjun-digest/1.0 (mailto:kic25134@gmail.com)",
)
ARXIV_API_MAX_RESULTS = int(os.environ.get("DIGEST_API_MAX_RESULTS", "2000"))

# --- LLM backend ---
LLM_BACKEND = os.environ.get("LLM_BACKEND", "ollama").lower()    # ollama | anthropic
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "gemma4:e4b")  # bilingual EN+KO
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", "180"))
OLLAMA_TEMPERATURE = float(os.environ.get("OLLAMA_TEMPERATURE", "0.3"))
ANTHROPIC_MODEL = os.environ.get("DIGEST_MODEL", "claude-haiku-4-5-20251001")

SUMMARY_LANG = os.environ.get("DIGEST_LANG", "bilingual")        # en | ko | bilingual
MAX_PAPERS = int(os.environ.get("DIGEST_MAX_PAPERS", "0"))       # 0 = no cap
MAX_AUTHORS_SHOWN = 8
DIGEST_DATE = os.environ.get("DIGEST_DATE", "").strip()          # YYYY-MM-DD, local date

# --- figure / equation extraction ---
MAX_FIGURES = int(os.environ.get("DIGEST_MAX_FIGURES", "1"))     # figures per paper
MAX_EQUATIONS = int(os.environ.get("DIGEST_MAX_EQUATIONS", "3")) # equations per paper
EMBED_IMAGES = os.environ.get("DIGEST_EMBED_IMAGES", "true").lower() == "true"
FETCH_DELAY = float(os.environ.get("DIGEST_FETCH_DELAY", "1.0")) # delay between arXiv fetches
ENRICH_TIMEOUT = int(os.environ.get("DIGEST_ENRICH_TIMEOUT", "30"))

STATE_PATH = Path(os.environ.get("DIGEST_STATE", "state/seen_ids.json"))
STATE_RETENTION_DAYS = 21

# --- email (Gmail SMTP) ---
GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
EMAIL_TO = os.environ.get("EMAIL_TO", GMAIL_ADDRESS)
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

SEND_WHEN_EMPTY = os.environ.get("DIGEST_SEND_WHEN_EMPTY", "false").lower() == "true"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("digest")


# --------------------------------------------------------------------------- #
# 1. Fetch & parse
# --------------------------------------------------------------------------- #

def resolve_digest_date():
    if not DIGEST_DATE:
        # Default: UTC yesterday — the arXiv business day whose papers were
        # announced the previous US evening (KST noon = UTC 03:00, so
        # "yesterday UTC" is the correct submission window).
        return (datetime.now(timezone.utc) - timedelta(days=1)).date()
    try:
        return datetime.strptime(DIGEST_DATE, "%Y-%m-%d").date()
    except ValueError:
        log.error("Invalid DIGEST_DATE=%r; expected YYYY-MM-DD", DIGEST_DATE)
        sys.exit(2)


def _local_midnight(target_date) -> datetime:
    # astimezone() on a naive datetime treats it as system-local time.
    return datetime.combine(target_date, datetime_time.min).astimezone()


def _date_bounds_utc(target_date) -> tuple[datetime, datetime]:
    # Use target_date as the full UTC day window (00:00–23:59 UTC).
    # resolve_digest_date() already computes the correct UTC date to query
    # (UTC yesterday by default), so we just convert it to midnight bounds here.
    start_utc = datetime(target_date.year, target_date.month, target_date.day,
                         0, 0, 0, tzinfo=timezone.utc)
    end_utc   = datetime(target_date.year, target_date.month, target_date.day,
                         23, 59, 0, tzinfo=timezone.utc)
    return start_utc, end_utc


def _arxiv_date(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def _api_url(category: str, start_utc: datetime, end_utc: datetime) -> str:
    query = (
        f"cat:{category} AND "
        f"submittedDate:[{_arxiv_date(start_utc)} TO {_arxiv_date(end_utc)}]"
    )
    params = {
        "search_query": query,
        "start": 0,
        "max_results": ARXIV_API_MAX_RESULTS,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    return f"{ARXIV_API_BASE}?{urlencode(params)}"


def _sleep_between_arxiv_requests() -> None:
    delay = ARXIV_REQUEST_DELAY + random.uniform(0, ARXIV_REQUEST_JITTER)
    log.info("Waiting %.1fs before next arXiv category request", delay)
    time.sleep(delay)


def _looks_like_xml(text: str, content_type: str) -> bool:
    prefix = text.lstrip()[:64].lower()
    return "xml" in content_type.lower() or prefix.startswith("<?xml") or prefix.startswith("<feed")


def _fetch_feed(url: str, category: str):
    headers = {
        "User-Agent": ARXIV_USER_AGENT,
        "Accept": "application/atom+xml, application/xml;q=0.9, */*;q=0.1",
    }
    for attempt in range(1, ARXIV_MAX_RETRIES + 1):
        try:
            response = requests.get(url, headers=headers, timeout=ARXIV_TIMEOUT)
            content_type = response.headers.get("Content-Type", "")
            if response.status_code != 200:
                raise RuntimeError(f"HTTP {response.status_code} content-type={content_type!r}")
            if not _looks_like_xml(response.text, content_type):
                preview = re.sub(r"\s+", " ", response.text[:200]).strip()
                raise RuntimeError(f"non-XML response content-type={content_type!r} body={preview!r}")

            feed = feedparser.parse(response.text)
            if feed.bozo:
                raise RuntimeError(f"malformed feed: {feed.bozo_exception}")
            return feed
        except Exception as exc:
            log.warning(
                "  arXiv fetch failed for %s (attempt %d/%d): %s",
                category, attempt, ARXIV_MAX_RETRIES, exc,
            )
            if attempt < ARXIV_MAX_RETRIES:
                backoff = attempt * 15 + random.uniform(0, 5)
                log.info("  retrying %s after %.1fs", category, backoff)
                time.sleep(backoff)
    return None


def fetch_entries(target_date) -> tuple[list[dict], bool, list[str]]:
    """Fetch category API queries sequentially.

    Returns (papers, fetch_ok, failed_categories). A valid XML feed with zero
    entries is success; HTTP errors, non-XML responses, and malformed XML are
    failures and must not be mistaken for "0 papers".
    """
    start_utc, end_utc = _date_bounds_utc(target_date)
    log.info(
        "Target date: %s UTC (%s to %s GMT)",
        target_date.isoformat(), _arxiv_date(start_utc), _arxiv_date(end_utc),
    )
    papers: dict[str, dict] = {}
    fetch_ok = False
    failed_categories: list[str] = []
    for i, cat in enumerate(CATEGORIES):
        if i > 0:
            _sleep_between_arxiv_requests()
        url = _api_url(cat, start_utc, end_utc)
        log.info("Fetching %s", url)
        feed = _fetch_feed(url, cat)
        if feed is None:
            failed_categories.append(cat)
            continue
        fetch_ok = True
        log.info("  %d entries", len(feed.entries))
        total = int(feed.feed.get("opensearch_totalresults", len(feed.entries)) or 0)
        if total > len(feed.entries):
            log.warning("  returned %d of %d results; raise DIGEST_API_MAX_RESULTS", len(feed.entries), total)
        for entry in feed.entries:
            paper = parse_entry(entry, cat)
            if paper is not None:
                merge_paper(papers, paper)
    return list(papers.values()), fetch_ok, failed_categories


def parse_entry(entry, source_category: str) -> dict | None:
    link = entry.get("link", "")
    m = re.search(r"arxiv\.org/abs/(.+)$", link)
    if m:
        raw_id = m.group(1)
    else:
        guid = entry.get("id", "") or entry.get("guid", "")
        gm = re.search(r":([^:]+)$", guid)
        if not gm:
            return None
        raw_id = gm.group(1)
        link = f"https://arxiv.org/abs/{raw_id}"
    base_id = re.sub(r"v\d+$", "", raw_id)

    summary_raw = entry.get("summary", "") or entry.get("description", "")

    atype = entry.get("arxiv_announce_type", "")
    if not atype:
        am = re.search(r"Announce Type:\s*([\w-]+)", summary_raw, re.I)
        atype = am.group(1) if am else "new"
    atype = atype.strip().lower()

    abm = re.search(r"Abstract:\s*(.*)", summary_raw, re.S | re.I)
    abstract = abm.group(1) if abm else summary_raw
    abstract = re.sub(r"\s+", " ", abstract).strip()

    title = re.sub(r"\s+", " ", entry.get("title", "")).strip()

    authors = ""
    if entry.get("authors"):
        authors = ", ".join(a.get("name", "") for a in entry["authors"] if a.get("name"))
    if not authors:
        authors = entry.get("author", "")
    authors = re.sub(r"\s+", " ", authors).strip()

    if not (base_id and title and abstract):
        return None

    return {
        "id": base_id,
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "announce_type": atype,
        "link": link.strip(),
        "categories": {source_category},
    }


def merge_paper(papers: dict, paper: dict) -> None:
    pid = paper["id"]
    if pid not in papers:
        papers[pid] = paper
        return
    existing = papers[pid]
    existing["categories"] |= paper["categories"]
    order = {"new": 0, "cross": 1, "replace": 2, "replace-cross": 3}
    if order.get(paper["announce_type"], 9) < order.get(existing["announce_type"], 9):
        existing["announce_type"] = paper["announce_type"]


# --------------------------------------------------------------------------- #
# 2. Filter & de-duplicate across days (state)
# --------------------------------------------------------------------------- #

def passes_filter(paper: dict) -> bool:
    """Custom filter hook. Keeps everything by default.

    Example keyword filter (uncomment & edit to shrink the digest — this also
    speeds things up, since fewer papers means fewer LLM calls and fetches):

        keywords = {"altermagnet", "ruo2", "kagome", "wannier", "dmft"}
        text = (paper["title"] + " " + paper["abstract"]).lower()
        return any(k in text for k in keywords)
    """
    return True


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            log.warning("state file unreadable; starting fresh")
    return {}


def save_state(state: dict) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=STATE_RETENTION_DAYS)
    pruned = {pid: seen for pid, seen in state.items() if _parse_iso(seen) >= cutoff}
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(pruned, sort_keys=True))
    log.info("state saved (%d ids)", len(pruned))


def _parse_iso(s: str) -> datetime:
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


def select_new(papers: list[dict], state: dict) -> list[dict]:
    candidates = [
        p for p in papers
        if p["announce_type"] in INCLUDE_ANNOUNCE_TYPES
        and p["id"] not in state
        and passes_filter(p)
    ]
    candidates.sort(key=lambda p: p["id"], reverse=True)
    if MAX_PAPERS > 0:
        candidates = candidates[:MAX_PAPERS]
    today = datetime.now(timezone.utc).isoformat()
    for p in candidates:
        state[p["id"]] = today
    return candidates


# --------------------------------------------------------------------------- #
# 3. Summarize  (pluggable LLM backend)
# --------------------------------------------------------------------------- #

SYSTEM_PROMPT = (
    "You are a condensed matter physicist writing concise digests of new arXiv "
    "papers for an expert researcher. Summarize ONLY from the provided abstract. "
    "Never invent results, numbers, methods, or claims that are not explicitly "
    "stated in the abstract. Use precise, correct physics terminology."
    "Please ask questions or point out issues to help users think critically."
)


def build_user_prompt(paper: dict) -> str:
    if SUMMARY_LANG == "en":
        schema = '{"en": ["line1", "line2", "line3"]}'
        langline = "Write the summary in English."
    elif SUMMARY_LANG == "ko":
        schema = '{"ko": ["1번째 줄", "2번째 줄", "3번째 줄"]}'
        langline = "Write the summary in Korean (한국어)."
    else:
        schema = ('{"en": ["line1", "line2", "line3"], '
                  '"ko": ["1번째 줄", "2번째 줄", "3번째 줄"]}')
        langline = "Write the summary in BOTH English and Korean (한국어)."
    return (
        "Summarize this arXiv paper in exactly three short lines, each one sentence:\n"
        "  Line 1 - what the paper does (system and method).\n"
        "  Line 2 - the key result or finding.\n"
        "  Line 3 - why it matters / significance.\n"
        f"{langline}\n"
        "Return ONLY valid JSON (no markdown, no code fence) in exactly this schema:\n"
        f"{schema}\n\n"
        f"Title: {paper['title']}\n"
        f"Abstract: {paper['abstract']}"
    )


def _extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


def _call_ollama(system: str, user: str) -> str:
    body = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "format": "json",
        "keep_alive": "10m",
        "options": {"temperature": OLLAMA_TEMPERATURE},
    }
    r = requests.post(f"{OLLAMA_HOST}/api/chat", json=body, timeout=OLLAMA_TIMEOUT)
    r.raise_for_status()
    return r.json()["message"]["content"]


_anthropic_client = None


def _call_anthropic(system: str, user: str) -> str:
    global _anthropic_client
    if _anthropic_client is None:
        from anthropic import Anthropic           # lazy import (only if backend used)
        _anthropic_client = Anthropic()
    resp = _anthropic_client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=700,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


def _dispatch(system: str, user: str) -> str:
    if LLM_BACKEND == "anthropic":
        return _call_anthropic(system, user)
    return _call_ollama(system, user)


def summarize_paper(paper: dict) -> dict:
    user = build_user_prompt(paper)
    for attempt in (1, 2):
        try:
            text = _dispatch(SYSTEM_PROMPT, user)
            data = _extract_json(text)
            return {
                "en": [str(x).strip() for x in data.get("en", [])][:3],
                "ko": [str(x).strip() for x in data.get("ko", [])][:3],
            }
        except Exception as e:               # keep one bad paper from killing the run
            log.warning("  summary attempt %d failed for %s: %s", attempt, paper["id"], e)
            user += "\n\nReturn ONLY the JSON object, nothing else."
    return {"en": [], "ko": [], "error": True}


def check_ollama() -> None:
    """Fail early with a helpful message if Ollama isn't ready."""
    try:
        r = requests.get(f"{OLLAMA_HOST}/api/tags", timeout=10)
        r.raise_for_status()
    except Exception as e:
        log.error("Cannot reach Ollama at %s (%s). Is it running? Try: ollama serve",
                  OLLAMA_HOST, e)
        sys.exit(1)
    installed = {m.get("name", "") for m in r.json().get("models", [])}
    base = OLLAMA_MODEL.split(":")[0]
    if not any(name == OLLAMA_MODEL or name.split(":")[0] == base for name in installed):
        log.error("Model '%s' not found in Ollama. Pull it first:  ollama pull %s",
                  OLLAMA_MODEL, OLLAMA_MODEL)
        sys.exit(1)
    log.info("Ollama ready at %s, model '%s'", OLLAMA_HOST, OLLAMA_MODEL)


# --------------------------------------------------------------------------- #
# 4. Render (HTML with figures + equations; plain-text fallback)
# --------------------------------------------------------------------------- #

FOOTER_HTML = """\
<div style="margin-top:30px;padding-top:12px;border-top:1px solid #ddd;
            font-size:11px;color:#999;line-height:1.5;">
  Generated automatically from the arXiv API. Summaries are AI-generated from
  abstracts and may contain errors &mdash; always check the original paper.<br>
  Thank you to arXiv for use of its open access interoperability.
</div>"""


def _short_authors(authors: str) -> str:
    names = [a.strip() for a in authors.split(",") if a.strip()]
    if len(names) > MAX_AUTHORS_SHOWN:
        return ", ".join(names[:MAX_AUTHORS_SHOWN]) + f", et al. ({len(names)} authors)"
    return ", ".join(names)


def _lines_html(lines: list[str], label: str, color: str) -> str:
    if not lines:
        return ""
    items = "".join(f'<li style="margin:2px 0;">{html.escape(l)}</li>' for l in lines)
    return (
        f'<div style="margin-top:6px;">'
        f'<span style="font-size:11px;color:{color};font-weight:600;">{label}</span>'
        f'<ul style="margin:2px 0 0 0;padding-left:18px;font-size:13px;line-height:1.55;">'
        f'{items}</ul></div>'
    )


def _figures_html(figures: list[dict], cid_map: dict) -> str:
    out = []
    for fig in figures:
        cid = cid_map.get(id(fig))
        if cid:
            src = f"cid:{cid}"
        elif fig.get("img_url"):
            src = html.escape(fig["img_url"])
        else:
            continue
        cap = html.escape(fig.get("caption", "")[:300])
        out.append(
            '<div style="margin-top:8px;">'
            f'<img src="{src}" alt="figure" '
            'style="max-width:100%;height:auto;border:1px solid #eee;border-radius:4px;">'
            f'<div style="font-size:11px;color:#777;margin-top:2px;line-height:1.4;">{cap}</div>'
            '</div>'
        )
    return "".join(out)


def _equations_html(equations: list[str]) -> str:
    if not equations:
        return ""
    items = "".join(
        '<div style="font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;'
        'font-size:12px;background:#f6f6f6;border-radius:4px;padding:6px 8px;margin:4px 0;'
        f'overflow-x:auto;white-space:pre-wrap;">{html.escape(eq)}</div>'
        for eq in equations
    )
    return ('<div style="margin-top:8px;">'
            '<span style="font-size:11px;color:#555;font-weight:600;">핵심 수식 (LaTeX)</span>'
            f'{items}</div>')


def render_paper_html(p: dict, cid_map: dict) -> str:
    s = p.get("summary", {})
    authors = html.escape(_short_authors(p["authors"]))
    cats = ", ".join(sorted(p["categories"]))
    badge = ""
    if p["announce_type"] == "cross":
        badge = ('<span style="background:#eee;color:#666;font-size:11px;'
                 'padding:1px 6px;border-radius:3px;margin-left:6px;">cross-list</span>')
    if s.get("error"):
        summ = ('<div style="font-size:12px;color:#999;margin-top:4px;">'
                '(summary unavailable &mdash; see abstract on arXiv)</div>')
    else:
        summ = _lines_html(s.get("en", []), "EN", "#b31b1b")
        summ += _lines_html(s.get("ko", []), "KO 한국어", "#1a6b3c")

    enr = p.get("enrichment", {})
    figs = _figures_html(enr.get("figures", []), cid_map)
    eqs = _equations_html(enr.get("equations", []))

    return f"""\
<div style="margin:0 0 22px 0;padding:0 0 16px 0;border-bottom:1px solid #eee;">
  <a href="{html.escape(p['link'])}"
     style="font-size:15px;font-weight:600;color:#0b5cad;text-decoration:none;">
     {html.escape(p['title'])}</a>{badge}
  <div style="font-size:12px;color:#666;margin-top:3px;">{authors}</div>
  <div style="font-size:11px;color:#999;margin-top:2px;">
    <a href="{html.escape(p['link'])}" style="color:#999;">arXiv:{html.escape(p['id'])}</a>
    &middot; {html.escape(cats)}
  </div>
  {summ}
  {figs}
  {eqs}
</div>"""


def render_html(papers: list[dict], date_str: str, cid_map: dict) -> str:
    by_cat: dict[str, list] = {}
    for p in papers:
        by_cat.setdefault(sorted(p["categories"])[0], []).append(p)

    parts = [f"""\
<div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
            max-width:760px;margin:0 auto;color:#1a1a1a;">
  <h1 style="font-size:20px;border-bottom:2px solid #b31b1b;padding-bottom:8px;">
    arXiv cond-mat digest
    <span style="font-weight:normal;color:#888;font-size:14px;">
      &middot; {html.escape(date_str)} &middot; {len(papers)} papers</span>
  </h1>"""]
    for cat in sorted(by_cat):
        plist = by_cat[cat]
        parts.append(
            f'<h2 style="font-size:15px;color:#b31b1b;margin-top:28px;">{html.escape(cat)} '
            f'<span style="color:#999;font-weight:normal;">({len(plist)})</span></h2>'
        )
        parts.extend(render_paper_html(p, cid_map) for p in plist)
    parts.append(FOOTER_HTML)
    parts.append("</div>")
    return "\n".join(parts)


def render_text(papers: list[dict], date_str: str) -> str:
    out = [f"arXiv cond-mat digest - {date_str} - {len(papers)} papers", "=" * 60, ""]
    for p in papers:
        s = p.get("summary", {})
        enr = p.get("enrichment", {})
        out.append(p["title"])
        out.append(_short_authors(p["authors"]))
        out.append(f"arXiv:{p['id']}  [{', '.join(sorted(p['categories']))}]  {p['link']}")
        if s.get("en"):
            out.append("[EN]")
            out += [f"  - {l}" for l in s["en"]]
        if s.get("ko"):
            out.append("[KO]")
            out += [f"  - {l}" for l in s["ko"]]
        if s.get("error"):
            out.append("  (summary unavailable)")
        for eq in enr.get("equations", []):
            out.append(f"  [EQ] {eq}")
        for fig in enr.get("figures", []):
            if fig.get("caption"):
                out.append(f"  [FIG] {fig['caption'][:200]}")
        out.append("")
    out.append("-" * 60)
    out.append("Thank you to arXiv for use of its open access interoperability.")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# 5. Email assembly (multipart/related, inline CID figures) — build vs send
# --------------------------------------------------------------------------- #

def build_message(papers: list[dict], date_str: str):
    """Build the MIME message. Returns (message, num_embedded_images)."""
    cid_map, images = {}, []
    if EMBED_IMAGES:
        n = 0
        for p in papers:
            for fig in p.get("enrichment", {}).get("figures", []):
                if fig.get("data"):
                    n += 1
                    cid = f"fig{n}@digest"
                    cid_map[id(fig)] = cid
                    images.append((cid, fig["data"], fig.get("content_type", "image/png")))

    html_body = render_html(papers, date_str, cid_map)
    text_body = render_text(papers, date_str)

    root = MIMEMultipart("related")
    root["Subject"] = f"arXiv cond-mat digest - {date_str} - {len(papers)} papers"
    root["From"] = GMAIL_ADDRESS
    root["To"] = EMAIL_TO

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text_body, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    root.attach(alt)

    for cid, data, ctype in images:
        subtype = ctype.split("/", 1)[1].split(";")[0] if "/" in ctype else "png"
        img = MIMEImage(data, _subtype=subtype)
        img.add_header("Content-ID", f"<{cid}>")
        img.add_header("Content-Disposition", "inline")
        root.attach(img)

    return root, len(images)


def send_message(msg) -> None:
    if not (GMAIL_ADDRESS and GMAIL_APP_PASSWORD and EMAIL_TO):
        log.error("Missing email config: set GMAIL_ADDRESS, GMAIL_APP_PASSWORD, EMAIL_TO")
        sys.exit(1)
    recipients = [a.strip() for a in EMAIL_TO.split(",") if a.strip()]
    log.info("Sending email to %s", ", ".join(recipients))
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as server:
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_ADDRESS, recipients, msg.as_string())


# --------------------------------------------------------------------------- #
# 6. Orchestration
# --------------------------------------------------------------------------- #

def main() -> None:
    target_date = resolve_digest_date()
    date_str = target_date.isoformat()
    log.info("=== arXiv cond-mat digest (%s backend): %s ===", LLM_BACKEND, date_str)

    if LLM_BACKEND == "ollama":
        check_ollama()

    all_papers, fetch_ok, failed_categories = fetch_entries(target_date)
    log.info("Deduped papers across categories: %d", len(all_papers))
    if not fetch_ok:
        log.warning("All feeds failed (rate limited or API error) — state NOT saved to avoid data loss.")
        return
    if failed_categories:
        log.warning(
            "Some feeds failed (%s) — state NOT saved to avoid partial data loss.",
            ", ".join(failed_categories),
        )
        return

    state = load_state()
    papers = select_new(all_papers, state)
    log.info("New papers to process: %d", len(papers))

    if not papers:
        log.info("Nothing new today.")
        if SEND_WHEN_EMPTY:
            msg, _ = build_message([], date_str)
            send_message(msg)
        save_state(state)
        return

    # Local models run one request at a time on your GPU/CPU, so this is
    # sequential on purpose. Each paper: 1 LLM call + 1 HTML fetch + figure download.
    t0 = time.time()
    for i, p in enumerate(papers, 1):
        log.info("  [%d/%d] %s  %s", i, len(papers), p["id"], p["title"][:64])
        p["summary"] = summarize_paper(p)
        p["enrichment"] = enrich_paper(
            p["id"],
            max_figures=MAX_FIGURES,
            max_equations=MAX_EQUATIONS,
            download_images=EMBED_IMAGES,
            timeout=ENRICH_TIMEOUT,
            delay=FETCH_DELAY,
        )
        enr = p["enrichment"]
        log.info("      figures=%d equations=%d source=%s",
                 len(enr["figures"]), len(enr["equations"]), enr["source"])
    log.info("Processed %d papers in %.0f s", len(papers), time.time() - t0)

    msg, n_imgs = build_message(papers, date_str)
    send_message(msg)
    log.info("Email sent (%d embedded figures).", n_imgs)

    save_state(state)
    log.info("=== Done ===")


if __name__ == "__main__":
    main()
