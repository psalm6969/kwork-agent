"""Scout, analysis queue, and guarded proposal delivery."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from time import perf_counter
from pathlib import Path
from weakref import WeakValueDictionary

from .codex import Codex, CodexError, CodexLimitError, QuotaReadError, route
from .dag import RolePaused, RuntimeJournal, TaskDAG, Node
from .assessment import capabilities, resources, economics, PRIVATE
from .platform import OrderPlatform, PlatformError, access_restricted, Project, Proposal, drain_thread
from .portfolio_catalog import matches_service, priority_rank
from .privacy import has_credentials, mask
from .scout import SCOUT_RECHECK_MINUTES, ScanReport, listing_order, scout_transport, walk_pages
from .store import now

_PROFILE = re.compile(
    r"\b(?:excel|csv|sql|python|pandas|dax|bpmn|uml|erd|api|openapi)\b|google\s*(?:sheets|таблиц)|"
    r"power\s*bi|datalens|аналити|дашборд|таблиц|сбор\s+(?:базы|данных|цен)|"
    r"парсинг|выгрузк|очистк|баз[ауы]\s+(?:данн|поставщик|компан)|сверк|автоматизац|"
    r"конвертац|интеграц|системн\w+\s+анализ|отч[её]т|диаграмм", re.I,
)
_OUTSIDE_DELIVERABLE = re.compile(
    r"^(?:обложк\w*\s+(?:для|к)\s+видео|снят?ь\s+.{0,30}видео|(?:видео)?монтаж|озвучи|нарисуй|записать\s+вокал)", re.I)
_PROFILE_ACTION = re.compile(r"подготов|сдела|постро|собра|выгруз|свер|очист|настро|напиш|созда|анализ|автоматизац|отч[её]т|дашборд|конвертац", re.I)
_EXCLUDED = re.compile(r"накрут|обход\w*\s+блокиров|капч|captcha|взлом|закрыт\w+\s+(?:telegram[\s-]*)?чат", re.I)
_CONTACT = re.compile(r"(?i)(?:https?://|t\.me/|@[\w.]+|[\w.+-]+@[\w.-]+\.[a-z]{2,})")
_RISKY = re.compile(r"(?i)гарантирую|без предоплат|в обход|оплачу|покупку|бесплатно для вас")


def supported_for_auto(title, description):
    text = f"{title} {description}".casefold()
    if re.search(r"\b(?:vba|xlsm|dax|bi)\b|макрос|формул|несколько листов|внешн\w+\s+(?:связ|систем)", text):
        return False
    clean = re.search(r"\b(?:excel|xlsx)\b", text) and re.search(r"дубл|очистк|повторяющ|пробел", text)
    sales = re.search(r"\b(?:csv)\b", text) and "продаж" in text and re.search(r"свод|итог|сумм|агрег", text)
    return bool(clean or sales)


def eligible(project, settings):
    content = f"{project.title} {project.description}"
    if project.budget_max is None:
        return False, "Бюджет не указан"
    if project.budget_max < max(settings["min_budget"], 500 if settings["cold_start"] else 0):
        return False, "Бюджет ниже порога"
    if _EXCLUDED.search(content):
        return False, "Недопустимый запрос или доступ к закрытым данным"
    if any(topic.casefold() in content.casefold() for topic in settings["deny_topics"]):
        return False, "Исключено настройками владельца"
    allowed = settings["allow_topics"]
    if allowed and not any(topic.casefold() in content.casefold() for topic in allowed):
        return False, "Не соответствует выбранным темам"
    additional = any(topic.casefold() in content.casefold() for topic in settings.get("scout_topics", []))
    if not additional and (_OUTSIDE_DELIVERABLE.search(project.title.strip())
                           or not (matches_service(content) or _PROFILE.search(content) and _PROFILE_ACTION.search(content))):
        return False, "Связь с профилем не найдена"
    return True, ""


def fingerprint(project, analyzer=""):
    data = (project.title, project.description, project.budget_min, project.budget_max, analyzer)
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def project_from(row):
    return Project(**{key: row.get(key) for key in Project.__dataclass_fields__})


def pilot_text(value):
    return _CONTACT.sub("[скрыто]", mask(value))


class Agency:
    def __init__(self, store, platforms, codex=None, stop_file=None, orders=None, intelligent=None, *, ignore_daily_ai=False,
                 external_writes=True, allow_full_auto=True, live=None):
        self.store = store
        self.platforms = {service.name: service for service in platforms}
        self.codex = codex
        self.orders = orders
        self.intelligent = intelligent
        self.ignore_daily_ai = ignore_daily_ai and store.simulation
        self.external_writes = external_writes
        self.allow_full_auto = allow_full_auto
        self.live = live
        self.last_scout_report = None
        self._verified_details = {}
        self.stop_file = Path(stop_file) if stop_file else None
        self._stopped = False
        self._platform_io = asyncio.Lock()
        self._order_locks = WeakValueDictionary()

    def _order_lock(self, order_id):
        lock = self._order_locks.get(order_id)
        if lock is None:
            lock = asyncio.Lock()
            self._order_locks[order_id] = lock
        return lock

    def stopped(self):
        return self._stopped or (self.stop_file is not None and self.stop_file.exists())

    def stop(self):
        self._stopped = True
        if self.stop_file is not None:
            self.stop_file.touch(exist_ok=True)
        self.store.update(halted=True, paused=True, draining=False, mode="dry_run", auto_since="")
        self.store.event("Экстренная остановка")

    def resume(self):
        if self.stop_file and self.stop_file.exists():
            self.stop_file.unlink()
        self._stopped = False
        self.store.update(halted=False, paused=False, draining=False, mode="dry_run", auto_since="")

    def activate(self):
        if (not self.allow_full_auto or not self.external_writes or not self.store.settings()["mvp_verified"] or self.stopped()
                or any(getattr(adapter, "requires_release", False) and not self.can_release(adapter.name, "submit")
                       for adapter in self.platforms.values())):
            return False
        self.store.update(mode="full_auto", paused=False, halted=False, auto_since=now())
        self.store.event("FULL AUTO активирован владельцем")
        return True

    def scout_stopped(self):
        settings = self.store.settings()
        return (self.stopped() or settings["paused"] or settings["halted"] or settings["draining"]
                or self.store.control_paused("role", "Scout"))

    async def scan(self, *, mode=None):
        async with self._platform_io:
            settings = self.store.settings()
            if self.scout_stopped():
                self.last_scout_report = None
                return 0, 0
            selected = mode or settings["scout_mode"]
            if selected not in {"initial", "incremental"}:
                raise ValueError("Неизвестный режим Scout")
            report = self.last_scout_report = ScanReport(now(), mode=selected, requested_depth=min(10, settings["scout_depth"]), ai_calls=0)
            filter_key = hashlib.sha256(json.dumps(
                ["services-13-v2", *[settings[key] for key in ("min_budget", "cold_start", "allow_topics", "deny_topics", "scout_topics")]],
                ensure_ascii=False).encode()).hexdigest()
            started = perf_counter()
            try:
                self._verified_details.clear()
                await self._walk_scout(report, settings, filter_key)
                if selected == "incremental" and not self.scout_stopped():
                    await self._refresh_scout_details(report.started_at)
            finally:
                report.seconds = perf_counter() - started
                if self.scout_stopped():
                    report.basis = "Поиск остановлен. Показаны сохранённые результаты."
                self.store.save_scout_run(report)
            if report.total:
                self.store.event("Поиск проектов", f"Карточки {report.total}, страницы {report.pages}, прошли {report.passed}.")
            if (mode is None and selected == "initial" and report.ends and not self.scout_stopped()
                    and all(end in {"exhausted", "depth", "visible_end", "scope_limited"} for end in report.ends.values())
                    and self.store.settings()["scout_mode"] == "initial"):
                self.store.update(scout_mode="incremental")
            return report.total, report.passed

    async def _walk_scout(self, report, settings, filter_key):
        depth = report.requested_depth
        for adapter in self.platforms.values():
            if self.scout_stopped():
                break
            scope = getattr(adapter, "scan_scope", "default")
            report.scopes[adapter.name] = scope
            filters = {}
            walk_scope = scope
            if getattr(adapter, "supports_scout_filters", False) and scope == "verified-pagination":
                rubrics = settings["scout_rubrics"]
                cutoff = (datetime.fromisoformat(report.started_at) - timedelta(minutes=SCOUT_RECHECK_MINUTES)).isoformat()
                recent = self.store.query("""SELECT 1 FROM scout_walks WHERE platform=? AND scope=? AND filter_key=?
                    AND started_at>=? AND end_reason IN ('depth','visible_end','exhausted') LIMIT 1""",
                    (adapter.name, f"{scope}/{rubrics}/all", filter_key, cutoff))
                show = "new" if report.mode == "incremental" and recent else "all"
                filters = {"rubrics": rubrics, "show": show}
                walk_scope = f"{scope}/{rubrics}/{show}"
            walk = self.store.open_scout_walk(adapter.name, report.mode, walk_scope, filter_key)
            cursor_revision = getattr(adapter, "scout_cursor_revision", None)
            revision = await cursor_revision() if callable(cursor_revision) else None
            walk, resumed, furthest = self.store.prepare_scout_walk(walk, revision)
            report.resumed |= resumed
            anchor = self.store.scout_boundary(walk) if report.mode == "incremental" else set()
            # Offset recovery always overlaps the head. Extra pages are permitted only in local sources.
            local_recovery = self.store.simulation and adapter.name == "sandbox" and bool(anchor)
            verify_coverage = bool(anchor) and (local_recovery or not filters and scope == "verified-pagination")
            cap = max(depth, furthest) + 3 if local_recovery else depth
            head, joined = set(), False
            if resumed and walk["pages"]:
                head = {row["project_id"] for row in self.store.query(
                    "SELECT project_id FROM scout_walk_items WHERE walk_id=?", (walk["id"],))}
            failed = False
            try:
                if walk["end_reason"] is None:
                    async with scout_transport(adapter, **filters) as fetch:
                        async for page, cursor, pages in walk_pages(adapter, cap, self.scout_stopped, cursor=walk["cursor"],
                                                                   visited=json.loads(walk["visited"]), pages=walk["pages"], fetch=fetch):
                            page_ids = {project.id for project in page.projects}
                            if pages == 1:
                                head = page_ids
                            joined |= bool(anchor & page_ids)
                            candidate_depth = cap if local_recovery and not joined else depth
                            walk = self.store.record_scout_page(walk, page, cursor, pages, candidate_depth,
                                                               lambda p: eligible(p, settings),
                                                               needs_coverage=verify_coverage and not joined, head=head)
                            if walk["end_reason"] == "cursor_repeated":
                                raise PlatformError("Источник повторил курсор страницы Scout")
                            if walk["end_reason"] is not None:
                                break
            except PlatformError as exc:
                failed = True
                self.store.error("Поиск", str(exc))
                if adapter.name == "kwork" and access_restricted(exc):
                    self.stop()
                if self.live or adapter.name == "kwork":
                    raise
            finally:
                report.pages += walk["pages"]
                if filters:
                    report.filters[adapter.name] = {**filters, "pages": walk["pages"]}
                orders = self.store.query("SELECT DISTINCT listing_order FROM scout_page_views WHERE walk_id=?", (walk["id"],))
                report.orders[adapter.name] = listing_order(row["listing_order"] for row in orders)
                report.ends[adapter.name] = walk["end_reason"] or (
                    "failed" if failed else "paused" if self.scout_stopped() else "coverage_pending")
                for row in self.store.scout_walk_counts(walk["id"]):
                    n = row["n"]
                    report.new += n if row["fresh"] else 0
                    report.known += 0 if row["fresh"] else n
                    report.changed += n if row["changed"] else 0
                    report.unchanged += n if not row["fresh"] and not row["changed"] else 0
                    if row["accepted"]:
                        report.passed += n
                    else:
                        report.rejected += n
                        report.reasons[row["reason"]] += n

    async def _refresh_scout_details(self, since):
        for source in self.platforms.values():
            if not callable(getattr(source, "detail", None)) or self.scout_stopped():
                continue
            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30 if source.name == "kwork" else 0)).isoformat()
            recent = self.store.query("""SELECT p.id FROM scout_catalog p JOIN scout_detail_revisions d
                  ON d.platform=p.platform AND d.project_id=p.id
                WHERE p.platform=? AND p.last_seen>=? AND p.filter_pass=1 AND d.verified_at<?
                  AND p.status IN ('analyzed','viewed') AND coalesce(p.offer_status,'') NOT IN ('sent','sending','unknown')
                ORDER BY p.offer_status IN ('approved','draft') DESC,d.verified_at LIMIT 3""", (source.name, since, cutoff))
            for row in recent:
                if self.scout_stopped():
                    return
                try:
                    project = await source.detail(row["id"])
                    if (project.platform, project.id) != (source.name, row["id"]):
                        raise PlatformError("Источник вернул другую полную карточку")
                except PlatformError as exc:
                    self.store.error("Сверка ТЗ", str(exc))
                    if source.name == "kwork":
                        raise
                    break
                if self.store.verify_scout_detail(project):
                    self._verified_details[(source.name, project.id)] = project

    def _available_jobs(self):
        settings = self.store.settings()
        if (self.codex is None or settings["halted"] or settings["paused"] or settings["draining"] or self.stopped()
                or any(self.store.control_paused("role", role) for role in ("Analyst", "Sales"))
                or settings["ai_paused_until"] > now()):
            return 0
        return 1

    def schedule_analysis(self):
        if not self._available_jobs():
            return 0
        rows = self.store.query("""SELECT * FROM scout_catalog WHERE status IN ('candidate','viewed','analyzed') AND filter_pass=1
            AND coalesce(offer_status,'') IN ('','needs_review') ORDER BY published_at IS NULL,published_at DESC,first_seen DESC,id DESC LIMIT 80""")
        settings = self.store.settings()
        priorities = settings["scout_categories"]

        def priority(row):
            cold_start = settings["cold_start"] and not supported_for_auto(row["title"], row["description"])
            count = row.get("proposal_count")
            return cold_start, priority_rank(row, priorities), count is None, count if count is not None else 0

        if settings["cold_start"] or priorities:
            rows.sort(key=priority)
        if self.live:
            rows = [row for row in rows if row["platform"] == "kwork" and row["last_seen"] >= self.live.start_at
                    and supported_for_auto(row["title"], row["description"])]
        items = []
        analyzer = self._analyzer_version()
        pending = {(row["platform"], row["id"], row["fingerprint"]) for row in self.store.query("""
            SELECT json_extract(j.value,'$.platform') AS platform,json_extract(j.value,'$.id') AS id,
                json_extract(j.value,'$.fingerprint') AS fingerprint FROM tasks t,json_each(t.payload) j
            WHERE t.kind='analyze' AND t.state IN ('pending','running','held') AND j.type='object'""")}
        for row in rows:
            project = project_from(row)
            digest = fingerprint(project, analyzer)
            if (project.platform, project.id, digest) in pending or self._cached(project.platform, project.id, digest):
                continue
            items.append({"platform": project.platform, "id": project.id, "fingerprint": digest})
            if len(items) == 18:
                break
        queued = 0
        for offset in range(0, len(items), 3):
            batch = items[offset:offset+3]
            key = hashlib.sha256(json.dumps(batch, sort_keys=True).encode()).hexdigest()
            if self.store.enqueue("analyze", self.live.key_prefix + key if self.live else key, batch, 40):
                queued += len(batch)
        if self.last_scout_report:
            self.last_scout_report.ai_queued += queued
            self.store.save_scout_run(self.last_scout_report)
        return queued

    def defer_quota(self, exc):
        current = datetime.now(timezone.utc)
        if isinstance(exc, QuotaReadError):
            later = max((current+timedelta(seconds=20)).isoformat(timespec="microseconds"),
                        self.store.settings()["ai_paused_until"])
            self.store.update(ai_paused_until=later)
            return later
        reset = datetime.fromtimestamp(exc.retry_at, timezone.utc) if exc.retry_at else current + timedelta(minutes=60 if exc.launched else 10)
        later = max(reset, current + timedelta(minutes=10)).isoformat(timespec="microseconds")
        later = max(later, self.store.settings()["ai_paused_until"])
        self.store.update(ai_paused_until=later)
        return later

    async def process_one(self, only=None, *, order_id=None):
        settings = self.store.settings()
        if self.stopped() or settings["halted"] or settings["paused"] or self.store.control_paused("role", "CEO"):
            return False
        kinds = (["analyze"] if self._available_jobs() else []) + (["order"] if self.orders else [])

        def local_task(task):
            if task["kind"] != "order":
                return False
            try:
                return not (self.intelligent and self.orders.uses_intelligence(task["payload"]["order_id"]))
            except (RuntimeError, OSError, ValueError, KeyError):
                # Let the normal executor reject an invalid order instead of blocking the queue.
                return True

        task = self.store.take([kind for kind in kinds if only is None or kind in only],
                               key_prefix=self.live.key_prefix if self.live else None, order_id=order_id,
                               eligible=local_task if settings["ai_paused_until"] > now() else None)
        if not task:
            return False
        try:
            if task["kind"] == "order":
                order_id = task["payload"]["order_id"]
                async with self._order_lock(order_id):
                    settings = self.store.settings()
                    if self.stopped() or settings["halted"] or settings["paused"] or self.store.control_paused("role", "CEO"):
                        self.store.finish(task["id"], "pending", "Выполнение приостановлено")
                        return False
                    if self.store.query("SELECT 1 FROM orders WHERE id=? AND status IN ('superseded','revision_required')", (order_id,)):
                        self.store.finish(task["id"], "cancelled", "Версия заказа заменена")
                        return True
                    if self.intelligent and self.orders.uses_intelligence(order_id):
                        if self.store.settings()["ai_paused_until"] > now():
                            self.store.finish(task["id"], "pending", "Ожидание доступности Codex")
                            return True
                        result = await self.intelligent.run(order_id)
                    else:
                        if any(self.store.control_paused("role", role) for role in self.orders.required_roles(order_id)):
                            raise RolePaused("Ожидание возобновления локального исполнителя или QA")
                        result = await drain_thread(self.orders.run, order_id)
                self.store.finish(task["id"], "done" if result.status == "qa_passed" else "failed", result.message)
                return True
            await self._analyze(task["payload"])
        except CodexLimitError as exc:
            later = self.defer_quota(exc)
            self.store.finish(task["id"], "pending", "Ожидание доступности Codex", later)
            if isinstance(exc,QuotaReadError):
                self.store.event("Диагностика Codex", f"Состояние {exc.reason}. Проверка после {later}")
            else:
                self.store.event("Лимит Codex", "Очередь сохранена. Проверка доступности после паузы.")
        except RolePaused as exc:
            later = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(timespec="microseconds")
            self.store.finish(task["id"], "pending", str(exc), later)
        except (CodexError, PlatformError, RuntimeError, OSError, ValueError) as exc:
            later = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(timespec="microseconds")
            self.store.finish(task["id"], "failed" if task["attempts"] >= 1 else "pending", str(exc), later)
            self.store.error("Исполнение / QA" if task["kind"] == "order" else "Анализ", str(exc))
            if isinstance(exc, PlatformError) and access_restricted(exc):
                self.stop()
            if self.live and isinstance(exc, PlatformError):
                raise
        except asyncio.CancelledError:
            self.store.finish(task["id"], "pending", "Остановлено владельцем")
            raise
        else:
            self.store.finish(task["id"], "done", "Пакет обработан")
        return True

    async def process_batch(self):
        settings = self.store.settings()
        limit = self.store.active_limit(settings)
        # Establish the provider state before other workers claim AI jobs.
        # Local jobs stay eligible even when the first check fails.
        gated = isinstance(self.codex,Codex) and self.intelligent and not self.codex.has_fresh_quota()

        async def worker():
            processed = False
            while await self.process_one({"order"}):
                processed = True
            return processed

        async with asyncio.TaskGroup() as group:
            tasks = []
            if gated:
                self.codex._quota_ready.clear()
                first = group.create_task(self.process_one({"order"}))
                tasks.append(first)
                ready = group.create_task(self.codex._quota_ready.wait())
                await asyncio.wait({first,ready},return_when=asyncio.FIRST_COMPLETED)
                ready.cancel()
            tasks.extend(group.create_task(worker()) for _ in range(limit-len(tasks)))
        if any(task.result() for task in tasks):
            return True
        return await self.process_one({"analyze"})

    def enqueue_order(self, order_id):
        if self.stopped():
            return False
        with self.store.connection(immediate=True) as db:
            settings = self.store._settings(db)
            if any(settings[key] for key in ("halted", "draining")):
                return False
            if not db.execute("SELECT 1 FROM orders WHERE id=?", (order_id,)).fetchone():
                return False
            active = db.execute("""SELECT 1 FROM tasks WHERE kind='order'
                AND json_extract(payload,'$.order_id')=? AND state IN ('pending','running','held')""", (order_id,))
            if not active.fetchone():
                stamp = now()
                db.execute("""INSERT INTO tasks(kind,task_key,payload,priority,available_at,created_at)
                    VALUES('order',?,?,10,?,?)""",
                    (f"order/{order_id}/{stamp}", json.dumps({"order_id": order_id}), stamp, stamp))
        return True

    async def receive_order_attachment(self, adapter: OrderPlatform, order_id, filename, revision):
        async with self._order_lock(order_id), self._platform_io:
            self._check_order_io(adapter, "receive_attachment")
            workspace = self.orders.workspace(order_id)
            target = self.orders.confined(workspace / "input" / filename, workspace / "input")
            await adapter.receive_attachment(order_id, target, revision)

    async def deliver_order(self, adapter: OrderPlatform, order_id, revision, *, approved=False):
        async with self._order_lock(order_id):
            if not self.store.simulation or adapter.name != "sandbox":
                raise PlatformError("Use the revision-bound market action")
            self._check_order_io(adapter, "submit_delivery")

            def before_send():
                self._check_order_io(adapter, "submit_delivery")
                if self.orders.verified_delivery(order_id).checksum != artifact.checksum:
                    raise PlatformError("Delivery changed after approval")

            artifact = await drain_thread(lambda: self.orders.prepare_delivery(
                order_id, approved=approved, snapshot=adapter.name == "sandbox"))
            async with self._platform_io:
                return await adapter.submit_delivery(order_id, artifact, revision, before_send)

    def _check_order_io(self, adapter, capability):
        settings = self.store.settings()
        if (self.platforms.get(adapter.name) is not adapter or self.stopped() or settings["halted"] or settings["paused"] or settings["draining"]
                or not callable(getattr(adapter, capability, None))):
            raise PlatformError("Операция с заказом недоступна")
        if self.store.simulation and adapter.name == "sandbox" and settings["mode"] == "sandbox":
            return
        from .release import BROWSER_READS
        if adapter.name == "kwork" and capability in BROWSER_READS:
            return
        if not self.external_writes and capability in {"submit_delivery", "deliver_order_file", "send_order_message"}:
            raise PlatformError("Текущий контур запрещает внешние операции записи")
        if not self.can_release(adapter.name, capability):
            raise PlatformError("Для операции нет живой приёмки текущей версии")

    async def _analyze(self, items):
        details = {}
        analyzer = self._analyzer_version()
        for record in items:
            platform, project_id = record["platform"], record["id"]
            if self.stopped() or self.store.settings()["halted"]:
                raise asyncio.CancelledError
            observed = self.store.query("SELECT * FROM projects WHERE platform=? AND id=?", (platform, project_id))
            if not observed or self._cached(platform, project_id, fingerprint(project_from(observed[0]), analyzer)):
                continue
            source = self._verified_details.pop((platform, project_id), None)
            if source is None:
                source = await self.platforms[platform].detail(project_id)
            if (source.platform, source.id) != (platform, project_id):
                raise PlatformError("Источник вернул другую полную карточку")
            self.store.upsert(source, viewed=True)
            self.store.verify_scout_detail(source)
            if not eligible(source, self.store.settings())[0]:
                self.store.write("UPDATE projects SET status='rejected',reason=? WHERE platform=? AND id=?",
                                 ("Полная карточка не прошла фильтр", platform, project_id))
                continue
            current = fingerprint(source, analyzer)
            if not self._cached(platform, project_id, current):
                details[f"{platform}/{project_id}"] = (source, fingerprint(project_from(observed[0]), analyzer), current)
        if not details:
            return
        rows, missing = [], {}
        # Reuse only matching card + original analyst version in the offline marketplace.
        for key, (source, previous, current) in details.items():
            prior = []
            if self.store.simulation and getattr(self, "reuse_assessments", False) and not isinstance(self.codex,Codex):
                legacy = fingerprint(source, getattr(self.codex, "legacy_analysis_version", self.codex.analysis_version)())
                prior = self.store.query("""SELECT result FROM project_analysis
                    WHERE platform=? AND project_id=? AND fingerprint=?""", (source.platform, source.id, legacy))
            if prior:
                row = json.loads(prior[0]["result"])
                if row["project_id"] != key:
                    raise CodexError("ID сохранённой оценки не совпадает с проектом")
                draft = row.get("draft")
                if (row.get("decision") in {"REVIEW","REJECT"} or not isinstance(draft, dict)
                        or PRIVATE.search(str(draft.get("body", "")))):
                    missing[key] = details[key]
                else:
                    rows.append(row)
            else:
                missing[key] = details[key]
        if missing and self.store.simulation and getattr(self, "reuse_assessments", False):
            # Cache completed batches across interruptions by card and analysis version.
            inputs = [(key, record[2]) for key, record in missing.items()]
            identity = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
            journal = getattr(self.codex, "journal", None) or RuntimeJournal(self.store)
            result = await TaskDAG(journal).execute("bid-analysis/" + identity, [
                Node("analysis", "Analyst", lambda _: self._assess(missing), context=inputs)])
            rows.extend(result["analysis"])
        elif missing:
            rows.extend(await self._assess(missing))
        for row in rows:
            source, previous, current = details[row["project_id"]]
            self._save_analysis(source, {previous, current}, row)

    async def _assess(self, details):
        if getattr(self.codex, "_quota_cache", False) is None:
            quota = await self.codex.quota()
            if quota.get("read_error"):
                raise QuotaReadError(quota.get("status","unavailable"))
        redact = pilot_text if self.live else mask
        payload = [
            {"project_id": key, "title": redact(p.title)[:180],
             "description": redact(p.description)[:2500],
             "desired_budget": p.budget_min, "maximum_budget": p.budget_max,
             "economics": economics(self, p), "resources": resources(self), "executor": capabilities(self)}
            for key, (p, _, _) in details.items()
        ]
        from .codex import analysis_task
        model, effort = route(analysis_task(payload))
        if self.stopped() or not self._available_jobs():
            raise asyncio.CancelledError
        started = asyncio.get_running_loop().time()
        try:
            result = await (self.live.analyze(payload) if self.live else self.codex.analyze(payload))
        except (CodexError, asyncio.CancelledError) as exc:
            elapsed = asyncio.get_running_loop().time() - started
            if not isinstance(exc, CodexLimitError) or exc.launched:
                self._usage(model, effort, elapsed, {}, type(exc).__name__)
            raise
        if result.model != "python":
            self._usage(result.model, result.effort, result.seconds, result.usage, "ok")
            if self.last_scout_report:
                self.last_scout_report.ai_projects += len(payload)
                self.last_scout_report.ai_calls += 1
                self.store.save_scout_run(self.last_scout_report)
        rows = result.data.get("projects")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise CodexError("Отсутствует список оценок")
        returned = [row.get("project_id") for row in rows]
        if any(not isinstance(key, str) for key in returned) or len(returned) != len(details) or set(returned) != set(details):
            raise CodexError("Полученные ID проектов не совпадают с пакетом")
        return rows

    def _analyzer_version(self):
        cache_key = getattr(self.codex, "analysis_version", None)
        version = cache_key() if callable(cache_key) else type(self.codex).__name__
        if callable(cache_key):
            settings = self.store.settings()
            profile = json.dumps([capabilities(self),settings.get("min_net_kopecks"),
                                  settings.get("confirmed_fee_pct"),settings["min_budget"]],
                                 ensure_ascii=False, sort_keys=True)
            version += ":proposal-first-v3:" + hashlib.sha256(profile.encode()).hexdigest()[:12]
        return f"{version}:limited-pm-v1" if self.live else version

    def _cached(self, platform, project_id, digest):
        return bool(self.store.query("SELECT 1 FROM project_analysis WHERE platform=? AND project_id=? AND fingerprint=?",
                                     (platform, project_id, digest)))

    def _usage(self, model, effort, seconds, usage, outcome):
        self.store.write("""INSERT INTO usage(model,effort,seconds,input_tokens,output_tokens,cached_input_tokens,outcome,created_at)
                         VALUES(?,?,?,?,?,?,?,?)""",
                         (model, effort, seconds, usage.get("input_tokens"), usage.get("output_tokens"),
                          usage.get("cached_input_tokens"), outcome, now()))

    def _save_analysis(self, project, fingerprints, row, *, owner_review=False):
        score = row.get("score")
        if type(score) is not int or not 0 <= score <= 100:
            raise CodexError("Недопустимая оценка выполнимости")
        from .assessment import decision
        row.update(decision(self,project,row,owner_review=owner_review))
        row["resources"] = resources(self)
        reason = str(row.get("reason", ""))[:600]
        result = json.dumps(row, ensure_ascii=False)
        with self.store.connection(immediate=True) as db:
            db.executemany("INSERT OR REPLACE INTO project_analysis VALUES(?,?,?,?,?,?)",
                           ((project.platform, project.id, key, score, result, now())
                            for key in fingerprints))
            db.execute("UPDATE projects SET status='analyzed',reason=? WHERE platform=? AND id=? AND status<>'offered'",
                       (reason, project.platform, project.id))
            if row["decision"] != "APPROVE":
                db.execute("""UPDATE offers SET status='needs_review',detail=?,changed_at=?
                    WHERE platform=? AND project_id=? AND status IN ('draft','approved') AND attempted_at IS NULL""",
                    (row["decision_reason"],now(),project.platform,project.id))
        draft = row.get("draft")
        if row["decision"] != "APPROVE":
            self.store.event("Оценка проекта", f"{project.platform}/{project.id} {row['decision']} — {row['decision_reason']}")
            return
        settings = self.store.settings()
        if not isinstance(draft, dict):
            return
        title, body, price, days = (draft.get(k) for k in ("title", "body", "price", "days"))
        if isinstance(body, str) and not body.lstrip().startswith("Предварительное предложение."):
            body = "Предварительное предложение. Объём, цену и срок подтвержу после уточнения условий. " + body
        if (not isinstance(title, str) or not isinstance(body, str)
                or not 5 <= len(title.strip()) <= 80 or not 100 <= len(body.strip()) <= 2000
                or type(price) is not int or type(days) is not int
                or not self.store.settings()["min_budget"] <= price <= (project.budget_max or 0)
                or days < 1
                or any(pattern.search(title + "\n" + body) for pattern in (_CONTACT, _RISKY))
                or PRIVATE.search(title + " " + body) or has_credentials(title + "\n" + body)):
            self.store.event("Нужна проверка черновика", f"{project.platform}/{project.id}")
            return
        if self.store.offer(project.platform, Proposal(project.id, title.strip(), body.strip(), price, days), fingerprint(project)):
            self.store.event("Подготовлен отклик", f"{project.platform}/{project.id}")

    async def send_one(self, *, project_id=None, trial_ticket=None):
        if not self.external_writes:
            return False
        async with self._platform_io:
            settings = self.store.settings()
            sandbox = self.store.simulation and settings["mode"] == "sandbox"
            semi = settings["mode"] == "semi_auto"
            live = bool(self.live and settings["mode"] == "live_acceptance" and self.live.can_send())
            trial = trial_ticket is not None
            if trial and not (semi and project_id and not self.live):
                return False
            if ((not (sandbox or live or trial) and (not settings["mvp_verified"] or settings["mode"] not in {"full_auto", "semi_auto"}))
                    or settings["paused"] or settings["halted"] or settings["draining"] or self.stopped()):
                return False
            rows = self.store.query("""SELECT o.*,p.title AS project_title,p.description AS project_description
                FROM offers o JOIN projects p ON p.platform=o.platform AND p.id=o.project_id
                WHERE o.status=? AND o.attempted_at IS NULL AND o.created_at>=? AND o.price>=?
                AND (? IS NULL OR (o.platform='kwork' AND o.project_id=?))
                AND (p.status='analyzed' OR (?=1 AND p.status='candidate'))
                AND o.days>=1 AND o.price<=p.budget_max
                ORDER BY CASE WHEN ?=1 AND o.days<=2 AND o.price BETWEEN 500 AND 3000 THEN 0 ELSE 1 END,
                    coalesce((SELECT coalesce(json_extract(a.result,'$.secondary_review.original_score'),a.score)
                    FROM project_analysis a WHERE a.platform=o.platform AND a.project_id=o.project_id
                    ORDER BY a.created_at DESC LIMIT 1),0) DESC, o.created_at LIMIT 40""",
                    ("approved" if semi else "draft", settings["auto_since"], settings["min_budget"], project_id, project_id, live,
                     settings["cold_start"]))
            if not sandbox and not semi and not live:
                from .assessment import supports_offer
                rows = [item for item in rows if supports_offer(self, " ".join(
                    item[k] for k in ("project_title", "project_description", "title", "body")))]
            row = next((item for item in rows if (sandbox and item["platform"] == "sandbox")
                        or (not sandbox and item["platform"] == "kwork" and (not live or
                            supported_for_auto(item["project_title"], item["project_description"])))), None)
            if not row:
                return False
            adapter = self.platforms.get(row["platform"])
            if adapter is None:
                return False
            if adapter.name == "kwork" and not self.store.kwork_connects_available():
                return False
            proposal = Proposal(row["project_id"], row["title"], row["body"], row["price"], row["days"])
            if trial:
                with self.store.connection() as db:
                    if not self.store.trial_offer_matches(db, trial_ticket, proposal):
                        return False
            elif not live and getattr(adapter, "requires_release", False) and not self.can_release(adapter.name, "submit"):
                return False
            if live or trial or getattr(adapter, "requires_release", False):
                versions = self.store.query("SELECT detail_digest FROM offer_versions WHERE platform=? AND project_id=?",
                                            (adapter.name, proposal.project_id))
                current = await adapter.detail(proposal.project_id)
                if (not versions or versions[0]["detail_digest"] != fingerprint(current) or current.platform != adapter.name or current.id != proposal.project_id
                        or not eligible(current, settings)[0] or proposal.price > (current.budget_max or 0)
                        or not self._cached(adapter.name, proposal.project_id, fingerprint(current, self._analyzer_version()))):
                    self.store.finish_offer(adapter.name, proposal.project_id, "needs_review", "Карточка изменилась")
                    self.store.event("Нужна проверка черновика", f"{adapter.name}/{proposal.project_id}: изменилось ТЗ")
                    return False

            def before_click():
                if live and not self.live.can_send():
                    raise PermissionError("Разовая приёмка приостановлена")
                if not (live or trial) and getattr(adapter, "requires_release", False) and not self.can_release(adapter.name, "submit"):
                    raise PermissionError("Возможность отправки не подтверждена для текущей версии")
                self.store.before_click(adapter.name, proposal.project_id, self.stopped, limited=live,
                                        trial_ticket=trial_ticket, proposal=proposal)

            try:
                result = await adapter.submit(proposal, before_click)
            except PermissionError:
                return False
            except (PlatformError, OSError) as exc:
                self.store.finish_offer(adapter.name, proposal.project_id, "unknown", str(exc), only_started=True)
                self.store.update(paused=True)
                return False
            self.store.finish_offer(adapter.name, proposal.project_id, result.state, result.detail,
                                    observed_connects=result.observed_connects)
            self.store.event("Состояние отклика", f"{adapter.name}/{proposal.project_id}: {result.state}. {result.detail}")
            if result.state == "blocked" and result.detail.startswith("PORTFOLIO_REQUIRED: "):
                category = result.detail.removeprefix("PORTFOLIO_REQUIRED: ")
                self.store.event("Требуется портфолио Kwork",
                                 f"Рубрика: {category}. https://kwork.ru/projects/{proposal.project_id}/view. Отклик не отправлен; загрузите подходящие работы вручную.")
            if result.state in ("unknown", "blocked") and any(flag in result.detail.casefold()
                for flag in ("http_403", "http_429", "http 403", "http 429", "captcha", "challenge", "ограничил доступ")):
                self.stop()
            return True

    async def reconcile(self):
        async with self._platform_io:
            if self.stopped():
                return 0
            found = 0
            for row in self.store.query("SELECT * FROM offers WHERE status='unknown' ORDER BY changed_at LIMIT 3"):
                adapter = self.platforms.get(row["platform"])
                if self.stopped():
                    break
                if adapter:
                    try:
                        result = await adapter.reconcile(row["project_id"])
                    except (OSError, PlatformError) as exc:
                        self.store.error("Сверка", str(exc))
                        result = None
                    if result is True:
                        self.store.finish_offer(adapter.name, row["project_id"], "sent", "Подтверждено сверкой истории")
                        found += 1
                    else:
                        self.store.write("UPDATE offers SET changed_at=? WHERE platform=? AND project_id=? AND status='unknown'",
                                         (now(), adapter.name, row["project_id"]))
            return found

    def can_release(self, platform, capability):
        from .release import version
        grant = self.store.settings()["release"]
        return bool(grant and grant.get("version") == version()
                    and capability in grant.get("capabilities", {}).get(platform, []))
