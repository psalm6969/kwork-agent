"""Isolated local order jobs with independent checks and explicit delivery preparation."""
from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from stat import S_ISREG
from io import BytesIO
from urllib.parse import urlsplit
from zipfile import BadZipFile

from . import reusable_tools as tools
from . import specialists
from .materials import Material, OutputBuffer, order_lock, publish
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


def read_brief_snapshot(brief_path, spec_path):
    brief = brief_path.read_bytes()
    spec = spec_path.read_bytes()
    hashes = {"brief_hash": hashlib.sha256(brief).hexdigest(), "requirements_hash": hashlib.sha256(spec).hexdigest()}
    return brief.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"), json.loads(spec.decode("utf-8")), hashes


class OrderInputs:
    """A single immutable value per input, from hashing through QA."""

    def __init__(self, directory):
        self.directory = directory
        self._stamps = {}
        self._values = {}
        self.hashes = {}

    @staticmethod
    def _stamp(info):
        if not S_ISREG(info.st_mode):
            raise OrderError("Вход заказа должен быть обычным файлом")
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def capture(self, source, *, expected=None):
        relative = source.relative_to(self.directory).as_posix()
        if relative not in self.hashes:
            if source.resolve() != source:
                raise OrderError("Вход заказа не должен быть ссылкой")
            stamp = self._stamp(source.lstat())
            if stamp[2] > tools.MAX_FILE_BYTES:
                raise OrderError("Превышен лимит размера файла")
            with source.open("rb") as data, BytesIO() as copy:
                opened = self._stamp(os.fstat(data.fileno()))
                shutil.copyfileobj(data, copy)
                self._values[relative] = Material(source.name, copy.getvalue())
                if self._stamp(os.fstat(data.fileno())) != opened or opened[:3] != stamp[:3]:
                    raise OrderError("Входы изменились при создании снимка")
            if self._stamp(source.lstat()) != stamp:
                raise OrderError("Входы изменились при создании снимка")
            self._stamps[relative] = stamp
            self.hashes[relative] = self._values[relative].checksum
        if expected is not None and self.hashes[relative] != expected:
            raise OrderError("Снимок источника изменён")
        return self._values[relative]

    def verify(self, *, compare_original_bytes=False):
        for relative, checksum in self.hashes.items():
            source = self.directory / relative
            if (source.resolve() != source or self._stamp(source.lstat()) != self._stamps[relative]
                    or (compare_original_bytes and (digest(source) != checksum
                                                    or self._stamp(source.lstat()) != self._stamps[relative]))):
                raise OrderError("Входы или ТЗ изменились во время обработки")


