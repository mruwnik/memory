import logging
import os
import pathlib
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlsplit

from dotenv import load_dotenv

from memory.common.crypto import derive_transfer_token_secret
from memory.common.modules import RETIRED_MODULES, module_config_errors

load_dotenv()

logger = logging.getLogger(__name__)

# Application name - used for MCP server, queues, Discord channels, etc.
APP_NAME = os.getenv("APP_NAME", "memory")


def boolean_env(key: str, default: bool = False) -> bool:
    if key not in os.environ:
        return default
    return os.getenv(key, "0").lower() in ("1", "true", "yes")


def optional_boolean_env(key: str) -> bool | None:
    """None when the env leaves `key` unset, so an instance setting can supply it."""
    return boolean_env(key) if key in os.environ else None


def optional_int_env(key: str) -> int | None:
    """None when the env leaves `key` unset, so an instance setting can supply it."""
    return int(os.environ[key]) if key in os.environ else None


def secret_env(key: str, default: str = "") -> str:
    """Read a secret from a file (KEY_FILE) or env var (KEY), with file taking priority."""
    if file_path := os.getenv(f"{key}_FILE"):
        return pathlib.Path(file_path).read_text().strip()
    return os.getenv(key, default)


# Always permitted, whatever the operator configures (see build_redirect_allowlist).
# Loopback: RFC 8252 native-app clients (Claude Code/Desktop, Cursor,
# mcp-inspector) bind an ephemeral localhost port for the OAuth redirect, so the
# port is unknowable at config time and the matcher relaxes loopback to
# (scheme, host). The rest are the hosted chat apps' documented connector
# callbacks, matched by exact path because those hosts also serve pages their
# users publish; a trailing ``/*`` stands for one opaque path segment.
OAUTH_REDIRECT_DEFAULTS = [
    "http://localhost",
    "http://127.0.0.1",
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
]


def build_redirect_allowlist(env_value: str, server_url: str = "") -> list[str]:
    """Layer operator-configured redirect origins on top of the defaults.

    Configured entries are *added* to the defaults, never replace them — this
    matches the "expand the default allowlist" contract documented in
    SimpleOAuthProvider.register_client. A ``*`` anywhere in the config is the
    disable-all escape hatch: it short-circuits to ``["*"]`` regardless of any
    other entries, so loopback can only be forbidden via ``*``, never by an
    innocent web-origin config that would otherwise lock out every native-app
    client. Order is preserved and duplicates collapsed so an operator who also
    lists localhost doesn't get a repeated entry. The server's own origin is
    always allowed too, since the web UI registers its own client there.
    """
    configured = [p.strip() for p in env_value.split(",") if p.strip()]
    if "*" in configured:
        return ["*"]
    parts = urlsplit(server_url)
    own_origin = [f"{parts.scheme}://{parts.netloc}"] if parts.netloc else []
    return list(dict.fromkeys(OAUTH_REDIRECT_DEFAULTS + configured + own_origin))


# Database settings
DB_USER = os.getenv("DB_USER", "kb")
DB_PASSWORD = secret_env("POSTGRES_PASSWORD") or secret_env("DB_PASSWORD", "kb")

DB_HOST = os.getenv("DB_HOST", "postgres")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_NAME = os.getenv("DB_NAME", "kb")


def make_db_url(
    user=DB_USER, password=DB_PASSWORD, host=DB_HOST, port=DB_PORT, db=DB_NAME
):
    return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{db}"


DB_URL = os.getenv("DATABASE_URL", make_db_url())

# Redis settings
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = os.getenv("REDIS_PORT", "6379")
REDIS_DB = os.getenv("REDIS_DB", "0")
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD") or None  # Treat empty string as None
if REDIS_PASSWORD:
    REDIS_URL = f"redis://:{quote(REDIS_PASSWORD, safe='')}@{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"
else:
    REDIS_URL = f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}"

# Broker settings
CELERY_QUEUE_PREFIX = os.getenv("CELERY_QUEUE_PREFIX", APP_NAME)
# The prefix docker/workers/entry.sh listens on; tasks are routed with
# CELERY_QUEUE_PREFIX, so the two must agree.
QUEUE_PREFIX = os.getenv("QUEUE_PREFIX", "")
CELERY_BROKER_TYPE = os.getenv("CELERY_BROKER_TYPE", "redis").lower()
CELERY_BROKER_USER = os.getenv("CELERY_BROKER_USER", "")
CELERY_BROKER_PASSWORD = os.getenv("CELERY_BROKER_PASSWORD", REDIS_PASSWORD)

CELERY_BROKER_HOST = os.getenv("CELERY_BROKER_HOST", "") or f"{REDIS_HOST}:{REDIS_PORT}"
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", f"db+{DB_URL}")

# File storage settings
FILE_STORAGE_DIR = pathlib.Path(os.getenv("FILE_STORAGE_DIR", "/tmp/memory_files"))
EBOOK_STORAGE_DIR = pathlib.Path(
    os.getenv("EBOOK_STORAGE_DIR", FILE_STORAGE_DIR / "ebooks")
)
EMAIL_STORAGE_DIR = pathlib.Path(
    os.getenv("EMAIL_STORAGE_DIR", FILE_STORAGE_DIR / "emails")
)
# Raw emails are spooled here at enqueue time so only the file path — not the
# multi-hundred-KB RFC822 body with attachments inline as base64 — travels
# through the Celery broker. The worker reads the file and deletes it. This is
# transient handoff storage, so it is created but deliberately excluded from
# the backup set.
EMAIL_SPOOL_DIR = pathlib.Path(
    os.getenv("EMAIL_SPOOL_DIR", FILE_STORAGE_DIR / "email_spool")
)
CHUNK_STORAGE_DIR = pathlib.Path(
    os.getenv("CHUNK_STORAGE_DIR", FILE_STORAGE_DIR / "chunks")
)
COMIC_STORAGE_DIR = pathlib.Path(
    os.getenv("COMIC_STORAGE_DIR", FILE_STORAGE_DIR / "comics")
)
PHOTO_STORAGE_DIR = pathlib.Path(
    os.getenv("PHOTO_STORAGE_DIR", FILE_STORAGE_DIR / "photos")
)
WEBPAGE_STORAGE_DIR = pathlib.Path(
    os.getenv("WEBPAGE_STORAGE_DIR", FILE_STORAGE_DIR / "webpages")
)
NOTES_STORAGE_DIR = pathlib.Path(
    os.getenv("NOTES_STORAGE_DIR", FILE_STORAGE_DIR / "notes")
)
DISCORD_STORAGE_DIR = pathlib.Path(
    os.getenv("DISCORD_STORAGE_DIR", FILE_STORAGE_DIR / "discord")
)
SLACK_STORAGE_DIR = pathlib.Path(
    os.getenv("SLACK_STORAGE_DIR", FILE_STORAGE_DIR / "slack")
)
BEEPER_STORAGE_DIR = pathlib.Path(
    os.getenv("BEEPER_STORAGE_DIR", FILE_STORAGE_DIR / "beeper")
)
# A coding session's transcript file stops accepting events at this size.
MAX_SESSION_TRANSCRIPT_BYTES = int(os.getenv("MAX_SESSION_TRANSCRIPT_BYTES", 256 * 1024 * 1024))
SESSIONS_STORAGE_DIR = pathlib.Path(
    os.getenv("SESSIONS_STORAGE_DIR", FILE_STORAGE_DIR / "sessions")
)
REPORT_STORAGE_DIR = pathlib.Path(
    os.getenv("REPORT_STORAGE_DIR", FILE_STORAGE_DIR / "reports")
)
MISC_STORAGE_DIR = pathlib.Path(
    os.getenv("MISC_STORAGE_DIR", FILE_STORAGE_DIR / "misc")
)


