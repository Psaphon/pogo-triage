"""Per-Pokémon scores: raid, gym defense, three PvP leagues, composite and mega potential.

The raid and gym scores are transparent heuristics (see config/weights.toml), not rankings: there
is no public raid-rankings API. PvP scores start from PvPoke's species ranking score and are scaled
by how close the record's IVs are to the league's rank-1 spread.
"""

import logging
import os
import tomllib
from dataclasses import dataclass
from math import ceil, floor
from pathlib import Path

from pogo_triage.costs import CostTable, load_cost_table
from pogo_triage.models import PokemonRecord
from pogo_triage.pvp_iv import IvRanker
from pogo_triage.sources.gamemaster import GameMaster, Move, Species
from pogo_triage.sources.pvpoke import LEAGUES, Rankings

logger = logging.getLogger(__name__)

WEIGHTS_ENV = "POGO_WEIGHTS_CONFIG"
DEFAULT_WEIGHTS_PATH = Path(__file__).resolve().parents[2] / "config" / "weights.toml"
MODES = ("raid", "gym", *LEAGUES)
_SCORE_DECIMALS = 2


class ScoringError(ValueError):
    """The weights config is missing or invalid."""


@dataclass(frozen=True)
class ScoringConfig:
    weights: dict[str, float]
    mega_threshold: float
    shadow_attack: float
    shadow_defense: float
    league_caps: dict[str, int | None]
    pvp_max_level: float
    iv_sensitivity: float
    raid: dict
    gym: dict


