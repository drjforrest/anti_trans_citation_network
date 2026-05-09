"""Validation sample export (F-TR-07).

Stratified random 20% sample of documents for manual coding review.
Stratification keys: source × doc_type. Output is a self-contained CSV
that pairs each document's text with all extracted citations."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

from pipeline.config import VALIDATION_DIR, VALIDATION_SAMPLE_FRACTION


def export_validation_sample(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path = VALIDATION_DIR,
    fraction: float = VALIDATION_SAMPLE_FRACTION,
    seed: int = 42,
) -> Path | None:
    out_dir.mkdir(parents=True, exist_ok=True)
    docs = con.execute(
        "SELECT doc_id, source, doc_type, label, date, extracted_text FROM documents"
    ).df()
    if docs.empty:
        return None

    docs["stratum"] = docs["source"].astype(str) + "::" + docs["doc_type"].astype(str)
    # Stratified sample without relying on groupby.apply (pandas 2.x changed
    # the included-group-keys behaviour, which is fragile).
    sampled_parts: list = []
    for _, g in docs.groupby("stratum"):
        n = max(1, int(round(len(g) * fraction)))
        sampled_parts.append(g.sample(n=min(n, len(g)), random_state=seed))
    import pandas as pd
    sampled = pd.concat(sampled_parts, ignore_index=True) if sampled_parts else docs.iloc[0:0]

    cit_df = con.execute(
        "SELECT doc_id, entity_id, raw_citation_text, context, match_layer, match_confidence "
        "FROM citations"
    ).df()
    cit_grouped: dict[str, list[dict]] = {}
    for doc_id, g in cit_df.groupby("doc_id"):
        cit_grouped[str(doc_id)] = g.drop(columns=["doc_id"]).to_dict(orient="records")
    sampled["citations_json"] = sampled["doc_id"].map(
        lambda d: json.dumps(cit_grouped.get(d, []))
    )
    # Manual coding columns left blank for reviewers to fill.
    sampled["reviewer_a_decision"] = ""
    sampled["reviewer_b_decision"] = ""
    sampled["notes"] = ""

    out_path = out_dir / "sample_for_coding.csv"
    sampled.drop(columns=["stratum"]).to_csv(out_path, index=False)
    return out_path


# Re-export for convenience.
__all__ = ["export_validation_sample"]
