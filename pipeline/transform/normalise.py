"""Document → standardised record + citation normalisation (F-TR-03, F-TR-06).

Maps raw extracted records (from the extract module) into the canonical
`document` schema used by storage.upsert_document(). Citation matches are
already entity-normalised by the citation engine (every match carries a
canonical entity_id from the seed corpus or a `doi:` fallback)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pipeline.storage import doc_id_for


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalise_legiscan_bill(rec: dict[str, Any], extracted_text: str) -> dict[str, Any]:
    """Convert a LegiScan bill record into a `document` row."""
    url = rec.get("url") or rec.get("state_link") or ""
    doc_id = doc_id_for(url or f"legiscan-bill-{rec.get('bill_id')}")
    return {
        "doc_id": doc_id,
        "source": "legiscan",
        "doc_type": "bill",
        "jurisdiction": "TX",
        "date": rec.get("status_date"),
        "label": rec.get("bill_number") or f"bill_{rec.get('bill_id')}",
        "outcome": _legiscan_outcome(rec.get("status")),
        "url": url,
        "retrieval_date": rec.get("retrieval_date") or _utc_now(),
        "raw_path": rec.get("raw_path"),
        "extracted_text": extracted_text,
        "metadata": {
            "title": rec.get("title"),
            "session_id": rec.get("session_id"),
            "session_year": rec.get("session_year"),
            "bill_id": rec.get("bill_id"),
        },
    }


def normalise_courtlistener_record(rec: dict[str, Any]) -> dict[str, Any]:
    """Convert a CourtListener opinion or filing into a `document` row."""
    url = rec.get("url") or ""
    doc_id = doc_id_for(url or f"cl-{rec.get('case_name')}-{rec.get('date')}")
    return {
        "doc_id": doc_id,
        "source": "courtlistener",
        "doc_type": rec.get("doc_type") or "opinion",
        "jurisdiction": rec.get("court") or "",
        "date": rec.get("date"),
        "label": rec.get("case_name") or "",
        "outcome": _opinion_outcome(rec),
        "url": url,
        "retrieval_date": rec.get("retrieval_date") or _utc_now(),
        "raw_path": None,
        "extracted_text": rec.get("text") or "",
        "metadata": {"raw": rec.get("raw")},
    }


def normalise_governor_directive(rec: dict[str, Any], extracted_text: str) -> dict[str, Any]:
    url = rec.get("url") or ""
    doc_id = doc_id_for(url or "abbott_directive_2022")
    return {
        "doc_id": doc_id,
        "source": "governor",
        "doc_type": "directive",
        "jurisdiction": "TX",
        "date": rec.get("date") or "2022-02-22",
        "label": rec.get("case_name") or "Abbott Directive 2022",
        "outcome": "enjoined",
        "url": url,
        "retrieval_date": rec.get("retrieval_date") or _utc_now(),
        "raw_path": rec.get("raw_path"),
        "extracted_text": extracted_text,
        "metadata": {},
    }


def _legiscan_outcome(status: Any) -> str:
    """Map LegiScan numeric status → canonical outcome enum.

    LegiScan status codes (as documented):
        1 = Introduced, 2 = Engrossed, 3 = Enrolled, 4 = Passed,
        5 = Vetoed, 6 = Failed/Dead.
    """
    try:
        s = int(status)
    except (TypeError, ValueError):
        return "unknown"
    return {
        1: "pending",
        2: "pending",
        3: "pending",
        4: "passed",
        5: "failed",
        6: "failed",
    }.get(s, "unknown")


def _opinion_outcome(rec: dict[str, Any]) -> str:
    """Best-effort outcome from an opinion's snippet/text."""
    text = (rec.get("text") or "").lower()
    if "preliminary injunction" in text and "granted" in text:
        return "injunction_granted"
    if "preliminary injunction" in text and "denied" in text:
        return "injunction_denied"
    return "unknown"