@dataclass(frozen=True)
class StorageDir:
    path: pathlib.Path
    backed_up: bool = True
    # Backed up as an encrypted archive; only published content is synced in plain.
    private: bool = True


# Every storage dir, by its setting's name. A new dir is backed up encrypted
# unless it says otherwise.
STORAGE_DIRS = {
    "EBOOK_STORAGE_DIR": StorageDir(EBOOK_STORAGE_DIR, private=False),
    "EMAIL_STORAGE_DIR": StorageDir(EMAIL_STORAGE_DIR),
    "EMAIL_SPOOL_DIR": StorageDir(EMAIL_SPOOL_DIR, backed_up=False),
    # Derived data, regenerated from the items.
    "CHUNK_STORAGE_DIR": StorageDir(CHUNK_STORAGE_DIR, backed_up=False),
    "COMIC_STORAGE_DIR": StorageDir(COMIC_STORAGE_DIR, private=False),
    "PHOTO_STORAGE_DIR": StorageDir(PHOTO_STORAGE_DIR),
    "WEBPAGE_STORAGE_DIR": StorageDir(WEBPAGE_STORAGE_DIR, private=False),
    "NOTES_STORAGE_DIR": StorageDir(NOTES_STORAGE_DIR),
    "DISCORD_STORAGE_DIR": StorageDir(DISCORD_STORAGE_DIR),
    "SLACK_STORAGE_DIR": StorageDir(SLACK_STORAGE_DIR),
    "BEEPER_STORAGE_DIR": StorageDir(BEEPER_STORAGE_DIR),
    "SESSIONS_STORAGE_DIR": StorageDir(SESSIONS_STORAGE_DIR),
    "REPORT_STORAGE_DIR": StorageDir(REPORT_STORAGE_DIR),
    "MISC_STORAGE_DIR": StorageDir(MISC_STORAGE_DIR),
}
storage_dirs = [d.path for d in STORAGE_DIRS.values() if d.backed_up]
PRIVATE_DIRS = [d.path for d in STORAGE_DIRS.values() if d.backed_up and d.private]
all_storage_dirs = [d.path for d in STORAGE_DIRS.values()]

for dir in all_storage_dirs:
    dir.mkdir(parents=True, exist_ok=True)

# NOTES_STORAGE_DIR and REPORT_STORAGE_DIR must live under FILE_STORAGE_DIR:
# every Note/Report consumer (core_fetch_file, serve_file, paths.to_db_filename)
# stores filenames as FILE_STORAGE_DIR-relative. An env-var override that
# escaped FILE_STORAGE_DIR would silently break all those code paths.
for storage_dir in (NOTES_STORAGE_DIR, REPORT_STORAGE_DIR, MISC_STORAGE_DIR):
    if not storage_dir.resolve().is_relative_to(FILE_STORAGE_DIR.resolve()):
        raise RuntimeError(
            f"{storage_dir} must be inside FILE_STORAGE_DIR={FILE_STORAGE_DIR}"
        )

# Warn if using default /tmp storage - data will be lost on reboot
if str(FILE_STORAGE_DIR).startswith("/tmp"):
    logger.warning(
        f"FILE_STORAGE_DIR is set to '{FILE_STORAGE_DIR}' which is a temporary directory. "
        "Data stored here may be lost on system reboot. "
        "Set FILE_STORAGE_DIR environment variable to a persistent location for production use."
    )

# Maximum attachment size to store directly in the database (10MB)
MAX_INLINE_ATTACHMENT_SIZE = int(
    os.getenv("MAX_INLINE_ATTACHMENT_SIZE", 1 * 1024 * 1024)
)
# Larger email attachments are stored but not chunked or embedded (SKIPPED).
MAX_ATTACHMENT_EMBED_SIZE = int(
    os.getenv("MAX_ATTACHMENT_EMBED_SIZE", 20 * 1024 * 1024)
)
# Email PDF/docx attachments get page images for this many pages, text for all:
# each page image (1.45MB for Letter, up to 6MB) is held until the item is
# embedded, and a worker child has ~700MB.
MAX_ATTACHMENT_EMBED_PAGES = int(os.getenv("MAX_ATTACHMENT_EMBED_PAGES", 50))
# The same image-page cap for uploaded documents and PDF reports.
MAX_DOC_EMBED_PAGES = int(os.getenv("MAX_DOC_EMBED_PAGES", 50))
# Word documents (and other zipped office files) are measured before parsing,
# by inflating each entry: past these totals they are refused. Markup is the
# .xml/.rels entries, which pandoc and the Drive parser build in memory at
# many times their size; the total also counts embedded media.
MAX_OFFICE_MARKUP_BYTES = int(os.getenv("MAX_OFFICE_MARKUP_BYTES", 16 * 1024 * 1024))
MAX_OFFICE_INFLATED_BYTES = int(os.getenv("MAX_OFFICE_INFLATED_BYTES", 256 * 1024 * 1024))
MAX_OFFICE_ZIP_ENTRIES = int(os.getenv("MAX_OFFICE_ZIP_ENTRIES", 10_000))
# A pandoc run (DOCX to PDF through xelatex, or to plain text) is killed,
# with every process it started, after this many seconds.
PANDOC_TIMEOUT_SECONDS = float(os.getenv("PANDOC_TIMEOUT_SECONDS", 120))
# Data memory (RLIMIT_DATA) each process of a pandoc run (pandoc, xelatex, ...) may use; 0 for no limit.
PANDOC_MEMORY_LIMIT_BYTES = int(os.getenv("PANDOC_MEMORY_LIMIT_BYTES", 2 * 1024 * 1024 * 1024))
# Text chunks embedded per item on the server's Voyage key; past it, the first
# chunks and the item's summary are kept.
MAX_EMBEDDED_CHUNKS_PER_ITEM = int(os.getenv("MAX_EMBEDDED_CHUNKS_PER_ITEM", 500))
# PDFs with more pages are not chunked at all: every page's text is extracted
# and embedded on the server's Voyage key.
MAX_PDF_PAGES = int(os.getenv("MAX_PDF_PAGES", 2000))

