"""Reviewed specialist tools and independent output checks for order execution."""
from collections import defaultdict
import csv
from html.parser import HTMLParser
import json
import re
from xml.etree import ElementTree as ET

from defusedxml.ElementTree import parse as safe_xml
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference

from .materials import reader as material_reader

from . import reusable_tools as base

BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"
ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,45}")
PRICE_FIELDS = ("item", "supplier", "amount")
SUMMARY = ("item", "minimum_kopecks", "maximum_kopecks", "offers")


def load_object(path):
    if path.stat().st_size > 2_000_000:
        raise ValueError("Заказ содержит слишком большой входной документ")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Входные требования должны быть JSON-объектом")
    return data


class Table(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table" and dict(attrs).get("id") == "catalog":
            self.active = True
        if self.active and tag == "tr":
            self.row = []
        if self.active and self.row is not None and tag in {"th", "td"}:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag == "table":
            self.active = False


def catalog(source, target):
    if source.stat().st_size > 2_000_000:
        raise ValueError("HTML превышает лимит")
    table = Table()
    table.feed(source.read_text(encoding="utf-8-sig"))
    if not table.rows or table.rows[0] != list(PRICE_FIELDS):
        raise ValueError("Таблица каталога не распознана")
    entries = []
    for record in table.rows[1:]:
        if len(record) != len(PRICE_FIELDS) or any(not x or x.startswith(("=", "+", "-", "@")) for x in record):
            raise ValueError("Некорректная строка каталога")
        base.kopecks(record[2])
        entries.append(dict(zip(PRICE_FIELDS, record)))
    base.write_csv(target, PRICE_FIELDS, entries)
    return {"rows": len(entries)}


def price_summary(source, target):
    import pandas as pd

    rows = list(base.read_csv(source, PRICE_FIELDS))
    if not rows:
        raise ValueError("В исходнике нет цен")
    for row in rows:
        if not row["item"] or not row["supplier"] or row["item"].startswith(("=", "+", "-", "@")):
            raise ValueError("Недопустимое наименование")
        row["kopecks"] = base.kopecks(row["amount"])
        if row["kopecks"] < 0:
            raise ValueError("Цена не может быть отрицательной")
    grouped = pd.DataFrame(rows).groupby("item", sort=True)["kopecks"].agg(["min", "max", "count"])
    grouped.columns = SUMMARY[1:]
    grouped.to_csv(target, encoding="utf-8-sig", index_label="item")
    return {"items": len(grouped), "offers": len(rows)}


def sales_chart(source, target):
    rows = list(base.read_csv(source, ("category", "amount")))
    values = defaultdict(int)
    for row in rows:
        values[row["category"]] += base.kopecks(row["amount"])
    if not values or any(not label or label.startswith(("=", "+", "-", "@")) for label in values):
        raise ValueError("Некорректные категории")
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Продажи"
    sheet.append(["Категория", "Продажи, ₽"])
    for label, amount in sorted(values.items()):
        sheet.append([label, amount / 100])
        sheet.cell(sheet.max_row, 2).number_format = "0.00"
    chart = BarChart()
    chart.type = "col"
    chart.title = "Продажи по категориям"
    chart.y_axis.title = "Рубли"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=sheet.max_row), titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=sheet.max_row))
    sheet.add_chart(chart, "D2")
    wb.save(target)
    wb.close()
    return {"categories": len(values), "rows": len(rows)}


def graph(data):
    nodes = data["nodes"]
    if not isinstance(nodes, dict) or not nodes or any(not ID.fullmatch(key) for key in nodes):
        raise ValueError("Недопустимые идентификаторы узлов")
    edges = [tuple(edge) for edge in data["edges"]]
    if len(edges) != len(set(edges)) or any(len(edge) != 2 or any(n not in nodes for n in edge) for edge in edges):
        raise ValueError("Некорректные переходы или связи")
    return nodes, edges


