"""Запись на прием: расписание врача, свободные окна и бронирование без накладок.

Модуль не зависит от Streamlit: его использует приложение (app.py), а позже
сможет использовать и скрипт напоминаний в Telegram (см. due_reminders).

Все время здесь местное, ташкентское (UTC+5, без перехода на летнее время).
В базе начало приема хранится строкой "ГГГГ-ММ-ДД ЧЧ:ММ" по Ташкенту, поэтому
сравнение строк совпадает со сравнением времени.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Asia/Tashkent")
except Exception:  # noqa: BLE001  нет базы часовых поясов на сервере
    TZ = timezone(timedelta(hours=5), "Asia/Tashkent")

DT_FMT = "%Y-%m-%d %H:%M"
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
WEEKDAYS_FULL = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота",
                 "Воскресенье")
SLOT_CHOICES = (15, 20, 30, 40, 45, 60, 90)

BOOKED, DONE, NO_SHOW, CANCELLED = "booked", "done", "no_show", "cancelled"
STATUS_TITLES = {
    BOOKED: "🟦 Записан",
    DONE: "✅ Пришел",
    NO_SHOW: "❌ Не пришел",
    CANCELLED: "🚫 Отменено",
}
# Занимают время в расписании (отмененная запись освобождает окно)
BUSY_STATUSES = (BOOKED, DONE, NO_SHOW)

DEFAULT_SCHEDULE = {
    "slot": 30,
    # день недели (0 = понедельник) -> [начало, конец]
    "days": {str(d): ["09:00", "18:00"] for d in range(5)},
    "break": ["13:00", "14:00"],
    # выходные и отпуск: список периодов [с, по] включительно
    "off": [],
}


class BookingError(Exception):
    """Понятная ошибка для показа пользователю."""


def now_local() -> datetime:
    """Текущее время по Ташкенту (без указания пояса, как в базе)."""
    return datetime.now(TZ).replace(tzinfo=None, second=0, microsecond=0)


def to_str(dt: datetime) -> str:
    return dt.strftime(DT_FMT)


def from_str(text: str) -> datetime:
    return datetime.strptime(text[:16], DT_FMT)


def hm(text) -> time | None:
    try:
        h, m = str(text).split(":")[:2]
        return time(int(h), int(m))
    except (ValueError, TypeError):
        return None


def hm_str(t: time) -> str:
    return t.strftime("%H:%M")


def parse_schedule(raw: str | None) -> dict | None:
    """Расписание из базы (JSON) в проверенный словарь. None, если не задано."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    slot = int(data.get("slot") or 30)
    days = {}
    for key, span in (data.get("days") or {}).items():
        if str(key) in {str(d) for d in range(7)} and isinstance(span, list) and len(span) == 2:
            start, end = hm(span[0]), hm(span[1])
            if start and end and start < end:
                days[str(key)] = [hm_str(start), hm_str(end)]
    brk = data.get("break")
    if not (isinstance(brk, list) and len(brk) == 2 and hm(brk[0]) and hm(brk[1])
            and hm(brk[0]) < hm(brk[1])):
        brk = None
    off = []
    for span in data.get("off") or []:
        try:
            d1, d2 = date.fromisoformat(span[0]), date.fromisoformat(span[1])
        except (ValueError, TypeError, IndexError):
            continue
        off.append([min(d1, d2).isoformat(), max(d1, d2).isoformat()])
    return {"slot": max(5, min(slot, 240)), "days": days, "break": brk, "off": off}


def dump_schedule(schedule: dict) -> str:
    return json.dumps(schedule, ensure_ascii=False)


def is_day_off(schedule: dict, day: date) -> bool:
    iso = day.isoformat()
    return any(a <= iso <= b for a, b in schedule.get("off") or [])


def working_hours(schedule: dict, day: date) -> tuple[time, time] | None:
    """Часы работы в этот день или None, если врач не принимает."""
    if not schedule or is_day_off(schedule, day):
        return None
    span = schedule["days"].get(str(day.weekday()))
    if not span:
        return None
    return hm(span[0]), hm(span[1])


def grid_slots(schedule: dict, day: date) -> list[datetime]:
    """Все окна дня по сетке врача (без учета записей), кроме обеда."""
    hours = working_hours(schedule, day)
    if not hours:
        return []
    step = timedelta(minutes=schedule["slot"])
    cur = datetime.combine(day, hours[0])
    end = datetime.combine(day, hours[1])
    brk = schedule.get("break")
    b1 = datetime.combine(day, hm(brk[0])) if brk else None
    b2 = datetime.combine(day, hm(brk[1])) if brk else None
    slots = []
    while cur + step <= end:
        if b1 and cur < b2 and cur + step > b1:
            cur = b2          # окно задевает обед: продолжаем после обеда
            continue
        slots.append(cur)
        cur += step
    return slots


