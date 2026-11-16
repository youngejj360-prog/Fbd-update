"""
Single source of truth for turning a card's `rarity` into a strength rating.

In this project LOWER rarity is BETTER (30 = worst, 0.01 = best), but the
simulator, the XI suggester and every on-screen "OVR" want HIGHER = BETTER.
Everything goes through `card_rating` so that direction is defined in exactly
one place.
"""

from __future__ import annotations

RARITY_WORST = 30.0
RARITY_BEST = 0.01


def card_rating(rarity: float) -> float:
    """Map rarity (30 -> 0.01) onto a 0-100 rating where higher is better."""
    clamped = min(max(float(rarity), RARITY_BEST), RARITY_WORST)
    return (RARITY_WORST - clamped) / (RARITY_WORST - RARITY_BEST) * 100.0