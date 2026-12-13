"""StomaAI PRO: облачный ИИ-ассистент стоматолога (Streamlit + Google Gemini).

Запуск локально:
    pip install -r requirements.txt
    streamlit run app.py

Ключ API и данные первого администратора хранятся в .streamlit/secrets.toml
(см. secrets.toml.example) или в переменных окружения.
"""

import base64
import csv
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st
from fpdf import FPDF
from fpdf.fonts import FontFace
from google import genai
from google.genai import types
from PIL import Image

import backup_core
import booking_core as bk
import mobile_ui
import payment_core as pay
import plan_core as plan
import stats_core as stats
import telegram_core as tg
import xray_core as xr

# --- 0. НАСТРОЙКИ СТРАНИЦЫ (должно быть первым вызовом st.*) ---
st.set_page_config(page_title="StomaAI PRO", page_icon="🦷", layout="wide")

BASE_DIR = Path(__file__).parent
DB_PATH = os.environ.get("STOMA_DB_PATH", str(BASE_DIR / "stoma_records.db"))
MAX_IMAGE_SIDE = 2048          # px: большие снимки ужимаем перед отправкой
MAX_UPLOAD_MB = 15


def get_setting(name: str, default: str | None = None) -> str | None:
    """Сначала st.secrets, потом переменные окружения."""
    try:
        if name in st.secrets:
            return str(st.secrets[name])
    except Exception:  # secrets.toml отсутствует
        pass
    return os.environ.get(name, default)


# --- 1. КОНФИГУРАЦИЯ API ---
API_KEY = get_setting("GEMINI_API_KEY")

# Онлайн-оплата (необязательно). Ключи, которыми Payme и Click подтверждают оплату,
# хранятся в секретах функции Supabase, а не здесь: приложению нужны только номера
# кассы для ссылки на оплату.
PAYME_MERCHANT_ID = (get_setting("PAYME_MERCHANT_ID") or "").strip()
PAYME_TEST = (get_setting("PAYME_TEST") or "").strip().lower() in ("1", "true", "yes", "да")
CLICK_SERVICE_ID = (get_setting("CLICK_SERVICE_ID") or "").strip()
CLICK_MERCHANT_ID = (get_setting("CLICK_MERCHANT_ID") or "").strip()
MODEL_NAME = get_setting("GEMINI_MODEL", "gemini-2.5-flash")

# --- 2. ТОТ САМЫЙ ЗОЛОТОЙ ПРОМПТ (НЕПРИКОСНОВЕННЫЙ) ---
ULTRA_PROMPT = """
ТЫ — СУПЕР-ИНТЕЛЛЕКТУАЛЬНЫЙ АВТОНОМНЫЙ ДИАГНОСТ «StomaAI PRO».
Твой уровень компетенции соответствует консилиуму профессоров мирового уровня.

ТВОИ ОБЛАСТИ АНАЛИЗА:
1. ТЕРАПИЯ/ЭНДОДОНТИЯ: Дифдиагноз кариеса, пульпита, периодонтита. Оценка КЛКТ (MB2 каналы, апикальные изменения).
2. ПАРОДОНТОЛОГИЯ: Классификация по AAP, оценка глубины карманов, рецессий.
3. ОРТОПЕДИЯ/ГНАТОЛОГИЯ: Расчет окклюзионных кривых (Шпее, Уилсона), диагностика ВНЧС, бруксизма.
4. ОРТОДОНТИЯ: Цифровое планирование (VTO/STP), расчет ТРГ, анализ дефицита места.
5. ИМПЛАНТОЛОГИЯ/ЧЛХ: Оценка объема кости (HU), навигационные шаблоны, синус-лифтинг.
6. ГАСТРО-СТОМАТОЛОГИЯ: Влияние ГЭРБ (рефлюкс), кислотности и микробиома ЖКТ на зубы.
7. ГИНЕКО-СТОМАТОЛОГИЯ: Влияние гормонального фона на ткани пародонта (гингивит беременных, менопаузальный стоматит), связь хронических очагов инфекции в полости рта с рисками в гинекологии и акушерстве.
8. ФАРМАКОЛОГИЯ/ФАРМАЦИЯ В СТОМАТОЛОГИИ: Подбор антисептиков, антибиотиков, НПВП. Анализ взаимодействия лекарственных средств, выбор анестетиков с учетом соматического статуса, расчет дозировок и рецептурные рекомендации.

ТВОЙ АЛГОРИТМ ОТВЕТА (Строгий протокол):
- ДИАГНОЗ: Постановка по МКБ-10.
- КЛИНИЧЕСКИЙ РАЗБОР: Патогенез и причины.
- КОМПЛЕКСНЫЙ ПЛАН ЛЕЧЕНИЯ:
    * I Фаза: Устранение острой боли/воспаления.
    * II Фаза: Санация (гигиена, лечение кариеса, эндодонтия).
    * III Фаза: Реконструкция (ортодонтия, имплантация, ортопедия).
    * IV Фаза: Профилактика.
- ПРОГНОЗ И РИСКИ: Вероятность успеха.

СТИЛЬ: Строгий, медицинский, экспертный. Отвечай моментально на языке пользователя.

ДОПОЛНИТЕЛЬНОЕ ПРАВИЛО ПО ЛЕКАРСТВАМ:
При упоминании медикаментов всегда пиши: "⚠️ ВНИМАНИЕ: Данная схема медикаментозного лечения является ознакомительной. ПРИМЕНЕНИЕ ЛЮБЫХ ПРЕПАРАТОВ ВОЗМОЖНО ТОЛЬКО ПОСЛЕ ОЧНОЙ КОНСУЛЬТАЦИИ И НАЗНАЧЕНИЯ ВАШИМ ЛЕЧАЩИМ ВРАЧОМ."
"""

# Правила честности дописываются к «золотому» промпту, сам его текст не меняется.
# Без них модель склонна уверенно писать то, чего не видит на снимке
# (исследования 2025–2026: универсальные модели почти не видят кариес и
# периапикальные очаги на ОПТГ и выдумывают находки в отчетах).
SAFETY_ADDENDUM = """
ПРАВИЛА ЧЕСТНОСТИ (важнее стиля ответа):
- Ты помощник врача, а не замена ему. Диагноз по МКБ-10 пиши как ПРЕДВАРИТЕЛЬНЫЙ
  и дай 1–3 варианта дифференциальной диагностики, если они реальны.
- Опирайся только на то, что есть в данных случая и действительно видно на снимке.
  Не придумывай находки, размеры, цифры (HU, углы, глубину карманов, параметры ТРГ),
  если их нельзя получить из переданных данных. По одному 2D-снимку или одному
  срезу КЛКТ объем кости, плотность и цефалометрию не рассчитывай: так и напиши.
- Отдельно укажи, чего не хватает для уверенного вывода (осмотр, зондирование,
  ЭОД, прицельный снимок, КЛКТ, анализы) и насколько ты уверен: высоко, средне, низко.
- Мелкий и контактный кариес, начальные периапикальные изменения и потерю кости
  ИИ на снимке часто пропускает. Не пиши «патологии нет»: пиши «явных изменений
  не видно» и что стоит проверить врачу.
- Дозировки называй только с учетом возраста, веса, беременности и анамнеза.
  Если этих данных нет, не называй дозу, а напиши, что нужно уточнить.
"""


# --- 4. БАЗА ДАННЫХ ---
# Если в Secrets задан DATABASE_URL (облачная Postgres, например Supabase),
# записи хранятся там и не пропадают при перезапуске Streamlit Cloud.
# Без DATABASE_URL используется локальный файл SQLite (удобно для теста на ПК).
DATABASE_URL = get_setting("DATABASE_URL")
USE_PG = bool(DATABASE_URL)
PH = "%s" if USE_PG else "?"   # плейсхолдер параметров в SQL

if USE_PG:
    import psycopg2


def db_connect():
    if USE_PG:
        # Шифрованное соединение по умолчанию (если в ссылке не указано иное)
        extra = {} if "sslmode=" in DATABASE_URL else {"sslmode": "require"}
        return psycopg2.connect(DATABASE_URL, connect_timeout=10, **extra)
    return sqlite3.connect(DB_PATH, timeout=10)


def _run(sql: str, params: tuple = (), fetch: str | None = None, commit: bool = False):
    """Выполнить один запрос и сразу закрыть соединение."""
    with closing(db_connect()) as conn:
        cur = conn.cursor()
        try:
            cur.execute(sql.replace("?", PH), params)
            result = None
            if fetch == "one":
                result = cur.fetchone()
            elif fetch == "all":
                result = cur.fetchall()
            if commit:
                conn.commit()
            return result
        finally:
            cur.close()


def _run_batch(statements: list[tuple[str, tuple]]) -> None:
    """Несколько запросов одной транзакцией и одним соединением (быстрее для Supabase)."""
    if not statements:
        return
    with closing(db_connect()) as conn:
        cur = conn.cursor()
        try:
            for sql, params in statements:
                cur.execute(sql.replace("?", PH), params)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()


# Кабинет пациента: логин (цифры телефона), хэш пароля, доступ открыт/закрыт
# (portal_login и portal_hash остались от входа по паролю и сейчас не используются)
PORTAL_COLUMNS = (("portal_login", "TEXT"), ("portal_hash", "TEXT"),
                  ("portal_active", "INTEGER DEFAULT 0"))
# Врачи: специальность и телефон из заявки, pending = 1 пока админ не одобрил заявку
DOCTOR_COLUMNS = (("specialty", "TEXT"), ("phone", "TEXT"), ("pending", "INTEGER DEFAULT 0"))


@st.cache_resource(show_spinner=False)
def init_db() -> None:
    """Создает таблицы и переносит старые записи один раз за запуск сервера.

    Таблица `patients` исторически хранит ПРИЕМЫ (одна строка = один анализ ИИ),
    имя не меняем, чтобы не потерять данные. Карточки пациентов лежат
    в `patient_cards`, прием ссылается на карточку через `patient_id`.
    """
    id_col = "BIGSERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    _run(
        f"""CREATE TABLE IF NOT EXISTS patients (
               id {id_col},
               name TEXT NOT NULL,
               date TEXT NOT NULL,
               complaint TEXT,
               analysis TEXT NOT NULL
           )""",
        commit=True,
    )
    _run(
        f"""CREATE TABLE IF NOT EXISTS patient_cards (
               id {id_col},
               name TEXT NOT NULL,
               birth_year INTEGER,
               phone TEXT,
               anamnesis TEXT,
               notes TEXT,
               dental_formula TEXT,
               created TEXT NOT NULL
           )""",
        commit=True,
    )
    # Учетные записи врачей. Пароль хранится только в виде хэша (PBKDF2).
    _run(
        f"""CREATE TABLE IF NOT EXISTS doctors (
               id {id_col},
               username TEXT NOT NULL UNIQUE,
               full_name TEXT NOT NULL,
               password_hash TEXT NOT NULL,
               is_admin INTEGER NOT NULL DEFAULT 0,
               active INTEGER NOT NULL DEFAULT 1,
               created TEXT NOT NULL
           )""",
        commit=True,
    )
    # Настройки клиники для PDF-протокола: название, адрес, телефон, логотип
    _run("CREATE TABLE IF NOT EXISTS clinic_settings (key TEXT PRIMARY KEY, value TEXT)",
         commit=True)
    # Чат врача с ИИ по визиту: вопросы врача (role=user) и ответы ИИ (role=model)
    _run(
        f"""CREATE TABLE IF NOT EXISTS visit_chat (
               id {id_col},
               visit_id BIGINT NOT NULL,
               role TEXT NOT NULL,
               text TEXT NOT NULL,
               created TEXT NOT NULL
           )""",
        commit=True,
    )
    # Журнал действий: кто, когда и что сделал. Имена врача и пациента
    # копируются в запись, чтобы журнал был понятен и после удаления карточки.
    _run(
        f"""CREATE TABLE IF NOT EXISTS audit_log (
               id {id_col},
               created TEXT NOT NULL,
               doctor_id BIGINT,
               doctor_name TEXT,
               action TEXT NOT NULL,
               patient_id BIGINT,
               patient_name TEXT,
               details TEXT
           )""",
        commit=True,
    )
    # Запись на прием: расписание врача (одна строка на врача, JSON)
    _run(
        """CREATE TABLE IF NOT EXISTS doctor_schedule (
               doctor_id BIGINT PRIMARY KEY,
               schedule TEXT NOT NULL,
               updated TEXT NOT NULL
           )""",
        commit=True,
    )
    # Записи на прием. start_at: "ГГГГ-ММ-ДД ЧЧ:ММ" по Ташкенту.
    # reminded_at: когда отправили напоминание (для будущего бота Telegram).
    _run(
        f"""CREATE TABLE IF NOT EXISTS appointments (
               id {id_col},
               doctor_id BIGINT NOT NULL,
               patient_id BIGINT NOT NULL,
               start_at TEXT NOT NULL,
               minutes INTEGER NOT NULL,
               status TEXT NOT NULL,
               note TEXT,
               created_by TEXT,
               created TEXT NOT NULL,
               changed TEXT,
               reminded_at TEXT
           )""",
        commit=True,
    )
    # Регистрация пациента: заявка живет, пока он не подтвердит телефон кодом.
    # chat_id появляется, когда пациент поделился номером с ботом Telegram.
    _run(
        f"""CREATE TABLE IF NOT EXISTS patient_signups (
               id {id_col},
               phone_tail TEXT NOT NULL,
               phone TEXT NOT NULL,
               name TEXT NOT NULL,
               birth_year INTEGER,
               doctor_id BIGINT NOT NULL,
               chat_id TEXT,
               created TEXT NOT NULL
           )""",
        commit=True,
    )
    # Одноразовые коды входа пациента (из Telegram или выданные врачом).
    # Сам код не храним, только хэш. Время: секунды Unix.
    _run(
        """CREATE TABLE IF NOT EXISTS patient_codes (
               phone_tail TEXT PRIMARY KEY,
               code_hash TEXT NOT NULL,
               expires BIGINT NOT NULL,
               tries INTEGER NOT NULL DEFAULT 0,
               sent_at BIGINT NOT NULL DEFAULT 0,
               sends INTEGER NOT NULL DEFAULT 0,
               window_start BIGINT NOT NULL DEFAULT 0
           )""",
        commit=True,
    )
    # Прайс-лист клиники (ведет администратор). Цены целыми числами в валюте клиники.
    _run(
        f"""CREATE TABLE IF NOT EXISTS price_list (
               id {id_col},
               category TEXT,
               name TEXT NOT NULL,
               price BIGINT NOT NULL DEFAULT 0,
               per_tooth INTEGER NOT NULL DEFAULT 0,
               active INTEGER NOT NULL DEFAULT 1,
               created TEXT NOT NULL
           )""",
        commit=True,
    )
    # План лечения пациента. status: draft / active / done / cancelled (см. plan_core).
    # visit_id: визит, из заключения которого ИИ предложил черновик (если был).
    _run(
        f"""CREATE TABLE IF NOT EXISTS treatment_plans (
               id {id_col},
               patient_id BIGINT NOT NULL,
               doctor_id BIGINT NOT NULL,
               title TEXT NOT NULL,
               status TEXT NOT NULL DEFAULT 'draft',
               discount INTEGER NOT NULL DEFAULT 0,
               note TEXT,
               visit_id BIGINT,
               created TEXT NOT NULL,
               changed TEXT
           )""",
        commit=True,
    )
    # Строки плана: фаза I–IV, зуб(ы) по FDI, услуга. Название и цена копируются
    # из прайса, чтобы смета не менялась, если прайс потом поправят.
    _run(
        f"""CREATE TABLE IF NOT EXISTS plan_items (
               id {id_col},
               plan_id BIGINT NOT NULL,
               phase INTEGER NOT NULL DEFAULT 2,
               service_id BIGINT,
               tooth TEXT,
               name TEXT NOT NULL,
               qty INTEGER NOT NULL DEFAULT 1,
               price BIGINT NOT NULL DEFAULT 0,
               discount INTEGER NOT NULL DEFAULT 0,
               note TEXT,
               done INTEGER NOT NULL DEFAULT 0,
               done_at TEXT,
               paid INTEGER NOT NULL DEFAULT 0,
               paid_at TEXT,
               created TEXT NOT NULL
           )""",
        commit=True,
    )
    # Онлайн-оплата сметы (см. payment_core.py). Строка = заказ пациента на выбранные
    # услуги плана. Оплату подтверждает функция Supabase (supabase/functions/payments).
    _run(
        f"""CREATE TABLE IF NOT EXISTS payments (
               id {id_col},
               plan_id BIGINT NOT NULL,
               patient_id BIGINT NOT NULL,
               item_ids TEXT NOT NULL,
               amount BIGINT NOT NULL,
               status TEXT NOT NULL DEFAULT 'new',
               provider TEXT,
               ext_id TEXT,
               created TEXT NOT NULL,
               paid_at TEXT
           )""",
        commit=True,
    )
    # Транзакции Payme (их состояние Payme спрашивает отдельно). Время: мс Unix.
    _run(
        f"""CREATE TABLE IF NOT EXISTS payme_transactions (
               id {id_col},
               payme_id TEXT NOT NULL UNIQUE,
               payment_id BIGINT NOT NULL,
               amount BIGINT NOT NULL,
               payme_time BIGINT NOT NULL,
               create_time BIGINT NOT NULL,
               perform_time BIGINT NOT NULL DEFAULT 0,
               cancel_time BIGINT NOT NULL DEFAULT 0,
               state INTEGER NOT NULL,
               reason INTEGER
           )""",
        commit=True,
    )
    # Рентген-снимки пациента и предварительное описание ИИ.
    # findings: JSON-список находок по зубам (для переноса в зубную формулу).
    _run(
        f"""CREATE TABLE IF NOT EXISTS xray_studies (
               id {id_col},
               patient_id BIGINT NOT NULL,
               doctor_id BIGINT NOT NULL,
               created TEXT NOT NULL,
               xray_type TEXT,
               teeth TEXT,
               question TEXT,
               report TEXT NOT NULL,
               findings TEXT,
               image TEXT,
               doctor_note TEXT,
               changed TEXT
           )""",
        commit=True,
    )
    if USE_PG:
        for col, typ in DOCTOR_COLUMNS:
            _run(f"ALTER TABLE doctors ADD COLUMN IF NOT EXISTS {col} {typ}", commit=True)
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS complaint TEXT", commit=True)
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS patient_id BIGINT", commit=True)
        _run("ALTER TABLE patient_cards ADD COLUMN IF NOT EXISTS doctor_id BIGINT", commit=True)
        for col, typ in PORTAL_COLUMNS:
            _run(f"ALTER TABLE patient_cards ADD COLUMN IF NOT EXISTS {col} {typ}", commit=True)
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS doctor_note TEXT", commit=True)
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS image TEXT", commit=True)
        # Закрываем таблицы от публичного REST API Supabase: без политик RLS
        # анонимный ключ ничего не прочитает. Само приложение входит как
        # владелец БД и видит все записи.
        _run("ALTER TABLE patients ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE patient_cards ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE doctors ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE clinic_settings ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE visit_chat ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE doctor_schedule ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE appointments ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE patient_signups ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE patient_codes ENABLE ROW LEVEL SECURITY", commit=True)
        for table in ("price_list", "treatment_plans", "plan_items", "payments",
                      "payme_transactions", "xray_studies"):
            _run(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY", commit=True)
    else:
        cols = {row[1] for row in _run("PRAGMA table_info(patients)", fetch="all")}
        if "complaint" not in cols:
            _run("ALTER TABLE patients ADD COLUMN complaint TEXT", commit=True)
        if "patient_id" not in cols:
            _run("ALTER TABLE patients ADD COLUMN patient_id INTEGER", commit=True)
        card_cols = {row[1] for row in _run("PRAGMA table_info(patient_cards)", fetch="all")}
        if "doctor_id" not in card_cols:
            _run("ALTER TABLE patient_cards ADD COLUMN doctor_id INTEGER", commit=True)
        for col, typ in PORTAL_COLUMNS:
            if col not in card_cols:
                _run(f"ALTER TABLE patient_cards ADD COLUMN {col} {typ}", commit=True)
        if "doctor_note" not in cols:
            _run("ALTER TABLE patients ADD COLUMN doctor_note TEXT", commit=True)
        if "image" not in cols:
            _run("ALTER TABLE patients ADD COLUMN image TEXT", commit=True)
        doc_cols = {row[1] for row in _run("PRAGMA table_info(doctors)", fetch="all")}
        for col, typ in DOCTOR_COLUMNS:
            if col not in doc_cols:
                _run(f"ALTER TABLE doctors ADD COLUMN {col} {typ}", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_visits_patient ON patients (patient_id)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_cards_doctor ON patient_cards (doctor_id)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_chat_visit ON visit_chat (visit_id)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log (created)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_appt_doctor ON appointments (doctor_id, start_at)",
         commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_appt_patient ON appointments (patient_id)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_plans_patient ON treatment_plans (patient_id)",
         commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_plan_items_plan ON plan_items (plan_id)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_payments_plan ON payments (plan_id)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_payme_payment ON payme_transactions (payment_id)",
         commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_xray_patient ON xray_studies (patient_id)", commit=True)
    # Последняя защита от двойной записи: в одно время у врача одна живая запись
    _run("CREATE UNIQUE INDEX IF NOT EXISTS uq_appt_slot ON appointments (doctor_id, start_at) "
         "WHERE status IN ('booked', 'done', 'no_show')", commit=True)
    # Колонки для напоминаний в Telegram (см. telegram_core.py)
    with closing(db_connect()) as conn:
        tg.ensure_schema(conn, USE_PG)
    _migrate_old_records()
    bootstrap_admin(reset=get_setting("ADMIN_RESET", "").strip().lower() in ("1", "true", "yes", "да"))


def _migrate_old_records() -> None:
    """Старые приемы без карточки: одна карточка на каждое уникальное имя."""
    names = _run("SELECT DISTINCT name FROM patients WHERE patient_id IS NULL", fetch="all")
    if not names:
        return
    by_name = {
        (n or "").strip().casefold(): pid
        for pid, n in _run("SELECT id, name FROM patient_cards", fetch="all")
    }
    for (name,) in names:
        key = (name or "").strip().casefold()
        pid = by_name.get(key)
        if pid is None:
            # Врач назначается позже, в bootstrap_admin (карточки без врача → админу)
            pid = create_patient(None, (name or "").strip() or "Без имени")
            by_name[key] = pid
        _run(
            "UPDATE patients SET patient_id = ? WHERE patient_id IS NULL AND name = ?",
            (pid, name),
            commit=True,
        )


def _now() -> str:
    """Текущее время по Ташкенту (сервер Streamlit Cloud живет по UTC)."""
    return bk.now_local().strftime("%Y-%m-%d %H:%M")


# Журнал действий. Запись в журнал никогда не должна ломать работу врача,
# поэтому ошибки здесь тихо пропускаются.
AUDIT_ACTIONS = {
    "login": "🔓 Вход врача",
    "login_failed": "⚠️ Неудачный вход",
    "logout": "🚪 Выход",
    "patient_login": "🙂 Вход пациента в кабинет",
    "view_patient": "👁 Открыл карточку",
    "create_patient": "➕ Создал пациента",
    "edit_patient": "✏️ Изменил данные пациента",
    "edit_formula": "🦷 Изменил зубную формулу",
    "delete_patient": "🗑 Удалил пациента",
    "new_analysis": "🔬 Новый анализ ИИ",
    "doctor_note": "🩺 Заключение врача",
    "delete_visit": "🗑 Удалил визит",
    "ai_chat": "💬 Вопрос ИИ по визиту",
    "pdf": "📄 Скачал PDF",
    "portal_open": "🔑 Открыл кабинет пациенту",
    "portal_close": "🔒 Закрыл кабинет пациента",
    "doctor_create": "👤 Создал врача",
    "doctor_on": "✅ Включил врача",
    "doctor_off": "⛔ Отключил врача",
    "doctor_password": "🔑 Сменил пароль врачу",
    "own_password": "🔑 Сменил свой пароль",
    "clinic": "🏥 Изменил данные клиники",
    "backup": "💾 Скачал резервную копию",
    "restore": "♻️ Восстановил базу из копии",
    "audit_export": "📥 Скачал журнал",
    "schedule": "⚙️ Изменил часы работы",
    "appt_book": "📅 Записал на прием",
    "appt_cancel": "🚫 Отменил запись",
    "appt_done": "✅ Отметил: пациент пришел",
    "appt_no_show": "❌ Отметил: пациент не пришел",
    "patient_appt_book": "🙂📅 Пациент записался",
    "patient_appt_cancel": "🙂🚫 Пациент отменил запись",
    "tg_off": "📵 Отключил Telegram пациента",
    "tg_settings": "📲 Изменил настройки Telegram",
    "patient_tg_on": "🙂📲 Пациент подключил Telegram",
    "patient_tg_off": "🙂📵 Пациент отключил Telegram",
    "patient_register": "🙂📝 Пациент зарегистрировался",
    "portal_code": "🔢 Выдал пациенту код входа",
    "doctor_signup": "📝 Заявка врача на регистрацию",
    "doctor_approve": "✅ Одобрил заявку врача",
    "doctor_reject": "🚫 Отклонил заявку врача",
    "patient_login_settings": "🙂⚙️ Изменил способы входа пациентов",
    "price_list": "💰 Изменил прайс-лист",
    "plan_create": "🧾 Создал план лечения",
    "plan_ai": "🤖 ИИ предложил черновик плана",
    "plan_edit": "✏️ Изменил план лечения",
    "plan_status": "🔄 Изменил статус плана",
    "plan_paid": "💵 Отметил оплату по плану",
    "plan_paid_online": "💳 Онлайн-оплата по плану",
    "plan_refund_online": "↩️ Возврат онлайн-оплаты",
    "pay_order": "🙂💳 Пациент перешел к онлайн-оплате",
    "plan_delete": "🗑 Удалил план лечения",
    "plan_pdf": "📄 Скачал смету",
    "stats_view": "📊 Смотрел статистику",
    "stats_export": "📥 Скачал статистику (Excel)",
    "xray_analysis": "🩻 Анализ рентгена ИИ",
    "xray_note": "🩺 Заключение врача по рентгену",
    "xray_formula": "🦷 Перенес находки рентгена в формулу",
    "xray_delete": "🗑 Удалил рентген-снимок",
    "xray_pdf": "📄 Скачал PDF по рентгену",
}
AUDIT_SHOW_LIMIT = 2000      # сколько последних записей показывать в журнале


def log_action(action: str, doctor: dict | None = None, patient_id: int | None = None,
               patient_name: str | None = None, details: str = "") -> None:
    try:
        _run(
            "INSERT INTO audit_log (created, doctor_id, doctor_name, action, patient_id, "
            "patient_name, details) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(bk.TZ).strftime("%Y-%m-%d %H:%M:%S"),
             doctor["id"] if doctor else None,
             (f"{doctor['full_name']} ({doctor['username']})" if doctor else None),
             action, patient_id, patient_name, (details or "")[:500]),
            commit=True,
        )
    except Exception:  # noqa: BLE001
        pass


def list_audit(limit: int = AUDIT_SHOW_LIMIT) -> list[dict]:
    rows = _run(
        "SELECT id, created, doctor_id, doctor_name, action, patient_id, patient_name, details "
        "FROM audit_log ORDER BY id DESC LIMIT ?",
        (limit,),
        fetch="all",
    ) or []
    keys = ("id", "created", "doctor_id", "doctor_name", "action", "patient_id",
            "patient_name", "details")
    return [dict(zip(keys, r)) for r in rows]


def count_audit() -> int:
    row = _run("SELECT COUNT(*) FROM audit_log", fetch="one")
    return int(row[0]) if row else 0


# Карточки пациентов
PATIENT_FIELDS = ("id", "name", "birth_year", "phone", "anamnesis", "notes", "dental_formula")


# Каждая функция получает did (id врача) и работает только с его пациентами.
def create_patient(did: int | None, name: str, birth_year: int | None = None, phone: str = "",
                   anamnesis: str = "", notes: str = "") -> int:
    row = _run(
        "INSERT INTO patient_cards (name, birth_year, phone, anamnesis, notes, "
        "dental_formula, created, doctor_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (name, birth_year, phone, anamnesis, notes, "{}", _now(), did),
        fetch="one",
        commit=True,
    )
    return int(row[0])


def update_patient(pid: int, did: int, name: str, birth_year: int | None, phone: str,
                   anamnesis: str, notes: str) -> None:
    _run(
        "UPDATE patient_cards SET name = ?, birth_year = ?, phone = ?, anamnesis = ?, "
        "notes = ? WHERE id = ? AND doctor_id = ?",
        (name, birth_year, phone, anamnesis, notes, pid, did),
        commit=True,
    )


def get_patient(pid: int, did: int) -> dict | None:
    row = _run(
        f"SELECT {', '.join(PATIENT_FIELDS)} FROM patient_cards WHERE id = ? AND doctor_id = ?",
        (pid, did),
        fetch="one",
    )
    return dict(zip(PATIENT_FIELDS, row)) if row else None


def list_patients(did: int) -> list[dict]:
    """Карточки врача с числом визитов, сначала те, у кого был недавний прием."""
    rows = _run(
        """SELECT c.id, c.name, c.birth_year, c.phone, c.notes, c.anamnesis,
                  COUNT(v.id), MAX(v.date)
           FROM patient_cards c LEFT JOIN patients v ON v.patient_id = c.id
           WHERE c.doctor_id = ?
           GROUP BY c.id, c.name, c.birth_year, c.phone, c.notes, c.anamnesis""",
        (did,),
        fetch="all",
    )
    keys = ("id", "name", "birth_year", "phone", "notes", "anamnesis", "visits", "last_visit")
    result = [dict(zip(keys, r)) for r in rows]
    result.sort(key=lambda p: (p["last_visit"] or "", p["id"]), reverse=True)
    return result


def search_patients(did: int, query: str) -> list[dict]:
    """Поиск по имени, телефону, заметкам, а также по тексту жалоб и заключений.

    Фильтруем в Python: SQLite не умеет переводить кириллицу в нижний регистр.
    """
    patients = list_patients(did)
    q = query.strip().casefold()
    if not q:
        return patients
    q_digits = re.sub(r"\D", "", q)

    def text_hit(p: dict) -> bool:
        fields = (p["name"], p["notes"], p["anamnesis"], p["phone"])
        if any(q in (f or "").casefold() for f in fields):
            return True
        phone_digits = re.sub(r"\D", "", p["phone"] or "")
        return len(q_digits) >= 3 and q_digits in phone_digits

    in_visits = {
        pid
        for pid, complaint, analysis in _run(
            "SELECT v.patient_id, v.complaint, v.analysis FROM patients v "
            "JOIN patient_cards c ON c.id = v.patient_id WHERE c.doctor_id = ?",
            (did,),
            fetch="all",
        )
        if q in (complaint or "").casefold() or q in (analysis or "").casefold()
    }
    return [p for p in patients if p["id"] in in_visits or text_hit(p)]


def delete_patient(pid: int, did: int) -> None:
    if not get_patient(pid, did):
        return
    _run("DELETE FROM visit_chat WHERE visit_id IN (SELECT id FROM patients WHERE patient_id = ?)",
         (pid,), commit=True)
    _run("DELETE FROM patients WHERE patient_id = ?", (pid,), commit=True)
    _run("DELETE FROM appointments WHERE patient_id = ? AND doctor_id = ?", (pid, did),
         commit=True)
    _run("DELETE FROM plan_items WHERE plan_id IN "
         "(SELECT id FROM treatment_plans WHERE patient_id = ?)", (pid,), commit=True)
    _run("DELETE FROM treatment_plans WHERE patient_id = ?", (pid,), commit=True)
    _run("DELETE FROM xray_studies WHERE patient_id = ?", (pid,), commit=True)
    _run("DELETE FROM patient_cards WHERE id = ? AND doctor_id = ?", (pid, did), commit=True)


# Зубная формула (нумерация FDI), хранится в карточке как JSON {"16": "С"}
UPPER_TEETH = [18, 17, 16, 15, 14, 13, 12, 11, 21, 22, 23, 24, 25, 26, 27, 28]
LOWER_TEETH = [48, 47, 46, 45, 44, 43, 42, 41, 31, 32, 33, 34, 35, 36, 37, 38]
TOOTH_STATUSES = {
    "С": "кариес",
    "П": "пломба",
    "Р": "пульпит",
    "Pt": "периодонтит",
    "R": "корень",
    "К": "коронка",
    "И": "имплантат",
    "ИЗ": "искусственный зуб (мост, протез)",
    "А": "подвижность (пародонтит)",
    "О": "отсутствует",
}


def parse_formula(raw: str | None) -> dict[str, str]:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    valid = {str(t) for t in UPPER_TEETH + LOWER_TEETH}
    return {k: v for k, v in data.items() if k in valid and v in TOOTH_STATUSES}


def formula_summary(formula: dict[str, str]) -> str:
    """«16: кариес (С); 36: пломба (П)» в порядке FDI."""
    parts = [
        f"{t}: {TOOTH_STATUSES[formula[str(t)]]} ({formula[str(t)]})"
        for t in UPPER_TEETH + LOWER_TEETH
        if str(t) in formula
    ]
    return "; ".join(parts)


def save_formula(pid: int, did: int, formula: dict[str, str]) -> None:
    _run(
        "UPDATE patient_cards SET dental_formula = ? WHERE id = ? AND doctor_id = ?",
        (json.dumps(formula, ensure_ascii=False), pid, did),
        commit=True,
    )


# Приемы (анализы ИИ)
def save_visit(pid: int, name: str, complaint: str, analysis: str,
               image_b64: str | None = None) -> int:
    row = _run(
        "INSERT INTO patients (name, date, complaint, analysis, patient_id, image) "
        "VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
        (name, _now(), complaint, analysis, pid, image_b64),
        fetch="one",
        commit=True,
    )
    return int(row[0])


def list_visits(pid: int, did: int) -> list[tuple]:
    return _run(
        "SELECT v.id, v.date, v.complaint, v.analysis, v.doctor_note FROM patients v "
        "JOIN patient_cards c ON c.id = v.patient_id "
        "WHERE v.patient_id = ? AND c.doctor_id = ? ORDER BY v.id DESC",
        (pid, did),
        fetch="all",
    )


def get_record(rec_id: int, did: int) -> tuple | None:
    """(id, имя, дата, жалобы, заключение ИИ, id пациента, заключение врача)."""
    return _run(
        "SELECT v.id, c.name, v.date, v.complaint, v.analysis, v.patient_id, v.doctor_note "
        "FROM patients v JOIN patient_cards c ON c.id = v.patient_id "
        "WHERE v.id = ? AND c.doctor_id = ?",
        (rec_id, did),
        fetch="one",
    )


def get_visit_image(rec_id: int, did: int) -> Image.Image | None:
    """Уменьшенная копия снимка визита (для чата с ИИ и просмотра)."""
    row = _run(
        "SELECT v.image FROM patients v JOIN patient_cards c ON c.id = v.patient_id "
        "WHERE v.id = ? AND c.doctor_id = ?",
        (rec_id, did),
        fetch="one",
    )
    if not row or not row[0]:
        return None
    try:
        return Image.open(io.BytesIO(base64.b64decode(row[0]))).convert("RGB")
    except Exception:  # noqa: BLE001
        return None


def list_chat(rec_id: int, did: int) -> list[tuple[str, str]]:
    """История чата по визиту: [(role, text)], role = user (врач) или model (ИИ)."""
    return _run(
        "SELECT m.role, m.text FROM visit_chat m "
        "JOIN patients v ON v.id = m.visit_id JOIN patient_cards c ON c.id = v.patient_id "
        "WHERE m.visit_id = ? AND c.doctor_id = ? ORDER BY m.id",
        (rec_id, did),
        fetch="all",
    ) or []


def add_chat_messages(rec_id: int, did: int, messages: list[tuple[str, str]]) -> None:
    if not get_record(rec_id, did):
        return
    for role, text in messages:
        _run("INSERT INTO visit_chat (visit_id, role, text, created) VALUES (?, ?, ?, ?)",
             (rec_id, role, text, _now()), commit=True)


def clear_chat(rec_id: int, did: int) -> None:
    if get_record(rec_id, did):
        _run("DELETE FROM visit_chat WHERE visit_id = ?", (rec_id,), commit=True)


def save_doctor_note(rec_id: int, did: int, note: str) -> None:
    """Собственное заключение врача к визиту (отдельно от заключения ИИ)."""
    _run(
        "UPDATE patients SET doctor_note = ? WHERE id = ? AND patient_id IN "
        "(SELECT id FROM patient_cards WHERE doctor_id = ?)",
        (note, rec_id, did),
        commit=True,
    )


def delete_record(rec_id: int, did: int) -> None:
    if not get_record(rec_id, did):
        return
    _run("DELETE FROM visit_chat WHERE visit_id = ?", (rec_id,), commit=True)
    _run(
        "DELETE FROM patients WHERE id = ? AND patient_id IN "
        "(SELECT id FROM patient_cards WHERE doctor_id = ?)",
        (rec_id, did),
        commit=True,
    )


# Рентген-снимки. Доступ только врачу, который ведет карточку пациента.
XRAY_COLS = ("id", "patient_id", "created", "xray_type", "teeth", "question", "report",
             "findings", "doctor_note")


def save_xray(pid: int, did: int, xray_type: str, teeth: str, question: str, report: str,
              findings: list[dict], image_b64: str | None) -> int:
    row = _run(
        "INSERT INTO xray_studies (patient_id, doctor_id, created, xray_type, teeth, question, "
        "report, findings, image) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (pid, did, _now(), xray_type, teeth, question, report,
         json.dumps(findings, ensure_ascii=False), image_b64),
        fetch="one",
        commit=True,
    )
    return int(row[0])


