"""Онлайн-оплата сметы через Payme и Click: ссылки на оплату и расчеты.

Модуль не зависит от Streamlit и от базы: его использует app.py.

Как это устроено:
1. Пациент в кабинете выбирает неоплаченные услуги плана, приложение создает
   «заказ» (строку в таблице `payments`) с суммой и номерами услуг.
2. Пациент нажимает кнопку Payme или Click и платит на их странице.
3. Payme или Click сами сообщают об оплате на адрес функции Supabase
   (supabase/functions/payments/index.ts). Функция отмечает заказ оплаченным
   и ставит услугам галочку «Оплачено», как будто врач отметил ее сам.

Streamlit не умеет принимать такие запросы от платежных систем, поэтому
приемник оплаты живет в Supabase Edge Functions, рядом с базой.
"""
from __future__ import annotations

import base64
import re
from urllib.parse import quote, urlencode

import plan_core as plan

# Payme и Click принимают платежи от 1 000 сум
MIN_AMOUNT = 1_000
# Сколько часов неоплаченный заказ можно открыть повторно, не создавая новый
REUSE_HOURS = 12

PROVIDERS = {"payme": "Payme", "click": "Click"}

# Статусы заказа в таблице payments
STATUS = {
    "new": "⏳ Ожидает оплаты",
    "pending": "⏳ Оплата идет",
    "paid": "✅ Оплачено",
    "cancelled": "↩️ Возврат",
}

PAYME_CHECKOUT = "https://checkout.paycom.uz/"
PAYME_CHECKOUT_TEST = "https://checkout.test.paycom.uz/"
CLICK_PAY = "https://my.click.uz/services/pay"


def item_ids_text(ids: list[int]) -> str:
    """[12, 5, 12] → «5,12»: так номера услуг хранятся в заказе."""
    return ",".join(str(i) for i in sorted({int(i) for i in ids}))


def parse_item_ids(text: str | None) -> list[int]:
    return [int(t) for t in re.findall(r"\d+", text or "")]


def order_amount(items: list[dict], plan_discount: int) -> int:
    """Сумма к оплате за выбранные услуги: со скидкой на строку и на весь план.

    Считаем так же, как «Оплачено» в plan_core.plan_totals, чтобы после оплаты
    цифры в смете сошлись до сума.
    """
    return plan.apply_plan_discount(sum(plan.item_sum(i) for i in items), plan_discount)


def payme_url(merchant_id: str, order_id: int, amount: int, return_url: str = "",
              test: bool = False, lang: str = "ru") -> str:
    """Ссылка на страницу оплаты Payme. Сумма в сумах, Payme ждет тийины (×100)."""
    params = [f"m={merchant_id.strip()}", f"ac.order_id={int(order_id)}",
              f"a={int(amount) * 100}", f"l={lang}"]
    if return_url:
        # «;» разделяет параметры, поэтому в адресе возврата его быть не должно
        params.append(f"c={quote(return_url.strip(), safe=':/?=&%#')}")
    token = base64.b64encode(";".join(params).encode()).decode()
    return (PAYME_CHECKOUT_TEST if test else PAYME_CHECKOUT) + token


def click_url(service_id: str, merchant_id: str, order_id: int, amount: int,
              return_url: str = "") -> str:
    """Ссылка на страницу оплаты Click. Сумма в формате 1000.00."""
    params = {"service_id": service_id.strip(), "merchant_id": merchant_id.strip(),
              "amount": f"{int(amount)}.00", "transaction_param": str(int(order_id))}
    if return_url:
        params["return_url"] = return_url.strip()
    return f"{CLICK_PAY}?{urlencode(params)}"


def supabase_ref(database_url: str | None) -> str | None:
    """Код проекта Supabase из ссылки на базу.

    Session pooler: postgresql://postgres.abcd1234:пароль@aws-0-...pooler.supabase.com
    Прямое подключение: postgresql://postgres:пароль@db.abcd1234.supabase.co
    """
    url = database_url or ""
    m = re.search(r"//postgres\.([a-z0-9]{10,40})[:@]", url)
    if m:
        return m.group(1)
    m = re.search(r"@db\.([a-z0-9]{10,40})\.supabase\.co", url)
    return m.group(1) if m else None


def webhook_urls(base: str | None) -> dict[str, str]:
    """Адреса, которые нужно указать в кабинетах Payme и Click."""
    if not base:
        return {}
    base = base.rstrip("/")
    return {"payme": f"{base}/payme", "click_prepare": f"{base}/click",
            "click_complete": f"{base}/click"}


def webhook_base(database_url: str | None, override: str | None = None) -> str | None:
    if override and override.strip():
        return override.strip().rstrip("/")
    ref = supabase_ref(database_url)
    return f"https://{ref}.supabase.co/functions/v1/payments" if ref else None
