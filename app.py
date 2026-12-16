#!/usr/bin/env python3
"""
SkyArt - GPS Flight Art & ForeFlight Flight Plan Generator
Standalone server application.
"""

import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
import urllib.parse
from datetime import datetime, timezone, timedelta
from logging.handlers import RotatingFileHandler

from flask import Flask, jsonify, make_response, render_template, request, session
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")
os.makedirs(INSTANCE_DIR, exist_ok=True)

# --- Load local .env configuration if present ---
ENV_FILE = os.path.join(BASE_DIR, ".env")
if os.path.exists(ENV_FILE):
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as _env_f:
            for _line in _env_f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _k = _k.strip()
                    _v = _v.strip().strip("'\"")
                    if _k and _k not in os.environ:
                        os.environ[_k] = _v
    except Exception:
        pass

app = Flask(__name__, instance_path=INSTANCE_DIR)
APP_VERSION = "2.3.6"
TERMS_VERSION = "1.0"
TERMS_LAST_UPDATED = "November 20, 2026"
PRIVACY_VERSION = "1.0"
PRIVACY_LAST_UPDATED = "November 20, 2026"
app.secret_key = os.environ.get("SECRET_KEY", "skyart-standalone-secret-key-9281729482")

@app.context_processor
def inject_app_version():
    return dict(
        app_version=APP_VERSION,
        terms_version=TERMS_VERSION,
        terms_last_updated=TERMS_LAST_UPDATED,
        privacy_version=PRIVACY_VERSION,
        privacy_last_updated=PRIVACY_LAST_UPDATED,
    )

app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024

db_path = os.path.join(app.instance_path, "sky_art.db")
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
    "DATABASE_URL", f"sqlite:///{db_path}"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

db = SQLAlchemy(app)


# --- SQLite Concurrency & WAL Optimization ---
@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if app.config.get("SQLALCHEMY_DATABASE_URI", "").startswith("sqlite"):
        try:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()
        except Exception:
            pass

# --- Server-Side Logging Configuration ---
LOG_FILE = os.path.join(INSTANCE_DIR, "sky_art.log")
log_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

file_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
file_handler.setFormatter(log_formatter)
file_handler.setLevel(logging.INFO)

console_handler = logging.StreamHandler()
console_handler.setFormatter(log_formatter)
console_handler.setLevel(logging.INFO)

root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
    root_logger.addHandler(file_handler)
if not any(
    isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
    for h in root_logger.handlers
):
    root_logger.addHandler(console_handler)

app.logger.setLevel(logging.INFO)
app.logger.handlers.clear()
app.logger.propagate = True

USER_COOKIE_NAME = "skyart_uid"


def get_client_ip():
    """
    Extract client IP address, supporting reverse proxies (Nginx, Cloudflare, etc.).
    """
    # 1. Cloudflare header
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()

    # 2. Standard X-Forwarded-For header (first entry is original client IP)
    x_forwarded_for = request.headers.get("X-Forwarded-For")
    if x_forwarded_for:
        client_ip = x_forwarded_for.split(",")[0].strip()
        if client_ip:
            if (
                ":" in client_ip
                and not client_ip.startswith("[")
                and client_ip.count(":") == 1
            ):
                client_ip = client_ip.split(":")[0]
            return client_ip

    # 3. Nginx X-Real-IP header
    x_real_ip = request.headers.get("X-Real-IP")
    if x_real_ip:
        client_ip = x_real_ip.strip()
        if (
            ":" in client_ip
            and not client_ip.startswith("[")
            and client_ip.count(":") == 1
        ):
            client_ip = client_ip.split(":")[0]
        return client_ip

    # 4. Standard WSGI remote_addr
    ip = request.remote_addr or "127.0.0.1"
    if ":" in ip and not ip.startswith("[") and ip.count(":") == 1:
        ip = ip.split(":")[0]
    return ip


def sanitize_user_id(uid):
    if not uid or not isinstance(uid, str):
        return None
    uid = uid.strip()
    if 4 <= len(uid) <= 100 and re.match(r"^[a-zA-Z0-9_-]+$", uid):
        return uid
    return None


class SkyArtUser(db.Model):
    __tablename__ = "sky_art_users"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email = db.Column(db.String(255), unique=True, index=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    pilot_name = db.Column(db.String(120), nullable=True)
    tail_number = db.Column(db.String(32), nullable=True)
    home_airport = db.Column(db.String(20), nullable=True)
    aircraft_type = db.Column(db.String(64), nullable=True)
    terms_accepted_at = db.Column(db.DateTime, nullable=True)
    terms_version = db.Column(db.String(32), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    last_login_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def set_password(self, password):
        self.password_hash = generate_password_hash(password, method="scrypt")

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def to_dict(self):
        return {
            "id": self.id,
            "email": self.email,
            "pilotName": self.pilot_name or "",
            "tailNumber": self.tail_number or "",
            "homeAirport": self.home_airport or "",
            "aircraftType": self.aircraft_type or "",
            "termsAcceptedAt": self.terms_accepted_at.isoformat() if self.terms_accepted_at else None,
            "termsVersion": self.terms_version,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "lastLoginAt": self.last_login_at.isoformat() if self.last_login_at else None,
        }


class SkyArtPasswordResetToken(db.Model):
    __tablename__ = "sky_art_password_reset_tokens"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.String(36), db.ForeignKey("sky_art_users.id"), index=True, nullable=False)
    code_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, default=False)
    attempts = db.Column(db.Integer, default=0)
    ip_address = db.Column(db.String(50), nullable=True)

    def set_code(self, raw_code):
        self.code_hash = generate_password_hash(raw_code, method="scrypt")

    def check_code(self, raw_code):
        return check_password_hash(self.code_hash, raw_code)

    def is_valid(self):
        now = datetime.now(timezone.utc)
        exp = self.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return (not self.used) and (self.attempts < 5) and (now < exp)


def get_current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    return db.session.get(SkyArtUser, user_id)


EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def validate_email_address(email):
    if not email or not isinstance(email, str):
        return False, "Email address is required."
    email = email.strip()
    if len(email) > 254:
        return False, "Email address is too long."
    if not EMAIL_REGEX.match(email):
        return False, "Please enter a valid email address."
    return True, email.lower()


def validate_password_strength(password):
    if not password or not isinstance(password, str):
        return False, "Password is required."
    if len(password) < 8:
        return False, "Password must be at least 8 characters long."
    if not re.search(r"[A-Z]", password):
        return False, "Password must contain at least one uppercase letter (A-Z)."
    if not re.search(r"[a-z]", password):
        return False, "Password must contain at least one lowercase letter (a-z)."
    if not re.search(r"[0-9]", password):
        return False, "Password must contain at least one number (0-9)."
    if not re.search(r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>\/?]", password):
        return False, "Password must contain at least one special character (!@#$%^&* etc.)."
    return True, None


# In-memory sliding window rate limiter & alert cooldown tracking
_rate_limit_records = {}
_alert_email_cooldowns = {}
_scanner_404_records = {}
_scanner_burst_cooldowns = {}

_SUSPICIOUS_INPUT_PATTERNS = [
    ("script tag", re.compile(r"<\s*script\b", re.IGNORECASE)),
    ("javascript URI", re.compile(r"javascript\s*:", re.IGNORECASE)),
    ("inline event handler", re.compile(r"\bon(?:error|load|click|mouseover)\s*=", re.IGNORECASE)),
    ("iframe tag", re.compile(r"<\s*iframe\b", re.IGNORECASE)),
    ("svg event handler", re.compile(r"<\s*svg\b[^>]*\bon\w+\s*=", re.IGNORECASE)),
]

_PRIVACY_REQUEST_REGEX = re.compile(
    r"\b(delete my account|delete account|remove my data|delete my data|data deletion|erase my data|gdpr|ccpa|privacy request|data export)\b",
    re.IGNORECASE,
)

_BENIGN_404_PATHS = {
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
    "/robots.txt",
}

_SUSPICIOUS_PROBE_TOKENS = (
    ".env",
    "/env.",
    "wp-admin",
    "wp-login",
    ".php",
    ".git",
    "/actuator",
    "/telescope",
    "phpmyadmin",
    "server-info",
    "secret_token",
    "local.xml",
    "www.zip",
    ".sql",
    ".bak",
    "composer.json",
    "auth.json",
    "package.json",
)


def get_alert_recipient_email():
    return os.environ.get("ALERT_EMAIL", "vans.rv7.pilot@gmail.com").strip()


def get_alert_cooldown_seconds():
    try:
        return int(os.environ.get("ALERT_COOLDOWN_SECONDS", 1800))
    except (TypeError, ValueError):
        return 1800


def detect_suspicious_input(*texts):
    """Detect active HTML/XSS injection patterns in user-supplied text."""
    for text_val in texts:
        if not text_val or not isinstance(text_val, str):
            continue
        for label, pattern in _SUSPICIOUS_INPUT_PATTERNS:
            if pattern.search(text_val):
                return label
    return None


def is_privacy_or_deletion_request(*texts):
    """Detect user requests to delete or export personal/account data."""
    for text_val in texts:
        if not text_val or not isinstance(text_val, str):
            continue
        if _PRIVACY_REQUEST_REGEX.search(text_val):
            return True
    return False


def is_suspicious_probe_path(path):
    """Check whether a requested path matches common vulnerability scanner probes."""
    if not path or not isinstance(path, str):
        return False
    lowered = path.lower()
    return any(tok in lowered for tok in _SUSPICIOUS_PROBE_TOKENS)


