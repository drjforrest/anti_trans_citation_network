"""DuckDB-backed intermediate storage for the pipeline.

Stable doc_id strategy: SHA-1(source_url). retrieval_date is logged separately
so that the doc_id remains identical across re-runs (idempotency, F-LD-03).
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import duckdb

from pipeline.config import DUCKDB_PATH


def doc_id_for(source_url: str) -> str:
    """Stable, deterministic document id (not security-sensitive)."""
    return hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:16]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS documents (
    doc_id        TEXT PRIMARY KEY,
    source        TEXT NOT NULL,         -- legiscan | courtlistener | governor
    doc_type      TEXT NOT NULL,         -- bill | opinion | motion | brief | directive
    jurisdiction  TEXT,
    date          DATE,
    label         TEXT,                  -- bill_number or case_name
    outcome       TEXT,
    url           TEXT,
    retrieval_date TIMESTAMP,
    raw_path      TEXT,
    extracted_text TEXT,
    metadata      JSON
);

CREATE TABLE IF NOT EXISTS citations (
    edge_id          TEXT PRIMARY KEY,
    doc_id           TEXT NOT NULL,
    entity_id        TEXT NOT NULL,
    raw_citation_text TEXT,
    context          TEXT,
    match_layer      INTEGER,
    match_confidence TEXT,
    date             DATE
);

CREATE TABLE IF NOT EXISTS seed_entities (
    entity_id        TEXT PRIMARY KEY,
    entity_type      TEXT NOT NULL,
    canonical_label  TEXT,
    aliases          JSON,
    associated_org   TEXT,
    basis_for_inclusion TEXT
);
"""


@contextmanager
def connect(db_path: Path | None = None) -> Iterator[duckdb.DuckDBPyConnection]:
    target = db_path or DUCKDB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(target))
    try:
        con.execute(SCHEMA_SQL)
        yield con
    finally:
        con.close()


def upsert_document(con: duckdb.DuckDBPyConnection, doc: dict[str, Any]) -> None:
    """Idempotent insert by doc_id."""
    con.execute(
        """
        INSERT INTO documents (
            doc_id, source, doc_type, jurisdiction, date, label, outcome,
            url, retrieval_date, raw_path, extracted_text, metadata
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (doc_id) DO UPDATE SET
            source         = excluded.source,
            doc_type       = excluded.doc_type,
            jurisdiction   = excluded.jurisdiction,
            date           = excluded.date,
            label          = excluded.label,
            outcome        = excluded.outcome,
            url            = excluded.url,
            retrieval_date = excluded.retrieval_date,
            raw_path       = excluded.raw_path,
            extracted_text = excluded.extracted_text,
            metadata       = excluded.metadata;
        """,
        [
            doc["doc_id"], doc["source"], doc["doc_type"],
            doc.get("jurisdiction"), doc.get("date"), doc.get("label"),
            doc.get("outcome"), doc.get("url"), doc.get("retrieval_date"),
            doc.get("raw_path"), doc.get("extracted_text"),
            json.dumps(doc.get("metadata") or {}),
        ],
    )


def upsert_citation(con: duckdb.DuckDBPyConnection, cit: dict[str, Any]) -> None:
    con.execute(
        """
        INSERT INTO citations (
            edge_id, doc_id, entity_id, raw_citation_text, context,
            match_layer, match_confidence, date
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (edge_id) DO UPDATE SET
            doc_id            = excluded.doc_id,
            entity_id         = excluded.entity_id,
            raw_citation_text = excluded.raw_citation_text,
            context           = excluded.context,
            match_layer       = excluded.match_layer,
            match_confidence  = excluded.match_confidence,
            date              = excluded.date;
        """,
        [
            cit["edge_id"], cit["doc_id"], cit["entity_id"],
            cit.get("raw_citation_text"), cit.get("context"),
            cit.get("match_layer"), cit.get("match_confidence"),
            cit.get("date"),
        ],
    )


def edge_id_for(doc_id: str, entity_id: str, raw_citation_text: str) -> str:
    """Deterministic edge id so the same citation in the same doc is one edge."""
    payload = f"{doc_id}|{entity_id}|{raw_citation_text}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]
