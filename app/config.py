"""Configurações centrais do sistema (sobrescrevíveis por variáveis de ambiente)."""
import os

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./pix_ledger.db")

# Workers automáticos
ENABLE_WORKERS = os.getenv("ENABLE_WORKERS", "1") == "1"
QUEUE_WORKER_INTERVAL_SECONDS = float(os.getenv("QUEUE_WORKER_INTERVAL_SECONDS", "5"))
RECONCILIATION_INTERVAL_SECONDS = float(os.getenv("RECONCILIATION_INTERVAL_SECONDS", "15"))

# Janela de carência: a conciliação automática só considera Pix liquidados há mais de N
# segundos, dando tempo para o webhook (e seus retries) chegar antes de intervir.
RECONCILIATION_GRACE_SECONDS = int(os.getenv("RECONCILIATION_GRACE_SECONDS", "20"))

# Retry com backoff exponencial
DEFAULT_MAX_ATTEMPTS = int(os.getenv("WEBHOOK_MAX_ATTEMPTS", "5"))
BACKOFF_BASE_SECONDS = float(os.getenv("BACKOFF_BASE_SECONDS", "2"))
BACKOFF_MAX_SECONDS = float(os.getenv("BACKOFF_MAX_SECONDS", "60"))

# ISPB fictício usado para gerar end_to_end_ids
DEMO_ISPB = "18236120"
