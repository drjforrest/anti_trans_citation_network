"""Project-wide configuration. All paths and constants flow through here."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PIPELINE_DATA_DIR", PROJECT_ROOT / "data"))

RAW_DIR = DATA_DIR / "raw"
PROCESSED_DIR = DATA_DIR / "processed"
VALIDATION_DIR = DATA_DIR / "validation"
SEED_CORPUS_PATH = PROJECT_ROOT / "seed_corpus" / "seed_corpus.csv"
DUCKDB_PATH = DATA_DIR / "pipeline.duckdb"

# Phase 1 (Texas) keyword filter applied to bill title and subjects.
KEYWORD_FILTER = (
    "gender",
    "transgender",
    "gender dysphoria",
    "puberty blocker",
    "gender-affirming",
    "gender affirming",
    "sex reassignment",
    "minor",
    "child",
)

# CourtListener courts of interest for Phase 1.
TEXAS_FEDERAL_COURTS = ("txnd", "txsd", "txed", "txwd", "ca5")

# Earliest year considered.
PHASE1_FROM_YEAR = 2017

# Fuzzy match threshold (rapidfuzz ratio). 85 is too lax in practice — at 85
# 'and no harm' matched Do No Harm and 'American College of Obstetricians'
# matched ACPeds. 90 cleanly rejects both while still catching the
# misspelling case 'American Colege of Pediatricans' (scored 96).
FUZZY_MATCH_THRESHOLD = 90

# Validation sample fraction (stratified).
VALIDATION_SAMPLE_FRACTION = 0.20

# Static URL for the 2022 Abbott directive (Texas Office of the Governor).
ABBOTT_DIRECTIVE_URL = (
    "https://gov.texas.gov/uploads/files/press/"
    "O-MastersJaime202202221358.pdf"
)


@dataclass(frozen=True)
class Secrets:
    """API credentials loaded from environment."""

    legiscan_api_key: str = field(default_factory=lambda: os.environ.get("LEGISCAN_API_KEY", ""))
    courtlistener_token: str = field(
        default_factory=lambda: os.environ.get("COURTLISTENER_API_TOKEN", "")
    )

    def require(self, source: str) -> None:
        """Raise if the required key for `source` is missing."""
        if source == "legiscan" and not self.legiscan_api_key:
            raise RuntimeError("LEGISCAN_API_KEY missing — see .env.example")
        if source == "courtlistener" and not self.courtlistener_token:
            raise RuntimeError("COURTLISTENER_API_TOKEN missing — see .env.example")


def ensure_dirs() -> None:
    """Create runtime directories if they do not yet exist."""
    for d in (RAW_DIR, PROCESSED_DIR, VALIDATION_DIR,
              RAW_DIR / "legiscan", RAW_DIR / "courtlistener", RAW_DIR / "governor"):
        d.mkdir(parents=True, exist_ok=True)
