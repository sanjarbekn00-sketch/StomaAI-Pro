"""Статистика клиники для администратора: расчеты без Streamlit и без базы.

app.py достает из базы строки за выбранный период и передает их сюда.
Здесь: периоды, коды МКБ-10 из заключений, итоги по врачам, топы,
ряды для графиков и файл Excel. Модуль можно проверять отдельно.
"""
from __future__ import annotations

import io
import re
from collections import Counter, defaultdict
from datetime import date, timedelta

import plan_core as plan

# ---------- Период ----------
PRESETS = ("Сегодня", "Последние 7 дней", "Этот месяц", "Прошлый месяц",
           "Последние 3 месяца", "Этот год", "Свой период")


def preset_range(preset: str, today: date) -> tuple[date, date]:
    """Начало и конец периода (обе даты включительно)."""
    if preset == "Сегодня":
        return today, today
    if preset == "Последние 7 дней":
        return today - timedelta(days=6), today
    if preset == "Этот месяц":
        return today.replace(day=1), today
    if preset == "Прошлый месяц":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    if preset == "Последние 3 месяца":
        return today - timedelta(days=90), today
    if preset == "Этот год":
        return today.replace(month=1, day=1), today
    return today.replace(day=1), today


def period_bounds(start: date, end: date) -> tuple[str, str]:
    """Границы для SQL по текстовым датам «ГГГГ-ММ-ДД ЧЧ:ММ»: >= from AND < to."""
    return start.isoformat(), (end + timedelta(days=1)).isoformat()


def in_period(stamp: str | None, start: date, end: date) -> bool:
    lo, hi = period_bounds(start, end)
    return bool(stamp) and lo <= stamp < hi


def bucket_kind(start: date, end: date) -> str:
    days = (end - start).days + 1
    if days <= 31:
        return "day"
    if days <= 120:
        return "week"
    return "month"


BUCKET_TITLES = {"day": "по дням", "week": "по неделям", "month": "по месяцам"}


def bucket_of(stamp: str, kind: str) -> str:
    """«2026-12-08 14:30» → подпись столбика графика."""
    d = date.fromisoformat(stamp[:10])
    if kind == "day":
        return d.isoformat()
    if kind == "week":
        return (d - timedelta(days=d.weekday())).isoformat()   # понедельник недели
    return d.strftime("%Y-%m")


def all_buckets(start: date, end: date, kind: str) -> list[str]:
    """Все столбики периода, включая пустые, чтобы на графике не было дыр."""
    out: list[str] = []
    d = start
    while d <= end:
        b = bucket_of(d.isoformat(), kind)
        if not out or out[-1] != b:
            out.append(b)
        d += timedelta(days=1)
    return out


# ---------- Диагнозы по МКБ-10 ----------
# ИИ и врачи иногда пишут код русскими буквами (К02.1): переводим в латиницу
_CYR_TO_LAT = str.maketrans("АВЕКМНОРСТХ", "ABEKMHOPCTX")
ICD_RE = re.compile(r"(?<![A-Za-z0-9.])([A-Z])(\d{2})(?:\.(\d{1,2}))?(?![0-9])")

# Самые частые стоматологические коды. Остальные подписываем текстом из заключения.
ICD_NAMES = {
    "K00": "Нарушения развития и прорезывания зубов",
    "K01": "Ретинированные и импактные зубы",
    "K01.1": "Импактный зуб",
    "K02": "Кариес зубов",
    "K02.0": "Кариес эмали",
    "K02.1": "Кариес дентина",
    "K02.2": "Кариес цемента",
    "K02.3": "Приостановившийся кариес",
    "K03": "Другие болезни твердых тканей зубов",
    "K03.0": "Повышенное стирание зубов",
    "K03.1": "Сошлифовывание зубов",
    "K03.6": "Отложения на зубах (зубной камень)",
    "K04": "Болезни пульпы и периапикальных тканей",
    "K04.0": "Пульпит",
    "K04.1": "Некроз пульпы",
    "K04.4": "Острый апикальный периодонтит",
    "K04.5": "Хронический апикальный периодонтит",
    "K04.6": "Периапикальный абсцесс со свищом",
    "K04.7": "Периапикальный абсцесс без свища",
    "K04.8": "Корневая киста",
    "K05": "Гингивит и болезни пародонта",
    "K05.0": "Острый гингивит",
    "K05.1": "Хронический гингивит",
    "K05.2": "Острый пародонтит",
    "K05.3": "Хронический пародонтит",
    "K05.4": "Пародонтоз",
    "K06": "Другие изменения десны и беззубого альвеолярного края",
    "K07": "Челюстно-лицевые аномалии (включая аномалии прикуса)",
    "K07.2": "Аномалии соотношения зубных дуг",
    "K07.3": "Аномалии положения зубов",
    "K08": "Другие изменения зубов и их опорного аппарата",
    "K08.1": "Потеря зубов (удаление, травма, пародонтит)",
    "K08.3": "Оставшийся корень зуба",
    "K09": "Кисты области рта",
    "K10": "Другие болезни челюстей",
    "K10.3": "Альвеолит челюстей",
    "K12": "Стоматит и родственные поражения",
    "K13": "Другие болезни губ и слизистой рта",
    "S02.5": "Перелом зуба",
    "S03.2": "Вывих зуба",
}


