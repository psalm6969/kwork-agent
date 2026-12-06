import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .service import Agent, Notifier

log = logging.getLogger(__name__)


class Monitoring:
    def __init__(self, agent: Agent, notify: Notifier):
        self.agent = agent
        self.notify = notify
        self.zone = ZoneInfo(agent.config.timezone)
        self.scheduler = AsyncIOScheduler(timezone=self.zone)

    async def run(self):
        try:
            await self.agent.run(self.notify)
        except Exception as error:
            log.error("Monitoring failed (%s)", type(error).__name__)

    def configure(self, immediately=False):
        prefs = self.agent.prefs()
        if not prefs.monitoring:
            if self.scheduler.get_job("monitor"):
                self.scheduler.remove_job("monitor")
            return
        options = {"next_run_time": datetime.now(self.zone)} if immediately else {}
        self.scheduler.add_job(self.run, "interval", minutes=prefs.interval_minutes, id="monitor",
                               replace_existing=True, max_instances=1, coalesce=True, **options)
