"""Workers em background (asyncio) iniciados no lifespan do FastAPI.

O trabalho de banco é síncrono, então cada ciclo roda em thread (asyncio.to_thread)
para não travar o event loop que atende a API.
"""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from . import config
from .database import SessionLocal
from .models import utcnow
from .services import process_queue, run_reconciliation

log = logging.getLogger("pix.workers")


@dataclass
class WorkerState:
    name: str
    label: str
    interval_seconds: float
    enabled: bool = False
    running: bool = False
    runs: int = 0
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    last_result: dict = field(default_factory=dict)
    last_error: str | None = None
    last_trigger: str | None = None

    def as_dict(self) -> dict:
        iso = lambda d: d.isoformat() + "Z" if d else None  # noqa: E731
        return {
            "name": self.name,
            "label": self.label,
            "interval_seconds": self.interval_seconds,
            "enabled": self.enabled,
            "running": self.running,
            "runs": self.runs,
            "last_run_at": iso(self.last_run_at),
            "next_run_at": iso(self.next_run_at),
            "last_result": self.last_result,
            "last_error": self.last_error,
            "last_trigger": self.last_trigger,
        }


STATES = {
    "queue": WorkerState("queue", "Worker de Fila / Retry", config.QUEUE_WORKER_INTERVAL_SECONDS),
    "reconciliation": WorkerState("reconciliation", "Worker de Conciliação", config.RECONCILIATION_INTERVAL_SECONDS),
}


def queue_cycle() -> dict:
    with SessionLocal() as db:
        return process_queue(db)


def reconciliation_cycle(grace_seconds: int | None = None) -> dict:
    with SessionLocal() as db:
        run = run_reconciliation(db, grace_seconds=grace_seconds)
        return {
            "run_id": run.id,
            "status": run.status,
            "checked": run.checked_count,
            "missing_found": run.missing_found_count,
            "reconciled_amount_cents": run.reconciled_amount_cents,
        }


def record(state: WorkerState, result: dict | None, error: str | None, trigger: str) -> None:
    state.runs += 1
    state.last_run_at = utcnow()
    state.last_trigger = trigger
    if result is not None:
        state.last_result = result
    state.last_error = error


async def _loop(state: WorkerState, fn: Callable[[], dict]) -> None:
    state.enabled = True
    while True:
        state.next_run_at = utcnow() + timedelta(seconds=state.interval_seconds)
        await asyncio.sleep(state.interval_seconds)
        state.running = True
        try:
            result = await asyncio.to_thread(fn)
            record(state, result, None, "auto")
        except Exception as exc:  # o loop nunca morre
            log.exception("Erro no %s", state.name)
            record(state, None, repr(exc), "auto")
        finally:
            state.running = False


def start_workers() -> list[asyncio.Task]:
    return [
        asyncio.create_task(_loop(STATES["queue"], queue_cycle), name="queue-worker"),
        asyncio.create_task(_loop(STATES["reconciliation"], reconciliation_cycle), name="reconciliation-worker"),
    ]


async def stop_workers(tasks: list[asyncio.Task]) -> None:
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for s in STATES.values():
        s.enabled = False
        s.next_run_at = None
