"use strict";

const POLL_MS = 2000;
const state = {
  accounts: [],
  selectedAccountId: null,
  seen: { ledger: new Set(), webhooks: new Set(), recon: new Set(), bank: new Set() },
  firstLoad: { ledger: true, webhooks: true, recon: true, bank: true },
  prevBalances: {},
  workers: [],
  lastTransfer: null,
};

// ---------------------------------------------------------------- utilidades
const $ = (s) => document.querySelector(s);
const brl = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });
const money = (c) => brl.format((c || 0) / 100);
const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
const fmtTime = (iso) => (iso ? new Date(iso).toLocaleTimeString("pt-BR") : "—");
const fmtDateTime = (iso) =>
  iso ? new Date(iso).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "—";
const shortE2E = (e) => (e ? `${e.slice(0, 9)}…${e.slice(-8)}` : "—");
const randInt = (min, max) => Math.floor(Math.random() * (max - min + 1)) + min;

function parseCents(text) {
  const clean = String(text).trim().replace(/\s|R\$/g, "").replace(/\./g, "").replace(",", ".");
  if (!/^\d+(\.\d{1,2})?$/.test(clean)) return null;
  const [int, dec = ""] = clean.split(".");
  return parseInt(int, 10) * 100 + parseInt((dec + "00").slice(0, 2), 10);
}

function genE2E() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  const ts = `${d.getUTCFullYear()}${p(d.getUTCMonth() + 1)}${p(d.getUTCDate())}${p(d.getUTCHours())}${p(d.getUTCMinutes())}`;
  const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
  let suf = "";
  for (let i = 0; i < 11; i++) suf += chars[Math.floor(Math.random() * chars.length)];
  return `E18236120${ts}${suf}`;
}

const uuid = () =>
  crypto.randomUUID ? crypto.randomUUID() : "k-" + Date.now().toString(36) + Math.random().toString(36).slice(2);

async function api(path, { method = "GET", body, headers = {} } = {}) {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json", ...headers },
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* sem corpo */ }
  if (!res.ok) {
    let msg = data?.detail ?? res.statusText;
    if (Array.isArray(msg)) msg = msg.map((d) => d.msg).join("; ");
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  return { data, status: res.status, headers: res.headers };
}

function logActivity(text, kind = "info") {
  const li = document.createElement("li");
  li.className = kind;
  li.innerHTML = `<time>${new Date().toLocaleTimeString("pt-BR")}</time>${text}`;
  const ul = $("#activity");
  ul.prepend(li);
  while (ul.children.length > 30) ul.lastChild.remove();
}

function badge(text, kind) { return `<span class="badge b-${kind}">${esc(text)}</span>`; }

const STATUS_KIND = {
  POSTED: "ok", PROCESSED: "ok", SUCCESS: "ok",
  QUEUED: "warn", RECEIVED: "info", PENDING: "warn", RUNNING: "info", ATTENTION: "warn",
  FAILED: "danger",
};
const statusBadge = (s) => badge(s, STATUS_KIND[s] || "muted");

// ---------------------------------------------------------------- render
function renderWorkers() {
  const now = Date.now();
  $("#workers").innerHTML = state.workers.map((w) => {
    const next = w.next_run_at ? new Date(w.next_run_at).getTime() : null;
    const remaining = next ? Math.max(0, Math.ceil((next - now) / 1000)) : null;
    const pct = next ? Math.min(100, 100 - ((next - now) / (w.interval_seconds * 1000)) * 100) : 0;
    const cls = !w.enabled ? "" : w.running ? "busy" : "on";
    const res = w.last_result || {};
    const summary = w.name === "queue"
      ? `último ciclo: ${res.picked ?? 0} lidos · ${res.processed ?? 0} ok · ${res.retried ?? 0} retry · ${res.failed ?? 0} falha`
      : `último run #${res.run_id ?? "—"}: ${res.checked ?? 0} checados · ${res.missing_found ?? 0} faltantes · ${money(res.reconciled_amount_cents)} recuperado`;
    return `<div class="worker ${cls}">
      <span class="dot"></span>
      <div>
        <div class="title">${esc(w.label)} ${w.enabled ? badge("AUTO · a cada " + w.interval_seconds + "s", "ok") : badge("desligado", "muted")}</div>
        <div class="meta">${w.runs} execuções · última ${fmtTime(w.last_run_at)}${w.last_trigger ? " (" + esc(w.last_trigger) + ")" : ""}</div>
        <div class="meta">${esc(summary)}</div>
        ${w.last_error ? `<div class="meta" style="color:var(--danger)">${esc(w.last_error)}</div>` : ""}
      </div>
      <div class="countdown">${w.running ? "…" : remaining !== null ? remaining + "s" : "—"}</div>
      <div class="progress"><i style="width:${pct}%"></i></div>
    </div>`;
  }).join("");
}

