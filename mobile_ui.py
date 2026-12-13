"""Мобильная версия интерфейса: стили для телефона и автозакрытие меню.

Вынесено в отдельный модуль, чтобы app.py менялся минимально:
    import mobile_ui
    mobile_ui.apply_styles()                 # один раз, после set_page_config
    mobile_ui.close_sidebar_on_change(page)  # сразу после выбора раздела в меню
    mobile_ui.install_home_screen()          # значок на главном экране телефона

Стили действуют только на узком экране (телефон, до 640 px), на компьютере
интерфейс остается прежним.
"""

import base64
from functools import lru_cache
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

PHONE_MAX_WIDTH = 640    # px: до этой ширины считаем экран телефонным

_CSS = f"""
<style>
/* Служебные скрипты (высота 0) не должны оставлять пустую строку */
[data-testid="stElementContainer"][height="0px"]:has(> iframe),
[data-testid="stElementContainer"]:has(> iframe[height="0"]) {{
  position: absolute !important; width: 0 !important; height: 0 !important;
  overflow: hidden !important; margin: 0 !important;
}}
@media (max-width: {PHONE_MAX_WIDTH}px) {{
  /* Меньше пустого места сверху и по бокам */
  [data-testid="stMainBlockContainer"], .block-container {{
    padding-top: 3.25rem !important;
    padding-left: 0.85rem !important;
    padding-right: 0.85rem !important;
    padding-bottom: 84px !important;
  }}
  [data-testid="stSidebarContent"] {{padding-bottom: 84px;}}

  /* Заголовки помельче, чтобы не занимали полэкрана */
  h1, [data-testid="stHeading"] h1 {{font-size: 1.6rem !important; line-height: 1.25 !important;}}
  h2, [data-testid="stHeading"] h2 {{font-size: 1.3rem !important;}}
  h3, [data-testid="stHeading"] h3 {{font-size: 1.12rem !important;}}

  /* iPhone увеличивает страницу при вводе, если шрифт поля меньше 16 px */
  input, textarea, select,
  [data-baseweb="input"] input, [data-baseweb="textarea"] textarea,
  [data-baseweb="select"] div {{font-size: 16px !important;}}

  /* Кнопки удобнее нажимать пальцем */
  .stButton button, .stDownloadButton button, .stFormSubmitButton button,
  [data-testid="stBaseButton-primary"], [data-testid="stBaseButton-secondary"] {{
    min-height: 44px;
  }}
  /* Одиночные кнопки на всю ширину (кроме кнопок внутри таблиц и шапки) */
  [data-testid="stMainBlockContainer"] .stButton button,
  [data-testid="stMainBlockContainer"] .stDownloadButton button,
  [data-testid="stMainBlockContainer"] .stFormSubmitButton button {{
    width: 100% !important;
  }}
  [data-testid="stMainBlockContainer"] .stButton,
  [data-testid="stMainBlockContainer"] .stDownloadButton,
  [data-testid="stMainBlockContainer"] .stFormSubmitButton,
  [data-testid="stMainBlockContainer"] [data-testid="stElementContainer"]:has(.stButton),
  [data-testid="stMainBlockContainer"] [data-testid="stElementContainer"]:has(.stDownloadButton),
  [data-testid="stMainBlockContainer"] [data-testid="stElementContainer"]:has(.stFormSubmitButton),
  [data-testid="stMainBlockContainer"] [data-testid="stElementContainer"]:has(.stButton) > div,
  [data-testid="stMainBlockContainer"] [data-testid="stElementContainer"]:has(.stDownloadButton) > div,
  [data-testid="stMainBlockContainer"] [data-testid="stElementContainer"]:has(.stFormSubmitButton) > div {{
    width: 100% !important;
  }}

  /* Пункты меню и переключатели крупнее */
  [data-testid="stSidebar"] [role="radiogroup"] label {{
    padding: 9px 0; font-size: 1.02rem;
  }}
  [data-testid="stMainBlockContainer"] [role="radiogroup"] label {{
    padding: 4px 0;
  }}

  /* Вкладки: прокрутка вбок вместо сжатия */
  [data-baseweb="tab-list"] {{overflow-x: auto; scrollbar-width: none;}}
  [data-baseweb="tab-list"]::-webkit-scrollbar {{display: none;}}
  [data-baseweb="tab"] {{flex-shrink: 0; padding-left: 10px; padding-right: 10px;}}

  /* Колонки: на телефоне друг под другом, с небольшим отступом */
  [data-testid="stHorizontalBlock"] {{flex-wrap: wrap; gap: 0.5rem !important;}}
  [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
    min-width: calc(100% - 0.5rem) !important; flex: 1 1 100% !important;
  }}
  /* Плитки показателей (metric) можно ставить по две в ряд */
  [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] [data-testid="stMetric"]) > [data-testid="stColumn"] {{
    min-width: calc(50% - 0.5rem) !important; flex: 1 1 calc(50% - 0.5rem) !important;
  }}
  [data-testid="stMetricValue"] {{font-size: 1.35rem !important;}}
  [data-testid="stMetricValue"] > div {{white-space: normal !important; overflow-wrap: anywhere;}}

  /* Время приема (слоты): кнопки-плашки в несколько рядов */
  [data-testid="stMainBlockContainer"] [role="radiogroup"][aria-orientation="horizontal"],
  [data-testid="stMainBlockContainer"] div[role="radiogroup"] {{
    flex-wrap: wrap; gap: 4px 14px;
  }}

  /* Таблицы, картинки и длинный текст не вылезают за край экрана */
  [data-testid="stMarkdownContainer"] table {{display: block; overflow-x: auto;}}
  [data-testid="stMarkdownContainer"] {{overflow-wrap: anywhere;}}
  [data-testid="stImage"] img {{max-width: 100% !important; height: auto !important;}}
  [data-testid="stExpander"] summary {{padding-top: 0.7rem; padding-bottom: 0.7rem;}}

  /* Предупреждение внизу: компактнее, чтобы не закрывало пятую часть экрана */
  .footer-custom {{padding: 4px 8px !important;}}
  .footer-custom p:first-child {{font-size: 10.5px !important; line-height: 1.3 !important;}}
  .footer-custom p:last-child {{font-size: 9.5px !important;}}
}}
</style>
"""

