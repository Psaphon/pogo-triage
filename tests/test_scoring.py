import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from pogo_triage.cli import main
from pogo_triage.models import PokemonRecord
from pogo_triage.scoring import Scorer, ScoringError, load_scoring_config
from pogo_triage.sources.gamemaster import parse_gamemaster

FIXTURES = Path(__file__).parent / "fixtures"
GM = parse_gamemaster((FIXTURES / "gamemaster_sample.json").read_text(encoding="utf-8"))
RANKINGS = {
    league: {e["speciesId"]: e for e in entries}
    for league, entries in json.loads(
        (FIXTURES / "pvpoke_rankings_sample.json").read_text()
    ).items()
}
# The fixture's Great League list has no species that outgrows the cap, so add one.
RANKINGS["great"]["azumarill"] = {"speciesId": "azumarill", "score": 90.0}


def _record(species, quick="", charge="", ivs=(15, 15, 15), **flags):
    return PokemonRecord(species, 1000, *ivs, quick_move=quick, charge_move=charge, **flags)


@pytest.fixture(scope="module")
def scorer():
    return Scorer(GM, RANKINGS)


def test_top_raid_attacker_outscores_weak_species(scorer):
    mewtwo = scorer.score(_record("Mewtwo", "Psycho Cut", "Focus Blast"))
    marill = scorer.score(_record("Marill", "Bubble", "Aqua Tail"))
    assert mewtwo.raid > marill.raid + 20


def test_actual_moves_matter(scorer):
    good = scorer.score(_record("Mewtwo", "Psycho Cut", "Focus Blast"))
    weak = scorer.score(_record("Mewtwo", "Confusion", "Flamethrower"))
    assert good.raid > weak.raid


def test_unresolved_moves_fall_back_with_a_discount(scorer):
    known = scorer.score(_record("Charizard", "Fire Spin", "Blast Burn"))
    unknown = scorer.score(_record("Charizard", "Mystery Move", "Another"))
    assert 0 < unknown.raid < known.raid * 1.01


def test_shadow_outscores_identical_non_shadow_on_raid(scorer):
    plain = scorer.score(_record("Charizard", "Fire Spin", "Blast Burn"))
    shadow = scorer.score(_record("Charizard", "Fire Spin", "Blast Burn", shadow=True))
    assert shadow.raid > plain.raid
    assert shadow.gym < plain.gym  # the defense penalty


def test_regional_form_falls_back_to_base_species(scorer):
    base = scorer.score(_record("Marill", "Bubble", "Aqua Tail"))
    costume = scorer.score(_record("Marill", "Bubble", "Aqua Tail", form="Party Hat"))
    assert costume == base


def test_pvp_is_iv_rank_aware(scorer):
    best = scorer.ranker.best_spread(GM.species["azumarill"], 1500)
    top = scorer.score(_record("Azumarill", ivs=best))
    hundo = scorer.score(_record("Azumarill", ivs=(15, 15, 15)))
    assert best != (15, 15, 15)
    assert top.great == 90.0
    assert top.great > hundo.great
    assert top.great == pytest.approx(90.0)


def test_unranked_species_scores_zero_in_that_league(scorer):
    assert scorer.score(_record("Marill")).great == 0.0
    assert scorer.score(_record("Mewtwo")).master > 0


def test_mega_potential_true_for_strong_mega_false_without_one(scorer):
    strong = scorer.score(_record("Venusaur", "Vine Whip", "Frenzy Plant"))
    assert strong.mega_potential
    assert strong.mega_score > scorer.score(_record("Venusaur", "Vine Whip", "Frenzy Plant")).raid
    none = scorer.score(_record("Azumarill", "Bubble", "Hydro Pump"))
    assert not none.mega_potential
    assert none.mega_score is None


def test_mega_is_scored_from_the_mega_stats(scorer):
    venusaur = GM.species["venusaur"]
    record = _record("Venusaur", "Vine Whip", "Frenzy Plant")
    assert scorer.mega_score(venusaur, record) == scorer.raid_score(
        GM.species["venusaur_mega"], record
    )


def test_unknown_species_scores_zero(scorer):
    result = scorer.score(_record("Testmon"))
    assert not result.species_known
    assert (result.raid, result.composite, result.mega_potential) == (0.0, 0.0, False)


def test_default_weights_put_raid_highest():
    weights = load_scoring_config().weights
    assert max(weights, key=weights.get) == "raid"


