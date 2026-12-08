"""Напоминания пациентам в Telegram: привязка к боту, подтверждения, напоминания.

Модуль не зависит от Streamlit. Его используют приложение (app.py: мгновенное
подтверждение записи и отмены, кнопка «Проверить подключение») и скрипт
scripts/telegram_reminders.py, который каждые 10 минут запускает GitHub Actions
(Streamlit Cloud засыпает, поэтому напоминания по времени шлет он).

Как пациент подключается:
  1. В кабинете (или в карточке у врача) есть ссылка вида
     https://t.me/<бот>?start=<одноразовый код>. Пациент открывает ее и
     нажимает «Старт». Код связывает Telegram с карточкой.
  2. Или пациент сам находит бота, нажимает «Старт» и кнопкой «Поделиться
     номером» отправляет свой номер. Если номер совпал с карточкой, она
     подключается. Telegram дает нажать эту кнопку только со своим номером.

  3. При регистрации в личном кабинете пациент тоже нажимает «Поделиться
     номером»: так бот узнает его Telegram и присылает код для входа
     (таблица patient_signups, код отправляет приложение).

Что получает пациент:
  - подтверждение сразу после записи (врачом или самим пациентом);
  - напоминание за день и за 2 часа до приема;
  - сообщение, если запись отменили;
  - раз в N месяцев (по умолчанию 6) приглашение на профосмотр.

Сообщения не дублируются: перед отправкой запись «бронируется» отметкой
в базе (UPDATE ... WHERE отметки еще нет), и только тот, кто ее поставил,
отправляет сообщение. Если отправка не удалась, отметка снимается и
следующий запуск попробует снова.

В логах GitHub Actions (у публичного репозитория их видят все) печатаются
только числа: ни имен, ни телефонов, ни номеров чатов.
"""
from __future__ import annotations

import html
import json
import re
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timedelta

import booking_core as bk

API_URL = "https://api.telegram.org/bot{token}/{method}"
LINK_CODE_DAYS = 7              # сколько дней действует ссылка для подключения
DAY_REMINDER_HOURS = 24         # напоминание за сутки
SOON_REMINDER_HOURS = 2         # и за 2 часа
PROPHY_CHOICES = (0, 3, 6, 12)  # месяцев между приглашениями на профосмотр (0 = выключено)
PROPHY_DEFAULT = 6
PROPHY_SEND_HOURS = (10, 19)    # приглашения на осмотр только днем, с 10:00 до 19:00

# Ключи в таблице clinic_settings
KEY_OFFSET = "tg_update_offset"     # до какого сообщения бот уже все прочитал
KEY_PROPHY = "tg_prophy_months"
KEY_APP_URL = "tg_app_url"          # адрес приложения для ссылки «записаться»

# Новые колонки. Telegram пациента хранится в карточке, отметки об отправке в записи.
CARD_COLUMNS = ("tg_chat_id", "tg_code", "tg_code_until", "tg_linked_at", "tg_prophy_at")
# reminded_at (напоминание за день) уже есть в таблице appointments
APPT_COLUMNS = ("tg_confirm_at", "tg_soon_at", "tg_cancel_at")

BTN_SHARE = "📱 Поделиться номером"
BTN_MY = "📅 Мои записи"


class TelegramError(Exception):
    """Ошибка Telegram. blocked=True: пациент заблокировал бота или удалил чат."""

    def __init__(self, text: str, code: int | None = None):
        super().__init__(text)
        self.code = code
        self.blocked = code in (400, 403) and any(
            w in text.lower() for w in ("blocked", "chat not found", "deactivated",
                                         "kicked", "not enough rights"))


