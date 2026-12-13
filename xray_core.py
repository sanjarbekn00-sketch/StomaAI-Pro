"""Анализ рентгеновских снимков: инструкция для ИИ, разбор ответа, отчет.

Модуль не зависит от Streamlit и базы: его использует app.py (интерфейс, PDF),
и его можно проверять отдельно. ИИ дает только ПРЕДВАРИТЕЛЬНОЕ описание
снимка; диагноз ставит врач.
"""
from __future__ import annotations

import json
import re

# Вид снимка выбирает врач (или «определить автоматически»)
XRAY_TYPES = {
    "auto": "Определить автоматически",
    "opg": "Ортопантомограмма (ОПТГ, панорамный снимок)",
    "periapical": "Прицельный (дентальный) снимок",
    "bitewing": "Интерпроксимальный снимок (bitewing)",
    "cbct": "Срез КЛКТ (компьютерная томография)",
    "ceph": "Телерентгенограмма (ТРГ)",
    "other": "Другое",
}

CERTAINTY = {"high": "высокая", "medium": "средняя", "low": "низкая"}

# Обозначения зубной формулы (как TOOTH_STATUSES в app.py), которые можно
# предложить по рентгену. Подвижность (А) по снимку не определить.
FORMULA_CODES = {
    "С": "кариес",
    "П": "пломба",
    "Pt": "периодонтит",
    "R": "корень",
    "К": "коронка",
    "И": "имплантат",
    "ИЗ": "искусственный зуб (мост, протез)",
    "О": "отсутствует",
}

# Постоянные 11–48 и молочные 51–85 (FDI)
VALID_TEETH = ({q * 10 + n for q in (1, 2, 3, 4) for n in range(1, 9)}
               | {q * 10 + n for q in (5, 6, 7, 8) for n in range(1, 6)})

DISCLAIMER = (
    "Предварительное описание снимка подготовлено искусственным интеллектом. "
    "Это НЕ диагноз и не заключение врача-рентгенолога: ИИ может пропустить "
    "находку или ошибиться. Окончательную оценку снимка дает лечащий врач."
)

MAX_FINDINGS = 40
MAX_TEXT = 600

