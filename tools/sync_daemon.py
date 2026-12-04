from __future__ import annotations
import time
import hashlib
import json
import uuid
import os
import re
import logging
import traceback
import requests
import hmac
import ipaddress
import socket
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

ET = ZoneInfo("America/New_York")
from pathlib import Path
from gc_scraper import GameChangerScraper, is_auth_on_cooldown
from gc_schedule import ScheduleScraper
from stats_normalizer import (
    CANONICAL_BATTING_FIELDS,
    CANONICAL_BATTING_ADV_FIELDS,
    CANONICAL_CATCHING_FIELDS,
    CANONICAL_FIELDING_FIELDS,
    CANONICAL_INNINGS_FIELDS,
    CANONICAL_PITCHING_FIELDS,
    CANONICAL_PITCHING_ADV_FIELDS,
    count_populated_fields,
    normalize_batting_advanced_row,
    normalize_batting_row,
    normalize_catching_row,
    normalize_fielding_row,
    normalize_innings_played_row,
    normalize_pitching_advanced_row,
    normalize_pitching_row,
    build_player_metric_profile,
    player_identity_key,
    validate_team_outlier_stats,
    safe_float as _safe_float,
    safe_int as _safe_int,
)

# ---------------------------------------------------------
# CONSTANTS & CONFIGURATION
# ---------------------------------------------------------
POLL_INTERVAL_IDLE = 3600 * 12   # 12 hours
POLL_INTERVAL_PREGAME = 600      # 10 minutes
POLL_INTERVAL_LIVE = 90          # 1.5 minutes (90 seconds)
GAME_DURATION_HOURS = 2.5        # Assumed max length of a softball game
PREGAME_WINDOW_HOURS = 1.0       # Time before game to enter PREGAME state
# Ops checks (stale_sources, anything already keyed off /api/health) stay at
# 48h. The tablet uses a tighter window: a missed nightly pull should not
# look current on game day, while a pull that landed overnight still does.
OPS_STALE_HOURS = 48
GAME_DAY_STALE_HOURS = 24
RUN_STATUS_NAME = "run_status.json"
POST_GAME_DEDUP_MINUTES = 30     # Idempotency guard for post-game trigger
# Kill switch for every authenticated live-page GC scraper in this daemon.
# Default OFF: the Constitution (gemini.md) makes the CSV export the sole data
# source and tools/autopull (Gmail 2FA + cookie persistence) the only
# sanctioned GC login. Each scraper below otherwise hits GC's email-code step,
# fails, and mails the owner a verification code — 4 per cycle, every 12h.
GC_LIVE_SCRAPE_ENABLED = os.getenv("GC_LIVE_SCRAPE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

N8N_WEBHOOK_URL = os.getenv("N8N_WEBHOOK_URL", "").strip()

# Current GC team + season come from config/teams.yaml. These are only the
# fallbacks behind GC_TEAM_ID / GC_SEASON_SLUG; they used to be hard-coded to
# the Spring 2026 team, so a box without a .env kept serving last season.
from team_registry import RegistryError, find_season_csv, own_team, pick_team_file, season_label
import live_tablet
try:
    _OWN_TEAM = own_team()
    GC_TEAM_ID_DEFAULT, GC_SEASON_SLUG_DEFAULT = _OWN_TEAM.id, _OWN_TEAM.season_slug
except RegistryError as _e:  # pragma: no cover - broken teams.yaml
    logging.error("[Config] team registry unreadable: %s", _e)
    GC_TEAM_ID_DEFAULT, GC_SEASON_SLUG_DEFAULT = "", ""

DATA_DIR = Path(__file__).parent.parent / "data"
SHARKS_DIR = DATA_DIR / "sharks"
WALKUP_DIR = SHARKS_DIR / "walkup"
LOG_DIR = Path(__file__).parent.parent / "logs"
CONFIG_DIR = Path(__file__).parent.parent / "config"
SCOREBOOKS_DIR = Path(__file__).parent.parent / "Scorebooks"
LOG_DIR.mkdir(parents=True, exist_ok=True)
SHARKS_DIR.mkdir(parents=True, exist_ok=True)
# Ensure the log file exists and is writable by any container user (e.g. the
# non-root "sharks" uid which differs from the host owner uid 1000).  We
# touch-and-chmod here at import time so RotatingFileHandler never races
# against a host-owned file.
_log_file = LOG_DIR / "sync_daemon.log"
try:
    _log_file.touch(exist_ok=True)
    _log_file.chmod(0o666)
except OSError:  # pragma: no cover
    pass  # Already writable, or on a read-only FS — RotatingFileHandler will surface the real error
DEFAULT_FALLBACK_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"
_SECRET_CACHE: dict[str, str] | None = None
_SYNC_STATUS: dict = {"stage": "idle", "last_completed": "", "progress": 0}

# In-memory live game state — persists for the duration of the process.
# Coaches update this via POST /api/announcer/game-state during a game.
_LIVE_GAME_STATE: dict = {
    "inning": 1,
    "half": "top",       # "top" | "bottom"
    "outs": 0,
    "score_us": 0,
    "score_them": 0,
    "bases": [False, False, False],  # [1B, 2B, 3B]
    "achievement": None,
    "updated_at": "",
}

# Ordered sync stages with progress percentages and display labels
_SYNC_STAGES = [
    ("starting",           5,  "Starting"),
    ("scraping_schedule", 15,  "Schedule"),
    ("scraping_stats",    35,  "Stats"),
    ("enriching",         60,  "Enriching"),
    ("analyzing",         80,  "Analyzing"),
    ("finalizing",        95,  "Finalizing"),
]

def _set_sync_stage(stage: str):
    """Update sync status with stage name and computed progress percentage."""
    _SYNC_STATUS["stage"] = stage
    for s_name, s_pct, _ in _SYNC_STAGES:
        if s_name == stage:
            _SYNC_STATUS["progress"] = s_pct
            return
    if stage == "idle":
        _SYNC_STATUS["progress"] = 0

DEFAULT_CORS_ORIGINS = [
    "https://dugout.joelycannoli.com",
    "http://localhost:3000",
    "http://localhost:5173",
]
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", ",".join(DEFAULT_CORS_ORIGINS)).split(",")
    if origin.strip() and origin.strip() != "*"
]
if not CORS_ORIGINS:  # pragma: no cover
    CORS_ORIGINS = DEFAULT_CORS_ORIGINS

DEFAULT_WRITE_ORIGINS = list(DEFAULT_CORS_ORIGINS)
WRITE_ORIGINS = [
    origin.strip()
    for origin in os.getenv("WRITE_ORIGINS", ",".join(DEFAULT_WRITE_ORIGINS)).split(",")
    if origin.strip() and origin.strip() != "*"
]
if not WRITE_ORIGINS:  # pragma: no cover
    WRITE_ORIGINS = DEFAULT_WRITE_ORIGINS


def _candidate_secrets_csv_paths() -> list[Path]:
    raw_paths = [
        os.getenv("SECRETS_CSV", "").strip(),
        os.getenv("APIS_CSV_PATH", "").strip(),
        str(Path(__file__).parent.parent / "APIs.csv"),
        str(Path(__file__).parent / "APIs - Sheet1 (6).csv"),
        str(Path(__file__).parent.parent / "Scorebooks" / "APIs - Sheet1 (6).csv"),
    ]
    out: list[Path] = []
    seen: set[str] = set()
    for p in raw_paths:
        if not p:
            continue
        norm = str(Path(p))
        if norm in seen:
            continue
        seen.add(norm)
        out.append(Path(p))
    return out


def _load_secret_cache() -> dict[str, str]:
    global _SECRET_CACHE
    if isinstance(_SECRET_CACHE, dict):
        return _SECRET_CACHE
    # CSV-based secret loading (Windows legacy) was removed with runtime_ops.
    # All secrets now come from .env / environment variables via _resolve_secret.
    _SECRET_CACHE = {}
    return _SECRET_CACHE


def _resolve_secret(name: str, default: str = "") -> str:
    env_val = os.getenv(name, "").strip()
    if env_val:
        return env_val
    cache = _load_secret_cache()
    return str(cache.get(name, default)).strip()


def _resolve_critical_env(name: str, fallback: str) -> str:
    """Resolve a critical env var; logs WARNING if falling back to hardcoded default."""
    val = _resolve_secret(name, fallback)
    if val == fallback:
        logging.warning(
            "[Config] %s not set in .env or secrets CSV — using hardcoded fallback '%s'. "
            "Set %s explicitly to avoid scraping the wrong team.",
            name, fallback, name,
        )
    return val


def _origin_hostname(origin: str) -> str:
    try:
        parsed = urlparse(origin)
        return (parsed.hostname or "").strip().lower()
    except Exception:
        return ""

DEFAULT_ALLOWED_HOSTS = [
    "dugout.joelycannoli.com",
    "localhost",
    "127.0.0.1",
    "sharks_api",
    "sharks_dashboard",
]
_derived_allowed_hosts = set()
for _origin in CORS_ORIGINS + WRITE_ORIGINS:
    _host = _origin_hostname(_origin)
    if _host:
        _derived_allowed_hosts.add(_host)
ALLOWED_HOSTS = {
    h.strip().lower()
    for h in os.getenv(
        "ALLOWED_HOSTS",
        ",".join(sorted(set(DEFAULT_ALLOWED_HOSTS).union(_derived_allowed_hosts))),
    ).split(",")
    if h.strip()
}
MAX_JSON_BODY_BYTES = int(os.getenv("MAX_JSON_BODY_BYTES", "131072"))
# Worker TTS uploads are raw WAV (~1 MB for a few seconds); announcer_engine caps them at 10 MB.
MAX_AUDIO_UPLOAD_BYTES = 10 * 1024 * 1024 + 64 * 1024
# Coach uploads (walk-up songs, calls, soundboard): announcer_media caps the
# file at 25 MB; the extra 64 KB is multipart overhead.
MAX_MEDIA_UPLOAD_BYTES = 25 * 1024 * 1024 + 64 * 1024
_MEDIA_UPLOAD_PATH_RE = re.compile(r"^/api/announcer/((songs|calls)/[A-Za-z0-9_-]+|soundboard)/upload$")
MUTATE_RATE_WINDOW_SEC = int(os.getenv("MUTATE_RATE_WINDOW_SEC", "60"))
MUTATE_RATE_MAX = int(os.getenv("MUTATE_RATE_MAX", "12"))
_MUTATE_RATE_BUCKETS: dict[str, list[float]] = {}
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# ---------------------------------------------------------
# LOGGING SETUP (Hardened with rotation)
# ---------------------------------------------------------
from logging.handlers import RotatingFileHandler
_log_formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
_file_handler = RotatingFileHandler(
    LOG_DIR / "sync_daemon.log",
    maxBytes=10 * 1024 * 1024,  # 10 MB per file
    backupCount=5,
    encoding="utf-8",
)
_file_handler.setFormatter(_log_formatter)
_stream_handler = logging.StreamHandler()
_stream_handler.setFormatter(_log_formatter)
logging.basicConfig(
    level=logging.INFO,
    handlers=[_file_handler, _stream_handler],
)

# ---------------------------------------------------------
# DAEMON LOGIC
# ---------------------------------------------------------
def send_alert(message: str, level: str = "ERROR"):
    """POST to the configured n8n webhook, or no-op if none is configured.

    Set N8N_WEBHOOK_URL in the environment to enable and point at a matching
    n8n webhook-triggered workflow.
    """
    if not N8N_WEBHOOK_URL:
        return
    payload = {
        "source": "sync_daemon",
        "level": level,
        "message": message,
        "timestamp": datetime.now(ET).isoformat()
    }
    try:
        response = requests.post(N8N_WEBHOOK_URL, json=payload, timeout=5)
        if response.status_code == 200:
            logging.info(f"Successfully sent alert to n8n: {message}")
        else:
            logging.warning(f"Failed to alert n8n. Status: {response.status_code}")
    except Exception as e:
        logging.error(f"Error reaching n8n webhook: {e}")


def _canonical_team_name(name: str, slug: str = "") -> str:
    raw = (name or "").strip()
    slug_l = (slug or "").strip().lower()
    if slug_l == "sharks" or raw.lower() in ("sharks", "the sharks"):
        return "The Sharks"
    if raw:
        return raw
    if slug_l:
        return slug_l.replace("_", " ").title()
    return "Unknown"


def _parse_record_parts(record: str) -> tuple[int, int, int]:
    import re
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)(?:\s*-\s*(\d+))?\s*$", str(record or "0-0"))
    if not m:
        return 0, 0, 0
    w = int(m.group(1))
    l = int(m.group(2))
    t = int(m.group(3) or 0)
    return w, l, t


def _sanitize_log(value: str, max_len: int = 200) -> str:
    """Strip newlines and control characters from values before logging to prevent log injection."""
    return re.sub(r'[\x00-\x1f\x7f-\x9f]', '', value)[:max_len]


def _request_origin() -> str:
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        return origin
    referer = (request.headers.get("Referer") or "").strip()
    if referer:
        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _client_ip() -> str:
    """Return the most trustworthy client IP for rate-limiting.
    Only trust X-Forwarded-For when the direct peer is a private/loopback
    address (i.e. a trusted reverse proxy like nginx on the same host).
    The extracted XFF value is validated as a real IP address to prevent
    spoofing with arbitrary strings."""
    remote = (request.remote_addr or "").strip()
    try:
        ip_obj = ipaddress.ip_address(remote)
        if ip_obj.is_private or ip_obj.is_loopback:
            xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                try:
                    ipaddress.ip_address(xff)  # validate it's a real IP
                    return xff
                except ValueError:
                    pass
    except Exception:
        pass
    return remote


def _is_private_or_loopback(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        return ip_obj.is_private or ip_obj.is_loopback
    except Exception:
        return False


# ---------------------------------------------------------
# Shared-secret gate for mutating /api requests
# ---------------------------------------------------------
# The Origin/Referer check below is CSRF protection, not authentication: any
# non-browser client can set those headers freely. DUGOUT_WRITE_TOKEN adds a
# shared secret that every mutating /api request must present (in addition to
# the Origin check). /api/deploy* and /api/sync/kick* are exempt because they
# already require DEPLOY_WEBHOOK_TOKEN via _require_deploy_token().
# /api/auth/login|logout are how a browser gets/drops the team-password
# session; they cannot require a token the visitor doesn't have yet.
WRITE_TOKEN_EXEMPT_PREFIXES = ("/api/deploy", "/api/sync/kick", "/api/auth/login", "/api/auth/logout")


def _write_token_expected() -> str:
    """Configured write token ('' when the gate is disabled). Read per-request
    so the value can be rotated/overridden without re-importing the module."""
    return os.getenv("DUGOUT_WRITE_TOKEN", "").strip()


def _write_token_exempt_path(path: str) -> bool:
    return any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in WRITE_TOKEN_EXEMPT_PREFIXES
    )


def _presented_write_token() -> str:
    """Token from X-Dugout-Token, or the Authorization: Bearer form."""
    header = (request.headers.get("X-Dugout-Token") or "").strip()
    if header:
        return header
    auth = (request.headers.get("Authorization") or "").strip()
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return ""


def _require_worker_token():
    """Render-worker routes: the shared write token is mandatory, never optional.

    Unlike _guard_write_token this does not no-op when DUGOUT_WRITE_TOKEN is
    unset — these routes hand out job scripts and accept file uploads.
    """
    expected = _write_token_expected()
    if not expected:
        return jsonify({"error": "worker_token_not_configured"}), 503
    presented = _presented_write_token()
    if not presented or not hmac.compare_digest(presented.encode(), expected.encode()):
        logging.warning("[Security] Bad worker token for %s from %s",
                        _sanitize_log(request.path), _sanitize_log(_client_ip()))
        return jsonify({"error": "worker_token_invalid"}), 401
    return None


def _guard_write_token(ignore_exempt: bool = False):
    """Require the shared write token on mutating /api requests.

    Returns (response, status) on rejection, else None. No-op when
    DUGOUT_WRITE_TOKEN is unset (legacy Origin-only behaviour). The token
    value itself is never logged. `ignore_exempt` lets a route that is
    exempt from the central check apply it on one of its own paths.
    """
    expected = _write_token_expected()
    if not expected:
        return None
    if not ignore_exempt and _write_token_exempt_path(request.path):
        return None

    presented = _presented_write_token()
    if not presented:
        logging.warning(
            "[Security] Missing write token for %s %s from %s",
            request.method, _sanitize_log(request.path), _sanitize_log(_client_ip()),
        )
        return jsonify({"error": "write_token_required"}), 401
    if not hmac.compare_digest(presented.encode(), expected.encode()):
        logging.warning(
            "[Security] Invalid write token for %s %s from %s",
            request.method, _sanitize_log(request.path), _sanitize_log(_client_ip()),
        )
        return jsonify({"error": "write_token_invalid"}), 401
    return None


if not os.getenv("DUGOUT_WRITE_TOKEN", "").strip():
    logging.warning(
        "[Security] DUGOUT_WRITE_TOKEN not set — mutating /api endpoints are "
        "protected by Origin check only"
    )


# ---------------------------------------------------------
# Team-password gate for every /api read and write (SIGN-021)
# ---------------------------------------------------------
# DUGOUT_APP_PASSWORD is the shared team password. When set, every /api
# request needs the `dugout_session` cookie that POST /api/auth/login issues,
# except the auth routes themselves, /api/health (container healthcheck,
# opcheck, CI), machine callers that present the write/worker token or the
# deploy bearer, and /api/deploy (its own bearer). nginx gates /data/,
# /announcer-clips/, /audio/music/, and /audio/walkup/ by asking GET /api/auth/check.
APP_SESSION_COOKIE = "dugout_session"
APP_SESSION_MAX_AGE = 180 * 24 * 60 * 60
APP_LOGIN_FAIL_DELAY_SEC = 0.3
APP_AUTH_EXEMPT_PATHS = frozenset({
    "/api/auth/login", "/api/auth/check", "/api/auth/logout", "/api/health", "/api/deploy",
    "/api/live/status",
})


def _app_password() -> str:
    """Configured team password ('' = gate off). Read per-request."""
    return os.getenv("DUGOUT_APP_PASSWORD", "").strip()


def _app_session_value() -> str:
    """Expected cookie value. Keyed by DUGOUT_SESSION_SECRET (or, when unset,
    a hash of the password). The password hash is also in the message, so
    changing the password invalidates every session whether or not a
    separate secret is configured."""
    pw_hash = hashlib.sha256(_app_password().encode()).digest()
    secret = os.getenv("DUGOUT_SESSION_SECRET", "").strip()
    key = secret.encode() if secret else pw_hash
    return hmac.new(key, b"dugout-session-v1" + pw_hash, hashlib.sha256).hexdigest()


def _has_app_session() -> bool:
    presented = request.cookies.get(APP_SESSION_COOKIE, "")
    return bool(presented) and hmac.compare_digest(
        presented.encode(), _app_session_value().encode()
    )


def _presents_valid_worker_token() -> bool:
    """Same test as _require_worker_token(), minus its bad-token log line
    (this runs on every gated request)."""
    expected = _write_token_expected()
    presented = _presented_write_token()
    return bool(expected and presented) and hmac.compare_digest(
        presented.encode(), expected.encode()
    )


def _presents_valid_deploy_bearer() -> bool:
    """Same test as _require_deploy_token(), quietly."""
    expected = os.getenv("DEPLOY_WEBHOOK_TOKEN", "").strip()
    auth = request.headers.get("Authorization", "")
    return bool(expected and auth) and hmac.compare_digest(
        auth.encode(), f"Bearer {expected}".encode()
    )


def _guard_app_session():
    """401 auth_required for a gated /api request that has no session.
    Returns (response, status) on rejection, else None."""
    if not _app_password():
        return None
    if not request.path.startswith("/api/") or request.method.upper() == "OPTIONS":
        return None
    if request.path in APP_AUTH_EXEMPT_PATHS:
        return None
    if _has_app_session() or _presents_valid_worker_token() or _presents_valid_deploy_bearer():
        return None
    return jsonify({"error": "auth_required"}), 401


def _request_is_https() -> bool:
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return request.is_secure or proto == "https"


if not os.getenv("DUGOUT_APP_PASSWORD", "").strip():
    logging.warning(
        "[Security] DUGOUT_APP_PASSWORD not set — roster, stats, audio and every "
        "/api read are public (team-password gate off)"
    )


# Hosts /api/music/ingest may hand to yt-dlp. music_ingest.ingest_url() drives
# yt-dlp generically, so the allow-list is the set of sources the walk-up flow
# actually uses (YouTube family). Extend via MUSIC_INGEST_ALLOWED_HOSTS (CSV).
DEFAULT_MUSIC_INGEST_HOSTS = [
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
]
MUSIC_INGEST_ALLOWED_HOSTS = {
    h.strip().lower()
    for h in os.getenv(
        "MUSIC_INGEST_ALLOWED_HOSTS", ",".join(DEFAULT_MUSIC_INGEST_HOSTS)
    ).split(",")
    if h.strip()
}


