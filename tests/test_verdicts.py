import dataclasses
import json
import logging
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from pogo_triage.cli import main
from pogo_triage.costs import cost_to_level, cp, load_cost_table
from pogo_triage.models import PokemonRecord
from pogo_triage.pokegenie import load_column_config, parse_file
from pogo_triage.scoring import DEFAULT_WEIGHTS_PATH, Scorer
from pogo_triage.sources.gamemaster import GameMaster, parse_gamemaster
from pogo_triage.verdicts import VerdictError, load_verdict_config, triage

FIXTURES = Path(__file__).parent / "fixtures"
TRIAGE_CSV = FIXTURES / "pokegenie_triage.csv"
GM = parse_gamemaster((FIXTURES / "gamemaster_sample.json").read_text(encoding="utf-8"))
RANKINGS = {
    league: {e["speciesId"]: e for e in entries}
    for league, entries in json.loads(
        (FIXTURES / "pvpoke_rankings_sample.json").read_text()
    ).items()
}


@pytest.fixture(scope="module")
def scorer():
    return Scorer(GM, RANKINGS)


@pytest.fixture
def records():
    return parse_file(TRIAGE_CSV, load_column_config())


@pytest.fixture
def cache(tmp_path):
    directory = tmp_path / "cache"
    directory.mkdir()
    shutil.copy(FIXTURES / "gamemaster_sample.json", directory / "pvpoke_gamemaster.json")
    rankings = json.loads((FIXTURES / "pvpoke_rankings_sample.json").read_text())
    for league, entries in rankings.items():
        (directory / f"pvpoke_{league}.json").write_text(json.dumps(entries))
    return directory


def _run(cache, out, *extra, source=TRIAGE_CSV):
    args = ["triage", "--input", str(source), "--offline", "--cache-dir", str(cache)]
    return CliRunner().invoke(main, [*args, "--json", str(out), *extra])


def _verdict(scorer, records, **overrides):
    config = dataclasses.replace(load_verdict_config(), **overrides)
    return triage(scorer, records, config)[1]


def _without(name):
    safeguards = dict(load_verdict_config().safeguards)
    safeguards[name] = False
    return safeguards


@pytest.mark.parametrize("source", ["pokegenie_triage.csv", "pokegenie_sample.csv"])
def test_cli_gives_every_record_a_verdict_and_reason(cache, tmp_path, source):
    out = tmp_path / "out.json"
    result = _run(cache, out, source=FIXTURES / source)
    assert result.exit_code == 0, result.output
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["count"] == len(payload["records"]) > 0
    for row in payload["records"]:
        assert row["verdict"] in {"keep", "invest", "transfer"}
        assert row["reason"]
        assert isinstance(row["warnings"], list)


def test_cli_output_is_byte_identical_across_runs(cache, tmp_path):
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    assert _run(cache, first).exit_code == 0
    assert _run(cache, second).exit_code == 0
    assert first.read_bytes() == second.read_bytes()


def test_best_of_three_copies_is_kept_and_the_worst_transferred(scorer, records):
    marills = [r for r in records if r.species == "Marill" and not r.form][:3]
    verdicts = _verdict(scorer, marills)
    assert verdicts[0].verdict in {"keep", "invest"}
    assert verdicts[2].verdict == "transfer"
    assert not verdicts[2].warnings


def test_surplus_duplicates_of_a_good_species_are_transferred(scorer):
    copy = PokemonRecord(
        "Mewtwo", 2000, 10, 10, 10, quick_move="Psycho Cut", charge_move="Focus Blast"
    )
    config = {"safeguards": _without("legendary"), "specialist_score": 101.0, "keep_score": 1.0}
    verdicts = _verdict(scorer, [copy] * 4, **config)
    assert [v.verdict for v in verdicts] == ["keep", "keep", "transfer", "transfer"]
    assert "surplus duplicate" in verdicts[2].reason


def test_mode_specialist_is_kept(scorer):
    azumarill = PokemonRecord("Marill", 100, 0, 0, 0)
    mewtwo = PokemonRecord(
        "Mewtwo", 2000, 10, 10, 10, quick_move="Psycho Cut", charge_move="Focus Blast"
    )
    verdicts = _verdict(
        scorer,
        [azumarill, mewtwo],
        keep_score=101.0,
        specialist_score=60.0,
        safeguards=_without("legendary"),
    )
    assert "specialist" in verdicts[1].reason
    assert "specialist" not in verdicts[0].reason


@pytest.mark.parametrize("safeguard_on", [True, False])
def test_last_copy_safeguard(scorer, safeguard_on):
    only = PokemonRecord("Bulbasaur", 100, 1, 1, 1)
    safeguards = load_verdict_config().safeguards if safeguard_on else _without("last_copy")
    (verdict,) = _verdict(scorer, [only], safeguards=safeguards)
    if safeguard_on:
        assert verdict.verdict == "keep"
        assert verdict.warnings == ["protected: last copy of this species"]
    else:
        assert verdict.verdict == "transfer"


