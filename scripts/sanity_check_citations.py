"""Sanity-check the citation engine against representative text snippets.

Run: python scripts/sanity_check_citations.py

Uses the shipped seed corpus and exercises every entity type, plus several
edge cases (misspellings → fuzzy, unknown DOI → fallback, false-positive
guards). No API calls; safe to run offline.
"""

from __future__ import annotations

from collections import defaultdict

from pipeline.transform.citation_engine import find_all_citations, load_seed_corpus

# Representative excerpts — synthetic, but modelled on the kind of prose
# found in TX legislative findings sections, expert declarations, and amicus
# briefs in GAC litigation.
SAMPLES: list[tuple[str, str, list[str]]] = [
    # (label, text, list of entity_ids that should be found)
    (
        "TX legislative findings — common opener",
        "Section 1. The Legislature finds that gender dysphoria in adolescents is "
        "a contested clinical category. See Littman (2018); Hruz, Mayer, and "
        "McHugh (2017). The American College of Pediatricians has issued "
        "statements consistent with this view.",
        ["pub_littman_2018", "pub_hruz_mayer_mchugh_2017",
         "org_american_college_pediatricians"],
    ),
    (
        "Expert declaration — abbreviated cites",
        "As I have testified previously, the views of ACPeds and SEGM are "
        "supported by Cantor, 2020 and Levine 2022. See also Mayer & McHugh 2016.",
        ["org_american_college_pediatricians", "org_segm",
         "pub_cantor_2020", "pub_levine_2022", "pub_mayer_mchugh_2016"],
    ),
    (
        "Amicus brief — organisation soup",
        "Amici Alliance Defending Freedom, Heritage Foundation, Family Research "
        "Council, and Do No Harm respectfully submit this brief.",
        ["org_alliance_defending_freedom", "org_heritage_foundation",
         "org_family_research_council", "org_do_no_harm"],
    ),
    (
        "DOI in a footnote",
        "1 See Littman, L., Rapid-onset gender dysphoria in adolescents, "
        "available at https://doi.org/10.1371/journal.pone.0202330",
        ["pub_littman_2018"],  # plus a Layer 3 DOI hit
    ),
    (
        "Unknown DOI — should fall back to doi: prefix",
        "Cf. 10.9999/unknown.preprint.2099 (forthcoming).",
        [],  # no seed match expected; only doi: fallback
    ),
    (
        "Fuzzy: minor misspelling of organisation",
        "the American Colege of Pediatricans filed an amicus brief in support",
        ["org_american_college_pediatricians"],
    ),
    (
        "Cass Review — recent addition to TX findings",
        "Recent reviews, including the Cass Review, urge caution. See Cass, 2024.",
        ["pub_cass_review_2024"],
    ),
    (
        "False-positive guard: unrelated author/year combo",
        "As Smith (2010) discussed, paediatric medicine has evolved.",
        [],
    ),
    (
        "False-positive guard: 'minor' as common word, no surname trigger",
        "A minor child shall not be deprived of medically necessary care.",
        [],
    ),
]


def main() -> int:
    entities = load_seed_corpus()
    print(f"Seed corpus loaded: {len(entities)} entities\n")

    total_expected = 0
    total_found_expected = 0
    misses: list[tuple[str, str]] = []
    spurious: list[tuple[str, str, str]] = []

    for label, text, expected_ids in SAMPLES:
        matches = find_all_citations(text, entities)
        found_ids = {m.entity_id for m in matches if not m.entity_id.startswith("doi:")}
        doi_hits = [m for m in matches if m.entity_id.startswith("doi:")]

        print(f"--- {label} ---")
        for m in matches:
            print(f"  L{m.match_layer} [{m.match_confidence:>10}] "
                  f"{m.entity_id:<40} {m.raw_citation_text!r}")
        if not matches:
            print("  (no matches)")

        # Tally hits/misses against expectation.
        expected_set = set(expected_ids)
        total_expected += len(expected_set)
        for eid in expected_set:
            if eid in found_ids:
                total_found_expected += 1
            else:
                misses.append((label, eid))

        # Anything in `expected: []` samples that produces a non-DOI match
        # is a false positive worth flagging.
        if not expected_set:
            for m in matches:
                if not m.entity_id.startswith("doi:"):
                    spurious.append((label, m.entity_id, m.raw_citation_text))
        # Free-floating DOIs in unknown-DOI samples are expected, not spurious.
        if doi_hits:
            print(f"  + {len(doi_hits)} DOI hit(s) (Layer 3)")
        print()

    # Coverage summary by entity_id across all samples.
    expected_per_entity: dict[str, int] = defaultdict(int)
    for _, _, ids in SAMPLES:
        for eid in ids:
            expected_per_entity[eid] += 1

    print("=" * 60)
    print(f"Recall on expected hits: {total_found_expected}/{total_expected} "
          f"({100 * total_found_expected / total_expected if total_expected else 0:.0f}%)")
    if misses:
        print(f"Missed {len(misses)} expected hits:")
        for label, eid in misses:
            print(f"  - {eid} in {label!r}")
    if spurious:
        print(f"Spurious matches in expected-empty samples ({len(spurious)}):")
        for label, eid, txt in spurious:
            print(f"  - {eid}: {txt!r} in {label!r}")
    if not misses and not spurious:
        print("All expectations met. No spurious matches.")
    return 0 if not misses and not spurious else 1


if __name__ == "__main__":
    raise SystemExit(main())
