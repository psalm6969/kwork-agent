"""Offline audit of production entry points with synthetic orders and fake transports."""

import asyncio
import csv
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openpyxl import Workbook, load_workbook

from agency.codex import CodexResult
from agency.engine import Agency
from agency.kwork import parse_card
from agency.main import scheduler
from agency.orders import OrderError, OrderExecutor, digest
from agency.platform import Project
from agency.store import Store
from agency.telegram import Telegram


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def write_fixture(kind, path):
    if kind == "clean_excel":
        workbook = Workbook()
        for row in [("ID", "Name"), (1, " A "), (1, "A"), (2, "B")]:
            workbook.active.append(row)
        workbook.save(path)
        workbook.close()
    elif kind == "sales_summary":
        path.write_text("category,amount\nA,1.25\nB,2.20\nA,-0.10\n", encoding="utf-8")
    else:
        path.write_text("company,website,source_url\n"
                        "Alpha,https://www.alpha.invalid,https://alpha.invalid/about\n"
                        "Duplicate,https://alpha.invalid,https://alpha.invalid/about\n"
                        "Beta,https://beta.invalid,https://beta.invalid/about\n", encoding="utf-8")


@pytest.mark.parametrize("kind,title,extension", [
    ("company_directory", "Сбор базы компаний", "csv"),
    ("clean_excel", "Excel очистка дубликатов", "xlsx"),
    ("sales_summary", "SQL-анализ продаж и свод из CSV", "csv"),
])
def test_dry_run_from_project_to_reviewed_file(tmp_path, kind, title, extension):
    async def run():
        store = Store(tmp_path / "state.db")
        executor = OrderExecutor(tmp_path / "orders", store)
        project = Project("fixture", "101", "https://fixture.invalid/101", title,
                          "Обработка данных из предоставленного файла", 500, 1600)
        adapter = SimpleNamespace(name="fixture", scan=AsyncMock(return_value=[project]),
                                  detail=AsyncMock(return_value=project), submit=AsyncMock())
        proposal = {"title": title, "body": "Подготовлю результат по согласованному файлу. "
                    "Проверю исходные строки, правила обработки и контрольные показатели. "
                    "Передам проверенный файл.", "price": 1250, "days": 2}
        model = SimpleNamespace(analyze=AsyncMock(return_value=CodexResult({"projects": [{
            "project_id": "fixture/101", "score": 90, "reason": "fixture", "actions": [], "draft": proposal,
        }]}, "fixture", "low", 0.1, {})))
        agency = Agency(store, [adapter], model, orders=executor)
        telegram = Telegram("123456:synthetic-test-token", 42, agency, executor)
        try:
            assert store.settings()["mode"] == "dry_run"
            assert await agency.scan() == (1, 1)
            agency.schedule_analysis()
            assert await agency.process_one()
            model.analyze.assert_awaited_once()
            draft = store.query("SELECT status,price,days FROM offers WHERE platform='fixture'")
            assert draft == [{"status": "draft", "price": 1250, "days": 2}]
            assert not await agency.send_one()
            adapter.submit.assert_not_awaited()

            # A synthetic award and response enter through the same local commands the owner uses.
            assert "Создан заказ" in await telegram.local_record(
                "order_add", f"o101 {kind} input.{extension} 2027-01-01 {title}")
            assert "сохранена" in await telegram.local_record("message_add", "o101 Условия согласованы")
            assert store.query("SELECT body FROM messages WHERE order_id='o101'") == [{"body": "Условия согласованы"}]
            directory = executor.workspace("o101")
            source = directory / "input" / f"input.{extension}"
            assert (directory / "plan.md").is_file()
            source.write_text("invalid fixture", encoding="utf-8")
            assert "поставлен" in await telegram.local_record("order_run", "o101")
            assert await agency.process_one()
            assert store.query("SELECT status FROM orders WHERE id='o101'") == [{"status": "needs_review"}]
            with pytest.raises(OrderError):
                executor.prepare_delivery("o101", approved=True)
            assert store.query("SELECT count(*) AS n FROM tasks WHERE kind='order' AND state='pending'") == [{"n": 0}]

            write_fixture(kind, source)
            await telegram.local_record("order_run", "o101")
            assert await agency.process_one()
            report = json.loads((directory / "qa/result.json").read_text(encoding="utf-8"))
            assert report["status"] == "qa_passed"
            with pytest.raises(OrderError):
                executor.prepare_delivery("o101")
            artifact = executor.prepare_delivery("o101", approved=True)
            assert digest(artifact) == report["sha256"]
            if kind == "clean_excel":
                workbook = load_workbook(artifact)
                try:
                    assert list(workbook.active.values) == [("ID", "Name"), (1, "A"), (2, "B")]
                finally:
                    workbook.close()
            elif kind == "sales_summary":
                assert csv_rows(artifact) == [
                    {"category": "A", "rows": "2", "amount_kopecks": "115"},
                    {"category": "B", "rows": "1", "amount_kopecks": "220"},
                ]
            else:
                assert [row["company"] for row in csv_rows(artifact)] == ["Alpha", "Beta"]
                assert report["metrics"]["sources_verified_live"] is False
            await telegram.local_record("finance_add", "o101 income 1250")
            await telegram.local_record("finance_add", "o101 commission 250")
            assert "1000.00 ₽" in telegram.panel("finance")
            assert store.query("SELECT SUM(amount_kopecks) AS total FROM finance") == [{"total": 100000}]
            assert store.query("SELECT kind,state FROM tasks ORDER BY id") == [
                {"kind": "analyze", "state": "done"}, {"kind": "order", "state": "failed"},
                {"kind": "order", "state": "done"},
            ]
        finally:
            await telegram.bot.session.close()

    asyncio.run(run())


