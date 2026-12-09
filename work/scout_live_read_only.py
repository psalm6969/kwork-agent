"""One-shot Kwork Scout diagnostic. Production remains stopped throughout."""
import argparse
import asyncio
from collections import Counter
import json
from time import perf_counter

from agency import release
from agency.engine import eligible
from agency.kwork import Kwork
from agency.main import STATE, STOP, single_worker
from agency.platform import PlatformError
from agency.scout import SCOUT_OFFERS, SCOUT_RUBRICS, listing_order, published_at, scout_transport, walk_pages
from agency.store import Store
from agency.telegram_views import ReadOnlyStore


SCOPE = "diagnostic-kwork-listing"
RULES = "services-13-diagnostic-v1"


def preflight(working, stop_file, pages):
    settings = working.settings()
    if not stop_file.is_file() or settings["mode"] != "dry_run" or not settings["halted"] or not settings["paused"]:
        return "Рабочее агентство должно оставаться в DRY RUN с активным STOP и паузой."
    if pages not in {2, 10}:
        return "Для диагностики допустима глубина 2 или 10."
    return None


def eligibility_settings(working):
    return dict(working.settings(), cold_start=True, allow_topics=[], scout_topics=[])


async def run_scan(adapter, store, *, mode, depth, settings, permitted, stop_file, implementation, filters=None):
    rule_key = json.dumps([RULES, settings["min_budget"], settings["deny_topics"]], ensure_ascii=False)
    filters = filters or {}
    scope = SCOPE + "/" + implementation
    if filters:
        scope += "/" + filters["rubrics"] + "/" + filters["show"]
    # Start each explicitly requested diagnostic at the head. Retain observations from interrupted runs.
    store.write("""UPDATE scout_walks SET end_reason='interrupted' WHERE scope=? AND mode=? AND end_reason IS NULL""",
                (scope, mode))
    walk = store.open_scout_walk(adapter.name, mode, scope, rule_key)
    start = perf_counter()
    occurrences, evaluated = Counter(), set()
    end, error = "completed", None
    stamps, orders, cards_per_page = [], [], []
    unknown_dates = 0

    def stopped():
        return stop_file.exists() or not permitted()

    def classify(project):
        evaluated.add(project.id)
        return eligible(project, settings)

    try:
        if not stopped():
            async with scout_transport(adapter, **filters) as fetch:
                async for page, cursor, pages in walk_pages(adapter, depth, stopped, fetch=fetch):
                    orders.append(page.order or "unknown")
                    cards_per_page.append(len(page.projects))
                    occurrences.update(item.id for item in page.projects)
                    for item in page.projects:
                        stamp = published_at(item.published_at)
                        if stamp:
                            stamps.append(stamp)
                        else:
                            unknown_dates += 1
                    walk = store.record_scout_page(walk, page, cursor, pages, depth, classify)
                    if walk["end_reason"] is not None:
                        break
        if not walk["end_reason"]:
            end = "manual_stop" if stop_file.exists() else "permit_lost" if not permitted() else end
    except PlatformError as exc:
        end, error = "failed", str(exc)
    except asyncio.CancelledError:
        end = "interrupted"
        raise
    except Exception:
        end = "failed"
        raise
    finally:
        end = walk["end_reason"] or end
        store.write("UPDATE scout_walks SET end_reason=? WHERE id=? AND end_reason IS NULL", (end, walk["id"]))
        new, known, passed, reused, changed = 0, 0, 0, 0, 0
        reasons = Counter()
        for item in store.query("SELECT project_id,fresh,changed,accepted,reason FROM scout_walk_items WHERE walk_id=?",
                                (walk["id"],)):
            new += item["fresh"]
            known += 1 - item["fresh"]
            changed += item["changed"]
            passed += item["accepted"]
            reused += int(mode == "incremental" and item["project_id"] not in evaluated)
            if not item["accepted"]:
                reasons[item["reason"]] += 1
        order = listing_order(orders)
        coverage = {"exhausted": "end_observed", "depth": "depth_limited",
                    "visible_end": "visible_boundary", "unknown_end": "unconfirmed_end"}
        report = {
            "walk_id": walk["id"], "mode": mode.upper() + " SCAN", "implementation": implementation, "started_at": walk["started_at"],
            "depth": depth, "pages": walk["pages"], "unique": new + known,
            "duplicates": sum(n - 1 for n in occurrences.values()), "new": new, "known": known,
            "changed": changed, "passed": passed, "rejected": new + known - passed,
            "rejection_reasons": dict(reasons), "evaluated": len(evaluated), "reused_filter_results": reused,
            "listing_order": order, "sort_confirmed_by_ui": order == "published_desc",
            "requested_filters": filters, "filters": filters if walk["pages"] else {},
            "cards_per_page": cards_per_page, "coverage": coverage.get(end, "interrupted"),
            "publication_dates_observed": len(stamps), "publication_dates_missing": unknown_dates,
            "descending_observed_dates": (all(a >= b for a, b in zip(stamps, stamps[1:])) if len(stamps) > 1 else None),
            "seconds": round(perf_counter() - start, 3), "end": end, "error": error, "ai_calls": 0, "spend_rub": 0,
        }
        store.write("INSERT INTO diagnostic_runs VALUES(?,?)", (walk["id"], json.dumps(report, ensure_ascii=False)))
    return report


