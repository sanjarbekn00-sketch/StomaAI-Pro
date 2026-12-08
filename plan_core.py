"""План лечения и смета: расчеты и проверки без Streamlit и без базы.

Модуль используют app.py (интерфейс, PDF) и его можно проверять отдельно.
Деньги храним целыми числами в валюте клиники (по умолчанию сум, UZS):
копейки (тийины) на практике не используются.
"""
from __future__ import annotations

import json
import re

# Фазы совпадают с разделом «КОМПЛЕКСНЫЙ ПЛАН ЛЕЧЕНИЯ» в ULTRA_PROMPT
PHASES = {
    1: "I фаза: устранение острой боли и воспаления",
    2: "II фаза: санация (гигиена, лечение кариеса, эндодонтия)",
    3: "III фаза: реконструкция (ортодонтия, имплантация, ортопедия)",
    4: "IV фаза: профилактика",
}
PHASE_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV"}
ROMAN_PHASE = {v: k for k, v in PHASE_ROMAN.items()}

# Статусы плана. Пациент в кабинете видит только согласованные и завершенные.
STATUSES = {
    "draft": "📝 Черновик (пациент не видит)",
    "active": "🟢 Согласован, лечение идет",
    "done": "✅ Лечение завершено",
    "cancelled": "🚫 Отменен (пациент не видит)",
}
PATIENT_VISIBLE = ("active", "done")

DEFAULT_CURRENCY = "сум"
MAX_DISCOUNT = 100
MAX_QTY = 100
MAX_PRICE = 10_000_000_000      # 10 млрд: защита от опечатки с лишними нулями

# Нумерация FDI: постоянные зубы 11–48 и молочные 51–85
PERMANENT_TEETH = [q * 10 + n for q in (1, 2, 3, 4) for n in range(1, 9)]
MILK_TEETH = [q * 10 + n for q in (5, 6, 7, 8) for n in range(1, 6)]
VALID_TEETH = set(PERMANENT_TEETH) | set(MILK_TEETH)


def money(amount: int | float | None, currency: str = DEFAULT_CURRENCY) -> str:
    """1250000 → «1 250 000 сум»."""
    n = int(round(amount or 0))
    text = f"{abs(n):,}".replace(",", " ")
    sign = "−" if n < 0 else ""
    return f"{sign}{text} {currency}".strip()


def to_int(value, default: int = 0) -> int:
    """Число из ячейки таблицы: None, NaN, «1 200 000», 1200000.0 → int."""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        if value != value:  # NaN
            return default
        return int(round(value))
    digits = re.sub(r"[^\d-]", "", str(value))
    try:
        return int(digits) if digits not in ("", "-") else default
    except ValueError:
        return default


def to_bool(value, default: bool = False) -> bool:
    """Галочка из таблицы: True/False, numpy.bool_, 1/0, None или NaN (= default)."""
    if value is None:
        return default
    try:
        if value != value:  # NaN
            return default
    except (TypeError, ValueError):
        pass
    return bool(value)


def clamp(n: int, low: int, high: int) -> int:
    return max(low, min(high, n))


def parse_teeth(text: str | None) -> tuple[list[int], list[str]]:
    """«36, 37 46» → ([36, 37, 46], []). Неверные номера возвращаются вторым списком.

    Диапазон «11-13» тоже понимаем (только внутри одного квадранта).
    """
    teeth: list[int] = []
    bad: list[str] = []
    for token in re.split(r"[,;\s]+", (text or "").strip()):
        if not token:
            continue
        m = re.fullmatch(r"(\d{2})\s*[-–]\s*(\d{2})", token)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a // 10 == b // 10 and a in VALID_TEETH and b in VALID_TEETH:
                lo, hi = sorted((a, b))
                teeth.extend(range(lo, hi + 1))
            else:
                bad.append(token)
            continue
        if token.isdigit() and int(token) in VALID_TEETH:
            teeth.append(int(token))
        else:
            bad.append(token)
    # без повторов, порядок сохраняем
    seen: set[int] = set()
    uniq = [t for t in teeth if not (t in seen or seen.add(t))]
    return uniq, bad


def teeth_text(teeth: list[int] | str | None) -> str:
    if isinstance(teeth, str):
        teeth, _ = parse_teeth(teeth)
    return ", ".join(str(t) for t in (teeth or []))


