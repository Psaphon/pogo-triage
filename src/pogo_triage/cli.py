"""Command-line interface."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import click

from pogo_triage import __version__
from pogo_triage.models import PokemonRecord
from pogo_triage.pokegenie import (
    PokeGenieError,
    load_column_config,
    parse_file,
    summarize,
)
from pogo_triage.report import ReportError, load_since_days, render, write_report
from pogo_triage.scoring import Scorer, Scores, ScoringError, load_scoring_config
from pogo_triage.sources import SourceError
from pogo_triage.sources.gamemaster import fetch_gamemaster
from pogo_triage.sources.pvpoke import fetch_rankings
from pogo_triage.verdicts import (
    INVEST,
    KEEP,
    TRANSFER,
    Verdict,
    VerdictError,
    load_verdict_config,
    triage,
)


@click.group()
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging.")
def main(verbose: bool) -> None:
    """Score a Poke Genie export and build a triage report."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )


@main.command()
def version() -> None:
    """Print the installed version."""
    click.echo(__version__)


@main.command()
@click.argument("csv_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--columns",
    "columns_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Column alias config (default: config/pokegenie_columns.toml).",
)
def parse(csv_path: Path, columns_path: Path | None) -> None:
    """Parse a Poke Genie CSV export and print summary counts."""
    try:
        records = parse_file(csv_path, load_column_config(columns_path))
    except PokeGenieError as exc:
        raise click.ClickException(str(exc)) from exc
    counts = summarize(records)
    click.echo(f"{counts.pop('total')} records")
    for name, count in counts.items():
        click.echo(f"{name}: {count}")


@main.command()
@click.option("--offline", is_flag=True, help="Read only the cache; make no requests.")
@click.option(
    "--cache-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Cache directory (default: $POGO_CACHE_DIR or .cache/pogo-triage).",
)
def fetch(offline: bool, cache_dir: Path | None) -> None:
    """Fetch upstream data into the cache and print summary counts."""
    try:
        rankings = fetch_rankings(cache_dir=cache_dir, offline=offline)
    except SourceError as exc:
        raise click.ClickException(str(exc)) from exc
    for league, entries in rankings.items():
        click.echo(f"pvpoke {league}: {len(entries)} entries")


@main.command()
@click.argument("species")
@click.option("--offline", is_flag=True, help="Read only the cache; make no requests.")
@click.option(
    "--cache-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Cache directory (default: $POGO_CACHE_DIR or .cache/pogo-triage).",
)
def stats(species: str, offline: bool, cache_dir: Path | None) -> None:
    """Print base stats, types and mega forms for a species (name or ID)."""
    try:
        gamemaster = fetch_gamemaster(cache_dir=cache_dir, offline=offline)
    except SourceError as exc:
        raise click.ClickException(str(exc)) from exc
    found = gamemaster.find(species)
    if found is None:
        raise click.ClickException(f"unknown species: {species}")
    click.echo(f"{found.name} (#{found.dex})")
    click.echo(f"types: {'/'.join(found.types)}")
    click.echo(f"base stats: atk {found.attack} def {found.defense} hp {found.stamina}")
    for mega in gamemaster.mega_forms(found):
        click.echo(
            f"mega: {mega.name} atk {mega.attack} def {mega.defense} hp {mega.stamina} "
            f"({'/'.join(mega.types)})"
        )


def _scoring_options(command):
    """Options shared by the commands that score an export."""
    for option in reversed(
        [
            click.option(
                "--input",
                "input_path",
                required=True,
                type=click.Path(exists=True, dir_okay=False, path_type=Path),
                help="Poke Genie CSV export.",
            ),
            click.option(
                "--json",
                "json_path",
                type=click.Path(dir_okay=False, path_type=Path),
                help="Write per-record results to this JSON file.",
            ),
            click.option("--offline", is_flag=True, help="Read only the cache; make no requests."),
            click.option(
                "--cache-dir",
                type=click.Path(file_okay=False, path_type=Path),
                help="Cache directory (default: $POGO_CACHE_DIR or .cache/pogo-triage).",
            ),
            click.option(
                "--weights",
                "weights_path",
                type=click.Path(exists=True, dir_okay=False, path_type=Path),
                help="Weights config (default: $POGO_WEIGHTS_CONFIG or config/weights.toml).",
            ),
            click.option(
                "--columns",
                "columns_path",
                type=click.Path(exists=True, dir_okay=False, path_type=Path),
                help="Column alias config (default: config/pokegenie_columns.toml).",
            ),
        ]
    ):
        command = option(command)
    return command


