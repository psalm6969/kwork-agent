from dataclasses import dataclass
import asyncio
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .materials import Material


@dataclass(frozen=True)
class Project:
    platform: str
    id: str
    url: str
    title: str
    description: str = ""
    budget_min: int | None = None
    budget_max: int | None = None
    listing_time: str | None = None
    published_at: str | None = None
    category: str | None = None
    proposal_count: int | None = None
    connect_cost: int | None = None


@dataclass(frozen=True)
class ProjectPage:
    projects: tuple[Project, ...]
    next_cursor: str | None = None
    end_reason: str | None = None
    order: str | None = None


@dataclass(frozen=True)
class Proposal:
    project_id: str
    title: str
    body: str
    price: int
    days: int


@dataclass(frozen=True)
class Submission:
    state: str
    detail: str
    observed_connects: tuple[int, int | None] | None = None
    transfer: "MarketplaceTransfer | None" = None


@dataclass(frozen=True)
class MarketplaceRef:
    key: str
    path: str
    title: str
    status: str = ""


@dataclass(frozen=True)
class MarketplaceMessage:
    key: str
    body: str
    direction: str


@dataclass(frozen=True)
class MarketplaceAttachment:
    key: str
    name: str
    sha256: str | None = None


@dataclass(frozen=True)
class MarketplaceTransfer:
    key: str
    name: str
    sha256: str
    state: str


@dataclass(frozen=True)
class MarketplacePreview:
    title: str
    text: str


@dataclass(frozen=True)
class MarketplaceDetails:
    ref: MarketplaceRef
    brief: str
    messages: tuple[MarketplaceMessage, ...] = ()
    attachments: tuple[MarketplaceAttachment, ...] = ()
    observed_state: str | None = None
    expected_kopecks: int | None = None
    finance: tuple[tuple[str, str, int], ...] = ()
    source_project: str | None = None
    revision: str | None = None
    expected_commission_kopecks: int | None = None
    expected_net_kopecks: int | None = None
    transfers: tuple[MarketplaceTransfer, ...] = ()


def order_revision(brief, attachments, revision=None):
    sources = sorted((entry.key, entry.name, entry.sha256 or "") for entry in attachments)
    return hashlib.sha256(json.dumps([brief, sources, revision], ensure_ascii=False).encode()).hexdigest()


def access_restricted(error):
    return any(flag in str(error).casefold() for flag in
               ("http_401", "http_403", "http_429", "challenge", "captcha",
                "sign_in_required", "доступ запрещён"))


class PlatformError(RuntimeError):
    """The adapter was unable to confirm an operation."""


class Platform(Protocol):
    name: str
    async def scan(self) -> list[Project]: ...
    async def detail(self, project_id: str) -> Project: ...
    async def reconcile(self, project_id: str) -> bool | None: ...
    async def submit(self, proposal: Proposal, before_click: Callable[[], None]) -> Submission: ...


class PagedPlatform(Platform, Protocol):
    async def scan_page(self, cursor: str | None, *, order: str) -> ProjectPage: ...


class OrderPlatform(Platform, Protocol):
    async def receive_attachment(self, order_id: str, target: Path, revision: int) -> None: ...
    async def submit_delivery(self, order_id: str, artifact: Path | Material, revision: int,
                              before_send: Callable[[], None]) -> str: ...


async def drain_thread(function, *args):
    """Do not release a worker lease while synchronous I/O is still running."""
    operation = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await asyncio.gather(operation, return_exceptions=True)
        raise