# Скрипт ищет кнопку сворачивания меню на странице приложения (iframe компонента
# открыт с того же адреса, поэтому доступ к родительской странице есть)
_CLOSE_JS = """
<script>
(function () {
  const doc = window.parent.document;
  if (window.parent.innerWidth > %d) return;
  const bar = doc.querySelector('[data-testid="stSidebar"]');
  if (!bar || bar.getAttribute('aria-expanded') === 'false'
      || bar.getAttribute('data-collapsed') === 'true') return;
  const btn = doc.querySelector('[data-testid="stSidebarCollapseButton"] button')
           || doc.querySelector('[data-testid="stSidebarHeader"] button');
  if (btn) btn.click();
})();
</script>
<!-- %s -->
"""


def apply_styles() -> None:
    """Подключает стили для телефона. На широком экране ничего не меняется."""
    # st.html вставляет стили как есть; st.markdown мог бы испортить их разбором
    # Markdown (пустые строки, символ «>»)
    if hasattr(st, "html"):
        st.html(_CSS)
    else:
        st.markdown(_CSS.replace("\n\n", "\n"), unsafe_allow_html=True)


def close_sidebar_on_change(page: str, key: str = "_mobile_last_page") -> None:
    """На телефоне закрывает боковое меню после выбора нового раздела.

    Без этого меню остается открытым поверх страницы, и кажется, что
    раздел не открылся.
    """
    last = st.session_state.get(key)
    st.session_state[key] = page
    if last is None or last == page:
        return
    n = st.session_state.get(key + "_n", 0) + 1
    st.session_state[key + "_n"] = n
    # Номер в комментарии делает HTML каждый раз новым, чтобы скрипт выполнился снова
    with st.sidebar:
        components.html(_CLOSE_JS % (PHONE_MAX_WIDTH, n), height=0)


