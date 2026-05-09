"""Build the citation network from DuckDB and emit nodes.csv, edges.csv,
network.graphml, seed_corpus.csv (snapshot), and pipeline_summary.txt
(F-LD-01, F-LD-02)."""

from __future__ import annotations

import json
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

import duckdb
import networkx as nx
import pandas as pd
from loguru import logger

from pipeline.config import PROCESSED_DIR, SEED_CORPUS_PATH
from pipeline.transform.citation_engine import SeedEntity


def build_nodes_dataframe(
    con: duckdb.DuckDBPyConnection, entities: list[SeedEntity]
) -> pd.DataFrame:
    """One row per network node: documents + seed entities + DOI fallbacks."""
    docs = con.execute(
        """
        SELECT doc_id, source, doc_type, jurisdiction, date, label, outcome, url, metadata
        FROM documents
        """
    ).df()
    docs.rename(columns={"doc_id": "node_id", "doc_type": "node_type"}, inplace=True)
    docs["source_url"] = docs["url"]
    docs.drop(columns=["url"], inplace=True)

    # Seed entities as nodes.
    seed_rows = [
        {
            "node_id": e.entity_id,
            "node_type": e.entity_type,  # publication | organization
            "label": e.canonical_label,
            "date": None,
            "jurisdiction": None,
            "outcome": None,
            "source_url": None,
            "source": "seed_corpus",
            "metadata": json.dumps(
                {"associated_org": e.associated_org, "aliases": list(e.aliases)}
            ),
        }
        for e in entities
    ]
    seed_df = pd.DataFrame(seed_rows)

    # Free-floating DOI nodes referenced in citations but not in seed corpus.
    doi_rows = con.execute(
        """
        SELECT DISTINCT entity_id
        FROM citations
        WHERE entity_id LIKE 'doi:%'
        """
    ).df()
    doi_df = pd.DataFrame(
        [
            {
                "node_id": r["entity_id"],
                "node_type": "publication",
                "label": r["entity_id"],
                "date": None,
                "jurisdiction": None,
                "outcome": None,
                "source_url": (
                    f"https://doi.org/{r['entity_id'][4:]}" if r["entity_id"].startswith("doi:") else None
                ),
                "source": "doi_extracted",
                "metadata": json.dumps({}),
            }
            for _, r in doi_rows.iterrows()
        ]
    )

    nodes = pd.concat([docs, seed_df, doi_df], ignore_index=True)
    # De-duplicate: keep first occurrence per node_id.
    nodes = nodes.drop_duplicates(subset=["node_id"], keep="first")
    return nodes.reset_index(drop=True)


def build_edges_dataframe(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    edges = con.execute(
        """
        SELECT
            edge_id,
            doc_id          AS source_node_id,
            entity_id       AS target_node_id,
            'cites'         AS edge_type,
            raw_citation_text,
            context,
            match_layer,
            match_confidence,
            date
        FROM citations
        """
    ).df()
    return edges


def _graphml_safe(value: Any) -> str | int | float | bool:
    """Coerce a cell to a GraphML-serialisable scalar.

    GraphML supports only str/int/float/bool. pandas Timestamps, dicts, lists,
    and NaN must be stringified. Empty strings are preserved.
    """
    if value is None:
        return ""
    try:
        if pd.isna(value):  # type: ignore[arg-type]
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return str(value)


def build_graphml(nodes: pd.DataFrame, edges: pd.DataFrame) -> nx.DiGraph:
    g = nx.DiGraph()
    for _, row in nodes.iterrows():
        attrs = {k: _graphml_safe(v) for k, v in row.to_dict().items() if k != "node_id"}
        g.add_node(row["node_id"], **attrs)
    for _, row in edges.iterrows():
        attrs = {
            k: _graphml_safe(v)
            for k, v in row.to_dict().items()
            if k not in ("edge_id", "source_node_id", "target_node_id")
        }
        attrs["edge_id"] = str(row["edge_id"])
        g.add_edge(row["source_node_id"], row["target_node_id"], **attrs)
    return g


def write_outputs(
    con: duckdb.DuckDBPyConnection,
    entities: list[SeedEntity],
    out_dir: Path = PROCESSED_DIR,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    nodes = build_nodes_dataframe(con, entities)
    edges = build_edges_dataframe(con)
    graph = build_graphml(nodes, edges)

    nodes_path = out_dir / "nodes.csv"
    edges_path = out_dir / "edges.csv"
    graph_path = out_dir / "network.graphml"
    seed_snapshot = out_dir / "seed_corpus.csv"

    nodes.to_csv(nodes_path, index=False)
    edges.to_csv(edges_path, index=False)
    nx.write_graphml(graph, graph_path)
    shutil.copyfile(SEED_CORPUS_PATH, seed_snapshot)

    summary = _summary(con, nodes, edges)
    (out_dir / "pipeline_summary.txt").write_text(summary)
    logger.bind(stage="load", event_type="info").info(
        f"Wrote {len(nodes)} nodes, {len(edges)} edges to {out_dir}"
    )
    return {
        "nodes_path": str(nodes_path),
        "edges_path": str(edges_path),
        "graph_path": str(graph_path),
        "seed_snapshot": str(seed_snapshot),
        "node_count": len(nodes),
        "edge_count": len(edges),
    }


def _summary(con: duckdb.DuckDBPyConnection, nodes: pd.DataFrame, edges: pd.DataFrame) -> str:
    by_source = con.execute(
        "SELECT source, COUNT(*) AS n FROM documents GROUP BY source ORDER BY source"
    ).fetchall()
    by_doctype = con.execute(
        "SELECT doc_type, COUNT(*) AS n FROM documents GROUP BY doc_type ORDER BY doc_type"
    ).fetchall()
    matches_by_layer = Counter(edges["match_layer"].dropna().astype(int).tolist())
    entities_hit = edges["target_node_id"].nunique()

    lines = [
        "Pipeline Summary",
        "================",
        "",
        "Documents retrieved by source:",
        *(f"  {s}: {n}" for s, n in by_source),
        "",
        "Documents by type:",
        *(f"  {t}: {n}" for t, n in by_doctype),
        "",
        f"Total nodes: {len(nodes)}",
        f"Total edges: {len(edges)}",
        f"Distinct cited entities: {entities_hit}",
        "",
        "Citation matches by layer:",
        f"  Layer 1 (author-year): {matches_by_layer.get(1, 0)}",
        f"  Layer 2 (organisation): {matches_by_layer.get(2, 0)}",
        f"  Layer 3 (DOI):          {matches_by_layer.get(3, 0)}",
    ]
    return "\n".join(lines) + "\n"
