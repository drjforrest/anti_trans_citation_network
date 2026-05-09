"""LegiScan API client — Texas legislative bills.

Retrieval sequence per PRD §4.1:
    getSessionList(state="TX")
      → getMasterList(id=session_id)
        → filter bills by keyword on title/subjects
          → getBillText(id=bill_id) → decode base64
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import httpx
from loguru import logger
from tqdm import tqdm

from pipeline.config import KEYWORD_FILTER, PHASE1_FROM_YEAR, RAW_DIR, Secrets
from pipeline.extract._http import request_with_retry

API_BASE = "https://api.legiscan.com/"
RAW_LEGISCAN_DIR = RAW_DIR / "legiscan"


def _client(secrets: Secrets) -> httpx.Client:
    return httpx.Client(base_url=API_BASE, params={"key": secrets.legiscan_api_key})


def _matches_keywords(text: str) -> bool:
    text_lc = (text or "").lower()
    return any(k in text_lc for k in KEYWORD_FILTER)


def _session_year(session: dict[str, Any]) -> int:
    """Best-effort start year from a LegiScan session dict."""
    for key in ("year_start", "session_year", "year"):
        v = session.get(key)
        if isinstance(v, int) and v > 1900:
            return v
        try:
            return int(str(v)[:4])
        except (TypeError, ValueError):
            continue
    return 0


def get_sessions(client: httpx.Client, state: str = "TX") -> list[dict[str, Any]]:
    resp = request_with_retry(
        client, "GET", "", params={"op": "getSessionList", "state": state}, stage="extract.legiscan"
    )
    resp.raise_for_status()
    payload = resp.json()
    sessions = payload.get("sessions", [])
    return [s for s in sessions if _session_year(s) >= PHASE1_FROM_YEAR]


def get_master_list(client: httpx.Client, session_id: int) -> list[dict[str, Any]]:
    resp = request_with_retry(
        client,
        "GET",
        "",
        params={"op": "getMasterList", "id": session_id},
        stage="extract.legiscan",
    )
    resp.raise_for_status()
    master = resp.json().get("masterlist", {})
    # masterlist contains numeric keys for bills + a "session" meta key.
    return [v for k, v in master.items() if k != "session" and isinstance(v, dict)]


def get_bill_text(client: httpx.Client, bill_id: int) -> dict[str, Any]:
    resp = request_with_retry(
        client,
        "GET",
        "",
        params={"op": "getBillText", "id": bill_id},
        stage="extract.legiscan",
    )
    resp.raise_for_status()
    return resp.json().get("text", {}) or {}


def _save_raw(name: str, payload: Any) -> Path:
    RAW_LEGISCAN_DIR.mkdir(parents=True, exist_ok=True)
    out = RAW_LEGISCAN_DIR / f"{name}.json"
    out.write_text(json.dumps(payload, indent=2))
    return out


def fetch_texas_bills(
    secrets: Secrets,
    keywords: Iterable[str] = KEYWORD_FILTER,
) -> list[dict[str, Any]]:
    """End-to-end Phase 1 retrieval. Returns a list of bill records:
    { bill_id, bill_number, title, session, status, url, text_record, raw_paths }
    """
    secrets.require("legiscan")
    keywords_lc = [k.lower() for k in keywords]
    bills: list[dict[str, Any]] = []

    with _client(secrets) as client:
        sessions = get_sessions(client, "TX")
        logger.bind(stage="extract.legiscan", event_type="info").info(
            f"LegiScan: {len(sessions)} TX sessions ≥ {PHASE1_FROM_YEAR}"
        )
        for s in sessions:
            session_id = s.get("session_id")
            if not session_id:
                continue
            master_path = _save_raw(f"session_{session_id}_master", s)
            try:
                master_list = get_master_list(client, session_id)
            except Exception as exc:  # noqa: BLE001 — log and continue
                logger.bind(stage="extract.legiscan", event_type="error").error(
                    f"getMasterList({session_id}) failed: {exc!r}"
                )
                continue

            for bill in tqdm(master_list, desc=f"TX session {session_id}", leave=False):
                hay = " ".join(
                    str(bill.get(k, "")) for k in ("title", "description", "bill_number")
                ).lower()
                if not any(k in hay for k in keywords_lc):
                    continue

                bill_id = bill.get("bill_id")
                if not bill_id:
                    continue
                try:
                    text_record = get_bill_text(client, bill_id)
                except Exception as exc:  # noqa: BLE001
                    logger.bind(stage="extract.legiscan", event_type="warning").warning(
                        f"getBillText({bill_id}) failed: {exc!r}"
                    )
                    text_record = {}

                raw_path = _save_raw(f"bill_{bill_id}", {"meta": bill, "text": text_record})
                bills.append(
                    {
                        "bill_id": bill_id,
                        "bill_number": bill.get("number"),
                        "title": bill.get("title"),
                        "session_id": session_id,
                        "session_year": _session_year(s),
                        "status": bill.get("status"),
                        "status_date": bill.get("status_date"),
                        "url": bill.get("url") or text_record.get("url") or "",
                        "state_link": bill.get("state_link"),
                        "text_record": text_record,
                        "raw_path": str(raw_path),
                        "retrieval_date": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                        "session_meta_path": str(master_path),
                    }
                )

    logger.bind(stage="extract.legiscan", event_type="info").info(
        f"LegiScan: collected {len(bills)} keyword-matched TX bills"
    )
    return bills