function renderAccounts() {
  const wrap = $("#accounts");
  wrap.innerHTML = state.accounts.map((a) => {
    const changed = state.prevBalances[a.id] !== undefined && state.prevBalances[a.id] !== a.cached_balance_cents;
    return `<div class="account ${a.id === state.selectedAccountId ? "selected" : ""}" data-id="${a.id}">
      <div class="name">${esc(a.holder_name)}</div>
      <div class="key">${esc(a.pix_key)}</div>
      <div class="balance-label">Saldo da conta</div>
      <div class="balance ${changed ? "bump" : ""}">${money(a.cached_balance_cents)}</div>
      <div class="audit">
        <div><div class="balance-label" style="margin:0">Saldo auditado pelo ledger</div><div class="v">${money(a.ledger_balance_cents)}</div></div>
        ${a.integrity_ok ? badge("✓ Íntegro", "ok") : badge("⚠ Divergente", "danger")}
      </div>
    </div>`;
  }).join("");
  state.accounts.forEach((a) => (state.prevBalances[a.id] = a.cached_balance_cents));
  wrap.querySelectorAll(".account").forEach((el) =>
    el.addEventListener("click", () => {
      state.selectedAccountId = Number(el.dataset.id);
      state.seen.ledger = new Set();
      state.firstLoad.ledger = true;
      renderAccounts();
      refreshLedger();
    })
  );

  for (const sel of [$("#targetAccount"), $("#tFrom")]) {
    const cur = sel.value;
    sel.innerHTML = state.accounts.map((a) => `<option value="${a.id}">${esc(a.holder_name)} — ${esc(a.pix_key)}</option>`).join("");
    if (cur && state.accounts.some((a) => String(a.id) === cur)) sel.value = cur;
  }
}

function fillTable(tableId, rows, key, rowHtml, emptyText, cols) {
  const tbody = $(`#${tableId} tbody`);
  if (!rows.length) {
    tbody.innerHTML = `<tr class="empty"><td colspan="${cols}">${emptyText}</td></tr>`;
    return;
  }
  const seen = state.seen[key];
  const first = state.firstLoad[key];
  tbody.innerHTML = rows.map((r) => {
    const sig = r.id + ":" + (r.status ?? "") + ":" + (r.attempts ?? "") + ":" + (r._inLedger ?? "");
    const isNew = !first && !seen.has(sig);
    seen.add(sig);
    return `<tr class="${isNew ? "flash" : ""}">${rowHtml(r)}</tr>`;
  }).join("");
  state.firstLoad[key] = false;
}

const TX_LABEL = { PIX_IN: "Pix recebido", PIX_OUT: "Pix enviado", RECONCILIATION_IN: "Conciliação" };
const SRC_KIND = { WEBHOOK: "info", RECONCILIATION: "warn", API: "muted" };

function renderLedger(entries) {
  fillTable("ledgerTable", entries, "ledger", (e) => `
    <td>${e.id}</td>
    <td>${fmtDateTime(e.created_at)}</td>
    <td>${esc(TX_LABEL[e.tx_type] || e.tx_type)}</td>
    <td>${badge(e.source, SRC_KIND[e.source] || "muted")}</td>
    <td>${esc(e.description)}</td>
    <td class="e2e" title="${esc(e.end_to_end_id)}">${esc(shortE2E(e.end_to_end_id))}</td>
    <td class="r ${e.direction === "CREDIT" ? "credit" : "debit"}">${e.direction === "CREDIT" ? "+" : "−"} ${money(e.amount_cents)}</td>
    <td>${statusBadge(e.status)}</td>`, "Sem lançamentos", 8);
}

