"""API keys live in Coldout's .env file (git-ignored), never in settings.json or the database."""
import os

from app.config import ENV_FILE


def get(name: str) -> str:
    return os.environ.get(name, "").strip()


def masked(name: str) -> str:
    key = get(name)
    return f"{key[:7]}…{key[-4:]}" if len(key) > 12 else ""


def save(name: str, value: str, env_file=None) -> None:
    """Write NAME=value to .env (replacing an older line) and use it immediately."""
    env_file = env_file or ENV_FILE
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    lines = [line for line in lines if not line.strip().startswith(f"{name}=")]
    lines.append(f"{name}={value}")
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ[name] = value
