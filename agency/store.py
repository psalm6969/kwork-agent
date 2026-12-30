"""SQLite persistence and atomic state transitions."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

from .platform import Project, Proposal
from .scout import content_hash, keep_project, newest, published_at

DEFAULTS = {
    "mode": "dry_run", "paused": False, "halted": False, "min_budget": 500,
    "min_net_kopecks": None, "confirmed_fee_pct": None,
    "min_score": 85, "daily_offers": 30, "max_active_orders": 5, "scan_minutes": 15,
    "daily_ai": 3, "allow_topics": [], "deny_topics": [], "notify_minutes": 15,
    "scout_depth": 10, "scout_topics": [], "scout_categories": [], "scout_mode": "incremental", "scout_rubrics": "all",
    "mvp_verified": False, "auto_since": "", "ai_paused_until": "",
    "cold_start": False,
    "max_ai_concurrency": 3,
    "runtime_daily_ai": 3,
    "draining": False,
    "telegram_event_cursor": None, "journal_retention_days": 30,
    "release": {},
}
SEED_DESCRIPTION = (
    "Здравствуйте! Соберу цены с 103.kz и подготовлю таблицу Excel с городом, аптекой, "
    "названием препарата, ценой и ссылкой на источник. За указанную стоимость могу обработать "
    "до двух городов и до десяти препаратов по согласованному списку аптек. "
    "Подскажите, пожалуйста, какие города, аптеки и препараты нужны?"
)
TABLES = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS live_offer_slot (
 id INTEGER PRIMARY KEY CHECK(id=1), project_id TEXT NOT NULL, attempted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
 platform TEXT, id TEXT, url TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
 budget_min INTEGER, budget_max INTEGER, listing_time TEXT, status TEXT NOT NULL DEFAULT 'new',
 reason TEXT NOT NULL DEFAULT '', first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
 PRIMARY KEY(platform,id));
CREATE TABLE IF NOT EXISTS project_analysis (
 platform TEXT, project_id TEXT, fingerprint TEXT, score INTEGER NOT NULL, result TEXT NOT NULL,
 created_at TEXT NOT NULL, PRIMARY KEY(platform,project_id,fingerprint));
CREATE TABLE IF NOT EXISTS offers (
 platform TEXT, project_id TEXT, title TEXT NOT NULL, body TEXT NOT NULL, price INTEGER NOT NULL,
 days INTEGER NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL, changed_at TEXT NOT NULL, attempted_at TEXT,
 PRIMARY KEY(platform,project_id));
CREATE TABLE IF NOT EXISTS scout_projects (
 platform TEXT, project_id TEXT, published_at TEXT, category TEXT, content_hash TEXT NOT NULL,
 listing_hash TEXT, filter_pass INTEGER, filter_reason TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(platform,project_id));
CREATE TABLE IF NOT EXISTS scout_history (
 seq INTEGER PRIMARY KEY, platform TEXT, project_id TEXT, state TEXT NOT NULL, reason TEXT NOT NULL,
 source TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS scout_history_project ON scout_history(platform,project_id,seq);
CREATE TABLE IF NOT EXISTS offer_versions (
 platform TEXT, project_id TEXT, detail_digest TEXT NOT NULL, PRIMARY KEY(platform,project_id)
);
CREATE TABLE IF NOT EXISTS offer_attempts (
 id TEXT PRIMARY KEY, platform TEXT NOT NULL, project_id TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(platform,project_id)
);
CREATE TABLE IF NOT EXISTS offer_connect_observations (
 platform TEXT, project_id TEXT, before_free INTEGER NOT NULL, confirmed_balance INTEGER,
 observed_at TEXT NOT NULL, PRIMARY KEY(platform,project_id)
);
CREATE TABLE IF NOT EXISTS kwork_wallet (
 id INTEGER PRIMARY KEY CHECK(id=1), remaining INTEGER NOT NULL CHECK(remaining BETWEEN 0 AND 30),
 renew_on TEXT NOT NULL, updated_at TEXT NOT NULL, needs_check INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kwork_wallet_confirmations (
 id INTEGER PRIMARY KEY, remaining INTEGER NOT NULL, renew_on TEXT NOT NULL,
 source TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kwork_wallet_uses (
 project_id TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('reserved','spent','released')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scout_connects (
 platform TEXT, project_id TEXT, units INTEGER CHECK(units>=0), source TEXT NOT NULL,
 PRIMARY KEY(platform,project_id));
CREATE TABLE IF NOT EXISTS telegram_deliveries (
 event_id INTEGER PRIMARY KEY, state TEXT NOT NULL, attempts INTEGER NOT NULL,
 updated_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS scout_runs (
 started_at TEXT PRIMARY KEY, report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS scout_detail_revisions (
 platform TEXT, project_id TEXT, digest TEXT NOT NULL, verified_at TEXT NOT NULL,
 PRIMARY KEY(platform,project_id)
);
CREATE TABLE IF NOT EXISTS scout_rules (
 platform TEXT, project_id TEXT, filter_key TEXT NOT NULL, PRIMARY KEY(platform,project_id));
CREATE TABLE IF NOT EXISTS scout_walks (
 id TEXT PRIMARY KEY, platform TEXT NOT NULL, mode TEXT NOT NULL, scope TEXT NOT NULL, filter_key TEXT NOT NULL,
 started_at TEXT NOT NULL, pages INTEGER NOT NULL DEFAULT 0, cursor TEXT, visited TEXT NOT NULL DEFAULT '[]',
 end_reason TEXT);
CREATE INDEX IF NOT EXISTS scout_walk_scope ON scout_walks(platform,mode,scope,filter_key,started_at);
CREATE TABLE IF NOT EXISTS scout_walk_revisions (
 walk_id TEXT PRIMARY KEY, revision TEXT NOT NULL, furthest_page INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scout_boundaries (
 platform TEXT, scope TEXT, filter_key TEXT, head TEXT NOT NULL, walk_id TEXT NOT NULL, established_at TEXT NOT NULL,
 PRIMARY KEY(platform,scope,filter_key)
);
CREATE TABLE IF NOT EXISTS scout_walk_items (
 walk_id TEXT, project_id TEXT, listing TEXT NOT NULL, fresh INTEGER NOT NULL, changed INTEGER NOT NULL,
 accepted INTEGER NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(walk_id,project_id));
CREATE TABLE IF NOT EXISTS scout_page_views (
 id INTEGER PRIMARY KEY,walk_id TEXT NOT NULL,page_number INTEGER NOT NULL,listing_order TEXT NOT NULL,
 project_ids TEXT NOT NULL,observed_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS scout_page_views_walk ON scout_page_views(walk_id,id);
CREATE TABLE IF NOT EXISTS scout_card_versions (
 platform TEXT NOT NULL,project_id TEXT NOT NULL,listing_hash TEXT NOT NULL,listing TEXT NOT NULL,
 first_seen TEXT NOT NULL,PRIMARY KEY(platform,project_id,listing_hash));
CREATE TRIGGER IF NOT EXISTS scout_project_new AFTER INSERT ON projects BEGIN
 INSERT INTO scout_history(platform,project_id,state,reason,source,created_at)
 VALUES(NEW.platform,NEW.id,NEW.status,NEW.reason,'project',NEW.first_seen);
END;
CREATE TRIGGER IF NOT EXISTS scout_project_changed AFTER UPDATE OF status,reason ON projects
 WHEN OLD.status<>NEW.status OR OLD.reason<>NEW.reason BEGIN
 INSERT INTO scout_history(platform,project_id,state,reason,source,created_at)
 VALUES(NEW.platform,NEW.id,NEW.status,NEW.reason,'project',strftime('%Y-%m-%dT%H:%M:%f+00:00','now'));
END;
CREATE TRIGGER IF NOT EXISTS scout_offer_new AFTER INSERT ON offers BEGIN
 INSERT INTO scout_history(platform,project_id,state,reason,source,created_at)
 VALUES(NEW.platform,NEW.project_id,CASE NEW.status WHEN 'draft' THEN 'awaiting_decision' ELSE NEW.status END,
 NEW.detail,'offer',NEW.changed_at);
END;
CREATE TRIGGER IF NOT EXISTS scout_offer_changed AFTER UPDATE OF status ON offers WHEN OLD.status<>NEW.status BEGIN
 INSERT INTO scout_history(platform,project_id,state,reason,source,created_at)
 VALUES(NEW.platform,NEW.project_id,NEW.status,NEW.detail,'offer',NEW.changed_at);
END;
CREATE VIEW IF NOT EXISTS scout_catalog AS
 SELECT p.*, s.published_at,s.category,s.content_hash,s.listing_hash,s.filter_pass,s.filter_reason,
 (SELECT a.score FROM project_analysis a WHERE a.platform=p.platform AND a.project_id=p.id
  ORDER BY a.created_at DESC LIMIT 1) AS feasibility,
 o.status AS offer_status, c.units AS offer_connect_cost, c.source AS connect_cost_source,
 CASE WHEN p.status IN ('responded','ordered','closed') THEN p.status
      WHEN o.status='sent' THEN 'offered'
      WHEN o.status IN ('draft','approved') THEN 'awaiting_decision'
      WHEN o.status='declined' THEN 'rejected' ELSE p.status END AS scout_status
 FROM projects p LEFT JOIN scout_projects s ON s.platform=p.platform AND s.project_id=p.id
 LEFT JOIN offers o ON o.platform=p.platform AND o.project_id=p.id
 LEFT JOIN scout_connects c ON c.platform=p.platform AND c.project_id=p.id;
CREATE TABLE IF NOT EXISTS tasks (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, task_key TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
 priority INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 available_at TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task_results (
 task_id INTEGER PRIMARY KEY, outcome TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operator_controls (
 scope TEXT NOT NULL, name TEXT NOT NULL, paused INTEGER NOT NULL, changed_at TEXT NOT NULL,
 PRIMARY KEY(scope,name));
CREATE TABLE IF NOT EXISTS orders (
 id TEXT PRIMARY KEY, status TEXT NOT NULL, deadline TEXT, title TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
 id INTEGER PRIMARY KEY, order_id TEXT, direction TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS agents (
 name TEXT PRIMARY KEY, status TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
 order_id TEXT, name TEXT, status TEXT NOT NULL, PRIMARY KEY(order_id,name));
CREATE TABLE IF NOT EXISTS finance (
 id INTEGER PRIMARY KEY, order_id TEXT NOT NULL, amount_kopecks INTEGER NOT NULL,
 kind TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_finance (
 platform TEXT NOT NULL, event_id TEXT NOT NULL, order_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('income','commission','refund','expense')), amount_kopecks INTEGER NOT NULL CHECK(amount_kopecks>0),
 observed_at TEXT NOT NULL, PRIMARY KEY(platform,event_id)
);
CREATE TABLE IF NOT EXISTS market_expectations (
 platform TEXT NOT NULL, order_id TEXT NOT NULL, expected_kopecks INTEGER CHECK(expected_kopecks>=0),
 payment_state TEXT NOT NULL CHECK(payment_state IN ('unpaid','unknown','confirmed','refunded')),
 updated_at TEXT NOT NULL, PRIMARY KEY(platform,order_id)
);
CREATE TABLE IF NOT EXISTS market_settlements (
 platform TEXT NOT NULL, order_id TEXT NOT NULL, gross_kopecks INTEGER, expected_commission_kopecks INTEGER,
 agreed_net_kopecks INTEGER, expected_net_kopecks INTEGER, income_kopecks INTEGER NOT NULL, commission_kopecks INTEGER NOT NULL,
 refund_kopecks INTEGER NOT NULL, net_kopecks INTEGER NOT NULL, state TEXT NOT NULL, updated_at TEXT NOT NULL,
 PRIMARY KEY(platform,order_id));
CREATE TABLE IF NOT EXISTS finance_refs (
 ref TEXT PRIMARY KEY, finance_id INTEGER NOT NULL UNIQUE REFERENCES finance(id));
CREATE TABLE IF NOT EXISTS usage (
 id INTEGER PRIMARY KEY, model TEXT NOT NULL, effort TEXT, seconds REAL, input_tokens INTEGER,
 output_tokens INTEGER, cached_input_tokens INTEGER, outcome TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, label TEXT NOT NULL, info TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS errors (id INTEGER PRIMARY KEY, category TEXT NOT NULL, info TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tool_registry (name TEXT PRIMARY KEY, version TEXT NOT NULL, info TEXT NOT NULL);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def day_start():
    moscow = timezone(timedelta(hours=3))
    local = datetime.now(moscow).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(timezone.utc).isoformat(timespec="microseconds")


class Store:
    def __init__(self, path, *, simulation=False):
        self.path = Path(path)
        self.simulation = simulation
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            self.check(db, "quick_check")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(TABLES)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(projects)")}
            for column in ("proposal_count", "connect_cost"):
                if column not in columns:
                    db.execute(f"ALTER TABLE projects ADD COLUMN {column} INTEGER CHECK({column}>=0)")
            db.executemany("INSERT OR IGNORE INTO settings VALUES (?,?)",
                           ((key, json.dumps(value)) for key, value in DEFAULTS.items()))
        if not simulation:
            self.seed()
        self._scout_backfill()

    @contextmanager
    def connection(self, immediate=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def query(self, sql, args=()):
        with self.connection() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def write(self, sql, args=()):
        with self.connection() as db:
            return db.execute(sql, args).rowcount

    def observe_market_finance(self, platform, order_id, *, expected, events, unpaid=False, expected_commission=None, expected_net=None):
        """Reconcile only immutable, separately identified marketplace ledger entries."""
        if self.simulation or platform != "kwork":
            raise ValueError("Ожидается рабочий реестр площадки")
        if any(value is not None and (type(value) is not int or value < 0)
               for value in (expected, expected_commission, expected_net)):
            raise ValueError("Некорректная ожидаемая сумма")
        with self.connection(immediate=True) as db:
            if not db.execute("SELECT 1 FROM market_records WHERE platform=? AND kind='order' AND remote_id=?",
                              (platform, order_id)).fetchone():
                raise ValueError("Финансовая операция не связана с заказом")
            for key, kind, amount in events:
                if (not isinstance(key, str) or not key or len(key) > 80
                        or kind not in {"income", "commission", "refund", "expense"}
                        or type(amount) is not int or amount <= 0):
                    raise ValueError("Неподтверждённый формат финансовой записи")
                saved = db.execute("SELECT order_id,kind,amount_kopecks FROM market_finance WHERE platform=? AND event_id=?",
                                   (platform, key)).fetchone()
                current = (order_id, kind, amount)
                if saved is not None and tuple(saved) != current:
                    raise ValueError("Квитанция изменилась, требуется сверка")
                db.execute("INSERT OR IGNORE INTO market_finance VALUES(?,?,?,?,?,?)",
                           (platform, key, *current, now()))
            totals = dict(db.execute("""SELECT kind,sum(amount_kopecks) FROM market_finance WHERE platform=? AND order_id=?
                                     GROUP BY kind""", (platform, order_id)).fetchall())
            income, refund = totals.get("income", 0), totals.get("refund", 0)
            previous = db.execute("SELECT expected_kopecks FROM market_expectations WHERE platform=? AND order_id=?",
                                  (platform, order_id)).fetchone()
            prior_terms = db.execute("""SELECT expected_commission_kopecks,agreed_net_kopecks FROM market_settlements
                                      WHERE platform=? AND order_id=?""", (platform, order_id)).fetchone()
            gross = expected if expected is not None else previous[0] if previous else None
            fee = expected_commission if expected_commission is not None else prior_terms[0] if prior_terms else None
            commission = totals.get("commission", 0)
            net = income - commission - refund
            agreed_net = expected_net if expected_net is not None else prior_terms[1] if prior_terms else None
            expected_net = agreed_net
            if expected_net is None and gross is not None and fee is not None:
                expected_net = gross - fee
            state = "unknown"
            if income and refund and net == 0:
                state = "refunded"
            elif expected_net is not None and expected_net > 0 and (gross is None or expected_net <= gross):
                if net == expected_net:
                    state = "confirmed"
                elif 0 < net < expected_net:
                    state = "partial"
            elif expected_net is None and gross is not None and 0 < net < gross:
                state = "partial"
            elif expected_net is None and gross and income == gross and not commission and not refund:
                # The entire independently observed gross price has been credited.
                state = "confirmed"
            if not totals and unpaid:
                state = "unpaid"
            db.execute("""INSERT OR REPLACE INTO market_settlements VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (platform, order_id, gross, fee, agreed_net, expected_net, income, commission, refund, net, state, now()))
            db.execute("""INSERT INTO market_expectations VALUES(?,?,?,?,?) ON CONFLICT(platform,order_id)
                DO UPDATE SET expected_kopecks=coalesce(excluded.expected_kopecks,market_expectations.expected_kopecks),
                payment_state=excluded.payment_state,updated_at=excluded.updated_at""",
                       (platform, order_id, gross, "unknown" if state == "partial" else state, now()))
        return state

    def record_finance(self, order, kind, amount, reference=None):
        ref = "payment:" + reference if reference else f"manual:{order}:{kind}:{amount}"
        with self.connection(immediate=True) as db:
            if db.execute("SELECT 1 FROM finance_refs WHERE ref=?", (ref,)).fetchone():
                return False
            if not reference and db.execute(
                "SELECT 1 FROM finance WHERE order_id=? AND kind=? AND amount_kopecks=?", (order, kind, amount)
            ).fetchone():
                return False
            row = db.execute("INSERT INTO finance(order_id,amount_kopecks,kind,created_at) VALUES(?,?,?,?)",
                             (order, amount, kind, now()))
            db.execute("INSERT INTO finance_refs VALUES(?,?)", (ref, row.lastrowid))
            db.execute("INSERT INTO events(label,info,created_at) VALUES(?,?,?)",
                       ("Учтена финансовая запись", order, now()))
            return True

    @staticmethod
    def _settings(db):
        return {row["key"]: json.loads(row["value"]) for row in db.execute("SELECT * FROM settings")}

    def settings(self):
        with self.connection() as db:
            return self._settings(db)

    @staticmethod
    def active_count(db):
        return db.execute(
            "SELECT count(*) FROM orders WHERE status NOT IN "
            "('delivered','accepted','closed','cancelled','expired','rejected','customer_rejected','superseded')"
        ).fetchone()[0]

    @staticmethod
    def active_limit(settings):
        return min(settings["max_active_orders"], 2) if settings["cold_start"] else settings["max_active_orders"]

    def update(self, **values):
        for key, limit in (("min_net_kopecks",10**12),("confirmed_fee_pct",100)):
            value = values.get(key)
            if value is not None and (type(value) is not int or not 0<=value<=limit):
                raise ValueError("Недопустимые финансовые настройки")
        if values.keys() - DEFAULTS.keys():
            raise ValueError("Неизвестная настройка")
        with self.connection(immediate=True) as db:
            db.executemany("UPDATE settings SET value=? WHERE key=?",
                           ((json.dumps(value, ensure_ascii=False), key) for key, value in values.items()))

    def event(self, label, info=""):
        self.write("INSERT INTO events(label,info,created_at) VALUES(?,?,?)", (label, info[:300], now()))

    def control(self, scope, name, paused):
        if scope not in {"role", "queue"} or not name or len(name) > 64:
            raise ValueError("Неизвестная очередь или роль")
        with self.connection(immediate=True) as db:
            db.execute("INSERT OR REPLACE INTO operator_controls VALUES(?,?,?,?)", (scope, name, int(paused), now()))
            db.execute("INSERT INTO events(label,info,created_at) VALUES(?,?,?)",
                       ("Управление очередью", f"{scope}/{name}: {'pause' if paused else 'resume'}", now()))

    def control_paused(self, scope, name):
        return bool(self.query("SELECT 1 FROM operator_controls WHERE scope=? AND name=? AND paused=1", (scope, name)))

    def control_task(self, task_id, operation):
        changes = {"hold": ("held", "pending"), "resume": ("pending", "held")}
        with self.connection(immediate=True) as db:
            if operation in changes:
                state, previous = changes[operation]
                count = db.execute("UPDATE tasks SET state=? WHERE id=? AND state=?", (state, task_id, previous)).rowcount
            elif operation in {"raise", "lower"}:
                count = db.execute("""UPDATE tasks SET priority=CASE WHEN kind='order' THEN ? ELSE ? END
                    WHERE id=? AND state IN ('pending','held')""", ((1, 35) if operation == "raise" else (20, 60)) + (task_id,)).rowcount
            else:
                return False
            if count:
                db.execute("INSERT INTO events(label,info,created_at) VALUES(?,?,?)",
                           ("Управление задачей", f"{task_id}: {operation}", now()))
            return count == 1

    def error(self, category, info):
        self.write("INSERT INTO errors(category,info,created_at) VALUES(?,?,?)", (category, info[:300], now()))
        self.event("Ошибка", f"{category}: {info[:230]}")

    @staticmethod
    def _upsert_project(db, project, *, stamp, replace_description=False):
        fields = asdict(project)
        db.execute("""INSERT INTO projects
                (platform,id,url,title,description,budget_min,budget_max,listing_time,first_seen,last_seen,proposal_count,connect_cost)
                VALUES (:platform,:id,:url,:title,:description,:budget_min,:budget_max,:listing_time,:stamp,:stamp,:proposal_count,:connect_cost)
                ON CONFLICT(platform,id) DO UPDATE SET url=excluded.url,title=excluded.title,
                description=CASE WHEN :replace_description OR length(excluded.description)>=length(projects.description)
                    THEN excluded.description ELSE projects.description END,
                budget_min=coalesce(excluded.budget_min,projects.budget_min),
                budget_max=coalesce(excluded.budget_max,projects.budget_max),
                listing_time=coalesce(excluded.listing_time,projects.listing_time),last_seen=excluded.last_seen,
                proposal_count=coalesce(excluded.proposal_count,projects.proposal_count),
                connect_cost=coalesce(excluded.connect_cost,projects.connect_cost)""",
                   dict(fields, stamp=stamp, replace_description=replace_description))

    def _scout_backfill(self):
        with self.connection(immediate=True) as db:
            rows = db.execute("""SELECT p.* FROM projects p LEFT JOIN scout_projects s ON s.platform=p.platform
                AND s.project_id=p.id WHERE s.project_id IS NULL""").fetchall()
            for row in rows:
                values = dict(row)
                project = Project(**{key: values.get(key) for key in Project.__dataclass_fields__})
                verdict = {"candidate": 1, "analyzed": 1, "rejected": 0}.get(row["status"])
                db.execute("INSERT INTO scout_projects(platform,project_id,content_hash,filter_pass,filter_reason) VALUES(?,?,?,?,?)",
                           (project.platform, project.id, content_hash(project), verdict, row["reason"]))
            db.execute("""INSERT INTO scout_history(platform,project_id,state,reason,source,created_at)
                SELECT platform,id,status,reason,'existing_snapshot',last_seen FROM projects p
                WHERE NOT EXISTS(SELECT 1 FROM scout_history h WHERE h.platform=p.platform AND h.project_id=p.id AND h.source<>'offer')""")

    def upsert(self, project: Project, *, viewed=False):
        with self.connection(immediate=True) as db:
            self._upsert_project(db, project, stamp=now(), replace_description=viewed)
            db.execute("""INSERT INTO scout_projects(platform,project_id,published_at,category,content_hash)
                VALUES(?,?,?,?,?) ON CONFLICT(platform,project_id) DO UPDATE SET
                published_at=coalesce(excluded.published_at,scout_projects.published_at),
                category=coalesce(excluded.category,scout_projects.category),content_hash=excluded.content_hash""",
                       (project.platform, project.id, published_at(project.published_at), project.category, content_hash(project)))
            if viewed:
                db.execute("""UPDATE projects SET status='viewed' WHERE platform=? AND id=?
                    AND status IN ('new','candidate','viewed','analyzed')""", (project.platform, project.id))

    def verify_scout_detail(self, project):
        key = project.platform, project.id
        stamp = now()
        digest = content_hash(project)
        with self.connection(immediate=True) as db:
            previous = db.execute("SELECT digest FROM scout_detail_revisions WHERE platform=? AND project_id=?", key).fetchone()
            changed = previous is not None and previous["digest"] != digest
            self._upsert_project(db, project, stamp=stamp, replace_description=True)
            db.execute("""INSERT OR REPLACE INTO scout_detail_revisions VALUES(?,?,?,?)""", (*key, digest, stamp))
            db.execute("UPDATE scout_projects SET content_hash=? WHERE platform=? AND project_id=?", (digest, *key))
            if changed:
                db.execute("""UPDATE offers SET status='needs_review',detail=?,changed_at=?
                    WHERE platform=? AND project_id=? AND status IN ('draft','approved') AND attempted_at IS NULL""",
                           ("Полное ТЗ изменилось", stamp, *key))
                db.execute("""UPDATE projects SET status='candidate',reason=? WHERE platform=? AND id=?
                    AND status IN ('analyzed','viewed','candidate')""", ("Полное ТЗ изменилось", *key))
                db.execute("INSERT INTO scout_history(platform,project_id,state,reason,source,created_at) VALUES(?,?,'detail_changed',?,'detail',?)",
                           (*key, digest, stamp))
            return changed

    def observe_project(self, project, accepted, reason):
        with self.connection(immediate=True) as db:
            fresh, _, _, _ = self._observe_project(db, project, lambda _: (accepted, reason))
            return fresh

    def _observe_project(self, db, project, evaluate, *, filter_key=None, incremental=False):
        stamp = now()
        digest = content_hash(project)
        key = project.platform, project.id
        old = db.execute("""SELECT p.status,s.listing_hash,s.filter_pass,s.filter_reason,r.filter_key
            FROM projects p LEFT JOIN scout_projects s ON s.platform=p.platform AND s.project_id=p.id
            LEFT JOIN scout_rules r ON r.platform=p.platform AND r.project_id=p.id
            WHERE p.platform=? AND p.id=?""", key).fetchone()
        changed = old is None or old["listing_hash"] != digest
        cached = incremental and not changed and old["filter_key"] == filter_key and old["filter_pass"] is not None
        accepted, reason = (bool(old["filter_pass"]), old["filter_reason"]) if cached else evaluate(project)
        self._upsert_project(db, project, stamp=stamp, replace_description=bool(old and old["listing_hash"] and changed))
        db.execute("""INSERT INTO scout_projects VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(platform,project_id) DO UPDATE SET published_at=coalesce(excluded.published_at,scout_projects.published_at),
            category=coalesce(excluded.category,scout_projects.category), listing_hash=excluded.listing_hash,
            content_hash=CASE WHEN scout_projects.listing_hash=excluded.listing_hash THEN scout_projects.content_hash
                              ELSE excluded.content_hash END,
            filter_pass=excluded.filter_pass,filter_reason=excluded.filter_reason""",
                   (*key, published_at(project.published_at), project.category, digest, digest, int(accepted), reason))
        if filter_key:
            db.execute("INSERT OR REPLACE INTO scout_rules VALUES(?,?,?)", (*key, filter_key))
        if not old or old["status"] not in {"offered", "responded", "ordered", "closed"}:
            if not accepted or changed or old["filter_pass"] != int(accepted) or old["status"] == "new":
                db.execute("UPDATE projects SET status=?,reason=? WHERE platform=? AND id=?",
                           ("candidate" if accepted else "rejected", reason, *key))
        if project.platform == "kwork" and accepted and (old is None or old["filter_pass"] != 1):
            payload = {"id": project.id, "title": project.title, "url": project.url,
                       "budget": project.budget_max, "remaining": project.listing_time,
                       "proposals": project.proposal_count, "connect_cost": project.connect_cost}
            db.execute("INSERT INTO events(label,info,created_at) VALUES(?,?,?)",
                       ("Найден кандидат Kwork", json.dumps(payload, ensure_ascii=False), stamp))
        return old is None, changed and old is not None, accepted, reason

    def open_scout_walk(self, platform, mode, scope, filter_key):
        with self.connection(immediate=True) as db:
            row = db.execute("""SELECT * FROM scout_walks WHERE platform=? AND mode=? AND scope=? AND filter_key=?
                AND end_reason IS NULL ORDER BY started_at DESC LIMIT 1""", (platform, mode, scope, filter_key)).fetchone()
            if row is not None:
                return dict(row)
            identity = uuid4().hex
            db.execute("INSERT INTO scout_walks(id,platform,mode,scope,filter_key,started_at) VALUES(?,?,?,?,?,?)",
                       (identity, platform, mode, scope, filter_key, now()))
            return dict(db.execute("SELECT * FROM scout_walks WHERE id=?", (identity,)).fetchone())

    def prepare_scout_walk(self, walk, revision):
        with self.connection(immediate=True) as db:
            old = db.execute("SELECT * FROM scout_walk_revisions WHERE walk_id=?", (walk["id"],)).fetchone()
            resumed = bool(walk["pages"])
            if resumed and (revision is None or old is None or revision != old["revision"]):
                db.execute("UPDATE scout_walks SET cursor=NULL,visited='[]',pages=0 WHERE id=?", (walk["id"],))
                walk = dict(walk, cursor=None, visited="[]", pages=0)
            furthest = old["furthest_page"] if old else 0
            db.execute("INSERT OR REPLACE INTO scout_walk_revisions VALUES(?,?,?)", (walk["id"], revision or "", furthest))
        return walk, resumed, furthest

    def scout_boundary(self, walk):
        rows = self.query("SELECT head FROM scout_boundaries WHERE platform=? AND scope=? AND filter_key=?",
                          (walk["platform"], walk["scope"], walk["filter_key"]))
        return set(json.loads(rows[0]["head"])) if rows else set()

    def record_scout_page(self, walk, page, cursor, pages, depth, evaluate, *, needs_coverage=False, head=None):
        unique = {}
        for project in page.projects:
            if project.platform != walk["platform"]:
                raise ValueError("Страница Scout содержит карточку другой площадки")
            keep_project(unique, project)
        visited = [*json.loads(walk["visited"]), cursor]
        end = (page.end_reason or "exhausted") if page.next_cursor is None else ("depth" if pages >= depth else None)
        if page.next_cursor is not None and page.next_cursor in visited:
            end = "cursor_repeated"
        if end == "depth" and needs_coverage:
            end = None
        with self.connection(immediate=True) as db:
            stamp = now()
            db.execute("INSERT INTO scout_page_views(walk_id,page_number,listing_order,project_ids,observed_at) VALUES(?,?,?,?,?)",
                       (walk["id"], pages, page.order or "unknown", json.dumps([p.id for p in page.projects]), stamp))
            db.executemany("INSERT OR IGNORE INTO scout_card_versions VALUES(?,?,?,?,?)",
                           ((p.platform, p.id, content_hash(p), json.dumps(asdict(p), ensure_ascii=False), stamp)
                            for p in page.projects))
            projects = unique.values() if page.order == "feed" else newest(unique.values())
            for project in projects:
                key = walk["id"], project.id
                previous = db.execute("SELECT * FROM scout_walk_items WHERE walk_id=? AND project_id=?", key).fetchone()
                if previous:
                    prior_listing = Project(**json.loads(previous["listing"]))
                    merged = {(project.platform, project.id): prior_listing}
                    keep_project(merged, project)
                    project = next(iter(merged.values()))
                    if project == prior_listing:
                        continue
                fresh, changed, accepted, reason = self._observe_project(
                    db, project, evaluate, filter_key=walk["filter_key"], incremental=walk["mode"] == "incremental")
                if previous:
                    fresh = previous["fresh"]
                    changed = not fresh and (previous["changed"] or changed)
                db.execute("INSERT OR REPLACE INTO scout_walk_items VALUES(?,?,?,?,?,?,?)",
                           (*key, json.dumps(asdict(project), ensure_ascii=False), int(fresh), int(changed), int(accepted), reason))
            db.execute("UPDATE scout_walks SET cursor=?,visited=?,pages=?,end_reason=? WHERE id=?",
                       (page.next_cursor, json.dumps(visited), pages, end, walk["id"]))
            db.execute("UPDATE scout_walk_revisions SET furthest_page=max(furthest_page,?) WHERE walk_id=?",
                       (pages, walk["id"]))
            if end in {"exhausted", "depth", "visible_end"} and head:
                db.execute("INSERT OR REPLACE INTO scout_boundaries VALUES(?,?,?,?,?,?)",
                           (walk["platform"], walk["scope"], walk["filter_key"], json.dumps(sorted(head)), walk["id"], now()))
        return dict(walk, cursor=page.next_cursor, visited=json.dumps(visited), pages=pages, end_reason=end)

    def scout_walk_counts(self, walk_id):
        return self.query("""SELECT fresh,changed,accepted,reason,count(*) AS n FROM scout_walk_items
            WHERE walk_id=? GROUP BY fresh,changed,accepted,reason""", (walk_id,))

    def save_scout_run(self, report):
        values = dict(vars(report), reasons=dict(report.reasons))
        self.write("INSERT OR REPLACE INTO scout_runs VALUES(?,?)", (report.started_at, json.dumps(values, ensure_ascii=False)))

    def mark_scout_stage(self, platform, project_id, stage, reason=""):
        prior = {"responded": ("offered",), "ordered": ("offered", "responded"), "closed": ("offered", "responded", "ordered")}
        if stage not in prior:
            raise ValueError("Неизвестный этап сделки")
        placeholders = ",".join("?" for _ in prior[stage])
        return self.write(f"UPDATE projects SET status=?,reason=? WHERE platform=? AND id=? AND status IN ({placeholders})",
                          (stage, reason, platform, project_id, *prior[stage])) == 1

    def seed(self):
        with self.connection(immediate=True) as db:
            db.execute("""INSERT OR IGNORE INTO projects
                (platform,id,url,title,description,budget_min,budget_max,first_seen,last_seen)
                VALUES ('kwork','3277258',?,?,?,?,?,'2026-12-07','2026-12-07')""",
                ("https://kwork.ru/projects/3277258/view", "Парсинг списка аптек",
                 "Сбор цен нескольких аптек в Казахстане с 103.kz.", 500, 1500))
            result = db.execute("""INSERT OR IGNORE INTO offers VALUES
                ('kwork','3277258',?,?,1500,2,'sent',?,?,?,?)""",
                ("Сбор цен аптек 103.kz в Excel", SEED_DESCRIPTION,
                 "Этап 0: отправка подтверждена записью в «Моих откликах»",
                 "2026-12-07", now(), None))
            if result.rowcount:
                db.execute("UPDATE projects SET status='offered' WHERE platform='kwork' AND id='3277258'")
            db.execute("""UPDATE offers SET created_at='2026-12-07'
                WHERE platform='kwork' AND project_id='3277258'
                AND detail LIKE 'Этап 0:%' AND created_at<>'2026-12-07'""")

    def offer(self, platform, proposal: Proposal, detail_digest=None):
        with self.connection(immediate=True) as db:
            changed = db.execute("""INSERT INTO offers VALUES
                (?,?,?,?,?,?,'draft','',?,?,NULL) ON CONFLICT(platform,project_id) DO UPDATE SET
                title=excluded.title, body=excluded.body, price=excluded.price, days=excluded.days, status='draft',
                detail='', created_at=excluded.created_at, changed_at=excluded.changed_at
                WHERE offers.status='needs_review' AND offers.attempted_at IS NULL""",
                (platform, proposal.project_id, proposal.title, proposal.body, proposal.price, proposal.days, now(), now())).rowcount
            if changed and detail_digest:
                db.execute("INSERT OR REPLACE INTO offer_versions VALUES(?,?,?)", (platform, proposal.project_id, detail_digest))
            return changed

    def decide_offer(self, platform, project_id, approved, stop_requested):
        with self.connection(immediate=True) as db:
            settings = self._settings(db)
            if stop_requested() or settings["halted"] or settings["mode"] != "semi_auto":
                return False
            return db.execute("""UPDATE offers SET status=?,changed_at=? WHERE platform=? AND project_id=?
                AND status IN ('draft','approved') AND attempted_at IS NULL""",
                ("approved" if approved else "declined", now(), platform, project_id)).rowcount == 1

    @staticmethod
    def _wallet_state(db):
        row = db.execute("""SELECT w.*, (SELECT count(*) FROM kwork_wallet_uses WHERE state='reserved') AS reserved
                            FROM kwork_wallet w WHERE id=1""").fetchone()
        if row is None:
            return None
        wallet = dict(row)
        moscow_today = datetime.now(timezone(timedelta(hours=3))).date().isoformat()
        wallet["needs_check"] = bool(wallet["needs_check"] or wallet["renew_on"] <= moscow_today)
        wallet["available"] = 0 if wallet["needs_check"] else max(0, wallet["remaining"] - wallet["reserved"])
        return wallet

    def kwork_connects(self):
        with self.connection() as db:
            return self._wallet_state(db)

    def kwork_connects_available(self):
        return (self.kwork_connects() or {}).get("available", 0)

    def confirm_kwork_connects(self, remaining, renew_on, *, source):
        if self.simulation or type(remaining) is not int or not 0 <= remaining <= 30:
            raise ValueError("Укажите целый остаток бесплатных коннектов от 0 до 30")
        try:
            next_day = date.fromisoformat(renew_on)
        except (TypeError, ValueError):
            raise ValueError("Укажите дату обновления в формате ГГГГ-ММ-ДД") from None
        if next_day <= datetime.now(timezone(timedelta(hours=3))).date():
            raise ValueError("Сверьте кабинет и укажите будущую дату обновления")
        with self.connection(immediate=True) as db:
            if db.execute("SELECT 1 FROM kwork_wallet_uses WHERE state='reserved' LIMIT 1").fetchone():
                raise ValueError("Сначала требуется сверка зарезервированного отклика")
            stamp = now()
            db.execute("INSERT OR REPLACE INTO kwork_wallet VALUES(1,?,?,?,0)", (remaining, next_day.isoformat(), stamp))
            db.execute("INSERT INTO kwork_wallet_confirmations(remaining,renew_on,source,created_at) VALUES(?,?,?,?)",
                       (remaining, next_day.isoformat(), source, stamp))

    def check_observed_kwork_connects(self, value):
        if value is None:
            return
        with self.connection(immediate=True) as db:
            wallet = self._wallet_state(db)
            if wallet and not wallet["reserved"] and not wallet["needs_check"] and value != wallet["remaining"]:
                db.execute("UPDATE kwork_wallet SET needs_check=1 WHERE id=1")

    def reconcile_owner_no_debit(self, project_id):
        if self.simulation:
            return False
        with self.connection(immediate=True) as db:
            eligible = db.execute("""SELECT 1 FROM offers o JOIN kwork_wallet_uses u ON u.project_id=o.project_id
                WHERE o.platform='kwork' AND o.project_id=? AND o.status='unknown' AND u.state='reserved'""",
                                  (project_id,)).fetchone()
            if not eligible:
                return False
            stamp = now()
            db.execute("UPDATE kwork_wallet_uses SET state='released',updated_at=? WHERE project_id=?", (stamp, project_id))
            db.execute("""UPDATE offers SET status='not_sent',changed_at=?,detail='Владелец подтвердил отсутствие отклика и списания'
                          WHERE platform='kwork' AND project_id=?""", (stamp, project_id))
            db.execute("UPDATE scout_connects SET units=0,source='owner_reconciled_no_debit' WHERE platform='kwork' AND project_id=?",
                       (project_id,))
            return True

    @classmethod
    def offer_capacity(cls, db, settings, *, live=False):
        current_date = datetime.now(timezone(timedelta(hours=3))).date().isoformat()
        used = db.execute("""SELECT count(*) FROM offers WHERE attempted_at>=?
            OR (attempted_at IS NULL AND status='sent' AND created_at=?)""",
            (day_start(), current_date)).fetchone()[0]
        daily_limit = min(settings["daily_offers"], 3) if settings["cold_start"] else settings["daily_offers"]
        max_active = min(2, cls.active_limit(settings)) if live else cls.active_limit(settings)
        return dict(remaining_today=max(0, daily_limit-used), order_slots=max(0, max_active-cls.active_count(db)))

    def trial_offer_matches(self, db, ticket, proposal):
        """Only the active, owner-confirmed trial step may use its own offer."""
        if self.simulation or not ticket or not proposal or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='step_trials'").fetchone():
            return False
        row = db.execute("""SELECT t.context,o.title,o.body,o.price,o.days FROM step_trials t
            JOIN offers o ON o.platform='kwork' AND o.project_id=t.project
            WHERE t.project=? AND t.phase='offer' AND t.ticket=?
            AND o.status='approved' AND o.attempted_at IS NULL
            AND EXISTS (SELECT 1 FROM step_log WHERE project=t.project AND stage='offer' AND result='running')
            AND NOT EXISTS (SELECT 1 FROM operator_controls WHERE scope='role'
                            AND name IN ('Sales','CEO') AND paused=1)""", (proposal.project_id, ticket)).fetchone()
        if not row:
            return False
        context = json.loads(row["context"])
        return (not context.get("manual_offer") and context.get("assessment", {}).get("decision") == "APPROVE"
                and context.get("proposal") == {k: row[k] for k in ("title", "body", "price", "days")}
                and proposal == Proposal(proposal.project_id, row["title"], row["body"], row["price"], row["days"]))

    def before_click(self, platform, project_id, stop_requested, *, limited=False, trial_ticket=None, proposal=None):
        with self.connection(immediate=True) as db:
            settings = self._settings(db)
            sandbox = self.simulation and platform == "sandbox" and settings["mode"] == "sandbox"
            semi = settings["mode"] == "semi_auto"
            live = limited and not self.simulation and platform == "kwork" and settings["mode"] == "live_acceptance"
            trial = trial_ticket is not None
            if trial and not (semi and platform == "kwork" and proposal and proposal.project_id == project_id
                              and self.trial_offer_matches(db, trial_ticket, proposal)):
                raise PermissionError("Подтверждение шага или текст отклика изменились")
            if (stop_requested() or settings["halted"] or settings["paused"] or settings["draining"]
                    or (not (sandbox or live or trial) and (settings["mode"] not in {"full_auto", "semi_auto"} or not settings["mvp_verified"]))
                    or (self.simulation and not sandbox)
                    or settings["ai_paused_until"] > now()):
                raise PermissionError("Отправка отключена")
            if live and (db.execute("SELECT 1 FROM live_offer_slot").fetchone() or db.execute(
                "SELECT 1 FROM offers WHERE platform='kwork' AND status IN ('sending','unknown')"
            ).fetchone()):
                raise PermissionError("Разовый лимит исчерпан или требуется сверка предыдущего отклика")
            capacity = self.offer_capacity(db, settings, live=live)
            if not capacity["remaining_today"] or not capacity["order_slots"]:
                raise PermissionError("Достигнут лимит откликов или заказов")
            # Terms are indicative until negotiation. Recheck financial bounds at debit.
            permitted = db.execute("""SELECT 1 FROM offers o JOIN projects p
                ON p.platform=o.platform AND p.id=o.project_id WHERE o.platform=? AND o.project_id=?
                AND o.days>=1 AND o.price>=? AND o.price<=p.budget_max""",
                (platform, project_id, max(500 if settings["cold_start"] else 0, settings["min_budget"]))).fetchone()
            if not permitted:
                raise PermissionError("Недопустимая цена или срок предложения")
            if platform == "kwork" and not self.simulation:
                wallet = self._wallet_state(db)
                if not wallet or not wallet["available"]:
                    raise PermissionError("Бесплатные коннекты исчерпаны или требуется сверка")
                if db.execute("SELECT 1 FROM offers WHERE platform='kwork' AND status IN ('sending','unknown')").fetchone():
                    raise PermissionError("Сначала требуется сверить предыдущий отклик")
            changed = db.execute("""UPDATE offers SET status='sending',attempted_at=?,changed_at=?
                WHERE platform=? AND project_id=? AND status=? AND created_at>=? AND attempted_at IS NULL""",
                (now(), now(), platform, project_id, "approved" if semi else "draft", settings["auto_since"])).rowcount
            if changed != 1:
                raise PermissionError("Запись не подходит для новой отправки")
            db.execute("INSERT INTO offer_attempts VALUES(?,?,?,?)", (uuid4().hex, platform, project_id, now()))
            if live:
                db.execute("INSERT INTO live_offer_slot VALUES(1,?,?)", (project_id, now()))
            if platform == "kwork" and not self.simulation:
                db.execute("INSERT INTO kwork_wallet_uses VALUES(?,'reserved',?,?)", (project_id, now(), now()))
                db.execute("INSERT INTO scout_connects VALUES(?,?,1,?)", (platform, project_id, "owner_wallet_reserved"))
            elif sandbox:
                db.execute("INSERT INTO scout_connects VALUES(?,?,1,'sandbox')", (platform, project_id))

    def finish_offer(self, platform, project, state, detail, *, only_started=False, observed_connects=None):
        with self.connection(immediate=True) as db:
            changed = db.execute("""UPDATE offers SET status=?,detail=?,changed_at=?
                WHERE platform=? AND project_id=? AND status IN ('draft','approved','sending','unknown')
                AND (?=0 OR status IN ('sending','unknown'))""",
                (state, detail[:300], now(), platform, project, int(only_started))).rowcount
            if observed_connects is not None:
                db.execute("INSERT OR IGNORE INTO offer_connect_observations VALUES(?,?,?,?,?)",
                           (platform, project, *observed_connects, now()))
            if state == "sent":
                if platform == "kwork" and not self.simulation:
                    booked = db.execute("""UPDATE kwork_wallet_uses SET state='spent',updated_at=?
                        WHERE project_id=? AND state='reserved'""", (now(), project)).rowcount
                    if booked:
                        db.execute("UPDATE kwork_wallet SET remaining=remaining-1 WHERE id=1")
                        db.execute("""UPDATE scout_connects SET source='owner_wallet_spent' WHERE platform=? AND project_id=?""",
                                   (platform, project))
                db.execute("UPDATE projects SET status='offered' WHERE platform=? AND id=?", (platform, project))
                if changed and platform == "kwork":
                    row = db.execute("""SELECT o.title,o.body,o.price,o.days,o.attempted_at,p.url,p.title AS project_title,
                        c.units AS booked FROM offers o JOIN projects p ON p.platform=o.platform AND p.id=o.project_id
                        LEFT JOIN scout_connects c ON c.platform=o.platform AND c.project_id=o.project_id
                        WHERE o.platform=? AND o.project_id=?""", (platform, project)).fetchone()
                    if row and row["attempted_at"] is not None:
                        payload = dict(row)
                        payload["id"] = project
                        wallet = self._wallet_state(db)
                        payload["wallet_remaining"] = wallet["remaining"] if wallet else None
                        payload["observed_debit"] = (observed_connects[0] - observed_connects[1]
                            if observed_connects and None not in observed_connects and observed_connects[0] >= observed_connects[1]
                            else None)
                        payload["proof"] = detail[:300]
                        db.execute("INSERT INTO events(label,info,created_at) VALUES(?,?,?)",
                                   ("Отправка Kwork подтверждена", json.dumps(payload, ensure_ascii=False), now()))

    def proposal_rows(self, limit=12):
        return self.query("SELECT * FROM offers ORDER BY changed_at DESC LIMIT ?", (limit,))

    @staticmethod
    def _recover_action_attempts(db, identity=None):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='external_actions'").fetchone():
            return
        db.execute("""UPDATE external_actions SET state='unknown',changed_at=?,detail=?
            WHERE state='executing' AND (? IS NULL OR id=?)""",
                   (now(), "Перерыв между попыткой и подтверждением результата", identity, identity))

    def recover_action(self, identity):
        """Recover a single attempt while the caller owns the worker lock."""
        if not identity:
            raise ValueError("Требуется идентификатор операции")
        with self.connection(immediate=True) as db:
            self._recover_action_attempts(db, identity)

    def recover(self):
        with self.connection(immediate=True) as db:
            db.execute("UPDATE offers SET status='unknown',detail='Восстановлено после прерывания' WHERE status='sending'")
            db.execute("UPDATE tasks SET state='pending' WHERE state='running'")
            db.execute("UPDATE agents SET status='interrupted',updated_at=? WHERE status='running'", (now(),))
            self._recover_action_attempts(db)
            runtime = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='codex_runs'").fetchone()
            if runtime:
                db.execute("UPDATE codex_runs SET state='interrupted' WHERE state IN ('starting','running')")
                db.execute("UPDATE dag_runs SET state='interrupted' WHERE state='running'")
                db.execute("UPDATE dag_tasks SET state='interrupted' WHERE state='running'")

    def enqueue(self, kind, key, payload, priority):
        return self.write("""INSERT OR IGNORE INTO tasks(kind,task_key,payload,priority,available_at,created_at)
                      VALUES(?,?,?,?,?,?)""", (kind, key, json.dumps(payload, ensure_ascii=False), priority, now(), now()))

    def take(self, kinds=None, *, key_prefix=None, order_id=None, eligible=None):
        with self.connection(immediate=True) as db:
            query = """SELECT * FROM tasks WHERE state='pending' AND available_at<=?
                AND NOT EXISTS(SELECT 1 FROM operator_controls WHERE scope='queue' AND name=tasks.kind AND paused=1)"""
            args = [now()]
            if kinds is not None:
                if not kinds:
                    return None
                query += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
                args.extend(kinds)
            if order_id is not None:
                query += " AND kind='order' AND json_extract(payload,'$.order_id')=?"
                args.append(order_id)
            if key_prefix:
                query += " AND substr(task_key,1,?)=?"
                args.extend((len(key_prefix), key_prefix))
            query += " ORDER BY priority,id" + (" LIMIT 1" if eligible is None else "")
            for row in db.execute(query, args):
                task = dict(row, payload=json.loads(row["payload"]))
                if eligible is not None and not eligible(task):
                    continue
                db.execute("UPDATE tasks SET state='running', attempts=attempts+1 WHERE id=?", (row["id"],))
                return task
            return None

    def finish(self, task_id, state, message, available_at=None):
        with self.connection(immediate=True) as db:
            db.execute("UPDATE tasks SET state=?,available_at=? WHERE id=?", (state, available_at or now(), task_id))
            db.execute("INSERT OR REPLACE INTO task_results VALUES(?,?,?)", (task_id, message[:300], now()))

    def backup(self):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        target = self.path.parent / "backups" / f"{stamp}-{uuid4().hex[:8]}.sqlite3"
        target.parent.mkdir(exist_ok=True)
        self.restore_copy(self.path, target)
        for old in sorted(target.parent.glob("*.sqlite3"))[:-3]:
            old.unlink(missing_ok=True)
        return target

    @staticmethod
    def check(db, pragma):
        if [row[0] for row in db.execute(f"PRAGMA {pragma}")] != ["ok"]:
            raise RuntimeError("Проверка целостности SQLite не прошла")

    @classmethod
    def restore_copy(cls, source, target):
        source, target = Path(source).resolve(strict=True), Path(target).resolve()
        if target.exists():
            raise FileExistsError("Укажите новый файл для копии SQLite")
        with TemporaryDirectory(prefix=".sqlite-", dir=target.parent) as directory:
            temporary = Path(directory) / target.name
            original = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
            backup = sqlite3.connect(temporary)
            try:
                original.backup(backup)
                cls.check(backup, "integrity_check")
            finally:
                backup.close()
                original.close()
            descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(descriptor)
            try:
                temporary.replace(target)
            except OSError:
                target.unlink(missing_ok=True)
                raise
        return target