def bpmn(source, target):
    data = load_object(source)
    nodes, edges = graph(data)
    if (list(nodes.values()).count("start") != 1 or list(nodes.values()).count("end") != 1
            or any(value not in {"start", "end", "task"} for value in nodes.values())):
        raise ValueError("Ожидается один старт, один конец и задачи")
    ET.register_namespace("bpmn", BPMN)
    q = lambda tag: f"{{{BPMN}}}{tag}"
    definitions = ET.Element(q("definitions"), {"targetNamespace": "urn:kwork-agency:demo"})
    process = ET.SubElement(definitions, q("process"), {"id": "SandboxProcess", "isExecutable": "false"})
    tag = {"start": "startEvent", "end": "endEvent", "task": "task"}
    for key, kind in nodes.items():
        ET.SubElement(process, q(tag[kind]), {"id": key, "name": key.replace("_", " ")})
    for index, (left, right) in enumerate(edges, 1):
        ET.SubElement(process, q("sequenceFlow"), {"id": f"flow{index}", "sourceRef": left, "targetRef": right})
    ET.indent(definitions)
    ET.ElementTree(definitions).write(target, encoding="utf-8", xml_declaration=True)
    return {"nodes": len(nodes), "edges": len(edges)}


def erd(source, target):
    data = load_object(source)
    nodes, edges = graph(data)
    lines = ["erDiagram"]
    for table, attributes in nodes.items():
        if not isinstance(attributes, list) or not attributes or any(not ID.fullmatch(attr) for attr in attributes):
            raise ValueError("Недопустимые поля диаграммы")
        lines += [f"    {table} {{", *[f"        string {field}" for field in attributes], "    }"]
    lines.extend(f'    {left} ||--o{{ {right} : "references"' for left, right in edges)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"entities": len(nodes), "relations": len(edges)}


