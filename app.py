"""StomaAI PRO: облачный ИИ-ассистент стоматолога (Streamlit + Google Gemini).

Запуск локально:
    pip install -r requirements.txt
    streamlit run app.py

Ключ API и данные первого администратора хранятся в .streamlit/secrets.toml
(см. secrets.toml.example) или в переменных окружения.
"""

import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

import streamlit as st
from fpdf import FPDF
from google import genai
from google.genai import types
from PIL import Image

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


# Кабинет пациента: логин (цифры телефона), хэш пароля, доступ открыт/закрыт
# (portal_login и portal_hash остались от входа по паролю и сейчас не используются)
PORTAL_COLUMNS = (("portal_login", "TEXT"), ("portal_hash", "TEXT"),
                  ("portal_active", "INTEGER DEFAULT 0"))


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
    if USE_PG:
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS complaint TEXT", commit=True)
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS patient_id BIGINT", commit=True)
        _run("ALTER TABLE patient_cards ADD COLUMN IF NOT EXISTS doctor_id BIGINT", commit=True)
        for col, typ in PORTAL_COLUMNS:
            _run(f"ALTER TABLE patient_cards ADD COLUMN IF NOT EXISTS {col} {typ}", commit=True)
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS doctor_note TEXT", commit=True)
        # Закрываем таблицы от публичного REST API Supabase: без политик RLS
        # анонимный ключ ничего не прочитает. Само приложение входит как
        # владелец БД и видит все записи.
        _run("ALTER TABLE patients ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE patient_cards ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE doctors ENABLE ROW LEVEL SECURITY", commit=True)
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
    _run("CREATE INDEX IF NOT EXISTS idx_visits_patient ON patients (patient_id)", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_cards_doctor ON patient_cards (doctor_id)", commit=True)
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
    return datetime.now().strftime("%Y-%m-%d %H:%M")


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
    _run("DELETE FROM patients WHERE patient_id = ?", (pid,), commit=True)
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
def save_visit(pid: int, name: str, complaint: str, analysis: str) -> int:
    row = _run(
        "INSERT INTO patients (name, date, complaint, analysis, patient_id) "
        "VALUES (?, ?, ?, ?, ?) RETURNING id",
        (name, _now(), complaint, analysis, pid),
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


def save_doctor_note(rec_id: int, did: int, note: str) -> None:
    """Собственное заключение врача к визиту (отдельно от заключения ИИ)."""
    _run(
        "UPDATE patients SET doctor_note = ? WHERE id = ? AND patient_id IN "
        "(SELECT id FROM patient_cards WHERE doctor_id = ?)",
        (note, rec_id, did),
        commit=True,
    )


def delete_record(rec_id: int, did: int) -> None:
    _run(
        "DELETE FROM patients WHERE id = ? AND patient_id IN "
        "(SELECT id FROM patient_cards WHERE doctor_id = ?)",
        (rec_id, did),
        commit=True,
    )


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


def create_doctor(username: str, full_name: str, password: str, is_admin: bool = False) -> int:
    row = _run(
        "INSERT INTO doctors (username, full_name, password_hash, is_admin, active, created) "
        "VALUES (?, ?, ?, ?, 1, ?) RETURNING id",
        (normalize_username(username), full_name, hash_password(password),
         1 if is_admin else 0, _now()),
        fetch="one",
        commit=True,
    )
    return int(row[0])


def get_doctor(did: int) -> dict | None:
    row = _run(f"SELECT {', '.join(DOCTOR_FIELDS)} FROM doctors WHERE id = ?", (did,), fetch="one")
    return dict(zip(DOCTOR_FIELDS, row)) if row else None


def authenticate(username: str, password: str) -> dict | None:
    """Врач, если логин и пароль верны и учетная запись активна."""
    row = _run(
        f"SELECT {', '.join(DOCTOR_FIELDS)}, password_hash FROM doctors WHERE username = ?",
        (normalize_username(username),),
        fetch="one",
    )
    if not row:
        # Считаем хэш и для несуществующего логина, чтобы по времени ответа
        # нельзя было угадать, какие логины есть в системе.
        hash_password(password)
        return None
    if not verify_password(password, row[-1]):
        return None
    doctor = dict(zip(DOCTOR_FIELDS, row[:-1]))
    return doctor if doctor["active"] else None


def list_doctors() -> list[dict]:
    rows = _run(
        """SELECT d.id, d.username, d.full_name, d.is_admin, d.active, d.created, COUNT(c.id)
           FROM doctors d LEFT JOIN patient_cards c ON c.doctor_id = d.id
           GROUP BY d.id, d.username, d.full_name, d.is_admin, d.active, d.created
           ORDER BY d.id""",
        fetch="all",
    )
    keys = DOCTOR_FIELDS + ("created", "patients")
    return [dict(zip(keys, r)) for r in rows]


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
    if len(phone_login(p["phone"])) < 7:
        return "Сначала укажите в карточке полный номер телефона"
    if len(name_words(p["name"])) < 2:
        return "Укажите в карточке имя и фамилию полностью (не инициалы): по ним пациент входит"
    if PATIENT_LOGIN_NEEDS_YEAR and not p["birth_year"]:
        return "Укажите в карточке год рождения: он нужен для входа пациента"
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
        "SELECT c.id, c.name, c.birth_year, c.phone, c.anamnesis, c.dental_formula, d.full_name, c.portal_login "
        "FROM patient_cards c LEFT JOIN doctors d ON d.id = c.doctor_id "
        "WHERE c.id = ? AND c.portal_active = 1",
        (pid,),
        fetch="one",
    )
    keys = ("id", "name", "birth_year", "phone", "anamnesis", "dental_formula", "doctor", "login")
    return dict(zip(keys, row)) if row else None


def list_portal_visits(pid: int) -> list[tuple]:
    return _run("SELECT id, date, complaint, analysis, doctor_note FROM patients "
                "WHERE patient_id = ? ORDER BY id DESC", (pid,), fetch="all")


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


def _find_fonts() -> tuple[Path | None, Path | None]:
    for regular, bold in FONT_CANDIDATES:
        if regular.exists():
            return regular, (bold if bold.exists() else None)
    return None, None


def _clean_inline(text: str) -> str:
    text = _EMOJI_RE.sub("", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\w)[*_](.+?)[*_](?!\w)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return text.strip()


def build_pdf(name: str, date: str, complaint: str | None, analysis: str,
              doctor_note: str | None = None) -> bytes:
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    regular, bold = _find_fonts()
    if regular:
        pdf.add_font("DejaVu", "", str(regular))
        if bold:
            pdf.add_font("DejaVu", "B", str(bold))
        family, bold_style = "DejaVu", ("B" if bold else "")
        prep = _clean_inline
    else:
        # Без юникод-шрифта кириллица не отобразится: предупреждаем в интерфейсе
        family, bold_style = "Helvetica", "B"
        def prep(t: str) -> str:
            return _clean_inline(t).encode("latin-1", "replace").decode("latin-1")

    def write(text: str, size: int = 11, style: str = "", h: float = 6) -> None:
        pdf.set_font(family, style, size)
        # new_x/new_y обязательны: иначе курсор остается справа и следующая
        # multi_cell(0, ...) падает с "Not enough horizontal space"
        pdf.multi_cell(0, h, prep(text), new_x="LMARGIN", new_y="NEXT")

    write("StomaAI PRO: протокол консультации", 15, bold_style, 9)
    write(f"Пациент: {name}    Дата: {date}", 10)
    pdf.ln(2)
    if complaint:
        write("Клиническая картина и жалобы", 12, bold_style, 7)
        write(complaint, 10)
        pdf.ln(3)
    if (doctor_note or "").strip():
        write("Заключение врача", 13, bold_style, 8)
        write(doctor_note.strip(), 10)
        pdf.ln(4)
        y = pdf.get_y()
        pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
        pdf.ln(3)

    write("Заключение ИИ (ознакомительное, не является диагнозом)", 13, bold_style, 8)
    for raw in analysis.splitlines():
        line = raw.rstrip()
        if not line.strip():
            pdf.ln(2)
            continue
        if re.fullmatch(r"\s*([-*_])\1{2,}\s*", line):  # --- разделитель
            y = pdf.get_y() + 1
            pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
            pdf.ln(3)
            continue
        m = re.match(r"\s*(#{1,6})\s+(.*)", line)
        if m:
            size = {1: 14, 2: 13, 3: 12}.get(len(m.group(1)), 11)
            pdf.ln(1)
            write(m.group(2), size, bold_style, 7)
            continue
        m = re.match(r"(\s*)[-*+•]\s+(.*)", line)
        if m:
            indent = "    " * (len(m.group(1)) // 2)
            write(f"{indent}• {m.group(2)}", 10)
            continue
        is_bold_line = line.strip().startswith("**") and line.strip().endswith("**")
        write(line, 10, bold_style if is_bold_line else "")

    pdf.ln(4)
    write(
        "ВНИМАНИЕ: заключение ИИ носит ознакомительный характер. "
        "Не является медицинским заключением. Окончательный диагноз и лечение "
        "определяет лечащий врач после очного осмотра.",
        8,
    )
    return bytes(pdf.output())


@st.cache_data(show_spinner=False, max_entries=300)
def cached_pdf(name: str, date: str, complaint: str | None, analysis: str,
               doctor_note: str | None = None) -> bytes:
    return build_pdf(name, date, complaint, analysis, doctor_note)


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


def run_analysis(patient: dict | None, clinical_desc: str, img: Image.Image | None) -> str:
    """patient: карточка (dict) или None. ФИО и телефон в ИИ не отправляются."""
    client = get_client(API_KEY)
    # Данные пациента передаются отдельной частью, а промпт идет как системная
    # инструкция: так текст жалоб не может «переписать» правила модели.
    lines = []
    if patient and patient.get("birth_year"):
        lines.append(f"ВОЗРАСТ: {datetime.now().year - int(patient['birth_year'])} лет")
    if patient and (patient.get("anamnesis") or "").strip():
        lines.append(f"АНАМНЕЗ (аллергии, болезни, препараты): {patient['anamnesis'].strip()}")
    summary = formula_summary(parse_formula(patient.get("dental_formula"))) if patient else ""
    if summary:
        lines.append(f"ЗУБНАЯ ФОРМУЛА (FDI): {summary}")
    lines.append(f"КЛИНИКА: {clinical_desc or '(описание не указано, анализ по снимку)'}")
    user_text = "\n".join(lines)
    contents: list = [user_text]
    if img is not None:
        contents.append(img)

    resp = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=ULTRA_PROMPT,
            temperature=0.3,
        ),
    )
    text = resp.text
    if not text:
        reason = ""
        if resp.candidates:
            reason = str(resp.candidates[0].finish_reason)
        raise RuntimeError(f"Модель вернула пустой ответ {reason}".strip())
    return text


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