XRAY_INSTRUCTION = """
ТЫ — ассистент врача-стоматолога, который готовит ПРЕДВАРИТЕЛЬНОЕ описание
стоматологического рентгеновского снимка. Ты не ставишь диагноз: окончательную
оценку дает врач. Пиши по-русски, строго и по делу, медицинскими терминами.

ЧТО ОЦЕНИТЬ (только то, что действительно видно на снимке):
- вид снимка и его качество (резкость, контраст, проекция, обрезанные участки);
- отсутствующие зубы, ретинированные и дистопированные зубы, зачатки;
- кариозные поражения (контактные, вторичный кариес под пломбами);
- пломбы, коронки, мосты, вкладки, имплантаты; качество краевого прилегания;
- эндодонтия: пломбирование каналов (до верхушки, недопломбирование,
  выведение материала), пропущенные каналы, инструменты в канале;
- периапикальные изменения (расширение периодонтальной щели, очаги разрежения,
  гранулемы, кисты), их примерный размер;
- состояние пародонта: уровень альвеолярной кости, горизонтальная или
  вертикальная резорбция, поражение фуркаций, зубной камень;
- корни, переломы, резорбции; верхнечелюстные пазухи, нижнечелюстной канал,
  ВНЧС, если они попали в снимок; другие находки.

ПРАВИЛА:
- Нумерация зубов строго по FDI (11–48, молочные 51–85). Помни, что на снимке
  правая сторона пациента обычно изображена слева. Если номер зуба определить
  нельзя уверенно, укажи участок словами в поле "tooth" (например, "фронт н/ч")
  и поставь certainty "low".
- Не придумывай: если находка сомнительная, так и напиши и поставь "low".
- Особенно внимательно ищи рентгенпрозрачные (темные) находки: контактный и
  вторичный кариес, расширение периодонтальной щели и очаги у верхушек, потерю
  кости. Их легче всего пропустить. Просмотри каждый зуб по очереди.
- Сначала определи каждый зуб по FDI, потом относи к нему находку: частая ошибка
  ИИ — правильная находка, но на соседнем зубе. Если сомневаешься в номере,
  укажи два возможных номера словами и certainty "low".
- Не пиши «патологии не выявлено». Если явных изменений нет, пиши «явных
  изменений не видно» и что стоит перепроверить врачу.
- Если снимок плохого качества или это не стоматологический рентген, скажи об этом.
- Код "code" для зубной формулы ставь, только если находка однозначно
  соответствует обозначению: С кариес, П пломба, Pt периодонтит (очаг у верхушки),
  R корень (коронка разрушена), К коронка, И имплантат, ИЗ искусственный зуб
  (промежуточная часть моста), О отсутствует. Иначе оставь пустую строку.
- Не назначай лекарства. В рекомендациях пиши, что дообследовать или уточнить
  (например, КЛКТ, ЭОД, прицельный снимок, осмотр).

ОТВЕТ: только JSON без пояснений вокруг, строго в таком виде:
{
  "is_dental_xray": true,
  "image_type": "ортопантомограмма",
  "quality": "хорошее / удовлетворительное / плохое + почему",
  "findings": [
    {"tooth": "36", "finding": "очаг разрежения у верхушки медиального корня ~3 мм",
     "code": "Pt", "certainty": "medium"}
  ],
  "other_findings": ["пазухи без видимых изменений"],
  "summary": "2–4 предложения: главное, на что обратить внимание врачу",
  "recommendations": ["прицельный снимок 36", "КЛКТ для оценки 48"]
}
certainty: "high", "medium" или "low".
"""


def xray_prompt(xray_type: str, teeth: str, question: str) -> str:
    """Текст запроса к ИИ рядом со снимком. ФИО и телефон сюда не попадают."""
    lines = []
    if xray_type in XRAY_TYPES and xray_type != "auto":
        lines.append(f"ВИД СНИМКА (указал врач): {XRAY_TYPES[xray_type]}")
    if teeth.strip():
        lines.append(f"ОБЛАСТЬ ИНТЕРЕСА (зубы или участок): {teeth.strip()[:200]}")
    if question.strip():
        lines.append(f"ВОПРОС ВРАЧА: {question.strip()[:1000]}")
    lines.append("Опиши снимок по инструкции и ответь в JSON.")
    return "\n".join(lines)


def _text(value, limit: int = MAX_TEXT) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()[:limit]


def _tooth(value) -> str:
    """Номер зуба FDI как строка, если это один допустимый номер; иначе текст как есть."""
    s = _text(value, 40)
    if re.fullmatch(r"\d{2}", s) and int(s) in VALID_TEETH:
        return s
    return s