# Qdrant settings
QDRANT_HOST = os.getenv("QDRANT_HOST", "qdrant")
QDRANT_PORT = int(os.getenv("QDRANT_PORT", "6333"))
QDRANT_GRPC_PORT = int(os.getenv("QDRANT_GRPC_PORT", "6334"))
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY", None)
QDRANT_PREFER_GRPC = boolean_env("QDRANT_PREFER_GRPC", False)
QDRANT_TIMEOUT = int(os.getenv("QDRANT_TIMEOUT", "60"))
# Search abandons a slow collection rather than wait; a short client timeout
# frees the thread holding the abandoned request.
QDRANT_SEARCH_TIMEOUT = int(os.getenv("QDRANT_SEARCH_TIMEOUT", "5"))


# Worker settings
# Intervals are in seconds
CHUNK_REINGEST_INTERVAL = int(os.getenv("CHUNK_REINGEST_INTERVAL", 60 * 60))
NOTES_SYNC_INTERVAL = optional_int_env("NOTES_SYNC_INTERVAL")
NOTES_SYNC_INTERVAL_RANGE = (60, 24 * 60 * 60)
# An access token for an https notes remote; else an admin saves one in the Notes tab.
NOTES_GIT_TOKEN = secret_env("NOTES_GIT_TOKEN")
SSH_PUBLIC_KEY_FILE = pathlib.Path(os.getenv("SSH_PUBLIC_KEY_FILE", "/run/secrets/ssh_public_key"))
# How often the "recent" access-control reconciliation sweep runs (the
# frequent backstop for the event-driven dispatch). The full sweep is daily.
ACCESS_CONTROL_RECONCILE_INTERVAL = int(
    os.getenv("ACCESS_CONTROL_RECONCILE_INTERVAL", 30 * 60)
)
TRANSCRIPTS_RESCAN_LOOKBACK_DAYS = int(
    os.getenv("TRANSCRIPTS_RESCAN_LOOKBACK_DAYS", 365)
)  # how far back a manual full rescan looks

# Metrics collection settings
METRICS_COLLECTION_INTERVAL = int(
    os.getenv("METRICS_COLLECTION_INTERVAL", 60)
)  # 60 seconds
METRICS_CLEANUP_HOUR = int(os.getenv("METRICS_CLEANUP_HOUR", 3))  # 3 AM

CHUNK_REINGEST_SINCE_MINUTES = int(os.getenv("CHUNK_REINGEST_SINCE_MINUTES", 60 * 24))

# Embedding settings
# Voyage powers both embeddings (embedding.py) and reranking (search/rerank.py).
# Read via secret_env so it can be supplied as a Docker secret (VOYAGE_API_KEY_FILE)
# instead of a plain env var. When empty, an admin can set it in the UI: read it
# through instance_settings, and pass it explicitly as api_key=.
VOYAGE_API_KEY = secret_env("VOYAGE_API_KEY")
TEXT_EMBEDDING_MODEL = os.getenv("TEXT_EMBEDDING_MODEL", "voyage-3-large")
MIXED_EMBEDDING_MODEL = os.getenv("MIXED_EMBEDDING_MODEL", "voyage-multimodal-3")

# VoyageAI max context window
EMBEDDING_MAX_TOKENS = int(os.getenv("EMBEDDING_MAX_TOKENS", 32000))
# Optimal chunk size for semantic search
DEFAULT_CHUNK_TOKENS = int(os.getenv("DEFAULT_CHUNK_TOKENS", 512))
OVERLAP_TOKENS = int(os.getenv("OVERLAP_TOKENS", 50))


# Agent runs
# Per-run cap for runs on a user's own provider key whose agent sets no max_cost_usd.
AGENT_DEFAULT_USER_KEY_RUN_COST_USD = Decimal(
    os.getenv("AGENT_DEFAULT_USER_KEY_RUN_COST_USD", "1.00")
)
# Daily cap per user provider key when neither the key nor the agent sets one.
AGENT_DEFAULT_USER_KEY_DAILY_COST_USD = Decimal(
    os.getenv("AGENT_DEFAULT_USER_KEY_DAILY_COST_USD", "20.00")
)
# Runs one definition (or a user's prebuilt agent) may start per rolling hour; a definition's
# max_runs_per_hour may only lower it. Also the default for a subscription's max_per_hour,
# which may set it higher, up to AGENT_MAX_DELIVERIES_PER_HOUR.
AGENT_MAX_RUNS_PER_HOUR = int(os.getenv("AGENT_MAX_RUNS_PER_HOUR", "60"))
# Most deliveries one subscription may make per rolling hour, whatever its max_per_hour says.
AGENT_MAX_DELIVERIES_PER_HOUR = int(os.getenv("AGENT_MAX_DELIVERIES_PER_HOUR", "3600"))
AGENT_MAX_SUBSCRIPTIONS_PER_USER = int(os.getenv("AGENT_MAX_SUBSCRIPTIONS_PER_USER", "20"))
AGENT_MAX_TIMEOUT_SEC = int(os.getenv("AGENT_MAX_TIMEOUT_SEC", "1800"))
AGENT_MAX_WAIT_SEC = int(os.getenv("AGENT_MAX_WAIT_SEC", "300"))
AGENT_LLM_TIMEOUT_SEC = float(os.getenv("AGENT_LLM_TIMEOUT_SEC", "600"))
AGENT_TOOL_RESULT_MAX_CHARS = int(os.getenv("AGENT_TOOL_RESULT_MAX_CHARS", "50000"))
AGENT_CONTEXT_TRIM_AT_TOKENS = int(os.getenv("AGENT_CONTEXT_TRIM_AT_TOKENS", "100000"))
AGENT_CONTEXT_TRIM_TO_TOKENS = int(os.getenv("AGENT_CONTEXT_TRIM_TO_TOKENS", "60000"))
AGENT_RUN_RETENTION_DAYS = int(os.getenv("AGENT_RUN_RETENTION_DAYS", "14"))
AGENT_MAX_SPAWN_DEPTH = int(os.getenv("AGENT_MAX_SPAWN_DEPTH", "2"))
# Runs placed on workers: how long a claim holds a run, and how often it may lapse.
AGENT_WORK_LEASE_DEFAULT_SEC = int(os.getenv("AGENT_WORK_LEASE_DEFAULT_SEC", "600"))
AGENT_WORK_LEASE_MIN_SEC = int(os.getenv("AGENT_WORK_LEASE_MIN_SEC", "30"))
AGENT_WORK_LEASE_MAX_SEC = int(os.getenv("AGENT_WORK_LEASE_MAX_SEC", "3600"))
AGENT_WORK_HOLD_MAX_SEC = int(os.getenv("AGENT_WORK_HOLD_MAX_SEC", "86400"))
AGENT_WORK_MAX_LAPSES = int(os.getenv("AGENT_WORK_MAX_LAPSES", "3"))
AGENT_WORK_MAX_RESULT_BYTES = int(os.getenv("AGENT_WORK_MAX_RESULT_BYTES", str(1024 * 1024)))


