"""Texas Office of the Governor — static document fetch (Abbott directive)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from pipeline.config import ABBOTT_DIRECTIVE_URL, RAW_DIR
from pipeline.extract._http import request_with_retry

RAW_GOV_DIR = RAW_DIR / "governor"


def fetch_abbott_directive(url: str = ABBOTT_DIRECTIVE_URL) -> dict[str, Any]:
    RAW_GOV_DIR.mkdir(parents=True, exist_ok=True)
    out = RAW_GOV_DIR / "abbott_directive_2022.pdf"
    with httpx.Client(follow_redirects=True) as client:
        try:
            resp = request_with_retry(client, "GET", url, stage="extract.governor")
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.bind(stage="extract.governor", event_type="warning").warning(
                f"Abbott directive fetch failed: {exc!r}"
            )
            return {}
        out.write_bytes(resp.content)

    return {
        "doc_type": "directive",
        "case_name": "Abbott Directive to DFPS (Feb 2022)",
        "court": "TX Office of the Governor",
        "date": "2022-02-22",
        "url": url,
        "raw_path": str(out),
        "retrieval_date": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
