"""Deterministic transformations for the first supported order types."""
import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

from .materials import reader as material_reader

MAX_FILE_BYTES = 25_000_000
MAX_XML_BYTES = 100_000_000
MAX_ROWS = 100_000


def workbook_rows(path):
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("Книга слишком велика для локальной обработки")
    with ZipFile(material_reader(path)) as archive:
        entries = archive.infolist()
        if (len(entries) > 3000 or sum(entry.file_size for entry in entries) > MAX_XML_BYTES
                or any("externallink" in entry.filename.lower() or "vbaproject" in entry.filename.lower()
                       for entry in entries)):
            raise ValueError("Архив Excel превышает лимит или содержит внешние связи")
    workbook = load_workbook(material_reader(path), read_only=True, data_only=False, keep_links=False)
    try:
        if len(workbook.worksheets) != 1:
            raise ValueError("Эта операция поддерживает одну таблицу на одном листе")
        sheet = workbook.active
        if (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > 100:
            raise ValueError("Книга превышает допустимые размеры")
        for index, row in enumerate(sheet.iter_rows()):
            if index >= MAX_ROWS or len(row) > 100:
                raise ValueError("Фактическое содержимое книги превышает лимит")
            if any(cell.data_type == "f" for cell in row):
                raise ValueError("Книга содержит формулы. Нужна отдельная проверка правил обработки")
            yield tuple(cell.value for cell in row)
    finally:
        workbook.close()


def clean_excel(source, target):
    rows = workbook_rows(source)
    header = next(rows, ())
    if not header or any(not str(value or "").strip() for value in header):
        raise ValueError("Требуется строка с непустыми заголовками")
    seen = {}
    removed = 0
    for row in rows:
        normalized = tuple((value.strip() or None) if isinstance(value, str) else value for value in row)
        if not any(value is not None and value != "" for value in normalized) or normalized in seen:
            removed += 1
            continue
        seen[normalized] = None
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Данные")
    from openpyxl.cell import WriteOnlyCell

    def append(values):
        cells = []
        for value in values:
            cell = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                cell.data_type = "s"
            cells.append(cell)
        sheet.append(cells)

    try:
        append(header)
        for row in seen:
            append(row)
        workbook.save(target)
    finally:
        workbook.close()
    return {"rows": len(seen), "removed": removed, "columns": len(header)}


def read_csv(source, columns):
    if source.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("CSV превышает допустимый размер")
    with source.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fieldnames = reader.fieldnames or []
        if len(fieldnames) != len(set(fieldnames)) or set(columns) - set(fieldnames):
            raise ValueError("Отсутствуют обязательные столбцы или повторяются заголовки")
        for index, row in enumerate(reader):
            if index >= MAX_ROWS or None in row or any(row[column] is None for column in columns):
                raise ValueError("CSV превышает лимит или содержит строки неверной ширины")
            yield {column: (row[column] or "").strip() for column in columns}


def write_csv(target, columns, values):
    with target.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(values)


DIRECTORY_FIELDS = ("company", "website", "source_url")


def company_directory(source, target):
    found = set()
    entries = []
    skipped = 0
    for row in read_csv(source, DIRECTORY_FIELDS):
        website, citation = (urlsplit(row[key]) for key in ("website", "source_url"))
        if not row["company"] or any(
            url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
            for url in (website, citation)
        ):
            skipped += 1
            continue
        host = website.hostname.removeprefix("www.").lower()
        if host in found:
            skipped += 1
            continue
        if any(row[field].startswith(("=", "+", "-", "@", "\t", "\r")) for field in DIRECTORY_FIELDS):
            raise ValueError("Поле CSV похоже на формулу")
        found.add(host)
        entries.append(row)
    write_csv(target, DIRECTORY_FIELDS, entries)
    return {"rows": len(entries), "skipped": skipped, "sources_verified_live": False}


def kopecks(value):
    try:
        amount = Decimal(value)
        if not amount.is_finite() or abs(amount) > 100_000_000 or amount * 100 != (amount * 100).to_integral_value():
            raise ValueError
        return int(amount * 100)
    except (InvalidOperation, ValueError):
        raise ValueError("Сумма должна быть числом с максимум двумя знаками после точки") from None


def sales(source, target):
    count = 0
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE sales(category TEXT NOT NULL, kopecks INTEGER NOT NULL)")
        for row in read_csv(source, ("category", "amount")):
            category = row["category"]
            if not category or category.startswith(("=", "+", "-", "@", "\t", "\r")):
                raise ValueError("Недопустимая категория")
            db.execute("INSERT INTO sales VALUES (?,?)", (category, kopecks(row["amount"])))
            count += 1
        result = [{"category": category, "rows": rows, "amount_kopecks": total}
                  for category, rows, total in db.execute(
                      "SELECT category,count(*),sum(kopecks) FROM sales GROUP BY category ORDER BY category")]
    write_csv(target, ("category", "rows", "amount_kopecks"), result)
    return {"rows": count, "groups": len(result), "total_kopecks": sum(row["amount_kopecks"] for row in result)}