function renderWebhooks(list) {
  const now = Date.now();
  fillTable("webhookTable", list, "webhooks", (w) => {
    let p = {};
    try { p = JSON.parse(w.payload_json); } catch { /* ignore */ }
    let next = "—";
    if (w.status === "QUEUED" && w.next_retry_at) {
      const s = Math.ceil((new Date(w.next_retry_at).getTime() - now) / 1000);
      next = s > 0 ? `em ${s}s` : "aguardando worker";
    }
    const detail = [
      w.last_error && w.status !== "PROCESSED" ? `<div class="err">${esc(w.last_error)}</div>` : "",
      w.last_error && w.status === "PROCESSED" ? `<div>Erro anterior: ${esc(w.last_error)}</div>` : "",
      w.resolution ? `<div>${esc(w.resolution)}</div>` : "",
      p.fail_times ? `<div>fail_times=${esc(p.fail_times)}</div>` : "",
    ].join("");
    return `
      <td>${w.id}</td>
      <td class="e2e" title="${esc(w.end_to_end_id)}">${esc(shortE2E(w.end_to_end_id))}</td>
      <td class="r">${money(p.amount_cents)}</td>
      <td>${statusBadge(w.status)}</td>
      <td>${w.attempts}/${w.max_attempts}</td>
      <td>${next}</td>
      <td class="detail">${detail || "—"}</td>`;
  }, "Nenhum webhook recebido", 7);
}

function renderRecon(runs) {
  fillTable("reconTable", runs, "recon", (r) => {
    let d = {};
    try { d = JSON.parse(r.details_json || "{}"); } catch { /* ignore */ }
    const items = (d.items || []).map((i) => `${i.action}: ${shortE2E(i.end_to_end_id)} ${money(i.amount_cents)}`).join("\n");
    const tip = (items || "Nada faltando") + (d.waiting_grace ? `\n${d.waiting_grace} em carência (${d.grace_seconds}s)` : "");
    return `
      <td>${r.id}</td>
      <td title="${esc(tip)}">${fmtTime(r.started_at)}</td>
      <td>${r.checked_count}</td>
      <td>${r.missing_found_count ? badge(r.missing_found_count, "warn") : 0}</td>
      <td class="r ${r.reconciled_amount_cents ? "credit" : ""}">${money(r.reconciled_amount_cents)}</td>
      <td title="${esc(tip)}">${statusBadge(r.status)}</td>`;
  }, "Nenhuma conciliação ainda — o worker roda a cada 15s", 6);
}

function renderBank(rows, ledgerE2E) {
  rows.forEach((r) => (r._inLedger = ledgerE2E.has(r.end_to_end_id)));
  fillTable("bankTable", rows, "bank", (s) => `
    <td>${s.id}</td>
    <td>${fmtDateTime(s.settled_at)}</td>
    <td class="mono">${esc(s.pix_key)}</td>
    <td class="e2e" title="${esc(s.end_to_end_id)}">${esc(shortE2E(s.end_to_end_id))}</td>
    <td>${s.direction === "CREDIT" ? badge("CRÉDITO", "ok") : badge("DÉBITO", "danger")}</td>
    <td class="r">${money(s.amount_cents)}</td>
    <td>${s._inLedger ? badge("✓ no ledger", "ok") : badge("⏳ ausente", "warn")}</td>`, "Extrato vazio", 7);
}

// ---------------------------------------------------------------- polling
async function refreshLedger() {
  if (!state.selectedAccountId) return;
  const { data } = await api(`/api/accounts/${state.selectedAccountId}/ledger`);
  $("#ledgerOwner").textContent = `· ${data.account.holder_name}`;
  renderLedger(data.entries);
}

