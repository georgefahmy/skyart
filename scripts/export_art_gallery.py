#!/usr/bin/env python3
"""
Generate a self-contained, offline HTML/SVG gallery of saved SkyArt drawings
from a local or remote SQLite database dump.

Uses Python standard library only so it can run anywhere without virtualenvs.
"""

import argparse
from datetime import datetime, timezone
import html
import json
import math
import os
import sqlite3
import subprocess
import sys


def _safe_json_loads(raw_value, default):
    if not raw_value:
        return default
    if isinstance(raw_value, (list, dict)):
        return raw_value
    try:
        parsed = json.loads(raw_value)
        return parsed if parsed is not None else default
    except Exception:
        return default


def _normalize_points(raw_pts):
    if not isinstance(raw_pts, list):
        return []
    cleaned = []
    for p in raw_pts:
        if not isinstance(p, dict):
            continue
        if "x" in p and "y" in p:
            try:
                cleaned.append({"x": float(p["x"]), "y": float(p["y"])})
            except (TypeError, ValueError):
                continue
        elif "lat" in p and "lon" in p:
            try:
                cleaned.append({"lat": float(p["lat"]), "lon": float(p["lon"])})
            except (TypeError, ValueError):
                continue
    return cleaned


def _normalize_contours(raw_contours):
    if not isinstance(raw_contours, list):
        return None
    cleaned_contours = []
    for c in raw_contours:
        pts = _normalize_points(c)
        if pts:
            cleaned_contours.append(pts)
    return cleaned_contours if cleaned_contours else None


def normalize_drawing_record(record):
    """Normalize a raw dict row into a consistent gallery drawing object."""
    base_points = _normalize_points(
        _safe_json_loads(record.get("basePoints") or record.get("base_points_json"), [])
    )
    base_contours = _normalize_contours(
        _safe_json_loads(
            record.get("baseContours") or record.get("base_contours_json"), None
        )
    )
    size_nm = float(record.get("sizeNM") or record.get("size_nm") or 12.0)
    aspect_ratio = float(record.get("aspectRatio") or record.get("aspect_ratio") or 1.0)
    raw_height = record.get("heightNM") if "heightNM" in record else record.get("height_nm")
    height_nm = float(raw_height) if raw_height is not None else (size_nm * aspect_ratio)

    point_count = record.get("pointCount")
    if point_count is None:
        point_count = record.get("point_count")
    if not point_count:
        point_count = len(base_points)

    return {
        "id": str(record.get("id") or ""),
        "name": str(record.get("name") or "Untitled Drawing"),
        "userId": str(record.get("userId") or record.get("user_id") or ""),
        "email": str(record.get("email") or ""),
        "pilotName": str(record.get("pilotName") or record.get("pilot_name") or ""),
        "tailNumber": str(record.get("tailNumber") or record.get("tail_number") or ""),
        "aircraftType": str(record.get("aircraftType") or record.get("aircraft_type") or ""),
        "homeAirport": str(record.get("homeAirport") or record.get("home_airport") or ""),
        "ipAddress": str(record.get("ipAddress") or record.get("ip_address") or ""),
        "createdAt": str(record.get("createdAt") or record.get("created_at") or ""),
        "sizeNM": round(size_nm, 2),
        "heightNM": round(height_nm, 2),
        "aspectRatio": round(aspect_ratio, 3),
        "lockAspect": bool(
            record["lockAspect"]
            if "lockAspect" in record and record["lockAspect"] is not None
            else (record.get("lock_aspect") if record.get("lock_aspect") is not None else True)
        ),
        "routeReversed": bool(
            record["routeReversed"]
            if "routeReversed" in record
            else record.get("route_reversed", False)
        ),
        "pointCount": int(point_count or 0),
        "basePoints": base_points,
        "baseContours": base_contours,
    }


def filter_drawings(drawings, user_filter=None):
    """Filter drawings case-insensitively across user ID, email, pilot name, and tail#."""
    if not user_filter or not str(user_filter).strip():
        return list(drawings)
    needle = str(user_filter).strip().lower()
    matched = []
    for d in drawings:
        haystack = " ".join(
            [
                str(d.get("userId") or ""),
                str(d.get("email") or ""),
                str(d.get("pilotName") or ""),
                str(d.get("tailNumber") or ""),
            ]
        ).lower()
        if needle in haystack:
            matched.append(d)
    return matched


