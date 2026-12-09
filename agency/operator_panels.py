"""Telegram navigation and read-only projections for operator cards."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .dag import ROLES


GROUPS = {
    "work": ("Работа", (("Заказы", "orders"), ("Задачи", "tasks"), ("Агенты", "agents"), ("Сообщения", "messages"),
                       ("Подтверждения", "approvals"))),
    "market": ("Продажи", (("CLIENT_ACQUISITION", "acquisition"), ("Проекты", "projects"), ("Отчёт Scout", "scout"), ("Отправленные отклики", "offers"),
                          ("Черновики откликов", "offer_review"))),
    "stats": ("Отчёты", (("Статистика", "dashboard"), ("Периодический отчёт", "report"), ("Ресурсы Codex", "usage"),
                        ("Финансы", "finance"), ("Журнал", "logs"))),
    "control": ("Управление", (("Режимы", "modes"), ("Коннекты Kwork", "connects"), ("Очереди", "queues"), ("Настройки", "settings"), ("Пауза", "pause"),
                               ("Завершить текущие", "drain"), ("Ручной режим", "manual"), ("Экстренная остановка", "stop"),
                               ("Sandbox", "sandbox"), ("Справка", "help"))),
}


def keyboard(items, *, back="hub:home"):
    buttons = [InlineKeyboardButton(text=label, callback_data=data) for label, data in items]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if back:
        rows.append([InlineKeyboardButton(text="‹ Меню", callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home():
    return keyboard([(value[0], f"hub:{key}") for key, value in GROUPS.items()], back=None)


def agent_info(store, role):
    from .portfolio_catalog import for_role

    history = store.query("""SELECT workflow,node,state,started_at,ended_at FROM dag_runs
        WHERE role=? ORDER BY (state='running') DESC,started_at DESC LIMIT 5""", (role,))
    recent = store.query("""SELECT c.model,c.effort,c.pid FROM codex_runs c JOIN dag_runs d ON d.id=c.task_run
        WHERE d.role=? AND c.started_at IS NOT NULL ORDER BY (c.state='running') DESC,c.started_at DESC LIMIT 1""", (role,))
    totals = store.query("""SELECT count(*) AS calls, coalesce(sum(json_extract(c.usage,'$.input_tokens')),0) AS incoming,
        coalesce(sum(json_extract(c.usage,'$.output_tokens')),0) AS outgoing,
        coalesce(sum(json_extract(c.usage,'$.cached_input_tokens')),0) AS cached
        FROM codex_runs c JOIN dag_runs d ON d.id=c.task_run WHERE d.role=? AND c.started_at IS NOT NULL""", (role,))[0]
    item = recent[0] if recent else {"model": ROLES[role][1], "effort": "нет записи"}
    state = "на паузе" if store.control_paused("role", role) else (history[0]["state"] if history else "ожидает задания")
    label = "Модель из журнала" if recent else "Модель по маршруту"
    text = f"{role}\n{ROLES[role][0]}\n{label} · {item['model']}\nReasoning effort · {item['effort']}\nСостояние · {state}\n"
    active = [entry for entry in history if entry["state"] == "running"]
    text += "Текущая задача · " + (f"{active[0]['workflow']} / {active[0]['node']}" if active else "—") + "\n"
    text += f"Codex · {totals['calls']} запусков · {totals['incoming']}/{totals['outgoing']} токенов · кеш {totals['cached']}\n"
    demos = for_role(role)
    if demos:
        text += "Релевантные демонстрации · " + " · ".join(demos) + "\n"
    if history:
        text += "\nИстория работы\n" + "\n".join(f"{r['workflow']} / {r['node']} · {r['state']} · {r['started_at'][:19]}Z" for r in history)
    return text[:3700]
