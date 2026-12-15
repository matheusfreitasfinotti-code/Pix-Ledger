"""Regras de negócio: ledger, idempotência, fila com retry, Pix OUT e conciliação.

Princípios:
- Saldo só muda junto com um lançamento no ledger, na MESMA transação ACID.
- ``end_to_end_id`` e ``idempotency_key`` são UNIQUE: mesmo com corrida entre worker de
  fila e conciliação, um Pix nunca é creditado duas vezes (o banco recusa a 2ª inserção).
- Débito usa UPDATE condicional (``WHERE saldo >= valor``): bloqueio de saldo negativo atômico.
"""
from __future__ import annotations

import json
import random
import string
from datetime import datetime, timedelta

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import config
from .models import (
    Account,
    Direction,
    EntrySource,
    EntryStatus,
    ExternalBankStatement,
    LedgerEntry,
    ReconciliationRun,
    TxType,
    WebhookEvent,
    WebhookStatus,
    utcnow,
)


# --------------------------------------------------------------------------- erros
class DomainError(Exception):
    status_code = 400


class NotFound(DomainError):
    status_code = 404


class Conflict(DomainError):
    status_code = 409


class InsufficientFunds(DomainError):
    status_code = 422


class TransientProcessingError(Exception):
    """Falha que vale a pena tentar de novo (timeout, indisponibilidade, etc.)."""


class PermanentProcessingError(Exception):
    """Falha que não se resolve com retry (ex.: chave Pix inexistente)."""


# --------------------------------------------------------------------------- utilidades
def generate_e2e_id(now: datetime | None = None) -> str:
    """Formato do BACEN: E + ISPB(8) + AAAAMMDDHHMM + 11 alfanuméricos = 32 chars."""
    now = now or utcnow()
    suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=11))
    return f"E{config.DEMO_ISPB}{now:%Y%m%d%H%M}{suffix}"


def backoff_seconds(attempt: int) -> float:
    """Backoff exponencial: 2s, 4s, 8s, 16s... limitado a BACKOFF_MAX_SECONDS."""
    return min(config.BACKOFF_BASE_SECONDS * (2 ** max(attempt - 1, 0)), config.BACKOFF_MAX_SECONDS)


def ledger_balance(db: Session, account_id: int) -> int:
    signed = case(
        (LedgerEntry.direction == Direction.CREDIT, LedgerEntry.amount_cents),
        else_=-LedgerEntry.amount_cents,
    )
    total = db.scalar(
        select(func.coalesce(func.sum(signed), 0)).where(
            LedgerEntry.account_id == account_id, LedgerEntry.status == EntryStatus.POSTED
        )
    )
    return int(total or 0)


def account_view(db: Session, acc: Account) -> dict:
    lb = ledger_balance(db, acc.id)
    return {
        "id": acc.id,
        "holder_name": acc.holder_name,
        "pix_key": acc.pix_key,
        "cached_balance_cents": acc.cached_balance_cents,
        "ledger_balance_cents": lb,
        "integrity_ok": lb == acc.cached_balance_cents,
        "updated_at": acc.updated_at,
    }


def get_account(db: Session, account_id: int) -> Account:
    acc = db.get(Account, account_id)
    if acc is None:
        raise NotFound(f"Conta {account_id} não encontrada")
    return acc


def get_account_by_pix_key(db: Session, pix_key: str) -> Account | None:
    return db.scalar(select(Account).where(Account.pix_key == pix_key))


def _find_existing_entry(db: Session, e2e: str | None, idem_key: str) -> LedgerEntry | None:
    cond = LedgerEntry.idempotency_key == idem_key
    if e2e:
        cond = cond | (LedgerEntry.end_to_end_id == e2e)
    return db.scalar(select(LedgerEntry).where(cond))


