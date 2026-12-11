"""Render triage results as one self-contained, mobile-first HTML report."""

import logging
import os
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from jinja2 import Environment, PackageLoader, StrictUndefined

from pogo_triage.models import PokemonRecord
from pogo_triage.scoring import DEFAULT_WEIGHTS_PATH, WEIGHTS_ENV, Scores
from pogo_triage.verdicts import INVEST, KEEP, TRANSFER, Verdict

logger = logging.getLogger(__name__)

TEMPLATE_NAME = "report.html.j2"
REPORT_NAME = "index.html"
# Order of the new-catches list: what to act on first.
_TRIAGE_ORDER = {TRANSFER: 0, INVEST: 1, KEEP: 2}


class ReportError(ValueError):
    """The report section of the weights config is missing or invalid."""


@dataclass(frozen=True)
class Entry:
    """Everything the template needs for one record. `index` is its position in the export."""

    index: int
    record: PokemonRecord
    scores: Scores
    verdict: Verdict


def load_since_days(path: Path | None = None) -> int:
    """Load from `path`, else $POGO_WEIGHTS_CONFIG, else the bundled config/weights.toml."""
    if path is None:
        env = os.environ.get(WEIGHTS_ENV)
        path = Path(env) if env else DEFAULT_WEIGHTS_PATH
    try:
        with path.open("rb") as fh:
            days = int(tomllib.load(fh)["report"]["since_days"])
    except (KeyError, TypeError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise ReportError("report config is missing a value or malformed") from exc
    if days < 0:
        raise ReportError("report since_days must not be negative")
    return days


def new_catches(entries: list[Entry], today: date, since_days: int) -> list[Entry]:
    """Records caught from `since_days` before `today` up to `today`, transfers first.

    Records without a catch date are never new.
    """
    recent = [
        e
        for e in entries
        if e.record.catch_date is not None and 0 <= (today - e.record.catch_date).days <= since_days
    ]
    return sorted(
        recent, key=lambda e: (_TRIAGE_ORDER[e.verdict.verdict], e.scores.composite, e.index)
    )


def render(
    records: list[PokemonRecord],
    scores: list[Scores],
    verdicts: list[Verdict],
    today: date,
    since_days: int,
) -> str:
    """The report as an HTML string. The same inputs always give the same bytes."""
    entries = [
        Entry(i, r, s, v) for i, (r, s, v) in enumerate(zip(records, scores, verdicts, strict=True))
    ]
    environment = Environment(
        loader=PackageLoader("pogo_triage"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    return environment.get_template(TEMPLATE_NAME).render(
        today=today.isoformat(),
        since_days=since_days,
        new=new_catches(entries, today, since_days),
        collection=sorted(
            entries,
            key=lambda e: (
                e.record.species.casefold(),
                e.record.form.casefold(),
                -e.scores.composite,
                e.index,
            ),
        ),
        counts={
            name: sum(v.verdict == name for v in verdicts) for name in (TRANSFER, INVEST, KEEP)
        },
    )


def write_report(html: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / REPORT_NAME
    path.write_text(html, encoding="utf-8", newline="\n")
    logger.info("report written (%d bytes)", path.stat().st_size)
    return path
