"""Durable, single-use owner decisions for individual marketplace actions."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re

from .store import now


OPERATIONS = {"message": "Отправка сообщения", "delivery": "Сдача заказа", "download": "Скачивание вложения"}
TABLE = """
CREATE TABLE IF NOT EXISTS external_actions (
 id TEXT PRIMARY KEY, platform TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
 changed_at TEXT NOT NULL, decided_by INTEGER, detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS action_mandates (id TEXT PRIMARY KEY, source TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS action_attempt_evidence (id TEXT PRIMARY KEY, baseline TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS action_phases (
 id TEXT NOT NULL, phase TEXT NOT NULL, evidence TEXT NOT NULL, observed_at TEXT NOT NULL,
 PRIMARY KEY(id,phase));
CREATE TABLE IF NOT EXISTS external_action_history (
  seq INTEGER PRIMARY KEY, id TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS action_requested AFTER INSERT ON external_actions BEGIN
  INSERT INTO external_action_history(id,state,created_at) VALUES(NEW.id,NEW.state,NEW.changed_at);
END;
CREATE TRIGGER IF NOT EXISTS action_changed AFTER UPDATE OF state ON external_actions WHEN OLD.state<>NEW.state BEGIN
  INSERT INTO external_action_history(id,state,created_at) VALUES(NEW.id,NEW.state,NEW.changed_at);
END;
"""


class Actions:
    def __init__(self, store):
        self.store = store
        with store.connection() as db:
            db.executescript(TABLE)

    def request(self, platform, kind, target, content, *, seconds=86400):
        if kind not in OPERATIONS or not re.fullmatch(r"[a-z][a-z0-9_-]{1,24}", platform) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", target):
            raise ValueError("Неизвестная операция или идентификатор")
        if not isinstance(content, dict) or not 1 <= seconds <= 86400:
            raise ValueError("Некорректный запрос подтверждения")
        payload = json.dumps(content, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
        if len(payload) > 8000:
            raise ValueError("Превышен размер запроса подтверждения")
        identity = sha256(json.dumps([platform, kind, target, payload]).encode()).hexdigest()[:32]
        stamp = now()
        deadline = (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat(timespec="microseconds")
        with self.store.connection(immediate=True) as db:
            # A changed revision or payload needs a new action. Unknown outcomes stay single-use.
            db.execute("""INSERT OR IGNORE INTO external_actions(id,platform,kind,target,payload,state,created_at,expires_at,changed_at)
                VALUES(?,?,?,?,?,'pending',?,?,?)""", (identity, platform, kind, target, payload, stamp, deadline, stamp))
        return identity

    def get(self, identity):
        rows = self.store.query("SELECT * FROM external_actions WHERE id=?", (identity,))
        return {**rows[0], "payload": json.loads(rows[0]["payload"])} if rows else None

    def recent(self, limit=12):
        return self.store.query("""SELECT id,platform,kind,target,state,expires_at FROM external_actions
            ORDER BY state='pending' DESC, changed_at DESC LIMIT ?""", (limit,))

    def decide(self, identity, approved, owner):
        stamp = now()
        return self.store.write("""UPDATE external_actions SET state=?,changed_at=?,decided_by=?
            WHERE id=? AND state='pending' AND expires_at>?""", ("approved" if approved else "rejected", stamp, owner, identity, stamp)) == 1

    def authorize_full_auto(self, identity):
        with self.store.connection(immediate=True) as db:
            settings = self.store._settings(db)
            if settings["mode"] != "full_auto" or settings["halted"] or settings["paused"] or settings["draining"]:
                return False
            stamp = now()
            changed = db.execute("""UPDATE external_actions SET state='approved',changed_at=?,decided_by=0
                WHERE id=? AND state='pending' AND expires_at>?""", (stamp, identity, stamp)).rowcount
            if changed:
                db.execute("INSERT INTO action_mandates VALUES(?,'owner_full_auto',?)", (identity, stamp))
            return bool(changed)

    def begin(self, identity, guard, baseline=None):
        if not guard():
            raise PermissionError("Операция остановлена или не прошла живую приёмку")
        with self.store.connection(immediate=True) as db:
            if not guard():
                raise PermissionError("Операция остановлена или не прошла живую приёмку")
            conflicting = db.execute("""SELECT 1 FROM external_actions a JOIN external_actions b
                ON a.platform=b.platform AND a.kind=b.kind AND a.target=b.target
                WHERE a.id=? AND b.id<>a.id AND (b.state IN ('executing','unknown') OR
                    (a.kind='delivery' AND b.state='confirmed'
                     AND json_extract(a.payload,'$.revision')=json_extract(b.payload,'$.revision')))""", (identity,)).fetchone()
            if conflicting:
                raise PermissionError("Сначала требуется сверить предыдущее действие")
            stamp = now()
            changed = db.execute("""UPDATE external_actions SET state='executing',changed_at=? WHERE id=?
                AND state='approved' AND decided_by IS NOT NULL AND expires_at>?""", (stamp, identity, stamp)).rowcount
            if changed != 1:
                raise PermissionError("Требуется действующее разовое подтверждение владельца")
            if baseline is not None:
                db.execute("INSERT INTO action_attempt_evidence VALUES(?,?)", (identity, json.dumps(baseline)))

    def phase(self, identity, phase, evidence, *, state="executing"):
        self.store.write("""INSERT OR REPLACE INTO action_phases SELECT id,?,?,? FROM external_actions
            WHERE id=? AND state=?""", (phase, json.dumps(evidence), now(), identity, state))

    def finish(self, identity, state, detail):
        if state not in {"confirmed", "unknown", "rejected"}:
            raise ValueError("Некорректный итог внешней операции")
        self._complete(identity, "executing", state, detail)

    def _complete(self, identity, previous, state, detail):
        with self.store.connection(immediate=True) as db:
            action = db.execute("""UPDATE external_actions SET state=?,detail=?,changed_at=?
                WHERE id=? AND state=? RETURNING kind,payload""",
                (state, detail[:250], now(), identity, previous)).fetchone()
            if action and action["kind"] == "delivery" and state == "confirmed":
                db.execute("""UPDATE orders SET status='delivered',updated_at=? WHERE id=?
                    AND status IN ('qa_passed','ready_manual_delivery')""",
                    (now(), json.loads(action["payload"]).get("order_id")))
            return bool(action)

    def reconcile(self, identity, detail, *, state="confirmed"):
        if state not in {"confirmed", "rejected"}:
            raise ValueError("Требуется подтверждённый результат сверки")
        return self._complete(identity, "unknown", state, detail)
