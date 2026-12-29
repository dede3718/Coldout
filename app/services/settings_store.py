"""Small per-machine settings in data/settings.json, one section per feature.

Secrets (the Anthropic API key) are NOT stored here — they live in .env, which is git-ignored.
"""
import json
import threading
import time

from app.config import SETTINGS_FILE

# Tests and previews point this elsewhere (see tests/conftest.py and COLDOUT_SETTINGS_FILE).
PATH = SETTINGS_FILE

# The Outlook sync thread and the pages use this file at the same time. Windows refuses to replace a file
# that is being read, and two savers would undo each other's change: one at a time.
_lock = threading.RLock()
RETRIES = 20  # x 50 ms: another program (antivirus, backup) may hold the file for a moment


def _patiently(action):
    for attempt in range(RETRIES):
        try:
            return action()
        except PermissionError:
            if attempt == RETRIES - 1:
                raise
            time.sleep(0.05)


def _read_all(keep_damaged: bool = False) -> dict:
    """keep_damaged: about to save, so first move an unreadable file aside instead of overwriting it."""
    try:
        text = _patiently(lambda: PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        if keep_damaged:
            _patiently(lambda: PATH.replace(PATH.with_name(f"{PATH.stem}.damaged-{time.time_ns()}.json")))
        return {}


def load(section: str, defaults: dict) -> dict:
    with _lock:
        return {**defaults, **_read_all().get(section, {})}


def save(section: str, values: dict, defaults: dict) -> dict:
    return change(section, lambda current: {**defaults, **current, **values})


def change(section: str, edit) -> dict:
    """Replace a section by edit(what it is now), without anyone else saving in between."""
    with _lock:
        everything = _read_all(keep_damaged=True)
        current = edit(everything.get(section, {}))
        everything[section] = current
        PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(everything, indent=2), encoding="utf-8")
        _patiently(lambda: tmp.replace(PATH))  # atomic: never leaves a half-written file
        return current
