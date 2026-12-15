"""Retry automático de falha temporária com backoff exponencial."""
from datetime import timedelta

from conftest import balance_of
from sqlalchemy import select

from app.database import SessionLocal
from app.models import WebhookEvent, WebhookStatus, utcnow
from app.services import backoff_seconds, generate_e2e_id, process_queue, run_reconciliation, seed_bank_statement


def _get_event(e2e):
    with SessionLocal() as db:
        ev = db.scalar(select(WebhookEvent).where(WebhookEvent.end_to_end_id == e2e))
        db.commit()
        return ev


def test_backoff_exponencial():
    assert [backoff_seconds(n) for n in (1, 2, 3, 4)] == [2, 4, 8, 16]
    assert backoff_seconds(30) == 60  # teto


def test_falha_temporaria_e_reprocessada_ate_creditar(client, accounts):
    ana = accounts["Ana Souza"]
    before = ana["cached_balance_cents"]
    e2e = generate_e2e_id()
    client.post(
        "/api/webhooks/pix",
        json={"end_to_end_id": e2e, "pix_key": ana["pix_key"], "amount_cents": 9_900, "fail_times": 2},
    )
    t0 = utcnow()

    # Tentativa 1: falha -> reagendado em +2s
    with SessionLocal() as db:
        assert process_queue(db, now=t0)["retried"] == 1
    ev = _get_event(e2e)
    assert ev.status == WebhookStatus.QUEUED and ev.attempts == 1
    assert "transitória" in ev.last_error
    assert ev.next_retry_at == t0 + timedelta(seconds=2)
    assert balance_of(client, ana["id"])["cached_balance_cents"] == before

    # Antes do backoff vencer, o worker não pega o evento
    with SessionLocal() as db:
        assert process_queue(db, now=t0 + timedelta(seconds=1))["picked"] == 0

    # Tentativa 2: falha -> reagendado em +4s
    t1 = t0 + timedelta(seconds=3)
    with SessionLocal() as db:
        assert process_queue(db, now=t1)["retried"] == 1
    ev = _get_event(e2e)
    assert ev.attempts == 2 and ev.next_retry_at == t1 + timedelta(seconds=4)

    # Tentativa 3: sucesso
    with SessionLocal() as db:
        assert process_queue(db, now=t1 + timedelta(seconds=5))["processed"] == 1
    ev = _get_event(e2e)
    assert ev.status == WebhookStatus.PROCESSED and ev.attempts == 3

    acc = balance_of(client, ana["id"])
    assert acc["cached_balance_cents"] == before + 9_900
    assert acc["integrity_ok"] is True


def test_esgota_tentativas_e_conciliacao_recupera(client, accounts):
    """Webhook que falha além de max_attempts vira FAILED; o Pix está no banco, então a conciliação credita."""
    bruno = accounts["Bruno Lima"]
    e2e = generate_e2e_id()
    with SessionLocal() as db:
        seed_bank_statement(db, pix_key=bruno["pix_key"], amount_cents=4_200, end_to_end_id=e2e)

    client.post(
        "/api/webhooks/pix",
        json={"end_to_end_id": e2e, "pix_key": bruno["pix_key"], "amount_cents": 4_200, "fail_times": 10, "max_attempts": 3},
    )
    now = utcnow()
    for i in range(3):
        with SessionLocal() as db:
            process_queue(db, now=now + timedelta(minutes=i + 1))
    ev = _get_event(e2e)
    assert ev.status == WebhookStatus.FAILED and ev.attempts == 3

    # Antes da conciliação: saldo do seed (o Pix perdido do seed ainda não foi recuperado)
    before = balance_of(client, bruno["id"])["cached_balance_cents"]
    with SessionLocal() as db:
        run = run_reconciliation(db, grace_seconds=0)
    assert run.status == "SUCCESS"
    # recupera o Pix deste teste + o Pix perdido do seed (R$ 347,90)
    assert balance_of(client, bruno["id"])["cached_balance_cents"] == before + 4_200 + 34_790
    ev = _get_event(e2e)
    assert ev.status == WebhookStatus.PROCESSED and "conciliação" in ev.resolution


def test_chave_pix_inexistente_falha_sem_retry(client):
    e2e = generate_e2e_id()
    client.post("/api/webhooks/pix", json={"end_to_end_id": e2e, "pix_key": "ninguem@x.com", "amount_cents": 100})
    result = client.post("/api/worker/process-queue").json()
    assert result["failed"] == 1
    ev = _get_event(e2e)
    assert ev.status == WebhookStatus.FAILED and ev.attempts == 1
