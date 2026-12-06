import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .analysis import UNSUPPORTED_JOB, qualifies, rank
from .config import Config, read_profile
from .llm import InvalidResult, LLM, LLMError, LimitReached
from .models import Record
from .sources import collect
from .store import Store

log = logging.getLogger(__name__)
Notifier = Callable[[Record], Awaitable[int]]


class Agent:
    def __init__(self, config: Config, store: Store, llm: LLM):
        self.config = config
        self.store = store
        self.llm = llm
        self.lock = asyncio.Lock()

    def prefs(self):
        prefs = self.store.prefs(self.config.models[0])
        if prefs.model not in self.config.models:
            return prefs.model_copy(update={"model": self.config.models[0]})
        return prefs

    async def run(self, notify: Notifier | None = None, *, force=False) -> list[Record]:
        if self.lock.locked():
            return []
        async with self.lock:
            prefs = self.prefs()
            if not prefs.monitoring and not force:
                return []
            try:
                count = await asyncio.to_thread(collect, self.config, self.store)
                log.info("Imported new projects: %d", count)
            except Exception as error:
                log.error("Mail ingestion failed (%s)", type(error).__name__)
            if self.config.source != "demo" and self.config.llm_mode == "demo":
                log.info("Projects stored; API model is disabled")
                return []
            day = datetime.now(ZoneInfo(self.config.timezone)).date().isoformat()
            if notify and self.store.notices(day) >= prefs.max_notifications:
                return []
            profile = read_profile(self.config.profile_path)
            cutoff = datetime.now(UTC) - timedelta(days=self.config.imap_lookback_days)
            ranked = []
            for order in self.store.candidates(cutoff):
                if order.demo != (self.config.source == "demo"):
                    continue
                if order.budget_rub is None and prefs.min_budget > 0:
                    continue
                if order.budget_rub is not None and order.budget_rub < prefs.min_budget:
                    continue
                if not order.description:
                    continue
                if UNSUPPORTED_JOB.search(f"{order.title}\n{order.description}"):
                    log.info("Project %s excluded by task filter", order.project_id)
                    continue
                try:
                    analysis = await self.llm.analyze(order, profile, prefs.model)
                except InvalidResult:
                    log.warning("Project %s analysis failed validation", order.project_id)
                    continue
                except LimitReached:
                    continue
                except LLMError as error:
                    log.warning("Analysis paused: %s", error)
                    break
                score = rank(order, analysis, profile)
                if qualifies(analysis, score, prefs):
                    ranked.append(Record(order=order, analysis=analysis, rank=score))
            ranked.sort(key=lambda r: (r.rank.score, r.rank.profit_rub, r.order.received_at), reverse=True)
            delivered = []
            for record in ranked:
                latest = self.prefs()
                if not latest.monitoring and not force:
                    break
                if (latest.model != prefs.model or not qualifies(record.analysis, record.rank, latest)
                        or (record.order.budget_rub or 0) < latest.min_budget):
                    continue
                day = datetime.now(ZoneInfo(self.config.timezone)).date().isoformat()
                if notify and self.store.notices(day) >= latest.max_notifications:
                    break
                try:
                    record.draft = await self.llm.draft(record, profile, prefs.model)
                except InvalidResult:
                    log.warning("Project %s draft failed validation", record.order.project_id)
                    continue
                except LLMError as error:
                    log.warning("Preparing drafts paused: %s", error)
                    break
                latest = self.prefs()
                if not latest.monitoring and not force:
                    break
                if (latest.model != prefs.model or not qualifies(record.analysis, record.rank, latest)
                        or (record.order.budget_rub or 0) < latest.min_budget):
                    continue
                day = datetime.now(ZoneInfo(self.config.timezone)).date().isoformat()
                if not self.store.save_new_record(record):
                    continue
                if notify and not await self.send(record, notify, day, latest.max_notifications):
                    break
                delivered.append(record)
            return delivered

    async def send(self, record: Record, notify: Notifier, day: str, limit: int) -> bool:
        key = record.order.project_id
        if not self.store.claim_notice(key, day, limit):
            return False
        try:
            message_id = await notify(record)
        except (TelegramRetryAfter, TelegramForbiddenError, TelegramBadRequest) as error:
            self.store.finish_notice(key, "new")
            log.warning("Telegram rejected notification (%s); it remains queued", type(error).__name__)
            return False
        except (TelegramAPIError, OSError, TimeoutError, asyncio.CancelledError) as error:
            self.store.finish_notice(key, "uncertain")
            log.warning("Unconfirmed Telegram delivery for project %s", key)
            if isinstance(error, asyncio.CancelledError):
                raise
            return False
        self.store.finish_notice(key, "sent", message_id)
        return True

    async def regenerate(self, record: Record) -> str:
        profile = read_profile(self.config.profile_path)
        draft = await self.llm.draft(record, profile, self.prefs().model, regenerate=True)
        if not self.store.update_draft(record, draft):
            raise LLMError("Карточка изменилась. Откройте её и повторите действие.")
        return draft