def fetch_drawings_from_db(db_path, user_filter=None):
    """Fetch all saved SkyArt drawings joined with user profile metadata from SQLite."""
    if not db_path or not os.path.exists(db_path):
        raise FileNotFoundError(f"SQLite database not found at: {db_path}")

    abs_path = os.path.abspath(db_path)
    try:
        conn = sqlite3.connect(f"file:{abs_path}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        conn = sqlite3.connect(db_path)

    try:
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(sky_art_drawings)")
        draw_cols = {row[1] for row in cur.fetchall()}
        if not draw_cols:
            return []

        cur.execute("PRAGMA table_info(sky_art_users)")
        user_cols = {row[1] for row in cur.fetchall()}

        def dcol(name, default_sql="NULL"):
            return f"d.{name}" if name in draw_cols else f"{default_sql} AS {name}"

        def ucol(name):
            return f"COALESCE(u.{name}, '')" if (user_cols and name in user_cols) else f"'' AS {name}"

        if user_cols:
            query = f"""
                SELECT
                    {dcol("id", "''")},
                    {dcol("user_id", "''")},
                    {dcol("name", "'Untitled'")},
                    {dcol("ip_address", "''")},
                    {dcol("created_at", "''")},
                    {dcol("aspect_ratio", "1.0")},
                    {dcol("size_nm", "12.0")},
                    {dcol("height_nm", "NULL")},
                    {dcol("lock_aspect", "1")},
                    {dcol("route_reversed", "0")},
                    {dcol("point_count", "0")},
                    {dcol("base_points_json", "'[]'")},
                    {dcol("base_contours_json", "NULL")},
                    {ucol("email")},
                    {ucol("pilot_name")},
                    {ucol("tail_number")},
                    {ucol("aircraft_type")},
                    {ucol("home_airport")}
                FROM sky_art_drawings d
                LEFT JOIN sky_art_users u ON d.user_id = u.id
                ORDER BY d.created_at DESC
            """
        else:
            query = f"""
                SELECT
                    {dcol("id", "''")},
                    {dcol("user_id", "''")},
                    {dcol("name", "'Untitled'")},
                    {dcol("ip_address", "''")},
                    {dcol("created_at", "''")},
                    {dcol("aspect_ratio", "1.0")},
                    {dcol("size_nm", "12.0")},
                    {dcol("height_nm", "NULL")},
                    {dcol("lock_aspect", "1")},
                    {dcol("route_reversed", "0")},
                    {dcol("point_count", "0")},
                    {dcol("base_points_json", "'[]'")},
                    {dcol("base_contours_json", "NULL")},
                    '' AS email,
                    '' AS pilot_name,
                    '' AS tail_number,
                    '' AS aircraft_type,
                    '' AS home_airport
                FROM sky_art_drawings d
                ORDER BY d.created_at DESC
            """

        cur.execute(query)
        rows = cur.fetchall()
        results = []
        for row in rows:
            raw_record = {
                "id": row[0],
                "user_id": row[1],
                "name": row[2],
                "ip_address": row[3],
                "created_at": row[4],
                "aspect_ratio": row[5],
                "size_nm": row[6],
                "height_nm": row[7],
                "lock_aspect": row[8],
                "route_reversed": row[9],
                "point_count": row[10],
                "base_points_json": row[11],
                "base_contours_json": row[12],
                "email": row[13],
                "pilot_name": row[14],
                "tail_number": row[15],
                "aircraft_type": row[16],
                "home_airport": row[17],
            }
            results.append(normalize_drawing_record(raw_record))

        return filter_drawings(results, user_filter=user_filter)
    finally:
        conn.close()


def project_points_for_svg(
    points,
    size_nm=12.0,
    height_nm=None,
    aspect_ratio=1.0,
    reversed_route=False,
):
    """
    Project SkyArt points ({x, y} normalized or legacy {lat, lon}) into Cartesian
    pre-fit SVG coordinates where +x is East/right and +y is South/down (North is up).
    """
    if not points:
        return []

    has_xy = any(isinstance(p, dict) and "x" in p and "y" in p for p in points)
    projected = []

    if has_xy:
        w = float(size_nm or 12.0)
        if w <= 0:
            w = 12.0
        ar = float(aspect_ratio or 1.0)
        if ar <= 0:
            ar = 1.0
        h = float(height_nm) if (height_nm is not None and float(height_nm) > 0) else (w * ar)
        for p in points:
            if not isinstance(p, dict) or "x" not in p or "y" not in p:
                continue
            try:
                sx = float(p["x"]) * w
                sy = -float(p["y"]) * h
                projected.append((sx, sy))
            except (TypeError, ValueError):
                continue
    else:
        lat_pts = [
            p for p in points if isinstance(p, dict) and "lat" in p and "lon" in p
        ]
        if not lat_pts:
            return []
        try:
            avg_lat = sum(float(p["lat"]) for p in lat_pts) / len(lat_pts)
        except (TypeError, ValueError):
            avg_lat = 0.0
        cos_lat = max(math.cos(math.radians(avg_lat)), 0.05)
        for p in lat_pts:
            try:
                sx = float(p["lon"]) * cos_lat
                sy = -float(p["lat"])
                projected.append((sx, sy))
            except (TypeError, ValueError):
                continue

    if reversed_route and len(projected) > 1:
        projected.reverse()

    return projected


def build_svg_geometry(drawing, width=320.0, height=220.0, pad=18.0):
    """
    Compute scaled and centered SVG viewBox polyline coordinates for a drawing
    and its optional separate contours while preserving aspect ratio.
    """
    size_nm = drawing.get("sizeNM", 12.0)
    height_nm = drawing.get("heightNM")
    aspect_ratio = drawing.get("aspectRatio", 1.0)
    reversed_route = bool(drawing.get("routeReversed", False))

    route_src = project_points_for_svg(
        drawing.get("basePoints") or [],
        size_nm=size_nm,
        height_nm=height_nm,
        aspect_ratio=aspect_ratio,
        reversed_route=reversed_route,
    )

    contours_src = []
    raw_contours = drawing.get("baseContours") or []
    if isinstance(raw_contours, list):
        iter_contours = list(reversed(raw_contours)) if reversed_route else raw_contours
        for c in iter_contours:
            c_pts = project_points_for_svg(
                c,
                size_nm=size_nm,
                height_nm=height_nm,
                aspect_ratio=aspect_ratio,
                reversed_route=reversed_route,
            )
            if c_pts:
                contours_src.append(c_pts)

    all_pts = list(route_src)
    for c_pts in contours_src:
        all_pts.extend(c_pts)

    view_box = f"0 0 {int(width)} {int(height)}"
    if not all_pts:
        return {"viewBox": view_box, "route": [], "contours": []}

    xs = [pt[0] for pt in all_pts]
    ys = [pt[1] for pt in all_pts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max_x - min_x
    span_y = max_y - min_y

    cx_src = (min_x + max_x) / 2.0
    cy_src = (min_y + max_y) / 2.0
    cx_dst = width / 2.0
    cy_dst = height / 2.0

    if span_x < 1e-9 and span_y < 1e-9:
        def map_pt(_pt):
            return [round(cx_dst, 2), round(cy_dst, 2)]
    else:
        usable_w = max(width - 2.0 * pad, 1.0)
        usable_h = max(height - 2.0 * pad, 1.0)
        scale_x = usable_w / span_x if span_x >= 1e-9 else float("inf")
        scale_y = usable_h / span_y if span_y >= 1e-9 else float("inf")
        scale = min(scale_x, scale_y)

        def map_pt(pt):
            return [
                round(cx_dst + (pt[0] - cx_src) * scale, 2),
                round(cy_dst + (pt[1] - cy_src) * scale, 2),
            ]

    return {
        "viewBox": view_box,
        "route": [map_pt(p) for p in route_src],
        "contours": [[map_pt(p) for p in c] for c in contours_src],
    }


def safe_json_for_script(data):
    """Serialize data to JSON safely for inline <script type=\"application/json\"> embedding."""
    raw = json.dumps(data, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _display_owner(drawing):
    pilot = (drawing.get("pilotName") or "").strip()
    email = (drawing.get("email") or "").strip()
    uid = (drawing.get("userId") or "").strip()
    if pilot:
        return pilot
    if email:
        return email
    if uid:
        return f"Anonymous ({uid})"
    return "Anonymous / Unlinked"


def render_gallery_html(drawings, source_label="", user_filter=None):
    """Render a self-contained offline HTML/SVG gallery for all supplied drawings."""
    payload_items = []
    unique_owners = set()

    for raw_d in drawings:
        d = normalize_drawing_record(raw_d)
        owner_key = (d.get("userId") or d.get("email") or "anonymous").lower()
        unique_owners.add(owner_key)

        item = {
            "id": d["id"],
            "name": d["name"],
            "userId": d["userId"],
            "email": d["email"],
            "pilotName": d["pilotName"],
            "tailNumber": d["tailNumber"],
            "aircraftType": d["aircraftType"],
            "homeAirport": d["homeAirport"],
            "ipAddress": d["ipAddress"],
            "createdAt": d["createdAt"],
            "sizeNM": d["sizeNM"],
            "heightNM": d["heightNM"],
            "aspectRatio": d["aspectRatio"],
            "lockAspect": d["lockAspect"],
            "routeReversed": d["routeReversed"],
            "pointCount": d["pointCount"],
            "ownerDisplay": _display_owner(d),
            "svg": build_svg_geometry(d, width=320.0, height=220.0, pad=18.0),
            "inspectorSvg": build_svg_geometry(d, width=720.0, height=480.0, pad=28.0),
            "basePoints": d["basePoints"],
            "baseContours": d["baseContours"],
        }
        payload_items.append(item)

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    escaped_source = html.escape(source_label or "SQLite Database")
    filter_badge_html = ""
    if user_filter:
        filter_badge_html = (
            f'<span class="filter-pill">User Filter: <strong>{html.escape(str(user_filter))}</strong></span>'
        )

    json_blob = safe_json_for_script(payload_items)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Saved Art Gallery | SkyArt Studio</title>
<style>
  :root {{
    color-scheme: dark light;
    --bg: #0f172a;
    --surface: #1e293b;
    --surface-alt: #0b1220;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-hover: #0ea5e9;
    --route: #38bdf8;
    --contour: #818cf8;
    --grid: rgba(148, 163, 184, 0.14);
    --badge-bg: #0f172a;
    --start: #22c55e;
    --end: #ef4444;
  }}
  body.light-mode {{
    --bg: #f1f5f9;
    --surface: #ffffff;
    --surface-alt: #f8fafc;
    --border: #cbd5e1;
    --text: #0f172a;
    --muted: #475569;
    --accent: #0284c7;
    --accent-hover: #0369a1;
    --route: #0284c7;
    --contour: #4f46e5;
    --grid: rgba(15, 23, 42, 0.08);
    --badge-bg: #e2e8f0;
  }}
  * {{
    box-sizing: border-box;
  }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }}
  .page-header {{
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 1rem 1.5rem;
  }}
  .header-inner {{
    max-width: 1400px;
    margin: 0 auto;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
  }}
  .brand-row {{
    display: flex;
    align-items: center;
    gap: 0.75rem;
  }}
  .brand-title {{
    margin: 0;
    font-size: 1.35rem;
    font-weight: 700;
  }}
  .brand-sub {{
    color: var(--muted);
    font-size: 0.85rem;
    margin-top: 0.15rem;
  }}
  .header-meta {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.65rem;
    font-size: 0.85rem;
  }}
  .stat-pill, .filter-pill {{
    background: var(--badge-bg);
    border: 1px solid var(--border);
    border-radius: 999px;
    padding: 0.3rem 0.75rem;
    color: var(--text);
  }}
  .filter-pill {{
    border-color: var(--accent);
  }}
  .btn {{
    appearance: none;
    border: 1px solid var(--border);
    background: var(--surface-alt);
    color: var(--text);
    border-radius: 0.5rem;
    padding: 0.45rem 0.8rem;
    font-size: 0.85rem;
    font-weight: 600;
    cursor: pointer;
    transition: background-color 0.15s ease, border-color 0.15s ease;
  }}
  .btn:hover {{
    border-color: var(--accent);
  }}
  .btn-primary {{
    background: var(--accent);
    border-color: var(--accent);
    color: #082f49;
  }}
  .btn-primary:hover {{
    background: var(--accent-hover);
    border-color: var(--accent-hover);
    color: #ffffff;
  }}
  .main-wrap {{
    max-width: 1400px;
    margin: 0 auto;
    padding: 1.25rem 1.5rem 2.5rem;
  }}
  .toolbar {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 0.75rem;
    padding: 0.9rem 1rem;
    margin-bottom: 1.25rem;
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 0.85rem;
    align-items: end;
  }}
  .field-group {{
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
  }}
  .field-group label {{
    font-size: 0.75rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
  }}
  .field-group input[type="search"],
  .field-group select {{
    width: 100%;
    padding: 0.45rem 0.65rem;
    border-radius: 0.45rem;
    border: 1px solid var(--border);
    background: var(--surface-alt);
    color: var(--text);
    font-size: 0.9rem;
  }}
  .checkbox-field {{
    display: flex;
    align-items: center;
    gap: 0.5rem;
    min-height: 36px;
  }}
  .checkbox-field input {{
    width: 1rem;
    height: 1rem;
    accent-color: var(--accent);
  }}
  .results-bar {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    color: var(--muted);
    font-size: 0.85rem;
    margin-bottom: 0.9rem;
  }}
  .gallery-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
    gap: 1rem;
  }}
  .art-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 0.8rem;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    box-shadow: 0 6px 18px rgba(0, 0, 0, 0.14);
  }}
  .svg-frame {{
    background: var(--surface-alt);
    border-bottom: 1px solid var(--border);
    padding: 0.5rem;
    display: flex;
    align-items: center;
    justify-content: center;
  }}
  .svg-frame svg {{
    width: 100%;
    height: auto;
    max-height: 220px;
    display: block;
  }}
  .card-body {{
    padding: 0.85rem 1rem 1rem;
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
    flex: 1 1 auto;
  }}
  .card-title-row {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 0.5rem;
  }}
  .card-title {{
    margin: 0;
    font-size: 1rem;
    font-weight: 700;
    word-break: break-word;
  }}
  .rev-badge {{
    font-size: 0.7rem;
    font-weight: 700;
    padding: 0.15rem 0.45rem;
    border-radius: 0.35rem;
    background: rgba(245, 158, 11, 0.18);
    color: #fbbf24;
    border: 1px solid rgba(245, 158, 11, 0.45);
    flex-shrink: 0;
  }}
  .card-owner {{
    font-size: 0.84rem;
    color: var(--accent);
    font-weight: 600;
    word-break: break-word;
  }}
  .card-sub {{
    font-size: 0.78rem;
    color: var(--muted);
  }}
  .meta-chips {{
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
    margin-top: 0.2rem;
  }}
  .chip {{
    font-size: 0.74rem;
    background: var(--badge-bg);
    border: 1px solid var(--border);
    border-radius: 0.35rem;
    padding: 0.15rem 0.45rem;
    color: var(--text);
  }}
  .card-actions {{
    margin-top: auto;
    padding-top: 0.55rem;
    display: flex;
    justify-content: flex-end;
  }}
  .empty-state {{
    background: var(--surface);
    border: 1px dashed var(--border);
    border-radius: 0.8rem;
    padding: 2.5rem 1.5rem;
    text-align: center;
    color: var(--muted);
    display: none;
  }}
  .empty-state.visible {{
    display: block;
  }}
  dialog.inspect-dialog {{
    width: min(920px, calc(100vw - 2rem));
    max-width: 920px;
    max-height: min(90vh, 860px);
    max-height: min(90dvh, 860px);
    padding: 0;
    margin: auto;
    border: 1px solid var(--border);
    border-radius: 0.9rem;
    background: var(--surface);
    color: var(--text);
    box-shadow: 0 24px 48px rgba(0, 0, 0, 0.55);
    overflow: hidden;
  }}
  dialog.inspect-dialog[open] {{
    display: flex;
    flex-direction: column;
  }}
  dialog.inspect-dialog:modal {{
    overscroll-behavior: contain;
  }}
  dialog.inspect-dialog::backdrop {{
    background: rgba(15, 23, 42, 0.76);
    backdrop-filter: blur(4px);
    -webkit-backdrop-filter: blur(4px);
    overflow: hidden;
    overscroll-behavior: contain;
  }}
  .dialog-header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    padding: 0.9rem 1.25rem;
    border-bottom: 1px solid var(--border);
    background: var(--surface-alt);
    flex-shrink: 0;
  }}
  .dialog-header h1 {{
    margin: 0;
    font-size: 1.15rem;
    font-weight: 700;
  }}
  .dialog-body {{
    padding: 1.1rem 1.25rem;
    overflow-y: auto;
    overscroll-behavior: contain;
    flex: 1 1 auto;
  }}
  .dialog-svg-wrap {{
    background: var(--surface-alt);
    border: 1px solid var(--border);
    border-radius: 0.65rem;
    padding: 0.75rem;
    margin-bottom: 0.85rem;
  }}
  .dialog-svg-wrap svg {{
    width: 100%;
    height: auto;
    max-height: 440px;
    display: block;
  }}
  .dialog-controls {{
    display: flex;
    flex-wrap: wrap;
    gap: 1rem;
    margin-bottom: 1rem;
    font-size: 0.86rem;
  }}
  .meta-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.85rem;
  }}
  .meta-table th, .meta-table td {{
    border-bottom: 1px solid var(--border);
    padding: 0.45rem 0.55rem;
    text-align: left;
  }}
  .meta-table th {{
    color: var(--muted);
    width: 28%;
    font-weight: 600;
  }}
  .dialog-footer {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 0.6rem;
    padding: 0.8rem 1.25rem;
    border-top: 1px solid var(--border);
    background: var(--surface-alt);
    flex-shrink: 0;
  }}
  .dialog-footer-actions {{
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }}
</style>
</head>
<body>
<header class="page-header">
  <div class="header-inner">
    <div>
      <div class="brand-row">
        <h1 class="brand-title">SkyArt Studio &mdash; Saved Art Gallery</h1>
      </div>
      <div class="brand-sub">
        Source: <strong>{escaped_source}</strong> &bull; Generated: {generated_at}
      </div>
    </div>
    <div class="header-meta">
      <span class="stat-pill"><strong id="totalDrawingsCount">{len(payload_items)}</strong> Drawings</span>
      <span class="stat-pill"><strong id="totalUsersCount">{len(unique_owners)}</strong> Users</span>
      {filter_badge_html}
      <button type="button" class="btn" id="themeToggleBtn">Light Mode</button>
    </div>
  </div>
