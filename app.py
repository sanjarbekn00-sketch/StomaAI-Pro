"""StomaAI PRO: облачный ИИ-ассистент стоматолога (Streamlit + Google Gemini).

Запуск локально:
    pip install -r requirements.txt
    streamlit run app.py

Ключ API и пароль хранятся в .streamlit/secrets.toml (см. secrets.toml.example)
или в переменных окружения GEMINI_API_KEY / APP_PASSWORD.
"""

import hmac
import io
import json
import os
import re
import sqlite3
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


# --- 3. АВТОРИЗАЦИЯ ---
def check_password() -> bool:
    """Простой вход по паролю из secrets. Если APP_PASSWORD не задан, пропускаем."""
    expected = get_setting("APP_PASSWORD")
    if not expected:
        return True
    if st.session_state.get("auth_ok"):
        return True

    st.title("🔐 StomaAI PRO")
    pwd = st.text_input("Пароль", type="password")
    if st.button("Войти"):
        if hmac.compare_digest(pwd.encode(), expected.encode()):
            st.session_state["auth_ok"] = True
            st.rerun()
        else:
            st.error("Неверный пароль")
    return False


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
    if USE_PG:
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS complaint TEXT", commit=True)
        _run("ALTER TABLE patients ADD COLUMN IF NOT EXISTS patient_id BIGINT", commit=True)
        # Закрываем таблицы от публичного REST API Supabase: без политик RLS
        # анонимный ключ ничего не прочитает. Само приложение входит как
        # владелец БД и видит все записи.
        _run("ALTER TABLE patients ENABLE ROW LEVEL SECURITY", commit=True)
        _run("ALTER TABLE patient_cards ENABLE ROW LEVEL SECURITY", commit=True)
    else:
        cols = {row[1] for row in _run("PRAGMA table_info(patients)", fetch="all")}
        if "complaint" not in cols:
            _run("ALTER TABLE patients ADD COLUMN complaint TEXT", commit=True)
        if "patient_id" not in cols:
            _run("ALTER TABLE patients ADD COLUMN patient_id INTEGER", commit=True)
    _run("CREATE INDEX IF NOT EXISTS idx_visits_patient ON patients (patient_id)", commit=True)
    _migrate_old_records()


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
            pid = create_patient((name or "").strip() or "Без имени")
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


def create_patient(name: str, birth_year: int | None = None, phone: str = "",
                   anamnesis: str = "", notes: str = "") -> int:
    row = _run(
        "INSERT INTO patient_cards (name, birth_year, phone, anamnesis, notes, "
        "dental_formula, created) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (name, birth_year, phone, anamnesis, notes, "{}", _now()),
        fetch="one",
        commit=True,
    )
    return int(row[0])


def update_patient(pid: int, name: str, birth_year: int | None, phone: str,
                   anamnesis: str, notes: str) -> None:
    _run(
        "UPDATE patient_cards SET name = ?, birth_year = ?, phone = ?, anamnesis = ?, "
        "notes = ? WHERE id = ?",
        (name, birth_year, phone, anamnesis, notes, pid),
        commit=True,
    )


def get_patient(pid: int) -> dict | None:
    row = _run(
        f"SELECT {', '.join(PATIENT_FIELDS)} FROM patient_cards WHERE id = ?",
        (pid,),
        fetch="one",
    )
    return dict(zip(PATIENT_FIELDS, row)) if row else None


def list_patients() -> list[dict]:
    """Все карточки с числом визитов, сначала те, у кого был недавний прием."""
    rows = _run(
        """SELECT c.id, c.name, c.birth_year, c.phone, c.notes, c.anamnesis,
                  COUNT(v.id), MAX(v.date)
           FROM patient_cards c LEFT JOIN patients v ON v.patient_id = c.id
           GROUP BY c.id, c.name, c.birth_year, c.phone, c.notes, c.anamnesis""",
        fetch="all",
    )
    keys = ("id", "name", "birth_year", "phone", "notes", "anamnesis", "visits", "last_visit")
    result = [dict(zip(keys, r)) for r in rows]
    result.sort(key=lambda p: (p["last_visit"] or "", p["id"]), reverse=True)
    return result


