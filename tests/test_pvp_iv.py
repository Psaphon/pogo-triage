import itertools
import math
from fractions import Fraction
from pathlib import Path

import pytest

from pogo_triage.costs import cp
from pogo_triage.pvp_iv import IvRanker
from pogo_triage.sources.gamemaster import parse_gamemaster

GM = parse_gamemaster(
    (Path(__file__).parent / "fixtures" / "gamemaster_sample.json").read_text(encoding="utf-8")
)
AZUMARILL = GM.species["azumarill"]
BULBASAUR = GM.species["bulbasaur"]
RANKER = IvRanker()


def test_rank_one_spread_is_not_the_hundo_for_azumarill_great():
    best = RANKER.best_spread(AZUMARILL, 1500)
    assert best != (15, 15, 15)
    assert best[0] < best[1]  # low attack, high bulk
    top = RANKER.rank(AZUMARILL, best, 1500)
    hundo = RANKER.rank(AZUMARILL, (15, 15, 15), 1500)
    assert top.rank == 1
    assert top.quality == 1.0
    assert hundo.rank > 1
    assert hundo.quality < 1.0


def test_ranks_cover_all_spreads():
    worst = RANKER.rank(AZUMARILL, (15, 0, 0), 1500)
    assert worst.spreads == 4096
    assert worst.rank > 4000
    assert RANKER.rank(AZUMARILL, (0, 15, 15), 1500).rank < 100


def test_level_is_highest_under_the_cap():
    ranked = RANKER.rank(AZUMARILL, (0, 15, 15), 1500)
    assert cp(AZUMARILL, ranked.level, (0, 15, 15)) <= 1500
    assert cp(AZUMARILL, ranked.level + 0.5, (0, 15, 15)) > 1500


def test_species_under_the_cap_is_evaluated_at_max_level_and_hundo_wins():
    assert RANKER.best_spread(BULBASAUR, 1500) == (15, 15, 15)
    assert RANKER.rank(BULBASAUR, (15, 15, 15), 1500).level == 50.0


def test_uncapped_league_uses_max_level_and_hundo_wins():
    assert RANKER.best_spread(AZUMARILL, None) == (15, 15, 15)
    assert RANKER.rank(AZUMARILL, (0, 0, 0), None).level == 50.0


def test_max_level_limits_the_search():
    low = IvRanker(max_level=40)
    assert low.rank(BULBASAUR, (15, 15, 15), 1500).level == 40.0


def test_rejects_bad_ivs():
    with pytest.raises(ValueError, match="IVs"):
        RANKER.rank(AZUMARILL, (16, 0, 0), 1500)


class _Stats:
    def __init__(self, attack: int, defense: int, stamina: int) -> None:
        self.attack, self.defense, self.stamina = attack, defense, stamina


def _exact_ranks(species: _Stats, cap: int) -> dict[tuple[int, int, int], int]:
    """Independent reference: exact rational stat products, so ties are exact."""
    table = RANKER.table
    levels = sorted(lv for lv in table.cp_multipliers if lv <= RANKER.max_level)
    products = {}
    for ivs in itertools.product(range(16), repeat=3):
        atk, dfn, sta = (
            base + iv
            for base, iv in zip(
                (species.attack, species.defense, species.stamina), ivs, strict=True
            )
        )
        best = None
        for lv in levels:
            mult = table.cp_multipliers[lv]
            if max(10, math.floor(atk * math.sqrt(dfn * sta) * mult * mult / 10)) > cap:
                break
            hp = max(10, math.floor(sta * mult))
            best = Fraction(atk * dfn * hp) * Fraction(mult) ** 2
        products[ivs] = best
    ordered = sorted(products.values(), reverse=True)
    return {ivs: ordered.index(value) + 1 for ivs, value in products.items()}


@pytest.mark.parametrize(
    ("stats", "cap"),
    [(_Stats(121, 152, 155), 1500), (_Stats(143, 285, 190), 2500)],
)
def test_ranks_match_exact_reference_including_ties(stats, cap):
    expected = _exact_ranks(stats, cap)
    mismatched = [
        ivs for ivs, rank in expected.items() if RANKER.rank(stats, ivs, cap).rank != rank
    ]
    assert mismatched == []
