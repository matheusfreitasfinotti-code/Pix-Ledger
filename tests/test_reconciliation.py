"""Conciliação extrato externo x ledger: recupera Pix perdido de forma idempotente."""
import json

from conftest import balance_of
from sqlalchemy import select

from app.database import SessionLocal
from app.models import LedgerEntry, WebhookEvent, WebhookStatus
from app.services import generate_e2e_id

SEED_LOST_PIX = 34_790  # Pix perdido criado pelo seed para a conta do Bruno


def test_conciliacao_recupera_pix_perdido_do_seed(client, accounts):
    bruno = accounts["Bruno Lima"]
    before = bruno["cached_balance_cents"]

    run = client.post("/api/reconciliation/run").json()  # carência padrão: seed liquidou há 2 min
    assert run["missing_found"] == 1
    assert run["reconciled_amount_cents"] == SEED_LOST_PIX

    acc = balance_of(client, bruno["id"])
    assert acc["cached_balance_cents"] == before + SEED_LOST_PIX
    assert acc["integrity_ok"]

    ledger = client.get(f"/api/accounts/{bruno['id']}/ledger").json()["entries"]
    rec = [e for e in ledger if e["tx_type"] == "RECONCILIATION_IN"]
    assert len(rec) == 1 and rec[0]["source"] == "RECONCILIATION"


def test_pix_perdido_e_creditado_uma_vez_e_webhook_tardio_nao_duplica(client, accounts):
    ana = accounts["Ana Souza"]
    e2e = generate_e2e_id()
    r = client.post("/api/bank-statement/seed", json={"end_to_end_id": e2e, "pix_key": ana["pix_key"], "amount_cents": 15_000})
    assert r.status_code == 201
    before = balance_of(client, ana["id"])["cached_balance_cents"]

    # Dentro da carência: a conciliação automática espera o webhook
    wait = client.post("/api/reconciliation/run?grace_seconds=600").json()
    assert balance_of(client, ana["id"])["cached_balance_cents"] == before
    run = client.get("/api/reconciliation/runs").json()[0]
    assert run["id"] == wait["run_id"] and json.loads(run["details_json"])["waiting_grace"] >= 1

    # Sem carência: recupera
    first = client.post("/api/reconciliation/run?grace_seconds=0").json()
    assert first["reconciled_amount_cents"] == 15_000 + SEED_LOST_PIX
    assert balance_of(client, ana["id"])["cached_balance_cents"] == before + 15_000

    # Rodar de novo não credita nada
    second = client.post("/api/reconciliation/run?grace_seconds=0").json()
    assert second["missing_found"] == 0 and second["reconciled_amount_cents"] == 0
    assert second["status"] == "SUCCESS"

    # Webhook atrasado chega depois: processado sem crédito duplo
    client.post("/api/webhooks/pix", json={"end_to_end_id": e2e, "pix_key": ana["pix_key"], "amount_cents": 15_000})
    client.post("/api/worker/process-queue")
    acc = balance_of(client, ana["id"])
    assert acc["cached_balance_cents"] == before + 15_000 and acc["integrity_ok"]

    with SessionLocal() as db:
        entries = db.scalars(select(LedgerEntry).where(LedgerEntry.end_to_end_id == e2e)).all()
        ev = db.scalar(select(WebhookEvent).where(WebhookEvent.end_to_end_id == e2e))
        db.commit()
    assert len(entries) == 1 and entries[0].tx_type.value == "RECONCILIATION_IN"
    assert ev.status == WebhookStatus.PROCESSED


def test_conciliacao_fecha_webhook_pendente_em_retry(client, accounts):
    ana = accounts["Ana Souza"]
    e2e = generate_e2e_id()
    client.post("/api/bank-statement/seed", json={"end_to_end_id": e2e, "pix_key": ana["pix_key"], "amount_cents": 2_500})
    client.post("/api/webhooks/pix", json={"end_to_end_id": e2e, "pix_key": ana["pix_key"], "amount_cents": 2_500, "fail_times": 5})
    client.post("/api/worker/process-queue")  # falha 1x, fica em retry

    client.post("/api/reconciliation/run?grace_seconds=0")
    hooks = {w["end_to_end_id"]: w for w in client.get("/api/webhooks").json()}
    assert hooks[e2e]["status"] == "PROCESSED"
    assert "conciliação" in hooks[e2e]["resolution"]


def test_chave_desconhecida_no_extrato_gera_alerta(client):
    client.post("/api/bank-statement/seed", json={"pix_key": "fantasma@x.com", "amount_cents": 999})
    run = client.post("/api/reconciliation/run?grace_seconds=0").json()
    assert run["status"] == "ATTENTION"
    details = json.loads(client.get("/api/reconciliation/runs").json()[0]["details_json"])
    assert any(i["action"] == "UNMATCHED_PIX_KEY" for i in details["items"])


def test_end_to_end_id_duplicado_no_extrato_retorna_409(client, accounts):
    e2e = generate_e2e_id()
    body = {"end_to_end_id": e2e, "pix_key": accounts["Ana Souza"]["pix_key"], "amount_cents": 100}
    assert client.post("/api/bank-statement/seed", json=body).status_code == 201
    assert client.post("/api/bank-statement/seed", json=body).status_code == 409
