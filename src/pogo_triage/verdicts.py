"""Keep / invest / transfer verdicts with reasons, duplicate ranking and safeguard warnings.

Records are grouped by species and form, ranked by composite score, and judged against the
thresholds in config/weights.toml. Safeguards never block: they turn a transfer into a keep and
attach a warning.
"""

import logging
import os
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from pogo_triage.costs import CostError, CostTable, PowerUpCost, cost_to_level
from pogo_triage.models import PokemonRecord
from pogo_triage.scoring import (
    DEFAULT_WEIGHTS_PATH,
    MODES,
    WEIGHTS_ENV,
    Scorer,
    Scores,
)
from pogo_triage.sources.gamemaster import Species

logger = logging.getLogger(__name__)

KEEP, INVEST, TRANSFER = "keep", "invest", "transfer"
SAFEGUARDS = ("shiny", "lucky", "hundo", "costume", "shadow", "legendary", "last_copy")
_PROTECTED_TAGS = ("legendary", "mythical")
# Highest level under a league's CP cap for a record (None when the mode has no cap).
CapLevel = Callable[[PokemonRecord, str], float | None]


class VerdictError(ValueError):
    """The verdict section of the weights config is missing or invalid."""


@dataclass(frozen=True)
class VerdictConfig:
    keep_score: float
    specialist_score: float
    max_copies: int
    invest_min_score: float
    invest_max_stardust: int
    target_levels: dict[str, float]
    safeguards: dict[str, bool]


def load_verdict_config(path: Path | None = None) -> VerdictConfig:
    """Load from `path`, else $POGO_WEIGHTS_CONFIG, else the bundled config/weights.toml."""
    if path is None:
        env = os.environ.get(WEIGHTS_ENV)
        path = Path(env) if env else DEFAULT_WEIGHTS_PATH
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        verdict, invest = data["verdict"], data["invest"]
        return VerdictConfig(
            keep_score=float(verdict["keep_score"]),
            specialist_score=float(verdict["specialist_score"]),
            max_copies=int(verdict["max_copies"]),
            invest_min_score=float(invest["min_score"]),
            invest_max_stardust=int(invest["max_stardust"]),
            target_levels={m: float(invest["target_levels"][m]) for m in MODES},
            safeguards={name: bool(data["safeguards"][name]) for name in SAFEGUARDS},
        )
    except (KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise VerdictError("verdict config is missing a value or malformed") from exc


@dataclass(frozen=True)
class Verdict:
    verdict: str
    reason: str
    warnings: list[str] = field(default_factory=list)
    target_level: float | None = None
    cost: PowerUpCost | None = None

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "reason": self.reason,
            "warnings": list(self.warnings),
            "target_level": self.target_level,
            "cost": None if self.cost is None else asdict(self.cost),
        }


def _protections(record: PokemonRecord, species: Species | None, config: VerdictConfig) -> list:
    """Warnings for each enabled safeguard (other than last_copy) that applies to the record."""
    found = {
        "shiny": record.shiny,
        "lucky": record.lucky,
        "hundo": record.is_hundo,
        "costume": record.costume,
        "shadow": record.shadow,
        "legendary": species is not None and any(t in species.tags for t in _PROTECTED_TAGS),
    }
    labels = {"hundo": "100% IV", "legendary": "legendary or mythical"}
    return [
        f"protected: {labels.get(name, name)}"
        for name, applies in found.items()
        if applies and config.safeguards[name]
    ]


def _strongest_mode(scores: Scores) -> str:
    return max(MODES, key=lambda mode: (getattr(scores, mode), -MODES.index(mode)))


def _invest_pick(
    record: PokemonRecord,
    scores: Scores,
    config: VerdictConfig,
    table: CostTable,
    cap_level: CapLevel | None = None,
) -> tuple[float, PowerUpCost, str] | None:
    """Target level, cost and mode when powering this record up is worthwhile and affordable.

    For a capped league the target never passes the highest level whose CP stays under the
    cap for this record's IVs: powering past it would push the Pokémon out of the league.
    """
    mode = _strongest_mode(scores)
    if getattr(scores, mode) < config.invest_min_score or record.level is None:
        return None
    target = config.target_levels[mode]
    if cap_level is not None:
        limit = cap_level(record, mode)
        if limit is not None:
            target = min(target, limit)
    if record.level >= target:
        return None
    try:
        cost = cost_to_level(
            record.level,
            target,
            shadow=record.shadow,
            purified=record.purified,
            lucky=record.lucky,
            table=table,
        )
    except CostError:
        return None
    if cost.stardust > config.invest_max_stardust:
        return None
    return target, cost, mode