def item_gross(item: dict) -> int:
    return to_int(item.get("qty"), 1) * to_int(item.get("price"))


def item_sum(item: dict) -> int:
    """Сумма строки со скидкой на строку (без общей скидки плана)."""
    disc = clamp(to_int(item.get("discount")), 0, MAX_DISCOUNT)
    return int(round(item_gross(item) * (100 - disc) / 100))


def apply_plan_discount(amount: int, plan_discount: int) -> int:
    pd = clamp(to_int(plan_discount), 0, MAX_DISCOUNT)
    return int(round(amount * (100 - pd) / 100))


def plan_totals(items: list[dict], plan_discount: int = 0) -> dict:
    """Итоги плана.

    gross: сумма по прайсу без скидок; subtotal: после скидок на строки;
    total: к оплате после общей скидки; done/paid: на какую сумму выполнено
    и оплачено (с учетом скидок); remaining: сколько осталось оплатить.
    """
    gross = sum(item_gross(i) for i in items)
    subtotal = sum(item_sum(i) for i in items)
    total = apply_plan_discount(subtotal, plan_discount)
    done = apply_plan_discount(sum(item_sum(i) for i in items if i.get("done")), plan_discount)
    paid = apply_plan_discount(sum(item_sum(i) for i in items if i.get("paid")), plan_discount)
    by_phase = {}
    for ph in PHASES:
        ph_items = [i for i in items if to_int(i.get("phase"), 2) == ph]
        if ph_items:
            by_phase[ph] = sum(item_sum(i) for i in ph_items)
    return {
        "gross": gross,
        "subtotal": subtotal,
        "discount": gross - total,
        "total": total,
        "done": done,
        "paid": paid,
        "remaining": max(total - paid, 0),
        "by_phase": by_phase,
        "count": len(items),
        "count_done": sum(1 for i in items if i.get("done")),
    }


def check_item(item: dict) -> list[str]:
    """Ошибки строки плана понятным языком (пустой список, если все хорошо)."""
    errors = []
    if not (item.get("name") or "").strip():
        errors.append("нет названия услуги")
    _, bad = parse_teeth(item.get("tooth"))
    if bad:
        errors.append("неверный номер зуба: " + ", ".join(bad) + " (нужно по FDI, например 36)")
    if not 1 <= to_int(item.get("qty"), 1) <= MAX_QTY:
        errors.append(f"количество от 1 до {MAX_QTY}")
    if not 0 <= to_int(item.get("price")) <= MAX_PRICE:
        errors.append("неверная цена")
    if not 0 <= to_int(item.get("discount")) <= MAX_DISCOUNT:
        errors.append("скидка от 0 до 100%")
    return errors


def expand_service(phase: int, service: dict, teeth: list[int], qty: int,
                   discount: int, note: str = "") -> list[dict]:
    """Строки плана для одной услуги: если цена «за зуб», то по строке на каждый зуб."""
    base = {
        "phase": phase if phase in PHASES else 2,
        "service_id": service.get("id"),
        "name": service["name"],
        "price": to_int(service.get("price")),
        "discount": clamp(to_int(discount), 0, MAX_DISCOUNT),
        "note": note,
        "done": False,
        "paid": False,
    }
    qty = clamp(to_int(qty, 1), 1, MAX_QTY)
    if service.get("per_tooth") and teeth:
        return [dict(base, tooth=str(t), qty=qty) for t in teeth]
    return [dict(base, tooth=teeth_text(teeth), qty=qty)]


# ---------- Черновик плана от ИИ ----------
AI_PLAN_INSTRUCTION = """
Ты помогаешь стоматологу составить ЧЕРНОВИК плана лечения и сметы по уже готовому
заключению. Врач потом сам проверит и исправит черновик.

ПРАВИЛА:
- Используй ТОЛЬКО услуги из прайс-листа клиники, указывай их числовой id.
  Если нужной услуги в прайс-листе нет, пропусти ее и упомяни в поле "missing".
- Распредели услуги по фазам: 1 — устранение острой боли/воспаления,
  2 — санация (гигиена, лечение кариеса, эндодонтия), 3 — реконструкция
  (ортодонтия, имплантация, ортопедия), 4 — профилактика.
- Зубы указывай по FDI (11–48, молочные 51–85). Если услуга не относится
  к конкретному зубу (например, профгигиена), оставь teeth пустым.
- Для услуг «за зуб» перечисли все зубы в teeth и ставь qty = 1.
- Не придумывай лечение, которого нет в заключении или зубной формуле.
- comment: коротко, зачем эта услуга (до 80 символов).

ОТВЕТ: строго JSON без пояснений вокруг:
{"items": [{"phase": 2, "service_id": 12, "teeth": [36], "qty": 1, "comment": "..."}],
 "missing": ["..."]}
"""