def search_patients(query: str) -> list[dict]:
    """Поиск по имени, телефону, заметкам, а также по тексту жалоб и заключений.

    Фильтруем в Python: SQLite не умеет переводить кириллицу в нижний регистр.
    """
    patients = list_patients()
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
            "SELECT patient_id, complaint, analysis FROM patients", fetch="all"
        )
        if q in (complaint or "").casefold() or q in (analysis or "").casefold()
    }
    return [p for p in patients if p["id"] in in_visits or text_hit(p)]


def delete_patient(pid: int) -> None:
    _run("DELETE FROM patients WHERE patient_id = ?", (pid,), commit=True)
    _run("DELETE FROM patient_cards WHERE id = ?", (pid,), commit=True)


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


def save_formula(pid: int, formula: dict[str, str]) -> None:
    _run(
        "UPDATE patient_cards SET dental_formula = ? WHERE id = ?",
        (json.dumps(formula, ensure_ascii=False), pid),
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


def list_visits(pid: int) -> list[tuple]:
    return _run(
        "SELECT id, date, complaint, analysis FROM patients "
        "WHERE patient_id = ? ORDER BY id DESC",
        (pid,),
        fetch="all",
    )


def get_record(rec_id: int) -> tuple | None:
    """(id, имя, дата, жалобы, заключение, id пациента); имя берется из карточки."""
    return _run(
        "SELECT v.id, COALESCE(c.name, v.name), v.date, v.complaint, v.analysis, v.patient_id "
        "FROM patients v LEFT JOIN patient_cards c ON c.id = v.patient_id WHERE v.id = ?",
        (rec_id,),
        fetch="one",
    )


def delete_record(rec_id: int) -> None:
    _run("DELETE FROM patients WHERE id = ?", (rec_id,), commit=True)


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


def build_pdf(name: str, date: str, complaint: str | None, analysis: str) -> bytes:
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
        "ВНИМАНИЕ: документ сформирован ИИ и носит ознакомительный характер. "
        "Не является медицинским заключением. Окончательный диагноз и лечение "
        "определяет лечащий врач после очного осмотра.",
        8,
    )
    return bytes(pdf.output())


@st.cache_data(show_spinner=False, max_entries=300)
def cached_pdf(name: str, date: str, complaint: str | None, analysis: str) -> bytes:
    return build_pdf(name, date, complaint, analysis)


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


# ======================= ПРИЛОЖЕНИЕ =======================
if not check_password():
    render_footer()
    st.stop()

try:
    init_db()
except Exception as e:  # noqa: BLE001
    st.error(
        "Не удалось подключиться к базе данных. Проверьте DATABASE_URL "
        f"в Settings → Secrets.\n\nПодробности: {type(e).__name__}"
    )
    st.stop()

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


# --- 8. НАВИГАЦИЯ ---
PAGE_NEW = "🔬 Новый анализ"
PAGE_PATIENTS = "🗂 Пациенты"
NEW_PATIENT = 0          # пункт «Новый пациент» в списке выбора
ss = st.session_state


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


def year_input(label: str, value: int | None, key: str) -> int | None:
    return st.number_input(
        label, min_value=1900, max_value=datetime.now().year, value=value,
        step=1, placeholder="например, 1985", key=key,
    )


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


def visit_title(date: str, complaint: str | None) -> str:
    first = (complaint or "").strip().splitlines()[0] if (complaint or "").strip() else "анализ снимка"
    return f"{date} · {first[:70]}{'…' if len(first) > 70 else ''}"


def pdf_button(rec: tuple, key: str, **kwargs) -> None:
    _, name, date, complaint, analysis = rec[:5]
    st.download_button(
        "📥 Скачать PDF",
        data=cached_pdf(name, date, complaint, analysis),
        file_name=f"Protocol_{safe_filename(name)}_{date[:10]}.pdf",
        mime="application/pdf",
        key=key,
        **kwargs,
    )


