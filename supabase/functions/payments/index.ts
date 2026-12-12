// Приемник онлайн-оплат StomaAI PRO для Payme и Click (Supabase Edge Function).
//
// Streamlit не умеет принимать запросы от платежных систем, поэтому эта
// маленькая программа живет в Supabase рядом с базой. Payme и Click сообщают
// ей об оплате, а она отмечает заказ оплаченным и ставит услугам плана
// галочку «Оплачено».
//
// Адреса (вместо <ref> код вашего проекта Supabase):
//   Payme:  https://<ref>.supabase.co/functions/v1/payments/payme
//   Click:  https://<ref>.supabase.co/functions/v1/payments/click  (Prepare и Complete)
//
// Секреты функции (Supabase → Edge Functions → Secrets):
//   PAYME_KEY          ключ кассы Payme (для теста: тестовый ключ из песочницы)
//   PAYME_IKPU         код ИКПУ (MXIK) услуги для чека, необязательно
//   PAYME_PACKAGE_CODE код упаковки для ИКПУ, необязательно
//   PAYME_VAT_PERCENT  НДС в процентах для чека, по умолчанию 0
//   CLICK_SERVICE_ID   номер сервиса Click
//   CLICK_SECRET_KEY   секретный ключ Click
// SUPABASE_DB_URL Supabase задает сам.
//
// При создании функции выключите «Verify JWT»: Payme и Click не умеют
// присылать ключ Supabase, они проверяются своими паролями.
//
// Таблицы payments и payme_transactions создает само приложение при запуске.

import postgres from "npm:postgres@3.4.5";
import { createHash, timingSafeEqual } from "node:crypto";
import { Buffer } from "node:buffer";

type Sql = ReturnType<typeof postgres>;
type Tx = Sql | postgres.TransactionSql;

let _sql: Sql | null = null;
function db(): Sql {
  if (!_sql) {
    const url = Deno.env.get("SUPABASE_DB_URL");
    if (!url) throw new Error("SUPABASE_DB_URL is not set");
    _sql = postgres(url, { prepare: false, max: 3, idle_timeout: 20 });
  }
  return _sql;
}

const env = (name: string) => (Deno.env.get(name) ?? "").trim();

// ---------- общее: заказ и отметка оплаты ----------

const PAYME_TIMEOUT_MS = 12 * 60 * 60 * 1000; // Payme: 12 часов на оплату
const PROVIDER_NAME: Record<string, string> = { payme: "Payme", click: "Click" };

interface Order {
  id: number;
  plan_id: number;
  patient_id: number;
  item_ids: string;
  amount: number; // сум
  status: string; // new / pending / paid / cancelled
  provider: string | null;
  ext_id: string | null;
}

function parseIds(text: string | null): number[] {
  return (text ?? "").match(/\d+/g)?.map(Number) ?? [];
}

// Время по Ташкенту (UTC+5) в формате приложения
function tashkentNow(seconds = false): string {
  const d = new Date(Date.now() + 5 * 3600 * 1000).toISOString();
  return d.slice(0, 10) + " " + d.slice(11, seconds ? 19 : 16);
}

function money(n: number): string {
  return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, " ") + " сум";
}

async function getOrder(sql: Tx, id: unknown, lock = false): Promise<Order | null> {
  const n = Number(id);
  if (!Number.isSafeInteger(n) || n <= 0) return null;
  const rows = lock
    ? await sql`SELECT id, plan_id, patient_id, item_ids, amount, status, provider, ext_id
                FROM payments WHERE id = ${n} FOR UPDATE`
    : await sql`SELECT id, plan_id, patient_id, item_ids, amount, status, provider, ext_id
                FROM payments WHERE id = ${n}`;
  if (!rows.length) return null;
  const r = rows[0];
  return { ...r, id: Number(r.id), plan_id: Number(r.plan_id),
           patient_id: Number(r.patient_id), amount: Number(r.amount) } as Order;
}

// Можно ли еще оплатить заказ: план показан пациенту, все услуги на месте
// и врач их еще не отметил оплаченными.
async function orderPayable(sql: Tx, o: Order): Promise<boolean> {
  const ids = parseIds(o.item_ids);
  if (!ids.length) return false;
  const plans = await sql`SELECT status FROM treatment_plans WHERE id = ${o.plan_id}`;
  if (!plans.length || !["active", "done"].includes(plans[0].status)) return false;
  const rows = await sql`SELECT count(*)::int AS n FROM plan_items
                         WHERE plan_id = ${o.plan_id} AND id = ANY(${ids}::bigint[])
                           AND paid = 0`;
  return rows[0].n === ids.length;
}

