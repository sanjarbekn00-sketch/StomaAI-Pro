"""Напоминания в Telegram (запускается в GitHub Actions каждые 10 минут).

Нужны два секрета репозитория: DATABASE_URL (та же ссылка, что в Streamlit)
и TELEGRAM_BOT_TOKEN (токен бота от @BotFather). Если их нет, скрипт ничего
не делает. Что делает за один запуск:
  1. читает новые сообщения боту (пациенты подключаются, /stop, «Мои записи»);
  2. отправляет подтверждения, напоминания за день и за 2 часа, сообщения
     об отмене и приглашения на профосмотр.
В лог печатаются только числа: у публичного репозитория лог видят все.
"""
import os
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2  # noqa: E402

import telegram_core as tg  # noqa: E402


def main() -> int:
    url = os.environ.get("DATABASE_URL", "").strip()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not url or not token:
        print("::notice::Напоминания не настроены: добавьте секреты DATABASE_URL и "
              "TELEGRAM_BOT_TOKEN в Settings → Secrets and variables → Actions.")
        return 0
    extra = {} if "sslmode=" in url else {"sslmode": "require"}
    try:
        conn = psycopg2.connect(url, connect_timeout=20, **extra)
    except Exception as e:  # noqa: BLE001
        # Текст ошибки может содержать адрес базы, поэтому печатаем только тип
        print(f"::error::Не удалось подключиться к базе: {type(e).__name__}")
        return 1
    with closing(conn):
        if not tg.ensure_schema(conn, True):
            print("::notice::В базе еще нет таблиц: сначала откройте приложение.")
            return 0
        try:
            n = tg.process_updates(conn, True, token)
        except tg.TelegramError as e:
            if e.code == 401:
                print("::error::Telegram не принял TELEGRAM_BOT_TOKEN: проверьте токен.")
                return 1
            if e.code == 409:
                print("::error::У бота включен webhook или его читает другая программа.")
                return 1
            print(f"::warning::Не удалось прочитать сообщения бота ({e.code or 'нет связи'}).")
            n = 0
        stats = tg.send_due(conn, True, token)
    print(f"Сообщений боту: {'читает приложение' if n is None else n}. "
          f"Отправлено: {stats['sent']}, не нужно: {stats['skipped']}, "
          f"бот заблокирован: {stats['blocked']}, ошибок: {stats['errors']}.")
    return 1 if stats["errors"] and not stats["sent"] else 0


if __name__ == "__main__":
    sys.exit(main())
