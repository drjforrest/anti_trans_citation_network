# PRD: Citation Network ETL Pipeline
## Anti-Trans Health Disinformation — Legislative and Judicial Document Analysis

**Document type:** Product Requirements Document  
**Project:** Mapping the Misinformation-Legislation Pipeline  
**Phase covered:** Phase 1 (Texas) with architecture extensible to Phase 2 (National)  
**Status:** Draft v0.1  
**Author:** Jamie Forrest / HERO Lab  
**Date:** April 2026  

---

## 1. Purpose

This document specifies the requirements for an Extract-Transform-Load (ETL) pipeline that retrieves legislative and judicial documents from public APIs, identifies citations to a defined seed corpus of pseudoscientific publications and anti-LGBTQ organisations, and produces a structured citation network ready for analysis in Python (NetworkX) and visualisation in Gephi.

The pipeline must be fully reproducible, run on publicly available data requiring no institutional data access agreements, and produce documented, versioned outputs at each stage so that any phase of the analysis can be re-run or independently audited. No human subjects data is collected at any point; the pipeline operates exclusively on public legal and legislative records.

---

## 2. Scope

### In scope
- Retrieval of Texas state legislative bill texts via the LegiScan API (Phase 1)
- Retrieval of federal court opinions and docket documents via the CourtListener API (Phase 1)
- Text extraction from PDF and HTML source documents
- Citation identification via regex and fuzzy matching against a defined seed corpus
- Construction and export of a directed citation network in NetworkX-compatible format
- Generation of node and edge tables as CSV for audit and reuse
- Logging of all API calls and extraction decisions for reproducibility
- Extension of all modules to national scope (Phase 2) with minimal refactoring

### Out of scope (Phase 1)
- State court documents (Texas state courts, Texas administrative proceedings)
- PACER documents not already archived in CourtListener RECAP
- Social media data
- News media corpus
- Any network analysis or visualisation (these occur downstream of the ETL)
- Non-English documents

---

## 3. Technical Stack

| Component | Tool | Version | Notes |
|---|---|---|---|
| Language | Python | 3.11+ | |
| HTTP client | `httpx` | latest | Async-capable; preferred over `requests` for API pagination |
| PDF extraction | `pdfplumber` | latest | Handles legislative PDF layout reliably |
| HTML parsing | `beautifulsoup4` | latest | For HTML-format bill texts |
| Regex | `re` | stdlib | Core citation pattern matching |
| Fuzzy matching | `thefuzz` | latest | Organisation name variant matching |
| Tabular data | `pandas` | latest | Node/edge table management |
| Local storage | `duckdb` | latest | Lightweight SQL for intermediate storage; no server required |
| Logging | `loguru` | latest | Structured log output per pipeline stage |
| Progress | `tqdm` | latest | Progress bars for long retrieval loops |
| Testing | `pytest` | latest | Unit tests for regex patterns and schema validation |
| Versioning | Git + DVC | latest | Code + data version control |
| Environment | `uv` or `conda` | — | Reproducible environment management |

All tools are open-source and freely available. No cloud services, paid APIs, or institutional licences are required.

---

## 4. Data Sources and Access

### 4.1 LegiScan (Legislative Bills)

| Property | Detail |
|---|---|
| URL | legiscan.com/api |
| Auth | Free API key (register at legiscan.com) |
| Rate limit | 30,000 requests/month on free tier |
| Key endpoints | `getSessionList`, `getMasterList`, `getBillText` |
| Output format | JSON; bill texts as base64-encoded PDF or HTML |

**Retrieval sequence:**
```
getSessionList(state="TX")
  → for each session_id:
      getMasterList(id=session_id)
        → filter bills by keyword match on title/subjects
          → for each relevant bill_id:
              getBillText(id=bill_id)
                → decode base64 → extract text
```

Keyword filter terms (applied to bill title and subject classification):
`gender`, `transgender`, `gender dysphoria`, `puberty blocker`, `gender-affirming`, `sex reassignment`, `minor`, `child`

Results are cross-referenced against the Movement Advancement Project tracker to catch any bills missed by keyword filter.

### 4.2 CourtListener (Federal Court Documents)

| Property | Detail |
|---|---|
| URL | courtlistener.com/api/rest/v4/ |
| Auth | Token auth via free account |
| Rate limit | 5,000 requests/day on free tier |
| Key endpoints | `/search/`, `/dockets/`, `/recap-documents/` |
| Output format | JSON; opinion text often embedded directly |

**Retrieval sequence — opinions:**
```
GET /search/?q="gender affirming care" AND "minor"
             &type=o
             &court=txnd,txsd,txed,txwd,ca5
             &filed_after=2017-01-01
  → paginate through results
  → for each opinion: store text + metadata
```

