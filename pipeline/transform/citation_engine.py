"""Citation identification engine (F-TR-04, F-TR-05).

Three-layer pattern hierarchy:
    Layer 1 — author-year regex (e.g. "Littman (2018)", "Littman et al. 2018")
    Layer 2 — organisation names + fuzzy match (token sort ratio ≥ threshold)
    Layer 3 — DOI strings (10.xxxx/...)

All matches return CitationMatch records suitable for direct insertion into
the edges table.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import pandas as pd
from rapidfuzz import fuzz

from pipeline.config import FUZZY_MATCH_THRESHOLD, SEED_CORPUS_PATH

DOI_RE = re.compile(r"\b10\.\d{4,}/\S+", re.IGNORECASE)
CONTEXT_WINDOW = 150  # ±150 characters per F-TR-05


_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_SURNAME_INITIAL_RE = re.compile(r"\b([A-Z][a-zA-Z'\-]{1,})(?=,\s+[A-Z]\.)")
_TRAILING_YEAR_RE = re.compile(r"\s*\(?(?:19|20)\d{2}\)?\.?\s*$")
_TRAILING_ETAL_RE = re.compile(r"\s*et\s*al\.?\s*,?\s*$", re.IGNORECASE)

# Case-citation preceders that mean the surname is a *party name*, not an author.
# Match anywhere in the ~30 chars before the surname.
_CASE_CITE_PRECEDER = re.compile(
    r"\b(?:v\.?|vs\.?|ex\s+rel\.?|ex\s+parte|in\s+re)\s+$",
    re.IGNORECASE,
)
# Academic-style preceders. Either:
#   (a) "<First> <Initial>? " — full first name then surname  (e.g. "Stephen B. Levine")
#   (b) "<Initial>. <Initial>?\.? " — initials then surname    (e.g. "P. W. Hruz")
_AUTHOR_PRECEDER = re.compile(
    r"(?:[A-Z][a-z]+(?:\s+[A-Z]\.)?\s+|"
    r"(?:[A-Z]\.\s*){1,3})$"
)
# Last-name-first form: "Surname, X. Y."  (academic bibliography style)
_LAST_NAME_FIRST_FOLLOWER = re.compile(r"^\s*,\s*[A-Z]\.")
# If the surname is followed by ", trans.", "ed.", "eds.", "Trans.", etc., it's
# a translator/editor attribution, not an author.
_TRANS_ED_FOLLOWER = re.compile(r"^\s*[,]?\s*(?:trans|ed|eds)\.", re.IGNORECASE)
# News-quote markers: 'Levine calls...', 'Levine said...', 'Levine told...'
# A speech verb immediately after the surname is characteristic of news
# articles quoting the named person — never of academic citations.
_SPEECH_VERB_FOLLOWER = re.compile(
    r"^\s+(?:calls?|said|says|told|stated|claimed|argued|wrote|wrote\s+that|"
    r"announced|asserted|warned|noted|added|explained|contended|insisted|"
    r"replied|responded|tweeted|posted)\b",
    re.IGNORECASE,
)
# Words that look like first-names to a regex but are actually citation signals
# or honorifics. The match is case-insensitive against the leading capitalised
# word in the preceder.
_PRECEDER_STOPLIST: frozenset[str] = frozenset({
    "see", "cf", "compare", "accord", "contra", "but", "thus",
    "the", "this", "that", "these", "those", "such",
    "and", "or", "with", "from", "to", "for", "in", "of", "on", "by",
    "where", "when", "while", "if", "though",
    "justice", "judge", "honorable", "professor", "doctor",
    "mr", "mrs", "ms", "dr", "rev",
    "saint", "lord", "king", "queen",
})
PROXIMITY_WINDOW = 300  # chars ±surname for nearby-year search


def _author_year_pattern(surname: str, year: int | None) -> re.Pattern[str]:
    """Compile the author-year regex for one surname.

    When `year` is provided, only that exact year matches — this prevents
    cross-attribution across two papers sharing an author (e.g. Mayer/McHugh
    2016 vs Hruz/Mayer/McHugh 2017). When `year` is None, any 19xx/20xx year
    matches.

    Two branches are combined via alternation:

    Branch A — standard forms (lone surname or et al.):
        Littman (2018), Littman et al. 2018, Hruz et al., 2017

    Branch B — multi-author spelled-out forms:
        Hruz, Mayer, & McHugh (2017), Mayer and McHugh (2016),
        Hruz, Mayer, and McHugh, 2017

    Co-author tokens in Branch B must be Capitalised to prevent the window
    from consuming prose and generating false positives. Up to 4 co-authors
    are matched.
    """
    safe = re.escape(surname)
    year_pat = re.escape(str(year)) if year else r"(?:19|20)\d{2}"

    # Branch A: surname [et al.] [,] year
    branch_a = (
        rf"\b{safe}\b"
        r"(?:\s*,)?"
        r"(?:\s*et\s*al\.?)?"
        r"(?:\s*,)?"
        rf"\s*\(?{year_pat}\)?"
    )
    # Branch B: surname followed by 1–4 Capitalised co-author names then year.
    # Each co-author unit: optional comma/space, optional & or 'and', Capitalised word.
    coauthor = r"(?:,?\s+(?:(?:&|and)\s+)?[A-Z][a-zA-Z\-]+)"
    branch_b = (
        rf"\b{safe}\b"
        rf"{coauthor}{{1,4}}"
        rf"(?:\s*,)?\s*\(?{year_pat}\)?"
    )
    return re.compile(f"(?:{branch_a}|{branch_b})", re.IGNORECASE)


def _strip_year_etal(s: str) -> str:
    s = _TRAILING_YEAR_RE.sub("", s.strip())
    return _TRAILING_ETAL_RE.sub("", s).strip()


def _extract_surnames(label: str) -> set[str]:
    """Mine all plausible surnames from a canonical label or alias.

    Strategy:
      1. Find every `Surname, X.` pattern (the academic citation form).
      2. Fall back to the first comma-delimited token after stripping
         trailing year and 'et al.', for short alias forms like
         'Hruz 2017' or 'Mayer & McHugh 2016'.
    """
    out: set[str] = set()
    out.update(_SURNAME_INITIAL_RE.findall(label))

    head = _strip_year_etal(label).split("(")[0]
    # Try the first comma-token — the conventional surname slot.
    first = head.split(",", 1)[0].strip()
    # Drop a trailing initial-only token like 'L.'
    first = re.sub(r"\s+[A-Z]\.?\s*$", "", first).strip()
    if first:
        # Single word → likely surname.
        if " " not in first and re.match(r"^[A-Z]", first):
            out.add(first)
        else:
            # Multi-word: scan tokens, pick those that look like surnames
            # (capitalised, length ≥ 3, not connectors).
            for tok in re.split(r"\s*(?:&|and|,)\s*", first):
                tok = tok.strip().rstrip(".")
                if (
                    len(tok) >= 3
                    and re.match(r"^[A-Z][a-zA-Z'\-]+$", tok)
                    and tok.lower() not in {"and", "the"}
                ):
                    out.add(tok)
    return out


def _extract_year(label: str) -> int | None:
    m = _YEAR_RE.search(label)
    return int(m.group(1)) if m else None


@dataclass(frozen=True)
class SeedEntity:
    entity_id: str
    entity_type: str  # "publication" | "organization"
    canonical_label: str
    aliases: tuple[str, ...]
    associated_org: str | None = None


@dataclass(frozen=True)
class CitationMatch:
    entity_id: str
    raw_citation_text: str
    context: str
    match_layer: int  # 1, 2, or 3
    match_confidence: str  # "exact" or "fuzzy:<score>"
    span: tuple[int, int]  # (start, end) in source text


def load_seed_corpus(path: Path = SEED_CORPUS_PATH) -> list[SeedEntity]:
    """Load and validate the seed corpus CSV."""
    df = pd.read_csv(path)
    required = {"entity_id", "entity_type", "canonical_label", "aliases"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"seed_corpus.csv missing columns: {missing}")

    entities: list[SeedEntity] = []
    for _, row in df.iterrows():
        aliases_raw = row.get("aliases")
        if isinstance(aliases_raw, str) and aliases_raw.strip():
            try:
                aliases = tuple(json.loads(aliases_raw))
            except json.JSONDecodeError:
                aliases = tuple(s.strip() for s in aliases_raw.split(";") if s.strip())
        else:
            aliases = ()
        assoc = row.get("associated_org") if hasattr(row, "get") else None
        associated_org = str(assoc) if assoc is not None and pd.notna(assoc) else None
        entities.append(
            SeedEntity(
                entity_id=str(row["entity_id"]),
                entity_type=str(row["entity_type"]),
                canonical_label=str(row["canonical_label"]),
                aliases=aliases,
                associated_org=associated_org,
            )
        )
    return entities


def _context(text: str, start: int, end: int) -> str:
    lo = max(0, start - CONTEXT_WINDOW)
    hi = min(len(text), end + CONTEXT_WINDOW)
    return text[lo:hi].replace("\n", " ").strip()


def find_layer1(
    text: str,
    entity: SeedEntity,
    *,
    pin_year: bool = True,
) -> list[CitationMatch]:
    """Author-year regex over every surname mined from the entity's
    canonical label and aliases.

    When `pin_year=True` (default), the year is pinned to the entity's year so
    co-authored papers in different years don't cross-attribute. Callers that
    know the surname is unique across the seed corpus (and so cross-attribution
    isn't possible) can pass `pin_year=False` to catch citations to other
    papers by the same author (e.g. Levine 2018 when only Levine 2022 is in
    the seed)."""
    if entity.entity_type != "publication":
        return []
    surnames: set[str] = set()
    surnames.update(_extract_surnames(entity.canonical_label))
    for alias in entity.aliases:
        surnames.update(_extract_surnames(alias))
    year = _extract_year(entity.canonical_label) if pin_year else None

    raw: list[CitationMatch] = []
    for surname in surnames:
        for m in _author_year_pattern(surname, year).finditer(text):
            span = (m.start(), m.end())
            raw.append(
                CitationMatch(
                    entity_id=entity.entity_id,
                    raw_citation_text=m.group(0),
                    context=_context(text, *span),
                    match_layer=1,
                    match_confidence="exact",
                    span=span,
                )
            )

    # Dedupe overlapping spans for the same entity by keeping the longest
    # (e.g. 'Hruz, Mayer, and McHugh (2017)' subsumes 'McHugh (2017)').
    raw.sort(key=lambda c: (c.span[0], -(c.span[1] - c.span[0])))
    deduped: list[CitationMatch] = []
    occupied: list[tuple[int, int]] = []
    for c in raw:
        if any(not (c.span[1] <= s or c.span[0] >= e) for s, e in occupied):
            continue
        deduped.append(c)
        occupied.append(c.span)
    return deduped


def find_layer2(
    text: str, entity: SeedEntity, threshold: int = FUZZY_MATCH_THRESHOLD
) -> list[CitationMatch]:
    """Organisation name matching: exact regex first, fuzzy fallback over windows."""
    if entity.entity_type != "organization":
        return []
    candidates = {entity.canonical_label, *entity.aliases}
    candidates = {c for c in candidates if c and len(c) >= 3}

    matches: list[CitationMatch] = []
    seen_spans: set[tuple[int, int]] = set()

    # Exact regex pass — fast and produces "exact" confidence.
    for cand in candidates:
        pattern = re.compile(rf"\b{re.escape(cand)}\b", re.IGNORECASE)
        for m in pattern.finditer(text):
            span = (m.start(), m.end())
            if span in seen_spans:
                continue
            seen_spans.add(span)
            matches.append(
                CitationMatch(
                    entity_id=entity.entity_id,
                    raw_citation_text=m.group(0),
                    context=_context(text, *span),
                    match_layer=2,
                    match_confidence="exact",
                    span=span,
                )
            )

    # Fuzzy pass — token-windowed sliding match against the canonical label.
    # Only meaningful for multi-word names; single-token aliases (e.g. "ACP")
    # are already caught by the exact regex above.
    label = entity.canonical_label
    label_tokens = label.split()
    if len(label_tokens) >= 2:
        # Index every token's (start, end) in the original text.
        token_spans = [(m.start(), m.end()) for m in re.finditer(r"\S+", text)]
        n = len(label_tokens)
        # Allow window to flex by ±1 token to absorb inserted/dropped words.
        window_sizes = (n - 1, n, n + 1) if n > 1 else (n,)
        label_lc = label.lower()
        best_per_start: dict[int, tuple[int, tuple[int, int]]] = {}
        for w in window_sizes:
            if w < 1 or w > len(token_spans):
                continue
            for i in range(len(token_spans) - w + 1):
                s = token_spans[i][0]
                e = token_spans[i + w - 1][1]
                window_str = text[s:e].lower()
                score = int(fuzz.ratio(label_lc, window_str))
                if score >= threshold:
                    prev = best_per_start.get(i)
                    if prev is None or score > prev[0]:
                        best_per_start[i] = (score, (s, e))

        def _overlaps_existing(span: tuple[int, int]) -> bool:
            return any(not (span[1] <= es or span[0] >= ee) for es, ee in seen_spans)

        for score, span in best_per_start.values():
            if span in seen_spans or _overlaps_existing(span):
                continue
            seen_spans.add(span)
            matches.append(
                CitationMatch(
                    entity_id=entity.entity_id,
                    raw_citation_text=text[span[0] : span[1]],
                    context=_context(text, *span),
                    match_layer=2,
                    match_confidence=f"fuzzy:{score}",
                    span=span,
                )
            )
    return matches


def find_layer1_proximity(
    text: str,
    entity: SeedEntity,
    *,
    pin_year: bool = True,
    window: int = PROXIMITY_WINDOW,
) -> list[CitationMatch]:
    """Author-near-year proximity match for legal-brief citation patterns.

    Catches forms where the year is separated from the surname by paper
    title and journal info, e.g.:
        'Stephen B. Levine, Ethical Concerns About Emerging Treatment
         Paradigms, 44 J. Sex & Marital Therapy 29 (2018)'

    Guards (collectively very strict — proximity matching is noisy without):
      - Reject surnames preceded by case-citation markers ('v.', 'ex rel.', etc.)
      - Require an academic-style preceder (full first name OR initials)
        OR a last-name-first follower ('Surname, X. Y.') — the bibliography form.
      - A year (1990-2030) must appear within ±`window` chars of the surname.
      - Year is pinned when `pin_year=True`.
    """
    if entity.entity_type != "publication":
        return []
    surnames: set[str] = set()
    surnames.update(_extract_surnames(entity.canonical_label))
    for alias in entity.aliases:
        surnames.update(_extract_surnames(alias))
    target_year = _extract_year(entity.canonical_label) if pin_year else None

    matches: list[CitationMatch] = []
    seen: set[tuple[int, int]] = set()
    for surname in surnames:
        pat = re.compile(rf"\b{re.escape(surname)}\b")
        for m in pat.finditer(text):
            start, end = m.start(), m.end()
            preceding = text[max(0, start - 40) : start]
            following = text[end : end + 24]

            if _CASE_CITE_PRECEDER.search(preceding):
                continue
            # Reject translator / editor attributions: "Cass trans.", "Smith ed."
            if _TRANS_ED_FOLLOWER.match(following):
                continue
            # Reject news-quote forms: "Levine calls...", "Smith said..."
            if _SPEECH_VERB_FOLLOWER.match(following):
                continue
            # Accept either preceder pattern OR last-name-first follower.
            preceder_ok = bool(_AUTHOR_PRECEDER.search(preceding))
            follower_ok = bool(_LAST_NAME_FIRST_FOLLOWER.match(following))
            if not (preceder_ok or follower_ok):
                continue
            # Stoplist guard: if the matched preceder leads with a citation-
            # signal word ('See', 'Cf.', 'Justice', etc.), reject.
            if preceder_ok:
                lead = re.search(r"([A-Za-z]+)\W*$", preceding)
                if lead and lead.group(1).lower() in _PRECEDER_STOPLIST:
                    continue

            lo = max(0, start - window)
            hi = min(len(text), end + window)
            window_text = text[lo:hi]

            year_match = None
            for ym in _YEAR_RE.finditer(window_text):
                y = int(ym.group(1))
                if target_year is not None and y != target_year:
                    continue
                if 1990 <= y <= 2030:
                    year_match = ym
                    break
            if year_match is None:
                continue

            year_abs_s = lo + year_match.start()
            year_abs_e = lo + year_match.end()
            span = (min(start, year_abs_s), max(end, year_abs_e))
            if span in seen:
                continue
            seen.add(span)

            cite_text = text[span[0] : span[1]]
            if len(cite_text) > 240:
                cite_text = cite_text[:240].rstrip() + "…"
            matches.append(
                CitationMatch(
                    entity_id=entity.entity_id,
                    raw_citation_text=cite_text,
                    context=_context(text, *span),
                    match_layer=1,
                    match_confidence="proximity",
                    span=span,
                )
            )
    return matches


def find_publication_phrase(
    text: str, entity: SeedEntity, min_words: int = 2
) -> list[CitationMatch]:
    """Match multi-word publication aliases as exact phrases (Layer 1b).

    Catches institutional / phrase-style references such as 'Cass Review',
    'ROGD', or 'Independent Review of Gender Identity Services' that don't
    follow the author-year regex. Single-word aliases are skipped (handled
    by Layer 1's surname matching) to avoid noise.
    """
    if entity.entity_type != "publication":
        return []
    matches: list[CitationMatch] = []
    seen: set[tuple[int, int]] = set()
    for alias in (entity.canonical_label, *entity.aliases):
        # Strip trailing year/etal from alias so 'Cass Review' matches even if
        # the alias is stored as 'Cass Review 2024'.
        phrase = _strip_year_etal(alias).strip()
        if not phrase or len(phrase.split()) < min_words:
            continue
        # Skip phrases that look like author-year forms (handled by Layer 1).
        if _YEAR_RE.search(phrase) or " et al" in phrase.lower():
            continue
        # Skip if the phrase contains a DOI (handled by Layer 3).
        if DOI_RE.search(phrase):
            continue
        # Word-boundary regex match, case-insensitive.
        pattern = re.compile(rf"\b{re.escape(phrase)}\b", re.IGNORECASE)
        for m in pattern.finditer(text):
            span = (m.start(), m.end())
            if span in seen:
                continue
            seen.add(span)
            matches.append(
                CitationMatch(
                    entity_id=entity.entity_id,
                    raw_citation_text=m.group(0),
                    context=_context(text, *span),
                    match_layer=1,
                    match_confidence="exact",
                    span=span,
                )
            )
    return matches


def find_layer3(text: str, entities: Iterable[SeedEntity]) -> list[CitationMatch]:
    """DOI extraction. We surface every DOI found; entity resolution downstream
    will associate DOIs to seed publications where the DOI matches a known one
    (we keep the unresolved DOI as a free-floating publication node otherwise)."""
    matches: list[CitationMatch] = []
    seen: set[tuple[int, int]] = set()
    # Build DOI → entity lookup (publications may have a DOI in their label).
    doi_to_entity: dict[str, str] = {}
    for ent in entities:
        for s in (ent.canonical_label, *ent.aliases):
            for m in DOI_RE.finditer(s):
                doi_to_entity[m.group(0).rstrip(".,;)").lower()] = ent.entity_id

    for m in DOI_RE.finditer(text):
        span = (m.start(), m.end())
        if span in seen:
            continue
        seen.add(span)
        doi = m.group(0).rstrip(".,;)")
        entity_id = doi_to_entity.get(doi.lower(), f"doi:{doi.lower()}")
        matches.append(
            CitationMatch(
                entity_id=entity_id,
                raw_citation_text=doi,
                context=_context(text, *span),
                match_layer=3,
                match_confidence="exact",
                span=span,
            )
        )
    return matches


def find_all_citations(text: str, entities: Iterable[SeedEntity]) -> list[CitationMatch]:
    """Run all three layers, deduplicate by (entity_id, span).

    Year-pinning behaviour: a publication's year is pinned only when at least
    one of its surnames also appears in another seed publication. For
    unique-surname seeds (Levine, Hruz, Cantor, Cass, Dhejne, Littman in the
    current corpus), year-pinning is disabled, so citations to other works by
    the same author still resolve to the seed entity.
    """
    if not text:
        return []
    ents = list(entities)

    # Surname → set of entity_ids using that surname (publication entities only).
    surname_owners: dict[str, set[str]] = {}
    pub_surnames: dict[str, set[str]] = {}
    for ent in ents:
        if ent.entity_type != "publication":
            continue
        sn: set[str] = set()
        sn.update(_extract_surnames(ent.canonical_label))
        for alias in ent.aliases:
            sn.update(_extract_surnames(alias))
        pub_surnames[ent.entity_id] = sn
        for s in sn:
            surname_owners.setdefault(s, set()).add(ent.entity_id)

    out: list[CitationMatch] = []
    for ent in ents:
        if ent.entity_type == "publication":
            shares_surname = any(
                len(surname_owners.get(s, set())) > 1
                for s in pub_surnames.get(ent.entity_id, set())
            )
            out.extend(find_layer1(text, ent, pin_year=shares_surname))
            out.extend(find_publication_phrase(text, ent))
            out.extend(find_layer1_proximity(text, ent, pin_year=shares_surname))
        out.extend(find_layer2(text, ent))
    out.extend(find_layer3(text, ents))

    # Deduplicate: keep the highest-confidence match per (entity_id, span).
    keyed: dict[tuple[str, tuple[int, int]], CitationMatch] = {}
    for m in out:
        key = (m.entity_id, m.span)
        existing = keyed.get(key)
        if existing is None or _confidence_rank(m) > _confidence_rank(existing):
            keyed[key] = m
    return sorted(keyed.values(), key=lambda c: c.span[0])


def _confidence_rank(m: CitationMatch) -> int:
    """exact > fuzzy:high > fuzzy:low. Used only for de-dup tie-breaking."""
    if m.match_confidence == "exact":
        return 1000
    if m.match_confidence.startswith("fuzzy:"):
        try:
            return int(m.match_confidence.split(":", 1)[1])
        except ValueError:
            return 0
    return 0
