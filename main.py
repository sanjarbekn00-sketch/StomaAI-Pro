"""Точка входа для Streamlit Cloud, если приложение запускается как main.py.

Весь код приложения находится в app.py. Ключ API здесь больше не хранится:
он задается в Settings → Secrets (GEMINI_API_KEY).
"""
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("app.py")), run_name="__main__")