def pdf_button(rec: tuple, key: str, doctor_note: str | None = None, **kwargs) -> None:
    _, name, date, complaint, analysis = rec[:5]
    st.download_button(
        "📥 Скачать PDF",
        data=cached_pdf(name, date, complaint, analysis, doctor_note),
        file_name=f"Protocol_{safe_filename(name)}_{date[:10]}.pdf",
        mime="application/pdf",
        key=key,
        **kwargs,
    )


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
        with st.form("login"):
            username = st.text_input("Логин")
            password = st.text_input("Пароль", type="password")
            submitted = st.form_submit_button("Войти", type="primary")
        if submitted:
            doctor = authenticate(username, password)
            if doctor:
                ss.clear()
                ss["doctor_id"] = doctor["id"]
                st.rerun()
            failed("Неверный логин или пароль, либо учетная запись отключена.")
    with tab_pat:
        st.caption("Введите данные так, как они записаны у вашего врача. "
                   "Если войти не получается, попросите врача открыть вам кабинет.")
        with st.form("login_patient"):
            phone = st.text_input("Телефон", value="+998 ", placeholder="+998 90 123 45 67")
            full_name = st.text_input("Имя и фамилия", placeholder="например, Азиз Каримов")
            p_year = (year_input("Год рождения", None, "p_year")
                      if PATIENT_LOGIN_NEEDS_YEAR else None)
            p_submitted = st.form_submit_button("Войти", type="primary")
        if p_submitted:
            wait = patient_login_locked(phone)
            if wait:
                st.error(f"Слишком много неудачных попыток для этого номера. Попробуйте "
                         f"через {wait // 60 + 1} мин.")
            else:
                pid = authenticate_patient(phone, full_name, p_year)
                if pid:
                    ss.clear()
                    ss["patient_id"] = pid
                    st.rerun()
                failed("Данные не совпали или кабинет закрыт. Проверьте телефон, имя и "
                       "фамилию" + (" и год рождения" if PATIENT_LOGIN_NEEDS_YEAR else "")
                       + " или обратитесь к врачу.")


