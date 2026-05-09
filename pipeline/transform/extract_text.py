"""PDF / HTML text extraction (F-TR-01, F-TR-02).

LegiScan returns bill text base64-encoded with a `mime` field. We dispatch on
mime type. Headers, footers, and line numbers are stripped after extraction.
"""

from __future__ import annotations

import base64
import io
import re
from pathlib import Path
from typing import Any

import pdfplumber
from bs4 import BeautifulSoup
from loguru import logger

# Common patterns in legislative PDFs we want to strip.
_LINE_NUMBER_RE = re.compile(r"^\s*\d{1,3}\s+", re.MULTILINE)
_PAGE_HEADER_FOOTER_RE = re.compile(
    r"^(Page \d+ of \d+|H\.B\. No\. \S+|S\.B\. No\. \S+|\d+)\s*$",
    re.MULTILINE,
)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def clean_text(raw: str) -> str:
    """Strip page headers/footers, line numbers, and collapse whitespace."""
    if not raw:
        return ""
    text = _LINE_NUMBER_RE.sub("", raw)
    text = _PAGE_HEADER_FOOTER_RE.sub("", text)
    text = _MULTI_SPACE_RE.sub(" ", text)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


def extract_pdf_bytes(data: bytes) -> str:
    """Extract text from a PDF byte string."""
    pages: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text() or "")
    return "\n\n".join(pages)


def extract_pdf_file(path: Path) -> str:
    return extract_pdf_bytes(Path(path).read_bytes())


def extract_html(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text(separator="\n")


def extract_legiscan_bill_text(text_record: dict[str, Any]) -> str:
    """Decode and clean a LegiScan getBillText payload's `doc` field."""
    doc_b64 = text_record.get("doc") or ""
    if not doc_b64:
        return ""
    try:
        data = base64.b64decode(doc_b64)
    except Exception as exc:  # noqa: BLE001
        logger.bind(stage="transform.extract_text", event_type="warning").warning(
            f"base64 decode failed: {exc!r}"
        )
        return ""

    mime = (text_record.get("mime") or "").lower()
    try:
        if "pdf" in mime:
            raw = extract_pdf_bytes(data)
        elif "html" in mime or data[:6].lower().startswith(b"<html") or b"<html" in data[:200].lower():
            raw = extract_html(data.decode("utf-8", errors="replace"))
        else:
            # Best-effort: try PDF first, then HTML.
            try:
                raw = extract_pdf_bytes(data)
            except Exception:
                raw = extract_html(data.decode("utf-8", errors="replace"))
    except Exception as exc:  # noqa: BLE001
        logger.bind(stage="transform.extract_text", event_type="warning").warning(
            f"extract failed (mime={mime!r}): {exc!r}"
        )
        return ""

    return clean_text(raw)