def price_list_for_ai(services: list[dict]) -> str:
    """Прайс-лист для ИИ: id, раздел, название, «за зуб». Цены ИИ не нужны."""
    lines = ["id | раздел | услуга | как считается"]
    for s in services:
        unit = "за зуб" if s.get("per_tooth") else "за услугу"
        lines.append(f"{s['id']} | {s.get('category') or '-'} | {s['name']} | {unit}")
    return "\n".join(lines)


def _extract_json(text: str):
    text = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


def parse_ai_plan(text: str, services: list[dict]) -> tuple[list[dict], list[str]]:
    """Ответ ИИ → строки плана (только услуги из прайс-листа) и список пропущенного."""
    try:
        data = _extract_json(text)
    except ValueError as e:
        raise ValueError("ИИ ответил не в том формате. Попробуйте еще раз.") from e
    if isinstance(data, list):
        data = {"items": data}
    by_id = {int(s["id"]): s for s in services}
    items: list[dict] = []
    missing = [str(x)[:120] for x in (data.get("missing") or []) if str(x).strip()]
    for raw in data.get("items") or []:
        if not isinstance(raw, dict):
            continue
        service = by_id.get(to_int(raw.get("service_id"), -1))
        if not service:
            continue
        teeth_raw = raw.get("teeth") or []
        if isinstance(teeth_raw, (str, int)):
            teeth_raw = [teeth_raw]
        teeth, _ = parse_teeth(" ".join(str(t) for t in teeth_raw))
        phase = to_int(raw.get("phase"), 2)
        items.extend(expand_service(phase, service, teeth, to_int(raw.get("qty"), 1), 0,
                                    str(raw.get("comment") or "")[:120]))
    items.sort(key=lambda i: to_int(i["phase"]))
    return items, missing


# ---------- Примерный прайс-лист для быстрого старта ----------
# Цены условные: администратор должен поменять их на цены своей клиники.
SAMPLE_PRICES = [
    ("Диагностика", "Консультация и осмотр", 100_000, False),
    ("Диагностика", "Прицельный снимок зуба", 50_000, True),
    ("Диагностика", "Ортопантомограмма (ОПТГ)", 150_000, False),
    ("Диагностика", "КЛКТ одной челюсти", 350_000, False),
    ("Гигиена", "Профессиональная гигиена полости рта", 400_000, False),
    ("Гигиена", "Фторирование / реминерализация", 150_000, False),
    ("Терапия", "Анестезия", 50_000, False),
    ("Терапия", "Лечение кариеса, пломба", 450_000, True),
    ("Терапия", "Художественная реставрация", 700_000, True),
    ("Эндодонтия", "Лечение пульпита (1 канал)", 600_000, True),
    ("Эндодонтия", "Лечение пульпита (2–3 канала)", 1_000_000, True),
    ("Эндодонтия", "Лечение периодонтита", 1_200_000, True),
    ("Хирургия", "Удаление зуба простое", 300_000, True),
    ("Хирургия", "Удаление зуба сложное / ретинированного", 800_000, True),
    ("Пародонтология", "Кюретаж пародонтальных карманов (сегмент)", 400_000, False),
    ("Ортопедия", "Коронка металлокерамическая", 1_500_000, True),
    ("Ортопедия", "Коронка из диоксида циркония", 3_000_000, True),
    ("Ортопедия", "Культевая вкладка", 600_000, True),
    ("Имплантация", "Имплантат (установка)", 6_000_000, True),
    ("Имплантация", "Синус-лифтинг", 4_000_000, False),
    ("Ортодонтия", "Брекет-система (одна челюсть)", 8_000_000, False),
    ("Профилактика", "Контрольный осмотр", 0, False),
]