def patient_portal(p: dict) -> None:
    """Кабинет пациента: только просмотр своих данных и заключений."""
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

    formula = parse_formula(p["dental_formula"])
    if formula:
        st.subheader("Зубная формула (FDI)")
        st.markdown(formula_html(formula), unsafe_allow_html=True)
        used = [k for k in TOOTH_STATUSES if k in formula.values()]
        st.caption("Обозначения: " + ", ".join(f"**{k}** {TOOTH_STATUSES[k]}" for k in used))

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
            pdf_button((v_id, p["name"], v_date, v_complaint, v_analysis), f"p_dl_{v_id}",
                       doctor_note=v_note)


def logout() -> None:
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
PAGE_PATIENTS = "🗂 Пациенты"
PAGE_DOCTORS = "👥 Врачи"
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
    pages = [PAGE_NEW, PAGE_PATIENTS] + ([PAGE_DOCTORS] if me["is_admin"] else [])
    page = st.radio("Раздел", pages, key="nav")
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
                    else:
                        pid, name = patient["id"], patient["name"]
                    ss["last_record_id"] = save_visit(pid, name, clinical_desc.strip(), text)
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
            pdf_button(last, "dl_current", doctor_note=last[6], use_container_width=True)
        with c2:
            if last[5]:
                st.button("🗂 Карточка пациента", on_click=go_to_card, args=(last[5],),
                          use_container_width=True, key="open_card_after")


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
                st.rerun()


