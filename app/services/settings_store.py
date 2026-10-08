"""Small per-machine settings in data/settings.json, one section per feature.

Secrets (the Anthropic API key) are NOT stored here — they live in .env, which is git-ignored.
"""
import json

from app.config import SETTINGS_FILE

# Tests and previews point this elsewhere (see tests/conftest.py and COLDOUT_SETTINGS_FILE).
PATH = SETTINGS_FILE


def _read_all() -> dict:
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def load(section: str, defaults: dict) -> dict:
    return {**defaults, **_read_all().get(section, {})}


def save(section: str, values: dict, defaults: dict) -> dict:
    everything = _read_all()
    current = {**defaults, **everything.get(section, {}), **values}
    everything[section] = current
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(everything, indent=2), encoding="utf-8")
    tmp.replace(PATH)  # atomic: never leaves a half-written file
    return current
