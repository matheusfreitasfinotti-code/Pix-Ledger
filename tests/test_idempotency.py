"""Idempotência de webhooks (end_to_end_id) e de Pix OUT (Idempotency-Key)."""
from datetime import timedelta

from conftest import balance_of
from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import LedgerEntry, WebhookEvent, utcnow
from app.services import generate_e2e_id, process_queue


def _webhook(e2e, pix_key, amount, **extra):
    return {"end_to_end_id": e2e, "pix_key": pix_key, "amount_cents": amount, "direction": "CREDIT", **extra}


def test_webhook_duplicado_credita_uma_unica_vez(client, accounts):
    ana = accounts["Ana Souza"]
    before = ana["cached_balance_cents"]
    e2e = generate_e2e_id()

    r1 = client.post("/api/webhooks/pix", json=_webhook(e2e, ana["pix_key"], 12_345))
    r2 = client.post("/api/webhooks/pix", json=_webhook(e2e, ana["pix_key"], 12_345))
    r3 = client.post("/api/webhooks/pix", json=_webhook(e2e, ana["pix_key"], 12_345))
    assert r1.status_code == 202 and r1.json()["duplicate"] is False
    assert r2.status_code == 200 and r2.json()["duplicate"] is True
    assert r3.json()["event_id"] == r1.json()["event_id"]

    client.post("/api/worker/process-queue")
    client.post("/api/worker/process-queue")

    # Duplicado chegando DEPOIS de processado também não credita de novo
    r4 = client.post("/api/webhooks/pix", json=_webhook(e2e, ana["pix_key"], 12_345))
    assert r4.json()["duplicate"] is True
    client.post("/api/worker/process-queue")

    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(WebhookEvent).where(WebhookEvent.end_to_end_id == e2e)) == 1
        assert db.scalar(select(func.count()).select_from(LedgerEntry).where(LedgerEntry.end_to_end_id == e2e)) == 1
        db.commit()

    after = balance_of(client, ana["id"])
    assert after["cached_balance_cents"] == before + 12_345
    assert after["integrity_ok"] is True


def test_reprocessar_evento_ja_creditado_nao_duplica(client, accounts):
    """Mesmo forçando o evento de volta à fila, a UNIQUE do ledger impede crédito duplo."""
    bruno = accounts["Bruno Lima"]
    before = bruno["cached_balance_cents"]
    e2e = generate_e2e_id()
    client.post("/api/webhooks/pix", json=_webhook(e2e, bruno["pix_key"], 5_000))
    client.post("/api/worker/process-queue")

    with SessionLocal() as db:
        ev = db.scalar(select(WebhookEvent).where(WebhookEvent.end_to_end_id == e2e))
        ev.status = "QUEUED"
        ev.next_retry_at = utcnow() - timedelta(seconds=1)
        db.commit()
        stats = process_queue(db)
    assert stats["processed"] == 1

    with SessionLocal() as db:
        ev = db.scalar(select(WebhookEvent).where(WebhookEvent.end_to_end_id == e2e))
        assert "idempotência" in ev.resolution
        db.commit()
    assert balance_of(client, bruno["id"])["cached_balance_cents"] == before + 5_000


def test_pix_out_com_mesma_idempotency_key_debita_uma_vez(client, accounts):
    ana = accounts["Ana Souza"]
    before = ana["cached_balance_cents"]
    body = {"from_account_id": ana["id"], "to_pix_key": "loja@exemplo.com", "amount_cents": 7_000}
    headers = {"Idempotency-Key": "pedido-42"}

    r1 = client.post("/api/pix/transfer", json=body, headers=headers)
    r2 = client.post("/api/pix/transfer", json=body, headers=headers)
    assert r1.status_code == 201 and r1.json()["replayed"] is False
    assert r2.status_code == 200 and r2.json()["replayed"] is True
    assert r2.headers["Idempotent-Replayed"] == "true"
    assert r1.json()["entry"]["id"] == r2.json()["entry"]["id"]
    assert balance_of(client, ana["id"])["cached_balance_cents"] == before - 7_000


def test_idempotency_key_reutilizada_com_outro_payload_retorna_409(client, accounts):
    ana = accounts["Ana Souza"]
    headers = {"Idempotency-Key": "pedido-43"}
    client.post("/api/pix/transfer", json={"from_account_id": ana["id"], "to_pix_key": "x@y.com", "amount_cents": 1_000}, headers=headers)
    r = client.post("/api/pix/transfer", json={"from_account_id": ana["id"], "to_pix_key": "x@y.com", "amount_cents": 2_000}, headers=headers)
    assert r.status_code == 409


def test_valor_float_e_rejeitado(client, accounts):
    ana = accounts["Ana Souza"]
    r = client.post("/api/webhooks/pix", json=_webhook(generate_e2e_id(), ana["pix_key"], 10.5))
    assert r.status_code == 422