def _xray_rows(where: str, params: tuple) -> list[dict]:
    rows = _run(
        f"SELECT x.{', x.'.join(XRAY_COLS)} FROM xray_studies x "
        f"JOIN patient_cards c ON c.id = x.patient_id WHERE {where} ORDER BY x.id DESC",
        params,
        fetch="all",
    ) or []
    return [dict(zip(XRAY_COLS, r)) for r in rows]


def list_xrays(pid: int, did: int) -> list[dict]:
    return _xray_rows("x.patient_id = ? AND c.doctor_id = ?", (pid, did))


def get_xray(xid: int, did: int) -> dict | None:
    rows = _xray_rows("x.id = ? AND c.doctor_id = ?", (xid, did))
    return rows[0] if rows else None


def get_xray_image(xid: int, did: int) -> Image.Image | None:
    row = _run(
        "SELECT x.image FROM xray_studies x JOIN patient_cards c ON c.id = x.patient_id "
        "WHERE x.id = ? AND c.doctor_id = ?",
        (xid, did),
        fetch="one",
    )
    if not row or not row[0]:
        return None
    try:
        return Image.open(io.BytesIO(base64.b64decode(row[0]))).convert("RGB")
    except Exception:  # noqa: BLE001
        return None


def save_xray_note(xid: int, did: int, note: str) -> None:
    _run(
        "UPDATE xray_studies SET doctor_note = ?, changed = ? WHERE id = ? AND patient_id IN "
        "(SELECT id FROM patient_cards WHERE doctor_id = ?)",
        (note, _now(), xid, did),
        commit=True,
    )


def delete_xray(xid: int, did: int) -> None:
    _run(
        "DELETE FROM xray_studies WHERE id = ? AND patient_id IN "
        "(SELECT id FROM patient_cards WHERE doctor_id = ?)",
        (xid, did),
        commit=True,
    )


# Клиника (шапка PDF-протокола). Одна запись на всё приложение.
CLINIC_FIELDS = ("name", "address", "phone", "extra", "logo", "currency")
LOGO_MAX_SIDE = 600     # px: логотип ужимаем, чтобы база и PDF оставались легкими


@st.cache_data(ttl=600, show_spinner=False)
def get_clinic() -> dict:
    rows = _run("SELECT key, value FROM clinic_settings", fetch="all") or []
    data = {k: v for k, v in rows if k in CLINIC_FIELDS}
    return {k: data.get(k) or "" for k in CLINIC_FIELDS}


def save_clinic(values: dict) -> None:
    for key, value in values.items():
        if key in CLINIC_FIELDS:
            _run(
                "INSERT INTO clinic_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, value or ""),
                commit=True,
            )
    get_clinic.clear()


def logo_to_b64(uploaded) -> str:
    """Логотип → PNG в base64 (прозрачность сохраняется)."""
    img = Image.open(uploaded)
    img = img.convert("RGBA") if img.mode in ("RGBA", "LA", "P") else img.convert("RGB")
    img.thumbnail((LOGO_MAX_SIDE, LOGO_MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def currency() -> str:
    """Валюта смет: задается в «💰 Прайс-лист», по умолчанию сум."""
    return (get_clinic().get("currency") or "").strip() or plan.DEFAULT_CURRENCY


def money(amount) -> str:
    return plan.money(amount, currency())


# Прайс-лист услуг
SERVICE_FIELDS = ("id", "category", "name", "price", "per_tooth", "active")


@st.cache_data(ttl=600, show_spinner=False)
def list_services(active_only: bool = False) -> list[dict]:
    where = " WHERE active = 1" if active_only else ""
    rows = _run(f"SELECT {', '.join(SERVICE_FIELDS)} FROM price_list{where} "
                "ORDER BY category, name, id", fetch="all") or []
    result = []
    for r in rows:
        d = dict(zip(SERVICE_FIELDS, r))
        d["price"] = int(d["price"] or 0)
        d["per_tooth"] = bool(d["per_tooth"])
        d["active"] = bool(d["active"])
        d["category"] = d["category"] or ""
        result.append(d)
    return result


def save_price_list(added: list[dict], updated: list[dict], deleted: list[int]) -> None:
    """Изменения прайса одной транзакцией. Уже составленные планы не меняются:
    в них хранится копия названия и цены."""
    stmts: list[tuple[str, tuple]] = []
    for sid in deleted:
        stmts.append(("DELETE FROM price_list WHERE id = ?", (sid,)))
    for s in updated:
        stmts.append(("UPDATE price_list SET category = ?, name = ?, price = ?, per_tooth = ?, "
                      "active = ? WHERE id = ?",
                      (s["category"], s["name"], s["price"], int(s["per_tooth"]),
                       int(s["active"]), s["id"])))
    for s in added:
        stmts.append(("INSERT INTO price_list (category, name, price, per_tooth, active, created) "
                      "VALUES (?, ?, ?, ?, ?, ?)",
                      (s["category"], s["name"], s["price"], int(s["per_tooth"]),
                       int(s.get("active", True)), _now())))
    _run_batch(stmts)
    list_services.clear()


# Планы лечения. Врач видит планы только своих пациентов (по карточке).
PLAN_FIELDS = ("id", "patient_id", "doctor_id", "title", "status", "discount", "note",
               "visit_id", "created", "changed")
ITEM_FIELDS = ("id", "phase", "service_id", "tooth", "name", "qty", "price", "discount",
               "note", "done", "done_at", "paid", "paid_at")
_PLAN_SELECT = ", ".join(f"t.{f}" for f in PLAN_FIELDS)


def _plan_rows(where: str, params: tuple) -> list[dict]:
    rows = _run(f"SELECT {_PLAN_SELECT} FROM treatment_plans t "
                f"JOIN patient_cards c ON c.id = t.patient_id WHERE {where} "
                "ORDER BY t.id DESC", params, fetch="all") or []
    return [dict(zip(PLAN_FIELDS, r)) for r in rows]


def list_plans(pid: int, did: int) -> list[dict]:
    return _plan_rows("t.patient_id = ? AND c.doctor_id = ?", (pid, did))


def get_plan(plan_id: int, did: int) -> dict | None:
    rows = _plan_rows("t.id = ? AND c.doctor_id = ?", (plan_id, did))
    return rows[0] if rows else None


def list_portal_plans(pid: int) -> list[dict]:
    """Планы для кабинета пациента: только согласованные и завершенные."""
    marks = ", ".join("?" * len(plan.PATIENT_VISIBLE))
    return _plan_rows(f"t.patient_id = ? AND t.status IN ({marks})",
                      (pid, *plan.PATIENT_VISIBLE))


def list_plan_items(plan_id: int) -> list[dict]:
    rows = _run(f"SELECT {', '.join(ITEM_FIELDS)} FROM plan_items WHERE plan_id = ? "
                "ORDER BY phase, id", (plan_id,), fetch="all") or []
    items = []
    for r in rows:
        d = dict(zip(ITEM_FIELDS, r))
        d["done"], d["paid"] = bool(d["done"]), bool(d["paid"])
        d["price"] = int(d["price"] or 0)
        items.append(d)
    return items


def _item_insert(plan_id: int, item: dict) -> tuple[str, tuple]:
    now = _now()
    return ("INSERT INTO plan_items (plan_id, phase, service_id, tooth, name, qty, price, "
            "discount, note, done, done_at, paid, paid_at, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (plan_id, plan.to_int(item.get("phase"), 2), item.get("service_id"),
             item.get("tooth") or "", item["name"], plan.to_int(item.get("qty"), 1),
             plan.to_int(item.get("price")), plan.to_int(item.get("discount")),
             item.get("note") or "", int(bool(item.get("done"))),
             now if item.get("done") else None, int(bool(item.get("paid"))),
             now if item.get("paid") else None, now))


def create_plan(pid: int, did: int, title: str, items: list[dict] | None = None,
                visit_id: int | None = None) -> int:
    now = _now()
    row = _run("INSERT INTO treatment_plans (patient_id, doctor_id, title, status, discount, "
               "note, visit_id, created, changed) VALUES (?, ?, ?, 'draft', 0, '', ?, ?, ?) "
               "RETURNING id", (pid, did, title, visit_id, now, now), fetch="one", commit=True)
    plan_id = int(row[0])
    _run_batch([_item_insert(plan_id, i) for i in (items or [])])
    return plan_id


def update_plan(plan_id: int, did: int, title: str, status: str, discount: int,
                note: str) -> None:
    if not get_plan(plan_id, did):
        return
    _run("UPDATE treatment_plans SET title = ?, status = ?, discount = ?, note = ?, changed = ? "
         "WHERE id = ?", (title, status, discount, note, _now(), plan_id), commit=True)


def save_plan_items(plan_id: int, did: int, added: list[dict], updated: list[dict],
                    deleted: list[int]) -> None:
    """Изменения таблицы плана одной транзакцией. Время отметок «выполнено»
    и «оплачено» ставится, когда галочку включили, и стирается, когда сняли."""
    if not get_plan(plan_id, did):
        return
    old = {i["id"]: i for i in list_plan_items(plan_id)}
    now = _now()
    stmts: list[tuple[str, tuple]] = []
    for iid in deleted:
        stmts.append(("DELETE FROM plan_items WHERE id = ? AND plan_id = ?", (iid, plan_id)))
    for it in updated:
        prev = old.get(it["id"])
        if not prev:
            continue
        done_at = (prev["done_at"] or now) if it["done"] else None
        paid_at = (prev["paid_at"] or now) if it["paid"] else None
        stmts.append(("UPDATE plan_items SET phase = ?, tooth = ?, name = ?, qty = ?, price = ?, "
                      "discount = ?, note = ?, done = ?, done_at = ?, paid = ?, paid_at = ? "
                      "WHERE id = ? AND plan_id = ?",
                      (it["phase"], it["tooth"], it["name"], it["qty"], it["price"],
                       it["discount"], it["note"], int(it["done"]), done_at, int(it["paid"]),
                       paid_at, it["id"], plan_id)))
    stmts.extend(_item_insert(plan_id, i) for i in added)
    stmts.append(("UPDATE treatment_plans SET changed = ? WHERE id = ?", (now, plan_id)))
    _run_batch(stmts)


def delete_plan(plan_id: int, did: int) -> None:
    if not get_plan(plan_id, did):
        return
    _run_batch([("DELETE FROM plan_items WHERE plan_id = ?", (plan_id,)),
                ("DELETE FROM treatment_plans WHERE id = ?", (plan_id,))])


# Онлайн-оплата: заказы пациента. Подтверждает оплату функция Supabase, приложение
# только создает заказ и показывает его статус.
PAYMENT_FIELDS = ("id", "plan_id", "patient_id", "item_ids", "amount", "status", "provider",
                  "ext_id", "created", "paid_at")


def list_plan_payments(plan_id: int) -> list[dict]:
    rows = _run(f"SELECT {', '.join(PAYMENT_FIELDS)} FROM payments WHERE plan_id = ? "
                "ORDER BY id DESC", (plan_id,), fetch="all") or []
    return [dict(zip(PAYMENT_FIELDS, r)) for r in rows]


def create_payment_order(plan_id: int, pid: int, item_ids: list[int], amount: int) -> int:
    """Заказ на оплату выбранных услуг. Тот же неоплаченный заказ (те же услуги
    и сумма, не старше REUSE_HOURS) используем повторно, чтобы не плодить строки."""
    ids = pay.item_ids_text(item_ids)
    since = (bk.now_local() - timedelta(hours=pay.REUSE_HOURS)).strftime("%Y-%m-%d %H:%M")
    row = _run("SELECT id FROM payments WHERE plan_id = ? AND patient_id = ? AND item_ids = ? "
               "AND amount = ? AND status = 'new' AND created >= ? ORDER BY id DESC LIMIT 1",
               (plan_id, pid, ids, amount, since), fetch="one")
    if row:
        return int(row[0])
    row = _run("INSERT INTO payments (plan_id, patient_id, item_ids, amount, status, created) "
               "VALUES (?, ?, ?, ?, 'new', ?) RETURNING id",
               (plan_id, pid, ids, amount, _now()), fetch="one", commit=True)
    return int(row[0])


# Врачи
PBKDF2_ITERATIONS = 260_000
USERNAME_RE = re.compile(r"[a-z0-9._-]{3,32}")
MIN_PASSWORD_LEN = 8
DOCTOR_FIELDS = ("id", "username", "full_name", "is_admin", "active")


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


def normalize_username(username: str) -> str:
    return username.strip().lower()


def create_doctor(username: str, full_name: str, password: str, is_admin: bool = False,
                  specialty: str = "", phone: str = "", pending: bool = False) -> int:
    """pending=True: заявка врача с экрана входа. Войти он сможет после одобрения админом."""
    row = _run(
        "INSERT INTO doctors (username, full_name, password_hash, is_admin, active, created, "
        "specialty, phone, pending) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (normalize_username(username), full_name, hash_password(password),
         1 if is_admin else 0, 0 if pending else 1, _now(), specialty, phone,
         1 if pending else 0),
        fetch="one",
        commit=True,
    )
    return int(row[0])


def get_doctor(did: int) -> dict | None:
    row = _run(f"SELECT {', '.join(DOCTOR_FIELDS)} FROM doctors WHERE id = ?", (did,), fetch="one")
    return dict(zip(DOCTOR_FIELDS, row)) if row else None


def check_doctor_login(username: str, password: str) -> tuple[dict | None, str]:
    """(врач, "ok"), либо (None, "bad" | "pending" | "off").
    "pending" и "off" сообщаем только при верном пароле, поэтому чужие логины не угадать."""
    row = _run(
        f"SELECT {', '.join(DOCTOR_FIELDS)}, COALESCE(pending, 0), password_hash "
        "FROM doctors WHERE username = ?",
        (normalize_username(username),),
        fetch="one",
    )
    if not row:
        # Считаем хэш и для несуществующего логина, чтобы по времени ответа
        # нельзя было угадать, какие логины есть в системе.
        hash_password(password)
        return None, "bad"
    if not verify_password(password, row[-1]):
        return None, "bad"
    doctor = dict(zip(DOCTOR_FIELDS, row[:-2]))
    if row[-2]:
        return None, "pending"
    return (doctor, "ok") if doctor["active"] else (None, "off")


def authenticate(username: str, password: str) -> dict | None:
    """Врач, если логин и пароль верны и учетная запись активна."""
    return check_doctor_login(username, password)[0]


def list_doctors() -> list[dict]:
    """Врачи с учетной записью (заявки на проверке сюда не входят)."""
    rows = _run(
        """SELECT d.id, d.username, d.full_name, d.is_admin, d.active, d.created,
                  d.specialty, d.phone, COUNT(c.id)
           FROM doctors d LEFT JOIN patient_cards c ON c.doctor_id = d.id
           WHERE COALESCE(d.pending, 0) = 0
           GROUP BY d.id, d.username, d.full_name, d.is_admin, d.active, d.created,
                    d.specialty, d.phone
           ORDER BY d.id""",
        fetch="all",
    )
    keys = DOCTOR_FIELDS + ("created", "specialty", "phone", "patients")
    return [dict(zip(keys, r)) for r in rows]


# Заявки врачей с экрана входа
MAX_PENDING_DOCTORS = 30     # больше заявок сразу не принимаем (защита от спама)


def list_pending_doctors() -> list[dict]:
    rows = _run("SELECT id, username, full_name, specialty, phone, created FROM doctors "
                "WHERE COALESCE(pending, 0) = 1 ORDER BY id", fetch="all") or []
    return [dict(zip(("id", "username", "full_name", "specialty", "phone", "created"), r))
            for r in rows]


def pending_doctors_count() -> int:
    row = _run("SELECT COUNT(*) FROM doctors WHERE COALESCE(pending, 0) = 1", fetch="one")
    return int(row[0]) if row else 0


def approve_doctor(did: int) -> None:
    _run("UPDATE doctors SET pending = 0, active = 1 WHERE id = ? AND pending = 1", (did,),
         commit=True)


def reject_doctor(did: int) -> None:
    """Отклоненная заявка удаляется: пациентов у такого врача еще нет."""
    _run("DELETE FROM doctors WHERE id = ? AND pending = 1", (did,), commit=True)


def list_bookable_doctors() -> list[dict]:
    """Врачи, которых пациент может выбрать при регистрации."""
    rows = _run("SELECT id, full_name, specialty FROM doctors WHERE active = 1 "
                "AND COALESCE(pending, 0) = 0 ORDER BY full_name", fetch="all") or []
    return [dict(zip(("id", "full_name", "specialty"), r)) for r in rows]


def username_taken(username: str) -> bool:
    return bool(_run("SELECT 1 FROM doctors WHERE username = ?",
                     (normalize_username(username),), fetch="one"))


def set_doctor_active(did: int, active: bool) -> None:
    _run("UPDATE doctors SET active = ? WHERE id = ?", (1 if active else 0, did), commit=True)


def set_doctor_password(did: int, password: str) -> None:
    _run("UPDATE doctors SET password_hash = ? WHERE id = ?",
         (hash_password(password), did), commit=True)


def bootstrap_admin(reset: bool = False) -> bool:
    """Создает первого администратора из Secrets и отдает ему пациентов без врача.

    ADMIN_USERNAME (по умолчанию admin) и ADMIN_PASSWORD (если не задан, берется
    старый APP_PASSWORD, чтобы после обновления можно было войти прежним паролем).
    reset=True (ADMIN_RESET = "true") восстанавливает пароль и права админа.
    Возвращает True, если в системе есть хотя бы один активный администратор.
    """
    username = normalize_username(get_setting("ADMIN_USERNAME") or "admin")
    password = get_setting("ADMIN_PASSWORD") or get_setting("APP_PASSWORD")
    admin = _run("SELECT id FROM doctors WHERE is_admin = 1 AND active = 1 ORDER BY id",
                 fetch="one")
    if password and (admin is None or reset):
        row = _run("SELECT id FROM doctors WHERE username = ?", (username,), fetch="one")
        if row:
            _run("UPDATE doctors SET password_hash = ?, is_admin = 1, active = 1 WHERE id = ?",
                 (hash_password(password), row[0]), commit=True)
            admin_id = row[0]
        else:
            admin_id = create_doctor(username, "Администратор", password, is_admin=True)
        admin = (admin_id,)
    if admin is None:
        return False
    _run("UPDATE patient_cards SET doctor_id = ? WHERE doctor_id IS NULL", (admin[0],), commit=True)
    return True


