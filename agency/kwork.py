"""Kwork's standard browser UI. Never exports the Chrome session."""
from contextlib import asynccontextmanager, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import asyncio
from functools import partial
import re
import threading
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit

from playwright.sync_api import Error, sync_playwright

from stage0_kwork_read import BASE, StopRead, open_page, public_projects, assert_session
from .browser_profile import browser_profile
from .platform import PlatformError, Project, ProjectPage, Proposal, Submission, drain_thread
from .kwork_exchange import Exchange

_PROFILE_LOCK = threading.Lock()
_MONEY = r"([\d][\d \u00a0\u202f]*)\s*(?:₽|руб)"
_PAYMENT = re.compile(
    r"купить\s+коннект|недостаточно\s+коннект|пополнить\s+баланс|"
    r"оплатить\s+(?:отклик|продвижение)|\bплатный\s+отклик|будет\s+списано.{0,25}(?:₽|руб)", re.I,
)
_ACCESS = re.compile(r"подтвердите, что вы не робот|доступ запрещ[её]н|проект уже закрыт|проверка браузера", re.I)
_FREE_COUNTS = (
    re.compile(r"^(?:доступно\s+)?бесплатн(?:ых|ые) коннект(?:ов|ы)\s*[:—-]?\s*(\d{1,4})$", re.I),
    re.compile(r"^(?:доступно\s+)?(\d{1,4})\s+бесплатн(?:ый|ых) коннект(?:ов|а)?$", re.I),
)
_FREE_DEBIT = re.compile(r"^(?:за отклик\s+)?(?:будет\s+)?списа(?:н|но)\s+1\s+бесплатный коннект\.?$", re.I)
_CONNECT_DEBIT = re.compile(r"(?:списа(?:н(?:о)?|но)|стоит|потребуется)\s+(\d+)\s+(?:бесплатн\w*\s+)?коннект", re.I)
_TOTAL_CONNECTS = re.compile(r"(?:доступно\s+(?:всего\s+)?коннектов|всего\s+коннектов|общий остаток)\s*[:—-]?\s*\d", re.I)
_PAID_COUNTS = re.compile(r"^(?:доступно\s+)?(?:платных|купленных) коннектов\s*[:—-]?\s*(\d{1,4})$", re.I)
_TOTAL_COUNT = re.compile(r"^(?:доступно\s+(?:всего\s+)?коннектов|всего\s+коннектов|общий остаток)\s*[:—-]?\s*(\d{1,4})$", re.I)


@dataclass(frozen=True)
class ConnectBalance:
    free: int | None = None
    paid: int | None = None
    total: int | None = None
    note: str = ""


def parse_balance(text, explicit_free=None):
    lines = [" ".join(line.split()) for line in text.splitlines()]
    buckets = [{int(m[1]) for line in lines for pattern in patterns if (m := pattern.fullmatch(line))}
               for patterns in (_FREE_COUNTS, (_PAID_COUNTS,), (_TOTAL_COUNT,))]
    if explicit_free is not None:
        buckets[0].add(explicit_free)
    if any(len(values) > 1 for values in buckets):
        return ConnectBalance(note="противоречивые значения остатка")
    free, paid, total = (next(iter(values), None) for values in buckets)
    if total is not None and (free is not None and free > total or paid is not None and paid > total
                              or free is not None and paid is not None and free + paid != total):
        return ConnectBalance(note="противоречивые значения остатка")
    return ConnectBalance(free, paid, total)


_NEWEST = re.compile(r"^(?:Сначала новые|Новые сначала|По дате публикации\s*[:—-]\s*от новых к старым)$", re.I)
_NEXT = re.compile(r"^(?:Следующая страница|Далее)$", re.I)
_EMPTY = re.compile(r"^(?:Проекты не найдены|Нет доступных проектов)[.!]?$", re.I)
_LIST_PARAMS = {"a", "c", "page", "p", "sort", "order", "orderBy", "sortBy", "direction", "cursor", "view"}
_RUBRIC_PATHS = {"favorites": "/projects?a=1", "all": "/projects?c=all"}
_RUBRIC_RADIOS = {"favorites": "mine", "all": "all"}
_OFFER_LABELS = {"all": "все предложения", "new": "новые"}
_PORTFOLIO_HEADING = re.compile(r"^Загрузите работы в портфолио рубрики$", re.I)