def record_scanner_404(ip_address, path):
    """
    Track 404 responses per IP over a 120s window to detect vulnerability scanners.
    Returns (triggered, count, is_probe_burst).
    """
    if not ip_address or not path:
        return False, 0, False
    lower_path = path.lower().split("?", 1)[0]
    if lower_path in _BENIGN_404_PATHS:
        return False, 0, False

    now = time.time()
    window = 120
    is_probe = is_suspicious_probe_path(lower_path)

    entries = _scanner_404_records.get(ip_address, [])
    valid = [(ts, pr, p) for (ts, pr, p) in entries if now - ts < window]
    valid.append((now, is_probe, lower_path))
    _scanner_404_records[ip_address] = valid

    probe_count = sum(1 for (_, pr, _) in valid if pr)
    total_count = len(valid)

    last_burst_ts = _scanner_burst_cooldowns.get(ip_address, 0)
    if now - last_burst_ts < window:
        return False, total_count, False

    if probe_count >= 6:
        _scanner_burst_cooldowns[ip_address] = now
        return True, probe_count, True
    if total_count >= 15:
        _scanner_burst_cooldowns[ip_address] = now
        return True, total_count, False

    return False, total_count, False


def is_rate_limited(bucket_name, ip_address, max_requests, window_seconds):
    now = time.time()
    key = f"{bucket_name}:{ip_address}"
    timestamps = _rate_limit_records.get(key, [])
    valid_timestamps = [ts for ts in timestamps if now - ts < window_seconds]
    if len(valid_timestamps) >= max_requests:
        _rate_limit_records[key] = valid_timestamps
        return True
    valid_timestamps.append(now)
    _rate_limit_records[key] = valid_timestamps
    return False


def derive_anonymous_user_id(client_ip=None, user_agent=None):
    """Derive a deterministic pseudonymous visitor ID for cookieless/parallel requests."""
    ip = (client_ip or get_client_ip() or "unknown").strip()
    ua = (user_agent if user_agent is not None else request.headers.get("User-Agent", "")).strip()[:256]
    secret = app.secret_key or "skyart"
    secret_bytes = secret if isinstance(secret, bytes) else str(secret).encode("utf-8")
    digest = hmac.new(secret_bytes, f"{ip}|{ua}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return f"usr_{digest}"


def get_or_create_user_id(client_ip=None):
    # 1. Custom header from frontend (localStorage sync)
    uid = sanitize_user_id(request.headers.get("X-User-ID"))
    if uid:
        return uid, False

    # 2. Browser cookie
    uid = sanitize_user_id(request.cookies.get(USER_COOKIE_NAME))
    if uid:
        return uid, False

    # 3. Derive a stable pseudonymous visitor ID from client IP + User-Agent
    return derive_anonymous_user_id(client_ip=client_ip), True


_HEALTH_CHECK_PATHS = frozenset({"/health", "/healthz"})
_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "localhost"})
_STATIC_ASSET_PATHS = frozenset({
    "/favicon.ico",
    "/robots.txt",
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
})


def is_static_asset_path(path):
    if not path:
        return False
    return path.startswith("/static/") or path in _STATIC_ASSET_PATHS


def has_proxy_client_ip_header():
    return any(
        bool((request.headers.get(header) or "").strip())
        for header in ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP")
    )


def should_skip_access_log(client_ip, user, status_code):
    if request.path.startswith("/api/admin/"):
        return True
    if request.path in _HEALTH_CHECK_PATHS and status_code < 500:
        return True
    if (
        status_code < 400
        and user is None
        and request.method in ("GET", "HEAD")
        and request.path == "/"
        and client_ip in _LOOPBACK_IPS
        and not has_proxy_client_ip_header()
    ):
        return True
    return False


@app.before_request
def identify_user_instance():
    request._client_ip = get_client_ip()
    if request.path in _HEALTH_CHECK_PATHS:
        request._current_user = None
        request._skyart_user_id = None
        request._skyart_user_id_is_new = False
        return
    user = get_current_user()
    request._current_user = user
    if user:
        request._skyart_user_id = user.id
        request._skyart_user_id_is_new = False
    else:
        uid, is_new = get_or_create_user_id(client_ip=request._client_ip)
        request._skyart_user_id = uid
        request._skyart_user_id_is_new = is_new


@app.after_request
def log_request_access(response):
    if request.path.startswith("/api/admin/"):
        return response
    client_ip = getattr(request, "_client_ip", None) or get_client_ip()
    user = getattr(request, "_current_user", None)
    if user:
        pilot = f" ({user.pilot_name})" if user.pilot_name else ""
        tail = f" [{user.tail_number}]" if user.tail_number else ""
        user_str = f"{user.email}{pilot}{tail}"
    else:
        uid = getattr(request, "_skyart_user_id", "-")
        user_str = f"Anonymous ({uid})"

    # Server-side logging of IP address and user accessing the website
    if not should_skip_access_log(client_ip, user, response.status_code):
        app.logger.info(
            f"[ACCESS] IP: {client_ip} | User: {user_str} | {request.method} {request.path} -> {response.status_code}"
        )

    if response.status_code == 404:
        triggered, hit_count, is_probe_burst = record_scanner_404(client_ip, request.path)
        if triggered:
            kind = "vulnerability probe burst" if is_probe_burst else "404 error burst"
            record_security_alert(
                "scanner_probe_burst",
                f"Detected {kind} ({hit_count} hits in 120s, latest: {request.path[:100]})",
                severity="MEDIUM",
                ip_address=client_ip,
                user=user,
                details={"hitCount": hit_count, "probeBurst": is_probe_burst, "latestPath": request.path},
            )
    elif response.status_code >= 500:
        record_security_alert(
            "server_error",
            f"HTTP {response.status_code} on {request.method} {request.path}",
            severity="HIGH",
            ip_address=client_ip,
            user=user,
        )

    return response


@app.after_request
def persist_user_cookie(response):
    if (
        response.status_code >= 400
        or is_static_asset_path(request.path)
        or request.path.startswith("/api/admin/")
    ):
        return response
    uid = getattr(request, "_skyart_user_id", None)
    if uid and request.cookies.get(USER_COOKIE_NAME) != uid:
        response.set_cookie(
            USER_COOKIE_NAME,
            uid,
            max_age=315360000,  # 10 years persistence
            httponly=False,  # Allow frontend JS to read for localStorage fallback
            samesite="Lax",
            secure=request.is_secure,
        )
    return response