def api_document(source, target):
    data = load_object(source)
    paths = {}
    for endpoint in data["endpoints"]:
        route, method = endpoint["path"], endpoint["method"].lower()
        if not re.fullmatch(r"/[A-Za-z0-9_/{}/-]+", route) or method not in {"get", "post", "patch", "delete"}:
            raise ValueError("Неверный путь или HTTP-метод")
        operations = paths.setdefault(route, {})
        if method in operations:
            raise ValueError("Дублирующее описание операции")
        status = {int(code) for code in endpoint["status"]}
        if not status or any(code < 100 or code > 599 for code in status):
            raise ValueError("Недопустимый статус HTTP")
        from http import HTTPStatus
        responses = {str(code): {"description": HTTPStatus(code).phrase if code in HTTPStatus._value2member_map_ else f"HTTP {code}"}
                     for code in sorted(status)}
        variables = re.findall(r"\{([A-Za-z_]\w*)\}", route)
        operation = {"summary": endpoint["summary"], "responses": responses}
        if variables:
            operation["parameters"] = [{"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
                                       for name in dict.fromkeys(variables)]
        operations[method] = operation
    target.write_text(json.dumps({"openapi": "3.1.0", "info": {"title": data["title"], "version": "1.0.0"},
                                  "paths": paths}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"operations": sum(map(len, paths.values()))}


def system_review(source, target):
    data = load_object(source)
    rows = data["requirements"]
    if not rows:
        raise ValueError("Требования отсутствуют")
    identifiers = [row["id"] for row in rows]
    if len(identifiers) != len(set(identifiers)) or any(not ID.fullmatch(key) for key in identifiers):
        raise ValueError("Пустой или повторяющийся ID требований")

    def cell(value):
        return " ".join(str(value).split()).replace("|", "&#124;")

    lines = ["# Матрица требований", "", "| ID | Требование | Критерий приёмки |",
             "|---|---|---|"]
    for row in rows:
        lines.append("| " + " | ".join(cell(row[key]) for key in ("id", "requirement", "acceptance")) + " |")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"requirements": len(rows)}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def independent(kind, source, output, _metrics):
    if kind == "catalog_html":
        raw = source.read_text(encoding="utf-8-sig")
        rows = list(base.read_csv(output, PRICE_FIELDS))
        # With the documented single marked table, independently count complete data rows.
        table = re.search(r'<table\b[^>]*\bid="catalog"[^>]*>(.*?)</table>', raw, re.I | re.S)
        require(table and rows and len(rows) == len(re.findall(r"<tr\b", table[1], re.I)) - 1
                and all(base.kopecks(row["amount"]) >= 0 and row["item"] and row["supplier"] for row in rows),
                "Каталог неполный, содержит пустые поля или некорректные цены")
    elif kind == "price_summary":
        expected = defaultdict(list)
        for row in base.read_csv(source, PRICE_FIELDS):
            expected[row["item"]].append(base.kopecks(row["amount"]))
        rows = list(base.read_csv(output, SUMMARY))
        actual = {row["item"]: tuple(int(row[key]) for key in SUMMARY[1:]) for row in rows}
        require(len(rows) == len(actual) and actual == {key: (min(p), max(p), len(p)) for key, p in expected.items()},
                "Цены не совпадают с независимым расчётом")
    elif kind == "sales_chart":
        from zipfile import ZipFile
        expected = defaultdict(int)
        for row in base.read_csv(source, ("category", "amount")):
            expected[row["category"]] += base.kopecks(row["amount"])
        rows = list(base.workbook_rows(output))
        actual = {category: base.kopecks(str(amount)) for category, amount in rows[1:]}
        with ZipFile(material_reader(output)) as archive:
            require(any(name.startswith("xl/charts/chart") for name in archive.namelist())
                    and len(rows) - 1 == len(actual) and actual == expected, "Таблица или диаграмма не прошла сверку")
    elif kind in {"bpmn", "erd"}:
        nodes, edges = graph(load_object(source))
        if kind == "bpmn":
            process = safe_xml(material_reader(output)).getroot().find(f"{{{BPMN}}}process")
            require(process is not None, "В BPMN отсутствует процесс")
            kinds = {"start": "startEvent", "end": "endEvent", "task": "task"}
            actual_nodes = {node.get("id"): node.tag.split("}")[-1] for node in process if node.tag != f"{{{BPMN}}}sequenceFlow"}
            actual_edges = [(row.get("sourceRef"), row.get("targetRef")) for row in process.findall(f"{{{BPMN}}}sequenceFlow")]
            require(actual_nodes == {key: kinds[kind] for key, kind in nodes.items()} and actual_edges == edges,
                    "BPMN не покрывает все узлы и переходы")
            start = next(key for key, kind in nodes.items() if kind == "start")
            reached = {start}
            for _ in nodes:
                reached |= {right for left, right in edges if left in reached}
            require(reached == nodes.keys(), "В BPMN есть недостижимые шаги")
        else:
            text = output.read_text(encoding="utf-8")
            for key, fields in nodes.items():
                block = re.search(rf"(?m)^    {key} \{{\n(.*?)^    \}}", text, re.S)
                require(block and re.findall(r"(?m)^        string (\w+)$", block[1]) == fields, "ERD теряет поля")
            require(re.findall(r"(?m)^    (\w+) \|\|--o\{ (\w+) :", text) == edges, "ERD теряет связи")
    elif kind == "api_docs":
        source_data = load_object(source)
        output_data = load_object(output)
        actual = {(path, method): sorted(operation["responses"]) for path, ops in output_data["paths"].items()
                  for method, operation in ops.items()}
        require(output_data["openapi"] == "3.1.0" and actual == {
            (item["path"], item["method"].lower()): sorted(map(str, item["status"])) for item in source_data["endpoints"]
        }, "OpenAPI пропускает операции или ошибки")
    else:
        rows = load_object(source)["requirements"]
        text = output.read_text(encoding="utf-8")
        require(all(re.search(rf"(?m)^\| {row['id']} \| .+ \| .+ \|$", text) for row in rows),
                "Матрица пропускает требования")


JOBS = {
    "catalog_html": (catalog, "catalog.csv", ".html"),
    "price_summary": (price_summary, "price_summary.csv", ".csv"),
    "sales_chart": (sales_chart, "sales_chart.xlsx", ".csv"),
    "bpmn": (bpmn, "process.bpmn", ".json"),
    "erd": (erd, "model.mmd", ".json"),
    "api_docs": (api_document, "openapi.json", ".json"),
    "system_review": (system_review, "requirements.md", ".json"),
}
