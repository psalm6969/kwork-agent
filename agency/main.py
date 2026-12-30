"""Windows-friendly CLI and single-worker runtime."""
import argparse
import asyncio
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import sys

from .codex import CODEX_SLOTS, Codex, CodexError
from .engine import Agency
from .kwork import Kwork
from .orders import OrderError, OrderExecutor
from .platform import PlatformError
from .store import Store
from .release import permits_kwork
from .resilience import StageRetries

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
STOP = STATE / "stop.flag"
SKILLS = ROOT / "skills"


def read_config(path=ROOT / ".env"):
    if not path.is_file():
        return {}
    result = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, delimiter, value = line.partition("=")
        if delimiter and key.strip() in {"TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_ID"}:
            result[key.strip()] = value.strip()
    return result


@contextmanager
def single_worker(state=STATE):
    state.mkdir(exist_ok=True)
    with (state / "worker.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"1")
        lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError("Другой процесс Kwork AI Agency уже запущен") from None
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


async def scheduler(agency, telegram=None):
    if isinstance(agency.codex,Codex):
        async with agency.codex.probe_scope():
            return await _scheduler(agency,telegram)
    return await _scheduler(agency,telegram)


async def _scheduler(agency,telegram):
    loop = asyncio.get_running_loop()
    stages = StageRetries(agency)
    last_backup = 0
    bridge = None
    if "kwork" in getattr(agency, "platforms", {}) and agency.external_writes:
        from .market_orders import MarketOrders

        bridge = MarketOrders(agency)
    try:
        while not agency.stopped():
            settings = agency.store.settings()
            if settings["halted"]:
                break
            process = getattr(agency, "process_batch", agency.process_one)
            if not settings["paused"]:
                await stages.run("Очередь исполнения и QA", process, 3)
            if settings["draining"]:
                if not agency.store.query("SELECT 1 FROM tasks WHERE kind='order' AND state IN ('running','pending') LIMIT 1"):
                    agency.store.update(paused=True, draining=False)
                    agency.store.event("Текущие заказы завершены, поставлена пауза")
                await asyncio.sleep(3)
                continue
            if agency.stopped():
                break
            if agency.store.query("SELECT 1 FROM offers WHERE status='unknown' LIMIT 1"):
                await stages.run("Kwork · сверка откликов", agency.reconcile, 120)
            interval = settings["scan_minutes"] * 60
            if not settings["paused"]:
                if bridge and settings["mode"] == "full_auto":
                    await stages.run("Kwork · цикл заказов", bridge.full_auto_cycle, interval)
                scanned, _ = await stages.run("Scout", agency.scan, interval)
                initial_scan = scanned and getattr(getattr(agency, "last_scout_report", None), "mode", None) == "initial"

                async def schedule_analysis():
                    agency.schedule_analysis()

                if scanned and not initial_scan:
                    await stages.run("Постановка AI-анализа", schedule_analysis, 3)
                if not initial_scan and not agency.stopped():
                    await stages.run("Kwork · отправка откликов", agency.send_one, 120)
            if loop.time() - last_backup > 3600:
                last_backup = loop.time()
                try:
                    await asyncio.to_thread(agency.store.backup)
                except (OSError, sqlite3.Error, RuntimeError) as exc:
                    agency.store.error("Резервная копия", type(exc).__name__)
            if telegram:
                try:
                    await telegram.notifications()
                except Exception as exc:
                    agency.store.error("Уведомление Telegram", type(exc).__name__)
            await asyncio.sleep(3)
    finally:
        agency.store.event("Локальный планировщик остановлен")


def check_trial(store):
    if store.query("SELECT 1 FROM sqlite_master WHERE name='step_trials'") and store.query(
            "SELECT 1 FROM step_trials WHERE phase NOT IN ('done','cancelled')"):
        raise RuntimeError("Идёт пошаговое испытание. Общий планировщик отключён.")


async def run_worker(agency, executor, local, codex_enabled):
    if agency.stopped() or agency.store.settings()["halted"]:
        raise RuntimeError("Остановка сохранена. Снимите её командой resume.")
    check_trial(agency.store)
    agency.store.recover()
    if agency.intelligent and not local:
        from .project_container import ContainerProject, IMAGE, image_ready
        from .wasm import PythonGuest, GuestError
        try:
            agency.intelligent.guest = await asyncio.to_thread(PythonGuest, fuel=120_000_000_000)
        except (GuestError, ImportError, OSError, RuntimeError) as exc:
            agency.store.error("WASI", str(exc))
        agency.container_ready = await asyncio.to_thread(image_ready)
        if agency.container_ready:
            agency.intelligent.project_runtime = ContainerProject(IMAGE, wsl=True)
    if codex_enabled:
        try:
            auth = await agency.codex.check_login()
        except CodexError:
            auth = False
        agency.store.event("Запуск", f"Codex ChatGPT: {'доступен' if auth else 'вход не подтверждён'}")
    configs = read_config()
    telegram = None
    if not local and not configs.get("TELEGRAM_BOT_TOKEN"):
        raise RuntimeError("Для Telegram заполните .env либо используйте run --local.")
    if local:
        agency.store.update(mode="dry_run", auto_since="")
    else:
        from .telegram import Telegram
        try:
            owner = int(configs.get("TELEGRAM_OWNER_ID", "0"))
            if owner <= 0:
                raise ValueError
            telegram = Telegram(configs["TELEGRAM_BOT_TOKEN"], owner, agency, executor)
        except (KeyError, ValueError):
            raise RuntimeError("Неверная локальная конфигурация Telegram") from None
    print("Агентство запущено. Режим " + agency.store.settings()["mode"], flush=True)
    async def poll_telegram():
        for attempt in range(3):
            if agency.stopped():
                return
            try:
                await telegram.run()
                return
            except Exception as exc:
                agency.store.error("Опрос Telegram", type(exc).__name__)
                if attempt < 2:
                    await asyncio.sleep((attempt + 1) * 15)

    worker = asyncio.create_task(scheduler(agency, telegram))
    work = {worker, asyncio.create_task(poll_telegram())} if telegram else {worker}
    try:
        await worker
    finally:
        for task in work:
            if not task.done():
                task.cancel()
        await asyncio.gather(*work, return_exceptions=True)


async def execute(args, store):
    codex = Codex(SKILLS, concurrency=store.settings()["max_ai_concurrency"], slot_dir=CODEX_SLOTS)
    enabled = args.command == "run" and not args.no_ai
    orders = OrderExecutor(ROOT / "orders", store)
    only_local = args.command == "run" and args.intelligent_local
    platform_dry_run = args.command == "run" and args.kwork_order_dry_run
    semi_auto = args.command == "run" and args.semi_auto
    read_modes = {"dry_run", "semi_auto", "full_auto"}
    permit = permits_kwork(store, STOP, modes=read_modes, writes=not platform_dry_run and args.command == "run")
    if args.command == "scan" or platform_dry_run or (args.command == "run" and not args.local):
        if not permit("scan"):
            Kwork.check_access()
    intelligent = None
    if sum((only_local, platform_dry_run, semi_auto)) > 1:
        raise RuntimeError("Выберите один профиль исполнения")
    if only_local or platform_dry_run or semi_auto:
        if semi_auto and (args.local or STOP.is_file() or store.settings()["halted"] or store.settings()["paused"]):
            raise RuntimeError("Запуск SEMI AUTO требует отдельной команды владельца после снятия остановки")
        if not semi_auto and (not args.local or not enabled or STOP.is_file() or store.settings()["halted"]):
            raise RuntimeError("Локальный интеллектуальный DRY RUN требует явного запуска владельцем при снятой паузе")
        from .intelligent import IntelligentOrders

        if enabled:
            intelligent = IntelligentOrders(orders, codex, None, STATE / "local-tool-library",
                                             local_dry_run=not semi_auto, semi_auto=semi_auto)
    local_worker = args.command == "run" and args.local
    if args.command == "run" and not args.local and not semi_auto and enabled:
        from .intelligent import IntelligentOrders

        intelligent = IntelligentOrders(orders, codex, None, STATE / "local-tool-library", full_auto=True)
    agency = Agency(store, [] if only_local or (local_worker and not platform_dry_run) else [Kwork(permit=permit, require_authenticated=True, connect_budget=store.kwork_connects_available,
                                                                 update_connects=store.check_observed_kwork_connects)], codex if enabled else None, STOP, orders, intelligent,
                    external_writes=not (local_worker or platform_dry_run), allow_full_auto=not semi_auto)
    if args.command == "doctor":
        from .browser_profile import CHROME_PROFILE

        try:
            auth = await codex.check_login()
        except CodexError:
            auth = False
        browser = Kwork()
        print(json.dumps({"codex_chatgpt": auth, "chrome_profile": CHROME_PROFILE.is_dir(),
                          "browser": browser.browser.name, "browser_profile_exists": browser.profile.is_dir(),
                          "telegram_configured": bool(read_config().get("TELEGRAM_BOT_TOKEN")),
                          "agency_skills": len(list(SKILLS.glob("*/SKILL.md")))}, ensure_ascii=False))
    elif args.command == "scan":
        total, suitable = await agency.scan()
        print(json.dumps({"projects": total, "matching": suitable, "coverage": agency.last_scout_report.text() if agency.last_scout_report else None}, ensure_ascii=False))
        return int(total == 0)
    elif args.command == "ai-smoke":
        result = await codex.analyze([{"project_id": "fixture/101", "title": "Сверка выгрузок Excel",
                                      "description": "Две книги с ID и суммами. Нужны расхождения и контрольный итог.",
                                      "desired_budget": 1000, "maximum_budget": 1500}])
        rows = result.data.get("projects")
        if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("project_id") != "fixture/101":
            raise CodexError("Пробный результат не соответствует схеме")
        agency._usage(result.model, result.effort, result.seconds, result.usage, "ok")
        store.event("Codex: пробный вызов выполнен", result.model)
        print(json.dumps({"model": result.model, "usage": result.usage, "schema_verified": True}))
    elif args.command == "run":
        with single_worker():
            check_trial(store)
            if args.local:
                await run_worker(agency, orders, args.local, enabled)
            else:
                from .sandbox import run_lease
                with run_lease(STATE / "telegram-operator"):
                    if semi_auto:
                        store.update(mode="semi_auto", auto_since="")
                    await run_worker(agency, orders, args.local, enabled)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "doctor", "scan", "ai-smoke", "status", "backup", "stop", "resume", "verify-mvp"):
        sub.add_parser(name)
    cold = sub.add_parser("cold-start")
    cold.add_argument("state", choices=["on", "off"])
    restore = sub.add_parser("restore-copy")
    restore.add_argument("source", type=Path)
    restore.add_argument("target", type=Path)
    market = sub.add_parser("market-sync", help="Synchronize one released read operation without starting the scheduler.")
    market.add_argument("section", choices=["order", "thread", "preview"])
    market.add_argument("remote_id", nargs="?")
    market.add_argument("--advance", action="store_true", help="Подготовить следующий локальный этап подтверждённого заказа.")
    intake = sub.add_parser("market-import", help="Create a local order from a previously verified snapshot.")
    intake.add_argument("remote_id")
    intake.add_argument("requirements", type=Path)
    check_action = sub.add_parser("market-reconcile", help="Reconcile an uncertain marketplace operation using read-only evidence.")
    check_action.add_argument("action_id")
    register_ref = sub.add_parser("market-register", help="Save a validated Kwork reference locally without opening it.")
    register_ref.add_argument("section", choices=["order", "thread"])
    register_ref.add_argument("address")
    probe = sub.add_parser("market-probe", help="Read one owner-approved Kwork page in DRY RUN.")
    probe.add_argument("section", choices=["order", "thread"])
    probe.add_argument("remote_id")
    probe.add_argument("--owner-authorized-read", action="store_true")
    action = sub.add_parser("market-execute", help="Execute only the exact approved and released operation.")
    action.add_argument("action_id")
    action.add_argument("--acceptance", action="store_true", help="Одна явно согласованная операция для технической приёмки.")
    run = sub.add_parser("run")
    run.add_argument("--local", action="store_true", help="Dry run without Telegram.")
    run.add_argument("--no-ai", action="store_true", help="Skip Codex invocations.")
    run.add_argument("--intelligent-local", action="store_true", help="Allow local intelligent DRY RUN without any platform adapter.")
    run.add_argument("--kwork-order-dry-run", action="store_true", help="Use the shared executor in local DRY RUN with Kwork writes disabled.")
    run.add_argument("--semi-auto", action="store_true", help="Explicit owner startup of the marketplace worker with per-action gates.")
    create = sub.add_parser("order-create")
    create.add_argument("order_id")
    create.add_argument("kind")
    create.add_argument("source_name")
    create.add_argument("title")
    job = sub.add_parser("order-run")
    job.add_argument("order_id")
    queue = sub.add_parser("order-queue", help="Поставить локальный заказ в очередь без вызова модели.")
    queue.add_argument("order_id")
    args = parser.parse_args()
    try:
        if args.command == "restore-copy":
            print(Store.restore_copy(args.source, args.target))
            return 0
        store = Store(STATE / "agency.sqlite3")
        if args.command == "init":
            print("SQLite ready")
        elif args.command == "status":
            print(json.dumps({
                "settings": store.settings(),
                "projects": store.query("SELECT status,count(*) AS n FROM projects GROUP BY status"),
                "offers": store.query("SELECT project_id,status FROM offers ORDER BY changed_at LIMIT 20"),
            }, ensure_ascii=False))
        elif args.command == "backup":
            print(store.backup())
        elif args.command == "cold-start":
            store.update(cold_start=args.state == "on")
            print("COLD START:", args.state)
        elif args.command == "verify-mvp":
            events = {row["label"] for row in store.query("SELECT DISTINCT label FROM events")}
            required = {"Поиск проектов", "Codex: пробный вызов выполнен", "Telegram: владелец подтверждён"}
            missing = required - events
            if not (STATE / "tests.passed").is_file():
                missing.add("test.ps1")
            if missing or not read_config().get("TELEGRAM_BOT_TOKEN"):
                raise RuntimeError("Проверка ещё не завершена: " + ", ".join(sorted(missing | (
                    {"локальная конфигурация Telegram"} if not read_config().get("TELEGRAM_BOT_TOKEN") else set()
                ))))
            from .release import BROWSER_WRITES, version

            grant = store.settings()["release"]
            current = version()
            receipts = grant.get("live_receipts", {}).get("kwork", {}) if grant.get("version") == current else {}
            remaining = sorted(BROWSER_WRITES - receipts.keys())
            scan_db = STATE / "scout-live-read-only" / "scout.sqlite3"
            scan_ok = False
            if scan_db.is_file():
                from .telegram_views import ReadOnlyStore

                reports = (json.loads(row["report"]) for row in ReadOnlyStore(scan_db).query("SELECT report FROM diagnostic_runs"))
                scan_ok = any(report["implementation"] == current and report["mode"] == "INITIAL SCAN"
                              and report.get("filters", {}).get("rubrics") == store.settings()["scout_rubrics"]
                              and report.get("filters", {}).get("show") == "all"
                              and report.get("listing_order") in {"feed", "published_desc"} and report["pages"] >= 2
                              and report["end"] in {"depth", "exhausted", "visible_end"} for report in reports)
            verified = not remaining and scan_ok
            store.update(mvp_verified=verified)
            print(json.dumps({"mvp_verified": verified, "live_paginated_scan": scan_ok,
                              "missing_live_receipts": remaining}, ensure_ascii=False))
        elif args.command == "stop":
            STOP.touch()
            Agency(store, [], stop_file=STOP).stop()
            print("Остановка сохранена.")
        elif args.command == "resume":
            Agency(store, [], stop_file=STOP).resume()
            print("Остановка снята. Внешние действия выключены.")
        elif args.command == "order-queue":
            if not Agency(store, [], stop_file=STOP).enqueue_order(args.order_id):
                raise RuntimeError("Заказ отсутствует или обработка остановлена")
            print("Заказ поставлен в локальную очередь")
        elif args.command == "market-register":
            from .kwork_exchange import reference
            from .market_orders import MarketOrders

            ref = reference(args.address, "Адрес предоставлен владельцем", args.section)
            if not ref:
                raise ValueError("Неподдерживаемый адрес страницы Kwork")
            identity = MarketOrders(Agency(store, [], stop_file=STOP, external_writes=False)).register_reference("kwork", args.section, ref)
            print(json.dumps({"registered": identity, "kind": args.section}, ensure_ascii=False))
        elif args.command in {"market-sync", "market-import", "market-reconcile", "market-probe", "market-execute"}:
            from .market_orders import MarketOrders
            orders = OrderExecutor(ROOT / "orders", store)
            acceptance = args.command == "market-execute" and args.acceptance
            acceptance_ops = ()
            if acceptance:
                from .market_orders import CAPABILITIES
                from .approvals import Actions

                approved = Actions(store).get(args.action_id)
                if not approved or approved["state"] != "approved":
                    raise PermissionError("Сначала подтвердите конкретное действие в Telegram")
                cap = CAPABILITIES[approved["kind"]]
                acceptance_ops = (cap, "upload_order_file") if approved["kind"] == "delivery" else (cap,)
            permit = permits_kwork(store, STOP, modes={"dry_run", "semi_auto", "full_auto"},
                                   writes=args.command == "market-execute", acceptance=acceptance_ops)
            agency = Agency(store, [] if args.command == "market-import" else [Kwork(permit=permit, require_authenticated=True, connect_budget=store.kwork_connects_available)], stop_file=STOP, orders=orders,
                            external_writes=args.command == "market-execute")
            if agency.stopped() or store.settings()["halted"]:
                raise RuntimeError("Остановка сохранена. Синхронизация и импорт отключены")
            bridge = MarketOrders(agency)
            if args.command == "market-probe":
                settings = store.settings()
                if not args.owner_authorized_read or settings["mode"] != "dry_run" or settings["paused"]:
                    raise PermissionError("Нужно отдельное разрешение владельца на просмотр конкретной страницы в DRY RUN")
                row = bridge.record("kwork", args.section, args.remote_id)
                read = agency.platforms["kwork"].read_order if args.section == "order" else agency.platforms["kwork"].read_conversation
                with single_worker():
                    if agency.stopped():
                        raise PermissionError("Действует экстренная остановка")
                    details = asyncio.run(read(bridge.ref(row)))
                from .release import version

                result = {"section": args.section, "id": args.remote_id, "brief_present": bool(details.brief),
                          "messages": len(details.messages), "attachments": len(details.attachments), "version": version()}
                store.event("Разовая проверка чтения Kwork", json.dumps(result, ensure_ascii=False))
            elif args.command == "market-execute":
                with single_worker():
                    check_trial(store)
                    outcome = asyncio.run(bridge.execute_approved(args.action_id, acceptance=acceptance))
                result = asdict(outcome)
            elif args.command == "market-import":
                spec = json.loads(args.requirements.read_text(encoding="utf-8"))
                if not isinstance(spec, dict) or not spec.get("kind"):
                    raise ValueError("Файл требований должен задавать тип исполнения")
                result = {"local_order": asyncio.run(bridge.import_order("kwork", args.remote_id, spec))}
            elif args.command == "market-reconcile":
                with single_worker():
                    store.recover_action(args.action_id)
                    confirmed = asyncio.run(bridge.reconcile_action(args.action_id))
                    action = bridge.actions.get(args.action_id)
                    result = {"confirmed": confirmed, "state": action["state"] if action else None}
            elif args.advance:
                if args.section != "order" or not args.remote_id:
                    raise ValueError("--advance требует раздел order и идентификатор заказа")
                result = asyncio.run(bridge.advance("kwork", args.remote_id))
            elif args.section == "preview":
                if args.remote_id:
                    raise ValueError("Превью читаются только списком")
                result = {"previews": asyncio.run(bridge.refresh_previews("kwork"))}
            elif args.remote_id:
                details = asyncio.run(bridge.refresh_details("kwork", args.section, args.remote_id))
                result = {"messages": len(details.messages), "attachments": len(details.attachments)}
            else:
                result = {"records": asyncio.run(bridge.refresh("kwork", args.section))}
            print(json.dumps(result, ensure_ascii=False))
        elif args.command in {"order-create", "order-run"}:
            executor = OrderExecutor(ROOT / "orders", store)
            if args.command == "order-create":
                intake = {"kind": args.kind, "source": args.source_name}
                if args.kind in {"intelligent", "intelligent_bi", "intelligent_system"}:
                    intake["attachments"] = [args.source_name]
                print(executor.create(args.order_id, args.title, intake))
            else:
                result = executor.run(args.order_id)
                print(json.dumps(asdict(result), default=str, ensure_ascii=False))
                return int(result.status != "qa_passed")
        else:
            return asyncio.run(execute(args, store))
    except KeyboardInterrupt:
        return 130
    except (RuntimeError, OrderError, OSError, ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