def open_diagnostic(path):
    store = Store(path, simulation=True)
    store.write("CREATE TABLE IF NOT EXISTS diagnostic_runs (id TEXT PRIMARY KEY, report TEXT NOT NULL)")
    return store


def has_baseline(store, version, rubrics=None):
    return bool(store.query("""SELECT 1 FROM diagnostic_runs WHERE json_extract(report,'$.mode')='INITIAL SCAN'
        AND json_extract(report,'$.implementation')=? AND json_extract(report,'$.depth')=2
        AND json_extract(report,'$.pages')=2
        AND json_extract(report,'$.end') IN ('depth','exhausted','visible_end')
        AND json_extract(report,'$.listing_order') IN ('feed','published_desc','mixed')
        AND (? IS NULL OR (json_extract(report,'$.filters.rubrics')=? AND json_extract(report,'$.filters.show')='all'))
        LIMIT 1""", (version, rubrics, rubrics)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("initial", "incremental"), default="initial")
    parser.add_argument("--pages", type=int, choices=(2, 10), default=2)
    parser.add_argument("--rubrics", choices=tuple(SCOUT_RUBRICS))
    parser.add_argument("--show", choices=tuple(SCOUT_OFFERS))
    parser.add_argument("--check", action="store_true", help="Only check local permissions. Never opens the browser.")
    args = parser.parse_args()
    if args.mode == "initial" and args.show == "new":
        parser.error("INITIAL requires --show all")
    working = ReadOnlyStore(STATE / "agency.sqlite3")
    rubrics = args.rubrics or working.settings().get("scout_rubrics", "favorites")
    filters = {"rubrics": rubrics, "show": args.show or ("all" if args.mode == "initial" else "new")}

    def refuse(reason):
        print(json.dumps({"end": "blocked", "reason": reason, "pages": 0, "ai_calls": 0, "spend_rub": 0}, ensure_ascii=False))
        return 2

    if reason := preflight(working, STOP, args.pages):
        return refuse(reason)
    if args.check:
        print(json.dumps({"end": "permitted", "pages": 0, "ai_calls": 0, "spend_rub": 0}))
        return 0

    try:
        with single_worker(STATE):
            if reason := preflight(working, STOP, args.pages):
                return refuse(reason)
            root = STATE / "scout-live-read-only"
            stop_file = root / "stop.flag"
            if stop_file.exists():
                return refuse("Действует отдельный стоп-флаг диагностики.")
            version = release.version()
            store = open_diagnostic(root / "scout.sqlite3")
            if (args.mode == "incremental" or args.pages == 10) and not has_baseline(store, version, rubrics):
                return refuse("Вначале нужен отдельный INITIAL SCAN с глубиной 2.")
            permitted = lambda: preflight(working, STOP, args.pages) is None
            adapter = Kwork(browser="chromium", require_authenticated=True, permit=lambda operation: operation == "scan_paginated" and permitted()
                            and not stop_file.exists())
            report = asyncio.run(run_scan(adapter, store, mode=args.mode, depth=args.pages,
                                          settings=eligibility_settings(working), permitted=permitted,
                                          stop_file=stop_file, implementation=version, filters=filters))
    except RuntimeError as exc:
        return refuse(str(exc))
    print(json.dumps(report, ensure_ascii=False))
    return 1 if report["end"] in {"failed", "cursor_repeated", "permit_lost", "manual_stop"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