# Кабинет пациента. Логин пациента: его телефон (только цифры).
def phone_login(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def get_portal_status(pid: int, did: int) -> tuple[str | None, bool]:
    row = _run("SELECT portal_login, COALESCE(portal_active, 0) FROM patient_cards "
               "WHERE id = ? AND doctor_id = ?", (pid, did), fetch="one")
    return (row[0], bool(row[1])) if row else (None, False)


def open_patient_portal(pid: int, did: int) -> str | None:
    """Открыть пациенту кабинет. Возвращает текст ошибки или None при успехе."""
    p = get_patient(pid, did)
    if not p:
        return "Пациент не найден"
    if not tg.phone_tail(p["phone"]):
        return "Сначала укажите в карточке полный номер телефона: по нему пациент входит"
    if name_login_enabled():
        if len(name_words(p["name"])) < 2:
            return ("Укажите в карточке имя и фамилию полностью (не инициалы): по ним "
                    "пациент может войти без Telegram")
        if PATIENT_LOGIN_NEEDS_YEAR and not p["birth_year"]:
            return "Укажите в карточке год рождения: он нужен для входа пациента без Telegram"
    _run("UPDATE patient_cards SET portal_active = 1 WHERE id = ? AND doctor_id = ?",
         (pid, did), commit=True)
    return None


def close_patient_portal(pid: int, did: int) -> None:
    _run("UPDATE patient_cards SET portal_active = 0 WHERE id = ? AND doctor_id = ?",
         (pid, did), commit=True)


# Вход пациента без пароля: телефон + имя и фамилия (+ год рождения).
# Если пароля нет, защита держится на ограничении попыток. Счетчик хранится
# на сервере по номеру телефона, поэтому обновление страницы его не сбрасывает.
PATIENT_LOGIN_NEEDS_YEAR = True
PATIENT_MAX_FAILS = 5
PATIENT_LOCK_SECONDS = 15 * 60


@st.cache_resource(show_spinner=False)
def _patient_fail_log() -> dict:
    return {}


def patient_login_locked(phone: str) -> int:
    """Сколько секунд еще заблокирован вход для этого номера (0, если не заблокирован)."""
    fails, until = _patient_fail_log().get(phone_login(phone), (0, 0.0))
    return max(0, int(until - time.time()))


def _patient_login_failed(phone: str) -> None:
    log = _patient_fail_log()
    key = phone_login(phone)
    fails, _ = log.get(key, (0, 0.0))
    fails += 1
    until = time.time() + PATIENT_LOCK_SECONDS if fails >= PATIENT_MAX_FAILS else 0.0
    log[key] = (0 if until else fails, until)


def name_words(name: str | None) -> list[str]:
    text = (name or "").casefold().replace("ё", "е")
    return [w for w in re.split(r"[\s.,]+", text) if w]


def names_match(typed: str, card_name: str) -> bool:
    """Имя и фамилия в любом порядке; отчество в карточке можно не вводить."""
    typed_w, card_w = name_words(typed), name_words(card_name)
    if len(typed_w) < 2 or len(card_w) < 2:
        return False
    return set(typed_w) <= set(card_w)


def authenticate_patient(phone: str, full_name: str, birth_year: int | None) -> int | None:
    """id карточки, если данные совпали с открытым кабинетом."""
    digits = phone_login(phone)
    if len(digits) < 7 or patient_login_locked(phone):
        return None
    rows = _run("SELECT id, name, birth_year, phone FROM patient_cards WHERE portal_active = 1",
                fetch="all")
    for pid, name, year, card_phone in rows:
        if phone_login(card_phone) != digits or not names_match(full_name, name):
            continue
        if PATIENT_LOGIN_NEEDS_YEAR and (not year or int(year) != int(birth_year or 0)):
            continue
        _patient_fail_log().pop(digits, None)
        return int(pid)
    _patient_login_failed(phone)
    return None


def get_portal_patient(pid: int) -> dict | None:
    """Карточка для кабинета пациента (без заметок врача), только если доступ открыт."""
    row = _run(
        "SELECT c.id, c.name, c.birth_year, c.phone, c.anamnesis, c.dental_formula, d.full_name, "
        "c.portal_login, c.doctor_id, COALESCE(d.active, 0) "
        "FROM patient_cards c LEFT JOIN doctors d ON d.id = c.doctor_id "
        "WHERE c.id = ? AND c.portal_active = 1",
        (pid,),
        fetch="one",
    )
    keys = ("id", "name", "birth_year", "phone", "anamnesis", "dental_formula", "doctor", "login",
            "doctor_id", "doctor_active")
    return dict(zip(keys, row)) if row else None


# --- Вход и регистрация пациента по одноразовому коду ---
# Код приходит в Telegram от бота клиники (SMS в Узбекистане платные) или его
# выдает врач в карточке, если у пациента нет Telegram. Телефон сравниваем
# по последним 9 цифрам, как бот (tg.phone_tail).
CODE_DIGITS = 6
TG_CODE_MINUTES = 10           # сколько действует код из Telegram
DOCTOR_CODE_MINUTES = 30       # и код, который выдал врач
CODE_MAX_TRIES = 5             # неверных попыток на один код, потом нужен новый
CODE_RESEND_SECONDS = 60       # новый код в Telegram не чаще раза в минуту
CODE_MAX_SENDS_PER_HOUR = 5    # и не больше 5 в час на один номер
SIGNUP_KEEP_HOURS = 24         # неподтвержденная заявка пациента удаляется через сутки
KEY_NAME_LOGIN = "patient_name_login"   # вход по имени и году рождения (без кода)


def name_login_enabled() -> bool:
    """Разрешен ли старый вход пациента: телефон + имя + год рождения, без кода."""
    row = _run("SELECT value FROM clinic_settings WHERE key = ?", (KEY_NAME_LOGIN,),
               fetch="one")
    return (row[0] if row and row[0] is not None else "1") == "1"


def set_name_login(enabled: bool) -> None:
    _run("INSERT INTO clinic_settings (key, value) VALUES (?, ?) "
         "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
         (KEY_NAME_LOGIN, "1" if enabled else "0"), commit=True)


CARD_PHONE_FIELDS = ("id", "name", "birth_year", "phone", "doctor_id", "portal_active",
                     "tg_chat_id")


def cards_by_phone(tail: str, portal_only: bool = False) -> list[dict]:
    if not tail:
        return []
    rows = _run(f"SELECT {', '.join(CARD_PHONE_FIELDS)} FROM patient_cards ORDER BY id",
                fetch="all") or []
    cards = [dict(zip(CARD_PHONE_FIELDS, r)) for r in rows if tg.phone_tail(r[3]) == tail]
    return [c for c in cards if c["portal_active"]] if portal_only else cards


SIGNUP_FIELDS = ("id", "phone_tail", "phone", "name", "birth_year", "doctor_id", "chat_id")


def get_signup(sid: int | None) -> dict | None:
    if not sid:
        return None
    row = _run(f"SELECT {', '.join(SIGNUP_FIELDS)} FROM patient_signups WHERE id = ?", (sid,),
               fetch="one")
    return dict(zip(SIGNUP_FIELDS, row)) if row else None


def create_signup(phone: str, name: str, birth_year: int | None, did: int) -> int:
    tail = tg.phone_tail(phone)
    old = bk.to_str(bk.now_local() - timedelta(hours=SIGNUP_KEEP_HOURS))
    _run("DELETE FROM patient_signups WHERE created < ? OR (phone_tail = ? AND doctor_id = ?)",
         (old, tail, did), commit=True)
    row = _run("INSERT INTO patient_signups (phone_tail, phone, name, birth_year, doctor_id, "
               "created) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
               (tail, phone.strip(), name.strip(), birth_year, did, _now()),
               fetch="one", commit=True)
    return int(row[0])


def chats_for_phone(tail: str, sid: int | None = None) -> list[str]:
    """Чаты Telegram, которым можно отправить код: телефон уже связан с ботом
    через карточку или пациент только что поделился номером при регистрации."""
    chats = [c["tg_chat_id"] for c in cards_by_phone(tail) if c["tg_chat_id"]]
    signup = get_signup(sid)
    if signup and signup["phone_tail"] == tail and signup["chat_id"]:
        chats.append(signup["chat_id"])
    return list(dict.fromkeys(chats))


def issue_code(tail: str, minutes: int) -> str:
    """Новый код для номера (старый перестает действовать)."""
    code = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
    _run("INSERT INTO patient_codes (phone_tail, code_hash, expires, tries) VALUES (?, ?, ?, 0) "
         "ON CONFLICT (phone_tail) DO UPDATE SET code_hash = excluded.code_hash, "
         "expires = excluded.expires, tries = 0",
         (tail, hash_password(code), int(time.time()) + minutes * 60), commit=True)
    return code


def code_send_wait(tail: str) -> int:
    """Сколько секунд ждать до следующей отправки кода в Telegram (0 = можно)."""
    row = _run("SELECT sent_at, sends, window_start FROM patient_codes WHERE phone_tail = ?",
               (tail,), fetch="one")
    if not row:
        return 0
    now = int(time.time())
    sent_at, sends, window_start = (int(x or 0) for x in row)
    waits = [sent_at + CODE_RESEND_SECONDS - now]
    if sends >= CODE_MAX_SENDS_PER_HOUR:
        waits.append(window_start + 3600 - now)
    return max(0, *waits)


def _mark_code_sent(tail: str) -> None:
    now = int(time.time())
    row = _run("SELECT sends, window_start FROM patient_codes WHERE phone_tail = ?", (tail,),
               fetch="one")
    sends, start = (int(row[0] or 0), int(row[1] or 0)) if row else (0, 0)
    if now - start >= 3600:
        sends, start = 0, now
    _run("UPDATE patient_codes SET sent_at = ?, sends = ?, window_start = ? WHERE phone_tail = ?",
         (now, sends + 1, start, tail), commit=True)


def send_tg_code(tail: str, sid: int | None = None) -> tuple[str, int]:
    """Отправить код в Telegram. ("sent", 0) | ("no_chat", 0) | ("wait", сек) | ("error", 0)."""
    if not TG_TOKEN:
        return "no_chat", 0
    chats = chats_for_phone(tail, sid)
    if not chats:
        return "no_chat", 0
    wait = code_send_wait(tail)
    if wait:
        return "wait", wait
    code = issue_code(tail, TG_CODE_MINUTES)
    clinic = get_clinic().get("name")
    text = (f"🔐 Код для входа в личный кабинет{f' ({html.escape(clinic)})' if clinic else ''}:"
            f"\n\n<b>{code}</b>\n\nКод действует {TG_CODE_MINUTES} минут. Никому его не "
            "сообщайте, даже сотрудникам клиники. Если вы не входили в кабинет, просто "
            "не обращайте внимания на это сообщение.")
    sent = False
    for chat in chats:
        try:
            tg.send(TG_TOKEN, chat, text)
            sent = True
        except tg.TelegramError:
            pass
    _mark_code_sent(tail)
    return ("sent", 0) if sent else ("error", 0)


def check_code(tail: str, code: str) -> tuple[bool, str]:
    """Проверить код. (True, "") или (False, понятная причина)."""
    code = re.sub(r"\D", "", code or "")
    row = _run("SELECT code_hash, expires, tries FROM patient_codes WHERE phone_tail = ?",
               (tail,), fetch="one")
    if not row or not row[0] or int(row[1]) < time.time():
        return False, "Код устарел или еще не был отправлен. Получите новый код."
    if int(row[2]) >= CODE_MAX_TRIES:
        return False, "Слишком много неверных попыток. Получите новый код."
    if len(code) == CODE_DIGITS and verify_password(code, row[0]):
        _run("UPDATE patient_codes SET code_hash = '', expires = 0, tries = 0 "
             "WHERE phone_tail = ?", (tail,), commit=True)
        return True, ""
    _run("UPDATE patient_codes SET tries = tries + 1 WHERE phone_tail = ?", (tail,), commit=True)
    left = CODE_MAX_TRIES - int(row[2]) - 1
    return False, (f"Неверный код. Осталось попыток: {left}." if left
                   else "Неверный код. Попытки закончились, получите новый код.")


def finish_signup(signup: dict) -> tuple[int, bool]:
    """Подтвержденная регистрация: привязать к карточке, которую уже завел врач
    (тот же телефон и имя), или создать новую. Возвращает (id карточки, нашли ли старую)."""
    did, tail = signup["doctor_id"], signup["phone_tail"]
    same = [c for c in cards_by_phone(tail)
            if c["doctor_id"] == did and names_match(signup["name"], c["name"])]
    if same:
        pid, found = int(same[0]["id"]), True
        _run("UPDATE patient_cards SET portal_active = 1, birth_year = COALESCE(birth_year, ?) "
             "WHERE id = ?", (signup["birth_year"], pid), commit=True)
    else:
        pid, found = create_patient(did, signup["name"], signup["birth_year"], signup["phone"]), False
        _run("UPDATE patient_cards SET portal_active = 1 WHERE id = ?", (pid,), commit=True)
    # Telegram сразу подключаем к карточке: будут приходить напоминания о записях
    chats = chats_for_phone(tail, signup["id"])
    if chats and not tg_linked(pid):
        try:
            with closing(db_connect()) as conn:
                tg.link_chat(conn, USE_PG, pid, chats[0])
        except Exception:  # noqa: BLE001
            pass
    _run("DELETE FROM patient_signups WHERE id = ?", (signup["id"],), commit=True)
    return pid, found


def list_portal_visits(pid: int) -> list[tuple]:
    return _run("SELECT id, date, complaint, analysis, doctor_note FROM patients "
                "WHERE patient_id = ? ORDER BY id DESC", (pid,), fetch="all")


# --- 4b. ЗАПИСЬ НА ПРИЕМ (логика окон и защита от накладок в booking_core.py) ---
BOOKING_DAYS_AHEAD = 30        # на сколько дней вперед пациент видит окна
PATIENT_MIN_LEAD_MIN = 60      # пациент записывается не позже чем за час до приема
PATIENT_MAX_ACTIVE = 2         # сколько будущих записей может быть у пациента сразу
PATIENT_CANCEL_HOURS = 2       # пациент сам отменяет запись не позже чем за 2 часа
APPT_FIELDS = ("id", "doctor_id", "patient_id", "start_at", "minutes", "status", "note",
               "created_by", "patient_name", "phone")


def get_schedule(did: int) -> dict | None:
    row = _run("SELECT schedule FROM doctor_schedule WHERE doctor_id = ?", (did,), fetch="one")
    return bk.parse_schedule(row[0]) if row else None


def save_schedule(did: int, schedule: dict) -> None:
    raw = bk.dump_schedule(schedule)
    if _run("SELECT 1 FROM doctor_schedule WHERE doctor_id = ?", (did,), fetch="one"):
        _run("UPDATE doctor_schedule SET schedule = ?, updated = ? WHERE doctor_id = ?",
             (raw, _now(), did), commit=True)
    else:
        _run("INSERT INTO doctor_schedule (doctor_id, schedule, updated) VALUES (?, ?, ?)",
             (did, raw, _now()), commit=True)


def _appt_rows(where: str, params: tuple) -> list[dict]:
    rows = _run(
        "SELECT a.id, a.doctor_id, a.patient_id, a.start_at, a.minutes, a.status, a.note, "
        "a.created_by, c.name, c.phone FROM appointments a "
        f"LEFT JOIN patient_cards c ON c.id = a.patient_id WHERE {where} ORDER BY a.start_at",
        params, fetch="all",
    ) or []
    return [dict(zip(APPT_FIELDS, r)) for r in rows]


def list_appointments(did: int, day_from: date, day_to: date) -> list[dict]:
    """Записи врача с day_from по day_to включительно (и отмененные тоже)."""
    return _appt_rows("a.doctor_id = ? AND a.start_at >= ? AND a.start_at < ?",
                      (did, day_from.isoformat(), (day_to + timedelta(days=1)).isoformat()))


def list_patient_appointments(pid: int, upcoming: bool = True) -> list[dict]:
    if upcoming:
        return _appt_rows("a.patient_id = ? AND a.status = ? AND a.start_at >= ?",
                          (pid, bk.BOOKED, bk.to_str(bk.now_local())))
    return _appt_rows("a.patient_id = ?", (pid,))


def get_appointment(appt_id: int) -> dict | None:
    rows = _appt_rows("a.id = ?", (appt_id,))
    return rows[0] if rows else None


def busy_on_day(did: int, day: date) -> list[tuple[datetime, int]]:
    with closing(db_connect()) as conn:
        return bk.busy_on_day(conn, USE_PG, did, day)


def book_appointment(did: int, pid: int, start: datetime, minutes: int, by: str,
                     note: str = "") -> int:
    """Записать пациента. При накладке бросает bk.BookingError с понятным текстом."""
    with closing(db_connect()) as conn:
        return bk.book(conn, USE_PG, did, pid, start, minutes, by, note)


def set_appt_status(appt_id: int, did: int, status: str) -> None:
    _run("UPDATE appointments SET status = ?, changed = ? WHERE id = ? AND doctor_id = ?",
         (status, bk.to_str(bk.now_local()), appt_id, did), commit=True)


def patient_cancel_appointment(appt_id: int, pid: int) -> str | None:
    """Отмена пациентом. Возвращает текст ошибки или None при успехе."""
    a = get_appointment(appt_id)
    if not a or a["patient_id"] != pid or a["status"] != bk.BOOKED:
        return "Запись не найдена"
    if bk.from_str(a["start_at"]) - bk.now_local() < timedelta(hours=PATIENT_CANCEL_HOURS):
        return (f"До приема меньше {PATIENT_CANCEL_HOURS} ч: отменить можно только "
                "по телефону клиники")
    _run("UPDATE appointments SET status = ?, changed = ? WHERE id = ? AND patient_id = ? "
         "AND status = ?", (bk.CANCELLED, bk.to_str(bk.now_local()), appt_id, pid, bk.BOOKED),
         commit=True)
    return None


def day_free_slots(did: int, schedule: dict, day: date,
                   lead_minutes: int = 0) -> list[datetime]:
    not_before = bk.now_local() + timedelta(minutes=lead_minutes)
    if day < not_before.date():
        return []
    return bk.free_slots(schedule, day, busy_on_day(did, day), not_before)


def nearest_free_days(did: int, schedule: dict, start: date, lead_minutes: int,
                      limit: int = 3) -> list[tuple[date, int]]:
    """Ближайшие дни со свободными окнами: [(день, сколько окон)]."""
    found = []
    today = bk.now_local().date()
    last = today + timedelta(days=BOOKING_DAYS_AHEAD)
    day = max(start, today)
    while day <= last and len(found) < limit:
        if bk.grid_slots(schedule, day):
            n = len(day_free_slots(did, schedule, day, lead_minutes))
            if n:
                found.append((day, n))
        day += timedelta(days=1)
    return found


# --- 4c. НАПОМИНАНИЯ В TELEGRAM (логика в telegram_core.py) ---
# Токен бота задается в Secrets: TELEGRAM_BOT_TOKEN. Без него все про Telegram скрыто.
TG_TOKEN = (get_setting("TELEGRAM_BOT_TOKEN") or "").strip()


@st.cache_data(ttl=600, show_spinner=False)
def _tg_bot_name(token: str) -> str | None:
    return tg.bot_username(token)


def tg_bot() -> str | None:
    """Имя бота (без @), если Telegram настроен и токен верный."""
    return _tg_bot_name(TG_TOKEN) if TG_TOKEN else None


def tg_notify(appt_id: int) -> None:
    """Сразу сообщить пациенту о записи или отмене. Ошибки не мешают работе:
    если сообщение не ушло, его отправит GitHub Actions при следующем запуске."""
    if not TG_TOKEN:
        return
    try:
        with closing(db_connect()) as conn:
            tg.notify_appointment(conn, USE_PG, TG_TOKEN, appt_id)
    except Exception:  # noqa: BLE001
        pass


def tg_linked(pid: int) -> bool:
    with closing(db_connect()) as conn:
        return bool(tg.card_chat(conn, USE_PG, pid))


def tg_link_for(pid: int) -> str | None:
    bot = tg_bot()
    if not bot:
        return None
    with closing(db_connect()) as conn:
        return tg.link_url(bot, tg.link_code(conn, USE_PG, pid))


def tg_unlink(pid: int) -> None:
    with closing(db_connect()) as conn:
        tg.unlink(conn, USE_PG, pid)


def tg_check() -> None:
    """Прочитать новые сообщения боту (пациент только что нажал «Старт»)."""
    try:
        with closing(db_connect()) as conn:
            tg.process_updates(conn, USE_PG, TG_TOKEN)
    except Exception:  # noqa: BLE001
        pass


def tg_linked_count() -> int:
    row = _run("SELECT COUNT(*) FROM patient_cards WHERE tg_chat_id IS NOT NULL", fetch="one")
    return int(row[0]) if row else 0


def appt_when(start_at: str) -> str:
    """'2026-12-10 09:30' -> 'Чт, 10.12.2026 в 09:30'."""
    dt = bk.from_str(start_at)
    return f"{bk.WEEKDAYS[dt.weekday()]}, {dt:%d.%m.%Y} в {dt:%H:%M}"


def day_title(day: date) -> str:
    return f"{bk.WEEKDAYS_FULL[day.weekday()]}, {day:%d.%m.%Y}"


# --- 5. PDF ---
FONT_CANDIDATES = [
    (BASE_DIR / "fonts" / "DejaVuSans.ttf", BASE_DIR / "fonts" / "DejaVuSans-Bold.ttf"),
    (BASE_DIR / "DejaVuSans.ttf", BASE_DIR / "DejaVuSans-Bold.ttf"),
    # Linux / Streamlit Cloud при наличии packages.txt с fonts-dejavu-core
    (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
     Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
]

# Эмодзи и прочие символы вне BMP-блоков, которых нет в DejaVu
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002700-\U000027BF\U0001F900-\U0001F9FF"
    "\U00002600-\U000026FF\U0000FE0F\U0000200D]"
)

# Цвета протокола (RGB)
PDF_ACCENT = (14, 116, 144)      # фирменный бирюзовый: шапка, заголовки
PDF_DOCTOR = (21, 128, 61)       # зеленый: заключение врача
PDF_AI = (100, 116, 139)         # серо-синий: заключение ИИ
PDF_TEXT = (30, 41, 59)
PDF_MUTED = (100, 116, 139)
PDF_LIGHT = (241, 245, 249)
PDF_WARN_BG = (254, 243, 199)
PDF_WARN_BORDER = (217, 119, 6)


def _find_fonts() -> tuple[Path | None, Path | None]:
    for regular, bold in FONT_CANDIDATES:
        if regular.exists():
            return regular, (bold if bold.exists() else None)
    return None, None


def _strip_md(text: str) -> str:
    """Убирает эмодзи и разметку Markdown, пробелы по краям не трогает."""
    text = _EMOJI_RE.sub("", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\w)[*_](\S.*?)[*_](?!\w)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return text


def _clean_inline(text: str) -> str:
    return _strip_md(text).strip()


def _hex_rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def _ru_date(date: str) -> str:
    """«2026-12-08 14:30» → «08.12.2026 14:30»."""
    try:
        fmt = "%Y-%m-%d %H:%M" if len(date) > 10 else "%Y-%m-%d"
        dt = datetime.strptime(date, fmt)
        return dt.strftime("%d.%m.%Y %H:%M" if len(date) > 10 else "%d.%m.%Y")
    except (TypeError, ValueError):
        return date or ""


def years_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} год"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} года"
    return f"{n} лет"


class ProtocolPDF(FPDF):
    """A4 с нижним колонтитулом: клиника, номер протокола, страница."""

    def __init__(self, family: str, prep, footer_text: str):
        super().__init__(format="A4")
        self.family, self.prep, self.footer_text = family, prep, footer_text

    def footer(self) -> None:
        self.set_y(-13)
        self.set_draw_color(*PDF_LIGHT)
        self.set_line_width(0.3)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(1.5)
        self.set_font(self.family, "", 7.5)
        self.set_text_color(*PDF_MUTED)
        y = self.get_y()
        self.cell(self.epw * 0.8, 4, self.prep(self.footer_text))
        self.set_xy(self.l_margin, y)
        self.cell(0, 4, f"Стр. {self.page_no()} из {{nb}}", align="R")


def _new_pdf(footer: str) -> tuple[ProtocolPDF, object, str]:
    """Пустой фирменный A4: шрифты, поля, первая страница. Возвращает (pdf, prep, family)."""
    regular, bold = _find_fonts()
    if regular:
        prep = _strip_md
    else:
        # Без юникод-шрифта кириллица не отобразится: предупреждаем в интерфейсе
        def prep(t: str) -> str:
            return _strip_md(t).encode("latin-1", "replace").decode("latin-1")

    family = "DejaVu" if regular else "Helvetica"
    pdf = ProtocolPDF(family, prep, footer)
    if regular:
        pdf.add_font("DejaVu", "", str(regular))
        pdf.add_font("DejaVu", "B", str(bold or regular))
    pdf.set_margins(15, 14, 15)
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()
    return pdf, prep, family


def _pdf_clinic_header(pdf: ProtocolPDF, clinic: dict, prep, font) -> None:
    """Шапка клиники: логотип, название, контакты и бирюзовая линия."""
    L, W = pdf.l_margin, pdf.epw
    clinic_name = (clinic.get("name") or "").strip() or "StomaAI PRO"
    top = pdf.get_y()
    text_x = L
    logo_b64 = clinic.get("logo") or ""
    if logo_b64:
        try:
            logo = Image.open(io.BytesIO(base64.b64decode(logo_b64)))
            ratio = logo.width / max(logo.height, 1)
            lh = 20.0
            lw = min(lh * ratio, 45.0)
            lh = lw / ratio
            pdf.image(logo, x=L, y=top, w=lw, h=lh)
            text_x = L + lw + 5
        except Exception:  # noqa: BLE001  битый логотип не должен ломать документ
            text_x = L
    pdf.set_xy(text_x, top)
    font(15, "B", PDF_ACCENT)
    pdf.multi_cell(L + W - text_x, 7, prep(clinic_name), new_x="LEFT", new_y="NEXT")
    contacts = [clinic.get("address"), clinic.get("phone")]
    contacts = [c.strip() for c in contacts if (c or "").strip()]
    font(9, "", PDF_MUTED)
    if contacts:
        pdf.multi_cell(L + W - text_x, 4.6, prep("   ·   ".join(contacts)),
                       new_x="LEFT", new_y="NEXT")
    for extra in (clinic.get("extra") or "").strip().splitlines():
        if extra.strip():
            pdf.multi_cell(L + W - text_x, 4.6, prep(extra.strip()), new_x="LEFT", new_y="NEXT")
    bottom = max(pdf.get_y(), top + (20 if text_x > L else 0)) + 3
    pdf.set_fill_color(*PDF_ACCENT)
    pdf.rect(L, bottom, W, 0.9, style="F")
    pdf.set_xy(L, bottom + 5)


def _pdf_info_box(pdf: ProtocolPDF, rows: list[tuple[str, str, str, str]], prep, font) -> None:
    """Серый блок «подпись: значение» в две колонки (данные пациента)."""
    L, W = pdf.l_margin, pdf.epw
    box_y = pdf.get_y()
    row_h, half = 10.5, W / 2
    pdf.set_fill_color(*PDF_LIGHT)
    pdf.rect(L, box_y, W, row_h * len(rows) + 3, style="F")
    for i, (l1, v1, l2, v2) in enumerate(rows):
        y = box_y + 2 + i * row_h
        for j, (label, value) in enumerate(((l1, v1), (l2, v2))):
            x = L + 4 + j * half
            pdf.set_xy(x, y)
            font(7.5, "", PDF_MUTED)
            pdf.cell(half - 8, 3.8, label.upper())
            pdf.set_xy(x, y + 3.9)
            font(10.5, "B", PDF_TEXT)
            pdf.cell(half - 8, 5.5, prep(str(value))[:60])
    pdf.set_xy(L, box_y + row_h * len(rows) + 3)
    pdf.ln(2)


def build_pdf(visit: dict, patient: dict, doctor_name: str | None, clinic: dict) -> bytes:
    """Фирменный протокол консультации.

    visit: id, date, complaint, analysis, doctor_note
           (+ для рентгена: kind="xray", image — снимок JPEG в base64)
    patient: name, birth_year, phone, dental_formula
    clinic: name, address, phone, extra, logo (PNG в base64)
    """
    is_xray = visit.get("kind") == "xray"
    number = f"{'Рентген' if is_xray else 'Протокол'} № {visit.get('id', '')}"
    clinic_name = (clinic.get("name") or "").strip() or "StomaAI PRO"
    footer = f"{clinic_name} · {number} · сформирован в StomaAI PRO"
    pdf, prep, family = _new_pdf(footer)
    L, W = pdf.l_margin, pdf.epw

    def font(size: float, style: str = "", color=PDF_TEXT) -> None:
        pdf.set_font(family, style, size)
        pdf.set_text_color(*color)

    def para(text: str, size: float = 10, style: str = "", color=PDF_TEXT, h: float = 5.2,
             align: str = "L") -> None:
        font(size, style, color)
        # new_x/new_y обязательны: иначе курсор остается справа и следующая
        # multi_cell(0, ...) падает с "Not enough horizontal space"
        pdf.multi_cell(0, h, prep(text).strip(), new_x="LMARGIN", new_y="NEXT", align=align)

    def need(space: float) -> None:
        """Перенести блок на новую страницу, если он не помещается целиком."""
        if pdf.get_y() + space > pdf.h - pdf.b_margin:
            pdf.add_page()

    def section(title: str, color, note: str | None = None) -> None:
        need(22)
        pdf.ln(3)
        y = pdf.get_y()
        pdf.set_fill_color(*color)
        pdf.rect(L, y, 1.6, 7, style="F")
        pdf.set_xy(L + 4, y)
        font(11.5, "B", color)
        pdf.cell(0, 7, prep(title), new_x="LMARGIN", new_y="NEXT")
        if note:
            para(note, 8, "", PDF_MUTED, 4)
        pdf.ln(1.5)

    def rich(text: str, size: float = 10, style: str = "", indent: float = 0,
             bullet: str | None = None, h: float = 5.2) -> None:
        """Строка с **жирными** фрагментами и висячим отступом для списков."""
        text = _EMOJI_RE.sub("", text).lstrip()
        pdf.set_left_margin(L + indent)
        pdf.set_x(L + indent)
        if bullet:
            font(size, "B", PDF_ACCENT)
            pdf.cell(4.5, h, bullet)
            pdf.set_left_margin(L + indent + 4.5)
        for i, part in enumerate(re.split(r"\*\*(.+?)\*\*", text)):
            if not part:
                continue
            font(size, "B" if (i % 2 or style == "B") else "", PDF_TEXT)
            pdf.write(h, prep(part))
        pdf.ln(h)
        pdf.set_left_margin(L)
        pdf.set_x(L)

    def markdown(md: str) -> None:
        for raw in md.splitlines():
            line = raw.rstrip()
            if not line.strip():
                pdf.ln(1.8)
                continue
            if re.fullmatch(r"\s*([-*_])\1{2,}\s*", line):  # --- разделитель
                y = pdf.get_y() + 1
                pdf.set_draw_color(*PDF_LIGHT)
                pdf.set_line_width(0.4)
                pdf.line(L, y, L + W, y)
                pdf.ln(3)
                continue
            if line.lstrip().startswith("|"):  # таблица Markdown: строкой через «·»
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                    continue
                rich("  ·  ".join(c for c in cells if c), 9.5)
                continue
            m = re.match(r"\s*(#{1,6})\s+(.*)", line)
            if m:
                need(14)
                pdf.ln(1.5)
                size = {1: 12.5, 2: 12, 3: 11}.get(len(m.group(1)), 10.5)
                rich(m.group(2).replace("**", ""), size, "B", h=6.2)
                continue
            m = re.match(r"(\s*)(?:[-*+•]|(\d+[.)]))\s+(.*)", line)
            if m:
                level = min(len(m.group(1).expandtabs(4)) // 2, 4)
                bullet = f"{m.group(2)}" if m.group(2) else ("•" if level == 0 else "–")
                if m.group(2):
                    rich(f"**{m.group(2)}** {m.group(3)}", 10, indent=4 * level)
                else:
                    rich(m.group(3), 10, indent=4 * level, bullet=bullet)
                continue
            s = line.strip()
            is_bold = s.startswith("**") and s.endswith("**") and s.count("**") == 2
            rich(s.strip("*") if is_bold else s, 10, "B" if is_bold else "")

    # ---------- Шапка клиники ----------
    _pdf_clinic_header(pdf, clinic, prep, font)

    # ---------- Заголовок ----------
    font(16, "B", PDF_TEXT)
    pdf.cell(0, 8, "ОПИСАНИЕ РЕНТГЕНОВСКОГО СНИМКА" if is_xray else "ПРОТОКОЛ КОНСУЛЬТАЦИИ",
             align="C", new_x="LMARGIN", new_y="NEXT")
    font(9, "", PDF_MUTED)
    pdf.cell(0, 5, prep(f"{number} от {_ru_date(str(visit.get('date', '')))[:10]}"),
             align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    # ---------- Данные пациента ----------
    year = patient.get("birth_year")
    age = f"{year} ({years_word(datetime.now().year - int(year))})" if year else "—"
    rows = [
        ("Пациент", patient.get("name") or "—",
         "Дата снимка" if is_xray else "Дата визита", _ru_date(str(visit.get("date", "")))),
        ("Год рождения", age, "Лечащий врач", doctor_name or "—"),
        ("Телефон", patient.get("phone") or "—", number.split(" №")[0] + " №",
         str(visit.get("id", ""))),
    ]
    _pdf_info_box(pdf, rows, prep, font)

    # ---------- Жалобы ----------
    if (visit.get("complaint") or "").strip():
        section("Снимок и вопрос врача" if is_xray else "Клиническая картина и жалобы",
                PDF_ACCENT)
        para(visit["complaint"], 10)

    # ---------- Рентген-снимок ----------
    if visit.get("image"):
        try:
            shot = Image.open(io.BytesIO(base64.b64decode(visit["image"])))
            ratio = shot.width / max(shot.height, 1)
            iw = W
            ih = iw / ratio
            if ih > 110:                       # высокий снимок не растягиваем на всю страницу
                ih, iw = 110.0, 110.0 * ratio
            section("Рентгеновский снимок", PDF_ACCENT)
            need(ih + 4)
            pdf.image(shot, x=L + (W - iw) / 2, y=pdf.get_y(), w=iw, h=ih)
            pdf.set_y(pdf.get_y() + ih + 2)
        except Exception:  # noqa: BLE001  битый снимок не должен ломать документ
            pass

    # ---------- Зубная формула ----------
    formula = parse_formula(patient.get("dental_formula"))
    if formula:
        section("Зубная формула (FDI)", PDF_ACCENT,
                f"По данным карточки пациента на {datetime.now():%d.%m.%Y}")
        need(34)
        cw, y0 = W / 16, pdf.get_y()
        pdf.set_line_width(0.2)

        def tooth_row(teeth: list[int], y: float, numbers_on_top: bool) -> None:
            num_y, code_y = (y, y + 4.5) if numbers_on_top else (y + 7.5, y)
            for i, t in enumerate(teeth):
                x = L + i * cw
                code = formula.get(str(t), "")
                pdf.set_draw_color(203, 213, 225)
                if code:
                    pdf.set_fill_color(*_hex_rgb(STATUS_COLORS.get(code, "#ffffff")))
                    pdf.rect(x, code_y, cw, 7.5, style="DF")
                else:
                    pdf.rect(x, code_y, cw, 7.5, style="D")
                pdf.set_xy(x, code_y)
                font(9.5, "B", PDF_TEXT)
                pdf.cell(cw, 7.5, code, align="C")
                pdf.set_xy(x, num_y)
                font(7, "", PDF_MUTED)
                pdf.cell(cw, 4.5, str(t), align="C")

        tooth_row(UPPER_TEETH, y0, True)
        tooth_row(LOWER_TEETH, y0 + 14, False)
        pdf.set_draw_color(*PDF_TEXT)
        pdf.set_line_width(0.5)
        pdf.line(L + 8 * cw, y0 + 2, L + 8 * cw, y0 + 24)       # середина челюсти
        pdf.line(L, y0 + 13, L + W, y0 + 13)
        pdf.set_xy(L, y0 + 27)
        used = [k for k in TOOTH_STATUSES if k in formula.values()]
        para("Обозначения: " + "; ".join(f"{k} — {TOOTH_STATUSES[k]}" for k in used),
             8, "", PDF_MUTED, 4)

    # ---------- Заключение врача ----------
    section("Заключение врача", PDF_DOCTOR, "Диагноз и назначения лечащего врача")
    note = (visit.get("doctor_note") or "").strip()
    if note:
        markdown(note)
    else:
        para("Врач пока не добавил заключение в программе. Место для записи от руки:",
             9, "", PDF_MUTED)
        pdf.set_draw_color(203, 213, 225)
        pdf.set_line_width(0.2)
        for _ in range(4):
            pdf.ln(8)
            pdf.line(L, pdf.get_y(), L + W, pdf.get_y())
        pdf.ln(2)

    # ---------- Заключение ИИ ----------
    if is_xray:
        section("Предварительное описание снимка ИИ", PDF_AI, xr.DISCLAIMER)
    else:
        section("Заключение ИИ (ознакомительное)", PDF_AI,
                "Подготовлено искусственным интеллектом StomaAI PRO. Не является диагнозом "
                "и не заменяет осмотр врача.")
    markdown(visit.get("analysis") or "")

    # ---------- Предупреждение ----------
    pdf.ln(4)
    need(22)
    pdf.set_fill_color(*PDF_WARN_BG)
    pdf.set_draw_color(*PDF_WARN_BORDER)
    pdf.set_line_width(0.3)
    font(8.5, "", PDF_TEXT)
    pdf.multi_cell(
        0, 4.4,
        prep("ВНИМАНИЕ. Заключение ИИ носит ознакомительный характер и не является медицинским "
             "заключением. Окончательный диагноз и лечение определяет лечащий врач после "
             "очного осмотра. Применение любых препаратов возможно только после очной "
             "консультации и назначения врача."),
        border=1, fill=True, padding=3, new_x="LMARGIN", new_y="NEXT",
    )

    # ---------- Подпись и печать ----------
    pdf.ln(8)
    need(36)
    y = pdf.get_y()
    pdf.set_draw_color(*PDF_TEXT)
    pdf.set_line_width(0.3)
    font(9, "", PDF_MUTED)
    pdf.set_xy(L, y)
    pdf.cell(0, 5, "Лечащий врач")
    pdf.line(L, y + 16, L + 70, y + 16)
    pdf.set_xy(L, y + 17)
    font(8, "", PDF_MUTED)
    pdf.cell(70, 4, "(подпись)", align="C")
    pdf.set_xy(L + 75, y + 11)
    font(10, "B", PDF_TEXT)
    pdf.cell(60, 5, prep(doctor_name or ""))
    pdf.set_xy(L, y + 25)
    font(9, "", PDF_MUTED)
    pdf.cell(0, 5, f"Дата: {datetime.now():%d.%m.%Y}")
    # место для печати
    cx = L + W - 36
    pdf.set_draw_color(*PDF_MUTED)
    pdf.set_line_width(0.3)
    with pdf.local_context():
        pdf.set_dash_pattern(dash=1.2, gap=1.2)
        pdf.ellipse(cx, y - 1, 32, 32, style="D")
    pdf.set_xy(cx, y + 12.5)
    font(9, "B", PDF_MUTED)
    pdf.cell(32, 5, "М.П.", align="C")

    return bytes(pdf.output())


@st.cache_data(show_spinner=False, max_entries=300)
def cached_pdf(visit: dict, patient: dict, doctor_name: str | None, clinic: dict) -> bytes:
    return build_pdf(visit, patient, doctor_name, clinic)


def build_estimate_pdf(plan_d: dict, items: list[dict], patient: dict, doctor_name: str | None,
                       clinic: dict, cur: str) -> bytes:
    """Фирменная смета: план лечения по фазам I–IV, суммы, подписи врача и пациента.

    plan_d: id, title, status, discount, note, created
    items: строки плана (phase, tooth, name, qty, price, discount, done, paid)
    """
    clinic_name = (clinic.get("name") or "").strip() or "StomaAI PRO"
    footer = f"{clinic_name} · Смета № {plan_d.get('id', '')} · сформирована в StomaAI PRO"
    pdf, prep, family = _new_pdf(footer)
    L, W = pdf.l_margin, pdf.epw

    def font(size: float, style: str = "", color=PDF_TEXT) -> None:
        pdf.set_font(family, style, size)
        pdf.set_text_color(*color)

    def para(text: str, size: float = 10, style: str = "", color=PDF_TEXT, h: float = 5.2) -> None:
        font(size, style, color)
        pdf.multi_cell(0, h, prep(text).strip(), new_x="LMARGIN", new_y="NEXT")

    def need(space: float) -> None:
        if pdf.get_y() + space > pdf.h - pdf.b_margin:
            pdf.add_page()

    def m(n) -> str:
        return plan.money(n, cur)

    _pdf_clinic_header(pdf, clinic, prep, font)

    font(16, "B", PDF_TEXT)
    pdf.cell(0, 8, "ПЛАН ЛЕЧЕНИЯ И СМЕТА", align="C", new_x="LMARGIN", new_y="NEXT")
    font(9, "", PDF_MUTED)
    pdf.cell(0, 5, prep(f"№ {plan_d.get('id', '')} от {_ru_date(str(plan_d.get('created', '')))[:10]}"
                        f" · {plan_d.get('title') or ''}"),
             align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    year = patient.get("birth_year")
    age = f"{year} ({years_word(datetime.now().year - int(year))})" if year else "—"
    status = plan.STATUSES.get(plan_d.get("status"), "").split(" (")[0]
    _pdf_info_box(pdf, [
        ("Пациент", patient.get("name") or "—", "Лечащий врач", doctor_name or "—"),
        ("Год рождения", age, "Статус плана", _strip_md(status).strip() or "—"),
        ("Телефон", patient.get("phone") or "—", "Дата сметы", f"{datetime.now():%d.%m.%Y}"),
    ], prep, font)

    totals = plan.plan_totals(items, plan_d.get("discount") or 0)
    show_status = any(i.get("done") or i.get("paid") for i in items)
    # ширины колонок, мм: № | Зуб | Услуга | Кол. | Цена | Скидка | Сумма | [Отметки]
    widths = [7, 15, 0, 10, 25, 15, 27] + ([19] if show_status else [])
    widths[2] = W - sum(widths)
    heads = ["№", "Зуб", "Услуга", "Кол.", "Цена", "Скидка", "Сумма"] + (
        ["Отметки"] if show_status else [])
    aligns = ["C", "C", "L", "C", "R", "C", "R"] + (["C"] if show_status else [])

    n = 0
    for ph, title in plan.PHASES.items():
        ph_items = [i for i in items if plan.to_int(i.get("phase"), 2) == ph]
        if not ph_items:
            continue
        need(28)
        pdf.ln(3)
        y = pdf.get_y()
        pdf.set_fill_color(*PDF_ACCENT)
        pdf.rect(L, y, 1.6, 7, style="F")
        pdf.set_xy(L + 4, y)
        sub = prep(m(totals["by_phase"].get(ph, 0)))
        font(10, "B", PDF_TEXT)
        sub_w = pdf.get_string_width(sub) + 4
        size = 11.0
        font(size, "B", PDF_ACCENT)
        while size > 8 and pdf.get_string_width(prep(title)) > W - 4 - sub_w:
            size -= 0.5
            font(size, "B", PDF_ACCENT)
        pdf.cell(W - 4 - sub_w, 7, prep(title))
        font(10, "B", PDF_TEXT)
        pdf.cell(sub_w, 7, sub, align="R", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1.5)
        font(8.5, "", PDF_TEXT)
        pdf.set_draw_color(203, 213, 225)
        pdf.set_fill_color(255, 255, 255)   # иначе строки зальются цветом полоски фазы
        pdf.set_line_width(0.2)
        with pdf.table(col_widths=widths, width=W, text_align=aligns, line_height=4.6,
                       borders_layout="HORIZONTAL_LINES", padding=1.2,
                       headings_style=FontFace(emphasis="BOLD", size_pt=7.5, color=PDF_MUTED,
                                               fill_color=PDF_LIGHT)) as table:
            row = table.row()
            for h in heads:
                row.cell(h)
            for it in ph_items:
                n += 1
                row = table.row()
                disc = plan.to_int(it.get("discount"))
                cells = [str(n), it.get("tooth") or "—", prep(it.get("name") or ""),
                         str(plan.to_int(it.get("qty"), 1)), m(it.get("price")),
                         f"{disc}%" if disc else "—", m(plan.item_sum(it))]
                if show_status:
                    marks = [w for w, f in (("выполн.", it.get("done")), ("оплач.", it.get("paid")))
                             if f]
                    cells.append(", ".join(marks) or "—")
                for c in cells:
                    row.cell(prep(c))

    if not items:
        para("В плане пока нет услуг.", 10, "", PDF_MUTED)

    # ---------- Итоги ----------
    pdf.ln(5)
    lines = [("Сумма по прайсу", m(totals["gross"]), False)]
    if totals["discount"]:
        pd = plan.to_int(plan_d.get("discount"))
        label = "Скидка" + (f" (в т.ч. общая {pd}%)" if pd else "")
        lines.append((label, "−" + m(totals["discount"]), False))
    lines.append(("ИТОГО К ОПЛАТЕ", m(totals["total"]), True))
    if totals["paid"]:
        lines.append(("Оплачено", m(totals["paid"]), False))
        lines.append(("Осталось оплатить", m(totals["remaining"]), True))
    need(9 * len(lines) + 6)
    box_w = 105
    x0 = L + W - box_w
    y = pdf.get_y()
    pdf.set_fill_color(*PDF_LIGHT)
    pdf.rect(x0, y, box_w, 7.5 * len(lines) + 4, style="F")
    pdf.set_xy(x0, y + 2)
    for label, value, strong in lines:
        font(11 if strong else 9.5, "B" if strong else "", PDF_ACCENT if strong else PDF_TEXT)
        pdf.set_x(x0 + 4)
        pdf.cell(box_w * 0.5, 7.5, prep(label))
        pdf.cell(box_w * 0.5 - 8, 7.5, prep(value), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(y + 7.5 * len(lines) + 6)

    if (plan_d.get("note") or "").strip():
        need(16)
        pdf.ln(2)
        para("Комментарий врача", 10, "B", PDF_DOCTOR)
        para(plan_d["note"], 9.5)

    pdf.ln(4)
    need(20)
    pdf.set_fill_color(*PDF_WARN_BG)
    pdf.set_draw_color(*PDF_WARN_BORDER)
    pdf.set_line_width(0.3)
    font(8.5, "", PDF_TEXT)
    pdf.multi_cell(
        0, 4.4,
        prep("Смета предварительная. Объем лечения и стоимость могут измениться, если при "
             "лечении изменится клиническая ситуация; об этом врач сообщит заранее. "
             "Окончательный план лечения определяет лечащий врач после очного осмотра."),
        border=1, fill=True, padding=3, new_x="LMARGIN", new_y="NEXT",
    )

    # ---------- Подписи ----------
    pdf.ln(10)
    need(30)
    y = pdf.get_y()
    half = W / 2
    pdf.set_draw_color(*PDF_TEXT)
    pdf.set_line_width(0.3)
    for j, (label, name) in enumerate((("Лечащий врач", doctor_name or ""),
                                       ("С планом и сметой ознакомлен(а), согласен(на)",
                                        patient.get("name") or ""))):
        x = L + j * half
        pdf.set_xy(x, y)
        font(8.5, "", PDF_MUTED)
        pdf.cell(half - 8, 5, prep(label))
        pdf.line(x, y + 16, x + half - 10, y + 16)
        pdf.set_xy(x, y + 17)
        font(8, "", PDF_MUTED)
        pdf.cell(half - 10, 4, prep(f"(подпись)   {name}"))
    pdf.set_xy(L, y + 24)
    font(9, "", PDF_MUTED)
    pdf.cell(0, 5, f"Дата: {datetime.now():%d.%m.%Y}")
    return bytes(pdf.output())


@st.cache_data(show_spinner=False, max_entries=200)
def cached_estimate_pdf(plan_d: dict, items: list[dict], patient: dict, doctor_name: str | None,
                        clinic: dict, cur: str) -> bytes:
    return build_estimate_pdf(plan_d, items, patient, doctor_name, clinic, cur)


def safe_filename(text: str) -> str:
    text = re.sub(r"[^\w\-]+", "_", text, flags=re.UNICODE).strip("_")
    return text[:40] or "patient"


# --- 6. GEMINI ---
@st.cache_resource(show_spinner=False)
def get_client(api_key: str) -> genai.Client:
    return genai.Client(api_key=api_key)


def prepare_image(uploaded) -> Image.Image:
    img = Image.open(uploaded)
    img = img.convert("RGB")
    img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    return img


CHAT_IMAGE_SIDE = 1024         # px: копия снимка, которая хранится в базе для чата
CHAT_MAX_QUESTION = 2000       # символов в одном вопросе
CHAT_HISTORY_LIMIT = 20        # сколько последних сообщений чата отправлять в ИИ
CHAT_INSTRUCTION = """
РЕЖИМ УТОЧНЕНИЙ ПО СЛУЧАЮ:
Выше в диалоге уже есть данные случая и твое заключение. Теперь лечащий врач задает
уточняющие вопросы по этому же случаю. Отвечай коротко и по существу вопроса,
не повторяй заключение целиком, опирайся на данные случая и снимок. Если данных
для ответа не хватает, скажи, что нужно уточнить или дообследовать.
"""


def image_to_b64(img: Image.Image) -> str:
    small = img.copy()
    small.thumbnail((CHAT_IMAGE_SIDE, CHAT_IMAGE_SIDE))
    buf = io.BytesIO()
    small.save(buf, format="JPEG", quality=82)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def case_context(patient: dict | None, clinical_desc: str) -> str:
    """Данные случая для ИИ. Только возраст, анамнез, формула и жалобы:
    ФИО, телефон и заметки врача в ИИ не отправляются."""
    lines = []
    if patient and patient.get("birth_year"):
        lines.append(f"ВОЗРАСТ: {datetime.now().year - int(patient['birth_year'])} лет")
    if patient and (patient.get("anamnesis") or "").strip():
        lines.append(f"АНАМНЕЗ (аллергии, болезни, препараты): {patient['anamnesis'].strip()}")
    summary = formula_summary(parse_formula(patient.get("dental_formula"))) if patient else ""
    if summary:
        lines.append(f"ЗУБНАЯ ФОРМУЛА (FDI): {summary}")
    lines.append(f"КЛИНИКА: {clinical_desc or '(описание не указано, анализ по снимку)'}")
    return "\n".join(lines)


def _response_text(resp) -> str:
    text = resp.text
    if not text:
        reason = ""
        if resp.candidates:
            reason = str(resp.candidates[0].finish_reason)
        raise RuntimeError(f"Модель вернула пустой ответ {reason}".strip())
    return text


def run_analysis(patient: dict | None, clinical_desc: str, img: Image.Image | None) -> str:
    """patient: карточка (dict) или None. ФИО и телефон в ИИ не отправляются."""
    client = get_client(API_KEY)
    # Данные пациента передаются отдельной частью, а промпт идет как системная
    # инструкция: так текст жалоб не может «переписать» правила модели.
    contents: list = [case_context(patient, clinical_desc)]
    if img is not None:
        contents.append(img)

    resp = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=ULTRA_PROMPT + SAFETY_ADDENDUM,
            temperature=0.3,
        ),
    )
    return _response_text(resp)


def run_chat(patient: dict | None, complaint: str, analysis: str, img: Image.Image | None,
             history: list[tuple[str, str]], question: str) -> str:
    """Уточняющий вопрос врача по визиту. Модель получает тот же системный промпт,
    данные случая (без ФИО и телефона), снимок, свое заключение и историю чата."""
    client = get_client(API_KEY)
    first = [types.Part.from_text(text=case_context(patient, complaint))]
    if img is not None:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        first.append(types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg"))
    contents = [
        types.Content(role="user", parts=first),
        types.Content(role="model", parts=[types.Part.from_text(text=analysis)]),
    ]
    for role, text in history[-CHAT_HISTORY_LIMIT:]:
        contents.append(types.Content(role="model" if role == "model" else "user",
                                      parts=[types.Part.from_text(text=text)]))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=question)]))
    resp = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=ULTRA_PROMPT + SAFETY_ADDENDUM + CHAT_INSTRUCTION,
            temperature=0.3,
        ),
    )
    return _response_text(resp)


