"""Single entry point for the citation network ETL pipeline.

Usage:
    python run_pipeline.py --phase texas      # Phase 1
    python run_pipeline.py --phase national   # Phase 2 (extension)
    python run_pipeline.py --phase texas --skip-extract   # rebuild from cached raw

The pipeline runs three stages:
    extract → transform (incl. citation engine) → load (CSV/GraphML)

API keys are loaded from .env (see .env.example).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from loguru import logger
from tqdm import tqdm

from pipeline.config import Secrets, ensure_dirs
from pipeline.extract.courtlistener import fetch_known_dockets, search_opinions
from pipeline.extract.governor import fetch_abbott_directive
from pipeline.extract.legiscan import fetch_texas_bills
from pipeline.load.build_network import write_outputs
from pipeline.logging_config import setup_logging
from pipeline.storage import (
    connect,
    edge_id_for,
    upsert_citation,
    upsert_document,
)
from pipeline.transform.citation_engine import find_all_citations, load_seed_corpus
from pipeline.transform.extract_text import (
    clean_text,
    extract_legiscan_bill_text,
    extract_pdf_file,
)
from pipeline.transform.normalise import (
    normalise_courtlistener_record,
    normalise_governor_directive,
    normalise_legiscan_bill,
)
from pipeline.validation import export_validation_sample


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Citation network ETL pipeline")
    p.add_argument("--phase", choices=["texas", "national"], required=True)
    p.add_argument(
        "--skip-extract",
        action="store_true",
        help="Skip API calls; rebuild from existing data/raw and DuckDB state.",
    )
    p.add_argument(
        "--skip-validation-sample",
        action="store_true",
        help="Do not regenerate the validation sample CSV.",
    )
    p.add_argument(
        "--skip-legiscan",
        action="store_true",
        help="Court-only run; do not retrieve legislative bills from LegiScan.",
    )
    return p.parse_args(argv)


def run_extract(secrets: Secrets, phase: str, *, skip_legiscan: bool = False) -> dict[str, list]:
    """Phase 1 implementation. Phase 2 extends courts/jurisdictions."""
    if phase == "national":
        logger.bind(stage="extract", event_type="info").info(
            "Phase 2 (national) — using same extractors with broadened scope. "
            "Adjust TEXAS_FEDERAL_COURTS in pipeline.config to extend coverage."
        )
    if skip_legiscan:
        logger.bind(stage="extract", event_type="info").info(
            "--skip-legiscan set; building court-only graph (Phase 1a)."
        )
        bills = []
    elif secrets.legiscan_api_key:
        bills = fetch_texas_bills(secrets)
    else:
        logger.bind(stage="extract", event_type="warning").warning(
            "LEGISCAN_API_KEY not set — skipping bill retrieval. "
            "Set key in .env and re-run (or use --skip-extract to rebuild from cache)."
        )
        bills = []
    opinions = search_opinions(secrets)
    filings = fetch_known_dockets(secrets)
    directive = fetch_abbott_directive()
    return {
        "bills": bills,
        "opinions": opinions,
        "filings": filings,
        "directive": [directive] if directive else [],
    }


def rerun_citations_from_cache() -> dict:
    """Recompute citations against the cached `extracted_text` in DuckDB.

    Use after the seed corpus changes (or after the citation engine is tuned)
    to get a fresh edge set without re-hitting any external API.

    Behaviour:
      - All existing rows in the `citations` table are deleted.
      - Every document with non-empty `extracted_text` is re-scanned.
      - Outputs (CSVs, GraphML, summary) are rewritten.
    """
    entities = load_seed_corpus()
    with connect() as con:
        con.execute("DELETE FROM citations")
        rows = con.execute(
            "SELECT doc_id, date, extracted_text FROM documents "
            "WHERE extracted_text IS NOT NULL AND LENGTH(extracted_text) > 0"
        ).fetchall()
        logger.bind(stage="transform", event_type="info").info(
            f"Re-scanning {len(rows)} cached documents against {len(entities)} seed entities"
        )
        n_edges = 0
        for doc_id, date, text in tqdm(rows, desc="re-scan", leave=False):
            for m in find_all_citations(text, entities):
                upsert_citation(
                    con,
                    {
                        "edge_id": edge_id_for(doc_id, m.entity_id, m.raw_citation_text),
                        "doc_id": doc_id,
                        "entity_id": m.entity_id,
                        "raw_citation_text": m.raw_citation_text,
                        "context": m.context,
                        "match_layer": m.match_layer,
                        "match_confidence": m.match_confidence,
                        "date": date,
                    },
                )
                n_edges += 1
        logger.bind(stage="transform", event_type="info").info(
            f"Wrote {n_edges} citation edges (pre-dedup)"
        )
        outputs = write_outputs(con, entities)
    return outputs


def run_transform_and_load(extracted: dict[str, list]) -> dict:
    entities = load_seed_corpus()

    with connect() as con:
        # Bills
        for bill_rec in tqdm(extracted["bills"], desc="transform bills", leave=False):
            text = extract_legiscan_bill_text(bill_rec.get("text_record") or {})
            doc = normalise_legiscan_bill(bill_rec, extracted_text=text)
            upsert_document(con, doc)
            for m in find_all_citations(text, entities):
                upsert_citation(
                    con,
                    {
                        "edge_id": edge_id_for(doc["doc_id"], m.entity_id, m.raw_citation_text),
                        "doc_id": doc["doc_id"],
                        "entity_id": m.entity_id,
                        "raw_citation_text": m.raw_citation_text,
                        "context": m.context,
                        "match_layer": m.match_layer,
                        "match_confidence": m.match_confidence,
                        "date": doc.get("date"),
                    },
                )

        # Opinions and filings
        for rec in tqdm(
            extracted["opinions"] + extracted["filings"],
            desc="transform court docs",
            leave=False,
        ):
            doc = normalise_courtlistener_record(rec)
            text = clean_text(doc["extracted_text"])
            doc["extracted_text"] = text
            upsert_document(con, doc)
            for m in find_all_citations(text, entities):
                upsert_citation(
                    con,
                    {
                        "edge_id": edge_id_for(doc["doc_id"], m.entity_id, m.raw_citation_text),
                        "doc_id": doc["doc_id"],
                        "entity_id": m.entity_id,
                        "raw_citation_text": m.raw_citation_text,
                        "context": m.context,
                        "match_layer": m.match_layer,
                        "match_confidence": m.match_confidence,
                        "date": doc.get("date"),
                    },
                )

        # Governor directive (PDF on disk)
        for rec in extracted["directive"]:
            raw_path = rec.get("raw_path")
            text = ""
            if raw_path and Path(raw_path).exists():
                try:
                    text = clean_text(extract_pdf_file(Path(raw_path)))
                except Exception as exc:  # noqa: BLE001
                    logger.bind(stage="transform", event_type="warning").warning(
                        f"Abbott directive extraction failed: {exc!r}"
                    )
            doc = normalise_governor_directive(rec, extracted_text=text)
            upsert_document(con, doc)
            for m in find_all_citations(text, entities):
                upsert_citation(
                    con,
                    {
                        "edge_id": edge_id_for(doc["doc_id"], m.entity_id, m.raw_citation_text),
                        "doc_id": doc["doc_id"],
                        "entity_id": m.entity_id,
                        "raw_citation_text": m.raw_citation_text,
                        "context": m.context,
                        "match_layer": m.match_layer,
                        "match_confidence": m.match_confidence,
                        "date": doc.get("date"),
                    },
                )

        outputs = write_outputs(con, entities)
    return outputs


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ensure_dirs()
    log_path = setup_logging()
    logger.bind(stage="pipeline", event_type="info").info(
        f"Starting pipeline phase={args.phase}; log={log_path}"
    )

    secrets = Secrets()
    if args.skip_extract:
        logger.bind(stage="pipeline", event_type="info").info(
            "--skip-extract set; re-running citation matching against cached "
            "extracted_text and rewriting outputs (no API calls)."
        )
        outputs = rerun_citations_from_cache()
        if not args.skip_validation_sample:
            with connect() as con:
                export_validation_sample(con)
    else:
        extracted = run_extract(secrets, args.phase, skip_legiscan=args.skip_legiscan)
        outputs = run_transform_and_load(extracted)
        if not args.skip_validation_sample:
            with connect() as con:
                export_validation_sample(con)

    logger.bind(stage="pipeline", event_type="info").info(
        f"Pipeline complete: {outputs['node_count']} nodes / {outputs['edge_count']} edges"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