async function refreshAll() {
  try {
    const [acc, wh, runs, bank, ws] = await Promise.all([
      api("/api/accounts"),
      api("/api/webhooks?limit=50"),
      api("/api/reconciliation/runs?limit=20"),
      api("/api/bank-statement?limit=50"),
      api("/api/workers/status"),
    ]);
    state.accounts = acc.data;
    state.workers = ws.data.workers;
    if (!state.selectedAccountId && state.accounts.length) state.selectedAccountId = state.accounts[0].id;
    renderAccounts();
    renderWorkers();
    renderWebhooks(wh.data);
    renderRecon(runs.data);

    const ledgers = await Promise.all(state.accounts.map((a) => api(`/api/accounts/${a.id}/ledger`)));
    const e2es = new Set();
    ledgers.forEach((l) => l.data.entries.forEach((e) => e.end_to_end_id && e2es.add(e.end_to_end_id)));
    renderBank(bank.data, e2es);
    const sel = ledgers.find((l) => l.data.account.id === state.selectedAccountId);
    if (sel) {
      $("#ledgerOwner").textContent = `· ${sel.data.account.holder_name}`;
      renderLedger(sel.data.entries);
    }
    $("#live").className = "live on";
    $("#liveText").textContent = "ao vivo · atualizado " + new Date().toLocaleTimeString("pt-BR");
  } catch (err) {
    $("#live").className = "live off";
    $("#liveText").textContent = "sem conexão com o servidor";
  }
}

// ---------------------------------------------------------------- simulações
function targetAccount() {
  const id = Number($("#targetAccount").value);
  return state.accounts.find((a) => a.id === id) || state.accounts[0];
}

async function bankSettles(acc, e2e, amount) {
  // O dinheiro chega ao banco/PSP (extrato externo) — como acontece na vida real.
  await api("/api/bank-statement/seed", { method: "POST", body: { end_to_end_id: e2e, pix_key: acc.pix_key, amount_cents: amount } });
}

const SIMS = {
  async normal(acc) {
    const e2e = genE2E(), amount = randInt(500, 50000);
    await bankSettles(acc, e2e, amount);
    const r = await api("/api/webhooks/pix", { method: "POST", body: { end_to_end_id: e2e, pix_key: acc.pix_key, amount_cents: amount, direction: "CREDIT", fail_times: 0 } });
    logActivity(`<b>Pix normal</b> ${money(amount)} → ${esc(acc.holder_name)}. Webhook #${r.data.event_id} enfileirado; o worker credita em até 5s.`, "ok");
  },
  async retry(acc) {
    const e2e = genE2E(), amount = randInt(500, 50000);
    await bankSettles(acc, e2e, amount);
    const r = await api("/api/webhooks/pix", { method: "POST", body: { end_to_end_id: e2e, pix_key: acc.pix_key, amount_cents: amount, direction: "CREDIT", fail_times: 2 } });
    logActivity(`<b>Pix com falha temporária</b> ${money(amount)}. Webhook #${r.data.event_id} vai falhar 2× e ser reprocessado com backoff (2s, 4s) até creditar.`, "warn");
  },
  async lost(acc) {
    const e2e = genE2E(), amount = randInt(500, 50000);
    await bankSettles(acc, e2e, amount);
    logActivity(`<b>Pix perdido</b> ${money(amount)} caiu no banco <u>sem webhook</u>. A conciliação automática detecta e credita após a carência (ou clique em "Conciliar agora").`, "danger");
  },
  async duplicate(acc) {
    const e2e = genE2E(), amount = randInt(500, 50000);
    await bankSettles(acc, e2e, amount);
    const body = { end_to_end_id: e2e, pix_key: acc.pix_key, amount_cents: amount, direction: "CREDIT", fail_times: 0 };
    const results = [];
    for (let i = 0; i < 3; i++) results.push(await api("/api/webhooks/pix", { method: "POST", body }));
    const desc = results.map((r, i) => `#${i + 1}: HTTP ${r.status}${r.data.duplicate ? " (duplicado)" : " (aceito)"}`).join(" · ");
    logActivity(`<b>Webhook duplicado</b> ${money(amount)} enviado 3× com o mesmo e2e → ${desc}. Crédito acontece uma única vez.`, "info");
  },
};

