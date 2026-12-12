// Автотест приемника оплат на локальной Postgres (не нужен для работы приложения).
// Запуск: STOMA_PAYMENTS_TEST=1 SUPABASE_DB_URL=postgres://... PAYME_KEY=k \
//   CLICK_SECRET_KEY=s CLICK_SERVICE_ID=12345 deno test -A payments_test.ts
// В базе должны быть таблицы приложения, план №PLAN с услугами ITEMS (не оплачены).
import { handler } from "./index.ts";
import { createHash } from "node:crypto";
import postgres from "npm:postgres@3.4.5";

const sql = postgres(Deno.env.get("SUPABASE_DB_URL")!, { prepare: false });
const PLAN = Number(Deno.env.get("TEST_PLAN") ?? "1");
const assertEq = (a: unknown, b: unknown, msg: string) => {
  if (JSON.stringify(a) !== JSON.stringify(b)) {
    throw new Error(`${msg}: ${JSON.stringify(a)} !== ${JSON.stringify(b)}`);
  }
};

async function rpc(method: string, params: unknown, key = Deno.env.get("PAYME_KEY")!) {
  const r = await handler(new Request("http://x/functions/v1/payments/payme", {
    method: "POST",
    headers: { Authorization: "Basic " + btoa("Paycom:" + key) },
    body: JSON.stringify({ jsonrpc: "2.0", id: 7, method, params }),
  }));
  return await r.json();
}

async function click(f: Record<string, string>, secret = Deno.env.get("CLICK_SECRET_KEY")!) {
  const src = f.click_trans_id + f.service_id + secret + f.merchant_trans_id +
    (f.action === "1" ? f.merchant_prepare_id : "") + f.amount + f.action + f.sign_time;
  f.sign_string = createHash("md5").update(src).digest("hex");
  const r = await handler(new Request("http://x/functions/v1/payments/click", {
    method: "POST", body: new URLSearchParams(f),
    headers: { "content-type": "application/x-www-form-urlencoded" },
  }));
  return await r.json();
}

async function newOrder(): Promise<{ id: number; amount: number; ids: string }> {
  const items = await sql`SELECT id, price FROM plan_items WHERE plan_id = ${PLAN} ORDER BY id`;
  const ids = items.map((i) => i.id).join(",");
  const plan = await sql`SELECT discount FROM treatment_plans WHERE id = ${PLAN}`;
  const sum = items.reduce((s, i) => s + Number(i.price), 0);
  const amount = Math.round(sum * (100 - plan[0].discount) / 100);
  const r = await sql`INSERT INTO payments (plan_id, patient_id, item_ids, amount, status, created)
                      SELECT ${PLAN}, patient_id, ${ids}, ${amount}, 'new', '2026-12-12 10:00'
                      FROM treatment_plans WHERE id = ${PLAN} RETURNING id`;
  return { id: Number(r[0].id), amount, ids };
}
const paidCount = async () =>
  (await sql`SELECT count(*)::int n FROM plan_items WHERE plan_id = ${PLAN} AND paid = 1`)[0].n;

