import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPTS_DIR = os.path.join(BASE_DIR, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import export_art_gallery as gallery


def _create_sample_db(db_path):
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE sky_art_users (
            id TEXT PRIMARY KEY,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            pilot_name TEXT,
            tail_number TEXT,
            home_airport TEXT,
            aircraft_type TEXT,
            created_at TEXT,
            last_login_at TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE sky_art_drawings (
            id TEXT PRIMARY KEY,
            user_id TEXT,
            name TEXT NOT NULL,
            ip_address TEXT,
            created_at TEXT,
            aspect_ratio REAL,
            size_nm REAL,
            height_nm REAL,
            lock_aspect INTEGER,
            route_reversed INTEGER,
            point_count INTEGER,
            base_points_json TEXT NOT NULL,
            base_contours_json TEXT
        )
        """
    )

    cur.execute(
        """
        INSERT INTO sky_art_users (id, email, password_hash, pilot_name, tail_number, home_airport, aircraft_type, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "user_alice",
            "alice@example.com",
            "hash1",
            "Capt. Alice",
            "N123AB",
            "KPAO",
            "Cessna 172",
            "2026-11-01T10:00:00",
        ),
    )
    cur.execute(
        """
        INSERT INTO sky_art_users (id, email, password_hash, pilot_name, tail_number, home_airport, aircraft_type, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "user_bob",
            "bob.flyer@example.com",
            "hash2",
            "Bob Flyer",
            "N999ZZ",
            "E16",
            "RV-7",
            "2026-11-02T12:00:00",
        ),
    )

    heart_pts = [
        {"x": 0.0, "y": -0.5},
        {"x": 0.4, "y": 0.2},
        {"x": 0.0, "y": 0.5},
        {"x": -0.4, "y": 0.2},
        {"x": 0.0, "y": -0.5},
    ]
    wide_pts = [
        {"x": -0.5, "y": 0.5},
        {"x": 0.5, "y": 0.5},
        {"x": 0.5, "y": -0.5},
        {"x": -0.5, "y": -0.5},
    ]
    anon_pts = [
        {"lat": 37.5, "lon": -122.2},
        {"lat": 37.6, "lon": -122.1},
        {"lat": 37.4, "lon": -122.0},
    ]

    cur.execute(
        """
        INSERT INTO sky_art_drawings
        (id, user_id, name, ip_address, created_at, aspect_ratio, size_nm, height_nm, lock_aspect, route_reversed, point_count, base_points_json, base_contours_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "art_1",
            "user_alice",
            "Bay Heart",
            "203.0.113.1",
            "2026-11-10T14:00:00",
            1.0,
            12.0,
            12.0,
            1,
            0,
            len(heart_pts),
            json.dumps(heart_pts),
            json.dumps([heart_pts]),
        ),
    )
    cur.execute(
        """
        INSERT INTO sky_art_drawings
        (id, user_id, name, ip_address, created_at, aspect_ratio, size_nm, height_nm, lock_aspect, route_reversed, point_count, base_points_json, base_contours_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "art_2",
            "user_bob",
            "Wide Banner",
            "203.0.113.2",
            "2026-11-11T15:00:00",
            0.25,
            24.0,
            6.0,
            1,
            1,
            len(wide_pts),
            json.dumps(wide_pts),
            None,
        ),
    )
    cur.execute(
        """
        INSERT INTO sky_art_drawings
        (id, user_id, name, ip_address, created_at, aspect_ratio, size_nm, height_nm, lock_aspect, route_reversed, point_count, base_points_json, base_contours_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "art_anon",
            "usr_anon_1",
            "Orphan Triangle",
            "198.51.100.5",
            "2026-11-09T09:00:00",
            1.0,
            10.0,
            10.0,
            1,
            0,
            len(anon_pts),
            json.dumps(anon_pts),
            None,
        ),
    )
    conn.commit()
    conn.close()


class TestArtGalleryExporter(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_sky_art.db")
        _create_sample_db(self.db_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_fetch_drawings_joins_users_and_anonymous(self):
        drawings = gallery.fetch_drawings_from_db(self.db_path)
        self.assertEqual(len(drawings), 3)

        by_id = {d["id"]: d for d in drawings}
        self.assertEqual(by_id["art_1"]["email"], "alice@example.com")
        self.assertEqual(by_id["art_1"]["pilotName"], "Capt. Alice")
        self.assertEqual(by_id["art_1"]["tailNumber"], "N123AB")
        self.assertEqual(by_id["art_1"]["aircraftType"], "Cessna 172")
        self.assertEqual(by_id["art_1"]["homeAirport"], "KPAO")

        self.assertEqual(by_id["art_2"]["routeReversed"], True)
        self.assertEqual(by_id["art_2"]["sizeNM"], 24.0)
        self.assertEqual(by_id["art_2"]["heightNM"], 6.0)

        # Unlinked / anonymous drawing still appears
        self.assertEqual(by_id["art_anon"]["userId"], "usr_anon_1")
        self.assertEqual(by_id["art_anon"]["email"], "")
        self.assertIn("Anonymous", gallery._display_owner(by_id["art_anon"]))

    def test_user_filter_matches_email_name_tail_and_id(self):
        by_email = gallery.fetch_drawings_from_db(self.db_path, user_filter="alice@example")
        self.assertEqual([d["id"] for d in by_email], ["art_1"])

        by_pilot = gallery.fetch_drawings_from_db(self.db_path, user_filter="bob flyer")
        self.assertEqual([d["id"] for d in by_pilot], ["art_2"])

        by_tail = gallery.fetch_drawings_from_db(self.db_path, user_filter="n999zz")
        self.assertEqual([d["id"] for d in by_tail], ["art_2"])

        by_uid = gallery.fetch_drawings_from_db(self.db_path, user_filter="usr_anon_1")
        self.assertEqual([d["id"] for d in by_uid], ["art_anon"])

    def test_svg_projection_north_up_and_aspect_ratio(self):
        # Verify +y (North) maps to smaller SVG Y (top) than -y (South)
        north_south = {
            "basePoints": [{"x": 0.0, "y": 0.5}, {"x": 0.0, "y": -0.5}],
            "sizeNM": 12.0,
            "heightNM": 12.0,
            "aspectRatio": 1.0,
            "routeReversed": False,
        }
        geom = gallery.build_svg_geometry(north_south, width=320.0, height=220.0, pad=20.0)
        north_pt, south_pt = geom["route"][0], geom["route"][1]
        self.assertLess(north_pt[1], south_pt[1], "+y (North) must sit higher in SVG (smaller y) than -y")

        # Wide text / banner: width 24 NM vs height 6 NM -> 4:1 visual aspect
        wide_shape = {
            "basePoints": [
                {"x": -0.5, "y": 0.5},
                {"x": 0.5, "y": 0.5},
                {"x": 0.5, "y": -0.5},
                {"x": -0.5, "y": -0.5},
            ],
            "sizeNM": 24.0,
            "heightNM": 6.0,
            "aspectRatio": 0.25,
            "routeReversed": False,
        }
        wide_geom = gallery.build_svg_geometry(wide_shape, width=320.0, height=220.0, pad=18.0)
        xs = [p[0] for p in wide_geom["route"]]
        ys = [p[1] for p in wide_geom["route"]]
        span_x = max(xs) - min(xs)
        span_y = max(ys) - min(ys)
        self.assertGreater(span_x, span_y * 3.5, "Wide aspect shape must render significantly wider than tall")

    def test_svg_projection_reversed_route_and_latlon_fallback(self):
        pts = [{"x": -0.5, "y": 0.0}, {"x": 0.5, "y": 0.0}]
        fwd = gallery.project_points_for_svg(pts, reversed_route=False)
        rev = gallery.project_points_for_svg(pts, reversed_route=True)
        self.assertEqual(fwd, list(reversed(rev)))

        latlon_drawing = {
            "basePoints": [
                {"lat": 37.6, "lon": -122.2},
                {"lat": 37.4, "lon": -122.1},
            ],
            "routeReversed": False,
        }
        geom = gallery.build_svg_geometry(latlon_drawing, width=320.0, height=220.0, pad=20.0)
        self.assertEqual(len(geom["route"]), 2)
        self.assertLess(geom["route"][0][1], geom["route"][1][1], "Higher latitude must map higher in SVG")

    def test_render_gallery_html_escapes_xss_and_handles_empty(self):
        malicious = [
            {
                "id": "xss_1",
                "name": "Heart </script><img src=x onerror=alert(1)>",
                "userId": "u1",
                "email": "attacker</script>@example.com",
                "pilotName": "<b>Pilot</b>",
                "basePoints": [{"x": -0.5, "y": 0.0}, {"x": 0.5, "y": 0.0}],
                "sizeNM": 10.0,
                "heightNM": 10.0,
            }
        ]
        rendered = gallery.render_gallery_html(malicious, source_label="Test DB", user_filter="alice")
        self.assertIn('<title>Saved Art Gallery | SkyArt Studio</title>', rendered)
        self.assertIn('<dialog id="inspectDialog"', rendered)
        self.assertIn("<search", rendered)
        self.assertNotIn("Heart </script>", rendered)
        self.assertNotIn("attacker</script>", rendered)
        self.assertIn("Heart <\\/script>", rendered)

        empty_html = gallery.render_gallery_html([], source_label="Empty DB")
        self.assertIn("No Saved Drawings Found", empty_html)
        self.assertIn('<script type="application/json" id="galleryData">[]</script>', empty_html)

    def test_cli_export_script_and_shell_syntax(self):
        # 1. Bash syntax check for view_server_logs.sh (gitignored local maintenance script)
        sh_path = os.path.join(BASE_DIR, "view_server_logs.sh")
        if os.path.exists(sh_path):
            sh_res = subprocess.run(["bash", "-n", sh_path], capture_output=True, text=True)
            self.assertEqual(sh_res.returncode, 0, sh_res.stderr)

        # 2. Invoke export_art_gallery.py --db
        script_path = os.path.join(SCRIPTS_DIR, "export_art_gallery.py")
        out_html = os.path.join(self.tmpdir.name, "out_db.html")
        cli_db = subprocess.run(
            [sys.executable, script_path, "--db", self.db_path, "--out", out_html],
            capture_output=True,
            text=True,
        )
        self.assertEqual(cli_db.returncode, 0, cli_db.stderr)
        self.assertIn("Saved 3 drawing(s) from 3 user(s)", cli_db.stdout)
        self.assertTrue(os.path.exists(out_html))
        with open(out_html, "r", encoding="utf-8") as f:
            html_content = f.read()
        self.assertIn("Bay Heart", html_content)
        self.assertIn("Wide Banner", html_content)

        # 3. Invoke export_art_gallery.py --from-stdin
        drawings = gallery.fetch_drawings_from_db(self.db_path)
        stdin_out = os.path.join(self.tmpdir.name, "out_stdin.html")
        cli_stdin = subprocess.run(
            [
                sys.executable,
                script_path,
                "--from-stdin",
                "--user",
                "alice",
                "--source",
                "Mock SSH",
                "--out",
                stdin_out,
            ],
            input=json.dumps({"drawings": drawings}),
            capture_output=True,
            text=True,
        )
        self.assertEqual(cli_stdin.returncode, 0, cli_stdin.stderr)
        self.assertIn("Saved 1 drawing(s) from 1 user(s)", cli_stdin.stdout)
        with open(stdin_out, "r", encoding="utf-8") as f:
            filtered_html = f.read()
        self.assertIn("Bay Heart", filtered_html)
        self.assertNotIn("Wide Banner", filtered_html)


if __name__ == "__main__":
    unittest.main()