class SkyArtDrawing(db.Model):
    __tablename__ = "sky_art_drawings"

    id = db.Column(db.String(100), primary_key=True)
    user_id = db.Column(db.String(100), index=True, nullable=True)
    name = db.Column(db.String(100), nullable=False)
    ip_address = db.Column(db.String(50), index=True, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    aspect_ratio = db.Column(db.Float, default=1.0)
    size_nm = db.Column(db.Float, default=12.0)
    height_nm = db.Column(db.Float, default=12.0)
    lock_aspect = db.Column(db.Boolean, default=True)
    route_reversed = db.Column(db.Boolean, default=False)
    point_count = db.Column(db.Integer, default=0)
    base_points_json = db.Column(db.Text, nullable=False)
    base_contours_json = db.Column(db.Text, nullable=True)

    def to_dict(self):
        try:
            pts = json.loads(self.base_points_json) if self.base_points_json else []
        except Exception:
            pts = []
        contours = None
        if self.base_contours_json:
            try:
                contours = json.loads(self.base_contours_json)
            except Exception:
                contours = None
        return {
            "id": self.id,
            "name": self.name,
            "ipAddress": self.ip_address,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "aspectRatio": self.aspect_ratio if self.aspect_ratio is not None else 1.0,
            "sizeNM": self.size_nm if self.size_nm is not None else 12.0,
            "heightNM": self.height_nm if self.height_nm is not None else 12.0,
            "lockAspect": self.lock_aspect if self.lock_aspect is not None else True,
            "routeReversed": bool(self.route_reversed),
            "pointCount": self.point_count or len(pts),
            "basePoints": pts,
            "baseContours": contours,
        }


class SkyArtHomeAirport(db.Model):
    __tablename__ = "sky_art_home_airports"

    user_id = db.Column(db.String(100), primary_key=True)
    icao = db.Column(db.String(20), nullable=False)
    name = db.Column(db.String(150), nullable=False)
    lat = db.Column(db.Float, nullable=False)
    lon = db.Column(db.Float, nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def to_dict(self):
        return {
            "icao": self.icao,
            "faa": self.icao,
            "name": self.name,
            "lat": self.lat,
            "lon": self.lon,
            "updatedAt": self.updated_at.isoformat() if self.updated_at else None,
        }


class SkyArtFeedback(db.Model):
    __tablename__ = "sky_art_feedback"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.String(100), index=True, nullable=True)
    ip_address = db.Column(db.String(50), index=True, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    sender_name = db.Column(db.String(150), nullable=True)
    sender_email = db.Column(db.String(150), nullable=True)
    category = db.Column(db.String(100), nullable=True)
    subject = db.Column(db.String(200), default="SkyArt Feedback")
    message = db.Column(db.Text, nullable=False)
    diagnostics_json = db.Column(db.Text, nullable=True)
    email_status = db.Column(db.String(100), default="saved")

    def to_dict(self):
        try:
            diag = json.loads(self.diagnostics_json) if self.diagnostics_json else None
        except Exception:
            diag = None
        return {
            "id": self.id,
            "userId": self.user_id,
            "ipAddress": self.ip_address,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "senderName": self.sender_name,
            "senderEmail": self.sender_email,
            "category": self.category,
            "subject": self.subject,
            "message": self.message,
            "diagnostics": diag,
            "emailStatus": self.email_status,
        }


class SkyArtAlert(db.Model):
    __tablename__ = "sky_art_alerts"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    created_at = db.Column(
        db.DateTime, index=True, default=lambda: datetime.now(timezone.utc)
    )
    severity = db.Column(db.String(20), index=True, nullable=False, default="MEDIUM")
    category = db.Column(db.String(64), index=True, nullable=False)
    ip_address = db.Column(db.String(50), index=True, nullable=True)
    user_id = db.Column(db.String(100), index=True, nullable=True)
    user_email = db.Column(db.String(255), nullable=True)
    endpoint = db.Column(db.String(200), nullable=True)
    summary = db.Column(db.String(300), nullable=False)
    details_json = db.Column(db.Text, nullable=True)
    email_sent = db.Column(db.Boolean, default=False)

    def to_dict(self):
        try:
            details = json.loads(self.details_json) if self.details_json else None
        except Exception:
            details = None
        return {
            "id": self.id,
            "createdAt": self.created_at.isoformat() if self.created_at else None,
            "severity": self.severity,
            "category": self.category,
            "ipAddress": self.ip_address,
            "userId": self.user_id,
            "userEmail": self.user_email,
            "endpoint": self.endpoint,
            "summary": self.summary,
            "details": details,
            "emailSent": bool(self.email_sent),
        }


with app.app_context():
    db.create_all()
    try:
        from sqlalchemy import text

        with db.engine.connect() as conn:
            res = conn.execute(text("PRAGMA table_info(sky_art_drawings)")).fetchall()
            cols = [r[1] for r in res]
            if "user_id" not in cols:
                conn.execute(
                    text("ALTER TABLE sky_art_drawings ADD COLUMN user_id VARCHAR(100)")
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_sky_art_user_id ON sky_art_drawings (user_id)"
                    )
                )
                conn.commit()
            if "ip_address" not in cols:
                conn.execute(
                    text(
                        "ALTER TABLE sky_art_drawings ADD COLUMN ip_address VARCHAR(50)"
                    )
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_sky_art_ip_address ON sky_art_drawings (ip_address)"
                    )
                )
                conn.commit()
            if "base_contours_json" not in cols:
                conn.execute(
                    text(
                        "ALTER TABLE sky_art_drawings ADD COLUMN base_contours_json TEXT"
                    )
                )
                conn.commit()

            # Migrate sky_art_users table with profile columns
            user_cols_res = conn.execute(text("PRAGMA table_info(sky_art_users)")).fetchall()
            user_cols = [r[1] for r in user_cols_res]
            if "pilot_name" not in user_cols:
                conn.execute(text("ALTER TABLE sky_art_users ADD COLUMN pilot_name VARCHAR(120)"))
                conn.commit()
            if "tail_number" not in user_cols:
                conn.execute(text("ALTER TABLE sky_art_users ADD COLUMN tail_number VARCHAR(32)"))
                conn.commit()
            if "home_airport" not in user_cols:
                conn.execute(text("ALTER TABLE sky_art_users ADD COLUMN home_airport VARCHAR(20)"))
                conn.commit()
            if "aircraft_type" not in user_cols:
                conn.execute(text("ALTER TABLE sky_art_users ADD COLUMN aircraft_type VARCHAR(64)"))
                conn.commit()
            if "terms_accepted_at" not in user_cols:
                conn.execute(text("ALTER TABLE sky_art_users ADD COLUMN terms_accepted_at DATETIME"))
                conn.commit()
            if "terms_version" not in user_cols:
                conn.execute(text("ALTER TABLE sky_art_users ADD COLUMN terms_version VARCHAR(32)"))
                conn.commit()
    except Exception as e:
        app.logger.warning(f"DB migration check: {e}")


# --- Airport Search Service ---
_airports_summary_cache = None


def get_airports_summary_list():
    global _airports_summary_cache
    if _airports_summary_cache is None:
        try:
            path = os.path.join(BASE_DIR, "data", "airports_summary.json")
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        _airports_summary_cache = data.get("airports", [])
                    elif isinstance(data, list):
                        _airports_summary_cache = data
                    else:
                        _airports_summary_cache = []
            else:
                _airports_summary_cache = []
        except Exception as e:
            app.logger.error(f"Error loading airports_summary: {e}")
            _airports_summary_cache = []
    return _airports_summary_cache


@app.route("/")
@app.route("/sky_art")
@app.route("/flight_art")
def index():
    return render_template("index.html")


@app.route("/terms")
@app.route("/terms-of-service")
def terms_of_service():
    return render_template("terms.html")


@app.route("/privacy")
@app.route("/privacy-policy")
def privacy_policy():
    return render_template("privacy.html")


def _airport_type_rank(atype):
    if atype == "large_airport":
        return 0
    if atype == "medium_airport":
        return 1
    if atype == "small_airport":
        return 2
    if atype == "seaplane_base":
        return 3
    return 4


@app.route("/api/airports/search", methods=["GET"])
def api_airports_search():
    """
    Search for worldwide international and domestic airports by:
    - IATA 3-letter code (e.g. LHR, CDG, SFO, SYD)
    - ICAO 4-letter code (e.g. EGLL, LFPG, KSFO, YSSY)
    - FAA / local code (e.g. E16, SQL)
    - City / Municipality (e.g. London, Paris, Tokyo, Sydney)
    - Airport Name (e.g. Heathrow, Charles de Gaulle, San Martin)
    - Country Name or Country Code (e.g. United Kingdom, France, Australia, GB, FR, AU)
    """
    q = request.args.get("q", "").strip().upper()
    if not q or len(q) < 2:
        return jsonify([])

    airports = get_airports_summary_list()
    scored = []

    for ap in airports:
        icao = (ap.get("icao") or "").upper()
        iata = (ap.get("iata") or "").upper()
        faa = (ap.get("faa") or "").upper()
        name = (ap.get("name") or "").upper()
        city = (ap.get("city") or "").upper()
        clean_city = city.split("(")[0].strip()
        country = (ap.get("country") or "").upper()
        country_name = (ap.get("country_name") or "").upper()
        keywords = (ap.get("keywords") or "").upper()
        tr = _airport_type_rank(ap.get("type", ""))

        score = None
        # 0. Exact IATA code match
        if q == iata:
            score = (0, tr, name)
        # 1. Exact ICAO or FAA code match
        elif q == icao or q == faa:
            score = (1, tr, name)
        # 2. US 3-letter to K-prefix or vice versa (e.g. SFO -> KSFO, KSFO -> SFO)
        elif len(q) == 3 and (icao == "K" + q or faa == "K" + q):
            score = (2, tr, name)
        elif len(q) == 4 and q.startswith("K") and (iata == q[1:] or faa == q[1:]):
            score = (2, tr, name)
        # 3. Exact city match (base city name)
        elif q == clean_city or q == city:
            score = (3, tr, name)
        # 4. Code prefix matches
        elif iata.startswith(q):
            score = (4, tr, name)
        elif icao.startswith(q) or faa.startswith(q):
            score = (5, tr, name)
        # 5. Exact Country code or full Country name
        elif q == country or q == country_name:
            score = (6, tr, name)
        # 6. City starts with query
        elif clean_city.startswith(q) or city.startswith(q):
            score = (7, tr, name)
        # 7. Airport Name starts with query
        elif name.startswith(q):
            score = (8, tr, name)
        # 8. Individual word in Name starts with query
        elif any(w.startswith(q) for w in name.split()):
            score = (9, tr, name)
        # 9. Country name starts with query
        elif country_name.startswith(q):
            score = (10, tr, name)
        # 10. Substring in city
        elif q in city:
            score = (11, tr, name)
        # 11. Substring in airport name
        elif q in name:
            score = (12, tr, name)
        # 12. Keywords / metadata match
        elif keywords and (q in [k.strip() for k in keywords.split(",")] or q in keywords):
            score = (13, tr, name)

        if score is not None:
            scored.append((score, ap))

    scored.sort(key=lambda x: x[0])
    results = []
    for _, ap in scored[:15]:
        results.append(
            {
                "icao": ap.get("icao") or ap.get("faa") or ap.get("iata"),
                "iata": ap.get("iata"),
                "faa": ap.get("faa"),
                "name": ap.get("name"),
                "city": ap.get("city"),
                "state": ap.get("state"),
                "country": ap.get("country"),
                "country_name": ap.get("country_name"),
                "type": ap.get("type"),
                "lat": ap.get("lat"),
                "lon": ap.get("lon"),
            }
        )
    return jsonify(results)


# ==============================================================================
# Authentication & User Account Endpoints
# ==============================================================================

@app.route("/api/auth/me", methods=["GET"])
def api_auth_me():
    """Retrieve current authenticated user session."""
    user = getattr(request, "_current_user", None) or get_current_user()
    if not user:
        return jsonify({"authenticated": False, "user": None}), 401
    return jsonify({
        "authenticated": True,
        "user": user.to_dict()
    })


