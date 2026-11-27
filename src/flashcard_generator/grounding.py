"""One definition of "this quote really is in the notes", shared by every generator.

The multi-stage pipeline uses it to reject facts whose quote was invented. The research
database uses it to measure every generator the same way, so single-prompt cards can be
compared with pipeline cards on equal terms.
"""

from __future__ import annotations

import re


def normalize(text: str) -> str:
    """Collapse every run of whitespace to one space. This is the only leniency in the check."""
    return re.sub(r"\s+", " ", text).strip()


def source_status(source: str | None, notes_normalized: str) -> int | None:
    """1 if every quote in a card's source is verbatim in the notes, 0 if any is not, None if it has no quote.

    A pipeline card can carry several quotes (one per fact it tests) separated by a blank line;
    all of them must be found. Matching is exact apart from whitespace: case, punctuation and
    symbols must be identical.
    """
    parts = [normalize(part) for part in re.split(r"\n\s*\n", source or "") if part.strip()]
    if not parts:
        return None
    return int(all(part in notes_normalized for part in parts))


def card_source_flags(notes: str, cards: list[dict]) -> list[int | None]:
    """source_status for each card, in order. Normalises the notes once."""
    notes_normalized = normalize(notes)
    return [source_status(card.get("source"), notes_normalized) for card in cards]
