"""Tests for record-to-document normalisation."""

from __future__ import annotations

from pipeline.transform.normalise import (
    _legiscan_outcome,
    normalise_courtlistener_record,
    normalise_legiscan_bill,
)


def test_legiscan_status_passed():
    assert _legiscan_outcome(4) == "passed"
    assert _legiscan_outcome("4") == "passed"


def test_legiscan_status_failed():
    assert _legiscan_outcome(6) == "failed"
    assert _legiscan_outcome(5) == "failed"


def test_legiscan_status_pending_for_introduced():
    assert _legiscan_outcome(1) == "pending"


def test_legiscan_status_unknown_for_garbage():
    assert _legiscan_outcome(None) == "unknown"
    assert _legiscan_outcome("nope") == "unknown"


def test_normalise_legiscan_record_shape():
    rec = {
        "bill_id": 1234,
        "bill_number": "HB 1",
        "title": "An act relating to gender",
        "session_id": 1,
        "session_year": 2023,
        "status": 4,
        "status_date": "2023-05-01",
        "url": "https://legiscan.com/TX/bill/HB1/2023",
        "raw_path": "/tmp/bill_1234.json",
        "retrieval_date": "2026-04-27T00:00:00Z",
    }
    doc = normalise_legiscan_bill(rec, extracted_text="bill body")
    assert doc["source"] == "legiscan"
    assert doc["doc_type"] == "bill"
    assert doc["jurisdiction"] == "TX"
    assert doc["outcome"] == "passed"
    assert doc["label"] == "HB 1"
    assert doc["extracted_text"] == "bill body"
    assert len(doc["doc_id"]) == 16


def test_normalise_courtlistener_record_shape():
    rec = {
        "doc_type": "opinion",
        "case_name": "PFLAG v. Abbott",
        "court": "txwd",
        "date": "2023-09-08",
        "text": "Preliminary injunction granted.",
        "url": "https://www.courtlistener.com/opinion/123/",
        "retrieval_date": "2026-04-27T00:00:00Z",
        "raw": {},
    }
    doc = normalise_courtlistener_record(rec)
    assert doc["source"] == "courtlistener"
    assert doc["doc_type"] == "opinion"
    assert doc["jurisdiction"] == "txwd"
    assert doc["outcome"] == "injunction_granted"
    assert doc["label"] == "PFLAG v. Abbott"
