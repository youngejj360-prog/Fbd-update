"""
The match simulator. Pure logic, no Discord/DB imports - takes two rosters and
spits out a MatchResult. Pass a `random.Random` to `simulate_match` for
reproducible results (tests, balance tuning).

Everything is driven straight from each card's `rarity` (LOWER = BETTER, 30 is
fodder, 0.01 is the rarest). Rarity is compared in log space, because it scales
multiplicatively: 0.02 vs 0.01 is as big a deal as 0.2 vs 0.1. Fodder (rarity
above 1) is damped so the gap between a 30 and a 5 matters far less than the
gap between a 0.5 and a 0.05. A team's strength is the average of its starters'
log-rarity, and a tactic nudges attack/defense on top. Formation itself doesn't
affect strength - only which slot a scorer/keeper is drawn from for narration.

Individual players matter on top of the average:
  - a shooter above/below their own team's average shifts shot quality
  - a keeper above/below their own team's average shifts save odds
  - a red card (straight, or second yellow) sends the player off: they stop
    taking part, and their team's attack/defense drops for the rest of the match
  - the occasional last-ditch tackle is logged as a flavor event
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ballsdex.packages.match.formations import (
    ATTACKING_POSITIONS,
    DEFENDING_POSITIONS,
    MIDFIELD_POSITIONS,
    TACTIC_MODIFIERS,
    FormationSlot,
)

if TYPE_CHECKING:
    from ballsdex.core.models import BallInstance

# Rarity handling. Rarity is lower = better, so a card's "cost" is its log-rarity
# (lower cost = stronger card). Fodder (rarity above FODDER_EDGE) is damped by
# FODDER_LOG_WEIGHT so common cards don't swing matches as hard as rare ones.
FODDER_EDGE = 1.0
FODDER_LOG_WEIGHT = 0.4
MIN_RARITY = 0.001  # guard against log(0)

# All the knobs below are in log-rarity units ("nats"): 1.0 is a card being
# ~2.7x rarer than another.
# Taken off a team's attack AND defense for each player sent off.
MAN_DOWN_PENALTY = 0.43
# Tactic modifiers (e.g. 1.15) are applied around this pivot, so a tactic is a
# fixed nudge rather than something that grows with team quality.
TACTIC_PIVOT = 3.3
# Odds, per foul, that it's a straight red rather than a yellow (or nothing).
STRAIGHT_RED_CHANCE = 0.03
YELLOW_CHANCE = 0.16
# Odds a chance that *didn't* produce a foul instead produces a flavor tackle.
TACKLE_CHANCE = 0.08
# Odds any given chance lands in stoppage time (91'-95').
STOPPAGE_CHANCE = 0.06

# Goal probability tuning (all differences are in log-rarity units, higher = better).
BASE_GOAL_CHANCE = 0.18
# Per unit the shooter is above/below their own team's average.
SHOOTER_WEIGHT = 0.30
# Per unit the keeper is above/below their own team's average.
KEEPER_WEIGHT = 0.25
# Goal-chance change per unit of (attack - defense).
DIFF_SCALE = 0.09
MIN_BONUS = -0.13
MAX_BONUS = 0.32
# How the match's chances split between the sides: share moves this much per
# unit of attack difference, clamped so nobody gets zero chances.
CHANCE_SHARE_SCALE = 0.09
CHANCE_SHARE_MIN = 0.15
CHANCE_SHARE_MAX = 0.85


def rarity_cost(rarity: float) -> float:
    """Log-rarity of a card (lower = stronger). Fodder is damped, see FODDER_LOG_WEIGHT."""
    r = max(float(rarity), MIN_RARITY)
    cost = math.log(r)
    return cost * FODDER_LOG_WEIGHT if r > FODDER_EDGE else cost


@dataclass
class RosterEntry:
    slot: FormationSlot
    instance: "BallInstance"

    @property
    def power(self) -> float:
        """Higher = stronger. Just the negated rarity cost, so rarer cards score higher."""
        return -rarity_cost(self.instance.countryball.rarity)


@dataclass
class TeamInput:
    label: str  # display name, e.g. team name or player mention
    tactic: str
    roster: list[RosterEntry]  # 11 entries, slot 0 is always GK

    @property
    def gk(self) -> RosterEntry | None:
        for entry in self.roster:
            if entry.slot.code == "GK":
                return entry
        return None

    @property
    def strength(self) -> float:
        """Average power of the roster (higher = stronger; derived from rarity)."""
        if not self.roster:
            return 0.0
        return sum(e.power for e in self.roster) / len(self.roster)


@dataclass
class MatchEventData:
    minute: int
    order: int
    event_type: str  # goal / miss / save / card / tackle
    team_index: int  # 0 or 1
    instance: "BallInstance | None" = None
    related_instance: "BallInstance | None" = None
    description: str = ""
    card_type: str | None = None  # "yellow" or "red", only set when event_type == "card"
    second_yellow: bool = False  # True when a red came from a second booking


@dataclass
class MatchResult:
    score: list[int] = field(default_factory=lambda: [0, 0])
    events: list[MatchEventData] = field(default_factory=list)
    possession: list[float] = field(default_factory=lambda: [50.0, 50.0])
    shots: list[int] = field(default_factory=lambda: [0, 0])
    shots_on_target: list[int] = field(default_factory=lambda: [0, 0])
    fouls: list[int] = field(default_factory=lambda: [0, 0])


def _weighted_shooter(roster: list[RosterEntry], rng) -> RosterEntry:
    weights = []
    for entry in roster:
        code = entry.slot.code
        if code in ATTACKING_POSITIONS:
            w = 6.0
        elif code in MIDFIELD_POSITIONS:
            w = 2.5
        elif code in DEFENDING_POSITIONS:
            w = 0.6
        else:  # GK
            w = 0.02
        weights.append(w)
    return rng.choices(roster, weights=weights, k=1)[0]


def _on_pitch(team: TeamInput, sent_off: set[int]) -> list[RosterEntry]:
    """Players still allowed to take part (falls back to everyone if somehow empty)."""
    pool = [e for e in team.roster if id(e.instance) not in sent_off]
    return pool or team.roster


def _effective(team: TeamInput) -> tuple[float, float]:
    mod = TACTIC_MODIFIERS.get(team.tactic, TACTIC_MODIFIERS["Balanced"])
    strength = team.strength
    return (
        strength + (mod["attack"] - 1.0) * TACTIC_PIVOT,
        strength + (mod["defense"] - 1.0) * TACTIC_PIVOT,
    )


def simulate_match(
    team_a: TeamInput, team_b: TeamInput, rng: random.Random | None = None
) -> MatchResult:
    rng = rng or random  # module-level functions share Random's interface
    attack_a, defense_a = _effective(team_a)
    attack_b, defense_b = _effective(team_b)
    teams = [team_a, team_b]
    base_strength = [team_a.strength, team_b.strength]

    # Mutable per-match attack/defense, so a red card can knock a team down
    # for the remainder without touching the base numbers above.
    current_attack = [attack_a, attack_b]
    current_defense = [defense_a, defense_b]
    sent_off: list[set[int]] = [set(), set()]
    yellow_counts: dict[int, int] = {}

    # Total chances this match, and how they split between the two sides,
    # weighted by relative attacking strength.
    total_chances = rng.randint(9, 19)
    # Difference-based (not ratio-based) so a tactic nudge is worth the same
    # at every quality tier.
    share_a = max(
        CHANCE_SHARE_MIN,
        min(CHANCE_SHARE_MAX, 0.5 + (attack_a - attack_b) * CHANCE_SHARE_SCALE),
    )
    chances_a = sum(1 for _ in range(total_chances) if rng.random() < share_a)
    chances_b = total_chances - chances_a

    result = MatchResult()
    minutes = sorted(rng.sample(range(1, 91), total_chances))
    # a few chances land in stoppage time
    minutes = sorted(
        rng.randint(91, 95) if rng.random() < STOPPAGE_CHANCE else m for m in minutes
    )

    chance_teams = [0] * chances_a + [1] * chances_b
    rng.shuffle(chance_teams)

    order_counter = 0
    # Chances are already in chronological (minute) order, so state we build
    # up as we go - like a red card - correctly only affects later chances.
    for minute, team_index in zip(minutes, chance_teams):
        defending_index = 1 - team_index
        attacking_team = teams[team_index]
        defending_team = teams[defending_index]
        result.shots[team_index] += 1

        attackers = _on_pitch(attacking_team, sent_off[team_index])
        shooter = _weighted_shooter(attackers, rng)
        keeper = defending_team.gk

        # A shooter / keeper notably above or below their own team's average
        # shifts the odds on top of the raw team numbers.
        shooter_edge = (shooter.power - base_strength[team_index]) * SHOOTER_WEIGHT
        keeper_edge = 0.0
        if keeper:
            keeper_edge = (keeper.power - base_strength[defending_index]) * KEEPER_WEIGHT

        atk = current_attack[team_index] + shooter_edge
        dfc = current_defense[defending_index] + keeper_edge
        diff = atk - dfc
        goal_chance = BASE_GOAL_CHANCE + max(MIN_BONUS, min(MAX_BONUS, diff * DIFF_SCALE))

        roll = rng.random()
        order_counter += 1
        if roll < goal_chance:
            result.score[team_index] += 1
            result.shots_on_target[team_index] += 1
            assist = None
            if rng.random() < 0.55:
                candidates = [e for e in attackers if e.instance is not shooter.instance]
                if candidates:
                    assist = _weighted_shooter(candidates, rng).instance
            result.events.append(
                MatchEventData(
                    minute=minute,
                    order=order_counter,
                    event_type="goal",
                    team_index=team_index,
                    instance=shooter.instance,
                    related_instance=assist,
                )
            )
        elif roll < goal_chance + 0.30:
            # on target but saved
            result.shots_on_target[team_index] += 1
            result.events.append(
                MatchEventData(
                    minute=minute,
                    order=order_counter,
                    event_type="save",
                    team_index=team_index,
                    instance=shooter.instance,
                    related_instance=keeper.instance if keeper else None,
                )
            )
        else:
            result.events.append(
                MatchEventData(
                    minute=minute,
                    order=order_counter,
                    event_type="miss",
                    team_index=team_index,
                    instance=shooter.instance,
                )
            )

        defenders_pool = _on_pitch(defending_team, sent_off[defending_index])
        defenders = [e for e in defenders_pool if e.slot.code in DEFENDING_POSITIONS] or defenders_pool

        # small independent chance of a foul from the defending side around this passage of play
        if rng.random() < 0.12:
            order_counter += 1
            fouler = rng.choice(defenders)
            result.fouls[defending_index] += 1

            card_type: str | None = None
            second_yellow = False
            card_roll = rng.random()
            if card_roll < STRAIGHT_RED_CHANCE:
                card_type = "red"
            elif card_roll < STRAIGHT_RED_CHANCE + YELLOW_CHANCE:
                fouler_id = id(fouler.instance)
                yellow_counts[fouler_id] = yellow_counts.get(fouler_id, 0) + 1
                if yellow_counts[fouler_id] >= 2:
                    card_type = "red"
                    second_yellow = True
                else:
                    card_type = "yellow"

            if card_type:
                if card_type == "red":
                    sent_off[defending_index].add(id(fouler.instance))
                    current_attack[defending_index] -= MAN_DOWN_PENALTY
                    current_defense[defending_index] -= MAN_DOWN_PENALTY
                result.events.append(
                    MatchEventData(
                        minute=minute,
                        order=order_counter,
                        event_type="card",
                        team_index=defending_index,
                        instance=fouler.instance,
                        card_type=card_type,
                        second_yellow=second_yellow,
                    )
                )
        elif rng.random() < TACKLE_CHANCE:
            # no foul this time around - occasionally log a clean, last-ditch
            # tackle instead, just for flavor. Doesn't touch the score/stats.
            order_counter += 1
            tackler = rng.choice(defenders)
            result.events.append(
                MatchEventData(
                    minute=minute,
                    order=order_counter,
                    event_type="tackle",
                    team_index=defending_index,
                    instance=tackler.instance,
                    related_instance=shooter.instance,
                )
            )

    # possession is a light function of shot share plus some noise, always sums to 100
    base_a = 100 * chances_a / total_chances if total_chances else 50.0
    noise = rng.uniform(-8, 8)
    poss_a = min(78.0, max(22.0, base_a + noise))
    result.possession = [round(poss_a, 1), round(100 - poss_a, 1)]

    result.events.sort(key=lambda e: (e.minute, e.order))
    return result


def determine_man_of_the_match(
    result: MatchResult,
) -> tuple["BallInstance", int] | None:
    """Simple heuristic MOTM: goals/assists/saves/tackles score points, cards cost them."""
    scores: dict[int, float] = {}
    info: dict[int, tuple["BallInstance", int]] = {}

    def bump(instance, team_index: int, amount: float) -> None:
        if instance is None:
            return
        key = id(instance)
        scores[key] = scores.get(key, 0) + amount
        info[key] = (instance, team_index)

    for e in result.events:
        if e.event_type == "goal":
            bump(e.instance, e.team_index, 4)
            if e.related_instance:
                bump(e.related_instance, e.team_index, 2)
        elif e.event_type == "save":
            if e.related_instance:  # credit the keeper, not the shooter
                bump(e.related_instance, 1 - e.team_index, 2)
        elif e.event_type == "tackle":
            bump(e.instance, e.team_index, 1)
        elif e.event_type == "card":
            bump(e.instance, e.team_index, -2 if e.card_type == "red" else -1)

    if not scores:
        return None
    best_key = max(scores, key=lambda k: scores[k])
    if scores[best_key] <= 0:
        return None
    return info[best_key]