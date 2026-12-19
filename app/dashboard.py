#!/usr/bin/env python3
from __future__ import annotations

import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import hmac
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import getpass
import io
import ipaddress
import json
import mimetypes
import os
import platform
from pathlib import Path
import queue
import re
import secrets
import signal
import socket
import sqlite3
import ssl
import sys
import threading
import time
import traceback
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
import zipfile

from importer import DEFAULT_DASHBOARD, import_homepage, suggested_widget
import integrations
from integrations import SUPPORTED_WIDGETS, collect_widget


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    """Read a bounded integer setting; blank or invalid values fall back instead of crashing at import."""
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        print(f"Ignoring invalid {name}={raw!r}; using {default}")
        value = default
    return max(minimum, min(maximum, value))


VERSION = "2.8.0"
THEMES = ("system", "charcoal", "light")
LEGACY_DARK_THEMES = ("neon", "midnight", "graphite", "ocean", "ember")
DEFAULT_ACCENT = "#4c9bf5"
# Former default, saved in existing dashboards; moved to the current one on load.
RETIRED_ACCENTS = ("#d97757",)
integrations.USER_AGENT = f"RogueDashboard/{VERSION}"
PORT = env_int("PORT", 8080, 1, 65535)
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
STATIC_DIR = Path(os.environ.get("STATIC_DIR", Path(__file__).with_name("static")))
CUSTOM_DIR = Path(os.environ.get("CUSTOM_DIR", "/custom"))
SECURE_COOKIES = os.environ.get("SECURE_COOKIES", "false").lower() == "true"
TRUST_PROXY_HEADERS = os.environ.get("RGDASH_TRUST_PROXY_HEADERS", "true").lower() == "true"
CONFIGURED_ALLOWED_HOSTS = {
    host.strip().lower().rstrip(".")
    for host in os.environ.get("RGDASH_ALLOWED_HOSTS", "").split(",")
    if host.strip()
}
ALLOWED_HOSTS = set(CONFIGURED_ALLOWED_HOSTS)
ALLOWED_HOSTS.update({"localhost", "127.0.0.1", "::1", "dashboard", "roguedashboard"})
ROGUEROUTE_PUBLIC_URL = os.environ.get("RGDASH_ROGUEROUTE_URL", "").strip()
ASSET_BASE_URL = os.environ.get("RGDASH_ASSET_BASE_URL", "https://raw.githubusercontent.com/RogueAssassin/RogueDashboard/main/app/static").strip().rstrip("/")
if urlparse(ROGUEROUTE_PUBLIC_URL).scheme not in ("http", "https"):
    ROGUEROUTE_PUBLIC_URL = ""
if urlparse(ASSET_BASE_URL).scheme != "https":
    ASSET_BASE_URL = "https://raw.githubusercontent.com/RogueAssassin/RogueDashboard/main/app/static"
# homarr-labs/dashboard-icons mirror used for service icons; blank keeps icons fully local.
ICON_CDN_URL = os.environ.get("RGDASH_ICON_CDN", "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons").strip().rstrip("/")
if ICON_CDN_URL and urlparse(ICON_CDN_URL).scheme != "https":
    ICON_CDN_URL = ""
SESSION_COOKIE = "rogue_session"
MAX_BODY = 2_000_000
MAX_ARCHIVE_ENTRIES = 100
MAX_ARCHIVE_UNCOMPRESSED = 5_000_000
MAX_CUSTOM_ASSET = 10_000_000
CUSTOM_ASSET_SUFFIXES = {".avif", ".gif", ".ico", ".jpeg", ".jpg", ".png", ".svg", ".webp"}
ROGUEROUTE_WEB_HEALTH_URL = "http://rogueroute-gpx-web:9080/api/health"
ROGUEROUTE_OSRM_HEALTH_URL = "http://rogueroute-gpx-web:9080/api/health/osrm"
ROGUEROUTE_MANAGER_HEALTH_URL = "http://rogueroute-gpx-manager:9090/health"
MONITOR_INTERVAL = env_int("RGDASH_MONITOR_INTERVAL", 30, 15, 300)
MONITOR_FAILURE_THRESHOLD = env_int("RGDASH_MONITOR_FAILURE_THRESHOLD", 3, 1, 10)
MONITOR_RETENTION_HOURS = env_int("RGDASH_MONITOR_RETENTION_HOURS", 720, 24, 2160)
DISCORD_ENABLED = os.environ.get("RGDASH_DISCORD_ENABLED", "false").lower() == "true"
DISCORD_WEBHOOK_URL = os.environ.get("RGDASH_DISCORD_WEBHOOK_URL", "").strip()
DISCORD_NOTIFY_DOWN = os.environ.get("RGDASH_DISCORD_NOTIFY_DOWN", "true").lower() == "true"
DISCORD_NOTIFY_RECOVERY = os.environ.get("RGDASH_DISCORD_NOTIFY_RECOVERY", "true").lower() == "true"
DISCORD_NOTIFY_DEGRADED = os.environ.get("RGDASH_DISCORD_NOTIFY_DEGRADED", "false").lower() == "true"
DISCORD_MIN_OUTAGE_SECONDS = env_int("RGDASH_DISCORD_MIN_OUTAGE_SECONDS", 0, 0, 3600)
DISCORD_COOLDOWN_SECONDS = env_int("RGDASH_DISCORD_COOLDOWN_SECONDS", 300, 0, 86400)
DISCORD_RETRY_ATTEMPTS = env_int("RGDASH_DISCORD_RETRY_ATTEMPTS", 3, 1, 5)
if DISCORD_WEBHOOK_URL and urlparse(DISCORD_WEBHOOK_URL).scheme != "https":
    DISCORD_WEBHOOK_URL = ""
BACKUP_INTERVAL_HOURS = env_int("RGDASH_BACKUP_INTERVAL_HOURS", 24, 0, 720)
BACKUP_KEEP = env_int("RGDASH_BACKUP_KEEP", 7, 1, 60)
WATCHDOG_SECONDS = env_int("RGDASH_WATCHDOG_SECONDS", 900, 0, 86400)
MAX_CONNECTIONS = 64
REQUEST_TIMEOUT = 15