@app.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    """Register a new user account with email and secure password."""
    client_ip = get_client_ip()
    if is_rate_limited("register", client_ip, max_requests=10, window_seconds=3600):
        record_security_alert(
            "auth_rate_limit",
            "Rate limit exceeded on register endpoint",
            severity="MEDIUM",
            ip_address=client_ip,
        )
        return jsonify({
            "status": "error",
            "message": "Too many registration attempts from your network. Please try again later."
        }), 429

    data = request.get_json(silent=True) or {}
    raw_email = data.get("email")
    raw_password = data.get("password")
    remember_me = bool(data.get("rememberMe", True))
    terms_accepted = data.get("termsAccepted")

    is_valid_email, email_or_err = validate_email_address(raw_email)
    if not is_valid_email:
        return jsonify({"status": "error", "message": email_or_err}), 400

    email = email_or_err
    is_valid_pw, pw_err = validate_password_strength(raw_password)
    if not is_valid_pw:
        return jsonify({"status": "error", "message": pw_err}), 400

    if terms_accepted is not True:
        return jsonify({
            "status": "error",
            "message": "You must agree to the Terms of Service to create an account."
        }), 400

    existing_user = SkyArtUser.query.filter_by(email=email).first()
    if existing_user:
        return jsonify({
            "status": "error",
            "message": "An account with this email address already exists. Please sign in."
        }), 409

    try:
        user = SkyArtUser(
            email=email,
            terms_accepted_at=datetime.now(timezone.utc),
            terms_version=TERMS_VERSION,
        )
        user.set_password(raw_password)
        db.session.add(user)
        db.session.commit()

        session.permanent = remember_me
        session["user_id"] = user.id
        request._current_user = user
        request._skyart_user_id = user.id
        app.logger.info(f"[AUTH] Registered new account: {user.email} (ID: {user.id}, ToS v{TERMS_VERSION}) from IP: {client_ip}")

        return jsonify({
            "status": "success",
            "message": "Account created successfully.",
            "user": user.to_dict()
        }), 201
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"[AUTH] Registration error: {e}")
        return jsonify({"status": "error", "message": "Could not create account. Please try again."}), 500


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    """Authenticate an existing user with email and password."""
    client_ip = get_client_ip()
    if is_rate_limited("login", client_ip, max_requests=15, window_seconds=60):
        record_security_alert(
            "auth_rate_limit",
            "Rate limit exceeded on login endpoint",
            severity="MEDIUM",
            ip_address=client_ip,
        )
        return jsonify({
            "status": "error",
            "message": "Too many login attempts. Please wait a minute and try again."
        }), 429

    data = request.get_json(silent=True) or {}
    raw_email = (data.get("email") or "").strip().lower()
    raw_password = data.get("password") or ""
    remember_me = bool(data.get("rememberMe", True))

    if not raw_email or not raw_password:
        return jsonify({"status": "error", "message": "Email and password are required."}), 400

    user = SkyArtUser.query.filter_by(email=raw_email).first()
    if not user or not user.check_password(raw_password):
        app.logger.warning(f"[AUTH] Failed login for '{raw_email}' from IP: {client_ip} (Reason: Invalid credentials)")
        return jsonify({"status": "error", "message": "Invalid email or password."}), 401

    try:
        user.last_login_at = datetime.now(timezone.utc)
        db.session.commit()

        session.permanent = remember_me
        session["user_id"] = user.id
        request._current_user = user
        request._skyart_user_id = user.id
        remember_tag = " (RememberMe: 30d)" if remember_me else " (Session)"
        pilot_tag = f" (Pilot: {user.pilot_name})" if user.pilot_name else ""
        tail_tag = f" [Tail: {user.tail_number}]" if user.tail_number else ""
        app.logger.info(f"[AUTH] Logged in: {user.email}{pilot_tag}{tail_tag} (ID: {user.id}) from IP: {client_ip}{remember_tag}")

        return jsonify({
            "status": "success",
            "message": "Signed in successfully.",
            "user": user.to_dict()
        })
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"[AUTH] Login session error: {e}")
        return jsonify({"status": "error", "message": "Login failed. Please try again."}), 500


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    """Log out current user and invalidate session."""
    user = get_current_user()
    client_ip = get_client_ip()
    if user:
        app.logger.info(f"[AUTH] Logged out: {user.email} (ID: {user.id}) from IP: {client_ip}")
    session.clear()
    return jsonify({"status": "success", "message": "Logged out successfully."})


def send_email_via_smtp(recipient_email, subject, text_content, html_content=None):
    """Dispatch an email using configured SMTP credentials."""
    smtp_user = os.environ.get("SMTP_USER")
    smtp_pass = os.environ.get("SMTP_PASSWORD")
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", 587))

    if not (smtp_user and smtp_pass):
        app.logger.warning(
            f"[EMAIL] SMTP not configured. Could not send '{subject}' to {recipient_email}"
        )
        return False, "SMTP credentials not configured"

    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart

        msg = MIMEMultipart("alternative")
        msg["From"] = f"SkyArt Flight Planner <{smtp_user}>"
        msg["To"] = recipient_email
        msg["Subject"] = subject

        part1 = MIMEText(text_content, "plain", "utf-8")
        msg.attach(part1)

        if html_content:
            part2 = MIMEText(html_content, "html", "utf-8")
            msg.attach(part2)

        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)

        app.logger.info(f"[EMAIL] Successfully sent '{subject}' to {recipient_email}")
        return True, "Email sent successfully"
    except Exception as e:
        app.logger.error(f"[EMAIL] Failed to send email to {recipient_email}: {e}")
        return False, str(e)


def record_security_alert(
    category,
    summary,
    severity="MEDIUM",
    ip_address=None,
    user=None,
    user_id=None,
    endpoint=None,
    details=None,
    send_email=True,
    cooldown_seconds=None,
):
    """
    Record a Terms of Service, privacy, or security violation/alert to server logs,
    SQLite `sky_art_alerts`, and cooldown-throttled SMTP email notifications.
    """
    severity = str(severity or "MEDIUM").upper()
    if severity not in ("HIGH", "MEDIUM", "LOW"):
        severity = "MEDIUM"

    try:
        resolved_ip = ip_address or getattr(request, "_client_ip", None) or get_client_ip()
    except RuntimeError:
        resolved_ip = ip_address or "-"

    resolved_user = user
    if resolved_user is None:
        try:
            resolved_user = getattr(request, "_current_user", None)
        except RuntimeError:
            resolved_user = None

    resolved_uid = user_id or (resolved_user.id if resolved_user else None)
    if not resolved_uid:
        try:
            resolved_uid = getattr(request, "_skyart_user_id", None)
        except RuntimeError:
            resolved_uid = None

    resolved_email = resolved_user.email if resolved_user else None

    if endpoint:
        resolved_endpoint = endpoint
    else:
        try:
            resolved_endpoint = f"{request.method} {request.path}"
        except RuntimeError:
            resolved_endpoint = "-"

    safe_summary = str(summary or "")[:300]
    actor_label = resolved_email or resolved_uid or "Anonymous"

    app.logger.warning(
        f"[ALERT] [{severity}] [{category}] IP: {resolved_ip or '-'} | User: {actor_label} | Endpoint: {resolved_endpoint or '-'} | {safe_summary}"
    )

    alert_rec = None
    try:
        alert_rec = SkyArtAlert(
            severity=severity,
            category=str(category)[:64],
            ip_address=str(resolved_ip)[:50] if resolved_ip else None,
            user_id=str(resolved_uid)[:100] if resolved_uid else None,
            user_email=str(resolved_email)[:255] if resolved_email else None,
            endpoint=str(resolved_endpoint)[:200] if resolved_endpoint else None,
            summary=safe_summary,
            details_json=json.dumps(details) if details else None,
            email_sent=False,
        )
        db.session.add(alert_rec)
        db.session.commit()
    except Exception as db_err:
        try:
            db.session.rollback()
        except Exception:
            pass
        app.logger.error(f"[ALERT] Failed to persist SkyArtAlert row: {db_err}")
        alert_rec = None

    should_dispatch_email = (
        bool(send_email)
        and severity in ("HIGH", "MEDIUM")
        and (
            not app.config.get("TESTING")
            or bool(app.config.get("ALERT_SEND_EMAIL_IN_TESTS"))
        )
    )
    if not should_dispatch_email:
        return alert_rec

    effective_cooldown = (
        cooldown_seconds
        if cooldown_seconds is not None
        else get_alert_cooldown_seconds()
    )
    cooldown_key = f"{category}:{resolved_ip or resolved_uid or 'global'}"
    now = time.time()
    last_sent = _alert_email_cooldowns.get(cooldown_key, 0)
    if now - last_sent < effective_cooldown:
        return alert_rec

    _alert_email_cooldowns[cooldown_key] = now
    recipient = get_alert_recipient_email()
    subject = f"[SkyArt ALERT - {severity}] {category}: {safe_summary[:80]}"
    timestamp_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    details_pretty = json.dumps(details, indent=2) if details else "None"
    text_body = (
        f"SkyArt Security & Policy Alert\n"
        f"{'=' * 50}\n"
        f"Severity:  {severity}\n"
        f"Category:  {category}\n"
        f"Summary:   {safe_summary}\n"
        f"Timestamp: {timestamp_str}\n"
        f"IP Addr:   {resolved_ip or '-'}\n"
        f"User:      {actor_label}\n"
        f"Endpoint:  {resolved_endpoint or '-'}\n\n"
        f"Details:\n{details_pretty}\n"
    )
    html_body = (
        f"<html><body style=\"font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #1e293b;\">"
        f"<div style=\"max-width: 600px; margin: 0 auto; border: 1px solid #cbd5e1; border-radius: 10px; padding: 20px;\">"
        f"<h2 style=\"margin-top: 0; color: {'#dc2626' if severity == 'HIGH' else '#d97706'};\">"
        f"SkyArt Security &amp; Policy Alert [{html.escape(severity)}]</h2>"
        f"<p><strong>Category:</strong> {html.escape(str(category))}<br>"
        f"<strong>Summary:</strong> {html.escape(safe_summary)}</p>"
        f"<table style=\"width: 100%; border-collapse: collapse; font-size: 14px;\">"
        f"<tr><td style=\"padding: 4px 8px; font-weight: bold;\">Timestamp</td><td>{html.escape(timestamp_str)}</td></tr>"
        f"<tr><td style=\"padding: 4px 8px; font-weight: bold;\">IP Address</td><td>{html.escape(str(resolved_ip or '-'))}</td></tr>"
        f"<tr><td style=\"padding: 4px 8px; font-weight: bold;\">User</td><td>{html.escape(str(actor_label))}</td></tr>"
        f"<tr><td style=\"padding: 4px 8px; font-weight: bold;\">Endpoint</td><td>{html.escape(str(resolved_endpoint or '-'))}</td></tr>"
        f"</table>"
        f"<pre style=\"background: #f8fafc; padding: 10px; border-radius: 6px; overflow-x: auto;\">{html.escape(details_pretty)}</pre>"
        f"</div></body></html>"
    )

    alert_id = alert_rec.id if alert_rec is not None else None

    if app.config.get("ALERT_SYNC_EMAIL", False):
        sent_ok, _ = send_email_via_smtp(recipient, subject, text_body, html_body)
        if alert_rec is not None:
            try:
                alert_rec.email_sent = bool(sent_ok)
                db.session.commit()
            except Exception:
                db.session.rollback()
    else:
        def _async_dispatch(aid):
            sent_ok, _ = send_email_via_smtp(recipient, subject, text_body, html_body)
            if aid is not None and sent_ok:
                try:
                    with app.app_context():
                        rec = db.session.get(SkyArtAlert, aid)
                        if rec:
                            rec.email_sent = True
                            db.session.commit()
                except Exception:
                    pass

        t = threading.Thread(target=_async_dispatch, args=(alert_id,), daemon=True)
        t.start()

    return alert_rec


