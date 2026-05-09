"""Tests for the three-layer citation engine.

These tests pin down the regex behaviour required by F-TR-04 and the
de-duplication rules required by F-TR-05/F-TR-06."""

from __future__ import annotations

from pipeline.transform.citation_engine import (
    SeedEntity,
    find_all_citations,
    find_layer1,
    find_layer1_proximity,
    find_layer2,
    find_layer3,
    load_seed_corpus,
)


# --- Fixtures ----------------------------------------------------------------

LITTMAN = SeedEntity(
    entity_id="pub_littman_2018",
    entity_type="publication",
    canonical_label="Littman, L. (2018). Rapid-onset gender dysphoria.",
    aliases=("Littman 2018", "Littman et al. 2018", "ROGD"),
)
HRUZ = SeedEntity(
    entity_id="pub_hruz_mayer_mchugh_2017",
    entity_type="publication",
    canonical_label="Hruz, P. W., Mayer, L. S., & McHugh, P. R. (2017).",
    aliases=("Hruz 2017", "Hruz et al. 2017"),
)
ACPEDS = SeedEntity(
    entity_id="org_american_college_pediatricians",
    entity_type="organization",
    canonical_label="American College of Pediatricians",
    aliases=("ACPeds", "ACP"),
)


# --- Layer 1: author-year regex ---------------------------------------------

def test_layer1_matches_author_year_with_parens():
    text = "As argued by Littman (2018), the data suggest..."
    matches = find_layer1(text, LITTMAN)
    assert len(matches) == 1
    m = matches[0]
    assert m.match_layer == 1
    assert m.match_confidence == "exact"
    assert m.entity_id == LITTMAN.entity_id
    assert "Littman (2018)" in m.raw_citation_text


def test_layer1_matches_et_al_with_comma_year():
    text = "Hruz et al., 2017 reviewed adolescent endocrinology..."
    matches = find_layer1(text, HRUZ)
    assert len(matches) >= 1
    assert matches[0].match_layer == 1
    assert "Hruz" in matches[0].raw_citation_text
    assert "2017" in matches[0].raw_citation_text


def test_layer1_matches_naked_comma_year():
    text = "see Littman, 2018 for the original claim"
    matches = find_layer1(text, LITTMAN)
    assert len(matches) == 1


def test_layer1_no_false_positive_for_other_year():
    text = "A paper by Jones (1999) is unrelated"
    matches = find_layer1(text, LITTMAN)
    assert matches == []


def test_layer1_skipped_for_organisation_entities():
    text = "American College of Pediatricians (2019) issued a statement"
    matches = find_layer1(text, ACPEDS)
    assert matches == []  # Layer 1 is publication-only


def test_layer1_dedups_overlapping_spans():
    text = "Littman (2018) and again Littman (2018) say so"
    matches = find_layer1(text, LITTMAN)
    assert len(matches) == 2  # Two distinct spans, two matches


# --- Layer 2: organisation regex + fuzzy ------------------------------------

def test_layer2_exact_match_full_name():
    text = "filed by the American College of Pediatricians as amicus"
    matches = find_layer2(text, ACPEDS)
    assert any(m.match_confidence == "exact" for m in matches)
    assert all(m.match_layer == 2 for m in matches)


def test_layer2_exact_match_alias():
    text = "ACPeds also signed the brief"
    matches = find_layer2(text, ACPEDS)
    assert len(matches) >= 1
    assert matches[0].entity_id == ACPEDS.entity_id


def test_layer2_fuzzy_catches_minor_misspelling():
    text = "the American Colege of Pediatricans filed an amicus brief"
    matches = find_layer2(text, ACPEDS, threshold=80)
    fuzzies = [m for m in matches if m.match_confidence.startswith("fuzzy:")]
    assert len(fuzzies) >= 1


def test_layer2_skipped_for_publication_entities():
    text = "American College of Pediatricians is mentioned"
    matches = find_layer2(text, LITTMAN)
    assert matches == []


# --- Layer 3: DOI -----------------------------------------------------------

def test_layer3_extracts_doi():
    text = "Available at doi:10.1371/journal.pone.0202330 today"
    matches = find_layer3(text, [LITTMAN])
    assert len(matches) == 1
    assert matches[0].match_layer == 3
    assert matches[0].raw_citation_text.startswith("10.1371/")


def test_layer3_assigns_doi_fallback_entity_when_unknown():
    text = "See 10.9999/unknown.doi"
    matches = find_layer3(text, [LITTMAN])
    assert len(matches) == 1
    assert matches[0].entity_id.startswith("doi:")


# --- Aggregate behaviour ----------------------------------------------------

def test_find_all_returns_sorted_unique_matches():
    text = (
        "We follow Littman (2018) and the American College of Pediatricians. "
        "See also doi:10.1371/journal.pone.0202330."
    )
    matches = find_all_citations(text, [LITTMAN, ACPEDS])
    layers = {m.match_layer for m in matches}
    assert layers == {1, 2, 3}
    # Sorted by start position.
    spans = [m.span[0] for m in matches]
    assert spans == sorted(spans)


# --- Layer 1 proximity (legal-brief style citations) -----------------------

