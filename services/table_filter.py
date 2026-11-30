"""Name matching for the schema sidebar's search box (no Qt, unit-testable).

The box accepts several comma-separated terms ("m_client, f_pii") and shows
every name that matches *any* of them, ranked by its best-matching term.
A single term behaves exactly as the box always did.
"""

NO_MATCH = -1


def split_terms(search_text: str) -> list:
    """Lower-cased, trimmed, non-empty comma-separated terms."""
    return [t.strip().lower() for t in (search_text or "").split(",") if t.strip()]


def score_term(name: str, term: str) -> int:
    """exact 1000 > prefix 900 > substring 800 > in-order fuzzy 700;
    NO_MATCH (-1) when *term* doesn't match *name* at all."""
    nl = name.lower()
    if nl == term:
        return 1000
    if nl.startswith(term):
        return 900
    if term in nl:
        return 800
    idx = 0
    for ch in nl:
        if idx < len(term) and ch == term[idx]:
            idx += 1
    if idx == len(term):
        return 700
    return NO_MATCH


def score_name(name: str, terms: list) -> int:
    """Best score of *name* across *terms* (NO_MATCH if none match)."""
    return max((score_term(name, t) for t in terms), default=NO_MATCH)
