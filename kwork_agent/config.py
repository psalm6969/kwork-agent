from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Category = Literal["data", "contacts", "analytics", "text", "translation",
                   "documents", "images", "web", "automation", "audio", "other"]
CATEGORIES = {
    "data": "Данные", "contacts": "Парсинг и контакты", "analytics": "Таблицы, BI и SQL",
    "text": "Тексты", "translation": "Переводы", "documents": "Документы и презентации",
    "images": "Изображения", "web": "Сайты", "automation": "Программирование и автоматизация",
    "audio": "Аудио", "other": "Другое",
}


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8",
                                      extra="ignore", env_ignore_empty=True)
    source: Literal["demo", "imap", "manual"] = "demo"
    llm_mode: Literal["demo", "api"] = "demo"
    telegram_token: SecretStr = SecretStr("")
    telegram_owner_id: int = Field(0, ge=0)
    db_path: Path = Path("data/agent.sqlite3")
    profile_path: Path = Path("profile.yaml")
    timezone: str = "Europe/Moscow"
    imap_host: str = "imap.gmail.com"
    imap_username: str = ""
    imap_password: SecretStr = SecretStr("")
    imap_folder: str = "INBOX"
    imap_from: str = ""
    imap_auth_server: str = ""
    imap_lookback_days: int = Field(3, ge=1, le=30)
    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_models: str = "local-model"
    llm_calls_per_day: int = Field(30, ge=0, le=10000)
    llm_max_input_bytes: int = Field(18000, ge=6000, le=100000)
    llm_max_output_tokens: int = Field(1100, ge=256, le=10000)
    llm_token_limit_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    llm_max_cost_per_call_usd: float | None = Field(None, gt=0, le=100)
    llm_daily_budget_usd: float | None = Field(None, gt=0, le=10000)

    @property
    def models(self) -> list[str]:
        return list(dict.fromkeys(model.strip() for model in self.llm_models.split(",") if model.strip()))

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except KeyError:
            raise ValueError("Неизвестная временная зона IANA") from None
        return value

    @model_validator(mode="after")
    def validate_connections(self):
        if self.source == "imap" and not (
            self.imap_username and self.imap_password.get_secret_value() and self.imap_from
        ):
            raise ValueError("Для IMAP нужны IMAP_USERNAME, IMAP_PASSWORD и IMAP_FROM")
        if self.source == "imap" and (
            self.imap_from.count("@") != 1 or any(c.isspace() for c in self.imap_from)
            or any(c in self.imap_folder for c in "\r\n")
        ):
            raise ValueError("Проверьте IMAP_FROM и IMAP_FOLDER")
        if self.source == "demo" and self.llm_mode == "api":
            raise ValueError("Для тестовых заказов используйте LLM_MODE=demo")
        url = urlsplit(self.llm_base_url)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("LLM_BASE_URL должен быть HTTP(S) URL без ключей, query и fragment")
        if (self.llm_api_key.get_secret_value() and url.scheme == "http" and
                url.hostname not in {"localhost", "127.0.0.1", "::1"}):
            raise ValueError("Для удалённого endpoint с ключом используйте HTTPS")
        if not self.models or any(len(model) > 200 for model in self.models):
            raise ValueError("Укажите допустимые LLM_MODELS")
        if (self.llm_max_cost_per_call_usd is None) != (self.llm_daily_budget_usd is None):
            raise ValueError("Укажите оба денежных лимита LLM или оставьте оба пустыми")
        return self


class Preferences(BaseModel):
    min_budget: int = Field(1500, ge=0, le=100_000_000)
    max_complexity: int = Field(6, ge=1, le=10)
    categories: list[Category] = Field(default_factory=lambda: list(CATEGORIES))
    min_score: int = Field(65, ge=0, le=100)
    interval_minutes: int = Field(15, ge=1, le=1440)
    max_notifications: int = Field(8, ge=0, le=100)
    model: str = Field(min_length=1, max_length=200)
    monitoring: bool = True


class Profile(BaseModel):
    name: str = Field("", max_length=100)
    skills: list[str] = Field(default_factory=list)
    portfolio: list[str] = Field(default_factory=list)
    preferences: list[str] = Field(default_factory=list)
    hourly_target_rub: int = Field(1000, ge=1, le=100_000_000)
    estimated_deduction_pct: float = Field(0, ge=0, lt=100)


def read_profile(path: Path) -> Profile:
    with path.open(encoding="utf-8") as file:
        return Profile.model_validate(yaml.safe_load(file))