# ---------- Значок на главном экране (Android и iPhone) ----------

_STATIC = Path(__file__).resolve().parent / "static"
THEME_COLOR = "#0e7490"

# Streamlit сам не умеет добавлять теги в <head> страницы, поэтому скрипт
# дописывает их в документ верхнего уровня: ссылку на manifest.json (Android:
# «Установить приложение»), иконку и мета-теги для iPhone («На экран Домой»).
# Файлы лежат в папке static/ (включено в .streamlit/config.toml). Адрес папки
# отличается локально (/app/static/) и на Streamlit Cloud (/~/+/app/static/),
# поэтому скрипт пробует оба и берет тот, что отвечает.
_PWA_JS = """
<script>
(function () {
  var app = window.parent, top;
  try { top = window.top; void top.document.head; } catch (e) { top = app; }
  var doc = top.document;
  if (doc.querySelector('link[data-stomaai-pwa]')) return;

  var loc = app.location;
  var m = loc.pathname.match(/^(.*\\/~\\/\\+\\/)/);
  var bases = [loc.origin + (m ? m[1] : '/') + 'app/static/'];
  if (m) bases.push(loc.origin + '/app/static/');

  function tag(name, attrs) {
    var el = doc.createElement(name);
    for (var k in attrs) el.setAttribute(k, attrs[k]);
    el.setAttribute('data-stomaai-pwa', '1');
    doc.head.appendChild(el);
    return el;
  }
  function meta(name, content) {
    var old = doc.querySelector('meta[name="' + name + '"]');
    if (old) old.setAttribute('content', content);
    else tag('meta', {name: name, content: content});
  }

  meta('theme-color', '%(theme)s');
  meta('mobile-web-app-capable', 'yes');
  meta('apple-mobile-web-app-capable', 'yes');
  meta('apple-mobile-web-app-title', 'StomaAI');
  meta('apple-mobile-web-app-status-bar-style', 'default');
  meta('application-name', 'StomaAI PRO');
  var apple = tag('link', {rel: 'apple-touch-icon', sizes: '180x180', href: '%(apple)s'});

  function tryBase(i) {
    if (i >= bases.length) return;
    fetch(bases[i] + 'manifest.json', {credentials: 'same-origin', cache: 'no-cache'})
      .then(function (r) { return r.ok ? r.json() : Promise.reject(); })
      .then(function (j) {
        if (!j || !j.icons) return Promise.reject();
        doc.querySelectorAll('link[rel="manifest"]').forEach(function (l) { l.remove(); });
        tag('link', {rel: 'manifest', href: bases[i] + 'manifest.json'});
        apple.setAttribute('href', bases[i] + 'apple-touch-icon.png');
      })
      .catch(function () { tryBase(i + 1); });
  }
  tryBase(0);
})();
</script>
"""


@lru_cache(maxsize=1)
def _apple_icon_data_url() -> str:
    """Иконка для iPhone прямо в странице: работает, даже если static/ недоступна."""
    try:
        raw = (_STATIC / "apple-touch-icon.png").read_bytes()
    except OSError:
        return ""
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def install_home_screen() -> None:
    """Добавляет на страницу всё, что нужно для значка на главном экране телефона.

    Android (Chrome): меню ⋮ → «Установить приложение» / «Добавить на главный экран».
    iPhone (Safari): кнопка «Поделиться» → «На экран Домой».
    Значок открывает приложение без адресной строки, как обычную программу.
    """
    components.html(
        _PWA_JS % {"theme": THEME_COLOR, "apple": _apple_icon_data_url()},
        height=0,
    )
