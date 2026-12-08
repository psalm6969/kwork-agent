"""Kwork browser controls for orders, conversations and their files."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from playwright.sync_api import Error

from stage0_kwork_read import open_page
from .platform import (MarketplaceAttachment, MarketplaceDetails, MarketplaceMessage, MarketplacePreview,
                       MarketplaceRef, PlatformError, Submission, drain_thread)


HOST = "kwork.ru"
FILE_TYPES = {".csv", ".tsv", ".xlsx", ".pdf", ".docx", ".txt", ".json", ".md", ".png", ".jpg", ".jpeg"}
ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_FILE = 20_000_000
ORDER_ROOT = "main,.track-page,[data-order-id]"
INBOX_ROOT = "main,.inbox-page,[data-conversation-id]"


def reference(href, label, kind, status=""):
    uri = urlsplit(href)
    if uri.scheme not in {"", "https"} or uri.netloc not in {"", HOST} or uri.fragment:
        return None
    if kind == "order":
        if uri.path.rstrip("/") == "/track":
            values = parse_qs(uri.query).get("id", [])
            if len(values) == 1 and re.fullmatch(r"[0-9]{1,20}", values[0]):
                return MarketplaceRef(values[0], "/track?" + urlencode({"id": values[0]}), label[:180], status[:80])
        match = re.fullmatch(r"/(?:track|orders)/([0-9]{1,20})/?", uri.path)
        if match:
            return MarketplaceRef(match[1], uri.path, label[:180], status[:80])
    if kind == "thread":
        match = re.fullmatch(r"/inbox/([A-Za-z0-9_-]{1,64})/?", uri.path)
        if match:
            return MarketplaceRef(match[1], uri.path, label[:180], status[:80])
        if uri.path.rstrip("/") == "/inbox":
            params = parse_qs(uri.query)
            for field in ("conversation_id", "user_id", "id"):
                values = params.get(field, [])
                if len(values) == 1 and ID.fullmatch(values[0]):
                    return MarketplaceRef(values[0], "/inbox?" + urlencode({field: values[0]}), label[:180], status[:80])
    return None


def allowed_file(name):
    return (isinstance(name, str) and 1 <= len(name) <= 120 and not name.startswith(".")
            and not any(char in name for char in '\\/:\x00<>"|?*') and not any(ord(c) < 32 for c in name)
            and Path(name).suffix.lower() in FILE_TYPES)


class Exchange:
    def _index(self, kind):
        with self._page(operation="list_orders" if kind == "order" else "inbox") as page:
            listing = "/manage_orders" if kind == "order" else "/inbox"
            open_page(page, listing)
            roots = ORDER_ROOT if kind == "order" else INBOX_ROOT
            empty = (".manage-orders-empty__heading" if kind == "order" else
                     ".inbox-empty,.conversation-list-empty,[data-empty-state='inbox']")
            ready = (empty + ",a[href*='/track?id='],a[href^='/track/'],a[href^='/orders/']" if kind == "order" else
                     empty + ",a[href*='/inbox?'],a[href^='/inbox/']")
            try:
                page.locator(ready).filter(visible=True).first.wait_for(timeout=10000)
            except Error:
                raise PlatformError("Разметка списка Kwork не распознана") from None
            links = page.locator(",".join(f"{root} a[href]" for root in roots.split(","))).filter(visible=True)
            cards = links.evaluate_all("""els => els.map(e => ({href:e.getAttribute('href'),
                 label:(e.innerText||e.getAttribute('aria-label')||'').trim(),
                 status:(e.closest('[data-order-status]')?.getAttribute('data-order-status')||'')}))""")
            found = {}
            for card in cards:
                ref = reference(card["href"], card["label"], kind, card["status"])
                if ref and ref.title:
                    found.setdefault(ref.key, ref)
            if found:
                return list(found.values())
            if page.locator(empty).filter(visible=True).first.is_visible():
                return []
            raise PlatformError("Разметка списка Kwork не распознана")

    async def list_orders(self):
        return await drain_thread(self._index, "order")

    async def inbox(self):
        return await drain_thread(self._index, "thread")

    def _inbox_preview(self):
        with self._page(operation="inbox_previews") as page:
            open_page(page, "/inbox")
            ready = page.locator(".chat__list-item,.inbox-empty,.conversation-list-empty,[data-empty-state='inbox']").filter(visible=True)
            try:
                ready.first.wait_for(timeout=10000)
            except Error:
                raise PlatformError("Разметка превью входящих не распознана") from None
            rows = page.locator(".chat__list-item").filter(visible=True).evaluate_all("""els => els.map(e => [
                (e.querySelector('.chat__list-user')?.textContent||'').trim(),
                (e.querySelector('.chat__list-message')?.textContent||'').trim()])""")
            if rows and not all(title for title, _ in rows):
                raise PlatformError("Строка превью не содержит заголовка")
            return [MarketplacePreview(title[:100], body[:300]) for title, body in rows]

    async def inbox_previews(self):
        return await drain_thread(self._inbox_preview)

    def _open_ref(self, page, ref, kind):
        parsed = reference(ref.path, ref.title, kind)
        if not parsed or parsed.key != ref.key:
            raise PlatformError("Цель Kwork не совпадает с подтверждённым идентификатором")
        open_page(page, parsed.path)
        observed = reference(page.url, ref.title, kind)
        if not observed or observed.key != ref.key:
            raise PlatformError("Kwork открыл другой заказ или диалог")

    @staticmethod
    def _messages(page):
        nodes = page.locator("[data-message-id][data-direction]").filter(visible=True).evaluate_all("""els => els.map(el => [
          el.getAttribute('data-message-id'), (el.querySelector('[data-message-text]')?.innerText || el.innerText).trim(),
          el.getAttribute('data-direction')])""")
        return tuple(MarketplaceMessage(key, body[:3000], direction) for key, body, direction in nodes
                     if ID.fullmatch(key) and body and direction in {"inbound", "outbound"})

    @staticmethod
    def _attachments(page):
        nodes = page.locator("a[data-attachment-id]").filter(visible=True).evaluate_all("""els => els.map(el => [
          el.getAttribute('data-attachment-id'), (el.getAttribute('download')||el.innerText||'').trim()])""")
        return tuple(MarketplaceAttachment(key, name) for key, name in nodes if ID.fullmatch(key) and allowed_file(name))

    @staticmethod
    def _order_evidence(page, ref):
        control = page.locator(f'[data-order-id="{ref.key}"][data-order-state]').filter(visible=True)
        if control.count() != 1:
            return None, None, (), None, None
        state = control.get_attribute("data-order-state")
        if state not in {"active", "submitted", "changes_requested", "accepted", "closed", "cancelled"}:
            state = None
        expected = control.get_attribute("data-price-kopecks")
        expected = int(expected) if expected and re.fullmatch(r"\d{1,12}", expected) else None
        # A purchase acknowledgement or accepted result does not constitute a payment receipt.
        records = control.locator('[data-ledger-id][data-payment-state="confirmed"]').filter(visible=True).evaluate_all(
            """rows => rows.map(row => [row.dataset.ledgerId, row.dataset.ledgerKind, row.dataset.amountKopecks])""")
        events = tuple((key, kind, int(amount)) for key, kind, amount in records
                       if ID.fullmatch(key or "") and kind in {"income", "commission", "refund", "expense"}
                       and re.fullmatch(r"[1-9]\d{0,11}", amount or ""))
        project = control.get_attribute("data-project-id")
        tag = control.get_attribute("data-order-revision")
        return (state, expected, events, project if re.fullmatch(r"[0-9]{1,20}", project or "") else None,
                tag if ID.fullmatch(tag or "") else None)

    def _detail_exchange(self, ref, kind):
        with self._page(operation='read_order' if kind == 'order' else 'read_conversation') as page:
            self._open_ref(page, ref, kind)
            if kind == "order":
                history = self._one(page.locator("[data-order-brief],.track-order__description,.order-description"))
                brief = history.inner_text()[:12000]
            else:
                brief = ""
            messages = self._messages(page)
            attachments = self._attachments(page)
            if kind == "thread" and not messages:
                raise PlatformError("Разметка сообщений Kwork не подтверждена")
            if kind == "order":
                return MarketplaceDetails(ref, brief, messages, attachments, *self._order_evidence(page, ref))
            binding = page.locator(f'[data-conversation-id="{ref.key}"][data-project-id]').filter(visible=True)
            project = binding.get_attribute("data-project-id") if binding.count() == 1 else None
            return MarketplaceDetails(ref, "", messages, attachments,
                                      source_project=project if re.fullmatch(r"[0-9]{1,20}", project or "") else None)

    async def read_order(self, ref):
        return await drain_thread(self._detail_exchange, ref, "order")

    async def read_conversation(self, ref):
        return await drain_thread(self._detail_exchange, ref, "thread")

    def _send_message(self, ref, text, before_write):
        if not isinstance(text, str) or not 1 <= len(text) <= 3000:
            raise PlatformError("Недопустимая длина сообщения")
        kind = "order" if reference(ref.path, ref.title, "order") else "thread"
        with self._page(operation='send_order_message') as page:
            self._open_ref(page, ref, kind)
            self._guard_form(page)
            before = {message.key for message in self._messages(page)}
            if not before:
                raise PlatformError("История переписки не подтверждена")
            button = self._one(page.get_by_role("button", name="Отправить", exact=True))
            field = self._one(page.locator("form textarea,form [contenteditable=true]"))
            field.fill(text)
            before_write(sorted(before))
            self._require('send_order_message')
            button.click(timeout=6000)
            for _ in range(6):
                if any(m.key not in before and m.body == text.strip() and m.direction == "outbound" for m in self._messages(page)):
                    return Submission("confirmed", "Новое исходящее сообщение найдено в истории")
                page.wait_for_timeout(500)
        return Submission("unknown", "История пока не подтвердила сообщение")

    async def send_order_message(self, ref, text, before_write):
        return await drain_thread(self._send_message, ref, text, before_write)

    def _download(self, ref, attachment, target, before_read):
        if not ID.fullmatch(attachment.key) or not allowed_file(attachment.name) or target.name != attachment.name or target.exists():
            raise PlatformError("Недопустимое имя файла или файл уже существует")
        with self._page(accept_downloads=True, operation='download_order_attachment') as page, TemporaryDirectory(dir=target.parent) as folder:
            self._open_ref(page, ref, "order")
            if attachment not in self._attachments(page):
                raise PlatformError("Состав вложений изменился")
            link = self._one(page.locator(f'a[data-attachment-id="{attachment.key}"]'))
            href = urlsplit(urljoin(page.url, link.get_attribute("href") or ""))
            if (href.scheme, href.netloc) != ("https", HOST) or href.path == urlsplit(page.url).path or href.fragment:
                raise PlatformError("Происхождение вложения не подтверждено")
            before_read()
            with page.expect_download(timeout=15000) as event:
                self._require('download_order_attachment')
                link.click(timeout=6000)
            download = event.value
            if download.suggested_filename != attachment.name:
                raise PlatformError("Имя скачанного файла не совпало")
            item = Path(folder) / "incoming"
            download.save_as(item)
            if not 1 <= item.stat().st_size <= MAX_FILE:
                raise PlatformError("Размер вложения выходит за лимит")
            item.rename(target)
        return Submission("confirmed", "Вложение сохранено в каталог заказа")

    async def download_order_attachment(self, ref, attachment, target, before_read):
        return await drain_thread(self._download, ref, attachment, target, before_read)

    def _deliver(self, ref, artifact, before_write):
        if not allowed_file(artifact.name) or not artifact.is_file() or not 1 <= artifact.stat().st_size <= MAX_FILE:
            raise PlatformError("Файл результата не соответствует правилам загрузки")
        self._require('upload_order_file')
        with self._page(operation='deliver_order_file') as page:
            self._open_ref(page, ref, "order")
            self._guard_form(page)
            receipt = page.get_by_text(re.compile(r"^Заказ отправлен на проверку$", re.I))
            if receipt.filter(visible=True).first.is_visible():
                raise PlatformError("Заказ уже показывает статус сдачи, требуется сверка")
            form_button = self._one(page.get_by_role("button", name=re.compile(r"^(Сдать заказ|Сдать работу|Отправить на проверку)$", re.I)))
            form = form_button.locator("xpath=ancestor::form[1]")
            if form.count() != 1:
                raise PlatformError("Не найдена однозначная форма сдачи с вложением")
            file_input = form.locator('input[type="file"]:enabled')
            if file_input.count() != 1:
                raise PlatformError("Не найдено однозначное поле вложения")
            # Some forms upload immediately when a file is selected.
            before_write()
            self._require('upload_order_file')
            self._require('deliver_order_file')
            file_input.set_input_files(str(artifact), timeout=10000)
            self._guard_form(page)
            before_write()
            self._require('deliver_order_file')
            form_button.click(timeout=8000)
            try:
                self._one(receipt)
            except (Error, PlatformError):
                return Submission("unknown", "Статус сдачи заказа не подтверждён")
            return Submission("confirmed", "Kwork показал статус отправки на проверку")

    async def deliver_order_file(self, ref, artifact, before_write):
        return await drain_thread(self._deliver, ref, artifact, before_write)