def _is_ingest_url_allowed(url: str) -> bool:
    """SSRF guard for user-supplied download URLs.

    http(s) only, host on the allow-list, no IP literals / localhost /
    *.local / *.internal, and DNS must resolve to at least one public address.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    # Reject IP literals outright — the allow-list is hostname-based.
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return False
    if host not in MUSIC_INGEST_ALLOWED_HOSTS:
        return False

    # Even an allow-listed name must not resolve into private space (DNS rebinding
    # / poisoned internal resolver).
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    addrs = {info[4][0] for info in infos}
    if not addrs:
        return False
    if all(_is_private_or_loopback(str(addr).split("%")[0]) for addr in addrs):
        return False
    return True


def _guard_mutating_request():
    """Strict origin/content checks for write endpoints.
    Returns (response, status) tuple on rejection, else None."""
    if not request.is_json:
        return jsonify({"error": "json_required"}), 415

    req_origin = _request_origin()
    if req_origin:
        if req_origin not in WRITE_ORIGINS:
            logging.warning("[Security] Blocked mutating request from disallowed origin: %s", _sanitize_log(req_origin))
            return jsonify({"error": "forbidden_origin"}), 403
        return None

    # Requests without origin/referer require a valid origin header for mutating ops.
    # Do not fall back to IP-based trust since XFF can be spoofed through the proxy.
    logging.warning("[Security] Blocked mutating request with no origin header from IP: %s", _sanitize_log(_client_ip()))
    return jsonify({"error": "origin_required"}), 403


def _require_deploy_token():
    """Verify Bearer token for deploy endpoints. Returns error response or None."""
    expected_token = os.getenv("DEPLOY_WEBHOOK_TOKEN", "").strip()
    if not expected_token:
        return jsonify({"error": "Deploy webhook not configured (DEPLOY_WEBHOOK_TOKEN not set)"}), 503
    auth = request.headers.get("Authorization", "")
    if not hmac.compare_digest(auth.encode(), f"Bearer {expected_token}".encode()):
        logging.warning("[Security] Deploy webhook: invalid token from %s", _sanitize_log(_client_ip()))
        return jsonify({"error": "Unauthorized"}), 401
    return None


def _read_json_file(path: Path, default=None, retries: int = 3, retry_delay: float = 0.08):
    """Read JSON with small retries to tolerate concurrent writer truncation windows."""
    for attempt in range(retries):
        try:
            with open(path) as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except Exception as e:
            if attempt == retries - 1:
                logging.warning(f"JSON read failed for {path}: {e}")
                return default
            time.sleep(retry_delay * (attempt + 1))
    return default


def _write_json_file(path: Path, data, indent: int = 2):
    """Atomic JSON write: write to temp file then rename to prevent corruption."""
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent)
        # tempfile.mkstemp creates with mode 0600 (owner only).  Widen to
        # 0644 so sibling containers (e.g. nginx in sharks_dashboard,
        # running as a different user) can serve the JSON over the
        # /data/* static path.
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, str(path))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

def _apply_player_overrides(roster: list[dict]) -> list[dict]:
    """Apply manual jersey-number / name overrides from config/player_overrides.json.

    GameChanger occasionally emits empty `number` for fill-in players (e.g.
    Amelia in Spring 2026). The manager can't always fix that at the source,
    so this pipeline step applies a small, version-controlled override map.

    Match key: lowercased 'first last', falling back to lowercased 'first'
    when the last name is blank. No-op when the override file is missing.
    """
    overrides_file = CONFIG_DIR / "player_overrides.json"
    if not overrides_file.exists():
        return roster
    try:
        ov = _read_json_file(overrides_file, default={}) or {}
    except Exception:
        return roster
    num_map = {k.lower(): v for k, v in (ov.get("number_overrides") or {}).items()}
    name_map = {k.lower(): v for k, v in (ov.get("name_overrides") or {}).items()}
    if not num_map and not name_map:
        return roster
    for p in roster or []:
        if not isinstance(p, dict):
            continue
        first = (p.get("first") or "").strip().lower()
        last = (p.get("last") or "").strip().lower()
        keys = []
        if first and last:
            keys.append(f"{first} {last}")
        if first:
            keys.append(first)
        for key in keys:
            if key in num_map and not str(p.get("number") or "").strip():
                override = str(num_map[key]).strip()
                if override and override.upper() != "TBD":
                    p["number"] = override
                    p.setdefault("number_source", "override")
            if key in name_map:
                rename = name_map[key]
                if isinstance(rename, dict):
                    if rename.get("first"):
                        p["first"] = rename["first"]
                    if rename.get("last"):
                        p["last"] = rename["last"]
                break
    return roster


def _enrich_team_with_app_stats(team_data: dict) -> dict:
    """Apply app_stats.json stats to Sharks roster (batting, pitching, fielding).
    Keyed by jersey number. Mutates team_data in place and returns it."""
    # Apply manual overrides first so jersey-number-keyed enrichment below
    # picks up the corrected number.
    try:
        _apply_player_overrides(team_data.get("roster") or [])
    except Exception as _oe:
        logging.warning("[Roster] override apply failed: %s", _oe)
    app_stats_file = SHARKS_DIR / "app_stats.json"
    if not app_stats_file.exists():
        return team_data
    try:
        with open(app_stats_file) as f:
            app_data = json.load(f)
        app_batting = {
            str(p.get("number", "")).strip(): p
            for p in app_data.get("batting", [])
            if str(p.get("number", "")).strip()
        }
        app_pitching = {
            str(p.get("number", "")).strip(): p
            for p in app_data.get("pitching", [])
            if str(p.get("number", "")).strip()
        }
        app_fielding = {
            str(p.get("number", "")).strip(): p
            for p in app_data.get("fielding", [])
            if str(p.get("number", "")).strip()
        }

        applied_batting = 0
        applied_pitching = 0
        applied_fielding = 0
        for player in team_data.get("roster", []):
            num = str(player.get("number", "")).strip()
            if num and num in app_batting:
                app_b = app_batting[num]
                nb = normalize_batting_row(app_b)
                player["batting"] = {
                    "pa": nb["pa"],
                    "ab": nb["ab"],
                    "h": nb["h"],
                    "singles": nb["singles"],
                    "doubles": nb["doubles"],
                    "triples": nb["triples"],
                    "hr": nb["hr"],
                    "bb": nb["bb"],
                    "hbp": nb["hbp"],
                    "so": nb["so"],
                    "rbi": nb["rbi"],
                    "sb": nb["sb"],
                    "r": nb["r"],
                    "sac": nb["sac"],
                    "1b": nb["1b"],
                    "2b": nb["2b"],
                    "3b": nb["3b"],
                    "avg": nb["avg"],
                    "obp": nb["obp"],
                    "slg": nb["slg"],
                    "ops": nb["ops"],
                }
                # Preserve advanced percentages in their native % format for UI consistency.
                existing_adv = player.get("batting_advanced", {}) if isinstance(player.get("batting_advanced"), dict) else {}
                player["batting_advanced"] = {
                    **existing_adv,
                    "gp": _safe_float(app_b.get("gp", existing_adv.get("gp", 0))),
                    "pa": _safe_float(app_b.get("pa", existing_adv.get("pa", nb["pa"]))),
                    "ab": _safe_float(app_b.get("ab", existing_adv.get("ab", nb["ab"]))),
                    "qab": _safe_float(app_b.get("qab", existing_adv.get("qab", 0))),
                    "qab_pct": _safe_float(app_b.get("qab_pct", existing_adv.get("qab_pct", 0))),
                    "pa_per_bb": _safe_float(app_b.get("pa_per_bb", existing_adv.get("pa_per_bb", 0))),
                    "bb_per_k": _safe_float(app_b.get("bb_per_k", existing_adv.get("bb_per_k", 0))),
                    "c_pct": _safe_float(app_b.get("c_pct", existing_adv.get("c_pct", 0))),
                    "hhb": _safe_float(app_b.get("hhb", existing_adv.get("hhb", 0))),
                    "ld_pct": _safe_float(app_b.get("ld_pct", existing_adv.get("ld_pct", 0))),
                    "fb_pct": _safe_float(app_b.get("fb_pct", existing_adv.get("fb_pct", 0))),
                    "gb_pct": _safe_float(app_b.get("gb_pct", existing_adv.get("gb_pct", 0))),
                }
                applied_batting += 1

            if num and num in app_pitching:
                app_p = app_pitching[num]
                np = normalize_pitching_row(app_p)
                player["pitching"] = {
                    "ip": app_p.get("ip", np["ip"]),
                    "gp": _safe_float(app_p.get("gp", 0)),
                    "gs": _safe_float(app_p.get("gs", 0)),
                    "bf": _safe_float(app_p.get("bf", 0)),
                    "np": _safe_float(app_p.get("pitches", app_p.get("np", 0))),
                    "w": _safe_float(app_p.get("w", 0)),
                    "l": _safe_float(app_p.get("l", 0)),
                    "sv": _safe_float(app_p.get("sv", 0)),
                    "svo": _safe_float(app_p.get("svo", 0)),
                    "bs": _safe_float(app_p.get("bs", 0)),
                    "h": np["h"],
                    "r": _safe_float(app_p.get("r", 0)),
                    "er": np["er"],
                    "bb": np["bb"],
                    "so": np["so"],
                    "hr": _safe_float(app_p.get("hr", 0)),
                    "era": np["era"],
                    "whip": np["whip"],
                }
                existing_padv = player.get("pitching_advanced", {}) if isinstance(player.get("pitching_advanced"), dict) else {}
                norm_padv = normalize_pitching_advanced_row(app_p)
                player["pitching_advanced"] = {**existing_padv, **norm_padv}
                applied_pitching += 1

            if num and num in app_fielding:
                app_f = app_fielding[num]
                nf = normalize_fielding_row(app_f)
                player["fielding"] = {
                    "tc": _safe_float(app_f.get("tc", 0)),
                    "a": nf["a"],
                    "po": nf["po"],
                    "fpct": nf["fpct"],
                    "e": nf["e"],
                    "dp": _safe_float(app_f.get("dp", 0)),
                    "tp": _safe_float(app_f.get("tp", 0)),
                }
                applied_fielding += 1

        logging.info(
            "[Enrich] Applied app_stats: batting=%s pitching=%s fielding=%s",
            applied_batting,
            applied_pitching,
            applied_fielding,
        )
    except Exception as e:
        logging.warning(f"app_stats enrichment failed: {e}")
    return team_data


def _supplement_enriched_from_base(team_data: dict):
    """Supplement enriched team data with fields from base team.json that enrichment didn't cover.

    After _enrich_team_with_app_stats replaces batting and maps 12 batting_advanced fields,
    some fields from the original CSV (babip, ba_risp, ps, tb, xbh, etc.) can be lost.
    This reads the base team.json and fills in any missing values.
    """
    base_file = SHARKS_DIR / "team.json"
    if not base_file.exists():
        return
    try:
        with open(base_file) as f:
            base_team = json.load(f)
    except Exception:
        return

    base_by_num = {}
    for bp in base_team.get("roster", []):
        num = str(bp.get("number", "")).strip()
        if num:
            base_by_num[num] = bp

    ADV_SUPPLEMENT = ["babip", "ps", "ps_pa", "tb", "xbh", "two_out_rbi", "ba_risp",
                      "lob", "two_s_three", "two_s_three_pct", "six_plus", "six_plus_pct",
                      "gidp", "gitp"]
    SECTION_SUPPLEMENT = ["catching", "innings_played", "pitching_advanced", "pitching_breakdown"]

    for player in team_data.get("roster", []):
        num = str(player.get("number", "")).strip()
        bp = base_by_num.get(num)
        if not bp:
            continue
        # Fill missing top-level stat sections
        for key in SECTION_SUPPLEMENT:
            if not player.get(key) and bp.get(key):
                player[key] = bp[key]
        # Fill missing batting_advanced fields
        if isinstance(player.get("batting_advanced"), dict) and isinstance(bp.get("batting_advanced"), dict):
            adv = player["batting_advanced"]
            base_adv = bp["batting_advanced"]
            for k in ADV_SUPPLEMENT:
                if adv.get(k) is None and base_adv.get(k) is not None:
                    adv[k] = base_adv[k]
        # Fill missing pitching fields
        if isinstance(player.get("pitching"), dict) and isinstance(bp.get("pitching"), dict):
            p_block = player["pitching"]
            base_p = bp["pitching"]
            for k in ["gp", "gs", "sv", "svo", "bs", "bf", "np", "r", "kl", "hbp", "wp", "pik", "bk", "cs", "sb", "lob", "baa"]:
                if p_block.get(k) is None and base_p.get(k) is not None:
                    p_block[k] = base_p[k]
        elif not player.get("pitching") and bp.get("pitching"):
            player["pitching"] = bp["pitching"]


def _aggregate_opponent_stats_from_games(opponent_slug: str) -> list:
    """Aggregate opponent_batting stats from scorebook game JSON files for a given opponent.
    Returns flattened batting_stats[] rows (ab/h/bb...) for direct use in matchup aggregator."""
    games_dir = SHARKS_DIR / "games"
    if not games_dir.exists():
        return []
    player_acc: dict = {}
    slug_clean = opponent_slug.lower().replace("-", "_").replace(" ", "_")
    for game_file in sorted(games_dir.glob("*.json")):
        if game_file.name == "index.json":
            continue
        try:
            with open(game_file) as f:
                game = json.load(f)
            game_opp = game.get("opponent", "").lower().replace(" ", "_").replace("-", "_")
            # Flexible slug match in either direction
            if slug_clean not in game_opp and game_opp not in slug_clean:
                continue
            logging.info(f"[OpponentStats] Matched game file {game_file.name} for slug '{opponent_slug}'")
            for p in game.get("opponent_batting", []):
                num = str(p.get("number", "")).strip()
                name = p.get("name", "").strip()
                key = num if num else name
                if not key:
                    continue
                b = normalize_batting_row(p)
                if key not in player_acc:
                    player_acc[key] = {"name": name, "number": num, **{k: 0 for k in CANONICAL_BATTING_FIELDS}, "sac": 0}
                acc = player_acc[key]
                for stat in CANONICAL_BATTING_FIELDS:
                    acc[stat] = acc.get(stat, 0) + b.get(stat, 0)
        except Exception as e:
            logging.warning(f"Opponent game-stat aggregation error ({game_file.name}): {e}")

    # Compute derived rates and compatibility aliases so swot_analyzer can consume directly.
    for pdata in player_acc.values():
        ab = pdata.get("ab", 0)
        h = pdata.get("h", 0)
        bb = pdata.get("bb", 0)
        hbp = pdata.get("hbp", 0)
        one_b = pdata.get("1b", 0)
        two_b = pdata.get("2b", 0)
        three_b = pdata.get("3b", 0)
        hr = pdata.get("hr", 0)
        pa = pdata.get("pa", 0) or (ab + bb + hbp + pdata.get("sac", 0))
        tb = one_b + 2 * two_b + 3 * three_b + 4 * hr
        pdata["pa"] = pa
        pdata["avg"] = round(h / ab, 3) if ab > 0 else 0.0
        pdata["obp"] = round((h + bb + hbp) / pa, 3) if pa > 0 else 0.0
        pdata["slg"] = round(tb / ab, 3) if ab > 0 else 0.0
        pdata["ops"] = round(pdata["obp"] + pdata["slg"], 3)
        pdata["singles"] = one_b
        pdata["doubles"] = two_b
        pdata["triples"] = three_b

    result = list(player_acc.values())
    if result:
        logging.info(f"[OpponentStats] Aggregated {len(result)} players for '{opponent_slug}'")
    return result


def _merge_batting_with_scorebook(current_batting: dict, scorebook_batting: dict) -> tuple[dict, bool]:
    """Merge two batting rows, preserving the richer counting stats.
    Rule: use max() per counting field so partial app/web rows cannot zero-out scorebook signal."""
    cur = normalize_batting_row(current_batting or {})
    sb = normalize_batting_row(scorebook_batting or {})

    count_fields = ["pa", "ab", "h", "1b", "2b", "3b", "hr", "bb", "hbp", "so", "rbi", "sb", "r", "sac"]
    merged = {field: max(int(cur.get(field, 0)), int(sb.get(field, 0))) for field in count_fields}

    # Keep singles internally consistent with H/2B/3B/HR.
    merged["1b"] = max(merged["1b"], merged["h"] - merged["2b"] - merged["3b"] - merged["hr"], 0)
    min_pa = merged["ab"] + merged["bb"] + merged["hbp"] + merged["sac"]
    merged["pa"] = max(merged["pa"], min_pa)

    ab = merged["ab"]
    h = merged["h"]
    bb = merged["bb"]
    hbp = merged["hbp"]
    pa = merged["pa"]
    tb = merged["1b"] + 2 * merged["2b"] + 3 * merged["3b"] + 4 * merged["hr"]

    merged["avg"] = round(h / ab, 3) if ab > 0 else 0.0
    merged["obp"] = round((h + bb + hbp) / pa, 3) if pa > 0 else 0.0
    merged["slg"] = round(tb / ab, 3) if ab > 0 else 0.0
    merged["ops"] = round(merged["obp"] + merged["slg"], 3)

    # Compatibility aliases
    merged["singles"] = merged["1b"]
    merged["doubles"] = merged["2b"]
    merged["triples"] = merged["3b"]

    changed = any(int(cur.get(field, 0)) != int(merged.get(field, 0)) for field in count_fields)
    changed = changed or any(round(float(cur.get(k, 0.0)), 3) != round(float(merged.get(k, 0.0)), 3) for k in ("avg", "obp", "slg", "ops"))
    return merged, changed


def _merge_team_with_scorebook_stats(team_data: dict) -> tuple[dict, dict]:
    """Merge aggregated scorebook batting into team roster after app/web enrichment."""
    game_stats = _aggregate_stats_from_games()
    if not game_stats:
        return team_data, {"players_matched": 0, "players_updated": 0, "source_players": 0}

    matched = 0
    updated = 0
    for player in team_data.get("roster", []):
        num = str(player.get("number", "")).strip()
        if not num or num not in game_stats:
            continue
        matched += 1
        scorebook_batting = game_stats[num].get("batting", {})
        merged_batting, changed = _merge_batting_with_scorebook(player.get("batting", {}), scorebook_batting)
        if changed:
            updated += 1
        player["batting"] = merged_batting
        player["games_played"] = max(
            int(_safe_int(player.get("games_played", 0))),
            int(_safe_int(game_stats[num].get("games_played", 0))),
        )

    meta = {"players_matched": matched, "players_updated": updated, "source_players": len(game_stats)}
    logging.info(
        "[Reconcile] scorebook merge complete: matched=%s updated=%s source_players=%s",
        matched,
        updated,
        len(game_stats),
    )
    return team_data, meta


def _collect_pipeline_health() -> dict:
    """Build pipeline health coverage metrics across app/web/game feeds."""
    app_stats_file = SHARKS_DIR / "app_stats.json"
    team_merged_file = SHARKS_DIR / "team_merged.json"
    games_dir = SHARKS_DIR / "games"
    opponents_dir = DATA_DIR / "opponents"

    app_data = {}
    if app_stats_file.exists():
        try:
            with open(app_stats_file) as f:
                app_data = json.load(f)
        except Exception as e:
            logging.warning(f"[Health] Could not read app_stats.json: {e}")

    team_data = {}
    if team_merged_file.exists():
        try:
            with open(team_merged_file) as f:
                team_data = json.load(f)
        except Exception as e:
            logging.warning(f"[Health] Could not read team_merged.json: {e}")

    app_batting = app_data.get("batting", [])
    app_pitching = app_data.get("pitching", [])
    app_fielding = app_data.get("fielding", [])
    team_roster = team_data.get("roster", [])

    games = []
    sharks_rows = []
    opponent_rows = []
    if games_dir.exists():
        for game_file in sorted(games_dir.glob("*.json")):
            if game_file.name == "index.json":
                continue
            try:
                with open(game_file) as f:
                    game = json.load(f)
                games.append(game_file.name)
                sharks_rows.extend(game.get("sharks_batting", []))
                opponent_rows.extend(game.get("opponent_batting", []))
            except Exception as e:
                logging.warning(f"[Health] Could not read game file {game_file.name}: {e}")

    opponent_team_files = 0
    opponent_batting = []
    opponent_pitching = []
    opponent_fielding = []
    if opponents_dir.exists():
        for team_dir in opponents_dir.iterdir():
            if not team_dir.is_dir():
                continue
            team_file = team_dir / "team.json"
            if not team_file.exists():
                continue
            try:
                with open(team_file) as f:
                    td = json.load(f)
                opponent_team_files += 1
                opponent_batting.extend(td.get("batting_stats", []))
                opponent_pitching.extend(td.get("pitching_stats", []))
                opponent_fielding.extend(td.get("fielding_stats", []))
            except Exception as e:
                logging.warning(f"[Health] Could not read opponent team file {team_file}: {e}")

    team_batting_adv_rows = [p.get("batting_advanced", {}) for p in team_roster]
    team_pitching_adv_rows = [p.get("pitching_advanced", {}) for p in team_roster]
    team_catching_rows = [p.get("catching", {}) for p in team_roster]
    team_innings_rows = [p.get("innings_played", {}) for p in team_roster]

    return {
        "generated_at": datetime.now(ET).isoformat(),
        "schema": {
            "batting": CANONICAL_BATTING_FIELDS,
            "batting_advanced": CANONICAL_BATTING_ADV_FIELDS,
            "pitching": CANONICAL_PITCHING_FIELDS,
            "pitching_advanced": CANONICAL_PITCHING_ADV_FIELDS,
            "fielding": CANONICAL_FIELDING_FIELDS,
            "catching": CANONICAL_CATCHING_FIELDS,
            "innings_played": CANONICAL_INNINGS_FIELDS,
        },
        "feeds": {
            "app_stats": {
                "batting_rows": len(app_batting),
                "pitching_rows": len(app_pitching),
                "fielding_rows": len(app_fielding),
                "batting_populated_counts": count_populated_fields(app_batting, CANONICAL_BATTING_FIELDS, normalize_batting_row),
                "batting_advanced_populated_counts": count_populated_fields(app_batting, CANONICAL_BATTING_ADV_FIELDS, normalize_batting_advanced_row),
                "pitching_populated_counts": count_populated_fields(app_pitching, CANONICAL_PITCHING_FIELDS, normalize_pitching_row),
                "pitching_advanced_populated_counts": count_populated_fields(app_pitching, CANONICAL_PITCHING_ADV_FIELDS, normalize_pitching_advanced_row),
                "fielding_populated_counts": count_populated_fields(app_fielding, CANONICAL_FIELDING_FIELDS, normalize_fielding_row),
            },
            "team_merged": {
                "roster_rows": len(team_roster),
                "batting_populated_counts": count_populated_fields([p.get("batting", {}) for p in team_roster], CANONICAL_BATTING_FIELDS, normalize_batting_row),
                "batting_advanced_populated_counts": count_populated_fields(team_batting_adv_rows, CANONICAL_BATTING_ADV_FIELDS, normalize_batting_advanced_row),
                "pitching_populated_counts": count_populated_fields([p.get("pitching", {}) for p in team_roster], CANONICAL_PITCHING_FIELDS, normalize_pitching_row),
                "pitching_advanced_populated_counts": count_populated_fields(team_pitching_adv_rows, CANONICAL_PITCHING_ADV_FIELDS, normalize_pitching_advanced_row),
                "fielding_populated_counts": count_populated_fields([p.get("fielding", {}) for p in team_roster], CANONICAL_FIELDING_FIELDS, normalize_fielding_row),
                "catching_populated_counts": count_populated_fields(team_catching_rows, CANONICAL_CATCHING_FIELDS, normalize_catching_row),
                "innings_played_populated_counts": count_populated_fields(team_innings_rows, CANONICAL_INNINGS_FIELDS, normalize_innings_played_row),
            },
            "games": {
                "game_files": len(games),
                "game_ids": games,
                "sharks_batting_rows": len(sharks_rows),
                "opponent_batting_rows": len(opponent_rows),
                "sharks_batting_populated_counts": count_populated_fields(sharks_rows, CANONICAL_BATTING_FIELDS, normalize_batting_row),
                "opponent_batting_populated_counts": count_populated_fields(opponent_rows, CANONICAL_BATTING_FIELDS, normalize_batting_row),
            },
            "opponents": {
                "team_files": opponent_team_files,
                "batting_rows": len(opponent_batting),
                "pitching_rows": len(opponent_pitching),
                "fielding_rows": len(opponent_fielding),
                "batting_populated_counts": count_populated_fields(opponent_batting, CANONICAL_BATTING_FIELDS, normalize_batting_row),
                "pitching_populated_counts": count_populated_fields(opponent_pitching, CANONICAL_PITCHING_FIELDS, normalize_pitching_row),
                "fielding_populated_counts": count_populated_fields(opponent_fielding, CANONICAL_FIELDING_FIELDS, normalize_fielding_row),
            },
        },
        "required_field_coverage": {
            "batting": count_populated_fields(
                app_batting + [p.get("batting", {}) for p in team_roster] + sharks_rows + opponent_rows + opponent_batting,
                CANONICAL_BATTING_FIELDS,
                normalize_batting_row,
            ),
            "pitching": count_populated_fields(
                app_pitching + [p.get("pitching", {}) for p in team_roster] + opponent_pitching,
                CANONICAL_PITCHING_FIELDS,
                normalize_pitching_row,
            ),
            "fielding": count_populated_fields(
                app_fielding + [p.get("fielding", {}) for p in team_roster] + opponent_fielding,
                CANONICAL_FIELDING_FIELDS,
                normalize_fielding_row,
            ),
        },
    }


def _write_pipeline_health_artifact():
    out = _collect_pipeline_health()
    out_file = SHARKS_DIR / "pipeline_health.json"
    _write_json_file(out_file, out)
    app_rows = out["feeds"]["app_stats"]["batting_rows"]
    team_rows = out["feeds"]["team_merged"]["roster_rows"]
    game_rows = out["feeds"]["games"]["opponent_batting_rows"]
    opp_rows = out["feeds"]["opponents"]["batting_rows"]
    logging.info(
        "[Health] pipeline_health.json updated (app batting rows=%s, team roster=%s, opponent game rows=%s, opponent team batting rows=%s)",
        app_rows,
        team_rows,
        game_rows,
        opp_rows,
    )
    return out


def _record_stats_db_snapshot(team_data: dict, source: str = "sync_cycle", notes: str = ""):
    """Persist a time-series snapshot to the running SQLite stats database."""
    try:
        from stats_db import record_sharks_snapshot

        snapshot_id = record_sharks_snapshot(team_data, source=source, notes=notes)
        logging.info("[DB] Recorded stats snapshot id=%s source=%s", snapshot_id, source)
        return snapshot_id
    except Exception as e:
        logging.warning(f"[DB] Snapshot write skipped: {e}")
        return None


def _load_recent_metric_profiles(limit: int = 30) -> dict[str, list[dict[str, float]]]:
    """
    Load recent historical player metric profiles from stats_history.db.
    Returns: {player_identity_key: [metric_profile, ...]}
    """
    try:
        from stats_db import DB_PATH
    except Exception:
        return {}

    db_path = Path(DB_PATH)
    if not db_path.exists():
        return {}

    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM snapshots ORDER BY id DESC LIMIT ?", (int(limit),))
        snapshot_ids = [int(r[0]) for r in cur.fetchall() if r and r[0] is not None]
        if not snapshot_ids:
            return {}

        placeholders = ",".join("?" for _ in snapshot_ids)
        query = f"""
            SELECT
                p.number, p.first_name, p.last_name, p.display_name,
                bs.pa, bs.bb, bs.so, bs.avg, bs.obp, bs.slg, bs.ops,
                ps.ip, ps.bb, ps.so, ps.era, ps.whip,
                fs.fpct, fs.e
            FROM batting_snapshots bs
            JOIN players p ON p.player_key = bs.player_key
            JOIN pitching_snapshots ps ON ps.player_key = bs.player_key AND ps.snapshot_id = bs.snapshot_id
            JOIN fielding_snapshots fs ON fs.player_key = bs.player_key AND fs.snapshot_id = bs.snapshot_id
            WHERE bs.snapshot_id IN ({placeholders})
        """
        cur.execute(query, snapshot_ids)

        history: dict[str, list[dict[str, float]]] = {}
        for row in cur.fetchall():
            faux_player = {
                "number": row[0],
                "first": row[1] or "",
                "last": row[2] or "",
                "name": row[3] or "",
                "batting": {
                    "pa": row[4] or 0,
                    "bb": row[5] or 0,
                    "so": row[6] or 0,
                    "avg": row[7] or 0.0,
                    "obp": row[8] or 0.0,
                    "slg": row[9] or 0.0,
                    "ops": row[10] or 0.0,
                },
                "pitching": {
                    "ip": row[11] or 0.0,
                    "bb": row[12] or 0,
                    "so": row[13] or 0,
                    "era": row[14] or 0.0,
                    "whip": row[15] or 0.0,
                },
                "fielding": {
                    "fpct": row[16] or 0.0,
                    "e": row[17] or 0,
                },
            }
            key = player_identity_key(faux_player)
            history.setdefault(key, []).append(build_player_metric_profile(faux_player))
        return history
    except Exception as e:
        logging.warning(f"[Validate] Historical profile load failed: {e}")
        return {}
    finally:
        conn.close()


def _detect_threshold_anomalies(team_data: dict) -> list[dict]:
    """Flag players with concerning stat thresholds (no history needed)."""
    alerts = []
    roster = team_data.get("roster", [])
    for player in roster:
        batting = normalize_batting_row(player)
        pa = batting.get("pa", 0)
        if pa < 5:
            continue
        name = f"{player.get('first', '')} {player.get('last', '')}".strip() or player.get("name", "Unknown")
        number = player.get("number", "?")
        ab = batting.get("ab", 0)
        h = batting.get("h", 0)
        so = batting.get("so", 0)
        ba = h / ab if ab > 0 else 0
        k_rate = so / pa if pa > 0 else 0
        player_alerts = []
        if ba < 0.100 and pa >= 8:
            player_alerts.append(f"Very low BA ({ba:.3f}) over {pa} PA")
        if k_rate > 0.50 and pa >= 8:
            player_alerts.append(f"High K-rate ({k_rate:.1%}) over {pa} PA")
        if player_alerts:
            alerts.append({"player": name, "number": number, "alerts": player_alerts})
    return alerts


def _validate_and_write_stat_anomalies(team_data: dict) -> list[dict]:
    """
    Flag outlier stats (>3 SD by default) before writing team_enriched.json.
    Also applies threshold-based detection for teams without enough history.
    """
    z_threshold = float(os.getenv("STATS_OUTLIER_Z_THRESHOLD", "3.0"))
    min_samples = int(os.getenv("STATS_OUTLIER_MIN_SAMPLES", "5"))
    history_limit = int(os.getenv("STATS_OUTLIER_HISTORY_LIMIT", "30"))

    history = _load_recent_metric_profiles(limit=history_limit)
    findings = validate_team_outlier_stats(
        team_data=team_data,
        historical_profiles_by_player=history,
        z_threshold=z_threshold,
        min_history_samples=min_samples,
    )

    threshold_alerts = _detect_threshold_anomalies(team_data)

    out = {
        "generated_at": datetime.now(ET).isoformat(),
        "z_threshold": z_threshold,
        "min_history_samples": min_samples,
        "history_snapshot_limit": history_limit,
        "anomaly_count": len(findings),
        "anomalies": findings,
        "threshold_alerts": threshold_alerts,
        "threshold_alert_count": len(threshold_alerts),
    }
    out_file = SHARKS_DIR / "stats_anomalies.json"
    _write_json_file(out_file, out)

    if findings:
        for player_finding in findings:
            player = player_finding.get("player", {})
            for metric in player_finding.get("outliers", []):
                logging.warning(
                    "[Validate] Outlier flagged for %s (%s): %s current=%s mean=%s std=%s z=%s",
                    player.get("name", "Unknown"),
                    player.get("number", "?"),
                    metric.get("metric"),
                    metric.get("current"),
                    metric.get("mean"),
                    metric.get("stddev"),
                    metric.get("z_score"),
                )
    else:
        logging.info("[Validate] No outlier stats detected before team save.")

    return findings


def get_next_game_time():
    """Parse schedule_manual.json to find the nearest upcoming game. Returns datetime or None."""
    schedule_file = SHARKS_DIR / "schedule_manual.json"
    if not schedule_file.exists():
        return None
    try:
        with open(schedule_file) as f:
            sched = json.load(f)
        now = datetime.now(ET)
        for game in sched.get("upcoming", []):
            if not game.get("is_game"):
                continue
            date_str = game.get("date", "")
            time_str = game.get("time", "12:00 PM")
            if not date_str:
                continue
            try:
                naive_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %I:%M %p")
            except ValueError:
                try:
                    naive_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
                except ValueError:
                    continue
            game_dt = naive_dt.replace(tzinfo=ET)
            # Include games that could still be in progress
            if game_dt > now - timedelta(hours=GAME_DURATION_HOURS):
                return game_dt
    except Exception as e:
        logging.error(f"get_next_game_time error: {e}")
    return None

def check_live_override():
    """A failsafe: if a file named 'LIVE_NOW' exists in the data dir, force LIVE mode."""
    return (DATA_DIR / "LIVE_NOW").exists()

def run_sync_cycle():
    """Executes one full sync of schedule and stats, catching ALL exceptions."""
    if live_tablet.read_arm(DATA_DIR, datetime.now(timezone.utc)):
        # GC SOP: one GC session at a time; the tablet worker owns it while armed.
        logging.info("[Sync] Live tablet armed — sync cycle skipped.")
        return True
    try:
        logging.info("--- Starting Sync Cycle ---")
        _set_sync_stage("starting")

        # 0. Refresh opponent discovery from public org/team feeds.
        try:
            from opponent_discovery import discover_and_persist_opponents
            discovery = discover_and_persist_opponents(
                data_dir=DATA_DIR,
                sharks_team_id=_resolve_critical_env("GC_TEAM_ID", GC_TEAM_ID_DEFAULT),
            )
            missing = len((discovery or {}).get("missing_schedule_opponents", []))
            logging.info(f"[Sync] Opponent discovery refreshed (missing schedule opponents={missing}).")
        except Exception as e:
            logging.warning(f"[Sync] Opponent discovery skipped: {e}")
        
        # Auth cooldown gate — re-checked before EVERY authenticated stage, so
        # a cooldown set mid-cycle (e.g. the schedule scraper hit 2FA) stops
        # the remaining stages from also triggering verification emails.
        def _auth_ok() -> bool:
            if not GC_LIVE_SCRAPE_ENABLED:
                logging.info("[Sync] GC_LIVE_SCRAPE_ENABLED is off — skipping authenticated GC scraper stage (CSV autopull is the data path).")
                return False
            if is_auth_on_cooldown():
                logging.warning("[Sync] Auth on cooldown — skipping authenticated GC scraper stage.")
                return False
            return True

        # 1. Scrape Schedule (requires auth)
        _set_sync_stage("scraping_schedule")
        if _auth_ok():
            logging.info("Scraping Schedule...")
            try:
                sched_scraper = ScheduleScraper()
                sched_scraper.scrape_schedule()
            except Exception as e:
                logging.warning(f"[Sync] Schedule scrape skipped: {e}")
        else:
            logging.info("[Sync] Schedule scrape skipped (auth cooldown).")

        # 1b. Secondary game ingest path (mobile-web box scores -> data/sharks/games/*.json).
        # Keeps scorebook-derived reconciliation alive even when GC app selectors drift.
        try:
            from gc_web_mobile_scraper import sync_recent_games as sync_web_mobile_games

            web_ingest = sync_web_mobile_games(
                team_id=_resolve_critical_env("GC_TEAM_ID", GC_TEAM_ID_DEFAULT),
                season_slug=_resolve_critical_env("GC_SEASON_SLUG", GC_SEASON_SLUG_DEFAULT),
                sharks_team_name=os.getenv("TEAM_NAME", "Sharks"),
                max_games=int(os.getenv("GC_WEB_BOX_MAX_GAMES", "8")),
            )
            logging.info(
                "[Sync] Web box score ingest: target=%s saved=%s skipped=%s failed=%s",
                web_ingest.get("target_games", 0),
                web_ingest.get("saved", 0),
                web_ingest.get("skipped_existing", 0),
                web_ingest.get("failed", 0),
            )
        except Exception as e:
            logging.warning(f"[Sync] Web box score ingest skipped: {e}")
        
        # 2. Scrape Stats (requires auth)
        _set_sync_stage("scraping_stats")
        if _auth_ok():
            logging.info("Scraping Live Stats...")
            try:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as pw:
                    stat_scraper = GameChangerScraper()
                    stat_scraper.login(pw)
                    stat_scraper.scrape_team_stats()

                    # Scrape per-player stats for all opponents (same authenticated session)
                    try:
                        import json as _json
                        _discovery_file = SHARKS_DIR / "opponent_discovery.json"
                        if _discovery_file.exists():
                            _discovery = _json.loads(_discovery_file.read_text(encoding="utf-8"))
                            _opponents = _discovery.get("teams", [])
                            if _opponents:
                                logging.info("[Sync] Scraping opponent season stats (%d teams)...", len(_opponents))
                                stat_scraper.scrape_opponent_season_stats(_opponents)
                    except Exception as _oe:
                        logging.warning("[Sync] Opponent stat scrape failed (non-fatal): %s", _oe)
            except Exception as e:
                logging.warning(f"[Sync] Live stat scrape failed; continuing with fallback data: {e}")
        else:
            logging.info("[Sync] Live stat scrape skipped (auth cooldown).")

        # Merge multi-team stats if available
        try:
            from aggregate_team_stats import main as run_merge
            run_merge()
        except Exception as e:
            logging.warning(f"Aggregate merge skipped: {e}")

        enriched_team_data = None

        _set_sync_stage("enriching")
        # Write team_enriched.json (team_merged + app_stats + scorebook reconciliation)
        try:
            team_file = SHARKS_DIR / ("team_merged.json" if (SHARKS_DIR / "team_merged.json").exists() else "team.json")
            with open(team_file) as f:
                team_data = json.load(f)
            _enrich_team_with_app_stats(team_data)
            _, reconcile_meta = _merge_team_with_scorebook_stats(team_data)
            # Supplement batting_advanced with fields from base team.json that enrichment didn't cover
            _supplement_enriched_from_base(team_data)
            anomaly_findings = _validate_and_write_stat_anomalies(team_data)
            enriched_team_data = team_data
            enriched_file = SHARKS_DIR / "team_enriched.json"
            _write_json_file(enriched_file, team_data)
            logging.info(
                "[Sync] team_enriched.json written (scorebook matched=%s updated=%s, anomalies=%s).",
                reconcile_meta.get("players_matched", 0),
                reconcile_meta.get("players_updated", 0),
                len(anomaly_findings),
            )
        except Exception as e:
            logging.warning(f"team_enriched.json write skipped: {e}")

        _set_sync_stage("analyzing")
        # Re-run SWOT and lineup optimizer with enriched data.
        # A SWOT failure does not fail the cycle, so record it on its own.
        swot_ok = False
        try:
            from swot_analyzer import run_sharks_analysis
            run_sharks_analysis()
            swot_ok = True
            logging.info("[Sync] SWOT analysis refreshed.")
        except Exception as e:
            logging.warning(f"SWOT re-run skipped: {e}")
        _record_run_result("swot", swot_ok)
        try:
            from lineup_optimizer import run as run_lineup
            run_lineup()
            logging.info("[Sync] Lineup optimizer refreshed.")
        except Exception as e:
            logging.warning(f"Lineup re-run skipped: {e}")

        # Practice plan scheduling:
        #  - initial generation waits until 1h after last completed game/practice
        #  - refresh runs 1h before next practice only if new source data is detected
        try:
            from practice_gen import run_scheduled as run_practice_planner

            practice_result = run_practice_planner(force=False)
            logging.info(
                "[Sync] Practice planner: status=%s reason=%s",
                practice_result.get("status"),
                practice_result.get("reason"),
            )
        except Exception as e:
            logging.warning(f"[Sync] Practice planner skipped: {e}")

        # Full-depth GC scrape: all stat tabs, both teams, every game (requires auth).
        if _auth_ok():
            try:
                from gc_full_scraper import GCFullScraper
                full_scraper = GCFullScraper()
                full_result = full_scraper.run_full_sync()
                logging.info(
                    "[Sync] gc_full_scraper: scraped=%s skipped=%s failed=%s team_stats=%s",
                    full_result.get("games_scraped", 0),
                    full_result.get("games_skipped", 0),
                    full_result.get("games_failed", 0),
                    full_result.get("team_stats_scraped", False),
                )
            except Exception as e:
                logging.warning(f"[Sync] gc_full_scraper skipped: {e}")

            # Automated CSV download + ingest (requires auth). Re-check the
            # cooldown in case the full scrape just tripped it.
            try:
                if not _auth_ok():
                    raise RuntimeError("auth cooldown set during this cycle")
                from gc_csv_auto import run_auto_csv
                csv_result = run_auto_csv(headless=True, skip_ingest=False)
                logging.info(
                    "[Sync] gc_csv_auto: downloaded=%s ingest_ok=%s path=%s",
                    csv_result.get("csv_downloaded"),
                    csv_result.get("ingest_success"),
                    csv_result.get("csv_path"),
                )
            except Exception as e:
                logging.warning(f"[Sync] gc_csv_auto skipped: {e}")
                # Fallback: ingest from local CSV if available
                _csv_ingest_from_local()
        else:
            logging.info("[Sync] gc_full_scraper + gc_csv_auto skipped (auth cooldown).")
            # Fallback: ingest from local CSV when auth is unavailable
            _csv_ingest_from_local()

        _set_sync_stage("finalizing")

        # NotebookLM payload rebuild with all new data.
        try:
            from notebooklm_sync import prepare_notebooklm_payload
            prepare_notebooklm_payload()
            logging.info("[Sync] NotebookLM payload refreshed.")
        except Exception as e:
            logging.warning(f"[Sync] notebooklm_sync skipped: {e}")

        # Refresh pipeline coverage metrics artifact
        try:
            _write_pipeline_health_artifact()
        except Exception as e:
            logging.warning(f"[Health] pipeline artifact write skipped: {e}")

        # Persist running historical snapshot DB.
        if isinstance(enriched_team_data, dict):
            _record_stats_db_snapshot(enriched_team_data, source="sync_cycle")

        # Push voice script to Modal for GPU synthesis
        try:
            modal_url = _resolve_secret("MODAL_VOICE_WEBHOOK_URL") or os.getenv("MODAL_VOICE_WEBHOOK_URL", "")
            if modal_url:
                ctx = _load_voice_context()
                script = _build_voice_overview_text(ctx)
                if script:
                    r = requests.post(modal_url, json={"script": script}, timeout=30)
                    logging.info("[Voice] Modal push %s: %s", r.status_code, r.text[:120])
                else:
                    logging.debug("[Voice] Skipping Modal push — no voice script generated")
        except Exception as e:
            logging.warning("[Voice] Modal push skipped: %s", e)

        _set_sync_stage("idle")
        _SYNC_STATUS["last_completed"] = datetime.now(ET).isoformat()
        _record_run_result("sync", True)
        logging.info("--- Sync Cycle Complete ---")
        return True
    except Exception as e:
        msg = f"Fatal Error in sync cycle: {e}\n{traceback.format_exc()}"
        logging.error(msg)
        send_alert(f"Sync Daemon encountered a critical crash: {str(e)}")
        _record_run_result("sync", False)
        return False

# ---------------------------------------------------------
# API SERVER (Flask)
# ---------------------------------------------------------
from flask import Flask, Response, jsonify, request, send_from_directory
from flask_cors import CORS
import threading
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, HTTPException

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_JSON_BODY_BYTES
app.config["JSONIFY_PRETTYPRINT_REGULAR"] = False
# always_send=False: without it flask-cors stamps the first allowed origin
# onto every response, including requests that carry no Origin header.
CORS(app, origins=CORS_ORIGINS, always_send=False)
_MUTATE_RATE_LOCK = threading.Lock()

_API_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "X-Permitted-Cross-Domain-Policies": "none",
}

PRACTICE_NEED_DRILLS = {
    "plate_discipline": [
        {"name": "Two-Strike Battle Rounds", "duration_min": 15, "goal": "Reduce chase + strikeout rate under pressure."},
        {"name": "Zone Recognition Front Toss", "duration_min": 12, "goal": "Improve swing decisions and walk quality."},
    ],
    "contact_on_base": [
        {"name": "Short-Bat Contact Circuit", "duration_min": 15, "goal": "Increase barrel control and line-drive contact."},
        {"name": "QAB Challenge (team)", "duration_min": 12, "goal": "Raise quality-at-bat rate and OBP."},
    ],
    "slugging_power": [
        {"name": "Gap-to-Gap Tee Progression", "duration_min": 15, "goal": "Build extra-base contact mechanics."},
        {"name": "Launch-Point Soft Toss", "duration_min": 12, "goal": "Improve damage on hittable pitches."},
    ],
    "defense_reliability": [
        {"name": "Rapid Fire Ground Ball Transfer", "duration_min": 15, "goal": "Reduce clean-handling and throw errors."},
        {"name": "Communication Fly Ball Grid", "duration_min": 12, "goal": "Improve first-step reads and calls."},
    ],
    "pitch_command": [
        {"name": "3-Spot Command Ladder", "duration_min": 15, "goal": "Lower BB/IP and improve first-pitch strike quality."},
        {"name": "Pressure Count Bullpen", "duration_min": 12, "goal": "Execute in hitter counts and two-strike counts."},
    ],
    "baserunning_iq": [
        {"name": "Jump + Read Leads", "duration_min": 12, "goal": "Improve first-step timing and steal decisions."},
        {"name": "First-to-Third Decisions", "duration_min": 12, "goal": "Better round-and-read choices at game speed."},
    ],
}


_SLUG_RE = re.compile(r'^[A-Za-z0-9_-]{1,80}$')


def _validate_path_slug(value: str, label: str = "slug"):
    """Return None if valid, else a (response, status) error tuple."""
    if not value or not _SLUG_RE.match(value):
        logging.warning(f"[Security] Rejected invalid {label}: {value!r}")
        return jsonify({"error": "invalid_parameter"}), 400
    return None


def _is_trusted_proxy() -> bool:
    """True when the direct peer is a private/loopback address (e.g. nginx on same host)."""
    try:
        ip_obj = ipaddress.ip_address((request.remote_addr or "").strip())
        return ip_obj.is_private or ip_obj.is_loopback
    except Exception:
        return False


def _normalized_request_host() -> str:
    # Only trust X-Forwarded-Host from a trusted reverse proxy (same guard as _client_ip)
    xfh = request.headers.get("X-Forwarded-Host") if _is_trusted_proxy() else None
    host = (xfh or request.host or "").split(",")[0].strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        # IPv6 host format: [::1]:5000
        closing = host.find("]")
        return host[1:closing] if closing > 0 else host
    return host.split(":")[0].strip()


def _is_mutating_api_request() -> bool:
    return request.path.startswith("/api/") and request.method.upper() in MUTATING_METHODS


_MUTATE_RATE_MAX_KEYS = 500  # hard cap on tracked IPs to bound memory
_LAST_EVICTION: float = 0.0
_EVICT_INTERVAL_SEC = 30

def _guard_mutating_rate_limit():
    """In-app write throttle as defense-in-depth if edge limits are bypassed.
    Returns (response, status) tuple when blocked, else None."""
    global _LAST_EVICTION
    if not _is_mutating_api_request():
        return None

    now_ts = time.time()
    key = f"{_client_ip()}:{request.path}"
    window_floor = now_ts - MUTATE_RATE_WINDOW_SEC

    with _MUTATE_RATE_LOCK:
        # Evict stale keys at most once per interval (avoid O(n) scan per request)
        if now_ts - _LAST_EVICTION > _EVICT_INTERVAL_SEC:
            stale_before = now_ts - (MUTATE_RATE_WINDOW_SEC * 2)
            stale_keys = [k for k, v in _MUTATE_RATE_BUCKETS.items() if not v or v[-1] < stale_before]
            for stale_key in stale_keys:
                _MUTATE_RATE_BUCKETS.pop(stale_key, None)
            _LAST_EVICTION = now_ts

        # Hard cap: if still too many keys, reject new ones to prevent memory abuse
        bucket = _MUTATE_RATE_BUCKETS.get(key, [])
        if not bucket and len(_MUTATE_RATE_BUCKETS) >= _MUTATE_RATE_MAX_KEYS:
            resp = jsonify({"error": "rate_limited", "scope": "global"})
            resp.headers["Retry-After"] = str(MUTATE_RATE_WINDOW_SEC)
            return resp, 429

        bucket = [ts for ts in bucket if ts >= window_floor]
        if len(bucket) >= MUTATE_RATE_MAX:
            retry_after = max(1, int(MUTATE_RATE_WINDOW_SEC - (now_ts - bucket[0])))
            resp = jsonify({
                "error": "rate_limited",
                "scope": "mutating",
                "window_seconds": MUTATE_RATE_WINDOW_SEC,
                "max_requests": MUTATE_RATE_MAX,
            })
            resp.headers["Retry-After"] = str(retry_after)
            return resp, 429
        bucket.append(now_ts)
        _MUTATE_RATE_BUCKETS[key] = bucket
    return None


@app.before_request
def _security_before_request():
    host = _normalized_request_host()
    if host and ALLOWED_HOSTS and host not in ALLOWED_HOSTS:
        logging.warning(f"[Security] Blocked request with disallowed host header: {host}")
        return jsonify({"error": "invalid_host"}), 400

    max_bytes = MAX_JSON_BODY_BYTES
    if request.path.startswith("/api/announcer/render-complete/"):
        max_bytes = MAX_AUDIO_UPLOAD_BYTES
        request.max_content_length = max_bytes
    elif _MEDIA_UPLOAD_PATH_RE.match(request.path):
        max_bytes = MAX_MEDIA_UPLOAD_BYTES
        request.max_content_length = max_bytes
    content_length = request.content_length
    if content_length is not None and content_length > max_bytes:
        return jsonify({"error": "payload_too_large", "max_bytes": max_bytes}), 413

    # Team-password gate first: nothing under /api/ answers without a
    # session (or a machine credential) once DUGOUT_APP_PASSWORD is set.
    locked = _guard_app_session()
    if locked:
        return locked

    if _is_mutating_api_request():
        limited = _guard_mutating_rate_limit()
        if limited:
            return limited
        # Central shared-secret gate: covers every mutating /api route,
        # including multipart ones (/api/announcer/csv-import) and the
        # render-queue PATCH that bypass _guard_mutating_request().
        return _guard_write_token()
    return None


@app.after_request
def _security_after_request(response):
    for key, value in _API_SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    if request.path.startswith("/api/"):
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        response.headers.setdefault("Cache-Control", "no-store")
    response.headers.pop("Server", None)
    return response


@app.errorhandler(RequestEntityTooLarge)
def _handle_too_large(_exc):
    return jsonify({"error": "payload_too_large", "max_bytes": MAX_JSON_BODY_BYTES}), 413


@app.errorhandler(BadRequest)
def _handle_bad_request(_exc):
    return jsonify({"error": "bad_request"}), 400


@app.errorhandler(Exception)
def _handle_unexpected_error(exc):
    if isinstance(exc, HTTPException):
        return exc
    logging.exception("[API] Unhandled exception: %s", exc)
    return jsonify({"error": "internal_error"}), 500


# ---------------------------------------------------------
# SUB AUTO-DEACTIVATION HELPERS
# ---------------------------------------------------------
_ROSTER_MANIFEST_CACHE: list | None = None

def _load_roster_manifest():
    """Load core player names from roster_manifest.json (cached after first read)."""
    global _ROSTER_MANIFEST_CACHE
    if _ROSTER_MANIFEST_CACHE is not None:
        return _ROSTER_MANIFEST_CACHE
    mf = SHARKS_DIR / "roster_manifest.json"
    if not mf.exists():
        return []
    with open(mf) as f:
        data = json.load(f)
    _ROSTER_MANIFEST_CACHE = [n.strip().lower() for n in data.get("core_players", [])]
    return _ROSTER_MANIFEST_CACHE


def _load_sub_tracker():
    """Load sub activation tracker (timestamps)."""
    tracker_file = SHARKS_DIR / "sub_tracker.json"
    return _read_json_file(tracker_file, default={})


def _save_sub_tracker(tracker):
    _write_json_file(SHARKS_DIR / "sub_tracker.json", tracker)


def _is_core_player(name):
    core = _load_roster_manifest()
    return name.strip().lower() in core


def auto_deactivate_subs():
    """After a game day, deactivate all non-core players and record in sub_tracker."""
    schedule_file = SHARKS_DIR / "schedule_manual.json"
    availability_file = SHARKS_DIR / "availability.json"

    if not schedule_file.exists() or not availability_file.exists():
        return

    # Without a roster_manifest.json listing core players, _is_core_player()
    # returns False for everyone — and this function would then deactivate
    # every player, leaving an empty active roster.  Skip when we can't
    # distinguish subs from starters.
    if not _load_roster_manifest():
        return

    with open(schedule_file) as f:
        sched = json.load(f)
    with open(availability_file) as f:
        avail = json.load(f)

    # Find the most recent past game
    past_games = sched.get("past", [])
    if not past_games:
        return
        
    # Sort past games by date descending to get the literal last game
    past_games.sort(key=lambda x: x.get("date", ""), reverse=True)
    last_game = past_games[0]
    last_game_date_str = last_game.get("date", "")[:10]  # yyyy-mm-dd
    
    if not last_game_date_str:
        return
        
    # If the last game's date is strictly before today (in ET), we are post-game day.
    today_str = datetime.now(ET).strftime("%Y-%m-%d")
    is_post_game_day = last_game_date_str < today_str

    if not is_post_game_day:
        return

    tracker = _load_sub_tracker()
    changed = False

    for name, status in list(avail.items()):
        if _is_core_player(name):
            continue
        # If the sub is currently active
        if status is True or (isinstance(status, dict) and status.get("available")):
            # Check if we ALREADY auto-deactivated them for this specific game to avoid spamming
            already_deactivated = isinstance(tracker.get(name), dict) and tracker[name].get("deactivated_after_game") == last_game_date_str
            if not already_deactivated:
                # Deactivate this sub
                avail[name] = False
                tracker[name] = {
                    "last_active": datetime.now(ET).isoformat(),
                    "auto_deactivated": True,
                    "deactivated_after_game": last_game_date_str
                }
                logging.info(f"Auto-deactivated sub: {name} (last game was on {last_game_date_str})")
                changed = True

    if changed:
        _write_json_file(availability_file, avail)
        _save_sub_tracker(tracker)

@app.route('/api/recent-subs', methods=['GET'])
def handle_recent_subs():
    """Return recently auto-deactivated subs (within last 14 days)."""
    tracker = _load_sub_tracker()
    cutoff = (datetime.now(ET) - timedelta(days=14)).isoformat()
    recent = []
    for name, info in tracker.items():
        if isinstance(info, dict) and info.get("last_active", "") >= cutoff:
            recent.append({"name": name, **info})
    recent.sort(key=lambda x: x.get("last_active", ""), reverse=True)
    return jsonify(recent)


@app.route('/api/availability', methods=['GET', 'POST'])
def handle_availability():
    availability_file = SHARKS_DIR / "availability.json"

    if request.method == 'POST':
        blocked = _guard_mutating_request()
        if blocked:
            return blocked
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "invalid_json_object"}), 400
        if len(data) > 60:
            return jsonify({"error": "payload_too_large"}), 400
        for k, v in data.items():
            if not isinstance(k, str) or len(k) > 80:
                return jsonify({"error": "invalid_player_name"}), 400
            if not isinstance(v, bool):
                return jsonify({"error": "values_must_be_boolean"}), 400

        # Track sub activations in sub_tracker
        old_avail = _read_json_file(availability_file, default={})

        tracker = _load_sub_tracker()
        tracker_changed = False
        for name, new_status in data.items():
            if _is_core_player(name):
                continue
            old_status = old_avail.get(name, False)
            # Sub was just turned ON
            if new_status is True and old_status is not True:
                tracker[name] = {
                    "last_active": datetime.now(ET).isoformat(),
                    "auto_deactivated": False
                }
                tracker_changed = True
        if tracker_changed:
            _save_sub_tracker(tracker)

        _write_json_file(availability_file, data)

        logging.info("Availability updated via API. Re-running analytics tools...")
        try:
            from lineup_optimizer import run as run_lineup
            from swot_analyzer import run_sharks_analysis
            run_lineup()
            run_sharks_analysis()
        except Exception as e:
            logging.error(f"Error re-running tools after update: {e}")
            
        return jsonify({"status": "success"})
    
    # GET logic — return saved availability, back-filling any core players not in the file as True
    saved = _read_json_file(availability_file, default={}) if availability_file.exists() else {}
    # Load roster to fill gaps
    team_data = _read_json_file(SHARKS_DIR / "team_enriched.json", default={}) or \
                _read_json_file(SHARKS_DIR / "team.json", default={}) or {}
    manifest_data = _read_json_file(SHARKS_DIR / "roster_manifest.json", default={}) or {}
    core_names = set(manifest_data.get("core_players", []))
    result = {}
    for p in team_data.get("roster", []):
        name = f"{(p.get('first') or '').strip()} {(p.get('last') or '').strip()}".strip()
        if not name:
            continue
        if name in saved:
            result[name] = saved[name]
        else:
            # Default: core players are available, subs are not
            result[name] = name in core_names
    # Preserve any extra names in saved (e.g. subs manually toggled in)
    for name, val in saved.items():
        if name not in result:
            result[name] = val
    if not result:
        return jsonify(saved)
    return jsonify(result)

def _build_games_feed(include_detail: bool = False) -> list[dict]:
    """Return parsed scorebook games enriched with W/L from schedule.
    Optionally includes per-player batting detail from game JSON files."""
    import re as _re
    games_dir = SHARKS_DIR / "games"
    index_path = games_dir / "index.json"
    schedule_file = SHARKS_DIR / "schedule_manual.json"

    pdf_games = []
    if index_path.exists():
        pdf_games = _read_json_file(index_path, default=[]) or []

    # Load schedule W/L results — also include upcoming games with past dates (self-healing)
    today_str = datetime.now(ET).strftime("%Y-%m-%d")
    sched_results = []
    if schedule_file.exists():
        sched_data = _read_json_file(schedule_file, default={}) or {}
        for g in sched_data.get("past", []):
            if g.get("result"):
                sched_results.append(g)
        # Also include upcoming games that have since passed, even without result
        # so they show up in the feed (result derived from GC data later)
        for g in sched_data.get("upcoming", []):
            g_date = (g.get("date") or "")[:10]
            if g_date and g_date <= today_str and not any(
                sr.get("date", "")[:10] == g_date and
                _re.sub(r'[^a-z0-9]', '', (sr.get("opponent") or "").lower()) in
                _re.sub(r'[^a-z0-9]', '', (g.get("opponent") or "").lower())
                for sr in sched_results
            ):
                sched_results.append(g)

    def _slug(name: str) -> str:
        return _re.sub(r'[^a-z0-9]', '', (name or '').lower())

    # Enrich PDF games with schedule result by fuzzy opponent match
    for game in pdf_games:
        opp_slug = _slug(game.get("opponent", ""))
        for sg in sched_results:
            sg_opp = _clean_opponent_name(sg.get("opponent", ""))
            if _slug(sg_opp) and (_slug(sg_opp) in opp_slug or opp_slug in _slug(sg_opp)):
                if sg.get("result"):
                    game["result"] = sg.get("result", "")
                if sg.get("score"):
                    game["score"] = sg.get("score", "")
                break

    # Load known game results override (tracked in git; authoritative for confirmed games)
    known_results_file = CONFIG_DIR / "known_game_results.json"
    if known_results_file.exists():
        try:
            known_data = _read_json_file(known_results_file, default={}) or {}
            for kr in known_data.get("results", []):
                kr_date = (kr.get("date") or "")[:10]
                if not kr_date or not kr.get("result"):
                    continue
                for game in pdf_games:
                    g_date = (game.get("date") or "")[:10]
                    if g_date == kr_date and not game.get("result"):
                        game["result"] = kr["result"]
                        game["score"] = kr.get("score", "")
                        logging.debug(f"[Feed] Applied known result {kr_date} {kr['result']} to {game.get('game_id')}")
                        break
        except Exception as _ke:
            logging.debug(f"_build_games_feed known_results read error: {_ke}")

    # Self-heal: backfill result/score for PDF games from GC UUID game files by date match
    if games_dir.exists():
        for game in pdf_games:
            if game.get("result") and game.get("score"):
                continue  # already enriched
            g_date = (game.get("date") or "")[:10]
            if not g_date:
                continue
            for gf in games_dir.glob("game_*.json"):
                try:
                    gdata = _read_json_file(gf, default={}) or {}
                    if (gdata.get("date") or "")[:10] != g_date:
                        continue
                    # Verify it's a real GC game file (has sharks block or score)
                    sc = gdata.get("score", {})
                    sh = sc.get("sharks") if isinstance(sc, dict) else None
                    op = sc.get("opponent") if isinstance(sc, dict) else None
                    if sh is None or op is None:
                        continue
                    gc_result = "W" if sh > op else ("L" if sh < op else "T")
                    gc_score_str = gdata.get("score_str") or f"{sh}-{op}"
                    if not game.get("result"):
                        game["result"] = gdata.get("result") or gc_result
                    if not game.get("score"):
                        game["score"] = gc_score_str
                    break
                except Exception:
                    continue

    # Optional detail: attach full player batting data
    if include_detail:
        for entry in pdf_games:
            game_file = games_dir / f"{entry['game_id']}.json"
            if game_file.exists():
                full = _read_json_file(game_file, default={}) or {}
                entry["sharks_batting"] = full.get("sharks_batting", [])

    # Also surface schedule games with results that have no PDF (schedule-only)
    pdf_opps = {_slug(g.get("opponent", "")) for g in pdf_games}
    for sg in sched_results:
        sg_opp = _clean_opponent_name(sg.get("opponent", ""))
        sg_slug = _slug(sg_opp)
        if not any(sg_slug and (sg_slug in po or po in sg_slug) for po in pdf_opps if po):
            pdf_games.append({
                "game_id": f"sched_{sg.get('date','')[:10]}_{sg_slug[:20]}",
                "date": sg.get("date", ""),
                "opponent": sg_opp,
                "sharks_side": sg.get("home_away", ""),
                "result": sg.get("result", ""),
                "score": sg.get("score", ""),
                "sharks_totals": None,
            })

    # --- Also surface new-format games from gc_full_scraper_v2 not in index.json ---
    indexed_ids = {g.get("game_id") for g in pdf_games}
    if games_dir.exists():
        for gf in sorted(games_dir.glob("*.json")):
            if gf.name == "index.json":
                continue
            try:
                gdata = _read_json_file(gf, default={}) or {}
                if gdata.get("source") != "gc_full_scraper_v2":
                    continue
                gid = gdata.get("game_id") or gf.stem
                if gid in indexed_ids:
                    continue
                # Skip GC-scraped games with no actual stat data (future/unplayed games)
                sharks_block = gdata.get("sharks") or {}
                has_any_stats = any(
                    isinstance(v, list) and len(v) > 0
                    for v in sharks_block.values()
                )
                if not has_any_stats:
                    continue
                # Build a summary entry compatible with the dashboard GameCard
                sc = gdata.get("score", {})
                sh = sc.get("sharks") if isinstance(sc, dict) else None
                op = sc.get("opponent") if isinstance(sc, dict) else None
                score_str = f"{sh}-{op}" if sh is not None and op is not None else ""
                # Derive result from score
                result = ""
                if sh is not None and op is not None:
                    result = "W" if sh > op else ("L" if sh < op else "T")
                sharks_batting = sharks_block.get("batting") or []
                totals: dict = {}
                if sharks_batting:
                    def _s(lst, k):
                        try:
                            return sum(int(r.get(k) or 0) for r in lst)
                        except Exception:
                            return 0
                    totals = {
                        "pa": _s(sharks_batting, "pa"),
                        "ab": _s(sharks_batting, "ab"),
                        "h":  _s(sharks_batting, "h"),
                        "doubles": _s(sharks_batting, "doubles"),
                        "triples": _s(sharks_batting, "triples"),
                        "hr":  _s(sharks_batting, "hr"),
                        "rbi": _s(sharks_batting, "rbi"),
                        "r":   _s(sharks_batting, "r"),
                        "bb":  _s(sharks_batting, "bb"),
                        "hbp": _s(sharks_batting, "hbp"),
                        "so":  _s(sharks_batting, "so"),
                        "sb":  _s(sharks_batting, "sb"),
                    }
                pdf_games.append({
                    "game_id":     gid,
                    "date":        gdata.get("date", ""),
                    "opponent":    gdata.get("opponent", ""),
                    "sharks_side": gdata.get("sharks_side", ""),
                    "result":      gdata.get("result", "") or result,
                    "score":       gdata.get("score_str", score_str),
                    "sharks_totals": totals or None,
                    "source":      "gc_full_scraper_v2",
                })
                indexed_ids.add(gid)
            except Exception as _e:
                logging.debug(f"_build_games_feed new-format read error {gf.name}: {_e}")

    # De-duplicate: prefer GC-scraped games over PDF games for the same date
    gc_dates = {g["date"] for g in pdf_games if g.get("source") == "gc_full_scraper_v2" and g.get("date")}
    pdf_games = [g for g in pdf_games if not (
        g.get("source") != "gc_full_scraper_v2" and g.get("date") in gc_dates
    )]

    # Final dedup: collapse any remaining same-date/opponent duplicates (keep first seen)
    _seen_keys: set = set()
    deduped: list = []
    for g in pdf_games:
        key = ((g.get("date") or "")[:10], _slug(g.get("opponent", "")))
        if key not in _seen_keys:
            _seen_keys.add(key)
            deduped.append(g)
    pdf_games = deduped

    pdf_games.sort(key=lambda x: x.get("date", ""), reverse=True)
    return pdf_games


@app.route('/api/games', methods=['GET'])
def handle_games():
    """Return parsed scorebook games enriched with W/L from schedule."""
    include_detail = request.args.get("detail") == "1"
    pdf_games = _build_games_feed(include_detail=include_detail)
    return jsonify(pdf_games)

@app.route('/api/league-players', methods=['GET'])
def handle_league_players():
    """Return an aggregated list of all players from scraped PCLL teams."""
    opponents_dir = DATA_DIR / "opponents"
    league_players = []
    
    if opponents_dir.exists():
        for team_dir in opponents_dir.iterdir():
            if team_dir.is_dir():
                team_file = team_dir / "team.json"
                if team_file.exists():
                    try:
                        with open(team_file, "r") as f:
                            team_data = json.load(f)
                            team_name = team_data.get("team_name", team_dir.name)
                            gc_team_id = team_data.get("gc_team_id", "")
                            
                            for p in team_data.get("roster", []):
                                league_players.append({
                                    "first": p.get("first", ""),
                                    "last": p.get("last", ""),
                                    "number": p.get("number", ""),
                                    "team_name": team_name,
                                    "gc_team_id": gc_team_id
                                })
                    except Exception as e:
                        logging.error(f"Error reading {team_file}: {e}")
    
    # Sort alphabetically by name
    league_players.sort(key=lambda p: (p["first"].lower(), p["last"].lower()))
    return jsonify(league_players)


@app.route('/api/games/<game_id>', methods=['GET'])
def handle_game_detail(game_id):
    """Return full detail for a single game.
    Normalises both legacy (sharks_batting) and new (sharks.batting) formats
    so the dashboard always receives the shape it expects."""
    err = _validate_path_slug(game_id, "game_id")
    if err:
        return err
    game_file = SHARKS_DIR / "games" / f"{game_id}.json"
    if not game_file.exists():
        return jsonify({"error": "Not found"}), 404
    try:
        with open(game_file, encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        logging.error(f"[GameDetail] Failed to read {game_id}: {e}")
        return jsonify({"error": "game_data_unavailable"}), 503

    # Self-heal: if primary file lacks full stats (PDF format), supplement from GC UUID file by date
    if "sharks" not in data and data.get("date"):
        g_date = str(data["date"])[:10]
        gc_dir = SHARKS_DIR / "games"
        for gf in gc_dir.glob("game_*.json"):
            try:
                gdata = _read_json_file(gf, default={}) or {}
                if str(gdata.get("date") or "")[:10] == g_date and "sharks" in gdata:
                    data["sharks"] = gdata["sharks"]
                    # Also copy score/result if missing
                    if not data.get("result") and gdata.get("result"):
                        data["result"] = gdata["result"]
                    if not data.get("score") and gdata.get("score"):
                        data["score"] = gdata["score"]
                    if not data.get("score_str") and gdata.get("score_str"):
                        data["score_str"] = gdata["score_str"]
                    logging.debug(f"[GameDetail] Supplemented {game_id} with GC stats from {gf.name}")
                    break
            except Exception:
                continue

    def _strip_team_totals_row(rows: list) -> list:
        """Remove the AG Grid pinned-bottom team totals row from a batting/adv list.
        The totals row has aria-rowindex=2 (now filtered by scraper i > 2) but may
        survive in older scraped files.  Heuristic: the first row whose PA equals or
        exceeds the sum of all subsequent rows' PA is a totals row, not a player."""
        if not rows or len(rows) < 2:
            return rows
        try:
            first_pa = int(rows[0].get("pa") or 0)
            rest_pa  = sum(int(r.get("pa") or 0) for r in rows[1:])
            # totals row PA == team total == sum of player PAs (allow ±1 rounding)
            if first_pa > 0 and rest_pa > 0 and abs(first_pa - rest_pa) <= 1:
                return rows[1:]
        except Exception:
            pass
        return rows

    # --- Backward-compat bridge: new format → legacy fields ---
    # New format: data["sharks"] = {batting: [...], pitching: [...], ...}
    # Legacy format: data["sharks_batting"] = [...]
    if "sharks" in data and isinstance(data["sharks"], dict):
        sharks_block = data["sharks"]
        if "sharks_batting" not in data:
            data["sharks_batting"] = _strip_team_totals_row(sharks_block.get("batting") or [])
        if "sharks_pitching" not in data:
            data["sharks_pitching"] = sharks_block.get("pitching") or []
        if "sharks_fielding" not in data:
            data["sharks_fielding"] = sharks_block.get("fielding") or []
        # Enrich: expose all stat categories under explicit top-level keys
        for key in ("batting_advanced", "pitching_advanced", "pitching_breakdown",
                    "catching", "innings_played"):
            if key not in data and key in sharks_block:
                raw = sharks_block[key]
                # Strip totals row from batting_advanced too
                if key == "batting_advanced":
                    raw = _strip_team_totals_row(raw or [])
                data[f"sharks_{key}"] = raw

    # --- Opponent stats bridge ---
    if "opponent_stats" in data and isinstance(data["opponent_stats"], dict):
        opp_block = data["opponent_stats"]
        if "opponent_batting" not in data:
            data["opponent_batting"] = opp_block.get("batting") or []
        if "opponent_pitching" not in data:
            data["opponent_pitching"] = opp_block.get("pitching") or []

    # --- Score bridge: {sharks: 11, opponent: 10} → "11-10" string ---
    if isinstance(data.get("score"), dict) and "score_str" not in data:
        sc = data["score"]
        sh = sc.get("sharks")
        op = sc.get("opponent")
        if sh is not None and op is not None:
            data["score_str"] = f"{sh}-{op}"

    return jsonify(data)


