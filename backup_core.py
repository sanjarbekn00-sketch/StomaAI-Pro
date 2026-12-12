"""Резервные копии базы StomaAI PRO: выгрузка в ZIP с паролем и восстановление.

Модуль не зависит от Streamlit: его использует и приложение (app.py),
и ежедневная автокопия в GitHub Actions (scripts/auto_backup.py).

Формат копии: ZIP-архив, зашифрованный AES-256 (открывается 7-Zip или WinRAR
по паролю). Внутри manifest.json и по одному JSON-файлу на таблицу.
"""
from __future__ import annotations

import io
import json
from datetime import datetime, timezone

import pyzipper

FORMAT = "stomaai-backup"
FORMAT_VERSION = 1
# Порядок важен только для удобства чтения: внешних ключей в базе нет
TABLES = ("doctors", "patient_cards", "patients", "visit_chat", "clinic_settings",
          "doctor_schedule", "appointments", "price_list", "treatment_plans", "plan_items",
          "payments", "payme_transactions", "xray_studies", "audit_log")
# Журнал действий при восстановлении не перезаписывается: он должен показывать,
# что происходило на самом деле, в том числе само восстановление.
RESTORE_TABLES = tuple(t for t in TABLES if t != "audit_log")
MIN_BACKUP_PASSWORD = 8


class BackupError(Exception):
    """Понятная ошибка для показа пользователю."""


def _columns(cur, table: str, is_pg: bool) -> list[str]:
    if is_pg:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "ORDER BY ordinal_position",
            (table,),
        )
        return [r[0] for r in cur.fetchall()]
    cur.execute(f"PRAGMA table_info({table})")
    return [r[1] for r in cur.fetchall()]


def dump_tables(conn, is_pg: bool) -> dict[str, dict]:
    """Все строки всех таблиц: {таблица: {"columns": [...], "rows": [[...], ...]}}."""
    data: dict[str, dict] = {}
    cur = conn.cursor()
    try:
        for table in TABLES:
            cols = _columns(cur, table, is_pg)
            if not cols:
                continue  # таблицы еще нет (например, старая база)
            order = " ORDER BY id" if "id" in cols else ""
            cur.execute(f"SELECT {', '.join(cols)} FROM {table}{order}")
            data[table] = {"columns": cols, "rows": [list(r) for r in cur.fetchall()]}
    finally:
        cur.close()
    return data


def build_backup(conn, is_pg: bool, password: str, created_by: str = "") -> tuple[bytes, dict]:
    """ZIP с паролем и сводка {таблица: число строк}."""
    if len(password or "") < MIN_BACKUP_PASSWORD:
        raise BackupError(f"Пароль для копии должен быть не короче {MIN_BACKUP_PASSWORD} символов")
    data = dump_tables(conn, is_pg)
    counts = {t: len(v["rows"]) for t, v in data.items()}
    manifest = {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "created_by": created_by,
        "database": "postgres" if is_pg else "sqlite",
        "counts": counts,
    }
    buf = io.BytesIO()
    with pyzipper.AESZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED,
                             encryption=pyzipper.WZ_AES) as zf:
        zf.setpassword(password.encode("utf-8"))
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for table, payload in data.items():
            zf.writestr(f"{table}.json", json.dumps(payload, ensure_ascii=False, default=str))
    return buf.getvalue(), counts


def read_backup(raw: bytes, password: str) -> tuple[dict, dict[str, dict]]:
    """Проверяет архив и возвращает (manifest, данные таблиц)."""
    try:
        zf = pyzipper.AESZipFile(io.BytesIO(raw))
    except Exception as e:  # noqa: BLE001
        raise BackupError("Это не ZIP-архив резервной копии StomaAI.") from e
    with zf:
        zf.setpassword((password or "").encode("utf-8"))
        names = set(zf.namelist())
        if "manifest.json" not in names:
            raise BackupError("В архиве нет manifest.json: это не копия StomaAI.")
        try:
            manifest = json.loads(zf.read("manifest.json"))
        except RuntimeError as e:
            raise BackupError("Неверный пароль от копии.") from e
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            if "password" in msg or "bad" in msg:
                raise BackupError("Неверный пароль от копии.") from e
            raise BackupError("Архив поврежден.") from e
        if manifest.get("format") != FORMAT:
            raise BackupError("Это не копия StomaAI.")
        if int(manifest.get("version", 0)) > FORMAT_VERSION:
            raise BackupError("Копия сделана более новой версией приложения. Обновите приложение.")
        data: dict[str, dict] = {}
        for table in TABLES:
            name = f"{table}.json"
            if name not in names:
                continue
            payload = json.loads(zf.read(name))
            if not isinstance(payload.get("columns"), list) or not isinstance(payload.get("rows"), list):
                raise BackupError(f"Файл {name} в архиве поврежден.")
            data[table] = payload
    if "doctors" not in data or not data["doctors"]["rows"]:
        raise BackupError("В копии нет ни одной учетной записи врача: восстановление отменено.")
    return manifest, data


def restore_tables(conn, is_pg: bool, data: dict[str, dict]) -> dict[str, int]:
    """Заменяет содержимое таблиц данными из копии одной транзакцией.

    Если что-то пошло не так, база остается как была. Журнал действий не трогаем.
    Колонки, которых нет в текущей базе, пропускаются.
    """
    ph = "%s" if is_pg else "?"
    restored: dict[str, int] = {}
    cur = conn.cursor()
    try:
        for table in RESTORE_TABLES:
            current = _columns(cur, table, is_pg)
            if not current:
                continue
            cur.execute(f"DELETE FROM {table}")
            payload = data.get(table)
            if not payload:
                restored[table] = 0
                continue
            src_cols = payload["columns"]
            keep = [i for i, c in enumerate(src_cols) if c in current]
            cols = [src_cols[i] for i in keep]
            rows = [tuple(r[i] for i in keep) for r in payload["rows"]]
            if rows and cols:
                cur.executemany(
                    f"INSERT INTO {table} ({', '.join(cols)}) "
                    f"VALUES ({', '.join([ph] * len(cols))})",
                    rows,
                )
            restored[table] = len(rows)
            # Счетчик id продолжаем после самого большого восстановленного номера
            if is_pg and "id" in current:
                cur.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM {table}"
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
    return restored
