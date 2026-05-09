"""Schema and storage invariants."""

from __future__ import annotations

from pathlib import Path

from pipeline.storage import connect, doc_id_for, edge_id_for, upsert_citation, upsert_document


def test_doc_id_is_stable_across_calls():
    """F-LD-03: re-running on the same input produces identical ids."""
    a = doc_id_for("https://example.com/bill/HB-1234")
    b = doc_id_for("https://example.com/bill/HB-1234")
    assert a == b
    assert len(a) == 16


def test_doc_id_differs_for_different_urls():
    assert doc_id_for("https://example.com/a") != doc_id_for("https://example.com/b")


def test_edge_id_is_stable():
    a = edge_id_for("doc1", "ent1", "Littman (2018)")
    b = edge_id_for("doc1", "ent1", "Littman (2018)")
    assert a == b


def test_storage_round_trip(tmp_path: Path):
    db = tmp_path / "test.duckdb"
    doc = {
        "doc_id": doc_id_for("https://x/HB-1"),
        "source": "legiscan",
        "doc_type": "bill",
        "jurisdiction": "TX",
        "date": "2023-03-01",
        "label": "HB 1",
        "outcome": "passed",
        "url": "https://x/HB-1",
        "retrieval_date": "2026-04-27T00:00:00Z",
        "raw_path": None,
        "extracted_text": "Some text citing Littman (2018).",
        "metadata": {"title": "Test bill"},
    }
    cit = {
        "edge_id": edge_id_for(doc["doc_id"], "pub_littman_2018", "Littman (2018)"),
        "doc_id": doc["doc_id"],
        "entity_id": "pub_littman_2018",
        "raw_citation_text": "Littman (2018)",
        "context": "...citing Littman (2018).",
        "match_layer": 1,
        "match_confidence": "exact",
        "date": "2023-03-01",
    }

    with connect(db) as con:
        upsert_document(con, doc)
        upsert_citation(con, cit)
        # Idempotency: re-insert and confirm row counts stay at 1.
        upsert_document(con, doc)
        upsert_citation(con, cit)

        docs_count = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        cits_count = con.execute("SELECT COUNT(*) FROM citations").fetchone()[0]
        assert docs_count == 1
        assert cits_count == 1