def _gc_retry_delay(resp, attempt: int, cap: float = 2.0) -> float:
    """Backoff for a 429/5xx from GC. Honours a numeric Retry-After but never
    waits longer than `cap` — this runs inside a live API request, so a
    hostile or HTTP-date Retry-After must not stall a gunicorn worker."""
    try:
        delay = float(resp.headers.get("Retry-After") or 2 ** attempt)
    except (TypeError, ValueError):
        delay = 2 ** attempt
    return max(0.0, min(delay, cap))


def _fetch_gc_games(team_id: str | None = None) -> list:
    """Games list from GameChanger's public team API; [] on any failure.

    Shared by /api/scoreboard and the /api/schedule fallback so every tab
    agrees on what the next game is.
    """
    team_id = team_id or _resolve_critical_env("GC_TEAM_ID", GC_TEAM_ID_DEFAULT)
    url = f"https://api.team-manager.gc.com/public/teams/{team_id}/games"
    for attempt in range(3):
        try:
            resp = requests.get(url, timeout=10)
            if resp.ok:
                body = resp.json()
                return body if isinstance(body, list) else []
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt < 2:
                    time.sleep(_gc_retry_delay(resp, attempt))
                    continue
            return []
        except Exception as e:
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
            logging.warning(f"[GC games] fetch failed: {e}")
    return []


def _schedule_from_gc_games(games: list, today_str: str) -> dict:
    """Shape GC's public games list like schedule_manual.json."""
    upcoming: list = []
    past: list = []
    for g in games:
        try:
            dt = datetime.fromisoformat(str(g.get("start_ts", "")).replace("Z", "+00:00")).astimezone(ET)
        except Exception:
            continue
        entry = {
            "date": dt.date().isoformat(),
            "time": f"{dt.hour % 12 or 12}:{dt.minute:02d} {dt.strftime('%p')}",
            "opponent": (g.get("opponent_team") or {}).get("name") or "TBD",
            "home_away": g.get("home_away", ""),
            "is_game": True,
            "gc_game_id": str(g.get("id", "")),
            "source": "gamechanger",
        }
        (upcoming if entry["date"] >= today_str else past).append(entry)
    upcoming.sort(key=lambda e: e["date"])
    past.sort(key=lambda e: e["date"], reverse=True)
    return {"upcoming": upcoming, "past": past}


def _pick_scoreboard_target(games: list, now: "datetime", today_str: str):
    """Pick the game to show on the scoreboard.

    Prefer a current in-progress game, then today's game.  Rejects "live"
    games whose start_ts is more than GAME_DURATION_HOURS + 1 ago — GC's
    public API occasionally fails to flip old games from "in_progress" to
    "completed" (observed 8+ days stuck).
    """
    live_game = None
    today_game = None
    for g in games:
        status = str(g.get("game_status", "")).lower()
        start_ts = str(g.get("start_ts", ""))
        game_dt = None
        game_date = ""
        try:
            game_dt = datetime.fromisoformat(start_ts.replace("Z", "+00:00")).astimezone(ET)
            game_date = game_dt.date().isoformat()
        except Exception:
            pass

        if status in ("in_progress", "active", "live"):
            if game_dt is not None:
                hours_since_start = (now - game_dt).total_seconds() / 3600
                if hours_since_start > GAME_DURATION_HOURS + 1:
                    continue  # stale "live" status from GC; keep looking
            live_game = g
            break
        if game_date == today_str and not today_game:
            today_game = g

    return live_game or today_game


@app.route('/api/scoreboard', methods=['GET'])
def handle_scoreboard():
    """Return live/recent scoreboard data from the GC public API.

    Checks for in-progress or today's game, returns score, inning, and
    game status so the frontend can render a real-time scoreboard.
    Falls back to schedule_manual.json for context when no API data."""
    team_id = _resolve_critical_env("GC_TEAM_ID", GC_TEAM_ID_DEFAULT)
    gc_api_base = "https://api.team-manager.gc.com"

    now = datetime.now(ET)
    today_str = now.strftime("%Y-%m-%d")

    # 1. Fetch games list from GC public API
    games = _fetch_gc_games(team_id)

    # 2. Find in-progress game first, then today's game
    target_game = _pick_scoreboard_target(games, now, today_str)

    # 3. Build response
    if not target_game:
        # Fallback: use schedule to show next game info
        sched_file = SHARKS_DIR / "schedule_manual.json"
        if sched_file.exists():
            try:
                sched = _read_json_file(sched_file, default={}) or {}
                for sg in sched.get("upcoming", []):
                    if sg.get("is_game") and (sg.get("date") or "") >= today_str:
                        opponent = _clean_opponent_name(sg.get("opponent", ""))
                        return jsonify({
                            "status": "upcoming",
                            "opponent": opponent,
                            "date": sg.get("date"),
                            "time": sg.get("time"),
                            "home_away": sg.get("home_away"),
                            "message": "No game in progress",
                        })
            except Exception:
                pass
        return jsonify({"status": "no_game", "message": "No game scheduled today"})

    # Parse the target game
    gc_game_id = str(target_game.get("id", ""))
    status = str(target_game.get("game_status", "")).lower()
    score_obj = target_game.get("score") or {}
    opp_info = target_game.get("opponent_team") or {}
    opp_name = (opp_info.get("name") or "Opponent").strip()
    home_away = str(target_game.get("home_away", "")).lower()
    start_ts = str(target_game.get("start_ts", ""))

    # Determine score mapping: GC API uses "team" and "opponent_team"
    team_score = _safe_int(str(score_obj.get("team", 0)))
    opp_score = _safe_int(str(score_obj.get("opponent_team", 0)))

    # If we're the away team, the "team" score is us; if home, same
    # GC API always returns "team" as the team you queried for
    sharks_score = team_score
    opponent_score = opp_score

    # Inning/period info from the game data
    inning = target_game.get("current_inning") or target_game.get("inning")
    inning_half = target_game.get("inning_half") or target_game.get("half")
    linescore = target_game.get("linescore") or target_game.get("line_score")

    # Determine display status
    if status in ("in_progress", "active", "live"):
        display_status = "live"
    elif status == "completed":
        display_status = "final"
    elif status in ("scheduled", "pregame", ""):
        # Empty status = GC knows about the game but it hasn't started
        display_status = "pregame"
    else:
        display_status = "pregame"

    # Derive date and time from start_ts
    game_date_str = today_str
    game_time_str = ""
    try:
        game_dt = datetime.fromisoformat(start_ts.replace("Z", "+00:00")).astimezone(ET)
        game_date_str = game_dt.date().isoformat()
        game_time_str = game_dt.strftime("%I:%M %p").lstrip("0")
    except Exception:
        pass

    result = {
        "status": display_status,
        "gc_game_id": gc_game_id,
        "opponent": opp_name,
        "home_away": home_away,
        "sharks_score": sharks_score,
        "opponent_score": opponent_score,
        "inning": inning,
        "inning_half": inning_half,
        "linescore": linescore,
        "start_ts": start_ts,
        "date": game_date_str,
        "time": game_time_str,
        "game_status_raw": status,
        "fetched_at": now.isoformat(),
    }

    # 4. Try to get richer box-score data from local game files
    try:
        game_date = ""
        try:
            game_dt = datetime.fromisoformat(start_ts.replace("Z", "+00:00")).astimezone(ET)
            game_date = game_dt.date().isoformat()
        except Exception:
            game_date = today_str
        games_dir = SHARKS_DIR / "games"
        if games_dir.exists():
            for gf in games_dir.glob("*.json"):
                if gf.name == "index.json":
                    continue
                try:
                    gdata = _read_json_file(gf, default={}) or {}
                    if (gdata.get("gc_game_id") == gc_game_id or
                        (gdata.get("date") or "")[:10] == game_date):
                        result["sharks_batting"] = _augment_sharks_batting(gdata.get("sharks_batting") or [])
                        result["opponent_batting"] = gdata.get("opponent_batting") or []
                        # Local game files are CSV-import snapshots (final score of a
                        # completed game, or a same-date doubleheader's other game) —
                        # never overwrite a live game's score with one. Doing so showed
                        # a stale/wrong score as current mid-game (SIGN candidate).
                        if display_status != "live":
                            local_score = gdata.get("score")
                            if isinstance(local_score, dict):
                                if local_score.get("sharks") is not None:
                                    result["sharks_score"] = _safe_int(str(local_score["sharks"]))
                                if local_score.get("opponent") is not None:
                                    result["opponent_score"] = _safe_int(str(local_score["opponent"]))
                        break
                except Exception:
                    continue
    except Exception as e:
        logging.debug(f"[Scoreboard] Local game enrichment failed: {e}")

    # 5. Schedule context (time, home/away from our schedule)
    sched_file = SHARKS_DIR / "schedule_manual.json"
    if sched_file.exists():
        try:
            sched = _read_json_file(sched_file, default={}) or {}
            for sg in sched.get("upcoming", []):
                if (sg.get("date") or "")[:10] == today_str:
                    result["time"] = sg.get("time", "") or result.get("time", "")
                    if not result.get("home_away"):
                        result["home_away"] = sg.get("home_away", "")
                    result["opponent"] = _clean_opponent_name(sg.get("opponent", result["opponent"]))
                    break
        except Exception:
            pass

    # 6. Opponent scouting intelligence (spray charts, danger zones)
    opp_slug = _slugify_opponent(result.get("opponent", ""))
    if opp_slug:
        try:
            opp_scouting = _cached_opponent_scouting(opp_slug, result.get("opponent_batting", []))
            result["opponent_scouting"] = opp_scouting
        except Exception as e:
            logging.debug("[Scoreboard] Opponent scouting failed: %s", e)

    # 7. Try to get live play-by-play data from GC events API (current batter, runners, etc.)
    if display_status == "live" and gc_game_id:
        try:
            events_data = _cached_live_events(gc_game_id)
            if events_data:
                result["live_play"] = events_data
        except Exception as e:
            logging.debug("[Scoreboard] Live events fetch failed: %s", e)

    # 8. Derive next_batter from the opponent batting order when the events
    # API didn't supply one. This is the lineup we have on disk (box-score
    # order) — not perfect when subs come in mid-game, but a solid fallback
    # so the PWA can ALWAYS show "AT BAT / ON DECK" while live.
    try:
        live_play = result.get("live_play") or {}
        current_batter = (live_play.get("current_batter") or {})
        if not live_play.get("next_batter") and current_batter:
            opp_batting = result.get("opponent_batting") or []
            if isinstance(opp_batting, list) and opp_batting:
                cur_num = str(current_batter.get("number", "")).strip()
                cur_name = (current_batter.get("name") or "").strip().lower()
                idx = -1
                for i, b in enumerate(opp_batting):
                    bn = str(b.get("number", "")).strip()
                    nm = (b.get("name") or b.get("player") or "").strip().lower()
                    if (cur_num and bn == cur_num) or (cur_name and nm == cur_name):
                        idx = i
                        break
                if idx >= 0 and idx + 1 < len(opp_batting):
                    nxt = opp_batting[idx + 1]
                    nxt_name = nxt.get("name") or nxt.get("player") or ""
                    nxt_num = str(nxt.get("number", "") or "")
                    if nxt_name or nxt_num:
                        live_play["next_batter"] = {"name": nxt_name, "number": nxt_num}
                        result["live_play"] = live_play
    except Exception as e:
        logging.debug("[Scoreboard] next_batter derivation failed: %s", e)

    return jsonify(result)


