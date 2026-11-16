"""
Shared helpers for turning a saved/in-progress XI (formation + slot->instance
mapping) into loaded BallInstance objects, artwork, and team rarity - used by both the
XI builder commands and the match simulator so the two never drift apart.
"""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING

from ballsdex.core.models import BallInstance
from ballsdex.packages.match.emoji_cache import get_emoji_image
from ballsdex.packages.match.formations import get_formation_slots
from ballsdex.packages.match.sim import RosterEntry

if TYPE_CHECKING:
    from PIL.Image import Image


async def load_instances(slots: dict[str, int], player_id: int) -> dict[int, BallInstance]:
    """
    slots maps slot_index (as stored, may be str keys from JSON) -> ball_instance id.

    Only cards currently owned by `player_id` (the team owner's Player pk) are
    returned. A card that was traded away, deleted, or never theirs simply comes
    back missing, so the slot counts as empty everywhere (view, active, match).
    """
    ids = [int(v) for v in slots.values() if v is not None]
    if not ids:
        return {}
    instances = await BallInstance.filter(id__in=ids, player_id=player_id).prefetch_related(
        "player"
    )
    by_id = {i.pk: i for i in instances}
    return {int(k): by_id[int(v)] for k, v in slots.items() if v is not None and int(v) in by_id}


async def build_roster_entries(
    formation: str, slots: dict[str, int], player_id: int
) -> list[RosterEntry]:
    """Returns RosterEntry list (only for slots whose card the owner still has) in slot order."""
    instances_by_slot = await load_instances(slots, player_id)
    formation_slots = {s.index: s for s in get_formation_slots(formation)}
    entries = []
    for slot_index, instance in instances_by_slot.items():
        slot = formation_slots.get(slot_index)
        if slot is None:
            continue
        entries.append(RosterEntry(slot=slot, instance=instance))
    entries.sort(key=lambda e: e.slot.index)
    return entries


def instance_rarity(instance: BallInstance) -> float:
    """The card's rarity (LOWER = BETTER)."""
    return float(instance.countryball.rarity)


def compute_team_rarity_for_instances(instances: list[BallInstance]) -> float | None:
    """
    Team rarity for display: the geometric mean of the cards' rarity (lower = better).
    Geometric rather than arithmetic so a single 0.01 card isn't swallowed by fodder.
    None when there are no cards.
    """
    if not instances:
        return None
    logs = [math.log(max(instance_rarity(i), 0.001)) for i in instances]
    return math.exp(sum(logs) / len(logs))


def compute_team_rarity(entries: list[RosterEntry]) -> float | None:
    return compute_team_rarity_for_instances([e.instance for e in entries])


def format_rarity(value: float | None) -> str:
    """Compact display: 12.3 / 1.25 / 0.07 / 0.012. '-' when there's nothing to show."""
    if value is None:
        return "-"
    if value >= 10:
        return f"{value:.1f}"
    if value >= 0.1:
        return f"{value:.2f}"
    return f"{max(value, 0.001):.3f}".rstrip("0").rstrip(".")


async def build_render_payload(
    formation: str, slots: dict[str, int], player_id: int
) -> dict[int, tuple[BallInstance, "Image | None"]]:
    instances_by_slot = await load_instances(slots, player_id)
    slot_indexes = list(instances_by_slot.keys())
    faces = await asyncio.gather(
        *(get_emoji_image(instances_by_slot[i].countryball.emoji_id) for i in slot_indexes)
    )
    return {
        slot_index: (instances_by_slot[slot_index], face)
        for slot_index, face in zip(slot_indexes, faces)
    }