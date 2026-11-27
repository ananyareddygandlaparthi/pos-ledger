"""Shape and validation of what tills send us."""
import hashlib
import json
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import settings

TillEventType = Literal[
    "sale", "return", "void", "giftcard_redeem", "loyalty_earn", "loyalty_burn"
]

REQUIRED_FIELDS = {
    "sale": ("amount_minor",),
    "return": ("amount_minor", "ref_sale_id"),
    "void": ("ref_sale_id",),
    "giftcard_redeem": ("amount_minor", "card_id"),
    "loyalty_earn": ("account_id", "points"),
    "loyalty_burn": ("account_id", "points"),
}
POSITIVE_FIELDS = ("amount_minor", "points")
RESERVED_ID_PREFIXES = ("close:", "issue:")  # ids the ledger generates itself


def _to_store_local(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts
    return ts.astimezone(ZoneInfo(settings.store_tz)).replace(tzinfo=None)


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=128)
    type: TillEventType
    store_id: int = Field(ge=0)
    terminal_id: str | None = None
    occurred_at: datetime
    # strict=True: money must be a JSON integer. 12.5 or "1250" are rejected.
    amount_minor: int | None = Field(default=None, ge=0, strict=True)
    ref_sale_id: str | None = None
    card_id: str | None = None
    account_id: str | None = None
    points: int | None = Field(default=None, ge=0, strict=True)
    offline: bool = True
    lines: list[dict] | None = None  # line items, stored for audit only

    @model_validator(mode="after")
    def _check(self):
        missing = [f for f in REQUIRED_FIELDS[self.type] if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.type} event requires {missing}")
        for field in POSITIVE_FIELDS:
            if field in REQUIRED_FIELDS[self.type] and getattr(self, field) == 0:
                raise ValueError(f"{field} must be > 0")
        if self.event_id.startswith(RESERVED_ID_PREFIXES):
            raise ValueError("event_id uses a reserved prefix")
        self.occurred_at = _to_store_local(self.occurred_at)
        return self


class BatchIn(BaseModel):
    events: list[EventIn] = Field(min_length=1, max_length=settings.max_batch_size)


class OnlineRedeemIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=128)
    store_id: int = Field(ge=0)
    terminal_id: str | None = None
    occurred_at: datetime
    amount_minor: int = Field(gt=0, strict=True)


class IssueCardIn(BaseModel):
    card_id: str = Field(min_length=1)
    amount_minor: int = Field(gt=0, strict=True)


class ClockIn(BaseModel):
    now: datetime | None  # None = go back to real time


class CloseIn(BaseModel):
    store_id: int
    through: date


# ---- conversion to an event-log row ---------------------------------------

def content_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def log_row(*, event_id, type, store_id=None, terminal_id=None, occurred_at=None,
            business_date=None, amount_minor=None, ref_sale_id=None, card_id=None,
            account_id=None, points=None, offline=True, payload=None) -> dict:
    payload = payload or {}
    return {
        "event_id": event_id,
        "type": type,
        "store_id": store_id,
        "terminal_id": terminal_id,
        "occurred_at": occurred_at.isoformat() if occurred_at else None,
        "business_date": business_date.isoformat() if business_date else None,
        "amount_minor": amount_minor,
        "ref_sale_id": ref_sale_id,
        "card_id": card_id,
        "account_id": account_id,
        "points": points,
        "offline": offline,
        "payload": payload,
        "content_hash": content_hash(payload),
    }


def till_event_row(ev: EventIn) -> dict:
    # Assumption: an event belongs to the calendar date of its store-local timestamp.
    return log_row(
        event_id=ev.event_id,
        type=ev.type,
        store_id=ev.store_id,
        terminal_id=ev.terminal_id,
        occurred_at=ev.occurred_at,
        business_date=ev.occurred_at.date(),
        amount_minor=ev.amount_minor,
        ref_sale_id=ev.ref_sale_id,
        card_id=ev.card_id,
        account_id=ev.account_id,
        points=ev.points,
        offline=ev.offline,
        payload=ev.model_dump(mode="json", exclude_none=True),
    )
