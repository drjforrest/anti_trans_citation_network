# Anti-Trans Health Disinformation — Citation Network ETL

Reproducible ETL pipeline that retrieves legislative and judicial documents from public APIs, identifies citations to a defined seed corpus of pseudoscientific publications and anti-LGBTQ organisations, and produces a structured citation network ready for analysis in NetworkX and visualisation in Gephi.

See [PRD.md](PRD.md) for the full specification.

## Quickstart

```bash
# 1. Install dependencies
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# 2. Configure API keys
cp .env.example .env
# edit .env and add LEGISCAN_API_KEY and COURTLISTENER_API_TOKEN

# 3. Run the Texas (Phase 1) pipeline
python run_pipeline.py --phase texas

# 4. Run tests
pytest
```

## Outputs

After a successful run, `data/processed/` contains:

| File | Description |
|---|---|
| `nodes.csv` | One row per network node (bills, opinions, filings, publications, organisations) |
| `edges.csv` | One row per citation relationship |
| `network.graphml` | NetworkX/Gephi-compatible graph |
| `seed_corpus.csv` | Snapshot of the seed corpus registry used in this run |
| `pipeline_log.jsonl` | Structured log of all pipeline events |
| `pipeline_summary.txt` | Human-readable run summary |

`data/raw/` holds the raw API payloads (git-ignored, DVC-tracked).
`data/validation/sample_for_coding.csv` is generated on first run for manual citation validation.

## Layout

```
pipeline/
├── extract/           # API clients
├── transform/         # PDF/HTML extraction, citation engine, normalisation
└── load/              # Network construction
seed_corpus/           # Version-controlled seed registry
tests/                 # pytest unit tests
data/                  # Inputs/outputs (mostly git-ignored)
run_pipeline.py        # Entry point
```

## Reproducibility

- All dependency versions pinned in `pyproject.toml` / `requirements.txt`.
- `doc_id` is a stable hash of the source URL → idempotent re-runs.
- Raw API responses preserved in `data/raw/` so the transform/load stages can be re-run without hitting APIs again.
- DVC remote (e.g. OSF) recommended for sharing `data/raw/`.