# TTL caches for expensive scoreboard enrichments (avoid re-computing every 15s poll)
_SCOUTING_CACHE: dict[str, tuple[float, dict]] = {}  # slug -> (expiry_ts, data)
_SCOUTING_CACHE_TTL = 120  # 2 minutes — scouting data is static during a game
_LIVE_EVENTS_CACHE: dict[str, tuple[float, dict | None]] = {}  # game_id -> (expiry_ts, data)
_LIVE_EVENTS_CACHE_TTL = 15  # 15 seconds — match frontend poll interval


def _augment_sharks_batting(game_batting: list) -> list:
    """Merge season rate stats (avg/slg/obp/gb_pct/fb_pct/2b/3b) into per-game batting rows.

    The game-level batting rows only carry counting stats for the current game.
    The BatterCard spray chart and rate-stat display need season totals, so we
    pull them from team_merged.json and overlay them on each player entry.
    """
    if not game_batting:
        return game_batting
    try:
        roster_file = SHARKS_DIR / "team_merged.json"
        if not roster_file.exists():
            return game_batting
        roster_data = _read_json_file(roster_file, default={}) or {}
        roster = roster_data.get("roster", [])
        # Index by jersey number (primary) and lowercase name (fallback)
        by_num: dict[str, dict] = {}
        by_name: dict[str, dict] = {}
        for p in roster:
            num = str(p.get("number", "")).strip()
            name = (p.get("name") or p.get("player") or "").strip().lower()
            if num:
                by_num[num] = p
            if name:
                by_name[name] = p

        augmented = []
        for row in game_batting:
            row = dict(row)  # shallow copy — don't mutate the original
            num = str(row.get("number", "")).strip()
            name = (row.get("name") or row.get("player") or "").strip().lower()
            roster_player = by_num.get(num) or by_name.get(name)
            if roster_player:
                season = roster_player.get("batting") or {}
                adv = roster_player.get("batting_advanced") or {}
                # Overlay season rate stats; keep game counting stats intact
                for key in ("avg", "slg", "obp", "ops"):
                    if key in season:
                        row.setdefault(f"season_{key}", season[key])
                        row[key] = season[key]
                # Canonical double/triple field names expected by BatterCard
                row["2b"] = season.get("2b") or season.get("doubles") or row.get("doubles") or 0
                row["3b"] = season.get("3b") or season.get("triples") or row.get("triples") or 0
                row["gb_pct"] = adv.get("gb_pct") or 0
                row["fb_pct"] = adv.get("fb_pct") or 0
            augmented.append(row)
        return augmented
    except Exception as e:
        logging.debug("[Scoreboard] _augment_sharks_batting failed: %s", e)
        return game_batting


def _cached_opponent_scouting(opp_slug: str, live_batting: list) -> dict:
    """Return cached scouting data, recomputing only when TTL expires."""
    now = time.time()
    cached = _SCOUTING_CACHE.get(opp_slug)
    if cached and cached[0] > now:
        return cached[1]
    data = _build_opponent_scouting(opp_slug, live_batting)
    _SCOUTING_CACHE[opp_slug] = (now + _SCOUTING_CACHE_TTL, data)
    return data


def _cached_live_events(gc_game_id: str) -> dict | None:
    """Return cached live events, re-fetching only when TTL expires."""
    now = time.time()
    cached = _LIVE_EVENTS_CACHE.get(gc_game_id)
    if cached and cached[0] > now:
        return cached[1]
    data = _live_play_from_worker(gc_game_id)
    _LIVE_EVENTS_CACHE[gc_game_id] = (now + _LIVE_EVENTS_CACHE_TTL, data)
    return data


def _slugify_opponent(name: str) -> str:
    """Convert opponent name to a filesystem slug for data lookup."""
    if not name:
        return ""
    slug = re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')
    return slug


def _build_opponent_scouting(opp_slug: str, live_batting: list) -> dict:
    """Build opponent scouting intel: per-player spray zone weights + danger ratings."""
    from stats_normalizer import normalize_batting_row

    # Load opponent team data from scraped files
    opp_dir = DATA_DIR / "opponents" / opp_slug
    opp_team = None
    for fname in ("team_merged.json", "team.json"):
        f = opp_dir / fname
        if f.exists():
            opp_team = _read_json_file(f, default=None)
            if opp_team:
                break

    # Build roster lookup by jersey number and name
    roster_by_num = {}
    roster_by_name = {}
    if opp_team and isinstance(opp_team.get("roster"), list):
        for p in opp_team["roster"]:
            num = str(p.get("number", "")).strip()
            name = (p.get("name") or f"{p.get('first', '')} {p.get('last', '')}").strip().lower()
            if num:
                roster_by_num[num] = p
            if name:
                roster_by_name[name] = p

    # Also try aggregated batting stats
    batting_stats = []
    if opp_team and isinstance(opp_team.get("batting_stats"), list):
        batting_stats = opp_team["batting_stats"]

    # Build per-player scouting cards
    players = []
    seen = set()

    # Merge live batting with historical data
    all_batters = list(live_batting or [])
    for bs in batting_stats:
        num = str(bs.get("number", "")).strip()
        name = (bs.get("name") or "").strip()
        key = num or name.lower()
        if key and key not in seen:
            all_batters.append(bs)
        seen.add(key)

    seen.clear()
    for batter in all_batters:
        name = (batter.get("name") or batter.get("player") or "").strip()
        num = str(batter.get("number", "")).strip()
        key = num or name.lower()
        if key in seen:
            continue
        seen.add(key)

        # Find full stats from roster
        full_stats = roster_by_num.get(num) or roster_by_name.get(name.lower()) or {}
        batting = full_stats.get("batting") or batter.get("batting") or batter
        adv = full_stats.get("batting_advanced") or {}

        # Normalize stats
        norm = normalize_batting_row(batting)
        avg = norm.get("avg", 0) or 0
        slg = norm.get("slg", 0) or 0
        obp = norm.get("obp", 0) or 0
        h = norm.get("h", 0) or 0
        hr = norm.get("hr", 0) or 0
        doubles = norm.get("doubles", 0) or 0
        triples = norm.get("triples", 0) or 0
        singles = max(0, h - doubles - triples - hr)
        bb = norm.get("bb", 0) or 0
        so = norm.get("so", 0) or 0
        pa = norm.get("pa", 0) or norm.get("ab", 0) or 0
        sb = norm.get("sb", 0) or 0

        # Compute spray zone weights (simplified field map)
        total_hits = max(1, singles + doubles + triples + hr)
        s_pct = singles / total_hits
        d_pct = doubles / total_hits
        hr_pct = hr / total_hits

        # Advanced tendencies
        raw_gb = float(adv.get("gb_pct", 0) or 0)
        raw_fb = float(adv.get("fb_pct", 0) or 0)
        gb = raw_gb / 100 if raw_gb > 1 else raw_gb
        fb = raw_fb / 100 if raw_fb > 1 else raw_fb

        zones = {
            "lf": 0.10 + s_pct * 0.05 + d_pct * 0.15 + fb * 0.08,
            "lc": 0.12 + d_pct * 0.15 + s_pct * 0.10,
            "cf": 0.10 + fb * 0.10 + hr_pct * 0.15,
            "rc": 0.12 + d_pct * 0.15 + s_pct * 0.10,
            "rf": 0.10 + s_pct * 0.05 + d_pct * 0.15 + fb * 0.08,
            "if3": 0.12 + gb * 0.15 + s_pct * 0.10,
            "ifm": 0.14 + gb * 0.12 + s_pct * 0.08,
            "if1": 0.12 + gb * 0.15 + s_pct * 0.08,
        }
        # Normalize to 0-1
        max_z = max(zones.values()) or 1
        zones = {k: round(v / max_z, 2) for k, v in zones.items()}

        # Danger rating: 0-100 composite
        danger = min(100, int(
            (avg * 100) * 0.3 +
            (slg * 100) * 0.2 +
            (obp * 100) * 0.2 +
            min(hr * 20, 30) +
            min(sb * 5, 10)
        ))

        # Threat tags
        tags = []
        if avg >= 0.350:
            tags.append("Contact")
        if slg >= 0.500:
            tags.append("Power")
        if bb > so and pa >= 5:
            tags.append("Patient")
        if sb >= 2:
            tags.append("Speed")
        if gb > 0.5:
            tags.append("Grounder")
        if fb > 0.4:
            tags.append("Flyball")

        player_card = {
            "name": name,
            "number": num,
            "avg": round(avg, 3) if avg else None,
            "slg": round(slg, 3) if slg else None,
            "obp": round(obp, 3) if obp else None,
            "h": h, "hr": hr, "bb": bb, "so": so, "sb": sb,
            "pa": pa,
            "zones": zones,
            "danger": danger,
            "tags": tags,
        }
        players.append(player_card)

    # Sort by danger rating descending
    players.sort(key=lambda p: p.get("danger", 0), reverse=True)

    return {
        "opponent": opp_slug,
        "players": players,
        "has_data": len(players) > 0 and any(p.get("pa", 0) > 0 for p in players),
    }


def _live_play_from_worker(gc_game_id: str) -> dict | None:
    """Live play-by-play for the scoreboard, from the dugout-tablet worker.

    gc_live_worker (sharks_sync) parses GC's authenticated game stream into
    data/live_tablet/state.json while a game is armed. Returns None unless that
    state is fresh, so a stale or unarmed feed never masquerades as live.
    """
    payload = live_tablet.build_tablet_payload(DATA_DIR, datetime.now(timezone.utc))
    game = payload.get("game")
    if payload.get("status") != "live" or not game:
        return None

    def _who(p):
        return {"name": p["name"], "number": p["number"]} if p else None

    bases = game.get("bases") or {}
    return {
        "current_batter": _who(payload.get("batter")),
        "next_batter": _who(payload.get("on_deck")),
        "outs": game.get("outs", 0),
        "balls": game.get("balls", 0),
        "strikes": game.get("strikes", 0),
        "runners": {"first": bool(bases.get("1")), "second": bool(bases.get("2")),
                    "third": bool(bases.get("3"))},
        "last_play": game.get("last_play", ""),
    }


def _live_now() -> datetime:
    return datetime.now(timezone.utc)


@app.route('/api/live/tablet', methods=['GET'])
def handle_live_tablet():
    """Dugout tablet feed (docs/live_tablet_contract.md). Session-gated."""
    resp = jsonify(live_tablet.build_tablet_payload(DATA_DIR, _live_now()))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/api/live/status', methods=['GET'])
def handle_live_status():
    """Worker heartbeat for curl checks. Exempt from the team-password gate,
    so it carries codes and counts only."""
    resp = jsonify(live_tablet.public_status(DATA_DIR, _live_now()))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/api/live/arm', methods=['POST'])
def handle_live_arm():
    """Start live GC polling for up to 4 h. Session, Origin, write token and
    the mutating rate limit are all enforced by _security_before_request."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    body = request.get_json(silent=True) or {}
    try:
        hours = float(body.get("hours", live_tablet.ARM_DEFAULT_HOURS))
    except (TypeError, ValueError):
        return jsonify({"error": "hours_must_be_number"}), 400
    if hours != hours:  # NaN
        return jsonify({"error": "hours_must_be_number"}), 400
    doc = live_tablet.arm(DATA_DIR, _live_now(), hours)
    logging.info("[Live] Armed until %s by %s", doc["expires_at"], _sanitize_log(_client_ip()))
    return jsonify({"armed": True, "armed_until": doc["expires_at"]})


@app.route('/api/live/disarm', methods=['POST'])
def handle_live_disarm():
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    live_tablet.disarm(DATA_DIR)
    logging.info("[Live] Disarmed by %s", _sanitize_log(_client_ip()))
    return jsonify({"armed": False})


@app.route('/api/standings', methods=['GET'])
def handle_standings():
    """Return PCLL league standings."""
    # Default label follows the registry season; the file's own label wins.
    league_name = f"PCLL {season_label(GC_SEASON_SLUG_DEFAULT) or 'Majors'} Majors Softball"
    standings: list[dict] = []

    standings_file = DATA_DIR / "pcll_standings.json"
    if standings_file.exists():
        try:
            payload = _read_json_file(standings_file, default={}) or {}
            league_name = payload.get("league") or league_name
            for row in payload.get("standings", []):
                slug = str(row.get("slug", "")).strip().lower()
                record = str(row.get("record", "")).strip()
                w = row.get("w")
                l = row.get("l")
                t = row.get("t", 0)
                if w is None or l is None:
                    rw, rl, rt = _parse_record_parts(record)
                    w = rw
                    l = rl
                    t = rt
                try:
                    w = int(w)
                    l = int(l)
                    t = int(t)
                except Exception:
                    w, l, t = _parse_record_parts(record)
                gp = w + l + t
                pct = round(w / gp, 3) if gp > 0 else 0.0
                standings.append({
                    "slug": slug or "unknown",
                    "team_name": _canonical_team_name(row.get("team_name", slug), slug),
                    "record": f"{w}-{l}" if t == 0 else f"{w}-{l}-{t}",
                    "w": w,
                    "l": l,
                    "t": t,
                    "pct": pct,
                })
        except Exception as e:
            logging.warning(f"Could not parse standings file: {e}")

    # Fallback: build from opponent team.json records when standings file is absent or empty.
    if not standings:
        opponents_dir = DATA_DIR / "opponents"
        if opponents_dir.exists():
            for team_dir in opponents_dir.iterdir():
                if team_dir.is_dir():
                    team_file = team_dir / "team.json"
                    if team_file.exists():
                        try:
                            with open(team_file) as f:
                                td = json.load(f)
                            record = td.get("record", "0-0")
                            w, l, t = _parse_record_parts(record)
                            gp = w + l + t
                            standings.append({
                                "slug": team_dir.name,
                                "team_name": _canonical_team_name(td.get("team_name", team_dir.name), team_dir.name),
                                "record": f"{w}-{l}" if t == 0 else f"{w}-{l}-{t}",
                                "w": w,
                                "l": l,
                                "t": t,
                                "pct": round(w / gp, 3) if gp > 0 else 0.0,
                            })
                        except Exception:
                            pass

    # Force Sharks row to match Games tab source of truth (same parsed + enriched games feed).
    sharks_w = sharks_l = sharks_t = 0
    for g in _build_games_feed(include_detail=False):
        result = str(g.get("result", "")).strip().upper()
        if result == "W":
            sharks_w += 1
        elif result == "L":
            sharks_l += 1
        elif result == "T":
            sharks_t += 1
    sharks_gp = sharks_w + sharks_l + sharks_t
    sharks_pct = round(sharks_w / sharks_gp, 3) if sharks_gp > 0 else 0.0
    sharks_row = {
        "slug": "sharks",
        "team_name": "The Sharks",
        "record": f"{sharks_w}-{sharks_l}" if sharks_t == 0 else f"{sharks_w}-{sharks_l}-{sharks_t}",
        "w": sharks_w,
        "l": sharks_l,
        "t": sharks_t,
        "pct": sharks_pct,
    }
    standings = [s for s in standings if str(s.get("slug", "")).lower() != "sharks"]
    standings.append(sharks_row)

    standings.sort(key=lambda x: (-x["w"], x["l"]))
    payload = {
        "league": league_name,
        "standings": standings,
        "last_updated": datetime.now(ET).isoformat(),
    }
    # Persist a static fallback so nginx can serve the table when this
    # process is rate-limited or down. Only write when standings is
    # non-empty — never overwrite a good cache with garbage.
    if standings:
        try:
            _write_json_file(SHARKS_DIR / "standings.json", payload)
        except Exception as _we:
            logging.warning("[Standings] static cache write failed: %s", _we)
    return jsonify(payload)


@app.route('/api/opponents', methods=['GET'])
def handle_opponents():
    """List all scraped opponent teams.

    Hardened: never returns 500. Persists each successful response to
    /data/sharks/opponents.json so nginx can serve the static fallback
    when this Flask process is down.
    """
    try:
        opponents_dir = DATA_DIR / "opponents"
        teams = []
        if opponents_dir.exists():
            for team_dir in opponents_dir.iterdir():
                if team_dir.is_dir():
                    team_file = team_dir / "team.json"
                    if team_file.exists():
                        try:
                            with open(team_file) as f:
                                td = json.load(f)
                            teams.append({
                                "slug": team_dir.name,
                                "team_name": _canonical_team_name(td.get("team_name", team_dir.name), team_dir.name),
                                "record": td.get("record", {}),
                                "gc_team_id": td.get("gc_team_id", ""),
                                "gc_season_slug": td.get("gc_season_slug", ""),
                                "roster_size": len(td.get("roster", [])),
                                "batting_rows": len(td.get("batting_stats", [])),
                                "pitching_rows": len(td.get("pitching_stats", [])),
                                "public_game_metrics": td.get("public_game_metrics", {}),
                            })
                        except Exception as e:
                            logging.error(f"Error reading opponent {team_dir.name}: {e}")
        teams.sort(key=lambda t: t["team_name"].lower())
        # Persist a static fallback for nginx when this process is down.
        if teams:
            try:
                _write_json_file(SHARKS_DIR / "opponents.json", {
                    "last_updated": datetime.now(ET).isoformat(),
                    "teams": teams,
                })
            except Exception as _we:
                logging.warning("[Opponents] static cache write failed: %s", _we)
        return jsonify(teams)
    except Exception as e:
        logging.error("[Opponents] handler failed: %s", e, exc_info=True)
        return jsonify({"error": "service_unavailable", "reason": str(e), "teams": []}), 503


@app.route('/api/opponents/<slug>', methods=['GET'])
def handle_opponent_detail(slug):
    """Return full data for a single opponent team."""
    err = _validate_path_slug(slug, "opponent_slug")
    if err:
        return err
    team_file = DATA_DIR / "opponents" / slug / "team.json"
    if not team_file.exists():
        return jsonify({"error": "Not found"}), 404
    try:
        with open(team_file) as f:
            team = json.load(f)
    except Exception as e:
        logging.error(f"[OpponentDetail] Failed to read {slug}: {e}")
        return jsonify({"error": "opponent_data_unavailable"}), 503
    team["team_name"] = _canonical_team_name(team.get("team_name", slug), slug)
    return jsonify(team)


@app.route('/api/next-game', methods=['GET'])
def handle_next_game():
    """Return the next upcoming game with opponent slug and matchup URL."""
    sched_file = SHARKS_DIR / "schedule_manual.json"
    if not sched_file.exists():
        return jsonify({"opponent": None, "slug": None, "date": None, "message": "No schedule on file"})
    try:
        with open(sched_file) as f:
            schedule = json.load(f)
    except Exception:
        return jsonify({"opponent": None, "slug": None, "date": None, "message": "Schedule parse error"})
    if not isinstance(schedule, dict):
        return jsonify({"opponent": None, "slug": None, "date": None, "message": "No upcoming games"})
    now = datetime.now(ET)
    disc_file = SHARKS_DIR / "opponent_discovery.json"
    teams_list = []
    if disc_file.exists():
        try:
            with open(disc_file) as f:
                discovery = json.load(f)
            teams_list = discovery.get("teams", []) if isinstance(discovery, dict) else []
        except Exception:
            pass

    for game in schedule.get("upcoming", []):
        if not isinstance(game, dict) or game.get("is_game") is False:
            continue
        date_str = (game.get("date") or "").strip()
        time_str = (game.get("time") or "").strip()
        if not date_str:
            continue
        try:
            date_part = date_str.strip()
            time_part = (time_str or "12:00 PM").strip() or "12:00 PM"
            # Normalise AM/PM spacing: "1:00PM" → "1:00 PM"
            import re as _re_ng
            time_part = _re_ng.sub(r'([AP]M)$', r' \1', time_part.replace(' ', ''))
            start = datetime.strptime(f"{date_part} {time_part}", "%Y-%m-%d %I:%M %p").replace(tzinfo=ET)
        except Exception:
            start = None
        if start and start > now:
            raw_opponent = (game.get("opponent") or "").strip()
            opponent = _clean_opponent_name(raw_opponent)
            # Resolve slug
            slug = None
            for t in teams_list:
                tn = (t.get("team_name") or "").lower()
                if tn and (tn in opponent.lower() or opponent.lower() in tn):
                    slug = t.get("slug")
                    break
            if not slug:
                opp_dir = DATA_DIR / "opponents"
                if opp_dir.exists():
                    name_lower = opponent.lower().replace(" ", "_").replace("-", "_")
                    for d in opp_dir.iterdir():
                        if d.is_dir() and d.name in name_lower:
                            slug = d.name
                            break
            return jsonify({
                "opponent": opponent,
                "slug": slug,
                "date": date_str,
                "time": time_str,
                "home_away": game.get("home_away", ""),
            })
    return jsonify({"opponent": None, "slug": None, "date": None, "message": "No upcoming games"})


@app.route('/api/matchup/<opponent_slug>', methods=['GET'])
def handle_matchup(opponent_slug):
    """Run matchup analysis: Sharks vs a specific opponent."""
    err = _validate_path_slug(opponent_slug, "opponent_slug")
    if err:
        return err
    from swot_analyzer import analyze_matchup, load_team
    our_team = load_team(SHARKS_DIR, prefer_merged=True)
    if not our_team:
        return jsonify({"error": "Sharks team data not found"}), 404

    # Enrich and reconcile Sharks roster so matchup uses complete season stats.
    _enrich_team_with_app_stats(our_team)
    _merge_team_with_scorebook_stats(our_team)
    our_team["team_name"] = _canonical_team_name(our_team.get("team_name", "The Sharks"), "sharks")

    opp_dir = DATA_DIR / "opponents" / opponent_slug
    opp_team = load_team(opp_dir)
    if not opp_team:
        # Try loading directly from team.json
        team_file = DATA_DIR / "opponents" / opponent_slug / "team.json"
        if team_file.exists():
            with open(team_file) as f:
                opp_team = json.load(f)
        else:
            return jsonify({"error": f"Opponent '{opponent_slug}' not found"}), 404
    opp_team["team_name"] = _canonical_team_name(opp_team.get("team_name", opponent_slug), opponent_slug)

    # Determine what data source matchup analysis can use for the opponent.
    # Precedence: opponent team feed -> parsed game history -> none.
    data_source = "none"
    team_json_pa = 0
    if opp_team.get("batting_stats"):
        for row in opp_team.get("batting_stats", []):
            team_json_pa += normalize_batting_row(row).get("pa", 0)
    elif opp_team.get("roster"):
        for row in opp_team.get("roster", []):
            team_json_pa += normalize_batting_row(row).get("pa", 0)

    if team_json_pa >= 5:
        data_source = "opponent_team_json"
    else:
        # Fallback to scorebook history for teams we've already faced.
        opp_game_stats = _aggregate_opponent_stats_from_games(opponent_slug)
        if opp_game_stats:
            opp_team["batting_stats"] = opp_game_stats
            # Also inject batting into roster entries so _team_aggregates roster-first
            # path can pick up stats (it checks roster[].batting before batting_stats[]).
            roster = opp_team.get("roster", [])
            if roster:
                game_by_num = {str(g.get("number", "")).strip(): g for g in opp_game_stats if g.get("number")}
                game_by_name = {g.get("name", "").strip().lower(): g for g in opp_game_stats if g.get("name")}
                for rp in roster:
                    rnum = str(rp.get("number", "")).strip()
                    rname = (rp.get("name") or "").strip().lower()
                    match = game_by_num.get(rnum) or game_by_name.get(rname)
                    if match:
                        game_bat = {k: v for k, v in match.items() if k not in ("name", "number")}
                        existing = rp.get("batting")
                        if not existing:
                            rp["batting"] = game_bat
                        else:
                            # Merge: use max() per counting stat so partial data doesn't zero-out game history
                            for k, v in game_bat.items():
                                cur = existing.get(k, 0)
                                if isinstance(v, (int, float)) and isinstance(cur, (int, float)):
                                    existing[k] = max(cur, v)
                                elif k not in existing or not cur:
                                    existing[k] = v
            data_source = "opponent_game_history"
        elif isinstance(opp_team.get("public_game_metrics"), dict) and opp_team.get("public_game_metrics", {}).get("completed_games", 0) > 0:
            data_source = "opponent_public_games"

    result = analyze_matchup(our_team, opp_team)
    result["data_source"] = data_source
    if isinstance(opp_team.get("public_game_metrics"), dict):
        result["opponent_public_metrics"] = opp_team.get("public_game_metrics", {})
    if result.get("empty"):
        if data_source == "none":
            result["reason"] = "no_opponent_history"
        elif data_source == "opponent_public_games":
            result["reason"] = "no_player_level_history"
            m = opp_team.get("public_game_metrics", {})
            completed = int(m.get("completed_games", 0) or 0)
            rs = m.get("runs_scored_per_game", 0)
            ra = m.get("runs_allowed_per_game", 0)
            hits = m.get("hits_scored_per_game", 0)
            errs = m.get("errors_committed_per_game", 0)
            fir = m.get("first_inning_runs_avg", 0)
            big = m.get("big_inning_rate", 0)
            result["recommendation"] = (
                f"{result.get('recommendation', 'Limited player-level data.')}"
                f" Opponent season profile: {completed} completed games, {rs} RS/G, {ra} RA/G,"
                f" {hits} hits/G, {errs} errors/G, {fir} first-inning runs/G, {round(float(big)*100, 1)}% big-inning rate."
            ).strip()
        elif not result.get("reason"):
            result["reason"] = "insufficient_data"

    # Attach opponent roster for display, sorted alphabetically by first name
    their_roster = [
        {"name": p.get("name", f"{p.get('first','')} {p.get('last','')}".strip()),
         "number": p.get("number", "")}
        for p in opp_team.get("roster", [])
    ]
    their_roster.sort(key=lambda p: (p.get("name") or "").strip().lower())
    result["their_roster"] = their_roster
    return jsonify(result)


def _aggregate_stats_from_games():
    """Aggregate batting stats per player across all parsed game files. Returns dict keyed by jersey number."""
    games_dir = SHARKS_DIR / "games"
    if not games_dir.exists():
        return {}

    player_stats = {}

    for game_file in sorted(games_dir.glob("*.json")):
        if game_file.name == "index.json":
            continue
        try:
            with open(game_file) as f:
                game = json.load(f)
            for player in game.get("sharks_batting", []):
                num = str(player.get("number", "")).strip()
                b = normalize_batting_row(player)
                if not b or not num:
                    continue

                if num not in player_stats:
                    player_stats[num] = {
                        "number": num,
                        "name": player.get("name", ""),
                        "batting": {"pa": 0, "ab": 0, "h": 0, "singles": 0, "doubles": 0,
                                    "triples": 0, "hr": 0, "bb": 0, "hbp": 0, "so": 0,
                                    "sac": 0, "r": 0, "rbi": 0, "sb": 0},
                        "games_played": 0
                    }

                acc = player_stats[num]["batting"]
                for stat in ["pa", "ab", "h", "singles", "doubles", "triples", "hr",
                             "bb", "hbp", "so", "sac", "r", "rbi", "sb"]:
                    acc[stat] = acc.get(stat, 0) + b.get(stat, 0)
                player_stats[num]["games_played"] += 1
        except Exception as e:
            logging.warning(f"Error aggregating game {game_file.name}: {e}")

    # Compute derived stats
    for ps in player_stats.values():
        b = ps["batting"]
        ab = b.get("ab", 0)
        h = b.get("h", 0)
        bb = b.get("bb", 0)
        hbp = b.get("hbp", 0)
        sac = b.get("sac", 0)
        singles = b.get("singles", 0)
        doubles = b.get("doubles", 0)
        triples = b.get("triples", 0)
        hr = b.get("hr", 0)

        b["avg"] = round(h / ab, 3) if ab > 0 else 0.0
        pa = b.get("pa", 0) or (ab + bb + hbp + sac)
        b["obp"] = round((h + bb + hbp) / pa, 3) if pa > 0 else 0.0
        tb = singles + 2 * doubles + 3 * triples + 4 * hr
        b["slg"] = round(tb / ab, 3) if ab > 0 else 0.0
        b["ops"] = round(b["obp"] + b["slg"], 3)

    return player_stats


@app.route('/api/sync/status', methods=['GET'])
def handle_sync_status():
    """Return current sync daemon stage, progress, and milestone info."""
    milestones = [{"id": s, "pct": p, "label": l} for s, p, l in _SYNC_STAGES]
    return jsonify({**_SYNC_STATUS, "milestones": milestones})


_KICK_STATUS: dict = {
    "status": "idle",
    "last_started": "",
    "last_completed": "",
    "last_success": None,
    "error": "",
}
_KICK_LOCK = threading.Lock()


@app.route('/api/sync/kick', methods=['POST'])
def handle_sync_kick():
    """Manually trigger one run_sync_cycle() pass in a background thread.

    For recovery when the sync_daemon container's own 12-hour IDLE loop
    is too slow (e.g. you just fixed a stale-data bug and don't want to
    wait until the next scheduled cycle).

    Two callers, two credentials:
      * CI / operators: the /api/deploy bearer (DEPLOY_WEBHOOK_TOKEN).
      * The dashboard's Manual Sync button: a JSON POST with the normal
        Origin check and X-Dugout-Token, like every other write. It used to
        POST a route that no longer existed and fall through to the cloud job.
    Returns 202 immediately; poll /api/sync/kick/status or /api/health.
    """
    if request.headers.get("Authorization") or not request.is_json:
        auth_err = _require_deploy_token()
        if auth_err:
            return auth_err
    else:
        blocked = _guard_mutating_request() or _guard_write_token(ignore_exempt=True)
        if blocked:
            return blocked

    with _KICK_LOCK:
        if _KICK_STATUS["status"] == "running":
            return jsonify({
                "status": "already_running",
                "since": _KICK_STATUS["last_started"],
            }), 409
        _KICK_STATUS["status"] = "running"
        _KICK_STATUS["last_started"] = datetime.now(ET).isoformat()
        _KICK_STATUS["error"] = ""

    def _run():
        success = False
        err = ""
        try:
            success = bool(run_sync_cycle())
        except Exception as e:  # noqa: BLE001 — last-ditch guard; run_sync_cycle already has its own
            err = str(e)
            logging.exception("[Kick] run_sync_cycle raised uncaught")
        finally:
            with _KICK_LOCK:
                _KICK_STATUS["status"] = "idle"
                _KICK_STATUS["last_completed"] = datetime.now(ET).isoformat()
                _KICK_STATUS["last_success"] = success
                _KICK_STATUS["error"] = err

    threading.Thread(target=_run, daemon=True, name="sync-kick").start()
    return jsonify({"status": "started", "since": _KICK_STATUS["last_started"]}), 202


@app.route('/api/sync/kick/status', methods=['GET'])
def handle_sync_kick_status():
    """Report the most recent kick attempt.  Same token as /api/sync/kick."""
    auth_err = _require_deploy_token()
    if auth_err:
        return auth_err
    with _KICK_LOCK:
        return jsonify(dict(_KICK_STATUS))


_DEPLOY_STATUS: dict = {"status": "idle", "last_triggered": "", "last_completed": "", "error": ""}
_DEPLOY_LOCK = threading.Lock()


def _deploy_webhook_enabled() -> bool:
    """SIGN-007: deploys are Watchtower-driven; build-deploy.yml no longer calls
    /api/deploy. The webhook stays dormant unless DEPLOY_WEBHOOK_ENABLED=1."""
    return os.getenv("DEPLOY_WEBHOOK_ENABLED", "0").strip().lower() in ("1", "true", "yes")


def _guard_deploy_webhook_enabled():
    """404 the deploy webhook when it is switched off (checked before any token)."""
    if _deploy_webhook_enabled():
        return None
    return jsonify({"error": "deploy_webhook_disabled"}), 404


if not _deploy_webhook_enabled():
    logging.info(
        "[Deploy] /api/deploy webhook disabled (DEPLOY_WEBHOOK_ENABLED != 1) — "
        "deploys are Watchtower-driven."
    )


@app.route('/api/deploy', methods=['POST'])
def handle_deploy_webhook():
    """Webhook endpoint for GitHub Actions to trigger a pull + rebuild.

    Secured with a bearer token set via DEPLOY_WEBHOOK_TOKEN env var.
    If no token is configured, the endpoint is disabled for safety.
    Dormant entirely unless DEPLOY_WEBHOOK_ENABLED=1.
    """
    disabled = _guard_deploy_webhook_enabled()
    if disabled:
        return disabled
    auth_err = _require_deploy_token()
    if auth_err:
        return auth_err

    with _DEPLOY_LOCK:
        if _DEPLOY_STATUS["status"] == "deploying":
            return jsonify({"status": "already_deploying", "since": _DEPLOY_STATUS["last_triggered"]}), 409
        _DEPLOY_STATUS["status"] = "deploying"
        _DEPLOY_STATUS["last_triggered"] = datetime.now(ET).isoformat()

    def _run_deploy():
        with _DEPLOY_LOCK:
            _DEPLOY_STATUS["error"] = ""
        try:
            import subprocess
            script = Path(__file__).parent.parent / "scripts" / "deploy.sh"
            result = subprocess.run(
                ["bash", str(script)],
                capture_output=True, text=True, timeout=600,
                cwd=str(Path(__file__).parent.parent),
            )
            if result.returncode != 0:
                # Sanitize stderr — scrub ALL secret-bearing env vars
                stderr_tail = (result.stderr or "Unknown error")[-500:]
                for env_key in os.environ:
                    if any(s in env_key.upper() for s in ("KEY", "TOKEN", "SECRET", "PASSWORD", "COOKIE")):
                        val = os.getenv(env_key, "")
                        if val and val in stderr_tail:
                            stderr_tail = stderr_tail.replace(val, f"<{env_key}>")
                with _DEPLOY_LOCK:
                    _DEPLOY_STATUS["error"] = stderr_tail
                logging.error("[Deploy] Failed (exit %d). See logs for details.", result.returncode)
            else:
                logging.info(f"[Deploy] Success: {result.stdout[-200:]}")
            with _DEPLOY_LOCK:
                _DEPLOY_STATUS["last_completed"] = datetime.now(ET).isoformat()
        except Exception as e:
            with _DEPLOY_LOCK:
                _DEPLOY_STATUS["error"] = str(e)
            logging.error(f"[Deploy] Exception: {e}")
        finally:
            with _DEPLOY_LOCK:
                _DEPLOY_STATUS["status"] = "idle"

    deploy_thread = threading.Thread(target=_run_deploy, daemon=True)
    deploy_thread.start()
    return jsonify({"status": "triggered", "message": "Deploy started in background"}), 202


@app.route('/api/deploy/status', methods=['GET'])
def handle_deploy_status():
    """Check the current deploy status. Requires same bearer token as /api/deploy."""
    disabled = _guard_deploy_webhook_enabled()
    if disabled:
        return disabled
    auth_err = _require_deploy_token()
    if auth_err:
        return auth_err
    with _DEPLOY_LOCK:
        snapshot = dict(_DEPLOY_STATUS)
    return jsonify(snapshot)


@app.route('/api/health', methods=['GET'])
def handle_health():
    """Return pipeline health with staleness detection for each data source.

    Sources are split into *required* (produced by the sync daemon pipeline)
    and *optional* (produced by external tools like gc_app_auto).  Only
    required sources contribute to the ``stale_sources`` warning list shown
    in the dashboard banner.  Optional sources are still reported in the
    per-source detail so operators can inspect them, but missing/stale
    optional files no longer trigger a user-facing warning.
    """
    now = datetime.now(ET)
    # The team snapshot lives under one of three names depending on how far the
    # pipeline got; resolve the same priority chain swot_analyzer.py uses so a
    # CSV-first deployment (which never writes team_enriched.json) is not
    # reported as missing its required team data.
    team_candidates = [
        SHARKS_DIR / "team_enriched.json",
        SHARKS_DIR / "team_merged.json",
        SHARKS_DIR / "team.json",
    ]
    team_file = next((p for p in team_candidates if p.exists()), team_candidates[0])

    # Required: files the sync daemon pipeline directly creates/updates
    required_sources = {
        "team": team_file,
        "swot_analysis": SHARKS_DIR / "swot_analysis.json",
        "lineups": SHARKS_DIR / "lineups.json",
    }
    # Optional: external feed files (gc_app_auto produces these; the daemon
    # consumes them but does not generate them)
    optional_sources = {
        "app_stats": SHARKS_DIR / "app_stats.json",
        "schedule": SHARKS_DIR / "schedule_manual.json",
    }
    # pipeline_health.json is only written by the legacy live-scrape cycle
    # (SIGN-008 keeps that off by default), so it can only be *required* when
    # live scraping is actually enabled — otherwise it is stale forever.
    if GC_LIVE_SCRAPE_ENABLED:
        required_sources["pipeline_health"] = SHARKS_DIR / "pipeline_health.json"
    else:
        optional_sources["pipeline_health"] = SHARKS_DIR / "pipeline_health.json"
    result = {
        "checked_at": now.isoformat(),
        "stale_sources": [],
        "sources": {},
        # Lets the PWA know whether it must send X-Dugout-Token on writes.
        "write_token_required": bool(_write_token_expected()),
    }
    for name, path in {**required_sources, **optional_sources}.items():
        is_required = name in required_sources
        if not path.exists():
            result["sources"][name] = {
                "exists": False, "stale": True, "required": is_required, "file": path.name,
            }
            if is_required:
                result["stale_sources"].append(name)
            continue
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=ET)
        age_hours = (now - mtime).total_seconds() / 3600
        stale = age_hours > OPS_STALE_HOURS
        result["sources"][name] = {
            "exists": True,
            "last_updated": mtime.isoformat(),
            "age_hours": round(age_hours, 1),
            "stale": stale,
            "required": is_required,
            "file": path.name,
        }
        if stale and is_required:
            result["stale_sources"].append(name)

    # File mtimes above are refreshed by every sync cycle even when no GC data
    # arrives, so they cannot show a broken pull. Where the nightly autopull
    # runs, report its last *successful* pull and its last outcome.
    autopull_db = SHARKS_DIR.parent / "autopull" / "autopull_state.db"
    if autopull_db.exists():
        entry = _autopull_health(autopull_db, now, OPS_STALE_HOURS)
        result["sources"]["gc_autopull"] = entry
        if entry["stale"]:
            result["stale_sources"].append("gc_autopull")

    # File mtimes above move whenever a cycle rewrites team_enriched.json,
    # even when GameChanger itself did not. The ingest stamp inside team.json
    # is the last time that file was actually written from a GC export.
    changed_at = _gc_content_changed_at()
    age = _hours_since(changed_at, now)
    result["gc_data_changed_at"] = changed_at
    result["gc_data_age_hours"] = None if age is None else round(age, 1)
    result["game_day_stale_hours"] = GAME_DAY_STALE_HOURS
    result["game_day_stale"] = age is None or age > GAME_DAY_STALE_HOURS
    runs = _read_run_status()
    result["sync"] = runs["sync"]
    result["swot"] = runs["swot"]
    if "team" in result["sources"]:
        result["sources"]["team"]["content_updated"] = changed_at
    return jsonify(result)


def _parse_et(stamp: str) -> datetime | None:
    try:
        ts = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=ET)
    return ts


def _hours_since(stamp: str | None, now: datetime) -> float | None:
    if not isinstance(stamp, str) or not stamp:
        return None
    ts = _parse_et(stamp)
    if ts is None:
        return None
    return (now - ts).total_seconds() / 3600


def _gc_content_changed_at() -> str | None:
    """Ingest stamp from team.json, not the mtime of a derived file."""
    path = SHARKS_DIR / "team.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    stamp = payload.get("last_updated")
    return stamp if isinstance(stamp, str) and stamp else None


def _blank_run_status() -> dict:
    return {
        "sync": {"ok": None, "at": None},
        "swot": {"ok": None, "at": None},
    }


def _coerce_run_entry(raw) -> dict:
    if not isinstance(raw, dict):
        return {"ok": None, "at": None}
    ok = raw.get("ok")
    at = raw.get("at")
    return {
        "ok": ok if isinstance(ok, bool) else None,
        "at": at if isinstance(at, str) and at else None,
    }


def _read_run_status() -> dict:
    path = SHARKS_DIR / RUN_STATUS_NAME
    blank = _blank_run_status()
    if not path.exists():
        return blank
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return blank
    if not isinstance(raw, dict):
        return blank
    return {
        "sync": _coerce_run_entry(raw.get("sync")),
        "swot": _coerce_run_entry(raw.get("swot")),
    }


def _record_run_result(kind: str, ok: bool) -> None:
    """Persist the last sync or SWOT outcome where the API container can read it.

    The sync worker and the gunicorn API are different processes. They share
    the data directory, so a small JSON file is the status, not process memory.
    """
    if kind not in ("sync", "swot"):
        return
    status = _read_run_status()
    status[kind] = {"ok": bool(ok), "at": datetime.now(ET).isoformat()}
    try:
        _write_json_file(SHARKS_DIR / RUN_STATUS_NAME, status)
    except Exception as exc:
        logging.warning("[Health] could not record %s result: %s", kind, exc)


def _autopull_health(db_path: Path, now: datetime, threshold_hours: float) -> dict:
    """Stale unless the last finished autopull succeeded within the threshold."""
    entry = {"exists": True, "required": True, "stale": True, "file": db_path.name}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            last_ok = conn.execute(
                "SELECT MAX(COALESCE(completed_at, started_at)) FROM runs "
                "WHERE outcome = 'success'"
            ).fetchone()[0]
            last = conn.execute(
                "SELECT outcome, failure_reason FROM runs "
                "WHERE outcome != 'in_progress' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        entry["error"] = str(e)
        return entry
    if last:
        entry["last_outcome"], entry["last_failure_reason"] = last
    if last_ok:
        ts = datetime.fromisoformat(last_ok)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=ET)
        age_hours = (now - ts).total_seconds() / 3600
        entry["last_updated"] = ts.isoformat()
        entry["age_hours"] = round(age_hours, 1)
        entry["stale"] = bool(age_hours > threshold_hours
                              or (last and last[0] != "success"))
    return entry


@app.route('/api/auth/login', methods=['POST'])
def handle_auth_login():
    """Exchange the team password for the `dugout_session` cookie (204).

    Rate limited like every write (MUTATE_RATE_MAX per IP per minute) plus a
    fixed delay on a wrong password; Origin-checked like every JSON write.
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    expected = _app_password()
    if not expected:
        return Response(status=204)  # gate off: nothing to unlock
    body = request.get_json(silent=True)
    presented = str(body.get("password") or "").strip() if isinstance(body, dict) else ""
    if not hmac.compare_digest(presented.encode(), expected.encode()):
        time.sleep(APP_LOGIN_FAIL_DELAY_SEC)
        logging.warning("[Security] Wrong team password from %s", _sanitize_log(_client_ip()))
        return jsonify({"error": "bad_password"}), 401
    resp = Response(status=204)
    resp.set_cookie(
        APP_SESSION_COOKIE, _app_session_value(),
        max_age=APP_SESSION_MAX_AGE, path="/",
        httponly=True, samesite="Lax", secure=_request_is_https(),
    )
    return resp


