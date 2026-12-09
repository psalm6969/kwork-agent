"""Isolated local order jobs with independent checks and explicit delivery preparation."""
from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit
from zipfile import BadZipFile

from . import reusable_tools as tools
from . import specialists
from .store import now


class OrderError(RuntimeError):
    pass


@dataclass(frozen=True)
class OrderResult:
    order_id: str
    status: str
    artifact: Path | None
    qa_report: Path | None
    message: str


DIRECTORIES = ("input", "scripts", "output", "qa", "logs", "delivery")
JOBS = {
    "company_directory": (tools.company_directory, "companies.csv", ".csv"),
    "clean_excel": (tools.clean_excel, "clean.xlsx", ".xlsx"),
    "sales_summary": (tools.sales, "summary.csv", ".csv"),
    **specialists.JOBS,
}
ROLES = {"company_directory": "Research", "catalog_html": "Developer", "sales_chart": "BI",
         "system_review": "System Analyst", "bpmn": "System Analyst", "erd": "System Analyst",
         "api_docs": "System Analyst"}
_ORDER_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class OrderExecutor:
    def __init__(self, root, store=None):
        self.root = Path(root).resolve()
        self.store = store

    def workspace(self, order_id):
        if not _ORDER_ID.fullmatch(order_id) or order_id.upper().split(".")[0] in {
            "CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]
        }:
            raise OrderError("Недопустимый ID заказа")
        directory = self.root / order_id
        if directory.resolve() != directory:
            raise OrderError("Рабочая папка заказа не должна быть ссылкой")
        return directory

    def uses_intelligence(self, order_id):
        directory = self.workspace(order_id)
        path = self.confined(directory / "requirements.json", directory)
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(spec, dict) and spec.get("kind") in {"intelligent", "intelligent_bi", "intelligent_system"}

    def required_roles(self, order_id):
        directory = self.workspace(order_id)
        try:
            spec = json.loads(self.confined(directory / "requirements.json", directory).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ("Data", "QA")
        return (ROLES.get(spec.get("kind"), "Data"), "QA") if isinstance(spec, dict) else ("Data", "QA")

    @staticmethod
    def confined(path, directory):
        if path.resolve().parent != directory or path.is_symlink() or directory.resolve() != directory:
            raise OrderError("Путь выходит за пределы папки заказа")
        return path

    def create(self, order_id, task, requirements, *, replaces=None):
        directory = self.workspace(order_id)
        if not self.store:
            return self._create_files(directory, task, requirements)
        with self.store.connection(immediate=True) as db:
            settings = self.store._settings(db)
            if replaces:
                result = db.execute("""UPDATE orders SET status='superseded',updated_at=? WHERE id=?
                    AND status IN ('planned','waiting_quota','qa_passed','ready_manual_delivery','delivered','needs_review','expired','unsupported','revision_required')""", (now(), replaces))
                if result.rowcount != 1:
                    raise OrderError("Предыдущая версия заказа ещё исполняется или требует сверки")
                db.execute("""UPDATE tasks SET state='cancelled' WHERE kind='order' AND state IN ('pending','held')
                    AND json_extract(payload,'$.order_id')=?""", (replaces,))
            if self.store.active_count(db) >= self.store.active_limit(settings):
                raise OrderError("Достигнут предел активных заказов")
            self._create_files(directory, task, requirements)
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?)",
                       (order_id, "planned", requirements.get("deadline"),
                        task.splitlines()[0][:200] if task else order_id, now()))
        return directory

    @staticmethod
    def _create_files(directory, task, requirements):
        directory.mkdir(parents=True)
        for name in DIRECTORIES:
            (directory / name).mkdir()
        (directory / "task.md").write_text(task, encoding="utf-8", newline="")
        (directory / "requirements.json").write_text(json.dumps(requirements, ensure_ascii=False), encoding="utf-8")
        (directory / "plan.md").write_text(
            "1. Проверить входной файл.\n2. Запустить утверждённое преобразование.\n"
            "3. Независимо сверить выход.\n4. Подготовить результат после проверки владельцем.\n", encoding="utf-8",
        )
        return directory

    def run(self, order_id):
        directory = self.workspace(order_id)
        report = self.confined(directory / "qa/result.json", directory / "qa")
        if report.exists():
            report.unlink()
        try:
            requirements = self.confined(directory / "requirements.json", directory)
            brief = self.confined(directory / "task.md", directory)
            spec = json.loads(requirements.read_text(encoding="utf-8"))
            if overdue(spec):
                return self.result(order_id, "expired", None, None, "Срок заказа истёк")
            job = JOBS.get(spec.get("kind"))
            if job is None:
                return self.result(order_id, "unsupported", None, None, "Для этого формата требуется ручное выполнение")
            transform, name, extension = job
            filename = spec.get("source")
            if not isinstance(filename, str) or not re.fullmatch(r"[\w .-]{1,120}", filename) or Path(filename).suffix.lower() != extension:
                raise OrderError("Ожидалось имя файла соответствующего входного формата")
            source = self.confined(directory / "input" / filename, directory / "input")
            if not source.is_file():
                raise OrderError("Входной файл отсутствует")
            output = self.confined(directory / "output" / name, directory / "output")
            partial = self.confined(output.with_name(f".partial{output.suffix}"), output.parent)
            snapshot = {"input_hash": digest(source), "brief_hash": digest(brief), "requirements_hash": digest(requirements)}
            with self.role(ROLES.get(spec["kind"], "Data"), order_id):
                measured = transform(source, partial)
            with self.role("QA", order_id):
                validate(spec["kind"], source, partial, measured)
            if snapshot != {"input_hash": digest(source), "brief_hash": digest(brief), "requirements_hash": digest(requirements)}:
                raise OrderError("Исходник или ТЗ изменились во время обработки")
            partial.replace(output)
            report.write_text(json.dumps({"status": "qa_passed", "file": name, "sha256": digest(output),
                                           "input": filename, **snapshot, "metrics": measured}, ensure_ascii=False),
                              encoding="utf-8")
            if self.store:
                self.store.write("INSERT OR REPLACE INTO files VALUES(?,?,?)", (order_id, name, "qa_passed"))
            message = ("Локальная проверка пройдена. Актуальность источников нужно проверить вручную."
                       if spec["kind"] == "company_directory" else "Структура и результат прошли локальную сверку.")
            return self.result(order_id, "qa_passed", output, report, message)
        except (OSError, ValueError, BadZipFile, OrderError, TypeError, AttributeError, KeyError, ImportError) as exc:
            return self.result(order_id, "needs_review", None, None, str(exc)[:200])

    @contextmanager
    def role(self, name, order_id):
        if self.store:
            self.store.write("INSERT OR REPLACE INTO agents VALUES(?,?,?)", (name, "running", now()))
            self.store.event("Агент начал задачу", f"{order_id}: {name}")
        try:
            yield
        except BaseException:
            if self.store:
                self.store.write("UPDATE agents SET status='failed',updated_at=? WHERE name=?", (now(), name))
            raise
        else:
            if self.store:
                self.store.write("UPDATE agents SET status='idle',updated_at=? WHERE name=?", (now(), name))
                self.store.event("Агент закончил задачу", f"{order_id}: {name}")

    def result(self, order_id, status, artifact, report, message):
        if self.store:
            saved = self.store.write("""UPDATE orders SET status=?,updated_at=? WHERE id=?
                AND status NOT IN ('superseded','revision_required')""", (status, now(), order_id))
            if not saved and self.store.query("SELECT 1 FROM orders WHERE id=?", (order_id,)):
                return OrderResult(order_id, "revision_required", None, None, "Версия заказа заменена")
            self.store.event("Состояние заказа", f"{order_id}: {status}")
        return OrderResult(order_id, status, artifact, report, message)

    def verified_delivery(self, order_id):
        if self.store and self.store.query("SELECT 1 FROM orders WHERE id=? AND status IN ('superseded','revision_required')", (order_id,)):
            raise OrderError("QA больше не действует для этой версии заказа")
        directory = self.workspace(order_id)
        try:
            report = json.loads(self.confined(directory / "qa/result.json", directory / "qa").read_text(encoding="utf-8"))
            output = self.confined(directory / "output" / report["file"], directory / "output")
            if report["status"] != "qa_passed" or digest(output) != report["sha256"]:
                raise OrderError("Артефакт изменился после QA")
            requirements = self.confined(directory / "requirements.json", directory)
            if overdue(json.loads(requirements.read_text(encoding="utf-8"))):
                raise OrderError("Срок заказа истёк")
            brief = self.confined(directory / "task.md", directory)
            if digest(requirements) != report["requirements_hash"] or digest(brief) != report["brief_hash"]:
                raise OrderError("Исходник или ТЗ изменились после QA")
            inputs = report["inputs"] if "inputs" in report else {"input/" + report["input"]: report["input_hash"]}
            for relative, checksum in inputs.items():
                subdir, name = relative.split("/", 1)
                if subdir not in {"input", "sources"} or digest(self.confined(directory / subdir / name, directory / subdir)) != checksum:
                    raise OrderError("Исходник или ТЗ изменились после QA")
        except (OSError, ValueError, KeyError, TypeError):
            raise OrderError("Подтверждённый отчёт QA или файл отсутствует") from None
        return output

    def prepare_delivery(self, order_id, *, approved=False):
        if not approved:
            raise OrderError("Подготовка выдачи требует подтверждения владельца")
        output = self.verified_delivery(order_id)
        directory = self.workspace(order_id) / "delivery"
        destination = self.confined(directory / output.name, directory)
        shutil.copyfile(output, destination)
        if self.store:
            self.store.write("UPDATE orders SET status='ready_manual_delivery',updated_at=? WHERE id=?", (now(), order_id))
        return destination


