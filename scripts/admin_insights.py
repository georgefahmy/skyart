"""Admin Insights v1 Blueprint for SkyArt.

Exposes structured logs, user tables, alert tables, and the SVG drawing gallery
for n890gf-home's Site Logs & Insights tab over loopback proxy authentication.
"""

from __future__ import annotations

from collections import defaultdict
import glob
import hmac
import importlib.util
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Optional

from flask import Blueprint, abort, jsonify, request

_ACCESS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*?\[ACCESS\] IP: (\S+) \| User: (.*?) \|"
)

_LOOPBACK_HEALTHCHECK_RE = re.compile(
    r"\[ACCESS\] IP: (?:127\.0\.0\.1|::1) \| User: Anonymous \(usr_[0-9a-f]+\) \| (?:GET|HEAD) / -> 200\b"
)

_LOG_FILTERS = {
    "access": re.compile(r"\[ACCESS\]"),
    "auth": re.compile(r"\[AUTH\]|\[PROFILE\]"),
    "activity": re.compile(
        r"\[SAVED ART\]|\[DELETED ART\]|\[HOME AIRPORT\]|\[EXPORT\]|\[FEEDBACK\]"
    ),
    "all": None,
}

VIEWS = [
    {
        "id": "access",
        "label": "Access Logs",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
    {
        "id": "auth",
        "label": "Auth & Profiles",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
    {
        "id": "activity",
        "label": "Activity",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
    {
        "id": "all",
        "label": "All Logs",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
    {
        "id": "users",
        "label": "Users",
        "type": "table",
        "detail_view": "user-detail",
        "detail_key": "email",
    },
    {
        "id": "gallery",
        "label": "SVG Gallery",
        "type": "html",
    },
    {
        "id": "alerts",
        "label": "Alerts",
        "type": "table",
    },
    {
        "id": "user-stats",
        "label": "User Stats",
        "type": "table",
    },
    {
        "id": "ips",
        "label": "IP Stats",
        "type": "table",
    },
]


def _get_proxy_secret() -> str:
    env_val = os.environ.get("PORTAL_PROXY_SECRET", "").strip()
    if env_val:
        return env_val
    candidates = [
        os.environ.get("PORTAL_PROXY_SECRET_FILE", "").strip(),
        "/app/.proxy_secret",
        "/app/hub/.proxy_secret",
    ]
    for raw_path in candidates:
        if raw_path and os.path.isfile(raw_path):
            try:
                val = Path(raw_path).read_text(encoding="utf-8").strip()
                if val:
                    return val
            except OSError:
                continue
    return ""


def _connect_ro(db_path: str) -> Optional[sqlite3.Connection]:
    if not db_path or not os.path.exists(db_path):
        return None
    abs_path = os.path.abspath(db_path)
    try:
        return sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        return sqlite3.connect(db_path, timeout=5.0)


def _read_log_lines(
    log_file: str,
    pattern: Optional[re.Pattern],
    q: str,
    limit: int,
    exclude_pattern: Optional[re.Pattern] = None,
) -> tuple[list[str], int]:
    if not log_file or not os.path.exists(log_file):
        return [], 0
    needle = q.strip().lower()
    matched: list[str] = []
    with open(log_file, "r", encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if pattern and not pattern.search(line):
                continue
            if exclude_pattern and exclude_pattern.search(line):
                continue
            if needle and needle not in line.lower():
                continue
            matched.append(line)
    return matched[-limit:], len(matched)


def _all_log_files(log_file: str) -> list[str]:
    if not log_file:
        return []
    return sorted(p for p in glob.glob(log_file + "*") if os.path.isfile(p))


def _load_gallery_module():
    mod_path = Path(__file__).with_name("export_art_gallery.py")
    spec = importlib.util.spec_from_file_location("skyart_export_gallery", str(mod_path))
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load export_art_gallery.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def create_admin_insights_blueprint(db_path: str, log_file: str) -> Blueprint:
    bp = Blueprint("admin_insights", __name__, url_prefix="/api/admin")

    @bp.before_request
    def _require_portal_admin():
        expected = _get_proxy_secret()
        provided = request.headers.get("X-Auth-Proxy-Secret", "")
        role = request.headers.get("X-Auth-User-Role", "")
        if not expected or not hmac.compare_digest(provided, expected) or role != "admin":
            abort(403)

    @bp.get("/views")
    def list_views():
        return jsonify({"views": VIEWS})

    @bp.get("/views/<view_id>")
    def get_view(view_id: str):
        lines = max(1, min(5000, request.args.get("lines", 100, type=int) or 100))
        q = (request.args.get("q") or "").strip()
        target = (request.args.get("target") or "").strip()

        if view_id in _LOG_FILTERS:
            exclude_pat = _LOOPBACK_HEALTHCHECK_RE if view_id == "access" else None
            tail, total = _read_log_lines(
                log_file, _LOG_FILTERS[view_id], q, lines, exclude_pattern=exclude_pat
            )
            return jsonify({"type": "logs", "lines": tail, "total": total})

        if view_id == "users":
            conn = _connect_ro(db_path)
            if conn is None:
                return jsonify({"type": "table", "columns": [], "rows": [], "summary": "Database not found"})
            try:
                cur = conn.cursor()
                cur.execute("PRAGMA table_info(sky_art_users)")
                cols = {r[1] for r in cur.fetchall()}
                if not cols:
                    return jsonify({"type": "table", "columns": [], "rows": [], "summary": "0 users"})
                pilot_col = "COALESCE(u.pilot_name, '')" if "pilot_name" in cols else "''"
                tail_col = "COALESCE(u.tail_number, '')" if "tail_number" in cols else "''"
                aircraft_col = "COALESCE(u.aircraft_type, '')" if "aircraft_type" in cols else "''"
                home_col = "COALESCE(u.home_airport, '')" if "home_airport" in cols else "''"
                cur.execute(
                    f"""
                    SELECT
                        u.email,
                        {pilot_col},
                        {tail_col},
                        {aircraft_col},
                        {home_col},
                        (SELECT COUNT(*) FROM sky_art_drawings d WHERE d.user_id = u.id) AS art_count,
                        COALESCE(u.last_login_at, u.created_at, '') AS last_active
                    FROM sky_art_users u
                    ORDER BY u.last_login_at DESC, u.created_at DESC
                    """
                )
                rows = []
                for email, pilot, tail_num, aircraft, home, art_count, last_active in cur.fetchall():
                    rows.append(
                        {
                            "email": email or "-",
                            "pilot_name": pilot or "-",
                            "tail_number": tail_num or "-",
                            "aircraft_type": aircraft or "-",
                            "home_airport": home or "-",
                            "art_count": int(art_count or 0),
                            "last_active": str(last_active or "")[:19].replace("T", " ") or "-",
                        }
                    )
                cur.execute("SELECT COUNT(*) FROM sky_art_drawings")
                total_art = int((cur.fetchone() or [0])[0] or 0)
            finally:
                conn.close()
            return jsonify(
                {
                    "type": "table",
                    "columns": [
                        {"key": "email", "label": "Email"},
                        {"key": "pilot_name", "label": "Pilot"},
                        {"key": "tail_number", "label": "Tail #"},
                        {"key": "aircraft_type", "label": "Aircraft"},
                        {"key": "home_airport", "label": "Home"},
                        {"key": "art_count", "label": "Drawings"},
                        {"key": "last_active", "label": "Last Active"},
                    ],
                    "rows": rows,
                    "summary": f"{len(rows)} user(s) · {total_art} drawing(s)",
                    "detail_view": "user-detail",
                    "detail_key": "email",
                }
            )

        if view_id == "user-detail":
            if not target:
                abort(400)
            conn = _connect_ro(db_path)
            if conn is None:
                return jsonify({"type": "report", "title": target, "sections": []})
            try:
                cur = conn.cursor()
                cur.execute("PRAGMA table_info(sky_art_users)")
                cols = {r[1] for r in cur.fetchall()}
                pilot_col = "COALESCE(pilot_name, '')" if "pilot_name" in cols else "''"
                tail_col = "COALESCE(tail_number, '')" if "tail_number" in cols else "''"
                aircraft_col = "COALESCE(aircraft_type, '')" if "aircraft_type" in cols else "''"
                home_col = "COALESCE(home_airport, '')" if "home_airport" in cols else "''"
                cur.execute(
                    f"""
                    SELECT id, email, {pilot_col}, {tail_col}, {aircraft_col}, {home_col}, created_at, last_login_at
                    FROM sky_art_users
                    WHERE id = ? OR LOWER(email) LIKE LOWER(?) OR LOWER(pilot_name) LIKE LOWER(?) OR LOWER(tail_number) LIKE LOWER(?)
                    LIMIT 1
                    """,
                    (target, f"%{target}%", f"%{target}%", f"%{target}%"),
                )
                row = cur.fetchone()
                if not row:
                    return jsonify(
                        {
                            "type": "report",
                            "title": f"User not found: {target}",
                            "sections": [{"title": "Status", "type": "text", "text": f"No user matching '{target}'."}],
                        }
                    )
                uid, email, pilot, tail_num, aircraft, home, created, last_login = row
                cur.execute(
                    """
                    SELECT name, point_count, size_nm, created_at
                    FROM sky_art_drawings
                    WHERE user_id = ?
                    ORDER BY created_at DESC
                    """,
                    (uid,),
                )
                drawings = [
                    {
                        "name": d_name or "Untitled",
                        "waypoints": int(d_pts or 0),
                        "size_nm": f"{d_sz} NM",
                        "created_at": str(d_cr or "")[:19].replace("T", " "),
                    }
                    for d_name, d_pts, d_sz, d_cr in cur.fetchall()
                ]
            finally:
                conn.close()

            search_terms = [str(t) for t in (uid, email, tail_num) if t and t != "-"]
            log_matches: list[str] = []
            if search_terms and os.path.exists(log_file):
                pat = re.compile("|".join(re.escape(t) for t in search_terms), re.IGNORECASE)
                with open(log_file, "r", encoding="utf-8", errors="ignore") as fh:
                    for ln in fh:
                        if pat.search(ln):
                            log_matches.append(ln.rstrip("\r\n"))

            return jsonify(
                {
                    "type": "report",
                    "title": f"Pilot: {pilot or email}",
                    "sections": [
                        {
                            "title": "Profile",
                            "type": "kv",
                            "items": [
                                {"label": "User ID", "value": uid},
                                {"label": "Email", "value": email},
                                {"label": "Pilot / Callsign", "value": pilot or "(not set)"},
                                {"label": "Tail #", "value": tail_num or "(not set)"},
                                {"label": "Aircraft", "value": aircraft or "(not set)"},
                                {"label": "Home Airport", "value": home or "(not set)"},
                                {"label": "Created", "value": str(created or "-")[:19].replace("T", " ")},
                                {"label": "Last Login", "value": str(last_login or "-")[:19].replace("T", " ")},
                            ],
                        },
                        {
                            "title": f"Saved Drawings ({len(drawings)})",
                            "type": "table",
                            "columns": [
                                {"key": "name", "label": "Drawing"},
                                {"key": "waypoints", "label": "Waypoints"},
                                {"key": "size_nm", "label": "Size"},
                                {"key": "created_at", "label": "Created"},
                            ],
                            "rows": drawings,
                        },
                        {
                            "title": "Recent Activity",
                            "type": "logs",
                            "lines": log_matches[-30:],
                        },
                    ],
                }
            )

        if view_id == "gallery":
            gallery_mod = _load_gallery_module()
            drawings = gallery_mod.fetch_drawings_from_db(
                db_path, user_filter=target or None
            ) if os.path.exists(db_path) else []
            html_output = gallery_mod.render_gallery_html(
                drawings,
                source_label="SkyArt Live DB",
                user_filter=target or None,
            )
            return jsonify({"type": "html", "html": html_output})

        if view_id == "alerts":
            sev_filter = (request.args.get("severity") or "").strip().upper()
            cat_filter = (request.args.get("category") or "").strip().lower()
            limit = max(1, min(500, request.args.get("limit", 100, type=int) or 100))
            conn = _connect_ro(db_path)
            if conn is None:
                return jsonify({"type": "table", "columns": [], "rows": [], "summary": "Database not found"})
            try:
                cur = conn.cursor()
                cur.execute("PRAGMA table_info(sky_art_alerts)")
                if not cur.fetchall():
                    return jsonify(
                        {
                            "type": "table",
                            "columns": [
                                {"key": "created_at", "label": "Timestamp"},
                                {"key": "severity", "label": "Severity"},
                                {"key": "category", "label": "Category"},
                                {"key": "ip_address", "label": "IP"},
                                {"key": "actor", "label": "User"},
                                {"key": "summary", "label": "Summary"},
                            ],
                            "rows": [],
                            "summary": "0 alerts",
                        }
                    )
                cur.execute(
                    """
                    SELECT created_at, severity, category, ip_address, user_email, user_id, email_sent, summary
                    FROM sky_art_alerts
                    ORDER BY created_at DESC, id DESC
                    """
                )
                rows = []
                for created_at, sev, cat, ip_addr, uemail, uid, email_sent, summary in cur.fetchall():
                    if sev_filter and str(sev or "").upper() != sev_filter:
                        continue
                    if cat_filter and cat_filter not in str(cat or "").lower():
                        continue
                    rows.append(
                        {
                            "created_at": str(created_at or "-")[:19].replace("T", " "),
                            "severity": str(sev or "-"),
                            "category": str(cat or "-"),
                            "ip_address": str(ip_addr or "-"),
                            "actor": str(uemail or uid or "Anonymous"),
                            "mail": "yes" if email_sent else "no",
                            "summary": str(summary or ""),
                        }
                    )
                    if len(rows) >= limit:
                        break
            finally:
                conn.close()
            return jsonify(
                {
                    "type": "table",
                    "columns": [
                        {"key": "created_at", "label": "Timestamp"},
                        {"key": "severity", "label": "Severity"},
                        {"key": "category", "label": "Category"},
                        {"key": "ip_address", "label": "IP"},
                        {"key": "actor", "label": "User"},
                        {"key": "mail", "label": "Mail"},
                        {"key": "summary", "label": "Summary"},
                    ],
                    "rows": rows,
                    "summary": f"{len(rows)} alert(s)",
                }
            )

        if view_id == "user-stats":
            user_requests: dict[str, int] = defaultdict(int)
            user_ips: dict[str, set[str]] = defaultdict(set)
            user_last_seen: dict[str, str] = {}
            for path in _all_log_files(log_file):
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    for ln in fh:
                        if _LOOPBACK_HEALTHCHECK_RE.search(ln):
                            continue
                        m = _ACCESS_RE.search(ln)
                        if not m:
                            continue
                        ts, ip_addr, user_lbl = m.groups()
                        user_requests[user_lbl] += 1
                        user_ips[user_lbl].add(ip_addr)
                        if user_lbl not in user_last_seen or ts > user_last_seen[user_lbl]:
                            user_last_seen[user_lbl] = ts
            rows = [
                {
                    "user": u,
                    "requests": cnt,
                    "unique_ips": len(user_ips[u]),
                    "last_seen": user_last_seen.get(u, "-"),
                }
                for u, cnt in sorted(user_requests.items(), key=lambda item: item[1], reverse=True)
            ]
            return jsonify(
                {
                    "type": "table",
                    "columns": [
                        {"key": "user", "label": "User / Pilot"},
                        {"key": "requests", "label": "Requests"},
                        {"key": "unique_ips", "label": "Unique IPs"},
                        {"key": "last_seen", "label": "Last Seen"},
                    ],
                    "rows": rows,
                    "summary": f"{len(rows)} user(s)/session(s) · {sum(user_requests.values())} requests",
                }
            )

        if view_id == "ips":
            ip_counts: dict[str, int] = defaultdict(int)
            for path in _all_log_files(log_file):
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    for ln in fh:
                        if _LOOPBACK_HEALTHCHECK_RE.search(ln):
                            continue
                        m = _ACCESS_RE.search(ln)
                        if not m:
                            continue
                        ip_counts[m.group(2)] += 1
            total = sum(ip_counts.values())
            rows = [
                {
                    "ip": ip_addr,
                    "requests": cnt,
                    "share": f"{(cnt * 100.0 / total):.1f}%" if total else "0.0%",
                }
                for ip_addr, cnt in sorted(ip_counts.items(), key=lambda item: item[1], reverse=True)
            ]
            return jsonify(
                {
                    "type": "table",
                    "columns": [
                        {"key": "ip", "label": "IP Address"},
                        {"key": "requests", "label": "Requests"},
                        {"key": "share", "label": "Share"},
                    ],
                    "rows": rows,
                    "summary": f"{len(rows)} unique IP(s) · {total} total requests",
                }
            )

        abort(404)

    return bp