# External MCP servers (registered per user, called by agent runs)
MCP_MAX_SERVERS_PER_USER = int(os.getenv("MCP_MAX_SERVERS_PER_USER", "20"))
MCP_MAX_TOOLS_PER_SERVER = int(os.getenv("MCP_MAX_TOOLS_PER_SERVER", "200"))
MCP_MAX_TOOL_DESCRIPTION_CHARS = int(os.getenv("MCP_MAX_TOOL_DESCRIPTION_CHARS", "4000"))
MCP_MAX_TOOL_SCHEMA_BYTES = int(os.getenv("MCP_MAX_TOOL_SCHEMA_BYTES", "16384"))
MCP_MAX_RESPONSE_BYTES = int(os.getenv("MCP_MAX_RESPONSE_BYTES", str(10 * 1024 * 1024)))
MCP_CALL_TIMEOUT_SEC = float(os.getenv("MCP_CALL_TIMEOUT_SEC", "120"))
# Connecting and listing tools, as one deadline (a run holds a worker slot meanwhile).
MCP_CONNECT_TIMEOUT_SEC = float(os.getenv("MCP_CONNECT_TIMEOUT_SEC", "30"))
MCP_TOKEN_REFRESH_SKEW_SEC = int(os.getenv("MCP_TOKEN_REFRESH_SKEW_SEC", "300"))
MCP_OAUTH_STATE_TTL_SEC = int(os.getenv("MCP_OAUTH_STATE_TTL_SEC", "600"))
# Registrations, authorizations and refreshes per user: each one dials out.
MCP_SERVER_CHANGES_PER_HOUR = int(os.getenv("MCP_SERVER_CHANGES_PER_HOUR", "30"))
# Comma-separated CIDRs external MCP servers may never reach, on top of the
# always-blocked loopback, link-local, container pools and the stack's own hosts.
MCP_BLOCKED_NETWORKS = os.getenv("MCP_BLOCKED_NETWORKS", "")
# Set in the container images: also block every network this container is
# attached to, failing closed if the route table can't be read.
MCP_BLOCK_CONTAINER_NETWORKS = boolean_env("MCP_BLOCK_CONTAINER_NETWORKS", False)
# IMAP/SMTP may reach SERVER_URL's host on mail ports, for a mail server on the
# same box. Off by default: such a server may trust local connections, and any
# user who adds a mail account chooses the host.
MAIL_ALLOW_OWN_HOST = boolean_env("MAIL_ALLOW_OWN_HOST", False)


# Search settings. The ENABLE_* ceilings are None when unset: their defaults are in
# instance_settings, where an admin can change them. HyDE is off by default: in
# retrieval evals it cost ~0.5s per search without improving retrieval.
ENABLE_BM25_SEARCH = optional_boolean_env("ENABLE_BM25_SEARCH")
ENABLE_SEARCH_SCORING = optional_boolean_env("ENABLE_SEARCH_SCORING")
ENABLE_HYDE_EXPANSION = optional_boolean_env("ENABLE_HYDE_EXPANSION")
HYDE_TIMEOUT = float(os.getenv("HYDE_TIMEOUT", "3.0"))
ENABLE_QUERY_ANALYSIS = optional_boolean_env("ENABLE_QUERY_ANALYSIS")
ENABLE_RERANKING = optional_boolean_env("ENABLE_RERANKING")
RERANK_MODEL = os.getenv("RERANK_MODEL", "rerank-2.5")
# A stalled rerank falls back to fused order instead of holding the search.
RERANK_TIMEOUT = float(os.getenv("RERANK_TIMEOUT", "4.0"))
# Query embeddings are on the search's critical path, unlike ingestion's.
QUERY_EMBEDDING_TIMEOUT = float(os.getenv("QUERY_EMBEDDING_TIMEOUT", "5.0"))
MAX_PREVIEW_LENGTH = int(os.getenv("MAX_PREVIEW_LENGTH", DEFAULT_CHUNK_TOKENS * 16))
MAX_NON_PREVIEW_LENGTH = int(os.getenv("MAX_NON_PREVIEW_LENGTH", 2000))

SERVER_URL = os.getenv("SERVER_URL", "http://localhost:8000")

# OAuth settings
# Comma-separated list of redirect URIs permitted in dynamic client
# registration, ADDED to the always-present defaults (see
# OAUTH_REDIRECT_DEFAULTS) so adding a web origin can't lock out other clients.
# An entry without a path allows its whole origin; one with a path allows only
# that path. Set to "*" to allow any redirect_uri (not recommended for production).
# Example: "https://app.example.com"
OAUTH_REDIRECT_URI_ALLOWLIST: list[str] = build_redirect_allowlist(
    os.getenv("OAUTH_REDIRECT_URI_ALLOWLIST", ""), SERVER_URL
)

# API settings
# Address of a send-enabled email account that mails password-reset links.
# Unset hides "Forgot password?".
PASSWORD_RESET_FROM_EMAIL = os.getenv("PASSWORD_RESET_FROM_EMAIL", "")
SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "session_id")
SESSION_VALID_FOR = int(os.getenv("SESSION_VALID_FOR", 30))

