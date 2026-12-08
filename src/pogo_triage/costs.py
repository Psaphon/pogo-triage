"""CP multipliers, CP/IV math and power-up cost-to-level, all driven by config."""

import os
import tomllib
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from math import floor, sqrt
from pathlib import Path
from typing import Protocol

COSTS_ENV = "POGO_POWERUP_COSTS_CONFIG"
DEFAULT_COSTS_PATH = Path(__file__).resolve().parents[2] / "config" / "powerup_costs.toml"
MIN_LEVEL = 1.0
MAX_IV = 15
_RESOURCES = ("stardust", "candy", "xl_candy")


class CostError(ValueError):
    """Invalid level, IVs or cost config."""


class HasBaseStats(Protocol):
    attack: int
    defense: int
    stamina: int


@dataclass(frozen=True)
class PowerUpCost:
    stardust: int
    candy: int
    xl_candy: int


@dataclass(frozen=True)
class CostTable:
    cp_multipliers: dict[float, float]
    steps: dict[float, PowerUpCost]  # cost to power up from this level to the next half level
    multipliers: dict[str, dict[str, Decimal]]

    @property
    def max_level(self) -> float:
        return max(self.cp_multipliers)


def load_cost_table(path: Path | None = None) -> CostTable:
    """Load the table from `path`, else $POGO_POWERUP_COSTS_CONFIG, else the bundled config."""
    if path is None:
        env = os.environ.get(COSTS_ENV)
        path = Path(env) if env else DEFAULT_COSTS_PATH
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    try:
        cpms: dict[float, float] = {}
        steps: dict[float, PowerUpCost] = {}
        for row in data["levels"]:
            level = float(row["level"])
            cpms[level] = float(row["cp_multiplier"])
            steps[level] = PowerUpCost(*(int(row[name]) for name in _RESOURCES))
        multipliers = {
            kind: {name: Decimal(str(values[name])) for name in _RESOURCES}
            for kind, values in data["multipliers"].items()
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise CostError("power-up cost config is malformed") from exc
    return CostTable(cpms, steps, multipliers)


@lru_cache(maxsize=1)
def _default_table() -> CostTable:
    return load_cost_table()


def _check_level(level: float, table: CostTable) -> float:
    level = float(level)
    if level not in table.cp_multipliers:
        raise CostError(f"level {level:g} is not a valid half-level between 1 and 50")
    return level


def cp_multiplier(level: float, table: CostTable | None = None) -> float:
    table = table or _default_table()
    return table.cp_multipliers[_check_level(level, table)]


def cp(
    species: HasBaseStats,
    level: float,
    ivs: tuple[int, int, int],
    table: CostTable | None = None,
) -> int:
    """CP at `level` for IVs (attack, defense, stamina), floored, with a minimum of 10."""
    if len(ivs) != 3 or any(not 0 <= iv <= MAX_IV for iv in ivs):
        raise CostError("IVs must be three values from 0 to 15")
    iv_atk, iv_def, iv_sta = ivs
    multiplier = cp_multiplier(level, table)
    raw = (
        (species.attack + iv_atk)
        * sqrt(species.defense + iv_def)
        * sqrt(species.stamina + iv_sta)
        * multiplier**2
        / 10
    )
    return max(10, floor(raw))


def _scale(amount: int, factor: Decimal) -> int:
    return int((Decimal(amount) * factor).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def cost_to_level(
    current: float,
    target: float,
    *,
    shadow: bool = False,
    purified: bool = False,
    lucky: bool = False,
    table: CostTable | None = None,
) -> PowerUpCost:
    """Total Stardust, Candy and XL Candy to power up from `current` to `target`.

    Multipliers apply to each power-up step and are rounded half up, as the game does per step.
    """
    if shadow and purified:
        raise CostError("a Pokemon cannot be both shadow and purified")
    table = table or _default_table()
    current, target = _check_level(current, table), _check_level(target, table)
    if target < current:
        raise CostError("target level is below the current level")
    factors = [
        table.multipliers[kind]
        for kind, active in (("shadow", shadow), ("purified", purified), ("lucky", lucky))
        if active
    ]
    totals = dict.fromkeys(_RESOURCES, 0)
    level = current
    while level < target:
        step = table.steps[level]
        for name in _RESOURCES:
            amount = getattr(step, name)
            for factor in factors:
                amount = _scale(amount, factor[name])
            totals[name] += amount
        level += 0.5
    return PowerUpCost(**totals)