@app.route('/api/auth/check', methods=['GET'])
def handle_auth_check():
    """204 when the session cookie is valid (or the gate is off), else 401.
    nginx's auth_request for /data/, clips and music asks this."""
    if (not _app_password() or _has_app_session()
            or _presents_valid_worker_token() or _presents_valid_deploy_bearer()):
        return Response(status=204)
    return jsonify({"error": "auth_required"}), 401


@app.route('/api/auth/logout', methods=['POST'])
def handle_auth_logout():
    """Clear the session cookie (204). No Origin/JSON check: it can only
    remove the caller's own cookie."""
    resp = Response(status=204)
    resp.delete_cookie(
        APP_SESSION_COOKIE, path="/",
        httponly=True, samesite="Lax", secure=_request_is_https(),
    )
    return resp


@app.route('/api/auth/verify', methods=['POST'])
def handle_auth_verify():
    """Validate a write token the user typed into the PWA.

    Mutating verb on /api/, so _security_before_request's central
    _guard_write_token() has already rejected a missing/bad token by the time
    this body runs; the Origin check still applies like every other write.
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    return jsonify({"ok": True})


@app.route('/api/h2h/<opponent_slug>', methods=['GET'])
def handle_h2h(opponent_slug):
    """Return head-to-head game history and W-L summary against an opponent."""
    err = _validate_path_slug(opponent_slug, "opponent_slug")
    if err:
        return err
    try:
        from stats_db import get_h2h_summary
        summary = get_h2h_summary(opponent_slug)
        return jsonify(summary)
    except Exception as e:
        logging.warning(f"[H2H] query failed for '{opponent_slug}': {e}")
        return jsonify({"error": "H2H data unavailable", "games": [], "games_played": 0}), 503


@app.route('/api/team', methods=['GET'])
def handle_team():
    """Return team data, enriched from app_stats and reconciled with scorebook totals."""
    team_file, season_current = _current_team_file()
    if team_file is None:
        return jsonify({"error": "No team data found"}), 404

    team = _read_json_file(team_file, default=None)
    if not isinstance(team, dict):
        return jsonify({"error": "team_data_unavailable"}), 503
    team["season_current"] = season_current

    # Enrich roster with current app_stats.json (always most up-to-date)
    _enrich_team_with_app_stats(team)
    _merge_team_with_scorebook_stats(team)
    team["team_name"] = _canonical_team_name(team.get("team_name", "The Sharks"), "sharks")

    # Supplement with richer stats from team.json (CSV-ingested) when fields are missing
    # team.json has: catching, innings_played, pitching_advanced, pitching_breakdown, babip, etc.
    base_team_file = SHARKS_DIR / "team.json"
    if base_team_file.exists() and base_team_file != team_file:
        base_team = _read_json_file(base_team_file, default={}) or {}
        base_by_name = {}
        for bp in base_team.get("roster", []):
            first = (bp.get("first") or "").strip().lower()
            last = (bp.get("last") or "").strip().lower()
            num = str(bp.get("number") or "").strip()
            if first:
                base_by_name[f"{first} {last}".strip()] = bp
            if num:
                base_by_name[f"#{num}"] = bp
        SUPPLEMENT_KEYS = ["catching", "innings_played", "pitching_advanced", "pitching_breakdown"]
        ADV_SUPPLEMENT = ["babip", "ps", "ps_pa", "tb", "xbh", "two_out_rbi", "ba_risp",
                          "qab_pct", "lob", "two_s_three", "six_plus", "gidp", "gitp"]
        PITCHING_SUPPLEMENT = ["gp", "gs", "sv", "svo", "bs", "bf", "np", "r", "kl",
                               "hbp", "wp", "pik", "bk", "cs", "sb", "lob", "baa"]
        for player in team.get("roster", []):
            first = (player.get("first") or "").strip().lower()
            last = (player.get("last") or "").strip().lower()
            num = str(player.get("number") or "").strip()
            bp = base_by_name.get(f"{first} {last}".strip()) or base_by_name.get(f"#{num}")
            if not bp:
                continue
            # Add missing top-level stat blocks
            for key in SUPPLEMENT_KEYS:
                if not player.get(key) and bp.get(key):
                    player[key] = bp[key]
            # Supplement batting_advanced with extra fields from CSV
            if isinstance(player.get("batting_advanced"), dict) and isinstance(bp.get("batting_advanced"), dict):
                adv = player["batting_advanced"]
                base_adv = bp["batting_advanced"]
                for k in ADV_SUPPLEMENT:
                    if adv.get(k) is None and base_adv.get(k) is not None:
                        adv[k] = base_adv[k]
            # Supplement pitching block with extra fields from team.json (baa, gp, bf, np, etc.)
            if isinstance(player.get("pitching"), dict) and isinstance(bp.get("pitching"), dict):
                p_block = player["pitching"]
                base_p = bp["pitching"]
                for k in PITCHING_SUPPLEMENT:
                    if p_block.get(k) is None and base_p.get(k) is not None:
                        p_block[k] = base_p[k]
            elif not player.get("pitching") and bp.get("pitching"):
                player["pitching"] = bp["pitching"]

    # Update record from known_game_results.json (authoritative source)
    try:
        known_results = _read_json_file(CONFIG_DIR / "known_game_results.json", default={}) or {}
        results_list = known_results.get("results") or []
        wins = sum(1 for r in results_list if isinstance(r, dict) and r.get("result") == "W")
        losses = sum(1 for r in results_list if isinstance(r, dict) and r.get("result") == "L")
        if wins + losses > 0:
            # Preserve GP from existing record if present
            gp_match = ""
            old_record = team.get("record", "")
            if "GP" in old_record:
                import re as _re
                m = _re.search(r'\((\d+ GP)\)', old_record)
                gp_match = f" ({m.group(1)})" if m else ""
            team["record"] = f"{wins}-{losses}{gp_match}"
    except Exception:
        pass

    # Apply core/borrowed classification from roster_manifest.json
    manifest_file = SHARKS_DIR / "roster_manifest.json"
    if manifest_file.exists():
        try:
            manifest_data = _read_json_file(manifest_file, default={}) or {}
            core_names = set(manifest_data.get("core_players", []))
            for p in team.get("roster", []):
                full_name = f"{(p.get('first') or '').strip()} {(p.get('last') or '').strip()}".strip()
                is_core = full_name in core_names
                p["core"] = is_core
                p["borrowed"] = not is_core
        except Exception as _me:
            logging.warning(f"[Team] roster_manifest apply failed: {_me}")

    # Sort roster alphabetically by first name for consistent display
    if isinstance(team.get("roster"), list):
        team["roster"] = sorted(
            team["roster"],
            key=lambda p: (p.get("first") or p.get("name", "")).strip().lower()
        )

    # Always set last_updated from team file mtime so frontend timestamp refreshes after sync
    try:
        team["last_updated"] = datetime.fromtimestamp(
            team_file.stat().st_mtime, tz=ET
        ).isoformat()
    except Exception:
        pass
    # ...but prefer when the stats were actually ingested (team.json's own
    # stamp): every sync cycle rewrites team_enriched/team_merged even when no
    # new GC data arrived, which made old stats read "Updated just now".
    if base_team_file.exists():
        ingested_at = (_read_json_file(base_team_file, default={}) or {}).get("last_updated")
        if isinstance(ingested_at, str) and ingested_at:
            team["last_updated"] = ingested_at

    # Ensure GC identifiers are always present (hardcoded fallbacks for The Sharks)
    if not team.get("gc_team_id"):
        team["gc_team_id"] = _resolve_critical_env("GC_TEAM_ID", GC_TEAM_ID_DEFAULT)
    if not team.get("gc_season_slug"):
        team["gc_season_slug"] = _resolve_critical_env("GC_SEASON_SLUG", GC_SEASON_SLUG_DEFAULT)

    return jsonify(team)


def _current_team_file() -> tuple[Path | None, bool]:
    """(team file, is-current-season) using the enriched > merged > team.json order.

    A derived file from another season is skipped rather than served: a stale
    Spring team_enriched.json used to mask a fresh Fall team.json. If no file is
    from the current season, the first existing one is returned with False so
    the API can say which season it is actually showing.
    """
    return pick_team_file(
        [SHARKS_DIR / "team_enriched.json", SHARKS_DIR / "team_merged.json", SHARKS_DIR / "team.json"],
        GC_SEASON_SLUG_DEFAULT,
    )


def _read_team_roster_payload() -> dict:
    """Shared helper for /api/roster and /api/players — returns roster + meta."""
    try:
        team_file, season_current = _current_team_file()
        team = _read_json_file(team_file, default=None) if team_file else None
        if not isinstance(team, dict):
            return {"roster": [], "last_updated": None}
        return {
            "roster": team.get("roster", []) or [],
            "team_name": team.get("team_name"),
            "last_updated": team.get("last_updated"),
            "season": team.get("season"),
            "current_season": GC_SEASON_SLUG_DEFAULT,
            "season_current": season_current,
        }
    except Exception as e:
        logging.error("[Roster helper] failed: %s", e, exc_info=True)
        return {"roster": [], "last_updated": None}


@app.route('/api/roster', methods=['GET'])
def handle_roster():
    """Return just the roster array from team data.

    Convenience endpoint — same shape as `/api/team` `.roster[]`. Used by
    components that only need the player list and want to avoid the
    larger team payload (stats, schedule cross-refs, etc.).

    NOTE on frontend usage (2026-04 audit): the PWA Roster tab does not
    call this endpoint anymore — it receives roster via App.jsx's
    `/api/team` fetch, which is enriched from app_stats.json. This route
    is kept as a public/debug API and as the source for any future
    tooling that wants a slim payload. If it 502s under load, the Roster
    tab is unaffected; consumers should gracefully degrade.
    """
    try:
        payload = _read_team_roster_payload()
        if not isinstance(payload, dict):
            payload = {"roster": [], "last_updated": None}
        return jsonify(payload)
    except Exception as e:
        # Mirror the announcer-roster pattern: never bubble a 500 that
        # gives nginx nothing to forward. Return a 503 with a JSON body so
        # the client can stop retrying immediately.
        logging.error("[Roster] handler failed: %s", e, exc_info=True)
        return jsonify({
            "roster": [],
            "last_updated": None,
            "error": "service_unavailable",
            "reason": str(e),
        }), 503


@app.route('/api/players', methods=['GET'])
def handle_players():
    """Backwards-compat alias for /api/roster.

    Older builds (and stale-cached service workers) call /api/players. Rather
    than 404 and log noise into rate limiters, return the same payload as
    /api/roster so the legacy client can continue functioning during a
    rolling deploy.
    """
    return jsonify(_read_team_roster_payload())


@app.route('/api/announcer/players', methods=['GET'])
def handle_announcer_players_alias():
    """Backwards-compat alias for /api/announcer/roster.

    Some older builds called /api/announcer/players. Forward to the same
    handler so a stale-cached client doesn't 404 during deploy churn.
    """
    return handle_announcer_roster()


@app.route('/api/borrowed-player', methods=['POST'])
def handle_borrowed_player():
    """Add a borrowed player to roster_manifest.json, optionally trigger stat scrape."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "invalid_json_object"}), 400
    first = (data.get("first") or "").strip()
    last = (data.get("last") or "").strip()
    number = str(data.get("number") or "").strip()
    gc_team_id = (data.get("gc_team_id") or "").strip()

    if not first:
        return jsonify({"error": "first name required"}), 400
    if len(first) > 64 or len(last) > 64:
        return jsonify({"error": "name_too_long"}), 400
    if len(number) > 4:
        return jsonify({"error": "invalid_number"}), 400
    if gc_team_id and (len(gc_team_id) > 40 or not re.match(r'^[A-Za-z0-9_-]+$', gc_team_id)):
        return jsonify({"error": "invalid_gc_team_id"}), 400

    manifest_file = SHARKS_DIR / "roster_manifest.json"
    manifest = {}
    if manifest_file.exists():
        with open(manifest_file) as f:
            manifest = json.load(f)
    if "borrowed_players" not in manifest:
        manifest["borrowed_players"] = []

    # Avoid duplicates
    existing = [p for p in manifest["borrowed_players"]
                if p.get("first", "").lower() == first.lower()
                and p.get("last", "").lower() == last.lower()]
    if not existing:
        entry = {"first": first, "last": last, "number": number, "gc_team_id": gc_team_id}
        manifest["borrowed_players"].append(entry)
        _write_json_file(manifest_file, manifest)
        logging.info(f"Added borrowed player: {first} {last} #{number}")

    # Optionally scrape stats from their home team (same live-scrape gate as
    # the sync cycle — this path also triggers a GC verification email).
    if gc_team_id and not GC_LIVE_SCRAPE_ENABLED:
        logging.info("Borrowed player stat scrape skipped: GC_LIVE_SCRAPE_ENABLED is off.")
    elif gc_team_id:
        try:
            threading.Thread(
                target=_scrape_borrowed_player_stats,
                args=(gc_team_id,),
                daemon=True
            ).start()
        except Exception as e:
            logging.warning(f"Could not start borrowed player scrape: {e}")

    return jsonify({"status": "added", "player": f"{first} {last}"})


def _scrape_borrowed_player_stats(gc_team_id: str):
    """Background task: scrape a borrowed player's home team stats."""
    try:
        from playwright.sync_api import sync_playwright
        from gc_scraper import GameChangerScraper
        from aggregate_team_stats import main as run_merge
        with sync_playwright() as pw:
            scraper = GameChangerScraper(team_id=gc_team_id)
            scraper.login(pw)
            scraper.scrape_all_stats()
            scraper.close()
        run_merge()
        from lineup_optimizer import run as run_lineup
        from swot_analyzer import run_sharks_analysis
        run_lineup()
        run_sharks_analysis()
        logging.info(f"Borrowed player stats scraped for team {gc_team_id}")
    except Exception as e:
        logging.error(f"Error scraping borrowed player stats: {e}")


def _clean_opponent_name(name: str) -> str:
    """Strip GC schedule prefixes (@ / vs. / vs ) from opponent display names."""
    name = name.strip()
    for prefix in ("@ ", "vs. ", "vs "):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.strip()


def _all_roster_names(team: dict) -> list[str]:
    names = []
    for p in team.get("roster", []):
        name = (p.get("name") or f"{p.get('first','')} {p.get('last','')}").strip()
        if name:
            names.append(name)
    return names


def _core_roster_names(team: dict) -> list[str]:
    names = []
    for p in team.get("roster", []):
        if p.get("core") is False:
            continue
        name = (p.get("name") or f"{p.get('first','')} {p.get('last','')}").strip()
        if name:
            names.append(name)
    # Sort alphabetically by first name for consistent display
    names.sort(key=lambda n: n.strip().lower())
    return names


def _load_practice_rsvp_defaults(team: dict) -> tuple[list[str], str, dict]:
    """Find default selected practice players.
    Priority: practice_rsvp.json -> availability.json -> full roster."""
    roster_names = _core_roster_names(team)
    roster_set = {n.lower(): n for n in roster_names}
    practice_meta = {"date": None, "title": None}

    rsvp_file = SHARKS_DIR / "practice_rsvp.json"
    if rsvp_file.exists():
        data = _read_json_file(rsvp_file, default={}) or {}
        candidates = []
        if isinstance(data.get("next"), dict):
            nxt = data.get("next", {})
            practice_meta["date"] = nxt.get("date")
            practice_meta["title"] = nxt.get("title")
            candidates = nxt.get("attending", []) or []
            if not candidates and isinstance(nxt.get("rsvps"), dict):
                candidates = [n for n, v in nxt.get("rsvps", {}).items() if bool(v)]
        elif isinstance(data.get("practices"), list) and data.get("practices"):
            upcoming = sorted(
                [p for p in data.get("practices", []) if isinstance(p, dict)],
                key=lambda x: str(x.get("date", "")),
            )
            now = datetime.now(ET).strftime("%Y-%m-%d")
            pick = next((p for p in upcoming if str(p.get("date", "")) >= now), upcoming[-1] if upcoming else {})
            practice_meta["date"] = pick.get("date")
            practice_meta["title"] = pick.get("title")
            candidates = pick.get("attending", []) or []
            if not candidates and isinstance(pick.get("rsvps"), dict):
                candidates = [n for n, v in pick.get("rsvps", {}).items() if bool(v)]

        selected = []
        for raw in candidates:
            key = str(raw).strip().lower()
            if key in roster_set:
                selected.append(roster_set[key])
        if selected:
            return sorted(set(selected)), "practice_rsvp", practice_meta

    availability_file = SHARKS_DIR / "availability.json"
    availability = _read_json_file(availability_file, default={}) or {}
    if isinstance(availability, dict) and availability:
        selected = []
        for name, state in availability.items():
            if bool(state):
                key = str(name).strip().lower()
                if key in roster_set:
                    selected.append(roster_set[key])
        if selected:
            return sorted(set(selected)), "availability", practice_meta

    return sorted(roster_names), "roster_default", practice_meta


def _calc_player_practice_profile(player: dict) -> dict:
    batting = normalize_batting_row(player.get("batting", player))
    pitching = normalize_pitching_row(player.get("pitching", player))
    fielding = normalize_fielding_row(player.get("fielding", player))
    ab = batting.get("ab", 0)
    pa = batting.get("pa", 0)
    h = batting.get("h", 0)
    bb = batting.get("bb", 0)
    hbp = batting.get("hbp", 0)
    so = batting.get("so", 0)
    sb = batting.get("sb", 0)
    r = batting.get("r", 0)
    obp = batting.get("obp", 0.0)
    slg = batting.get("slg", 0.0)
    k_rate = (so / pa) if pa > 0 else 0.0
    bb_rate = (bb / pa) if pa > 0 else 0.0
    contact_rate = (h / ab) if ab > 0 else 0.0
    ip = pitching.get("ip", 0.0)
    bb_per_ip = (pitching.get("bb", 0) / ip) if ip > 0 else 0.0
    err = fielding.get("e", 0)
    fpct = fielding.get("fpct", 0.0)
    return {
        "pa": pa, "ab": ab, "h": h, "bb": bb, "hbp": hbp, "so": so, "sb": sb, "r": r,
        "obp": obp, "slg": slg, "k_rate": k_rate, "bb_rate": bb_rate, "contact_rate": contact_rate,
        "ip": ip, "bb_per_ip": bb_per_ip, "errors": err, "fpct": fpct,
    }


def _build_practice_needs(team: dict, selected_names: list[str]) -> list[dict]:
    selected_set = {n.lower() for n in selected_names}
    players = []
    for p in team.get("roster", []):
        name = (p.get("name") or f"{p.get('first','')} {p.get('last','')}").strip()
        if not name:
            continue
        if selected_set and name.lower() not in selected_set:
            continue
        prof = _calc_player_practice_profile(p)
        players.append({"name": name, "number": p.get("number", ""), "profile": prof})

    if not players:
        return []

    def _top(items):
        return [f"#{p['number']} {p['name']}".strip() for p in items[:5]]

    needs = []
    plate = sorted([p for p in players if p["profile"]["pa"] >= 4 and p["profile"]["k_rate"] >= 0.33], key=lambda x: x["profile"]["k_rate"], reverse=True)
    if plate:
        score = round(sum((p["profile"]["k_rate"] - 0.33) * 100 for p in plate), 1)
        needs.append({"key": "plate_discipline", "title": "Plate Discipline & Two-Strike Plan", "score": score, "focus_players": _top(plate), "why": "Strikeout pressure is limiting run creation.", "drills": PRACTICE_NEED_DRILLS["plate_discipline"]})

    contact = sorted([p for p in players if p["profile"]["pa"] >= 4 and p["profile"]["obp"] < 0.34], key=lambda x: x["profile"]["obp"])
    if contact:
        score = round(sum((0.34 - p["profile"]["obp"]) * 100 for p in contact), 1)
        needs.append({"key": "contact_on_base", "title": "On-Base Contact Quality", "score": score, "focus_players": _top(contact), "why": "Low OBP group needs more quality at-bats.", "drills": PRACTICE_NEED_DRILLS["contact_on_base"]})

    power = sorted([p for p in players if p["profile"]["pa"] >= 4 and p["profile"]["slg"] < 0.30], key=lambda x: x["profile"]["slg"])
    if power:
        score = round(sum((0.30 - p["profile"]["slg"]) * 100 for p in power), 1)
        needs.append({"key": "slugging_power", "title": "Gap Power Development", "score": score, "focus_players": _top(power), "why": "Need more extra-base impact from hittable pitches.", "drills": PRACTICE_NEED_DRILLS["slugging_power"]})

    defense = sorted([p for p in players if p["profile"]["errors"] > 0 or (p["profile"]["fpct"] > 0 and p["profile"]["fpct"] < 0.90)], key=lambda x: (x["profile"]["errors"], 1 - x["profile"]["fpct"]), reverse=True)
    if defense:
        score = round(sum((p["profile"]["errors"] * 8) + (max(0.0, 0.90 - p["profile"]["fpct"]) * 100) for p in defense), 1)
        needs.append({"key": "defense_reliability", "title": "Defensive Reliability", "score": score, "focus_players": _top(defense), "why": "Errors and conversion consistency are costing outs.", "drills": PRACTICE_NEED_DRILLS["defense_reliability"]})

    pitchers = sorted([p for p in players if p["profile"]["ip"] >= 0.7 and p["profile"]["bb_per_ip"] >= 1.0], key=lambda x: x["profile"]["bb_per_ip"], reverse=True)
    if pitchers:
        score = round(sum((p["profile"]["bb_per_ip"] - 1.0) * 25 for p in pitchers), 1)
        needs.append({"key": "pitch_command", "title": "Pitch Command", "score": score, "focus_players": _top(pitchers), "why": "Walk rate is elevating pitch count and traffic.", "drills": PRACTICE_NEED_DRILLS["pitch_command"]})

    baserun = sorted([p for p in players if p["profile"]["pa"] >= 4 and p["profile"]["sb"] == 0 and p["profile"]["obp"] >= 0.33], key=lambda x: x["profile"]["obp"], reverse=True)
    if baserun:
        score = round(sum((p["profile"]["obp"] - 0.33) * 60 for p in baserun), 1)
        needs.append({"key": "baserunning_iq", "title": "Baserunning Decision Speed", "score": score, "focus_players": _top(baserun), "why": "On-base runners can convert more pressure with better reads.", "drills": PRACTICE_NEED_DRILLS["baserunning_iq"]})

    needs.sort(key=lambda x: x["score"], reverse=True)
    for idx, item in enumerate(needs, start=1):
        item["priority"] = idx
    return needs


def _load_voice_context() -> dict:
    team_file = SHARKS_DIR / "team_enriched.json"
    if not team_file.exists():
        team_file = SHARKS_DIR / ("team_merged.json" if (SHARKS_DIR / "team_merged.json").exists() else "team.json")

    team = _read_json_file(team_file, default={}) or {}
    if isinstance(team, dict):
        _enrich_team_with_app_stats(team)
        _merge_team_with_scorebook_stats(team)
        team["team_name"] = _canonical_team_name(team.get("team_name", "The Sharks"), "sharks")

    swot = _read_json_file(SHARKS_DIR / "swot_analysis.json", default={}) or {}
    lineups = _read_json_file(SHARKS_DIR / "lineups.json", default={}) or {}
    schedule = _read_json_file(SHARKS_DIR / "schedule_manual.json", default={"upcoming": [], "past": []}) or {"upcoming": [], "past": []}

    # Build deduplicated games list using the authoritative feed (uses known_game_results.json)
    games = _build_games_feed()

    return {"team": team, "swot": swot, "lineups": lineups, "schedule": schedule, "games": games}


