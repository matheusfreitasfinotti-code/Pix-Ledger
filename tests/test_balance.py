"""Bloqueio de saldo negativo (inclusive sob concorrência) e integridade do ledger."""
import threading

from conftest import balance_of

from app.database import SessionLocal
from app.services import InsufficientFunds, create_account, ledger_balance, transfer_pix


def test_bloqueia_pix_acima_do_saldo(client, accounts):
    bruno = accounts["Bruno Lima"]
    before = bruno["cached_balance_cents"]
    r = client.post(
        "/api/pix/transfer",
        json={"from_account_id": bruno["id"], "to_pix_key": "x@y.com", "amount_cents": before + 1},
        headers={"Idempotency-Key": "estouro-1"},
    )
    assert r.status_code == 422
    assert "insuficiente" in r.json()["detail"].lower()
    after = balance_of(client, bruno["id"])
    assert after["cached_balance_cents"] == before and after["integrity_ok"]


def test_pode_zerar_saldo_exatamente(client, accounts):
    bruno = accounts["Bruno Lima"]
    bal = bruno["cached_balance_cents"]
    r = client.post(
        "/api/pix/transfer",
        json={"from_account_id": bruno["id"], "to_pix_key": "x@y.com", "amount_cents": bal},
        headers={"Idempotency-Key": "zerar"},
    )
    assert r.status_code == 201 and r.json()["balance_after_cents"] == 0


def test_transferencias_concorrentes_nunca_deixam_saldo_negativo(client):
    with SessionLocal() as db:
        acc = create_account(db, "Concorrência", "conc@teste.com", initial_deposit_cents=1_000)
        acc_id = acc.id

    results, lock = [], threading.Lock()

    def worker(i):
        with SessionLocal() as db:
            try:
                transfer_pix(db, from_account_id=acc_id, to_pix_key="dest@x.com", amount_cents=300, idempotency_key=f"c-{i}")
                outcome = "ok"
            except InsufficientFunds:
                outcome = "blocked"
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count("ok") == 3  # 3 x 300 = 900 <= 1000
    assert results.count("blocked") == 7
    acc = balance_of(client, acc_id)
    assert acc["cached_balance_cents"] == 100
    assert acc["ledger_balance_cents"] == 100 and acc["integrity_ok"]


def test_seed_inicial_e_integro(client):
    accs = client.get("/api/accounts").json()
    assert len(accs) == 2
    assert all(a["integrity_ok"] for a in accs)
    with SessionLocal() as db:
        for a in accs:
            assert ledger_balance(db, a["id"]) == a["cached_balance_cents"]
        db.commit()


def test_frontend_e_servido(client):
    r = client.get("/")
    assert r.status_code == 200 and "Pix Ledger" in r.text
