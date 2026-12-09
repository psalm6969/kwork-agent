"""Bounded retries for independent scheduler stages."""
from dataclasses import dataclass
import sqlite3
from time import monotonic

from .codex import CodexError
from .orders import OrderError
from .platform import PlatformError, access_restricted


RECOVERABLE = (PlatformError, CodexError, OrderError, PermissionError, OSError, sqlite3.Error, ValueError)


@dataclass
class Stage:
    due: float = 0
    failures: int = 0


class StageRetries:
    def __init__(self, agency):
        self.agency = agency
        self.stages = {}

    def prune(self, active):
        self.stages = {name: stage for name, stage in self.stages.items() if name in active}

    async def run(self, name, operation, interval, *, success_interval=None):
        stage = self.stages.setdefault(name, Stage())
        if monotonic() < stage.due or self.agency.stopped():
            return False, None
        try:
            result = await operation()
        except RECOVERABLE as exc:
            self.agency.store.error(name, type(exc).__name__ + " · " + str(exc)[:250])
            if access_restricted(exc):
                self.agency.stop()
            stage.failures += 1
            delay = min(interval, 15 * stage.failures) if stage.failures < 3 else interval
            if stage.failures >= 3:
                stage.failures = 0
            stage.due = monotonic() + delay
            return False, None
        stage.failures = 0
        stage.due = monotonic() + (interval if success_interval is None else success_interval)
        return True, result