def send_password_verification_code_email(recipient_email, code, pilot_name=None):
    """Send a 6-digit verification code email for password update or recovery."""
    greeting = f"Hello {pilot_name}," if pilot_name else "Hello Pilot,"
    subject = f"SkyArt Security Code: {code}"

    text_content = f"""SkyArt Flight Planner - Password Verification Code

{greeting}

A request was received to update or reset your SkyArt account password. Use the verification code below to authorize this change:

Verification Code: {code}

This code will expire in 15 minutes.
If you did not request this change, you can safely ignore this email. Your current password remains secure.

SkyArt GPS Flight Art & ForeFlight Flight Plan Generator
https://skyart.n890gf.com
"""

    html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; color: #1e293b; padding: 24px; margin: 0; }}
    .card {{ max-width: 500px; margin: 0 auto; background: #ffffff; border-radius: 12px; border: 1px solid #e2e8f0; padding: 32px; box-shadow: 0 4px 12px rgba(0,0,0,0.05); }}
    .header {{ text-align: center; margin-bottom: 24px; }}
    .logo {{ font-size: 22px; font-weight: bold; color: #0284c7; }}
    .code-box {{ background: #f1f5f9; border: 2px dashed #0284c7; border-radius: 8px; font-size: 34px; font-weight: bold; letter-spacing: 8px; text-align: center; padding: 18px; margin: 24px 0; font-family: monospace; color: #0f172a; }}
    .footer {{ font-size: 12px; color: #64748b; margin-top: 24px; text-align: center; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="header">
      <div class="logo">✈️ SkyArt Flight Planner</div>
      <h2 style="margin: 8px 0 0 0; font-size: 19px; color: #0f172a;">Password Verification Code</h2>
    </div>
    <p>{greeting}</p>
    <p>A request was received to update or reset your SkyArt account password. Use the verification code below to authorize this change:</p>
    <div class="code-box">{code}</div>
    <p style="font-size: 14px; color: #475569; line-height: 1.5;">
      ⏱️ This code will expire in <strong>15 minutes</strong>.<br>
      🔒 If you did not request this change, you can safely ignore this email. Your current password remains secure.
    </p>
    <div class="footer">
      SkyArt GPS Flight Art &amp; ForeFlight Flight Plan Generator<br>
      <a href="https://skyart.n890gf.com" style="color: #0284c7; text-decoration: none;">skyart.n890gf.com</a>
    </div>
  </div>
</body>
</html>"""

    return send_email_via_smtp(recipient_email, subject, text_content, html_content)


@app.route("/api/auth/password-reset/request", methods=["POST"])
def api_auth_password_reset_request():
    """Request a 6-digit email verification code for password change or recovery."""
    client_ip = get_client_ip()
    if is_rate_limited("pwd_reset_req", client_ip, max_requests=10, window_seconds=900):
        record_security_alert(
            "auth_rate_limit",
            "Rate limit exceeded on pwd_reset_req endpoint",
            severity="MEDIUM",
            ip_address=client_ip,
        )
        return jsonify({
            "status": "error",
            "message": "Too many requests. Please wait a few minutes before requesting another code."
        }), 429

    data = request.get_json(silent=True) or {}
    req_email = (data.get("email") or "").strip().lower()

    # If logged in and email not specified, use current user
    user = getattr(request, "_current_user", None) or get_current_user()
    if user and not req_email:
        req_email = user.email.lower()

    if not req_email:
        return jsonify({"status": "error", "message": "Email address is required."}), 400

    target_user = SkyArtUser.query.filter_by(email=req_email).first()

    debug_code = None
    if target_user:
        # Invalidate any existing active tokens for this user
        SkyArtPasswordResetToken.query.filter_by(user_id=target_user.id, used=False).update({"used": True})

        # Generate cryptographically secure 6-digit code
        raw_code = f"{secrets.randbelow(900000) + 100000:06d}"
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=15)

        token = SkyArtPasswordResetToken(
            user_id=target_user.id,
            expires_at=expires_at,
            ip_address=client_ip
        )
        token.set_code(raw_code)
        db.session.add(token)
        db.session.commit()

        # Send email
        sent, err_msg = send_password_verification_code_email(
            target_user.email, raw_code, pilot_name=target_user.pilot_name
        )
        app.logger.info(
            f"[AUTH] Password verification code dispatched for {target_user.email} from IP: {client_ip} (Email status: {sent})"
        )

        if app.config.get("TESTING") or os.environ.get("SKYART_DEV_EXPOSE_OTP") == "1":
            debug_code = raw_code
    else:
        app.logger.info(
            f"[AUTH] Password verification code requested for non-existent email '{req_email}' from IP: {client_ip}"
        )

    resp = {
        "status": "success",
        "message": "If an account matches that email, a 6-digit verification code has been sent."
    }
    if debug_code:
        resp["debug_code"] = debug_code
    return jsonify(resp)


@app.route("/api/auth/password-reset/verify", methods=["POST"])
def api_auth_password_reset_verify():
    """Verify 6-digit email code and update password."""
    client_ip = get_client_ip()
    if is_rate_limited("pwd_reset_verify", client_ip, max_requests=15, window_seconds=900):
        record_security_alert(
            "auth_rate_limit",
            "Rate limit exceeded on pwd_reset_verify endpoint",
            severity="MEDIUM",
            ip_address=client_ip,
        )
        return jsonify({
            "status": "error",
            "message": "Too many attempts. Please wait a few minutes before trying again."
        }), 429

    data = request.get_json(silent=True) or {}
    raw_code = str(data.get("code") or "").strip()
    new_password = str(data.get("new_password") or "")
    current_password = str(data.get("current_password") or "")
    req_email = (data.get("email") or "").strip().lower()

    if not raw_code:
        return jsonify({"status": "error", "message": "Verification code is required."}), 400

    # Validate new password strength against all 5 rules
    is_valid_pw, pw_err = validate_password_strength(new_password)
    if not is_valid_pw:
        return jsonify({"status": "error", "message": pw_err}), 400

    user = getattr(request, "_current_user", None) or get_current_user()

    # If logged in: verify current password
    if user:
        if not current_password:
            return jsonify({"status": "error", "message": "Current password is required."}), 400
        if not user.check_password(current_password):
            app.logger.warning(
                f"[AUTH] Password change failed for {user.email}: incorrect current password from IP: {client_ip}"
            )
            return jsonify({"status": "error", "message": "Incorrect current password."}), 400
    else:
        # Not logged in: locate user by email
        if not req_email:
            return jsonify({"status": "error", "message": "Email address is required."}), 400
        user = SkyArtUser.query.filter_by(email=req_email).first()
        if not user:
            return jsonify({"status": "error", "message": "Invalid code or email address."}), 400

    # Look up latest unused token
    token = SkyArtPasswordResetToken.query.filter_by(
        user_id=user.id, used=False
    ).order_by(SkyArtPasswordResetToken.created_at.desc()).first()

    if not token or not token.is_valid():
        return jsonify({
            "status": "error",
            "message": "Verification code is invalid or has expired. Please request a new code."
        }), 400

    # Check brute-force attempts
    token.attempts += 1
    if not token.check_code(raw_code):
        db.session.commit()
        remaining = max(0, 5 - token.attempts)
        app.logger.warning(
            f"[AUTH] Invalid password code attempt for {user.email} from IP: {client_ip} ({remaining} attempts remaining)"
        )
        if remaining == 0:
            token.used = True
            db.session.commit()
            record_security_alert(
                "otp_brute_force",
                f"Password reset OTP invalidated after 5 failed attempts for {user.email}",
                severity="HIGH",
                ip_address=client_ip,
                user=user,
            )
            return jsonify({
                "status": "error",
                "message": "Too many incorrect attempts. This code has been invalidated. Please request a new code."
            }), 400
        return jsonify({
            "status": "error",
            "message": f"Incorrect verification code ({remaining} attempts remaining)."
        }), 400

    # Success: update password and invalidate token
    try:
        user.set_password(new_password)
        token.used = True
        user.last_login_at = datetime.now(timezone.utc)
        session["user_id"] = user.id
        request._current_user = user
        request._skyart_user_id = user.id
        db.session.commit()

        app.logger.info(
            f"[AUTH] Password successfully updated for {user.email} from IP: {client_ip}"
        )
        return jsonify({
            "status": "success",
            "message": "Your password has been changed successfully.",
            "user": user.to_dict()
        })
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"[AUTH] Password update error for {user.email}: {e}")
        return jsonify({"status": "error", "message": "Could not update password. Please try again."}), 500


@app.route("/api/user/profile", methods=["GET", "POST", "PUT"])
def api_user_profile():
    """Retrieve or update optional pilot profile information."""
    user = getattr(request, "_current_user", None) or get_current_user()
    if not user:
        return jsonify({"status": "error", "message": "Authentication required."}), 401

    if request.method == "GET":
        return jsonify({"status": "success", "profile": user.to_dict()})

    data = request.get_json(silent=True) or {}
    pilot_name = (data.get("pilotName") or "").strip()[:120]
    tail_number = (data.get("tailNumber") or "").strip().upper()[:32]
    home_airport = (data.get("homeAirport") or "").strip().upper()[:20]
    aircraft_type = (data.get("aircraftType") or "").strip()[:64]

    try:
        user.pilot_name = pilot_name or None
        user.tail_number = tail_number or None
        user.home_airport = home_airport or None
        user.aircraft_type = aircraft_type or None

        # Synchronize Home Airport record if home_airport is specified
        if home_airport:
            airports = get_airports_summary_list()
            matched_ap = None
            for ap in airports:
                if (
                    (ap.get("icao") or "").upper() == home_airport
                    or (ap.get("iata") or "").upper() == home_airport
                    or (ap.get("faa") or "").upper() == home_airport
                ):
                    matched_ap = ap
                    break
            if matched_ap:
                home_rec = db.session.get(SkyArtHomeAirport, user.id)
                if not home_rec:
                    home_rec = SkyArtHomeAirport(user_id=user.id)
                    db.session.add(home_rec)
                home_rec.icao = (matched_ap.get("icao") or matched_ap.get("faa") or home_airport).upper()
                home_rec.name = matched_ap.get("name") or home_airport
                home_rec.lat = float(matched_ap.get("lat") or 0.0)
                home_rec.lon = float(matched_ap.get("lon") or 0.0)

        db.session.commit()
        app.logger.info(
            f"[PROFILE] Updated profile for user {user.email} (Tail: {user.tail_number}, Name: {user.pilot_name})"
        )
        suspicious_match = detect_suspicious_input(pilot_name, tail_number, aircraft_type)
        if suspicious_match:
            record_security_alert(
                "suspicious_input",
                f"Suspicious script/HTML pattern ({suspicious_match}) in Pilot Profile update",
                severity="MEDIUM",
                user=user,
                details={"matched": suspicious_match, "fields": ["pilotName", "tailNumber", "aircraftType"]},
            )
        return jsonify({
            "status": "success",
            "message": "Pilot profile updated successfully.",
            "user": user.to_dict(),
        })
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"[PROFILE] Failed to update profile for {user.email}: {e}")
        return jsonify({"status": "error", "message": "Failed to update profile."}), 500


@app.route("/api/sky_art/drawings/migrate", methods=["POST"])
@app.route("/api/flight_art/drawings/migrate", methods=["POST"])
def api_migrate_sky_art_drawings():
    """Migrate client-side localStorage or anonymous drawings into the user's account."""
    user = getattr(request, "_current_user", None) or get_current_user()
    if not user:
        return jsonify({"status": "error", "message": "Authentication required."}), 401

    data = request.get_json(silent=True) or {}
    local_drawings = data.get("drawings") or []
    if not isinstance(local_drawings, list):
        return jsonify({"status": "error", "message": "Invalid drawings payload."}), 400

    imported_count = 0
    client_ip = getattr(request, "_client_ip", None) or get_client_ip()

    try:
        for d in local_drawings:
            d_id = d.get("id")
            if not d_id:
                continue
            existing = db.session.get(SkyArtDrawing, d_id)
            if not existing:
                base_points = d.get("basePoints") or []
                if len(base_points) < 2:
                    continue
                new_d = SkyArtDrawing(
                    id=d_id,
                    user_id=user.id,
                    name=d.get("name") or "Imported Drawing",
                    ip_address=client_ip,
                    aspect_ratio=float(d.get("aspectRatio") or 1.0),
                    size_nm=float(d.get("sizeNM") or 12.0),
                    height_nm=float(d.get("heightNM") or 12.0),
                    lock_aspect=bool(d.get("lockAspect", True)),
                    route_reversed=bool(d.get("routeReversed", False)),
                    point_count=len(base_points),
                    base_points_json=json.dumps(base_points),
                    base_contours_json=json.dumps(d.get("baseContours")) if d.get("baseContours") else None
                )
                db.session.add(new_d)
                imported_count += 1
            elif not existing.user_id or existing.user_id != user.id:
                existing.user_id = user.id
                imported_count += 1

        db.session.commit()
        app.logger.info(f"[MIGRATION] Imported {imported_count} drawings for {user.email}")
        return jsonify({"status": "success", "importedCount": imported_count})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"[MIGRATION] Error migrating drawings: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/sky_art/drawings", methods=["GET"])
@app.route("/api/flight_art/drawings", methods=["GET"])
def api_get_sky_art_drawings():
    """Retrieve all saved Sky Art drawings for the current user instance."""
    try:
        user = getattr(request, "_current_user", None) or get_current_user()
        if not user:
            return jsonify({"status": "error", "message": "Authentication required. Please sign in."}), 401
        uid = user.id
        drawings = (
            SkyArtDrawing.query.filter_by(user_id=uid)
            .order_by(SkyArtDrawing.created_at.desc())
            .all()
        )
        return jsonify([d.to_dict() for d in drawings])
    except Exception as e:
        app.logger.error(f"Error fetching sky art drawings: {e}")
        return jsonify([]), 500


@app.route("/api/sky_art/drawings", methods=["POST"])
@app.route("/api/flight_art/drawings", methods=["POST"])
def api_save_sky_art_drawing():
    """Save or update a Sky Art drawing for the current user instance."""
    try:
        user = getattr(request, "_current_user", None) or get_current_user()
        if not user:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Authentication required. Please sign in.",
                    }
                ),
                401,
            )
        uid = user.id
        client_ip = getattr(request, "_client_ip", None) or get_client_ip()

        if is_rate_limited("save_drawing", f"{uid}:{client_ip}", max_requests=30, window_seconds=600):
            record_security_alert(
                "drawing_rate_limit",
                f"Drawing save rate limit exceeded (30 in 600s) for {user.email}",
                severity="MEDIUM",
                ip_address=client_ip,
                user=user,
            )
            return (
                jsonify({
                    "status": "error",
                    "message": "Too many drawing saves in a short period. Please wait a few minutes and try again.",
                }),
                429,
            )

        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            name = f"Drawing {datetime.now().strftime('%b %d, %H:%M')}"

        drawing_id = data.get("id")
        if not drawing_id:
            drawing_id = f"art_{int(time.time() * 1000)}"

        base_points = data.get("basePoints") or []
        if not base_points or len(base_points) < 2:
            return (
                jsonify({"status": "error", "message": "At least 2 points required"}),
                400,
            )

        if len(base_points) > 50000:
            record_security_alert(
                "oversized_drawing_payload",
                f"Drawing save exceeded 50,000 waypoint limit ({len(base_points)} points)",
                severity="MEDIUM",
                ip_address=client_ip,
                user=user,
                details={"pointCount": len(base_points), "drawingId": drawing_id},
            )
            return (
                jsonify({
                    "status": "error",
                    "message": "Drawing exceeds maximum allowed waypoint count (50,000).",
                }),
                400,
            )

        drawing = db.session.get(SkyArtDrawing, drawing_id)
        if not drawing:
            drawing = SkyArtDrawing(id=drawing_id, user_id=uid)
            db.session.add(drawing)
        elif drawing.user_id and drawing.user_id != uid:
            record_security_alert(
                "cross_user_tampering",
                f"User attempted to overwrite drawing '{drawing_id}' owned by user {drawing.user_id}",
                severity="HIGH",
                ip_address=client_ip,
                user=user,
                details={"targetDrawingId": drawing_id, "ownerUserId": drawing.user_id},
            )
            return jsonify({"status": "error", "message": "Unauthorized"}), 403

        drawing.name = name
        drawing.user_id = uid
        drawing.ip_address = client_ip
        drawing.aspect_ratio = float(data.get("aspectRatio") or 1.0)
        drawing.size_nm = float(data.get("sizeNM") or 12.0)
        drawing.height_nm = float(data.get("heightNM") or 12.0)
        drawing.lock_aspect = bool(data.get("lockAspect", True))
        drawing.route_reversed = bool(data.get("routeReversed", False))
        drawing.point_count = len(base_points)
        drawing.base_points_json = json.dumps(base_points)
        base_contours = data.get("baseContours")
        if base_contours and isinstance(base_contours, list):
            drawing.base_contours_json = json.dumps(base_contours)
        else:
            drawing.base_contours_json = None

        db.session.commit()
        suspicious_match = detect_suspicious_input(name)
        if suspicious_match:
            record_security_alert(
                "suspicious_input",
                f"Suspicious script/HTML pattern ({suspicious_match}) in saved drawing name",
                severity="MEDIUM",
                ip_address=client_ip,
                user=user,
                details={"matched": suspicious_match, "drawingId": drawing.id, "name": name[:120]},
            )
        # Server-side logging of saved art name associated with client IP address and user
        user_info = f"{user.email} (Tail: {user.tail_number or '-'})" if user else uid
        app.logger.info(
            f'[SAVED ART] IP: {client_ip} | User: {user_info} | Art Name: "{drawing.name}" | ID: {drawing.id} | Points: {drawing.point_count} | Size: {drawing.size_nm}NM'
        )
        return jsonify({"status": "success", "drawing": drawing.to_dict()})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error saving sky art drawing: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/sky_art/drawings/<drawing_id>", methods=["DELETE", "POST"])
@app.route("/api/flight_art/drawings/<drawing_id>", methods=["DELETE", "POST"])
def api_delete_sky_art_drawing(drawing_id):
    """Delete a saved Sky Art drawing for the current authenticated user."""
    try:
        user = getattr(request, "_current_user", None) or get_current_user()
        if not user:
            return jsonify({"status": "error", "message": "Authentication required."}), 401
        uid = user.id
        drawing = db.session.get(SkyArtDrawing, drawing_id)
        if drawing:
            client_ip = getattr(request, "_client_ip", None) or get_client_ip()
            if drawing.user_id and drawing.user_id != uid:
                record_security_alert(
                    "cross_user_tampering",
                    f"User attempted to delete drawing '{drawing_id}' owned by user {drawing.user_id}",
                    severity="HIGH",
                    ip_address=client_ip,
                    user=user,
                    details={"targetDrawingId": drawing_id, "ownerUserId": drawing.user_id},
                )
                return jsonify({"status": "error", "message": "Unauthorized"}), 403
            art_name = drawing.name
            db.session.delete(drawing)
            db.session.commit()
            user_info = user.email if user else uid
            app.logger.info(
                f'[DELETED ART] IP: {client_ip} | User: {user_info} | Art Name: "{art_name}" | ID: {drawing_id}'
            )
            return jsonify({"status": "success"})
        return jsonify({"status": "not_found"}), 404
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error deleting sky art drawing {drawing_id}: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/sky_art/home_airport", methods=["GET"])
@app.route("/api/flight_art/home_airport", methods=["GET"])
def api_get_home_airport():
    """Retrieve the configured Home Airport for the current user."""
    try:
        user = getattr(request, "_current_user", None) or get_current_user()
        uid = user.id if user else getattr(request, "_skyart_user_id", None)
        if not uid:
            return jsonify({"status": "not_found", "airport": None})
        record = db.session.get(SkyArtHomeAirport, uid)
        if record:
            return jsonify({"status": "success", "airport": record.to_dict()})
        return jsonify({"status": "not_found", "airport": None})
    except Exception as e:
        app.logger.error(f"Error fetching home airport: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/sky_art/home_airport", methods=["POST"])
@app.route("/api/flight_art/home_airport", methods=["POST"])
def api_save_home_airport():
    """Save or update the configured Home Airport for the current user."""
    try:
        user = getattr(request, "_current_user", None) or get_current_user()
        uid = user.id if user else getattr(request, "_skyart_user_id", None)
        if not uid:
            return jsonify({"status": "error", "message": "Missing user instance"}), 400

        data = request.get_json(silent=True) or {}
        icao = (data.get("icao") or data.get("faa") or "").strip().upper()
        name = (data.get("name") or icao).strip()
        lat = data.get("lat")
        lon = data.get("lon")

        if not icao or lat is None or lon is None:
            return (
                jsonify(
                    {"status": "error", "message": "Missing required airport fields"}
                ),
                400,
            )

        lat = float(lat)
        lon = float(lon)

        record = db.session.get(SkyArtHomeAirport, uid)
        if record:
            record.icao = icao
            record.name = name
            record.lat = lat
            record.lon = lon
            record.updated_at = datetime.now(timezone.utc)
        else:
            record = SkyArtHomeAirport(
                user_id=uid,
                icao=icao,
                name=name,
                lat=lat,
                lon=lon,
                updated_at=datetime.now(timezone.utc),
            )
            db.session.add(record)

        if user and hasattr(user, "home_airport"):
            user.home_airport = icao

        db.session.commit()
        client_ip = getattr(request, "_client_ip", None) or get_client_ip()
        user_info = user.email if user else uid
        app.logger.info(
            f'[HOME AIRPORT] IP: {client_ip} | User: {user_info} | Configured Default Home: {icao} - {name}'
        )
        return jsonify({"status": "success", "airport": record.to_dict()})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error saving home airport: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/sky_art/export_fpl", methods=["POST"])
@app.route("/api/flight_art/export_fpl", methods=["POST"])
def api_sky_art_export_fpl():
    """Generates a downloadable ForeFlight/Garmin XML Flight Plan (.fpl)."""
    try:
        data = request.get_json(silent=True) or {}
        waypoints = data.get("waypoints", [])
        route_name = data.get("route_name", "SKY_ART")

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        xml_lines = [
            '<?xml version="1.0" encoding="utf-8"?>',
            '<flight-plan xmlns="http://www8.garmin.com/xmlschemas/FlightPlan/v1">',
            f"  <created>{now_iso}</created>",
            "  <waypoint-table>",
        ]

        for wp in waypoints:
            w_id = wp.get("id", "WP")
            w_type = wp.get("type", "USER WAYPOINT")
            c_code = "US" if wp.get("isAirport") else ""
            lat = f"{float(wp.get('lat', 0.0)):.6f}"
            lon = f"{float(wp.get('lon', 0.0)):.6f}"
            comment = wp.get("name", w_id)
            xml_lines.extend(
                [
                    "    <waypoint>",
                    f"      <identifier>{w_id}</identifier>",
                    f"      <type>{w_type}</type>",
                    f"      <country-code>{c_code}</country-code>",
                    f"      <lat>{lat}</lat>",
                    f"      <lon>{lon}</lon>",
                    f"      <comment>{comment}</comment>",
                    "    </waypoint>",
                ]
            )

        xml_lines.extend(
            [
                "  </waypoint-table>",
                "  <route>",
                f"    <route-name>{route_name}</route-name>",
                "    <flight-plan-index>1</flight-plan-index>",
            ]
        )

        for wp in waypoints:
            w_id = wp.get("id", "WP")
            w_type = wp.get("type", "USER WAYPOINT")
            xml_lines.extend(
                [
                    "    <route-point>",
                    f"      <waypoint-identifier>{w_id}</waypoint-identifier>",
                    f"      <waypoint-type>{w_type}</waypoint-type>",
                ]
            )
            if wp.get("isAirport"):
                xml_lines.append("      <country-code>US</country-code>")
            xml_lines.append("    </route-point>")

        xml_lines.extend(["  </route>", "</flight-plan>"])
        xml_content = "\n".join(xml_lines)

        client_ip = getattr(request, "_client_ip", None) or get_client_ip()
        user = getattr(request, "_current_user", None) or get_current_user()
        user_info = user.email if user else (getattr(request, "_skyart_user_id", None) or "Anonymous")
        app.logger.info(
            f'[EXPORT] IP: {client_ip} | User: {user_info} | Exported ForeFlight .fpl: "{route_name}" ({len(waypoints)} waypoints)'
        )

        resp = make_response(xml_content)
        resp.headers["Content-Type"] = "application/xml"
        resp.headers["Content-Disposition"] = f"attachment; filename={route_name}.fpl"
        return resp
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/sky_art/export_gpx", methods=["POST"])
@app.route("/api/flight_art/export_gpx", methods=["POST"])
def api_sky_art_export_gpx():
    """Generates a downloadable GPX flight plan."""
    try:
        data = request.get_json(silent=True) or {}
        waypoints = data.get("waypoints", [])
        route_name = data.get("route_name", "Sky Art")

        xml_lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<gpx version="1.1" creator="Sky Art Planner" xmlns="http://www.topografix.com/GPX/1/1">',
            f"  <metadata><name>{route_name}</name></metadata>",
            "  <rte>",
            f"    <name>{route_name}</name>",
        ]

        for wp in waypoints:
            lat = f"{float(wp.get('lat', 0.0)):.6f}"
            lon = f"{float(wp.get('lon', 0.0)):.6f}"
            w_id = wp.get("id", "WP")
            w_name = wp.get("name", w_id)
            xml_lines.extend(
                [
                    f'    <rtept lat="{lat}" lon="{lon}">',
                    f"      <name>{w_id}</name>",
                    f"      <desc>{w_name}</desc>",
                    "    </rtept>",
                ]
            )

        xml_lines.extend(["  </rte>", "</gpx>"])
        xml_content = "\n".join(xml_lines)

        client_ip = getattr(request, "_client_ip", None) or get_client_ip()
        user = getattr(request, "_current_user", None) or get_current_user()
        user_info = user.email if user else (getattr(request, "_skyart_user_id", None) or "Anonymous")
        app.logger.info(
            f'[EXPORT] IP: {client_ip} | User: {user_info} | Exported GPX: "{route_name}" ({len(waypoints)} waypoints)'
        )

        resp = make_response(xml_content)
        resp.headers["Content-Type"] = "application/gpx+xml"
        resp.headers["Content-Disposition"] = f"attachment; filename={route_name}.gpx"
        return resp
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/sky_art/export_kml", methods=["POST"])
@app.route("/api/flight_art/export_kml", methods=["POST"])
def api_sky_art_export_kml():
    """Generates a downloadable KML flight plan path."""
    try:
        data = request.get_json(silent=True) or {}
        waypoints = data.get("waypoints", [])
        route_name = data.get("route_name", "Sky Art")

        xml_lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<kml xmlns="http://www.opengis.net/kml/2.2">',
            "  <Document>",
            f"    <name>{route_name}</name>",
            "    <Placemark>",
            f"      <name>{route_name} Path</name>",
            "      <LineString>",
            "        <tessellate>1</tessellate>",
            "        <coordinates>",
        ]

        for wp in waypoints:
            lat = f"{float(wp.get('lat', 0.0)):.6f}"
            lon = f"{float(wp.get('lon', 0.0)):.6f}"
            xml_lines.append(f"          {lon},{lat},0")

        xml_lines.extend(
            [
                "        </coordinates>",
                "      </LineString>",
                "    </Placemark>",
                "  </Document>",
                "</kml>",
            ]
        )
        xml_content = "\n".join(xml_lines)

        client_ip = getattr(request, "_client_ip", None) or get_client_ip()
        user = getattr(request, "_current_user", None) or get_current_user()
        user_info = user.email if user else (getattr(request, "_skyart_user_id", None) or "Anonymous")
        app.logger.info(
            f'[EXPORT] IP: {client_ip} | User: {user_info} | Exported KML: "{route_name}" ({len(waypoints)} waypoints)'
        )

        resp = make_response(xml_content)
        resp.headers["Content-Type"] = "application/vnd.google-earth.kml+xml"
        resp.headers["Content-Disposition"] = f"attachment; filename={route_name}.kml"
        return resp
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/sky_art/feedback", methods=["POST"])
def api_sky_art_feedback():
    """
    Submits user feedback, persists to database & server log,
    and sends an email to vans.rv7.pilot@gmail.com with subject 'SkyArt Feedback'.
    """
    try:
        client_ip = getattr(request, "_client_ip", None) or get_client_ip()
        uid = getattr(request, "_skyart_user_id", None)

        if is_rate_limited("feedback", client_ip, max_requests=5, window_seconds=900):
            record_security_alert(
                "feedback_rate_limit",
                "Feedback rate limit exceeded (5 in 900s)",
                severity="MEDIUM",
                ip_address=client_ip,
                user_id=uid,
            )
            return jsonify({"error": "Too many feedback submissions. Please wait a few minutes and try again."}), 429

        data = request.get_json(silent=True) or {}
        message = (data.get("message") or "").strip()
        if not message:
            return jsonify({"error": "Feedback message cannot be empty."}), 400

        sender_email = (data.get("email") or "").strip()
        if sender_email:
            email_regex = re.compile(r"^[^@\s]+@[^@\s]+\.[a-zA-Z0-9-]{2,}$")
            if "@" not in sender_email or not email_regex.match(sender_email):
                return jsonify({"error": "Please enter a valid email address with an '@' symbol (e.g. pilot@example.com) or leave it blank."}), 400

        sender_name = (data.get("name") or "").strip()
        category = (data.get("category") or "General").strip()
        subject = (data.get("subject") or "SkyArt Feedback").strip()
        if not subject:
            subject = "SkyArt Feedback"

        diagnostics = data.get("diagnostics")
        diag_json = json.dumps(diagnostics) if diagnostics else None

        feedback = SkyArtFeedback(
            user_id=uid,
            ip_address=client_ip,
            sender_name=sender_name or None,
            sender_email=sender_email or None,
            category=category,
            subject=subject,
            message=message,
            diagnostics_json=diag_json,
            email_status="pending",
        )
        db.session.add(feedback)
        db.session.commit()

        app.logger.info(
            f"[FEEDBACK] Received feedback from '{sender_name}' <{sender_email}> | Subject: '{subject}' | Category: {category} | IP: {client_ip} | Message: {message[:120]}"
        )

        if is_privacy_or_deletion_request(subject, message):
            record_security_alert(
                "privacy_data_request",
                f"Account/data privacy request received from '{sender_name or 'Anonymous'}' <{sender_email or 'no-email'}>",
                severity="HIGH",
                ip_address=client_ip,
                user_id=uid,
                details={
                    "senderName": sender_name,
                    "senderEmail": sender_email,
                    "subject": subject,
                    "messagePreview": message[:250],
                },
                cooldown_seconds=300,
            )

        suspicious_match = detect_suspicious_input(sender_name, subject, message)
        if suspicious_match:
            record_security_alert(
                "suspicious_input",
                f"Suspicious script/HTML pattern ({suspicious_match}) in feedback submission",
                severity="MEDIUM",
                ip_address=client_ip,
                user_id=uid,
                details={"matched": suspicious_match, "subject": subject[:120]},
            )

        recipient = "vans.rv7.pilot@gmail.com"
        email_sent = False
        email_error = None

        # Compose full plaintext email body
        body_lines = [
            "SkyArt Flight Art Generator - User Feedback",
            "=" * 50,
            f"Subject: {subject}",
            f"From: {sender_name or 'Anonymous'} ({sender_email or 'No email provided'})",
            f"Category: {category}",
            f"User ID: {uid or 'Unknown'}",
            f"Client IP: {client_ip}",
            f"Timestamp: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
            "",
            "Feedback Message:",
            "-" * 50,
            message,
            "-" * 50,
        ]
        if diagnostics and isinstance(diagnostics, dict):
            body_lines.extend([
                "",
                "Client & Flight Plan Diagnostics:",
                "-" * 50,
            ])
            for k, v in diagnostics.items():
                body_lines.append(f"  • {k}: {v}")

        email_full_text = "\n".join(body_lines)

        # Attempt sending email via configured SMTP (e.g. Gmail App Password or custom SMTP server)
        smtp_user = os.environ.get("SMTP_USER")
        smtp_pass = os.environ.get("SMTP_PASSWORD")
        smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
        smtp_port = int(os.environ.get("SMTP_PORT", 587))

        if smtp_user and smtp_pass:
            try:
                import smtplib
                from email.mime.text import MIMEText
                from email.mime.multipart import MIMEMultipart

                msg = MIMEMultipart()
                msg["From"] = smtp_user
                msg["To"] = recipient
                msg["Subject"] = subject
                if sender_email:
                    msg["Reply-To"] = sender_email

                msg.attach(MIMEText(email_full_text, "plain", "utf-8"))

                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                    server.starttls()
                    server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
                    email_sent = True
                    feedback.email_status = "sent_smtp"
                    db.session.commit()
                    app.logger.info(f"[FEEDBACK] Email successfully sent to {recipient} via SMTP")
            except Exception as e:
                email_error = str(e)
                feedback.email_status = f"failed_smtp: {str(e)[:60]}"
                db.session.commit()
                app.logger.error(f"[FEEDBACK] Failed to send email via SMTP: {e}")
        else:
            feedback.email_status = "saved_no_smtp"
            db.session.commit()

        # Build mailto URL for direct email client fallback
        mailto_body = f"From: {sender_name or 'Pilot'} ({sender_email or 'no email'})\nCategory: {category}\n\n{message}"
        if diagnostics and isinstance(diagnostics, dict):
            diag_summary = ", ".join(f"{k}={v}" for k, v in list(diagnostics.items())[:6])
            mailto_body += f"\n\n[Diagnostics: {diag_summary}]"

        mailto_query = urllib.parse.urlencode({
            "subject": subject,
            "body": mailto_body
        }, quote_via=urllib.parse.quote)
        mailto_url = f"mailto:{recipient}?{mailto_query}"

        return jsonify({
            "success": True,
            "saved": True,
            "id": feedback.id,
            "email_sent": email_sent,
            "recipient": recipient,
            "subject": subject,
            "mailto_url": mailto_url,
            "error": email_error,
            "message": "Feedback received and saved successfully!"
        })
    except Exception as ex:
        app.logger.error(f"[FEEDBACK ERROR] {ex}", exc_info=True)
        return jsonify({"error": str(ex)}), 500


@app.route("/favicon.ico")
def favicon():
    """Serves the SkyArt vector favicon."""
    return app.send_static_file("favicon.svg")


@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    """Serves standard Apple iOS / Safari touch icon (180x180 PNG)."""
    return app.send_static_file("apple-touch-icon.png")


@app.route("/robots.txt")
def robots():
    """Serves standard search engine crawler rules."""
    return app.send_static_file("robots.txt")


@app.route("/health", methods=["GET", "HEAD"])
@app.route("/healthz", methods=["GET", "HEAD"])
def health_check():
    """Lightweight health check endpoint for Docker and uptime monitors."""
    return jsonify({"status": "ok"}), 200


from scripts.admin_insights import create_admin_insights_blueprint

app.register_blueprint(create_admin_insights_blueprint(db_path, LOG_FILE))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5005))
    debug = os.environ.get("FLASK_DEBUG", "True").lower() in ("true", "1", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug)
