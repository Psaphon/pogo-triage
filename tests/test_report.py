import json
import logging
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest
from click.testing import CliRunner

from pogo_triage.cli import main

FIXTURES = Path(__file__).parent / "fixtures"
REPORT_CSV = FIXTURES / "pokegenie_report.csv"
TODAY = "2026-10-04"
# Fixture records (by position) caught from 2026-09-27 to 2026-10-04. Record 4 is a day too old,
# record 7 has no catch date and record 9 is dated after the run date.
NEW_BY_DEFAULT = {0, 1, 2, 3, 5}
PRIVATE = ("Mewtwo", "Marill", "Charizard", "Bulbasaur", "Testmon", "Brokenmon")
NICKNAMES = ("Bubbles", "Sparkle", "<script>", "alert(1)", "Oopsie")
VOID = {"meta", "link", "br", "img", "input", "hr"}


class Report(HTMLParser):
    """Collects each section's record cards, plus every script and link tag."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.sections: dict[str, list[dict]] = {}
        self.scripts: list[dict] = []
        self.links: list[dict] = []
        self._stack: list[tuple[str, str]] = []  # (tag, "section" | "card" | "")
        self._section = self._card = None
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "script":
            self.scripts.append(attrs)
        if tag == "link":
            self.links.append(attrs)
        if tag in VOID:
            return
        kind = ""
        if tag == "section":
            kind, self._section = "section", attrs["id"]
            self.sections[self._section] = []
        elif "data-record" in attrs:
            kind = "card"
            self._card = {"record": int(attrs["data-record"]), "classes": classes, "badges": []}
            self.sections[self._section].append(self._card)
        elif "badge" in classes and self._card:
            self._card["badges"].append(classes)
        self._stack.append((tag, kind))

    def handle_endtag(self, tag):
        opened, kind = self._stack.pop()
        assert opened == tag, "unbalanced HTML"
        if kind == "section":
            self._section = None
        elif kind == "card":
            self._card = None


@pytest.fixture
def cache(tmp_path):
    directory = tmp_path / "cache"
    directory.mkdir()
    shutil.copy(FIXTURES / "gamemaster_sample.json", directory / "pvpoke_gamemaster.json")
    rankings = json.loads((FIXTURES / "pvpoke_rankings_sample.json").read_text())
    for league, entries in rankings.items():
        (directory / f"pvpoke_{league}.json").write_text(json.dumps(entries))
    return directory


def _args(cache, out, *extra, source=REPORT_CSV):
    args = ["run", "--input", str(source), "--offline", "--cache-dir", str(cache)]
    return [*args, "--out", str(out), "--today", TODAY, *extra]


def _run(cache, out, *extra, source=REPORT_CSV):
    result = CliRunner().invoke(main, _args(cache, out, *extra, source=source))
    assert result.exit_code == 0, result.output
    return (out / "index.html").read_text(encoding="utf-8")


@pytest.fixture
def built(cache, tmp_path):
    results = tmp_path / "results.json"
    text = _run(cache, tmp_path / "dist", "--json", str(results))
    return text, Report(text), json.loads(results.read_text())["records"]


def test_new_catches_are_exactly_the_recent_records_with_transfers_first(built):
    _, report, rows = built
    cards = report.sections["new-catches"]
    assert sorted(c["record"] for c in cards) == sorted(NEW_BY_DEFAULT)
    verdicts = [rows[c["record"]]["verdict"] for c in cards]
    transfers = verdicts.count("transfer")
    assert 0 < transfers < len(verdicts)
    assert verdicts[:transfers] == ["transfer"] * transfers


def test_collection_holds_every_valid_record_once_after_new_catches(built):
    _, report, rows = built
    assert list(report.sections) == ["new-catches", "collection"]
    assert sorted(c["record"] for c in report.sections["collection"]) == list(range(len(rows)))


@pytest.mark.parametrize(("days", "expected"), [("0", {0}), ("8", NEW_BY_DEFAULT | {4})])
def test_since_days_moves_the_window(cache, tmp_path, days, expected):
    report = Report(_run(cache, tmp_path / "dist", "--since-days", days))
    assert {c["record"] for c in report.sections["new-catches"]} == expected


def test_warning_class_and_mega_badge_follow_the_results(built):
    _, report, rows = built
    cards = [c for section in report.sections.values() for c in section]
    assert {bool(r["warnings"]) for r in rows} == {True, False}
    assert {r["mega_potential"] for r in rows} == {True, False}
    for card in cards:
        row = rows[card["record"]]
        assert ("warning" in card["classes"]) == bool(row["warnings"])
        assert any("mega" in badge for badge in card["badges"]) == row["mega_potential"]


def test_report_is_self_contained(built):
    text, report, _ = built
    assert not [s for s in report.scripts if "src" in s]
    assert not [link for link in report.links if "stylesheet" in (link.get("rel") or "")]
    assert "@import" not in text and "url(" not in text


def test_nickname_markup_is_escaped(built):
    text, report, _ = built
    assert "<script" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert report.scripts == []


def test_output_is_byte_identical_across_runs(cache, tmp_path):
    _run(cache, tmp_path / "a")
    _run(cache, tmp_path / "b")
    assert (tmp_path / "a" / "index.html").read_bytes() == (
        tmp_path / "b" / "index.html"
    ).read_bytes()


def test_empty_export_still_renders(cache, tmp_path):
    source = tmp_path / "empty.csv"
    source.write_text("")
    report = Report(_run(cache, tmp_path / "dist", source=source))
    assert report.sections == {"new-catches": [], "collection": []}


def _assert_private(text):
    for value in (*PRIVATE, *NICKNAMES):
        assert value.casefold() not in text.casefold()
    assert not re.search(r"\d+/\d+/\d+|_iv\s*[=:]\s*\d", text)


def test_default_level_logs_hold_no_collection_data(cache, tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        result = CliRunner().invoke(main, _args(cache, tmp_path / "dist"))
    assert result.exit_code == 0
    assert "skipping row" in caplog.text  # something was logged, so the check is not vacuous
    _assert_private(caplog.text)
    _assert_private(result.output)


def test_default_run_output_holds_no_collection_data(cache, tmp_path):
    """A real process, so logging is configured by the CLI and not by pytest."""
    script = Path(sys.executable).parent / "pogo-triage"
    command = [str(script), *_args(cache, tmp_path / "dist")]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "skipping row" in result.stderr
    _assert_private(result.stdout + result.stderr)


@pytest.mark.parametrize("section", ["", "[report]\nsince_days = -1\n"])
def test_bad_report_config_fails_cleanly(cache, tmp_path, section):
    original = (Path(__file__).parents[1] / "config" / "weights.toml").read_text(encoding="utf-8")
    weights = tmp_path / "weights.toml"
    weights.write_text(original.split("\n[report]")[0] + "\n" + section, encoding="utf-8")
    result = CliRunner().invoke(main, _args(cache, tmp_path / "dist", "--weights", str(weights)))
    assert result.exit_code == 1
    assert "report" in result.output