async function audit(sql: Tx, o: Order, details: string, action = "plan_paid_online") {
  const card = await sql`SELECT name FROM patient_cards WHERE id = ${o.patient_id}`;
  await sql`INSERT INTO audit_log (created, doctor_id, doctor_name, action, patient_id,
                                   patient_name, details)
            VALUES (${tashkentNow(true)}, NULL, NULL, ${action}, ${o.patient_id},
                    ${card[0]?.name ?? null}, ${details.slice(0, 500)})`;
}

// Деньги получены: заказ оплачен, услуги отмечены «Оплачено»
async function markPaid(sql: Tx, o: Order, provider: string, extId: string) {
  const now = tashkentNow();
  const ids = parseIds(o.item_ids);
  await sql`UPDATE payments SET status = 'paid', provider = ${provider}, ext_id = ${extId},
                                paid_at = ${now}
            WHERE id = ${o.id}`;
  await sql`UPDATE plan_items SET paid = 1, paid_at = ${now}
            WHERE plan_id = ${o.plan_id} AND id = ANY(${ids}::bigint[]) AND paid = 0`;
  await sql`UPDATE treatment_plans SET changed = ${now} WHERE id = ${o.plan_id}`;
  await audit(sql, o, `план №${o.plan_id}: онлайн-оплата ${PROVIDER_NAME[provider]}, ` +
                      `заказ №${o.id}, услуг ${ids.length} на ${money(o.amount)}`);
}

// Возврат после оплаты (делает клиника в кабинете Payme): снимаем отметки
async function markRefunded(sql: Tx, o: Order, provider: string) {
  const ids = parseIds(o.item_ids);
  await sql`UPDATE payments SET status = 'cancelled' WHERE id = ${o.id}`;
  await sql`UPDATE plan_items SET paid = 0, paid_at = NULL
            WHERE plan_id = ${o.plan_id} AND id = ANY(${ids}::bigint[])`;
  await sql`UPDATE treatment_plans SET changed = ${tashkentNow()} WHERE id = ${o.plan_id}`;
  await audit(sql, o, `план №${o.plan_id}: возврат онлайн-оплаты ` +
                      `${PROVIDER_NAME[provider]}, заказ №${o.id} на ${money(o.amount)}`,
              "plan_refund_online");
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json; charset=UTF-8" },
  });
}

function safeEqual(a: string, b: string): boolean {
  const x = Buffer.from(a), y = Buffer.from(b);
  return x.length === y.length && timingSafeEqual(x, y);
}

// ---------- Payme (Merchant API, JSON-RPC) ----------

class PaymeError extends Error {
  constructor(public code: number, public ru: string, public uz: string,
              public en: string, public data?: string) {
    super(en);
  }
}

const E = {
  auth: () => new PaymeError(-32504, "Недостаточно привилегий", "Ruxsat yo'q",
                             "Insufficient privileges"),
  parse: () => new PaymeError(-32700, "Ошибка разбора JSON", "JSON xato", "Parse error"),
  method: (m: string) => new PaymeError(-32601, "Метод не найден", "Metod topilmadi",
                                        "Method not found", m),
  amount: () => new PaymeError(-31001, "Неверная сумма", "Noto'g'ri summa",
                               "Incorrect amount"),
  order: () => new PaymeError(-31050, "Заказ не найден", "Buyurtma topilmadi",
                              "Order not found", "order_id"),
  unavailable: () => new PaymeError(-31051, "Заказ уже оплачен или изменен",
                                    "Buyurtma to'langan yoki o'zgargan",
                                    "Order already paid or changed", "order_id"),
  busy: () => new PaymeError(-31099, "Заказ уже ожидает оплаты",
                             "Buyurtma to'lovi kutilmoqda", "Order is awaiting payment",
                             "order_id"),
  notFound: () => new PaymeError(-31003, "Транзакция не найдена", "Tranzaksiya topilmadi",
                                 "Transaction not found"),
  cantPerform: () => new PaymeError(-31008, "Невозможно выполнить операцию",
                                    "Amalni bajarib bo'lmaydi", "Unable to perform operation"),
};

interface Txn {
  id: number;
  payme_id: string;
  payment_id: number;
  amount: number; // тийины
  payme_time: number;
  create_time: number;
  perform_time: number;
  cancel_time: number;
  state: number;
  reason: number | null;
}