Deno.test("payme full cycle", async () => {
  await sql`UPDATE plan_items SET paid = 0, paid_at = NULL WHERE plan_id = ${PLAN}`;
  const o = await newOrder();
  const acc = { order_id: String(o.id) };
  const a = o.amount * 100;
  assertEq((await rpc("CheckPerformTransaction", { amount: a, account: acc }, "bad")).error.code,
           -32504, "auth");
  assertEq((await rpc("CheckPerformTransaction", { amount: a + 100, account: acc })).error.code,
           -31001, "amount");
  assertEq((await rpc("CheckPerformTransaction", { amount: a, account: { order_id: "999999" } }))
             .error.code, -31050, "order");
  assertEq((await rpc("CheckPerformTransaction", { amount: a, account: acc })).result,
           { allow: true }, "check ok");
  assertEq((await rpc("Foo", {})).error.code, -32601, "method");
  const tid = "pm" + o.id + "a";
  const c1 = await rpc("CreateTransaction", { id: tid, time: Date.now(), amount: a, account: acc });
  assertEq(c1.result.state, 1, "create");
  const c2 = await rpc("CreateTransaction", { id: tid, time: Date.now(), amount: a, account: acc });
  assertEq(c2.result.transaction, c1.result.transaction, "create idempotent");
  assertEq((await rpc("CreateTransaction", { id: tid + "b", time: Date.now(), amount: a,
                                             account: acc })).error.code, -31099, "busy");
  assertEq((await rpc("CheckPerformTransaction", { amount: a, account: acc })).error.code,
           -31099, "check busy");
  assertEq((await rpc("PerformTransaction", { id: "nope" })).error.code, -31003, "perform 404");
  const p1 = await rpc("PerformTransaction", { id: tid });
  assertEq(p1.result.state, 2, "perform");
  assertEq(await paidCount(), o.ids.split(",").length, "items paid");
  const p2 = await rpc("PerformTransaction", { id: tid });
  assertEq(p2.result.perform_time, p1.result.perform_time, "perform idempotent");
  const ct = await rpc("CheckTransaction", { id: tid });
  assertEq([ct.result.state, ct.result.reason], [2, null], "check txn");
  const st = await rpc("GetStatement", { from: 0, to: Date.now() + 1000 });
  assertEq(st.result.transactions.some((t: any) => t.id === tid && t.amount === a), true,
           "statement");
  assertEq((await rpc("CheckPerformTransaction", { amount: a, account: acc })).error.code,
           -31051, "already paid");
  const cn = await rpc("CancelTransaction", { id: tid, reason: 5 });
  assertEq(cn.result.state, -2, "refund");
  assertEq(await paidCount(), 0, "items unpaid after refund");
  const cn2 = await rpc("CancelTransaction", { id: tid, reason: 5 });
  assertEq(cn2.result.cancel_time, cn.result.cancel_time, "cancel idempotent");
  assertEq((await rpc("PerformTransaction", { id: tid })).error.code, -31008, "perform cancelled");

  // отмена до оплаты: заказ снова можно оплатить
  const o2 = await newOrder();
  const acc2 = { order_id: String(o2.id) };
  await rpc("CreateTransaction", { id: "pm" + o2.id, time: Date.now(), amount: a, account: acc2 });
  assertEq((await rpc("CancelTransaction", { id: "pm" + o2.id, reason: 3 })).result.state, -1,
           "cancel created");
  assertEq((await rpc("CheckPerformTransaction", { amount: a, account: acc2 })).result.allow,
           true, "payable after cancel");
  const s = await sql`SELECT status FROM payments WHERE id = ${o2.id}`;
  assertEq(s[0].status, "new", "order back to new");
  // таймаут 12 часов
  await rpc("CreateTransaction", { id: "pm" + o2.id + "t", time: Date.now(), amount: a,
                                   account: acc2 });
  await sql`UPDATE payme_transactions SET create_time = create_time - 43300000
            WHERE payme_id = ${"pm" + o2.id + "t"}`;
  assertEq((await rpc("PerformTransaction", { id: "pm" + o2.id + "t" })).error.code, -31008,
           "timeout");
  assertEq((await rpc("CheckTransaction", { id: "pm" + o2.id + "t" })).result.reason, 4,
           "timeout reason");
  await sql`UPDATE payments SET status = 'cancelled' WHERE id = ${o2.id}`;
});

Deno.test("click full cycle", async () => {
  await sql`UPDATE plan_items SET paid = 0, paid_at = NULL WHERE plan_id = ${PLAN}`;
  const o = await newOrder();
  const sid = Deno.env.get("CLICK_SERVICE_ID")!;
  const base = { service_id: sid, click_paydoc_id: "1", merchant_trans_id: String(o.id),
                 amount: o.amount + ".00", error: "0", error_note: "Success",
                 sign_time: "2026-12-12 10:00:00" };
  assertEq((await click({ ...base, click_trans_id: "100", action: "0" }, "bad")).error, -1,
           "sign");
  assertEq((await click({ ...base, click_trans_id: "100", action: "0", amount: "1.00" })).error,
           -2, "amount");
  assertEq((await click({ ...base, click_trans_id: "100", action: "0",
                          merchant_trans_id: "999999" })).error, -5, "order");
  const p1 = await click({ ...base, click_trans_id: "100", action: "0" });
  assertEq([p1.error, p1.merchant_prepare_id], [0, o.id], "prepare");
  const c1 = await click({ ...base, click_trans_id: "100", action: "1",
                           merchant_prepare_id: String(o.id), error: "-5017" });
  assertEq(c1.error, -9, "click cancelled");
  assertEq(await paidCount(), 0, "not paid after cancel");
  await click({ ...base, click_trans_id: "101", action: "0" });
  assertEq((await click({ ...base, click_trans_id: "101", action: "1",
                          merchant_prepare_id: "1" })).error, -6, "wrong prepare id");
  const c2 = await click({ ...base, click_trans_id: "101", action: "1",
                           merchant_prepare_id: String(o.id) });
  assertEq([c2.error, c2.merchant_confirm_id], [0, o.id], "complete");
  assertEq(await paidCount(), o.ids.split(",").length, "items paid");
  assertEq((await click({ ...base, click_trans_id: "101", action: "1",
                          merchant_prepare_id: String(o.id) })).error, -4, "already paid");
  assertEq((await click({ ...base, click_trans_id: "102", action: "0" })).error, -4,
           "prepare after paid");
  const log = await sql`SELECT count(*)::int n FROM audit_log WHERE action = 'plan_paid_online'`;
  assertEq(log[0].n >= 2, true, "audit");
  await sql.end();
});
