import json
import logging
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from pogo_triage.cli import main
from pogo_triage.sources import CacheMissError, SchemaError, SourceError, load_sources_config
from pogo_triage.sources.gamemaster import fetch_gamemaster, parse_gamemaster

FIXTURE_TEXT = (Path(__file__).parent / "fixtures" / "gamemaster_sample.json").read_text(
    encoding="utf-8"
)
URL = load_sources_config()["gamemaster"]["url"]


def _serve(text=FIXTURE_TEXT):
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == URL
        return httpx.Response(200, text=text)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _failing_client():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network used")

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(scope="module")
def gm():
    return parse_gamemaster(FIXTURE_TEXT)


def test_base_stats_and_types(gm):
    mewtwo = gm.find("mewtwo")
    assert (mewtwo.attack, mewtwo.defense, mewtwo.stamina) == (300, 182, 214)
    assert mewtwo.types == ("psychic",)  # the "none" placeholder is dropped
    assert gm.find("Azumarill").types == ("water", "fairy")


def test_find_by_name_or_id_ignores_case(gm):
    assert gm.find("CHARIZARD") is gm.find("charizard")
    assert gm.find("Charizard (Mega X)").id == "charizard_mega_x"
    assert gm.find("missingno") is None


def test_moves_are_parsed_and_classified(gm):
    assert gm.moves["COUNTER"].is_fast
    assert not gm.moves["ICE_BEAM"].is_fast
    assert gm.moves["ICE_BEAM"].energy == 55
    assert "COUNTER" in gm.find("mewtwo").fast_moves


def test_mega_forms_returns_both_forms(gm):
    ids = [m.id for m in gm.mega_forms(gm.find("charizard"))]
    assert ids == ["charizard_mega_x", "charizard_mega_y"]
    assert all(m.is_mega and m.base_id == "charizard" for m in gm.mega_forms("charizard"))
    assert len(gm.mega_forms("mewtwo")) == 2


def test_mega_forms_single_and_none(gm):
    assert [m.id for m in gm.mega_forms("venusaur")] == ["venusaur_mega"]
    assert gm.mega_forms("azumarill") == []
    assert gm.mega_forms(gm.find("charizard_mega_x")) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("pokemon"),
        lambda d: d["pokemon"][0].pop("baseStats"),
        lambda d: d["pokemon"][0]["baseStats"].update(atk="high"),
        lambda d: d["moves"][0].pop("energyGain"),
        lambda d: d["pokemon"].append("not an object"),
    ],
)
def test_schema_violations_raise(mutate):
    data = json.loads(FIXTURE_TEXT)
    mutate(data)
    with pytest.raises(SchemaError):
        parse_gamemaster(json.dumps(data))


def test_invalid_json_raises():
    with pytest.raises(SchemaError):
        parse_gamemaster("{not json")


def test_fetch_caches_then_offline_reads_cache(tmp_path):
    fetch_gamemaster(client=_serve(), cache_dir=tmp_path)
    offline = fetch_gamemaster(client=_failing_client(), cache_dir=tmp_path, offline=True)
    assert offline.find("mewtwo") is not None


def test_offline_with_empty_cache_raises(tmp_path):
    with pytest.raises(CacheMissError):
        fetch_gamemaster(cache_dir=tmp_path, offline=True)


def test_invalid_upstream_is_not_cached(tmp_path):
    with pytest.raises(SchemaError):
        fetch_gamemaster(client=_serve("[]"), cache_dir=tmp_path)
    assert not list(tmp_path.iterdir())


def test_http_error_raises_source_error(tmp_path):
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(SourceError, match="503"):
        fetch_gamemaster(client=client, cache_dir=tmp_path)


def test_url_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("POGO_GAMEMASTER_URL", "https://example.test/gm.json")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text=FIXTURE_TEXT)

    fetch_gamemaster(
        client=httpx.Client(transport=httpx.MockTransport(handler)), cache_dir=tmp_path
    )
    assert seen == ["https://example.test/gm.json"]


def test_logging_emits_counts_only(tmp_path, caplog):
    with caplog.at_level(logging.DEBUG):
        fetch_gamemaster(client=_serve(), cache_dir=tmp_path)
    assert "species" in caplog.text
    assert "Mewtwo" not in caplog.text and "mewtwo" not in caplog.text


def _seed_cache(tmp_path):
    fetch_gamemaster(client=_serve(), cache_dir=tmp_path)


def test_stats_cli_prints_stats_and_megas(tmp_path):
    _seed_cache(tmp_path)
    result = CliRunner().invoke(
        main, ["stats", "charizard", "--offline", "--cache-dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert "atk 223 def 173 hp 186" in result.output
    assert "Charizard (Mega X)" in result.output and "Charizard (Mega Y)" in result.output


def test_stats_cli_without_megas(tmp_path):
    _seed_cache(tmp_path)
    result = CliRunner().invoke(
        main, ["stats", "azumarill", "--offline", "--cache-dir", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert "mega" not in result.output


def test_stats_cli_unknown_species_fails(tmp_path):
    _seed_cache(tmp_path)
    result = CliRunner().invoke(
        main, ["stats", "missingno", "--offline", "--cache-dir", str(tmp_path)]
    )
    assert result.exit_code != 0
    assert "unknown species" in result.output


def test_stats_cli_offline_empty_cache_fails(tmp_path):
    result = CliRunner().invoke(
        main, ["stats", "mewtwo", "--offline", "--cache-dir", str(tmp_path)]
    )
    assert result.exit_code != 0