async function getTxn(sql: Tx, paymeId: unknown, lock = false): Promise<Txn | null> {
  if (typeof paymeId !== "string" || !paymeId) return null;
  const rows = lock
    ? await sql`SELECT * FROM payme_transactions WHERE payme_id = ${paymeId} FOR UPDATE`
    : await sql`SELECT * FROM payme_transactions WHERE payme_id = ${paymeId}`;
  if (!rows.length) return null;
  const r = rows[0];
  return {
    id: Number(r.id), payme_id: r.payme_id, payment_id: Number(r.payment_id),
    amount: Number(r.amount), payme_time: Number(r.payme_time),
    create_time: Number(r.create_time), perform_time: Number(r.perform_time),
    cancel_time: Number(r.cancel_time), state: Number(r.state),
    reason: r.reason === null ? null : Number(r.reason),
  };
}

function orderIdFrom(params: any): unknown {
  return params?.account?.order_id;
}

// Общие проверки CheckPerformTransaction и CreateTransaction
async function paymeCheckOrder(sql: Tx, params: any, lock: boolean): Promise<Order> {
  const o = await getOrder(sql, orderIdFrom(params), lock);
  if (!o) throw E.order();
  if (o.status === "paid" || o.status === "cancelled") throw E.unavailable();
  if (Number(params?.amount) !== o.amount * 100) throw E.amount();
  if (!(await orderPayable(sql, o))) throw E.unavailable();
  return o;
}

async function paymeDetail(sql: Tx, o: Order) {
  // Данные для фискального чека: передаем, только если указан ИКПУ
  const ikpu = env("PAYME_IKPU");
  if (!ikpu) return undefined;
  const plans = await sql`SELECT title FROM treatment_plans WHERE id = ${o.plan_id}`;
  const item: Record<string, unknown> = {
    title: `Стоматологические услуги: ${plans[0]?.title ?? "план лечения"}`.slice(0, 128),
    price: o.amount * 100,
    count: 1,
    code: ikpu,
    vat_percent: Number(env("PAYME_VAT_PERCENT") || "0"),
  };
  if (env("PAYME_PACKAGE_CODE")) item.package_code = env("PAYME_PACKAGE_CODE");
  return { receipt_type: 0, items: [item] };
}

function txnResult(t: Txn) {
  return {
    create_time: t.create_time, perform_time: t.perform_time, cancel_time: t.cancel_time,
    transaction: String(t.id), state: t.state, reason: t.reason,
  };
}

async function cancelTimedOut(sql: Tx, t: Txn) {
  await sql`UPDATE payme_transactions SET state = -1, reason = 4, cancel_time = ${Date.now()}
            WHERE id = ${t.id}`;
  await sql`UPDATE payments SET status = 'new' WHERE id = ${t.payment_id} AND status = 'pending'`;
}

