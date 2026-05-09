"""Render a preliminary citation-network diagram (SVG) styled to match the
anti_trans_etl_architecture.svg theme.

Visual encoding:
    Colour  = epistemic category
              red    : disinformation         (advocacy/litigation orgs, no science pretense)
              amber  : pseudoscience          (science-form content failing rigor)
              teal   : mischaracterized scn   (legitimate research being cherry-picked)
              slate  : unreviewed             (extracted DOIs awaiting hand-coding)
              indigo : federal case node
              emerald: TX exec directive

    Shape   = entity type (node side)
              circle      : organisation
              square      : seed publication
              diamond     : extracted DOI

Bipartite layout: federal cases on the left, cited entities on the right.
Edges are tinted by epistemic category and weighted by log citation count.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "processed" / "network.svg"
SEED_CSV = ROOT / "seed_corpus" / "seed_corpus.csv"

# Theme — lifted directly from anti_trans_etl_architecture.svg
BG          = "#0F172A"
LANE        = "#1E293B"
MUTED       = "#94A3B8"
TEXT        = "#E2E8F0"

# Epistemic-category palette
COL_DISINFO = "#EF4444"   # red-500     — disinformation
COL_PSEUDO  = "#F59E0B"   # amber-500   — pseudoscience
COL_MISCHAR = "#14B8A6"   # teal-500    — mischaracterized science
COL_UNREV   = "#64748B"   # slate-500   — unreviewed (extracted DOI)
COL_CASE    = "#818CF8"   # indigo-400  — federal case
COL_DIRECT  = "#10B981"   # emerald-500 — TX executive directive

CATEGORY_COLOR: dict[str, str] = {
    "disinformation":          COL_DISINFO,
    "pseudoscience":           COL_PSEUDO,
    "mischaracterized_science": COL_MISCHAR,
    "unreviewed":              COL_UNREV,
}
CATEGORY_LABEL: dict[str, str] = {
    "disinformation":           "Disinformation",
    "pseudoscience":            "Pseudoscience",
    "mischaracterized_science": "Mischaracterized science",
    "unreviewed":               "Unreviewed (DOI)",
}


CASE_LABEL_RULES: list[tuple[str, str, str]] = [
    ("Neese",            "Neese v. Becerra",         "txnd · physician plaintiffs"),
    ("Students Engaged", "SEAT v. Paxton",           "txwd · SB-14 challenge"),
    ("EEOC (2024)",      "TX v. EEOC (2024)",        "txnd · §1557 redux"),
    ("EEOC",             "TX v. EEOC (2021)",        "txnd · Bostock challenge"),
    ("Cardona",          "TX v. Cardona",            "txnd · Title IX rule"),
    ("Becerra (txed)",   "TX v. Becerra (txed)",     "txed · §1557 challenge"),
    ("Becerra (txnd)",   "TX v. Becerra (txnd)",     "txnd · §1557 challenge"),
    ("HHS Secretary",    "TX v. HHS Sec.",           "txed · APA challenge"),
    ("Texas v. HHS",     "TX v. HHS",                "txnd · §1557 APA"),
    ("Texas v. United",  "TX v. United States",      "txnd · APA"),
    ("Abbott Directive", "Abbott Directive (2022)",  "TX exec · enjoined"),
]

ENTITY_LABELS: dict[str, str] = {
    "org_heritage_foundation":            "Heritage Foundation",
    "org_alliance_defending_freedom":     "Alliance Defending Freedom",
    "org_american_college_pediatricians": "American College of Pediatricians",
    "org_do_no_harm":                     "Do No Harm",
    "org_segm":                           "SEGM",
    "org_witherspoon_institute":          "Witherspoon Institute",
    "org_family_research_council":        "Family Research Council",
    "org_new_atlantis":                   "The New Atlantis",
    "org_acla":                           "ACPLA",
    "pub_dhejne_2011":                    "Dhejne et al. 2011",
    "pub_levine_2018":                    "Levine 2018",
    "pub_levine_2022":                    "Levine 2022",
    "pub_cass_review_2024":               "Cass Review 2024",
    "pub_littman_2018":                   "Littman 2018 (ROGD)",
    "pub_cantor_2020":                    "Cantor 2020",
    "pub_hruz_mayer_mchugh_2017":         "Hruz/Mayer/McHugh 2017",
    "pub_mayer_mchugh_2016":              "Mayer & McHugh 2016",
}


def case_label(raw: str) -> tuple[str, str] | None:
    for needle, label, jur in CASE_LABEL_RULES:
        if needle.lower() in raw.lower():
            return label, jur
    return None


def load_categories() -> dict[str, str]:
    """Map entity_id → epistemic_category from seed_corpus.csv. Falls back to
    'unreviewed' for entities without an explicit category (e.g. extracted DOIs)."""
    df = pd.read_csv(SEED_CSV)
    out: dict[str, str] = {}
    if "epistemic_category" in df.columns:
        for _, row in df.iterrows():
            cat = row.get("epistemic_category")
            if isinstance(cat, str) and cat.strip():
                out[str(row["entity_id"])] = cat.strip()
    return out


def category_for(entity_id: str, seed_categories: dict[str, str]) -> str:
    if entity_id in seed_categories:
        return seed_categories[entity_id]
    if entity_id.startswith("doi:"):
        return "unreviewed"
    return "unreviewed"


def shape_path(shape: str, cx: float, cy: float, r: float) -> str:
    """Return an SVG path/element string for a node shape."""
    if shape == "circle":
        return f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}"'
    if shape == "square":
        return (
            f'<rect x="{cx - r:.1f}" y="{cy - r:.1f}" '
            f'width="{2*r:.1f}" height="{2*r:.1f}" rx="2"'
        )
    if shape == "diamond":
        return (
            f'<polygon points="'
            f'{cx:.1f},{cy - r:.1f} {cx + r:.1f},{cy:.1f} '
            f'{cx:.1f},{cy + r:.1f} {cx - r:.1f},{cy:.1f}"'
        )
    return f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}"'


def main() -> None:
    con = duckdb.connect(str(ROOT / "data" / "pipeline.duckdb"), read_only=True)

    # 1. Aggregate edges at case level.
    rows = con.execute("""
        SELECT d.label AS doc_label, c.entity_id, COUNT(*) AS n
        FROM citations c JOIN documents d ON c.doc_id = d.doc_id
        GROUP BY d.label, c.entity_id
    """).fetchall()

    case_edges: dict[tuple[str, str, str], int] = defaultdict(int)
    for doc_label, entity_id, n in rows:
        cl = case_label(doc_label)
        if cl is None:
            continue
        case_name, jur = cl
        case_edges[(case_name, jur, entity_id)] += n

    case_totals: Counter[tuple[str, str]] = Counter()
    entity_totals: Counter[str] = Counter()
    for (case, jur, eid), n in case_edges.items():
        case_totals[(case, jur)] += n
        entity_totals[eid] += n

    seed_categories = load_categories()

    # 2. Bucket entities by (epistemic_category, entity_type).
    pubs_seed: list[tuple[str, int, str]] = []  # (eid, total, category)
    orgs_seed: list[tuple[str, int, str]] = []
    dois_named: list[tuple[str, int, str]] = []
    dois_long: list[tuple[str, int, str]] = []
    for eid, total in entity_totals.most_common():
        cat = category_for(eid, seed_categories)
        if eid.startswith("pub_"):
            pubs_seed.append((eid, total, cat))
        elif eid.startswith("org_"):
            orgs_seed.append((eid, total, cat))
        elif eid.startswith("doi:"):
            (dois_named if total >= 2 else dois_long).append((eid, total, cat))

    # 3. Layout.
    W, H = 1320, 880
    left_x = 290
    right_x = 1010
    top = 130
    bottom = H - 110

    cases_sorted = case_totals.most_common()
    n_cases = len(cases_sorted)
    case_y: dict[tuple[str, str], float] = {}
    if n_cases > 1:
        step = (bottom - top) / (n_cases - 1)
    else:
        step = 0
    for i, ((case, jur), total) in enumerate(cases_sorted):
        case_y[(case, jur)] = top + i * step

    # Right side groups, ordered for readability.
    right_groups: list[tuple[str, list[tuple[str, int, str]], str]] = [
        ("Anti-trans organisations",                      orgs_seed,  "circle"),
        ("Anti-trans publications",                       pubs_seed,  "square"),
        ("Frequently-cited research DOIs (≥ 2 docs)",     dois_named, "diamond"),
    ]
    long_tail_label = (
        f"Other research DOIs ({len(dois_long)}, single-doc)"
        if dois_long else None
    )

    entity_y: dict[str, float] = {}
    cursor = top
    GROUP_GAP = 42
    ROW = 26
    for label, items, _shape in right_groups:
        cursor += GROUP_GAP if cursor > top else 0
        for eid, _, _ in items:
            entity_y[eid] = cursor
            cursor += ROW
    if long_tail_label:
        cursor += GROUP_GAP
        entity_y["doi:__long_tail__"] = cursor

    # 4. Emit SVG.
    parts: list[str] = []
    parts.append(
        f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" '
        f"role=\"img\" font-family=\"'Inter', system-ui, sans-serif\">"
    )
    parts.append(
        '<title>Anti-Trans Legislative Network — Citation Graph by Epistemic Category</title>'
    )
    parts.append(
        '<desc>Bipartite citation network with nodes coloured by epistemic '
        'category (disinformation / pseudoscience / mischaracterized science / '
        'unreviewed) and shaped by entity type (organisation / publication / DOI).'
        '</desc>'
    )
    parts.append(f'<rect width="{W}" height="{H}" fill="{BG}"/>')

    parts.append(
        f'<rect x="40" y="98" width="370" height="{H-200}" rx="8" '
        f'fill="{LANE}" opacity="0.55"/>'
    )
    parts.append(
        f'<rect x="900" y="98" width="380" height="{H-200}" rx="8" '
        f'fill="{LANE}" opacity="0.55"/>'
    )

    parts.append(
        f'<text x="40" y="44" fill="{TEXT}" font-size="22" font-weight="600">'
        f'Anti-Trans Legislative Network — Citation Graph by Epistemic Category</text>'
    )
    parts.append(
        f'<text x="40" y="68" fill="{MUTED}" font-size="13">'
        f'9 federal cases · 542 documents · 154 citation edges · 46 cited entities · '
        f'court-only run, RECAP via Internet Archive</text>'
    )
    parts.append(
        f'<text x="40" y="88" fill="{MUTED}" font-size="12" font-style="italic">'
        f'Colour = epistemic category   ·   Shape = entity type</text>'
    )

    parts.append(
        f'<text x="60" y="120" fill="{MUTED}" font-size="11" '
        f'letter-spacing="1.5" font-weight="600">CITING DOCUMENTS</text>'
    )
    parts.append(
        f'<text x="920" y="120" fill="{MUTED}" font-size="11" '
        f'letter-spacing="1.5" font-weight="600">CITED ENTITIES</text>'
    )

    # 5. Edges.
    max_n = max(case_edges.values()) or 1
    for (case, jur, eid), n in case_edges.items():
        if (case, jur) not in case_y:
            continue
        target_eid = eid if eid in entity_y else "doi:__long_tail__"
        if target_eid not in entity_y:
            continue
        y1 = case_y[(case, jur)]
        y2 = entity_y[target_eid]
        c1x = left_x + 200
        c2x = right_x - 200
        path = f"M{left_x},{y1} C{c1x},{y1} {c2x},{y2} {right_x},{y2}"
        thickness = max(0.6, math.log2(n + 1) * 0.85)
        cat = category_for(eid, seed_categories)
        stroke = CATEGORY_COLOR.get(cat, COL_UNREV)
        opacity = 0.35 + min(0.5, n / max_n * 0.6)
        parts.append(
            f'<path d="{path}" stroke="{stroke}" stroke-width="{thickness:.2f}" '
            f'fill="none" opacity="{opacity:.2f}"/>'
        )

    # 6. Case nodes (left).
    for (case, jur), total in case_totals.items():
        y = case_y[(case, jur)]
        radius = 6 + math.log2(total + 1) * 2.4
        node_color = COL_DIRECT if "Directive" in case else COL_CASE
        parts.append(
            f'<circle cx="{left_x}" cy="{y}" r="{radius:.1f}" '
            f'fill="{node_color}" opacity="0.95"/>'
        )
        parts.append(
            f'<text x="{left_x - radius - 10:.1f}" y="{y - 4:.1f}" '
            f'text-anchor="end" fill="{TEXT}" font-size="12" '
            f'font-weight="500">{case}</text>'
        )
        parts.append(
            f'<text x="{left_x - radius - 10:.1f}" y="{y + 10:.1f}" '
            f'text-anchor="end" fill="{MUTED}" font-size="10">'
            f'{jur} · {total} citation{"s" if total != 1 else ""}</text>'
        )

    # 7. Entity group headers + nodes (right).
    for label, items, shape in right_groups:
        if not items:
            continue
        first_y = entity_y[items[0][0]]
        parts.append(
            f'<text x="{right_x + 22}" y="{first_y - 18:.1f}" '
            f'fill="{MUTED}" font-size="10" letter-spacing="1.2" '
            f'font-weight="600">{label.upper()}</text>'
        )
        for eid, total, cat in items:
            y = entity_y[eid]
            radius = 5 + math.log2(total + 1) * 1.8
            color = CATEGORY_COLOR.get(cat, COL_UNREV)
            shape_open = shape_path(shape, right_x, y, radius)
            parts.append(f'{shape_open} fill="{color}" opacity="0.95"/>')
            label_text = ENTITY_LABELS.get(eid, eid.replace("doi:", "")[:38])
            parts.append(
                f'<text x="{right_x + 22}" y="{y + 4:.1f}" fill="{TEXT}" '
                f'font-size="12">{label_text}</text>'
            )
            parts.append(
                f'<text x="{right_x + 22 + len(label_text)*6.3:.1f}" '
                f'y="{y + 4:.1f}" fill="{MUTED}" font-size="11"> · {total}</text>'
            )

    # Long-tail aggregate node.
    if long_tail_label:
        y = entity_y["doi:__long_tail__"]
        parts.append(
            f'<text x="{right_x + 22}" y="{y - 18:.1f}" fill="{MUTED}" '
            f'font-size="10" letter-spacing="1.2" font-weight="600">'
            f'{long_tail_label.upper()}</text>'
        )
        long_total = sum(n for _, n, _ in dois_long)
        radius = 5 + math.log2(long_total + 1) * 1.8
        parts.append(
            f'{shape_path("diamond", right_x, y, radius)} '
            f'fill="{COL_UNREV}" opacity="0.95"/>'
        )
        parts.append(
            f'<text x="{right_x + 22}" y="{y + 4:.1f}" fill="{TEXT}" '
            f'font-size="12">aggregate ({len(dois_long)} unique DOIs)</text>'
        )
        parts.append(
            f'<text x="{right_x + 22 + 25*6.3:.1f}" y="{y + 4:.1f}" '
            f'fill="{MUTED}" font-size="11"> · {long_total}</text>'
        )

    # 8. Legend — two rows: epistemic categories above, shapes below.
    legend_y1 = H - 80
    legend_y2 = H - 50
    parts.append(
        f'<text x="40" y="{legend_y1 - 14}" fill="{MUTED}" font-size="10" '
        f'letter-spacing="1.2" font-weight="600">EPISTEMIC CATEGORY (colour)</text>'
    )
    cursor_x = 40
    for cat in ("disinformation", "pseudoscience", "mischaracterized_science", "unreviewed"):
        color = CATEGORY_COLOR[cat]
        label = CATEGORY_LABEL[cat]
        parts.append(
            f'<circle cx="{cursor_x + 8}" cy="{legend_y1}" r="6" '
            f'fill="{color}" opacity="0.95"/>'
        )
        parts.append(
            f'<text x="{cursor_x + 22}" y="{legend_y1 + 4}" fill="{TEXT}" '
            f'font-size="11">{label}</text>'
        )
        cursor_x += 22 + len(label) * 6.6 + 24

    parts.append(
        f'<text x="40" y="{legend_y2 - 14}" fill="{MUTED}" font-size="10" '
        f'letter-spacing="1.2" font-weight="600">ENTITY TYPE (shape)</text>'
    )
    cursor_x = 40
    for shape, label in (
        ("circle",  "Organisation"),
        ("square",  "Seed publication"),
        ("diamond", "Extracted DOI"),
    ):
        parts.append(
            f'{shape_path(shape, cursor_x + 8, legend_y2, 6)} '
            f'fill="{TEXT}" opacity="0.92"/>'
        )
        parts.append(
            f'<text x="{cursor_x + 22}" y="{legend_y2 + 4}" fill="{TEXT}" '
            f'font-size="11">{label}</text>'
        )
        cursor_x += 22 + len(label) * 6.6 + 24
    # Append node-side colour key for cases.
    for color, label in ((COL_CASE, "Federal case"), (COL_DIRECT, "Exec directive")):
        parts.append(
            f'<circle cx="{cursor_x + 8}" cy="{legend_y2}" r="6" '
            f'fill="{color}" opacity="0.95"/>'
        )
        parts.append(
            f'<text x="{cursor_x + 22}" y="{legend_y2 + 4}" fill="{TEXT}" '
            f'font-size="11">{label}</text>'
        )
        cursor_x += 22 + len(label) * 6.6 + 24

    # 9. Footer.
    parts.append(
        f'<text x="40" y="{H - 14}" fill="{MUTED}" font-size="10">'
        f'Edge weight ∝ log₂(citations + 1), tinted by target category. '
        f'TX v. EEOC (2024)→Heritage Foundation edge represents 70 hits '
        f'in a single embedded EEOC guidance document; unbundle in detailed view. '
        f'All extracted DOIs are «unreviewed» until hand-coded — that is your '
        f'validation-sample priority.</text>'
    )

    parts.append("</svg>")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(parts))

    # Console summary
    n_seed_classified = sum(1 for v in seed_categories.values() if v)
    print(f"Wrote {OUT}")
    print(f"  Cases drawn:    {len(case_y)}")
    print(f"  Seed entities classified: {n_seed_classified}/{len(seed_categories) + len([0 for x in seed_categories if not x])}")
    cat_counts: Counter[str] = Counter(category_for(e, seed_categories) for e in entity_totals)
    print(f"  Category breakdown across cited entities:")
    for cat, n in cat_counts.most_common():
        print(f"    {cat:<26}: {n}")


if __name__ == "__main__":
    main()
