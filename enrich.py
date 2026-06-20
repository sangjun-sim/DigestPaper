#!/usr/bin/env python3
"""
arXiv figure & equation extraction  (EXTENSION — does not modify arxiv_digest.py)
=================================================================================

Best-effort enrichment of a paper with its representative figure(s) and key
display equations, pulled from the arXiv HTML version of the paper:

  - Figures come from <figure>/<figcaption> elements.
  - Equations come from MathML <math display="block"> elements, whose `alttext`
    attribute carries the original LaTeX.

Fallback chain:  arxiv.org/html/<id>  →  ar5iv.org/html/<id>  →  (give up).
On any failure this returns empty lists, so the digest still works unchanged.

Note: brand-new papers may not have an HTML build yet; in that case nothing is
returned and only the text summary appears. The HTML usually appears within a
day. Paywalled-journal full text is never touched — only the open arXiv version.
"""

from __future__ import annotations

import time
import logging
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("digest.enrich")

ARXIV_HTML = "https://arxiv.org/html/{id}"
AR5IV_HTML = "https://ar5iv.org/html/{id}"
HEADERS = {"User-Agent": "arxiv-digest/1.0 (personal research digest; +local)"}
MIN_LATEX_LEN = 6          # skip trivial inline-ish fragments promoted to block


def _get(url: str, timeout: int):
    return requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)


def _parse_html(html_text: str, base_url: str, max_figures: int, max_equations: int):
    """Pull figures (url + caption) and display-equation LaTeX from one HTML doc."""
    soup = BeautifulSoup(html_text, "html.parser")

    figures = []
    for fig in soup.find_all("figure"):
        img = fig.find("img")
        if img is None or not img.get("src"):
            continue
        cap_el = fig.find("figcaption")
        caption = " ".join(cap_el.get_text(" ", strip=True).split()) if cap_el else ""
        figures.append({
            "img_url": urljoin(base_url, img["src"]),
            "caption": caption,
        })
        if len(figures) >= max_figures:
            break

    equations, seen = [], set()
    for m in soup.find_all("math"):
        if m.get("display") != "block":          # display equations only
            continue
        latex = (m.get("alttext") or "").strip()
        if len(latex) < MIN_LATEX_LEN or latex in seen:
            continue
        seen.add(latex)
        equations.append(latex)
        if len(equations) >= max_equations:
            break

    return figures, equations


def enrich_paper(arxiv_id: str, *, max_figures: int = 1, max_equations: int = 3,
                 download_images: bool = True, timeout: int = 30, delay: float = 1.0):
    """Return {"figures": [...], "equations": [...], "source": str|None}.

    Each figure dict has: img_url, caption, and (if downloaded) data + content_type.
    """
    result = {"figures": [], "equations": [], "source": None}

    for source, tmpl in (("arxiv_html", ARXIV_HTML), ("ar5iv", AR5IV_HTML)):
        url = tmpl.format(id=arxiv_id)
        try:
            r = _get(url, timeout)
            if r.status_code == 200 and "<html" in r.text[:2000].lower():
                figs, eqs = _parse_html(r.text, r.url, max_figures, max_equations)
                if figs or eqs:
                    result.update(figures=figs, equations=eqs, source=source)
                    if delay:
                        time.sleep(delay)
                    break
        except Exception as e:                    # never let enrichment break the run
            log.warning("  enrich via %s failed for %s: %s", source, arxiv_id, e)
        if delay:
            time.sleep(delay)

    if download_images and result["figures"]:
        for fig in result["figures"]:
            try:
                ir = _get(fig["img_url"], timeout)
                ir.raise_for_status()
                fig["data"] = ir.content
                fig["content_type"] = ir.headers.get("Content-Type", "image/png")
            except Exception as e:
                log.warning("  figure download failed (%s): %s", fig["img_url"], e)
            if delay:
                time.sleep(delay)

    return result
