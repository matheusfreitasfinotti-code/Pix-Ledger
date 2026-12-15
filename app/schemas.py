"""Schemas Pydantic (entrada/saída). Valores monetários: int estrito em centavos."""
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer


def _utc_iso(d: datetime | None) -> str | None:
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat()


UTCDateTime = Annotated[datetime, PlainSerializer(_utc_iso, return_type=str | None)]
Cents = Annotated[int, Field(gt=0, strict=True, description="Valor em centavos (inteiro)")]


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------- Contas ----------
class AccountCreate(BaseModel):
    holder_name: str = Field(min_length=2, max_length=120)
    pix_key: str = Field(min_length=3, max_length=120)
    initial_deposit_cents: Annotated[int, Field(ge=0, strict=True)] = 0


class AccountOut(BaseModel):
    id: int
    holder_name: str
    pix_key: str
    cached_balance_cents: int
    ledger_balance_cents: int
    integrity_ok: bool
    updated_at: UTCDateTime


class LedgerEntryOut(ORM):
    id: int
    account_id: int
    end_to_end_id: str | None
    tx_type: str
    amount_cents: int
    direction: str
    status: str
    source: str
    idempotency_key: str
    description: str | None
    created_at: UTCDateTime


class AccountLedgerOut(BaseModel):
    account: AccountOut
    entries: list[LedgerEntryOut]


# ---------- Webhooks ----------
class WebhookIn(BaseModel):
    end_to_end_id: str = Field(min_length=1, max_length=64)
    pix_key: str = Field(min_length=1, max_length=120)
    amount_cents: Cents
    direction: Literal["CREDIT", "DEBIT"] = "CREDIT"
    fail_times: Annotated[int, Field(ge=0, le=50, strict=True)] = 0
    max_attempts: Annotated[int | None, Field(ge=1, le=50)] = None


class WebhookEventOut(ORM):
    id: int
    end_to_end_id: str
    payload_json: str
    status: str
    attempts: int
    max_attempts: int
    next_retry_at: UTCDateTime | None
    last_error: str | None
    resolution: str | None
    created_at: UTCDateTime
    updated_at: UTCDateTime


class WebhookAck(BaseModel):
    event_id: int
    status: str
    duplicate: bool
    message: str


# ---------- Pix OUT ----------
class TransferIn(BaseModel):
    from_account_id: int
    to_pix_key: str = Field(min_length=1, max_length=120)
    amount_cents: Cents
    description: str | None = Field(default=None, max_length=200)


class TransferOut(BaseModel):
    replayed: bool
    entry: LedgerEntryOut
    balance_after_cents: int


# ---------- Extrato externo ----------
class BankStatementSeedIn(BaseModel):
    pix_key: str = Field(min_length=1, max_length=120)
    amount_cents: Cents
    end_to_end_id: str | None = Field(default=None, max_length=64)
    direction: Literal["CREDIT", "DEBIT"] = "CREDIT"
    settled_seconds_ago: Annotated[int, Field(ge=0, le=86400 * 30)] = 0


class BankStatementOut(ORM):
    id: int
    end_to_end_id: str
    pix_key: str
    amount_cents: int
    direction: str
    settled_at: UTCDateTime
    raw_data: str | None


# ---------- Conciliação ----------
class ReconciliationRunOut(ORM):
    id: int
    started_at: UTCDateTime
    finished_at: UTCDateTime | None
    checked_count: int
    missing_found_count: int
    reconciled_amount_cents: int
    status: str
    details_json: str | None