# --- Telegram API (без внешних библиотек) ---
def api(token: str, method: str, params: dict | None = None, timeout: float = 10) -> object:
    """Вызов метода Bot API. Текст ошибки никогда не содержит токен."""
    req = urllib.request.Request(
        API_URL.format(token=token, method=method),
        data=json.dumps(params or {}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except Exception:  # noqa: BLE001
            raise TelegramError(f"Telegram ответил ошибкой {e.code}", e.code) from None
    except Exception:  # noqa: BLE001  нет сети, таймаут
        raise TelegramError("Нет связи с Telegram") from None
    if not body.get("ok"):
        raise TelegramError(str(body.get("description") or "Ошибка Telegram"),
                            body.get("error_code"))
    return body["result"]


def bot_username(token: str) -> str | None:
    """Имя бота (без @) или None, если токен неверный."""
    try:
        return api(token, "getMe").get("username")
    except TelegramError:
        return None


def send(token: str, chat_id: str, text: str, keyboard: dict | None = None) -> None:
    params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": True}
    if keyboard:
        params["reply_markup"] = keyboard
    api(token, "sendMessage", params)


def link_url(username: str, code: str) -> str:
    return f"https://t.me/{username}?start={code}"


def main_keyboard() -> dict:
    return {"keyboard": [[{"text": BTN_MY}]], "resize_keyboard": True}


def share_keyboard() -> dict:
    return {"keyboard": [[{"text": BTN_SHARE, "request_contact": True}]],
            "resize_keyboard": True, "one_time_keyboard": True}


# --- База ---
def _q(conn, is_pg: bool, sql: str, params: tuple = (), fetch: str | None = None):
    """Один запрос с автоматическим commit. Для UPDATE возвращает число строк."""
    cur = conn.cursor()
    try:
        cur.execute(sql.replace("?", "%s") if is_pg else sql, params)
        if fetch == "one":
            result = cur.fetchone()
        elif fetch == "all":
            result = cur.fetchall()
        else:
            result = cur.rowcount
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _table_columns(conn, is_pg: bool, table: str) -> set[str]:
    if is_pg:
        rows = _q(conn, is_pg, "SELECT column_name FROM information_schema.columns "
                  "WHERE table_schema = current_schema() AND table_name = ?", (table,), "all")
        return {r[0] for r in rows}
    return {r[1] for r in _q(conn, is_pg, f"PRAGMA table_info({table})", fetch="all")}


def ensure_schema(conn, is_pg: bool) -> bool:
    """Добавляет колонки для Telegram. False, если таблиц еще нет (приложение
    ни разу не запускалось с этой базой)."""
    for table, cols in (("patient_cards", CARD_COLUMNS), ("appointments", APPT_COLUMNS)):
        have = _table_columns(conn, is_pg, table)
        if not have:
            return False
        for col in cols:
            if col not in have:
                _q(conn, is_pg, f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    return True


def get_settings(conn, is_pg: bool) -> dict:
    rows = _q(conn, is_pg, "SELECT key, value FROM clinic_settings", fetch="all") or []
    return {k: v or "" for k, v in rows}


def set_setting(conn, is_pg: bool, key: str, value: str) -> None:
    _q(conn, is_pg, "INSERT INTO clinic_settings (key, value) VALUES (?, ?) "
       "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))


def prophy_months(settings: dict) -> int:
    try:
        months = int(settings.get(KEY_PROPHY, PROPHY_DEFAULT))
    except (TypeError, ValueError):
        months = PROPHY_DEFAULT
    return months if months in PROPHY_CHOICES else PROPHY_DEFAULT


def _now() -> str:
    return bk.to_str(bk.now_local())


def _parse(text) -> datetime | None:
    try:
        return bk.from_str(str(text))
    except (TypeError, ValueError):
        return None


def phone_tail(phone: str | None) -> str:
    """Последние 9 цифр номера: так +998 90 123-45-67 и 90 123 45 67 совпадут."""
    digits = re.sub(r"\D", "", phone or "")
    return digits[-9:] if len(digits) >= 9 else ""


# --- Привязка карточки к Telegram ---
def card_chat(conn, is_pg: bool, pid: int) -> str | None:
    row = _q(conn, is_pg, "SELECT tg_chat_id FROM patient_cards WHERE id = ?", (pid,), "one")
    return row[0] if row and row[0] else None


def link_code(conn, is_pg: bool, pid: int) -> str:
    """Код для ссылки подключения. Действующий код не меняем, чтобы ссылка,
    которую врач уже отправил пациенту, продолжала работать."""
    row = _q(conn, is_pg, "SELECT tg_code, tg_code_until FROM patient_cards WHERE id = ?",
             (pid,), "one")
    now = bk.now_local()
    if row and row[0] and (_parse(row[1]) or now) > now + timedelta(days=1):
        return row[0]
    code = secrets.token_urlsafe(9)   # 12 символов: буквы, цифры, - и _
    _q(conn, is_pg, "UPDATE patient_cards SET tg_code = ?, tg_code_until = ? WHERE id = ?",
       (code, bk.to_str(now + timedelta(days=LINK_CODE_DAYS)), pid))
    return code


def _link(conn, is_pg: bool, pid: int, chat_id: str) -> None:
    now = _now()
    _q(conn, is_pg, "UPDATE patient_cards SET tg_chat_id = ?, tg_linked_at = ?, tg_code = NULL, "
       "tg_code_until = NULL WHERE id = ?", (chat_id, now, pid))
    # О будущих записях пациент узнает из ответа бота, отдельные подтверждения не нужны
    _q(conn, is_pg, "UPDATE appointments SET tg_confirm_at = ? WHERE patient_id = ? "
       "AND status = ? AND start_at > ? AND tg_confirm_at IS NULL",
       (now, pid, bk.BOOKED, now))


def link_chat(conn, is_pg: bool, pid: int, chat_id: str) -> None:
    """Подключить карточку к чату (телефон уже подтвержден кодом из этого чата)."""
    _link(conn, is_pg, pid, chat_id)


def _signups_by_phone(conn, is_pg: bool, tail: str) -> list[int]:
    """Заявки на регистрацию с этим номером (таблицу создает приложение)."""
    if not tail or not _table_columns(conn, is_pg, "patient_signups"):
        return []
    rows = _q(conn, is_pg, "SELECT id FROM patient_signups WHERE phone_tail = ?", (tail,), "all")
    return [int(r[0]) for r in rows or []]


def unlink(conn, is_pg: bool, pid: int) -> None:
    _q(conn, is_pg, "UPDATE patient_cards SET tg_chat_id = NULL, tg_linked_at = NULL "
       "WHERE id = ?", (pid,))


def _unlink_chat(conn, is_pg: bool, chat_id: str) -> int:
    return _q(conn, is_pg, "UPDATE patient_cards SET tg_chat_id = NULL, tg_linked_at = NULL "
              "WHERE tg_chat_id = ?", (chat_id,))


# --- Тексты сообщений ---
def _e(text) -> str:
    return html.escape(str(text or ""))


def _clinic_lines(settings: dict) -> str:
    parts = []
    if settings.get("name"):
        place = _e(settings["name"])
        if settings.get("address"):
            place += f", {_e(settings['address'])}"
        parts.append(f"🏥 {place}")
    elif settings.get("address"):
        parts.append(f"🏥 {_e(settings['address'])}")
    if settings.get("phone"):
        parts.append(f"☎️ {_e(settings['phone'])}")
    return "\n".join(parts)


def _when(start: datetime, today: datetime | None = None) -> str:
    today = (today or bk.now_local()).date()
    if start.date() == today:
        day = "сегодня"
    elif start.date() == today + timedelta(days=1):
        day = "завтра"
    else:
        day = bk.WEEKDAYS_FULL[start.weekday()].lower()
    return f"{day}, {start:%d.%m.%Y} в {start:%H:%M}"


def _appt_block(a: dict) -> str:
    lines = [f"👤 {_e(a['patient_name'])}",
             f"📅 <b>{_e(_when(bk.from_str(a['start_at'])))}</b>"]
    if a.get("doctor_name"):
        lines.append(f"🩺 Врач: {_e(a['doctor_name'])}")
    return "\n".join(lines)


def _cancel_hint(settings: dict) -> str:
    url = settings.get(KEY_APP_URL, "").strip()
    hint = "Если планы изменились, отмените запись заранее"
    if url:
        hint += f" в личном кабинете: {_e(url)}"
    if settings.get("phone"):
        hint += (" или" if url else "") + f" по телефону {_e(settings['phone'])}"
    return hint + "."


def appointment_text(kind: str, a: dict, settings: dict) -> str:
    clinic = _clinic_lines(settings)
    tail = f"\n{clinic}" if clinic else ""
    if kind == "confirm":
        return (f"✅ <b>Вы записаны на прием</b>\n\n{_appt_block(a)}{tail}\n\n"
                f"{_cancel_hint(settings)} Мы напомним о приеме за день и за 2 часа.")
    if kind == "day":
        return (f"⏰ <b>Напоминаем о приеме у стоматолога</b>\n\n{_appt_block(a)}{tail}\n\n"
                f"{_cancel_hint(settings)}")
    if kind == "soon":
        return (f"⏰ <b>Скоро прием у стоматолога</b>\n\n{_appt_block(a)}{tail}\n\n"
                "Пожалуйста, приходите за 5–10 минут до начала.")
    if kind == "cancel":
        url = settings.get(KEY_APP_URL, "").strip()
        again = "Записаться снова можно"
        again += f" в личном кабинете: {_e(url)}" if url else ""
        again += (" или" if url and settings.get("phone") else "")
        again += f" по телефону {_e(settings['phone'])}" if settings.get("phone") else ""
        if not url and not settings.get("phone"):
            again = "Чтобы записаться снова, свяжитесь с клиникой"
        return f"🚫 <b>Запись отменена</b>\n\n{_appt_block(a)}{tail}\n\n{again}."
    raise ValueError(kind)


def prophy_text(name: str, months: int, settings: dict) -> str:
    url = settings.get(KEY_APP_URL, "").strip()
    how = []
    if url:
        how.append(f"в личном кабинете: {_e(url)}")
    if settings.get("phone"):
        how.append(f"по телефону {_e(settings['phone'])}")
    book = ("Записаться можно " + " или ".join(how) + ".") if how else \
        "Чтобы записаться, свяжитесь с клиникой."
    clinic = _clinic_lines(settings)
    return (f"🦷 <b>{_e(name)}, пора на профилактический осмотр</b>\n\n"
            f"С последнего визита прошло больше {months} мес. Стоматологи советуют "
            "проверять зубы и делать профессиональную чистку регулярно: так проблемы "
            "находят рано, а лечение проще и дешевле.\n\n"
            f"{book}" + (f"\n{clinic}" if clinic else ""))


# --- Записи ---
_APPT_SELECT = (
    "SELECT a.id, a.start_at, a.status, a.created, a.patient_id, c.name, c.tg_chat_id, "
    "d.full_name FROM appointments a "
    "JOIN patient_cards c ON c.id = a.patient_id "
    "LEFT JOIN doctors d ON d.id = a.doctor_id "
)
_APPT_KEYS = ("id", "start_at", "status", "created", "patient_id", "patient_name", "chat_id",
              "doctor_name")
# Отметка, которая ставится перед отправкой каждого вида сообщения
KIND_COLUMN = {"confirm": "tg_confirm_at", "day": "reminded_at", "soon": "tg_soon_at",
               "cancel": "tg_cancel_at"}


def _appts(conn, is_pg: bool, where: str, params: tuple) -> list[dict]:
    rows = _q(conn, is_pg, _APPT_SELECT + "WHERE c.tg_chat_id IS NOT NULL AND " + where +
              " ORDER BY a.start_at", params, "all") or []
    return [dict(zip(_APPT_KEYS, r)) for r in rows]


def _claim(conn, is_pg: bool, appt_id: int, kind: str) -> bool:
    col = KIND_COLUMN[kind]
    return _q(conn, is_pg, f"UPDATE appointments SET {col} = ? WHERE id = ? AND {col} IS NULL",
              (_now(), appt_id)) == 1


def _release(conn, is_pg: bool, appt_id: int, kind: str) -> None:
    _q(conn, is_pg, f"UPDATE appointments SET {KIND_COLUMN[kind]} = NULL WHERE id = ?",
       (appt_id,))


def _deliver(conn, is_pg: bool, token: str, a: dict, kind: str, settings: dict,
             stats: dict) -> None:
    """Отправить одно сообщение о записи, если его еще никто не отправил."""
    if not _claim(conn, is_pg, a["id"], kind):
        return
    try:
        send(token, a["chat_id"], appointment_text(kind, a, settings))
        stats["sent"] += 1
    except TelegramError as e:
        if e.blocked:
            _unlink_chat(conn, is_pg, a["chat_id"])   # пациент удалил бота: больше не пишем
            stats["blocked"] += 1
        else:
            _release(conn, is_pg, a["id"], kind)      # попробуем при следующем запуске
            stats["errors"] += 1


def _skip(conn, is_pg: bool, a: dict, kind: str) -> None:
    """Отметить напоминание как ненужное (например, запись сделана только что)."""
    _claim(conn, is_pg, a["id"], kind)


def notify_appointment(conn, is_pg: bool, token: str, appt_id: int) -> dict:
    """Сразу после записи или отмены: подтверждение или сообщение об отмене."""
    stats = {"sent": 0, "blocked": 0, "errors": 0}
    found = _appts(conn, is_pg, "a.id = ?", (appt_id,))
    if not found:
        return stats      # пациент не подключил Telegram
    a, settings = found[0], get_settings(conn, is_pg)
    now = _now()
    if a["status"] == bk.BOOKED and a["start_at"] > now:
        _deliver(conn, is_pg, token, a, "confirm", settings, stats)
    elif a["status"] == bk.CANCELLED and a["start_at"] > now and _was_confirmed(conn, is_pg,
                                                                                  appt_id):
        _deliver(conn, is_pg, token, a, "cancel", settings, stats)
    return stats


def _was_confirmed(conn, is_pg: bool, appt_id: int) -> bool:
    row = _q(conn, is_pg, "SELECT tg_confirm_at FROM appointments WHERE id = ?",
             (appt_id,), "one")
    return bool(row and row[0])


def send_due(conn, is_pg: bool, token: str) -> dict:
    """Все сообщения, которым пора уйти. Запускается по расписанию (GitHub Actions)."""
    stats = {"sent": 0, "blocked": 0, "errors": 0, "skipped": 0}
    settings = get_settings(conn, is_pg)
    now = bk.now_local()
    now_s = bk.to_str(now)

    # 1. Подтверждения, которые не ушли сразу (например, не было связи)
    for a in _appts(conn, is_pg, "a.status = ? AND a.start_at > ? AND a.tg_confirm_at IS NULL",
                    (bk.BOOKED, now_s)):
        _deliver(conn, is_pg, token, a, "confirm", settings, stats)

    # 2. Отмены. Сообщаем только о записях, о которых пациент знал из Telegram.
    for a in _appts(conn, is_pg, "a.status = ? AND a.start_at > ? AND a.tg_cancel_at IS NULL "
                    "AND a.tg_confirm_at IS NOT NULL", (bk.CANCELLED, now_s)):
        _deliver(conn, is_pg, token, a, "cancel", settings, stats)

    # 3. За день. Не нужно, если запись сделана меньше 12 часов назад (подтверждение
    #    только что пришло) или до приема меньше 3 часов (тогда хватит напоминания за 2 ч).
    day_end = bk.to_str(now + timedelta(hours=DAY_REMINDER_HOURS))
    for a in _appts(conn, is_pg, "a.status = ? AND a.start_at > ? AND a.start_at <= ? "
                    "AND a.reminded_at IS NULL", (bk.BOOKED, now_s, day_end)):
        start, created = bk.from_str(a["start_at"]), _parse(a["created"]) or now
        if now - created < timedelta(hours=12) or start - now <= timedelta(hours=3):
            _skip(conn, is_pg, a, "day")
            stats["skipped"] += 1
        else:
            _deliver(conn, is_pg, token, a, "day", settings, stats)

    # 4. За 2 часа. Не нужно, если пациент записался меньше часа назад.
    soon_end = bk.to_str(now + timedelta(hours=SOON_REMINDER_HOURS))
    for a in _appts(conn, is_pg, "a.status = ? AND a.start_at > ? AND a.start_at <= ? "
                    "AND a.tg_soon_at IS NULL", (bk.BOOKED, now_s, soon_end)):
        created = _parse(a["created"]) or now
        if now - created < timedelta(hours=1):
            _skip(conn, is_pg, a, "soon")
            stats["skipped"] += 1
        else:
            _deliver(conn, is_pg, token, a, "soon", settings, stats)

    # 5. Профосмотр раз в N месяцев, только днем
    months = prophy_months(settings)
    if months and PROPHY_SEND_HOURS[0] <= now.hour < PROPHY_SEND_HOURS[1]:
        _send_prophylaxis(conn, is_pg, token, settings, months, now, stats)
    return stats


def _send_prophylaxis(conn, is_pg: bool, token: str, settings: dict, months: int,
                      now: datetime, stats: dict) -> None:
    """Приглашение на осмотр, если с последнего визита (и последнего приглашения)
    прошло N месяцев и пациент еще никуда не записан."""
    rows = _q(conn, is_pg,
              "SELECT c.id, c.name, c.tg_chat_id, c.tg_prophy_at, "
              "(SELECT MAX(a.start_at) FROM appointments a WHERE a.patient_id = c.id "
              " AND a.status = ?), "
              "(SELECT MAX(v.date) FROM patients v WHERE v.patient_id = c.id), "
              "(SELECT COUNT(*) FROM appointments b WHERE b.patient_id = c.id "
              " AND b.status = ? AND b.start_at > ?) "
              "FROM patient_cards c WHERE c.tg_chat_id IS NOT NULL",
              (bk.DONE, bk.BOOKED, bk.to_str(now)), "all") or []
    period = timedelta(days=round(months * 30.44))
    for pid, name, chat_id, prophy_at, last_done, last_visit, upcoming in rows:
        if upcoming:
            continue
        marks = [d for d in (_parse(last_done), _parse(last_visit), _parse(prophy_at)) if d]
        if not (_parse(last_done) or _parse(last_visit)):
            continue      # пациент еще ни разу не был на приеме
        if now - max(marks) < period:
            continue
        claimed = _q(conn, is_pg, "UPDATE patient_cards SET tg_prophy_at = ? WHERE id = ? AND "
                     "(tg_prophy_at IS NULL OR tg_prophy_at = ?)",
                     (bk.to_str(now), pid, prophy_at)) == 1
        if not claimed:
            continue
        try:
            send(token, chat_id, prophy_text(name, months, settings))
            stats["sent"] += 1
        except TelegramError as e:
            if e.blocked:
                _unlink_chat(conn, is_pg, chat_id)
                stats["blocked"] += 1
            else:
                _q(conn, is_pg, "UPDATE patient_cards SET tg_prophy_at = ? WHERE id = ?",
                   (prophy_at, pid))
                stats["errors"] += 1


# --- Входящие сообщения боту ---
def _try_lock(conn, is_pg: bool) -> bool:
    """Читать сообщения бота должен кто-то один (приложение или GitHub Actions),
    иначе пациент получит два одинаковых ответа."""
    if not is_pg:
        return True
    return bool(_q(conn, is_pg, "SELECT pg_try_advisory_lock(7302, 1)", fetch="one")[0])


def _unlock(conn, is_pg: bool) -> None:
    if is_pg:
        _q(conn, is_pg, "SELECT pg_advisory_unlock(7302, 1)", fetch="one")


def process_updates(conn, is_pg: bool, token: str) -> int | None:
    """Прочитать новые сообщения боту и ответить. Возвращает число сообщений
    или None, если их сейчас читает кто-то другой."""
    if not _try_lock(conn, is_pg):
        return None
    try:
        settings = get_settings(conn, is_pg)
        try:
            offset = int(settings.get(KEY_OFFSET) or 0)
        except ValueError:
            offset = 0
        updates = api(token, "getUpdates", {"offset": offset, "timeout": 0, "limit": 100,
                                            "allowed_updates": ["message"]}, timeout=15)
        for upd in updates:
            try:
                _handle_message(conn, is_pg, token, upd.get("message") or {}, settings)
            except TelegramError:
                pass      # не смогли ответить одному пациенту: остальных обрабатываем
            set_setting(conn, is_pg, KEY_OFFSET, str(int(upd["update_id"]) + 1))
        return len(updates)
    finally:
        _unlock(conn, is_pg)


def _patients_of_chat(conn, is_pg: bool, chat_id: str) -> list[tuple[int, str]]:
    return _q(conn, is_pg, "SELECT id, name FROM patient_cards WHERE tg_chat_id = ? "
              "ORDER BY id", (chat_id,), "all") or []


def _upcoming_text(conn, is_pg: bool, chat_id: str) -> str:
    rows = _appts(conn, is_pg, "c.tg_chat_id = ? AND a.status = ? AND a.start_at > ?",
                  (chat_id, bk.BOOKED, _now()))
    if not rows:
        return "Будущих записей сейчас нет."
    return "Ваши записи:\n\n" + "\n\n".join(_appt_block(a) for a in rows[:10])


def _welcome(conn, is_pg: bool, chat_id: str, names: list[str], settings: dict) -> str:
    who = ", ".join(_e(n) for n in names)
    clinic = settings.get("name")
    head = f"✅ <b>Готово! Telegram подключен</b>\n\nПациент: {who}"
    if clinic:
        head += f"\nКлиника: {_e(clinic)}"
    return (head + "\n\nМы пришлем подтверждение записи, напоминание за день и за 2 часа "
            "до приема и сообщим, если запись отменят.\n\n" + _upcoming_text(conn, is_pg, chat_id)
            + "\n\nОтключить напоминания: команда /stop")


def _handle_message(conn, is_pg: bool, token: str, msg: dict, settings: dict) -> None:
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    chat_id = str(chat["id"])
    text = (msg.get("text") or "").strip()
    contact = msg.get("contact")
    clinic_phone = settings.get("phone", "").strip()
    ask_doctor = ("Попросите в клинике ссылку для подключения"
                  + (f" (телефон {_e(clinic_phone)})" if clinic_phone else "") + ".")

    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        code = parts[1].strip() if len(parts) > 1 else ""
        if code:
            row = _q(conn, is_pg, "SELECT id, name, tg_code_until FROM patient_cards "
                     "WHERE tg_code = ?", (code,), "one")
            until = _parse(row[2]) if row else None
            if row and until and until > bk.now_local():
                _link(conn, is_pg, int(row[0]), chat_id)
                send(token, chat_id, _welcome(conn, is_pg, chat_id, [row[1]], settings),
                     main_keyboard())
            else:
                send(token, chat_id, "Эта ссылка устарела или уже использована. Откройте "
                     "новую ссылку в личном кабинете или нажмите кнопку ниже, чтобы "
                     "подключиться по номеру телефона.", share_keyboard())
            return
        linked = _patients_of_chat(conn, is_pg, chat_id)
        if linked:
            send(token, chat_id, "Telegram уже подключен.\n\n"
                 + _upcoming_text(conn, is_pg, chat_id), main_keyboard())
        else:
            send(token, chat_id, "👋 Здравствуйте! Это бот стоматологической клиники"
                 + (f" «{_e(settings['name'])}»" if settings.get("name") else "")
                 + ". Он напоминает о записях к врачу.\n\nЧтобы подключиться, нажмите "
                 f"кнопку «{BTN_SHARE}» внизу. Номер должен совпадать с номером "
                 "в вашей карточке в клинике или с номером, который вы указали при "
                 "регистрации в личном кабинете.", share_keyboard())
        return

    if contact:
        if contact.get("user_id") != (msg.get("from") or {}).get("id"):
            send(token, chat_id, f"Отправьте, пожалуйста, свой номер кнопкой «{BTN_SHARE}».",
                 share_keyboard())
            return
        tail = phone_tail(contact.get("phone_number"))
        cards = [(pid, name) for pid, name, phone in
                 _q(conn, is_pg, "SELECT id, name, phone FROM patient_cards", fetch="all") or []
                 if tail and phone_tail(phone) == tail]
        signups = _signups_by_phone(conn, is_pg, tail)
        for sid in signups:
            _q(conn, is_pg, "UPDATE patient_signups SET chat_id = ? WHERE id = ?", (chat_id, sid))
        back = ("\n\n🔐 Входите или регистрируетесь в личном кабинете? Вернитесь на сайт "
                "и нажмите «Получить код».")
        if not cards:
            if signups:
                send(token, chat_id, "✅ <b>Номер подтвержден</b>" + back,
                     {"remove_keyboard": True})
                return
            send(token, chat_id, "Не нашли карточку с этим номером. Возможно, в клинике "
                 f"записан другой номер. {ask_doctor}\n\nЕсли вы регистрируетесь в личном "
                 "кабинете, сначала заполните там анкету с этим номером телефона.",
                 {"remove_keyboard": True})
            return
        for pid, _ in cards:
            _link(conn, is_pg, int(pid), chat_id)
        send(token, chat_id, _welcome(conn, is_pg, chat_id, [n for _, n in cards], settings)
             + back, main_keyboard())
        return

    if text.startswith("/stop"):
        if _unlink_chat(conn, is_pg, chat_id):
            send(token, chat_id, "Напоминания отключены. Чтобы снова их получать, "
                 "нажмите /start.", {"remove_keyboard": True})
        else:
            send(token, chat_id, "Напоминания и так не подключены.", {"remove_keyboard": True})
        return

    if _patients_of_chat(conn, is_pg, chat_id):
        if text == BTN_MY or text.startswith("/my"):
            send(token, chat_id, _upcoming_text(conn, is_pg, chat_id), main_keyboard())
            return
        url = settings.get(KEY_APP_URL, "").strip()
        send(token, chat_id, "Я умею только напоминать о записях и не читаю сообщения. "
             "По вопросам звоните в клинику"
             + (f": {_e(clinic_phone)}" if clinic_phone else "")
             + (f"\nЛичный кабинет: {_e(url)}" if url else "")
             + f"\n\nКнопка «{BTN_MY}» покажет ваши записи, /stop отключит напоминания.",
             main_keyboard())
    else:
        send(token, chat_id, "Telegram еще не подключен. Нажмите кнопку "
             f"«{BTN_SHARE}» внизу. {ask_doctor}", share_keyboard())
