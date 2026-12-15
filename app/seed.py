"""Seed automático: roda na subida do servidor se o banco estiver vazio."""
import json
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Account, ExternalBankStatement, WebhookEvent, WebhookStatus, utcnow
from .services import (
    EntrySource,
    TxType,
    create_account,
    generate_e2e_id,
    post_credit,
    seed_bank_statement,
    transfer_pix,
)

DEMO_ACCOUNTS = [
    {"holder_name": "Ana Souza", "pix_key": "ana.souza@democash.com.br"},
    {"holder_name": "Bruno Lima", "pix_key": "+5527999990001"},
]


def _credit_with_statement(db: Session, acc: Account, amount: int, desc: str, minutes_ago: int, with_webhook: bool):
    now = utcnow()
    e2e = generate_e2e_id(now - timedelta(minutes=minutes_ago))
    db.add(
        ExternalBankStatement(
            end_to_end_id=e2e,
            pix_key=acc.pix_key,
            amount_cents=amount,
            direction="CREDIT",
            settled_at=now - timedelta(minutes=minutes_ago),
            raw_data=json.dumps({"origem": "seed"}),
        )
    )
    entry, _ = post_credit(
        db,
        acc,
        amount,
        tx_type=TxType.PIX_IN,
        source=EntrySource.WEBHOOK if with_webhook else EntrySource.API,
        idempotency_key=f"e2e:{e2e}",
        end_to_end_id=e2e,
        description=desc,
    )
    entry.created_at = now - timedelta(minutes=minutes_ago)
    if with_webhook:
        db.add(
            WebhookEvent(
                end_to_end_id=e2e,
                payload_json=json.dumps(
                    {"end_to_end_id": e2e, "pix_key": acc.pix_key, "amount_cents": amount, "direction": "CREDIT", "fail_times": 0}
                ),
                status=WebhookStatus.PROCESSED,
                attempts=1,
                max_attempts=5,
                resolution="Creditado no ledger (histórico do seed)",
                created_at=now - timedelta(minutes=minutes_ago),
                updated_at=now - timedelta(minutes=minutes_ago),
            )
        )
    db.commit()


def seed_if_empty(db: Session) -> bool:
    if db.scalar(select(func.count(Account.id))):
        db.commit()
        return False
    db.commit()

    ana = create_account(db, **DEMO_ACCOUNTS[0])
    bruno = create_account(db, **DEMO_ACCOUNTS[1])

    _credit_with_statement(db, ana, 250_000, "Pix recebido — salário", 180, with_webhook=True)
    _credit_with_statement(db, ana, 4_590, "Pix recebido — reembolso almoço", 95, with_webhook=True)
    _credit_with_statement(db, bruno, 120_000, "Pix recebido — freelance", 150, with_webhook=True)
    _credit_with_statement(db, bruno, 18_750, "Pix recebido — venda marketplace", 60, with_webhook=False)

    transfer_pix(
        db,
        from_account_id=ana.id,
        to_pix_key="aluguel@imobiliaria.com.br",
        amount_cents=120_000,
        idempotency_key="seed-aluguel-ana",
        description="Pix enviado — aluguel",
    )
    transfer_pix(
        db,
        from_account_id=bruno.id,
        to_pix_key="12345678000199",
        amount_cents=8_990,
        idempotency_key="seed-internet-bruno",
        description="Pix enviado — internet",
    )

    # Pix que CAIU NO BANCO mas cujo webhook se perdeu: a conciliação automática
    # vai encontrá-lo e creditar sozinha no primeiro ciclo (~15s após subir).
    seed_bank_statement(
        db,
        pix_key=bruno.pix_key,
        amount_cents=34_790,
        settled_seconds_ago=120,
        raw={"origem": "seed", "cenario": "webhook_perdido"},
    )
    return True