def overlaps(start: datetime, minutes: int, busy: list[tuple[datetime, int]]) -> bool:
    end = start + timedelta(minutes=minutes)
    return any(b_start < end and b_start + timedelta(minutes=b_min) > start
               for b_start, b_min in busy)


def free_slots(schedule: dict, day: date, busy: list[tuple[datetime, int]],
               not_before: datetime | None = None) -> list[datetime]:
    """Свободные окна дня: по сетке, без занятых и без уже прошедших."""
    minutes = schedule["slot"]
    return [s for s in grid_slots(schedule, day)
            if (not_before is None or s >= not_before) and not overlaps(s, minutes, busy)]


# --- Работа с базой. conn: открытое соединение (psycopg2 или sqlite3) ---
def _busy_on_day(cur, ph: str, doctor_id: int, day: date) -> list[tuple[datetime, int]]:
    statuses = ", ".join(f"'{s}'" for s in BUSY_STATUSES)
    cur.execute(
        f"SELECT start_at, minutes FROM appointments WHERE doctor_id = {ph} "
        f"AND start_at >= {ph} AND start_at < {ph} AND status IN ({statuses})",
        (doctor_id, day.isoformat(), (day + timedelta(days=1)).isoformat()),
    )
    return [(from_str(s), int(m)) for s, m in cur.fetchall()]


def busy_on_day(conn, is_pg: bool, doctor_id: int, day: date) -> list[tuple[datetime, int]]:
    cur = conn.cursor()
    try:
        return _busy_on_day(cur, "%s" if is_pg else "?", doctor_id, day)
    finally:
        cur.close()


def book(conn, is_pg: bool, doctor_id: int, patient_id: int, start: datetime, minutes: int,
         created_by: str, note: str = "") -> int:
    """Создать запись. Если время уже занято (даже другим человеком секунду назад),
    бросает BookingError и ничего не записывает. Возвращает id записи."""
    ph = "%s" if is_pg else "?"
    cur = conn.cursor()
    try:
        # Пока один человек записывается к врачу, второй ждет: так два
        # пациента не займут одно окно одновременно.
        if is_pg:
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (7301, int(doctor_id)))
        else:
            cur.execute("BEGIN IMMEDIATE")
        if overlaps(start, minutes, _busy_on_day(cur, ph, doctor_id, start.date())):
            raise BookingError("Это время уже занято. Выберите другое окно.")
        values = (int(doctor_id), int(patient_id), to_str(start), int(minutes), BOOKED,
                  (note or "").strip()[:300], created_by, to_str(now_local()))
        sql = ("INSERT INTO appointments (doctor_id, patient_id, start_at, minutes, status, "
               f"note, created_by, created) VALUES ({', '.join([ph] * len(values))})")
        if is_pg:
            cur.execute(sql + " RETURNING id", values)
            appt_id = int(cur.fetchone()[0])
        else:
            cur.execute(sql, values)
            appt_id = int(cur.lastrowid)
        conn.commit()
        return appt_id
    except BookingError:
        conn.rollback()
        raise
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        # Сработала защита в самой базе (уникальный индекс): окно заняли параллельно
        if "unique" in str(e).lower() or "duplicate" in str(e).lower():
            raise BookingError("Это время уже занято. Выберите другое окно.") from e
        raise
    finally:
        cur.close()


# --- Для будущих напоминаний в Telegram ---
def due_reminders(conn, is_pg: bool, hours_ahead: int = 24) -> list[dict]:
    """Записи, которые начнутся в ближайшие hours_ahead часов и о которых еще
    не напоминали. После отправки напоминания вызовите mark_reminded."""
    ph = "%s" if is_pg else "?"
    now = now_local()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT a.id, a.start_at, a.minutes, a.patient_id, c.name, c.phone, "
            "a.doctor_id, d.full_name FROM appointments a "
            "LEFT JOIN patient_cards c ON c.id = a.patient_id "
            "LEFT JOIN doctors d ON d.id = a.doctor_id "
            f"WHERE a.status = '{BOOKED}' AND a.reminded_at IS NULL "
            f"AND a.start_at > {ph} AND a.start_at <= {ph} ORDER BY a.start_at",
            (to_str(now), to_str(now + timedelta(hours=hours_ahead))),
        )
        keys = ("id", "start_at", "minutes", "patient_id", "patient_name", "phone",
                "doctor_id", "doctor_name")
        return [dict(zip(keys, r)) for r in cur.fetchall()]
    finally:
        cur.close()


def mark_reminded(conn, is_pg: bool, appt_id: int) -> None:
    ph = "%s" if is_pg else "?"
    cur = conn.cursor()
    try:
        cur.execute(f"UPDATE appointments SET reminded_at = {ph} WHERE id = {ph}",
                    (to_str(now_local()), int(appt_id)))
        conn.commit()
    finally:
        cur.close()
