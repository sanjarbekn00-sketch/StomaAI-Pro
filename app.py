"""StomaAI PRO: облачный ИИ-ассистент стоматолога (Streamlit + Google Gemini).

Запуск локально:
    pip install -r requirements.txt
    streamlit run app.py

Ключ API и пароль хранятся в .streamlit/secrets.toml (см. secrets.toml.example)
или в переменных окружения GEMINI_API_KEY / APP_PASSWORD.
"""

import hmac
import io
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
    """Создает таблицу один раз за запуск сервера."""
    if USE_PG:
        _run(
            """CREATE TABLE IF NOT EXISTS patients (
                   id BIGSERIAL PRIMARY KEY,
                   name TEXT NOT NULL,
                   date TEXT NOT NULL,
                   complaint TEXT,
                   analysis TEXT NOT NULL
               )""",
            commit=True,
        )
        # Закрываем таблицу от публичного REST API Supabase: без политик RLS
        # анонимный ключ ничего не прочитает. Само приложение входит как
        # владелец БД и видит все записи.
        _run("ALTER TABLE patients ENABLE ROW LEVEL SECURITY", commit=True)
        return

    _run(
        """CREATE TABLE IF NOT EXISTS patients (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               name TEXT NOT NULL,
               date TEXT NOT NULL,
               complaint TEXT,
               analysis TEXT NOT NULL
           )""",
        commit=True,
    )
    # Миграция старой БД (без колонки complaint)
    cols = {row[1] for row in _run("PRAGMA table_info(patients)", fetch="all")}
    if "complaint" not in cols:
        _run("ALTER TABLE patients ADD COLUMN complaint TEXT", commit=True)


def save_to_db(name: str, complaint: str, analysis: str) -> int:
    date_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    row = _run(
        "INSERT INTO patients (name, date, complaint, analysis) "
        "VALUES (?, ?, ?, ?) RETURNING id",
        (name, date_str, complaint, analysis),
        fetch="one",
        commit=True,
    )
    return int(row[0])


def list_records() -> list[tuple]:
    return _run("SELECT id, name, date FROM patients ORDER BY id DESC", fetch="all")