def _config_with(tmp_path, **weights):
    text = (Path(__file__).parents[1] / "config" / "weights.toml").read_text()
    lines = []
    in_composite = False
    for line in text.splitlines():
        if line.startswith("["):
            in_composite = line == "[composite]"
        key = line.split("=")[0].strip()
        if in_composite and key in weights:
            line = f"{key} = {weights[key]}"
        lines.append(line)
    path = tmp_path / "weights.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_swapping_weights_changes_the_composite_ranking(tmp_path):
    raider = _record("Charizard", "Fire Spin", "Blast Burn")  # strong raid, ranked in master
    pvper = _record(
        "Azumarill", ivs=Scorer(GM, RANKINGS).ranker.best_spread(GM.species["azumarill"], 1500)
    )  # no moves; only a Great League rank-1 spread
    default = Scorer(GM, RANKINGS)
    assert default.score(raider).composite > default.score(pvper).composite
    flipped = Scorer(
        GM,
        RANKINGS,
        load_scoring_config(
            _config_with(tmp_path, raid=0.0, gym=0.0, great=1.0, ultra=0.0, master=0.0)
        ),
    )
    assert flipped.score(pvper).composite > flipped.score(raider).composite
    assert flipped.score(pvper).composite == flipped.score(pvper).great


def test_bad_weights_config_is_rejected(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[composite]\nraid = 1\n", encoding="utf-8")
    with pytest.raises(ScoringError):
        load_scoring_config(bad)
    zero = _config_with(tmp_path, raid=0, gym=0, great=0, ultra=0, master=0)
    with pytest.raises(ScoringError, match="positive sum"):
        load_scoring_config(zero)


def test_env_override_selects_weights(tmp_path, monkeypatch):
    path = _config_with(tmp_path, raid=0.0)
    monkeypatch.setenv("POGO_WEIGHTS_CONFIG", str(path))
    assert load_scoring_config().weights["raid"] == 0.0


# -- CLI ----------------------------------------------------------------------------------------


@pytest.fixture
def cache(tmp_path):
    directory = tmp_path / "cache"
    directory.mkdir()
    shutil.copy(FIXTURES / "gamemaster_sample.json", directory / "pvpoke_gamemaster.json")
    rankings = json.loads((FIXTURES / "pvpoke_rankings_sample.json").read_text())
    for league, entries in rankings.items():
        (directory / f"pvpoke_{league}.json").write_text(json.dumps(entries))
    return directory


def _run_score(cache, out, *extra, source="pokegenie_sample.csv"):
    return CliRunner().invoke(
        main,
        ["score", "--input", str(FIXTURES / source), "--offline", "--cache-dir", str(cache)]
        + ["--json", str(out), *extra],
    )


def test_cli_writes_every_score_for_every_record(cache, tmp_path):
    out = tmp_path / "out.json"
    result = _run_score(cache, out)
    assert result.exit_code == 0, result.output
    data = json.loads(out.read_text())
    assert data["count"] == len(data["records"]) == 10
    for row in data["records"]:
        for key in ("raid", "gym", "great", "ultra", "master", "composite", "mega_potential"):
            assert key in row
    assert "10 records scored" in result.output


def test_cli_output_is_byte_identical_across_runs(cache, tmp_path):
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    assert _run_score(cache, first).exit_code == 0
    assert _run_score(cache, second).exit_code == 0
    assert first.read_bytes() == second.read_bytes()


def test_cli_scores_real_species_and_uses_weights_option(cache, tmp_path):
    csv = tmp_path / "mons.csv"
    csv.write_text(
        "Name,Form,CP,Level Min,Atk IV,Def IV,Sta IV,Quick Move,Charge Move,Shadow\n"
        "Mewtwo,,4000,40,15,15,15,Psycho Cut,Focus Blast,0\n"
        "Marill,,500,20,5,5,5,Bubble,Aqua Tail,0\n",
        encoding="utf-8",
    )
    out = tmp_path / "out.json"
    result = CliRunner().invoke(
        main,
        ["score", "--input", str(csv), "--offline", "--cache-dir", str(cache), "--json", str(out)],
    )
    assert result.exit_code == 0, result.output
    mewtwo, marill = json.loads(out.read_text())["records"]
    assert mewtwo["raid"] > marill["raid"]
    assert mewtwo["species_known"] and marill["species_known"]


def test_cli_offline_with_empty_cache_fails_cleanly(tmp_path):
    result = _run_score(tmp_path / "empty", tmp_path / "out.json")
    assert result.exit_code != 0
    assert "cache is empty" in result.output


def test_default_logging_never_contains_species_or_ivs(cache, tmp_path, caplog):
    with caplog.at_level("DEBUG"):
        assert _run_score(cache, tmp_path / "out.json").exit_code == 0
    text = caplog.text.lower()
    for name in ("testmon", "shinymon", "sparkle"):
        assert name not in text
