import asyncio

import pytest
from openpyxl import Workbook, load_workbook

from agency.orders import OrderError, OrderExecutor
from agency.engine import Agency
from agency.store import Store


def test_company_directory(tmp_path):
    executor = OrderExecutor(tmp_path)
    root = executor.create("company", "Подготовка списка компаний", {"kind": "company_directory", "source": "input.csv"})
    (root / "input/input.csv").write_text(
        "company,website,source_url\nAlpha,https://alpha.example,https://alpha.example/about\n"
        "Alpha duplicate,https://www.alpha.example,https://alpha.example/contacts\n"
        "Beta,https://beta.example,https://beta.example/source\n",
        encoding="utf-8",
    )
    receipt = executor.run("company")
    assert receipt.status == "qa_passed"
    assert "Alpha duplicate" not in receipt.artifact.read_text(encoding="utf-8-sig")
    assert '"sources_verified_live": false' in receipt.qa_report.read_text()
    with pytest.raises(OrderError):
        executor.prepare_delivery("company")
    assert executor.prepare_delivery("company", approved=True).is_file()


def test_excel_cleanup_and_tamper_detection(tmp_path):
    executor = OrderExecutor(tmp_path)
    root = executor.create("clean", "Очистка книги", {"kind": "clean_excel", "source": "sample.xlsx"})
    workbook = Workbook()
    for row in (("ID", "Name"), (1, " Alpha "), (1, " Alpha "), (2, "Beta"), (None, None)):
        workbook.active.append(row)
    workbook.save(root / "input/sample.xlsx")
    result = executor.run("clean")
    assert result.status == "qa_passed", result.message
    actual = load_workbook(result.artifact, read_only=True)
    assert list(actual.active.values) == [("ID", "Name"), (1, "Alpha"), (2, "Beta")]
    actual.close()
    result.artifact.write_bytes(b"changed")
    with pytest.raises(OrderError):
        executor.prepare_delivery("clean", approved=True)


def test_sales_summary_sql_and_python_qa(tmp_path):
    executor = OrderExecutor(tmp_path)
    root = executor.create("sql", "Отчёт по продажам", {"kind": "sales_summary", "source": "sales.csv"})
    (root / "input/sales.csv").write_text("category,amount\nBooks,12.10\nBooks,2.15\nToys,2.00\n", encoding="utf-8")
    result = executor.run("sql")
    assert result.status == "qa_passed", result.message
    assert "Books,2,1425" in result.artifact.read_text(encoding="utf-8-sig")
    with pytest.raises(OrderError):
        executor.workspace("../private")


def test_order_queue_without_ai(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    executor = OrderExecutor(tmp_path / "orders", store)
    order = executor.create("test", "Продажи", {"kind": "sales_summary", "source": "sales.csv"})
    (order / "input/sales.csv").write_text("category,amount\nA,1.00\n", encoding="utf-8")
    agency = Agency(store, [], orders=executor)
    assert agency.enqueue_order("test")
    assert agency.enqueue_order("test")
    assert asyncio.run(agency.process_one())
    assert store.query("SELECT state FROM tasks") == [{"state": "done"}]
    assert store.query("SELECT status FROM orders") == [{"status": "qa_passed"}]
