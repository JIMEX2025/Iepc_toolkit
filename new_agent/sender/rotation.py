"""Shuffled-deck subject rotation: every subject is used once before any is used again."""

from __future__ import annotations

import random


def next_subject(pool: list[str], deck: dict) -> tuple[str, dict]:
    """Returns (subject, new_deck). Save new_deck only once the email has been accepted, so a
    failed attempt doesn't use up a subject."""
    same = deck.get("pool") == pool
    left = list(deck.get("left") or []) if same else []
    last = deck.get("last") if same else None
    if not left:
        left = random.sample(pool, len(pool))
        if len(left) > 1 and left[0] == last:  # no repeat across two cycles
            j = random.randrange(1, len(left))
            left[0], left[j] = left[j], left[0]
    subject = left.pop(0)
    return subject, {"pool": pool, "left": left, "last": subject}
