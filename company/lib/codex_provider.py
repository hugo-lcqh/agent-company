"""Pass only Huynh Hảo's local provider to isolated Codex workers."""
import json
import sqlite3
import tomllib
from contextlib import closing
from pathlib import Path

PROVIDER = "huynhhao-server"
ENDPOINT = "http://127.0.0.1:8787/backend-api/codex"


def overrides(home: Path) -> list[str]:
    config = home / "config.toml"
    try:
        with config.open("rb") as stream:
            provider = tomllib.load(stream)["model_providers"][PROVIDER]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"Cannot load {PROVIDER} from {config} ({type(exc).__name__})") from None

    # Only the connector configured on this machine may receive authenticated requests.
    if not isinstance(provider, dict) or provider.get("base_url") != ENDPOINT:
        raise ValueError(f"{PROVIDER} must point to {ENDPOINT} in {config}")
    if provider.get("wire_api") != "responses" or provider.get("requires_openai_auth") is not True:
        raise ValueError(f"Unsupported {PROVIDER} configuration in {config}. Check Huynh Hảo.")

    settings = {
        "name": PROVIDER,
        "base_url": ENDPOINT,
        "wire_api": "responses",
        "requires_openai_auth": True,
        "supports_websockets": False,
    }
    if "stream_idle_timeout_ms" in provider:
        timeout = provider["stream_idle_timeout_ms"]
        if type(timeout) is not int or timeout <= 0:
            raise ValueError(f"Invalid {PROVIDER} stream_idle_timeout_ms in {config}")
        settings["stream_idle_timeout_ms"] = timeout

    # --ignore-user-config excludes the provider too. Recreate just its allowlisted fields.
    args = ["-c", f'model_provider="{PROVIDER}"', "-c", f'openai_base_url="{ENDPOINT}"']
    for key, value in settings.items():
        args.extend(["-c", f"model_providers.{PROVIDER}.{key}={json.dumps(value)}"])
    return args


def dispatcher_provider(home: Path, thread_id: str | None) -> str | None:
    """Old desktop chats retain their original provider across config changes."""
    if not thread_id:
        return None
    state = home / "state_5.sqlite"
    if not state.is_file() or state.is_symlink():
        return None
    try:
        with closing(sqlite3.connect(state.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            row = db.execute("SELECT model_provider FROM threads WHERE id = ?", (thread_id,)).fetchone()
    except (sqlite3.Error, OSError):
        # The desktop index is optional and may change format. Never infer a match from config.toml.
        return None
    return row[0] if row and isinstance(row[0], str) else None