# Dev origins (the Vite server) are off by default: trusted in production, any
# local attacker JS could make credentialed requests and read the response.
ALLOW_LOCALHOST_CORS = boolean_env("ALLOW_LOCALHOST_CORS", False)
LOCALHOST_CORS_ORIGINS = [
    p.strip()
    for p in os.getenv(
        "LOCALHOST_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if p.strip()
]

# API Rate limiting settings
API_RATE_LIMIT_ENABLED = boolean_env("API_RATE_LIMIT_ENABLED", True)
# Per-client limit on every API request (api/request_limits.py), except the
# MCP endpoint and provider webhooks, which have their own budgets below.
API_RATE_LIMIT_DEFAULT = os.getenv("API_RATE_LIMIT_DEFAULT", "100/minute")
# Requests carrying a credential (bearer token or session cookie) count against
# API_RATE_LIMIT_DEFAULT per credential instead of per address, and all of them
# from one address against this, so made-up tokens can't each mint a bucket.
API_RATE_LIMIT_CREDENTIALED_ADDRESS = os.getenv("API_RATE_LIMIT_CREDENTIALED_ADDRESS", "1000/minute")
# /mcp: agents behind one address make many tool calls a minute.
API_RATE_LIMIT_MCP = os.getenv("API_RATE_LIMIT_MCP", "1200/minute")
# Signed webhook pushes (GitHub, Slack, Discord, transcripts) arrive from a
# provider's few addresses on behalf of every account.
API_RATE_LIMIT_WEBHOOKS = os.getenv("API_RATE_LIMIT_WEBHOOKS", "1000/minute")
# Anonymous OAuth client registration and authorization requests each write a
# row, so they get a tighter limit on top of the default.
API_RATE_LIMIT_OAUTH_REGISTER = os.getenv("API_RATE_LIMIT_OAUTH_REGISTER", "20/hour")
API_RATE_LIMIT_OAUTH_AUTHORIZE = os.getenv("API_RATE_LIMIT_OAUTH_AUTHORIZE", "10/minute")
# OAuth clients that never completed a login are deleted this many days after
# registering.
OAUTH_UNUSED_CLIENT_DAYS = int(os.getenv("OAUTH_UNUSED_CLIENT_DAYS", 30))
# Auth endpoints have stricter limits to prevent brute force.
# Used by /oauth/login and /api/users/me/change-password — see
# `memory.common.rate_limit`.
API_RATE_LIMIT_AUTH = os.getenv("API_RATE_LIMIT_AUTH", "10/minute")
# A correct password from an address that logged in to the account within
# this many days is let through even while its failed-login bucket is full.
LOGIN_KNOWN_ADDRESS_DAYS = int(os.getenv("LOGIN_KNOWN_ADDRESS_DAYS", 30))
# Comma-separated set of immediate-hop IPs whose ``X-Forwarded-For`` the
# rate limiter should trust. Anything else falls back to the direct
# connection IP — preventing a remote attacker from rotating XFF to mint
# fresh per-request buckets and bypass the limiter. Default is loopback
# only (safe everywhere); set this to your reverse-proxy / load-balancer
# IPs in production. Use ``*`` to trust every immediate hop (matches the
# ``--forwarded-allow-ips=*`` default in docker/api/Dockerfile, but
# disables the spoofing protection).
RATE_LIMIT_TRUSTED_PROXIES = os.getenv(
    "RATE_LIMIT_TRUSTED_PROXIES", "127.0.0.1,::1"
)

# Timers waiting to fire, per user; cron subscriptions count towards AGENT_MAX_SUBSCRIPTIONS_PER_USER.
MAX_TIMERS_PER_USER = int(os.getenv("MAX_TIMERS_PER_USER", 20))
MIN_CRON_INTERVAL_MINUTES = int(os.getenv("MIN_CRON_INTERVAL_MINUTES", 10))
# Celery results are only read by tools/run_celery_task.py right after a run, so
# a week is plenty for debugging a failed task.
TASK_RESULT_RETENTION_DAYS = int(os.getenv("TASK_RESULT_RETENTION_DAYS", 7))
# Finished jobs are what clients poll and what external_id idempotency checks
# match; a month outlasts any realistic retry or status lookup.
PENDING_JOB_RETENTION_DAYS = int(os.getenv("PENDING_JOB_RETENTION_DAYS", 30))
EVENT_RETENTION_DAYS = int(os.getenv("EVENT_RETENTION_DAYS", 30))
EVENT_MAX_ATTEMPTS = int(os.getenv("EVENT_MAX_ATTEMPTS", 5))
# Raw webhook payloads are untrusted and bulky: kept this long, then dropped from their events.
EVENT_RAW_PAYLOAD_DAYS = int(os.getenv("EVENT_RAW_PAYLOAD_DAYS", 7))
# A Slack message, email or new GitHub item this many days older than its store
# is an initial import, so subscriptions don't react to it.
EVENT_BACKFILL_AGE_DAYS = float(os.getenv("EVENT_BACKFILL_AGE_DAYS", 2))
# Days of telemetry_events and llm_spend rows kept for the usage page.
USAGE_RETENTION_DAYS = int(os.getenv("USAGE_RETENTION_DAYS", 365))
# Telemetry log events only feed the recent-events list, so they go sooner.
TELEMETRY_LOG_RETENTION_DAYS = int(os.getenv("TELEMETRY_LOG_RETENTION_DAYS", 30))
# Older metric rows are summed into one row per series per hour.
TELEMETRY_ROLLUP_AFTER_DAYS = int(os.getenv("TELEMETRY_ROLLUP_AFTER_DAYS", 7))
AUDIT_RETENTION_DAYS = int(os.getenv("AUDIT_RETENTION_DAYS", 730))

# Maximum allowed body size for `/telemetry/ingest` and the OTLP
# fan-out routes (`/v1/metrics`, `/v1/logs`, `/v1/traces`), applied both
# to the body as sent and after gzip decompression. The handler buffers
# and parses the body in API memory, so an unbounded read is a
# single-request OOM vector.
# Default 5 MiB — well above any sane batch from an
# in-process OTLP exporter.
MAX_TELEMETRY_PAYLOAD_BYTES = int(
    os.getenv("MAX_TELEMETRY_PAYLOAD_BYTES", 5 * 1024 * 1024)
)

# Request body caps, enforced before authentication (api/body_limit.py).
# Routes anyone can reach without logging in (poll responses, login, OAuth
# registration and token, password reset, setup) get the public cap; every
# other route gets the default, except the uploads and webhooks below.
REQUEST_BODY_MAX_BYTES = int(os.getenv("REQUEST_BODY_MAX_BYTES", 16 * 1024 * 1024))
PUBLIC_REQUEST_BODY_MAX_BYTES = int(os.getenv("PUBLIC_REQUEST_BODY_MAX_BYTES", 256 * 1024))
# Slack, Discord and transcript push webhooks.
WEBHOOK_MAX_BODY_BYTES = int(os.getenv("WEBHOOK_MAX_BODY_BYTES", 1024 * 1024))
# GitHub deliveries of the events read (issues, PRs, comments, checks, statuses)
# are far smaller; GitHub itself sends up to 25 MB (e.g. large pushes).
GITHUB_WEBHOOK_MAX_BODY_BYTES = int(os.getenv("GITHUB_WEBHOOK_MAX_BODY_BYTES", 5 * 1024 * 1024))

# Upload caps for /books, /photos and /reports: they bound what one request can
# hold in API memory and write to the shared FILE_STORAGE_DIR.
MAX_BOOK_UPLOAD_BYTES = int(
    os.getenv("MAX_BOOK_UPLOAD_BYTES", 100 * 1024 * 1024)
)

# Reject images whose pixel count exceeds this before decoding them. PIL knows
# the dimensions from the header at open time, so an oversized image (a
# decompression bomb) is rejected without ever decoding the raster into memory —
# decoding a 161MP PNG into RGBA is ~640MB raw and SIGKILLs a worker at its
# memory cap, which (with acks_late) gets the poison item redelivered forever.
MAX_IMAGE_PIXELS = int(os.getenv("MAX_IMAGE_PIXELS", 100_000_000))

MAX_PHOTO_UPLOAD_BYTES = int(
    os.getenv("MAX_PHOTO_UPLOAD_BYTES", 50 * 1024 * 1024)
)
MAX_REPORT_UPLOAD_BYTES = int(
    os.getenv("MAX_REPORT_UPLOAD_BYTES", 25 * 1024 * 1024)
)
MAX_MISC_UPLOAD_BYTES = int(
    os.getenv("MAX_MISC_UPLOAD_BYTES", 100 * 1024 * 1024)
)
# A book with more markup than this is not parsed: MuPDF lays it out in memory,
# roughly 50 bytes of RAM per byte, so this refuses early a book that would run
# into MUPDF_MEMORY_BYTES (the sandbox's limit, which still applies to anything
# this misses). An EPUB counts the chapters its spine lists and the stylesheets
# and SVG images its manifest declares, a MOBI its text records, any other
# format but PDF its file size.
MAX_EBOOK_INFLATED_BYTES = int(
    os.getenv("MAX_EBOOK_INFLATED_BYTES", 10 * 1024 * 1024)
)
# A zipped book whose entries together inflate past this is not parsed, images
# included: a decompression-bomb guard, far above any real book.
MAX_EBOOK_ARCHIVE_BYTES = int(
    os.getenv("MAX_EBOOK_ARCHIVE_BYTES", 200 * 1024 * 1024)
)
MAX_EBOOK_ZIP_ENTRIES = int(os.getenv("MAX_EBOOK_ZIP_ENTRIES", 10_000))
# Every MuPDF parse or render of a PDF or book runs in a child process with
# these limits, and is refused when it breaches one: its address space, its CPU
# time, its wall-clock time, and the results it may hand back (page text plus
# page images of up to 6MB each). A few KiB of valid PDF can make MuPDF draw
# billions of objects, so no check of the file itself bounds its cost.
MUPDF_MEMORY_BYTES = int(os.getenv("MUPDF_MEMORY_BYTES", 1536 * 1024 * 1024))
MUPDF_CPU_SECONDS = int(os.getenv("MUPDF_CPU_SECONDS", 300))
MUPDF_TIMEOUT_SECONDS = int(os.getenv("MUPDF_TIMEOUT_SECONDS", 360))
MUPDF_OUTPUT_BYTES = int(os.getenv("MUPDF_OUTPUT_BYTES", 512 * 1024 * 1024))
# Text one parse may extract, all pages together (UTF-8): the worker holds it
# all and chunks and embeds it, and a small PDF can repeat one stream on every page.
MUPDF_MAX_TEXT_BYTES = int(os.getenv("MUPDF_MAX_TEXT_BYTES", 32 * 1024 * 1024))
# Images fetched for one web page or HTML report: <img> tags past the count,
# or once the byte total is stored, keep their remote URLs.
MAX_DOCUMENT_IMAGES = int(os.getenv("MAX_DOCUMENT_IMAGES", 100))
MAX_DOCUMENT_IMAGE_BYTES = int(
    os.getenv("MAX_DOCUMENT_IMAGE_BYTES", 50 * 1024 * 1024)
)
# Socket timeout for user-configured IMAP servers: a stalled server
# would otherwise hold a worker until the task's time limit.
REMOTE_SERVER_TIMEOUT_SEC = int(os.getenv("REMOTE_SERVER_TIMEOUT_SEC", 60))
# An IMAP message larger than this is not downloaded, and no single IMAP
# command's response may be larger.
MAX_EMAIL_BYTES = int(os.getenv("MAX_EMAIL_BYTES", 64 * 1024 * 1024))
# Attachments kept per email; each becomes its own item, so the rest are dropped.
MAX_EMAIL_ATTACHMENTS = int(os.getenv("MAX_EMAIL_ATTACHMENTS", 100))
# Recipient addresses (To, Cc and Bcc together) kept per email.
MAX_EMAIL_RECIPIENTS = int(os.getenv("MAX_EMAIL_RECIPIENTS", 500))
# Characters of a Subject or From header kept and decoded; decoding MIME
# encoded-words costs time superlinear in the header's length.
MAX_EMAIL_HEADER_CHARS = int(os.getenv("MAX_EMAIL_HEADER_CHARS", 8192))
# HTML (email bodies, fetched pages) is converted to markdown up to this many
# characters; the rest only has its tags stripped. Conversion costs about
# 10 µs and 100 bytes of RAM per character of tag-dense HTML.
MAX_HTML_TO_MARKDOWN_CHARS = int(os.getenv("MAX_HTML_TO_MARKDOWN_CHARS", 150_000))
# Characters of a fetched page (after dropping <script>/<style>) that get
# parsed into a BeautifulSoup tree: tag-dense HTML costs about 200 bytes of RAM
# per character, and a page may be up to 10 MB.
MAX_HTML_PARSE_CHARS = int(os.getenv("MAX_HTML_PARSE_CHARS", 500_000))
# Characters of a report's HTML, outside <script> and <style>, the reports
# worker parses whole into a tree: about 125 bytes of RAM each when tag-dense.
# A report with more markup is refused at upload rather than cut.
MAX_REPORT_MARKUP_CHARS = int(os.getenv("MAX_REPORT_MARKUP_CHARS", 2_000_000))
# Uploads and URL ingests the api holds in memory at once; each costs up to
# about three times its size (spool, chunks, joined bytes).
API_LARGE_BODY_SLOTS = int(os.getenv("API_LARGE_BODY_SLOTS", 2))
# Feeds larger than this are skipped: feedparser costs about 100 bytes of RAM
# and 5 µs per byte of tag-dense XML, and a fetched feed may be up to 10 MB.
MAX_FEED_BYTES = int(os.getenv("MAX_FEED_BYTES", 2 * 1024 * 1024))
# Wall-clock limit on one IMAP command's response, however steadily it trickles in.
IMAP_COMMAND_TIMEOUT_SEC = int(os.getenv("IMAP_COMMAND_TIMEOUT_SEC", 600))
# Bytes one IMAP connection (one account sync) may receive in all. A sync
# re-downloads everything since its cutoff, and a first sync starts from the
# beginning, so this must exceed the largest mailbox synced.
MAX_IMAP_CONNECTION_BYTES = int(
    os.getenv("MAX_IMAP_CONNECTION_BYTES", 16 * 1024 * 1024 * 1024)
)
# Max decoded base64 accepted inline through the add_content MCP tool; above
# this the caller is handed a one-time upload URL instead of inlining bytes
# in the MCP payload.
INGEST_INLINE_MAX_BYTES = int(
    os.getenv("INGEST_INLINE_MAX_BYTES", 8 * 1024 * 1024)
)

DISABLE_AUTH = boolean_env("DISABLE_AUTH", False)
# Paired confirmation flag for DISABLE_AUTH. The single-flag toggle is an
# anti-pattern for kill-switches of this magnitude (a stray env-var leak
# from .env.dev into prod silently turns the entire knowledge base into an
# anonymous read/write API). When DISABLE_AUTH=true and any "this looks
# like prod" signal is set, startup refuses unless this confirmation
# flag is also set to the literal "yes-i-am-sure" value.
DISABLE_AUTH_CONFIRM = os.getenv("I_KNOW_THIS_DISABLES_AUTH", "")

STATIC_DIR = pathlib.Path(
    os.getenv(
        "STATIC_DIR",
        pathlib.Path(__file__).parent.parent.parent.parent / "frontend" / "dist",
    )
)

# Discord notification settings
DISCORD_BOT_ID = int(os.getenv("DISCORD_BOT_ID", "0"))
DISCORD_ERROR_CHANNEL = os.getenv("DISCORD_ERROR_CHANNEL", f"{APP_NAME}-errors")


# Enable Discord notifications if bot token is set
DISCORD_NOTIFICATIONS_ENABLED = boolean_env("DISCORD_NOTIFICATIONS_ENABLED", True)


# Discord collector settings
DISCORD_COLLECTOR_PORT = int(os.getenv("DISCORD_COLLECTOR_PORT", 8003))
DISCORD_COLLECTOR_SERVER_URL = os.getenv("DISCORD_COLLECTOR_SERVER_URL", "0.0.0.0")
# A gateway bot silent this long is checked against REST and reconnected if it missed messages.
DISCORD_GATEWAY_SILENCE_SECONDS = int(os.getenv("DISCORD_GATEWAY_SILENCE_SECONDS", 600))

# Discord history backfill
DISCORD_BACKFILL_JITTER_SECONDS = int(
    os.getenv("DISCORD_BACKFILL_JITTER_SECONDS", 60 * 60 * 3)  # spread dispatch over 3h
)
# The daily catch-up re-reads this many days of each channel, filling
# messages a webhook delivery missed.
DISCORD_CATCH_UP_DAYS = int(os.getenv("DISCORD_CATCH_UP_DAYS", 2))
DISCORD_BACKFILL_MAX_MESSAGES_PER_RUN = int(
    os.getenv("DISCORD_BACKFILL_MAX_MESSAGES_PER_RUN", 5000)
)

# Slack integration settings
# Polling interval is the safety net behind the push events endpoint
# (slack-changes.md §3.5). Slack's webhook retry window is ~3h and we want
# ≤1h staleness on partial outages, so 1h is the smallest interval that
# stays comfortably inside Slack's tier-3 rate limits while meeting RTO.
SLACK_SYNC_INTERVAL = int(os.getenv("SLACK_SYNC_INTERVAL", 3600))  # seconds (1 hour)
# Replies posted under a thread whose parent is older than a channel's cursor
# never appear in its history, so each sync re-lists this many days of
# history and reads the threads whose latest reply isn't stored. 0 turns it off.
SLACK_THREAD_LOOKBACK_DAYS = float(os.getenv("SLACK_THREAD_LOOKBACK_DAYS", 14))
# How many of a thread's latest replies the Slack and Discord thread tools return by default.
CHAT_THREAD_REPLIES = int(os.getenv("CHAT_THREAD_REPLIES", 10))

# A source whose push channel (GitHub webhooks, Slack events) delivered an event
# within PUSH_STALE_HOURS is only polled every PUSH_GAP_FILL_MINUTES (or its own
# interval, if longer) to catch missed events; one gone quiet is polled normally.
PUSH_GAP_FILL_MINUTES = int(os.getenv("PUSH_GAP_FILL_MINUTES", 720))
PUSH_STALE_HOURS = int(os.getenv("PUSH_STALE_HOURS", 24))
# Read-backs a minute that one Slack app's or Discord bot's pushed deletes may make
# with another user's app or bot token to confirm them; past it they are ignored.
PUSH_CROSS_TOKEN_READS_PER_MINUTE = int(os.getenv("PUSH_CROSS_TOKEN_READS_PER_MINUTE", 30))

# Extra https origins (e.g. https://chat.example.com) that non-admin users may
# point Slack apps' OAuth/Web API URLs and Discord bots' REST URL at. Slack's
# and Discord's own origins are always allowed.
CHAT_API_ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv("CHAT_API_ALLOWED_ORIGINS", "").split(",") if o.strip()
]