def run_plan_draft(patient: dict | None, complaint: str, analysis: str, doctor_note: str,
                   services: list[dict]) -> tuple[list[dict], list[str]]:
    """Черновик плана лечения по заключению визита. Отдельная инструкция (не ULTRA_PROMPT):
    ИИ выбирает услуги только из прайс-листа и отвечает в JSON. ФИО и телефон не отправляются."""
    client = get_client(API_KEY)
    parts = [case_context(patient, complaint), "ЗАКЛЮЧЕНИЕ ИИ:\n" + (analysis or "")]
    if (doctor_note or "").strip():
        parts.append("ЗАКЛЮЧЕНИЕ ВРАЧА (главнее заключения ИИ):\n" + doctor_note.strip())
    parts.append("ПРАЙС-ЛИСТ КЛИНИКИ:\n" + plan.price_list_for_ai(services))
    resp = client.models.generate_content(
        model=MODEL_NAME,
        contents=["\n\n".join(parts)],
        config=types.GenerateContentConfig(
            system_instruction=plan.AI_PLAN_INSTRUCTION,
            temperature=0.2,
            response_mime_type="application/json",
        ),
    )
    return plan.parse_ai_plan(_response_text(resp), services)


XRAY_STORE_SIDE = 1600         # px: копия рентгена в базе (для просмотра и PDF)


def prepare_xray(uploaded) -> Image.Image:
    """Открывает рентген. 16-битные PNG/TIFF (частый формат рентгенов) приводим
    к 8 битам с растяжением яркости, иначе снимок получится белым."""
    img = Image.open(uploaded)
    if img.mode in ("I;16", "I;16B", "I;16L", "I", "F"):
        import numpy as np
        arr = np.asarray(img, dtype="float32")
        lo, hi = float(np.percentile(arr, 0.5)), float(np.percentile(arr, 99.5))
        arr = (arr - lo) / max(hi - lo, 1.0) * 255.0
        img = Image.fromarray(arr.clip(0, 255).astype("uint8"), mode="L")
    img = img.convert("RGB")
    img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    return img


def xray_to_b64(img: Image.Image) -> str:
    small = img.copy()
    small.thumbnail((XRAY_STORE_SIDE, XRAY_STORE_SIDE))
    buf = io.BytesIO()
    small.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def run_xray_analysis(patient: dict | None, img: Image.Image, xray_type: str, teeth: str,
                      question: str) -> dict:
    """Предварительное описание рентгена. В ИИ уходят снимок, возраст, анамнез,
    зубная формула и вопрос врача; ФИО и телефон не отправляются."""
    client = get_client(API_KEY)
    parts = [xr.xray_prompt(xray_type, teeth, question)]
    if patient:
        parts.append("ДАННЫЕ ПАЦИЕНТА:\n" + case_context(patient, "(см. снимок)"))
    resp = client.models.generate_content(
        model=MODEL_NAME,
        contents=["\n\n".join(parts), img],
        config=types.GenerateContentConfig(
            system_instruction=xr.XRAY_INSTRUCTION,
            temperature=0.2,
            response_mime_type="application/json",
        ),
    )
    return xr.parse_xray_reply(_response_text(resp))


# --- 7. CSS ---
st.markdown(
    """
    <style>
    /* Прячем только меню и кнопку Deploy. Весь stToolbar прятать нельзя:
       в новых версиях Streamlit в нем же кнопка раскрытия сайдбара */
    [data-testid="stMainMenu"], [data-testid="stAppDeployButton"] {display: none;}
    [data-testid="stDecoration"] {display: none;}
    header[data-testid="stHeader"] {background: transparent;}
    footer {visibility: hidden;}

    /* Отступ снизу, чтобы фиксированный футер не перекрывал контент */
    [data-testid="stMainBlockContainer"], .block-container {padding-bottom: 110px;}
    /* То же для боковой панели: футер лежит поверх нее */
    [data-testid="stSidebarContent"] {padding-bottom: 110px;}

    .footer-custom {
        position: fixed; left: 0; bottom: 0; width: 100%;
        background-color: var(--background-color, white); text-align: center;
        padding: 8px; border-top: 1px solid rgba(128,128,128,.25);
        /* Выше боковой панели Streamlit, чтобы предупреждение было видно всегда */
        z-index: 1000002;
    }
    </style>
    """,
    unsafe_allow_html=True,
)
mobile_ui.apply_styles()   # мобильная версия: стили только для узкого экрана
mobile_ui.install_home_screen()   # значок на главном экране Android и iPhone


def render_footer() -> None:
    st.markdown(
        """
        <div class="footer-custom">
            <p style="color: red; font-weight: bold; margin: 0;">⚠️ ВНИМАНИЕ: Данная система является ознакомительной.<br>ПРИМЕНЕНИЕ ЛЮБЫХ ПРЕПАРАТОВ ВОЗМОЖНО ТОЛЬКО ПОСЛЕ ОЧНОЙ КОНСУЛЬТАЦИИ ВРАЧА.</p>
            <p style="color: #888; font-size: 11px; margin: 0;">Разработчик: <b>Ayaz Nussan</b> | StomaAI PRO 2026</p>
        </div>
        """,
        unsafe_allow_html=True,
    )


# --- 8. ОБЩИЕ ЭЛЕМЕНТЫ ИНТЕРФЕЙСА ---
STATUS_COLORS = {
    "С": "#f8d7da", "Р": "#f5b7b1", "Pt": "#f1948a", "R": "#e6b0aa",
    "П": "#d6eaf8", "К": "#fcf3cf", "И": "#d5f5e3", "ИЗ": "#e8daef",
    "А": "#fdebd0", "О": "#e5e7e9",
}


def formula_html(formula: dict[str, str]) -> str:
    """Схема зубов: номер FDI и обозначение, цвет по состоянию."""
    def row(teeth: list[int], numbers_on_top: bool) -> str:
        cells_num, cells_code = [], []
        for i, t in enumerate(teeth):
            code = formula.get(str(t), "")
            gap = "border-left:3px solid #888;" if i == 8 else ""
            bg = STATUS_COLORS.get(code, "transparent")
            title = TOOTH_STATUSES.get(code, "здоров / не отмечен")
            cells_num.append(f'<td style="{gap}color:#888;font-size:12px">{t}</td>')
            cells_code.append(
                f'<td title="{t}: {title}" style="{gap}background:{bg};'
                f'font-weight:600;height:30px">{code}</td>'
            )
        num, code = "".join(cells_num), "".join(cells_code)
        return f"<tr>{num}</tr><tr>{code}</tr>" if numbers_on_top else f"<tr>{code}</tr><tr>{num}</tr>"

    style = (
        "<style>.fdi{border-collapse:collapse;width:100%;max-width:760px;table-layout:fixed}"
        ".fdi td{border:1px solid rgba(128,128,128,.35);text-align:center;padding:2px}"
        "</style>"
    )
    return (
        f'{style}<div style="overflow-x:auto"><table class="fdi">{row(UPPER_TEETH, True)}'
        f'<tr><td colspan="16" style="border:none;height:6px"></td></tr>'
        f"{row(LOWER_TEETH, False)}</table></div>"
    )


AI_LABEL = "🤖 Заключение ИИ (ознакомительное, не является диагнозом)"
DOCTOR_LABEL = "🩺 Заключение врача"


def visit_title(date: str, complaint: str | None) -> str:
    first = (complaint or "").strip().splitlines()[0] if (complaint or "").strip() else "анализ снимка"
    return f"{date} · {first[:70]}{'…' if len(first) > 70 else ''}"


def pdf_button(visit: tuple, patient: dict, doctor_name: str | None, key: str,
               **kwargs) -> None:
    """visit: (id, дата, жалобы, заключение ИИ, заключение врача)."""
    v_id, date, complaint, analysis, note = visit
    pat = {k: patient.get(k) for k in ("name", "birth_year", "phone", "dental_formula")}
    data = cached_pdf(
        {"id": v_id, "date": date, "complaint": complaint, "analysis": analysis,
         "doctor_note": note},
        pat, doctor_name, get_clinic(),
    )
    st.download_button(
        "📥 Скачать PDF-протокол",
        data=data,
        file_name=f"Protocol_{safe_filename(pat['name'] or '')}_{date[:10]}.pdf",
        mime="application/pdf",
        key=key,
        on_click=_log_pdf,
        args=(patient.get("id"), pat["name"], date),
        **kwargs,
    )


def _log_pdf(pid: int | None, name: str | None, date: str) -> None:
    """Колбэк кнопки PDF: врач или пациент из своего кабинета."""
    if ss.get("doctor_id"):
        log_action("pdf", get_doctor(ss["doctor_id"]), pid, name, f"визит {date}")
    else:
        log_action("pdf", None, pid, name, f"визит {date}, из кабинета пациента")


def render_case_chat(visit_id: int, patient: dict | None, complaint: str | None,
                     analysis: str, key: str) -> None:
    """Чат врача с ИИ по визиту. Виден только врачу, пациенту в кабинете не показывается."""
    history = list_chat(visit_id, DID)
    # Не expander: в карточке чат лежит внутри expander визита, а вложенные
    # expander Streamlit не разрешает.
    with st.container(border=True):
        st.markdown("#### 💬 Уточнить у ИИ по этому случаю")
        st.caption("ИИ помнит этот случай: возраст, анамнез, зубную формулу, жалобы, снимок "
                   "и свое заключение. ФИО и телефон не отправляются. Чат видите только вы, "
                   "пациент его не видит.")
        for role, text in history:
            with st.chat_message("assistant" if role == "model" else "user",
                                 avatar="🤖" if role == "model" else "🩺"):
                st.markdown(text)
        with st.form(f"chat_{key}", clear_on_submit=True):
            question = st.text_area(
                "Ваш вопрос", height=80, max_chars=CHAT_MAX_QUESTION,
                placeholder="например: а если у пациента аллергия на пенициллин?",
            )
            asked = st.form_submit_button("Спросить ✨")
        if asked:
            if not question.strip():
                st.warning("Напишите вопрос.")
            else:
                with st.spinner("ИИ думает..."):
                    try:
                        answer = run_chat(patient, (complaint or "").strip(), analysis,
                                          get_visit_image(visit_id, DID), history,
                                          question.strip())
                        add_chat_messages(visit_id, DID,
                                          [("user", question.strip()), ("model", answer)])
                        audit("ai_chat", (patient or {}).get("id"),
                              (patient or {}).get("name"), f"визит №{visit_id}")
                        st.rerun()
                    except Exception as e:  # noqa: BLE001
                        st.error(f"Ошибка ИИ: {e}")
        if history:
            if st.button("🧹 Очистить чат", key=f"chat_clear_{key}"):
                clear_chat(visit_id, DID)
                st.rerun()


def year_input(label: str, value: int | None, key: str) -> int | None:
    return st.number_input(
        label, min_value=1900, max_value=datetime.now().year, value=value,
        step=1, placeholder="например, 1985", key=key,
    )



# --- 8b. ВХОД ---
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 60


def login_screen() -> None:
    st.title("🔐 StomaAI PRO")
    if ss.pop("_restored_msg", False):
        st.success("База восстановлена из копии. Войдите заново: логины и пароли теперь "
                   "такие, какими были на момент копии.")
    if not bootstrap_admin():
        st.error(
            "Нет ни одной учетной записи. Добавьте в Settings → Secrets строки "
            "ADMIN_USERNAME и ADMIN_PASSWORD, затем обновите страницу."
        )
        return

    locked_until = ss.get("login_locked_until", 0)
    if time.time() < locked_until:
        st.error(f"Слишком много неудачных попыток. Подождите "
                 f"{int(locked_until - time.time()) + 1} сек.")
        return

    def failed(msg: str) -> None:
        ss["login_fails"] = ss.get("login_fails", 0) + 1
        if ss["login_fails"] >= MAX_LOGIN_ATTEMPTS:
            ss["login_fails"] = 0
            ss["login_locked_until"] = time.time() + LOCKOUT_SECONDS
        st.error(msg)

    tab_doc, tab_pat = st.tabs(["👨‍⚕️ Я врач", "🙂 Я пациент"])
    with tab_doc:
        if choose_mode("doc_mode") == MODE_LOGIN:
            doctor_login_form(failed)
        else:
            doctor_signup_form()
    with tab_pat:
        patient_auth(failed)


MODE_LOGIN = "🔓 Войти"
MODE_SIGNUP = "📝 Регистрация"


def choose_mode(key: str) -> str:
    """Переключатель «Войти / Регистрация» в виде двух кнопок."""
    options = [MODE_LOGIN, MODE_SIGNUP]
    if hasattr(st, "segmented_control"):
        value = st.segmented_control("Действие", options, default=MODE_LOGIN, key=key,
                                     label_visibility="collapsed")
        return value or MODE_LOGIN
    return st.radio("Действие", options, horizontal=True, key=key,
                    label_visibility="collapsed")


def doctor_login_form(failed) -> None:
    with st.form("login"):
        username = st.text_input("Логин")
        password = st.text_input("Пароль", type="password")
        submitted = st.form_submit_button("Войти", type="primary")
    if submitted:
        doctor, why = check_doctor_login(username, password)
        if doctor:
            log_action("login", doctor)
            ss.clear()
            ss["doctor_id"] = doctor["id"]
            st.rerun()
        if why == "pending":
            st.info("⏳ Ваша заявка еще на проверке у администратора клиники. Войти можно "
                    "будет сразу после одобрения.")
            return
        log_action("login_failed", details=f"логин «{username.strip()[:40]}»")
        failed("Неверный логин или пароль, либо учетная запись отключена.")


def doctor_signup_form() -> None:
    done = ss.get("doc_signup_done")
    if done:
        st.success(f"✅ Заявка отправлена. Администратор клиники проверит ее. После "
                   f"одобрения нажмите «{MODE_LOGIN}» и введите логин «{done}» и свой пароль.")
        return
    st.caption("Заполните заявку. Администратор клиники проверит ее, и после одобрения "
               "вы сможете войти со своим логином и паролем.")
    with st.form("doc_signup"):
        full_name = st.text_input("ФИО *", max_chars=80,
                                  placeholder="например, Каримов Азиз Бахромович")
        c1, c2 = st.columns(2)
        specialty = c1.text_input("Специальность *", max_chars=60,
                                  placeholder="например, терапевт, ортопед")
        phone = c2.text_input("Телефон *", value="+998 ", max_chars=30)
        c3, c4 = st.columns(2)
        username = c3.text_input("Придумайте логин * (латиница, цифры, . _ -)", max_chars=32)
        password = c4.text_input(f"Пароль * (не короче {MIN_PASSWORD_LEN})", type="password")
        password2 = c4.text_input("Пароль еще раз *", type="password")
        submitted = st.form_submit_button("Отправить заявку", type="primary")
    if not submitted:
        return
    login = normalize_username(username)
    if len(name_words(full_name)) < 2:
        st.warning("Введите фамилию и имя полностью")
    elif not specialty.strip():
        st.warning("Укажите специальность")
    elif not tg.phone_tail(phone):
        st.warning("Введите телефон полностью, например +998 90 123 45 67")
    elif not USERNAME_RE.fullmatch(login):
        st.warning("Логин: от 3 до 32 символов, латинские буквы, цифры, точка, _ или -")
    elif len(password) < MIN_PASSWORD_LEN:
        st.warning(f"Пароль короче {MIN_PASSWORD_LEN} символов")
    elif password != password2:
        st.warning("Пароли не совпадают")
    elif username_taken(login):
        st.warning("Такой логин уже занят, придумайте другой")
    elif pending_doctors_count() >= MAX_PENDING_DOCTORS:
        st.warning("Сейчас слишком много заявок на проверке. Позвоните в клинику.")
    else:
        create_doctor(login, full_name.strip(), password, specialty=specialty.strip(),
                      phone=phone.strip(), pending=True)
        log_action("doctor_signup", details=f"{full_name.strip()} ({login}), "
                                            f"{specialty.strip()}")
        ss["doc_signup_done"] = login
        st.rerun()


def patient_auth(failed) -> None:
    """Вкладка «Я пациент»: вход и регистрация по коду из Telegram."""
    if ss.get("pa_pick"):
        patient_pick()
    elif ss.get("pa"):
        patient_code_step(ss["pa"], failed)
    elif choose_mode("p_mode") == MODE_LOGIN:
        patient_login_form(failed)
    else:
        patient_signup_form()


def enter_portal(pid: int, how: str = "") -> None:
    log_action("patient_login", None, pid, (get_portal_patient(pid) or {}).get("name"), how)
    ss.clear()
    ss["patient_id"] = pid
    st.rerun()


def start_code_step(mode: str, phone: str, tail: str, sid: int | None) -> None:
    ss["pa"] = {"mode": mode, "phone": phone.strip(), "tail": tail, "sid": sid}
    ss.pop("pa_checked", None)
    ss["pa_status"] = send_tg_code(tail, sid)
    st.rerun()


def patient_login_form(failed) -> None:
    st.caption("Введите номер телефона. Код для входа придет в Telegram от бота клиники.")
    with st.form("p_login_phone"):
        phone = st.text_input("Телефон", value="+998 ", placeholder="+998 90 123 45 67")
        submitted = st.form_submit_button("Получить код", type="primary")
    if submitted:
        tail = tg.phone_tail(phone)
        if not tail:
            st.warning("Введите номер полностью, например +998 90 123 45 67")
        elif not cards_by_phone(tail, portal_only=True):
            st.warning(f"Кабинет с этим номером не найден. Если вы у нас впервые, нажмите "
                       f"«{MODE_SIGNUP}». Если врач уже завел вам карточку, регистрация "
                       "просто привяжет вас к ней.")
        else:
            start_code_step("login", phone, tail, None)
    st.caption(f"Нет Telegram? Попросите врача выдать вам код для входа (он действует "
               f"{DOCTOR_CODE_MINUTES} минут): введите номер, нажмите «Получить код» "
               "и введите код от врача.")
    if name_login_enabled():
        with st.expander("Войти без кода: по имени и году рождения"):
            patient_name_login(failed)


def patient_name_login(failed) -> None:
    """Старый вход без кода: телефон + имя и фамилия + год рождения."""
    st.caption("Введите данные так, как они записаны у вашего врача.")
    with st.form("login_patient"):
        phone = st.text_input("Телефон", value="+998 ", placeholder="+998 90 123 45 67")
        full_name = st.text_input("Имя и фамилия", placeholder="например, Азиз Каримов")
        p_year = (year_input("Год рождения", None, "p_year")
                  if PATIENT_LOGIN_NEEDS_YEAR else None)
        p_submitted = st.form_submit_button("Войти")
    if p_submitted:
        wait = patient_login_locked(phone)
        if wait:
            st.error(f"Слишком много неудачных попыток для этого номера. Попробуйте "
                     f"через {wait // 60 + 1} мин.")
            return
        pid = authenticate_patient(phone, full_name, p_year)
        if pid:
            enter_portal(pid, "по имени и году рождения")
        log_action("login_failed", details="кабинет пациента")
        failed("Данные не совпали или кабинет закрыт. Проверьте телефон, имя и "
               "фамилию" + (" и год рождения" if PATIENT_LOGIN_NEEDS_YEAR else "")
               + " или обратитесь к врачу.")


def patient_signup_form() -> None:
    if not tg_bot():
        st.info("Регистрация на сайте пока недоступна: клиника еще не подключила "
                "Telegram-бота. Попросите врача завести вам карточку и открыть кабинет.")
        return
    doctors = list_bookable_doctors()
    if not doctors:
        st.info("Пока нет врачей, к которым можно записаться. Позвоните в клинику.")
        return
    names = {d["id"]: d["full_name"] + (f" · {d['specialty']}" if d["specialty"] else "")
             for d in doctors}
    st.caption("Заполните анкету. Номер телефона подтвердим кодом в Telegram, "
               "пароль придумывать не нужно.")
    with st.form("p_signup"):
        full_name = st.text_input("Фамилия, имя и отчество *", max_chars=80,
                                  placeholder="например, Каримов Азиз Бахромович")
        phone = st.text_input("Телефон *", value="+998 ", placeholder="+998 90 123 45 67")
        year = year_input("Год рождения *", None, "su_year")
        did = st.selectbox("Ваш врач *", list(names), index=None, format_func=names.get,
                           placeholder="выберите врача")
        st.caption("Если врач уже завел вам карточку, укажите имя и телефон так же, как "
                   "у врача: тогда вы увидите в кабинете свои прошлые визиты.")
        submitted = st.form_submit_button("Получить код", type="primary")
    if not submitted:
        return
    tail = tg.phone_tail(phone)
    missing = [label for label, bad in (
        ("фамилию и имя полностью", len(name_words(full_name)) < 2),
        ("телефон полностью", not tail),
        ("год рождения", not year),
        ("врача", not did),
    ) if bad]
    if missing:
        st.warning("Заполните, пожалуйста: " + ", ".join(missing) + ".")
        return
    sid = create_signup(phone, " ".join(full_name.split()), int(year), int(did))
    start_code_step("register", phone, tail, sid)