const payme: Record<string, (sql: Sql, p: any) => Promise<unknown>> = {
  async CheckPerformTransaction(sql, p) {
    const o = await paymeCheckOrder(sql, p, false);
    const active = await sql`SELECT 1 FROM payme_transactions
                             WHERE payment_id = ${o.id} AND state = 1`;
    if (active.length) throw E.busy();
    const detail = await paymeDetail(sql, o);
    return detail ? { allow: true, detail } : { allow: true };
  },

  async CreateTransaction(sql, p) {
    return await sql.begin(async (tx) => {
      const existing = await getTxn(tx, p?.id, true);
      if (existing) {
        if (existing.state !== 1) throw E.cantPerform();
        if (Date.now() - existing.create_time > PAYME_TIMEOUT_MS) {
          await cancelTimedOut(tx, existing);
          return E.cantPerform(); // вернуть, а не бросить: отмена должна сохраниться
        }
        return { create_time: existing.create_time, transaction: String(existing.id),
                 state: 1 };
      }
      if (typeof p?.id !== "string" || !p.id) throw E.cantPerform();
      const o = await paymeCheckOrder(tx, p, true);
      const active = await tx`SELECT payme_id FROM payme_transactions
                              WHERE payment_id = ${o.id} AND state = 1`;
      if (active.length) throw E.busy();
      const now = Date.now();
      const rows = await tx`INSERT INTO payme_transactions
          (payme_id, payment_id, amount, payme_time, create_time, perform_time, cancel_time,
           state, reason)
        VALUES (${p.id}, ${o.id}, ${o.amount * 100}, ${Number(p.time) || now}, ${now}, 0, 0,
                1, NULL)
        RETURNING id`;
      await tx`UPDATE payments SET status = 'pending', provider = 'payme', ext_id = ${p.id}
               WHERE id = ${o.id}`;
      return { create_time: now, transaction: String(rows[0].id), state: 1 };
    });
  },

  async PerformTransaction(sql, p) {
    return await sql.begin(async (tx) => {
      const t = await getTxn(tx, p?.id, true);
      if (!t) throw E.notFound();
      if (t.state === 2) {
        return { transaction: String(t.id), perform_time: t.perform_time, state: 2 };
      }
      if (t.state !== 1) throw E.cantPerform();
      if (Date.now() - t.create_time > PAYME_TIMEOUT_MS) {
        await cancelTimedOut(tx, t);
        return E.cantPerform(); // вернуть, а не бросить: отмена должна сохраниться
      }
      const o = await getOrder(tx, t.payment_id, true);
      if (!o) throw E.cantPerform();
      const now = Date.now();
      await tx`UPDATE payme_transactions SET state = 2, perform_time = ${now}
               WHERE id = ${t.id}`;
      await markPaid(tx, o, "payme", t.payme_id);
      return { transaction: String(t.id), perform_time: now, state: 2 };
    });
  },

  async CancelTransaction(sql, p) {
    return await sql.begin(async (tx) => {
      const t = await getTxn(tx, p?.id, true);
      if (!t) throw E.notFound();
      const reason = Number.isInteger(p?.reason) ? p.reason : null;
      if (t.state === 1 || t.state === 2) {
        const now = Date.now();
        const newState = t.state === 1 ? -1 : -2;
        await tx`UPDATE payme_transactions SET state = ${newState}, cancel_time = ${now},
                                               reason = ${reason}
                 WHERE id = ${t.id}`;
        const o = await getOrder(tx, t.payment_id, true);
        if (o && t.state === 1) {
          // Оплата не прошла: заказ снова можно оплатить
          await tx`UPDATE payments SET status = 'new' WHERE id = ${o.id} AND status = 'pending'`;
        } else if (o && t.state === 2) {
          await markRefunded(tx, o, "payme");
        }
        return { transaction: String(t.id), cancel_time: now, state: newState };
      }
      return { transaction: String(t.id), cancel_time: t.cancel_time, state: t.state };
    });
  },

  async CheckTransaction(sql, p) {
    const t = await getTxn(sql, p?.id);
    if (!t) throw E.notFound();
    return txnResult(t);
  },

  async GetStatement(sql, p) {
    const from = Number(p?.from) || 0, to = Number(p?.to) || 0;
    const rows = await sql`SELECT t.*, p.id AS order_id FROM payme_transactions t
                           JOIN payments p ON p.id = t.payment_id
                           WHERE t.payme_time BETWEEN ${from} AND ${to}
                           ORDER BY t.payme_time`;
    return {
      transactions: rows.map((r: any) => ({
        id: r.payme_id, time: Number(r.payme_time), amount: Number(r.amount),
        account: { order_id: String(r.order_id) },
        create_time: Number(r.create_time), perform_time: Number(r.perform_time),
        cancel_time: Number(r.cancel_time), transaction: String(r.id),
        state: Number(r.state), reason: r.reason === null ? null : Number(r.reason),
      })),
    };
  },
};

async function handlePayme(req: Request): Promise<Response> {
  let id: unknown = null;
  const fail = (e: PaymeError) =>
    json({ jsonrpc: "2.0", id, error: { code: e.code,
          message: { ru: e.ru, uz: e.uz, en: e.en }, data: e.data } });

  let body: any;
  try {
    body = await req.json();
    id = body?.id ?? null;
  } catch {
    return fail(E.parse());
  }
  // Payme присылает Basic «Paycom:<ключ кассы>»
  const key = env("PAYME_KEY");
  const auth = req.headers.get("authorization") ?? "";
  const expected = "Basic " + btoa("Paycom:" + key);
  if (!key || !safeEqual(auth, expected)) return fail(E.auth());

  const fn = payme[body?.method];
  if (!fn) return fail(E.method(String(body?.method)));
  try {
    const result = await fn(db(), body.params ?? {});
    if (result instanceof PaymeError) return fail(result);
    return json({ jsonrpc: "2.0", id, result });
  } catch (e) {
    if (e instanceof PaymeError) return fail(e);
    console.error("payme", body?.method, e);
    return fail(new PaymeError(-32400, "Системная ошибка", "Tizim xatosi", "System error"));
  }
}