def portfolio_requirement(text):
    if not any(_PORTFOLIO_HEADING.fullmatch(line.strip()) for line in text.splitlines()):
        return None
    match = re.search(r"У вас нет портфолио в рубрике\s+([^\n.]{1,100}?)\s+и в смежных рубриках", text, re.I)
    return match[1].strip() if match else "рубрика не указана"


def connects_observation(text):
    matches = {int(match[1]) for line in text.splitlines() for pattern in _FREE_COUNTS
               if (match := pattern.fullmatch(" ".join(line.split())))}
    if len(matches) == 1:
        return next(iter(matches)), ""
    if matches:
        return None, "противоречивые значения бесплатного остатка"
    if _TOTAL_CONNECTS.search(" ".join(text.split())):
        return None, "показан только общий остаток"
    return None, "отдельная отметка о бесплатном остатке не распознана"


def free_connects(text):
    return connects_observation(text)[0]


def listing_path(href):
    if not href or len(href) > 512:
        raise PlatformError("Следующая страница не распознана")
    uri = urlsplit(urljoin(BASE + "/projects", href))
    if (uri.scheme, uri.netloc, uri.path.rstrip("/")) != ("https", "kwork.ru", "/projects") or uri.fragment:
        raise PlatformError("Ссылка выходит за пределы списка проектов Kwork")
    params = parse_qsl(uri.query, keep_blank_values=True)
    if len(params) != len(dict(params)) or any(
        key not in _LIST_PARAMS or (key == "a" and value != "1")
        or (key == "view" and value not in {"0", "1"})
        or not re.fullmatch(r"[A-Za-z0-9_.~:-]{1,200}", value) for key, value in params
    ):
        raise PlatformError("Параметры страницы Scout не подтверждены")
    return "/projects" + ("?" + urlencode(sorted(params)) if params else "")


def parse_card(project_id: str, title: str, text: str, *, published_at=None, category=None) -> Project:
    def amount(pattern):
        match = re.search(pattern, text, re.I)
        return int(re.sub(r"\D", "", match[1])) if match else None

    desired = amount(r"(?:Желаемый бюджет:\s*(?:до\s*)?|^\s*Цена\s*)" + _MONEY)
    ceiling = amount(r"Допустимый(?: бюджет)?:\s*(?:до\s*)?" + _MONEY)
    if desired is None:
        desired = amount(r"(?m)^\s*Цена\s*" + _MONEY)
    time = re.search(r"Осталось:\s*([^\n]+?)(?:\s*(?:Предложений|Откликов):|$)", text, re.M)
    # The rendered card must contain an explicit label; absence means unknown.
    def explicit_count(pattern):
        values = {int(m[1]) for m in re.finditer(pattern, text, re.I | re.M)}
        return next(iter(values)) if len(values) == 1 else None

    proposals = explicit_count(r"^\s*(?:Предложений|Откликов)(?:\s+на\s+проект)?\s*:\s*(\d+)\s*$")
    cost = explicit_count(r"^\s*(?:Стоимость отклика|Цена отклика|Будет списано|Спишется)\s*:?\s*(\d+)\s+(?:бесплатн\w*\s+)?коннект\w*\.?\s*$")
    relevant = text.split(title, 1)[-1]
    description = re.split(r"Желаемый бюджет:|^\s*Цена\s|Допустимый:|Покупатель:|Осталось:", relevant, maxsplit=1, flags=re.M)[0]
    return Project("kwork", project_id, f"{BASE}/projects/{project_id}/view", title,
                   re.sub(r"\s*(?:Показать полностью|Скрыть)\s*$", "", description.strip()),
                   desired, ceiling or desired, time[1].strip() if time else None, published_at, category,
                   proposals, cost)