def parse_xray_reply(raw: str) -> dict:
    """Разбирает JSON от ИИ в проверенный словарь. Лишнее отбрасывается,
    неизвестные коды формулы и уровни уверенности очищаются."""
    text = (raw or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("ИИ вернул ответ не в том формате. Попробуйте еще раз.")
    try:
        data = json.loads(m.group(0))
    except ValueError as e:
        raise ValueError("ИИ вернул ответ не в том формате. Попробуйте еще раз.") from e
    if not isinstance(data, dict):
        raise ValueError("ИИ вернул ответ не в том формате. Попробуйте еще раз.")

    findings = []
    for f in data.get("findings") or []:
        if not isinstance(f, dict):
            continue
        finding = _text(f.get("finding"))
        if not finding:
            continue
        tooth = _tooth(f.get("tooth"))
        code = _text(f.get("code"), 4)
        certainty = _text(f.get("certainty"), 10).lower()
        findings.append({
            "tooth": tooth,
            "finding": finding,
            # Код для формулы имеет смысл только у конкретного зуба
            "code": code if code in FORMULA_CODES and tooth.isdigit() else "",
            "certainty": certainty if certainty in CERTAINTY else "low",
        })
        if len(findings) >= MAX_FINDINGS:
            break

    def str_list(key: str) -> list[str]:
        items = data.get(key) or []
        if isinstance(items, str):
            items = [items]
        return [t for t in (_text(x) for x in items if not isinstance(x, (dict, list))) if t][:20]

    is_xray = data.get("is_dental_xray")
    return {
        "is_dental_xray": is_xray is not False and str(is_xray).lower() != "false",
        "image_type": _text(data.get("image_type"), 120),
        "quality": _text(data.get("quality"), 300),
        "findings": findings,
        "other_findings": str_list("other_findings"),
        "summary": _text(data.get("summary"), 1500),
        "recommendations": str_list("recommendations"),
    }


def _tooth_sort_key(f: dict) -> tuple:
    t = f["tooth"]
    return (0, int(t)) if t.isdigit() else (1, 0)


def report_markdown(result: dict) -> str:
    """Отчет для показа в карточке и в PDF (тот же «мини-Markdown», что у заключений)."""
    out = []
    if result.get("image_type"):
        out.append(f"**Вид снимка:** {result['image_type']}")
    if result.get("quality"):
        if out:
            out.append("")            # без пустой строки Markdown склеит две строки в одну
        out.append(f"**Качество снимка:** {result['quality']}")
    if result.get("summary"):
        out += ["", "### Кратко", result["summary"]]
    findings = sorted(result.get("findings") or [], key=_tooth_sort_key)
    out += ["", "### Находки по зубам"]
    if findings:
        for f in findings:
            where = f"зуб {f['tooth']}" if f["tooth"].isdigit() else (f["tooth"] or "участок не указан")
            tail = f" (уверенность ИИ: {CERTAINTY[f['certainty']]})"
            out.append(f"- **{where}:** {f['finding']}{tail}")
    else:
        out.append("- ИИ не выделил находок по отдельным зубам. Это не значит, что их нет: "
                   "мелкий кариес и начальные изменения у верхушек ИИ часто пропускает.")
    if result.get("other_findings"):
        out += ["", "### Другие находки"]
        out += [f"- {t}" for t in result["other_findings"]]
    if result.get("recommendations"):
        out += ["", "### Что уточнить или дообследовать"]
        out += [f"- {t}" for t in result["recommendations"]]
    return "\n".join(out).strip()


def formula_suggestions(findings: list[dict]) -> dict[str, str]:
    """{зуб: код} для переноса в зубную формулу. Если у зуба несколько находок,
    берется самая важная по порядку: О, И, R, Pt, С, К, ИЗ, П. Находки с низкой
    уверенностью не предлагаются."""
    priority = ["О", "И", "R", "Pt", "С", "К", "ИЗ", "П"]
    best: dict[str, str] = {}
    for f in findings or []:
        code, tooth = f.get("code"), str(f.get("tooth") or "")
        if code not in FORMULA_CODES or not tooth.isdigit() or f.get("certainty") == "low":
            continue
        if int(tooth) not in VALID_TEETH:
            continue
        if tooth not in best or priority.index(code) < priority.index(best[tooth]):
            best[tooth] = code
    return dict(sorted(best.items(), key=lambda kv: int(kv[0])))


def findings_from_json(raw: str | None) -> list[dict]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [f for f in data if isinstance(f, dict)] if isinstance(data, list) else []


def title_of(xray_type: str | None, teeth: str | None) -> str:
    name = XRAY_TYPES.get(xray_type or "", "Рентген-снимок")
    if xray_type in (None, "", "auto", "other"):
        name = "Рентген-снимок"
    name = name.split(" (")[0]
    return f"{name} · {teeth.strip()[:40]}" if (teeth or "").strip() else name
