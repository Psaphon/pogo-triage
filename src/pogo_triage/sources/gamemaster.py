"""PvPoke gamemaster: base stats, types, mega forms and moves. Fetch, validate, cache."""

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import httpx

from pogo_triage.sources import (
    SchemaError,
    default_cache_dir,
    fetch_text,
    load_sources_config,
    make_client,
    read_cache,
    require_fields,
    write_cache,
)

logger = logging.getLogger(__name__)

CACHE_NAME = "pvpoke_gamemaster.json"
URL_ENV = "POGO_GAMEMASTER_URL"
_MEGA_MARKER = "_mega"

_POKEMON_FIELDS = {
    "dex": int,
    "speciesId": str,
    "speciesName": str,
    "baseStats": dict,
    "types": list,
    "fastMoves": list,
    "chargedMoves": list,
}
_STAT_FIELDS = {"atk": int, "def": int, "hp": int}
_MOVE_FIELDS = {
    "moveId": str,
    "name": str,
    "type": str,
    "power": (int, float),
    "energy": int,
    "energyGain": int,
    "cooldown": int,
}


@dataclass(frozen=True)
class Species:
    id: str
    name: str
    dex: int
    attack: int
    defense: int
    stamina: int
    types: tuple[str, ...]
    fast_moves: tuple[str, ...]
    charged_moves: tuple[str, ...]
    is_mega: bool
    tags: tuple[str, ...] = ()

    @property
    def base_id(self) -> str:
        """The species a mega form belongs to (its own ID for a regular form)."""
        return self.id.split(_MEGA_MARKER, 1)[0] if self.is_mega else self.id


@dataclass(frozen=True)
class Move:
    id: str
    name: str
    type: str
    power: float
    energy: int
    energy_gain: int
    cooldown_ms: int

    @property
    def is_fast(self) -> bool:
        return self.energy_gain > 0


class GameMaster:
    """Parsed gamemaster with species, move and mega-form lookups."""

    def __init__(self, species: dict[str, Species], moves: dict[str, Move]) -> None:
        self.species = species
        self.moves = moves
        self._megas: dict[str, list[Species]] = {}
        for entry in species.values():
            if entry.is_mega:
                self._megas.setdefault(entry.base_id, []).append(entry)

    def find(self, query: str) -> Species | None:
        """Look up a species by ID or display name, ignoring case."""
        key = query.strip().casefold()
        if key in self.species:
            return self.species[key]
        for entry in self.species.values():
            if entry.name.casefold() == key:
                return entry
        return None

    def mega_forms(self, species: Species | str) -> list[Species]:
        """Mega forms of a species, in gamemaster order; `[]` when it has none."""
        key = species if isinstance(species, str) else species.id
        return list(self._megas.get(key.strip().casefold(), []))


def _parse_species(entry: dict, position: int) -> Species:
    where = f"gamemaster pokemon entry {position}"
    require_fields(entry, _POKEMON_FIELDS, where)
    require_fields(entry["baseStats"], _STAT_FIELDS, f"{where} baseStats")
    for field in ("types", "fastMoves", "chargedMoves"):
        if not all(isinstance(item, str) for item in entry[field]):
            raise SchemaError(f"{where}: field '{field}' has the wrong type")
    tags = entry.get("tags", [])
    if not isinstance(tags, list):
        raise SchemaError(f"{where}: field 'tags' has the wrong type")
    stats = entry["baseStats"]
    return Species(
        id=entry["speciesId"],
        name=entry["speciesName"],
        dex=entry["dex"],
        attack=stats["atk"],
        defense=stats["def"],
        stamina=stats["hp"],
        # PvPoke pads single-typed species with the placeholder type "none".
        types=tuple(t for t in entry["types"] if t != "none"),
        fast_moves=tuple(entry["fastMoves"]),
        charged_moves=tuple(entry["chargedMoves"]),
        is_mega="mega" in tags,
        tags=tuple(str(t) for t in tags),
    )


def parse_gamemaster(text: str) -> GameMaster:
    """Validate gamemaster JSON and index it by species ID and move ID."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SchemaError("gamemaster: invalid JSON") from exc
    require_fields(data, {"pokemon": list, "moves": list}, "gamemaster")
    species: dict[str, Species] = {}
    for position, entry in enumerate(data["pokemon"]):
        parsed = _parse_species(entry, position)
        species[parsed.id] = parsed
    moves: dict[str, Move] = {}
    for position, entry in enumerate(data["moves"]):
        require_fields(entry, _MOVE_FIELDS, f"gamemaster move entry {position}")
        moves[entry["moveId"]] = Move(
            id=entry["moveId"],
            name=entry["name"],
            type=entry["type"],
            power=entry["power"],
            energy=entry["energy"],
            energy_gain=entry["energyGain"],
            cooldown_ms=entry["cooldown"],
        )
    logger.info("gamemaster: %d species, %d moves", len(species), len(moves))
    return GameMaster(species, moves)


def fetch_gamemaster(
    client: httpx.Client | None = None,
    cache_dir: Path | None = None,
    offline: bool = False,
    config: dict | None = None,
) -> GameMaster:
    """Return the parsed gamemaster. Online it is validated, then cached; offline only the
    cache is read and no request is made."""
    cache_dir = cache_dir or default_cache_dir()
    if offline:
        return parse_gamemaster(read_cache(cache_dir, CACHE_NAME))
    config = config or load_sources_config()
    url = os.environ.get(URL_ENV) or config["gamemaster"]["url"]
    owns_client = client is None
    if owns_client:
        client = make_client()
    try:
        text = fetch_text(client, url)
    finally:
        if owns_client:
            client.close()
    gamemaster = parse_gamemaster(text)
    write_cache(cache_dir, CACHE_NAME, text)
    return gamemaster