def load_scoring_config(path: Path | None = None) -> ScoringConfig:
    """Load from `path`, else $POGO_WEIGHTS_CONFIG, else the bundled config/weights.toml."""
    if path is None:
        env = os.environ.get(WEIGHTS_ENV)
        path = Path(env) if env else DEFAULT_WEIGHTS_PATH
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        weights = {mode: float(data["composite"][mode]) for mode in MODES}
        pvp = data["pvp"]
        config = ScoringConfig(
            weights=weights,
            mega_threshold=float(data["mega"]["threshold"]),
            shadow_attack=float(data["shadow"]["attack_multiplier"]),
            shadow_defense=float(data["shadow"]["defense_multiplier"]),
            league_caps={lg: int(pvp[f"cap_{lg}"]) or None for lg in LEAGUES},
            pvp_max_level=float(pvp["max_level"]),
            iv_sensitivity=float(pvp["iv_sensitivity"]),
            raid=data["raid"],
            gym=data["gym"],
        )
    except (KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise ScoringError("weights config is missing a value or malformed") from exc
    if any(w < 0 for w in weights.values()) or sum(weights.values()) <= 0:
        raise ScoringError("composite weights must be non-negative with a positive sum")
    return config


@dataclass(frozen=True)
class Scores:
    raid: float
    gym: float
    great: float
    ultra: float
    master: float
    composite: float
    mega_potential: bool
    mega_score: float | None  # best mega form's raid score; None when the species has no mega
    species_known: bool

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


class Scorer:
    """Scores records against a gamemaster, PvPoke rankings and a scoring config."""

    def __init__(
        self,
        gamemaster: GameMaster,
        rankings: Rankings,
        config: ScoringConfig | None = None,
        table: CostTable | None = None,
    ) -> None:
        self.gm = gamemaster
        self.rankings = rankings
        self.config = config or load_scoring_config()
        self.table = table or load_cost_table()
        self.ranker = IvRanker(self.table, self.config.pvp_max_level)
        self._moves_by_name = {m.name.casefold(): m for m in gamemaster.moves.values()}

    # -- lookups -----------------------------------------------------------------------------

    def resolve_species(self, record: PokemonRecord) -> Species | None:
        """Match the record's species (and regional form) to the gamemaster; costume names and
        other unmatched forms fall back to the base species."""
        if record.form:
            found = self.gm.find(f"{record.species} ({record.form})")
            if found:
                return found
        return self.gm.find(record.species)

    def _move(self, name: str) -> Move | None:
        if not name:
            return None
        return self.gm.moves.get(name.upper().replace(" ", "_")) or self._moves_by_name.get(
            name.strip().casefold()
        )

    # -- raid and gym ------------------------------------------------------------------------

    def _stats(self, species: Species, record: PokemonRecord) -> tuple[float, float, int]:
        """Attack, defense and HP stats at the reference level, with shadow multipliers."""
        mult = self.table.cp_multipliers[float(self.config.raid["reference_level"])]
        atk = (species.attack + record.atk_iv) * mult
        defense = (species.defense + record.def_iv) * mult
        hp = max(10, floor((species.stamina + record.sta_iv) * mult))
        if record.shadow:
            atk *= self.config.shadow_attack
            defense *= self.config.shadow_defense
        return atk, defense, hp

    def _cycle_dpt(
        self, species: Species, fast: Move, charged: Move, type_weights: dict[str, float]
    ) -> float:
        """Damage per turn over a fast-move/charged-move cycle, with STAB and type weights."""
        turn_ms = float(self.config.raid["turn_ms"])
        stab = float(self.config.raid["stab_multiplier"])

        def power(move: Move) -> float:
            bonus = stab if move.type in species.types else 1.0
            return move.power * bonus * float(type_weights.get(move.type, 1.0))

        if fast.energy_gain <= 0 or charged.energy <= 0:
            return 0.0
        fast_count = ceil(charged.energy / fast.energy_gain)
        turns = fast_count * (fast.cooldown_ms / turn_ms) + charged.cooldown_ms / turn_ms
        return (fast_count * power(fast) + power(charged)) / turns

    def _moveset_dpt(
        self, species: Species, record: PokemonRecord, type_weights: dict[str, float]
    ) -> float:
        """DPT of the record's actual moves; if they are not in the gamemaster, the species' best
        learnable moveset discounted by `unresolved_moves_factor`."""
        fast = self._move(record.quick_move)
        charges = [m for m in map(self._move, (record.charge_move, record.charge_move_2)) if m]
        if fast and fast.is_fast and charges:
            return max(self._cycle_dpt(species, fast, c, type_weights) for c in charges)
        fasts = [m for m in map(self._move, species.fast_moves) if m and m.is_fast]
        learnable = [m for m in map(self._move, species.charged_moves) if m]
        best = max(
            (self._cycle_dpt(species, f, c, type_weights) for f in fasts for c in learnable),
            default=0.0,
        )
        return best * float(self.config.raid["unresolved_moves_factor"])

    @staticmethod
    def _scale(raw: float, reference: float) -> float:
        return min(100.0, 100.0 * raw / reference)

    def raid_score(self, species: Species, record: PokemonRecord) -> float:
        atk, defense, hp = self._stats(species, record)
        weights = self.config.raid["type_weights"]
        dpt = self._moveset_dpt(species, record, weights)
        raw = atk * dpt * (defense * hp) ** float(self.config.raid["bulk_exponent"])
        return self._scale(raw, float(self.config.raid["reference_raw"]))

    def gym_score(self, species: Species, record: PokemonRecord) -> float:
        atk, defense, hp = self._stats(species, record)
        dpt = self._moveset_dpt(species, record, {})
        weights = self.config.gym["type_weights"]
        type_bonus = 1.0
        for kind in species.types:
            type_bonus *= float(weights.get(kind, 1.0))
        raw = defense * hp * type_bonus * (atk * dpt) ** float(self.config.gym["attack_exponent"])
        return self._scale(raw, float(self.config.gym["reference_raw"]))

    # -- PvP ---------------------------------------------------------------------------------

    def league_score(self, league: str, species: Species, record: PokemonRecord) -> float:
        """PvPoke's species score, scaled down by how far the IVs are from the rank-1 spread."""
        ranked = self.rankings.get(league, {})
        entry = (record.shadow and ranked.get(f"{species.id}_shadow")) or ranked.get(species.id)
        if not entry:
            return 0.0
        ivs = (record.atk_iv, record.def_iv, record.sta_iv)
        quality = self.ranker.rank(species, ivs, self.config.league_caps[league]).quality
        factor = max(0.0, 1.0 - self.config.iv_sensitivity * (1.0 - quality))
        return min(100.0, float(entry["score"])) * factor

    # -- mega and composite ------------------------------------------------------------------

    def mega_score(self, species: Species, record: PokemonRecord) -> float | None:
        """Best raid score among the species' mega forms, from the mega's own stats and typing."""
        megas = self.gm.mega_forms(species)
        if not megas:
            return None
        return max(self.raid_score(mega, record) for mega in megas)

    def composite(self, modes: dict[str, float]) -> float:
        weights = self.config.weights
        return sum(weights[m] * modes[m] for m in MODES) / sum(weights.values())

    def score(self, record: PokemonRecord) -> Scores:
        species = self.resolve_species(record)
        if species is None:
            return Scores(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, False, None, False)
        modes = {
            "raid": self.raid_score(species, record),
            "gym": self.gym_score(species, record),
            **{lg: self.league_score(lg, species, record) for lg in LEAGUES},
        }
        mega = self.mega_score(species, record)
        rounded = {mode: round(value, _SCORE_DECIMALS) for mode, value in modes.items()}
        return Scores(
            **rounded,
            composite=round(self.composite(modes), _SCORE_DECIMALS),
            mega_potential=mega is not None and mega >= self.config.mega_threshold,
            mega_score=None if mega is None else round(mega, _SCORE_DECIMALS),
            species_known=True,
        )

    def score_all(self, records: list[PokemonRecord]) -> list[Scores]:
        results = [self.score(r) for r in records]
        logger.info(
            "scored %d records (%d with unknown species)",
            len(results),
            sum(not s.species_known for s in results),
        )
        return results