# Beeper Server origins (e.g. http://beeper:23373) users may connect Beeper
# accounts through. They are usually private addresses, so memory talks to
# them only, never through public_http_client.
BEEPER_SERVER_URLS = [
    o.strip() for o in os.getenv("BEEPER_SERVER_URLS", "").split(",") if o.strip()
]
# Matrix homeservers that may receive a Beeper account's token, to sign it out.
BEEPER_HOMESERVER_ORIGINS = [
    o.strip()
    for o in os.getenv("BEEPER_HOMESERVER_ORIGINS", "https://matrix.beeper.com").split(",")
    if o.strip()
]
# The release docker/beeper/Dockerfile pins; other versions get a warning.
BEEPER_SERVER_VERSION = os.getenv("BEEPER_SERVER_VERSION", "4.3.284")
BEEPER_REQUEST_TIMEOUT = float(os.getenv("BEEPER_REQUEST_TIMEOUT", 60))
BEEPER_SYNC_MAX_MESSAGES_PER_RUN = int(os.getenv("BEEPER_SYNC_MAX_MESSAGES_PER_RUN", 2000))
BEEPER_ATTACHMENT_MAX_BYTES = int(os.getenv("BEEPER_ATTACHMENT_MAX_BYTES", 50 * 1024 * 1024))


