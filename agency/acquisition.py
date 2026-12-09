"""Independent read-only acquisition mode. Its outputs are drafts for the owner."""
import argparse
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re

from .engine import Agency, eligible, fingerprint, project_from
from .platform import PlatformError
from .portfolio_catalog import CASES, relevant, service_directions
from .store import DEFAULTS, Store, now


ROOT = Path(__file__).resolve().parents[1]
DATABASE = ROOT / "state" / "client-acquisition" / "acquisition.sqlite3"
RULES = "2026-12-effort-review-v2"
_VOLUME = re.compile(r"(\d[\d ]*)\s*(?:[^\W\d_]+\s+){0,2}(файл\w*|строк\w*|лист\w*)", re.I)
_FAST_DEADLINE = re.compile(r"в течение часа|под срок один час|\bза (?:1|один) час\b|срок.{0,12}\b(?:30|60) минут", re.I)


@dataclass(frozen=True)
class Assessment:
    competencies: tuple
    technically_feasible: bool
    tools: tuple
    inputs_complete: bool
    volume: tuple
    effort_minutes: int | None
    realistic_deadline: bool | None
    risks: tuple
    owner_review: bool
    estimated_ai_calls: int | None
    commission_kopecks: int | None
    projected_profit_kopecks: int | None


def assess(project, chosen):
    text = f"{project.title} {project.description}"
    directions = service_directions(text)
    volume = tuple((int(number.replace(" ", "")), unit.casefold()) for number, unit in _VOLUME.findall(text))
    files = max((n for n, unit in volume if unit.startswith(("файл", "лист"))), default=1)
    rows = max((n for n, unit in volume if unit.startswith("строк")), default=100)
    effort = 20 + files * 6 + rows // 1000 if chosen else None
    tight = bool(_FAST_DEADLINE.search(text))
    realistic = effort <= 60 if tight and effort is not None else None
    risks = tuple(note for flagged, note in (
        (files > 4, "несколько отдельных источников"),
        (rows > 150000, "большой объём строк"),
        (realistic is False, "объём превышает доступный срок"),
        (bool(UNCERTAIN.search(text)), "данные или способ доступа требуют проверки"),
        (not volume, "объём исходных данных не указан"),
    ) if flagged)
    needs_review = any(note != "объём исходных данных не указан" for note in risks)
    return Assessment(directions, bool(chosen and realistic is not False), ("локальная обработка таблиц",) if chosen else (),
                      bool(volume), volume, effort, realistic, risks, needs_review or not chosen,
                      (0 if chosen and not needs_review else None), None, None)

SUPPORTED = (
    (re.compile(r"excel|xlsx|таблиц", re.I), re.compile(r"дубл|очист|пробел|реестр|формат", re.I),
     "Проверю структуру таблицы и правила обработки, затем сверю число строк и передам Excel с результатом."),
    (re.compile(r"csv|sql", re.I), re.compile(r"свер|свод|агрег|продаж|итог", re.I),
     "Проверю ключи и формат исходных данных, построю сводку и сверю итоговые суммы с источником."),
    (re.compile(r"excel|csv|pandas", re.I), re.compile(r"цен|прайс", re.I),
     "Сопоставлю позиции по согласованным полям, проверю валюты и подготовлю таблицу сравнения."),
)
UNCERTAIN = re.compile(r"(?:личн\w+\s+данн|личн\w+\s+кабинет|сложн\w+\s+интеграци|неогранич|прокс|макрос|vba|парсинг\s+сайт)|https?://|t\.me/|@\w+", re.I)
TABLE = """
CREATE TABLE IF NOT EXISTS acquisition_assessments (
 platform TEXT, project_id TEXT, content TEXT NOT NULL, observed_at TEXT NOT NULL,
 PRIMARY KEY(platform,project_id)
);
CREATE TABLE IF NOT EXISTS acquisition_cards (
 platform TEXT, id TEXT, fingerprint TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, first_seen TEXT NOT NULL,
 last_seen TEXT NOT NULL, budget INTEGER NOT NULL, score INTEGER NOT NULL, complexity TEXT NOT NULL,
 perspective TEXT NOT NULL, draft TEXT NOT NULL, days INTEGER NOT NULL, state TEXT NOT NULL,
 PRIMARY KEY(platform,id)
);
"""


