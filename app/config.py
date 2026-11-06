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
    ("claude-sonnet-5-5", "Sonnet 5.5 — balanced (~$0.015 / email)"),
    ("claude-opus-5-5", "Opus 5.5 — best writing (~$0.03 / email)"),
    ("claude-haiku-5-5", "Haiku 5.5 — cheapest (~$0.001 / email)"),
]
# USD per million tokens (input, output). Thinking tokens are billed as output.
MODEL_PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-haiku-5-5": (0.10, 0.50),
}
# Haiku 5.5 has no server-side refusal fallback; the others use fallbacks="default".
MODELS_WITH_FALLBACK = {"claude-sonnet-5-5", "claude-opus-5-5"}
ENV_FILE = BASE_DIR / ".env"

STAGE_COLORS = ["slate", "blue", "violet", "amber", "green", "red", "teal", "pink"]

# Coldout only answers requests addressed to this PC. A website can't reach it by pointing its own domain
# name at 127.0.0.1 ("DNS rebinding"), because the browser then sends that domain name as the Host.
TRUSTED_HOSTS = {"127.0.0.1", "localhost", "[::1]"}

# How closely drafts follow the campaign's example emails (slider under "Example emails").
EXAMPLE_FIDELITY_LABELS = {
    1: "Rigid: uses your example word for word and only fills in the [brackets], e.g. [first name], [company].",
    2: "Close: keeps your sentences, fills in the [brackets] and may adapt a phrase or two to the person.",
    3: "Balanced: same structure and points in the same order, freely rephrased.",
    4: "Style only: same tone, length and structure, but a new email (the default).",
    5: "Flexible: understands what your example wants to achieve and writes it fresh.",
}