def patient_code_step(pa: dict, failed) -> None:
    """Второй шаг входа и регистрации: получить код в Telegram и ввести его."""
    tail, sid = pa["tail"], pa.get("sid")
    reg = pa["mode"] == "register"
    st.markdown(("**Подтверждение номера**" if reg else "**Вход в кабинет**")
                + f" · {html.escape(pa['phone'])}")
    bot = tg_bot()
    status, wait = ss.pop("pa_status", (None, 0))
    if status == "sent":
        st.success("📲 Код отправлен в Telegram" + (f", в чат с ботом @{bot}" if bot else "")
                   + ". Введите его ниже.")
    elif status == "wait":
        st.info(f"Новый код можно получить через {wait} сек. Пока введите код из последнего "
                "сообщения бота.")
    elif status == "error":
        st.warning("Не удалось отправить сообщение в Telegram. Попробуйте еще раз через "
                   "минуту.")
    elif status == "no_chat" and ss.get("pa_checked"):
        st.warning("Бот пока не получил ваш номер. В чате с ботом нажмите кнопку "
                   "«📱 Поделиться номером», подождите 10 секунд и нажмите «Получить код» снова.")

    chats = chats_for_phone(tail, sid) if bot else []
    if bot and not chats:
        st.markdown("**Чтобы получить код:**\n"
                    "1. Нажмите «Открыть бота»: откроется Telegram.\n"
                    "2. Нажмите **«Старт»** (или «Запустить»), затем кнопку "
                    "**«📱 Поделиться номером»** внизу чата.\n"
                    "3. Вернитесь сюда и нажмите «Получить код».")
    if bot:
        # Кнопка «Получить код» всегда на одном месте и с одним названием: иначе
        # нажатие потеряется, если бот получил номер между перерисовками страницы.
        c1, c2 = st.columns(2)
        c1.link_button("📲 Открыть бота", f"https://t.me/{bot}",
                       type="secondary" if chats else "primary", use_container_width=True)
        if c2.button("🔐 Получить код", key="pa_get", use_container_width=True):
            if not chats:
                with st.spinner("Проверяем..."):
                    tg_check()
            ss["pa_checked"] = True
            ss["pa_status"] = send_tg_code(tail, sid)
            st.rerun()

    with st.form("pa_code_form", clear_on_submit=True):
        code = st.text_input(f"Код из {CODE_DIGITS} цифр", max_chars=10, placeholder="123456")
        submitted = st.form_submit_button("Подтвердить и войти", type="primary")
    if reg:
        st.caption("Нет Telegram? Попросите врача завести вам карточку и выдать код для входа.")
    else:
        st.caption("Нет Telegram? Введите код, который выдал врач.")
    if st.button("← Изменить номер", key="pa_back"):
        for k in ("pa", "pa_checked", "pa_status"):
            ss.pop(k, None)
        st.rerun()
    if not submitted:
        return

    good, why = check_code(tail, code)
    if not good:
        log_action("login_failed", details="кабинет пациента: неверный код")
        failed(why)
        return
    if reg:
        signup = get_signup(sid)
        if not signup:
            ss.pop("pa", None)
            st.warning("Анкета устарела. Заполните ее, пожалуйста, еще раз.")
            return
        pid, found = finish_signup(signup)
        log_action("patient_register", None, pid, signup["name"],
                   "привязан к карточке, которую завел врач" if found else "новая карточка")
        enter_portal(pid, "после регистрации")
    cards = cards_by_phone(tail, portal_only=True)
    if not cards:
        st.warning("Кабинет с этим номером закрыт. Обратитесь к врачу.")
        return
    if len(cards) == 1:
        enter_portal(int(cards[0]["id"]), "по коду")
    ss["pa_pick"] = [int(c["id"]) for c in cards]
    ss.pop("pa", None)
    st.rerun()


def patient_pick() -> None:
    """На один номер несколько карточек (например, родитель и дети): кого открыть."""
    cards = [c for c in (get_portal_patient(pid) for pid in ss["pa_pick"]) if c]
    if not cards:
        ss.pop("pa_pick", None)
        st.rerun()
    st.write("На этот номер записано несколько пациентов. Чей кабинет открыть?")
    for c in cards:
        label = c["name"] + (f", {c['birth_year']} г.р." if c["birth_year"] else "") \
            + (f" · врач {c['doctor']}" if c["doctor"] else "")
        if st.button(label, key=f"pa_pick_{c['id']}", use_container_width=True):
            enter_portal(int(c["id"]), "по коду")
    if st.button("← Назад", key="pa_pick_back"):
        ss.pop("pa_pick", None)
        st.rerun()


def pick_time(label: str, slots: list[datetime], key: str) -> datetime | None:
    """Выбор времени кнопками (на телефоне удобнее, чем список)."""
    fmt = lambda d: d.strftime("%H:%M")  # noqa: E731
    if hasattr(st, "pills"):
        return st.pills(label, slots, format_func=fmt, selection_mode="single", key=key)
    return st.radio(label, slots, format_func=fmt, horizontal=True, index=None, key=key)


def render_patient_booking(p: dict) -> None:
    """Кабинет пациента: свои записи, отмена и запись в свободное окно врача."""
    st.subheader("📅 Запись на прием")
    msg = ss.pop("_p_bk_msg", None)
    if msg:
        st.success(msg)
    clinic_phone = (get_clinic().get("phone") or "").strip()
    upcoming = list_patient_appointments(p["id"])
    now = bk.now_local()
    for a in upcoming:
        with st.container(border=True):
            c1, c2 = st.columns([0.7, 0.3])
            c1.markdown(f"**{appt_when(a['start_at'])}** · {a['minutes']} мин"
                        + (f" · врач {p['doctor']}" if p["doctor"] else ""))
            if (a["note"] or "").strip():
                c1.caption(f"Комментарий: {a['note']}")
            if bk.from_str(a["start_at"]) - now >= timedelta(hours=PATIENT_CANCEL_HOURS):
                if c2.button("Отменить запись", key=f"p_cancel_{a['id']}"):
                    err = patient_cancel_appointment(a["id"], p["id"])
                    if err:
                        st.warning(err)
                    else:
                        log_action("patient_appt_cancel", None, p["id"], p["name"],
                                   f"{a['start_at']}, врач {p['doctor'] or '—'}")
                        tg_notify(a["id"])
                        ss["_p_bk_msg"] = f"Запись на {appt_when(a['start_at'])} отменена."
                        st.rerun()
            else:
                c2.caption("Отменить можно по телефону клиники"
                           + (f": {clinic_phone}" if clinic_phone else ""))

    did = p.get("doctor_id")
    schedule = get_schedule(did) if did and p.get("doctor_active") else None
    if not schedule or not schedule["days"]:
        st.caption("Ваш врач пока не открыл онлайн-запись. Запишитесь по телефону клиники"
                   + (f": {clinic_phone}." if clinic_phone else "."))
        return
    if len(upcoming) >= PATIENT_MAX_ACTIVE:
        st.info(f"У вас уже есть {len(upcoming)} записи. Новую можно сделать после приема "
                "или отменив одну из них.")
        return

    with st.expander("➕ Записаться на прием", expanded=not upcoming):
        today = now.date()
        last = today + timedelta(days=BOOKING_DAYS_AHEAD)
        if not (isinstance(ss.get("p_bk_day"), date) and today <= ss["p_bk_day"] <= last):
            first = nearest_free_days(did, schedule, today, PATIENT_MIN_LEAD_MIN, limit=1)
            ss["p_bk_day"] = first[0][0] if first else today
        day = st.date_input("1. Выберите день", min_value=today, max_value=last,
                            format="DD.MM.YYYY", key="p_bk_day")
        slots = day_free_slots(did, schedule, day, PATIENT_MIN_LEAD_MIN)
        if not slots:
            reason = ("врач в этот день не принимает" if not bk.grid_slots(schedule, day)
                      else "все время уже занято")
            st.warning(f"{day_title(day)}: {reason}.")
            near = nearest_free_days(did, schedule, day + timedelta(days=1),
                                     PATIENT_MIN_LEAD_MIN)
            if near:
                st.write("Ближайшие дни со свободным временем: "
                         + ", ".join(f"**{d:%d.%m}** ({bk.WEEKDAYS[d.weekday()]}, окон: {n})"
                                     for d, n in near))
            return
        choice = pick_time(f"2. Выберите время ({day_title(day)}, прием {schedule['slot']} мин)",
                           slots, f"p_bk_slot_{day.isoformat()}")
        note = st.text_input("3. Коротко, что беспокоит (по желанию)", max_chars=200,
                             key="p_bk_note")
        if st.button("Записаться", type="primary", key="p_bk_go"):
            if not choice:
                st.warning("Выберите время")
                return
            try:
                appt_id = book_appointment(did, p["id"], choice, schedule["slot"], "patient",
                                           note)
            except bk.BookingError as e:
                st.warning(str(e))
                return
            tg_notify(appt_id)
            log_action("patient_appt_book", None, p["id"], p["name"],
                       f"{bk.to_str(choice)}, врач {p['doctor'] or '—'}")
            for k in ("p_bk_day", "p_bk_note"):
                ss.pop(k, None)
            ss["_p_bk_msg"] = (f"Вы записаны: {appt_when(bk.to_str(choice))}. "
                               "Если планы изменятся, отмените запись здесь заранее.")
            st.rerun()


def render_patient_telegram(p: dict) -> None:
    """Кабинет пациента: подключить напоминания в Telegram."""
    if not tg_bot():
        return
    st.subheader("📲 Напоминания в Telegram")
    if ss.pop("_p_tg_msg", None):
        st.success("Готово! Telegram подключен. Проверьте чат с ботом.")
    if tg_linked(p["id"]):
        st.write("✅ Telegram подключен. Бот пришлет подтверждение записи, напоминание "
                 "за день и за 2 часа до приема и сообщит, если запись отменят.")
        if st.button("Отключить напоминания", key="p_tg_off"):
            tg_unlink(p["id"])
            log_action("patient_tg_off", None, p["id"], p["name"])
            st.rerun()
        return
    st.write("Подключите Telegram, и мы будем напоминать о приеме за день и за 2 часа.")
    st.markdown("1. Нажмите «Открыть бота»: откроется Telegram.\n"
                "2. В чате с ботом нажмите **«Старт»** (или «Запустить»).\n"
                "3. Вернитесь сюда и нажмите «Проверить».")
    c1, c2 = st.columns(2)
    c1.link_button("📲 Открыть бота", tg_link_for(p["id"]), type="primary",
                   use_container_width=True)
    if c2.button("🔄 Я нажал «Старт», проверить", key="p_tg_check", use_container_width=True):
        with st.spinner("Проверяем..."):
            tg_check()
        if tg_linked(p["id"]):
            log_action("patient_tg_on", None, p["id"], p["name"])
            ss["_p_tg_msg"] = True
            st.rerun()
        st.warning("Пока не видим подключения. Подождите 10 секунд и нажмите «Проверить» "
                   "еще раз. Если не получается, ничего страшного: бот подключится сам "
                   "в течение 10–20 минут.")


# --- План лечения: общие части для врача и кабинета пациента ---
def plan_pdf_data(pl: dict, items: list[dict], patient: dict, doctor_name: str | None) -> bytes:
    plan_d = {k: pl.get(k) for k in ("id", "title", "status", "discount", "note", "created")}
    rows = [{k: i.get(k) for k in ("phase", "tooth", "name", "qty", "price", "discount",
                                   "done", "paid")} for i in items]
    pat = {k: patient.get(k) for k in ("name", "birth_year", "phone")}
    return cached_estimate_pdf(plan_d, rows, pat, doctor_name, get_clinic(), currency())


def _log_plan_pdf(pid: int | None, name: str | None, plan_id: int) -> None:
    if ss.get("doctor_id"):
        log_action("plan_pdf", get_doctor(ss["doctor_id"]), pid, name, f"смета №{plan_id}")
    else:
        log_action("plan_pdf", None, pid, name, f"смета №{plan_id}, из кабинета пациента")


def plan_pdf_button(pl: dict, items: list[dict], patient: dict, doctor_name: str | None,
                    key: str) -> None:
    st.download_button(
        "📥 Скачать смету (PDF)",
        data=plan_pdf_data(pl, items, patient, doctor_name),
        file_name=f"Smeta_{safe_filename(patient.get('name') or '')}_{pl['id']}.pdf",
        mime="application/pdf",
        key=key,
        on_click=_log_plan_pdf,
        args=(patient.get("id"), patient.get("name"), pl["id"]),
    )


def render_plan_totals(items: list[dict], discount: int) -> None:
    t = plan.plan_totals(items, discount)
    # Не st.metric: длинные суммы в сумах там обрезаются «2 160 000 …»
    cells = [("К оплате", t["total"], "#0e7490"), ("Выполнено на", t["done"], "inherit"),
             ("Оплачено", t["paid"], "#15803d"), ("Осталось оплатить", t["remaining"], "#b45309")]
    for col, (label, value, color) in zip(st.columns(4), cells):
        col.markdown(
            f'<div style="font-size:.85rem;opacity:.7">{label}</div>'
            f'<div style="font-size:1.25rem;font-weight:700;color:{color};white-space:nowrap">'
            f'{html.escape(money(value))}</div>',
            unsafe_allow_html=True,
        )
    if t["count"]:
        st.progress(t["count_done"] / t["count"],
                    text=f"Выполнено услуг: {t['count_done']} из {t['count']}")
    if t["discount"]:
        st.caption(f"По прайсу {money(t['gross'])}, скидка {money(t['discount'])}.")


# --- Онлайн-оплата сметы (Payme, Click). Логика в payment_core.py,
# подтверждение оплаты в supabase/functions/payments/index.ts ---
UZS_NAMES = ("сум", "sum", "so'm", "som", "uzs", "сўм")


def pay_methods() -> list[str]:
    """Какие способы онлайн-оплаты включены. Нужна облачная база (Supabase):
    туда функция оплаты записывает, что деньги пришли. Payme и Click
    принимают только сумы."""
    if not USE_PG or currency().strip().lower() not in UZS_NAMES:
        return []
    methods = []
    if PAYME_MERCHANT_ID:
        methods.append("payme")
    if CLICK_SERVICE_ID and CLICK_MERCHANT_ID:
        methods.append("click")
    return methods


def pay_return_url() -> str:
    url = (get_setting("APP_URL") or "").strip()
    if url:
        return url
    try:
        with closing(db_connect()) as conn:
            return tg.get_settings(conn, USE_PG).get(tg.KEY_APP_URL, "").strip()
    except Exception:  # noqa: BLE001
        return ""


def pay_item_label(i: dict) -> str:
    tooth = f" (зуб {i['tooth']})" if (i.get("tooth") or "").strip() else ""
    phase = plan.PHASE_ROMAN.get(plan.to_int(i["phase"], 2), "")
    return f"{phase} · {i['name']}{tooth} · {money(plan.item_sum(i))}"


def pay_recent(x: dict) -> bool:
    """Заказ создан недавно: «оплата идет» еще может завершиться."""
    since = (bk.now_local() - timedelta(hours=pay.REUSE_HOURS)).strftime("%Y-%m-%d %H:%M")
    return (x["created"] or "") >= since


def pay_status_label(x: dict) -> str:
    if x["status"] == "pending" and not pay_recent(x):
        return "✖️ Не завершена"
    return pay.STATUS.get(x["status"], x["status"])


def render_payments_history(payments: list[dict], key: str) -> None:
    shown = [x for x in payments if x["status"] != "new"]
    if not shown:
        return
    st.markdown("**История онлайн-оплат**")
    st.dataframe(pd.DataFrame([{
        "Заказ": f"№{x['id']}",
        "Дата": x["paid_at"] or x["created"],
        "Сумма": money(x["amount"]),
        "Способ": pay.PROVIDERS.get(x["provider"] or "", "—"),
        "Услуг": len(pay.parse_item_ids(x["item_ids"])),
        "Статус": pay_status_label(x),
    } for x in shown]), hide_index=True, width="stretch", key=key)


def render_patient_pay(pl: dict, items: list[dict], p: dict) -> None:
    """Кабинет пациента: оплата выбранных услуг плана через Payme или Click."""
    methods = pay_methods()
    if not methods:
        return
    plan_id = pl["id"]
    payments = list_plan_payments(plan_id)
    unpaid = [i for i in items if not i["paid"] and plan.item_sum(i) > 0]
    if unpaid:
        st.markdown("#### 💳 Оплатить онлайн")
        labels = {i["id"]: pay_item_label(i) for i in unpaid}
        chosen = st.multiselect("Какие услуги оплатить", list(labels), default=list(labels),
                                format_func=labels.get, key=f"pay_sel_{plan_id}")
        sel = [i for i in unpaid if i["id"] in chosen]
        amount = pay.order_amount(sel, pl["discount"])
        if not sel:
            st.caption("Выберите хотя бы одну услугу.")
        elif amount < pay.MIN_AMOUNT:
            st.caption(f"Онлайн можно оплатить от {money(pay.MIN_AMOUNT)}. "
                       "Выберите еще услуги или оплатите в клинике.")
        else:
            st.write(f"К оплате: **{money(amount)}**"
                     + (f" (со скидкой {pl['discount']}%)" if plan.to_int(pl["discount"]) else ""))
            key = f"pay_order_{plan_id}"
            sig = (pay.item_ids_text(chosen), amount)
            order = ss.get(key)
            if order and order["sig"] == sig:
                ret = pay_return_url()
                cols = st.columns(len(methods))
                for col, m in zip(cols, methods):
                    if m == "payme":
                        url = pay.payme_url(PAYME_MERCHANT_ID, order["id"], amount, ret,
                                            test=PAYME_TEST)
                    else:
                        url = pay.click_url(CLICK_SERVICE_ID, CLICK_MERCHANT_ID, order["id"],
                                            amount, ret)
                    col.link_button(f"Оплатить через {pay.PROVIDERS[m]}", url,
                                    type="primary", use_container_width=True)
                st.caption(f"Заказ №{order['id']}. Страница оплаты откроется в новой вкладке. "
                           "После оплаты вернитесь сюда и нажмите «🔄 Проверить оплату»: "
                           "услуги отметятся оплаченными автоматически.")
                if PAYME_TEST and "payme" in methods:
                    st.caption("🧪 Payme в тестовом режиме: настоящие деньги не списываются.")
            elif st.button("💳 Перейти к оплате", key=f"pay_go_{plan_id}", type="primary"):
                oid = create_payment_order(plan_id, p["id"], chosen, amount)
                ss[key] = {"id": oid, "sig": sig}
                log_action("pay_order", None, p["id"], p["name"],
                           f"план №{plan_id}, заказ №{oid} на {money(amount)}")
                st.rerun()
    waiting = any(x["status"] == "pending" and pay_recent(x) for x in payments)
    if waiting and unpaid:
        st.info("⏳ Платеж начат, ждем подтверждения от платежной системы. Обычно это "
                "занимает до минуты после оплаты.")
    if unpaid:
        st.button("🔄 Проверить оплату", key=f"pay_check_{plan_id}")
    render_payments_history(payments, f"pay_hist_{plan_id}")


def render_patient_plans(p: dict) -> None:
    """Кабинет пациента: согласованные планы лечения со стоимостью (только просмотр)."""
    plans = list_portal_plans(p["id"])
    if not plans:
        return
    st.subheader("💰 Мой план лечения и стоимость")
    for n, pl in enumerate(plans):
        items = list_plan_items(pl["id"])
        status = plan.STATUSES.get(pl["status"], "")
        with st.expander(f"{pl['title']} · {status}", expanded=(n == 0)):
            render_plan_totals(items, pl["discount"])
            for ph, title in plan.PHASES.items():
                ph_items = [i for i in items if plan.to_int(i["phase"], 2) == ph]
                if not ph_items:
                    continue
                st.markdown(f"**{title}**")
                st.dataframe(
                    pd.DataFrame([{
                        "Зуб": i["tooth"] or "—", "Услуга": i["name"],
                        "Кол-во": plan.to_int(i["qty"], 1), "Сумма": money(plan.item_sum(i)),
                        "Выполнено": "✅" if i["done"] else "",
                        "Оплачено": "💵" if i["paid"] else "",
                    } for i in ph_items]),
                    hide_index=True, width="stretch",
                )
            if (pl["note"] or "").strip():
                st.info(f"🩺 Комментарий врача: {pl['note']}")
            render_patient_pay(pl, items, p)
            st.caption("Смета предварительная: если при лечении что-то изменится, врач "
                       "скажет заранее.")
            plan_pdf_button(pl, items, p, p["doctor"], f"p_plan_pdf_{pl['id']}")


def patient_portal(p: dict) -> None:
    """Кабинет пациента: свои данные, заключения и запись на прием."""
    with st.sidebar:
        st.title("StomaAI PRO")
        st.caption(f"🙂 {p['name']}")
        st.button("🚪 Выйти", on_click=logout)

    st.title("🦷 Мой кабинет")
    st.header(p["name"])
    c1, c2, c3 = st.columns(3)
    c1.metric("Год рождения", p["birth_year"] or "—")
    c2.metric("Телефон", p["phone"] or "—")
    c3.metric("Ваш врач", p["doctor"] or "—")
    if (p["anamnesis"] or "").strip():
        st.write(f"**Анамнез:** {p['anamnesis']}")

    render_patient_booking(p)
    render_patient_telegram(p)

    formula = parse_formula(p["dental_formula"])
    if formula:
        st.subheader("Зубная формула (FDI)")
        st.markdown(formula_html(formula), unsafe_allow_html=True)
        used = [k for k in TOOTH_STATUSES if k in formula.values()]
        st.caption("Обозначения: " + ", ".join(f"**{k}** {TOOTH_STATUSES[k]}" for k in used))

    render_patient_plans(p)

    st.subheader("📋 Мои заключения")
    st.info("У каждого визита два заключения. «🩺 Заключение врача» написал ваш врач. "
            "«🤖 Заключение ИИ» подготовлено искусственным интеллектом и носит "
            "ознакомительный характер: диагноз и лечение определяет врач. Любые "
            "препараты принимайте только по его назначению.")
    visits = list_portal_visits(p["id"])
    if not visits:
        st.write("Заключений пока нет.")
    for v_id, v_date, v_complaint, v_analysis, v_note in visits:
        has_note = bool((v_note or "").strip())
        tail = " · 🩺 есть заключение врача" if has_note else ""
        with st.expander(visit_title(v_date, v_complaint) + tail):
            if (v_complaint or "").strip():
                st.write(f"**Жалобы:** {v_complaint}")
            st.markdown(f"#### {DOCTOR_LABEL}")
            if has_note:
                with st.container(border=True):
                    st.markdown(v_note)
            else:
                st.caption("Врач пока не добавил свое заключение.")
            st.markdown(f"#### {AI_LABEL}")
            with st.container(border=True):
                st.markdown(v_analysis)
            pdf_button((v_id, v_date, v_complaint, v_analysis, v_note), p, p["doctor"],
                       f"p_dl_{v_id}")


def logout() -> None:
    if ss.get("doctor_id"):
        log_action("logout", get_doctor(ss["doctor_id"]))
    ss.clear()


# ======================= ПРИЛОЖЕНИЕ =======================
ss = st.session_state

try:
    init_db()
except Exception as e:  # noqa: BLE001
    st.error(
        "Не удалось подключиться к базе данных. Проверьте DATABASE_URL "
        f"в Settings → Secrets.\n\nПодробности: {type(e).__name__}"
    )
    st.stop()

# Пациента и врача читаем из базы на каждом шаге: если доступ закрыли,
# человек сразу возвращается на экран входа.
if ss.get("patient_id"):
    portal_patient = get_portal_patient(ss["patient_id"])
    if portal_patient:
        patient_portal(portal_patient)
        render_footer()
        st.stop()
    ss.pop("patient_id", None)

me = get_doctor(ss["doctor_id"]) if ss.get("doctor_id") else None
if not (me and me["active"]):
    ss.pop("doctor_id", None)
    login_screen()
    render_footer()
    st.stop()
DID = me["id"]


def audit(action: str, pid: int | None = None, pname: str | None = None,
          details: str = "") -> None:
    """Запись в журнал от имени вошедшего врача."""
    log_action(action, me, pid, pname, details)

if not USE_PG:
    st.warning(
        "Архив хранится во временном файле и сотрется при перезапуске сервера. "
        "Чтобы записи сохранялись навсегда, добавьте DATABASE_URL в Secrets."
    )

if not API_KEY:
    st.error(
        "Не задан GEMINI_API_KEY. Добавьте его в .streamlit/secrets.toml "
        "или в Settings → Secrets на Streamlit Cloud."
    )
    st.stop()


# --- 9. НАВИГАЦИЯ ---
PAGE_NEW = "🔬 Новый анализ"
PAGE_XRAY = "🩻 Рентген-снимок"
PAGE_PATIENTS = "🗂 Пациенты"
PAGE_APPTS = "📅 Записи на прием"
PAGE_DOCTORS = "👥 Врачи"
PAGE_CLINIC = "🏥 Клиника и PDF"
PAGE_BACKUP = "🛡 Копии и журнал"
PAGE_PRICES = "💰 Прайс-лист"
PAGE_STATS = "📊 Статистика"
NEW_PATIENT = 0          # пункт «Новый пациент» в списке выбора


def go_to_card(pid: int) -> None:
    """Колбэк: открыть карточку пациента (вызывается до перерисовки)."""
    ss["nav"] = PAGE_PATIENTS
    ss["card_patient"] = pid
    ss["patient_search"] = ""


def go_to_analysis(pid: int) -> None:
    ss["nav"] = PAGE_NEW
    ss["an_patient"] = pid
    ss.pop("last_record_id", None)


def go_to_xray(pid: int) -> None:
    ss["nav"] = PAGE_XRAY
    ss["xr_patient"] = pid
    ss.pop("last_xray_id", None)


def patient_label(p: dict) -> str:
    year = f", {p['birth_year']} г.р." if p.get("birth_year") else ""
    visits = p.get("visits")
    tail = f" · визитов: {visits}" if visits is not None else ""
    return f"{p['name']}{year}{tail}"


def missing_new_patient_fields(name: str, phone: str, year: int | None) -> list[str]:
    """Обязательные поля нового пациента: что не заполнено."""
    missing = []
    if not name.strip():
        missing.append("ФИО или инициалы")
    digits = re.sub(r"\D", "", phone)
    # Узбекистан: +998 и еще 9 цифр. Иностранный номер: хотя бы 7 цифр
    uz_ok = digits.startswith("998") and len(digits) == 12
    if not (uz_ok or (not digits.startswith("998") and len(digits) >= 7)):
        missing.append("телефон полностью (например, +998 90 123 45 67)")
    if not year:
        missing.append("год рождения")
    return missing


with st.sidebar:
    st.image("https://cdn-icons-png.flaticon.com/512/3467/3467830.png", width=80)
    st.title("StomaAI PRO")
    pages = [PAGE_NEW, PAGE_XRAY, PAGE_PATIENTS, PAGE_APPTS] + ([PAGE_STATS, PAGE_DOCTORS, PAGE_PRICES, PAGE_CLINIC, PAGE_BACKUP]
                                                     if me["is_admin"] else [])
    page = st.radio("Раздел", pages, key="nav")
    mobile_ui.close_sidebar_on_change(page)
    if me["is_admin"]:
        n_pending = pending_doctors_count()
        if n_pending:
            st.info(f"🆕 Новых заявок от врачей: {n_pending}. Откройте «{PAGE_DOCTORS}».")
    st.write("---")
    st.caption(f"👤 {me['full_name']} ({me['username']})"
               + (" · администратор" if me["is_admin"] else ""))
    with st.expander("🔑 Сменить пароль"):
        with st.form("change_pwd", clear_on_submit=True):
            old_pwd = st.text_input("Текущий пароль", type="password")
            new_pwd = st.text_input(f"Новый пароль (не короче {MIN_PASSWORD_LEN})",
                                    type="password")
            new_pwd2 = st.text_input("Новый пароль еще раз", type="password")
            if st.form_submit_button("Сменить"):
                if not authenticate(me["username"], old_pwd):
                    st.error("Текущий пароль неверный")
                elif len(new_pwd) < MIN_PASSWORD_LEN:
                    st.error(f"Новый пароль короче {MIN_PASSWORD_LEN} символов")
                elif new_pwd != new_pwd2:
                    st.error("Пароли не совпадают")
                else:
                    set_doctor_password(DID, new_pwd)
                    audit("own_password")
                    st.success("Пароль изменен")
    st.button("🚪 Выйти", on_click=logout)
    if _find_fonts()[0] is None:
        st.caption("⚠️ Шрифт DejaVuSans не найден: кириллица в PDF будет заменена на «?».")


# --- 10. НОВЫЙ АНАЛИЗ ---
def page_new_analysis() -> None:
    st.title("🔬 StomaAI PRO: Облачная Диагностика")
    st.caption(
        "ФИО и телефон остаются в вашей базе. В тексте жалоб не пишите "
        "персональные данные."
    )

    patients = list_patients(DID)
    by_id = {p["id"]: p for p in patients}
    options = [NEW_PATIENT] + list(by_id)
    if ss.get("an_patient") not in options:
        ss["an_patient"] = NEW_PATIENT
    sel = st.selectbox(
        "Пациент (можно начать печатать имя для поиска)",
        options,
        format_func=lambda i: "➕ Новый пациент" if i == NEW_PATIENT else patient_label(by_id[i]),
        key="an_patient",
    )
    patient = get_patient(sel, DID) if sel != NEW_PATIENT else None
    if patient:
        info = []
        if patient["birth_year"]:
            info.append(f"возраст: {datetime.now().year - int(patient['birth_year'])}")
        if (patient["anamnesis"] or "").strip():
            info.append(f"анамнез: {patient['anamnesis'].strip()}")
        summary = formula_summary(parse_formula(patient["dental_formula"]))
        if summary:
            info.append(f"зубная формула: {summary}")
        st.caption("ИИ учтет: " + ("; ".join(info) if info else "только жалобы и снимок"))
        st.button("🗂 Открыть карточку", on_click=go_to_card, args=(sel,))

    with st.form("analysis_form", clear_on_submit=False):
        if patient is None:
            c1, c2, c3 = st.columns([0.4, 0.3, 0.3])
            with c1:
                new_name = st.text_input("ФИО или инициалы пациента *", max_chars=80)
            with c2:
                new_phone = st.text_input("Телефон *", max_chars=30,
                                          value="+998 ",
                                          placeholder="+998 90 123 45 67")
            with c3:
                new_year = year_input("Год рождения *", None, "new_year_an")
        c1, c2 = st.columns([0.6, 0.4])
        with c1:
            clinical_desc = st.text_area("Клиническая картина и жалобы", height=150)
        with c2:
            up_file = st.file_uploader("Снимок (JPG/PNG)", type=["jpg", "png", "jpeg"])
        submitted = st.form_submit_button("Отправить на анализ ✨", use_container_width=True)

    if submitted:
        missing = (missing_new_patient_fields(new_name, new_phone, new_year)
                   if patient is None else [])
        if missing:
            st.warning("Заполните: " + ", ".join(missing) + ".")
        elif not (clinical_desc.strip() or up_file):
            st.warning("Введите описание или загрузите снимок.")
        elif up_file and up_file.size > MAX_UPLOAD_MB * 1024 * 1024:
            st.warning(f"Файл больше {MAX_UPLOAD_MB} МБ.")
        else:
            with st.spinner("StomaAI PRO анализирует случай..."):
                try:
                    img = prepare_image(up_file) if up_file else None
                    ai_patient = patient or {"birth_year": new_year}
                    text = run_analysis(ai_patient, clinical_desc.strip(), img)
                    if patient is None:
                        # Телефон сохраняется только в базе, в ИИ не уходит
                        pid = create_patient(DID, new_name.strip(), new_year, new_phone.strip())
                        name = new_name.strip()
                        audit("create_patient", pid, name)
                    else:
                        pid, name = patient["id"], patient["name"]
                    ss["last_record_id"] = save_visit(
                        pid, name, clinical_desc.strip(), text,
                        image_to_b64(img) if img is not None else None)
                    audit("new_analysis", pid, name, f"визит №{ss['last_record_id']}")
                    ss["_select_patient"] = pid
                    st.rerun()
                except Image.UnidentifiedImageError:
                    st.error("Не удалось открыть изображение. Загрузите JPG или PNG.")
                except Exception as e:  # noqa: BLE001
                    st.error(f"Ошибка при анализе: {e}")

    # Результат хранится в БД и session_state, поэтому не пропадает после
    # любого клика (rerun), и PDF можно скачать сразу.
    last_id = ss.get("last_record_id")
    last = get_record(last_id, DID) if last_id else None
    if last:
        st.divider()
        st.subheader(f"Заключение ИИ: {last[1]} ({last[2]})")
        st.caption(AI_LABEL + ". Свое заключение врача можно добавить в карточке пациента.")
        st.markdown(last[4])
        c1, c2 = st.columns(2)
        with c1:
            last_patient = get_patient(last[5], DID) or {"name": last[1]}
            pdf_button((last[0], last[2], last[3], last[4], last[6]), last_patient,
                       me["full_name"], "dl_current", use_container_width=True)
        with c2:
            if last[5]:
                st.button("🗂 Карточка пациента", on_click=go_to_card, args=(last[5],),
                          use_container_width=True, key="open_card_after")
        render_case_chat(last[0], get_patient(last[5], DID), last[3], last[4], f"new_{last[0]}")


