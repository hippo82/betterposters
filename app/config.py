"""Centralized configuration loaded from the environment / .env file."""

import os

from dotenv import load_dotenv

load_dotenv()

# --- Jellyfin ---
SERVER_URL = os.getenv("SERVER_URL", "").rstrip("/")
API_KEY = os.getenv("API_KEY", "")
DB_PATH = os.getenv("DB_PATH", "betterposters.db")
# where the manual snapshots live; empty = the ``backups`` directory next to the
# database, i.e. inside the existing data volume in the container
BACKUP_DIR = os.getenv("BACKUP_DIR", "")
POSTER_LANG = os.getenv("POSTER_LANG", "en")
# also refresh Season posters with their series poster (home screen shows
# season covers for series, e.g. "Recently Added")
UPDATE_SEASONS = os.getenv("UPDATE_SEASONS", "true").lower() not in (
    "0",
    "false",
    "no",
    "",
)
IDS_CHUNK = 100
RUN_INTERVAL_MINUTES = int(os.getenv("RUN_INTERVAL_MINUTES", "0") or 0)
# number of threads used to check btttr.cc ETags in parallel
CHECK_WORKERS = int(os.getenv("CHECK_WORKERS", "10") or 10)

# --- Logging ---
# console (container log) level; errors are always written
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
# optional path to also append log lines to a file ("" = stdout only)
LOG_FILE = os.getenv("LOG_FILE", "")

# --- REST API ("" = API disabled) ---
API_PORT = os.getenv("API_PORT", "")
# what /api/info prints as the public API address; env-only, because a reverse
# proxy terminates the address and the container cannot infer it. A wrong value
# is a display bug, never a routing one.
PUBLIC_API_URL = os.getenv("PUBLIC_API_URL", "").rstrip("/")
API_TOKEN = os.getenv("API_TOKEN", "")
API_RATE_LIMIT = int(os.getenv("API_RATE_LIMIT", "5") or 5)
API_GLOBAL_REFRESH_LIMIT = int(os.getenv("API_GLOBAL_REFRESH_LIMIT", "20") or 20)
API_STATUS_RATE_LIMIT = int(os.getenv("API_STATUS_RATE_LIMIT", "30") or 30)
AUTH_FAIL_LIMIT = int(os.getenv("AUTH_FAIL_LIMIT", "5") or 5)
AUTH_LOCKOUT_MINUTES = int(os.getenv("AUTH_LOCKOUT_MINUTES", "10") or 10)
# Believe CF-Connecting-IP / X-Forwarded-For when deriving a client's identity
# for the per-client rate limits and the auth lockout. Off by default: unless a
# reverse proxy in front replaces those headers, the client picks its own key
# and can evade every per-client limit with one header per request.
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# --- Web GUI ("" = GUI disabled) ---
GUI_PORT = os.getenv("GUI_PORT", "")
# loopback by default: the GUI has no auth and Host is client-controlled.
# The container sets GUI_BIND=0.0.0.0 explicitly (Task 10), never this default.
GUI_BIND = os.getenv("GUI_BIND", "127.0.0.1")
# built SPA directory; docker copies web/dist here, next to the root main.py
GUI_DIST = os.getenv(
    "GUI_DIST",
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gui_dist"
    ),
)
# extra same-origin allowance for the vite dev server (empty = none)
GUI_DEV_ORIGIN = os.getenv("GUI_DEV_ORIGIN", "")
# Host header allowlist: the DNS-rebinding guard. Compared with and without the port.
GUI_ALLOWED_HOSTS = os.getenv("GUI_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]")