LEVINE = SeedEntity(
    entity_id="pub_levine_2022",
    entity_type="publication",
    canonical_label="Levine, S. B. (2022). Reflections on the clinician's role.",
    aliases=("Levine 2022", "Levine, 2022"),
)


def test_proximity_matches_brief_style_citation_unpinned_year():
    """Stephen B. Levine, Title..., (2018) — year far from surname."""
    text = (
        "See, e.g., Stephen B. Levine, Ethical Concerns About Emerging "
        "Treatment Paradigms for Gender Dysphoria, 44 J. Sex & Marital "
        "Therapy 29 (2018)."
    )
    matches = find_layer1_proximity(text, LEVINE, pin_year=False)
    assert len(matches) == 1
    m = matches[0]
    assert m.match_confidence == "proximity"
    assert m.entity_id == LEVINE.entity_id
    assert "Levine" in m.raw_citation_text
    assert "2018" in m.raw_citation_text


def test_proximity_rejects_case_citation_v_dot():
    """'Wyeth v. Levine, ... (2009)' — Levine is a party, not an author."""
    text = (
        "We are bound by Wyeth v. Levine, 555 U.S. 555, 565 (2009), and "
        "subsequent cases on preemption."
    )
    matches = find_layer1_proximity(text, LEVINE, pin_year=False)
    assert matches == []


def test_proximity_rejects_lusardi_v_mchugh():
    hruz = SeedEntity(
        entity_id="pub_hruz_mayer_mchugh_2017",
        entity_type="publication",
        canonical_label="Hruz, P. W., Mayer, L. S., & McHugh, P. R. (2017).",
        aliases=("Hruz 2017",),
    )
    text = "but cf. Lusardi v. McHugh, EEOC Appeal No. 0120133395 (Apr. 1, 2015)."
    matches = find_layer1_proximity(text, hruz, pin_year=False)
    # McHugh is a party here, not an author. Must reject.
    assert matches == []


def test_proximity_accepts_last_name_first_form():
    """Footnote-style: 'Levine, S. B., Title..., (2018).'"""
    text = (
        "1. Levine, S. B., Ethical Concerns About Emerging Treatment "
        "Paradigms for Gender Dysphoria, 44 J. Sex & Marital Therapy 29 (2018)."
    )
    matches = find_layer1_proximity(text, LEVINE, pin_year=False)
    assert len(matches) == 1
    assert "Levine" in matches[0].raw_citation_text


def test_proximity_year_pinned_when_required():
    """When the seed pins year=2022, Levine 2018 must NOT match."""
    text = "Stephen B. Levine, Some Other Paper, J. Foo 1 (2018)."
    matches = find_layer1_proximity(text, LEVINE, pin_year=True)
    assert matches == []


def test_proximity_rejects_signal_words():
    """'See Cass [v. ...] (2021)' — 'See' is a signal word, not a first name."""
    cass = SeedEntity(
        entity_id="pub_cass_review_2024",
        entity_type="publication",
        canonical_label="Cass, H. (2024). Independent Review.",
        aliases=("Cass Review",),
    )
    text = "the case-or-controversy requirement. See Cass v. Smith, 999 U.S. 1 (2021)."
    matches = find_layer1_proximity(text, cass, pin_year=False)
    assert matches == []


def test_proximity_rejects_translator_follower():
    """'E. Cass trans., 1998' — 'trans.' marks a translator attribution."""
    cass = SeedEntity(
        entity_id="pub_cass_review_2024",
        entity_type="publication",
        canonical_label="Cass, H. (2024).",
        aliases=("Cass Review",),
    )
    text = "Aristotle, Politics 100 (E. Cass trans., Hackett Publishing 1998)."
    matches = find_layer1_proximity(text, cass, pin_year=False)
    assert matches == []


def test_proximity_rejects_speech_verb_news_quote():
    """News-quote form: 'Rachel Levine calls X..., NPR (Apr. 29, 2022)' —
    speech verb 'calls' immediately after surname signals news, not citation."""
    text = (
        "See e.g. Selena Simmons-Duffin, Rachel Levine calls state anti-LGBTQ "
        "bills disturbing and dangerous to trans youth, NPR (Apr. 29, 2022)."
    )
    matches = find_layer1_proximity(text, LEVINE, pin_year=True)
    assert matches == []


def test_proximity_rejects_judge_honorific():
    """'Judge Levine (2018)' — Judge is an honorific, not a first name."""
    text = "before Judge Levine on this issue (Mar. 1, 2018)."
    matches = find_layer1_proximity(text, LEVINE, pin_year=False)
    assert matches == []


def test_proximity_skipped_for_organization_entity():
    org = SeedEntity(
        entity_id="org_acpeds",
        entity_type="organization",
        canonical_label="American College of Pediatricians",
        aliases=("ACPeds",),
    )
    text = "American College of Pediatricians, Position Statement (2019)."
    assert find_layer1_proximity(text, org) == []


def test_load_seed_corpus_smoke():
    """The shipped seed_corpus.csv must parse without error."""
    entities = load_seed_corpus()
    assert len(entities) > 0
    # Every entity must have an id and a type.
    for e in entities:
        assert e.entity_id
        assert e.entity_type in ("publication", "organization")