# --------------------------------------------------------------------------- ledger
def post_credit(
    db: Session,
    account: Account,
    amount_cents: int,
    *,
    tx_type: TxType,
    source: EntrySource,
    idempotency_key: str,
    end_to_end_id: str | None = None,
    description: str | None = None,
) -> tuple[LedgerEntry, bool]:
    """Credita de forma idempotente. Retorna (lançamento, criado_agora).

    Não faz commit: quem chama decide a fronteira da transação.
    """
    if amount_cents <= 0:
        raise DomainError("Valor deve ser positivo")
    existing = _find_existing_entry(db, end_to_end_id, idempotency_key)
    if existing:
        return existing, False

    now = utcnow()
    entry = LedgerEntry(
        account_id=account.id,
        end_to_end_id=end_to_end_id,
        tx_type=tx_type,
        amount_cents=amount_cents,
        direction=Direction.CREDIT,
        status=EntryStatus.POSTED,
        source=source,
        idempotency_key=idempotency_key,
        description=description,
        created_at=now,
    )
    try:
        with db.begin_nested():  # SAVEPOINT: lançamento + saldo são atômicos
            db.add(entry)
            db.flush()
            db.execute(
                update(Account)
                .where(Account.id == account.id)
                .values(
                    cached_balance_cents=Account.cached_balance_cents + amount_cents,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
    except IntegrityError:
        # Corrida perdida: outro fluxo já gravou este e2e/chave. Idempotência garantida pelo banco.
        existing = _find_existing_entry(db, end_to_end_id, idempotency_key)
        if existing is None:
            raise
        return existing, False
    db.expire(account)
    return entry, True


def create_account(db: Session, holder_name: str, pix_key: str, initial_deposit_cents: int = 0) -> Account:
    if get_account_by_pix_key(db, pix_key):
        raise Conflict(f"Chave Pix '{pix_key}' já cadastrada")
    acc = Account(holder_name=holder_name, pix_key=pix_key, cached_balance_cents=0, updated_at=utcnow())
    db.add(acc)
    db.flush()
    if initial_deposit_cents > 0:
        e2e = generate_e2e_id()
        post_credit(
            db,
            acc,
            initial_deposit_cents,
            tx_type=TxType.PIX_IN,
            source=EntrySource.API,
            idempotency_key=f"e2e:{e2e}",
            end_to_end_id=e2e,
            description="Depósito inicial",
        )
        db.add(
            ExternalBankStatement(
                end_to_end_id=e2e,
                pix_key=pix_key,
                amount_cents=initial_deposit_cents,
                direction=Direction.CREDIT,
                settled_at=utcnow(),
                raw_data=json.dumps({"origem": "deposito_inicial"}),
            )
        )
    db.commit()
    db.refresh(acc)
    return acc


# --------------------------------------------------------------------------- webhooks
def receive_webhook(db: Session, payload: dict) -> tuple[WebhookEvent, bool]:
    """Grava o webhook de forma idempotente e enfileira. Retorna (evento, duplicado)."""
    e2e = payload["end_to_end_id"]
    existing = db.scalar(select(WebhookEvent).where(WebhookEvent.end_to_end_id == e2e))
    if existing:
        return existing, True

    now = utcnow()
    ev = WebhookEvent(
        end_to_end_id=e2e,
        payload_json=json.dumps(payload, ensure_ascii=False),
        status=WebhookStatus.RECEIVED,
        attempts=0,
        max_attempts=payload.get("max_attempts") or config.DEFAULT_MAX_ATTEMPTS,
        created_at=now,
        updated_at=now,
    )
    try:
        with db.begin_nested():
            db.add(ev)
            db.flush()
            # Recebido e persistido -> entra na fila para o worker (resposta rápida ao PSP).
            ev.status = WebhookStatus.QUEUED
            ev.next_retry_at = now
            db.flush()
    except IntegrityError:
        existing = db.scalar(select(WebhookEvent).where(WebhookEvent.end_to_end_id == e2e))
        return existing, True
    db.commit()
    return ev, False


def _apply_webhook(db: Session, ev: WebhookEvent, payload: dict) -> str:
    """Efeito do webhook no ledger. Retorna a descrição da resolução."""
    e2e = ev.end_to_end_id
    if payload.get("direction", "CREDIT") == "DEBIT":
        out = db.scalar(select(LedgerEntry).where(LedgerEntry.end_to_end_id == e2e))
        if out:
            return "Confirmação de Pix enviado (já debitado)"
        return "Débito sem lançamento correspondente — sinalizado para conciliação"

    account = get_account_by_pix_key(db, payload["pix_key"])
    if account is None:
        raise PermanentProcessingError(f"Chave Pix '{payload['pix_key']}' não pertence a nenhuma conta")

    _, created = post_credit(
        db,
        account,
        int(payload["amount_cents"]),
        tx_type=TxType.PIX_IN,
        source=EntrySource.WEBHOOK,
        idempotency_key=f"e2e:{e2e}",
        end_to_end_id=e2e,
        description=f"Pix recebido via webhook ({account.holder_name})",
    )
    return "Creditado no ledger" if created else "Já creditado antes (idempotência) — nada a fazer"


def _simulate_external_dependency(ev: WebhookEvent, payload: dict) -> None:
    """Gancho de simulação: falha transitória nas primeiras ``fail_times`` tentativas."""
    fail_times = int(payload.get("fail_times", 0) or 0)
    if ev.attempts <= fail_times:
        raise TransientProcessingError(
            f"Falha transitória simulada (timeout no core bancário) — tentativa {ev.attempts}/{fail_times}"
        )


def _schedule_retry_or_fail(ev: WebhookEvent, error: str, now: datetime) -> str:
    ev.last_error = error
    ev.updated_at = now
    if ev.attempts >= ev.max_attempts:
        ev.status = WebhookStatus.FAILED
        ev.next_retry_at = None
        ev.resolution = "Tentativas esgotadas — conciliação vai recuperar se o Pix estiver no extrato"
        return "failed"
    ev.status = WebhookStatus.QUEUED
    ev.next_retry_at = now + timedelta(seconds=backoff_seconds(ev.attempts))
    return "retried"


def process_queue(db: Session, now: datetime | None = None, limit: int = 100) -> dict:
    """Um ciclo do worker de fila (a mesma função roda no loop automático e no endpoint)."""
    now = now or utcnow()
    stats = {"picked": 0, "processed": 0, "retried": 0, "failed": 0}

    ids = db.scalars(
        select(WebhookEvent.id)
        .where(WebhookEvent.status == WebhookStatus.QUEUED, WebhookEvent.next_retry_at <= now)
        .order_by(WebhookEvent.next_retry_at, WebhookEvent.id)
        .limit(limit)
    ).all()
    db.commit()  # libera o lock entre eventos

    for ev_id in ids:
        ev = db.get(WebhookEvent, ev_id)
        # Revalida dentro da transação (outro worker/conciliação pode ter resolvido).
        if ev is None or ev.status != WebhookStatus.QUEUED:
            db.commit()
            continue
        stats["picked"] += 1
        payload = json.loads(ev.payload_json)
        ev.attempts += 1
        try:
            _simulate_external_dependency(ev, payload)
            resolution = _apply_webhook(db, ev, payload)
            ev.status = WebhookStatus.PROCESSED
            ev.next_retry_at = None
            ev.resolution = resolution
            ev.updated_at = now
            stats["processed"] += 1
        except TransientProcessingError as exc:
            stats[_schedule_retry_or_fail(ev, str(exc), now)] += 1
        except PermanentProcessingError as exc:
            ev.status = WebhookStatus.FAILED
            ev.next_retry_at = None
            ev.last_error = str(exc)
            ev.resolution = "Erro permanente — sem retry"
            ev.updated_at = now
            stats["failed"] += 1
        except Exception as exc:  # erro inesperado: desfaz efeitos e trata como transitório
            db.rollback()
            ev = db.get(WebhookEvent, ev_id)
            ev.attempts += 1
            stats[_schedule_retry_or_fail(ev, f"Erro inesperado: {exc!r}", now)] += 1
        db.commit()
    return stats


# --------------------------------------------------------------------------- Pix OUT
def transfer_pix(
    db: Session,
    *,
    from_account_id: int,
    to_pix_key: str,
    amount_cents: int,
    idempotency_key: str,
    description: str | None = None,
) -> tuple[LedgerEntry, bool]:
    """Envia Pix com Idempotency-Key. Retorna (lançamento, replay)."""
    if not idempotency_key or len(idempotency_key) > 100:
        raise DomainError("Header Idempotency-Key obrigatório (até 100 caracteres)")
    idem = f"out:{idempotency_key}"

    existing = db.scalar(select(LedgerEntry).where(LedgerEntry.idempotency_key == idem))
    if existing:
        if existing.account_id != from_account_id or existing.amount_cents != amount_cents:
            raise Conflict("Idempotency-Key já usada com outro payload")
        db.commit()
        return existing, True

    account = get_account(db, from_account_id)
    if account.pix_key == to_pix_key:
        raise DomainError("Não é possível enviar Pix para a própria chave")

    now = utcnow()
    # Débito atômico: só altera se houver saldo. Nunca fica negativo, mesmo com concorrência.
    res = db.execute(
        update(Account)
        .where(Account.id == from_account_id, Account.cached_balance_cents >= amount_cents)
        .values(cached_balance_cents=Account.cached_balance_cents - amount_cents, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if res.rowcount == 0:
        db.rollback()
        raise InsufficientFunds("Saldo insuficiente para este Pix")

    e2e = generate_e2e_id(now)
    entry = LedgerEntry(
        account_id=from_account_id,
        end_to_end_id=e2e,
        tx_type=TxType.PIX_OUT,
        amount_cents=amount_cents,
        direction=Direction.DEBIT,
        status=EntryStatus.POSTED,
        source=EntrySource.API,
        idempotency_key=idem,
        description=description or f"Pix enviado para {to_pix_key}",
        created_at=now,
    )
    db.add(entry)
    # O PSP liquida e o débito aparece no extrato externo (simulação).
    db.add(
        ExternalBankStatement(
            end_to_end_id=e2e,
            pix_key=account.pix_key,
            amount_cents=amount_cents,
            direction=Direction.DEBIT,
            settled_at=now,
            raw_data=json.dumps({"destino": to_pix_key}, ensure_ascii=False),
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(LedgerEntry).where(LedgerEntry.idempotency_key == idem))
        if existing is None:
            raise
        return existing, True
    db.expire(account)
    return entry, False


# --------------------------------------------------------------------------- extrato externo
def seed_bank_statement(
    db: Session,
    *,
    pix_key: str,
    amount_cents: int,
    end_to_end_id: str | None = None,
    direction: str = "CREDIT",
    settled_seconds_ago: int = 0,
    raw: dict | None = None,
) -> ExternalBankStatement:
    e2e = end_to_end_id or generate_e2e_id()
    if db.scalar(select(ExternalBankStatement).where(ExternalBankStatement.end_to_end_id == e2e)):
        raise Conflict(f"end_to_end_id {e2e} já existe no extrato do banco")
    st = ExternalBankStatement(
        end_to_end_id=e2e,
        pix_key=pix_key,
        amount_cents=amount_cents,
        direction=Direction(direction),
        settled_at=utcnow() - timedelta(seconds=settled_seconds_ago),
        raw_data=json.dumps(raw or {"origem": "simulador_banco"}, ensure_ascii=False),
    )
    db.add(st)
    db.commit()
    return st


# --------------------------------------------------------------------------- conciliação
def run_reconciliation(db: Session, grace_seconds: int | None = None, now: datetime | None = None) -> ReconciliationRun:
    """Compara extrato externo x ledger por end_to_end_id e credita automaticamente o que faltar."""
    now = now or utcnow()
    grace = config.RECONCILIATION_GRACE_SECONDS if grace_seconds is None else grace_seconds
    run = ReconciliationRun(started_at=now, status="RUNNING")
    db.add(run)
    db.commit()

    details: dict = {"grace_seconds": grace, "items": [], "integrity": [], "waiting_grace": 0}
    try:
        cutoff = now - timedelta(seconds=grace)
        statements = db.scalars(select(ExternalBankStatement).order_by(ExternalBankStatement.id)).all()
        ledger_e2e = set(
            db.scalars(select(LedgerEntry.end_to_end_id).where(LedgerEntry.end_to_end_id.is_not(None))).all()
        )
        checked = missing = 0
        amount = 0
        attention = False

        for st in statements:
            if st.settled_at > cutoff:
                details["waiting_grace"] += 1  # dá tempo ao webhook/retry antes de intervir
                continue
            checked += 1
            if st.end_to_end_id in ledger_e2e:
                continue
            missing += 1
            item = {"end_to_end_id": st.end_to_end_id, "pix_key": st.pix_key, "amount_cents": st.amount_cents}

            if st.direction == Direction.DEBIT:
                attention = True
                details["items"].append({**item, "action": "DEBIT_DIVERGENCE", "note": "Débito no banco sem lançamento interno"})
                continue

            account = get_account_by_pix_key(db, st.pix_key)
            if account is None:
                attention = True
                details["items"].append({**item, "action": "UNMATCHED_PIX_KEY", "note": "Chave sem conta no app"})
                continue

            _, created = post_credit(
                db,
                account,
                st.amount_cents,
                tx_type=TxType.RECONCILIATION_IN,
                source=EntrySource.RECONCILIATION,
                idempotency_key=f"e2e:{st.end_to_end_id}",
                end_to_end_id=st.end_to_end_id,
                description=f"Conciliação automática: Pix no banco sem webhook (run #{run.id})",
            )
            # Fecha o webhook órfão/atrasado, se houver, para não ficar em retry à toa.
            ev = db.scalar(select(WebhookEvent).where(WebhookEvent.end_to_end_id == st.end_to_end_id))
            if ev and ev.status != WebhookStatus.PROCESSED:
                ev.status = WebhookStatus.PROCESSED
                ev.next_retry_at = None
                ev.resolution = f"Resolvido pela conciliação (run #{run.id})"
                ev.updated_at = now
            if created:
                amount += st.amount_cents
                details["items"].append({**item, "action": "CREDITED", "account_id": account.id})
            db.commit()  # cada crédito é uma transação própria e auditável

        # Auditoria de integridade: saldo em cache x soma do ledger
        for acc in db.scalars(select(Account)).all():
            lb = ledger_balance(db, acc.id)
            ok = lb == acc.cached_balance_cents
            attention = attention or not ok
            details["integrity"].append(
                {"account_id": acc.id, "cached": acc.cached_balance_cents, "ledger": lb, "ok": ok}
            )

        run.checked_count = checked
        run.missing_found_count = missing
        run.reconciled_amount_cents = amount
        run.status = "ATTENTION" if attention else "SUCCESS"
    except Exception as exc:
        db.rollback()
        run = db.get(ReconciliationRun, run.id)
        run.status = "FAILED"
        details["error"] = repr(exc)
    run.finished_at = utcnow()
    run.details_json = json.dumps(details, ensure_ascii=False)
    db.commit()
    return run
