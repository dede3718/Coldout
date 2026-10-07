"""Short-lived undo tokens for pipeline actions (single local user, so memory is enough).

An action stores snapshots of what it changed; undoing restores them exactly. Tokens expire after
10 minutes and disappear on restart — undo is meant for "oops, not that one", not for history.
"""
import secrets
import time

TTL_SECONDS = 600
_MAX_TOKENS = 200
_store: dict[str, tuple[float, str, list[dict]]] = {}


def register(kind: str, snapshots: list[dict]) -> str:
    now = time.monotonic()
    for token, (created, _, _) in list(_store.items()):
        if now - created > TTL_SECONDS:
            del _store[token]
    while len(_store) >= _MAX_TOKENS:
        _store.pop(next(iter(_store)))
    token = secrets.token_hex(12)
    _store[token] = (now, kind, snapshots)
    return token


def pop(token: str) -> tuple[str, list[dict]] | None:
    entry = _store.pop(token, None)
    if entry is None or time.monotonic() - entry[0] > TTL_SECONDS:
        return None
    return entry[1], entry[2]
