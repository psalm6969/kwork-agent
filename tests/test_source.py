from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from kwork_agent.config import Config
from kwork_agent.normalize import internal_date, parse_email, parse_text
from kwork_agent.sources import DEMO_EMAIL, poll_imap
from kwork_agent.store import Store

NOW = datetime.now(UTC)
ZONE = ZoneInfo("Europe/Moscow")


def test_plain_russian_fields_and_distinct_received_date():
    order, = parse_email(DEMO_EMAIL, "alerts@kwork.ru", NOW, ZONE)
    assert order.budget_rub == 9000
    assert order.responses == 3
    assert order.published_at.isoformat() == "2026-11-26T10:30:00+03:00"
    assert order.received_at == NOW
    assert order.project_id == "900000000000001"


def test_html_multiple_projects_and_external_links():
    message = """From: notify@kwork.ru
Authentication-Results: mx.google.com; dmarc=pass header.from=kwork.ru
Content-Type: text/html; charset=utf-8

<h2>Проект: Сводная таблица</h2><div>Описание: Очистить 3 файла.</div>
<div>Желаемый бюджет: до 3 000 ₽</div><div>Допустимый бюджет: 7 000 ₽</div>
<div><a href="https://www.kwork.ru/projects/40/view?utm_source=mail">Подробнее</a></div>
<h2>Проект: Обработка аудио</h2><p>Удалить паузы.</p>
<a href="https://kwork.ru.attacker.example/projects/31/view">Ссылка</a>
<a href="https://kwork.ru/projects/41/">Открыть проект</a>
<a href="https://kwork.ru/projects/40/view">Повтор</a>""".encode()
    first, second = parse_email(message, "notify@kwork.ru", NOW, ZONE, "mx.google.com")
    assert first.title == "Сводная таблица"
    assert first.budget_rub == 7000
    assert first.description == "Очистить 3 файла."
    assert second.title == "Обработка аудио"
    assert second.budget_rub is None
    assert second.responses is None
    assert second.published_at is None
    assert second.url == "https://kwork.ru/projects/41/view"
    assert not parse_email(message, "notify@kwork.ru", NOW, ZONE, "mail.other.example")
    assert not parse_email(message, "different@kwork.ru", NOW, ZONE)
    assert not parse_email(message.replace(b"dmarc=pass", b"dmarc=fail"),
                           "notify@kwork.ru", NOW, ZONE, "mx.google.com")


def test_direct_url_only_and_internal_date():
    text = "https://kwork.ru@evil.example/projects/1/view\nhttps://kwork.ru/projects\n"
    assert not parse_text(text, "", NOW, ZONE)
    assert internal_date(b'UID 1 INTERNALDATE "26-Nov-2026 10:15:00 +0300"', NOW).hour == 10


def test_imap_is_read_only_and_checkpoints_uid(tmp_path, monkeypatch):
    calls = []
    cursor = []

    class Mail:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def login(self, *args):
            return "OK", []

        def select(self, folder, readonly):
            assert readonly
            return "OK", []

        def response(self, name):
            return "UIDVALIDITY", [b"123"]

        def uid(self, command, *args):
            calls.append((command, args))
            if command == "SEARCH":
                cursor.append(args[2])
                return "OK", [b"10 11 11"]
            assert "BODY.PEEK[]" in args[1]
            return "OK", [(b'INTERNALDATE "26-Nov-2026 10:15:00 +0300"', DEMO_EMAIL)]

    monkeypatch.setattr("kwork_agent.sources.imaplib.IMAP4_SSL", Mail)
    config = Config(_env_file=None, source="imap", imap_username="user",
                    imap_password="test", imap_from="alerts@kwork.ru")
    path = tmp_path / "orders.db"
    assert poll_imap(config, Store(path)) == 1
    assert poll_imap(config, Store(path)) == 0
    assert cursor == ["1:*", "12:*"]
    assert [args[0] for command, args in calls if command == "FETCH"] == ["10", "11"]