# --- 10b. РЕНТГЕН-СНИМКИ ---
XRAY_LABEL = "🤖 Предварительное описание снимка ИИ (не является диагнозом)"


def _log_xray_pdf(pid: int | None, name: str | None, xid: int) -> None:
    log_action("xray_pdf", get_doctor(ss["doctor_id"]) if ss.get("doctor_id") else None,
               pid, name, f"рентген №{xid}")


def xray_pdf_button(x: dict, patient: dict, key: str, **kwargs) -> None:
    pat = {k: patient.get(k) for k in ("name", "birth_year", "phone", "dental_formula")}
    row = _run("SELECT x.image FROM xray_studies x JOIN patient_cards c ON c.id = x.patient_id "
               "WHERE x.id = ? AND c.doctor_id = ?", (x["id"], DID), fetch="one")
    lines = [xr.title_of(x["xray_type"], x["teeth"])]
    if (x["question"] or "").strip():
        lines.append(f"Вопрос врача: {x['question'].strip()}")
    data = cached_pdf(
        {"kind": "xray", "id": x["id"], "date": x["created"], "complaint": "\n".join(lines),
         "analysis": x["report"], "doctor_note": x["doctor_note"],
         "image": row[0] if row else None},
        pat, me["full_name"], get_clinic(),
    )
    st.download_button(
        "📥 Скачать PDF", data=data,
        file_name=f"Rentgen_{safe_filename(pat['name'] or '')}_{x['created'][:10]}.pdf",
        mime="application/pdf", key=key, on_click=_log_xray_pdf,
        args=(patient.get("id"), pat["name"], x["id"]), **kwargs,
    )


def render_xray(x: dict, p: dict, key: str) -> None:
    """Один снимок: изображение, описание ИИ, заключение врача, перенос в формулу, PDF."""
    pid, xid = p["id"], x["id"]
    c_img, c_txt = st.columns([0.45, 0.55])
    with c_img:
        img = get_xray_image(xid, DID)
        if img is not None:
            st.image(img, use_container_width=True)
        if (x["question"] or "").strip():
            st.caption(f"Вопрос врача: {x['question']}")
    with c_txt:
        st.markdown(f"#### {XRAY_LABEL}")
        st.warning(xr.DISCLAIMER, icon="⚠️")
        with st.container(border=True):
            st.markdown(x["report"])

    with st.form(f"xnote_{key}"):
        note = st.text_area(
            f"{DOCTOR_LABEL} по снимку (ваша оценка; в PDF идет перед описанием ИИ)",
            x["doctor_note"] or "", height=110,
        )
        if st.form_submit_button("Сохранить заключение врача"):
            save_xray_note(xid, DID, note.strip())
            audit("xray_note", pid, p["name"], f"рентген №{xid}")
            st.rerun()

    allowed = {str(t) for t in UPPER_TEETH + LOWER_TEETH}
    suggest = {t: c for t, c in xr.formula_suggestions(xr.findings_from_json(x["findings"])).items()
               if t in allowed}
    if suggest:
        formula = parse_formula(p["dental_formula"])
        with st.container(border=True):
            st.markdown("**🦷 Перенести находки в зубную формулу**")
            st.caption("ИИ может ошибиться. Отметьте только то, что вы сами видите на снимке. "
                       "Находки с низкой уверенностью ИИ здесь не предлагаются.")
            with st.form(f"xformula_{key}"):
                picked = []
                for t, code in suggest.items():
                    now = formula.get(t)
                    same = now == code
                    label = (f"{t}: {code} ({TOOTH_STATUSES[code]})"
                             + (" · уже в формуле" if same else
                                f" · сейчас: {now} ({TOOTH_STATUSES[now]})" if now else ""))
                    if st.checkbox(label, value=False, disabled=same, key=f"xf_{key}_{t}"):
                        picked.append(t)
                if st.form_submit_button("Перенести отмеченные"):
                    if not picked:
                        st.warning("Отметьте хотя бы один зуб")
                    else:
                        for t in picked:
                            formula[t] = suggest[t]
                        save_formula(pid, DID, formula)
                        audit("xray_formula", pid, p["name"],
                              f"рентген №{xid}: " + ", ".join(f"{t} {suggest[t]}" for t in picked))
                        st.rerun()

    c1, c2 = st.columns(2)
    with c1:
        xray_pdf_button(x, p, f"xpdf_{key}", use_container_width=True)
    with c2:
        sure = st.checkbox("Удалить этот снимок", key=f"xdel_chk_{key}")
        if sure and st.button("Удалить безвозвратно", key=f"xdel_{key}"):
            delete_xray(xid, DID)
            audit("xray_delete", pid, p["name"], f"рентген №{xid} от {x['created']}")
            if ss.get("last_xray_id") == xid:
                ss.pop("last_xray_id")
            st.rerun()


def render_card_xrays(pid: int, p: dict) -> None:
    xrays = list_xrays(pid, DID)
    st.subheader(f"🩻 Рентген-снимки ({len(xrays)})" if xrays else "🩻 Рентген-снимки")
    if not xrays:
        st.write("Снимков пока нет. Нажмите «🩻 Анализ рентген-снимка» выше.")
    for x in xrays:
        tail = " · 🩺" if (x["doctor_note"] or "").strip() else ""
        with st.expander(f"{x['created']} · {xr.title_of(x['xray_type'], x['teeth'])}{tail}"):
            render_xray(x, p, f"card_{x['id']}")


def page_xray() -> None:
    st.title("🩻 Анализ рентгеновского снимка")
    st.info("ИИ подготовит **предварительное описание** снимка: что видно по зубам, "
            "пародонту и тканям вокруг. Это не диагноз: проверьте описание и добавьте "
            "свое заключение. ФИО и телефон в ИИ не отправляются.")

    patients = list_patients(DID)
    by_id = {p["id"]: p for p in patients}
    options = [NEW_PATIENT] + list(by_id)
    if ss.get("xr_patient") not in options:
        ss["xr_patient"] = NEW_PATIENT
    sel = st.selectbox(
        "Пациент (можно начать печатать имя для поиска)",
        options,
        format_func=lambda i: "➕ Новый пациент" if i == NEW_PATIENT else patient_label(by_id[i]),
        key="xr_patient",
    )
    patient = get_patient(sel, DID) if sel != NEW_PATIENT else None
    if patient:
        st.button("🗂 Открыть карточку", on_click=go_to_card, args=(sel,), key="xr_open_card")

    with st.form("xray_form", clear_on_submit=False):
        if patient is None:
            c1, c2, c3 = st.columns([0.4, 0.3, 0.3])
            with c1:
                new_name = st.text_input("ФИО или инициалы пациента *", max_chars=80)
            with c2:
                new_phone = st.text_input("Телефон *", max_chars=30, value="+998 ",
                                          placeholder="+998 90 123 45 67")
            with c3:
                new_year = year_input("Год рождения *", None, "new_year_xr")
        c1, c2 = st.columns([0.5, 0.5])
        with c1:
            up_file = st.file_uploader("Рентген-снимок (JPG, PNG, TIFF) *",
                                       type=["jpg", "jpeg", "png", "tif", "tiff", "webp"])
            st.caption("Снимок из программы рентгена сохраните как JPG или PNG. "
                       "Фото экрана тоже подойдет, если оно резкое и без бликов.")
        with c2:
            xray_type = st.selectbox("Вид снимка", list(xr.XRAY_TYPES),
                                     format_func=xr.XRAY_TYPES.get)
            teeth = st.text_input("Зубы или участок (необязательно)", max_chars=120,
                                  placeholder="например, 36, 37 или фронт нижней челюсти")
            question = st.text_area("Что вас интересует (необязательно)", height=90,
                                    max_chars=1000,
                                    placeholder="например: есть ли очаг у корней 36?")
        submitted = st.form_submit_button("Описать снимок ✨", use_container_width=True)

    if submitted:
        missing = (missing_new_patient_fields(new_name, new_phone, new_year)
                   if patient is None else [])
        if missing:
            st.warning("Заполните: " + ", ".join(missing) + ".")
        elif not up_file:
            st.warning("Загрузите рентген-снимок.")
        elif up_file.size > MAX_UPLOAD_MB * 1024 * 1024:
            st.warning(f"Файл больше {MAX_UPLOAD_MB} МБ.")
        else:
            with st.spinner("ИИ изучает снимок..."):
                try:
                    img = prepare_xray(up_file)
                    result = run_xray_analysis(patient or {"birth_year": new_year}, img,
                                               xray_type, teeth, question)
                    if not result["is_dental_xray"]:
                        st.error("ИИ считает, что это не стоматологический рентген-снимок "
                                 "или его нельзя разобрать. Загрузите другой файл. "
                                 + (f"Комментарий ИИ: {result['quality'] or result['summary']}"
                                    if (result["quality"] or result["summary"]) else ""))
                    else:
                        if patient is None:
                            pid = create_patient(DID, new_name.strip(), new_year,
                                                 new_phone.strip())
                            name = new_name.strip()
                            audit("create_patient", pid, name)
                        else:
                            pid, name = patient["id"], patient["name"]
                        ss["last_xray_id"] = save_xray(
                            pid, DID, xray_type, teeth.strip(), question.strip(),
                            xr.report_markdown(result), result["findings"], xray_to_b64(img))
                        audit("xray_analysis", pid, name, f"рентген №{ss['last_xray_id']}")
                        ss["_select_xray_patient"] = pid
                        st.rerun()
                except Image.UnidentifiedImageError:
                    st.error("Не удалось открыть файл. Загрузите снимок в JPG или PNG.")
                except Exception as e:  # noqa: BLE001
                    st.error(f"Ошибка при анализе: {e}")

    last_id = ss.get("last_xray_id")
    last = get_xray(last_id, DID) if last_id else None
    if last:
        p = get_patient(last["patient_id"], DID)
        if p:
            st.divider()
            st.subheader(f"Снимок: {p['name']} ({last['created']})")
            st.caption("Описание сохранено в карточке пациента, раздел «🩻 Рентген-снимки».")
            render_xray(last, p, f"new_{last['id']}")


# --- 11. ПАЦИЕНТЫ ---
def render_formula(pid: int, formula: dict[str, str]) -> None:
    st.subheader("🦷 Зубная формула (FDI)")
    st.markdown(formula_html(formula), unsafe_allow_html=True)
    st.caption("Обозначения: " + ", ".join(f"**{k}** {v}" for k, v in TOOTH_STATUSES.items()))

    clear = "✓ здоров (убрать отметку)"
    with st.form(f"formula_{pid}", clear_on_submit=True):
        c1, c2 = st.columns([0.6, 0.4])
        with c1:
            teeth = st.multiselect(
                "Зубы (можно выбрать несколько)",
                UPPER_TEETH + LOWER_TEETH,
                placeholder="например, 16, 36",
            )
        with c2:
            status = st.selectbox(
                "Состояние",
                list(TOOTH_STATUSES) + [clear],
                format_func=lambda k: k if k == clear else f"{k}: {TOOTH_STATUSES[k]}",
            )
        if st.form_submit_button("Отметить на схеме"):
            if not teeth:
                st.warning("Выберите хотя бы один зуб")
            else:
                for t in teeth:
                    if status == clear:
                        formula.pop(str(t), None)
                    else:
                        formula[str(t)] = status
                save_formula(pid, DID, formula)
                audit("edit_formula", pid, (get_patient(pid, DID) or {}).get("name"),
                      "зубы " + ", ".join(str(t) for t in teeth)
                      + (": здоров" if status == clear else f": {status}"))
                st.rerun()


def render_portal_access(pid: int, p: dict) -> None:
    _, active = get_portal_status(pid, DID)
    title = "🔑 Кабинет пациента: " + ("доступ открыт" if active else "доступ закрыт")
    need = "имя, фамилию" + (" и год рождения" if PATIENT_LOGIN_NEEDS_YEAR else "")
    with st.expander(title):
        st.write("Пациент входит на вкладке «Я пациент» по номеру телефона и коду, который "
                 "приходит в Telegram"
                 + (f" (или без кода: вводит {need}, как в карточке)" if name_login_enabled()
                    else "")
                 + ". Он видит свои данные, зубную формулу и все свои заключения с PDF, "
                 "но ничего не может изменить. Заметки врача он не видит.")
        if active:
            c1, c2 = st.columns(2)
            if c1.button("🔢 Выдать код для входа", key=f"portal_code_{pid}"):
                tail = tg.phone_tail(p["phone"])
                if not tail:
                    st.warning("Сначала укажите в карточке полный номер телефона.")
                    return
                code = issue_code(tail, DOCTOR_CODE_MINUTES)
                audit("portal_code", pid, p["name"])
                st.success(f"Код для входа: **{code}**. Действует {DOCTOR_CODE_MINUTES} минут. "
                           "Назовите его пациенту: он вводит свой телефон, нажимает "
                           "«Получить код» и вводит этот код.")
            c1.caption("Для пациента без Telegram.")
            if c2.button("Закрыть доступ", key=f"portal_off_{pid}"):
                close_patient_portal(pid, DID)
                audit("portal_close", pid, p["name"])
                st.rerun()
        elif st.button("Открыть доступ", key=f"portal_on_{pid}", type="primary"):
            err = open_patient_portal(pid, DID)
            if err:
                st.warning(err)
            else:
                audit("portal_open", pid, p["name"])
                st.rerun()


def render_card_telegram(pid: int, p: dict) -> None:
    """Карточка: подключен ли пациент к напоминаниям и ссылка для подключения."""
    bot = tg_bot()
    if not bot:
        return
    linked = tg_linked(pid)
    with st.expander("📲 Напоминания в Telegram: " + ("подключены ✅" if linked
                                                      else "не подключены")):
        if linked:
            st.write("Пациент получает подтверждение записи, напоминания за день и за "
                     "2 часа до приема и сообщения об отмене.")
            if st.button("Отключить", key=f"tg_off_{pid}"):
                tg_unlink(pid)
                audit("tg_off", pid, p["name"])
                st.rerun()
            return
        st.write("Отправьте пациенту эту ссылку (в Telegram, WhatsApp или SMS). Он откроет "
                 "ее и нажмет «Старт». Ссылка действует 7 дней.")
        st.code(tg_link_for(pid), language=None)
        st.caption(f"Или пациент сам находит бота @{bot}, нажимает «Старт» и кнопку "
                   "«Поделиться номером». Номер должен совпадать с телефоном в карточке. "
                   "Пациент с открытым кабинетом может подключиться и там.")
        if st.button("🔄 Проверить подключение", key=f"tg_check_{pid}"):
            tg_check()
            st.rerun()


# --- 11a. ПЛАН ЛЕЧЕНИЯ И СМЕТА ---
CUSTOM_SERVICE = 0           # пункт «Своя услуга» в списке услуг
ALL_TEETH = UPPER_TEETH + LOWER_TEETH


def tooth_label(t: int, formula: dict[str, str]) -> str:
    code = formula.get(str(t))
    return f"{t} · {code} ({TOOTH_STATUSES.get(code, '')})" if code else str(t)


def service_label(s: dict) -> str:
    unit = " за зуб" if s["per_tooth"] else ""
    cat = f"{s['category']}: " if s["category"] else ""
    return f"{cat}{s['name']} — {money(s['price'])}{unit}"


