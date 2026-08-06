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
import io
import smtplib
import logging
from datetime import datetime, timezone, timedelta, time as datetime_time
from pathlib import Path
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.utils import parsedate_to_datetime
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
ARXIV_REQUEST_DELAY = float(os.environ.get("DIGEST_API_REQUEST_DELAY", "6.0"))
# Page size for each arXiv API request. Results beyond this limit are fetched
# through sequential pagination so lowering the value does not omit papers.
ARXIV_API_MAX_RESULTS = max(1, int(os.environ.get("DIGEST_API_MAX_RESULTS", "100")))
ARXIV_API_TIMEOUT = int(os.environ.get("DIGEST_API_TIMEOUT", "45"))
ARXIV_API_RETRIES = int(os.environ.get("DIGEST_API_RETRIES", "4"))
ARXIV_API_RETRY_DELAY = float(os.environ.get("DIGEST_API_RETRY_DELAY", "15.0"))
ARXIV_API_429_RETRY_DELAY = float(os.environ.get("DIGEST_API_429_RETRY_DELAY", "60.0"))
ARXIV_API_MAX_RETRY_DELAY = float(os.environ.get("DIGEST_API_MAX_RETRY_DELAY", "600.0"))
ARXIV_API_HEADERS = {
    "User-Agent": "arxiv-cond-mat-digest/1.0 (personal research digest; +local)",
}

# --- LLM backend ---
LLM_BACKEND = os.environ.get("LLM_BACKEND", "ollama").lower()    # ollama | anthropic
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "exaone3.5:7.8b")  # bilingual EN+KO
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", "180"))
OLLAMA_TEMPERATURE = float(os.environ.get("OLLAMA_TEMPERATURE", "0.3"))
ANTHROPIC_MODEL = os.environ.get("DIGEST_MODEL", "claude-haiku-4-5-20251001")

SUMMARY_LANG = os.environ.get("DIGEST_LANG", "bilingual")        # en | ko | bilingual
MAX_PAPERS = int(os.environ.get("DIGEST_MAX_PAPERS", "0"))       # 0 = no cap
MAX_AUTHORS_SHOWN = 8
DIGEST_DATE = os.environ.get("DIGEST_DATE", "").strip()          # YYYY-MM-DD, local date
DIGEST_LOOKBACK_DAYS = max(1, int(os.environ.get("DIGEST_LOOKBACK_DAYS", "3")))

