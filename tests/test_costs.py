from pathlib import Path

import pytest

from pogo_triage.costs import CostError, CostTable, cost_to_level, cp, load_cost_table
from pogo_triage.sources.gamemaster import parse_gamemaster

GM = parse_gamemaster(
    (Path(__file__).parent / "fixtures" / "gamemaster_sample.json").read_text(encoding="utf-8")
)

# Reference CP values and their published sources:
#   - PvPoke gamemaster `level25CP` (CP at level 25 with 0/0/0 IVs), for the species whose stats
#     are in the fixture: https://github.com/pvpoke/pvpoke/blob/master/src/data/gamemaster.json
#   - Max CP at level 40 / 50 with 15/15/15 IVs, as listed on Pokemon GO Hub and Bulbapedia
#     (Mewtwo 4178 at level 40 and 4724 at level 50; Bulbasaur 1115 at level 40).
CP_REFERENCES = [
    ("bulbasaur", 25, (0, 0, 0), 627),
    ("charizard", 25, (0, 0, 0), 1784),
    ("charizard_mega_x", 25, (0, 0, 0), 2424),
    ("charizard_mega_y", 25, (0, 0, 0), 2826),
    ("mewtwo", 25, (0, 0, 0), 2641),
    ("mewtwo", 40, (15, 15, 15), 4178),
    ("mewtwo", 50, (15, 15, 15), 4724),
    ("bulbasaur", 40, (15, 15, 15), 1115),
]


@pytest.mark.parametrize(("species", "level", "ivs", "expected"), CP_REFERENCES)
def test_cp_matches_published_values(species, level, ivs, expected):
    assert cp(GM.species[species], level, ivs) == expected


def test_cp_has_minimum_of_ten():
    weak = GM.species["bulbasaur"]
    assert cp(weak, 1, (0, 0, 0)) >= 10


def test_cp_rejects_bad_input():
    mewtwo = GM.species["mewtwo"]
    with pytest.raises(CostError):
        cp(mewtwo, 40, (16, 0, 0))
    with pytest.raises(CostError):
        cp(mewtwo, 40.25, (0, 0, 0))
    with pytest.raises(CostError):
        cp(mewtwo, 51, (0, 0, 0))


# Published totals (Pokemon GO Hub / Bulbapedia): 1->40 is 270,000 Stardust and 304 Candy;
# 40->50 is 250,000 Stardust and 296 XL Candy.
def test_published_totals_one_to_forty_and_forty_to_fifty():
    low = cost_to_level(1, 40)
    assert (low.stardust, low.candy, low.xl_candy) == (270_000, 304, 0)
    high = cost_to_level(40, 50)
    assert (high.stardust, high.candy, high.xl_candy) == (250_000, 0, 296)


def test_twenty_to_forty_total():
    cost = cost_to_level(20, 40)
    assert (cost.stardust, cost.candy, cost.xl_candy) == (225_000, 248, 0)


def test_twenty_to_fifty_combines_both_ranges():
    cost = cost_to_level(20, 50)
    assert (cost.stardust, cost.candy, cost.xl_candy) == (475_000, 248, 296)


def test_no_op_and_half_level_steps():
    assert cost_to_level(30, 30) == cost_to_level(1, 1)
    assert cost_to_level(30, 30).stardust == 0
    assert cost_to_level(1, 1.5).stardust == 200
    assert cost_to_level(39.5, 40).candy == 15
    assert cost_to_level(40, 40.5).xl_candy == 10


def test_lucky_halves_stardust_only():
    base, lucky = cost_to_level(1, 40), cost_to_level(1, 40, lucky=True)
    assert lucky.stardust == base.stardust // 2 == 135_000
    assert (lucky.candy, lucky.xl_candy) == (base.candy, base.xl_candy)


def test_shadow_costs_twenty_percent_more():
    base, shadow = cost_to_level(1, 40), cost_to_level(1, 40, shadow=True)
    assert shadow.stardust == 324_000
    assert shadow.candy > base.candy
    assert cost_to_level(40, 50, shadow=True).xl_candy > 296


def test_purified_costs_ten_percent_less():
    base, purified = cost_to_level(1, 40), cost_to_level(1, 40, purified=True)
    assert purified.stardust == 243_000
    assert purified.candy < base.candy


def test_multipliers_round_up_per_step():
    # One 1-Candy step: 1 * 1.2 = 1.2 -> 2 and 1 * 0.9 = 0.9 -> 1.
    assert cost_to_level(1, 1.5, shadow=True).candy == 2
    assert cost_to_level(1, 1.5, purified=True).candy == 1
    # 12 XL Candy step: 12 * 1.2 = 14.4 -> 15, 12 * 0.9 = 10.8 -> 11.
    assert cost_to_level(42, 42.5, shadow=True).xl_candy == 15
    assert cost_to_level(42, 42.5, purified=True).xl_candy == 11


# Published 20->50 totals: https://www.dittobase.com/pokemon-go/power-up-calculator
# (the XL Candy totals also appear on Pokemon GO Hub). Half-up rounding gives lower ones.
@pytest.mark.parametrize(
    ("kind", "candy", "xl_candy"), [("shadow", 312, 360), ("purified", 238, 272)]
)
def test_shadow_and_purified_match_published_totals(kind, candy, xl_candy):
    cost = cost_to_level(20, 50, **{kind: True})
    assert (cost.candy, cost.xl_candy) == (candy, xl_candy)


def test_shadow_and_lucky_combine():
    both = cost_to_level(1, 40, shadow=True, lucky=True)
    assert both.stardust == 162_000


def test_shadow_and_purified_conflict():
    with pytest.raises(CostError):
        cost_to_level(1, 40, shadow=True, purified=True)


@pytest.mark.parametrize(("current", "target"), [(40, 30), (0.5, 10), (10, 50.5), (10, 10.25)])
def test_invalid_levels_raise(current, target):
    with pytest.raises(CostError):
        cost_to_level(current, target)


def test_config_edit_changes_results(tmp_path):
    text = (
        "levels = [\n"
        "  { level = 1.0, cp_multiplier = 0.094, stardust = 500, candy = 3, xl_candy = 0 },\n"
        "  { level = 1.5, cp_multiplier = 0.135, stardust = 0, candy = 0, xl_candy = 0 },\n"
        "]\n"
        "[multipliers]\n"
        "shadow = { stardust = 2.0, candy = 1.0, xl_candy = 1.0 }\n"
        "purified = { stardust = 1.0, candy = 1.0, xl_candy = 1.0 }\n"
        "lucky = { stardust = 1.0, candy = 1.0, xl_candy = 1.0 }\n"
    )
    path = tmp_path / "costs.toml"
    path.write_text(text, encoding="utf-8")
    table = load_cost_table(path)
    assert isinstance(table, CostTable)
    assert cost_to_level(1, 1.5, table=table).stardust == 500
    assert cost_to_level(1, 1.5, shadow=True, table=table).stardust == 1000


def test_malformed_config_raises(tmp_path):
    path = tmp_path / "costs.toml"
    path.write_text("levels = []\n", encoding="utf-8")
    with pytest.raises(CostError):
        load_cost_table(path)