def items_table_df(items: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(
        [{"id": i["id"], "Фаза": plan.PHASE_ROMAN.get(plan.to_int(i["phase"], 2), "II"),
          "Зуб": i["tooth"] or "", "Услуга": i["name"], "Кол-во": plan.to_int(i["qty"], 1),
          "Цена": int(i["price"]), "Скидка %": plan.to_int(i["discount"]),
          "Сумма": money(plan.item_sum(i)), "Выполнено": i["done"], "Оплачено": i["paid"],
          "Комментарий": i["note"] or ""} for i in items],
        columns=["id", "Фаза", "Зуб", "Услуга", "Кол-во", "Цена", "Скидка %", "Сумма",
                 "Выполнено", "Оплачено", "Комментарий"],
    )


def table_row_item(row: dict) -> dict:
    teeth, bad = plan.parse_teeth(row.get("Зуб"))
    note = row.get("Комментарий")
    name = row.get("Услуга")
    return {
        "phase": plan.ROMAN_PHASE.get(row.get("Фаза") or "", 2),
        # неверный номер зуба оставляем как есть, чтобы check_item его показал
        "tooth": plan.teeth_text(teeth) if not bad else str(row.get("Зуб") or ""),
        "name": (name if isinstance(name, str) else "").strip()[:200],
        "qty": plan.to_int(row.get("Кол-во"), 1),
        "price": plan.to_int(row.get("Цена")),
        "discount": plan.to_int(row.get("Скидка %")),
        "note": (note if isinstance(note, str) else "").strip()[:300],
        "done": plan.to_bool(row.get("Выполнено")),
        "paid": plan.to_bool(row.get("Оплачено")),
    }


ITEM_COMPARE = ("phase", "tooth", "name", "qty", "price", "discount", "note", "done", "paid")


def render_plan_editor(pl: dict, p: dict) -> None:
    pid, plan_id = p["id"], pl["id"]
    items = list_plan_items(plan_id)
    formula = parse_formula(p["dental_formula"])
    flash = ss.pop(f"plan_flash_{plan_id}", None)
    if flash:
        st.success(flash)

    render_plan_totals(items, pl["discount"])
    _, portal_on = get_portal_status(pid, DID)
    if pl["status"] in plan.PATIENT_VISIBLE:
        st.caption("👁 Пациент видит этот план и смету в своем кабинете."
                   if portal_on else
                   "👁 План согласован, но кабинет пациента закрыт: пациент увидит план, "
                   "когда вы откроете ему кабинет (блок «🔑 Кабинет пациента» ниже).")
    else:
        st.caption("🙈 Пациент этот план не видит. Чтобы показать, поставьте статус "
                   "«Согласован» в настройках плана.")
    if USE_PG:
        payments = [x for x in list_plan_payments(plan_id) if x["status"] != "new"]
        if payments:
            with st.expander(f"💳 Онлайн-оплаты пациента ({len(payments)})"):
                st.caption("Оплаченные онлайн услуги отмечаются «Оплачено» автоматически.")
                render_payments_history(payments, f"doc_pay_hist_{plan_id}")
        elif pay_methods() and pl["status"] in plan.PATIENT_VISIBLE:
            st.caption("💳 Пациент может оплатить этот план онлайн в своем кабинете "
                       "(" + ", ".join(pay.PROVIDERS[m] for m in pay_methods()) + ").")

    with st.expander("⚙️ Название, статус, общая скидка, комментарий"):
        with st.form(f"plan_set_{plan_id}"):
            title = st.text_input("Название плана", pl["title"], max_chars=100)
            c1, c2 = st.columns(2)
            with c1:
                codes = list(plan.STATUSES)
                status = st.selectbox("Статус", codes, index=codes.index(pl["status"])
                                      if pl["status"] in codes else 0,
                                      format_func=lambda k: plan.STATUSES[k])
            with c2:
                discount = st.number_input("Общая скидка на весь план, %", 0, 100,
                                           plan.to_int(pl["discount"]), step=1)
            note = st.text_area("Комментарий для пациента (виден в кабинете и в смете)",
                                pl["note"] or "", max_chars=1000, height=80)
            if st.form_submit_button("💾 Сохранить"):
                if not title.strip():
                    st.warning("Название не может быть пустым")
                else:
                    update_plan(plan_id, DID, title.strip(), status, int(discount), note.strip())
                    if status != pl["status"]:
                        audit("plan_status", pid, p["name"],
                              f"план №{plan_id}: {plan.STATUSES[status]}")
                    else:
                        audit("plan_edit", pid, p["name"], f"план №{plan_id}: настройки, "
                              f"скидка {int(discount)}%")
                    st.rerun()

    st.markdown("**➕ Добавить услугу в план**")
    services = list_services(active_only=True)
    by_id = {s["id"]: s for s in services}
    with st.form(f"plan_add_{plan_id}", clear_on_submit=True):
        c1, c2 = st.columns([0.35, 0.65])
        with c1:
            phase = st.selectbox("Фаза", list(plan.PHASES), index=1,
                                 format_func=lambda k: plan.PHASES[k])
        with c2:
            svc = st.selectbox("Услуга из прайс-листа", list(by_id) + [CUSTOM_SERVICE],
                               format_func=lambda k: service_label(by_id[k]) if k in by_id
                               else "✍️ Своя услуга (нет в прайс-листе)")
        teeth = st.multiselect("Зубы по FDI (можно несколько; для услуги «за зуб» будет "
                               "строка на каждый зуб)", ALL_TEETH,
                               format_func=lambda t: tooth_label(t, formula))
        c1, c2, c3, c4 = st.columns([0.15, 0.15, 0.45, 0.25])
        with c1:
            qty = st.number_input("Кол-во", 1, plan.MAX_QTY, 1, step=1)
        with c2:
            disc = st.number_input("Скидка, %", 0, 100, 0, step=1)
        with c3:
            custom_name = st.text_input("Своя услуга: название", max_chars=200)
        with c4:
            custom_price = st.number_input(f"Своя услуга: цена, {currency()}", 0,
                                           plan.MAX_PRICE, 0, step=10_000)
        if st.form_submit_button("Добавить"):
            if svc == CUSTOM_SERVICE:
                service = {"id": None, "name": custom_name.strip(), "price": int(custom_price),
                           "per_tooth": False}
            else:
                service = by_id[svc]
            if not service["name"]:
                st.warning("Для своей услуги напишите название.")
            else:
                rows = plan.expand_service(phase, service, list(teeth), int(qty), int(disc))
                save_plan_items(plan_id, DID, rows, [], [])
                where = f", зубы {plan.teeth_text(list(teeth))}" if teeth else ""
                audit("plan_edit", pid, p["name"],
                      f"план №{plan_id}: добавлено «{service['name']}»{where}")
                ss[f"plan_ver_{plan_id}"] = ss.get(f"plan_ver_{plan_id}", 0) + 1
                st.rerun()

    st.markdown("**🧾 Услуги плана**")
    if not items:
        st.caption("Пока пусто. Добавьте услуги формой выше.")
    else:
        st.caption("Можно менять прямо в таблице: фазу, зуб, количество, цену, скидку. "
                   "Галочки «Выполнено» и «Оплачено» отмечайте по ходу лечения. Чтобы удалить "
                   "строку, выделите ее слева и нажмите 🗑 над таблицей. Потом нажмите "
                   "«Сохранить таблицу». Суммы пересчитаются после сохранения.")
        ver = ss.get(f"plan_ver_{plan_id}", 0)
        edited = st.data_editor(
            items_table_df(items),
            key=f"plan_tbl_{plan_id}_{ver}",
            num_rows="dynamic",
            hide_index=True,
            width="stretch",
            # галочки сразу после услуги, чтобы они были видны без прокрутки вправо
            column_order=["Фаза", "Зуб", "Услуга", "Выполнено", "Оплачено", "Кол-во", "Цена",
                          "Скидка %", "Сумма", "Комментарий"],
            column_config={
                "id": None,
                "Фаза": st.column_config.SelectboxColumn(
                    options=list(plan.ROMAN_PHASE), required=True, width="small",
                    help="I боль/воспаление · II санация · III реконструкция · IV профилактика"),
                "Зуб": st.column_config.TextColumn(width="small", help="FDI, например 36 или 36, 37"),
                "Услуга": st.column_config.TextColumn(width="medium", required=True),
                "Кол-во": st.column_config.NumberColumn(min_value=1, max_value=plan.MAX_QTY,
                                                        step=1, width="small"),
                "Цена": st.column_config.NumberColumn(min_value=0, max_value=plan.MAX_PRICE,
                                                      step=1000, format="localized",
                                                      help=f"за единицу, {currency()}"),
                "Скидка %": st.column_config.NumberColumn(min_value=0, max_value=100, step=1,
                                                          width="small"),
                "Сумма": st.column_config.TextColumn(disabled=True),
                "Выполнено": st.column_config.CheckboxColumn(),
                "Оплачено": st.column_config.CheckboxColumn(),
                "Комментарий": st.column_config.TextColumn(),
            },
        )
        if st.button("💾 Сохранить таблицу", key=f"plan_save_{plan_id}_{ver}", type="primary"):
            save_plan_table(plan_id, pid, p["name"], items, edited.to_dict("records"))

    plan_pdf_button(pl, items, p, me["full_name"], f"plan_pdf_{plan_id}")

    with st.expander("🗑 Удалить план"):
        sure = st.checkbox("Да, удалить этот план и все его строки", key=f"plan_del_chk_{plan_id}")
        if sure and st.button("Удалить план безвозвратно", key=f"plan_del_{plan_id}"):
            delete_plan(plan_id, DID)
            audit("plan_delete", pid, p["name"], f"план №{plan_id} «{pl['title']}»")
            ss.pop(f"plan_sel_{pid}", None)
            st.rerun()


def save_plan_table(plan_id: int, pid: int, pname: str, items: list[dict],
                    records: list[dict]) -> None:
    """Сравнивает таблицу с базой и сохраняет только изменения."""
    old = {i["id"]: i for i in items}
    added, updated, errors = [], [], []
    seen: set[int] = set()
    for n, row in enumerate(records, 1):
        iid = plan.to_int(row.get("id"), 0)
        item = table_row_item(row)
        if iid in old:
            seen.add(iid)
            prev = old[iid]
            prev_norm = {k: prev.get(k) for k in ITEM_COMPARE}
            prev_norm["phase"] = plan.to_int(prev["phase"], 2)
            prev_norm["tooth"] = prev["tooth"] or ""
            prev_norm["note"] = prev["note"] or ""
            prev_norm["qty"] = plan.to_int(prev["qty"], 1)
            prev_norm["discount"] = plan.to_int(prev["discount"])
            if all(item[k] == prev_norm[k] for k in ITEM_COMPARE):
                continue
            item["id"] = iid
            updated.append(item)
        else:
            if not item["name"] and not row.get("Зуб") and not plan.to_int(row.get("Цена")):
                continue  # пустая строка, которую случайно добавили
            added.append(item)
        errs = plan.check_item(item)
        if errs:
            errors.append(f"строка {n} ({item['name'] or 'без названия'}): " + "; ".join(errs))
    deleted = [iid for iid in old if iid not in seen]
    if errors:
        st.error("Не сохранено, исправьте:\n\n" + "\n".join(f"- {e}" for e in errors))
        return
    if not (added or updated or deleted):
        st.info("Изменений нет.")
        return
    save_plan_items(plan_id, DID, added, updated, deleted)
    newly_done = sum(1 for i in updated if i["done"] and not old[i["id"]]["done"])
    newly_paid = [i for i in updated if i["paid"] and not old[i["id"]]["paid"]]
    parts = []
    if added:
        parts.append(f"добавлено {len(added)}")
    if updated:
        parts.append(f"изменено {len(updated)}")
    if deleted:
        parts.append(f"удалено {len(deleted)}")
    if newly_done:
        parts.append(f"выполнено {newly_done}")
    audit("plan_edit", pid, pname, f"план №{plan_id}: " + ", ".join(parts))
    if newly_paid:
        pl = get_plan(plan_id, DID)
        paid_sum = plan.apply_plan_discount(sum(plan.item_sum(i) for i in newly_paid),
                                            (pl or {}).get("discount") or 0)
        audit("plan_paid", pid, pname,
              f"план №{plan_id}: оплачено услуг {len(newly_paid)} на {money(paid_sum)}")
    ss[f"plan_ver_{plan_id}"] = ss.get(f"plan_ver_{plan_id}", 0) + 1
    ss[f"plan_flash_{plan_id}"] = "Сохранено: " + ", ".join(parts) + "."
    st.rerun()


def render_card_plans(pid: int, p: dict, visits: list[tuple]) -> None:
    st.subheader("💰 План лечения и смета")
    services = list_services(active_only=True)
    plans = list_plans(pid, DID)
    if not services:
        st.info("Прайс-лист пуст. " + (
            f"Заполните его в разделе «{PAGE_PRICES}» (там есть кнопка с примерным списком)."
            if me["is_admin"] else
            f"Попросите администратора заполнить раздел «{PAGE_PRICES}». "
            "Пока можно добавлять свои услуги вручную."))

    with st.expander("➕ Новый план лечения", expanded=not plans):
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**Пустой план**")
            with st.form(f"plan_new_{pid}", clear_on_submit=True):
                title = st.text_input("Название",
                                      value=f"План лечения от {datetime.now():%d.%m.%Y}",
                                      max_chars=100)
                if st.form_submit_button("Создать план"):
                    new_id = create_plan(pid, DID, title.strip() or "План лечения")
                    audit("plan_create", pid, p["name"], f"план №{new_id}")
                    ss[f"_plan_open_{pid}"] = new_id
                    st.rerun()
        with c2:
            st.markdown("**🤖 Черновик от ИИ**")
            st.caption("ИИ прочитает заключение визита (и ваше, если есть) и подберет услуги "
                       "из прайс-листа по фазам I–IV. Вы потом проверите и исправите. "
                       "Пациент черновик не видит.")
            if not visits:
                st.caption("Сначала нужен визит с заключением ИИ.")
            elif not services:
                st.caption("Нужен прайс-лист.")
            else:
                by_v = {v[0]: v for v in visits}
                vid = st.selectbox("По заключению визита", list(by_v),
                                   format_func=lambda i: visit_title(by_v[i][1], by_v[i][2]),
                                   key=f"plan_ai_visit_{pid}")
                if st.button("🤖 Предложить черновик плана", key=f"plan_ai_{pid}"):
                    _, v_date, v_complaint, v_analysis, v_note = by_v[vid]
                    with st.spinner("ИИ составляет план..."):
                        try:
                            rows, missing = run_plan_draft(p, (v_complaint or "").strip(),
                                                           v_analysis, v_note or "", services)
                        except Exception as e:  # noqa: BLE001
                            st.error(f"Ошибка ИИ: {e}")
                            rows, missing = None, []
                    if rows is not None:
                        if not rows:
                            st.warning("ИИ не подобрал услуг из прайс-листа. Составьте план "
                                       "вручную." + (" Не хватает в прайсе: " + "; ".join(missing)
                                                     if missing else ""))
                        else:
                            new_id = create_plan(pid, DID, f"Черновик ИИ от {datetime.now():%d.%m.%Y}",
                                                 rows, visit_id=vid)
                            audit("plan_ai", pid, p["name"],
                                  f"план №{new_id} по визиту №{vid}, услуг: {len(rows)}")
                            msg = (f"🤖 ИИ предложил услуг: {len(rows)}. Проверьте цены, зубы "
                                   "и фазы, удалите лишнее.")
                            if missing:
                                msg += " Нет в прайс-листе: " + "; ".join(missing) + "."
                            ss[f"plan_flash_{new_id}"] = msg
                            ss[f"_plan_open_{pid}"] = new_id
                            st.rerun()

    if not plans:
        return
    by_id = {pl["id"]: pl for pl in plans}
    key = f"plan_sel_{pid}"
    if f"_plan_open_{pid}" in ss:
        ss[key] = ss.pop(f"_plan_open_{pid}")
    if ss.get(key) not in by_id:
        ss[key] = plans[0]["id"]
    sel = st.selectbox(
        f"Планов у пациента: {len(plans)}", list(by_id), key=key,
        format_func=lambda i: f"№{i} · {by_id[i]['title']} · "
                              f"{plan.STATUSES.get(by_id[i]['status'], '').split(' (')[0]}",
    )
    with st.container(border=True):
        render_plan_editor(by_id[sel], p)


# --- 12d. ПРАЙС-ЛИСТ (только для администратора) ---
def page_prices() -> None:
    st.title("💰 Прайс-лист услуг")
    st.caption("Из этого списка врачи собирают планы лечения и сметы. Цены целыми числами. "
               "Если цену поменять, уже составленные планы не изменятся: в них остается "
               "цена на день составления.")
    flash = ss.pop("prices_flash", None)
    if flash:
        st.success(flash)

    with st.form("currency_form"):
        c1, c2 = st.columns([0.3, 0.7])
        with c1:
            cur = st.text_input("Валюта в сметах", currency(), max_chars=10)
        with c2:
            st.write("")
            st.write("")
            saved = st.form_submit_button("Сохранить валюту")
        if saved:
            save_clinic({"currency": cur.strip() or plan.DEFAULT_CURRENCY})
            audit("price_list", details=f"валюта: {cur.strip() or plan.DEFAULT_CURRENCY}")
            st.rerun()

    services = list_services()
    if not services:
        st.info("Прайс-лист пока пуст. Можно начать с примерного списка частых услуг "
                "и поменять цены на свои.")
        if st.button("📋 Заполнить примерным списком", type="primary"):
            save_price_list([{"category": c, "name": n, "price": pr, "per_tooth": pt}
                             for c, n, pr, pt in plan.SAMPLE_PRICES], [], [])
            audit("price_list", details=f"примерный список: {len(plan.SAMPLE_PRICES)} услуг")
            ss["prices_flash"] = ("Добавлен примерный список. ⚠️ Цены условные: обязательно "
                                  "поставьте цены вашей клиники и нажмите «Сохранить прайс».")
            st.rerun()

    st.caption("Меняйте прямо в таблице. Новая услуга: строка «+» внизу. Удалить: выделите "
               "строку слева и нажмите 🗑. «За зуб»: цена считается за каждый зуб. "
               "Снимите «Активна», чтобы услуга не предлагалась врачам, но осталась в списке.")
    ver = ss.get("prices_ver", 0)
    df = pd.DataFrame(
        [{"id": s["id"], "Раздел": s["category"], "Услуга": s["name"], "Цена": s["price"],
          "За зуб": s["per_tooth"], "Активна": s["active"]} for s in services],
        columns=["id", "Раздел", "Услуга", "Цена", "За зуб", "Активна"],
    )
    edited = st.data_editor(
        df, key=f"prices_{ver}", num_rows="dynamic", hide_index=True,
        width="stretch",
        column_config={
            "id": None,
            "Раздел": st.column_config.TextColumn(help="например: Терапия, Хирургия"),
            "Услуга": st.column_config.TextColumn(width="large", required=True),
            "Цена": st.column_config.NumberColumn(min_value=0, max_value=plan.MAX_PRICE,
                                                  step=1000, format="localized",
                                                  help=f"в валюте: {currency()}"),
            "За зуб": st.column_config.CheckboxColumn(default=False),
            "Активна": st.column_config.CheckboxColumn(default=True),
        },
    )
    if st.button("💾 Сохранить прайс", type="primary", key=f"prices_save_{ver}"):
        old = {s["id"]: s for s in services}
        added, updated, errors, seen = [], [], [], set()
        for n, row in enumerate(edited.to_dict("records"), 1):
            name = row.get("Услуга")
            cat = row.get("Раздел")
            item = {
                "category": (cat if isinstance(cat, str) else "").strip()[:60],
                "name": (name if isinstance(name, str) else "").strip()[:200],
                "price": plan.to_int(row.get("Цена")),
                "per_tooth": plan.to_bool(row.get("За зуб")),
                "active": plan.to_bool(row.get("Активна"), default=True),
            }
            sid = plan.to_int(row.get("id"), 0)
            if sid in old:
                seen.add(sid)
                prev = old[sid]
                if all(item[k] == prev[k] for k in item):
                    continue
                item["id"] = sid
                updated.append(item)
            elif not item["name"] and not item["price"]:
                continue
            else:
                added.append(item)
            if not item["name"]:
                errors.append(f"строка {n}: нет названия услуги")
            if not 0 <= item["price"] <= plan.MAX_PRICE:
                errors.append(f"строка {n}: неверная цена")
        deleted = [sid for sid in old if sid not in seen]
        if errors:
            st.error("Не сохранено, исправьте:\n\n" + "\n".join(f"- {e}" for e in errors))
        elif not (added or updated or deleted):
            st.info("Изменений нет.")
        else:
            save_price_list(added, updated, deleted)
            summary = f"добавлено {len(added)}, изменено {len(updated)}, удалено {len(deleted)}"
            audit("price_list", details=summary)
            ss["prices_ver"] = ver + 1
            ss["prices_flash"] = f"Прайс сохранен: {summary}."
            st.rerun()

    if services:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(["Раздел", "Услуга", f"Цена ({currency()})", "За зуб", "Активна"])
        for s in services:
            writer.writerow([s["category"], s["name"], s["price"],
                             "да" if s["per_tooth"] else "", "да" if s["active"] else "нет"])
        st.download_button("📥 Скачать прайс (CSV для Excel)",
                           data=("﻿" + buf.getvalue()).encode("utf-8"),
                           file_name="price_list.csv", mime="text/csv")


def render_card(pid: int) -> None:
    p = get_patient(pid, DID)
    if not p:
        st.info("Пациент не найден")
        return
    visits = list_visits(pid, DID)
    # Открытие карточки пишем один раз, а не при каждом клике внутри нее
    if ss.get("_audit_viewed") != pid:
        ss["_audit_viewed"] = pid
        audit("view_patient", pid, p["name"])

    st.header(f"🦷 {p['name']}")
    c1, c2, c3 = st.columns(3)
    if p["birth_year"]:
        c1.metric("Год рождения", p["birth_year"],
                  f"{datetime.now().year - int(p['birth_year'])} лет", delta_color="off")
    else:
        c1.metric("Год рождения", "—")
    c2.metric("Телефон", p["phone"] or "—")
    c3.metric("Визитов", len(visits))
    if (p["anamnesis"] or "").strip():
        st.write(f"**Анамнез:** {p['anamnesis']}")
    if (p["notes"] or "").strip():
        st.write(f"**Заметки:** {p['notes']}")

    b1, b2 = st.columns(2)
    b1.button("🔬 Новый анализ для этого пациента", type="primary",
              on_click=go_to_analysis, args=(pid,), use_container_width=True)
    b2.button("🩻 Анализ рентген-снимка", on_click=go_to_xray, args=(pid,),
              use_container_width=True)

    with st.expander("✏️ Изменить данные пациента"):
        with st.form(f"edit_{pid}"):
            name = st.text_input("ФИО или инициалы", p["name"], max_chars=80)
            c1, c2 = st.columns(2)
            with c1:
                year = year_input("Год рождения", p["birth_year"], f"year_{pid}")
            with c2:
                phone = st.text_input("Телефон", p["phone"] or "", max_chars=30)
            anamnesis = st.text_area(
                "Анамнез: аллергии, болезни, препараты, беременность (передается в ИИ)",
                p["anamnesis"] or "",
            )
            notes = st.text_area("Заметки врача (в ИИ не передаются)", p["notes"] or "")
            if st.form_submit_button("Сохранить"):
                if not name.strip():
                    st.warning("Имя не может быть пустым")
                else:
                    update_patient(pid, DID, name.strip(), year, phone.strip(),
                                   anamnesis.strip(), notes.strip())
                    audit("edit_patient", pid, name.strip())
                    st.rerun()

    st.divider()
    render_card_appointments(pid)

    st.divider()
    render_formula(pid, parse_formula(p["dental_formula"]))

    st.divider()
    render_card_plans(pid, p, visits)

    st.divider()
    render_card_xrays(pid, p)

    st.divider()
    st.subheader("📋 История визитов")
    if not visits:
        st.write("Визитов пока нет")
    for v_id, v_date, v_complaint, v_analysis, v_note in visits:
        tail = " · 🩺" if (v_note or "").strip() else ""
        with st.expander(visit_title(v_date, v_complaint) + tail):
            if (v_complaint or "").strip():
                st.write(f"**Жалобы:** {v_complaint}")
            with st.form(f"note_{v_id}"):
                note = st.text_area(
                    f"{DOCTOR_LABEL} (ваш диагноз и назначения, пациент увидит его в кабинете)",
                    v_note or "", height=120,
                )
                if st.form_submit_button("Сохранить заключение врача"):
                    save_doctor_note(v_id, DID, note.strip())
                    audit("doctor_note", pid, p["name"], f"визит №{v_id} от {v_date}")
                    st.rerun()
            st.markdown(f"#### {AI_LABEL}")
            with st.container(border=True):
                st.markdown(v_analysis)
            pdf_button((v_id, v_date, v_complaint, v_analysis, v_note), p, me["full_name"],
                       f"dl_{v_id}")
            render_case_chat(v_id, p, v_complaint, v_analysis, f"card_{v_id}")
            st.write("")
            sure = st.checkbox("Удалить этот визит", key=f"del_chk_{v_id}")
            if sure and st.button("Удалить безвозвратно", key=f"del_{v_id}"):
                delete_record(v_id, DID)
                audit("delete_visit", pid, p["name"], f"визит №{v_id} от {v_date}")
                if ss.get("last_record_id") == v_id:
                    ss.pop("last_record_id")
                st.rerun()

    st.divider()
    render_portal_access(pid, p)
    render_card_telegram(pid, p)

    st.divider()
    with st.expander("🗑 Удалить пациента"):
        st.write("Удалится карточка и все визиты пациента. Отменить нельзя.")
        sure = st.checkbox("Да, я понимаю", key=f"del_p_chk_{pid}")
        if sure and st.button("Удалить пациента безвозвратно", type="primary",
                              key=f"del_p_{pid}"):
            delete_patient(pid, DID)
            audit("delete_patient", pid, p["name"], f"визитов удалено: {len(visits)}")
            ss.pop("card_patient", None)
            ss.pop("last_record_id", None)
            st.rerun()


def page_patients() -> None:
    st.title("🗂 Пациенты")
    query = st.text_input(
        "🔍 Поиск: имя, телефон, заметки или слово из жалоб и заключений",
        key="patient_search",
    )

    with st.expander("➕ Добавить пациента"):
        with st.form("new_patient"):
            c1, c2, c3 = st.columns([0.4, 0.3, 0.3])
            with c1:
                name = st.text_input("ФИО или инициалы *", max_chars=80)
            with c2:
                phone = st.text_input("Телефон *", max_chars=30,
                                      value="+998 ",
                                      placeholder="+998 90 123 45 67")
            with c3:
                year = year_input("Год рождения *", None, "new_year_card")
            anamnesis = st.text_area(
                "Анамнез: аллергии, болезни, препараты (передается в ИИ)"
            )
            notes = st.text_area("Заметки врача (в ИИ не передаются)")
            if st.form_submit_button("Создать карточку"):
                missing = missing_new_patient_fields(name, phone, year)
                if missing:
                    st.warning("Заполните: " + ", ".join(missing) + ".")
                else:
                    pid = create_patient(DID, name.strip(), year, phone.strip(),
                                         anamnesis.strip(), notes.strip())
                    audit("create_patient", pid, name.strip())
                    ss["_open_patient"] = pid
                    st.rerun()

    found = search_patients(DID, query)
    if not found:
        st.info("Никого не нашли" if query.strip() else "Пациентов пока нет. Добавьте первого.")
        return

    ids = [p["id"] for p in found]
    by_id = {p["id"]: p for p in found}
    if ss.get("card_patient") not in ids:
        ss["card_patient"] = ids[0]
    sel = st.selectbox(
        f"Найдено пациентов: {len(found)}",
        ids,
        format_func=lambda i: patient_label(by_id[i]),
        key="card_patient",
    )
    st.divider()
    render_card(sel)


# --- 11b. ЗАПИСЬ НА ПРИЕМ (врач) ---
STATUS_STYLE = {          # цвета ячеек недельного календаря
    bk.BOOKED: "background:#dbeafe;color:#1e3a8a",
    bk.DONE: "background:#dcfce7;color:#14532d",
    bk.NO_SHOW: "background:#fee2e2;color:#7f1d1d",
}
FREE_STYLE = "background:#f0fdf4;color:#15803d"
OFF_STYLE = "background:rgba(128,128,128,.08);color:#94a3b8"


def schedule_summary(schedule: dict) -> str:
    groups: dict[tuple, list[str]] = {}
    for d in range(7):
        span = schedule["days"].get(str(d))
        if span:
            groups.setdefault(tuple(span), []).append(bk.WEEKDAYS[d])
    if not groups:
        return "рабочие дни не выбраны"
    parts = [f"{', '.join(days)} {a}–{b}" for (a, b), days in groups.items()]
    brk = schedule.get("break")
    tail = f", обед {brk[0]}–{brk[1]}" if brk else ""
    return "; ".join(parts) + tail + f", прием {schedule['slot']} мин"


def flash_booking(text: str) -> None:
    ss["_bk_msg"] = text


def do_book(pid: int, pname: str, start: datetime, minutes: int, note: str) -> bool:
    try:
        appt_id = book_appointment(DID, pid, start, minutes, "doctor", note)
    except bk.BookingError as e:
        st.warning(str(e))
        return False
    tg_notify(appt_id)
    audit("appt_book", pid, pname, f"{bk.to_str(start)}, {minutes} мин")
    flash_booking(f"{pname} записан(а): {appt_when(bk.to_str(start))}.")
    return True


def render_doctor_booking(prefix: str, schedule: dict | None, pid: int | None = None) -> None:
    """Форма «записать пациента»: в разделе записей и в карточке пациента."""
    if not schedule or not schedule["days"]:
        st.info("Сначала укажите свои часы работы: раздел «📅 Записи на прием», "
                "вкладка «⚙️ Мои часы работы».")
        return
    if pid is None:
        patients = list_patients(DID)
        if not patients:
            st.info("Пациентов пока нет. Добавьте пациента в разделе «🗂 Пациенты».")
            return
        by_id = {p["id"]: p for p in patients}
        pid = st.selectbox("Пациент", list(by_id), format_func=lambda i: patient_label(by_id[i]),
                           key=f"{prefix}_patient")
        pname = by_id[pid]["name"]
    else:
        pname = (get_patient(pid, DID) or {}).get("name", "")
    today = bk.now_local().date()
    last = today + timedelta(days=180)
    # Дату по умолчанию ставим сами: «сегодня» сервера (UTC) ночью отстает от Ташкента
    if not (isinstance(ss.get(f"{prefix}_day"), date) and today <= ss[f"{prefix}_day"] <= last):
        ss[f"{prefix}_day"] = today
    day = st.date_input("День", min_value=today, max_value=last,
                        format="DD.MM.YYYY", key=f"{prefix}_day")
    custom = st.toggle("Другое время (вне сетки, например срочный пациент)",
                       key=f"{prefix}_custom")
    if custom:
        c1, c2 = st.columns(2)
        t = c1.time_input("Время", value=None, step=300, key=f"{prefix}_time")
        minutes = c2.selectbox("Длительность, мин", bk.SLOT_CHOICES,
                               index=bk.SLOT_CHOICES.index(schedule["slot"])
                               if schedule["slot"] in bk.SLOT_CHOICES else 2,
                               key=f"{prefix}_min")
        start = datetime.combine(day, t) if t else None
    else:
        minutes = schedule["slot"]
        slots = day_free_slots(DID, schedule, day)
        if not slots:
            reason = ("в этот день вы не принимаете" if not bk.grid_slots(schedule, day)
                      else "свободных окон нет")
            st.warning(f"{day_title(day)}: {reason}.")
            near = nearest_free_days(DID, schedule, day + timedelta(days=1), 0)
            if near:
                st.caption("Ближайшие дни с окнами: " + ", ".join(
                    f"{d:%d.%m} ({bk.WEEKDAYS[d.weekday()]}, {n})" for d, n in near))
            return
        start = pick_time(f"Свободное время, {day_title(day)}", slots, f"{prefix}_slot_{day}")
    note = st.text_input("Комментарий (по желанию): цель визита", max_chars=200,
                         key=f"{prefix}_note")
    if st.button("📅 Записать", type="primary", key=f"{prefix}_go"):
        if not start:
            st.warning("Выберите время")
        elif start < bk.now_local():
            st.warning("Это время уже прошло")
        elif do_book(pid, pname, start, minutes, note):
            ss.pop(f"{prefix}_note", None)
            st.rerun()


def render_appt_row(a: dict, key: str, in_card: bool = False) -> None:
    """Одна запись в дневном календаре: кто, когда и кнопки статуса."""
    start = bk.from_str(a["start_at"])
    end = start + timedelta(minutes=a["minutes"])
    with st.container(border=True):
        c1, c2 = st.columns([0.45, 0.55])
        who = a["patient_name"] or "пациент удален"
        when = (f"{bk.WEEKDAYS[start.weekday()]}, {start:%d.%m.%Y} " if in_card else "")
        c1.markdown(f"**{when}{start:%H:%M}–{end:%H:%M}** · {bk.STATUS_TITLES.get(a['status'], '')}  \n"
                    f"{who}" + (f" · {a['phone']}" if a["phone"] else ""))
        extra = []
        if a["created_by"] == "patient":
            extra.append("🙂 записался сам через кабинет")
        if (a["note"] or "").strip():
            extra.append(f"комментарий: {a['note']}")
        if extra:
            c1.caption(" · ".join(extra))
        pname = a["patient_name"] or ""
        if a["status"] == bk.BOOKED:
            b1, b2, b3 = c2.columns(3)
            if b1.button("✅ Пришел", key=f"{key}_done"):
                set_appt_status(a["id"], DID, bk.DONE)
                audit("appt_done", a["patient_id"], pname, a["start_at"])
                st.rerun()
            if b2.button("❌ Не пришел", key=f"{key}_ns"):
                set_appt_status(a["id"], DID, bk.NO_SHOW)
                audit("appt_no_show", a["patient_id"], pname, a["start_at"])
                st.rerun()
            if b3.button("🚫 Отменить", key=f"{key}_cancel"):
                set_appt_status(a["id"], DID, bk.CANCELLED)
                audit("appt_cancel", a["patient_id"], pname, a["start_at"])
                tg_notify(a["id"])
                st.rerun()
        elif a["status"] in (bk.DONE, bk.NO_SHOW):
            if c2.button("↩️ Вернуть «Записан»", key=f"{key}_undo"):
                set_appt_status(a["id"], DID, bk.BOOKED)
                st.rerun()
        if not in_card and a["patient_name"]:
            c2.button("🗂 Карточка", key=f"{key}_card", on_click=go_to_card,
                      args=(a["patient_id"],))


def render_day(day: date, schedule: dict) -> None:
    appts = list_appointments(DID, day, day)
    live = [a for a in appts if a["status"] != bk.CANCELLED]
    cancelled = [a for a in appts if a["status"] == bk.CANCELLED]
    grid = bk.grid_slots(schedule, day)
    busy = [(bk.from_str(a["start_at"]), a["minutes"]) for a in live]
    now = bk.now_local()
    free = [s for s in grid if s >= now and not bk.overlaps(s, schedule["slot"], busy)]

    hours = bk.working_hours(schedule, day)
    if hours:
        brk = schedule.get("break")
        st.caption(f"{day_title(day)}: прием {bk.hm_str(hours[0])}–{bk.hm_str(hours[1])}"
                   + (f", обед {brk[0]}–{brk[1]}" if brk else ""))
    else:
        st.caption(f"{day_title(day)}: " + ("отпуск / выходной" if bk.is_day_off(schedule, day)
                                           else "нерабочий день"))
    c1, c2, c3 = st.columns(3)
    c1.metric("Записей", len(live))
    c2.metric("Свободных окон", len(free))
    c3.metric("Отменено", len(cancelled))

    items = [(bk.from_str(a["start_at"]), 0, a) for a in live] + [(s, 1, None) for s in free]
    if not items:
        st.write("Записей нет.")
    for start, kind, a in sorted(items, key=lambda x: (x[0], x[1])):
        if a:
            render_appt_row(a, f"day_{a['id']}")
            continue
        # Свободное окно: можно сразу записать пациента
        with st.popover(f"🟩 {start:%H:%M} · свободно"):
            patients = list_patients(DID)
            if not patients:
                st.write("Пациентов пока нет.")
                continue
            by_id = {p["id"]: p for p in patients}
            k = f"free_{start:%Y%m%d%H%M}"
            pid = st.selectbox("Пациент", list(by_id),
                               format_func=lambda i: patient_label(by_id[i]), key=f"{k}_p")
            note = st.text_input("Комментарий", max_chars=200, key=f"{k}_n")
            if st.button(f"Записать на {start:%H:%M}", type="primary", key=f"{k}_go"):
                if do_book(pid, by_id[pid]["name"], start, schedule["slot"], note):
                    st.rerun()
    if cancelled and st.checkbox("Показать отмененные", key=f"show_cancel_{day}"):
        for a in cancelled:
            render_appt_row(a, f"day_{a['id']}")


def render_week(day: date, schedule: dict) -> None:
    monday = day - timedelta(days=day.weekday())
    days = [monday + timedelta(days=i) for i in range(7)]
    appts = [a for a in list_appointments(DID, days[0], days[-1])
             if a["status"] != bk.CANCELLED]
    by_day: dict[date, list[dict]] = {d: [] for d in days}
    for a in appts:
        by_day.setdefault(bk.from_str(a["start_at"]).date(), []).append(a)
    grids = {d: bk.grid_slots(schedule, d) for d in days}
    # Воскресенье и субботу показываем, только если в них есть прием или записи
    shown = [d for d in days if d.weekday() < 5 or grids[d] or by_day[d]]
    times = sorted({s.time() for d in shown for s in grids[d]}
                   | {bk.from_str(a["start_at"]).time() for a in appts})
    now = bk.now_local()
    st.caption(f"Неделя {days[0]:%d.%m} – {days[-1]:%d.%m.%Y} · записей: {len(appts)}")
    if not times:
        st.write("На этой неделе нет ни приема, ни записей.")
        return

    cell = "padding:4px 6px;border:1px solid rgba(128,128,128,.2);font-size:13px;"
    head = "".join(
        f"<th style='{cell}{'background:#e0f2fe;' if d == now.date() else ''}'>"
        f"{bk.WEEKDAYS[d.weekday()]}<br>{d:%d.%m}</th>" for d in shown)
    rows = []
    for t in times:
        tds = [f"<td style='{cell}font-weight:600'>{t:%H:%M}</td>"]
        for d in shown:
            moment = datetime.combine(d, t)
            starts = [a for a in by_day[d] if bk.from_str(a["start_at"]) == moment]
            inside = [a for a in by_day[d] if bk.from_str(a["start_at"]) < moment
                      < bk.from_str(a["start_at"]) + timedelta(minutes=a["minutes"])]
            if starts:
                a = starts[0]
                name = html.escape(" ".join((a["patient_name"] or "удален").split()[:2]))
                icon = "🙂 " if a["created_by"] == "patient" else ""
                tds.append(f"<td style='{cell}{STATUS_STYLE.get(a['status'], '')}'>"
                           f"{icon}{name}</td>")
            elif inside:
                style = STATUS_STYLE.get(inside[0]["status"], "")
                tds.append(f"<td style='{cell}{style}'>⋮</td>")
            elif moment in grids[d] and moment >= now:
                tds.append(f"<td style='{cell}{FREE_STYLE}'>свободно</td>")
            else:
                tds.append(f"<td style='{cell}{OFF_STYLE}'></td>")
        rows.append("<tr>" + "".join(tds) + "</tr>")
    st.markdown(
        "<div style='overflow-x:auto'><table style='border-collapse:collapse;width:100%'>"
        f"<tr><th style='{cell}'></th>{head}</tr>{''.join(rows)}</table></div>",
        unsafe_allow_html=True,
    )
    st.caption("🟦 записан · 🟩 пришел · 🟥 не пришел · 🙂 записался сам · ⋮ продолжение "
               "приема. Чтобы отметить пациента или отменить запись, откройте вид «День».")


def render_schedule_editor(schedule: dict | None) -> None:
    cur = schedule or bk.parse_schedule(bk.dump_schedule(bk.DEFAULT_SCHEDULE))
    if schedule:
        st.caption(f"Сейчас: {schedule_summary(schedule)}")
    else:
        st.info("Часы работы еще не заданы, поэтому пациенты не могут записаться онлайн. "
                "Ниже стоят примерные часы: поправьте их и нажмите «Сохранить».")
    with st.form("schedule_form"):
        slot = st.selectbox("Длительность одного приема (окна), мин", bk.SLOT_CHOICES,
                            index=bk.SLOT_CHOICES.index(cur["slot"])
                            if cur["slot"] in bk.SLOT_CHOICES else 2)
        st.markdown("**Рабочие дни и часы**")
        rows = []
        for d in range(7):
            span = cur["days"].get(str(d))
            c1, c2, c3 = st.columns([0.34, 0.33, 0.33])
            on = c1.checkbox(bk.WEEKDAYS_FULL[d], value=bool(span), key=f"sch_on_{d}")
            t1 = c2.time_input("С", value=bk.hm(span[0]) if span else bk.hm("09:00"),
                               step=900, key=f"sch_from_{d}")
            t2 = c3.time_input("До", value=bk.hm(span[1]) if span else bk.hm("18:00"),
                               step=900, key=f"sch_to_{d}")
            rows.append((d, on, t1, t2))
        brk = cur.get("break")
        st.markdown("**Обеденный перерыв**")
        c1, c2, c3 = st.columns([0.34, 0.33, 0.33])
        brk_on = c1.checkbox("Есть перерыв", value=bool(brk), key="sch_brk_on")
        b1 = c2.time_input("С", value=bk.hm(brk[0]) if brk else bk.hm("13:00"), step=900,
                           key="sch_brk_from")
        b2 = c3.time_input("До", value=bk.hm(brk[1]) if brk else bk.hm("14:00"), step=900,
                           key="sch_brk_to")
        submitted = st.form_submit_button("Сохранить", type="primary")
    if submitted:
        bad = [bk.WEEKDAYS_FULL[d] for d, on, t1, t2 in rows if on and t1 >= t2]
        if bad:
            st.warning("Время «до» должно быть позже «с»: " + ", ".join(bad))
        elif brk_on and b1 >= b2:
            st.warning("Перерыв: время «до» должно быть позже «с»")
        else:
            new = {
                "slot": slot,
                "days": {str(d): [bk.hm_str(t1), bk.hm_str(t2)]
                         for d, on, t1, t2 in rows if on},
                "break": [bk.hm_str(b1), bk.hm_str(b2)] if brk_on else None,
                "off": cur.get("off") or [],
            }
            save_schedule(DID, new)
            audit("schedule", details=schedule_summary(new))
            flash_booking("Часы работы сохранены. Уже сделанные записи не изменились.")
            st.rerun()

    st.markdown("**Выходные и отпуск** (в эти дни запись закрыта)")
    if not schedule:
        st.caption("Сначала сохраните часы работы.")
        return
    off = schedule.get("off") or []
    today = bk.now_local().date()
    for i, (a, b) in enumerate(off):
        c1, c2 = st.columns([0.7, 0.3])
        d1, d2 = date.fromisoformat(a), date.fromisoformat(b)
        c1.write(f"{d1:%d.%m.%Y}" + (f" – {d2:%d.%m.%Y}" if d2 != d1 else "")
                 + (" (прошло)" if d2 < today else ""))
        if c2.button("Убрать", key=f"off_del_{i}"):
            new = dict(schedule, off=[x for j, x in enumerate(off) if j != i])
            save_schedule(DID, new)
            audit("schedule", details=f"убран выходной {a} – {b}")
            st.rerun()
    with st.form("off_form", clear_on_submit=True):
        rng = st.date_input("Добавить выходной или отпуск: выберите первый и последний день",
                            value=(), min_value=today, format="DD.MM.YYYY")
        if st.form_submit_button("Добавить"):
            if not rng:
                st.warning("Выберите дни в календаре")
            else:
                d1, d2 = (rng[0], rng[-1])
                new = dict(schedule, off=off + [[d1.isoformat(), d2.isoformat()]])
                save_schedule(DID, new)
                audit("schedule", details=f"выходной {d1} – {d2}")
                clash = [a for a in list_appointments(DID, d1, d2) if a["status"] == bk.BOOKED]
                msg = "Выходной добавлен."
                if clash:
                    msg += (f" Внимание: на эти дни уже есть записи ({len(clash)}). Они не "
                            "отменены: свяжитесь с пациентами и отмените их в календаре.")
                flash_booking(msg)
                st.rerun()


def page_appointments() -> None:
    st.title("📅 Записи на прием")
    msg = ss.pop("_bk_msg", None)
    if msg:
        st.success(msg)
    schedule = get_schedule(DID)
    st.caption("Время везде ташкентское. Сейчас: "
               f"{bk.now_local():%d.%m.%Y %H:%M}.")
    tab_cal, tab_book, tab_hours = st.tabs(
        ["📆 Календарь", "➕ Записать пациента", "⚙️ Мои часы работы"])
    with tab_cal:
        if not schedule:
            st.info("Чтобы увидеть календарь и открыть онлайн-запись, укажите часы работы "
                    "на вкладке «⚙️ Мои часы работы».")
        else:
            c1, c2 = st.columns([0.4, 0.6])
            view = c1.radio("Вид", ["День", "Неделя"], horizontal=True, key="cal_view")
            if "cal_day" not in ss:
                ss["cal_day"] = bk.now_local().date()
            day = c2.date_input("Дата", format="DD.MM.YYYY", key="cal_day")
            if view == "День":
                render_day(day, schedule)
            else:
                render_week(day, schedule)
    with tab_book:
        render_doctor_booking("bk", schedule)
    with tab_hours:
        render_schedule_editor(schedule)


def render_card_appointments(pid: int) -> None:
    """Блок в карточке пациента: его записи и быстрая запись."""
    st.subheader("📅 Записи на прием")
    msg = ss.pop("_bk_msg", None)
    if msg:
        st.success(msg)
    allp = list_patient_appointments(pid, upcoming=False)
    now_s = bk.to_str(bk.now_local())
    upcoming = [a for a in allp if a["status"] == bk.BOOKED and a["start_at"] >= now_s]
    if upcoming:
        for a in upcoming:
            render_appt_row(a, f"card_appt_{a['id']}", in_card=True)
    else:
        st.write("Будущих записей нет.")
    past = [a for a in reversed(allp) if a not in upcoming]
    if past:
        with st.expander(f"Прошлые и отмененные записи ({len(past)})"):
            for a in past[:30]:
                st.write(f"{appt_when(a['start_at'])} · {bk.STATUS_TITLES.get(a['status'], '')}"
                         + (f" · {a['note']}" if (a["note"] or "").strip() else ""))
    with st.expander("➕ Записать этого пациента на прием"):
        render_doctor_booking(f"card{pid}", get_schedule(DID), pid)


# --- 12. ВРАЧИ (только для администратора) ---
def page_doctors() -> None:
    st.title("👥 Врачи")
    st.caption("Каждый врач входит под своим логином и видит только своих пациентов.")

    pending = list_pending_doctors()
    if pending:
        st.subheader(f"🆕 Заявки на регистрацию ({len(pending)})")
        st.caption("Врач сам заполнил заявку на экране входа. Войти он сможет только после "
                   "того, как вы ее одобрите. Перед одобрением лучше позвонить врачу.")
        for d in pending:
            with st.container(border=True):
                c1, c2, c3 = st.columns([0.6, 0.2, 0.2])
                c1.markdown(f"**{d['full_name']}** · {d['specialty'] or '—'}  \n"
                            f"☎️ {d['phone'] or '—'} · логин «{d['username']}» · "
                            f"заявка от {d['created']}")
                who = f"{d['full_name']} ({d['username']})"
                if c2.button("✅ Одобрить", key=f"approve_{d['id']}", type="primary",
                             use_container_width=True):
                    approve_doctor(d["id"])
                    audit("doctor_approve", details=who)
                    st.rerun()
                if c3.button("🚫 Отклонить", key=f"reject_{d['id']}",
                             use_container_width=True):
                    reject_doctor(d["id"])
                    audit("doctor_reject", details=who)
                    st.rerun()
        st.divider()

    with st.expander("➕ Добавить врача", expanded=False):
        with st.form("new_doctor", clear_on_submit=True):
            full_name = st.text_input("ФИО врача *", max_chars=80)
            c1, c2 = st.columns(2)
            with c1:
                username = st.text_input("Логин * (латиница, цифры, . _ -)", max_chars=32)
            with c2:
                password = st.text_input(f"Временный пароль * (не короче {MIN_PASSWORD_LEN})",
                                         type="password")
            make_admin = st.checkbox("Сделать администратором (сможет добавлять врачей)")
            if st.form_submit_button("Создать учетную запись"):
                login = normalize_username(username)
                if not full_name.strip():
                    st.warning("Введите ФИО врача")
                elif not USERNAME_RE.fullmatch(login):
                    st.warning("Логин: от 3 до 32 символов, латинские буквы, цифры, точка, _ или -")
                elif len(password) < MIN_PASSWORD_LEN:
                    st.warning(f"Пароль короче {MIN_PASSWORD_LEN} символов")
                elif username_taken(login):
                    st.warning("Такой логин уже есть")
                else:
                    create_doctor(login, full_name.strip(), password, make_admin)
                    audit("doctor_create", details=f"{full_name.strip()} ({login})"
                          + (", администратор" if make_admin else ""))
                    st.success(f"Готово. Передайте врачу логин «{login}» и пароль, "
                               "он сможет сменить пароль в боковой панели.")

    st.subheader("Список врачей")
    for d in list_doctors():
        status = "✅ активен" if d["active"] else "⛔ отключен"
        role = " · администратор" if d["is_admin"] else ""
        is_me = d["id"] == DID
        spec = f" · {d['specialty']}" if d["specialty"] else ""
        with st.expander(f"{d['full_name']} ({d['username']}){spec} · {status}{role} · "
                         f"пациентов: {d['patients']}" + (" · это вы" if is_me else "")):
            if d["phone"]:
                st.caption(f"☎️ {d['phone']}")
            if is_me:
                st.write("Свой пароль меняйте в боковой панели.")
                continue
            c1, c2 = st.columns(2)
            with c1:
                if d["active"]:
                    if st.button("Отключить доступ", key=f"off_{d['id']}"):
                        set_doctor_active(d["id"], False)
                        audit("doctor_off", details=f"{d['full_name']} ({d['username']})")
                        st.rerun()
                    st.caption("Врач не сможет войти. Его пациенты сохранятся.")
                elif st.button("Включить доступ", key=f"on_{d['id']}"):
                    set_doctor_active(d["id"], True)
                    audit("doctor_on", details=f"{d['full_name']} ({d['username']})")
                    st.rerun()
            with c2:
                with st.form(f"reset_{d['id']}", clear_on_submit=True):
                    new_pwd = st.text_input("Новый пароль для врача", type="password")
                    if st.form_submit_button("Задать пароль"):
                        if len(new_pwd) < MIN_PASSWORD_LEN:
                            st.warning(f"Пароль короче {MIN_PASSWORD_LEN} символов")
                        else:
                            set_doctor_password(d["id"], new_pwd)
                            audit("doctor_password", details=f"{d['full_name']} ({d['username']})")
                            st.success("Пароль изменен")


# --- 12b. КЛИНИКА (только для администратора) ---
SAMPLE_VISIT = {
    "id": 1024, "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
    "complaint": "Ноющая боль в зубе 36 при приеме холодного, 3 дня.",
    "doctor_note": "**Диагноз:** K02.1 Кариес дентина 36.\n\n"
                   "**Назначено:**\n- Лечение кариеса 36, пломба\n- Профгигиена через 6 месяцев",
    "analysis": "## ДИАГНОЗ\nK02.1 Кариес дентина зуба 36 (предположительно).\n\n"
                "## КОМПЛЕКСНЫЙ ПЛАН ЛЕЧЕНИЯ\n* **I Фаза:** устранение боли.\n"
                "* **II Фаза:** санация, лечение кариеса.\n\n"
                "## ПРОГНОЗ И РИСКИ\nБлагоприятный при своевременном лечении.",
}
SAMPLE_PATIENT = {"name": "Пример Пациент", "birth_year": 1990, "phone": "+998 90 123 45 67",
                  "dental_formula": json.dumps({"36": "С", "16": "П", "47": "К", "28": "О"})}


def page_clinic() -> None:
    st.title("🏥 Клиника и PDF-протокол")
    st.caption("Эти данные печатаются в шапке каждого PDF-протокола у всех врачей. "
               "Можно заполнить не все поля: пустые просто не попадут в PDF.")
    clinic = get_clinic()

    with st.form("clinic_form"):
        name = st.text_input("Название клиники", clinic["name"], max_chars=100,
                             placeholder="например, Стоматология «Улыбка»")
        c1, c2 = st.columns(2)
        with c1:
            address = st.text_input("Адрес", clinic["address"], max_chars=200,
                                    placeholder="г. Ташкент, ул. Амира Темура, 1")
        with c2:
            phone = st.text_input("Телефон клиники", clinic["phone"], max_chars=60,
                                  placeholder="+998 71 123 45 67")
        extra = st.text_area("Дополнительно (каждая строка отдельно): сайт, e-mail, "
                             "Telegram, номер лицензии", clinic["extra"], height=90,
                             max_chars=400)
        logo_file = st.file_uploader("Логотип (PNG или JPG)", type=["png", "jpg", "jpeg"])
        if st.form_submit_button("💾 Сохранить", type="primary"):
            values = {"name": name.strip(), "address": address.strip(),
                      "phone": phone.strip(), "extra": extra.strip()}
            ok = True
            if logo_file:
                if logo_file.size > 5 * 1024 * 1024:
                    st.warning("Логотип больше 5 МБ.")
                    ok = False
                else:
                    try:
                        values["logo"] = logo_to_b64(logo_file)
                    except Exception:  # noqa: BLE001
                        st.warning("Не удалось открыть логотип. Загрузите PNG или JPG.")
                        ok = False
            if ok:
                save_clinic(values)
                audit("clinic")
                st.success("Сохранено. Новые PDF будут с этими данными.")
                clinic = get_clinic()

    if clinic["logo"]:
        c1, c2 = st.columns([0.3, 0.7])
        with c1:
            st.image(base64.b64decode(clinic["logo"]), caption="Текущий логотип", width=160)
        with c2:
            if st.button("Убрать логотип"):
                save_clinic({"logo": ""})
                audit("clinic", details="удалил логотип")
                st.rerun()

    st.divider()
    st.subheader("Как выглядит протокол")
    st.write("Скачайте пример с выдуманным пациентом, чтобы проверить шапку и логотип.")
    st.download_button(
        "📄 Скачать пример PDF",
        data=cached_pdf(SAMPLE_VISIT, SAMPLE_PATIENT, me["full_name"], clinic),
        file_name="Protocol_example.pdf",
        mime="application/pdf",
    )

    st.divider()
    render_patient_login_settings()
    st.divider()
    render_telegram_settings()
    st.divider()
    render_payment_settings()


def render_patient_login_settings() -> None:
    st.subheader("🙂 Вход пациентов")
    st.write("Основной способ: телефон и одноразовый код из Telegram (или код, который "
             "врач выдает в карточке пациента). Пациенты сами регистрируются на вкладке "
             "«Я пациент» → «Регистрация».")
    enabled = name_login_enabled()
    new = st.toggle("Разрешить вход без кода: по телефону, имени и году рождения",
                    value=enabled, key="name_login_toggle")
    st.caption("Удобно для пациентов без Telegram, но менее надежно: имя и год рождения "
               "знают многие. Если у всех ваших пациентов есть Telegram, лучше выключить.")
    if new != enabled:
        set_name_login(new)
        audit("patient_login_settings",
              details="вход по имени: " + ("включен" if new else "выключен"))
        st.rerun()


def render_payment_settings() -> None:
    st.subheader("💳 Онлайн-оплата (Payme, Click)")
    methods = pay_methods()
    if not USE_PG:
        st.info("Онлайн-оплата работает только с облачной базой Supabase (DATABASE_URL).")
        return
    if currency().strip().lower() not in UZS_NAMES:
        st.warning(f"Валюта смет «{currency()}», а Payme и Click принимают только сумы. "
                   "Поставьте валюту «сум» в разделе «💰 Прайс-лист».")
        return
    if methods:
        st.success("Пациенты могут оплачивать согласованные планы в кабинете через: "
                   + ", ".join(pay.PROVIDERS[m] for m in methods) + "."
                   + (" Payme в тестовом режиме (PAYME_TEST)." if PAYME_TEST else ""))
    else:
        st.info("Онлайн-оплата выключена. Чтобы включить, добавьте в Secrets номера кассы "
                "Payme (PAYME_MERCHANT_ID) и/или Click (CLICK_SERVICE_ID и CLICK_MERCHANT_ID) "
                "и настройте функцию Supabase. Пошагово: README, раздел «Онлайн-оплата».")
    urls = pay.webhook_urls(pay.webhook_base(DATABASE_URL, get_setting("PAYMENTS_WEBHOOK_URL")))
    if urls:
        st.write("Адреса для кабинетов платежных систем (их спросят при подключении):")
        st.code(f"Payme (Endpoint URL):         {urls['payme']}\n"
                f"Click (Prepare URL):          {urls['click_prepare']}\n"
                f"Click (Complete URL):         {urls['click_complete']}", language=None)
    if not pay_return_url():
        st.caption("Совет: укажите адрес приложения в блоке «📲 Напоминания в Telegram» "
                   "или строкой APP_URL в Secrets, чтобы после оплаты пациент мог "
                   "вернуться в приложение по кнопке.")


def render_telegram_settings() -> None:
    st.subheader("📲 Напоминания в Telegram")
    if not TG_TOKEN:
        st.info("Telegram не подключен. Добавьте токен бота в Settings → Secrets строкой "
                "TELEGRAM_BOT_TOKEN = \"...\" и тот же токен в GitHub (Settings → Secrets "
                "and variables → Actions). Подробно в README, раздел «Напоминания в Telegram».")
        return
    bot = tg_bot()
    if not bot:
        st.error("Telegram не принял TELEGRAM_BOT_TOKEN (или нет связи). Проверьте токен "
                 "в Secrets: его можно заново получить у @BotFather командой /token.")
        return
    st.success(f"Бот @{bot} работает. Подключено пациентов: {tg_linked_count()}.")
    st.caption("Подтверждения и отмены уходят сразу. Напоминания за день и за 2 часа и "
               "приглашения на осмотр отправляет GitHub Actions каждые 10 минут: для этого "
               "в GitHub должны быть секреты DATABASE_URL и TELEGRAM_BOT_TOKEN.")
    with closing(db_connect()) as conn:
        settings = tg.get_settings(conn, USE_PG)
    months_now = tg.prophy_months(settings)
    with st.form("tg_form"):
        app_url = st.text_input(
            "Адрес приложения (ссылка в сообщениях, чтобы пациент мог записаться или "
            "отменить запись)", settings.get(tg.KEY_APP_URL, ""), max_chars=200,
            placeholder="https://stomaai-pro.streamlit.app")
        months = st.selectbox(
            "Приглашать на профосмотр", tg.PROPHY_CHOICES,
            index=tg.PROPHY_CHOICES.index(months_now),
            format_func=lambda m: "не приглашать" if m == 0 else f"раз в {m} мес. после визита")
        if st.form_submit_button("💾 Сохранить"):
            url = app_url.strip()
            if url and not url.startswith(("https://", "http://")):
                st.warning("Адрес должен начинаться с https://")
            else:
                with closing(db_connect()) as conn:
                    tg.set_setting(conn, USE_PG, tg.KEY_APP_URL, url)
                    tg.set_setting(conn, USE_PG, tg.KEY_PROPHY, str(months))
                audit("tg_settings", details=f"осмотр: {months} мес.")
                st.success("Сохранено")


# --- 12c. РЕЗЕРВНЫЕ КОПИИ И ЖУРНАЛ (только для администратора) ---
RESTORE_CONFIRM_WORD = "ВОССТАНОВИТЬ"
TABLE_TITLES = {
    "doctors": "врачи", "patient_cards": "карточки пациентов", "patients": "визиты",
    "visit_chat": "сообщения чата с ИИ", "clinic_settings": "настройки клиники",
    "audit_log": "записи журнала", "doctor_schedule": "расписания врачей",
    "appointments": "записи на прием", "price_list": "услуги прайс-листа",
    "treatment_plans": "планы лечения", "plan_items": "строки планов",
    "payments": "онлайн-оплаты", "payme_transactions": "транзакции Payme",
    "xray_studies": "рентген-снимки",
}


def counts_text(counts: dict) -> str:
    return ", ".join(f"{TABLE_TITLES.get(t, t)}: {n}" for t, n in counts.items())


def _log_backup_download(counts: dict) -> None:
    audit("backup", details=counts_text(counts))


def _log_audit_export(n: int) -> None:
    audit("audit_export", details=f"записей: {n}")


def page_backup() -> None:
    st.title("🛡 Резервные копии и журнал")
    tab_copy, tab_restore, tab_log = st.tabs(
        ["💾 Скачать копию", "♻️ Восстановить", "📜 Журнал действий"])
    with tab_copy:
        backup_tab()
    with tab_restore:
        restore_tab()
    with tab_log:
        audit_tab()


def backup_tab() -> None:
    st.write("Копия содержит **всю базу**: врачей, пациентов, визиты со снимками, "
             "заключения, чаты с ИИ, настройки клиники и журнал. Архив защищен паролем "
             "(шифрование AES-256). Без пароля его не откроет никто, даже вы, поэтому "
             "запишите пароль в надежном месте.")
    st.info("Совет: скачивайте копию хотя бы раз в неделю и храните на флешке или в "
            "личном облаке. Дополнительно можно включить ежедневную автокопию, "
            "инструкция в README.")
    with st.form("make_backup"):
        pwd = st.text_input(f"Пароль для архива (не короче "
                            f"{backup_core.MIN_BACKUP_PASSWORD} символов)", type="password")
        pwd2 = st.text_input("Пароль еще раз", type="password")
        make = st.form_submit_button("📦 Подготовить копию", type="primary")
    if make:
        if len(pwd) < backup_core.MIN_BACKUP_PASSWORD:
            st.warning(f"Пароль короче {backup_core.MIN_BACKUP_PASSWORD} символов")
        elif pwd != pwd2:
            st.warning("Пароли не совпадают")
        else:
            with st.spinner("Собираю копию..."):
                try:
                    with closing(db_connect()) as conn:
                        data, counts = backup_core.build_backup(
                            conn, USE_PG, pwd, f"{me['full_name']} ({me['username']})")
                    ss["_backup_file"] = (data, counts,
                                          datetime.now().strftime("%Y-%m-%d_%H-%M"))
                except Exception as e:  # noqa: BLE001
                    st.error(f"Не удалось собрать копию: {type(e).__name__}")
    if ss.get("_backup_file"):
        data, counts, stamp = ss["_backup_file"]
        st.success(f"Копия готова ({len(data) / 1024 / 1024:.1f} МБ). "
                   f"Внутри: {counts_text(counts)}.")
        st.download_button(
            "⬇️ Скачать копию", data=data, file_name=f"StomaAI_backup_{stamp}.zip",
            mime="application/zip", type="primary",
            on_click=_log_backup_download, args=(counts,),
        )


def restore_tab() -> None:
    st.warning("Восстановление **заменит все текущие данные** данными из копии: "
               "врачей, пациентов, визиты, чаты и настройки клиники. Всё, что добавили "
               "после создания копии, пропадет. Журнал действий остается как есть. "
               "Перед восстановлением скачайте свежую копию на первой вкладке.")
    up = st.file_uploader("Файл копии (StomaAI_backup_....zip)", type=["zip"],
                          key="restore_file")
    r_pwd = st.text_input("Пароль от этой копии", type="password", key="restore_pwd")
    if up and r_pwd:
        try:
            manifest, data = backup_core.read_backup(up.getvalue(), r_pwd)
        except backup_core.BackupError as e:
            st.error(str(e))
            return
        except Exception as e:  # noqa: BLE001
            st.error(f"Не удалось прочитать архив: {type(e).__name__}")
            return
        st.write(f"**Копия от** {manifest.get('created_utc', '?')} (UTC), "
                 f"сделал: {manifest.get('created_by') or 'автокопия'}.")
        st.write("**Внутри:** " + counts_text(
            {t: len(v["rows"]) for t, v in data.items() if t != "audit_log"}) + ".")
        word = st.text_input(f"Чтобы подтвердить, напишите слово {RESTORE_CONFIRM_WORD}",
                             key="restore_word")
        if st.button("♻️ Восстановить базу из копии", type="primary",
                     disabled=word.strip().upper() != RESTORE_CONFIRM_WORD):
            with st.spinner("Восстанавливаю..."):
                try:
                    with closing(db_connect()) as conn:
                        restored = backup_core.restore_tables(conn, USE_PG, data)
                except Exception as e:  # noqa: BLE001
                    st.error("Восстановление не удалось, текущие данные не изменены. "
                             f"Подробности: {type(e).__name__}")
                    return
            audit("restore", details=f"копия от {manifest.get('created_utc', '?')}; "
                  + counts_text(restored))
            get_clinic.clear()
            # Учетные записи могли измениться: просим войти заново
            ss.clear()
            ss["_restored_msg"] = True
            st.rerun()


def audit_tab() -> None:
    st.caption("Кто и когда входил, открывал, менял, удалял и скачивал данные. "
               f"Показаны последние {AUDIT_SHOW_LIMIT} записей. Время сервера.")
    rows = list_audit()
    if not rows:
        st.info("Журнал пока пуст.")
        return
    c1, c2, c3 = st.columns(3)
    with c1:
        doctors = sorted({r["doctor_name"] or "—" for r in rows})
        f_doc = st.multiselect("Врач", doctors, key="audit_doc")
    with c2:
        f_act = st.multiselect("Действие", list(AUDIT_ACTIONS),
                               format_func=lambda a: AUDIT_ACTIONS[a], key="audit_act")
    with c3:
        f_text = st.text_input("Поиск: пациент или подробности", key="audit_text")
    q = f_text.strip().casefold()
    shown = [
        r for r in rows
        if (not f_doc or (r["doctor_name"] or "—") in f_doc)
        and (not f_act or r["action"] in f_act)
        and (not q or q in (r["patient_name"] or "").casefold()
             or q in (r["details"] or "").casefold())
    ]
    table = [{
        "Время": r["created"],
        "Кто": r["doctor_name"] or ("пациент" if r["action"] in ("patient_login", "pdf")
                                    else "—"),
        "Действие": AUDIT_ACTIONS.get(r["action"], r["action"]),
        "Пациент": r["patient_name"] or "",
        "Подробности": r["details"] or "",
    } for r in shown]
    st.write(f"Записей: {len(table)} (всего в журнале: {count_audit()})")
    st.dataframe(table, use_container_width=True, hide_index=True)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(table[0]) if table else ["Время"])
    writer.writeheader()
    writer.writerows(table)
    st.download_button(
        "📥 Скачать журнал (CSV для Excel)",
        data=("﻿" + buf.getvalue()).encode("utf-8"),
        file_name=f"StomaAI_journal_{datetime.now():%Y-%m-%d}.csv",
        mime="text/csv", on_click=_log_audit_export, args=(len(table),),
    )


