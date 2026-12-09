import asyncio
from dataclasses import replace
import json
import sys
from types import SimpleNamespace

from agency.platform import Project, ProjectPage
from agency.store import DEFAULTS
from work import scout_live_read_only as diagnostic


def test_live_cli_requires_preserved_working_stop_before_browser_or_diagnostic_storage(tmp_path, monkeypatch, capsys):
    marker = tmp_path / "stop.flag"
    settings = {**DEFAULTS, "mode": "dry_run", "paused": True, "halted": True, "release": {}}
    monkeypatch.setattr(diagnostic, "STATE", tmp_path)
    monkeypatch.setattr(diagnostic, "STOP", marker)
    monkeypatch.setattr(diagnostic, "ReadOnlyStore", lambda _: SimpleNamespace(settings=lambda: settings))
    monkeypatch.setattr(sys, "argv", ["scout_live_read_only", "--pages", "2"])

    def no_side_effect(*args, **kwargs):
        raise AssertionError("Production access or a write was attempted")

    monkeypatch.setattr(diagnostic, "Kwork", no_side_effect)
    monkeypatch.setattr(diagnostic, "open_diagnostic", no_side_effect)
    assert diagnostic.main() == 2
    report = json.loads(capsys.readouterr().out)
    assert report["pages"] == report["ai_calls"] == report["spend_rub"] == 0
    assert report["end"] == "blocked"
    assert not marker.exists() and settings["halted"]


def test_preflight_does_not_require_documentary_grant(tmp_path):
    marker = tmp_path / "stop.flag"
    marker.touch()
    settings = {**DEFAULTS, "paused": True, "halted": True, "mode": "dry_run", "release": {}}
    working = SimpleNamespace(settings=lambda: settings)
    assert diagnostic.preflight(working, marker, 2) is None
    assert diagnostic.preflight(working, marker, 10) is None
    assert diagnostic.preflight(working, marker, 11)


def test_initial_and_incremental_diagnostic_metrics_and_cache(tmp_path):
    store = diagnostic.open_diagnostic(tmp_path / "scout.sqlite3")
    first = Project("kwork", "10", "https://kwork.ru/projects/10/view", "Excel удалить дубли", budget_max=800,
                    published_at="2026-12-08T10:00:00+03:00")
    second = replace(first, id="11", title="Озвучить ролик", published_at="2026-12-08T09:40:00+03:00")
    pages = [ProjectPage((first,), "next", order="published_desc"),
             ProjectPage((first, second), "later", order="published_desc")]
    cursors = []

    async def scan_page(cursor, *, order):
        assert order == "published_desc"
        cursors.append(cursor)
        return pages[int(cursor is not None)]

    adapter = SimpleNamespace(name="kwork", scan_page=scan_page)
    kwargs = dict(adapter=adapter, store=store, depth=2, settings=DEFAULTS, permitted=lambda: True,
                  stop_file=tmp_path / "diagnostic-stop", implementation="fixture")
    initial = asyncio.run(diagnostic.run_scan(mode="initial", **kwargs))
    assert (initial["pages"], initial["unique"], initial["duplicates"], initial["new"], initial["known"]) == (2, 2, 1, 2, 0)
    assert initial["sort_confirmed_by_ui"] and initial["descending_observed_dates"]
    assert initial["end"] == "depth" and initial["rejection_reasons"] == {"Связь с профилем не найдена": 1}
    assert diagnostic.has_baseline(store, "fixture")
    pages[1] = replace(pages[1], projects=(first, replace(second, title="Озвучить видео")))
    updated = asyncio.run(diagnostic.run_scan(mode="incremental", **kwargs))
    assert (updated["new"], updated["known"], updated["changed"], updated["evaluated"],
            updated["reused_filter_results"]) == (0, 2, 1, 1, 1)
    assert updated["ai_calls"] == updated["spend_rub"] == 0
    assert cursors == [None, "next", None, "next"]


def test_native_feed_saves_order_versions_and_unknown_dates(tmp_path):
    store = diagnostic.open_diagnostic(tmp_path / "scout.sqlite3")
    project = Project("kwork", "31", "https://kwork.ru/projects/31/view",
                      "Excel", "Remove duplicates", budget_max=800)
    other = replace(project, id="29")
    pages = [ProjectPage((project,), "next", order="feed"),
             ProjectPage((other, project), "later", order="feed")]

    async def scan_page(cursor, *, order):
        return pages[int(cursor is not None)]

    kwargs = dict(adapter=SimpleNamespace(name="kwork", scan_page=scan_page),
                  store=store, depth=2, settings=DEFAULTS, permitted=lambda: True,
                  stop_file=tmp_path / "diagnostic-stop", implementation="native")
    initial = asyncio.run(diagnostic.run_scan(mode="initial", **kwargs))
    assert initial["listing_order"] == "feed" and not initial["sort_confirmed_by_ui"]
    assert initial["coverage"] == "depth_limited" and initial["cards_per_page"] == [1, 2]
    assert initial["publication_dates_missing"] == 3 and initial["descending_observed_dates"] is None
    assert diagnostic.has_baseline(store, "native")
    rows = store.query("SELECT project_ids FROM scout_page_views WHERE walk_id=? ORDER BY id",
                       (initial["walk_id"],))
    assert [json.loads(row["project_ids"]) for row in rows] == [["31"], ["29", "31"]]

    pages[1] = replace(pages[1], projects=(replace(other, budget_max=1000), project))
    updated = asyncio.run(diagnostic.run_scan(mode="incremental", **kwargs))
    assert (updated["changed"], updated["evaluated"], updated["reused_filter_results"]) == (1, 1, 1)
    rows = store.query("SELECT listing FROM scout_card_versions WHERE project_id='29'")
    assert {json.loads(row["listing"])["budget_max"] for row in rows} == {800, 1000}
    assert all(json.loads(row["listing"])["published_at"] is None for row in rows)
