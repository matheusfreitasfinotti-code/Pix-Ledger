"""Modelos SQLAlchemy. Todos os valores monetários são centavos inteiros (BigInteger)."""
import enum
from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


def utcnow() -> datetime:
    """UTC 'naive' (o SQLite não guarda fuso); a API devolve sempre com sufixo UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TxType(str, enum.Enum):
    PIX_IN = "PIX_IN"
    PIX_OUT = "PIX_OUT"
    RECONCILIATION_IN = "RECONCILIATION_IN"


class Direction(str, enum.Enum):
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"


class EntryStatus(str, enum.Enum):
    PENDING = "PENDING"
    POSTED = "POSTED"
    FAILED = "FAILED"


class EntrySource(str, enum.Enum):
    WEBHOOK = "WEBHOOK"
    RECONCILIATION = "RECONCILIATION"
    API = "API"


class WebhookStatus(str, enum.Enum):
    RECEIVED = "RECEIVED"
    QUEUED = "QUEUED"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"


def _enum(e):
    # native_enum=False => VARCHAR + CHECK constraint (portável e validado pelo banco)
    return Enum(e, native_enum=False, validate_strings=True, length=20)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    holder_name: Mapped[str] = mapped_column(String(120), nullable=False)
    pix_key: Mapped[str] = mapped_column(String(120), unique=True, nullable=False, index=True)
    cached_balance_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class LedgerEntry(Base):
    """Livro-razão imutável: lançamentos nunca são editados nem apagados."""

    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), nullable=False, index=True)
    end_to_end_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    tx_type: Mapped[TxType] = mapped_column(_enum(TxType), nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    direction: Mapped[Direction] = mapped_column(_enum(Direction), nullable=False)
    status: Mapped[EntryStatus] = mapped_column(_enum(EntryStatus), nullable=False)
    source: Mapped[EntrySource] = mapped_column(_enum(EntrySource), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    end_to_end_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[WebhookStatus] = mapped_column(_enum(WebhookStatus), nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Campo extra (além do mínimo pedido): como o evento foi resolvido, para auditoria na UI.
    resolution: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    checked_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_found_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reconciled_amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="RUNNING")
    details_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class ExternalBankStatement(Base):
    """Extrato do banco/PSP (fonte da verdade externa)."""

    __tablename__ = "external_bank_statement"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    end_to_end_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    pix_key: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    direction: Mapped[Direction] = mapped_column(_enum(Direction), nullable=False)
    settled_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    raw_data: Mapped[str | None] = mapped_column(Text, nullable=True)
