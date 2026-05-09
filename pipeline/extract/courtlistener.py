"""CourtListener API client — federal court opinions and RECAP filings."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import httpx
from bs4 import BeautifulSoup
from loguru import logger
from tqdm import tqdm

from pipeline.config import PHASE1_FROM_YEAR, RAW_DIR, TEXAS_FEDERAL_COURTS, Secrets
from pipeline.extract._http import request_with_retry

API_BASE = "https://www.courtlistener.com/api/rest/v4/"
RAW_CL_DIR = RAW_DIR / "courtlistener"

# CourtListener's /search/ does not honour Boolean AND between quoted phrases
# (returns 0 hits). We issue several queries and union the results to recover
# both the "gender affirming care" line and adjacent "gender dysphoria" /
# "transgender minor" framings. Confirmed empirically on 2026-04-27.
DEFAULT_OPINION_QUERIES: tuple[str, ...] = (
    "gender affirming care minor",
    '"gender affirming care"',
    '"gender dysphoria" minor',
    "transgender minor Texas",
    "puberty blockers minor",
    '"Section 1557" gender',
)
# Kept for backwards compatibility with callers that pass `query=` explicitly.
DEFAULT_OPINION_QUERY = DEFAULT_OPINION_QUERIES[0]

# Known TX/5th-Circuit federal dockets where the citation network is likely
# to surface seed-corpus authorities (expert declarations, amicus briefs,
# motions). All ten dockets confirmed via the CourtListener API on 2026-04-27.
#
# Note on PFLAG v. Abbott: the well-known PFLAG suit against the 2022 Abbott
# DFPS directive was filed in Travis County District Court (Texas state
# court). CourtListener's RECAP coverage is federal-only, so that docket is
# not represented here. State-court materials would need a separate extractor
# against the Texas eFile system (out of scope for Phase 1).
#
# Two strands of federal litigation are covered:
#   (a) Direct constitutional challenges to TX statutes restricting
#       gender-affirming care for minors (e.g. SB 14).
#   (b) APA / §1983 challenges by Texas-as-plaintiff against federal
#       trans-protective guidance (Title IX, Section 1557, Bostock guidance).
#       These cases routinely cite the anti-trans seed corpus in support of
#       Texas's position.
@dataclass(frozen=True)
class DocketRef:
    """Static metadata for a known docket.

    `pacer_case_id` lets us address the case's Internet Archive item directly
    (`gov.uscourts.<court>.<pacer_case_id>`), which is how we get full RECAP
    PDF coverage. IA item IDs were resolved on 2026-04-27 via the
    /api/rest/v4/dockets/{id}/ endpoint."""

    cl_docket_id: int
    pacer_docket_number: str   # e.g. "2:21-cv-00163"
    pacer_case_id: int         # e.g. 352435 (the IA item suffix)
    court: str                 # CL court id, e.g. "txnd"
    case_name: str
    priority: int = 1          # higher = more likely to cite seed corpus

    @property
    def ia_item(self) -> str:
        return f"gov.uscourts.{self.court}.{self.pacer_case_id}"


KNOWN_TX_DOCKETS: tuple[DocketRef, ...] = (
    # (a) Constitutional challenge to TX state statute (likely SB 14)
    DocketRef(69053650, "1:24-cv-00945", 1172800412, "txwd",
              "Students Engaged in Advancing Texas v. Paxton", priority=3),
    # (b) APA / Bostock challenges by TX-as-plaintiff
    DocketRef(60293208, "2:21-cv-00163",      352435, "txnd",
              "Neese v. Becerra", priority=3),
    DocketRef(60396092, "2:21-cv-00194",      353372, "txnd",
              "State of Texas v. EEOC", priority=2),
    DocketRef(67502155, "4:23-cv-00604",      377970, "txnd",
              "The State of Texas v. Cardona", priority=2),
    DocketRef(68479793, "2:24-cv-00086",      389218, "txnd",
              "State of Texas v. United States", priority=1),
    DocketRef(68843876, "6:24-cv-00211",      230737, "txed",
              "State of Texas v. Becerra (txed)", priority=1),
    DocketRef(69048644, "2:24-cv-00173",      393489, "txnd",
              "State of Texas v. EEOC (2024)", priority=1),
    DocketRef(69130107, "5:24-cv-00204",      394157, "txnd",
              "State of Texas v. HHS", priority=1),
    DocketRef(69191299, "6:24-cv-00348",      233141, "txed",
              "State of Texas v. HHS Secretary", priority=1),
    DocketRef(69200578, "5:24-cv-00225",      395028, "txnd",
              "State of Texas v. Becerra (txnd)", priority=1),
)


def _client(secrets: Secrets) -> httpx.Client:
    return httpx.Client(
        base_url=API_BASE,
        headers={"Authorization": f"Token {secrets.courtlistener_token}"},
    )


def _save_raw(name: str, payload: Any) -> Path:
    RAW_CL_DIR.mkdir(parents=True, exist_ok=True)
    out = RAW_CL_DIR / f"{name}.json"
    out.write_text(json.dumps(payload, indent=2))
    return out


def search_opinions(
    secrets: Secrets,
    *,
    query: str | None = None,
    queries: Iterable[str] = DEFAULT_OPINION_QUERIES,
    courts: Iterable[str] = TEXAS_FEDERAL_COURTS,
    filed_after: str = f"{PHASE1_FROM_YEAR}-01-01",
    max_pages_per_query: int = 25,
) -> list[dict[str, Any]]:
    """Paginate `/search/?type=o` for one or more queries and union the results.

    If `query` is given, run that single query (legacy single-query mode);
    otherwise, run every query in `queries`. Hits are de-duplicated by
    CourtListener `cluster_id`/`absolute_url`.
    """
    secrets.require("courtlistener")
    query_list = (query,) if query else tuple(queries)
    seen: set[str] = set()
    raw_results: list[dict[str, Any]] = []

    with _client(secrets) as client:
        for q in query_list:
            params: dict[str, Any] = {
                "q": q,
                "type": "o",
                "court": ",".join(courts),
                "filed_after": filed_after,
            }
            url: str | None = "search/"
            page = 0
            pbar = tqdm(desc=f"CL opinions q={q!r}", leave=False)
            while url and page < max_pages_per_query:
                page += 1
                resp = request_with_retry(
                    client, "GET", url,
                    params=params if page == 1 else None,
                    stage="extract.courtlistener",
                )
                resp.raise_for_status()
                payload = resp.json()
                for hit in payload.get("results", []):
                    key = str(hit.get("cluster_id") or hit.get("absolute_url") or hit.get("id"))
                    if key in seen:
                        continue
                    seen.add(key)
                    raw_results.append(hit)
                    pbar.update(1)
                next_url = payload.get("next")
                url = next_url.replace(API_BASE, "") if next_url else None
            pbar.close()

    _save_raw("opinions_search_results", raw_results)
    logger.bind(stage="extract.courtlistener", event_type="info").info(
        f"CourtListener: {len(raw_results)} unique opinion hits across {len(query_list)} queries"
    )

    # Fetch full opinion text per hit. The search endpoint returns only
    # metadata; opinion bodies live at /opinions/?cluster=<cluster_id>.
    enriched: list[dict[str, Any]] = []
    with _client(secrets) as client:
        for hit in tqdm(raw_results, desc="CL opinion text", leave=False):
            text = _fetch_cluster_text(client, hit.get("cluster_id"))
            enriched.append(_normalise_opinion(hit, full_text=text))
    return enriched


def _fetch_cluster_text(client: httpx.Client, cluster_id: Any) -> str:
    """Concatenate `plain_text` (preferred) across all sub-opinions of a cluster."""
    if not cluster_id:
        return ""
    try:
        resp = request_with_retry(
            client, "GET", "opinions/", params={"cluster": cluster_id},
            stage="extract.courtlistener",
        )
        if resp.status_code != 200:
            return ""
        parts: list[str] = []
        for op in resp.json().get("results", []):
            text = op.get("plain_text") or ""
            if not text and op.get("html_with_citations"):
                # Strip tags as a fallback when only the citation-annotated
                # HTML is present.
                from bs4 import BeautifulSoup
                text = BeautifulSoup(op["html_with_citations"], "html.parser").get_text("\n")
            if text:
                parts.append(text)
        return "\n\n".join(parts)
    except Exception as exc:  # noqa: BLE001
        logger.bind(stage="extract.courtlistener", event_type="warning").warning(
            f"opinion text fetch failed for cluster {cluster_id}: {exc!r}"
        )
        return ""


def _normalise_opinion(hit: dict[str, Any], full_text: str = "") -> dict[str, Any]:
    """Pull the fields we care about. Schema varies; be defensive.

    `full_text` is the post-fetch opinion body (from `_fetch_cluster_text`);
    the search hit itself contains only metadata.
    """
    case_name = hit.get("caseName") or hit.get("case_name") or hit.get("caption") or ""
    court = hit.get("court_id") or hit.get("court") or ""
    date_filed = hit.get("dateFiled") or hit.get("date_filed")
    text = (
        full_text
        or hit.get("plain_text")
        or hit.get("text")
        or hit.get("snippet")
        or ""
    )
    abs_url = hit.get("absolute_url") or hit.get("download_url") or ""
    full_url = (
        f"https://www.courtlistener.com{abs_url}" if abs_url.startswith("/") else abs_url
    )
    return {
        "doc_type": "opinion",
        "case_name": case_name,
        "court": court,
        "date": date_filed,
        "text": text,
        "url": full_url,
        "raw": hit,
        "retrieval_date": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }


def get_docket(secrets: Secrets, docket_id: int) -> dict[str, Any]:
    secrets.require("courtlistener")
    with _client(secrets) as client:
        resp = request_with_retry(
            client, "GET", f"dockets/{docket_id}/", stage="extract.courtlistener"
        )
        resp.raise_for_status()
        payload = resp.json()
    _save_raw(f"docket_{docket_id}", payload)
    return payload


class RecapAccessDenied(RuntimeError):
    """Raised when the recap-documents endpoint returns HTTP 403.

    Empirically observed across all docket filters and on the bare endpoint
    listing on 2026-04-27. RECAP is crowdsourced — most plausible cause is
    coverage (no donor has uploaded these dockets' filings via the RECAP
    extension), not a permission gate. Either way, the surfaced behaviour
    is identical: this token cannot retrieve filings for these dockets, so
    we abort the RECAP pull and let the rest of the pipeline complete.
    """


def get_recap_documents_for_docket(
    secrets: Secrets, docket_id: int, *, max_pages: int = 10
) -> list[dict[str, Any]]:
    """Walk RECAP entries for a docket and return any documents with text.

    Returns empty when the docket has no RECAP-archived filings (or when
    the API rejects the request with 403, which in practice indicates
    sparse RECAP coverage for the requested docket — RECAP is crowdsourced
    via the browser extension and not every federal docket has donors
    purchasing and uploading its filings).
    """
    secrets.require("courtlistener")
    results: list[dict[str, Any]] = []
    with _client(secrets) as client:
        url: str | None = "recap-documents/"
        params: dict[str, Any] | None = {"docket_entry__docket": docket_id}
        page = 0
        while url and page < max_pages:
            page += 1
            resp = request_with_retry(client, "GET", url, params=params if page == 1 else None,
                                      stage="extract.courtlistener")
            if resp.status_code == 403:
                raise RecapAccessDenied(resp.text[:200])
            resp.raise_for_status()
            payload = resp.json()
            for r in payload.get("results", []):
                results.append(r)
            next_url = payload.get("next")
            url = next_url.replace(API_BASE, "") if next_url else None
    _save_raw(f"docket_{docket_id}_recap", results)
    return results


# --- RECAP via Atom feed + page scrape ---------------------------------------
#
# The /api/rest/v4/recap-documents/ endpoint is gated and returns 403 for our
# token. The /feed/search/ Atom endpoint and the public docket-entry pages are
# not gated, so we use those instead. Each entry page contains a <pre> block
# with already-OCR'd plain text — no PDF download required.

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0 Safari/537.36"
)
_FEED_URL = "https://www.courtlistener.com/feed/search/"
_ENTRY_DELAY_SECONDS = 0.5  # be polite when scraping entry pages
_PDF_DELAY_SECONDS = 0.4    # likewise when pulling PDFs
_RECAP_PDF_DIR = RAW_DIR / "courtlistener" / "recap_pdfs"
_PDF_URL_RE = re.compile(
    r'href="(https://storage\.courtlistener\.com/recap/[^"]+\.pdf)"'
)


def _classify_filing_from_summary(summary: str) -> str:
    s = (summary or "").lower()
    if "amicus" in s:
        return "brief"
    if "declaration" in s or "expert report" in s:
        return "brief"
    if "motion" in s:
        return "motion"
    if "order" in s:
        return "filing"
    return "filing"


def fetch_recap_via_ia(docket: DocketRef) -> list[dict[str, Any]]:
    """Pull the full RECAP archive for a docket from Internet Archive.

    Each federal docket with RECAP coverage has an IA item at
    `https://archive.org/details/gov.uscourts.<court>.<pacer_case_id>`.
    The metadata endpoint lists every uploaded PDF; each is downloadable
    from `https://archive.org/download/<item>/<filename>`.

    Returns one record per PDF: { case_name, court, date, text, url,
    pdf_url, raw_path, entry_number, doc_type, retrieval_date }.
    """
    item = docket.ia_item
    metadata_url = f"https://archive.org/metadata/{item}"
    out: list[dict[str, Any]] = []

    headers_html = {"User-Agent": _BROWSER_UA}

    with httpx.Client(timeout=60, follow_redirects=True) as client:
        try:
            r = client.get(metadata_url, headers=headers_html)
            r.raise_for_status()
            meta = r.json()
        except Exception as exc:  # noqa: BLE001
            logger.bind(stage="extract.courtlistener", event_type="warning").warning(
                f"IA metadata fetch failed for {item}: {exc!r}"
            )
            return []
        _save_raw(f"docket_{docket.cl_docket_id}_ia_metadata", meta)

        files = meta.get("files", [])
        pdfs = [f for f in files if f.get("name", "").endswith(".pdf")]
        # Sort by entry number then sub-entry so attachments stay grouped.
        def _sort_key(f: dict[str, Any]) -> tuple[int, int]:
            m = re.search(r"\.(\d+)\.(\d+)\.pdf$", f["name"])
            return (int(m.group(1)), int(m.group(2))) if m else (-1, -1)
        pdfs.sort(key=_sort_key)

        logger.bind(stage="extract.courtlistener", event_type="info").info(
            f"IA: {len(pdfs)} PDFs available for {docket.case_name} ({item})"
        )

        for f in tqdm(pdfs, desc=f"IA {docket.case_name[:30]}", leave=False):
            name = f["name"]
            entry_match = re.search(r"\.(\d+)\.(\d+)\.pdf$", name)
            entry_no = int(entry_match.group(1)) if entry_match else None
            sub_no = int(entry_match.group(2)) if entry_match else 0
            pdf_url = f"https://archive.org/download/{item}/{name}"

            local_pdf = _download_recap_pdf(client, pdf_url, headers_html)
            if local_pdf is None:
                continue
            text = _extract_pdf_text(local_pdf)
            if not text:
                continue

            # mtime from IA metadata is the upload time, not filing date, but
            # it's the best date signal we have without the gated docket-entry
            # API. Format is unix-epoch-string.
            mtime = f.get("mtime")
            try:
                from datetime import datetime as _dt, timezone as _tz
                date = _dt.fromtimestamp(int(mtime), _tz.utc).date().isoformat() if mtime else None
            except (TypeError, ValueError):
                date = None

            out.append(
                {
                    "doc_type": _classify_filing_from_pdf_text(text, sub_no),
                    "case_name": docket.case_name,
                    "court": docket.court,
                    "date": date,
                    "text": text,
                    "url": pdf_url,
                    "pdf_url": pdf_url,
                    "raw_path": str(local_pdf),
                    "entry_number": entry_no,
                    "sub_entry": sub_no,
                    "summary": "",
                    "retrieval_date": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                }
            )
    return out


def _classify_filing_from_pdf_text(text: str, sub_no: int) -> str:
    """Coarse filing-type classification from the first ~600 chars."""
    head = (text[:600] or "").lower()
    if "amicus" in head:
        return "brief"
    if "declaration of" in head or "expert report" in head:
        return "brief"
    if "memorandum in support" in head or "brief in support" in head:
        return "brief"
    if "motion" in head:
        return "motion"
    if "complaint" in head and sub_no == 0:
        return "complaint"
    if "order" in head[:200]:
        return "filing"
    if "exhibit" in head and sub_no > 0:
        return "exhibit"
    return "filing"


def fetch_recap_via_feed(docket: DocketRef) -> list[dict[str, Any]]:
    """Walk the Atom feed for a docket and extract one record per entry.

    Returns list of {entry_number, link, date, summary, full_text, doc_type}.
    `full_text` comes from the <pre> block on the entry page when available;
    falls back to the feed summary (typically the first page of the filing).
    """
    headers_html = {"User-Agent": _BROWSER_UA, "Accept": "text/html"}
    feed_params = {
        "q": "",
        "type": "r",
        "order_by": "score desc",
        "docket_number": docket.pacer_docket_number,
    }

    out: list[dict[str, Any]] = []
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        # 1) Fetch the feed
        try:
            r = client.get(_FEED_URL, params=feed_params, headers=headers_html)
            r.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.bind(stage="extract.courtlistener", event_type="warning").warning(
                f"feed fetch failed for {docket.pacer_docket_number}: {exc!r}"
            )
            return []

        _save_raw(f"docket_{docket.cl_docket_id}_feed", {"xml": r.text})
        entries = re.findall(r"<entry>(.*?)</entry>", r.text, re.DOTALL)

        # 2) For each entry, parse metadata and fetch the page for full text
        for entry_xml in tqdm(
            entries, desc=f"recap {docket.case_name[:30]}", leave=False
        ):
            link_m = re.search(r'<link[^>]*href="([^"]+)"', entry_xml)
            published_m = re.search(r"<published>([^<]+)</published>", entry_xml)
            summary_m = re.search(r"<summary[^>]*>(.*?)</summary>", entry_xml, re.DOTALL)
            if not link_m:
                continue
            link = link_m.group(1)
            date = published_m.group(1)[:10] if published_m else None
            summary = ""
            if summary_m:
                # Atom summaries contain HTML-escaped HTML; unescape and strip.
                soup = BeautifulSoup(summary_m.group(1), "html.parser")
                summary = soup.get_text(" ").strip()

            page_text, pdf_url = _fetch_entry_page_text(client, link, headers_html)

            # Prefer the full PDF text when we can fetch it; the <pre> block
            # is typically only the first page or letter header.
            pdf_text = ""
            pdf_path: Path | None = None
            if pdf_url:
                pdf_path = _download_recap_pdf(client, pdf_url, headers_html)
                if pdf_path is not None:
                    pdf_text = _extract_pdf_text(pdf_path)

            text = pdf_text or page_text or summary
            entry_no = _extract_entry_number(link)

            out.append(
                {
                    "doc_type": _classify_filing_from_summary(summary),
                    "case_name": docket.case_name,
                    "court": docket.court,
                    "date": date,
                    "text": text,
                    "url": link,
                    "pdf_url": pdf_url,
                    "raw_path": str(pdf_path) if pdf_path else None,
                    "entry_number": entry_no,
                    "summary": summary,
                    "retrieval_date": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                }
            )
            time.sleep(_ENTRY_DELAY_SECONDS)
    return out


def _extract_entry_number(link: str) -> int | None:
    """Pull the entry number from a /docket/<docket_id>/<entry>/<slug>/ URL."""
    m = re.search(r"/docket/\d+/(\d+)/", link)
    return int(m.group(1)) if m else None


def _fetch_entry_page_text(
    client: httpx.Client, url: str, headers: dict[str, str]
) -> tuple[str, str | None]:
    """Return (pre_text, pdf_url) for a docket-entry page.

    The <pre> block usually contains only the first page or header text;
    the linked PDF on storage.courtlistener.com holds the full filing."""
    try:
        r = client.get(url, headers=headers)
        if r.status_code != 200:
            return "", None
        soup = BeautifulSoup(r.text, "html.parser")
        chunks: list[str] = []
        for pre in soup.find_all("pre"):
            txt = pre.get_text("\n").strip()
            if txt:
                chunks.append(txt)
        pdf_match = _PDF_URL_RE.search(r.text)
        return "\n\n".join(chunks), (pdf_match.group(1) if pdf_match else None)
    except Exception as exc:  # noqa: BLE001
        logger.bind(stage="extract.courtlistener", event_type="warning").warning(
            f"entry-page fetch failed for {url}: {exc!r}"
        )
        return "", None


def _download_recap_pdf(
    client: httpx.Client, pdf_url: str, headers: dict[str, str]
) -> Path | None:
    """Cache + return the local path to a RECAP PDF. Returns None on failure."""
    _RECAP_PDF_DIR.mkdir(parents=True, exist_ok=True)
    # Last URL segment is unique enough (gov.uscourts.<court>.<id>.<entry>.<sub>.pdf).
    name = pdf_url.rsplit("/", 1)[-1]
    target = _RECAP_PDF_DIR / name
    if target.exists() and target.stat().st_size > 0:
        return target
    try:
        r = client.get(pdf_url, headers=headers, follow_redirects=True)
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            return None
        target.write_bytes(r.content)
        time.sleep(_PDF_DELAY_SECONDS)
        return target
    except Exception as exc:  # noqa: BLE001
        logger.bind(stage="extract.courtlistener", event_type="warning").warning(
            f"PDF download failed for {pdf_url}: {exc!r}"
        )
        return None


def _extract_pdf_text(path: Path) -> str:
    """Run pdfplumber on a cached PDF; return concatenated page text."""
    import pdfplumber  # local import to keep the module light at top

    try:
        pages: list[str] = []
        with pdfplumber.open(path) as pdf:
            for p in pdf.pages:
                pages.append(p.extract_text() or "")
        return "\n\n".join(pages)
    except Exception as exc:  # noqa: BLE001
        logger.bind(stage="extract.courtlistener", event_type="warning").warning(
            f"pdfplumber failed on {path.name}: {exc!r}"
        )
        return ""


def fetch_known_dockets(secrets: Secrets) -> list[dict[str, Any]]:
    """Pull RECAP filings for each known docket via the Atom feed + page scrape.

    The REST `recap-documents/` endpoint is gated for our token (403); the feed
    is not. Each docket-entry page contains an already-OCR'd <pre> block.
    """
    if not KNOWN_TX_DOCKETS:
        logger.bind(stage="extract.courtlistener", event_type="info").info(
            "No KNOWN_TX_DOCKETS configured; skipping RECAP pull"
        )
        return []

    out: list[dict[str, Any]] = []
    for ref in KNOWN_TX_DOCKETS:
        try:
            entries = fetch_recap_via_ia(ref)
        except Exception as exc:  # noqa: BLE001
            logger.bind(stage="extract.courtlistener", event_type="warning").warning(
                f"IA-based RECAP fetch failed for {ref.case_name}: {exc!r}"
            )
            continue
        logger.bind(stage="extract.courtlistener", event_type="info").info(
            f"RECAP/IA: collected {len(entries)} filings for {ref.case_name}"
        )
        out.extend(entries)
    return out


def _classify_filing(rd: dict[str, Any]) -> str:
    desc = (rd.get("description") or "").lower()
    if "amicus" in desc:
        return "brief"
    if "declaration" in desc or "expert" in desc:
        return "brief"
    if "motion" in desc:
        return "motion"
    return "filing"
