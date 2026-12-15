# Pix Ledger: saldo e conciliação de Pix com autocorreção

Sistema web que mantém o saldo de um app de conta/cash consistente com o que de fato
caiu no banco, mesmo quando webhooks se perdem, atrasam, falham ou chegam duplicados.

## Como rodar (1 comando)

| Sistema | Comando |
|---|---|
| Windows | dê dois cliques em `run.bat` |
| Linux / macOS | `./run.sh` |

O script cria o `.venv`, instala as dependências, sobe o servidor e abre
**http://localhost:8000**. Requisito: **Python 3.11+**.

Na primeira subida o banco SQLite (`pix_ledger.db`) é criado e populado sozinho:
- 2 contas (Ana Souza e Bruno Lima) com chaves Pix e histórico no ledger;
- 1 Pix que **caiu no banco sem webhook**. Em ~15 s o worker de conciliação encontra esse Pix e
  credita sozinho. Dá para ver isso acontecendo no painel.

Para recomeçar do zero, apague `pix_ledger.db*` e suba de novo.

## O que acontece sozinho

| Worker | Intervalo | Função |
|---|---|---|
| Fila / Retry | 5 s | Processa webhooks `QUEUED`. Em falha transitória, reagenda com backoff exponencial (2 s, 4 s, 8 s… até 60 s). Depois de `max_attempts` (padrão 5), o webhook vira `FAILED`. |
| Conciliação | 15 s | Compara `external_bank_statement` × `ledger_entries` por `end_to_end_id`. Credita (`RECONCILIATION_IN`) todo Pix recebido que faltar, fecha webhooks pendentes e audita saldo em cache × soma do ledger. |

A conciliação automática espera uma **carência de 20 s** depois da liquidação antes de agir,
para dar tempo ao webhook e aos retries. O botão **"Conciliar agora"** roda sem carência.

## Testes em 1 clique (no painel)

1. **Pix Normal**: o Pix liquida no banco, o webhook chega e o worker credita em até 5 s.
2. **Falha Temporária**: o webhook falha 2 vezes (`fail_times=2`) e é reprocessado com backoff até ser creditado (3/5 tentativas).
3. **Pix Perdido**: o Pix só aparece no extrato do banco, e a conciliação credita depois da carência.
4. **Webhook Duplicado**: o mesmo `end_to_end_id` chega 3 vezes. As respostas são 202, 200 (duplicado) e 200 (duplicado), e o crédito acontece uma única vez.

O painel também permite enviar Pix (com teste de **saldo insuficiente** e de **reenvio com a mesma
Idempotency-Key**) e criar contas.

## Garantias de consistência

- **Centavos inteiros** (`BigInteger`) em todo lugar. A API recusa `float` (`strict int`).
- **Idempotência estrita**: `end_to_end_id` é UNIQUE no ledger, no extrato e na fila de webhooks, e `idempotency_key` é UNIQUE no ledger. Se o worker e a conciliação disputarem o mesmo Pix, o banco recusa a segunda inserção e o código trata isso como "já creditado".
- **Ledger imutável + ACID**: o lançamento e a atualização do saldo em cache acontecem na mesma transação (SAVEPOINT).
- **Saldo nunca negativo**: o débito é um `UPDATE … WHERE cached_balance_cents >= valor`, que é atômico mesmo sob concorrência (há teste com 10 threads).
- **SQLite seguro para concorrência**: modo WAL + `BEGIN IMMEDIATE` em toda transação, o que serializa os escritores.
- **Saldo auditável**: o selo "Íntegro" compara o saldo em cache com a soma dos lançamentos `POSTED`.

## API

| Método | Rota | Descrição |
|---|---|---|
| GET | `/` | Painel web |
| GET/POST | `/api/accounts` | Lista/cria contas (`ledger_balance_cents`, `integrity_ok`) |
| GET | `/api/accounts/{id}/ledger` | Extrato interno completo |
| POST | `/api/webhooks/pix` | Recebe webhook (`end_to_end_id`, `pix_key`, `amount_cents`, `direction`, `fail_times`) |
| GET | `/api/webhooks` | Status da fila |
| POST | `/api/worker/process-queue` | Roda 1 ciclo do worker de fila |
| POST | `/api/pix/transfer` | Pix OUT, header `Idempotency-Key` obrigatório |
| POST | `/api/bank-statement/seed` | Insere Pix liquidado no extrato do banco (sem webhook) |
| GET | `/api/bank-statement` | Extrato externo |
| POST | `/api/reconciliation/run?grace_seconds=0` | Concilia na hora |
| GET | `/api/reconciliation/runs` | Histórico de conciliações |
| GET | `/api/workers/status` | Estado dos workers |

A documentação interativa fica em **http://localhost:8000/docs**.

Exemplo:
```bash
curl -X POST localhost:8000/api/webhooks/pix -H 'Content-Type: application/json' \
  -d '{"end_to_end_id":"E1823612020261211120000000000001","pix_key":"ana.souza@democash.com.br","amount_cents":2500,"fail_times":1}'
```

## Testes automatizados

```bash
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pytest
```
São 19 testes cobrindo idempotência (webhook e Pix OUT), retry com backoff, esgotamento de
tentativas, bloqueio de saldo negativo (inclusive concorrente) e conciliação de Pix perdido (com
webhook tardio sem crédito duplo). Os testes usam um banco temporário e não alteram o banco da demo.

## Configuração (variáveis de ambiente opcionais)

`DATABASE_URL`, `ENABLE_WORKERS`, `QUEUE_WORKER_INTERVAL_SECONDS`, `RECONCILIATION_INTERVAL_SECONDS`,
`RECONCILIATION_GRACE_SECONDS`, `WEBHOOK_MAX_ATTEMPTS`, `BACKOFF_BASE_SECONDS`, `BACKOFF_MAX_SECONDS`.

## Estrutura

```
app/
  main.py        rotas FastAPI + lifespan (init, seed, workers)
  services.py    regras: ledger, fila/retry, Pix OUT, conciliação
  workers.py     loops assíncronos em background
  models.py      tabelas SQLAlchemy
  schemas.py     validação Pydantic
  seed.py        dados de demonstração
  database.py    engine SQLite (WAL + BEGIN IMMEDIATE)
  static/        index.html, style.css, app.js
tests/           suíte pytest
run.sh / run.bat
```

Observação: `webhook_events` tem uma coluna a mais além das especificadas, `resolution`, que
registra como cada evento foi resolvido e serve para auditoria na tela.
