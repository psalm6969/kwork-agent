"""Deterministic checks for declared order contracts and bounded QA evidence."""
from decimal import Decimal, InvalidOperation
import re

from openpyxl import load_workbook

from .materials import reader as material_reader
from .privacy import excerpt, table_context


def inspect_artifact(path, contract):
    """Return independent defects and a preview for an optional semantic review."""
    if not isinstance(contract, dict) or set(contract) - {"sheets", "sections"}:
        raise ValueError("Неподдерживаемый контракт QA")
    if path.suffix == ".md":
        if "sheets" in contract:
            raise ValueError("Контракт листов неприменим к документу")
        text = path.read_text(encoding="utf-8")
        headings = {match.strip() for match in re.findall(r"^#{1,6}\s+(.+)$", text, re.M)}
        issues = [f"Отсутствует раздел {title}" for title in contract.get("sections", []) if title not in headings]
        return issues if text.strip() else ["Документ пуст"], {"text": excerpt(text, 12000), "truncated": len(text) > 12000}
    if "sections" in contract:
        raise ValueError("Контракт разделов неприменим к книге")
    expected = contract.get("sheets", {})
    if not isinstance(expected, dict):
        raise ValueError("Некорректный контракт таблиц")
    book = load_workbook(material_reader(path), read_only=True, data_only=False, keep_links=False)
    issues, preview = [], {}
    try:
        for key in expected.keys() - set(book.sheetnames):
            issues.append(f"Отсутствует лист {key}")
        for sheet in book:
            checks = expected.get(sheet.title, {})
            if not isinstance(checks, dict) or checks.keys() - {"header", "min_rows", "unique", "totals"}:
                raise ValueError("Некорректные проверки листа")
            entries = []
            for row in sheet.iter_rows():
                if any(cell.data_type == "f" for cell in row):
                    issues.append(f"На листе {sheet.title} обнаружена формула")
                entries.append([cell.value for cell in row])
            header, *rows = entries or [[]]
            if not entries or not any(value is not None for value in header):
                issues.append(f"Лист {sheet.title} пуст")
            if isinstance(checks.get("header"), list) and header != checks["header"]:
                issues.append(f"Заголовок листа {sheet.title} отличается от ТЗ")
            if len(rows) < checks.get("min_rows", 0):
                issues.append(f"На листе {sheet.title} недостаточно строк")
            for column in checks.get("unique", []):
                if column not in header:
                    issues.append(f"На листе {sheet.title} отсутствует ключ {column}")
                    continue
                values = [row[header.index(column)] for row in rows]
                if None in values or len(set(values)) != len(values):
                    issues.append(f"В ключе {column} есть пустые значения или дубликаты")
            for column, total in checks.get("totals", {}).items():
                try:
                    position = header.index(column)
                    observed = sum(Decimal(str(row[position])) for row in rows)
                    if observed != Decimal(str(total)):
                        issues.append(f"Итог {column} расходится с контрольной суммой")
                except (ValueError, InvalidOperation, IndexError):
                    issues.append(f"Итог {column} невозможно проверить")
            preview[sheet.title] = {"rows": len(rows), "sample": table_context(entries)[:12], "truncated": len(entries) > 12}
    finally:
        book.close()
    return list(dict.fromkeys(issues)), preview