</header>

<main class="main-wrap">
  <search aria-label="Filter saved drawings">
    <form class="toolbar" id="galleryFilterForm" onsubmit="return false;">
      <div class="field-group">
        <label for="searchInput">Search Art or Pilot</label>
        <input type="search" id="searchInput" placeholder="Drawing name, email, pilot, tail#..." autocomplete="off">
      </div>
      <div class="field-group">
        <label for="pilotSelect">Pilot / Account</label>
        <select id="pilotSelect">
          <option value="">All Users</option>
        </select>
      </div>
      <div class="field-group">
        <label for="sortSelect">Sort By</label>
        <select id="sortSelect">
          <option value="newest">Newest First</option>
          <option value="oldest">Oldest First</option>
          <option value="points">Most Waypoints</option>
          <option value="size">Largest Size (NM)</option>
          <option value="name">Drawing Name (A-Z)</option>
        </select>
      </div>
      <div class="field-group">
        <label for="showWaypointsCheck">Display Options</label>
        <div class="checkbox-field">
          <input type="checkbox" id="showWaypointsCheck" checked>
          <label for="showWaypointsCheck" style="text-transform:none;letter-spacing:0;font-size:0.85rem;color:var(--text);">Show waypoints &amp; endpoints</label>
        </div>
      </div>
    </form>
  </search>

  <div class="results-bar">
    <span id="resultsCountText">Showing {len(payload_items)} drawings</span>
    <span>Green = Start waypoint &bull; Red = End waypoint</span>
  </div>

  <div class="gallery-grid" id="galleryGrid"></div>
  <div class="empty-state" id="emptyState">
    <h2 style="margin-top:0;">No Saved Drawings Found</h2>
    <p style="margin-bottom:0;">Try clearing your search or pilot filter, or save artwork in SkyArt Studio.</p>
  </div>