def _tts_stat(v) -> str:
    """Convert a decimal stat like 0.778 to a spoken form like 'seven seventy-eight'."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    # Format to 3 decimal places, strip leading zero: 0.778 -> ".778" -> "778"
    s = f"{f:.3f}"  # e.g. "0.778"
    if s.startswith("0."):
        digits = s[2:]  # "778"
    elif s.startswith("-0."):
        digits = s[3:]
    else:
        return str(round(f, 3))
    # Speak as two parts: first digit and last two, e.g. "7 seventy-eight" -> "seven seventy-eight"
    if len(digits) == 3:
        hundreds = int(digits[0])
        tens_ones = int(digits[1:])
        hundreds_words = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
        return f"{hundreds_words[hundreds]} {tens_ones:02d}" if tens_ones > 0 else hundreds_words[hundreds]
    return digits  # pragma: no cover


# Phonetic pronunciation map for names the TTS engine mispronounces.
# Key: substring to find (case-insensitive), Value: phonetic replacement.
# Keys must match the spelling GameChanger actually exports, or the substring
# match never fires.  "Deliliah" sat here for a season while the roster said
# "Delilah", so the fix was silently dead.
_PHONETIC_MAP = {
    # --- Fall 2026 roster ---
    "VanDeusen": "van-DOO-sen",
    "Hourahan": "HOUR-uh-han",
    "Gomez": "GOH-mez",
    "McKinney": "muh-KIN-ee",
    "Delilah": "Duh-LYE-luh",
    "Raelynne": "RAY-lin",
    "Cotter": "COT-ter",
    "Paisley": "PAYZ-lee",
    "Moawad": "moh-AH-wad",
    "Sophia": "so-FEE-uh",
    "Victoria": "vik-TOR-ee-uh",
    "Leila": "LAY-luh",
    "Ember": "EM-ber",
    "Lexi": "LEX-ee",
    "Ruby": "ROO-bee",
    # --- Spring 2026 players, kept so archived clips still read correctly ---
    "Moros": "Morr-ohs",
    "Santiago": "Sahn-tee-ah-go",
    "Sephina": "Seh-fee-nah",
    "Maylani": "May-lah-nee",
    "Mikayla": "Mih-Kay-lah",
    "Juliette": "Julie-ett",
    # --- Leagues and opponents ---
    "NWVLL": "North West Volusia Little League",
    "PCLL": "Palm Coast Little League",
    "Stihlers": "Steelers",
    "Riptide": "Rip-tide",
}


def _apply_phonetics(text: str) -> str:
    """Replace known mispronounced names/words with phonetic spellings for TTS."""
    result = text
    for word, phonetic in _PHONETIC_MAP.items():
        # Case-insensitive replacement preserving original position
        import re
        result = re.sub(re.escape(word), phonetic, result, flags=re.IGNORECASE)
    return result


def _build_voice_overview_text(ctx: dict) -> str:
    team = ctx.get("team", {}) if isinstance(ctx, dict) else {}
    swot = ctx.get("swot", {}) if isinstance(ctx, dict) else {}
    lineups = ctx.get("lineups", {}) if isinstance(ctx, dict) else {}
    schedule = ctx.get("schedule", {}) if isinstance(ctx, dict) else {}

    # Compute record from games data — deduplicate by date to avoid double-counting
    games_list = ctx.get("games", [])
    if isinstance(games_list, list):
        seen_dates = set()
        wins = 0
        losses = 0
        for g in games_list:
            if not isinstance(g, dict) or not g.get("result"):
                continue
            g_date = (g.get("date") or "")[:10]
            if g_date in seen_dates:
                continue
            seen_dates.add(g_date)
            if g["result"] == "W":
                wins += 1
            elif g["result"] == "L":
                losses += 1
        record = f"{wins} and {losses}" if (wins + losses) > 0 else "oh and oh"
    else:
        record = "oh and oh"

    roster = [p for p in team.get("roster", []) if isinstance(p, dict) and p.get("core", True) is not False]

    def _player_name(p: dict) -> str:
        return str(p.get("name") or f"{p.get('first', '')} {p.get('last', '')}").strip() or "Unknown"

    top_hitters = sorted(
        roster,
        key=lambda p: (
            float(normalize_batting_row(p).get("obp", 0.0)),
            float(normalize_batting_row(p).get("ops", 0.0)),
            str(p.get("last", "")),
        ),
        reverse=True,
    )[:3]
    hitter_text = ", ".join(
        f"{_player_name(p)}, on-base percentage {_tts_stat(normalize_batting_row(p).get('obp', 0.0))}"
        for p in top_hitters
    ) or "no clear hitting leaders yet"

    strengths = ((swot.get("team_swot") or {}).get("strengths") or [])
    weaknesses = ((swot.get("team_swot") or {}).get("weaknesses") or [])
    strengths_text = strengths[0] if strengths else "team strengths still stabilizing"
    weaknesses_text = weaknesses[0] if weaknesses else "no major weakness trend yet"

    balanced = (lineups.get("balanced") or {}).get("lineup") or []
    top_order = ", ".join(
        f"{_player_name(p)}, jersey number {p.get('number', '?')}"
        for p in balanced[:3]
    ) or "lineup not generated"

    today = datetime.now(ET).strftime("%Y-%m-%d")
    next_game = sorted(
        [g for g in (schedule.get("upcoming") or []) if str(g.get("date", "")) >= today],
        key=lambda x: str(x.get("date", "")),
    )
    next_game_text = "No games on the horizon right now."
    if next_game:
        game = next_game[0]
        opp = _clean_opponent_name(str(game.get("opponent", "Opponent")))
        ha = "at home" if game.get("home_away") == "home" else "on the road"
        game_date = game.get('date', '')
        try:
            dt = datetime.strptime(game_date, '%Y-%m-%d')
            date_spoken = dt.strftime('%A, %B ') + str(dt.day)
        except Exception:
            date_spoken = game_date or 'a date to be determined'
        next_game_text = f"Next up, the Sharks take on the {opp} {ha} on {date_spoken}! Let's go!"

    raw = (
        f"Hey Sharks fans! Here's your latest Sharks update! "
        f"The squad is {record} this season! "
        f"Leading the charge at the plate: {hitter_text}! "
        f"The team's biggest strength right now? {strengths_text}. "
        f"Area to focus on: {weaknesses_text}. "
        f"The projected top of the batting order is {top_order}. "
        f"{next_game_text}"
    )
    return _apply_phonetics(raw)


def _synthesize_voice_update(text: str) -> bytes:
    api_key = _resolve_secret("ELEVENLABS_API_KEY")
    voice_id = (
        _resolve_secret("ELEVENLABS_VOICE_ID")
        or os.getenv("ELEVENLABS_DEFAULT_VOICE_ID", "").strip()
        or DEFAULT_FALLBACK_VOICE_ID
    )
    model_id = os.getenv("ELEVENLABS_MODEL_ID", "eleven_turbo_v2_5")

    if not api_key:
        raise RuntimeError("Voice updates require an ElevenLabs API key. Add ELEVENLABS_API_KEY to .env")
    if not voice_id:  # pragma: no cover
        raise RuntimeError("Missing ELEVENLABS_VOICE_ID.")

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    payload = {
        "text": text,
        "model_id": model_id,
        "voice_settings": {
            "stability": 0.15,
            "similarity_boost": 0.85,
            "style": 0.65,
            "use_speaker_boost": True,
        },
    }
    headers = {
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
        "xi-api-key": api_key,
    }

    resp = requests.post(url, json=payload, headers=headers, timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(f"ElevenLabs returned {resp.status_code}: {resp.text[:300]}")
    return resp.content


@app.route('/api/voice-update', methods=['GET'])
def handle_voice_update():
    """
    Return the latest voice update MP3.
    Voice is generated by Modal GPU (Qwen3-TTS) during daily_scout_job.
    Falls back to ElevenLabs synthesis if available, else serves cached file.
    """
    # Check multiple possible voice file locations
    voice_files = [
        SHARKS_DIR / "voice_update.mp3",
        SHARKS_DIR / "voice_overview_latest.mp3",
    ]
    meta_file = SHARKS_DIR / "voice_overview_latest.json"

    # Serve the freshest available voice file
    for mp3_file in voice_files:
        if mp3_file.exists() and mp3_file.stat().st_size > 0:
            age_hours = (datetime.now(ET).timestamp() - mp3_file.stat().st_mtime) / 3600
            with open(mp3_file, "rb") as f:
                audio = f.read()
            generated_at = ""
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text())
                    generated_at = meta.get("generated_at", "")
                except Exception:
                    pass
            response = Response(audio, mimetype="audio/mpeg")
            response.headers["Content-Disposition"] = 'inline; filename="voice_update.mp3"'
            response.headers["X-Voice-Generated-At"] = generated_at
            if age_hours > 24:
                response.headers["X-Voice-Stale"] = "true"
            return response

    # Try live ElevenLabs synthesis as fallback
    try:
        ctx = _load_voice_context()
        text = _build_voice_overview_text(ctx)
        audio = _synthesize_voice_update(text)

        now_iso = datetime.now(ET).isoformat()
        mp3_out = SHARKS_DIR / "voice_overview_latest.mp3"
        with open(mp3_out, "wb") as f:
            f.write(audio)
        _write_json_file(meta_file, {"generated_at": now_iso, "script": text})

        response = Response(audio, mimetype="audio/mpeg")
        response.headers["Content-Disposition"] = 'inline; filename="voice_update.mp3"'
        response.headers["X-Voice-Generated-At"] = now_iso
        return response
    except Exception as e:
        logging.debug("[Voice] ElevenLabs fallback unavailable: %s", e)

    # Try Pi-local TTS (same service used by announcer clips)
    try:
        local_tts_url = os.getenv("LOCAL_TTS_URL", "http://localhost:8766")
        ctx = _load_voice_context()
        text = _build_voice_overview_text(ctx)
        tts_resp = requests.post(
            f"{local_tts_url}/synthesize",
            json={"text": text, "voice": "default"},
            timeout=120,
        )
        if tts_resp.ok and tts_resp.content:
            now_iso = datetime.now(ET).isoformat()
            mp3_out = SHARKS_DIR / "voice_overview_latest.mp3"
            with open(mp3_out, "wb") as f:
                f.write(tts_resp.content)
            _write_json_file(meta_file, {"generated_at": now_iso, "script": text, "provider": "local_tts"})
            response = Response(tts_resp.content, mimetype="audio/mpeg")
            response.headers["Content-Disposition"] = 'inline; filename="voice_update.mp3"'
            response.headers["X-Voice-Generated-At"] = now_iso
            response.headers["X-Voice-Provider"] = "local_tts"
            return response
    except Exception as e:
        logging.debug("[Voice] Local TTS fallback unavailable: %s", e)

    return jsonify({
        "error": "no_voice_available",
        "message": "Voice update unavailable. Add ELEVENLABS_API_KEY to .env or ensure local TTS is running on port 8766."
    }), 404


@app.route('/api/schedule', methods=['GET'])
def handle_schedule():
    """Return upcoming and past games from schedule_manual.json.

    Dynamically reconciles placement: any 'upcoming' game whose date has
    already passed is promoted to 'past', and its result/score are filled
    in from config/known_game_results.json if available.  This means the
    Pi never needs a manual edit when schedule_manual.json lags reality.
    """
    schedule_file = SHARKS_DIR / "schedule_manual.json"
    data = _read_json_file(schedule_file, default=None) if schedule_file.exists() else None
    today_str = datetime.now(ET).strftime("%Y-%m-%d")
    if not data or not (data.get("upcoming") or data.get("past")):
        # No manual schedule on this box. Derive it from GameChanger — the
        # same source /api/scoreboard uses — so Scout, Practice and Lineups
        # stop saying "no upcoming game" while Live shows tonight's.
        data = _schedule_from_gc_games(_fetch_gc_games(), today_str)

    # Load authoritative known results (tracked in git)
    known_by_date: dict = {}
    known_results_file = CONFIG_DIR / "known_game_results.json"
    if known_results_file.exists():
        try:
            kd = _read_json_file(known_results_file, default={}) or {}
            for kr in kd.get("results", []):
                kr_date = (kr.get("date") or "")[:10]
                if kr_date:
                    known_by_date[kr_date] = kr
        except Exception:
            pass

    today_str = datetime.now(ET).strftime("%Y-%m-%d")

    # Promote stale 'upcoming' entries to 'past'
    still_upcoming: list = []
    promoted: list = []
    for game in data.get("upcoming", []):
        game_date = (game.get("date") or "")[:10]
        if game_date and game_date < today_str:
            # Apply known result if available
            kr = known_by_date.get(game_date)
            if kr:
                game.setdefault("result", kr.get("result", ""))
                game.setdefault("score", kr.get("score", ""))
            promoted.append(game)
        else:
            still_upcoming.append(game)

    # Merge promoted games at the front of past (newest first)
    merged_past = promoted + list(data.get("past", []))

    # Apply known results to all past games (fill blanks)
    for game in merged_past:
        game_date = (game.get("date") or "")[:10]
        kr = known_by_date.get(game_date)
        if kr:
            if not game.get("result"):
                game["result"] = kr.get("result", "")
            if not game.get("score"):
                game["score"] = kr.get("score", "")

    # Clean opponent names for display
    for game in still_upcoming + merged_past:
        raw = game.get("opponent", "")
        game["opponent_raw"] = raw
        game["opponent"] = _clean_opponent_name(raw)

    return jsonify({"upcoming": still_upcoming, "past": merged_past})


@app.route('/api/opponent-discovery', methods=['GET'])
def handle_opponent_discovery():
    """Return latest opponent ID discovery artifact."""
    artifact_file = SHARKS_DIR / "opponent_discovery.json"
    if not artifact_file.exists():
        return jsonify({"generated_at": None, "teams": [], "missing_schedule_opponents": []})
    data = _read_json_file(artifact_file, default={}) or {}
    return jsonify(data)


@app.route('/api/practice-insights', methods=['GET', 'POST'])
def handle_practice_insights():
    """Build tailored practice priorities from current team stats."""
    try:
        team_file = SHARKS_DIR / "team_enriched.json"
        if not team_file.exists():
            team_file = SHARKS_DIR / ("team_merged.json" if (SHARKS_DIR / "team_merged.json").exists() else "team.json")
        team = _read_json_file(team_file, default={}) or {}
        if not isinstance(team, dict):
            team = {}

        try:
            _enrich_team_with_app_stats(team)
        except Exception as e:
            logging.warning(f"[PracticeInsights] app_stats enrichment skipped: {e}")
        try:
            _merge_team_with_scorebook_stats(team)
        except Exception as e:
            logging.warning(f"[PracticeInsights] scorebook merge skipped: {e}")
        team["team_name"] = _canonical_team_name(team.get("team_name", "The Sharks"), "sharks")

        # Ensure roster exists as a list even if missing/malformed
        if not isinstance(team.get("roster"), list):
            team["roster"] = []

        default_players, default_source, practice_meta = _load_practice_rsvp_defaults(team)
        core_names = _core_roster_names(team)
        core_set = {n.lower() for n in core_names}

        selected_names = []
        if request.method == "POST":
            blocked = _guard_mutating_request()
            if blocked:
                return blocked
            body = request.get_json(silent=True) or {}
            if not isinstance(body, dict):
                body = {}
            players_raw = body.get("players") or []
            if not isinstance(players_raw, list):
                players_raw = []
            if len(players_raw) > 50:
                return jsonify({"error": "too_many_players", "max": 50}), 400
            selected_names = [str(n).strip()[:80] for n in players_raw if str(n).strip()]
        else:
            csv = (request.args.get("players") or "").strip()
            if csv:
                selected_names = [p.strip() for p in csv.split(",") if p.strip()]

        if not selected_names:
            selected_names = default_players if isinstance(default_players, list) else []
        selected_names = [n for n in selected_names if n.lower() in core_set]
        if not selected_names:
            selected_names = core_names if isinstance(core_names, list) else []

        try:
            needs = _build_practice_needs(team, selected_names)
        except Exception as e:
            logging.warning(f"[PracticeInsights] _build_practice_needs failed: {e}")
            needs = []
        if not needs:
            needs = [{
                "key": "general_fundamentals",
                "title": "General Fundamentals",
                "priority": 1,
                "score": 1.0,
                "focus_players": selected_names[:5],
                "why": "Not enough player sample for stat-targeted specialization yet.",
                "drills": [
                    {"name": "Throw-Catch-Footwork Circuit", "duration_min": 15, "goal": "Improve transfer speed and receiving mechanics."},
                    {"name": "Contact + Baserun Combo", "duration_min": 15, "goal": "Build consistent bat-to-ball and first-step aggression."},
                ],
            }]

        recommended_plan = []
        for need in needs[:3]:
            if not isinstance(need, dict):
                continue
            for drill in (need.get("drills") or [])[:2]:
                if not isinstance(drill, dict):
                    continue
                recommended_plan.append({
                    "need": need.get("title", ""),
                    "drill": drill.get("name", ""),
                    "duration_min": drill.get("duration_min", 10),
                    "goal": drill.get("goal", ""),
                    "focus_players": need.get("focus_players", []),
                })

        payload = {
            "generated_at": datetime.now(ET).isoformat(),
            "team_name": team.get("team_name", "The Sharks"),
            "default_player_source": default_source,
            "practice_meta": practice_meta if isinstance(practice_meta, dict) else {"date": None, "title": None},
            "selected_players": selected_names,
            "available_players": core_names,
            "needs": needs,
            "recommended_plan": recommended_plan,
        }
        # Persist a static fallback so nginx can serve the last-known-good
        # practice plan when this process is rate-limited or down. Only on
        # GET (POST requests are session-specific player overrides we don't
        # want to freeze into the cache).
        if request.method == "GET" and needs:
            try:
                _write_json_file(SHARKS_DIR / "practice_insights.json", payload)
            except Exception as _we:
                logging.warning("[PracticeInsights] static cache write failed: %s", _we)
        return jsonify(payload)
    except Exception as e:
        logging.error(f"[PracticeInsights] Unhandled error: {e}")
        return jsonify({
            "error": "practice_insights_failed",
            "generated_at": datetime.now(ET).isoformat(),
            "team_name": "The Sharks",
            "default_player_source": "error",
            "practice_meta": {"date": None, "title": None},
            "selected_players": [],
            "available_players": [],
            "needs": [{
                "key": "general_fundamentals",
                "title": "General Fundamentals",
                "priority": 1,
                "score": 1.0,
                "focus_players": [],
                "why": "Practice data temporarily unavailable — run general fundamentals.",
                "drills": [
                    {"name": "Throw-Catch-Footwork Circuit", "duration_min": 15, "goal": "Improve transfer speed and receiving mechanics."},
                    {"name": "Contact + Baserun Combo", "duration_min": 15, "goal": "Build consistent bat-to-ball and first-step aggression."},
                ],
            }],
            "recommended_plan": [],
        })


@app.route('/api/practice', methods=['GET', 'POST'])
def handle_practice():
    """Alias for /api/practice-insights for frontend compatibility."""
    return handle_practice_insights()


@app.route('/api/evals', methods=['GET', 'POST'])
def handle_evals():
    """Preseason player-eval drills, record log, and position-fit rankings.

    GET  → drill library + logged records + computed fits (also persists a
           static fallback to data/sharks/evals.json for nginx / the PWA).
    POST → full-replace the record log: {"records": [...]} (same pattern as
           /api/availability), then return the recomputed payload.
    """
    try:
        import eval_engine

        records_path = SHARKS_DIR / "eval_records.json"

        if request.method == "POST":
            blocked = _guard_mutating_request()
            if blocked:
                return blocked
            body = request.get_json(silent=True) or {}
            if not isinstance(body, dict):
                return jsonify({"error": "invalid_body"}), 400
            records, errors = eval_engine.sanitize_records(body.get("records"))
            if errors:
                return jsonify({"error": "invalid_records", "details": errors[:10]}), 400
            _write_json_file(records_path, records)
        else:
            records, _ = eval_engine.sanitize_records(_read_json_file(records_path, default=[]))

        team_file = SHARKS_DIR / "team_enriched.json"
        if not team_file.exists():
            team_file = SHARKS_DIR / ("team_merged.json" if (SHARKS_DIR / "team_merged.json").exists() else "team.json")
        team = _read_json_file(team_file, default={}) or {}
        if not isinstance(team, dict):
            team = {}
        team["team_name"] = _canonical_team_name(team.get("team_name", "The Sharks"), "sharks")

        payload = eval_engine.build_eval_payload(
            team, records, generated_at=datetime.now(ET).isoformat()
        )
        # Persist a static fallback so nginx serves the last-known-good eval
        # board when this process is rate-limited or down (mirrors
        # practice_insights.json). POST already changed state, so persist on
        # both methods.
        try:
            _write_json_file(SHARKS_DIR / "evals.json", payload)
        except Exception as _we:
            logging.warning("[Evals] static cache write failed: %s", _we)
        return jsonify(payload)
    except Exception as e:
        logging.error(f"[Evals] Unhandled error: {e}")
        return jsonify({"error": "evals_failed"}), 500


@app.route('/api/stats-db/status', methods=['GET'])
def handle_stats_db_status():
    """Return snapshot DB status for operational visibility."""
    try:
        from stats_db import get_db_status

        return jsonify(get_db_status())
    except Exception as e:
        logging.error(f"[DB] status read failed: {e}")
        return jsonify({"error": "stats_db_unavailable"}), 503


@app.route('/api/regenerate-lineups', methods=['POST'])
def handle_regenerate_lineups():
    """Regenerate lineups (and optionally SWOT) on demand."""
    try:
        blocked = _guard_mutating_request()
        if blocked:
            return blocked
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "invalid_json_object"}), 400
        from lineup_optimizer import run as run_lineup
        run_lineup()
        lineups_file = SHARKS_DIR / "lineups.json"
        lineups = {}
        if lineups_file.exists():
            with open(lineups_file) as f:
                lineups = json.load(f)
        # Sanitize: separate strategy dicts from metadata strings so callers
        # can safely iterate values calling .get() without crashing.
        if isinstance(lineups, dict):
            sanitized = {}
            meta = {}
            for k, v in lineups.items():
                if isinstance(v, dict):
                    sanitized[k] = v
                else:
                    meta[k] = v
            lineups = {**sanitized, "_meta": meta}
        # Optionally regenerate SWOT too
        if data.get("swot"):
            from swot_analyzer import run_sharks_analysis
            run_sharks_analysis()
        return jsonify({"status": "ok", "lineups": lineups})
    except Exception as e:
        logging.error(f"Regenerate lineups error: {e}")
        return jsonify({"error": "regenerate_failed"}), 500


# ---------------------------------------------------------
# ANNOUNCER ENDPOINTS
# ---------------------------------------------------------

def _validate_player_id(player_id: str):
    """Return error response if player_id is invalid/dangerous, else None."""
    return _validate_path_slug(player_id, "player_id")


@app.route('/api/announcer/game-state', methods=['GET'])
def handle_announcer_game_state_get():
    """Return current live game state."""
    return jsonify(_LIVE_GAME_STATE)


@app.route('/api/announcer/game-state', methods=['POST'])
def handle_announcer_game_state_set():
    """Update live game state. Accepted fields are validated and merged."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}

    if "inning" in data:
        try:
            _LIVE_GAME_STATE["inning"] = max(1, min(20, int(data["inning"])))
        except (TypeError, ValueError):
            pass

    if "half" in data and data["half"] in ("top", "bottom"):
        _LIVE_GAME_STATE["half"] = data["half"]

    if "outs" in data:
        try:
            _LIVE_GAME_STATE["outs"] = max(0, min(2, int(data["outs"])))
        except (TypeError, ValueError):
            pass

    for score_key in ("score_us", "score_them"):
        if score_key in data:
            try:
                _LIVE_GAME_STATE[score_key] = max(0, int(data[score_key]))
            except (TypeError, ValueError):
                pass

    if "bases" in data:
        raw = data["bases"]
        if isinstance(raw, list) and len(raw) >= 3:
            _LIVE_GAME_STATE["bases"] = [bool(raw[0]), bool(raw[1]), bool(raw[2])]

    if "achievement" in data:
        ach = data["achievement"]
        _LIVE_GAME_STATE["achievement"] = str(ach)[:64] if ach else None

    _LIVE_GAME_STATE["updated_at"] = datetime.now(ET).isoformat()
    return jsonify(_LIVE_GAME_STATE)


def _team_roster_fallback() -> list[dict]:
    """Build a minimal announcer-shaped roster from team data when announcer_engine is unavailable.

    Returns players with the same shape as load_announcer_roster() so the PWA
    Announcer tab keeps working even if the announcer DB / engine is broken.
    """
    import re as _re
    team_files = [
        SHARKS_DIR / "team_enriched.json",
        SHARKS_DIR / "team_merged.json",
        SHARKS_DIR / "team.json",
    ]
    team = None
    for tf in team_files:
        if tf.exists():
            team = _read_json_file(tf, default=None)
            if isinstance(team, dict):
                break
    if not isinstance(team, dict):
        return []
    out = []
    for p in team.get("roster", []) or []:
        if not isinstance(p, dict):
            continue
        first = (p.get("first") or "").strip()
        last = (p.get("last") or "").strip()
        number = str(p.get("number") or "").strip()
        if not first:
            continue
        raw_id = f"{number}-{first}-{last}".strip("-").lower()
        player_id = _re.sub(r"[^a-z0-9_-]", "-", raw_id) or first.lower()
        out.append({
            "id": player_id,
            "first": first,
            "last": last,
            "number": number,
            "phonetic_hint": "",
            "tts_instruction": "",
            "walkup_song_url": "",
            "intro_timestamp": 5.0,
            "announcer_audio_url": "",
            "status": "pending",
            "is_active": True,
            "rendered_at": "",
            "error_message": "",
            "is_ghost": False,
        })
    return out


@app.route('/api/announcer/roster', methods=['GET'])
def handle_announcer_roster():
    """Return all active players with announcer metadata, flagging ghost players.

    Hardened: never returns 500. If announcer_engine import or DB access fails,
    falls back to the team roster with default announcer fields so the PWA
    Announcer tab can always render the player list.
    """
    roster: list[dict] = []
    stats: dict = {"total": 0, "ready": 0, "pending": 0, "error": 0}
    fallback_used = False
    fallback_reason = ""
    try:
        try:
            from announcer_engine import load_announcer_roster, get_roster_stats
        except Exception as _ie:
            logging.error("[Announcer] engine import failed: %s", _ie, exc_info=True)
            fallback_used = True
            fallback_reason = f"engine_import_failed: {_ie}"
            roster = _team_roster_fallback()
        else:
            try:
                roster = load_announcer_roster() or []
            except Exception as _le:
                logging.error("[Announcer] load_announcer_roster failed: %s", _le, exc_info=True)
                fallback_used = True
                fallback_reason = f"load_roster_failed: {_le}"
                roster = _team_roster_fallback()

            if not roster:
                fallback_used = True
                fallback_reason = fallback_reason or "empty_roster"
                roster = _team_roster_fallback()

            if not fallback_used:
                try:
                    stats = get_roster_stats()
                except Exception as _se:
                    logging.warning("[Announcer] get_roster_stats failed: %s", _se, exc_info=True)
                    active = [p for p in roster if p.get("is_active")]
                    stats = {
                        "total": len(active),
                        "ready": sum(1 for p in active if p.get("status") == "ready"),
                        "pending": sum(1 for p in active if p.get("status") in ("pending", "rendering")),
                        "error": sum(1 for p in active if p.get("status") == "error"),
                    }

        if fallback_used:
            stats = {
                "total": len(roster),
                "ready": 0,
                "pending": len(roster),
                "error": 0,
            }

        # Cross-reference with team to detect ghost players (in announcer DB but not on roster)
        try:
            team_data = _read_json_file(SHARKS_DIR / "team_enriched.json", default={}) or \
                        _read_json_file(SHARKS_DIR / "team.json", default={}) or {}
            team_names = set()
            for p in team_data.get("roster", []) or []:
                full = f"{(p.get('first') or '').strip()} {(p.get('last') or '').strip()}".strip()
                if full:
                    team_names.add(full)
            if team_names:
                for p in roster:
                    full = f"{(p.get('first') or '').strip()} {(p.get('last') or '').strip()}".strip()
                    p["is_ghost"] = bool(full and full not in team_names and not p.get("is_sub"))
        except Exception as _ge:
            logging.debug("[Announcer] Ghost detection skipped: %s", _ge)

        payload = {"roster": roster, "stats": stats}
        if fallback_used:
            payload["fallback"] = True
            payload["fallback_reason"] = fallback_reason
        # Persist a static cache so nginx can serve the last-known-good
        # roster directly (under /data/sharks/announcer_roster.json) when
        # this Flask process is down or returning 502/503. Only write when
        # we actually have players to avoid overwriting a good cache with
        # an empty list.
        if roster:
            try:
                static_payload = dict(payload)
                static_payload["last_updated"] = datetime.now(ET).isoformat()
                _write_json_file(SHARKS_DIR / "announcer_roster.json", static_payload)
            except Exception as _we:
                logging.warning("[Announcer] static roster cache write failed: %s", _we)
        return jsonify(payload)
    except Exception as e:
        logging.error("[Announcer] roster route failed catastrophically: %s", e, exc_info=True)
        # Never return 500 — return a 503 JSON payload so the client knows
        # to fall back to the static cache instead of hot-retrying.
        return jsonify({
            "roster": [],
            "stats": {"total": 0, "ready": 0, "pending": 0, "error": 0},
            "fallback": True,
            "fallback_reason": f"unhandled: {e}",
            "error": "service_unavailable",
        }), 503


@app.route('/api/announcer/player/<player_id>', methods=['DELETE'])
def handle_announcer_player_delete(player_id):
    """Remove a player from the announcer roster entirely."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid
    try:
        from announcer_engine import (load_announcer_roster, save_announcer_roster,
                                      _bootstrap_roster_from_team)
        roster = load_announcer_roster()
        new_roster = [p for p in roster if p.get("id") != player_id]
        if len(new_roster) == len(roster):
            return jsonify({"error": "player_not_found"}), 404
        # Someone GameChanger still lists is re-added, blank, on the next
        # roster load, so "removing" her only deleted her calls and songs.
        if any(p.get("id") == player_id for p in _bootstrap_roster_from_team()):
            return jsonify({"error": "player_on_team"}), 409
        save_announcer_roster(new_roster)
        return jsonify({"status": "removed", "player_id": player_id})
    except Exception as e:
        logging.error("[Announcer] player delete error: %s", e)
        return jsonify({"error": "delete_failed"}), 500


@app.route('/api/announcer/render/<player_id>', methods=['POST'])
def handle_announcer_render(player_id):
    """Trigger TTS render for a single player.

    Routing:
      quality=best + Mac alive  → enqueue job in render_queue (Mac polling worker)
      quality=best + Mac offline → demote to quality=quick + draft_quality=true
      quality=quick              → background thread on Pi (LocalVLLM or Replicate 0.6B)
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid

    import threading
    from announcer_engine import render_player_audio, get_player_by_id, update_player, rendering_fields

    player = get_player_by_id(player_id)
    if not player:
        return jsonify({"error": "player_not_found"}), 404

    req_data = request.get_json(silent=True) or {}
    # Only a situational render (the Halo achievement path) sends game_context.
    # A plain Render from the roster tab must produce the standard walk-up —
    # this used to substitute whatever live state was left in memory, so a
    # clip rendered the day after a game could open "with the bases loaded".
    game_context = req_data.get("game_context") or None
    requested_quality = str(req_data.get("quality") or "best")
    if requested_quality not in ("quick", "best"):
        requested_quality = "best"
    # "Add announcement" names the voice; otherwise the player's own or the team's.
    from announcer_engine import get_voice_profile, resolve_voice_profile
    voice_id = str(req_data.get("voice_id") or "").strip()[:32] or None
    if voice_id and not get_voice_profile(voice_id):
        return jsonify({"error": "unknown_voice_profile"}), 400
    voice = get_voice_profile(voice_id) or resolve_voice_profile(player)

    adb = _announcer_db()

    if requested_quality == "best" and adb.is_worker_alive(max_age_seconds=_MAC_HEARTBEAT_MAX_AGE):
        # Mac is online — enqueue for Best Quality render
        from announcer_engine import script_for_worker, pa_style_instruct
        job = adb.enqueue_render(player_id, game_context, quality="best",
                                 text=script_for_worker(player, game_context),
                                 instruct=voice.get("qwen_instruct") or pa_style_instruct("stadium"),
                                 voice=voice["id"])
        # Mark the row in the same request, linked to this job, so the PWA's
        # next poll sees it in flight and a FAILED report can find it.
        update_player(player_id, rendering_fields(job["id"]))
        logging.info("[Announcer] Queued best-quality render: player=%s job=%s", player_id, job["id"])
        return jsonify({"status": "queued", "quality": "best", "job_id": job["id"],
                        "player_id": player_id}), 202

    # Mac offline or quick explicitly requested — render on Pi.
    # Only flag a draft (and queue a re-render) if a worker has ever checked in;
    # no worker has ever run in prod, so this used to add one orphan job to
    # render_queue per Render tap, forever.
    effective_quality = "quick"
    draft = requested_quality == "best" and adb.get_heartbeat_info() is not None

    def _bg_render():
        try:
            render_player_audio(player_id, game_context=game_context, quality="quick",
                                voice_id=voice["id"])
            if draft:
                # Flag as draft so the worker re-renders when it comes back.
                # The job must carry its script: a worker fails any job
                # without one ("legacy job without a script").
                from announcer_engine import script_for_worker, pa_style_instruct
                job = adb.enqueue_render(player_id, game_context, quality="best",
                                         text=script_for_worker(player, game_context),
                                         instruct=voice.get("qwen_instruct") or pa_style_instruct("stadium"),
                                         voice=voice["id"])
                adb.update_job_status(job["id"], "PENDING", draft_quality=True)
        except Exception as e:
            logging.error("[Announcer] bg render failed for %s: %s", player_id, e)

    # Mark the row before the thread starts. The thread used to be the first
    # to write "rendering", so the PWA's immediate re-fetch could still see the
    # old status, conclude nothing was in flight and stop polling.
    update_player(player_id, rendering_fields())
    threading.Thread(target=_bg_render, daemon=True).start()
    return jsonify({"status": "rendering", "quality": effective_quality,
                    "draft_quality": draft, "player_id": player_id}), 202


@app.route('/api/announcer/render-all', methods=['POST'])
def handle_announcer_render_all():
    """Batch render all pending players (sequential, in background).

    Body `{voice_id}` instead makes a new call in that voice for every active
    player, whatever their status; it is added next to their existing calls.
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked

    import threading
    from announcer_engine import claim_render_batch, render_players

    voice_id = str((request.get_json(silent=True) or {}).get("voice_id") or "").strip()
    if voice_id:
        from announcer_engine import get_voice_profile, provider_unavailable_reason, claim_voice_batch
        profile = get_voice_profile(voice_id) if _VOICE_PROFILE_ID_RE.match(voice_id) else None
        if not profile:
            return jsonify({"error": "unknown_voice_profile"}), 400
        # Refuse before claiming: otherwise every row, good calls included,
        # would flip to "rendering" and then to "error".
        reason = provider_unavailable_reason(profile)
        if reason:
            return jsonify({"error": "voice_unavailable", "reason": reason}), 409

    # Every player in the batch shows "rendering" before this returns.
    ids = claim_voice_batch() if voice_id else claim_render_batch()

    def _bg_render_all():
        try:
            result = render_players(ids, voice_id=voice_id) if voice_id else render_players(ids)
            logging.info("[Announcer] Batch render: %s", result)
        except Exception as e:
            logging.error("[Announcer] batch render error: %s", e)

    if ids:
        threading.Thread(target=_bg_render_all, daemon=True).start()
    return jsonify({"status": "rendering_all", "count": len(ids), "player_ids": ids,
                    **({"voice_id": voice_id} if voice_id else {})}), 202


_LOCAL_SONG_URL_RE = re.compile(r"^/audio/(music/[A-Za-z0-9_-]+|walkup)/[A-Za-z0-9_-]+\.(mp3|m4a|ogg|wav)$")
# Bounds for a player's song_gap, mirrored by GAP_MIN / GAP_MAX in client/src/utils/audioController.js.
SONG_GAP_MIN, SONG_GAP_MAX = -3.0, 3.0


@app.route('/api/announcer/phonetics/<player_id>', methods=['POST'])
def handle_announcer_phonetics(player_id):
    """Update phonetic spelling and TTS instruction for a player."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid

    from announcer_engine import update_player, build_announcement_text, get_player_by_id, MAX_SONGS

    data = request.get_json(silent=True) or {}
    phonetic = (data.get("phonetic_hint") or "")[:200]
    instruction = (data.get("tts_instruction") or "")[:500]
    walkup_url = (data.get("walkup_song_url") or "")[:500]
    intro_ts = data.get("intro_timestamp")

    current = get_player_by_id(player_id)
    if not current:
        return jsonify({"error": "player_not_found"}), 404
    # Pin and delete requests send only their own field, so a missing key
    # leaves the stored value alone rather than blanking it.
    updates = {}
    if "phonetic_hint" in data:
        updates["phonetic_hint"] = phonetic
    if "tts_instruction" in data:
        updates["tts_instruction"] = instruction
    # Only a change to how the name is said makes the existing clips stale;
    # saving songs or pins must not light up "Render".
    if any(v != (current.get(k) or "") for k, v in updates.items()):
        updates["status"] = "pending"

    if "songs" in data:
        raw = data.get("songs")
        if not isinstance(raw, list) or len(raw) > MAX_SONGS:
            return jsonify({"error": "songs_invalid", "max": MAX_SONGS}), 400
        songs = []
        for s in raw:
            url = str((s or {}).get("url") or "").strip()[:500]
            if not url:
                continue
            # Uploaded songs live on this server (/audio/music/...), so a
            # same-origin path is as valid as an http(s) link.
            if urlparse(url).scheme not in ("http", "https") and not _LOCAL_SONG_URL_RE.match(url):
                return jsonify({"error": "song url must be HTTP(S)"}), 400
            try:
                start = max(0.0, min(float(s.get("start") or 0), 300.0))
            except (TypeError, ValueError):
                start = 0.0
            sid = str(s.get("id") or "").strip()[:16] or uuid.uuid4().hex[:8]
            entry = {"id": sid, "url": url, "start": start}
            label = re.sub(r"\s+", " ", str(s.get("label") or "")).strip()[:80]
            if label:
                entry["label"] = label
            songs.append(entry)
        updates["songs"] = songs
        # Keep the single-song fields in step for anything that still reads them.
        updates["walkup_song_url"] = songs[0]["url"] if songs else ""
        updates["intro_timestamp"] = songs[0]["start"] if songs else 5.0
        walkup_url, intro_ts = "", None
    if "song_pick" in data:
        updates["song_pick"] = str(data.get("song_pick") or "")[:16]
    if "intro_pick" in data:
        updates["intro_pick"] = str(data.get("intro_pick") or "")[:16]
    if data.get("remove_intro"):
        gone = str(data["remove_intro"])[:16]
        intros = [i for i in current.get("intros") or [] if i.get("id") != gone]
        updates["intros"] = intros
        updates["announcer_audio_url"] = intros[-1]["clip_url"] if intros else ""
        if not intros:
            updates["status"] = "pending"
        if current.get("intro_pick") == gone:
            updates["intro_pick"] = ""
    if "voice_profile_id" in data:
        from announcer_engine import get_voice_profile
        vp = str(data.get("voice_profile_id") or "").strip()[:32]
        if vp and not get_voice_profile(vp):
            return jsonify({"error": "unknown_voice_profile"}), 400
        updates["voice_profile_id"] = vp
    if walkup_url:
        parsed_url = urlparse(walkup_url)
        if parsed_url.scheme not in ('http', 'https', ''):
            return jsonify({"error": "walkup_song_url must be HTTP(S)"}), 400
        updates["walkup_song_url"] = walkup_url
    if intro_ts is not None:
        try:
            updates["intro_timestamp"] = max(0.0, min(float(intro_ts), 300.0))
        except (TypeError, ValueError):
            pass
    # Seconds between the call ending and the song starting; negative brings
    # the song in under the call. The PWA clamps the same way (audioController).
    if "song_gap" in data:
        try:
            updates["song_gap"] = max(SONG_GAP_MIN, min(float(data.get("song_gap")), SONG_GAP_MAX))
        except (TypeError, ValueError):
            return jsonify({"error": "song_gap_invalid"}), 400

    updated = update_player(player_id, updates)
    if not updated:
        return jsonify({"error": "player_not_found"}), 404

    # Preview the standard walk-up — the coach is checking how the name reads.
    preview = build_announcement_text(updated, game_context=None)
    return jsonify({"status": "ok", "player": updated, "announcement_preview": preview})


