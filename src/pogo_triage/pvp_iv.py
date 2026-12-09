"""IV rank within a PvP league's CP cap.

For every one of the 4096 IV spreads the highest level at or under the cap is found, and spreads
are ordered by stat product (attack x defense x HP at that level), the measure PvP rank lists use.
Rank 1 is the best spread; tied spreads share a rank.
"""

from bisect import bisect_right
from dataclasses import dataclass
from itertools import product
from math import floor
from typing import Protocol

from pogo_triage.costs import MAX_IV, CostTable, cp, load_cost_table

_SPREADS = tuple(product(range(MAX_IV + 1), repeat=3))


class BaseStats(Protocol):
    attack: int
    defense: int
    stamina: int


@dataclass(frozen=True)
class IvRank:
    rank: int  # 1 = best spread; ties share a rank
    spreads: int  # number of IV spreads ranked (4096)
    level: float  # level the spread is evaluated at, the highest under the cap
    stat_product: float
    best_product: float

    @property
    def quality(self) -> float:
        """Stat product as a fraction of the rank-1 spread's, from 0 to 1."""
        return self.stat_product / self.best_product


class IvRanker:
    """Ranks IV spreads for a league. Rankings are cached per (species stats, cap)."""

    def __init__(self, table: CostTable | None = None, max_level: float | None = None) -> None:
        self.table = table or load_cost_table()
        top = self.table.max_level
        self.max_level = top if max_level is None else min(float(max_level), top)
        self._levels = sorted(lv for lv in self.table.cp_multipliers if lv <= self.max_level)
        self._cache: dict[tuple[int, int, int, int | None], tuple] = {}

    def _level_for(self, species: BaseStats, ivs: tuple[int, int, int], cap: int | None) -> float:
        """Highest level whose CP is at or under `cap` (level 1 if none; max level if uncapped)."""
        if cap is None:
            return self._levels[-1]
        low, high = 0, len(self._levels) - 1
        while low < high:  # CP rises with level, so binary-search the last level under the cap
            mid = (low + high + 1) // 2
            if cp(species, self._levels[mid], ivs, self.table) <= cap:
                low = mid
            else:
                high = mid - 1
        return self._levels[low]

    def _product(self, species: BaseStats, ivs: tuple[int, int, int], level: float) -> float:
        mult = self.table.cp_multipliers[level]
        atk, defense, sta = ivs
        hp = max(10, floor((species.stamina + sta) * mult))
        # Multiply the integers first and apply the multiplier once, so spreads with equal products
        # get bit-identical floats and genuinely share a rank (float order would split ties).
        return (species.attack + atk) * (species.defense + defense) * hp * (mult * mult)

    def _ranking(self, species: BaseStats, cap: int | None) -> tuple:
        key = (species.attack, species.defense, species.stamina, cap)
        if key not in self._cache:
            levels, products = {}, {}
            for ivs in _SPREADS:
                levels[ivs] = self._level_for(species, ivs, cap)
                products[ivs] = self._product(species, ivs, levels[ivs])
            self._cache[key] = (levels, products, sorted(products.values()))
        return self._cache[key]

    def rank(self, species: BaseStats, ivs: tuple[int, int, int], cap: int | None) -> IvRank:
        """Rank `ivs` among all spreads for `species` under CP cap `cap` (None = uncapped)."""
        if len(ivs) != 3 or any(not 0 <= iv <= MAX_IV for iv in ivs):
            raise ValueError("IVs must be three values from 0 to 15")
        levels, products, ordered = self._ranking(species, cap)
        value = products[ivs]
        better = len(ordered) - bisect_right(ordered, value)
        return IvRank(
            rank=better + 1,
            spreads=len(ordered),
            level=levels[ivs],
            stat_product=value,
            best_product=ordered[-1],
        )

    def best_spread(self, species: BaseStats, cap: int | None) -> tuple[int, int, int]:
        """The lowest-sorting rank-1 spread (ties broken by IV order, so it is deterministic)."""
        _, products, ordered = self._ranking(species, cap)
        return next(ivs for ivs in _SPREADS if products[ivs] == ordered[-1])
