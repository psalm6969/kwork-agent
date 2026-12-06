from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from .config import Category


def project_url(url: str) -> tuple[str, str] | None:
    from re import fullmatch

    try:
        parts = urlsplit(url.strip())
        if parts.scheme != "https" or parts.netloc.lower() not in {"kwork.ru", "www.kwork.ru"}:
            return None
        match = fullmatch(r"/projects/([1-9][0-9]{0,14})(?:/view)?/?", parts.path)
        if match:
            key = match[1]
            return key, f"https://kwork.ru/projects/{key}/view"
    except ValueError:
        return None
    return None


class Order(BaseModel):
    url: str
    title: str = Field(min_length=1, max_length=300)
    description: str = Field("", max_length=8000)
    budget_rub: int | None = Field(None, ge=0, le=100_000_000)
    responses: int | None = Field(None, ge=0, le=1_000_000)
    published_at: AwareDatetime | None = None
    received_at: AwareDatetime
    demo: bool = False

    @field_validator("url")
    @classmethod
    def canonical_url(cls, value: str) -> str:
        normalized = project_url(value)
        if not normalized:
            raise ValueError("Нужна прямая HTTPS-ссылка на проект Kwork")
        return normalized[1]

    @property
    def project_id(self) -> str:
        return self.url.split("/")[-2]


class Analysis(BaseModel):
    category: Category
    ai_feasibility: int = Field(ge=0, le=100)
    complexity: int = Field(ge=1, le=10)
    hours: float = Field(gt=0, le=5000)
    direct_cost_rub: int = Field(ge=0, le=100_000_000)
    recommended_price_rub: int = Field(gt=0, le=100_000_000)
    days: int = Field(ge=1, le=365)
    manual_work: str = Field(min_length=1, max_length=350)
    risks: list[str] = Field(max_length=5)
    tools: list[str] = Field(min_length=1, max_length=6)
    plan: list[str] = Field(min_length=1, max_length=5)
    blocked: bool = False


class Draft(BaseModel):
    text: str = Field(min_length=25, max_length=750)


class Ranked(BaseModel):
    score: int
    competition: Literal["низкая", "средняя", "высокая", "неизвестна"]
    profit_rub: int
    quote_rub: int


class Record(BaseModel):
    order: Order
    analysis: Analysis
    rank: Ranked
    draft: str = ""
    price_override: int | None = None
    state: str = "new"
    updated_at: datetime | None = None

    @property
    def price(self) -> int:
        return self.price_override if self.price_override is not None else self.rank.quote_rub