document.querySelectorAll("[data-sim]").forEach((btn) =>
  btn.addEventListener("click", async () => {
    const acc = targetAccount();
    if (!acc) return;
    btn.disabled = true;
    try { await SIMS[btn.dataset.sim](acc); await refreshAll(); }
    catch (e) { logActivity(`Erro na simulação: ${esc(e.message)}`, "danger"); }
    finally { btn.disabled = false; }
  })
);

$("#btnQueue").addEventListener("click", async () => {
  try {
    const { data } = await api("/api/worker/process-queue", { method: "POST" });
    logActivity(`Ciclo manual da fila: ${data.picked} lidos, ${data.processed} processados, ${data.retried} reagendados, ${data.failed} falharam.`, "info");
    refreshAll();
  } catch (e) { logActivity(esc(e.message), "danger"); }
});

$("#btnRecon").addEventListener("click", async () => {
  try {
    const { data } = await api("/api/reconciliation/run?grace_seconds=0", { method: "POST" });
    logActivity(`Conciliação manual #${data.run_id}: ${data.checked} checados, ${data.missing_found} faltantes, ${money(data.reconciled_amount_cents)} recuperado (${data.status}).`, data.missing_found ? "warn" : "ok");
    refreshAll();
  } catch (e) { logActivity(esc(e.message), "danger"); }
});

// ---------------------------------------------------------------- formulários
function newKey() { $("#tKey").value = uuid(); }
$("#tNewKey").addEventListener("click", newKey);

async function sendTransfer(replay) {
  const amount = parseCents($("#tAmount").value);
  if (!amount) return logActivity("Valor inválido. Use o formato 50,00", "danger");
  const body = { from_account_id: Number($("#tFrom").value), to_pix_key: $("#tTo").value.trim(), amount_cents: amount };
  if (!replay) newKey(); // cada envio novo ganha uma chave nova; "Reenviar" reutiliza a última
  const key = $("#tKey").value;
  try {
    const r = await api("/api/pix/transfer", { method: "POST", body, headers: { "Idempotency-Key": key } });
    if (r.data.replayed) {
      logActivity(`Reenvio com a mesma Idempotency-Key → HTTP ${r.status}, <b>nenhum novo débito</b> (lançamento #${r.data.entry.id} devolvido).`, "info");
    } else {
      logActivity(`Pix enviado: ${money(amount)} → ${esc(body.to_pix_key)}. Saldo após: ${money(r.data.balance_after_cents)}.`, "ok");
    }
  } catch (e) {
    logActivity(`Pix recusado (HTTP ${e.status}): ${esc(e.message)}`, "danger");
  }
  refreshAll();
}

$("#transferForm").addEventListener("submit", (ev) => { ev.preventDefault(); sendTransfer(false); });
$("#tReplay").addEventListener("click", () => sendTransfer(true));

$("#accountForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const dep = $("#aDeposit").value.trim() ? parseCents($("#aDeposit").value) : 0;
  if (dep === null) return logActivity("Depósito inválido", "danger");
  try {
    const { data } = await api("/api/accounts", { method: "POST", body: { holder_name: $("#aName").value.trim(), pix_key: $("#aKey").value.trim(), initial_deposit_cents: dep } });
    logActivity(`Conta criada: ${esc(data.holder_name)} (${esc(data.pix_key)}) com ${money(data.cached_balance_cents)}.`, "ok");
    ev.target.reset();
    refreshAll();
  } catch (e) { logActivity(`Erro ao criar conta: ${esc(e.message)}`, "danger"); }
});

// ---------------------------------------------------------------- start
newKey();
refreshAll();
setInterval(refreshAll, POLL_MS);
setInterval(renderWorkers, 1000); // contagem regressiva suave
logActivity("Painel iniciado. Os workers já estão rodando sozinhos — aguarde ~15s para ver a conciliação recuperar o Pix perdido do seed.", "info");