class Reader:
    def __init__(self, scan, detail):
        self.scan, self.detail = scan, detail


def draft_for(project, settings, soft_max):
    ok, reason = eligible(project, settings)
    text = f"{project.title} {project.description}"
    if not ok:
        return 49, "не определена", reason, ""
    chosen = next((body for kind, work, body in SUPPORTED if kind.search(text) and work.search(text)), None)
    assessment = assess(project, chosen)
    if assessment.owner_review or not project.description.strip() or len(project.description) > 1800:
        reasons = "; ".join(assessment.risks) or "применимость готовых инструментов не подтверждена"
        if assessment.effort_minutes is not None:
            reasons += f". Оценка трудоёмкости от {assessment.effort_minutes} мин."
        return (69 if assessment.realistic_deadline is False else 85), "требуется оценка", reasons, ""
    question = "Подскажите, пожалуйста, сколько файлов или строк во входных данных и можно ли увидеть небольшой образец?"
    demos = relevant(text, limit=1)
    reference = f" В портфолио есть демонстрационная работа «{demos[0]['title']}»." if demos else ""
    return 95, "простая", "Типовая работа с файлами и проверяемым результатом", (
        f"Здравствуйте! По задаче «{project.title.strip()[:140]}». {chosen}{reference} {question}")


class Acquisition:
    def __init__(self, store, scout, *, master_stop, cold_settings=None, budget_max=3000, excluded=()):
        if not store.simulation:
            raise ValueError("Для CLIENT_ACQUISITION требуется отдельная SQLite")
        self.store, self.scout = store, scout
        self.master_stop = Path(master_stop)
        self.settings = {**DEFAULTS, **(cold_settings or {}), "cold_start": True}
        self.last_scout_report = None
        self.budget_max = max(500, budget_max)
        self.excluded = frozenset(excluded)
        with store.connection() as db:
            db.executescript(TABLE)

    async def collect(self, limit=6):
        if self.master_stop.exists():
            raise PermissionError("Действует общий стоп-флаг. Поиск не запускался")
        if callable(getattr(self.scout, "scan_page", None)):
            self.store.update(**{key: self.settings[key] for key in ("scout_depth", "scout_categories", "scout_mode", "scout_rubrics",
                                                                    "allow_topics", "deny_topics", "scout_topics", "min_budget")},
                              cold_start=True)
            runner = Agency(self.store, [self.scout], stop_file=self.master_stop, external_writes=False)
            await runner.scan()
            self.last_scout_report = runner.last_scout_report
            if self.last_scout_report and self.last_scout_report.ends.get(self.scout.name) == "failed":
                raise PlatformError("Источник CLIENT_ACQUISITION остановил чтение")
            discovered = [project_from(row) for row in self.store.query(
                """SELECT * FROM scout_catalog WHERE platform=? AND last_seen>=?
                ORDER BY published_at IS NULL,published_at DESC""",
                (self.scout.name, self.last_scout_report.started_at))] if self.last_scout_report else []
        else:
            discovered = await self.scout.scan()
        stamp = now()
        candidates = []
        for item in discovered:
            if self.master_stop.exists():
                break
            if (item.platform, item.id) in self.excluded:
                self.store.write("UPDATE acquisition_cards SET state='excluded',draft='' WHERE platform=? AND id=?", (item.platform, item.id))
                continue
            previous = self.store.query("SELECT * FROM acquisition_cards WHERE platform=? AND id=?", (item.platform, item.id))
            score, complexity, prospect, draft = draft_for(item, self.settings, self.budget_max)
            queue_rank = (0 if score == 95 else 2) + int((item.budget_max or 0) > self.budget_max)
            fresh = 0 if not previous else 1
            candidates.append((queue_rank, fresh, item.budget_max or 0, item.platform, item.id, item, previous))
        candidates.sort(key=lambda parts: parts[:5])
        created = 0
        for _, _, _, _, _, listing, previous in candidates[:max(1, min(12, limit))]:
            if self.master_stop.exists():
                break
            digest = hashlib.sha256((fingerprint(listing, RULES) + json.dumps([self.settings, CASES], sort_keys=True, ensure_ascii=False)
                                     + str(self.budget_max)).encode()).hexdigest()
            if previous and previous[0]["fingerprint"] == digest and previous[0]["last_seen"] >= (
                datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="microseconds"):
                continue
            project = listing
            if eligible(listing, self.settings)[0]:
                project = await self.scout.detail(listing.id)
            if self.master_stop.exists():
                break
            if project.id != listing.id or project.platform != listing.platform:
                raise PlatformError("Источник вернул другую карточку")
            score, difficulty, prospect, draft = draft_for(project, self.settings, self.budget_max)
            ready = bool(draft and score >= max(95, self.settings["min_score"]))
            self.store.write("""INSERT INTO acquisition_cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(platform,id) DO UPDATE SET fingerprint=excluded.fingerprint,title=excluded.title,url=excluded.url,
                last_seen=excluded.last_seen,budget=excluded.budget,score=excluded.score,complexity=excluded.complexity,
                perspective=excluded.perspective,draft=excluded.draft,days=excluded.days,state=excluded.state""",
                (project.platform, project.id, digest, project.title, project.url, stamp, stamp, project.budget_max or 0,
                 score, difficulty, prospect, draft if ready else "", 2 if ready else 0, "draft" if ready else "review"))
            text = f"{project.title} {project.description}"
            tool = next((body for kind, work, body in SUPPORTED if kind.search(text) and work.search(text)), None)
            self.store.write("INSERT OR REPLACE INTO acquisition_assessments VALUES(?,?,?,?)",
                             (project.platform, project.id, json.dumps(asdict(assess(project, tool)), ensure_ascii=False), stamp))
            created += 1
        return created