**Retrieval sequence — dockets (known cases):**
```
Known docket IDs for PFLAG v. Abbott, related TX cases
GET /dockets/{docket_id}/
  → retrieve associated recap-documents
  → prioritise: expert declarations, amicus briefs, motions
  → retrieve document text via /recap-documents/{id}/
```

Governor Abbott's 2022 executive directive is retrieved via a direct HTTP GET from the Texas Office of the Governor public document repository (static URL, no API required).

---

## 5. Functional Requirements

### 5.1 Extract Module (`extract/`)

**F-EX-01** — The pipeline shall retrieve all Texas legislative bill texts matching the keyword filter from LegiScan for sessions 2017 to present, storing raw API responses as JSON in `data/raw/legiscan/`.

**F-EX-02** — The pipeline shall retrieve all federal court opinions and available docket documents matching the search query from CourtListener for Texas district courts and the Fifth Circuit, storing raw responses in `data/raw/courtlistener/`.

**F-EX-03** — All API calls shall be logged with timestamp, endpoint, parameters, HTTP status code, and response size.

**F-EX-04** — The extract module shall implement exponential backoff on HTTP 429 (rate limit) and 503 responses, with a maximum of 5 retries before logging failure and continuing.

**F-EX-05** — Retrieved documents shall be assigned a stable `doc_id` (hash of source URL + retrieval date) to support deduplication across re-runs.

---

### 5.2 Transform Module (`transform/`)

**F-TR-01 — PDF text extraction.** Base64-encoded PDFs from LegiScan shall be decoded and processed through `pdfplumber`. Extracted text shall have page headers, footers, and line numbers stripped via regex before storage.

**F-TR-02 — HTML text extraction.** HTML-format bill texts shall be parsed with `BeautifulSoup`, extracting body text only and stripping all markup.

**F-TR-03 — Document metadata extraction.** For each document, the following metadata fields shall be extracted and stored: `doc_id`, `source` (legiscan | courtlistener), `doc_type` (bill | opinion | motion | brief | directive), `jurisdiction`, `date`, `bill_number` or `case_name`, `outcome` (passed | failed | pending | injunction_granted | injunction_denied | unknown), `url`.

**F-TR-04 — Citation identification.** The citation engine shall apply the following pattern hierarchy to extracted text:

*Layer 1 — Author-year academic citations (regex):*
```python
# Matches: Littman (2018), Littman et al. (2018), Littman, 2018
r'\bLittman\b[\s,]*(?:et al\.?)?[\s,]*\(?(?:19|20)\d{2}\)?'
# Generalised pattern for any seed author:
r'\b{author_surname}\b[\s,]*(?:et al\.?)?[\s,]*\(?(?:19|20)\d{2}\)?'
```

*Layer 2 — Organisation names (regex + fuzzy):*
Full names and known abbreviations for each seed organisation. Fuzzy matching (threshold: 85 token sort ratio) applied to catch common misspellings and partial names.

*Layer 3 — DOI strings:*
```python
r'\b10\.\d{4,}/\S+'
```

**F-TR-05** — Each identified citation shall be stored with: `doc_id`, `entity_id` (normalised seed entity), `raw_citation_text`, `context` (±150 characters surrounding match), `match_layer` (1 | 2 | 3), `match_confidence` (exact | fuzzy + score).

**F-TR-06 — Entity normalisation.** All matched citations shall resolve to a canonical `entity_id` drawn from the seed corpus registry (see Section 6.2). Variant forms map to the same entity (e.g., "ACP" → `org_american_college_pediatricians`).

**F-TR-07 — Validation sample.** On first run, the pipeline shall flag a stratified random 20% sample of documents for manual validation export (`data/validation/sample_for_coding.csv`), including raw text and all extracted citations, formatted for dual independent review.

---

### 5.3 Load Module (`load/`)

**F-LD-01** — The pipeline shall produce the following output files in `data/processed/`:

`nodes.csv` — one row per unique node in the network  
`edges.csv` — one row per citation relationship  
`network.graphml` — NetworkX-compatible graph export  
`pipeline_log.jsonl` — structured log of all pipeline events  
`seed_corpus.csv` — full seed corpus registry with entity metadata  

**F-LD-02** — All processed data shall be stored intermediately in a local DuckDB database (`data/pipeline.duckdb`) to support SQL-based audit queries without re-running the full pipeline.

**F-LD-03** — The pipeline shall be idempotent: re-running on the same input data shall produce identical output without creating duplicate records.

---

## 6. Output Schema

### 6.1 Nodes Table (`nodes.csv`)

