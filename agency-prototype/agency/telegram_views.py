"""Read-only view of a named Sandbox run for operator panels."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3


class ReadOnlyStore:
    def __init__(self, path):
        self.uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"

    def query(self, statement, args=()):
        with closing(sqlite3.connect(self.uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(statement, args)]

    def settings(self):
        return {row["key"]: json.loads(row["value"]) for row in self.query("SELECT key,value FROM settings")}


class SandboxView(ReadOnlyStore):
    def __init__(self, name):
        root = Path(__file__).resolve().parents[1] / "state" / "sandbox"
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,55}", name):
            raise ValueError("Недопустимое имя запуска Sandbox")
        path = (root / name / "sandbox.sqlite3").resolve()
        if path.parent.parent != root.resolve() or not path.is_file():
            raise ValueError("Запуск Sandbox не найден")
        super().__init__(path)