</main>

<dialog id="inspectDialog" class="inspect-dialog" aria-labelledby="inspectTitle" closedby="any">
  <div class="dialog-header">
    <h1 id="inspectTitle">Inspect Drawing</h1>
    <button type="button" class="btn" id="closeInspectHeaderBtn" aria-label="Close drawing inspector">Close</button>
  </div>
  <div class="dialog-body">
    <div class="dialog-svg-wrap" id="inspectSvgContainer"></div>
    <div class="dialog-controls">
      <label class="checkbox-field">
        <input type="checkbox" id="inspectShowNumbersCheck" checked>
        <span>Show Waypoint Dots &amp; Numbers</span>
      </label>
      <label class="checkbox-field">
        <input type="checkbox" id="inspectShowContoursCheck">
        <span>Highlight Separate Contours (Multi-Stroke)</span>
      </label>
    </div>
    <table class="meta-table">
      <tbody id="inspectMetaBody"></tbody>
    </table>
  </div>
  <div class="dialog-footer">
    <div class="dialog-footer-actions">
      <button type="button" class="btn" id="downloadSvgBtn">Download SVG</button>
      <button type="button" class="btn" id="copyJsonBtn">Copy JSON</button>
    </div>
    <button type="button" class="btn btn-primary" id="closeInspectFooterBtn" autofocus>Close</button>
  </div>
