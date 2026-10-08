"""TypeSafe / Jev: fast typed judgments (reply sorting comes in the next step). Key handling for now."""
import re

from app.services import keys

KEY_NAME = "TYPESAFE_API_KEY"


class JevError(Exception):
    """Shown to the user as-is."""


def api_key() -> str:
    return keys.get(KEY_NAME)


def masked_key() -> str:
    return keys.masked(KEY_NAME)


def save_api_key(key: str, env_file=None) -> None:
    key = key.strip()
    if not re.fullmatch(r"\S{20,300}", key):
        raise JevError("That doesn't look like a TypeSafe API key. Copy it again from console.typesafe.ai/keys.")
    keys.save(KEY_NAME, key, env_file)


def check_key(transport=None) -> None:
    """Free check: lists the available models (no question is asked, nothing is billed).
    transport: tests pass a fake network."""
    import typesafe_sdk
    if not api_key():
        raise JevError("Add a key first.")
    try:
        with typesafe_sdk.TypeSafeClient(api_key=api_key(), retry=typesafe_sdk.RetryPolicy(max_retries=0),
                                         timeout=20, transport=transport) as client:
            client.models.list()
    except typesafe_sdk.TypeSafeAuthenticationError:
        raise JevError("TypeSafe rejected the key — check you copied it completely.")
    except typesafe_sdk.TypeSafeAPIConnectionError:
        raise JevError("Can't reach TypeSafe. Check your internet connection.")
    except typesafe_sdk.TypeSafeError as e:
        raise JevError(f"TypeSafe had a problem checking the key ({type(e).__name__}).")