with st.sidebar:
    st.image("https://cdn-icons-png.flaticon.com/512/3467/3467830.png", width=80)
    st.title("StomaAI PRO")
    page = st.radio("Раздел", [PAGE_NEW, PAGE_PATIENTS], key="nav")
    st.write("---")
    if _find_fonts()[0] is None:
        st.caption("⚠️ Шрифт DejaVuSans не найден: кириллица в PDF будет заменена на «?».")


# --- 9. НОВЫЙ АНАЛИЗ ---
def page_new_analysis() -> None:
    st.title("🔬 StomaAI PRO: Облачная Диагностика")
    st.caption(
        "ФИО и телефон остаются в вашей базе. В тексте жалоб не пишите "
        "персональные данные."
    )

    patients = list_patients()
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
    patient = get_patient(sel) if sel != NEW_PATIENT else None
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
                        pid = create_patient(new_name.strip(), new_year, new_phone.strip())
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
    last = get_record(last_id) if last_id else None
    if last:
        st.divider()
        st.subheader(f"Заключение: {last[1]} ({last[2]})")
        st.markdown(last[4])
        c1, c2 = st.columns(2)
        with c1:
            pdf_button(last, "dl_current", use_container_width=True)
        with c2:
            if last[5]:
                st.button("🗂 Карточка пациента", on_click=go_to_card, args=(last[5],),
                          use_container_width=True, key="open_card_after")


# --- 10. ПАЦИЕНТЫ ---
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
                save_formula(pid, formula)
                st.rerun()


def render_card(pid: int) -> None:
    p = get_patient(pid)
    if not p:
        st.info("Пациент не найден")
        return
    visits = list_visits(pid)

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
                    update_patient(pid, name.strip(), year, phone.strip(),
                                   anamnesis.strip(), notes.strip())
                    st.rerun()

    st.divider()
    render_formula(pid, parse_formula(p["dental_formula"]))

    st.divider()
    st.subheader("📋 История визитов")
    if not visits:
        st.write("Визитов пока нет")
    for v_id, v_date, v_complaint, v_analysis in visits:
        with st.expander(visit_title(v_date, v_complaint)):
            if (v_complaint or "").strip():
                st.write(f"**Жалобы:** {v_complaint}")
            st.markdown(v_analysis)
            pdf_button((v_id, p["name"], v_date, v_complaint, v_analysis), f"dl_{v_id}")
            st.write("")
            sure = st.checkbox("Удалить этот визит", key=f"del_chk_{v_id}")
            if sure and st.button("Удалить безвозвратно", key=f"del_{v_id}"):
                delete_record(v_id)
                if ss.get("last_record_id") == v_id:
                    ss.pop("last_record_id")
                st.rerun()

    st.divider()
    with st.expander("🗑 Удалить пациента"):
        st.write("Удалится карточка и все визиты пациента. Отменить нельзя.")
        sure = st.checkbox("Да, я понимаю", key=f"del_p_chk_{pid}")
        if sure and st.button("Удалить пациента безвозвратно", type="primary",
                              key=f"del_p_{pid}"):
            delete_patient(pid)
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
                    pid = create_patient(name.strip(), year, phone.strip(),
                                         anamnesis.strip(), notes.strip())
                    ss["_open_patient"] = pid
                    st.rerun()

    found = search_patients(query)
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


# Переходы, заказанные на прошлом шаге (менять ключ виджета можно только до его отрисовки)
if "_select_patient" in ss:
    ss["an_patient"] = ss.pop("_select_patient")
if "_open_patient" in ss:
    ss["card_patient"] = ss.pop("_open_patient")
    ss["patient_search"] = ""

if page == PAGE_PATIENTS:
    page_patients()
else:
    page_new_analysis()

# --- 11. ФУТЕР ---
render_footer()