def cards(store, limit=12):
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="microseconds")
    return store.query("""SELECT * FROM acquisition_cards WHERE last_seen>=? AND state IN ('draft','review') ORDER BY state='draft' DESC,
        score DESC,date(first_seen) DESC,budget ASC,first_seen DESC LIMIT ?""", (since, limit))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-authorized-read", action="store_true")
    args = parser.parse_args()
    stop = ROOT / "state" / "stop.flag"
    if not args.owner_authorized_read or stop.exists():
        parser.exit(2, "CLIENT_ACQUISITION ожидает отдельного разрешения владельца.\n")
    from .kwork import Kwork
    from .main import single_worker
    from .sandbox import run_lease
    from .telegram_views import ReadOnlyStore

    readonly = ReadOnlyStore(ROOT / "state" / "agency.sqlite3")
    settings = readonly.settings()
    if settings["halted"]:
        parser.exit(2, "Действует сохранённая экстренная остановка.\n")
    from .release import permits_kwork

    permits = permits_kwork(readonly, stop, modes={"dry_run", "semi_auto"})
    if not all(permits(operation) for operation in ("scan", "detail")):
        parser.exit(2, Kwork.access_reason + "\n")
    source = Kwork(permit=permits, require_authenticated=True)
    with single_worker(), run_lease(DATABASE.parent):
        store = Store(DATABASE, simulation=True)
        exclude = {(row["platform"], row["project_id"]) for row in readonly.query(
            "SELECT platform,project_id FROM offers WHERE status IN ('sent','unknown','sending','executing')")}
        scanner = Acquisition(store, source, master_stop=stop, cold_settings=settings, excluded=exclude)
        count = asyncio.run(scanner.collect())
        print(json.dumps({"mode": "CLIENT_ACQUISITION", "updated": count,
                          "coverage": scanner.last_scout_report.text() if scanner.last_scout_report else None}, ensure_ascii=False))


if __name__ == "__main__":
    main()