@app.route('/api/announcer/add-sub', methods=['POST'])
def handle_announcer_add_sub():
    """Add a borrowed/sub player to the announcer roster."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked

    from announcer_engine import load_announcer_roster, save_announcer_roster, render_player_audio

    data = request.get_json(silent=True) or {}
    first = (data.get("first") or "").strip()[:64]
    last = (data.get("last") or "").strip()[:64]
    number = str(data.get("number") or "").strip()[:4]

    if not first:
        return jsonify({"error": "first_name_required"}), 400

    from announcer_engine import _sanitize_player_id, rendering_fields
    player_id = _sanitize_player_id(f"{number}-{first}-{last}")
    roster = load_announcer_roster()

    # Check for duplicate
    if any(p.get("id") == player_id for p in roster):
        return jsonify({"error": "player_already_exists", "player_id": player_id}), 409

    entry = {
        "id": player_id,
        "first": first,
        "last": last,
        "number": number,
        "phonetic_hint": (data.get("phonetic_hint") or "")[:200],
        "tts_instruction": "",
        "walkup_song_url": "",
        "intro_timestamp": 5.0,
        "announcer_audio_url": "",
        "is_active": True,
        # Not on team.json: keeps reconcile from deactivating her.
        "is_sub": True,
        "rendered_at": "",
        # Rendering from the first write, so the PWA polls until it lands.
        **rendering_fields(),
    }
    # Validate walkup URL scheme
    raw_walkup = (data.get("walkup_song_url") or "").strip()[:500]
    if raw_walkup:
        parsed_wu = urlparse(raw_walkup)
        if parsed_wu.scheme in ('http', 'https', ''):
            entry["walkup_song_url"] = raw_walkup

    roster.append(entry)
    save_announcer_roster(roster)

    # Background render
    import threading
    def _bg():
        try:
            render_player_audio(player_id)
        except Exception as e:
            logging.error("[Announcer] sub render failed: %s", e)

    threading.Thread(target=_bg, daemon=True).start()
    return jsonify({"status": "added", "player": entry}), 201


@app.route('/api/announcer/clip/<player_id>', methods=['GET'])
def handle_announcer_clip(player_id):
    """Serve the latest rendered clip for a player."""
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid

    from announcer_engine import get_player_by_id, CLIPS_DIR, _sanitize_player_id
    player = get_player_by_id(player_id)
    if not player:
        return jsonify({"error": "player_not_found"}), 404

    clip_dir = CLIPS_DIR / _sanitize_player_id(player_id)
    if not clip_dir.exists():
        return jsonify({"error": "no_clips"}), 404

    clips = sorted(clip_dir.glob("*.mp3"), reverse=True)
    if not clips:
        return jsonify({"error": "no_clips"}), 404

    return Response(
        clips[0].read_bytes(),
        mimetype="audio/mpeg",
        headers={"Content-Disposition": f'inline; filename="{player_id}.mp3"'},
    )


@app.route('/api/announcer/voice-profiles', methods=['GET'])
def handle_announcer_voice_profiles():
    """List available voice profiles and which one is the team default."""
    try:
        from announcer_engine import load_voice_profiles, get_default_voice_profile_id
        return jsonify({"profiles": load_voice_profiles(),
                        "default_id": get_default_voice_profile_id()})
    except Exception as e:
        logging.error("[Announcer] voice profiles error: %s", e)
        return jsonify({"error": "voice_profiles_failed"}), 500


_VOICE_PROFILE_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


@app.route('/api/announcer/voice-profiles/default', methods=['POST'])
def handle_announcer_voice_profile_default():
    """Set the team's announcer voice.  Players without a per-player override
    are marked pending so Render All picks them up; their old clip stays
    playable until the new one lands."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    profile_id = str(data.get("profile_id") or "").strip()
    if not _VOICE_PROFILE_ID_RE.match(profile_id):
        return jsonify({"error": "invalid_profile_id"}), 400
    from announcer_engine import (set_default_voice_profile, load_announcer_roster,
                                  save_announcer_roster, _ROSTER_LOCK,
                                  get_voice_profile, provider_unavailable_reason)
    profile = get_voice_profile(profile_id)
    if profile and provider_unavailable_reason(profile):
        return jsonify({"error": "voice_unavailable",
                        "reason": provider_unavailable_reason(profile)}), 409
    try:
        set_default_voice_profile(profile_id)
    except ValueError:
        return jsonify({"error": "unknown_profile"}), 404
    marked = 0
    with _ROSTER_LOCK:
        roster = load_announcer_roster()
        for p in roster:
            if p.get("is_active") and not p.get("voice_profile_id") and p.get("status") == "ready":
                p["status"] = "pending"
                marked += 1
        save_announcer_roster(roster)
    return jsonify({"status": "ok", "default_id": profile_id, "marked_pending": marked})