@pytest.mark.parametrize(
    ("safeguard", "matches"),
    [
        ("shiny", lambda r: r.shiny),
        ("lucky", lambda r: r.lucky),
        ("shadow", lambda r: r.shadow),
        ("hundo", lambda r: r.species == "Marill" and r.is_hundo),
        ("costume", lambda r: r.costume),
        ("legendary", lambda r: r.species == "Mewtwo"),
    ],
)
def test_safeguards_protect_until_turned_off(cache, tmp_path, records, safeguard, matches):
    # Edit a copy of the real config, so the toggle is exercised the way an operator uses it.
    text = DEFAULT_WEIGHTS_PATH.read_text(encoding="utf-8")
    assert f"\n{safeguard} = true" in text
    weights = tmp_path / "weights.toml"
    weights.write_text(text.replace(f"\n{safeguard} = true", f"\n{safeguard} = false"))
    on, off = tmp_path / "on.json", tmp_path / "off.json"
    assert _run(cache, on).exit_code == 0
    assert _run(cache, off, "--weights", str(weights)).exit_code == 0

    indexes = [i for i, r in enumerate(records) if matches(r)]
    protected = json.loads(on.read_text())["records"]
    unprotected = json.loads(off.read_text())["records"]
    assert indexes
    for i in indexes:
        assert protected[i]["verdict"] != "transfer"
        assert protected[i]["warnings"]
    assert any(unprotected[i]["verdict"] == "transfer" for i in indexes)


def test_mythical_species_are_protected():
    mythical = dataclasses.replace(GM.species["bulbasaur"], tags=("mythical",))
    gm = GameMaster({**GM.species, "bulbasaur": mythical}, GM.moves)
    copy = PokemonRecord("Bulbasaur", 100, 1, 1, 1)
    verdicts = _verdict(Scorer(gm, RANKINGS), [copy, copy])
    assert verdicts[1].verdict == "keep"
    assert "protected: legendary or mythical" in verdicts[1].warnings


def test_unrecognised_species_is_never_transferred(scorer):
    verdicts = _verdict(scorer, [PokemonRecord("Testmon", 10, 0, 0, 0)] * 3)
    assert {v.verdict for v in verdicts} == {"keep"}
    assert all(v.warnings for v in verdicts)


def test_invest_records_carry_target_level_and_cost(scorer, records):
    _, verdicts = triage(scorer, records)
    invests = [(r, v) for r, v in zip(records, verdicts, strict=True) if v.verdict == "invest"]
    assert invests
    table = load_cost_table()
    for record, verdict in invests:
        assert verdict.target_level > record.level
        assert verdict.cost == cost_to_level(
            record.level,
            verdict.target_level,
            shadow=record.shadow,
            purified=record.purified,
            lucky=record.lucky,
            table=table,
        )


def test_unaffordable_power_up_is_not_an_invest(scorer, records):
    assert "invest" not in {v.verdict for v in _verdict(scorer, records, invest_max_stardust=0)}


def test_missing_verdict_config_fails_cleanly(tmp_path):
    path = tmp_path / "weights.toml"
    path.write_text("[composite]\n")
    with pytest.raises(VerdictError):
        load_verdict_config(path)


def test_triage_logging_never_contains_species(cache, tmp_path, caplog):
    with caplog.at_level(logging.DEBUG):
        result = _run(cache, tmp_path / "out.json")
    assert result.exit_code == 0
    for name in ("Mewtwo", "Marill", "Bulbasaur", "mewtwo"):
        assert name not in caplog.text
        assert name not in result.output


def test_league_invest_never_passes_the_cp_cap():
    # A fixed target (level 50 here) would push the Pokémon past 1500 CP and out of the
    # league. Check the pick against the CP formula, not against the verdict code.
    great = {"azumarill": {"speciesId": "azumarill", "score": 95.0}}
    league_scorer = Scorer(GM, {**RANKINGS, "great": great})
    record = PokemonRecord(species="Azumarill", cp=900, atk_iv=0, def_iv=15, sta_iv=15, level=20.0)
    targets = {"raid": 40.0, "gym": 30.0, "great": 50.0, "ultra": 50.0, "master": 50.0}
    config = dataclasses.replace(
        load_verdict_config(),
        target_levels=targets,
        invest_min_score=0.0,
        invest_max_stardust=10**9,
    )
    _, (verdict,) = triage(league_scorer, [record], config)
    assert verdict.verdict == "invest" and verdict.reason.startswith("best great ")
    species = league_scorer.resolve_species(record)
    ivs = (record.atk_iv, record.def_iv, record.sta_iv)
    assert cp(species, verdict.target_level, ivs) <= 1500
    assert cp(species, verdict.target_level + 0.5, ivs) > 1500