// ---------- Click (SHOP API: Prepare и Complete) ----------

const CLICK_MSG: Record<number, string> = {
  0: "Success", [-1]: "SIGN CHECK FAILED!", [-2]: "Incorrect parameter amount",
  [-3]: "Action not found", [-4]: "Already paid", [-5]: "User does not exist",
  [-6]: "Transaction does not exist", [-7]: "Failed to update user",
  [-8]: "Error in request from click", [-9]: "Transaction cancelled",
};

async function handleClick(req: Request): Promise<Response> {
  let f: Record<string, string> = {};
  try {
    const text = await req.text();
    const type = req.headers.get("content-type") ?? "";
    f = type.includes("json") ? JSON.parse(text)
                              : Object.fromEntries(new URLSearchParams(text));
    for (const k of Object.keys(f)) f[k] = String(f[k] ?? "");
  } catch {
    return json({ error: -8, error_note: CLICK_MSG[-8] });
  }
  const action = f.action;
  const reply = (error: number, extra: Record<string, unknown> = {}) =>
    json({ click_trans_id: Number(f.click_trans_id) || f.click_trans_id,
           merchant_trans_id: f.merchant_trans_id, ...extra, error,
           error_note: CLICK_MSG[error] ?? "Error" });

  const need = ["click_trans_id", "service_id", "merchant_trans_id", "amount", "action",
                "sign_time", "sign_string"];
  if (need.some((k) => !(k in f)) || (action === "1" && !("merchant_prepare_id" in f))) {
    return reply(-8);
  }
  const secret = env("CLICK_SECRET_KEY");
  const serviceId = env("CLICK_SERVICE_ID");
  const signSrc = f.click_trans_id + f.service_id + secret + f.merchant_trans_id +
    (action === "1" ? f.merchant_prepare_id : "") + f.amount + f.action + f.sign_time;
  const sign = createHash("md5").update(signSrc).digest("hex");
  if (!secret || !safeEqual(sign, f.sign_string.toLowerCase())) return reply(-1);
  if (f.service_id !== serviceId) return reply(-1);
  if (action !== "0" && action !== "1") return reply(-3);

  try {
    return await db().begin(async (tx) => {
      const o = await getOrder(tx, f.merchant_trans_id, true);
      if (!o) return reply(-5);
      const amountOk = Math.abs(Number(f.amount) - o.amount) < 0.01;

      if (action === "0") { // Prepare
        if (o.status === "paid") return reply(-4);
        if (o.status === "cancelled") return reply(-9);
        if (!amountOk) return reply(-2);
        if (!(await orderPayable(tx, o))) return reply(-4);
        await tx`UPDATE payments SET status = 'pending', provider = 'click',
                                     ext_id = ${f.click_trans_id}
                 WHERE id = ${o.id}`;
        return reply(0, { merchant_prepare_id: o.id });
      }

      // Complete
      if (String(o.id) !== f.merchant_prepare_id) return reply(-6);
      if (o.status === "paid") {
        return o.ext_id === f.click_trans_id ? reply(-4, { merchant_confirm_id: o.id })
                                             : reply(-4);
      }
      if (o.status === "cancelled") return reply(-9);
      if (o.ext_id !== f.click_trans_id) return reply(-6);
      if (!amountOk) return reply(-2);
      if (Number(f.error) < 0) {
        // Click отменил платеж: заказ снова можно оплатить
        await tx`UPDATE payments SET status = 'new' WHERE id = ${o.id}`;
        return reply(-9);
      }
      await markPaid(tx, o, "click", f.click_trans_id);
      return reply(0, { merchant_confirm_id: o.id });
    });
  } catch (e) {
    console.error("click", e);
    return reply(-7);
  }
}

// ---------- маршруты ----------

export async function handler(req: Request): Promise<Response> {
  const path = new URL(req.url).pathname.replace(/\/+$/, "");
  if (req.method !== "POST") {
    return path.endsWith("/payme")
      ? json({ jsonrpc: "2.0", id: null, error: { code: -32300,
               message: { ru: "Нужен POST", uz: "POST kerak", en: "POST required" } } })
      : new Response("StomaAI PRO payments: ok", { status: 200 });
  }
  if (path.endsWith("/payme")) return await handlePayme(req);
  if (path.endsWith("/click")) return await handleClick(req);
  return new Response("Not found", { status: 404 });
}

// В автотестах сервер не запускаем, там handler вызывается напрямую
if (!Deno.env.get("STOMA_PAYMENTS_TEST")) Deno.serve(handler);