class SetupCompleted(Exception):
    """Raised when another setup request has already created the administrator."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


_ASSET_VERSION: str | None = None
VERSIONED_ASSETS = ("app.js", "styles.css", "ui.css", "icons.js", "rogue-theme.js", "branding/branding-switch.js", "site.webmanifest")


def static_asset_version() -> str:
    """Version plus a short hash of the shipped front-end files, computed once per process."""
    global _ASSET_VERSION
    if _ASSET_VERSION is None:
        digest = hashlib.sha256()
        for name in VERSIONED_ASSETS:
            try:
                digest.update((STATIC_DIR / name).read_bytes())
            except OSError:
                continue
        _ASSET_VERSION = f"{VERSION}-{digest.hexdigest()[:10]}"
    return _ASSET_VERSION


def clamp(value: Any, minimum: int, maximum: int, fallback: int) -> int:
    return max(minimum, min(maximum, value)) if isinstance(value, int) and not isinstance(value, bool) else fallback


def text(value: Any, maximum: int, fallback: str = "") -> str:
    return value[:maximum] if isinstance(value, str) else fallback


def canonical_env_ref(value: str) -> str:
    if value.startswith("HOMEPAGE_VAR_"):
        return f"RGDASH_{value.removeprefix('HOMEPAGE_VAR_')}"
    if value.startswith("HOMEPAGE_"):
        return f"RGDASH_{value.removeprefix('HOMEPAGE_')}"
    return value


def validate_dashboard(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Dashboard must be an object")
    raw_meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    stored_version = raw.get("version") if isinstance(raw.get("version"), int) else 1
    # Schema 10 (2.4.0) replaced the neon presets with system/charcoal/light and a single accent.
    # Older dashboards keep light or dark, move to the clay accent and lose the neon effects.
    raw_theme = raw_meta.get("theme")
    legacy_appearance = stored_version < 10
    if raw_theme in THEMES and not legacy_appearance:
        theme = raw_theme
    elif raw_theme == "light":
        theme = "light"
    elif raw_theme in LEGACY_DARK_THEMES:
        theme = "charcoal"
    else:
        theme = "system"
    accent = text(raw_meta.get("accent"), 7, DEFAULT_ACCENT)
    if legacy_appearance or accent.lower() in RETIRED_ACCENTS or not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        accent = DEFAULT_ACCENT
    accent = accent.lower()
    background_mode = raw_meta.get("backgroundMode")
    if background_mode not in ("solid", "image"):
        background_mode = "solid"
    result: dict[str, Any] = {
        "version": 10,
        "meta": {
            "title": text(raw_meta.get("title"), 100, "My RogueDashboard").strip() or "My RogueDashboard",
            "subtitle": text(raw_meta.get("subtitle"), 180, "Your self-hosted command centre"),
            "theme": theme,
            "accent": accent,
            "accentSecondary": accent,
            "background": text(raw_meta.get("background"), 1000),
            "backgroundMode": background_mode,
            "density": raw_meta.get("density") if raw_meta.get("density") in ("compact", "comfortable") else "compact",
            "glow": 0,
            "surfaceOpacity": 92 if legacy_appearance and background_mode != "image" else clamp(raw_meta.get("surfaceOpacity"), 45, 100, 92),
            "showLatency": raw_meta.get("showLatency", True) is True,
            "fullWidth": raw_meta.get("fullWidth", True) is True,
            "equalHeights": raw_meta.get("equalHeights", True) is True,
            "maxColumns": clamp(raw_meta.get("maxColumns"), 1, 6, 4),
            "showHeader": raw_meta.get("showHeader", True) is True,
            "showSearch": raw_meta.get("showSearch", True) is True,
            "showPageTabs": raw_meta.get("showPageTabs", True) is True,
            "showStats": raw_meta.get("showStats", True) is True,
            "showFooter": raw_meta.get("showFooter", True) is True,
        },
        "groups": [],
        "widgets": {
            "resources": raw.get("widgets", {}).get("resources", True) is True if isinstance(raw.get("widgets"), dict) else True,
            "dateTime": raw.get("widgets", {}).get("dateTime", True) is True if isinstance(raw.get("widgets"), dict) else True,
        },
    }
    pages: list[dict[str, str]] = []
    page_ids: set[str] = set()
    raw_pages = raw.get("pages") if isinstance(raw.get("pages"), list) else []
    for page_index, raw_page in enumerate(raw_pages[:20]):
        if not isinstance(raw_page, dict):
            continue
        page_id = text(raw_page.get("id"), 100, f"page-{page_index + 1}").strip() or f"page-{page_index + 1}"
        if page_id in page_ids:
            page_id = f"{page_id}-{page_index + 1}"
        page_ids.add(page_id)
        pages.append({"id": page_id, "name": text(raw_page.get("name"), 100, "Page").strip() or "Page"})
    if not pages:
        pages = [{"id": "home", "name": "Home"}]
        page_ids = {"home"}
    result["pages"] = pages
    default_page_id = pages[0]["id"]
    seen: set[str] = set()
    raw_groups = raw.get("groups") if isinstance(raw.get("groups"), list) else []
    for group_index, raw_group in enumerate(raw_groups[:100]):
        if not isinstance(raw_group, dict):
            continue
        group_id = text(raw_group.get("id"), 100, f"group-{group_index + 1}") or f"group-{group_index + 1}"
        if group_id in seen:
            group_id = f"{group_id}-{group_index + 1}"
        seen.add(group_id)
        group = {
            "id": group_id,
            "name": text(raw_group.get("name"), 100, "Group").strip() or "Group",
            "kind": raw_group.get("kind") if raw_group.get("kind") in ("services", "bookmarks") else "services",
            "columns": clamp(raw_group.get("columns"), 1, 6, 3),
            "collapsed": raw_group.get("collapsed", False) is True,
            "pageId": raw_group.get("pageId") if stored_version >= 6 and raw_group.get("pageId") in page_ids else default_page_id,
            "visible": raw_group.get("visible", True) is True,
            "items": [],
        }
        raw_items = raw_group.get("items") if isinstance(raw_group.get("items"), list) else []
        for item_index, raw_item in enumerate(raw_items[:500]):
            if not isinstance(raw_item, dict):
                continue
            item_id = text(raw_item.get("id"), 100, f"item-{group_index + 1}-{item_index + 1}")
            while item_id in seen:
                item_id = f"{item_id}-{item_index + 2}"
            seen.add(item_id)
            item: dict[str, Any] = {
                "id": item_id,
                "name": text(raw_item.get("name"), 100, "Service").strip() or "Service",
                "href": text(raw_item.get("href"), 2000),
                "type": raw_item.get("type") if raw_item.get("type") in ("service", "bookmark") else "service",
                "statusStyle": raw_item.get("statusStyle") if raw_item.get("statusStyle") in ("dot", "badge", "none") else "dot",
            }
            if isinstance(raw_item.get("containerName"), str):
                item["containerName"] = text(raw_item["containerName"], 255)
            for key, limit in (("monitorUrl", 2000), ("description", 300), ("icon", 500)):
                if isinstance(raw_item.get(key), str):
                    item[key] = text(raw_item[key], limit)
            item["favorite"] = raw_item.get("favorite", False) is True
            item["alertsEnabled"] = raw_item.get("alertsEnabled", True) is True
            item["visible"] = raw_item.get("visible", True) is True
            item["span"] = clamp(raw_item.get("span"), 1, 3, 1)
            raw_tags = raw_item.get("tags") if isinstance(raw_item.get("tags"), list) else []
            item["tags"] = [
                text(tag, 40).strip()
                for tag in raw_tags[:12]
                if isinstance(tag, str) and text(tag, 40).strip()
            ]
            item["launchMode"] = raw_item.get("launchMode") if raw_item.get("launchMode") in ("new-tab", "same-tab", "copy") else "new-tab"
            item["healthMethod"] = raw_item.get("healthMethod") if raw_item.get("healthMethod") in ("HEAD", "GET") else "HEAD"
            item["healthTimeout"] = clamp(raw_item.get("healthTimeout"), 1, 10, 4)
            status_min = clamp(raw_item.get("healthStatusMin"), 100, 599, 200)
            status_max = clamp(raw_item.get("healthStatusMax"), 100, 599, 499)
            if status_min > status_max:
                status_min, status_max = status_max, status_min
            item["healthStatusMin"] = status_min
            item["healthStatusMax"] = status_max
            raw_widget = raw_item.get("widget")
            if isinstance(raw_widget, dict) and isinstance(raw_widget.get("type"), str):
                refs = raw_widget.get("secretRefs") if isinstance(raw_widget.get("secretRefs"), list) else []
                widget: dict[str, Any] = {
                    "type": text(raw_widget["type"], 80),
                    "secretRefs": [canonical_env_ref(ref) for ref in refs[:50] if isinstance(ref, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", ref)],
                }
                raw_bindings = raw_widget.get("secretBindings") if isinstance(raw_widget.get("secretBindings"), dict) else {}
                bindings = {
                    key.lower(): value
                    for key, value in list(raw_bindings.items())[:50]
                    if isinstance(key, str)
                    and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", key)
                    and isinstance(value, str)
                    and canonical_env_ref(value) in widget["secretRefs"]
                }
                bindings = {key: canonical_env_ref(value) for key, value in bindings.items()}
                if bindings:
                    widget["secretBindings"] = bindings
                if isinstance(raw_widget.get("url"), str):
                    widget["url"] = text(raw_widget["url"], 2000)
                if isinstance(raw_widget.get("version"), (str, int)):
                    widget["version"] = raw_widget["version"]
                if widget["type"].lower() == "customapi":
                    auth_mode = raw_widget.get("authMode")
                    widget["authMode"] = auth_mode if auth_mode in ("none", "bearer", "x-api-key") else "none"
                    raw_metrics = raw_widget.get("metrics") if isinstance(raw_widget.get("metrics"), list) else []
                    metrics: list[dict[str, str]] = []
                    for raw_metric in raw_metrics[:4]:
                        if not isinstance(raw_metric, dict):
                            continue
                        label = text(raw_metric.get("label"), 32).strip()
                        path = text(raw_metric.get("path"), 120).strip()
                        if label and path:
                            metrics.append({"label": label, "path": path})
                    widget["metrics"] = metrics
                if widget["type"].lower() == "uptimekuma":
                    slug = text(raw_widget.get("statusPageSlug"), 80, "default").strip() or "default"
                    widget["statusPageSlug"] = slug
                if widget["type"].lower() == "qbittorrent":
                    bindings = widget.setdefault("secretBindings", {})
                    for binding, ref in (
                        ("api_key", "RGDASH_QBITTORRENT_API_KEY"),
                        ("username", "RGDASH_QBITTORRENT_USERNAME"),
                        ("password", "RGDASH_QBITTORRENT_PASSWORD"),
                    ):
                        if ref not in widget["secretRefs"]:
                            widget["secretRefs"].append(ref)
                        bindings[binding] = ref
                item["widget"] = widget
            elif stored_version < 2:
                suggested = suggested_widget(item["name"], item.get("monitorUrl", ""))
                if suggested:
                    item["widget"] = suggested
            if not (stored_version < 3 and re.sub(r"[^a-z0-9]+", "", item["name"].lower()) == "homepage"):
                if stored_version < 7:
                    identity = re.sub(r"[^a-z0-9]+", "", item["name"].lower())
                    container_name = item.get("containerName", "")
                    if identity in ("rogueroutegpx", "rogueroutegpxweb") or container_name == "rogueroute-gpx-web":
                        item.update(
                            name="RogueRoute GPX",
                            containerName="rogueroute-gpx-web",
                            monitorUrl=ROGUEROUTE_WEB_HEALTH_URL,
                            description="Route generator",
                            icon="/icons/rogueroute-gpx.svg",
                        )
                        if ROGUEROUTE_PUBLIC_URL:
                            item["href"] = ROGUEROUTE_PUBLIC_URL
                    elif identity in ("roguerouteosrm", "rogueroutegpxosrm") or container_name == "rogueroute-gpx-osrm":
                        item.update(
                            name="RogueRoute OSRM",
                            containerName="rogueroute-gpx-osrm",
                            href="",
                            monitorUrl=ROGUEROUTE_OSRM_HEALTH_URL,
                            description="Local route engine",
                            icon="/icons/rogueroute-osrm.svg",
                        )
                    elif identity in ("rogueroutemanager", "rogueroutegpxmanager") or container_name == "rogueroute-gpx-manager":
                        item.update(
                            name="RogueRoute Manager",
                            containerName="rogueroute-gpx-manager",
                            href="",
                            monitorUrl=ROGUEROUTE_MANAGER_HEALTH_URL,
                            description="Private region manager",
                            icon="/icons/rogueroute-manager.svg",
                        )
                group["items"].append(item)
        result["groups"].append(group)
    result["groups"] = [group for group in result["groups"] if group["items"]]
    if not result["groups"]:
        result["groups"] = deepcopy(DEFAULT_DASHBOARD["groups"])
        for group in result["groups"]:
            group["pageId"] = default_page_id
    return result


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.RLock()
        self._window_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
        self._window_lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS users (
              id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
              password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
              token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              expires_at INTEGER NOT NULL, created_at TEXT, last_seen_at TEXT
            );
            CREATE INDEX IF NOT EXISTS sessions_expiry_idx ON sessions(expires_at);
            CREATE TABLE IF NOT EXISTS action_audit (
              id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL, username TEXT NOT NULL,
              action TEXT NOT NULL, target TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS action_audit_time_idx ON action_audit(occurred_at DESC);
            CREATE TABLE IF NOT EXISTS health_samples (
              id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, item_name TEXT NOT NULL,
              checked_at INTEGER NOT NULL, state TEXT NOT NULL, latency_ms INTEGER
            );
            CREATE INDEX IF NOT EXISTS health_samples_item_time_idx ON health_samples(item_id, checked_at DESC);
            CREATE INDEX IF NOT EXISTS health_samples_time_idx ON health_samples(checked_at);
            CREATE TABLE IF NOT EXISTS monitor_state (
              item_id TEXT PRIMARY KEY, item_name TEXT NOT NULL, state TEXT NOT NULL, failures INTEGER NOT NULL,
              changed_at INTEGER NOT NULL, last_checked_at INTEGER NOT NULL, last_latency_ms INTEGER
            );
            CREATE TABLE IF NOT EXISTS notification_log (
              id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT NOT NULL, item_id TEXT NOT NULL,
              item_name TEXT NOT NULL, event TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS notification_log_time_idx ON notification_log(id DESC);
            CREATE TABLE IF NOT EXISTS incidents (
              id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, item_name TEXT NOT NULL,
              opened_at INTEGER NOT NULL, resolved_at INTEGER, state TEXT NOT NULL,
              opening_detail TEXT NOT NULL DEFAULT '', resolution_detail TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS incidents_item_time_idx ON incidents(item_id, opened_at DESC);
            CREATE INDEX IF NOT EXISTS incidents_open_idx ON incidents(resolved_at, opened_at DESC);
            CREATE TABLE IF NOT EXISTS monitor_suppressions (
              scope TEXT PRIMARY KEY, mode TEXT NOT NULL, until_at INTEGER NOT NULL, note TEXT NOT NULL DEFAULT ''
            );
            """
        )
        session_columns = {row[1] for row in self.db.execute("PRAGMA table_info(sessions)")}
        if "created_at" not in session_columns:
            self.db.execute("ALTER TABLE sessions ADD COLUMN created_at TEXT")
        if "last_seen_at" not in session_columns:
            self.db.execute("ALTER TABLE sessions ADD COLUMN last_seen_at TEXT")
        sample_columns = {row[1] for row in self.db.execute("PRAGMA table_info(health_samples)")}
        if "recovered" not in sample_columns:
            self.db.execute("ALTER TABLE health_samples ADD COLUMN recovered INTEGER NOT NULL DEFAULT 0")
        now = utc_now()
        self.db.execute("UPDATE sessions SET created_at=COALESCE(created_at,?),last_seen_at=COALESCE(last_seen_at,?)", (now, now))
        self.db.commit()

    def close(self) -> None:
        """Close the connection, then fold the WAL back into the main database file."""
        with self.lock:
            try:
                self.db.commit()
            except sqlite3.Error:
                pass
            self.db.close()
        try:
            connection = sqlite3.connect(self.path, timeout=10)
            try:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                connection.close()
        except sqlite3.Error as error:
            print(f"WAL checkpoint failed during shutdown: {error}")

    def read_connection(self) -> sqlite3.Connection:
        """Short-lived read-only connection so heavy reports never hold the writer lock."""
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def backup_to(self, destination: Path) -> None:
        """Write a consistent online copy using SQLite's backup API."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(self.path, timeout=10)
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()

    def setup_required(self) -> bool:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0

    def set_password(self, username: str, password: str) -> bool:
        salt = secrets.token_bytes(16)
        password_hash = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)
        with self.lock:
            cursor = self.db.execute(
                "UPDATE users SET password_hash=?,salt=? WHERE username=?",
                (password_hash.hex(), salt.hex(), username),
            )
            if cursor.rowcount:
                self.db.execute("DELETE FROM sessions")
            self.db.commit()
        return cursor.rowcount > 0

    def usernames(self) -> list[str]:
        with self.lock:
            return [row[0] for row in self.db.execute("SELECT username FROM users ORDER BY id")]

    def setup(self, username: str, password: str, dashboard: dict[str, Any]) -> tuple[str, int]:
        salt = secrets.token_bytes(16)
        password_hash = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)
        token, token_hash, expires = make_session()
        with self.lock:
            try:
                self.db.execute("BEGIN IMMEDIATE")
                if self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0] != 0:
                    raise SetupCompleted("Setup has already been completed.")
                cursor = self.db.execute(
                    "INSERT INTO users(username,password_hash,salt,created_at) VALUES(?,?,?,?)",
                    (username, password_hash.hex(), salt.hex(), utc_now()),
                )
                self.db.execute(
                    "INSERT INTO settings(key,value,updated_at) VALUES('dashboard',?,?)",
                    (json.dumps(dashboard, separators=(",", ":")), utc_now()),
                )
                created_at = utc_now()
                self.db.execute(
                    "INSERT INTO sessions(token_hash,user_id,expires_at,created_at,last_seen_at) VALUES(?,?,?,?,?)",
                    (token_hash, cursor.lastrowid, expires, created_at, created_at),
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return token, expires

    def login(self, username: str, password: str) -> tuple[str, int] | None:
        with self.lock:
            row = self.db.execute(
                "SELECT id,password_hash,salt FROM users WHERE username=?", (username,)
            ).fetchone()
        if not row:
            hashlib.scrypt(password.encode(), salt=b"0" * 16, n=2**14, r=8, p=1, dklen=64)
            return None
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(row[2]), n=2**14, r=8, p=1, dklen=64)
        if not hmac.compare_digest(actual.hex(), row[1]):
            return None
        token, token_hash, expires = make_session()
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE expires_at<?", (int(time.time()),))
            created_at = utc_now()
            self.db.execute(
                "INSERT INTO sessions(token_hash,user_id,expires_at,created_at,last_seen_at) VALUES(?,?,?,?,?)",
                (token_hash, row[0], expires, created_at, created_at),
            )
            self.db.commit()
        return token, expires

    def user_for_token(self, token: str | None) -> str | None:
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            row = self.db.execute(
                "SELECT users.username FROM sessions JOIN users ON users.id=sessions.user_id WHERE token_hash=? AND expires_at>?",
                (digest, int(time.time())),
            ).fetchone()
            if row:
                now_iso = utc_now()
                stale_before = datetime.fromtimestamp(time.time() - 60, timezone.utc).isoformat()
                cursor = self.db.execute(
                    "UPDATE sessions SET last_seen_at=? WHERE token_hash=? AND (last_seen_at IS NULL OR last_seen_at<?)",
                    (now_iso, digest, stale_before),
                )
                if cursor.rowcount:
                    self.db.commit()
        return row[0] if row else None

    def renew_session(self, token: str | None) -> int | None:
        """Slide a signed-in session forward once it is past half its life, so regular use keeps you signed in.

        Returns the new expiry (the caller re-issues the cookie) or None when nothing changed.
        """
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        now = int(time.time())
        with self.lock:
            row = self.db.execute("SELECT expires_at FROM sessions WHERE token_hash=? AND expires_at>?", (digest, now)).fetchone()
            if not row or row[0] - now > SESSION_SECONDS // 2:
                return None
            expires = now + SESSION_SECONDS
            self.db.execute("UPDATE sessions SET expires_at=? WHERE token_hash=?", (expires, digest))
            self.db.commit()
        return expires

    def logout(self, token: str | None) -> None:
        if not token:
            return
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
            self.db.commit()

    def sessions(self, current_token: str | None) -> list[dict[str, Any]]:
        current_hash = hashlib.sha256(current_token.encode()).hexdigest() if current_token else ""
        with self.lock:
            rows = self.db.execute(
                "SELECT token_hash,created_at,last_seen_at,expires_at FROM sessions WHERE expires_at>? ORDER BY last_seen_at DESC",
                (int(time.time()),),
            ).fetchall()
        return [
            {
                "id": row[0][:12],
                "createdAt": row[1],
                "lastSeenAt": row[2],
                "expiresAt": row[3],
                "current": hmac.compare_digest(row[0], current_hash),
            }
            for row in rows
        ]

    def revoke_session(self, session_id: str, current_token: str | None) -> bool:
        if not re.fullmatch(r"[0-9a-f]{12}", session_id):
            raise ValueError("Invalid session id")
        current_hash = hashlib.sha256(current_token.encode()).hexdigest() if current_token else ""
        with self.lock:
            cursor = self.db.execute(
                "DELETE FROM sessions WHERE token_hash LIKE ? AND token_hash<>?",
                (f"{session_id}%", current_hash),
            )
            self.db.commit()
        return cursor.rowcount > 0

    def audit(self, username: str, action: str, target: str, outcome: str, detail: str = "") -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO action_audit(occurred_at,username,action,target,outcome,detail) VALUES(?,?,?,?,?,?)",
                (utc_now(), text(username, 100), text(action, 100), text(target, 200), text(outcome, 40), text(detail, 500)),
            )
            self.db.execute(
                "DELETE FROM action_audit WHERE id NOT IN (SELECT id FROM action_audit ORDER BY id DESC LIMIT 1000)"
            )
            self.db.commit()

    def audit_entries(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT occurred_at,username,action,target,outcome,detail FROM action_audit ORDER BY id DESC LIMIT ?",
                (clamp(limit, 1, 250, 100),),
            ).fetchall()
        return [
            {"occurredAt": row[0], "username": row[1], "action": row[2], "target": row[3], "outcome": row[4], "detail": row[5]}
            for row in rows
        ]

    def dashboard(self) -> dict[str, Any]:
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key='dashboard'").fetchone()
        if not row:
            return deepcopy(DEFAULT_DASHBOARD)
        try:
            return validate_dashboard(json.loads(row[0]))
        except (ValueError, json.JSONDecodeError):
            return deepcopy(DEFAULT_DASHBOARD)

    def save_dashboard(self, dashboard: dict[str, Any]) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO settings(key,value,updated_at) VALUES('dashboard',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (json.dumps(dashboard, separators=(",", ":")), utc_now()),
            )
            self.db.commit()


    def active_suppression(self, item_id: str = "") -> dict[str, Any] | None:
        now = int(time.time())
        with self.lock:
            self.db.execute("DELETE FROM monitor_suppressions WHERE until_at<=?", (now,))
            scopes = ["global"] + ([f"item:{item_id}"] if item_id else [])
            placeholders = ",".join("?" for _ in scopes)
            row = self.db.execute(
                f"SELECT scope,mode,until_at,note FROM monitor_suppressions WHERE scope IN ({placeholders}) ORDER BY CASE WHEN scope='global' THEN 0 ELSE 1 END LIMIT 1",
                scopes,
            ).fetchone()
            self.db.commit()
        return {"scope": row[0], "mode": row[1], "untilAt": row[2], "note": row[3]} if row else None

    def set_suppression(self, item_id: str, mode: str, minutes: int, note: str = "") -> dict[str, Any]:
        mode = mode if mode in ("silence", "maintenance") else "silence"
        minutes = clamp(minutes, 1, 1440, 30)
        scope = f"item:{text(item_id, 100)}" if item_id else "global"
        until_at = int(time.time()) + minutes * 60
        with self.lock:
            self.db.execute(
                """INSERT INTO monitor_suppressions(scope,mode,until_at,note) VALUES(?,?,?,?)
                   ON CONFLICT(scope) DO UPDATE SET mode=excluded.mode,until_at=excluded.until_at,note=excluded.note""",
                (scope, mode, until_at, text(note, 200)),
            )
            self.db.commit()
        return {"scope": scope, "mode": mode, "untilAt": until_at, "note": text(note, 200)}

    def clear_suppression(self, item_id: str = "") -> None:
        scope = f"item:{text(item_id, 100)}" if item_id else "global"
        with self.lock:
            self.db.execute("DELETE FROM monitor_suppressions WHERE scope=?", (scope,))
            self.db.commit()

    def suppression_entries(self) -> list[dict[str, Any]]:
        now = int(time.time())
        with self.lock:
            self.db.execute("DELETE FROM monitor_suppressions WHERE until_at<=?", (now,))
            rows = self.db.execute("SELECT scope,mode,until_at,note FROM monitor_suppressions ORDER BY until_at").fetchall()
            self.db.commit()
        return [{"scope": row[0], "mode": row[1], "untilAt": row[2], "note": row[3]} for row in rows]

    def _record_incident_transition(self, item_id: str, item_name: str, previous_state: str, state: str, now: int, detail: str = "") -> None:
        if state == "offline" and previous_state != "offline":
            existing = self.db.execute(
                "SELECT id FROM incidents WHERE item_id=? AND resolved_at IS NULL ORDER BY id DESC LIMIT 1", (item_id,)
            ).fetchone()
            if not existing:
                self.db.execute(
                    "INSERT INTO incidents(item_id,item_name,opened_at,state,opening_detail) VALUES(?,?,?,?,?)",
                    (item_id, item_name, now, "open", text(detail, 500)),
                )
        elif state == "online" and previous_state == "offline":
            self.db.execute(
                """UPDATE incidents SET resolved_at=?,state='resolved',resolution_detail=?
                   WHERE id=(SELECT id FROM incidents WHERE item_id=? AND resolved_at IS NULL ORDER BY id DESC LIMIT 1)""",
                (now, text(detail, 500), item_id),
            )

    def incidents(self, limit: int = 100) -> list[dict[str, Any]]:
        now = int(time.time())
        with self.lock:
            rows = self.db.execute(
                """SELECT id,item_id,item_name,opened_at,resolved_at,state,opening_detail,resolution_detail
                   FROM incidents ORDER BY opened_at DESC LIMIT ?""",
                (clamp(limit, 1, 250, 100),),
            ).fetchall()
        return [{
            "id": row[0], "itemId": row[1], "name": row[2], "openedAt": row[3], "resolvedAt": row[4],
            "state": row[5], "durationSeconds": max(0, (row[4] or now) - row[3]),
            "openingDetail": row[6], "resolutionDetail": row[7],
        } for row in rows]

    def open_incident_count(self) -> int:
        with self.lock:
            return int(self.db.execute("SELECT COUNT(*) FROM incidents WHERE resolved_at IS NULL").fetchone()[0])

    def availability_windows(self) -> dict[str, dict[str, Any]]:
        windows = {"1h": (3600, 10), "24h": (86400, 30), "7d": (604800, 300), "30d": (2592000, 300)}
        result: dict[str, dict[str, Any]] = {}
        with self._window_lock:
            for name, (seconds, ttl) in windows.items():
                now = time.monotonic()
                cached = self._window_cache.get(name)
                if cached and cached[0] > now:
                    result[name] = cached[1]
                    continue
                value = self.health_history(seconds)
                self._window_cache[name] = (now + ttl, value)
                result[name] = value
        return result

    def record_health_results(self, items: list[dict[str, Any]], results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = int(time.time())
        by_id = {str(item.get("id") or ""): item for item in items}
        transitions: list[dict[str, Any]] = []
        with self.lock:
            for result in results:
                item_id = str(result.get("itemId") or "")
                if not item_id or result.get("state") not in ("online", "offline"):
                    continue  # "unknown" (no usable probe URL) must never count as an outage
                item = by_id.get(item_id, {})
                item_name = text(item.get("name"), 100, item_id) or item_id
                raw_state = "online" if result.get("state") == "online" else "offline"
                latency = result.get("latencyMs") if isinstance(result.get("latencyMs"), int) else None
                previous_sample = self.db.execute(
                    "SELECT state FROM health_samples WHERE item_id=? ORDER BY checked_at DESC, id DESC LIMIT 1",
                    (item_id,),
                ).fetchone()
                recovered = 1 if raw_state == "online" and previous_sample and previous_sample[0] == "offline" else 0
                self.db.execute(
                    "INSERT INTO health_samples(item_id,item_name,checked_at,state,latency_ms,recovered) VALUES(?,?,?,?,?,?)",
                    (item_id, item_name, now, raw_state, latency, recovered),
                )
                previous = self.db.execute(
                    "SELECT state,failures,changed_at FROM monitor_state WHERE item_id=?",
                    (item_id,),
                ).fetchone()
                previous_state = previous[0] if previous else "unknown"
                previous_failures = int(previous[1]) if previous else 0
                previous_changed = int(previous[2]) if previous else now
                failures = 0 if raw_state == "online" else previous_failures + 1
                if raw_state == "online":
                    confirmed_state = "online"
                elif failures >= MONITOR_FAILURE_THRESHOLD:
                    confirmed_state = "offline"
                else:
                    confirmed_state = "degraded"
                changed_at = now if confirmed_state != previous_state else previous_changed
                self.db.execute(
                    """INSERT INTO monitor_state(item_id,item_name,state,failures,changed_at,last_checked_at,last_latency_ms)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(item_id) DO UPDATE SET
                         item_name=excluded.item_name,state=excluded.state,failures=excluded.failures,
                         changed_at=excluded.changed_at,last_checked_at=excluded.last_checked_at,last_latency_ms=excluded.last_latency_ms""",
                    (item_id, item_name, confirmed_state, failures, changed_at, now, latency),
                )
                if confirmed_state == "offline":
                    open_incident = self.db.execute(
                        "SELECT id FROM incidents WHERE item_id=? AND resolved_at IS NULL ORDER BY id DESC LIMIT 1", (item_id,)
                    ).fetchone()
                    if not open_incident:
                        self._record_incident_transition(
                            item_id, item_name, previous_state if previous_state != "offline" else "degraded",
                            confirmed_state, now, str(result.get("message") or ""),
                        )
                if previous and confirmed_state != previous_state:
                    self._record_incident_transition(
                        item_id, item_name, previous_state, confirmed_state, now,
                        str(result.get("message") or ""),
                    )
                    transitions.append({
                        "itemId": item_id,
                        "name": item_name,
                        "state": confirmed_state,
                        "previousState": previous_state,
                        "changedAt": now,
                        "previousChangedAt": previous_changed,
                        "latencyMs": latency,
                        "alertsEnabled": item.get("alertsEnabled", True) is True,
                    })
            cutoff = now - MONITOR_RETENTION_HOURS * 3600
            self.db.execute("DELETE FROM health_samples WHERE checked_at<?", (cutoff,))
            self.db.commit()
        return transitions

    def health_history(self, window_seconds: int = 3600) -> dict[str, dict[str, Any]]:
        cutoff = int(time.time()) - window_seconds
        connection = self.read_connection()
        try:
            rows = connection.execute(
                """
                SELECT item_id, COUNT(*), SUM(state='online'), AVG(latency_ms),
                       MAX(CASE WHEN state='offline' THEN checked_at END),
                       MAX(CASE WHEN recovered=1 THEN checked_at END)
                FROM health_samples WHERE checked_at>=? GROUP BY item_id
                """,
                (cutoff,),
            ).fetchall()
        finally:
            connection.close()

        def iso(value: int | None) -> str | None:
            return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z") if value else None

        return {
            item_id: {
                "samples": count,
                "availability": round((online / count) * 100, 1) if count else 0,
                "averageLatencyMs": round(average_latency) if average_latency is not None else None,
                "lastFailureAt": iso(last_failure),
                "lastRecoveryAt": iso(last_recovery),
            }
            for item_id, count, online, average_latency, last_failure, last_recovery in rows
        }

    def monitor_states(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT item_id,item_name,state,failures,changed_at,last_checked_at,last_latency_ms FROM monitor_state ORDER BY item_name COLLATE NOCASE"
            ).fetchall()
        suppressions = {entry["scope"]: entry for entry in self.suppression_entries()}
        return [
            {
                "itemId": row[0], "name": row[1], "state": row[2], "failures": row[3],
                "changedAt": row[4], "lastCheckedAt": row[5], "latencyMs": row[6],
                "suppression": suppressions.get("global") or suppressions.get(f"item:{row[0]}"),
            }
            for row in rows
        ]

    def log_notification(self, item_id: str, item_name: str, event: str, outcome: str, detail: str = "") -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO notification_log(occurred_at,item_id,item_name,event,outcome,detail) VALUES(?,?,?,?,?,?)",
                (utc_now(), text(item_id, 100), text(item_name, 100), text(event, 40), text(outcome, 40), text(detail, 500)),
            )
            self.db.execute(
                "DELETE FROM notification_log WHERE id NOT IN (SELECT id FROM notification_log ORDER BY id DESC LIMIT 500)"
            )
            self.db.commit()

    def notification_entries(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT occurred_at,item_id,item_name,event,outcome,detail FROM notification_log ORDER BY id DESC LIMIT ?",
                (clamp(limit, 1, 200, 50),),
            ).fetchall()
        return [
            {"occurredAt": row[0], "itemId": row[1], "name": row[2], "event": row[3], "outcome": row[4], "detail": row[5]}
            for row in rows
        ]


    def migration_readiness(self) -> dict[str, Any]:
        now = int(time.time())
        seven_days = 7 * 24 * 3600
        with self.lock:
            health = self.db.execute(
                "SELECT MIN(checked_at),MAX(checked_at),COUNT(*),COUNT(DISTINCT item_id) FROM health_samples"
            ).fetchone()
            resolved_incidents = int(self.db.execute(
                "SELECT COUNT(*) FROM incidents WHERE resolved_at IS NOT NULL"
            ).fetchone()[0])
            sent_events = {
                row[0]
                for row in self.db.execute(
                    "SELECT DISTINCT event FROM notification_log WHERE outcome='sent' AND event IN ('down','recovery')"
                ).fetchall()
            }
            audit_actions = {
                row[0]
                for row in self.db.execute(
                    "SELECT DISTINCT action FROM action_audit WHERE outcome='success' AND action IN ('monitor.maintenance','monitor.silence','monitor.suppression.clear')"
                ).fetchall()
            }
        oldest = int(health[0]) if health and health[0] is not None else 0
        newest = int(health[1]) if health and health[1] is not None else 0
        samples = int(health[2]) if health else 0
        services = int(health[3]) if health else 0
        coverage_seconds = max(0, newest - oldest) if oldest and newest else 0
        monitor_fresh = bool(MONITOR_LAST_RUN and now - MONITOR_LAST_RUN <= max(120, MONITOR_INTERVAL * 3) and not MONITOR_LAST_ERROR)
        checks = [
            {"id": "monitor", "label": "Background monitor active", "passed": monitor_fresh},
            {"id": "retention", "label": "At least 7 days retention configured", "passed": MONITOR_RETENTION_HOURS >= 168},
            {"id": "history", "label": "7+ days persistent history observed", "passed": coverage_seconds >= seven_days},
            {"id": "incident", "label": "Real outage and recovery recorded", "passed": resolved_incidents > 0},
            {"id": "discord", "label": "Discord webhook connected", "passed": discord_configured()},
            {"id": "discord-flow", "label": "DOWN and RECOVERED notifications delivered", "passed": {"down", "recovery"}.issubset(sent_events)},
            {"id": "maintenance", "label": "Maintenance suppression tested", "passed": "monitor.maintenance" in audit_actions},
            {"id": "silence", "label": "Per-service alert silence tested", "passed": "monitor.silence" in audit_actions},
        ]
        return {
            "automatedReady": all(check["passed"] for check in checks),
            "checks": checks,
            "history": {
                "samples": samples,
                "services": services,
                "coverageSeconds": coverage_seconds,
                "coverageDays": round(coverage_seconds / 86400, 2),
                "oldestAt": datetime.fromtimestamp(oldest, timezone.utc).isoformat().replace("+00:00", "Z") if oldest else None,
                "newestAt": datetime.fromtimestamp(newest, timezone.utc).isoformat().replace("+00:00", "Z") if newest else None,
            },
            "manualChecks": [
                {"id": "restart", "label": "Restart/reboot persistence verified on the live host"},
                {"id": "rogueforge-logs", "label": "RogueForge logging validated before removing Dozzle"},
            ],
            "uptimeKuma": {
                "recommendation": "remove" if all(check["passed"] for check in checks) else "keep",
                "compatibilityMode": True,
            },
            "dozzle": {
                "recommendation": "manual-validation-required",
            },
        }


SESSION_SECONDS = env_int("RGDASH_SESSION_DAYS", 30, 1, 90) * 24 * 3600


def make_session() -> tuple[str, str, int]:
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest(), int(time.time()) + SESSION_SECONDS



def health_check(item: dict[str, Any]) -> dict[str, Any]:
    """Probe a configured service endpoint without requiring a container-engine socket."""
    checked_at = utc_now()
    url = item.get("monitorUrl", "")
    if not isinstance(url, str) or urlparse(url).scheme not in ("http", "https"):
        return {"itemId": item.get("id", ""), "state": "unknown", "source": "endpoint", "checkedAt": checked_at}

    method = item.get("healthMethod") if item.get("healthMethod") in ("HEAD", "GET") else "HEAD"
    timeout = clamp(item.get("healthTimeout"), 1, 10, 4)
    status_min = clamp(item.get("healthStatusMin"), 100, 599, 200)
    status_max = clamp(item.get("healthStatusMax"), 100, 599, 499)
    if status_min > status_max:
        status_min, status_max = status_max, status_min

    started = time.monotonic()
    status: int | None = None
    probe_error: str | None = None

    def probe(probe_method: str) -> int | None:
        request = Request(url, method=probe_method, headers={"User-Agent": f"RogueDashboard/{VERSION}"})
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.status
        except HTTPError as error:
            return error.code

    try:
        status = probe(method)
        if method == "HEAD" and status in (405, 501):
            status = probe("GET")
    except (URLError, OSError, HTTPException, ValueError) as error:
        status = None
        reason = getattr(error, "reason", error)
        if isinstance(reason, ssl.SSLCertVerificationError):
            probe_error = "TLS certificate verification failed"
        elif isinstance(error, HTTPException) or isinstance(reason, ConnectionResetError):
            probe_error = "Endpoint closed the connection without a valid HTTP response"
        else:
            probe_error = "Private endpoint is unreachable from the dashboard network"

    state = "online" if status is not None and status_min <= status <= status_max else "offline"
    message = f"Endpoint responding (HTTP {status})" if state == "online" else (
        f"Health endpoint returned HTTP {status}" if status is not None else (probe_error or "Endpoint is offline")
    )
    result: dict[str, Any] = {
        "itemId": item.get("id", ""),
        "state": state,
        "source": "endpoint",
        "message": message,
        "probeState": state,
        "latencyMs": round((time.monotonic() - started) * 1000),
        "checkedAt": checked_at,
        "method": method,
        "timeoutSeconds": timeout,
    }
    if probe_error:
        result["probeError"] = probe_error
    if status is not None:
        result["status"] = status
    return result


def safe_health_check(item: dict[str, Any]) -> dict[str, Any]:
    """health_check() that can never abort a monitoring cycle."""
    try:
        return health_check(item)
    except Exception as error:  # noqa: BLE001 - one bad probe must not stop the others
        return {
            "itemId": item.get("id", ""),
            "state": "offline",
            "source": "endpoint",
            "message": f"Probe failed unexpectedly ({type(error).__name__})",
            "latencyMs": None,
            "checkedAt": utc_now(),
        }


def resolve_database_path() -> Path:
    database_path = DATA_DIR / "roguedashboard.sqlite"
    return database_path


def custom_icon_files() -> list[str]:
    """List local icon overrides so the browser only requests files that exist."""
    try:
        return sorted(entry.name for entry in (CUSTOM_DIR / "icons").iterdir() if entry.is_file() and not entry.name.startswith("."))[:500]
    except OSError:
        return []


def runtime_metadata() -> dict[str, str]:
    override = os.environ.get("RGDASH_RUNTIME", "").strip()
    if override and override.lower() != "auto":
        runtime = override
    elif os.environ.get("container", "").lower() == "podman" or Path("/run/.containerenv").exists():
        runtime = "Podman"
    elif Path("/.dockerenv").exists():
        runtime = "Docker"
    else:
        runtime = "Container"
    return {
        "runtime": runtime,
        "platform": platform.system() or "Linux",
        "arch": platform.machine() or "unknown",
        "license": "MIT",
    }


def _cgroup_memory() -> tuple[int, int]:
    """Return cgroup-v2 memory usage/limit when the runtime exposes them."""
    try:
        current = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        raw_max = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        maximum = int(raw_max) if raw_max.isdigit() else 0
        return max(0, current), max(0, maximum)
    except (OSError, ValueError):
        return 0, 0


def _runtime_addresses() -> list[str]:
    addresses: set[str] = set()
    try:
        for entry in socket.getaddrinfo(socket.gethostname(), None, type=socket.SOCK_STREAM):
            address = entry[4][0]
            if address and not address.startswith("127.") and address != "::1":
                addresses.add(address)
    except OSError:
        pass
    return sorted(addresses)[:4]


def _system_stats_uncached() -> dict[str, Any]:
    memory_total = memory_available = 0
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            values[key] = int(value.strip().split()[0]) * 1024
        memory_total = values.get("MemTotal", 0)
        memory_available = values.get("MemAvailable", 0)
    except (OSError, ValueError):
        pass

    cgroup_used, cgroup_limit = _cgroup_memory()
    if cgroup_limit and cgroup_limit < memory_total:
        memory_used = min(cgroup_used, cgroup_limit)
        effective_total = cgroup_limit
        memory_scope = "container"
    else:
        memory_used = max(0, memory_total - memory_available)
        effective_total = memory_total
        memory_scope = "runtime"

    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError):
        uptime = 0

    try:
        stat = os.statvfs(DATA_DIR)
        storage_total = stat.f_frsize * stat.f_blocks
        storage_available = stat.f_frsize * stat.f_bavail
        storage_used = max(0, storage_total - storage_available)
    except OSError:
        storage_total = storage_used = 0

    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0
    cpu_count = os.cpu_count() or 1
    metadata = runtime_metadata()
    return {
        "uptimeSeconds": round(uptime),
        "memoryUsed": memory_used,
        "memoryTotal": effective_total,
        "memoryScope": memory_scope,
        "load": load,
        "loadPercent": round(min(100.0, max(0.0, (load / cpu_count) * 100)), 1),
        "cpuCount": cpu_count,
        "storageUsed": storage_used,
        "storageTotal": storage_total,
        "storagePath": str(DATA_DIR),
        "hostname": socket.gethostname()[:128],
        "addresses": _runtime_addresses(),
        "runningContainers": None,
        "totalContainers": None,
        "engineStatus": "external",
        "engine": {
            "name": metadata["runtime"],
            "version": "managed externally",
            "apiVersion": "",
            "socket": "",
        },
        "containerStatus": "external",
        "runtime": metadata,
    }


SYSTEM_STATS_CACHE: tuple[float, dict[str, Any]] = (0, {})


def system_stats() -> dict[str, Any]:
    """Share a short-lived runtime snapshot across connected browsers."""
    global SYSTEM_STATS_CACHE
    now = time.time()
    if SYSTEM_STATS_CACHE[0] > now:
        return SYSTEM_STATS_CACHE[1]
    stats = _system_stats_uncached()
    SYSTEM_STATS_CACHE = (now + 10, stats)
    return stats


FAILED_LOGINS: dict[str, tuple[int, float]] = {}
LOGIN_LOCK = threading.Lock()
HEALTH_CACHE: tuple[float, list[dict[str, Any]]] = (0, [])
HEALTH_LOCK = threading.Lock()
WIDGET_CACHE: tuple[float, list[dict[str, Any]]] = (0, [])
WIDGET_LOCK = threading.Lock()
DB: Database | None = None
MONITOR_STOP = threading.Event()
MONITOR_WAKE = threading.Event()
MONITOR_LAST_RUN = 0
MONITOR_LAST_ERROR = ""
MONITOR_RUN_LOCK = threading.Lock()
MONITOR_GENERATION = 0
MONITOR_LAST_GENERATION = -1
MONITOR_LAST_STARTED = 0.0
MONITOR_MIN_SPACING = 5.0
MONITOR_HEARTBEAT = time.time()
WIDGET_REFRESH_LOCK = threading.Lock()
WIDGET_LAST: list[dict[str, Any]] = []
NOTIFY_QUEUE: "queue.Queue[dict[str, Any] | None]" = queue.Queue(maxsize=500)
NOTIFY_WORKER_ACTIVE = False


def discord_configured() -> bool:
    return DISCORD_ENABLED and bool(DISCORD_WEBHOOK_URL)


def send_discord_notification(title: str, description: str) -> None:
    if not discord_configured():
        raise RuntimeError("Discord notifications are not configured")
    payload = json.dumps({
        "username": "RogueDashboard",
        "embeds": [{
            "title": title[:256],
            "description": description[:4000],
            "timestamp": utc_now(),
        }],
        "allowed_mentions": {"parse": []},
    }).encode()
    request = Request(
        DISCORD_WEBHOOK_URL,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": f"RogueDashboard/{VERSION}"},
    )
    with urlopen(request, timeout=8) as response:
        if response.status not in (200, 204):
            raise RuntimeError(f"Discord returned HTTP {response.status}")


def discord_event_recent(item_id: str, event: str) -> bool:
    if not DB or DISCORD_COOLDOWN_SECONDS <= 0:
        return False
    cutoff = datetime.now(timezone.utc).timestamp() - DISCORD_COOLDOWN_SECONDS
    for entry in DB.notification_entries(200):
        if entry["itemId"] != item_id or entry["event"] != event or entry["outcome"] != "sent":
            continue
        try:
            if datetime.fromisoformat(entry["occurredAt"].replace("Z", "+00:00")).timestamp() >= cutoff:
                return True
        except ValueError:
            continue
    return False


def send_discord_with_retry(title: str, description: str) -> None:
    error: Exception | None = None
    for attempt in range(DISCORD_RETRY_ATTEMPTS):
        try:
            send_discord_notification(title, description)
            return
        except Exception as exc:
            error = exc
            if attempt + 1 < DISCORD_RETRY_ATTEMPTS:
                time.sleep(min(4, 2 ** attempt))
    raise RuntimeError(str(error or "Discord delivery failed"))


def notify_transition(transition: dict[str, Any]) -> None:
    if not transition.get("alertsEnabled", True):
        return
    item_id = str(transition.get("itemId") or "")
    if DB and DB.active_suppression(item_id):
        return
    state = transition.get("state")
    previous_state = transition.get("previousState")
    if state == "degraded" and not DISCORD_NOTIFY_DEGRADED:
        return
    if state == "offline" and not DISCORD_NOTIFY_DOWN:
        return
    if state == "online" and previous_state != "offline":
        return
    if state == "online" and not DISCORD_NOTIFY_RECOVERY:
        return
    if not discord_configured():
        return
    name = str(transition.get("name") or item_id)
    event = "degraded" if state == "degraded" else ("down" if state == "offline" else "recovery")
    if discord_event_recent(item_id, event):
        DB.log_notification(item_id, name, event, "deduplicated", f"Suppressed inside {DISCORD_COOLDOWN_SECONDS}s cooldown")
        return
    try:
        if state == "degraded":
            send_discord_with_retry(
                f"🟠 {name} degraded",
                f"RogueDashboard detected a failed health check. The service has not crossed the DOWN threshold yet.\n"
                f"Failure threshold: {MONITOR_FAILURE_THRESHOLD} checks · probe interval: {MONITOR_INTERVAL}s.",
            )
        elif state == "offline":
            duration = max(0, int(transition.get("changedAt", 0)) - int(transition.get("previousChangedAt", 0)))
            if duration < DISCORD_MIN_OUTAGE_SECONDS:
                DB.log_notification(item_id, name, event, "suppressed", f"Below minimum outage duration of {DISCORD_MIN_OUTAGE_SECONDS}s")
                return
            send_discord_with_retry(
                f"🔴 {name} DOWN",
                f"RogueDashboard confirmed {MONITOR_FAILURE_THRESHOLD} consecutive failed health checks.\n"
                f"Monitoring continues every {MONITOR_INTERVAL} seconds.",
            )
        else:
            duration = max(0, int(transition.get("changedAt", 0)) - int(transition.get("previousChangedAt", 0)))
            latency = transition.get("latencyMs")
            detail = f"Service recovered after {duration // 60}m {duration % 60}s."
            if isinstance(latency, int):
                detail += f" Latest response: {latency} ms."
            send_discord_with_retry(f"🟢 {name} RECOVERED", detail)
        DB.log_notification(item_id, name, event, "sent")
    except Exception as error:
        DB.log_notification(item_id, name, event, "failed", str(error))
        print(f"Discord notification failed for {name}: {error}")

def run_health_monitor_once() -> list[dict[str, Any]]:
    """Probe every monitored service once.

    Runs are serialised so the background loop and request threads can never
    double-count a failure, and every error is contained so the loop survives.
    """
    global HEALTH_CACHE, MONITOR_LAST_RUN, MONITOR_LAST_ERROR, MONITOR_LAST_GENERATION, MONITOR_LAST_STARTED
    transitions: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    with MONITOR_RUN_LOCK:
        with HEALTH_LOCK:
            cached = HEALTH_CACHE[1]
        if (
            cached
            and MONITOR_LAST_GENERATION == MONITOR_GENERATION
            and time.monotonic() - MONITOR_LAST_STARTED < MONITOR_MIN_SPACING
        ):
            return cached
        generation = MONITOR_GENERATION
        started = time.monotonic()
        try:
            if DB is None or DB.setup_required():
                return []
            items = [item for group in DB.dashboard()["groups"] for item in group["items"] if item.get("monitorUrl")]
            if not items:
                MONITOR_LAST_RUN = int(time.time())
                MONITOR_LAST_ERROR = ""
                return []
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(safe_health_check, items))
            with HEALTH_LOCK:
                HEALTH_CACHE = (time.time() + MONITOR_INTERVAL, results)
            transitions = DB.record_health_results(items, results)
            MONITOR_LAST_RUN = int(time.time())
            MONITOR_LAST_ERROR = ""
            MONITOR_LAST_STARTED = started
            MONITOR_LAST_GENERATION = generation
        except Exception as error:  # noqa: BLE001 - keep the monitor alive on any failure
            MONITOR_LAST_ERROR = str(error) or type(error).__name__
            print(f"Background monitor failed: {MONITOR_LAST_ERROR}")
            traceback.print_exc()
            return cached
    for transition in transitions:
        dispatch_notification(transition)
    return results


def dispatch_notification(transition: dict[str, Any]) -> None:
    """Hand Discord delivery to the worker so slow webhooks never stall probing."""
    if NOTIFY_WORKER_ACTIVE:
        try:
            NOTIFY_QUEUE.put_nowait(transition)
            return
        except queue.Full:
            print("Notification queue is full; delivering synchronously")
    notify_transition(transition)


def notification_worker() -> None:
    while True:
        transition = NOTIFY_QUEUE.get()
        if transition is None:
            return
        try:
            notify_transition(transition)
        except Exception as error:  # noqa: BLE001
            print(f"Notification worker error: {error}")


def monitor_loop() -> None:
    global MONITOR_LAST_ERROR, MONITOR_HEARTBEAT
    while not MONITOR_STOP.is_set():
        try:
            run_health_monitor_once()
        except Exception as error:  # noqa: BLE001 - the loop must never die
            MONITOR_LAST_ERROR = str(error) or type(error).__name__
            traceback.print_exc()
        MONITOR_HEARTBEAT = time.time()
        MONITOR_WAKE.wait(MONITOR_INTERVAL)
        MONITOR_WAKE.clear()


def monitor_stale_seconds() -> float:
    return max(0.0, time.time() - MONITOR_HEARTBEAT)


def monitor_healthy() -> bool:
    """False when the background loop has stopped completing cycles."""
    return monitor_stale_seconds() <= max(300, MONITOR_INTERVAL * 10)


def watchdog_loop() -> None:
    """Exit the process (so the restart policy recovers it) if probing hangs for good."""
    while not MONITOR_STOP.wait(30):
        if WATCHDOG_SECONDS and monitor_stale_seconds() > WATCHDOG_SECONDS:
            print(f"Watchdog: monitor made no progress for {int(monitor_stale_seconds())}s; exiting for restart", flush=True)
            os._exit(70)


def backup_database(directory: Path | None = None, keep: int | None = None) -> Path | None:
    """Create a timestamped SQLite backup and prune old ones."""
    if DB is None:
        return None
    target_dir = directory or (DATA_DIR / "backups")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    destination = target_dir / f"roguedashboard-{stamp}.sqlite"
    DB.backup_to(destination)
    retained = max(1, keep if keep is not None else BACKUP_KEEP)
    for old in sorted(target_dir.glob("roguedashboard-*.sqlite"), reverse=True)[retained:]:
        try:
            old.unlink()
        except OSError:
            pass
    return destination


def backup_loop() -> None:
    if not BACKUP_INTERVAL_HOURS:
        return
    interval = BACKUP_INTERVAL_HOURS * 3600
    backups = DATA_DIR / "backups"
    while not MONITOR_STOP.is_set():
        existing = sorted(backups.glob("roguedashboard-*.sqlite")) if backups.exists() else []
        age = time.time() - existing[-1].stat().st_mtime if existing else interval
        wait = max(60, interval - age) if existing else 120
        if MONITOR_STOP.wait(wait):
            return
        try:
            created = backup_database()
            print(f"Database backup written: {created}")
        except Exception as error:  # noqa: BLE001
            print(f"Database backup failed: {error}")


def monitor_status() -> dict[str, Any]:
    return {
        "enabled": True,
        "intervalSeconds": MONITOR_INTERVAL,
        "failureThreshold": MONITOR_FAILURE_THRESHOLD,
        "retentionHours": MONITOR_RETENTION_HOURS,
        "lastRunAt": datetime.fromtimestamp(MONITOR_LAST_RUN, timezone.utc).isoformat().replace("+00:00", "Z") if MONITOR_LAST_RUN else None,
        "lastError": MONITOR_LAST_ERROR,
        "discord": {
            "enabled": DISCORD_ENABLED,
            "configured": discord_configured(),
            "notifyDown": DISCORD_NOTIFY_DOWN,
            "notifyRecovery": DISCORD_NOTIFY_RECOVERY,
            "notifyDegraded": DISCORD_NOTIFY_DEGRADED,
            "cooldownSeconds": DISCORD_COOLDOWN_SECONDS,
            "minOutageSeconds": DISCORD_MIN_OUTAGE_SECONDS,
            "retryAttempts": DISCORD_RETRY_ATTEMPTS,
        },
        "services": DB.monitor_states() if DB else [],
        "suppressions": DB.suppression_entries() if DB else [],
        "openIncidents": DB.open_incident_count() if DB else 0,
        "migrationReadiness": DB.migration_readiness() if DB else None,
    }


def health_history_summary() -> dict[str, dict[str, Any]]:
    return DB.health_history(3600) if DB else {}

def clear_monitor_caches() -> None:
    global HEALTH_CACHE, WIDGET_CACHE, WIDGET_LAST, MONITOR_GENERATION
    MONITOR_GENERATION += 1
    with HEALTH_LOCK:
        HEALTH_CACHE = (0, [])
    with WIDGET_LOCK:
        WIDGET_CACHE = (0, [])
    WIDGET_LAST = []
    MONITOR_WAKE.set()


def collect_widget_results() -> list[dict[str, Any]]:
    """Return widget data, refreshing at most once at a time.

    Concurrent requests receive the previous snapshot instead of queueing
    behind slow upstream services.
    """
    global WIDGET_CACHE, WIDGET_LAST
    with WIDGET_LOCK:
        if WIDGET_CACHE[0] > time.time():
            return WIDGET_CACHE[1]
    if not WIDGET_REFRESH_LOCK.acquire(blocking=False):
        if WIDGET_LAST:
            return WIDGET_LAST
        with WIDGET_REFRESH_LOCK:  # very first load: wait for the refresh in progress
            pass
        with WIDGET_LOCK:
            return WIDGET_CACHE[1] or WIDGET_LAST
    try:
        with WIDGET_LOCK:
            if WIDGET_CACHE[0] > time.time():
                return WIDGET_CACHE[1]
        widget_items = [
            item
            for group in DB.dashboard()["groups"]
            for item in group["items"]
            if isinstance(item.get("widget"), dict)
        ]
        with ThreadPoolExecutor(max_workers=6) as pool:
            widget_results = list(pool.map(collect_widget, widget_items))
        checked_at = utc_now()
        for result in widget_results:
            result["checkedAt"] = checked_at
        with WIDGET_LOCK:
            WIDGET_CACHE = (time.time() + 25, widget_results)
        WIDGET_LAST = widget_results
        return widget_results
    finally:
        WIDGET_REFRESH_LOCK.release()


def widget_results_fast() -> list[dict[str, Any]]:
    """Serve widget data without making a browser wait on slow upstream services.

    A fresh cache is returned as is. A stale snapshot is returned immediately while a background
    thread refreshes it. Only the very first request (no snapshot yet) has to wait.
    """
    with WIDGET_LOCK:
        if WIDGET_CACHE[0] > time.time():
            return WIDGET_CACHE[1]
    if WIDGET_LAST:
        threading.Thread(target=collect_widget_results, name="rogue-widget-refresh", daemon=True).start()
        return WIDGET_LAST
    return collect_widget_results()


def prewarm_widgets() -> None:
    try:
        collect_widget_results()
    except Exception:  # noqa: BLE001 - warming is best effort
        traceback.print_exc()


FAILED_LOGIN_LIMIT = 5
FAILED_LOGIN_WINDOW = 900


class DashboardServer(ThreadingHTTPServer):
    """Threaded server with a bounded number of simultaneous connections."""

    request_queue_size = 64
    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "RogueDashboard"
    timeout = REQUEST_TIMEOUT  # idle/slow clients can no longer pin a thread forever

    def log_message(self, format_string: str, *args: Any) -> None:
        print(f"{self.address_string()} - {format_string % args}")

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        # Routine successful reads (the UI polls several endpoints every 30s) are noise.
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = 0
        if status >= 400 or self.command in ("POST", "PUT", "DELETE"):
            self.log_message('"%s" %s %s', self.requestline, str(code), str(size))

    def _guarded(self, handler: Any) -> None:
        try:
            handler()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception:  # noqa: BLE001 - always answer instead of dropping the connection
            traceback.print_exc()
            try:
                self.json_response({"error": "Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            except Exception:  # noqa: BLE001
                self.close_connection = True

    def do_GET(self) -> None:
        self._guarded(self._do_GET)

    def do_HEAD(self) -> None:
        self._guarded(self._do_HEAD)

    def do_POST(self) -> None:
        self._guarded(self._do_POST)

    def do_PUT(self) -> None:
        self._guarded(self._do_PUT)

    def client_ip(self) -> str:
        """The address used for login throttling.

        Behind a reverse proxy every request arrives from the proxy's address, which
        would let one attacker lock everybody out. When the direct peer is a private
        address and proxy headers are trusted, use the entry the proxy appended.
        """
        peer = self.client_address[0]
        if TRUST_PROXY_HEADERS:
            try:
                address = ipaddress.ip_address(peer.split("%", 1)[0])
                from_proxy = address.is_private or address.is_loopback or address.is_link_local
            except ValueError:
                from_proxy = False
            if from_proxy:
                candidate = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
                try:
                    return str(ipaddress.ip_address(candidate))
                except ValueError:
                    pass
        return peer

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Permitted-Cross-Domain-Policies", "none")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'self'",
        )
        if self.request_is_secure():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        super().end_headers()

    def json_response(self, value: Any, status: int = 200, cookie: str | None = None) -> None:
        payload = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(payload)

    def body_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ValueError("Invalid content length") from error
        if length < 1 or length > MAX_BODY:
            raise ValueError("Request body is empty or too large")
        if "application/json" not in self.headers.get("Content-Type", ""):
            raise ValueError("Content-Type must be application/json")
        return json.loads(self.rfile.read(length))
    def session_token(self) -> str | None:
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        return cookie[SESSION_COOKIE].value if SESSION_COOKIE in cookie else None

    def request_host(self) -> str:
        supplied = self.headers.get("Host", "").strip()
        if supplied.startswith("[") and "]" in supplied:
            return supplied[1 : supplied.index("]")].lower().rstrip(".")
        return supplied.rsplit(":", 1)[0].lower().rstrip(".")

    def request_is_secure(self) -> bool:
        if SECURE_COOKIES:
            return True
        if not TRUST_PROXY_HEADERS:
            return False
        forwarded = self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
        return forwarded == "https"

    def require_allowed_host(self) -> bool:
        if not CONFIGURED_ALLOWED_HOSTS or self.request_host() in ALLOWED_HOSTS:
            return True
        self.json_response(
            {"error": "This host is not allowed. Add it to RGDASH_ALLOWED_HOSTS and restart Rogue Dashboard."},
            HTTPStatus.MISDIRECTED_REQUEST,
        )
        return False

    def username(self) -> str | None:
        return DB.user_for_token(self.session_token()) if DB else None

    def require_admin(self) -> bool:
        if self.username():
            return True
        self.json_response({"error": "Sign in to change the dashboard."}, HTTPStatus.UNAUTHORIZED)
        return False

    def _do_GET(self) -> None:
        if not self.require_allowed_host():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/ping":
            healthy = monitor_healthy()
            self.json_response(
                {"ok": healthy, "version": VERSION, "monitor": "ok" if healthy else "stalled"},
                HTTPStatus.OK if healthy else HTTPStatus.SERVICE_UNAVAILABLE,
            )
        elif path == "/api/bootstrap":
            username = self.username()
            renewed = DB.renew_session(self.session_token()) if username else None
            self.json_response(
                {
                    "version": VERSION,
                    "build": {"version": VERSION, **runtime_metadata()},
                    "setupRequired": DB.setup_required(),
                    "authenticated": bool(username),
                    "username": username,
                    "dashboard": DB.dashboard() if not DB.setup_required() else deepcopy(DEFAULT_DASHBOARD),
                    "proxy": {
                        "requestHost": self.request_host(),
                        "secure": self.request_is_secure(),
                        "trustedHeaders": TRUST_PROXY_HEADERS,
                    },
                    "serviceUrls": {"rogueRoute": ROGUEROUTE_PUBLIC_URL},
                    "assets": {"baseUrl": ASSET_BASE_URL, "iconCdn": ICON_CDN_URL, "customIcons": custom_icon_files()},
                },
                cookie=session_cookie(self.session_token(), renewed, self.request_is_secure()) if renewed else None,
            )
        elif path == "/api/dashboard":
            if DB.setup_required():
                self.json_response({"error": "Complete setup first."}, HTTPStatus.NOT_FOUND)
            else:
                self.json_response(DB.dashboard())
        elif path == "/api/system":
            self.json_response(system_stats())
        elif path == "/api/health":
            with HEALTH_LOCK:
                results = HEALTH_CACHE[1]
            if not results:
                results = run_health_monitor_once()
            self.json_response(results)
        elif path == "/api/history":
            windows = DB.availability_windows()
            self.json_response({"windowSeconds": 3600, "services": windows["1h"], "windows": windows})
        elif path == "/api/incidents":
            self.json_response({"incidents": DB.incidents()})
        elif path == "/api/monitor/status":
            self.json_response(monitor_status())
        elif path == "/api/notifications":
            if not self.require_admin():
                return
            self.json_response({"entries": DB.notification_entries()})
        elif path == "/api/widgets":
            self.json_response({"supported": sorted(SUPPORTED_WIDGETS), "widgets": widget_results_fast()})
        elif path == "/api/admin/sessions":
            if not self.require_admin():
                return
            self.json_response({"sessions": DB.sessions(self.session_token())})
        elif path == "/api/admin/audit":
            if not self.require_admin():
                return
            self.json_response({"entries": DB.audit_entries()})
        elif path.startswith("/api/"):
            self.json_response({"error": "Not found"}, HTTPStatus.NOT_FOUND)
        elif path.startswith("/custom/"):
            self.serve_custom(path)
        else:
            self.serve_static(path)

    def _do_HEAD(self) -> None:
        if not self.require_allowed_host():
            return
        path = urlparse(self.path).path
        if path == "/api/ping":
            self.send_response(HTTPStatus.OK if monitor_healthy() else HTTPStatus.SERVICE_UNAVAILABLE)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        elif path.startswith("/api/"):
            self.send_response(HTTPStatus.NOT_FOUND)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path.startswith("/custom/"):
            self.serve_custom(path, head_only=True)
        else:
            self.serve_static(path, head_only=True)

    def _do_POST(self) -> None:
        if not self.require_allowed_host():
            return
        path = urlparse(self.path).path
        try:
            body = self.body_json()
            if path == "/api/setup":
                self.complete_setup(body)
            elif path == "/api/auth/login":
                self.login(body)
            elif path == "/api/auth/logout":
                token = self.session_token()
                username = self.username() or "administrator"
                DB.logout(token)
                DB.audit(username, "auth.logout", "session", "success")
                self.json_response({"ok": True}, cookie=clear_cookie(self.request_is_secure()))
            elif path == "/api/import/homepage":
                if not DB.setup_required() and not self.require_admin():
                    return
                self.json_response(import_homepage(read_import_files(body)))
            elif path == "/api/import/dashboard":
                if not DB.setup_required() and not self.require_admin():
                    return
                if not isinstance(body, dict) or "dashboard" not in body:
                    raise ValueError("A RogueDashboard JSON object is required")
                imported_dashboard = validate_dashboard(body["dashboard"])
                imported_items = [item for group in imported_dashboard["groups"] for item in group["items"]]
                self.json_response({
                    "dashboard": imported_dashboard,
                    "warnings": [],
                    "summary": {
                        "groups": len(imported_dashboard["groups"]),
                        "services": sum(item["type"] == "service" for item in imported_items),
                        "bookmarks": sum(item["type"] == "bookmark" for item in imported_items),
                        "widgets": sum(isinstance(item.get("widget"), dict) for item in imported_items),
                        "secretReferences": sorted({ref for item in imported_items for ref in item.get("widget", {}).get("secretRefs", [])}),
                    },
                })
            elif path == "/api/monitor/refresh":
                if not self.require_admin():
                    return
                clear_monitor_caches()
                MONITOR_WAKE.set()
                self.json_response({"ok": True})
            elif path == "/api/monitor/suppress":
                if not self.require_admin():
                    return
                if not isinstance(body, dict):
                    raise ValueError("Invalid suppression request")
                item_id = text(body.get("itemId"), 100)
                mode = text(body.get("mode"), 20, "silence")
                minutes = clamp(body.get("minutes"), 1, 1440, 30)
                result = DB.set_suppression(item_id, mode, minutes, text(body.get("note"), 200))
                DB.audit(self.username() or "administrator", f"monitor.{mode}", item_id or "global", "success", f"{minutes} minutes")
                self.json_response({"ok": True, "suppression": result})
            elif path == "/api/monitor/suppress/clear":
                if not self.require_admin():
                    return
                item_id = text(body.get("itemId"), 100) if isinstance(body, dict) else ""
                DB.clear_suppression(item_id)
                DB.audit(self.username() or "administrator", "monitor.suppression.clear", item_id or "global", "success")
                self.json_response({"ok": True})
            elif path == "/api/notifications/test":
                if not self.require_admin():
                    return
                if not discord_configured():
                    raise ValueError("Discord notifications are not configured. Set RGDASH_DISCORD_ENABLED=true and RGDASH_DISCORD_WEBHOOK_URL.")
                send_discord_notification("🟣 RogueDashboard test", "Background monitoring and Discord notifications are connected.")
                DB.log_notification("roguedashboard", "RogueDashboard", "test", "sent")
                self.json_response({"ok": True})
            elif path == "/api/admin/sessions/revoke":
                if not self.require_admin():
                    return
                if not isinstance(body, dict):
                    raise ValueError("Invalid session request")
                session_id = text(body.get("sessionId"), 12)
                revoked = DB.revoke_session(session_id, self.session_token())
                DB.audit(self.username() or "administrator", "session.revoke", session_id, "success" if revoked else "not_found")
                self.json_response({"ok": True, "revoked": revoked})
            else:
                self.json_response({"error": "Not found"}, HTTPStatus.NOT_FOUND)
        except (ValueError, json.JSONDecodeError, zipfile.BadZipFile) as error:
            self.json_response({"error": str(error)}, HTTPStatus.BAD_REQUEST)
        except SetupCompleted as error:
            self.json_response({"error": str(error)}, HTTPStatus.CONFLICT)
        except sqlite3.IntegrityError:
            self.json_response({"error": "That username is already in use."}, HTTPStatus.CONFLICT)
        except (HTTPError, URLError, RuntimeError, TimeoutError) as error:
            self.json_response({"error": f"Service request failed: {error}"}, HTTPStatus.SERVICE_UNAVAILABLE)

    def _do_PUT(self) -> None:
        if not self.require_allowed_host():
            return
        if urlparse(self.path).path != "/api/dashboard":
            self.json_response({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        if not self.require_admin():
            return
        try:
            dashboard = validate_dashboard(self.body_json())
            DB.save_dashboard(dashboard)
            DB.audit(self.username() or "administrator", "dashboard.save", "dashboard", "success")
            clear_monitor_caches()
            self.json_response({"ok": True, "dashboard": dashboard})
        except (ValueError, json.JSONDecodeError) as error:
            self.json_response({"error": str(error)}, HTTPStatus.BAD_REQUEST)

    def complete_setup(self, body: Any) -> None:
        if not DB.setup_required():
            self.json_response({"error": "Setup has already been completed."}, HTTPStatus.CONFLICT)
            return
        if not isinstance(body, dict):
            raise ValueError("Invalid setup request")
        username = text(body.get("username"), 50).strip()
        password = body.get("password")
        if len(username) < 2:
            raise ValueError("Username must contain at least 2 characters")
        if not isinstance(password, str) or not 10 <= len(password) <= 200:
            raise ValueError("Password must contain between 10 and 200 characters")
        dashboard = validate_dashboard(body.get("dashboard"))
        token, expires = DB.setup(username, password, dashboard)
        DB.audit(username, "setup.complete", "dashboard", "success")
        self.json_response({"ok": True}, HTTPStatus.CREATED, session_cookie(token, expires, self.request_is_secure()))

    def login(self, body: Any) -> None:
        if not isinstance(body, dict):
            raise ValueError("Invalid login request")
        client = self.client_ip()
        now = time.time()
        with LOGIN_LOCK:
            if len(FAILED_LOGINS) > 1000:
                for key in [key for key, (_, reset_at) in FAILED_LOGINS.items() if reset_at <= now]:
                    FAILED_LOGINS.pop(key, None)
            attempts, reset = FAILED_LOGINS.get(client, (0, now + FAILED_LOGIN_WINDOW))
            if reset <= now:
                attempts, reset = 0, now + FAILED_LOGIN_WINDOW
            if attempts >= FAILED_LOGIN_LIMIT:
                self.json_response({"error": "Too many attempts. Please wait 15 minutes."}, HTTPStatus.TOO_MANY_REQUESTS)
                return
            # Count the attempt before the slow hash so parallel guesses cannot slip past the limit.
            FAILED_LOGINS[client] = (attempts + 1, reset)
        username = text(body.get("username"), 50).strip()
        password = body.get("password") if isinstance(body.get("password"), str) else ""
        result = DB.login(username, password)
        if not result:
            self.json_response({"error": "The username or password is incorrect."}, HTTPStatus.UNAUTHORIZED)
            return
        with LOGIN_LOCK:
            FAILED_LOGINS.pop(client, None)
        DB.audit(username, "auth.login", "session", "success")
        self.json_response(
            {"ok": True, "username": username},
            cookie=session_cookie(*result, secure=self.request_is_secure()),
        )

    def serve_static(self, requested_path: str, head_only: bool = False) -> None:
        relative = requested_path.lstrip("/") or "index.html"
        candidate = (STATIC_DIR / relative).resolve()
        static_root = STATIC_DIR.resolve()
        if static_root not in candidate.parents and candidate != static_root:
            self.json_response({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        if not candidate.is_file():
            if Path(relative).suffix:
                self.json_response({"error": "Not found"}, HTTPStatus.NOT_FOUND)
                return
            candidate = STATIC_DIR / "index.html"
        payload = candidate.read_bytes()
        if candidate.name == "index.html":
            # Content-hashed cache keys so browsers and proxies pick up new assets after an update.
            payload = re.sub(rb"\?v=[^\"'&]+", ("?v=" + static_asset_version()).encode(), payload)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache" if candidate.name == "index.html" else "public, max-age=3600")
        self.end_headers()
        if not head_only:
            self.wfile.write(payload)

    def serve_custom(self, requested_path: str, head_only: bool = False) -> None:
        relative = requested_path.removeprefix("/custom/")
        candidate = (CUSTOM_DIR / relative).resolve()
        custom_root = CUSTOM_DIR.resolve()
        if (custom_root not in candidate.parents and candidate != custom_root) or not candidate.is_file():
            self.json_response({"error": "Custom asset not found"}, HTTPStatus.NOT_FOUND)
            return
        if candidate.suffix.lower() not in CUSTOM_ASSET_SUFFIXES:
            self.json_response({"error": "Custom asset type is not supported"}, HTTPStatus.NOT_FOUND)
            return
        if candidate.stat().st_size > MAX_CUSTOM_ASSET:
            self.json_response({"error": "Custom asset exceeds the 10 MB safety limit"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        payload = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        if not head_only:
            self.wfile.write(payload)


def session_cookie(token: str, expires: int, secure: bool = False) -> str:
    secure_attribute = "; Secure" if secure else ""
    return f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max(0, expires-int(time.time()))}{secure_attribute}"


def clear_cookie(secure: bool = False) -> str:
    secure_attribute = "; Secure" if secure else ""
    return f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0{secure_attribute}"


def read_import_files(body: Any) -> dict[str, str]:
    if not isinstance(body, dict):
        raise ValueError("Invalid import request")
    result: dict[str, str] = {}
    allowed = {"services.yaml", "services.yml", "bookmarks.yaml", "bookmarks.yml", "settings.yaml", "settings.yml", "widgets.yaml", "widgets.yml"}
    if isinstance(body.get("files"), dict):
        for name, value in body["files"].items():
            base = Path(str(name)).name.lower()
            if base in allowed and isinstance(value, str):
                result[base] = value
    if isinstance(body.get("zipBase64"), str):
        try:
            archive_bytes = base64.b64decode(body["zipBase64"], validate=True)
        except ValueError as error:
            raise ValueError("The ZIP upload is not valid base64") from error
        if len(archive_bytes) > MAX_BODY:
            raise ValueError("The ZIP upload exceeds 2 MB")
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ARCHIVE_ENTRIES:
                raise ValueError(f"The ZIP upload contains more than {MAX_ARCHIVE_ENTRIES} entries")
            total_uncompressed = 0
            for info in entries:
                base = Path(info.filename).name.lower()
                if base not in allowed or info.is_dir():
                    continue
                if info.flag_bits & 0x1:
                    raise ValueError("Encrypted ZIP files are not supported")
                if info.file_size > 1_000_000:
                    raise ValueError(f"{base} exceeds the 1 MB safety limit")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED:
                    raise ValueError("The ZIP upload expands beyond the 5 MB safety limit")
                result[base] = archive.read(info).decode("utf-8")
    if not result:
        raise ValueError("No supported legacy dashboard YAML files were found")
    return result



def healthcheck() -> int:
    try:
        target = os.environ.get("HEALTHCHECK_URL", f"http://127.0.0.1:{PORT}/api/ping")
        with urlopen(target, timeout=3) as response:
            return 0 if response.status == 200 else 1
    except Exception:
        return 1


def reset_password_command(arguments: list[str]) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    database = Database(resolve_database_path())
    try:
        users = database.usernames()
        if not users:
            print("No administrator exists yet. Open the dashboard and complete first-run setup.", file=sys.stderr)
            return 1
        username = arguments[0] if arguments else (users[0] if len(users) == 1 else "")
        if username not in users:
            print(f"Specify the account to reset. Existing accounts: {', '.join(users)}", file=sys.stderr)
            return 2
        password = os.environ.get("RGDASH_NEW_PASSWORD", "")
        if not password:
            password = getpass.getpass("New password: ")
            if password != getpass.getpass("Repeat password: "):
                print("Passwords do not match.", file=sys.stderr)
                return 2
        if not 10 <= len(password) <= 200:
            print("Password must contain between 10 and 200 characters.", file=sys.stderr)
            return 2
        database.set_password(username, password)
        database.audit(username, "auth.password_reset", "cli", "success")
        print(f"Password updated for {username}. All sessions were signed out.")
        return 0
    finally:
        database.close()


def backup_command() -> int:
    global DB
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB = Database(resolve_database_path())
    try:
        destination = backup_database()
        print(destination)
        return 0
    finally:
        DB.close()


def main() -> int:
    global DB, NOTIFY_WORKER_ACTIVE, MONITOR_HEARTBEAT
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command == "healthcheck":
        return healthcheck()
    if command == "backup":
        return backup_command()
    if command == "reset-password":
        return reset_password_command(sys.argv[2:])
    if command != "serve":
        print("Usage: dashboard.py [serve|healthcheck|backup|reset-password [username]]", file=sys.stderr)
        return 2
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB = Database(resolve_database_path())
    MONITOR_STOP.clear()
    MONITOR_HEARTBEAT = time.time()
    NOTIFY_WORKER_ACTIVE = True
    workers = [
        threading.Thread(target=monitor_loop, name="rogue-health-monitor", daemon=True),
        threading.Thread(target=notification_worker, name="rogue-notifier", daemon=True),
        threading.Thread(target=backup_loop, name="rogue-backup", daemon=True),
        threading.Thread(target=watchdog_loop, name="rogue-watchdog", daemon=True),
        threading.Thread(target=prewarm_widgets, name="rogue-widget-prewarm", daemon=True),
    ]
    for worker in workers:
        worker.start()
    server = DashboardServer(("0.0.0.0", PORT), DashboardHandler)

    def request_shutdown(signum: int, _frame: Any) -> None:
        print(f"Received signal {signum}; shutting down", flush=True)
        # shutdown() blocks until serve_forever() exits, so it must run on another thread.
        threading.Thread(target=server.shutdown, name="rogue-shutdown", daemon=True).start()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    print(f"RogueDashboard {VERSION} listening on {PORT}; background monitoring every {MONITOR_INTERVAL}s")
    try:
        server.serve_forever()
    finally:
        MONITOR_STOP.set()
        MONITOR_WAKE.set()
        NOTIFY_WORKER_ACTIVE = False
        NOTIFY_QUEUE.put(None)
        for worker in workers[:2]:
            worker.join(timeout=5)
        server.server_close()
        if DB is not None:
            DB.close()
        print("RogueDashboard stopped cleanly", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
