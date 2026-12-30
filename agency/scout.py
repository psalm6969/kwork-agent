"""Pagination and reporting for the existing Scout role."""
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json

from .platform import PlatformError, ProjectPage

SCOUT_RUBRICS = {"favorites": "Любимые", "all": "Все"}
SCOUT_OFFERS = {"all": "Все предложения", "new": "Новые"}
SCOUT_RECHECK_MINUTES = 60


def published_at(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds") if stamp.tzinfo else None


def content_hash(project):
    values = [" ".join(project.title.split()), " ".join(project.description.split()), project.budget_min,
              project.budget_max, project.category]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


@asynccontextmanager
async def scout_transport(adapter, **filters):
    session = getattr(adapter, "scout_session", None)
    if callable(session):
        async with session(**filters) as fetch:
            yield fetch
    else:
        yield getattr(adapter, "scan_page", None)


async def walk_pages(adapter, depth, stopped, *, cursor=None, visited=(), pages=0, fetch=None):
    visited = set(visited)
    if fetch is None:
        fetch = getattr(adapter, "scan_page", None)
    if not callable(fetch):
        if not stopped() and not pages:
            projects = await adapter.scan()
            yield ProjectPage(tuple(projects), end_reason="scope_limited"), None, getattr(adapter, "last_scan_pages", 1)
        return
    while pages < depth and not stopped():
        if cursor in visited:
            raise PlatformError("Источник повторил курсор страницы Scout")
        visited.add(cursor)
        page = await fetch(cursor, order="published_desc")
        pages += 1
        yield page, cursor, pages
        cursor = page.next_cursor
        if cursor is None:
            break


def listing_order(orders):
    values = set(orders)
    return next(iter(values)) if len(values) == 1 else "mixed" if values else "unknown"


async def scan_pages(adapter, depth, stopped):
    discovered = {}
    pages = 0
    feed_order = False
    if not stopped():
        async with scout_transport(adapter) as fetch:
            async for page, _, pages in walk_pages(adapter, depth, stopped, fetch=fetch):
                feed_order |= page.order == "feed"
                for project in page.projects:
                    keep_project(discovered, project)
    return (list(discovered.values()) if feed_order else newest(discovered.values())), pages


def newest(projects):
    return sorted(projects, key=lambda p: published_at(p.published_at) or "", reverse=True)


def keep_project(discovered, project):
    key = project.platform, project.id
    previous = discovered.get(key)
    if previous is None:
        discovered[key] = project
        return
    best, other = (project, previous) if len(project.description) > len(previous.description) else (previous, project)
    discovered[key] = replace(best, published_at=best.published_at or other.published_at, category=best.category or other.category,
                              budget_min=best.budget_min if best.budget_min is not None else other.budget_min,
                              budget_max=best.budget_max if best.budget_max is not None else other.budget_max,
                              proposal_count=project.proposal_count if project.proposal_count is not None else previous.proposal_count,
                              connect_cost=project.connect_cost if project.connect_cost is not None else previous.connect_cost)


@dataclass
class ScanReport:
    started_at: str
    pages: int = 0
    new: int = 0
    known: int = 0
    passed: int = 0
    rejected: int = 0
    ai_queued: int = 0
    ai_projects: int = 0
    seconds: float = 0
    reasons: Counter = field(default_factory=Counter)
    free_connects: int | None = None
    connects_note: str = ""
    next_scan: str | None = None
    basis: str = ""
    mode: str = ""
    changed: int = 0
    unchanged: int = 0
    resumed: bool = False
    ends: dict = field(default_factory=dict)
    scopes: dict = field(default_factory=dict)
    requested_depth: int | None = None
    ai_calls: int | None = None
    orders: dict = field(default_factory=dict)
    filters: dict = field(default_factory=dict)

    @property
    def total(self):
        return self.new + self.known

    def text(self):
        reasons = "\n".join(f"• {name} — {count}" for name, count in Counter(self.reasons).most_common()) or "—"
        balance = str(self.free_connects) if self.free_connects is not None else "не подтверждён"
        note = f" ({self.connects_note})" if self.connects_note else ""
        subtitle = f"\n{self.basis}" if self.basis else ""
        mode = f" · {self.mode.upper()} SCAN" if self.mode else ""
        continuation = " · продолжен" if self.resumed else ""
        endings = {"exhausted": "конец выдачи", "depth": "достигнут предел глубины, покрытие ограничено", "scope_limited": "граница разрешённого режима",
                   "visible_end": "последняя видимая страница", "unknown_end": "наличие следующей страницы не подтверждено", "paused": "точка продолжения сохранена",
                   "cursor_repeated": "источник повторил курсор", "failed": "чтение остановлено из-за ошибки",
                   "coverage_pending": "граница покрытия не найдена, проход сохранён"}
        scopes = {"two-starting-views": "две стартовые выдачи Kwork", "verified-pagination": "постраничный доступ Kwork"}
        orders = {"feed": "порядок выдачи", "published_desc": "сначала новые",
                  "mixed": "порядок менялся", "unknown": "порядок не подтверждён"}
        outcome = "\n".join(f"{name} · {scopes.get(self.scopes.get(name), self.scopes.get(name, ''))} · "
                            f"{orders[self.orders.get(name, 'unknown')]} · {endings.get(state, state)}"
                            for name, state in self.ends.items())
        views = []
        for name, view in self.filters.items():
            rubrics, show = SCOUT_RUBRICS[view["rubrics"]], SCOUT_OFFERS[view["show"]]
            status = f"{view['pages']} стр." if view["pages"] else "выдача не подтверждена"
            views.append(f"{name} · рубрики «{rubrics}» · показать «{show}» · {status}")
        outcome = "\n".join(part for part in (outcome, *views) if part)
        depth = f" · запрошено {self.requested_depth}" if self.requested_depth is not None else ""
        calls = self.ai_calls if self.ai_calls is not None else "нет данных"
        return (f"Scout · {self.total} проектов · страниц {self.pages}{depth}{subtitle}\n"
                f"Новых {self.new} · известных {self.known} · изменились {self.changed} · без изменений {self.unchanged}{mode}{continuation}\n"
                f"Прошли фильтр {self.passed} · отклонены {self.rejected}\n"
                f"Причины\n{reasons}\nДобавлено в AI-очередь {self.ai_queued} · передано AI {self.ai_projects} · вызовов {calls}\n"
                f"Бесплатный остаток {balance}{note}\nПоиск {self.seconds:.1f} с · следующий цикл "
                f"{self.next_scan or 'не запланирован'}" + (f"\n{outcome}" if outcome else ""))