# S3 backups are on only when S3_BACKUP_BUCKET is set, and then need
# BACKUP_ENCRYPTION_KEY (checked at startup by require_settings).
S3_BACKUP_BUCKET = os.getenv("S3_BACKUP_BUCKET", "")
S3_BACKUP_PREFIX = os.getenv("S3_BACKUP_PREFIX", "memory")
S3_BACKUP_REGION = os.getenv("S3_BACKUP_REGION", "eu-central-1")
BACKUP_ENCRYPTION_KEY = secret_env("BACKUP_ENCRYPTION_KEY")

# Google OAuth settings
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv(
    "GOOGLE_REDIRECT_URI", f"{SERVER_URL}/google-drive/callback"
)
# Drive files listed as larger than this are not downloaded: one PDF is held in memory while its text is extracted.
GOOGLE_DRIVE_MAX_FILE_BYTES = int(os.getenv("GOOGLE_DRIVE_MAX_FILE_BYTES", 50 * 1024 * 1024))

# Orphan verification settings
VERIFICATION_BATCH_SIZE = int(os.getenv("VERIFICATION_BATCH_SIZE", 100))
VERIFICATION_INTERVAL_HOURS = int(os.getenv("VERIFICATION_INTERVAL_HOURS", 24))
MAX_VERIFICATION_FAILURES = int(os.getenv("MAX_VERIFICATION_FAILURES", 3))

# Session retention settings
SESSION_RETENTION_DAYS = int(os.getenv("SESSION_RETENTION_DAYS", 365 * 2))

# How long a session transcript must be idle (no writes) before its trailing
# partial segment is indexed for search. Complete segments are indexed
# immediately; the tail is held back so a still-running session doesn't
# produce overlapping segments as it grows.
SESSION_INDEX_MIN_IDLE_SECONDS = int(os.getenv("SESSION_INDEX_MIN_IDLE_SECONDS", 3600))

# SSH key encryption secret for encrypting private keys at rest
# Generate with: python -c "import secrets; print(secrets.token_hex(32))"
# This should be unique per deployment - if the same secret is used across
# deployments, encrypted keys will be portable between them.
SECRETS_ENCRYPTION_KEY = secret_env("SECRETS_ENCRYPTION_KEY")
# Signed upload and reset tokens derive their key from it with a fast HKDF, so each
# one a user sees checks a guess at it cheaply: only length makes that hopeless.
MIN_SECRETS_ENCRYPTION_KEY_CHARS = 32
if SECRETS_ENCRYPTION_KEY and len(SECRETS_ENCRYPTION_KEY) < MIN_SECRETS_ENCRYPTION_KEY_CHARS:
    logger.warning(
        "SECRETS_ENCRYPTION_KEY is shorter than %d characters; generate a longer one "
        "and rotate to it with tools/ops/rotate-keys.sh",
        MIN_SECRETS_ENCRYPTION_KEY_CHARS,
    )

# Salt for secrets encryption key derivation
# Must remain constant for a deployment to decrypt existing secrets
# Change only when rotating ALL secrets
SECRETS_ENCRYPTION_SALT = os.getenv(
    "SECRETS_ENCRYPTION_SALT", "memory-secrets-encryption-salt-v1"
).encode()

