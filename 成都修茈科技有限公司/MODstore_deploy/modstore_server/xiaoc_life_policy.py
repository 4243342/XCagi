"""Product policy over the existing platform budget and employee runtimes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

IDENTITY_ID = "xcmax:management:xiaoc"
MINIMUM_LEVEL = {"enterprise": 4, "exploration": 5, "reflection": 6}


class LifePolicyError(ValueError):
    """A mode, authority, budget or concurrency boundary rejected the operation."""


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include its timezone")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        # A valid local calendar date can fall outside years 1..9999 in UTC.
        raise ValueError("timestamp outside representable UTC range") from exc


class LifePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    daily_token_limit: int = Field(default=0, ge=0, le=1_000_000)
    daily_token_unlimited: bool = False
    management_planning_unlimited: bool = False
    authorization_indefinite: bool = False
    daily_cycle_limit: int = Field(default=4, ge=1, le=96)
    exploration_percent: int = Field(default=20, ge=0, le=50)
    wake_interval_seconds: int = Field(default=900, ge=60, le=86400)
    authorization_expires_at: str | None = None
    portfolio_limits: dict[str, Any] | None = None
    employee_id: str = Field(default="", max_length=128)
    task_input: dict[str, Any] = Field(default_factory=dict)
    retort_template_id: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_.:-]*$")

    @model_validator(mode="after")
    def explicit_authorization_mode(self) -> "LifePolicy":
        if self.authorization_indefinite and self.authorization_expires_at is not None:
            raise ValueError("indefinite authorization cannot also have an expiry")
        if self.management_planning_unlimited and (
            not self.daily_token_unlimited
            or self.daily_token_limit != 0
            or self.authorization_indefinite
            or not self.authorization_expires_at
        ):
            raise ValueError("管理端规划不限额需要明确的到期时间和每日 token 不限额授权")
        return self

    @field_validator("task_input")
    @classmethod
    def valid_task_input(cls, value: dict[str, Any]) -> dict[str, Any]:
        from modstore_server.strategic_execution_contract import validate_input

        return validate_input(value)

    @field_validator("authorization_expires_at")
    @classmethod
    def valid_expiry(cls, value: str | None) -> str | None:
        return parse_time(value).isoformat() if value else None

    @field_validator("portfolio_limits")
    @classmethod
    def valid_portfolio(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        from modstore_server.strategic_portfolio import PortfolioLimits

        return PortfolioLimits.model_validate(value).model_dump()


class LifeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=1)
    review_planning_hold: str | None = Field(default=None, pattern=r"^([0-9a-f]{64})?$")
    level: int | None = Field(default=None, ge=1, le=6)
    paused: bool | None = None
    stopped: bool | None = None
    mission: str | None = Field(default=None, min_length=1, max_length=1000)
    policy: dict[str, Any] | None = None


def authorized_deadline(policy: dict[str, Any], deadline: datetime) -> datetime:
    """Keep each execution lease finite under an explicit indefinite grant."""
    if policy.get("authorization_indefinite") is True and not policy.get(
        "authorization_expires_at"
    ):
        return deadline
    return min(deadline, parse_time(policy["authorization_expires_at"]))