def render_portal_access(pid: int, p: dict) -> None:
    _, active = get_portal_status(pid, DID)
    title = "🔑 Кабинет пациента: " + ("доступ открыт" if active else "доступ закрыт")
    need = "телефон, имя и фамилию" + (" и год рождения" if PATIENT_LOGIN_NEEDS_YEAR else "")
    with st.expander(title):
        st.write(f"Пациент входит на вкладке «Я пациент»: вводит {need}, как они записаны "
                 "в карточке. Он видит свои данные, зубную формулу и все свои заключения "
                 "с PDF, но ничего не может изменить. Заметки врача он не видит.")
        if active:
            if st.button("Закрыть доступ", key=f"portal_off_{pid}"):
                close_patient_portal(pid, DID)
                st.rerun()
        elif st.button("Открыть доступ", key=f"portal_on_{pid}", type="primary"):
            err = open_patient_portal(pid, DID)
            if err:
                st.warning(err)
            else:
                st.rerun()


def render_card(pid: int) -> None:
    p = get_patient(pid, DID)
    if not p:
        st.info("Пациент не найден")
        return
    visits = list_visits(pid, DID)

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

    st.button("🔬 Новый анализ для этого пациента", type="primary",
              on_click=go_to_analysis, args=(pid,))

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
                    st.rerun()

    st.divider()
    render_formula(pid, parse_formula(p["dental_formula"]))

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
                    st.rerun()
            st.markdown(f"#### {AI_LABEL}")
            with st.container(border=True):
                st.markdown(v_analysis)
            pdf_button((v_id, p["name"], v_date, v_complaint, v_analysis), f"dl_{v_id}",
                       doctor_note=v_note)
            st.write("")
            sure = st.checkbox("Удалить этот визит", key=f"del_chk_{v_id}")
            if sure and st.button("Удалить безвозвратно", key=f"del_{v_id}"):
                delete_record(v_id, DID)
                if ss.get("last_record_id") == v_id:
                    ss.pop("last_record_id")
                st.rerun()

    st.divider()
    render_portal_access(pid, p)

    st.divider()
    with st.expander("🗑 Удалить пациента"):
        st.write("Удалится карточка и все визиты пациента. Отменить нельзя.")
        sure = st.checkbox("Да, я понимаю", key=f"del_p_chk_{pid}")
        if sure and st.button("Удалить пациента безвозвратно", type="primary",
                              key=f"del_p_{pid}"):
            delete_patient(pid, DID)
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


# --- 12. ВРАЧИ (только для администратора) ---
def page_doctors() -> None:
    st.title("👥 Врачи")
    st.caption("Каждый врач входит под своим логином и видит только своих пациентов.")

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
                    st.success(f"Готово. Передайте врачу логин «{login}» и пароль, "
                               "он сможет сменить пароль в боковой панели.")

    st.subheader("Список врачей")
    for d in list_doctors():
        status = "✅ активен" if d["active"] else "⛔ отключен"
        role = " · администратор" if d["is_admin"] else ""
        is_me = d["id"] == DID
        with st.expander(f"{d['full_name']} ({d['username']}) · {status}{role} · "
                         f"пациентов: {d['patients']}" + (" · это вы" if is_me else "")):
            if is_me:
                st.write("Свой пароль меняйте в боковой панели.")
                continue
            c1, c2 = st.columns(2)
            with c1:
                if d["active"]:
                    if st.button("Отключить доступ", key=f"off_{d['id']}"):
                        set_doctor_active(d["id"], False)
                        st.rerun()
                    st.caption("Врач не сможет войти. Его пациенты сохранятся.")
                elif st.button("Включить доступ", key=f"on_{d['id']}"):
                    set_doctor_active(d["id"], True)
                    st.rerun()
            with c2:
                with st.form(f"reset_{d['id']}", clear_on_submit=True):
                    new_pwd = st.text_input("Новый пароль для врача", type="password")
                    if st.form_submit_button("Задать пароль"):
                        if len(new_pwd) < MIN_PASSWORD_LEN:
                            st.warning(f"Пароль короче {MIN_PASSWORD_LEN} символов")
                        else:
                            set_doctor_password(d["id"], new_pwd)
                            st.success("Пароль изменен")


# Переходы, заказанные на прошлом шаге (менять ключ виджета можно только до его отрисовки)
if "_select_patient" in ss:
    ss["an_patient"] = ss.pop("_select_patient")
if "_open_patient" in ss:
    ss["card_patient"] = ss.pop("_open_patient")
    ss["patient_search"] = ""

if page == PAGE_PATIENTS:
    page_patients()
elif page == PAGE_DOCTORS and me["is_admin"]:
    page_doctors()
else:
    page_new_analysis()

# --- 13. ФУТЕР ---
render_footer()