def get_record(rec_id: int) -> tuple | None:
    return _run(
        "SELECT id, name, date, complaint, analysis FROM patients WHERE id = ?",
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


def run_analysis(p_name: str, clinical_desc: str, img: Image.Image | None) -> str:
    client = get_client(API_KEY)
    # Данные пациента передаются отдельной частью, а промпт идет как системная
    # инструкция: так текст жалоб не может «переписать» правила модели.
    user_text = f"ПАЦИЕНТ: {p_name}\nКЛИНИКА: {clinical_desc or '(описание не указано, анализ по снимку)'}"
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
    /* Прячем меню и кнопку Deploy, но оставляем шапку: в ней кнопка
       раскрытия сайдбара (стрелка) */
    [data-testid="stToolbar"] {visibility: hidden;}
    [data-testid="stDecoration"] {display: none;}
    header[data-testid="stHeader"] {background: transparent;}
    footer {visibility: hidden;}

    /* Отступ снизу, чтобы фиксированный футер не перекрывал контент */
    [data-testid="stMainBlockContainer"], .block-container {padding-bottom: 110px;}

    .footer-custom {
        position: fixed; left: 0; bottom: 0; width: 100%;
        background-color: var(--background-color, white); text-align: center;
        padding: 8px; border-top: 1px solid rgba(128,128,128,.25); z-index: 100;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def render_footer() -> None:
    st.markdown(
        """
        <div class="footer-custom">
            <p style="color: red; font-weight: bold; margin: 0;">⚠️ ВНИМАНИЕ: Данная система является ознакомительной. ПРИМЕНЕНИЕ ЛЮБЫХ ПРЕПАРАТОВ ВОЗМОЖНО ТОЛЬКО ПОСЛЕ ОЧНОЙ КОНСУЛЬТАЦИИ ВРАЧА.</p>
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

# --- 8. ОСНОВНОЙ ИНТЕРФЕЙС ---
st.title("🔬 StomaAI PRO: Облачная Диагностика")
st.caption(
    "Не вводите ФИО, телефон и другие персональные данные: описание и снимок "
    "передаются во внешний сервис Google Gemini. Используйте инициалы или номер карты."
)

with st.form("analysis_form", clear_on_submit=False):
    c1, c2 = st.columns([0.6, 0.4])
    with c1:
        p_name = st.text_input("Инициалы или № карты пациента", "Новый пациент", max_chars=60)
    with c2:
        up_file = st.file_uploader("Снимок (JPG/PNG)", type=["jpg", "png", "jpeg"])
    clinical_desc = st.text_area("Клиническая картина и жалобы", height=150)
    submitted = st.form_submit_button("Отправить на анализ ✨", use_container_width=True)

if submitted:
    if not (clinical_desc.strip() or up_file):
        st.warning("Введите описание или загрузите снимок.")
    elif up_file and up_file.size > MAX_UPLOAD_MB * 1024 * 1024:
        st.warning(f"Файл больше {MAX_UPLOAD_MB} МБ.")
    else:
        with st.spinner("StomaAI PRO анализирует случай..."):
            try:
                img = prepare_image(up_file) if up_file else None
                name = p_name.strip() or "Без имени"
                text = run_analysis(name, clinical_desc.strip(), img)
                rec_id = save_to_db(name, clinical_desc.strip(), text)
                st.session_state["last_record_id"] = rec_id
            except Image.UnidentifiedImageError:
                st.error("Не удалось открыть изображение. Загрузите JPG или PNG.")
            except Exception as e:  # noqa: BLE001
                st.error(f"Ошибка при анализе: {e}")

# Результат хранится в БД и session_state, поэтому не пропадает после
# любого клика (rerun), и PDF можно скачать сразу.
last_id = st.session_state.get("last_record_id")
last = get_record(last_id) if last_id else None
if last:
    _, r_name, r_date, r_complaint, r_analysis = last
    st.divider()
    st.subheader(f"Заключение: {r_name} ({r_date})")
    st.markdown(r_analysis)
    st.download_button(
        "📥 Скачать PDF",
        data=build_pdf(r_name, r_date, r_complaint, r_analysis),
        file_name=f"Protocol_{safe_filename(r_name)}_{r_date[:10]}.pdf",
        mime="application/pdf",
        key="dl_current",
    )

# --- 9. САЙДБАР (АРХИВ И PDF) ---
# Рисуется после обработки формы, поэтому новая запись видна сразу.
with st.sidebar:
    st.image("https://cdn-icons-png.flaticon.com/512/3467/3467830.png", width=80)
    st.title("Архив пациентов")
    st.write("---")

    records = list_records()
    if records:
        labels = {r[0]: f"#{r[0]} · {r[1]} ({r[2]})" for r in records}
        sel_id = st.selectbox(
            "Выбрать прием:", options=list(labels), format_func=labels.get
        )
        rec = get_record(sel_id)
        if rec:
            _, s_name, s_date, s_complaint, s_analysis = rec
            st.download_button(
                "📥 Скачать PDF",
                data=build_pdf(s_name, s_date, s_complaint, s_analysis),
                file_name=f"Protocol_{safe_filename(s_name)}_{s_date[:10]}.pdf",
                mime="application/pdf",
                key="dl_archive",
                use_container_width=True,
            )
            if st.button("👁 Открыть", use_container_width=True):
                st.session_state["last_record_id"] = sel_id
                st.rerun()
            with st.expander("Удалить запись"):
                if st.button("Удалить безвозвратно", type="primary"):
                    delete_record(sel_id)
                    if st.session_state.get("last_record_id") == sel_id:
                        st.session_state.pop("last_record_id")
                    st.rerun()
        if _find_fonts()[0] is None:
            st.caption("⚠️ Шрифт DejaVuSans не найден: кириллица в PDF будет заменена на «?».")
    else:
        st.write("История пуста")

# --- 10. ФУТЕР ---
render_footer()
