"""App-wide settings. Values can be overridden with environment variables or a .env file."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = BASE_DIR / "data"
DB_URL = os.environ.get("COLDOUT_DB_URL") or f"sqlite:///{(DATA_DIR / 'coldout.db').as_posix()}"
SETTINGS_FILE = Path(os.environ.get("COLDOUT_SETTINGS_FILE") or DATA_DIR / "settings.json")

HOST = "127.0.0.1"
PORT = int(os.environ.get("COLDOUT_PORT", "8420"))

DEFAULT_MODEL = "claude-sonnet-5-5"
MODEL_CHOICES = [
    ("claude-sonnet-5-5", "Sonnet 5.5 — balanced (~$0.02 / email)"),
    ("claude-opus-5-5", "Opus 5.5 — best writing (~$0.04 / email)"),
    ("claude-haiku-4-5", "Haiku 4.5 — cheapest (~$0.01 / email)"),
]

STAGE_COLORS = ["slate", "blue", "violet", "amber", "green", "red", "teal", "pink"]