class OrderExecutor:
    def __init__(self, root, store=None):
        self.project_checks = {}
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
        return isinstance(spec, dict) and spec.get("kind") in {"intelligent", "intelligent_bi", "intelligent_system", "technical_project"}

    def required_roles(self, order_id):
        directory = self.workspace(order_id)
        try:
            spec = json.loads(self.confined(directory / "requirements.json", directory).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ("Data", "QA")
        if isinstance(spec, dict) and spec.get("kind") == "technical_project":
            return ("Project Manager", "Developer", "QA")
        return (ROLES.get(spec.get("kind"), "Data"), "QA") if isinstance(spec, dict) else ("Data", "QA")

    @staticmethod
    def confined(path, directory):
        if path.resolve().parent != directory or path.is_symlink() or directory.resolve() != directory:
            raise OrderError("Путь выходит за пределы папки заказа")
        return path

    def create(self, order_id, task, requirements, *, replaces=None, resume=False):
        directory = self.workspace(order_id)
        if resume and (not self.store or not self.store.simulation):
            raise OrderError("Восстановление рабочей папки доступно только в Sandbox")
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
            self._create_files(directory, task, requirements, resume=resume)
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?)",
                       (order_id, "planned", requirements.get("deadline"),
                        task.splitlines()[0][:200] if task else order_id, now()))
        return directory

    @staticmethod
    def _create_files(directory, task, requirements, *, resume=False):
        contents = {
            "task.md": task,
            "requirements.json": json.dumps(requirements, ensure_ascii=False),
            "plan.md": "1. Проверить входной файл.\n2. Запустить утверждённое преобразование.\n"
                       "3. Независимо сверить выход.\n4. Подготовить результат после проверки владельцем.\n",
        }
        if resume and directory.exists():
            # Only adopt an uncommitted, still empty workspace of the same order.
            for child in directory.iterdir():
                if child.resolve() != child:
                    raise OrderError("Недопустимая ссылка в рабочей папке")
                if child.name in DIRECTORIES:
                    if not child.is_dir() or any(child.iterdir()):
                        raise OrderError("В рабочей папке есть несогласованные материалы")
                elif child.name not in contents or not child.is_file() or child.read_text(encoding="utf8") != contents[child.name]:
                    raise OrderError("Незавершённая рабочая папка требует сверки")
        directory.mkdir(parents=True, exist_ok=resume)
        for name in DIRECTORIES:
            (directory / name).mkdir(exist_ok=resume)
        for name, content in contents.items():
            path = directory / name
            if not resume or not path.exists():
                path.write_text(content, encoding="utf-8", newline="" if name == "task.md" else None)
        return directory

    def run(self, order_id):
        directory = self.workspace(order_id)
        report = self.confined(directory / "qa/result.json", directory / "qa")
        try:
            with order_lock(directory):
                report.unlink(missing_ok=True)
                return self._run(order_id, directory, report, OrderInputs(directory))
        except BlockingIOError:
            return OrderResult(order_id, "needs_review", None, None, "Заказ уже обрабатывается")
        except (OSError, ValueError, BadZipFile, OrderError, TypeError, AttributeError, KeyError, ImportError) as exc:
            return self.result(order_id, "needs_review", None, None, str(exc)[:200])

    def _run(self, order_id, directory, report, inputs):
        requirements = inputs.capture(self.confined(directory / "requirements.json", directory))
        brief = inputs.capture(self.confined(directory / "task.md", directory))
        _, spec, request_hashes = read_brief_snapshot(brief, requirements)
        if overdue(spec):
            return self.result(order_id, "expired", None, None, "Срок заказа истёк")
        job = JOBS.get(spec.get("kind"))
        if job is None:
            return self.result(order_id, "unsupported", None, None, "Для этого формата требуется ручное выполнение")
        transform, name, extension = job
        filename = spec.get("source")
        if not isinstance(filename, str) or not re.fullmatch(r"[\w .-]{1,120}", filename) or Path(filename).suffix.lower() != extension:
            raise OrderError("Ожидалось имя файла соответствующего входного формата")
        source = inputs.capture(self.confined(directory / "input" / filename, directory / "input"))
        output = self.confined(directory / "output" / name, directory / "output")
        partial = OutputBuffer()
        inputs.verify(compare_original_bytes=True)
        with self.role(ROLES.get(spec["kind"], "Data"), order_id):
            measured = transform(source, partial)
        inputs.verify()
        candidate = Material(name, partial.getvalue())
        checksum = candidate.checksum
        with self.role("QA", order_id):
            validate(spec["kind"], source, candidate, measured)
        inputs.verify(compare_original_bytes=True)
        publish(output, candidate.data)
        self.certify(order_id, report, {"status": "qa_passed", "file": name, "sha256": checksum,
                     "input": filename, "input_hash": source.checksum, **request_hashes,
                     "input_snapshot": True, "metrics": measured, "executor": spec["kind"]})
        if self.store:
            self.store.write("INSERT OR REPLACE INTO files VALUES(?,?,?)", (order_id, name, "qa_passed"))
        message = ("Локальная проверка пройдена. Актуальность источников нужно проверить вручную."
                   if spec["kind"] == "company_directory" else "Структура и результат прошли локальную сверку.")
        return self.result(order_id, "qa_passed", output, report, message)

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

    def policy_digest(self, order_id):
        value = json.dumps(["technical-v7",self.project_checks.get(order_id)],sort_keys=True,allow_nan=False)
        return hashlib.sha256(value.encode()).hexdigest()

    def _input_manifest(self, directory):
        root = directory / "input"
        manifest = {}
        for path in root.iterdir():
            if not path.is_file() or path.stat().st_nlink != 1:
                raise OrderError("Invalid input type")
            manifest["input/"+path.name] = digest(self.confined(path,root))
        return manifest

    def checked_candidate(self, order_id):
        """Recover bytes for revalidation only. This never grants a delivery or restores a receipt."""
        if not self.store or not self.store.simulation:
            return None
        directory = self.workspace(order_id)
        with order_lock(directory):
            if not self.store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='checked_versions'"):
                return None
            if self.store.query("SELECT 1 FROM orders WHERE id=? AND status IN ('superseded','revision_required')",(order_id,)):
                return None
            _,spec,hashes = read_brief_snapshot(self.confined(directory/"task.md",directory),
                                               self.confined(directory/"requirements.json",directory))
            if overdue(spec):
                return None
            for row in self.store.query("""SELECT * FROM checked_versions WHERE order_id=? AND expires>?
                                           ORDER BY id DESC LIMIT 2""",(order_id,now())):
                if hashlib.sha256(row["report"]).hexdigest()!=row["digest"]:
                    raise OrderError("Corrupt checked report")
                report = json.loads(row["report"])
                if (report["order_id"]!=order_id or report["status"]!="qa_passed"
                        or report["sha256"]!=hashlib.sha256(row["artifact"]).hexdigest()):
                    raise OrderError("Corrupt checked distribution")
                if (report.get("policy_digest")==self.policy_digest(order_id)
                        and all(report[key]==v for key,v in hashes.items())
                        and report.get("inputs")==self._input_manifest(directory)):
                    return Material(report["file"],row["artifact"])
        return None

    def certify(self, order_id, path, report):
        data = json.dumps({**report, "order_id": order_id, "proof_version": 3}, ensure_ascii=False).encode()
        saved = None
        if "policy_digest" in report:
            directory = self.workspace(order_id)
            if (report["policy_digest"]!=self.policy_digest(order_id) or report["status"]!="qa_passed"
                    or report.get("inputs")!=self._input_manifest(directory)):
                raise OrderError("Unverified input set or obsolete policy")
            if self.store and self.store.simulation:
                saved = self.confined(directory/"output"/report["file"],directory/"output").read_bytes()
                if hashlib.sha256(saved).hexdigest()!=report["sha256"]:
                    raise OrderError("Changed distribution")
        if self.store:
            with self.store.connection(immediate=True) as db:
                if saved is not None:
                    db.execute("""CREATE TABLE IF NOT EXISTS checked_versions(
                        id INTEGER PRIMARY KEY, order_id TEXT NOT NULL, digest TEXT NOT NULL,
                        report BLOB NOT NULL, artifact BLOB NOT NULL, expires TEXT NOT NULL,
                        UNIQUE(order_id,digest))""")
                    expires=(datetime.now(timezone.utc)+timedelta(days=7)).isoformat()
                    db.execute("DELETE FROM checked_versions WHERE expires<=?",(now(),))
                    db.execute("""INSERT OR IGNORE INTO checked_versions(order_id,digest,report,artifact,expires)
                                  VALUES(?,?,?,?,?)""",(order_id,hashlib.sha256(data).hexdigest(),data,saved,expires))
                    db.execute("""DELETE FROM checked_versions WHERE order_id=? AND id NOT IN
                                  (SELECT id FROM checked_versions WHERE order_id=? ORDER BY id DESC LIMIT 2)""",
                               (order_id,order_id))
                db.execute("CREATE TABLE IF NOT EXISTS qa_receipts(order_id TEXT PRIMARY KEY, report_sha256 TEXT NOT NULL)")
                db.execute("INSERT OR REPLACE INTO qa_receipts VALUES (?,?)", (order_id, hashlib.sha256(data).hexdigest()))
        publish(path, data)
        return hashlib.sha256(data).hexdigest()

    def verified_delivery(self, order_id):
        try:
            with order_lock(self.workspace(order_id)):
                return self._verified_delivery(order_id)
        except OSError as exc:
            raise OrderError("Заказ занят или недоступен") from exc

    def _verified_delivery(self, order_id):
        if self.store and self.store.query("SELECT 1 FROM orders WHERE id=? AND status IN ('superseded','revision_required')", (order_id,)):
            raise OrderError("QA больше не действует для этой версии заказа")
        directory = self.workspace(order_id)
        try:
            data = self.confined(directory / "qa/result.json", directory / "qa").read_bytes()
            report = json.loads(data)
            if (report.get("input_snapshot") is not True or report.get("proof_version") != 3
                    or report.get("order_id") != order_id):
                raise OrderError("Нужна повторная QA по снимку входных материалов")
            if self.store:
                if (not self.store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='qa_receipts'")
                        or not self.store.query("SELECT 1 FROM qa_receipts WHERE order_id=? AND report_sha256=?",
                                                (order_id, hashlib.sha256(data).hexdigest()))):
                    raise OrderError("Нужна повторная QA для неподтверждённого отчёта")
            elif "execution" in report or report.get("executor") not in JOBS:
                raise OrderError("Нужна повторная QA по снимку входных материалов")
            output = self.confined(directory / "output" / report["file"], directory / "output")
            artifact = Material(output.name, output.read_bytes())
            if report["status"] != "qa_passed" or artifact.checksum != report["sha256"]:
                raise OrderError("Артефакт изменился после QA")
            requirements = self.confined(directory / "requirements.json", directory)
            brief = self.confined(directory / "task.md", directory)
            text, spec, hashes = read_brief_snapshot(brief, requirements)
            from .project_qa import prerequisites
            prerequisites(text,spec)
            if spec.get("kind")=="technical_project" and report.get("inputs")!=self._input_manifest(directory):
                raise OrderError("Input inventory changed after QA")
            if spec.get("kind") == "technical_project" and report.get("policy_digest") != self.policy_digest(order_id):
                raise OrderError("QA policy changed. Revalidation required")
            if spec.get("kind")=="technical_project" and not spec.get("deliverable"):
                qa = report.get("qa",{})
                if (report.get("product_policy")!=2 or qa.get("passed") is not True
                        or qa.get("artifact")!=artifact.checksum
                        or not spec.get("web") and qa.get("revision")!=report.get("execution")):
                    raise OrderError("Project requires renewed independent QA")
            if overdue(spec):
                raise OrderError("Срок заказа истёк")
            if any(report[key] != value for key, value in hashes.items()):
                raise OrderError("Исходник или ТЗ изменились после QA")
            inputs = report["inputs"] if "inputs" in report else {"input/" + report["input"]: report["input_hash"]}
            for relative, checksum in inputs.items():
                subdir, name = relative.split("/", 1)
                if subdir not in {"input", "sources"} or digest(self.confined(directory / subdir / name, directory / subdir)) != checksum:
                    raise OrderError("Исходник или ТЗ изменились после QA")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise OrderError("Подтверждённый отчёт QA или файл отсутствует") from None
        return artifact

    def prepare_delivery(self, order_id, *, approved=False, snapshot=False):
        if not approved:
            raise OrderError("Подготовка выдачи требует подтверждения владельца")
        try:
            with order_lock(self.workspace(order_id)):
                output = self._verified_delivery(order_id)
                directory = self.workspace(order_id) / "delivery"
                destination = self.confined(directory / output.name, directory)
                publish(destination, output.data)
                if self.store:
                    self.store.write("UPDATE orders SET status='ready_manual_delivery',updated_at=? WHERE id=?", (now(), order_id))
                return output if snapshot else destination
        except OSError as exc:
            raise OrderError("Заказ занят или недоступен") from exc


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
