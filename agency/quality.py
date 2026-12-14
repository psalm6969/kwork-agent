"""Deterministic checks for declared order contracts and bounded QA evidence."""
import json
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
    remaining = 48000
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
            clean = table_context(entries)
            full = isinstance(clean, list) and len(json.dumps(clean, ensure_ascii=False)) <= remaining
            shown = clean if full else clean[:12]
            remaining = max(0, remaining - len(json.dumps(shown, ensure_ascii=False)))
            preview[sheet.title] = {"rows": len(rows), "sample": shown, "truncated": not full}
    finally:
        book.close()
    return list(dict.fromkeys(issues)), preview



def reconcile_tables(sources, workbook):
    """Evidence only. Compare complete, sanitised JSON record groups to actual workbook cells."""
    from collections import Counter, defaultdict

    facts = []
    for filename, source in sources.items():
        if (not filename.endswith(".json") or not isinstance(source, dict)
                or source.get("truncated") or not isinstance(source.get("content"), str)):
            continue
        try:
            document = json.loads(source["content"])
        except ValueError:
            continue
        groups = defaultdict(list)

        def walk(value, path, parent):
            if isinstance(value, dict):
                record = dict(parent)
                nested = []
                def flatten(item):
                    for key, field in item.items():
                        if isinstance(field, dict):
                            flatten(field)
                        elif isinstance(field, list):
                            nested.append((key, field))
                        elif key in record and record[key] != field:
                            record[key] = None  # ambiguous, never assume a match
                        else:
                            record[key] = field
                flatten(value)
                groups[path].append(record)
                for key, children in nested:
                    walk(children, path + "." + key, record)
            elif isinstance(value, list):
                for entry in value:
                    walk(entry, path + "[]", parent)

        walk(document, "$", {})
        for sheet, details in workbook.items():
            sample = details.get("sample")
            if details.get("truncated") or not isinstance(sample, list) or len(sample) < 2:
                continue
            header = sample[0]
            if not all(isinstance(row, list) and len(row)==len(header) for row in sample):
                continue
            observed = Counter(tuple(row) for row in sample[1:])
            stats = {"sheet": sheet, "input": filename, "rows": len(sample)-1,
                     "duplicate_counts": {k: len(sample)-1-len({row[i] for row in sample[1:]})
                                          for i,k in enumerate(header)}, "comparisons": []}
            for path, records in groups.items():
                common = set.intersection(*(set(record) for record in records))
                mappings = {k:k for k in header if k in common}
                if not mappings and len(header)==1 and len(observed)==1:
                    keys = [k for k in common if any((r[k],) in observed for r in records)]
                    if len(keys)==1:
                        mappings[header[0]]=keys[0]
                if len(mappings) != len(header):
                    continue
                def compare(subset, predicate):
                    projected = Counter(tuple(r[mappings[k]] for k in header) for r in subset)
                    stats["comparisons"].append({"path":path, "columns":mappings, "condition":predicate,
                        "input_rows":len(records), "selected":len(subset),
                        "repeated_in_selection":{k:len(subset)-len({r[mappings[k]] for r in subset}) for k in header},
                        "absent_from_output":sum((projected-observed).values()),
                        "extra_or_changed":sum((observed-projected).values())})
                compare(records, None)
                for field in sorted(common - set(header)):
                    counts = Counter(r[field] for r in records)
                    if len(counts) <= 10 and all(isinstance(k,(str,int)) and len(str(k))<=48 for k in counts):
                        for value in counts:
                            compare([r for r in records if r[field]==value], {field:value})
                    if len(stats["comparisons"])>=32:
                        break
            facts.append(stats)
    return facts


def workbook_values(file):
    """Read bounded literal data only. Used for synthetic inputs and generated reports."""
    from zipfile import ZipFile
    with ZipFile(material_reader(file)) as z:
        if len(z.infolist()) > 128 or sum(t.file_size for t in z.infolist()) > 16_000_000:
            raise ValueError("Книга превышает бюджет чтения")
    book = load_workbook(material_reader(file), read_only=True, data_only=False, keep_links=False)
    data, remaining = {}, 100000
    try:
        for sheet in book:
            if (sheet.max_column or 0) > 60 or (sheet.max_row or 0) > 20001:
                raise ValueError("Превышен размер листа")
            rows = data[sheet.title] = []
            for row in sheet:
                remaining -= len(row)
                if remaining < 0 or len(rows) >= 20001 or any(c.data_type in ("f","e") for c in row):
                    raise ValueError("Нужны ограниченные табличные данные без формул и ошибок")
                rows.append([c.value for c in row])
    finally:
        book.close()
    return data