def _group_key(record: PokemonRecord, species: Species | None) -> tuple[str, str]:
    name = species.id if species else record.species.casefold()
    return name, record.form.casefold()


def assign_verdicts(
    records: list[PokemonRecord],
    scores: list[Scores],
    species: list[Species | None],
    config: VerdictConfig,
    table: CostTable,
    cap_level: CapLevel | None = None,
) -> list[Verdict]:
    """One verdict per record, in input order."""
    groups: dict[tuple[str, str], list[int]] = {}
    for i, record in enumerate(records):
        groups.setdefault(_group_key(record, species[i]), []).append(i)
    rank: dict[int, int] = {}
    for members in groups.values():
        ordered = sorted(members, key=lambda i: (-scores[i].composite, i))
        rank.update({i: position for position, i in enumerate(ordered, start=1)})
    size = {i: len(members) for members in groups.values() for i in members}
    specialities = _specialities(groups, scores, config)

    return [
        _judge(
            record,
            scores[i],
            species[i],
            rank[i],
            size[i],
            specialities.get(i),
            config,
            table,
            cap_level,
        )
        for i, record in enumerate(records)
    ]


def _specialities(
    groups: dict[tuple[str, str], list[int]], scores: list[Scores], config: VerdictConfig
) -> dict[int, str]:
    """Records that are among their species' `max_copies` best in a mode they excel at."""
    found: dict[int, str] = {}
    for members in groups.values():
        for mode in MODES:
            ordered = sorted(members, key=lambda i: (-getattr(scores[i], mode), i))
            for i in ordered[: config.max_copies]:
                if getattr(scores[i], mode) >= config.specialist_score:
                    found.setdefault(i, mode)
    return found


def _judge(
    record: PokemonRecord,
    scores: Scores,
    species: Species | None,
    rank: int,
    copies: int,
    speciality: str | None,
    config: VerdictConfig,
    table: CostTable,
    cap_level: CapLevel | None = None,
) -> Verdict:
    warnings = _protections(record, species, config)
    if not scores.species_known:
        warnings = [*warnings, "species not recognised, so it could not be scored"]
        return Verdict(KEEP, "unrecognised species; check it by hand", warnings)

    if rank == 1:
        pick = _invest_pick(record, scores, config, table, cap_level)
        if pick:
            target, cost, mode = pick
            reason = (
                f"best {mode} candidate: power up to level {target:g} for {cost.stardust} stardust"
            )
            return Verdict(INVEST, reason, warnings, target, cost)
    if scores.composite >= config.keep_score and rank <= config.max_copies:
        reason = f"composite {scores.composite:g}, copy {rank} of {copies}"
        return Verdict(KEEP, reason, warnings)
    if speciality:
        score = getattr(scores, speciality)
        return Verdict(KEEP, f"{speciality} specialist (score {score:g})", warnings)
    if rank == 1 and copies > 1:
        return Verdict(KEEP, f"best of {copies} copies", warnings)

    # Otherwise a transfer, unless a safeguard intervenes.
    if copies == 1 and config.safeguards["last_copy"]:
        warnings = [*warnings, "protected: last copy of this species"]
        return Verdict(KEEP, "only copy; kept by the last-copy safeguard", warnings)
    if warnings:
        return Verdict(KEEP, "would be a transfer, kept by safeguard", warnings)
    if rank > config.max_copies and scores.composite >= config.keep_score:
        return Verdict(TRANSFER, f"surplus duplicate (copy {rank} of {copies})", warnings)
    return Verdict(
        TRANSFER, f"composite {scores.composite:g} is below the keep threshold", warnings
    )


def triage(
    scorer: Scorer, records: list[PokemonRecord], config: VerdictConfig | None = None
) -> tuple[list[Scores], list[Verdict]]:
    """Score every record and assign verdicts."""
    config = config or load_verdict_config()
    scores = scorer.score_all(records)
    species = [scorer.resolve_species(r) for r in records]
    by_record = {id(r): s for r, s in zip(records, species, strict=True)}

    def cap_level(record: PokemonRecord, mode: str) -> float | None:
        cap = scorer.config.league_caps.get(mode)
        found = by_record.get(id(record))
        if cap is None or found is None:
            return None
        ivs = (record.atk_iv, record.def_iv, record.sta_iv)
        return scorer.ranker.rank(found, ivs, cap).level

    verdicts = assign_verdicts(records, scores, species, config, scorer.table, cap_level)
    logger.info(
        "verdicts: %s",
        ", ".join(f"{v}={sum(x.verdict == v for x in verdicts)}" for v in (KEEP, INVEST, TRANSFER)),
    )
    return scores, verdicts
