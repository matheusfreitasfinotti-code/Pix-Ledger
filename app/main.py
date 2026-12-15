"""API FastAPI + frontend estático + workers automáticos no lifespan."""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .database import SessionLocal, get_db, init_db
from .models import Account, ExternalBankStatement, LedgerEntry, ReconciliationRun, WebhookEvent
from .schemas import (
    AccountCreate,
    AccountLedgerOut,
    AccountOut,
    BankStatementOut,
    BankStatementSeedIn,
    ReconciliationRunOut,
    TransferIn,
    TransferOut,
    WebhookAck,
    WebhookEventOut,
    WebhookIn,
)
from .seed import seed_if_empty
from .services import (
    DomainError,
    account_view,
    create_account,
    get_account,
    receive_webhook,
    seed_bank_statement,
    transfer_pix,
)
from .workers import STATES, queue_cycle, reconciliation_cycle, record, start_workers, stop_workers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("pix.api")
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with SessionLocal() as db:
        if seed_if_empty(db):
            log.info("Banco vazio: contas e histórico de demonstração criados.")
    tasks = start_workers() if config.ENABLE_WORKERS else []
    if tasks:
        log.info(
            "Workers ativos: fila a cada %ss, conciliação a cada %ss",
            config.QUEUE_WORKER_INTERVAL_SECONDS,
            config.RECONCILIATION_INTERVAL_SECONDS,
        )
    log.info("Painel disponível em http://localhost:8000")
    yield
    await stop_workers(tasks)


app = FastAPI(title="Pix Ledger & Conciliação", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.exception_handler(DomainError)
async def domain_error_handler(_req: Request, exc: DomainError):
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


# ------------------------------------------------------------------ frontend
@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health():
    return {"status": "ok"}


# ------------------------------------------------------------------ contas
@app.get("/api/accounts", response_model=list[AccountOut])
def list_accounts(db: Session = Depends(get_db)):
    return [account_view(db, a) for a in db.scalars(select(Account).order_by(Account.id)).all()]


@app.post("/api/accounts", response_model=AccountOut, status_code=201)
def new_account(body: AccountCreate, db: Session = Depends(get_db)):
    acc = create_account(db, body.holder_name, body.pix_key, body.initial_deposit_cents)
    return account_view(db, acc)


@app.get("/api/accounts/{account_id}/ledger", response_model=AccountLedgerOut)
def account_ledger(account_id: int, db: Session = Depends(get_db)):
    acc = get_account(db, account_id)
    entries = db.scalars(
        select(LedgerEntry).where(LedgerEntry.account_id == account_id).order_by(LedgerEntry.id.desc())
    ).all()
    return {"account": account_view(db, acc), "entries": entries}


# ------------------------------------------------------------------ webhooks / fila
@app.post("/api/webhooks/pix", response_model=WebhookAck)
def webhook_pix(body: WebhookIn, response: Response, db: Session = Depends(get_db)):
    ev, duplicate = receive_webhook(db, body.model_dump())
    response.status_code = 200 if duplicate else 202
    msg = (
        "Webhook duplicado ignorado (idempotência por end_to_end_id)"
        if duplicate
        else "Webhook recebido e enfileirado para processamento"
    )
    return WebhookAck(event_id=ev.id, status=ev.status.value, duplicate=duplicate, message=msg)


@app.get("/api/webhooks", response_model=list[WebhookEventOut])
def list_webhooks(limit: int = Query(50, ge=1, le=500), db: Session = Depends(get_db)):
    return db.scalars(select(WebhookEvent).order_by(WebhookEvent.id.desc()).limit(limit)).all()


@app.post("/api/worker/process-queue")
def worker_process_queue():
    result = queue_cycle()
    record(STATES["queue"], result, None, "manual")
    return result


# ------------------------------------------------------------------ Pix OUT
@app.post("/api/pix/transfer", response_model=TransferOut)
def pix_transfer(
    body: TransferIn,
    response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    entry, replayed = transfer_pix(
        db,
        from_account_id=body.from_account_id,
        to_pix_key=body.to_pix_key,
        amount_cents=body.amount_cents,
        idempotency_key=idempotency_key,
        description=body.description,
    )
    response.status_code = 200 if replayed else 201
    response.headers["Idempotent-Replayed"] = "true" if replayed else "false"
    acc = get_account(db, body.from_account_id)
    return {"replayed": replayed, "entry": entry, "balance_after_cents": acc.cached_balance_cents}


# ------------------------------------------------------------------ extrato externo
@app.post("/api/bank-statement/seed", response_model=BankStatementOut, status_code=201)
def bank_statement_seed(body: BankStatementSeedIn, db: Session = Depends(get_db)):
    return seed_bank_statement(
        db,
        pix_key=body.pix_key,
        amount_cents=body.amount_cents,
        end_to_end_id=body.end_to_end_id,
        direction=body.direction,
        settled_seconds_ago=body.settled_seconds_ago,
    )


@app.get("/api/bank-statement", response_model=list[BankStatementOut])
def list_bank_statement(limit: int = Query(50, ge=1, le=500), db: Session = Depends(get_db)):
    return db.scalars(select(ExternalBankStatement).order_by(ExternalBankStatement.id.desc()).limit(limit)).all()


# ------------------------------------------------------------------ conciliação
@app.post("/api/reconciliation/run")
def reconciliation_run(grace_seconds: int | None = Query(None, ge=0, le=86400)):
    """Mesma lógica do loop automático. ``grace_seconds=0`` força conciliar tudo agora."""
    result = reconciliation_cycle(grace_seconds)
    record(STATES["reconciliation"], result, None, "manual")
    return result


@app.get("/api/reconciliation/runs", response_model=list[ReconciliationRunOut])
def list_runs(limit: int = Query(20, ge=1, le=200), db: Session = Depends(get_db)):
    return db.scalars(select(ReconciliationRun).order_by(ReconciliationRun.id.desc()).limit(limit)).all()


# ------------------------------------------------------------------ status dos workers
@app.get("/api/workers/status")
def workers_status():
    return {
        "workers": [s.as_dict() for s in STATES.values()],
        "config": {
            "reconciliation_grace_seconds": config.RECONCILIATION_GRACE_SECONDS,
            "backoff_base_seconds": config.BACKOFF_BASE_SECONDS,
            "default_max_attempts": config.DEFAULT_MAX_ATTEMPTS,
        },
    }