def _icd_title(code: str, hint: str = "") -> str:
    if code in ICD_NAMES:
        return ICD_NAMES[code]
    head = code.split(".")[0]
    if hint:
        return hint
    return ICD_NAMES.get(head, "")


def _hint_after(text: str, end: int) -> str:
    """Короткая подпись из текста сразу после кода: «K02.1 Кариес дентина 36» → «Кариес дентина»."""
    tail = text[end:end + 80].lstrip(" :–—-()")
    tail = re.split(r"[\n;.,(]|\s\d", tail)[0].strip(" *_#")
    return tail[:60] if re.search(r"[А-Яа-яЁё]", tail) else ""


def extract_icd(text: str | None) -> dict[str, str]:
    """Коды МКБ-10 из текста заключения: {код: подпись}. Без повторов."""
    if not text:
        return {}
    norm = text.translate(_CYR_TO_LAT)
    found: dict[str, str] = {}
    for m in ICD_RE.finditer(norm):
        letter, num, sub = m.group(1), m.group(2), m.group(3)
        code = f"{letter}{num}" + (f".{sub}" if sub else "")
        # Стоматологические коды K00–K14 и травмы зубов S02/S03. Другие буквы+цифры
        # в тексте ИИ обычно не диагнозы (например, «C3» в описании снимка).
        if not ((letter == "K" and int(num) <= 14) or (letter == "S" and num in ("02", "03"))):
            continue
        if code not in found:
            found[code] = _icd_title(code, _hint_after(text, m.end()))
    return found


def visit_diagnoses(visit: dict) -> tuple[dict[str, str], str]:
    """Коды визита: сначала из заключения врача, если там их нет, из заключения ИИ."""
    codes = extract_icd(visit.get("doctor_note"))
    if codes:
        return codes, "врач"
    codes = extract_icd(visit.get("analysis"))
    return codes, ("ИИ" if codes else "")


def top_diagnoses(visits: list[dict], limit: int = 15) -> tuple[list[dict], int]:
    """Топ кодов МКБ-10 по визитам и число визитов, где код найти не удалось."""
    counts: Counter = Counter()
    by_doctor_note: Counter = Counter()
    titles: dict[str, str] = {}
    patients: dict[str, set] = defaultdict(set)
    without = 0
    for v in visits:
        codes, source = visit_diagnoses(v)
        if not codes:
            without += 1
            continue
        for code, title in codes.items():
            counts[code] += 1
            if source == "врач":
                by_doctor_note[code] += 1
            if title:
                titles.setdefault(code, title)
            patients[code].add(v.get("patient_id"))
    rows = [{
        "Код МКБ-10": code,
        "Диагноз": titles.get(code) or _icd_title(code),
        "Визитов": n,
        "Пациентов": len(patients[code]),
        "Подтвердил врач": by_doctor_note[code],
    } for code, n in counts.most_common(limit)]
    return rows, without


# ---------- Деньги по планам ----------
COUNTED_PLAN_STATUSES = ("active", "done")   # черновики и отмененные не считаем


def item_net(item: dict, plan_discount: int) -> int:
    return plan.apply_plan_discount(plan.item_sum(item), plan_discount)