# --- СТАТИСТИКА (только администратор) ---
STATS_VIEW_KEY = "_stats_logged"     # чтобы не писать в журнал при каждом клике


def _rows(sql: str, params: tuple, keys: tuple) -> list[dict]:
    return [dict(zip(keys, r)) for r in (_run(sql, params, fetch="all") or [])]


@st.cache_data(ttl=120, show_spinner=False)
def load_stats_data(d_from: str, d_to: str) -> dict:
    """Все строки для статистики за период [d_from, d_to). Деньги: все согласованные
    планы (нужны для «осталось оплатить»), отбор по датам делает stats_core."""
    p = (d_from, d_to)
    counted = ", ".join(f"'{s}'" for s in stats.COUNTED_PLAN_STATUSES)
    return {
        "cards": _rows("SELECT id, doctor_id, created FROM patient_cards "
                       "WHERE created >= ? AND created < ?", p,
                       ("id", "doctor_id", "created")),
        "visits": _rows("SELECT v.id, v.patient_id, c.doctor_id, v.date, v.analysis, "
                        "v.doctor_note FROM patients v "
                        "LEFT JOIN patient_cards c ON c.id = v.patient_id "
                        "WHERE v.date >= ? AND v.date < ?", p,
                        ("id", "patient_id", "doctor_id", "date", "analysis", "doctor_note")),
        "chats": _rows("SELECT ch.created, c.doctor_id FROM visit_chat ch "
                       "JOIN patients v ON v.id = ch.visit_id "
                       "LEFT JOIN patient_cards c ON c.id = v.patient_id "
                       "WHERE ch.role = 'user' AND ch.created >= ? AND ch.created < ?", p,
                       ("created", "doctor_id")),
        "appts": _rows("SELECT id, doctor_id, start_at, status FROM appointments "
                       "WHERE start_at >= ? AND start_at < ?", p,
                       ("id", "doctor_id", "start_at", "status")),
        "plans": _rows(f"SELECT id, doctor_id, status, discount, created FROM treatment_plans "
                       f"WHERE status IN ({counted})", (),
                       ("id", "doctor_id", "status", "discount", "created")),
        "items": _rows(f"SELECT i.plan_id, i.name, i.qty, i.price, i.discount, i.done, "
                       f"i.done_at, i.paid, i.paid_at, i.created FROM plan_items i "
                       f"JOIN treatment_plans t ON t.id = i.plan_id "
                       f"WHERE t.status IN ({counted})", (),
                       ("plan_id", "name", "qty", "price", "discount", "done", "done_at",
                        "paid", "paid_at", "created")),
    }


def _stats_period() -> tuple[date, date, str]:
    today = bk.now_local().date()
    c1, c2 = st.columns([1, 2])
    with c1:
        preset = st.selectbox("Период", stats.PRESETS, index=2, key="stats_preset")
    start, end = stats.preset_range(preset, today)
    with c2:
        if preset == "Свой период":
            picked = st.date_input("С какого по какое число", value=(start, end),
                                   max_value=today, format="DD.MM.YYYY", key="stats_range")
            if isinstance(picked, (list, tuple)) and len(picked) == 2:
                start, end = picked
            elif isinstance(picked, (list, tuple)) and len(picked) == 1:
                start = end = picked[0]
            else:
                st.caption("Выберите в календаре две даты: начало и конец.")
        else:
            st.write("")
            st.caption(f"📆 {start:%d.%m.%Y} — {end:%d.%m.%Y}")
    title = f"{start:%d.%m.%Y}–{end:%d.%m.%Y}"
    return start, end, title


def _chart(data: dict[str, dict[str, int]], kind: str, as_line: bool = False,
           colors: list[str] | None = None) -> None:
    df = pd.DataFrame(data)
    if df.empty or not df.to_numpy().any():
        st.caption("Нет данных за период.")
        return
    df.index.name = {"day": "День", "week": "Неделя с", "month": "Месяц"}[kind]
    opts = {"color": colors} if colors else {}
    if as_line:
        st.line_chart(df, **opts)
    else:
        st.bar_chart(df, stack=False, **opts)


def _log_stats_export(title: str) -> None:
    audit("stats_export", details=f"период {title}")


def page_stats() -> None:
    st.title("📊 Статистика клиники")
    st.caption("Цифры по всем врачам клиники. Видит только администратор. "
               "Обновляются раз в 2 минуты.")
    start, end, title = _stats_period()
    if start > end:
        st.warning("Начало периода позже конца.")
        return

    doctors = {d["id"]: d for d in list_doctors()}
    doc_ids = st.multiselect(
        "Врачи", list(doctors), key="stats_doctors", placeholder="Все врачи",
        format_func=lambda i: doctors[i]["full_name"] + ("" if doctors[i]["active"]
                                                         else " (отключен)"))

    view_key = (title, tuple(sorted(doc_ids)))
    if ss.get(STATS_VIEW_KEY) != view_key:
        ss[STATS_VIEW_KEY] = view_key
        audit("stats_view", details=f"период {title}"
              + (f"; врачи: {len(doc_ids)}" if doc_ids else ""))

    d_from, d_to = stats.period_bounds(start, end)
    try:
        with st.spinner("Считаю..."):
            data = load_stats_data(d_from, d_to)
    except Exception as e:  # noqa: BLE001
        st.error(f"Не удалось загрузить данные: {type(e).__name__}")
        return

    if doc_ids:
        keep = set(doc_ids)
        data = {k: [r for r in rows if r.get("doctor_id") in keep] for k, rows in data.items()}
        plan_ids = {p["id"] for p in data["plans"]}
        all_items = load_stats_data(d_from, d_to)["items"]
        data["items"] = [i for i in all_items if i["plan_id"] in plan_ids]

    cards, visits, chats = data["cards"], data["visits"], data["chats"]
    appts, plans, items = data["appts"], data["plans"], data["items"]
    ap = stats.appt_summary(appts)
    mon = stats.money_summary(plans, items, start, end)

    # --- Главные цифры ---
    st.subheader("Главное за период")
    k = st.columns(4)
    k[0].metric("🆕 Новых пациентов", len(cards))
    k[1].metric("🦷 Визитов (анализов ИИ)", len(visits))
    k[2].metric("💬 Вопросов ИИ в чатах", len(chats))
    k[3].metric("📅 Записей на прием", ap["total"])
    k = st.columns(4)
    k[0].metric("✅ Пришли", ap["done"])
    k[1].metric("❌ Не пришли", ap["no_show"])
    k[2].metric("📉 Доля неявок", stats.pct(ap["no_show_rate"]),
                help="«Не пришел» среди отмеченных приемов (пришел + не пришел). "
                     "Отмененные заранее записи не считаются.")
    k[3].metric("🚫 Отменено", ap["cancelled"])
    st.subheader(f"Деньги ({currency()})")
    k = st.columns(4)
    k[0].metric("🧾 Запланировано", money(mon["planned"]),
                help=f"Сумма согласованных планов лечения, созданных в периоде "
                     f"(планов: {mon['plans']}). Черновики и отмененные не считаются.")
    k[1].metric("🛠 Выполнено", money(mon["done"]),
                help="Услуги, отмеченные «выполнено» в этот период.")
    k[2].metric("💵 Оплачено", money(mon["paid"]),
                help="Услуги, отмеченные «оплачено» в этот период.")
    k[3].metric("⏳ Осталось оплатить", money(mon["outstanding"]),
                help="Долг по всем согласованным планам на сегодня, независимо от периода.")

    # --- Графики ---
    kind = stats.bucket_kind(start, end)
    st.subheader(f"Динамика {stats.BUCKET_TITLES[kind]}")
    g1, g2 = st.columns(2)
    with g1:
        st.caption("Пациенты и визиты")
        _chart({
            "Новые пациенты": stats.series(cards, "created", start, end, kind),
            "Визиты": stats.series(visits, "date", start, end, kind),
        }, kind, colors=["#7fb3e6", "#1f5fa8"])
    with g2:
        st.caption("Записи на прием")
        _chart({
            "Пришли": stats.series([a for a in appts if a["status"] == bk.DONE],
                                   "start_at", start, end, kind),
            "Не пришли": stats.series([a for a in appts if a["status"] == bk.NO_SHOW],
                                      "start_at", start, end, kind),
            "Отменено": stats.series([a for a in appts if a["status"] == bk.CANCELLED],
                                     "start_at", start, end, kind),
        }, kind, colors=["#2e9e5b", "#d64545", "#9aa0a6"])
    disc = {p["id"]: p["discount"] for p in plans}
    st.caption(f"Оплачено и выполнено, {currency()}")
    _chart({
        "Оплачено": stats.series([i for i in items if i["paid"]], "paid_at", start, end, kind,
                                 value=lambda i: stats.item_net(i, disc.get(i["plan_id"], 0))),
        "Выполнено": stats.series([i for i in items if i["done"]], "done_at", start, end, kind,
                                  value=lambda i: stats.item_net(i, disc.get(i["plan_id"], 0))),
    }, kind, as_line=True, colors=["#2e9e5b", "#1f5fa8"])

    # --- По врачам ---
    st.subheader("По врачам")
    per_doc: dict = {}

    def row_for(did):
        if did not in per_doc:
            d = doctors.get(did)
            per_doc[did] = {"Врач": d["full_name"] if d else "Без врача",
                            "Новых пациентов": 0, "Визитов": 0, "Вопросов ИИ": 0,
                            "Записей": 0, "Пришли": 0, "Не пришли": 0, "Доля неявок": "—",
                            "Запланировано": 0, "Оплачено": 0, "Осталось оплатить": 0}
        return per_doc[did]

    for c in cards:
        row_for(c["doctor_id"])["Новых пациентов"] += 1
    for v in visits:
        row_for(v["doctor_id"])["Визитов"] += 1
    for c in chats:
        row_for(c["doctor_id"])["Вопросов ИИ"] += 1
    appts_by_doc: dict = {}
    for a in appts:
        appts_by_doc.setdefault(a["doctor_id"], []).append(a)
    for did, rows in appts_by_doc.items():
        s = stats.appt_summary(rows)
        r = row_for(did)
        r.update({"Записей": s["total"], "Пришли": s["done"], "Не пришли": s["no_show"],
                  "Доля неявок": stats.pct(s["no_show_rate"])})
    for did, m in mon["per_doctor"].items():
        if any(m.values()):
            r = row_for(did)
            r.update({"Запланировано": m["planned"], "Оплачено": m["paid"],
                      "Осталось оплатить": m["outstanding"]})
    doc_table = sorted(per_doc.values(), key=lambda r: (-r["Визитов"], r["Врач"]))
    if doc_table:
        st.dataframe(doc_table, use_container_width=True, hide_index=True,
                     column_config={c: st.column_config.NumberColumn(format="localized")
                                    for c in ("Запланировано", "Оплачено", "Осталось оплатить")})
    else:
        st.caption("Нет данных за период.")

    # --- Топы ---
    t1, t2 = st.columns(2)
    with t1:
        st.subheader("Частые диагнозы (МКБ-10)")
        diag, without = stats.top_diagnoses(visits)
        if diag:
            st.dataframe(diag, use_container_width=True, hide_index=True)
        else:
            st.caption("Коды МКБ-10 в заключениях за период не найдены.")
        if without:
            st.caption(f"Визитов без кода МКБ-10 в заключении: {without}. Код берется из "
                       "заключения врача, а если его там нет, из заключения ИИ.")
    with t2:
        st.subheader("Частые услуги")
        serv = stats.top_services(plans, items, start, end)
        if serv:
            st.dataframe(serv, use_container_width=True, hide_index=True,
                         column_config={"Сумма выполненного": st.column_config.NumberColumn(
                             format="localized")})
        else:
            st.caption("За период в согласованных планах нет услуг.")

    # --- Excel ---
    summary = [
        {"Показатель": "Период", "Значение": title},
        {"Показатель": "Врачи", "Значение": ", ".join(doctors[i]["full_name"] for i in doc_ids)
         if doc_ids else "все"},
        {"Показатель": "Новых пациентов", "Значение": len(cards)},
        {"Показатель": "Визитов (анализов ИИ)", "Значение": len(visits)},
        {"Показатель": "Вопросов ИИ в чатах", "Значение": len(chats)},
        {"Показатель": "Записей на прием", "Значение": ap["total"]},
        {"Показатель": "Пришли", "Значение": ap["done"]},
        {"Показатель": "Не пришли", "Значение": ap["no_show"]},
        {"Показатель": "Отменено", "Значение": ap["cancelled"]},
        {"Показатель": "Доля неявок", "Значение": stats.pct(ap["no_show_rate"])},
        {"Показатель": f"Запланировано, {currency()}", "Значение": mon["planned"]},
        {"Показатель": f"Выполнено, {currency()}", "Значение": mon["done"]},
        {"Показатель": f"Оплачено, {currency()}", "Значение": mon["paid"]},
        {"Показатель": f"Осталось оплатить (на сегодня), {currency()}",
         "Значение": mon["outstanding"]},
    ]
    xlsx = stats.build_excel([("Итоги", summary), ("По врачам", doc_table),
                              ("Диагнозы МКБ-10", diag), ("Услуги", serv)])
    st.download_button(
        "📥 Скачать отчет в Excel", data=xlsx, type="primary",
        file_name=f"StomaAI_statistika_{start:%Y-%m-%d}_{end:%Y-%m-%d}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        on_click=_log_stats_export, args=(title,),
    )


# Переходы, заказанные на прошлом шаге (менять ключ виджета можно только до его отрисовки)
if "_select_patient" in ss:
    ss["an_patient"] = ss.pop("_select_patient")
if "_select_xray_patient" in ss:
    ss["xr_patient"] = ss.pop("_select_xray_patient")
if "_open_patient" in ss:
    ss["card_patient"] = ss.pop("_open_patient")
    ss["patient_search"] = ""

if page == PAGE_APPTS:
    page_appointments()
elif page == PAGE_XRAY:
    page_xray()
elif page == PAGE_PATIENTS:
    page_patients()
elif page == PAGE_STATS and me["is_admin"]:
    page_stats()
elif page == PAGE_DOCTORS and me["is_admin"]:
    page_doctors()
elif page == PAGE_PRICES and me["is_admin"]:
    page_prices()
elif page == PAGE_CLINIC and me["is_admin"]:
    page_clinic()
elif page == PAGE_BACKUP and me["is_admin"]:
    page_backup()
else:
    page_new_analysis()

# --- 13. ФУТЕР ---
render_footer()
