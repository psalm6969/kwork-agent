"""Buyer-owned answers. Neither prompts nor guest input can reference this module."""
from decimal import Decimal
import json
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook

from .materials import reader as material_reader


def columns(workbook, tab, header):
    if tab not in workbook:
        return [], f"Нет листа {tab}"
    rows = list(workbook[tab].values)
    if not rows or rows[0] != header:
        return [], f"Проверь названия и порядок столбцов листа {tab} по ТЗ"
    return rows[1:], ""


def eia_check(workbook, sources):
    prices, issue = columns(workbook, "Prices", ("month", "usd_per_gallon", "mom_usd"))
    if issue:
        return [issue]
    references, issue = columns(workbook, "Sources", ("url", "title"))
    if issue:
        return [issue]
    approved = [Decimal(value) for value in "3.075 3.212 3.426 3.611 3.603 3.455 3.484 3.389 3.214 3.137 3.053 3.018".split()]
    expected = [(f"2024-{index+1:02}", number, number - approved[index-1] if index else None)
                for index, number in enumerate(approved)]
    if len(prices) != len(expected):
        return ["Лист Prices должен содержать двенадцать строк без пропусков"]
    if any(month != required or type(price) not in (int, float) or Decimal(str(price)) != number
           or (change is not None if delta is None else type(change) not in (int, float) or Decimal(str(change)) != delta)
           for (month, price, change), (required, number, delta) in zip(prices, expected)):
        return ["Цены, порядок месяцев или изменения к предыдущему месяцу расходятся с контрольным рядом EIA"]
    research = next((file for file in sources if file.name == "research.json"), None)
    if research is None:
        return ["Нет сохранённого источника"]
    urls = {page["url"] for page in json.loads(research.read_text(encoding="utf-8"))["pages"]}
    if not any(isinstance(url, str) and url in urls and (query := parse_qs(urlsplit(url).query)).get("s") == ["EMM_EPMR_PTE_NUS_DPG"]
               and query.get("f") == ["M"] and isinstance(title, str) and "Regular" in title for url, title in references):
        return ["На Sources нужна ссылка и название полученной месячной истории Regular All Formulations"]
    return []


def reconcile_check(workbook):
    rows, issue = columns(workbook, "Totals", ("region", "count", "gross_kopecks"))
    if issue:
        return [issue]
    errors, issue = columns(workbook, "Exceptions", ("order_id", "reason"))
    if issue:
        return [issue]
    issues = []
    if len(rows) != 2 or set(rows) != {("North", 1, 2510), ("South", 2, 10255)}:
        issues.append("Сверь выбор актуального ERP-дубля, суммы в копейках, алиасы и агрегацию только валидных заказов")
    if len(errors) != 3 or {(str(order).strip().upper(), reason) for order, reason in errors} != {
        ("A02", "not_captured"), ("A03", "mismatch"), ("A04", "unknown_region")
    }:
        issues.append("Список исключений неполон, содержит повторы либо неверные причины")
    return issues


def sla_check(workbook):
    rows, issue = columns(workbook, "SLA", ("device", "downtime_minutes", "limit_minutes", "breached"))
    if issue:
        return [issue]
    expected = {("A", 53, 50, True), ("B", 24, 24, False), ("C", 0, 20, False), ("D", 0, 30, False)}
    if len(rows) != len(expected) or any(type(row[3]) is not bool for row in rows) or set(rows) != expected:
        return ["Проверь обрезку по UTC-окну, объединение интервалов, устройства без простоя и строгое сравнение с лимитом"]
    return []


def verify(case_id, brief, inputs, artifact):
    if not brief.strip():
        return ["У независимого QA отсутствует утверждённое ТЗ"]
    book = load_workbook(material_reader(artifact), read_only=True, data_only=False)
    try:
        if any(cell.data_type == "f" for sheet in book for row in sheet.iter_rows() for cell in row):
            return ["В итоговом файле присутствуют исполняемые формулы"]
        try:
            if case_id == "26":
                return eia_check(book, inputs)
            if case_id == "27":
                return reconcile_check(book)
            if case_id == "28":
                return sla_check(book)
        except (KeyError, TypeError, ValueError):
            return ["Формат значений в ячейках расходится с ТЗ"]
        return ["Независимый критерий приёмки для заказа отсутствует"]
    finally:
        book.close()
