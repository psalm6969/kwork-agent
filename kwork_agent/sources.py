import hashlib
import imaplib
import logging
import ssl
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential

from .config import Config
from .models import Order
from .normalize import internal_date, parse_email
from .store import Store

log = logging.getLogger(__name__)
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
DEMO_EMAIL = """From: alerts@kwork.ru
Subject: Kwork project
Content-Type: text/plain; charset=utf-8

Название: Сводный отчёт по продажам из Excel
Описание: Объединить три выгрузки Excel, убрать дубли по номеру заказа и сверить месячные итоги.
Бюджет: 9 000 ₽
Откликов: 3
Дата публикации: 2026-11-26T10:30:00+03:00
https://kwork.ru/projects/900000000000001/view
""".encode()


def collect(config: Config, store: Store) -> int:
    if config.source == "manual":
        return 0
    if config.source == "demo":
        items = parse_email(DEMO_EMAIL, "alerts@kwork.ru", datetime.now(UTC), ZoneInfo(config.timezone))
        return store.ingest([item.model_copy(update={"demo": True}) for item in items])
    retry = Retrying(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=8),
                     retry=retry_if_exception(lambda e: isinstance(e, (OSError, imaplib.IMAP4.abort))
                                              and not isinstance(e, ssl.SSLCertVerificationError)),
                     reraise=True)
    return retry(poll_imap, config, store)


def require_ok(response):
    status, data = response
    if status != "OK":
        raise imaplib.IMAP4.error("IMAP command rejected")
    return data


def poll_imap(config: Config, store: Store) -> int:
    identity = hashlib.sha256(
        f"{config.imap_host}|{config.imap_username}|{config.imap_folder}|"
        f"{config.imap_from}|{config.imap_auth_server}".encode()
    ).hexdigest()
    zone = ZoneInfo(config.timezone)
    now = datetime.now(UTC)
    cutoff = (now - timedelta(days=config.imap_lookback_days)).date()
    since = f"{cutoff.day:02d}-{MONTHS[cutoff.month - 1]}-{cutoff.year}"
    with imaplib.IMAP4_SSL(config.imap_host, ssl_context=ssl.create_default_context(), timeout=20) as mail:
        require_ok(mail.login(config.imap_username, config.imap_password.get_secret_value()))
        folder = '"' + config.imap_folder.replace("\\", "\\\\").replace('"', '\\"') + '"'
        require_ok(mail.select(folder, readonly=True))
        _, validity_data = mail.response("UIDVALIDITY")
        if not validity_data or not validity_data[0] or not validity_data[0].isdigit():
            raise imaplib.IMAP4.error("UIDVALIDITY unavailable")
        cursor_key = f"imap:{identity}:{validity_data[0].decode()}"
        last = int(store.meta(cursor_key) or 0)
        sender = '"' + config.imap_from.replace("\\", "\\\\").replace('"', '\\"') + '"'
        found = require_ok(mail.uid("SEARCH", None, "UID", f"{last + 1}:*",
                                    "SINCE", since, "FROM", sender))
        # UID n:* can return the last existing UID even when n is greater.
        ids = sorted({int(uid) for uid in (found[0] or b"").split() if int(uid) > last})
        inserted = 0
        for uid in ids[:100]:
            data = require_ok(mail.uid("FETCH", str(uid), "(INTERNALDATE BODY.PEEK[]<0.524289>)"))
            piece = next((item for item in data if isinstance(item, tuple)), None)
            if piece is None:
                still_exists = require_ok(mail.uid("SEARCH", None, "UID", str(uid)))
                if str(uid).encode() in (still_exists[0] or b"").split():
                    raise imaplib.IMAP4.abort("Missing body for existing message")
                store.ingest([], (cursor_key, uid))
                continue
            metadata, raw = piece
            items: list[Order] = []
            if len(raw) > 524288:
                log.warning("IMAP UID %d exceeds the message size limit", uid)
            else:
                try:
                    items = parse_email(raw, config.imap_from, internal_date(metadata, now), zone,
                                        auth_server=config.imap_auth_server)
                except (LookupError, UnicodeError, ValueError):
                    log.warning("Could not parse MIME for IMAP UID %d", uid)
                if not items:
                    log.info("No direct Kwork project links in IMAP UID %d", uid)
            inserted += store.ingest(items, (cursor_key, uid))
        return inserted