# HMAC secret for the short-lived signed tokens of memory.api.signed_tokens
# (ingest upload URLs, password reset links). Set explicitly, it can be rotated
# on its own, invalidating only tokens in flight. Otherwise it is derived from
# SECRETS_ENCRYPTION_KEY with HKDF, so the HMAC tags reveal nothing about the
# at-rest encryption key. With neither set, minting or verifying a token raises.
_explicit_transfer_secret = secret_env("TRANSFER_TOKEN_SECRET")
if _explicit_transfer_secret:
    TRANSFER_TOKEN_SECRET: str | None = _explicit_transfer_secret
elif SECRETS_ENCRYPTION_KEY:
    TRANSFER_TOKEN_SECRET = derive_transfer_token_secret(
        SECRETS_ENCRYPTION_KEY, SECRETS_ENCRYPTION_SALT
    )
else:
    TRANSFER_TOKEN_SECRET = None

INGEST_TOKEN_TTL_SECONDS = int(os.getenv("INGEST_TOKEN_TTL_SECONDS", 300))


def parse_csv_set(key: str, default: frozenset[str] = frozenset()) -> frozenset[str]:
    """Parse comma-separated env var into a frozenset."""
    value = os.getenv(key, "")
    if not value.strip():
        return default
    return frozenset(s.strip().lower() for s in value.split(",") if s.strip())


# Scopes a newly registered MCP client is granted (instance_settings.MCP_CLIENT_DEFAULT_SCOPES).
MCP_CLIENT_DEFAULT_SCOPES: frozenset[str] = parse_csv_set("MCP_CLIENT_DEFAULT_SCOPES")

# Set by the compose api service, whose restart policy brings the api back after
# POST /api/settings/restart makes it exit. A host-run api has nothing to restart it.
API_SELF_RESTART = boolean_env("API_SELF_RESTART", False)

# Optional features (memory.common.modules). A module named here is locked; the others
# are set on the settings page, else default (module_settings.enabled_modules).
ENABLE_MODULES: frozenset[str] = parse_csv_set("ENABLE_MODULES")
DISABLE_MODULES: frozenset[str] = parse_csv_set("DISABLE_MODULES")

# Custom tasks directory for deployment-specific periodic tasks
CUSTOM_TASKS_DIR: str | None = os.getenv("CUSTOM_TASKS_DIR") or None

# Ingestion summaries go through the paying key's provider batch API (50% cheaper,
# results within 24h, Anthropic's usually within the hour) instead of one synchronous call per item.
SUMMARIZER_USE_BATCH = boolean_env("SUMMARIZER_USE_BATCH", True)
# Anthropic batches; an OpenAI batch takes up to OpenAI's 50,000, one at a time per key
SUMMARIZER_BATCH_MAX_REQUESTS = int(os.getenv("SUMMARIZER_BATCH_MAX_REQUESTS", 2000))
# Anthropic caps a batch at 256MB and OpenAI at 200MB; stay well under both, since
# an OpenAI line adds ~750 bytes on top of its prompt and the batch is built in memory.
SUMMARIZER_BATCH_MAX_BYTES = int(os.getenv("SUMMARIZER_BATCH_MAX_BYTES", 100_000_000))
SUMMARIZER_BATCH_MAX_ATTEMPTS = int(os.getenv("SUMMARIZER_BATCH_MAX_ATTEMPTS", 3))
SUMMARIZER_BATCH_SUBMIT_INTERVAL = int(os.getenv("SUMMARIZER_BATCH_SUBMIT_INTERVAL", 600))
SUMMARIZER_BATCH_POLL_INTERVAL = int(os.getenv("SUMMARIZER_BATCH_POLL_INTERVAL", 300))

# Optional URL returning the latest release tag, either as plain text or as a
# GitHub-style JSON object with "tag_name" (e.g.
# https://api.github.com/repos/<owner>/<repo>/releases/latest).
LATEST_RELEASE_URL = os.getenv("LATEST_RELEASE_URL", "")
LATEST_RELEASE_CHECK_INTERVAL = int(os.getenv("LATEST_RELEASE_CHECK_INTERVAL", 6 * 60 * 60))


def missing_required_settings(values: Any) -> list[str]:
    """Empty settings that the api and workers can't run without.

    The Voyage key can be set in the UI, and LLM calls run on users' own keys.
    """
    required = ["BACKUP_ENCRYPTION_KEY"] if values.S3_BACKUP_BUCKET else []
    return [name for name in required if not getattr(values, name)]


def require_settings(values: Any, role: str) -> None:
    if role not in ("api", "worker"):
        print(f"Unknown role {role!r}: expected 'api' or 'worker'", file=sys.stderr)
        raise SystemExit(2)
    if "S3_BACKUP_ENABLED" in os.environ:
        print(
            "Refusing to start: S3_BACKUP_ENABLED was removed. Backups now run exactly "
            "when S3_BACKUP_BUCKET is set: remove S3_BACKUP_ENABLED, and unset "
            "S3_BACKUP_BUCKET to keep backups off.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if errors := module_config_errors(values.ENABLE_MODULES, values.DISABLE_MODULES):
        print(f"Refusing to start: {'; '.join(errors)}.", file=sys.stderr)
        raise SystemExit(1)
    if retired := (values.ENABLE_MODULES | values.DISABLE_MODULES) & RETIRED_MODULES:
        logger.warning(
            "Ignoring removed modules %s in ENABLE_MODULES/DISABLE_MODULES; remove them from .env",
            ", ".join(sorted(retired)),
        )
    if missing := missing_required_settings(values):
        why = (
            " S3_BACKUP_BUCKET is set, which turns on encrypted S3 backups;"
            " unset it to turn them off."
            if "BACKUP_ENCRYPTION_KEY" in missing
            else ""
        )
        print(
            f"Refusing to start: missing required settings: {', '.join(missing)}. "
            f"Set them in .env, or for secrets as NAME_FILE pointing at a file.{why}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    low, high = NOTES_SYNC_INTERVAL_RANGE
    if values.NOTES_SYNC_INTERVAL is not None and not low <= values.NOTES_SYNC_INTERVAL <= high:
        print(
            f"Refusing to start: NOTES_SYNC_INTERVAL must be between {low} and {high} seconds.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    # docker/workers/entry.sh and agents-worker listen on "memory" when QUEUE_PREFIX is unset.
    listens = values.QUEUE_PREFIX or "memory"
    if role == "worker" and listens != values.CELERY_QUEUE_PREFIX:
        print(
            f"Refusing to start: this worker listens on {listens!r} queues (QUEUE_PREFIX) "
            f"but tasks are sent to CELERY_QUEUE_PREFIX {values.CELERY_QUEUE_PREFIX!r} "
            "queues (it defaults to APP_NAME), so no task would reach it. Set QUEUE_PREFIX "
            "and CELERY_QUEUE_PREFIX to the same value.",
            file=sys.stderr,
        )
        raise SystemExit(1)


if __name__ == "__main__":
    require_settings(sys.modules[__name__], sys.argv[1] if len(sys.argv) > 1 else "worker")