def _load_scorer(
    input_path: Path,
    offline: bool,
    cache_dir: Path | None,
    weights_path: Path | None,
    columns_path: Path | None,
) -> tuple[list[PokemonRecord], Scorer]:
    records = parse_file(input_path, load_column_config(columns_path))
    scorer = Scorer(
        fetch_gamemaster(cache_dir=cache_dir, offline=offline),
        fetch_rankings(cache_dir=cache_dir, offline=offline),
        load_scoring_config(weights_path),
    )
    return records, scorer


def _row(record: PokemonRecord, scores: Scores) -> dict:
    return {
        "species": record.species,
        "form": record.form,
        "cp": record.cp,
        "atk_iv": record.atk_iv,
        "def_iv": record.def_iv,
        "sta_iv": record.sta_iv,
        "shadow": record.shadow,
        **scores.as_dict(),
    }


def _write_json(path: Path, rows: list[dict]) -> None:
    payload = {"count": len(rows), "records": rows}
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


@main.command()
@_scoring_options
def score(
    input_path: Path,
    json_path: Path | None,
    offline: bool,
    cache_dir: Path | None,
    weights_path: Path | None,
    columns_path: Path | None,
) -> None:
    """Score every record for raids, gym defense, PvP leagues and mega potential."""
    try:
        records, scorer = _load_scorer(input_path, offline, cache_dir, weights_path, columns_path)
    except (PokeGenieError, SourceError, ScoringError) as exc:
        raise click.ClickException(str(exc)) from exc
    results = scorer.score_all(records)
    if json_path is not None:
        _write_json(json_path, [_row(r, s) for r, s in zip(records, results, strict=True)])
    click.echo(f"{len(results)} records scored")
    click.echo(f"unknown species: {sum(not s.species_known for s in results)}")
    click.echo(f"mega potential: {sum(s.mega_potential for s in results)}")


def _verdict_rows(
    records: list[PokemonRecord], scores: list[Scores], verdicts: list[Verdict]
) -> list[dict]:
    return [
        {**_row(r, s), "level": r.level, **v.as_dict()}
        for r, s, v in zip(records, scores, verdicts, strict=True)
    ]


@main.command("triage")
@_scoring_options
def triage_command(
    input_path: Path,
    json_path: Path | None,
    offline: bool,
    cache_dir: Path | None,
    weights_path: Path | None,
    columns_path: Path | None,
) -> None:
    """Give every record a keep, invest or transfer verdict with a reason."""
    try:
        config = load_verdict_config(weights_path)
        records, scorer = _load_scorer(input_path, offline, cache_dir, weights_path, columns_path)
    except (PokeGenieError, SourceError, ScoringError, VerdictError) as exc:
        raise click.ClickException(str(exc)) from exc
    scores, verdicts = triage(scorer, records, config)
    if json_path is not None:
        _write_json(json_path, _verdict_rows(records, scores, verdicts))
    click.echo(f"{len(records)} records triaged")
    for name in (KEEP, INVEST, TRANSFER):
        click.echo(f"{name}: {sum(v.verdict == name for v in verdicts)}")
    click.echo(f"with warnings: {sum(bool(v.warnings) for v in verdicts)}")


@main.command()
@_scoring_options
@click.option(
    "--out",
    "out_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path("dist"),
    show_default=True,
    help="Directory the report is written to, as index.html.",
)
@click.option(
    "--today",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Run date, YYYY-MM-DD (default: today in UTC).",
)
@click.option(
    "--since-days",
    type=click.IntRange(min=0),
    help="Age in days up to which a catch is new (default: [report] since_days, 7).",
)
def run(
    input_path: Path,
    json_path: Path | None,
    offline: bool,
    cache_dir: Path | None,
    weights_path: Path | None,
    columns_path: Path | None,
    out_dir: Path,
    today: datetime | None,
    since_days: int | None,
) -> None:
    """Triage an export and write the HTML report."""
    try:
        config = load_verdict_config(weights_path)
        if since_days is None:
            since_days = load_since_days(weights_path)
        records, scorer = _load_scorer(input_path, offline, cache_dir, weights_path, columns_path)
    except (PokeGenieError, SourceError, ScoringError, VerdictError, ReportError) as exc:
        raise click.ClickException(str(exc)) from exc
    scores, verdicts = triage(scorer, records, config)
    if json_path is not None:
        _write_json(json_path, _verdict_rows(records, scores, verdicts))
    run_date = today.date() if today else datetime.now(UTC).date()
    write_report(render(records, scores, verdicts, run_date, since_days), out_dir)
    click.echo(f"report written for {len(records)} records")
