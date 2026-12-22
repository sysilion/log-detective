"""Runtime configuration, read from environment variables.

Every setting has a safe local default so `logdet` works offline (hash
embeddings + local vector store + heuristic report). On a Sprite, the Pinecone
and Ollama Cloud connectors are auto-discovered through the Sprites API gateway.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SPRITES_GATEWAY_LIST = "https://api.sprites.dev/v1/gateway/list"
DEFAULT_AUTH_FILE = "~/.config/logdet/auth.json"


def env(name: str, default: str = "") -> str:
    """One environment variable, stripped; `default` when unset."""
    return os.environ.get(name, default).strip()


def auth_file_path() -> str:
    return os.path.expanduser(env("LOGDET_AUTH_FILE") or DEFAULT_AUTH_FILE)


def auth_entry(provider: str) -> dict:
    """One provider's entry from the shared auth file (read-only, never logged); {} when absent.

    Format: {"<provider>": {"type": "api", "key": "..."}, ...}. Only used for local direct-API
    mode; on a Sprite the connectors inject credentials through the gateway.
    """
    try:
        with open(auth_file_path()) as fh:
            entry = json.load(fh).get(provider) or {}
    except (OSError, ValueError):
        return {}
    return entry if isinstance(entry, dict) else {}


def auth_key(provider: str) -> str:
    """The `key` of one provider's auth-file entry, or ""."""
    return str(auth_entry(provider).get("key") or "").strip()


def key_sources() -> dict[str, str]:
    """Where each API key and webhook URL comes from: the variable name or "auth file", never the value.
    (Webhooks in the [alerts] table of the watch config are not listed.)"""
    out = {}
    for name, provider, *names in (
            ("pinecone", "pinecone", "PINECONE_API_KEY"), ("gemini", "google", "GEMINI_API_KEY"),
            ("ollama", "ollama", "OLLAMA_API_KEY"),
            ("elasticsearch", "elasticsearch", "LOGDET_ES_API_KEY", "LOGDET_ES_USER"),
            ("slack", "slack", "LOGDET_SLACK_WEBHOOK"), ("discord", "discord", "LOGDET_DISCORD_WEBHOOK"),
            ("webhook", "webhook", "LOGDET_ALERT_WEBHOOK")):
        var = next((v for v in names if env(v)), "")
        if var or auth_key(provider) or (name == "elasticsearch" and auth_entry(provider).get("user")):
            out[name] = var or "auth file"
    return out


def local_tz_name() -> str:
    tz = env("LOGDET_TZ") or env("TZ")
    if tz:
        return tz
    try:  # macOS / most Linux distros
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


@dataclass
class Config:
    home: Path = field(default_factory=lambda: Path(env("LOGDET_HOME", ".logdet")))
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo(local_tz_name()))

    # chunking
    window_seconds: int = field(default_factory=lambda: int(env("LOGDET_WINDOW", "120")))

    # continuous ingestion
    flush_seconds: float = field(default_factory=lambda: float(env("LOGDET_FLUSH_SECONDS", "30")))
    # HTTP push ingest (POST /api/ingest) is disabled unless a token is set; never set it on the public demo
    ingest_token: str = field(default_factory=lambda: env("LOGDET_INGEST_TOKEN"))
    ingest_max_bytes: int = field(default_factory=lambda: int(env("LOGDET_INGEST_MAX_BYTES", "1000000")))
    ingest_per_minute: int = field(default_factory=lambda: int(env("LOGDET_INGEST_PER_MINUTE", "120")))
    # token for external schedulers to trigger one watch / pull cycle (POST /api/run/...); disabled when unset
    trigger_token: str = field(default_factory=lambda: env("LOGDET_TRIGGER_TOKEN"))

    # data retention: events, chunks and vectors whose window ended before now - N days are pruned (0 = forever)
    retention_days: float = field(default_factory=lambda: float(env("LOGDET_RETENTION_DAYS", "30")))

    # vector store: auto | pinecone | local
    vector: str = field(default_factory=lambda: env("LOGDET_VECTOR", "auto"))
    pinecone_index: str = field(default_factory=lambda: env("LOGDET_PINECONE_INDEX", "log-detective"))
    pinecone_namespace: str = field(default_factory=lambda: env("LOGDET_PINECONE_NAMESPACE", "logs"))
    pinecone_gateway: str = field(default_factory=lambda: env("LOGDET_PINECONE_GATEWAY"))
    pinecone_api_key: str = field(default_factory=lambda: env("PINECONE_API_KEY") or auth_key("pinecone"))

    # embeddings: hash | pinecone | ollama
    embed: str = field(default_factory=lambda: env("LOGDET_EMBED", "hash"))
    embed_dim: int = field(default_factory=lambda: int(env("LOGDET_EMBED_DIM", "384")))
    pinecone_embed_model: str = field(
        default_factory=lambda: env("LOGDET_PINECONE_EMBED_MODEL", "multilingual-e5-large"))
    ollama_embed_model: str = field(default_factory=lambda: env("LOGDET_OLLAMA_EMBED_MODEL", "nomic-embed-text"))

    # LLM: auto | gemini | ollama (Ollama Cloud, then local server) | ollama-local | none
    gemini_gateway: str = field(default_factory=lambda: env("LOGDET_GEMINI_GATEWAY"))
    gemini_api_key: str = field(default_factory=lambda: env("GEMINI_API_KEY") or auth_key("google"))
    gemini_model: str = field(default_factory=lambda: env("LOGDET_GEMINI_MODEL"))
    llm: str = field(default_factory=lambda: env("LOGDET_LLM", "auto"))
    model: str = field(default_factory=lambda: env("LOGDET_MODEL"))
    ollama_host: str = field(default_factory=lambda: env("OLLAMA_HOST", "http://127.0.0.1:11434"))
    ollama_gateway: str = field(default_factory=lambda: env("LOGDET_OLLAMA_GATEWAY"))
    ollama_api_key: str = field(default_factory=lambda: env("OLLAMA_API_KEY") or auth_key("ollama"))

    # pinned "current time" for demos (ISO 8601), so "yesterday 3am" keeps pointing at the sample incident
    now_override: str = field(default_factory=lambda: env("LOGDET_NOW"))

    # gateway discovery (only meaningful inside a Sprite)
    discover: bool = field(default_factory=lambda: env("LOGDET_DISCOVER", "auto") != "0")

    # public /api/ask quota guard
    ask_per_ip_per_hour: int = field(default_factory=lambda: int(env("LOGDET_ASK_PER_IP_PER_HOUR", "20")))
    ask_daily_budget: int = field(default_factory=lambda: int(env("LOGDET_ASK_DAILY_BUDGET", "300")))

    @property
    def db_path(self) -> Path:
        return self.home / "logdet.sqlite3"

    def ensure_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)

    def now(self) -> datetime:
        """Current time in `tz`: the pinned LOGDET_NOW when set, else the wall clock."""
        return parse_now(self.now_override, self.tz) or datetime.now(self.tz)


def parse_now(value: str | None, tz: ZoneInfo) -> datetime | None:
    """Parse an ISO 8601 'current time' override; naive values are taken in `tz`. Empty -> None."""
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def retention_cutoff(now_ts: float, days: float) -> float | None:
    """Epoch cutoff for retention: data whose window ended before it is expired. None = keep forever."""
    if days < 0:
        raise ValueError("retention days must be >= 0")
    return None if days == 0 else now_ts - days * 86400


def in_sprite() -> bool:
    return os.path.isdir("/.sprite") or bool(env("SPRITE_NAME"))