class Kwork(Exchange):
    supports_scout_filters = True
    name = "kwork"
    requires_release = True
    access_reason = "Операция рабочего канала Kwork отключена настройками или режимом"

    def __init__(self, profile=None, *, browser=None, permit=None, update_connects=None,
                 require_authenticated=False, connect_budget=None):
        self.browser = browser_profile(browser, profile)
        self.profile = self.browser.path
        self.permit = permit
        self.update_connects = update_connects
        self.require_authenticated = require_authenticated
        self.connect_budget = connect_budget
        self.last_scan_pages = 0
        self.connects_note = ""

    @contextmanager
    def _page(self, *, operation, accept_downloads=False):
        self._require(operation)
        if not self.profile.is_dir():
            raise PlatformError("Профиль Kwork отсутствует")
        with _PROFILE_LOCK, sync_playwright() as playwright:
            self._require(operation)
            try:
                context = self.browser.launch(playwright, accept_downloads=accept_downloads)
                try:
                    yield context.pages[0] if context.pages else context.new_page()
                finally:
                    context.close()
            except StopRead as exc:
                raise PlatformError(str(exc)) from None
            except FileNotFoundError as exc:
                raise PlatformError(str(exc)) from None
            except Error:
                raise PlatformError("Браузер или ожидаемый элемент Kwork недоступен") from None

    @classmethod
    def check_access(cls):
        raise PlatformError(cls.access_reason)

    def _require(self, operation):
        if not self.permit or operation is None or not self.permit(operation):
            self.check_access()

    @staticmethod
    def _id(project_id):
        if not re.fullmatch(r"[0-9]{1,20}", project_id):
            raise PlatformError("Недопустимый ID проекта")

    @property
    def scan_scope(self):
        return "verified-pagination" if self.permit and self.permit("scan_paginated") else "two-starting-views"

    def _read_listing(self, page, *, balance=False):
        if balance and self.update_connects:
            value, self.connects_note = self._read_connects(page)
            self.update_connects(value)
        if page.get_by_text(_EMPTY).filter(visible=True).count():
            return ()
        return tuple(parse_card(card["path"].rsplit("/", 1)[-1], card["title"], card["context"],
                                published_at=card.get("published_at"), category=card.get("category"))
                     for card in public_projects(page))

    @staticmethod
    def _read_connects(page):
        widgets = page.locator("header [data-connects-balance], nav [data-connects-balance], "
                               "aside [data-connects-balance], [role='banner'] [data-free-connects], .connects-points__connects").filter(visible=True)
        candidates = []
        for widget in widgets.all():
            raw = widget.get_attribute("data-free-connects")
            explicit = int(raw) if raw and re.fullmatch(r"\d{1,4}", raw) else None
            text = widget.inner_text()
            count = re.fullmatch(r"\s*Коннекты\s+(\d{1,4})\s+из\s+(\d{1,4})\s*", text)
            if count:
                left, cap = map(int, count.groups())
                if left > cap or explicit is not None and explicit != left:
                    return None, "противоречивые значения бесплатного остатка"
                explicit = left
            balance = parse_balance(text, explicit)
            if balance.note:
                return None, "противоречивые значения бесплатного остатка"
            candidates.append(balance.free)
        values = {value for value in candidates if value is not None}
        if len(values) > 1:
            return None, "противоречивые значения бесплатного остатка"
        if len(values) == 1 and None not in candidates:
            return values.pop(), ""
        _, explanation = connects_observation(page.locator("body").inner_text())
        return None, explanation or "явная надпись найдена вне подтверждённого виджета баланса"

    @staticmethod
    def _sort_active(control):
        return control.get_attribute("aria-current") in {"true", "page"} or control.get_attribute("aria-selected") == "true"

    @staticmethod
    def _listing_ids(page):
        return page.locator('a[href*="/projects/"]').filter(visible=True).evaluate_all(
            r"""links => [...new Set(links.map(a => new URL(a.href).pathname)
                  .filter(p => /^\/projects\/\d+(?:\/view)?\/?$/.test(p))
                  .map(p => p.match(/\d+/)[0]))]""")

    @staticmethod
    def _ui_next(page):
        return page.locator(".pagination .pagination__arrow--next").filter(visible=True)

    @staticmethod
    def _ui_disabled(control):
        classes = (control.get_attribute("class") or "").split()
        return control.get_attribute("aria-disabled") == "true" or any(
            label in classes for label in ("pagination__item--disabled", "pagination__arrow--disabled", "disabled")
        )

    @staticmethod
    def _at_visible_page_boundary(page):
        pager = page.locator(".pagination").filter(visible=True)
        if pager.count() != 1:
            return False
        items = pager.locator(".pagination__item:not(.pagination__arrow)").filter(visible=True)
        items_text = [text.strip() for text in items.all_inner_texts()]
        active = items.and_(page.locator(".active"))
        numbers = [n for n in items_text if n not in {"...", chr(8230)}]
        if not numbers or active.count() != 1 or not all(re.fullmatch(r"[1-9][0-9]{0,5}", n) for n in numbers):
            return False
        if [int(n) for n in numbers] != sorted({int(n) for n in numbers}) or items_text[-1] != numbers[-1]:
            return False
        current = dict(parse_qsl(urlsplit(page.url).query)).get("page", "1")
        return active.inner_text().strip() == current == numbers[-1]

    def _navigate_ui_next(self, page, *, operation):
        self._require(operation)
        control = self._ui_next(page)
        if control.count() != 1 or self._ui_disabled(control):
            raise PlatformError("Следующий элемент пагинации Kwork не подтверждён")
        ids = self._listing_ids(page)
        prior_page = parse_qs(urlsplit(page.url).query).get("page", ["1"])
        if not ids:
            raise PlatformError("Карточки текущей страницы Kwork не подтверждены")
        rejected = []

        def watch(response):
            if (urlsplit(response.url).hostname == "kwork.ru" and response.status in {401, 403, 429}
                    and response.request.resource_type in {"document", "xhr", "fetch"}):
                rejected.append(response.status)

        page.on("response", watch)
        try:
            self._require(operation)
            control.click(timeout=8000)
            try:
                page.wait_for_function(
                    r"""prior => {
                        const found=[...document.querySelectorAll('a[href*="/projects/"]')].filter(a=>a.getClientRects().length)
                           .map(a=>new URL(a.href).pathname.match(/^\/projects\/(\d+)(?:\/view)?\/?$/)?.[1]).filter(Boolean);
                        return found.length && found.some(id => !prior.includes(id));
                    }""", arg=ids, timeout=10000,
                )
            except Error:
                if not rejected:
                    raise PlatformError("Следующая выдача Kwork не подтвердилась после штатного перехода") from None
            if rejected:
                raise PlatformError(f"http_{rejected[0]}")
            if operation == "history":
                destination = urlsplit(page.url)
                params = parse_qs(destination.query)
                if ((destination.scheme, destination.netloc, destination.path.rstrip("/")) != ("https", "kwork.ru", "/offers")
                        or set(params) != {"page"} or len(prior_page) != 1 or not prior_page[0].isdigit()
                        or params["page"] != [str(int(prior_page[0]) + 1)]):
                    raise PlatformError("Следующая страница истории откликов не подтверждена")
            else:
                listing_path(page.url)
            if self.require_authenticated:
                assert_session(page)
        finally:
            page.remove_listener("response", watch)

    @staticmethod
    def _assert_scout_filters(page, rubrics, show):
        scope = page.locator('.projects-filter__rubrics-switcher input[name="rubricsType"]:checked')
        choice = page.locator(".custom-switcher__header").filter(has=page.locator(".custom-switcher__list-item"))
        value = choice.locator(".custom-switcher__header-value").filter(visible=True)
        if (scope.count() != 1 or scope.input_value() != _RUBRIC_RADIOS[rubrics] or value.count() != 1
                or " ".join(value.inner_text().casefold().split()) != _OFFER_LABELS[show]):
            raise PlatformError("Kwork не подтвердил выбранные рубрики или фильтр предложений")

    def _browse_page(self, cursor, page=None, scope=None, *, rubrics=None, show="all"):
        extended = (scope or self.scan_scope) == "verified-pagination"
        operation = "scan_paginated" if extended else "scan"
        if not extended and cursor not in {None, "category-start"}:
            raise PlatformError("Расширенная пагинация Kwork не допущена")
        self._require(operation)
        ui_cursor = cursor is not None and cursor.startswith("ui-next:")
        if page is None:
            if ui_cursor:
                raise PlatformError("Для штатного перехода Kwork нужна активная сессия Scout")
            with self._page(operation=operation) as opened:
                return self._browse_page(cursor, opened, scope, rubrics=rubrics, show=show)
        if not extended:
            open_page(page, "/projects" if cursor is None else "/projects?c=41")
            projects = self._read_listing(page, balance=cursor is None)
            return ProjectPage(projects, "category-start" if cursor is None else None,
                               None if cursor is None else "scope_limited", order="feed")
        if ui_cursor:
            if not re.fullmatch(r"ui-next:[1-9]\d?", cursor):
                raise PlatformError("Недопустимый курсор интерфейса Scout")
            self._navigate_ui_next(page, operation=operation)
        else:
            start = _RUBRIC_PATHS[rubrics] + ("&view=0" if show == "new" else "") if rubrics else "/projects"
            target = listing_path(cursor or start)
            open_page(page, target)
            actual = listing_path(page.url)
            if cursor is None and self.require_authenticated:
                assert_session(page)
            if cursor and actual != target:
                raise PlatformError("Kwork открыл другую страницу вместо следующей")
        sort = page.get_by_role("link", name=_NEWEST).filter(visible=True)
        if cursor is None and sort.count() == 1 and not self._sort_active(sort):
            try:
                sort_target = listing_path(sort.get_attribute("href"))
            except PlatformError:
                sort_target = None
            if sort_target and sort_target != listing_path(page.url):
                self._require(operation)
                open_page(page, sort_target)
                if listing_path(page.url) != sort_target:
                    raise PlatformError("Kwork открыл другую страницу вместо выбранной сортировки")
        projects = self._read_listing(page, balance=cursor is None)
        if rubrics:
            self._assert_scout_filters(page, rubrics, show)
        order = "published_desc" if sort.count() == 1 and self._sort_active(sort) else "feed"
        if not projects:
            if page.get_by_text(_EMPTY).filter(visible=True).count():
                return ProjectPage((), end_reason="exhausted", order=order)
            raise PlatformError("Не удалось распознать карточки или явный конец выдачи Kwork")
        links = page.locator('a[rel~="next"]').or_(page.get_by_role("link", name=_NEXT)).filter(visible=True)
        if links.count() > 1:
            raise PlatformError("Несколько ссылок следующей страницы Kwork")
        if links.count() == 1:
            if links.get_attribute("aria-disabled") == "true":
                return ProjectPage(projects, end_reason="exhausted", order=order)
            return ProjectPage(projects, listing_path(links.get_attribute("href")), order=order)
        ui_next = self._ui_next(page)
        if ui_next.count() == 1:
            if self._ui_disabled(ui_next):
                return ProjectPage(projects, end_reason="exhausted", order=order)
            step = 1 if not ui_cursor else int(cursor.split(":")[1]) + 1
            return ProjectPage(projects, f"ui-next:{step}", order=order)
        if ui_next.count() > 1:
            raise PlatformError("Несколько элементов следующей страницы Kwork")
        button = page.get_by_role("button", name=_NEXT).filter(visible=True)
        if button.count() == 1 and button.is_disabled():
            end = "exhausted"
        elif not button.count() and self._at_visible_page_boundary(page):
            end = "visible_end"
        else:
            end = "unknown_end"
        return ProjectPage(projects, end_reason=end, order=order)

    @asynccontextmanager
    async def scout_session(self, *, rubrics=None, show="all"):
        scope = self.scan_scope
        if rubrics is not None and (rubrics not in _RUBRIC_PATHS or show not in _OFFER_LABELS or scope != "verified-pagination"):
            raise PlatformError("Выбранный фильтр Scout недоступен для этого режима чтения Kwork")
        operation = "scan_paginated" if scope == "verified-pagination" else "scan"
        context = self._page(operation=operation)
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="scout-browser") as thread:
            opening = loop.run_in_executor(thread, context.__enter__)
            try:
                page = await asyncio.shield(opening)

                browse = partial(self._browse_page, page=page, scope=scope, rubrics=rubrics, show=show)

                async def fetch(cursor, *, order):
                    if order != "published_desc":
                        raise PlatformError("Неизвестный порядок выдачи Kwork")
                    try:
                        return await asyncio.shield(loop.run_in_executor(thread, browse, cursor))
                    except StopRead as exc:
                        raise PlatformError(str(exc)) from None
                    except Error:
                        raise PlatformError("Браузер или ожидаемый элемент Kwork недоступен") from None

                yield fetch
            finally:
                if not opening.done():
                    await asyncio.wait({opening})
                if not opening.cancelled() and opening.exception() is None:
                    await asyncio.shield(loop.run_in_executor(thread, context.__exit__, None, None, None))

    async def scout_cursor_revision(self):
        # Legacy views are two named entry points, not offsets in a mutable list.
        return "two-starting-views" if self.scan_scope == "two-starting-views" else None

    async def scan_page(self, cursor, *, order):
        if order != "published_desc":
            raise PlatformError("Неизвестный порядок выдачи Kwork")
        return await drain_thread(self._browse_page, cursor)

    def _scan(self):
        return asyncio.run(self.scan())

    async def scan(self):
        from .scout import scan_pages

        self.connects_note = ""
        projects, self.last_scan_pages = await scan_pages(self, 3, lambda: False)
        return projects

    def _detail(self, project_id):
        self._id(project_id)
        with self._page(operation="detail") as page:
            return self._read_detail(page, project_id)

    def _read_detail(self, page, project_id):
        self._id(project_id)
        self._require("detail")
        open_page(page, f"/projects/{project_id}/view")
        if urlsplit(page.url).path.rstrip("/") != f"/projects/{project_id}/view":
            raise PlatformError("Kwork открыл другую карточку проекта")
        if self.require_authenticated:
            assert_session(page)
        budget = page.get_by_text(re.compile(r"Желаемый бюджет|Допустимый|Цена|Предложить услугу|проект уже закрыт", re.I))
        budget.filter(visible=True).first.wait_for(timeout=12000)
        if page.get_by_text(_ACCESS).filter(visible=True).first.is_visible():
            raise PlatformError("Карточка закрыта или требуется проверка доступа")
        title = page.title().removesuffix(" - Kwork")
        card = page.locator("app-want-page").first
        content = card.inner_text() if card.is_visible() else page.locator("body").inner_text()
        if not title or title not in content:
            raise PlatformError("Не удалось распознать карточку Kwork")
        categories = page.locator('[itemprop="articleSection"]').filter(visible=True).all_inner_texts()
        dates = page.locator('time[itemprop="datePublished"][datetime]').filter(visible=True).all()
        return parse_card(project_id, title, content,
                          published_at=dates[0].get_attribute("datetime") if len(dates) == 1 else None,
                          category=categories[0].strip() if len(categories) == 1 else None)

    async def detail(self, project_id):
        return await drain_thread(self._detail, project_id)

    def _history(self, page, project_id, wait=False, verify_absence=False):
        self._require("history")
        open_page(page, "/offers")
        if urlsplit(page.url).path.rstrip("/") != "/offers":
            raise PlatformError("Вместо истории открылась другая страница")
        page.get_by_text(re.compile(r"Мои отклики|Мои предложения|У вас пока нет откликов", re.I)).filter(
            visible=True,
        ).first.wait_for(timeout=10000)
        link = page.locator(
            f'a[href$="/projects/{project_id}"],a[href$="/projects/{project_id}/view"]'
            f',a[href*="/projects/{project_id}?"]'
        ).filter(visible=True).first
        if wait:
            try:
                link.wait_for(timeout=16000)
            except Error:
                pass
        visited = set()
        for _ in range(100):
            self._require("history")
            ids = tuple(self._listing_ids(page))
            if link.is_visible() and project_id in ids:
                return True
            empty = page.get_by_text(re.compile(r"^У вас пока нет откликов[.!]?$", re.I)).filter(visible=True).first
            if not ids:
                if empty.is_visible() and not visited:
                    return False
                raise PlatformError("Не удалось подтвердить загрузку истории откликов")
            if ids in visited:
                raise PlatformError("История откликов повторила страницу")
            visited.add(ids)
            following = self._ui_next(page)
            if following.count() == 1 and not self._ui_disabled(following):
                self._navigate_ui_next(page, operation="history")
                continue
            if following.count() > 1:
                raise PlatformError("Несколько элементов следующей страницы истории")
            pager = page.locator(".pagination").filter(visible=True)
            more = page.locator('a[rel=next],[data-pagination]').or_(page.get_by_role(
                "button", name=re.compile(r"^(?:показать|загрузить) ещё$|^далее$", re.I))).filter(visible=True).first
            if not more.is_visible() and ((not pager.count()) or self._at_visible_page_boundary(page)):
                return False
            raise PlatformError("История откликов может содержать другие страницы")
        raise PlatformError("Не подтверждён конец истории откликов")

    def _reconcile(self, project_id):
        self._id(project_id)
        with self._page(operation="history") as page:
            return self._history(page, project_id, wait=True)

    async def reconcile(self, project_id):
        try:
            return await drain_thread(self._reconcile, project_id)
        except PlatformError:
            return None

    @staticmethod
    def _one(locator):
        matches = locator.filter(visible=True)
        matches.first.wait_for(timeout=8000)
        if matches.count() != 1:
            raise PlatformError("Поле формы Kwork неоднозначно")
        return matches

    @staticmethod
    def _guard_form(page):
        if page.get_by_text(_ACCESS).filter(visible=True).first.is_visible():
            raise PlatformError("Kwork ограничил доступ")
        if page.get_by_text(_PAYMENT).filter(visible=True).first.is_visible():
            raise PlatformError("Форма показывает оплату или недостаток коннектов")

    def _fill(self, page, offer):
        open_page(page, f"/new_offer?project={offer.project_id}")
        destination = urlsplit(page.url)
        if destination.path.rstrip("/") != "/new_offer" or parse_qs(destination.query).get("project") != [offer.project_id]:
            self._check_portfolio_gate(page, offer.project_id)
            raise PlatformError("ID проекта в форме не подтверждён")
        self._guard_form(page)
        body = self._one(page.locator('[contenteditable=true][placeholder^="Напишите"]'))
        title = self._one(page.locator('[contenteditable=true][placeholder="Введите название заказа"]'))
        price = self._one(page.locator('input[type=tel]'))
        body.fill(offer.body)
        title.fill(offer.title)
        price.fill(str(offer.price))
        price.press("Tab")
        duration = self._one(page.locator(".duration-select .vs__search"))
        duration.focus()
        duration.fill(str(offer.days))
        expected = re.compile(rf"^{offer.days}(?:\s*(?:день|дня|дней|дн\.?))?$", re.I)
        self._one(page.get_by_role("option", name=expected)).click()
        area = page.locator(".duration-select")
        values = page.locator(
            '.duration-select input:not(.vs__search), input[name="kwork_duration"], input[name="duration"]',
        ).evaluate_all("nodes => nodes.map(el => el.value)")
        values += [value.strip() for value in area.inner_text().splitlines()]
        values += area.locator(".vs__selected").all_inner_texts()
        if not any(expected.fullmatch(value.strip()) for value in values):
            raise PlatformError("Выбранный срок невозможно подтвердить")
        normalize = lambda text: " ".join(text.split())
        if (normalize(body.inner_text()) != normalize(offer.body)
                or title.inner_text().strip() != offer.title
                or re.sub(r"\D", "", price.input_value()) != str(offer.price)):
            raise PlatformError("Заполненные условия отличаются от сохранённого отклика")
        if page.locator('input[type="checkbox"]:checked:visible').count():
            raise PlatformError("В форме отмечена дополнительная опция")
        self._guard_form(page)
        button = self._one(page.get_by_role("button", name="Предложить", exact=True))
        if not button.is_enabled():
            raise PlatformError("Кнопка предложения отключена")
        return button

    def _check_portfolio_gate(self, page, project_id):
        # A project may redirect the direct form URL when a portfolio is
        # missing. Read the official UI gate; do not upload anything.
        self._require("detail")
        open_page(page, f"/projects/{project_id}/view")
        button = page.locator("span").filter(has_text=re.compile(r"^\s*Предложить\s+услугу\s*$", re.I), visible=True)
        if button.count() != 1:
            return
        self._require("submit")
        button.click(timeout=8000)
        target = page.context.pages[-1]
        try:
            target.get_by_text(_PORTFOLIO_HEADING).filter(visible=True).first.wait_for(timeout=3000)
        except Error:
            return
        category = portfolio_requirement(target.locator("body").inner_text())
        if category is not None:
            raise PlatformError(f"PORTFOLIO_REQUIRED: {category}")

    def _submit(self, offer, before_click):
        self._id(offer.project_id)
        attempted = False
        try:
            with self._page(operation="submit") as page:
                rejected = []

                def watch(response):
                    if (urlsplit(response.url).hostname == "kwork.ru"
                            and response.request.resource_type in {"document", "xhr", "fetch"}
                            and response.status in {401, 403, 429}):
                        rejected.append(response.status)

                page.context.on("response", watch)
                self._require("history")
                present = self._history(page, offer.project_id, verify_absence=True)
                if rejected:
                    raise PlatformError(f"Kwork ответил HTTP {rejected[0]} при чтении истории")
                if present:
                    return Submission("sent", "Отклик уже есть в истории Kwork")
                self._require("submit")
                button = self._fill(page, offer)
                # A generic connect total or missing payment banner cannot establish a free debit.
                form = button.locator("xpath=ancestor::form[1]")
                if form.count() == 0:
                    # Observed Kwork new_offer UI uses a Vue DIV instead of a
                    # native form. Recognize only the exact verified container
                    # containing the same editable controls and submit button.
                    container = page.locator("div.offer-individual.modal-individual-offer").filter(visible=True, has=button)
                    if container.count() == 1 and all(container.locator(selector).filter(visible=True).count() == 1 for selector in (
                        '[contenteditable=true][placeholder^="Напишите"]',
                        '[contenteditable=true][placeholder="Введите название заказа"]',
                        'input[type=tel]', '.duration-select',
                    )):
                        form = container
                if form.count() != 1:
                    raise PlatformError("Форма не подтверждает списание одного бесплатного коннекта")
                free_quote = form.get_by_text(_FREE_DEBIT).filter(visible=True).count() == 1
                balance = self.connect_budget() if self.connect_budget is not None else None
                if balance is not None and balance < 1:
                    raise PlatformError("Нет доступных бесплатных коннектов")
                # A current owner-confirmed free wallet is an alternative to
                # an explicit free-debit label, but never an absent balance.
                if not free_quote and (type(balance) is not int or balance < 1):
                    raise PlatformError("Форма не подтверждает списание одного бесплатного коннекта")
                if self.connect_budget is not None:
                    explicit_costs = {int(match[1]) for match in _CONNECT_DEBIT.finditer(form.inner_text())}
                    if explicit_costs - {1}:
                        raise PlatformError("Стоимость отклика отличается от одного коннекта")
                self._guard_form(page)
                self._require("submit")
                if rejected:
                    raise PlatformError(f"Kwork ответил HTTP {rejected[0]} до отправки")
                if self.connect_budget is None:
                    self._require("scan")
                    balance_page = page.context.new_page()
                    try:
                        open_page(balance_page, "/projects")
                        balance, note = self._read_connects(balance_page)
                    finally:
                        balance_page.close()
                    if balance is None or balance < 1:
                        raise PlatformError("Актуальный бесплатный остаток не подтверждён" + (f": {note}" if note else ""))
                before_click()
                attempted = True
                self._require("submit")
                try:
                    button.click(timeout=8000)
                except Error:
                    pass
                if rejected:
                    return Submission("unknown", f"Kwork ответил HTTP {rejected[0]} после попытки")
                self._guard_form(page)
                self._require("history")
                proof = page.context.new_page()
                try:
                    if self._history(proof, offer.project_id, wait=True):
                        remaining = None
                        if self.connect_budget is None:
                            try:
                                self._require("scan")
                                open_page(proof, "/projects")
                                remaining, _ = self._read_connects(proof)
                            except (PlatformError, Error, StopRead):
                                pass  # History still confirms the proposal.
                        return Submission("sent", "Запись найдена в «Моих откликах»",
                                          (balance, remaining) if self.connect_budget is None else None)
                finally:
                    proof.close()
                return Submission("unknown", "История пока не подтвердила отправку")
        except PlatformError as exc:
            return Submission("unknown" if attempted else "blocked", str(exc))

    async def submit(self, proposal, before_click):
        return await drain_thread(self._submit, proposal, before_click)