# --- figure / equation extraction ---
MAX_FIGURES = int(os.environ.get("DIGEST_MAX_FIGURES", "1"))     # figures per paper
MAX_EQUATIONS = int(os.environ.get("DIGEST_MAX_EQUATIONS", "3")) # equations per paper
EMBED_IMAGES = os.environ.get("DIGEST_EMBED_IMAGES", "true").lower() == "true"
FETCH_DELAY = float(os.environ.get("DIGEST_FETCH_DELAY", "5.0")) # delay between arXiv fetches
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
MAX_EMAIL_BYTES = int(os.environ.get("DIGEST_MAX_EMAIL_BYTES", str(20 * 1024 * 1024)))
RENDER_EQUATIONS = os.environ.get("DIGEST_RENDER_EQUATIONS", "true").lower() == "true"
EQUATION_DPI = int(os.environ.get("DIGEST_EQUATION_DPI", "180"))
EQUATION_FONT_SIZE = float(os.environ.get("DIGEST_EQUATION_FONT_SIZE", "16"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("digest")
_math_renderer = None
_math_renderer_checked = False


class ArxivFeedError(RuntimeError):
    """Raised when the arXiv API response cannot safely be used."""


# --------------------------------------------------------------------------- #
# 1. Fetch & parse
# --------------------------------------------------------------------------- #

def resolve_digest_date():
    if not DIGEST_DATE:
        return datetime.now().astimezone().date()
    try:
        return datetime.strptime(DIGEST_DATE, "%Y-%m-%d").date()
    except ValueError:
        log.error("Invalid DIGEST_DATE=%r; expected YYYY-MM-DD", DIGEST_DATE)
        sys.exit(2)


def _local_midnight(target_date) -> datetime:
    # astimezone() on a naive datetime treats it as system-local time.
    return datetime.combine(target_date, datetime_time.min).astimezone()


def _fetch_start_date(target_date):
    return target_date - timedelta(days=DIGEST_LOOKBACK_DAYS - 1)


def _date_range_bounds_utc(start_date, end_date) -> tuple[datetime, datetime]:
    local_start = _local_midnight(start_date)
    local_end = _local_midnight(end_date + timedelta(days=1)) - timedelta(minutes=1)
    return local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc)


def _format_date_range(start_date, end_date) -> str:
    if start_date == end_date:
        return end_date.isoformat()
    return f"{start_date.isoformat()}..{end_date.isoformat()}"


def _arxiv_date(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def _api_url(
    category: str,
    start_utc: datetime,
    end_utc: datetime,
    *,
    start: int = 0,
) -> str:
    query = (
        f"cat:{category} AND "
        f"submittedDate:[{_arxiv_date(start_utc)} TO {_arxiv_date(end_utc)}]"
    )
    params = {
        "search_query": query,
        "start": start,
        "max_results": ARXIV_API_MAX_RESULTS,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    return f"{ARXIV_API_BASE}?{urlencode(params)}"


def _one_line(text: object, limit: int = 240) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[:limit].rstrip() + "..."


def _arxiv_error_message(feed) -> str:
    for entry in feed.entries:
        if str(entry.get("title", "")).strip().lower() != "error":
            continue
        entry_id = str(entry.get("id", "")).lower()
        authors = " ".join(a.get("name", "") for a in entry.get("authors", []))
        if "arxiv.org/api/errors" not in entry_id and authors.lower() != "arxiv api core":
            continue
        message = entry.get("summary") or entry.get("description") or entry.get("id")
        return _one_line(message)
    return ""


def _is_atom_feed(feed) -> bool:
    return str(getattr(feed, "version", "")).startswith("atom")


def _retry_after_seconds(response) -> float | None:
    if response is None:
        return None
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())


def _retry_delay_seconds(attempt: int, status_code: int | None, retry_after: float | None) -> float:
    base = ARXIV_API_429_RETRY_DELAY if status_code == 429 else ARXIV_API_RETRY_DELAY
    delay = min(base * (2 ** (attempt - 1)), ARXIV_API_MAX_RETRY_DELAY)
    if retry_after is not None:
        delay = max(delay, retry_after)
    return delay


def _fetch_feed(url: str, category: str):
    attempts = max(1, ARXIV_API_RETRIES)
    last_error = ""
    for attempt in range(1, attempts + 1):
        status_code = None
        retry_after = None
        try:
            response = requests.get(
                url,
                headers=ARXIV_API_HEADERS,
                timeout=ARXIV_API_TIMEOUT,
            )
            response.raise_for_status()
        except requests.HTTPError as e:
            response = e.response
            status_code = response.status_code if response is not None else None
            retry_after = _retry_after_seconds(response)
            last_error = _one_line(e)
        except requests.RequestException as e:
            last_error = _one_line(e)
        else:
            feed = feedparser.parse(response.content)
            if not _is_atom_feed(feed):
                preview = _one_line(response.text)
                last_error = "response was not an Atom feed"
                if preview:
                    last_error = f"{last_error}; response starts with: {preview}"
            elif feed.bozo:
                preview = _one_line(response.text)
                last_error = _one_line(feed.bozo_exception)
                if preview:
                    last_error = f"{last_error}; response starts with: {preview}"
            else:
                api_error = _arxiv_error_message(feed)
                if api_error:
                    raise ArxivFeedError(f"arXiv API error for {category}: {api_error}")
                return feed

        if attempt < attempts:
            delay = _retry_delay_seconds(attempt, status_code, retry_after)
            log.warning(
                "  arXiv feed fetch failed for %s (attempt %d/%d): %s; retrying in %.1fs",
                category, attempt, attempts, last_error, delay,
            )
            time.sleep(delay)

    raise ArxivFeedError(
        f"arXiv API feed failed for {category} after {attempts} attempts: {last_error}"
    )


def fetch_entries(target_date) -> list[dict]:
    """Fetch all category pages (rate-limited) and return deduped papers."""
    start_date = _fetch_start_date(target_date)
    start_utc, end_utc = _date_range_bounds_utc(start_date, target_date)
    log.info(
        "Target date range: %s local (%s to %s GMT)",
        _format_date_range(start_date, target_date),
        _arxiv_date(start_utc),
        _arxiv_date(end_utc),
    )
    papers: dict[str, dict] = {}
    request_count = 0
    for cat in CATEGORIES:
        start = 0
        category_count = 0
        while True:
            if request_count > 0:
                # Respect arXiv's request interval between pages as well as
                # between categories.
                time.sleep(ARXIV_REQUEST_DELAY)
            url = _api_url(cat, start_utc, end_utc, start=start)
            log.info("Fetching %s", url)
            feed = _fetch_feed(url, cat)
            request_count += 1

            entries = list(feed.entries)
            raw_total = feed.feed.get("opensearch_totalresults")
            try:
                reported_total = int(raw_total) if raw_total is not None else None
            except (TypeError, ValueError):
                reported_total = None
            if reported_total is not None:
                reported_total = max(reported_total, start + len(entries))
            progress = start + len(entries)
            log.info(
                "  page start=%d: %d entries (%d/%s)",
                start,
                len(entries),
                progress,
                reported_total if reported_total is not None else "?",
            )

            if not entries:
                if reported_total is not None and start < reported_total:
                    raise ArxivFeedError(
                        f"arXiv API returned an empty page for {cat} at "
                        f"start={start} before reported total={reported_total}"
                    )
                break

            for entry in entries:
                paper = parse_entry(entry, cat)
                if paper is not None:
                    merge_paper(papers, paper)
            category_count += len(entries)
            start += len(entries)
            if reported_total is not None:
                if start >= reported_total:
                    break
            elif len(entries) < ARXIV_API_MAX_RESULTS:
                # If arXiv omits totalResults, a short page is the only safe
                # end-of-results signal. A full page must be followed.
                break

        log.info("  %s total entries: %d", cat, category_count)
    return sorted(papers.values(), key=_paper_sort_key, reverse=True)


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
        "published": entry.get("published", ""),
        "updated": entry.get("updated", ""),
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
    if not existing.get("published"):
        existing["published"] = paper.get("published", "")
    if not existing.get("updated"):
        existing["updated"] = paper.get("updated", "")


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


def _parse_optional_iso(s: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _paper_sort_key(paper: dict) -> tuple[datetime, str]:
    fallback = datetime.min.replace(tzinfo=timezone.utc)
    published = _parse_optional_iso(paper.get("published", ""))
    return (published or fallback, paper["id"])


def select_new(papers: list[dict], state: dict) -> list[dict]:
    candidates = [
        p for p in papers
        if p["announce_type"] in INCLUDE_ANNOUNCE_TYPES
        and p["id"] not in state
        and passes_filter(p)
    ]
    candidates.sort(key=_paper_sort_key, reverse=True)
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


def _get_math_renderer():
    """Return matplotlib.pyplot if local math rendering is available."""
    global _math_renderer, _math_renderer_checked
    if _math_renderer_checked:
        return _math_renderer
    _math_renderer_checked = True
    try:
        os.environ.setdefault(
            "MPLCONFIGDIR",
            str(Path(os.environ.get("TMPDIR", "/tmp")) / "arxiv_digest_matplotlib"),
        )
        logging.getLogger("matplotlib").setLevel(logging.WARNING)
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        log.warning("Equation image rendering unavailable: %s. Install matplotlib.", e)
        _math_renderer = None
    else:
        _math_renderer = plt
    return _math_renderer


def _normalize_latex_for_mathtext(latex: str) -> str:
    """Trim arXiv/display wrappers into the subset matplotlib mathtext accepts."""
    s = html.unescape(latex or "").strip()
    if not s:
        return ""

    wrappers = ((r"\[", r"\]"), ("$$", "$$"), ("$", "$"))
    for left, right in wrappers:
        if s.startswith(left) and s.endswith(right):
            s = s[len(left):-len(right)].strip()
            break

    for cmd in (r"\displaystyle", r"\textstyle"):
        if s.startswith("{" + cmd):
            s = s[len(cmd) + 1:].strip()
            if s.endswith("}"):
                s = s[:-1].strip()
        elif s.startswith(cmd):
            s = s[len(cmd):].strip()

    env = r"(?:equation\*?|displaymath|math|gather\*?|align\*?|aligned|split|multline\*?)"
    s = re.sub(rf"\\begin\{{{env}\}}", "", s)
    s = re.sub(rf"\\end\{{{env}\}}", "", s)
    s = re.sub(r"\\(?:label|tag|ref|eqref)\s*\{[^{}]*\}", "", s)
    s = re.sub(r"\\(?:nonumber|notag)\b", "", s)
    s = re.sub(r"(?<!\\)&", "", s)
    s = re.sub(r"\\\\(?:\[[^\]]+\])?", r"\\quad ", s)
    s = re.sub(r"\\text\s*\{([^{}]*)\}", lambda m: r"\mathrm{" + m.group(1).replace(" ", r"\ ") + "}", s)
    s = re.sub(r"\{\\cal\s+([A-Za-z])\}", r"\\mathcal{\1}", s)
    s = re.sub(r"(?<!\\)\$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _render_equation_png(latex: str, *, render_equations: bool = True) -> bytes | None:
    if not render_equations:
        return None
    plt = _get_math_renderer()
    if plt is None:
        return None

    math = _normalize_latex_for_mathtext(latex)
    if not math:
        return None

    fig = plt.figure(figsize=(0.01, 0.01), dpi=EQUATION_DPI)
    fig.patch.set_facecolor("white")
    try:
        fig.text(0, 0, f"${math}$", fontsize=EQUATION_FONT_SIZE, color="#1a1a1a")
        buf = io.BytesIO()
        fig.savefig(
            buf,
            format="png",
            dpi=EQUATION_DPI,
            bbox_inches="tight",
            pad_inches=0.08,
            facecolor="white",
            transparent=False,
        )
        return buf.getvalue()
    except Exception as e:
        log.warning("Equation image rendering failed; falling back to LaTeX: %s", e)
        return None
    finally:
        plt.close(fig)


def _equations_html(equations: list[str], equation_cids: dict, paper_key: int) -> str:
    if not equations:
        return ""
    items = []
    for i, eq in enumerate(equations):
        cid = equation_cids.get((paper_key, i))
        if cid:
            alt = html.escape(eq[:240], quote=True)
            items.append(
                '<div style="background:#fff;border:1px solid #eee;border-radius:4px;'
                'padding:6px 8px;margin:4px 0;overflow-x:auto;">'
                f'<img src="cid:{cid}" alt="{alt}" '
                'style="max-width:100%;height:auto;display:block;">'
                '</div>'
            )
            continue
        items.append(
            '<div style="font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;'
            'font-size:12px;background:#f6f6f6;border-radius:4px;padding:6px 8px;margin:4px 0;'
            f'overflow-x:auto;white-space:pre-wrap;">{html.escape(eq)}</div>'
        )
    return ('<div style="margin-top:8px;">'
            '<span style="font-size:11px;color:#555;font-weight:600;">핵심 수식</span>'
            f'{"".join(items)}</div>')


def render_paper_html(p: dict, figure_cids: dict, equation_cids: dict) -> str:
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
    figs = _figures_html(enr.get("figures", []), figure_cids)
    eqs = _equations_html(enr.get("equations", []), equation_cids, id(p))
    published = _published_date_label(p)
    submitted = f" &middot; submitted {html.escape(published)}" if published else ""

    return f"""\
<div style="margin:0 0 22px 0;padding:0 0 16px 0;border-bottom:1px solid #eee;">
  <a href="{html.escape(p['link'])}"
     style="font-size:15px;font-weight:600;color:#0b5cad;text-decoration:none;">
     {html.escape(p['title'])}</a>{badge}
  <div style="font-size:12px;color:#666;margin-top:3px;">{authors}</div>
  <div style="font-size:11px;color:#999;margin-top:2px;">
    <a href="{html.escape(p['link'])}" style="color:#999;">arXiv:{html.escape(p['id'])}</a>
    &middot; {html.escape(cats)}{submitted}
  </div>
  {summ}
  {figs}
  {eqs}
</div>"""


def render_html(papers: list[dict], date_str: str, figure_cids: dict, equation_cids: dict) -> str:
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
        parts.extend(render_paper_html(p, figure_cids, equation_cids) for p in plist)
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
        published = _published_date_label(p)
        meta = f"arXiv:{p['id']}  [{', '.join(sorted(p['categories']))}]  {p['link']}"
        if published:
            meta += f"  submitted {published}"
        out.append(meta)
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

def build_message(
    papers: list[dict],
    date_str: str,
    *,
    embed_images: bool | None = None,
    render_equations: bool | None = None,
):
    """Build the MIME message. Returns (message, num_embedded_images)."""
    if embed_images is None:
        embed_images = EMBED_IMAGES
    if render_equations is None:
        render_equations = RENDER_EQUATIONS
    render_equations = bool(embed_images and render_equations)

    figure_cids, equation_cids, images = {}, {}, []
    if embed_images:
        fig_n = 0
        for p in papers:
            for fig in p.get("enrichment", {}).get("figures", []):
                if fig.get("data"):
                    fig_n += 1
                    cid = f"fig{fig_n}@digest"
                    figure_cids[id(fig)] = cid
                    images.append((cid, fig["data"], fig.get("content_type", "image/png")))
        eq_n = 0
        for p in papers:
            for i, eq in enumerate(p.get("enrichment", {}).get("equations", [])):
                data = _render_equation_png(eq, render_equations=render_equations)
                if data:
                    eq_n += 1
                    cid = f"eq{eq_n}@digest"
                    equation_cids[(id(p), i)] = cid
                    images.append((cid, data, "image/png"))

    html_body = render_html(papers, date_str, figure_cids, equation_cids)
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


def _message_size_bytes(msg) -> int:
    return len(msg.as_bytes())


def _format_bytes(size: int) -> str:
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _message_variants() -> list[tuple[str, bool, bool]]:
    variants = []
    if EMBED_IMAGES:
        if RENDER_EQUATIONS:
            variants.append(("inline figures and equation images", True, True))
            variants.append(("inline figures, LaTeX equations", True, False))
        else:
            variants.append(("inline figures, LaTeX equations", True, False))
    variants.append(("remote figure links, LaTeX equations", False, False))

    deduped = []
    seen = set()
    for label, embed_images, render_equations in variants:
        key = (embed_images, render_equations)
        if key in seen:
            continue
        seen.add(key)
        deduped.append((label, embed_images, render_equations))
    return deduped


def build_message_for_sending(papers: list[dict], date_str: str):
    """Build the largest message variant that fits the configured email cap."""
    last = None
    variants = _message_variants()
    for i, (label, embed_images, render_equations) in enumerate(variants):
        msg, n_imgs = build_message(
            papers,
            date_str,
            embed_images=embed_images,
            render_equations=render_equations,
        )
        size = _message_size_bytes(msg)
        log.info("Email candidate: %s, %s, %d embedded images",
                 label, _format_bytes(size), n_imgs)
        last = (msg, n_imgs, size, label)
        if MAX_EMAIL_BYTES <= 0 or size <= MAX_EMAIL_BYTES:
            return last
        if i < len(variants) - 1:
            log.warning("  candidate exceeds DIGEST_MAX_EMAIL_BYTES=%s; trying lighter email",
                        _format_bytes(MAX_EMAIL_BYTES))
        else:
            log.warning("  lightest email candidate still exceeds DIGEST_MAX_EMAIL_BYTES=%s",
                        _format_bytes(MAX_EMAIL_BYTES))
    return last


def _email_split_target_bytes() -> int:
    if MAX_EMAIL_BYTES <= 0:
        return 0
    return max(1, int(MAX_EMAIL_BYTES * 0.9))


def _part_date_str(date_str: str, part: int, total: int) -> str:
    if total <= 1:
        return date_str
    return f"{date_str} (part {part}/{total})"


def _lightest_message_size(papers: list[dict], date_str: str) -> int:
    msg, _ = build_message(
        papers,
        date_str,
        embed_images=False,
        render_equations=False,
    )
    return _message_size_bytes(msg)


def _split_papers_for_email(papers: list[dict], date_str: str) -> list[list[dict]]:
    target = _email_split_target_bytes()
    if target <= 0 or len(papers) <= 1:
        return [papers]

    chunks: list[list[dict]] = []
    current: list[dict] = []
    for paper in papers:
        candidate = current + [paper]
        if current and _lightest_message_size(candidate, date_str) > target:
            chunks.append(current)
            current = [paper]
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def build_messages_for_sending(papers: list[dict], date_str: str):
    """Return one or more sendable message variants, splitting text-heavy digests."""
    first = build_message_for_sending(papers, date_str)
    if MAX_EMAIL_BYTES <= 0 or first[2] <= MAX_EMAIL_BYTES or len(papers) <= 1:
        return [(papers, date_str, *first)]

    chunks = _split_papers_for_email(papers, date_str)
    if len(chunks) <= 1:
        return [(papers, date_str, *first)]

    log.warning(
        "Lightest single digest is %s; splitting %d papers into %d emails",
        _format_bytes(first[2]), len(papers), len(chunks),
    )
    messages = []
    total = len(chunks)
    for i, chunk in enumerate(chunks, 1):
        part_date = _part_date_str(date_str, i, total)
        messages.append((chunk, part_date, *build_message_for_sending(chunk, part_date)))
    return messages


def _published_date_label(paper: dict) -> str:
    published = _parse_optional_iso(paper.get("published", ""))
    if not published:
        return ""
    return published.date().isoformat()


def send_message(msg) -> None:
    if not (GMAIL_ADDRESS and GMAIL_APP_PASSWORD and EMAIL_TO):
        log.error("Missing email config: set GMAIL_ADDRESS, GMAIL_APP_PASSWORD, EMAIL_TO")
        sys.exit(1)
    recipients = [a.strip() for a in EMAIL_TO.split(",") if a.strip()]
    log.info("Sending email to %s", ", ".join(recipients))
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as server:
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_ADDRESS, recipients, msg.as_string())


def send_digest_messages(papers: list[dict], date_str: str) -> None:
    messages = build_messages_for_sending(papers, date_str)
    for i, (chunk, part_date, msg, n_imgs, msg_size, variant) in enumerate(messages, 1):
        label = f"part {i}/{len(messages)}" if len(messages) > 1 else "single email"
        try:
            send_message(msg)
        except smtplib.SMTPSenderRefused as e:
            if e.smtp_code != 552 or variant == "remote figure links, LaTeX equations":
                raise
            log.warning("Gmail refused %s as too large; retrying without embedded images", label)
            msg, n_imgs = build_message(
                chunk,
                part_date,
                embed_images=False,
                render_equations=False,
            )
            msg_size = _message_size_bytes(msg)
            variant = "remote figure links, LaTeX equations"
            send_message(msg)
        log.info("Email sent (%s, %s, %s, %d embedded images).",
                 label, variant, _format_bytes(msg_size), n_imgs)


# --------------------------------------------------------------------------- #
# 6. Orchestration
# --------------------------------------------------------------------------- #

def main() -> None:
    target_date = resolve_digest_date()
    start_date = _fetch_start_date(target_date)
    date_str = _format_date_range(start_date, target_date)
    log.info("=== arXiv cond-mat digest (%s backend): %s ===", LLM_BACKEND, date_str)

    if LLM_BACKEND == "ollama":
        check_ollama()

    try:
        all_papers = fetch_entries(target_date)
    except ArxivFeedError as e:
        log.error("%s", e)
        sys.exit(1)
    log.info("Deduped papers across categories: %d", len(all_papers))

    state = load_state()
    papers = select_new(all_papers, state)
    log.info("New papers to process: %d", len(papers))

    if not papers:
        log.info("Nothing new in target date range.")
        if SEND_WHEN_EMPTY:
            send_digest_messages([], date_str)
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

    send_digest_messages(papers, date_str)

    save_state(state)
    log.info("=== Done ===")


if __name__ == "__main__":
    main()