@app.route('/api/announcer/voice-sample/<profile_id>', methods=['GET'])
def handle_announcer_voice_sample(profile_id):
    """Short sample line in the given voice, rendered once and cached."""
    if not _VOICE_PROFILE_ID_RE.match(profile_id or ""):
        return jsonify({"error": "invalid_profile_id"}), 400
    try:
        from announcer_engine import render_voice_sample, get_voice_profile, provider_unavailable_reason
        profile = get_voice_profile(profile_id)
        reason = provider_unavailable_reason(profile) if profile else ""
        if reason:
            return jsonify({"error": "voice_unavailable", "reason": reason}), 409
        path = render_voice_sample(profile_id)
    except ValueError:
        return jsonify({"error": "unknown_profile"}), 404
    except Exception as e:
        logging.error("[Announcer] voice sample failed for %s: %s", profile_id, e)
        return jsonify({"error": "sample_failed"}), 503
    return Response(path.read_bytes(), mimetype="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.route('/api/announcer/voice-library/search', methods=['GET'])
def handle_announcer_voice_library_search():
    """Search the public fish.audio voice catalogue (no key needed)."""
    query = request.args.get("q", "").strip()
    if not 2 <= len(query) <= 60:
        return jsonify({"error": "invalid_query"}), 400
    try:
        from announcer_engine import search_fish_voices
        return jsonify({"results": search_fish_voices(query, limit=12)})
    except Exception as e:
        logging.warning("[Announcer] fish.audio search failed: %s", e)
        return jsonify({"error": "voice_search_failed"}), 502


@app.route('/api/announcer/voice-profiles', methods=['POST'])
def handle_announcer_voice_profile_add():
    """Add a fish.audio catalogue voice. Body: {fish_reference_id, name?}."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    data = request.get_json(silent=True) or {}
    from announcer_engine import add_custom_voice_profile, VoiceProfileError
    try:
        profile = add_custom_voice_profile(str(data.get("fish_reference_id") or ""),
                                           str(data.get("name") or ""))
    except VoiceProfileError as e:
        return jsonify({"error": e.code}), e.status
    return jsonify({"status": "ok", "profile": profile}), 201


@app.route('/api/announcer/voice-profiles/<profile_id>', methods=['DELETE'])
def handle_announcer_voice_profile_delete(profile_id):
    """Remove a custom voice. Built-in voices answer 409."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    if not _VOICE_PROFILE_ID_RE.match(profile_id or ""):
        return jsonify({"error": "invalid_profile_id"}), 400
    from announcer_engine import delete_custom_voice_profile, VoiceProfileError
    try:
        delete_custom_voice_profile(profile_id)
    except VoiceProfileError as e:
        return jsonify({"error": e.code}), e.status
    return jsonify({"status": "ok", "deleted": profile_id})


# ---------------------------------------------------------------------------
# Announcer — Deep-Render & Shuffle routes
# ---------------------------------------------------------------------------

def _announcer_db():
    """Lazy import + init of announcer_db to avoid circular imports at startup."""
    import announcer_db as _adb
    _adb.init_db()
    return _adb


_MAC_HEARTBEAT_MAX_AGE = int(os.getenv("MAC_HEARTBEAT_MAX_AGE", "30"))


@app.route('/api/announcer/heartbeat', methods=['POST'])
def handle_announcer_heartbeat():
    """Mac render worker posts here every 30s to signal availability."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}
    worker_id = str(data.get("worker_id") or "mac")[:64]
    version = str(data.get("version") or "")[:32]

    _announcer_db().update_heartbeat(worker_id, version)
    return jsonify({"status": "ok", "worker_id": worker_id})


@app.route('/api/announcer/render-queue', methods=['GET'])
def handle_announcer_render_queue_get():
    """Render workers poll for PENDING best-quality jobs."""
    blocked = _require_worker_token()
    if blocked:
        return blocked
    adb = _announcer_db()
    jobs = adb.get_pending_jobs(quality="best")
    return jsonify({"jobs": jobs})


@app.route('/api/announcer/render-queue/<job_id>', methods=['PATCH'])
def handle_announcer_render_queue_claim(job_id):
    """A render worker claims a job (PENDING → PROCESSING) or reports it FAILED/COMPLETED."""
    blocked = _require_worker_token()
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}
    worker_id = str(data.get("worker_id") or "mac")[:64]
    new_status = str(data.get("status") or "PROCESSING")

    if new_status not in ("PROCESSING", "COMPLETED", "FAILED"):
        return jsonify({"error": "invalid_status"}), 400

    adb = _announcer_db()
    job = adb.get_job(job_id)
    if not job:
        return jsonify({"error": "job_not_found"}), 404

    if new_status == "PROCESSING":
        # Explicit claim of a specific job (as opposed to claim_next_job()'s
        # pick-the-head-of-queue). update_job_status() writes completed_at and
        # clears error/draft_quality, so it is NOT equivalent here — the claim
        # goes through announcer_db.claim_job() instead of inline SQL.
        if not adb.claim_job(job_id, worker_id):
            return jsonify({"error": "already_claimed"}), 409
    else:
        error = str(data.get("error") or "")[:500] if new_status == "FAILED" else None
        draft = bool(data.get("draft_quality", False))
        adb.update_job_status(job_id, new_status, error=error, draft_quality=draft)
        if new_status == "FAILED":
            from announcer_engine import mark_job_failed
            mark_job_failed(job, error or "")

    updated = adb.get_job(job_id)
    return jsonify({"status": "ok", "job": updated})


@app.route('/api/announcer/render-complete/<job_id>', methods=['POST'])
def handle_announcer_render_complete(job_id):
    """Mac uploads finished FLAC master + MP3 proxy after Best Quality render.

    Expects multipart/form-data with field `audio`: the raw WAV/MP3 the
    worker synthesised. The Pi applies the Stadium Wrap itself, so a worker
    needs no FFmpeg. Multipart can't pass _guard_mutating_request (JSON-only),
    so this route requires the worker token instead.
    """
    blocked = _require_worker_token()
    if blocked:
        return blocked
    adb = _announcer_db()
    job = adb.get_job(job_id)
    if not job:
        return jsonify({"error": "job_not_found"}), 404

    audio_file = request.files.get("audio")
    if not audio_file:
        return jsonify({"error": "audio_required"}), 400

    from announcer_engine import save_job_audio
    try:
        clip_url = save_job_audio(job, audio_file.read())
    except Exception as e:
        adb.update_job_status(job_id, "FAILED", error=str(e)[:500])
        from announcer_engine import mark_job_failed
        mark_job_failed(job, str(e))
        logging.error("[Announcer] render-complete failed: job=%s: %s", job_id, e)
        return jsonify({"error": "save_failed"}), 500

    adb.set_job_clip(job_id, clip_url)
    logging.info("[Announcer] render-complete: job=%s kind=%s clip=%s", job_id, job.get("kind"), clip_url)
    return jsonify({"status": "ok", "clip_url": clip_url})


@app.route('/api/announcer/pa', methods=['POST'])
def handle_announcer_pa_create():
    """Render a free-text PA announcement.

    Worker online → queued for Qwen3-TTS on the worker. Otherwise the Pi
    renders it now through its quick provider chain.
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    from announcer_engine import PA_MAX_CHARS, PA_STYLES, pa_style_instruct

    data = request.get_json(silent=True) or {}
    text = " ".join(str(data.get("text") or "").split())
    if not text:
        return jsonify({"error": "text_required"}), 400
    if len(text) > PA_MAX_CHARS:
        return jsonify({"error": "text_too_long", "max_chars": PA_MAX_CHARS}), 400
    style = str(data.get("style") or "")
    if style and style not in PA_STYLES:
        return jsonify({"error": "unknown_style"}), 400

    adb = _announcer_db()
    instruct = pa_style_instruct(style)
    if adb.is_worker_alive(max_age_seconds=_MAC_HEARTBEAT_MAX_AGE):
        job = adb.enqueue_render("pa", {}, quality="best", kind="pa", text=text, instruct=instruct)
        return jsonify({"status": "queued", "job": job}), 202

    job = adb.enqueue_render("pa", {}, quality="quick", kind="pa", text=text,
                             instruct=instruct, status="PROCESSING")

    import threading

    def _bg_pa():
        from announcer_engine import render_pa_on_pi, save_job_audio
        try:
            adb.set_job_clip(job["id"], save_job_audio(job, render_pa_on_pi(text)))
        except Exception as e:
            logging.error("[Announcer] PA render failed: job=%s: %s", job["id"], e)
            adb.update_job_status(job["id"], "FAILED", error=str(e)[:500])

    threading.Thread(target=_bg_pa, daemon=True).start()
    return jsonify({"status": "rendering", "job": job}), 202


@app.route('/api/announcer/pa', methods=['GET'])
def handle_announcer_pa_list():
    """Recent PA announcements plus the style presets for the picker."""
    from announcer_engine import PA_STYLES, DEFAULT_PA_STYLE
    return jsonify({
        "announcements": _announcer_db().list_pa_jobs(),
        "styles": [{"id": k, "name": v["name"]} for k, v in PA_STYLES.items()],
        "default_style": DEFAULT_PA_STYLE,
    })


@app.route('/api/announcer/render-status/<player_id>', methods=['GET'])
def handle_announcer_render_status(player_id):
    """SSE stream — pushes render quality label every 2s.

    Quality labels:
      'Archival Quality' — Best Quality render completed (FLAC master exists)
      'Field Quality'    — Quick Render or draft_quality fallback
      'Rendering'        — in-flight
      'Idle'             — no recent job
    """
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid

    def _generate():
        import time
        adb = _announcer_db()
        while True:
            job = adb.get_player_render_status(player_id)
            if job:
                status = job["status"]
                if status == "COMPLETED":
                    label = "Field Quality" if job["draft_quality"] else "Archival Quality"
                elif status in ("PENDING", "PROCESSING"):
                    label = "Rendering"
                else:
                    label = "Error"
                payload = {
                    "status": status,
                    "quality": job["quality"],
                    "draft_quality": bool(job["draft_quality"]),
                    "quality_label": label,
                    "job_id": job["id"],
                }
            else:
                payload = {"status": "idle", "quality_label": "Idle"}

            yield f"data: {json.dumps(payload)}\n\n"
            time.sleep(2)

    from flask import Response, stream_with_context
    return Response(
        stream_with_context(_generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route('/api/announcer/songs/<player_id>', methods=['GET'])
def handle_announcer_songs_get(player_id):
    """List the walk-up song pool for a player."""
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid

    adb = _announcer_db()
    songs = adb.get_player_songs(player_id)
    return jsonify({"player_id": player_id, "songs": songs})


@app.route('/api/announcer/songs/<player_id>', methods=['POST'])
def handle_announcer_songs_add(player_id):
    """Add a song to a player's walk-up pool."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid

    data = request.get_json(silent=True) or {}
    song_url = (data.get("song_url") or "").strip()[:500]
    song_label = (data.get("song_label") or "").strip()[:200]

    if not song_url:
        return jsonify({"error": "song_url_required"}), 400

    parsed = urlparse(song_url)
    if parsed.scheme not in ("http", "https"):
        return jsonify({"error": "song_url must be http(s)"}), 400

    adb = _announcer_db()
    songs = adb.add_player_song(player_id, song_url, song_label)
    return jsonify({"player_id": player_id, "songs": songs}), 201


@app.route('/api/announcer/songs/<player_id>/<int:song_id>', methods=['DELETE'])
def handle_announcer_songs_delete(player_id, song_id):
    """Remove a song from a player's walk-up pool."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid

    adb = _announcer_db()
    adb.remove_player_song(song_id, player_id)
    songs = adb.get_player_songs(player_id)
    return jsonify({"player_id": player_id, "songs": songs})


@app.route('/api/announcer/songs/search', methods=['GET'])
def handle_song_search():
    """YouTube walk-up song search via yt-dlp.

    Query params:
      q     — search string (required)
      limit — max results 1-20 (default 8)

    Returns: [{video_id, title, uploader, duration, thumbnail}]
    """
    q = request.args.get('q', '').strip()[:200]
    if not q:
        return jsonify({'error': 'q_required'}), 400
    limit = min(_safe_int(request.args.get('limit'), 8), 20)
    try:
        import yt_dlp  # installed via requirements.txt
        ydl_opts = {
            'quiet': True,
            'extract_flat': True,
            'no_warnings': True,
            'default_search': f'ytsearch{limit}',
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{q}", download=False)
        results = [
            {
                'video_id': e.get('id'),
                'title': e.get('title'),
                'uploader': e.get('uploader') or e.get('channel'),
                'duration': e.get('duration'),
                'thumbnail': e.get('thumbnail'),
            }
            for e in (info.get('entries') or [])
            if e.get('id')
        ]
        return jsonify({'results': results, 'query': q})
    except ImportError:
        return jsonify({'error': 'yt_dlp_not_installed', 'detail': 'Run: pip install yt-dlp on the Pi'}), 503
    except Exception as e:
        logging.error("[Walkup] Search error: %s", e)
        return jsonify({'error': 'search_failed', 'detail': str(e)}), 500


@app.route('/api/announcer/songs/download', methods=['POST'])
def handle_song_download():
    """Download a YouTube video as a local MP3 walk-up song.

    Body: {video_id: "11charYTid", title: "Song Title"}
    Returns: {status, file_url: "/audio/walkup/{id}.mp3", title}
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}
    video_id = (data.get('video_id') or '').strip()
    title = (data.get('title') or '').strip()[:200]

    if not re.match(r'^[A-Za-z0-9_-]{11}$', video_id):
        return jsonify({'error': 'invalid_video_id'}), 400

    WALKUP_DIR.mkdir(parents=True, exist_ok=True)
    out_mp3 = WALKUP_DIR / f"{video_id}.mp3"

    if out_mp3.exists() and out_mp3.stat().st_size > 10000:
        return jsonify({'status': 'cached', 'file_url': f'/audio/walkup/{video_id}.mp3', 'title': title})

    try:
        import yt_dlp
        ydl_opts = {
            'format': 'bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'outtmpl': str(WALKUP_DIR / f'{video_id}.%(ext)s'),
            'quiet': True,
            'no_warnings': True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])

        if out_mp3.exists() and out_mp3.stat().st_size > 10000:
            logging.info("[Walkup] Downloaded: %s → %s", video_id, out_mp3.name)
            return jsonify({'status': 'downloaded', 'file_url': f'/audio/walkup/{video_id}.mp3', 'title': title})
        return jsonify({'error': 'download_failed', 'detail': 'MP3 not found after extraction — ffmpeg may be missing'}), 500
    except ImportError:
        return jsonify({'error': 'yt_dlp_not_installed', 'detail': 'Run: pip install yt-dlp on the Pi'}), 503
    except Exception as e:
        logging.error("[Walkup] Download error for %s: %s", video_id, e)
        return jsonify({'error': 'download_failed', 'detail': str(e)}), 500


@app.route('/audio/walkup/<filename>', methods=['GET'])
def serve_walkup_audio(filename):
    """Serve a locally downloaded walk-up song MP3."""
    if not re.match(r'^[A-Za-z0-9_-]+\.mp3$', filename):
        return '', 404
    return send_from_directory(str(WALKUP_DIR), filename, mimetype='audio/mpeg')


# ---------------------------------------------------------------------------
# Apex Music Fetcher — local-file scan, URL ingest, LRP "next" endpoint
# ---------------------------------------------------------------------------

@app.route('/audio/music/<player_id>/<filename>', methods=['GET'])
def serve_music_clip(player_id, filename):
    """Serve a normalized hook clip from data/music/clips/<player_id>/."""
    try:
        from music_ingest import serve_music_path
    except ImportError as e:
        logging.error("[Music] serve import failed: %s", e)
        return '', 503
    target = serve_music_path(player_id, filename)
    if not target:
        return '', 404
    from announcer_media import mimetype_for
    return send_from_directory(str(target.parent), target.name, mimetype=mimetype_for(target.name))


# ---------------------------------------------------------------------------
# Coach uploads (songs, calls, soundboard) and the manual batting order.
# Multipart can't pass _guard_mutating_request (JSON-only), so upload routes
# check the Origin here; _security_before_request has already applied the
# team-password gate, the write token and the rate limit.
# ---------------------------------------------------------------------------

def _guard_multipart_origin():
    origin = _request_origin()
    if not origin:
        return jsonify({"error": "origin_required"}), 403
    if origin not in WRITE_ORIGINS:
        logging.warning("[Security] Blocked upload from disallowed origin: %s", _sanitize_log(origin))
        return jsonify({"error": "forbidden_origin"}), 403
    return None


def _uploaded_file():
    """(filename, bytes) of the multipart `file` field, or (None, None)."""
    f = request.files.get("file")
    if not f:
        return None, None
    return (f.filename or ""), f.read()


@app.route('/api/announcer/songs/<player_id>/upload', methods=['POST'])
def handle_announcer_song_upload(player_id):
    """Add an uploaded MP3/WAV/M4A to a player's walk-up songs (plays from the top)."""
    blocked = _guard_multipart_origin() or _validate_player_id(player_id)
    if blocked:
        return blocked
    import announcer_engine as ae
    import announcer_media as am
    player = ae.get_player_by_id(player_id)
    if not player:
        return jsonify({"error": "player_not_found"}), 404
    if len(player.get("songs") or []) >= ae.MAX_SONGS:
        return jsonify({"error": "songs_full", "max": ae.MAX_SONGS}), 409
    filename, data = _uploaded_file()
    if data is None:
        return jsonify({"error": "file_required"}), 400
    try:
        song = am.save_song_upload(player_id, filename, data, request.form.get("label", ""))
    except am.UploadError as e:
        return jsonify({"error": e.code}), e.status
    with ae._ROSTER_LOCK:
        current = ae.get_player_by_id(player_id)
        songs = list((current or {}).get("songs") or [])
        if not current or len(songs) >= ae.MAX_SONGS:
            return jsonify({"error": "songs_full", "max": ae.MAX_SONGS}), 409
        songs.append(song)
        updated = ae.update_player(player_id, {
            "songs": songs, "walkup_song_url": songs[0]["url"], "intro_timestamp": songs[0]["start"],
        })
    # Same pool row music_ingest writes, so /api/music/next and the song
    # pool routes see uploads too. The roster entry above is what the tab plays.
    try:
        _announcer_db().add_player_song(
            player_id=player_id, song_url=song["url"], song_label=song["label"], source="upload",
            source_id=song["id"], optimal_start_ms=0, file_path=song["url"],
        )
    except Exception as e:
        logging.warning("[Announcer] player_songs row for upload failed: %s", e)
    logging.info("[Announcer] song uploaded: player=%s url=%s", _sanitize_log(player_id), song["url"])
    return jsonify({"status": "ok", "song": song, "player": updated}), 201


@app.route('/api/announcer/calls/<player_id>/upload', methods=['POST'])
def handle_announcer_call_upload(player_id):
    """Add a pre-recorded call (MP3/WAV/M4A) to a player's calls."""
    blocked = _guard_multipart_origin() or _validate_player_id(player_id)
    if blocked:
        return blocked
    import announcer_engine as ae
    import announcer_media as am
    if not ae.get_player_by_id(player_id):
        return jsonify({"error": "player_not_found"}), 404
    _filename, data = _uploaded_file()
    if data is None:
        return jsonify({"error": "file_required"}), 400
    try:
        clip_url = am.save_call_upload(player_id, data)
    except am.UploadError as e:
        return jsonify({"error": e.code}), e.status
    with ae._ROSTER_LOCK:
        current = ae.get_player_by_id(player_id) or {}
        # A player with no call at all is ready once she has this one. An
        # in-flight render (SIGN-019) and existing calls keep their status.
        updates = {}
        if not (current.get("intros") or []) and current.get("status") != "rendering":
            updates = {"status": "ready", "error_message": "", "wrap_version": ae.STADIUM_WRAP_VERSION}
        updated = ae.add_intro(player_id, clip_url, "upload", False, updates)
    if not updated:
        return jsonify({"error": "player_not_found"}), 404
    logging.info("[Announcer] call uploaded: player=%s clip=%s", _sanitize_log(player_id), clip_url)
    return jsonify({"status": "ok", "clip_url": clip_url, "player": updated}), 201


@app.route('/api/announcer/soundboard', methods=['GET'])
def handle_soundboard_list():
    """Built-in effects (rendered on first listing) followed by uploaded ones."""
    import announcer_media as am
    return jsonify({"sounds": am.list_sounds(), "max_uploaded": am.MAX_SOUNDS})


@app.route('/api/announcer/soundboard/upload', methods=['POST'])
def handle_soundboard_upload():
    """Add an effect: multipart `file` (MP3/WAV/M4A) and optional `label` (24 chars)."""
    blocked = _guard_multipart_origin()
    if blocked:
        return blocked
    import announcer_media as am
    filename, data = _uploaded_file()
    if data is None:
        return jsonify({"error": "file_required"}), 400
    try:
        sound = am.add_sound(filename, data, request.form.get("label", ""))
    except am.UploadError as e:
        return jsonify({"error": e.code}), e.status
    return jsonify({"status": "ok", "sound": sound}), 201


@app.route('/api/announcer/soundboard/<sound_id>', methods=['DELETE'])
def handle_soundboard_delete(sound_id):
    """Remove an uploaded effect and its file. Built-ins can't be removed."""
    blocked = _guard_mutating_request() or _validate_path_slug(sound_id, "sound_id")
    if blocked:
        return blocked
    import announcer_media as am
    try:
        am.remove_sound(sound_id)
    except am.UploadError as e:
        return jsonify({"error": e.code}), e.status
    return jsonify({"status": "removed", "id": sound_id})


@app.route('/audio/soundboard/<filename>', methods=['GET'])
def serve_soundboard_audio(filename):
    """Serve a soundboard effect (nginx gates it behind the team password)."""
    import announcer_media as am
    target = am.soundboard_path(filename)
    if not target:
        return '', 404
    return send_from_directory(str(target.parent), target.name, mimetype=am.mimetype_for(target.name))


@app.route('/api/announcer/batting-order', methods=['PUT'])
def handle_batting_order_put():
    """Save the coach's batting order, {"order": [player ids]}. It wins over GameChanger's."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    import announcer_engine as ae
    import announcer_media as am
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "bad_request"}), 400
    active = [p["id"] for p in ae.load_announcer_roster()
              if p.get("id") and p.get("is_active") is not False and not p.get("is_ghost")]
    try:
        record = am.save_batting_order(data.get("order"), list(dict.fromkeys(active)))
    except am.UploadError as e:
        return jsonify({"error": e.code}), e.status
    return jsonify({"status": "ok", **record})


@app.route('/api/announcer/batting-order', methods=['DELETE'])
def handle_batting_order_delete():
    """Drop the coach's order; the GameChanger / optimiser order applies again."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    import announcer_media as am
    am.clear_batting_order()
    return jsonify({"status": "reset"})


@app.route('/api/music/scan/<player_id>', methods=['POST'])
def handle_music_scan(player_id):
    """Index local files in data/music/raw/<player_id>/ and produce hooks.

    Idempotent — files already registered with normalized hooks are skipped.
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid
    try:
        from music_ingest import scan_local_files, ffmpeg_available
        if not ffmpeg_available():
            return jsonify({'error': 'ffmpeg_unavailable', 'detail': 'Install ffmpeg on the Pi'}), 503
        results = scan_local_files(player_id)
        return jsonify({'player_id': player_id, 'tracks': results, 'count': len(results)})
    except Exception as e:
        logging.error("[Music] scan failed for %s: %s", player_id, e, exc_info=True)
        return jsonify({'error': 'scan_failed', 'detail': str(e)}), 500


@app.route('/api/music/ingest', methods=['POST'])
def handle_music_ingest():
    """Ingest a URL via yt-dlp → trim hook → -14 LUFS normalize.

    Body: {player_id, url, hook_start_ms?, hook_duration_s?, label?}
    Returns: {song_id, file_path, label, duration_ms, normalized_lufs, hook_start_ms}

    Synchronous: blocks until the hook clip is written to disk. The PWA
    "Add Song" UI shows a progress spinner during this call.
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked

    data = request.get_json(silent=True) or {}
    player_id = (data.get('player_id') or '').strip()
    url = (data.get('url') or '').strip()
    hook_start_ms = data.get('hook_start_ms')
    hook_duration_s = int(data.get('hook_duration_s') or 18)
    label = (data.get('label') or '').strip()[:200] or None

    if not re.match(r'^[A-Za-z0-9_-]+$', player_id) or len(player_id) > 80:
        return jsonify({'error': 'invalid_player_id'}), 400
    if not re.match(r'^https?://', url) or len(url) > 1024:
        return jsonify({'error': 'invalid_url'}), 400
    if not _is_ingest_url_allowed(url):
        logging.warning("[Music] Rejected ingest URL (not allow-listed): %s", _sanitize_log(url))
        return jsonify({'error': 'url_not_allowed'}), 400
    if hook_duration_s < 5 or hook_duration_s > 60:
        return jsonify({'error': 'hook_duration_out_of_range', 'detail': '5-60s'}), 400
    if hook_start_ms is not None:
        try:
            hook_start_ms = int(hook_start_ms)
            if hook_start_ms < 0 or hook_start_ms > 600_000:
                raise ValueError("out of range")
        except (TypeError, ValueError):
            return jsonify({'error': 'invalid_hook_start_ms'}), 400

    try:
        from music_ingest import ingest_url, ffmpeg_available, has_yt_dlp
        if not has_yt_dlp():
            return jsonify({'error': 'yt_dlp_not_installed'}), 503
        if not ffmpeg_available():
            return jsonify({'error': 'ffmpeg_unavailable'}), 503
        result = ingest_url(player_id, url,
                            hook_start_ms=hook_start_ms,
                            hook_duration_s=hook_duration_s,
                            label=label)
        return jsonify(result), 201
    except Exception as e:
        logging.error("[Music] ingest failed for %s/%s: %s", player_id, url, e, exc_info=True)
        return jsonify({'error': 'ingest_failed', 'detail': str(e)}), 500


@app.route('/api/music/next/<player_id>', methods=['GET'])
def handle_music_next(player_id):
    """Pick the next walk-up song for `player_id` and commit the play.

    Query params:
      session — game session id (default: today YYYY-MM-DD ET)
      peek    — '1' to NOT commit (used for pre-buffering)

    Response:
      {
        audio_url:        "/audio/music/<player_id>/<slug>-hook.mp3" (or original song_url),
        song_id:          int,
        song_label:       str,
        bpm_offset_ms:    int,
        bpm:              float | null,
        duration_ms:      int,
        optimal_start_ms: int,
        play_count:       int,
        committed:        bool,
        source:           "local" | "url" | ...,
      }
    """
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid
    session_id = (request.args.get('session') or
                  datetime.now(ET).strftime('%Y-%m-%d'))[:32]
    peek = request.args.get('peek') == '1'

    try:
        adb = _announcer_db()
        chosen = adb.pick_walkup_song(player_id, session_id, commit=not peek)
        if not chosen:
            return jsonify({'error': 'no_songs_in_pool', 'player_id': player_id}), 404

        audio_url = chosen.get('file_path') or chosen.get('song_url') or ''
        return jsonify({
            'audio_url':        audio_url,
            'song_id':          chosen.get('id'),
            'song_label':       chosen.get('song_label') or '',
            'bpm':              chosen.get('bpm'),
            'bpm_offset_ms':    chosen.get('bpm_offset_ms') or 0,
            'duration_ms':      chosen.get('duration_ms'),
            'optimal_start_ms': chosen.get('optimal_start_ms') or 0,
            'play_count':       chosen.get('play_count') or 0,
            'last_played_at':   chosen.get('last_played_at'),
            'committed':        not peek,
            'source':           chosen.get('source') or 'url',
            'session':          session_id,
        })
    except Exception as e:
        logging.error("[Music] next lookup failed for %s: %s", player_id, e, exc_info=True)
        return jsonify({'error': 'next_failed', 'detail': str(e)}), 500


@app.route('/api/music/songs/<player_id>/<int:song_id>/active', methods=['POST'])
def handle_music_set_active(player_id, song_id):
    """Toggle a song's is_active flag without dropping play-history.

    Body: {is_active: bool}
    """
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    invalid = _validate_player_id(player_id)
    if invalid:
        return invalid
    data = request.get_json(silent=True) or {}
    is_active = bool(data.get('is_active', True))
    try:
        adb = _announcer_db()
        adb.set_song_active(song_id, player_id, is_active)
        return jsonify({'song_id': song_id, 'is_active': is_active})
    except Exception as e:
        logging.error("[Music] set_active failed: %s", e, exc_info=True)
        return jsonify({'error': 'set_active_failed', 'detail': str(e)}), 500


@app.route('/api/announcer/worker-status', methods=['GET'])
def handle_announcer_worker_status():
    """Return full render worker health payload for the PWA Worker Status Badge.

    Hardened: never returns 500. If the announcer DB is unavailable, returns a
    valid OFFLINE/RAPID payload so the badge renders correctly.

    Response shape:
      hub_status: "ONLINE" (always — Pi is responding)
      primary_worker: { id, status (ACTIVE|STANDBY|OFFLINE), last_heartbeat, queue_depth }
      failover_worker: { id, status: "READY" }
      current_mode: "ELITE" (Mac alive) | "RAPID" (failover active)
    """
    failover_id = os.getenv("PI_WORKER_ID", "Pi-5-Edge")
    offline_payload = {
        "hub_status": "ONLINE",
        "primary_worker": {
            "id": "mac",
            "status": "OFFLINE",
            "last_heartbeat": None,
            "queue_depth": 0,
        },
        "failover_worker": {"id": failover_id, "status": "READY"},
        "current_mode": "RAPID",
    }
    try:
        adb = _announcer_db()
        try:
            hb = adb.get_heartbeat_info()
        except Exception as _hbe:
            logging.warning("[Announcer] heartbeat read failed: %s", _hbe)
            hb = None
        try:
            pending_count = len(adb.get_pending_jobs(quality="best"))
        except Exception as _pe:
            logging.warning("[Announcer] pending jobs read failed: %s", _pe)
            pending_count = 0
        try:
            alive = adb.is_worker_alive(max_age_seconds=_MAC_HEARTBEAT_MAX_AGE)
        except Exception as _ae:
            logging.warning("[Announcer] alive check failed: %s", _ae)
            alive = False

        if hb:
            worker_status = ("ACTIVE" if pending_count > 0 else "STANDBY") if alive else "OFFLINE"
            last_heartbeat = hb.get("last_seen_at")
            worker_id = hb.get("worker_id", "mac")
        else:
            worker_status = "OFFLINE"
            last_heartbeat = None
            worker_id = "mac"

        return jsonify({
            "hub_status": "ONLINE",
            "primary_worker": {
                "id": worker_id,
                "status": worker_status,
                "last_heartbeat": last_heartbeat,
                "queue_depth": pending_count,
            },
            "failover_worker": {"id": failover_id, "status": "READY"},
            "current_mode": "ELITE" if alive else "RAPID",
        })
    except Exception as e:
        logging.error("[Announcer] worker-status route failed: %s", e, exc_info=True)
        return jsonify(offline_payload)


@app.route('/api/announcer/next-songs', methods=['GET'])
def handle_announcer_next_songs():
    """Peek (no-commit) the next walk-up song for up to 3 players.

    Query params:
      player_ids — comma-separated player IDs
      session    — game session ID (defaults to today's date)
    """
    raw_ids = request.args.get("player_ids", "")
    session_id = request.args.get("session", datetime.now(ET).strftime("%Y-%m-%d"))

    player_ids = [p.strip() for p in raw_ids.split(",") if p.strip()][:3]
    if not player_ids:
        return jsonify({"error": "player_ids_required"}), 400

    from announcer_engine import _sanitize_player_id
    safe_ids = [_sanitize_player_id(pid) for pid in player_ids]

    adb = _announcer_db()
    preview = adb.peek_next_songs(safe_ids, session_id)
    return jsonify({"session": session_id, "next_songs": preview})


# ---------------------------------------------------------------------------
# Game Lineup (GC sync for Announcer NowPlayingView)
# ---------------------------------------------------------------------------

@app.route('/api/announcer/game-lineup', methods=['GET'])
def handle_announcer_game_lineup():
    """The game lineup plus the coach's own order (`manual_order`, [] if none).

    The PWA's batting order is manual_order > GameChanger > optimiser > roster.
    """
    payload = _announcer_game_lineup_payload()
    try:
        from announcer_media import read_batting_order
        manual = read_batting_order()
    except Exception as e:  # never lose the lineup over a bad order file
        logging.warning("[Announcer] batting order unreadable: %s", e)
        manual = None
    payload["manual_order"] = manual["order"] if manual else []
    payload["manual_updated_at"] = manual["updated_at"] if manual else None
    return jsonify(payload)


def _announcer_game_lineup_payload() -> dict:
    """Return the batting order for the current/most-recent game.

    Priority:
      1. Most recent named game file where >50% of jersey numbers belong to
         the Sharks roster (GC box-score order = actual batting order).
      2. Recommended optimizer lineup from lineups.json.

    Returns:
      {source, source_label, game_date, players: [{id,first,last,number,slot}]}
    """
    import json as _json
    from pathlib import Path as _Path

    roster = _load_roster_players()
    roster_by_number = {str(p.get("number", "")).strip(): p for p in roster if p.get("number")}

    games_dir = SHARKS_DIR / "games"
    named = sorted(
        [f for f in games_dir.glob("[0-9]*.json")],
        reverse=True,  # newest file-name first (YYYY-MM-DD_... sorts correctly)
    )

    for game_file in named:
        try:
            data = _json.loads(game_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                data = data[0]
            batting = data.get("sharks_batting", [])
            if not batting:
                continue

            # Validate that this is Sharks batting (≥50% jersey number matches)
            batt_numbers = [str(p.get("number", "")).strip() for p in batting]
            hit = sum(1 for n in batt_numbers if n in roster_by_number)
            if hit < max(1, len(batting) * 0.5):
                continue  # Opponent batting captured in this slot — skip

            players = []
            for slot, bp in enumerate(batting, 1):
                num = str(bp.get("number", "")).strip()
                rp = roster_by_number.get(num)
                if rp:
                    players.append({
                        "id": rp.get("id", ""),
                        "first": rp["first"],
                        "last": rp["last"],
                        "number": num,
                        "slot": slot,
                    })
                else:
                    # Name-only fallback (abbreviated GC name "R. VanDeusen")
                    raw = bp.get("name", "")
                    parts = raw.split()
                    first = parts[0].rstrip(".") if parts else ""
                    last = " ".join(parts[1:]) if len(parts) > 1 else ""
                    players.append({
                        "id": "",
                        "first": first,
                        "last": last,
                        "number": num,
                        "slot": slot,
                    })

            if players:
                return {
                    "source": "gc_game",
                    "source_label": f"GC {data.get('date', game_file.stem[:10])} vs {data.get('opponent', '?')}",
                    "game_date": data.get("date", game_file.stem[:10]),
                    "players": players,
                }
        except Exception:
            continue

    # Fallback: optimizer recommended lineup
    lineups_path = SHARKS_DIR / "lineups.json"
    if lineups_path.exists():
        try:
            lineups = _json.loads(lineups_path.read_text(encoding="utf-8"))
            strategy = lineups.get("recommended_strategy", "balanced")
            entry = lineups.get(strategy) or lineups.get("balanced") or {}
            lineup_list = entry.get("lineup", [])
            if lineup_list:
                players = []
                for p in sorted(lineup_list, key=lambda x: x.get("slot", 999)):
                    num = str(p.get("number", "")).strip()
                    rp = roster_by_number.get(num)
                    players.append({
                        "id": rp.get("id", "") if rp else "",
                        "first": p.get("first", ""),
                        "last": p.get("last", ""),
                        "number": num,
                        "slot": p.get("slot", len(players) + 1),
                    })
                return {
                    "source": "optimizer",
                    "source_label": f"Optimizer ({strategy})",
                    "game_date": None,
                    "players": players,
                }
        except Exception:
            pass

    return {"source": "none", "source_label": "Roster order", "game_date": None, "players": []}


# ---------------------------------------------------------------------------
# Music Wizard routes
# ---------------------------------------------------------------------------

@app.route('/api/announcer/music-wizard', methods=['GET'])
def handle_music_wizard():
    """Return catalog suggestions for every player in the roster.

    Query params:
      session — optional game session label (unused, reserved)
    """
    import announcer_db as adb_mod
    from music_wizard import auto_match_roster, WALKUP_CATALOG, seed_catalog
    _announcer_db()  # ensure init_db() ran

    # Seed catalog on first call
    if adb_mod.get_catalog_count() == 0:
        with adb_mod._conn() as conn:
            seed_catalog(conn)

    catalog_rows = adb_mod.search_catalog("", limit=200) or WALKUP_CATALOG
    players = _load_roster_players()
    suggestions = auto_match_roster(players, catalog_rows)
    return jsonify({"suggestions": suggestions})


@app.route('/api/announcer/catalog/search', methods=['GET'])
def handle_catalog_search():
    """Search the walkup catalog.

    Query params:
      q     — search string (title or artist)
      limit — max results (default 20)
    """
    query = request.args.get("q", "").strip()
    limit = min(_safe_int(request.args.get("limit"), 20), 100)
    adb = _announcer_db()
    rows = adb.search_catalog(query, limit=limit)
    return jsonify({"results": rows, "count": len(rows)})


@app.route('/api/announcer/optimal-start', methods=['POST'])
def handle_optimal_start():
    """Compute optimal_start_ms from Spotify audio analysis JSON.

    Body: {"audio_analysis": <Spotify audio-analysis object>}
    Returns: {"optimal_start_ms": int}
    """
    _guard_mutating_request()
    body = request.get_json(silent=True) or {}
    analysis = body.get("audio_analysis")
    if not analysis:
        return jsonify({"error": "audio_analysis_required"}), 400
    from music_wizard import find_optimal_start_ms
    ms = find_optimal_start_ms(analysis)
    return jsonify({"optimal_start_ms": ms})


@app.route('/api/announcer/music-auth/<provider>', methods=['GET', 'POST'])
def handle_music_auth(provider):
    """Store or retrieve OAuth tokens for a music provider (apple|spotify)."""
    if provider not in ("apple", "spotify"):
        return jsonify({"error": "unknown_provider"}), 400
    adb = _announcer_db()
    if request.method == "GET":
        record = adb.get_music_auth(provider)
        if not record:
            return jsonify({"authenticated": False}), 200
        # Return safe fields only — never expose tokens over the wire
        return jsonify({
            "authenticated": True,
            "provider": record["provider"],
            "scope": record["scope"],
            "expires_at": record["expires_at"],
            "updated_at": record["updated_at"],
        })
    # POST — store tokens (called from PWA after OAuth callback)
    _guard_mutating_request()
    body = request.get_json(silent=True) or {}
    access_token = body.get("access_token")
    if not access_token:
        return jsonify({"error": "access_token_required"}), 400
    adb.store_music_auth(
        provider=provider,
        access_token=access_token,
        refresh_token=body.get("refresh_token"),
        expires_at=body.get("expires_at"),
        scope=body.get("scope"),
    )
    return jsonify({"stored": True, "provider": provider})


@app.route('/api/announcer/csv-import', methods=['POST'])
def handle_csv_import():
    """Bulk-import walk-up songs from a CSV file.

    Multipart form field: file (CSV)
    CSV columns: player_number, song_url, song_label, start_time_sec
    Matches players by jersey number.
    Returns: {"imported": int, "skipped": int, "errors": [...]}
    """
    # Origin check only — multipart body is not JSON so _guard_mutating_request() would 415
    origin = _request_origin()
    if origin and origin not in WRITE_ORIGINS:
        return jsonify({"error": "forbidden_origin"}), 403
    if not origin:
        return jsonify({"error": "origin_required"}), 403

    if "file" not in request.files:
        return jsonify({"error": "file_required"}), 400

    import csv
    import io

    file = request.files["file"]
    content = file.read().decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(content))

    players = _load_roster_players()
    number_to_id = {str(p.get("number", "")).strip(): p["id"] for p in players if p.get("number")}

    adb = _announcer_db()
    imported = 0
    skipped = 0
    errors = []

    for i, row in enumerate(reader):
        try:
            number = str(row.get("player_number", "")).strip()
            song_url = str(row.get("song_url", "")).strip()
            if not number or not song_url:
                skipped += 1
                continue
            player_id = number_to_id.get(number)
            if not player_id:
                skipped += 1
                continue
            start_sec = row.get("start_time_sec", "0").strip()
            optimal_ms = int(float(start_sec) * 1000) if start_sec else 0
            label = str(row.get("song_label", "")).strip()
            adb.add_player_song(
                player_id=player_id,
                song_url=song_url,
                song_label=label,
                optimal_start_ms=optimal_ms,
            )
            imported += 1
        except Exception as exc:
            errors.append({"row": i + 2, "error": str(exc)})

    return jsonify({"imported": imported, "skipped": skipped, "errors": errors})


@app.route('/api/announcer/licensing-info', methods=['GET'])
def handle_licensing_info():
    """Return music licensing information for the venue operator."""
    return jsonify({
        "disclaimer": (
            "Playing copyrighted music publicly requires a performance license. "
            "For youth sports venues, obtain licenses from ASCAP, BMI, and SESAC."
        ),
        "providers": [
            {
                "name": "ASCAP",
                "url": "https://www.ascap.com/music-users/types/sports",
                "description": "Covers ASCAP-registered works (pop, rock, R&B, country)",
            },
            {
                "name": "BMI",
                "url": "https://www.bmi.com/licensing",
                "description": "Covers BMI-registered works",
            },
            {
                "name": "SESAC",
                "url": "https://www.sesac.com/licensing/",
                "description": "Covers SESAC-registered works (Bob Dylan, Neil Diamond, etc.)",
            },
            {
                "name": "Feed.fm / Tuned Global",
                "url": "https://www.feed.fm",
                "description": "B2B pre-cleared music service — all rights included, no separate license needed",
            },
        ],
        "voice_only_mode": "Set localStorage key 'announcer_voice_only' to '1' to disable music playback.",
    })


@app.route('/api/announcer/repair', methods=['POST'])
def handle_announcer_repair():
    """Self-heal: reset all errored players to pending and re-queue renders."""
    blocked = _guard_mutating_request()
    if blocked:
        return blocked
    try:
        from announcer_engine import load_announcer_roster, save_announcer_roster
        roster = load_announcer_roster()
        reset_count = sum(1 for p in roster if p.get('status') == 'error')
        for p in roster:
            if p.get('status') == 'error':
                p['status'] = 'pending'
                p.pop('error_message', None)
                p.pop('announcer_audio_url', None)
        save_announcer_roster(roster)
        logging.info("[Announcer] /repair: reset %d errored players", reset_count)
        return jsonify({"ok": True, "reset_players": reset_count})
    except Exception as e:
        logging.error("[Announcer] repair error: %s", e)
        return jsonify({"error": str(e)}), 500


@app.route('/api/announcer/provider-health', methods=['GET'])
def handle_announcer_provider_health():
    """Check which TTS providers are live and reachable."""
    try:
        from announcer_engine import check_provider_health
        return jsonify(check_provider_health())
    except Exception as e:
        logging.error("[Announcer] provider-health error: %s", e)
        return jsonify({"error": str(e)}), 500


@app.route('/api/announcer/tts-probe', methods=['GET'])
def handle_announcer_tts_probe():
    """Probe all TTS providers and return ordered availability list.

    Response: {providers: [{name, available, selected, reason}], selected, non_mock_available}
    Used by opcheck and the pre-render script to pick the best source.
    """
    try:
        from announcer_engine import probe_tts_providers
        providers = probe_tts_providers()
        selected = next((p for p in providers if p.get("selected")), None)
        return jsonify({
            "providers": providers,
            "selected": selected["name"] if selected else "mock",
            "non_mock_available": any(
                p["available"] and p["name"] != "mock" for p in providers
            ),
        })
    except Exception as e:
        logging.error("[Announcer] tts-probe error: %s", e)
        return jsonify({"error": str(e)}), 500


def _load_roster_players() -> list[dict]:
    """Return a minimal player list [{id, number, first, last}] from the roster JSON."""
    roster_path = SHARKS_DIR / "roster.json"
    if not roster_path.exists():
        return []
    try:
        with open(roster_path) as f:
            data = json.load(f)
        return data if isinstance(data, list) else data.get("players", [])
    except Exception:
        return []


def _record_h2h_from_games():
    """Scan game JSON files and insert h2h records for any new games."""
    games_dir = SHARKS_DIR / "games"
    if not games_dir.exists():
        return
    try:
        from stats_db import insert_h2h_game
    except Exception:
        return
    schedule = {}
    sched_file = SHARKS_DIR / "schedule_manual.json"
    if sched_file.exists():
        try:
            with open(sched_file) as f:
                schedule = json.load(f)
        except Exception:
            pass
    # Build a lookup of results from schedule
    sched_results = {}
    for section in ("past", "upcoming"):
        for row in (schedule.get(section) or []):
            if not isinstance(row, dict):
                continue
            result = (row.get("result") or "").strip()
            score = (row.get("score") or "").strip()
            if result and score:
                date = (row.get("date") or "").strip()
                if date:
                    sched_results[date] = {"result": result, "score": score}

    for gf in sorted(games_dir.glob("*.json")):
        if gf.name == "index.json":
            continue
        try:
            with open(gf) as f:
                game = json.load(f)
            game_id = gf.stem
            date = game.get("date", game_id[:10])
            sharks_score = game.get("sharks_score", game.get("runs_for", 0))
            opp_score = game.get("opponent_score", game.get("runs_against", 0))
            opp_slug = game.get("opponent_slug", "")
            if not opp_slug:
                opp_name = game.get("opponent", "").lower().replace(" ", "_").replace("-", "_")
                opp_slug = opp_name
            result = game.get("result", "")
            if not result:
                sr = sched_results.get(date, {})
                result = sr.get("result", "")
            if not result:
                if sharks_score > opp_score:
                    result = "W"
                elif opp_score > sharks_score:
                    result = "L"
                else:
                    result = "T"
            insert_h2h_game(game_id, opp_slug, date, int(sharks_score), int(opp_score), result)
        except Exception as e:
            logging.debug(f"[H2H] skipped {gf.name}: {e}")


def _trigger_post_game_analysis():
    """Run immediately after a game ends: re-scrape, enrich, update SWOT + lineups."""
    logging.info("[Post-Game] Starting post-game analysis pipeline...")

    # Kick the autopull (CSV download + ingest) in a detached subprocess so we
    # don't block the daemon's state loop. The autopull CLI handles its own
    # idempotency, kill-switch, and breakers.
    try:
        import subprocess
        import sys as _sys
        subprocess.Popen(
            [_sys.executable, "-m", "tools.autopull.cli", "--trigger=postgame"],
            cwd=str(Path(__file__).resolve().parent.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        logging.info("[Post-Game] autopull postgame trigger dispatched")
    except Exception as e:
        logging.warning(f"[Post-Game] autopull postgame trigger failed to dispatch: {e}")

    success = False
    try:
        from parse_scorebook_pdf import run as parse_pdfs
        parse_pdfs()
        logging.info("[Post-Game] Scorebook parse complete.")
    except Exception as e:
        logging.error(f"[Post-Game] scorebook parse failed: {e}")
    try:
        success = run_sync_cycle()
    except Exception as e:
        logging.error(f"[Post-Game] sync cycle failed: {e}")
    # Record h2h results from game files
    try:
        _record_h2h_from_games()
        logging.info("[Post-Game] H2H records updated.")
    except Exception as e:
        logging.warning(f"[Post-Game] H2H recording skipped: {e}")
    if success:
        send_alert("Post-game analysis complete — scorebooks, SWOT, and lineups refreshed.", level="INFO")
        logging.info("[Post-Game] Analysis pipeline complete.")
    else:
        send_alert("Post-game analysis encountered errors. Check sync_daemon logs.", level="ERROR")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _csv_ingest_from_local():
    """Re-ingest team data from the latest local GC CSV export.

    Used as a fallback in the sync cycle when gc_csv_auto (browser-based
    download) is unavailable due to auth cooldown or missing credentials.
    """
    # Only this season's export. This used to glob "Sharks Spring 2026" and,
    # since it runs every cycle the GC login is off (the default), rewrote
    # team.json with last season's roster every 12 hours.
    csv_path = find_season_csv(SCOREBOOKS_DIR / "Other docs", GC_SEASON_SLUG_DEFAULT)
    if csv_path is None:
        logging.info("[Sync] No local %s CSV export — local ingest fallback skipped.",
                     season_label(GC_SEASON_SLUG_DEFAULT) or "current-season")
        return

    # Skip an export whose content team.json already came from. This used to
    # re-ingest the same static CSV every cycle, stamping last_updated=now
    # (stale data looked fresh) and clobbering whatever the nightly autopull
    # had written. Content hash, not mtime: the export is git-tracked, so
    # every checkout or deploy resets its mtime to "now".
    team_file = SHARKS_DIR / "team.json"
    csv_sha = _file_sha256(csv_path)
    if team_file.exists():
        try:
            with open(team_file) as f:
                if json.load(f).get("source_sha256") == csv_sha:
                    return
        except (OSError, ValueError):
            pass
    try:
        from gc_csv_ingest import parse_gc_csv, build_team_json, build_app_stats_json
        import shutil

        roster = parse_gc_csv(csv_path)
        if not roster:
            logging.warning("[Sync] %s parsed to an empty roster — local ingest fallback skipped.",
                            csv_path.name)
            return

        team_json = build_team_json(roster, csv_path)
        app_stats = build_app_stats_json(roster)

        _write_json_file(team_file, team_json)
        _write_json_file(SHARKS_DIR / "app_stats.json", app_stats)
        # copyfile, not copy2: copystat on a file owned by the other uid of
        # the shared ./data tree raises EPERM (SIGN-013).
        shutil.copyfile(csv_path, SHARKS_DIR / "season_stats.csv")

        logging.info("[Sync] CSV local ingest fallback: %d players from %s", len(roster), csv_path.name)
    except Exception as e:
        logging.warning("[Sync] CSV local ingest fallback failed: %s", e)


def _bootstrap_from_csv():
    """Auto-generate team.json from the latest GameChanger CSV if no team data exists.

    This is the CSV-first fallback: when the data directory is empty (e.g.
    fresh deploy, volume wipe), we look for a CSV in Scorebooks/Other docs/
    and run gc_csv_ingest to seed the pipeline.
    """
    team_file = SHARKS_DIR / "team.json"
    if team_file.exists():
        return  # Data already present — nothing to do

    search_dir = SCOREBOOKS_DIR / "Other docs"
    if not search_dir.exists():
        logging.info("[Bootstrap] No Scorebooks/Other docs/ directory — CSV bootstrap skipped.")
        return

    csv_path = find_season_csv(search_dir, GC_SEASON_SLUG_DEFAULT)
    if csv_path is None:
        logging.info("[Bootstrap] No %s GC CSV in %s — CSV bootstrap skipped.",
                     season_label(GC_SEASON_SLUG_DEFAULT) or "current-season", search_dir)
        return
    logging.info("[Bootstrap] No team.json found — bootstrapping from CSV: %s", csv_path.name)

    try:
        from gc_csv_ingest import parse_gc_csv, build_team_json, build_app_stats_json
        import shutil

        roster = parse_gc_csv(csv_path)
        if not roster:
            logging.warning("[Bootstrap] CSV parsed but no players found.")
            return

        team_json = build_team_json(roster, csv_path)
        app_stats = build_app_stats_json(roster)

        _write_json_file(team_file, team_json)
        _write_json_file(SHARKS_DIR / "app_stats.json", app_stats)
        shutil.copy2(csv_path, SHARKS_DIR / "season_stats.csv")

        logging.info("[Bootstrap] CSV bootstrap complete — %d players ingested from %s", len(roster), csv_path.name)
    except Exception as e:
        logging.warning("[Bootstrap] CSV bootstrap failed: %s", e)


def run_api():
    port = int(os.environ.get("PORT", 5000))
    logging.info(f"Starting API server on port {port}...")
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)

# ---------------------------------------------------------
# DAEMON LOGIC
# ---------------------------------------------------------
# ... (rest of the file stays same, but main starts the thread)
def main():
    # Signal to scrapers that we're running non-interactively
    os.environ["SYNC_DAEMON_MODE"] = "1"

    logging.info("======================================")
    logging.info(" SHARKS REAL-TIME SYNC DAEMON STARTED ")
    logging.info("======================================")
    
    # Parse any scorebook PDFs on startup
    try:
        from parse_scorebook_pdf import run as parse_pdfs
        parse_pdfs()
    except Exception as e:
        logging.warning(f"Scorebook PDF parse skipped: {e}")

    # Auto-deactivate subs from yesterday's game
    try:
        auto_deactivate_subs()
    except Exception as e:
        logging.warning(f"Sub auto-deactivation skipped: {e}")

    # CSV-first bootstrap: generate team.json from local CSV if data dir is empty
    _bootstrap_from_csv()

    run_api_server = os.getenv("RUN_API_SERVER", "1").lower() in ("1", "true", "yes")
    if run_api_server:
        api_thread = threading.Thread(target=run_api, daemon=True)
        api_thread.start()
    else:
        logging.info("RUN_API_SERVER=0 -> Flask dev API thread disabled (expect Gunicorn service).")

    # Dugout tablet: idle until POST /api/live/arm, then polls GC (read-only).
    import gc_live_worker
    gc_live_worker.start_thread(DATA_DIR)

    # Bootstrap a DB snapshot from current enriched/team data on startup.
    try:
        bootstrap_file = SHARKS_DIR / "team_enriched.json"
        if not bootstrap_file.exists():
            bootstrap_file = SHARKS_DIR / ("team_merged.json" if (SHARKS_DIR / "team_merged.json").exists() else "team.json")
        if bootstrap_file.exists():
            with open(bootstrap_file) as f:
                bootstrap_team = json.load(f)
            _enrich_team_with_app_stats(bootstrap_team)
            _merge_team_with_scorebook_stats(bootstrap_team)
            _record_stats_db_snapshot(bootstrap_team, source="startup_bootstrap")
    except Exception as e:
        logging.warning(f"[DB] startup bootstrap snapshot skipped: {e}")

    # Bootstrap h2h records from existing game files
    try:
        _record_h2h_from_games()
        logging.info("[Startup] H2H game records bootstrapped.")
    except Exception as e:
        logging.warning(f"[Startup] H2H bootstrap skipped: {e}")

    consecutive_errors = 0
    _last_state = "IDLE"
    _last_post_game_trigger_at = None

    while True:
        try:
            # Determine Polling State
            is_live_forced = check_live_override()
            next_game = get_next_game_time()
            now = datetime.now(ET)

            state = "IDLE"
            sleep_duration = POLL_INTERVAL_IDLE

            if is_live_forced:
                state = "LIVE (Manual Override)"
                sleep_duration = POLL_INTERVAL_LIVE
            elif next_game:
                time_until_game = (next_game - now).total_seconds()

                if time_until_game < -(GAME_DURATION_HOURS * 3600):
                    state = "IDLE"
                    sleep_duration = POLL_INTERVAL_IDLE
                elif time_until_game <= 0:
                    state = "LIVE"
                    sleep_duration = POLL_INTERVAL_LIVE
                elif time_until_game <= (PREGAME_WINDOW_HOURS * 3600):
                    state = "PREGAME"
                    sleep_duration = POLL_INTERVAL_PREGAME

            # Post-game hook: fire when transitioning out of LIVE state
            if _last_state in ("LIVE", "LIVE (Manual Override)") and state == "IDLE":
                if _last_post_game_trigger_at and (now - _last_post_game_trigger_at) < timedelta(minutes=POST_GAME_DEDUP_MINUTES):
                    logging.info("[Post-Game] Duplicate LIVE->IDLE transition ignored by idempotency guard.")
                else:
                    logging.info("[Post-Game] Game ended — triggering immediate re-analysis.")
                    _trigger_post_game_analysis()
                    _last_post_game_trigger_at = now

            _last_state = state
            logging.info(f"Current State: {state}. Next cycle in {sleep_duration} seconds.")

            success = run_sync_cycle()
            
            if success:
                consecutive_errors = 0
            else:
                consecutive_errors += 1
                if consecutive_errors > 3:
                     # Exponential backoff on chronic failures to avoid slamming GC servers and getting banned
                     sleep_duration = min(sleep_duration * (2 ** (consecutive_errors - 3)), 3600)
                     logging.warning(f"Multiple consecutive errors. Backing off for {sleep_duration} seconds.")
                     send_alert("Sync Daemon is experiencing chronic failures and has entered backoff mode.")
            
            time.sleep(sleep_duration)

        except KeyboardInterrupt:
            logging.info("Daemon stopped by user.")
            break
        except Exception as e:
            logging.critical(f"UNHANDLED EXCEPTION IN DAEMON LOOP: {e}")
            time.sleep(300) # Failsafe sleep before retry

# Bootstrap from CSV on module import (covers Gunicorn-served API process
# which never calls main()).  This is a no-op if team.json already exists.
_bootstrap_from_csv()


def _bootstrap_static_fallbacks():
    """Seed /data/sharks/*.json static-fallback files at container startup.

    Each route handler that owns a static cache (announcer roster, opponents,
    standings, practice insights) writes its fallback after a successful
    response. But on a fresh deploy the file may not yet exist, and if the
    handler later starts 502'ing the frontend's static-file fallback chain
    has nothing to read.

    Solution: hit each handler exactly once at module import via Flask's
    test_client. Each one's existing "write static fallback on success"
    branch then seeds the file. test_client invokes the route in-process —
    no socket, no auth, no rate-limiter.

    Also: regenerate swot_analysis.json if it's older than app_stats.json,
    so the SWOT page never shows stats older than the underlying source.
    """
    try:
        client = app.test_client()
        for ep in (
            '/api/announcer/roster',
            '/api/opponents',
            '/api/standings',
            '/api/practice-insights',
        ):
            try:
                resp = client.get(ep)
                logging.info("[Bootstrap-static] %s -> %s", ep, resp.status_code)
            except Exception as e:
                logging.warning("[Bootstrap-static] %s -> %s", ep, e)
    except Exception as e:
        logging.warning("[Bootstrap-static] handler-seed failed: %s", e)

    # SWOT staleness check: regen if the source app_stats.json is newer
    # than the derived swot_analysis.json. Avoids the user seeing AVG/OBP
    # values that pre-date the latest CSV ingest.
    try:
        app_stats_file = SHARKS_DIR / "app_stats.json"
        swot_file = SHARKS_DIR / "swot_analysis.json"
        needs_regen = (
            app_stats_file.exists() and
            (not swot_file.exists() or
             app_stats_file.stat().st_mtime > swot_file.stat().st_mtime)
        )
        if needs_regen:
            logging.info(
                "[Bootstrap-static] SWOT stale (app_stats mtime > swot mtime) — regenerating"
            )
            swot_ok = False
            try:
                from swot_analyzer import run_sharks_analysis
                run_sharks_analysis()
                swot_ok = True
            except Exception as _se:
                logging.warning("[Bootstrap-static] SWOT regen failed: %s", _se)
            _record_run_result("swot", swot_ok)
    except Exception as e:
        logging.warning("[Bootstrap-static] SWOT staleness check failed: %s", e)


try:
    _bootstrap_static_fallbacks()
except Exception as _be:
    # Last-resort guard: under no circumstance let bootstrap take down
    # the gunicorn worker. A missing static file is recoverable; a
    # crashed worker means /api/health 502 forever.
    logging.warning("[Bootstrap-static] outer guard caught: %s", _be)


def _announcer_auto_repair_loop():
    """Every 15 min: reset errored players to pending so they get re-rendered."""
    import time
    while True:
        time.sleep(900)
        try:
            from announcer_engine import load_announcer_roster, save_announcer_roster
            roster = load_announcer_roster()
            errored = [p for p in roster if p.get('status') == 'error']
            if errored:
                for p in errored:
                    p['status'] = 'pending'
                    p.pop('error_message', None)
                save_announcer_roster(roster)
                logging.info("[Announcer] Auto-repair: reset %d errored players to pending", len(errored))
        except Exception as e:
            logging.error("[Announcer] Auto-repair loop error: %s", e)


# Leader election for the auto-repair loop.
#
# This module is imported by BOTH the gunicorn API (`sharks_api`, --workers 2,
# RUN_API_SERVER unset/1) and the background worker (`sharks_sync`,
# RUN_API_SERVER=0). Starting the thread at import time therefore ran it in
# three processes, each doing an unlocked read-modify-write of
# data/announcer_roster.json — concurrent writers clobber each other.
#
# The loop now runs in exactly one place: the sync container, which already
# owns every other background job. Also runs when this file is executed
# directly (`python tools/sync_daemon.py`, the dev path). Gunicorn workers
# never start it. ANNOUNCER_REPAIR_LEADER=1 forces it on for a bespoke
# deployment that has no sync container.
_REPAIR_RUN_API_SERVER = os.getenv("RUN_API_SERVER", "1").strip().lower() in ("1", "true", "yes")
_REPAIR_LEADER_FORCED = os.getenv("ANNOUNCER_REPAIR_LEADER", "").strip().lower() in ("1", "true", "yes")
if _REPAIR_LEADER_FORCED or not _REPAIR_RUN_API_SERVER or __name__ == "__main__":
    threading.Thread(target=_announcer_auto_repair_loop, daemon=True, name="announcer-repair").start()
else:
    logging.info(
        "[Announcer] Auto-repair loop not started in this process "
        "(API worker); the sync container owns it."
    )


if __name__ == "__main__":
    main()