def overdue(spec):
    value = spec.get("deadline")
    if not value:
        return False
    deadline = datetime.fromisoformat(value)
    if deadline.tzinfo is None:
        if len(value) == 10:
            return deadline.date() < datetime.now(timezone.utc).date()
        deadline = deadline.replace(tzinfo=timezone.utc)
    return deadline < datetime.now(timezone.utc)


def validate(kind, source, output, metrics):
    if kind in specialists.JOBS:
        specialists.independent(kind, source, output, metrics)
    elif kind == "clean_excel":
        rows = list(tools.workbook_rows(output))
        original = list(tools.workbook_rows(source))
        expected = {}
        for row in original[1:]:
            normalized = tuple((value.strip() or None) if isinstance(value, str) else value for value in row)
            if any(value is not None and value != "" for value in normalized):
                expected[normalized] = None
        padded = [row + (None,) * (len(original[0]) - len(row)) for row in rows[1:]]
        if not rows or rows[0] != original[0] or padded != list(expected) or metrics["rows"] != len(expected):
            raise OrderError("Листы не прошли сверку заголовка и уникальных строк")
    elif kind == "company_directory":
        rows = list(tools.read_csv(output, tools.DIRECTORY_FIELDS))
        sources = list(tools.read_csv(source, tools.DIRECTORY_FIELDS))
        expected = {}
        for item in sources:
            website, citation = (urlsplit(item[field]) for field in ("website", "source_url"))
            if item["company"] and all(url.scheme in {"http", "https"} and url.hostname and not url.username
                                       and not url.password for url in (website, citation)):
                expected.setdefault(website.hostname.removeprefix("www.").casefold(), item)
        if not rows or rows != list(expected.values()) or len(rows) != metrics["rows"]:
            raise OrderError("Не подтверждены полнота справочника, ссылки или отсутствие дублей")
    else:
        aggregate = {}
        for row in tools.read_csv(source, ("category", "amount")):
            count, total = aggregate.get(row["category"], (0, 0))
            aggregate[row["category"]] = (count + 1, total + tools.kopecks(row["amount"]))
        values = list(tools.read_csv(output, ("category", "rows", "amount_kopecks")))
        actual = {row["category"]: (int(row["rows"]), int(row["amount_kopecks"])) for row in values}
        if not values or len(values) != len(actual) or aggregate != actual:
            raise OrderError("Итоги SQL расходятся с независимым расчётом Python")