</dialog>

<script type="application/json" id="galleryData">{json_blob}</script>
<script>
(function () {{
  'use strict';

  const rawText = document.getElementById('galleryData').textContent || '[]';
  const allDrawings = JSON.parse(rawText);

  const gridEl = document.getElementById('galleryGrid');
  const emptyEl = document.getElementById('emptyState');
  const resultsTextEl = document.getElementById('resultsCountText');
  const searchInput = document.getElementById('searchInput');
  const pilotSelect = document.getElementById('pilotSelect');
  const sortSelect = document.getElementById('sortSelect');
  const showWaypointsCheck = document.getElementById('showWaypointsCheck');
  const themeToggleBtn = document.getElementById('themeToggleBtn');

  const inspectDialog = document.getElementById('inspectDialog');
  const inspectTitle = document.getElementById('inspectTitle');
  const inspectSvgContainer = document.getElementById('inspectSvgContainer');
  const inspectMetaBody = document.getElementById('inspectMetaBody');
  const inspectShowNumbersCheck = document.getElementById('inspectShowNumbersCheck');
  const inspectShowContoursCheck = document.getElementById('inspectShowContoursCheck');
  const downloadSvgBtn = document.getElementById('downloadSvgBtn');
  const copyJsonBtn = document.getElementById('copyJsonBtn');
  const closeInspectHeaderBtn = document.getElementById('closeInspectHeaderBtn');
  const closeInspectFooterBtn = document.getElementById('closeInspectFooterBtn');

  let activeInspectDrawing = null;

  function applyTheme(isLight) {{
    document.body.classList.toggle('light-mode', isLight);
    localStorage.setItem('skyart_gallery_theme', isLight ? 'light' : 'dark');
    themeToggleBtn.textContent = isLight ? 'Dark Mode' : 'Light Mode';
  }}
  applyTheme(localStorage.getItem('skyart_gallery_theme') === 'light');
  themeToggleBtn.addEventListener('click', () => {{
    applyTheme(!document.body.classList.contains('light-mode'));
  }});

  // Populate unique pilot filter options safely
  const ownerMap = new Map();
  allDrawings.forEach((d) => {{
    const key = d.userId || d.email || 'anonymous';
    if (!ownerMap.has(key)) {{
      const tailSuffix = d.tailNumber ? ' (' + d.tailNumber + ')' : '';
      ownerMap.set(key, d.ownerDisplay + tailSuffix);
    }}
  }});
  Array.from(ownerMap.entries())
    .sort((a, b) => a[1].localeCompare(b[1]))
    .forEach(([key, label]) => {{
      const opt = document.createElement('option');
      opt.value = key;
      opt.textContent = label;
      pilotSelect.appendChild(opt);
    }});

  function buildSvgElement(geom, opts) {{
    const SVG_NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(SVG_NS, 'svg');
    const vb = (geom && geom.viewBox) ? geom.viewBox : '0 0 320 220';
    const parts = vb.split(' ').map(Number);
    const w = parts[2] || 320;
    const h = parts[3] || 220;
    svg.setAttribute('viewBox', vb);
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', opts.label || 'SkyArt preview');

    // Subtle center crosshair grid
    const hLine = document.createElementNS(SVG_NS, 'line');
    hLine.setAttribute('x1', '0');
    hLine.setAttribute('y1', String(h / 2));
    hLine.setAttribute('x2', String(w));
    hLine.setAttribute('y2', String(h / 2));
    hLine.setAttribute('stroke', 'var(--grid)');
    hLine.setAttribute('stroke-dasharray', '4 4');
    svg.appendChild(hLine);

    const vLine = document.createElementNS(SVG_NS, 'line');
    vLine.setAttribute('x1', String(w / 2));
    vLine.setAttribute('y1', '0');
    vLine.setAttribute('x2', String(w / 2));
    vLine.setAttribute('y2', String(h));
    vLine.setAttribute('stroke', 'var(--grid)');
    vLine.setAttribute('stroke-dasharray', '4 4');
    svg.appendChild(vLine);

    const contours = (geom && Array.isArray(geom.contours)) ? geom.contours : [];
    const route = (geom && Array.isArray(geom.route)) ? geom.route : [];

    if (opts.showContours && contours.length > 0) {{
      contours.forEach((cPts) => {{
        if (!cPts || cPts.length < 2) return;
        const poly = document.createElementNS(SVG_NS, 'polyline');
        poly.setAttribute('points', cPts.map((p) => p[0] + ',' + p[1]).join(' '));
        poly.setAttribute('fill', 'none');
        poly.setAttribute('stroke', 'var(--contour)');
        poly.setAttribute('stroke-width', opts.strokeWidth || '2.4');
        poly.setAttribute('stroke-linecap', 'round');
        poly.setAttribute('stroke-linejoin', 'round');
        svg.appendChild(poly);
      }});
    }} else if (route.length >= 2) {{
      const poly = document.createElementNS(SVG_NS, 'polyline');
      poly.setAttribute('points', route.map((p) => p[0] + ',' + p[1]).join(' '));
      poly.setAttribute('fill', 'none');
      poly.setAttribute('stroke', 'var(--route)');
      poly.setAttribute('stroke-width', opts.strokeWidth || '2.4');
      poly.setAttribute('stroke-linecap', 'round');
      poly.setAttribute('stroke-linejoin', 'round');
      svg.appendChild(poly);
    }}

    if (opts.showWaypoints && route.length > 0) {{
      const step = route.length > 180 ? Math.ceil(route.length / 180) : 1;
      route.forEach((p, idx) => {{
        const isFirst = idx === 0;
        const isLast = idx === route.length - 1;
        if (!isFirst && !isLast && idx % step !== 0) return;

        const circle = document.createElementNS(SVG_NS, 'circle');
        circle.setAttribute('cx', String(p[0]));
        circle.setAttribute('cy', String(p[1]));
        circle.setAttribute('r', isFirst || isLast ? (opts.large ? '5.5' : '3.8') : (opts.large ? '3.0' : '1.9'));
        circle.setAttribute('fill', isFirst ? 'var(--start)' : (isLast ? 'var(--end)' : 'var(--route)'));
        if (isFirst || isLast) {{
          circle.setAttribute('stroke', '#ffffff');
          circle.setAttribute('stroke-width', '1.2');
        }} else {{
          circle.setAttribute('opacity', '0.75');
        }}
        svg.appendChild(circle);

        if (opts.showNumbers && route.length <= 60) {{
          const txt = document.createElementNS(SVG_NS, 'text');
          txt.setAttribute('x', String(p[0] + 6));
          txt.setAttribute('y', String(p[1] - 6));
          txt.setAttribute('font-size', '10');
          txt.setAttribute('font-weight', '700');
          txt.setAttribute('fill', 'var(--muted)');
          txt.textContent = String(idx + 1);
          svg.appendChild(txt);
        }}
      }});
    }}

    return svg;
  }}

  function renderInspector(drawing) {{
    if (!drawing) return;
    activeInspectDrawing = drawing;
    inspectTitle.textContent = drawing.name;
    inspectSvgContainer.textContent = '';
    inspectSvgContainer.appendChild(
      buildSvgElement(drawing.inspectorSvg, {{
        label: drawing.name + ' detailed preview',
        strokeWidth: '3',
        large: true,
        showWaypoints: inspectShowNumbersCheck.checked,
        showNumbers: inspectShowNumbersCheck.checked,
        showContours: inspectShowContoursCheck.checked
      }})
    );

    const rows = [
      ['Drawing ID', drawing.id || '-'],
      ['Pilot / Owner', drawing.ownerDisplay || '-'],
      ['Account Email', drawing.email || '(anonymous)'],
      ['Tail / N-Number', drawing.tailNumber || '-'],
      ['Aircraft Type', drawing.aircraftType || '-'],
      ['Home Airport', drawing.homeAirport || '-'],
      ['Source IP', drawing.ipAddress || '-'],
      ['Waypoints', String(drawing.pointCount)],
      ['Dimensions', drawing.sizeNM + ' x ' + drawing.heightNM + ' NM'],
      ['Aspect Ratio', String(drawing.aspectRatio) + (drawing.lockAspect ? ' (locked)' : ' (unlocked)')],
      ['Route Direction', drawing.routeReversed ? 'Reversed' : 'Standard'],
      ['Created', drawing.createdAt ? drawing.createdAt.slice(0, 19).replace('T', ' ') : '-']
    ];
    inspectMetaBody.textContent = '';
    rows.forEach(([label, val]) => {{
      const tr = document.createElement('tr');
      const th = document.createElement('th');
      th.textContent = label;
      const td = document.createElement('td');
      td.textContent = val;
      tr.appendChild(th);
      tr.appendChild(td);
      inspectMetaBody.appendChild(tr);
    }});
  }}

  function openInspector(drawing) {{
    renderInspector(drawing);
    if (!inspectDialog.open && typeof inspectDialog.showModal === 'function') {{
      inspectDialog.showModal();
    }}
  }}

  function renderGrid() {{
    const q = (searchInput.value || '').trim().toLowerCase();
    const selectedOwner = pilotSelect.value;
    const sortBy = sortSelect.value;
    const showWp = !!showWaypointsCheck.checked;

    let filtered = allDrawings.filter((d) => {{
      const ownerKey = d.userId || d.email || 'anonymous';
      if (selectedOwner && ownerKey !== selectedOwner) return false;
      if (!q) return true;
      const hay = [d.name, d.ownerDisplay, d.email, d.tailNumber, d.aircraftType, d.homeAirport, d.id]
        .join(' ')
        .toLowerCase();
      return hay.includes(q);
    }});

    filtered.sort((a, b) => {{
      if (sortBy === 'oldest') return (a.createdAt || '').localeCompare(b.createdAt || '');
      if (sortBy === 'points') return (b.pointCount || 0) - (a.pointCount || 0);
      if (sortBy === 'size') return (b.sizeNM || 0) - (a.sizeNM || 0);
      if (sortBy === 'name') return (a.name || '').localeCompare(b.name || '');
      return (b.createdAt || '').localeCompare(a.createdAt || '');
    }});

    gridEl.textContent = '';
    resultsTextEl.textContent = 'Showing ' + filtered.length + ' of ' + allDrawings.length + ' drawings';

    if (filtered.length === 0) {{
      emptyEl.classList.add('visible');
      return;
    }}
    emptyEl.classList.remove('visible');

    filtered.forEach((d) => {{
      const card = document.createElement('article');
      card.className = 'art-card';

      const frame = document.createElement('div');
      frame.className = 'svg-frame';
      frame.appendChild(
        buildSvgElement(d.svg, {{
          label: d.name + ' preview',
          showWaypoints: showWp,
          showNumbers: false,
          showContours: false
        }})
      );
      card.appendChild(frame);

      const body = document.createElement('div');
      body.className = 'card-body';

      const titleRow = document.createElement('div');
      titleRow.className = 'card-title-row';
      const titleEl = document.createElement('h2');
      titleEl.className = 'card-title';
      titleEl.textContent = d.name;
      titleRow.appendChild(titleEl);
      if (d.routeReversed) {{
        const rev = document.createElement('span');
        rev.className = 'rev-badge';
        rev.textContent = 'Reversed';
        titleRow.appendChild(rev);
      }}
      body.appendChild(titleRow);

      const ownerEl = document.createElement('div');
      ownerEl.className = 'card-owner';
      ownerEl.textContent = d.ownerDisplay;
      body.appendChild(ownerEl);

      if (d.email && d.pilotName && d.email !== d.pilotName) {{
        const subEmail = document.createElement('div');
        subEmail.className = 'card-sub';
        subEmail.textContent = d.email;
        body.appendChild(subEmail);
      }}

      const chips = document.createElement('div');
      chips.className = 'meta-chips';
      const chipVals = [
        d.pointCount + ' pts',
        d.sizeNM + ' x ' + d.heightNM + ' NM'
      ];
      if (d.tailNumber) chipVals.push(d.tailNumber);
      if (d.aircraftType) chipVals.push(d.aircraftType);
      if (d.createdAt) chipVals.push(d.createdAt.slice(0, 10));
      chipVals.forEach((txt) => {{
        const span = document.createElement('span');
        span.className = 'chip';
        span.textContent = txt;
        chips.appendChild(span);
      }});
      body.appendChild(chips);

      const actions = document.createElement('div');
      actions.className = 'card-actions';
      const inspectBtn = document.createElement('button');
      inspectBtn.type = 'button';
      inspectBtn.className = 'btn';
      inspectBtn.textContent = 'Inspect';
      inspectBtn.addEventListener('click', () => openInspector(d));
      actions.appendChild(inspectBtn);
      body.appendChild(actions);

      card.appendChild(body);
      gridEl.appendChild(card);
    }});
  }}

  searchInput.addEventListener('input', renderGrid);
  pilotSelect.addEventListener('change', renderGrid);
  sortSelect.addEventListener('change', renderGrid);
  showWaypointsCheck.addEventListener('change', renderGrid);

  inspectShowNumbersCheck.addEventListener('change', () => renderInspector(activeInspectDrawing));
  inspectShowContoursCheck.addEventListener('change', () => renderInspector(activeInspectDrawing));

  [closeInspectHeaderBtn, closeInspectFooterBtn].forEach((btn) => {{
    btn.addEventListener('click', () => {{
      if (typeof inspectDialog.close === 'function') inspectDialog.close();
    }});
  }});

  inspectDialog.addEventListener('close', () => {{
    inspectDialog.returnValue = '';
  }});

  const supportsClosedBy = typeof HTMLDialogElement !== 'undefined' && ('closedBy' in HTMLDialogElement.prototype);
  if (!supportsClosedBy) {{
    const isOutside = (e) => {{
      const r = inspectDialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    }};
    let pressedOutside = false;
    inspectDialog.addEventListener('pointerdown', (e) => {{ pressedOutside = isOutside(e); }});
    inspectDialog.addEventListener('pointerup', (e) => {{
      if (pressedOutside && isOutside(e)) inspectDialog.close();
      pressedOutside = false;
    }});
  }}

  downloadSvgBtn.addEventListener('click', () => {{
    if (!activeInspectDrawing) return;
    const svgClone = inspectSvgContainer.querySelector('svg').cloneNode(true);
    svgClone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
    // Resolve CSS vars to standalone hex colors so exported SVG renders in any viewer
    let svgText = new XMLSerializer().serializeToString(svgClone);
    svgText = svgText
      .replaceAll('var(--route)', '#0284c7')
      .replaceAll('var(--contour)', '#4f46e5')
      .replaceAll('var(--grid)', '#cbd5e1')
      .replaceAll('var(--start)', '#16a34a')
      .replaceAll('var(--end)', '#dc2626')
      .replaceAll('var(--muted)', '#64748b');
    const blob = new Blob(['<?xml version="1.0" encoding="UTF-8"?>\\n' + svgText], {{ type: 'image/svg+xml' }});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    const safeName = (activeInspectDrawing.name || 'skyart').replace(/[^a-zA-Z0-9_-]+/g, '_');
    a.download = safeName + '.svg';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }});

  copyJsonBtn.addEventListener('click', async () => {{
    if (!activeInspectDrawing) return;
    const payload = JSON.stringify({{
      id: activeInspectDrawing.id,
      name: activeInspectDrawing.name,
      aspectRatio: activeInspectDrawing.aspectRatio,
      sizeNM: activeInspectDrawing.sizeNM,
      heightNM: activeInspectDrawing.heightNM,
      lockAspect: activeInspectDrawing.lockAspect,
      routeReversed: activeInspectDrawing.routeReversed,
      basePoints: activeInspectDrawing.basePoints,
      baseContours: activeInspectDrawing.baseContours
    }}, null, 2);
    try {{
      await navigator.clipboard.writeText(payload);
      const prev = copyJsonBtn.textContent;
      copyJsonBtn.textContent = 'Copied!';
      setTimeout(() => {{ copyJsonBtn.textContent = prev; }}, 1500);
    }} catch (err) {{
      console.error('Clipboard copy failed:', err);
    }}
  }});

  renderGrid();
}})();
</script>
</body>
</html>
"""


def open_in_browser(file_path):
    """Open an HTML file in the user's default browser cleanly."""
    if sys.platform == "darwin":
        subprocess.run(["open", file_path], check=False)
    elif sys.platform.startswith("linux"):
        subprocess.run(["xdg-open", file_path], check=False)
    elif sys.platform.startswith("win"):
        os.startfile(file_path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate an offline HTML/SVG gallery of saved SkyArt drawings."
    )
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--db", help="Path to local SQLite sky_art.db file")
    source_group.add_argument(
        "--from-stdin",
        action="store_true",
        help="Read JSON drawing payload from stdin (e.g., from SSH pipe)",
    )
    parser.add_argument(
        "--user",
        default=None,
        help="Optional substring filter for user email, pilot name, tail#, or user ID",
    )
    parser.add_argument(
        "--source",
        default="",
        help="Human-readable label describing the data source",
    )
    parser.add_argument(
        "--out",
        default="/tmp/skyart_gallery.html",
        help="Output HTML file path (default: /tmp/skyart_gallery.html)",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open generated HTML file in default browser",
    )

    args = parser.parse_args(argv)

    if args.from_stdin:
        raw_stdin = sys.stdin.read()
        data = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if isinstance(data, dict):
            raw_list = data.get("drawings") or []
        elif isinstance(data, list):
            raw_list = data
        else:
            raw_list = []
        drawings = filter_drawings(
            [normalize_drawing_record(r) for r in raw_list],
            user_filter=args.user,
        )
        source_label = args.source or "Remote Server"
    else:
        drawings = fetch_drawings_from_db(args.db, user_filter=args.user)
        source_label = args.source or f"Local DB ({args.db})"

    html_output = render_gallery_html(
        drawings,
        source_label=source_label,
        user_filter=args.user,
    )

    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(html_output)

    unique_users = {
        (d.get("userId") or d.get("email") or "anonymous").lower()
        for d in drawings
    }
    print(
        f"Saved {len(drawings)} drawing(s) from {len(unique_users)} user(s) -> {args.out}"
    )

    if args.open:
        open_in_browser(args.out)

    return 0


if __name__ == "__main__":
    sys.exit(main())
