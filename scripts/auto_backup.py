"""Ежедневная автокопия базы (запускается в GitHub Actions).

Нужны два секрета репозитория: DATABASE_URL (та же ссылка, что в Streamlit)
и BACKUP_PASSWORD (пароль архива). Если их нет, скрипт ничего не делает.
Результат: зашифрованный ZIP того же формата, что кнопка «Скачать копию»
в приложении. Его можно восстановить на вкладке «♻️ Восстановить».
"""
import os
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2  # noqa: E402

import backup_core  # noqa: E402


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "backup.zip")
    url = os.environ.get("DATABASE_URL", "").strip()
    password = os.environ.get("BACKUP_PASSWORD", "")
    if not url or not password:
        print("::notice::Автокопия не настроена: добавьте секреты DATABASE_URL и "
              "BACKUP_PASSWORD в Settings → Secrets and variables → Actions.")
        return 0
    if len(password) < backup_core.MIN_BACKUP_PASSWORD:
        print(f"::error::BACKUP_PASSWORD короче {backup_core.MIN_BACKUP_PASSWORD} символов.")
        return 1
    extra = {} if "sslmode=" in url else {"sslmode": "require"}
    try:
        conn = psycopg2.connect(url, connect_timeout=20, **extra)
    except Exception as e:  # noqa: BLE001
        # Текст ошибки может содержать адрес базы, поэтому печатаем только тип
        print(f"::error::Не удалось подключиться к базе: {type(e).__name__}")
        return 1
    with closing(conn):
        data, counts = backup_core.build_backup(conn, True, password, "автокопия GitHub")
    out.write_bytes(data)
    print(f"Готово: {len(data) / 1024:.0f} КБ, " +
          ", ".join(f"{t}: {n}" for t, n in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