def money_summary(plans: list[dict], items: list[dict], start: date, end: date) -> dict:
    """plans: планы клиники (dict с id, status, discount, created, doctor_id);
    items: строки этих планов (с plan_id).

    planned: сумма согласованных планов, созданных в периоде;
    done: выполнено в периоде; paid: оплачено в периоде;
    outstanding: сколько всего осталось оплатить по согласованным планам (на сегодня).
    """
    by_plan: dict[int, list[dict]] = defaultdict(list)
    for it in items:
        by_plan[it["plan_id"]].append(it)
    res = {"planned": 0, "done": 0, "paid": 0, "outstanding": 0, "plans": 0}
    per_doc: dict = defaultdict(lambda: {"planned": 0, "paid": 0, "outstanding": 0})
    for p in plans:
        if p["status"] not in COUNTED_PLAN_STATUSES:
            continue
        its = by_plan.get(p["id"], [])
        tot = plan.plan_totals(its, p["discount"])
        doc = per_doc[p["doctor_id"]]
        if in_period(p["created"], start, end):
            res["planned"] += tot["total"]
            res["plans"] += 1
            doc["planned"] += tot["total"]
        res["outstanding"] += tot["remaining"]
        doc["outstanding"] += tot["remaining"]
        for it in its:
            if it.get("paid") and in_period(it.get("paid_at"), start, end):
                amount = item_net(it, p["discount"])
                res["paid"] += amount
                doc["paid"] += amount
            if it.get("done") and in_period(it.get("done_at"), start, end):
                res["done"] += item_net(it, p["discount"])
    res["per_doctor"] = dict(per_doc)
    return res


def top_services(plans: list[dict], items: list[dict], start: date, end: date,
                 limit: int = 15) -> list[dict]:
    """Услуги из согласованных планов: назначено в периоде и выполнено в периоде."""
    counted = {p["id"]: p for p in plans if p["status"] in COUNTED_PLAN_STATUSES}
    stats: dict[str, dict] = defaultdict(lambda: {"Назначено": 0, "Выполнено": 0,
                                                  "Сумма выполненного": 0})
    for it in items:
        p = counted.get(it["plan_id"])
        if not p:
            continue
        name = (it.get("name") or "").strip() or "—"
        qty = plan.to_int(it.get("qty"), 1)
        if in_period(it.get("created"), start, end):
            stats[name]["Назначено"] += qty
        if it.get("done") and in_period(it.get("done_at"), start, end):
            stats[name]["Выполнено"] += qty
            stats[name]["Сумма выполненного"] += item_net(it, p["discount"])
    rows = [{"Услуга": k, **v} for k, v in stats.items()
            if v["Назначено"] or v["Выполнено"]]
    rows.sort(key=lambda r: (-r["Выполнено"], -r["Назначено"], r["Услуга"]))
    return rows[:limit]


# ---------- Записи на прием ----------
def appt_summary(appts: list[dict]) -> dict:
    """Итоги по записям. Доля неявок: «не пришел» из тех, чей прием уже прошел
    и отмечен (пришел + не пришел). Отмененные заранее не считаются неявкой."""
    c = Counter(a["status"] for a in appts)
    marked = c.get("done", 0) + c.get("no_show", 0)
    return {
        "total": len(appts),
        "booked": c.get("booked", 0),
        "done": c.get("done", 0),
        "no_show": c.get("no_show", 0),
        "cancelled": c.get("cancelled", 0),
        "no_show_rate": (c.get("no_show", 0) / marked * 100) if marked else None,
    }


def pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.0f}%"


# ---------- Ряды для графиков ----------
def series(rows: list[dict], key: str, start: date, end: date, kind: str,
           value=None) -> dict[str, int]:
    """Сумма (или количество) по столбикам графика. value(row) → число, иначе 1."""
    out = {b: 0 for b in all_buckets(start, end, kind)}
    for r in rows:
        stamp = r.get(key)
        if not in_period(stamp, start, end):
            continue
        try:
            b = bucket_of(stamp, kind)
        except ValueError:
            continue
        if b in out:
            out[b] += value(r) if value else 1
    return out


# ---------- Excel ----------
def build_excel(sheets: list[tuple[str, list[dict]]]) -> bytes:
    """Файл .xlsx: по листу на каждую таблицу, шапка жирная, ширина по тексту."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets:
        ws = wb.create_sheet(title[:31])
        headers = list(rows[0]) if rows else ["Нет данных за период"]
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="DDEBF7")
        for r in rows:
            ws.append([r.get(h) for h in headers])
        for i, h in enumerate(headers, start=1):
            width = max([len(str(h))] + [len(str(r.get(h) if r.get(h) is not None else ""))
                                         for r in rows[:500]])
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(10, width + 2), 60)
            if any(isinstance(r.get(h), int) and not isinstance(r.get(h), bool)
                   and abs(r.get(h)) >= 1000 for r in rows):
                for row in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                    row[0].number_format = "#,##0"
        ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