def compare_calculation(expected, actual):
    """No generated verdicts. Compare independently calculated cells with the saved workbook."""
    from collections import Counter
    def keys(rows):
        return Counter(json.dumps(row, ensure_ascii=False, allow_nan=False) for row in rows)
    if not isinstance(expected, dict) or not expected or set(expected) != set(actual):
        raise ValueError("Независимый расчёт и книга расходятся по составу листов")
    checks = {}
    for name, rows in actual.items():
        ref = expected[name]
        if not rows or not isinstance(ref, list) or not ref or not all(isinstance(r,list) for r in ref):
            raise ValueError("Нет сопоставимых строк")
        want, got = keys(ref[1:]), keys(rows[1:])
        checks[name] = {"header_match":rows[0]==ref[0], "rows":len(rows)-1,
                        "missing":sum((want-got).values()), "extra":sum((got-want).values()),
                        "order_match":rows==ref}
        if want != got and len(rows)==len(ref) and rows[0]==ref[0] and all(
                len(r)==len(rows[0]) for r in rows+ref):
            checks[name]["different_columns"] = [str(label) for i,label in enumerate(rows[0])
                if keys([[r[i]] for r in rows[1:]]) != keys([[r[i]] for r in ref[1:]])]
            def normalized(data):
                return keys([[x.strip().upper() if isinstance(x,str) else x for x in r] for r in data[1:]])
            checks[name]["only_case_or_padding"] = normalized(rows)==normalized(ref)
    return checks


def package_evidence(file):
    """Inspect the XML of a generated artifact, not the generator's configuration."""
    from zipfile import ZipFile, ZIP_STORED
    from xml.etree.ElementTree import iterparse
    from collections import Counter
    types = Counter()
    with ZipFile(material_reader(file)) as archive:
        plain = all(t.compress_type == ZIP_STORED for t in archive.infolist())
        for entry in archive.namelist():
            if not re.fullmatch(r"xl/worksheets/sheet[0-9]+[.]xml",entry):
                continue
            with archive.open(entry) as source:
                for _, node in iterparse(source):
                    if node.tag.rsplit("}",1)[-1]=="c":
                        types[node.get("t","n")] += 1
                    node.clear()
    return {"uncompressed":plain, "xml_cell_types":dict(types)}


def implementation_evidence(source, expected):
    """Tie static review to the exact WASI program, without executing code on the host."""
    from hashlib import sha256
    import ast
    digest = sha256(source.encode("utf-8")).hexdigest()
    if digest != expected:
        raise ValueError("Хеш программы отличается от записи исполнения")
    tree = ast.parse(source)
    # Export structural data flow only. Never include arbitrary literals, comments or source lines.
    def trace(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Constant):
            return type(node.value).__name__
        if isinstance(node, ast.Attribute):
            return trace(node.value) + "." + node.attr
        if isinstance(node, ast.Subscript):
            return "index(" + trace(node.value) + "," + trace(node.slice) + ")"
        if isinstance(node, ast.Call):
            return trace(node.func)+"("+",".join(trace(a) for a in node.args)+")"
        if isinstance(node, ast.Compare):
            return trace(node.left)+" "+" ".join(type(op).__name__+" "+trace(v)
                for op,v in zip(node.ops,node.comparators))
        return type(node).__name__+"("+",".join(trace(x) for x in ast.iter_child_nodes(node)
                                                if not isinstance(x, ast.expr_context))+")"
    operations = []
    for node in sorted(ast.walk(tree),key=lambda v:getattr(v,"lineno",0)):
        if isinstance(node, ast.FunctionDef):
            line = "function "+node.name+"("+",".join(a.arg for a in node.args.args)+")"
        elif isinstance(node, (ast.Assign,ast.AnnAssign,ast.AugAssign,ast.Compare,ast.Return)):
            line = trace(node)
        elif isinstance(node, (ast.For,ast.If)):
            line = ("for "+trace(node.target)+" in "+trace(node.iter) if isinstance(node,ast.For)
                    else "if "+trace(node.test))
        else:
            continue
        operations.append([node.lineno,node.col_offset,line])
    return {"sha256":digest, "ast_operations":operations[:300], "truncated":len(operations)>300}


def prior_workbook(directory, checksum):
    """Bind a revision to the actual previously delivered workbook and the program that generated it."""
    from .materials import Material
    def read(name):
        p = directory / name
        if p.resolve()!=p or p.stat().st_size > 16000000:
            raise ValueError("Недопустимый файл предыдущей версии")
        return p.read_bytes()
    result = json.loads(read("qa/result.json"))
    report = Material("report.xlsx", read("output/report.xlsx"))
    if result["status"]!="qa_passed" or report.checksum!=checksum or result["sha256"]!=checksum:
        raise ValueError("Сверка предыдущей версии не прошла")
    turn = int(result["metrics"]["attempts"])
    program = read(f"scripts/tool-v{turn}.py").decode("utf8")
    implementation = implementation_evidence(program, result["execution"]["script_sha256"])
    return {"sha256":checksum, "sheets":workbook_values(report), "implementation":implementation}