def test_qa_rejects_wrong_sales_output(tmp_path, monkeypatch):
    from agency.orders import JOBS

    def faulty_transform(source, target):
        target.write_text("category,rows,amount_kopecks\nA,2,114\nB,1,220\n", encoding="utf-8")
        return {"rows": 3, "groups": 2, "total_kopecks": 334}

    store = Store(tmp_path / "state.db")
    executor = OrderExecutor(tmp_path / "orders", store)
    directory = executor.create("audit", "CSV", {"kind": "sales_summary", "source": "input.csv"})
    write_fixture("sales_summary", directory / "input/input.csv")
    monkeypatch.setitem(JOBS, "sales_summary", (faulty_transform, "summary.csv", ".csv"))
    agency = Agency(store, [], orders=executor)
    assert agency.enqueue_order("audit")
    assert asyncio.run(agency.process_one())
    assert store.query("SELECT status FROM orders WHERE id='audit'") == [{"status": "needs_review"}]
    assert "Итоги SQL расходятся" in store.query("SELECT outcome FROM task_results")[0]["outcome"]
    assert store.query("SELECT state FROM tasks") == [{"state": "failed"}]
    assert not (directory / "output/summary.csv").exists()


def test_qa_requires_complete_directory(tmp_path, monkeypatch):
    from agency.orders import JOBS

    def incomplete_transform(source, target):
        target.write_text("company,website,source_url\nAlpha,https://www.alpha.invalid,https://alpha.invalid/about\n",
                          encoding="utf-8")
        return {"rows": 1, "sources_verified_live": False}

    executor = OrderExecutor(tmp_path / "orders")
    directory = executor.create("audit", "Companies", {"kind": "company_directory", "source": "input.csv"})
    write_fixture("company_directory", directory / "input/input.csv")
    monkeypatch.setitem(JOBS, "company_directory", (incomplete_transform, "companies.csv", ".csv"))
    assert executor.run("audit").status == "needs_review"


def test_excel_handles_whitespace_only_optional_cell(tmp_path):
    executor = OrderExecutor(tmp_path / "orders")
    directory = executor.create("audit", "Excel", {"kind": "clean_excel", "source": "input.xlsx"})
    source = directory / "input/input.xlsx"
    workbook = Workbook()
    workbook.active.append(("ID", "Name"))
    workbook.active.append((1, " "))
    workbook.save(source)
    workbook.close()
    assert executor.run("audit").status == "qa_passed"


def test_excel_blocks_formulas(tmp_path):
    executor = OrderExecutor(tmp_path / "orders")
    directory = executor.create("audit", "Excel", {"kind": "clean_excel", "source": "input.xlsx"})
    source = directory / "input/input.xlsx"
    workbook = Workbook()
    workbook.active.append(("ID", "Name"))
    workbook.active.append((1, "=1+1"))
    workbook.save(source)
    workbook.close()
    assert "формулы" in executor.run("audit").message


def test_delivery_refuses_when_source_changes_after_qa(tmp_path):
    executor = OrderExecutor(tmp_path / "orders")
    directory = executor.create("audit", "CSV", {"kind": "sales_summary", "source": "input.csv"})
    source = directory / "input/input.csv"
    write_fixture("sales_summary", source)
    assert executor.run("audit").status == "qa_passed"
    source.write_text("category,amount\nChanged,12.00\n", encoding="utf-8")
    with pytest.raises(OrderError):
        executor.prepare_delivery("audit", approved=True)


def test_card_parses_deadline_even_when_text_continues():
    project = parse_card("101", "Excel", "Excel\nЗадание\nЖелаемый бюджет: до 500 ₽\n"
                         "Допустимый: до 1000 ₽\nОсталось: 2 дня\nПокупатель: тест")
    assert (project.budget_min, project.budget_max) == (500, 1000)
    assert project.listing_time == "2 дня"


def test_csv_sales_discovery_works_for_plain_language(tmp_path):
    from agency.engine import eligible

    project = Project("fixture", "102", "https://fixture.invalid/102", "CSV свод продаж",
                      "Обработка данных из предоставленного файла", 500, 1600)
    assert eligible(project, Store(tmp_path / "state.db").settings())[0]


def test_scheduler_prioritizes_committed_orders_before_offers(tmp_path):
    async def run():
        store = Store(tmp_path / "state.db")
        calls = []

        async def record(stage, result):
            calls.append(stage)
            return result

        store.enqueue("order", "fixture/1", {"order_id": "1"}, 10)
        agency = SimpleNamespace(store=store, stopped=lambda: bool(calls), scan=AsyncMock(),
                                 schedule_analysis=lambda: None,
                                 send_one=lambda: record("offer", True),
                                 process_one=lambda: record("order", True))
        await scheduler(agency)
        assert calls == ["order"]

    asyncio.run(run())
