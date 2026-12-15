"""Fixtures: banco SQLite temporário isolado por teste, workers automáticos desligados.

As variáveis de ambiente são definidas ANTES de importar o app.
"""
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="pixledger-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
os.environ["ENABLE_WORKERS"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Account  # noqa: E402
from sqlalchemy import select  # noqa: E402


@pytest.fixture
def client():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with TestClient(app) as c:  # o lifespan cria tabelas e roda o seed automático
        yield c


@pytest.fixture
def session_factory(client):
    """Abre sessões curtas (sempre fechar antes de chamar a API: o SQLite usa BEGIN IMMEDIATE)."""
    return SessionLocal


@pytest.fixture
def accounts(client):
    data = client.get("/api/accounts").json()
    return {a["holder_name"]: a for a in data}


def balance_of(client, account_id):
    acc = next(a for a in client.get("/api/accounts").json() if a["id"] == account_id)
    return acc


def get_account_by_key(pix_key):
    with SessionLocal() as db:
        acc = db.scalar(select(Account).where(Account.pix_key == pix_key))
        db.commit()
        return acc
