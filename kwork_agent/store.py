import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .config import Preferences
from .models import Order, Record
from .proposals import asks_price


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, received TEXT NOT NULL,
                    record TEXT, price INTEGER, state TEXT NOT NULL DEFAULT 'new',
                    notice_day TEXT, telegram_message INTEGER, updated TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS orders_queue ON orders(state, received);
                CREATE INDEX IF NOT EXISTS orders_notice_day ON orders(notice_day);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS llm_cache (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS llm_usage (
                    day TEXT PRIMARY KEY, attempts INTEGER NOT NULL, reserved_micros INTEGER NOT NULL
                );
            """)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def meta(self, key: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def ingest(self, orders: list[Order], cursor: tuple[str, int] | None = None) -> int:
        count = 0
        now = datetime.now(UTC).isoformat()
        with self.connect(write=True) as db:
            for order in orders:
                old = db.execute("SELECT payload, state FROM orders WHERE id=?",
                                 (order.project_id,)).fetchone()
                if old:
                    current = Order.model_validate_json(old["payload"])
                    if current.demo != order.demo or old["state"] != "new":
                        continue
                    merged = current.model_copy(update={
                        "title": order.title if current.title.startswith("Проект Kwork №") else current.title,
                        "description": max((current.description, order.description), key=len),
                        "budget_rub": order.budget_rub if current.budget_rub is None else current.budget_rub,
                        "responses": order.responses if order.responses is not None else current.responses,
                        "published_at": current.published_at or order.published_at,
                    })
                    if merged != current:
                        db.execute("UPDATE orders SET payload=?, record=NULL, updated=? WHERE id=?",
                                   (merged.model_dump_json(), now, order.project_id))
                    continue
                db.execute("INSERT INTO orders(id,payload,received,updated) VALUES (?,?,?,?)",
                           (order.project_id, order.model_dump_json(), order.received_at.astimezone(UTC).isoformat(), now))
                count += 1
            if cursor:
                db.execute("""INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET
                           value=max(CAST(meta.value AS INTEGER), CAST(excluded.value AS INTEGER))""", cursor)
        return count

    def prefs(self, model: str) -> Preferences:
        raw = self.meta("preferences")
        return Preferences.model_validate_json(raw) if raw else Preferences(model=model)

    def set_pref(self, key: str, value, default_model: str) -> Preferences:
        with self.connect(write=True) as db:
            row = db.execute("SELECT value FROM meta WHERE key='preferences'").fetchone()
            previous = Preferences.model_validate_json(row["value"]) if row else Preferences(model=default_model)
            updated = Preferences.model_validate({**previous.model_dump(), key: value})
            db.execute("INSERT OR REPLACE INTO meta VALUES ('preferences',?)", (updated.model_dump_json(),))
        return updated

    def candidates(self, since: datetime) -> list[Order]:
        with self.connect() as db:
            rows = db.execute("SELECT payload FROM orders WHERE state='new' AND received>=? ORDER BY received DESC",
                              (since.astimezone(UTC).isoformat(),)).fetchall()
        return [Order.model_validate_json(row["payload"]) for row in rows]

    def record(self, project_id: str) -> Record | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM orders WHERE id=?", (project_id,)).fetchone()
        if not row or not row["record"]:
            return None
        return self.decode_record(row)

    @staticmethod
    def decode_record(row: sqlite3.Row) -> Record:
        record = Record.model_validate_json(row["record"])
        return record.model_copy(update={"price_override": row["price"], "state": row["state"],
                                         "updated_at": datetime.fromisoformat(row["updated"])})

    def recent(self) -> list[Record]:
        with self.connect() as db:
            rows = db.execute("""SELECT * FROM orders WHERE record IS NOT NULL
                              AND state IN ('sent','sending','uncertain','prepared')
                              ORDER BY updated DESC LIMIT 10""").fetchall()
        return [self.decode_record(row) for row in rows]

    def save_new_record(self, record: Record) -> bool:
        with self.connect(write=True) as db:
            result = db.execute("""UPDATE orders SET record=?, updated=?
                                WHERE id=? AND state='new' AND payload=?""",
                                (record.model_dump_json(), datetime.now(UTC).isoformat(),
                                 record.order.project_id, record.order.model_dump_json()))
        return bool(result.rowcount)

    def update_draft(self, original: Record, draft: str) -> bool:
        project_id = original.order.project_id
        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM orders WHERE id=?", (project_id,)).fetchone()
            if not row or row["state"] == "skipped" or self.decode_record(row) != original:
                return False
            record = original.model_copy(update={"draft": draft})
            db.execute("UPDATE orders SET record=?, updated=? WHERE id=?",
                       (record.model_dump_json(), datetime.now(UTC).isoformat(), project_id))
        return True

    def change_price(self, project_id: str, price: int) -> bool:
        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM orders WHERE id=?", (project_id,)).fetchone()
            if not row or row["state"] not in {"sent", "prepared", "uncertain"} or not row["record"]:
                return False
            record = self.decode_record(row)
            if record.price == price:
                return True
            if asks_price(record.order):
                record.draft = ""
            state = "sent" if row["state"] == "prepared" else row["state"]
            db.execute("UPDATE orders SET price=?,record=?,state=?,updated=? WHERE id=?",
                       (price, record.model_dump_json(), state, datetime.now(UTC).isoformat(), project_id))
        return True

    def mark(self, record: Record, state: str) -> bool:
        with self.connect(write=True) as db:
            result = db.execute("""UPDATE orders SET state=?, updated=?
                                WHERE id=? AND updated=? AND state IN ('sent','prepared','uncertain')""",
                                (state, datetime.now(UTC).isoformat(),
                                 record.order.project_id, record.updated_at.isoformat()))
        return bool(result.rowcount)

    def notices(self, day: str) -> int:
        with self.connect() as db:
            return db.execute("SELECT count(*) FROM orders WHERE notice_day=?", (day,)).fetchone()[0]

    def claim_notice(self, project_id: str, day: str, limit: int) -> bool:
        with self.connect(write=True) as db:
            count = db.execute("SELECT count(*) FROM orders WHERE notice_day=?", (day,)).fetchone()[0]
            if count >= limit:
                return False
            result = db.execute("""UPDATE orders SET state='sending', notice_day=?, updated=?
                                WHERE id=? AND state='new' AND record IS NOT NULL""",
                                (day, datetime.now(UTC).isoformat(), project_id))
        return bool(result.rowcount)

    def finish_notice(self, project_id: str, state: str, message_id: int | None = None):
        with self.connect(write=True) as db:
            db.execute("""UPDATE orders SET state=?, telegram_message=?, updated=?,
                       notice_day=CASE WHEN ?='new' THEN NULL ELSE notice_day END
                       WHERE id=? AND state='sending'""",
                       (state, message_id, datetime.now(UTC).isoformat(), state, project_id))

    def recover_interrupted_notices(self):
        with self.connect(write=True) as db:
            db.execute("UPDATE orders SET state='uncertain' WHERE state='sending'")

    def cached(self, key: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT value FROM llm_cache WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def cache(self, key: str, value: str):
        with self.connect(write=True) as db:
            db.execute("INSERT OR REPLACE INTO llm_cache VALUES (?,?)", (key, value))

    def reserve(self, day: str, count_limit: int, cost_micros: int, budget_micros: int | None) -> bool:
        with self.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO llm_usage VALUES (?,0,0)", (day,))
            attempts, reserved = db.execute("SELECT attempts,reserved_micros FROM llm_usage WHERE day=?",
                                            (day,)).fetchone()
            if attempts >= count_limit or (budget_micros is not None and reserved + cost_micros > budget_micros):
                return False
            db.execute("UPDATE llm_usage SET attempts=attempts+1,reserved_micros=reserved_micros+? WHERE day=?",
                       (cost_micros, day))
        return True