| Field | Type | Description |
|---|---|---|
| `node_id` | string | Stable unique identifier |
| `node_type` | enum | `bill`, `opinion`, `filing`, `publication`, `organization` |
| `label` | string | Human-readable name (bill number, case name, author-year, org name) |
| `date` | date | Document date or publication year |
| `jurisdiction` | string | State code or federal court identifier |
| `outcome` | string | Legislative or judicial outcome where known |
| `source_url` | string | Original retrieval URL |
| `metadata` | JSON | Additional fields by node type |

### 6.2 Edges Table (`edges.csv`)

| Field | Type | Description |
|---|---|---|
| `edge_id` | string | Stable unique identifier |
| `source_node_id` | string | Citing document |
| `target_node_id` | string | Cited publication or organisation |
| `edge_type` | enum | `cites` |
| `raw_citation_text` | string | Extracted citation string |
| `context` | string | ±150 character window |
| `match_layer` | int | 1 (regex author-year), 2 (org fuzzy), 3 (DOI) |
| `match_confidence` | string | `exact` or fuzzy score |
| `date` | date | Inherited from source document date |

### 6.3 Seed Corpus Registry (`seed_corpus.csv`)

| Field | Type | Description |
|---|---|---|
| `entity_id` | string | Canonical identifier |
| `entity_type` | enum | `publication`, `organization` |
| `canonical_label` | string | Full citation or organisation name |
| `aliases` | JSON array | Known variant forms |
| `associated_org` | string | Linked organisation (for publications) |
| `basis_for_inclusion` | string | Citation to scholarship identifying this as disinformation vehicle |

---

## 7. Error Handling and Logging

All pipeline stages write structured JSON log events to `pipeline_log.jsonl` via `loguru`. Each event includes: `timestamp`, `stage`, `doc_id` (where applicable), `event_type` (`info` | `warning` | `error`), and `message`.

Critical error conditions that halt execution: API authentication failure, DuckDB write failure, schema validation failure on node or edge tables.

Non-critical conditions that log and continue: HTTP 404 on document retrieval (document unavailable), PDF extraction failure (logged with `doc_id` for manual review), regex match below confidence threshold.

A pipeline summary report (`pipeline_summary.txt`) is generated on completion, listing: documents retrieved by source, documents successfully extracted, citation matches by layer, entities identified, validation sample size, and any documents requiring manual review.

---

## 8. Reproducibility Requirements

**R-01** — A `requirements.txt` or `pyproject.toml` shall pin all dependency versions.

**R-02** — A `.env.example` file shall document required environment variables (API keys) without storing values in version control.

**R-03** — Raw API responses shall be preserved in `data/raw/` and excluded from Git via `.gitignore`; data version control via DVC with a public remote (e.g., OSF) shall allow collaborators to reproduce the full dataset.

**R-04** — All regex patterns shall be documented with the rationale for each design decision and the validation precision/recall score achieved on the hand-coded sample.

**R-05** — The pipeline shall run end-to-end from a single entry point: `python run_pipeline.py --phase texas` (Phase 1) and `python run_pipeline.py --phase national` (Phase 2).

---

## 9. Success Criteria (Phase 1 — Texas)

| Criterion | Target |
|---|---|
| Legislative documents retrieved | All GAC-related TX bills 2017-present (estimated 15-30) |
| Court documents retrieved | All relevant TX federal opinions + available docket documents (estimated 20-40) |
| Citation extraction precision | ≥85% on hand-coded validation sample |
| Citation extraction recall | ≥75% on hand-coded validation sample |
| Network output | Valid GraphML file loadable by NetworkX with no isolated error nodes |
| Pipeline runtime | Full Texas run completes in <4 hours on standard laptop |
| Reproducibility | Independent re-run on same inputs produces byte-identical output files |

---

## 10. Directory Structure

```
pipeline/
├── extract/
│   ├── legiscan.py        # LegiScan API client
│   └── courtlistener.py   # CourtListener API client
├── transform/
│   ├── extract_text.py    # PDF/HTML text extraction
│   ├── citation_engine.py # Regex + fuzzy citation identification
│   └── normalise.py       # Entity normalisation against seed corpus
├── load/
│   └── build_network.py   # Node/edge table construction + GraphML export
├── data/
│   ├── raw/               # Raw API responses (git-ignored, DVC-tracked)
│   ├── processed/         # Output CSVs, GraphML, logs
│   └── validation/        # Hand-coding sample exports
├── seed_corpus/
│   └── seed_corpus.csv    # Seed corpus registry (version-controlled)
├── tests/
│   ├── test_citation_engine.py
│   └── test_schema.py
├── run_pipeline.py        # Single entry point
├── pyproject.toml
├── .env.example
└── README.md
```