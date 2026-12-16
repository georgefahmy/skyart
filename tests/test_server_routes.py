import os
import re
import tempfile
import unittest
from unittest.mock import patch
from flask import Flask
from app import (
    app,
    db,
    _rate_limit_records,
    _alert_email_cooldowns,
    _scanner_404_records,
    _scanner_burst_cooldowns,
)
from scripts.admin_insights import create_admin_insights_blueprint

class TestServerIntegrity(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        _rate_limit_records.clear()
        _alert_email_cooldowns.clear()
        _scanner_404_records.clear()
        _scanner_burst_cooldowns.clear()
        with app.app_context():
            db.create_all()

    def test_homepage_loads(self):
        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        self.assertIn(b'SkyArt', res.data)
        # Ensure N890GF authoring references are not present in client template
        self.assertNotIn(b'Author: N890GF', res.data)

    def test_robots_txt_loads(self):
        res = self.client.get('/robots.txt')
        self.assertEqual(res.status_code, 200)
        self.assertIn(b'User-agent:', res.data)
        self.assertIn(b'Disallow: /api/', res.data)

    def test_favicon_loads(self):
        res = self.client.get('/favicon.ico')
        self.assertEqual(res.status_code, 200)
        self.assertIn(b'<svg', res.data)

    def test_apple_touch_icon_loads(self):
        res = self.client.get('/apple-touch-icon.png')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.mimetype, 'image/png')
        self.assertTrue(len(res.data) > 100)

        res_pre = self.client.get('/apple-touch-icon-precomposed.png')
        self.assertEqual(res_pre.status_code, 200)
        self.assertEqual(res_pre.mimetype, 'image/png')

    def test_static_js_contains_sync_fix(self):
        res = self.client.get('/static/js/sky_art.js')
        self.assertEqual(res.status_code, 200)
        # Verify the fix exists in served static bundle
        self.assertIn(b'_onMapInterrupt', res.data)
        self.assertIn(b'resyncMapRenderers', res.data)

    def test_airport_search_api(self):
        # 1. Domestic local/FAA code lookup (E16 San Martin)
        res = self.client.get('/api/airports/search?q=E16')
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIsInstance(data, list)
        self.assertTrue(any(a.get('icao') == 'KE16' or a.get('icao') == 'E16' or a.get('faa') == 'E16' for a in data))

        # 2. International IATA code lookup (LHR -> London Heathrow, EGLL)
        res_lhr = self.client.get('/api/airports/search?q=LHR')
        self.assertEqual(res_lhr.status_code, 200)
        data_lhr = res_lhr.get_json()
        self.assertTrue(len(data_lhr) > 0)
        top_lhr = data_lhr[0]
        self.assertEqual(top_lhr.get('icao'), 'EGLL')
        self.assertEqual(top_lhr.get('iata'), 'LHR')
        self.assertEqual(top_lhr.get('country'), 'GB')
        self.assertIn('Heathrow', top_lhr.get('name', ''))

        # 3. International ICAO code lookup (LFPG -> Charles de Gaulle, Paris, France)
        res_cdg = self.client.get('/api/airports/search?q=LFPG')
        self.assertEqual(res_cdg.status_code, 200)
        data_cdg = res_cdg.get_json()
        self.assertTrue(len(data_cdg) > 0)
        top_cdg = data_cdg[0]
        self.assertEqual(top_cdg.get('icao'), 'LFPG')
        self.assertEqual(top_cdg.get('iata'), 'CDG')
        self.assertEqual(top_cdg.get('country'), 'FR')

        # 4. Search by international city name (Tokyo -> Haneda RJTT / Narita RJAA)
        res_tokyo = self.client.get('/api/airports/search?q=Tokyo')
        self.assertEqual(res_tokyo.status_code, 200)
        data_tokyo = res_tokyo.get_json()
        self.assertTrue(any(a.get('icao') in ('RJTT', 'RJAA') for a in data_tokyo))

        # 5. Search by country name (Australia -> YSSY, YPAD, YBBN, etc.)
        res_au = self.client.get('/api/airports/search?q=Australia')
        self.assertEqual(res_au.status_code, 200)
        data_au = res_au.get_json()
        self.assertTrue(len(data_au) > 0)
        self.assertTrue(all(a.get('country') == 'AU' for a in data_au))

        # 6. US 3-letter IATA code (SFO -> KSFO)
        res_sfo = self.client.get('/api/airports/search?q=SFO')
        self.assertEqual(res_sfo.status_code, 200)
        data_sfo = res_sfo.get_json()
        self.assertTrue(len(data_sfo) > 0)
        self.assertEqual(data_sfo[0].get('icao'), 'KSFO')
        self.assertEqual(data_sfo[0].get('iata'), 'SFO')

    def test_top_search_home_airport_markup(self):
        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        self.assertIn(b'topHomeAirportBadge', res.data)
        self.assertIn(b'jumpToHomeBtn', res.data)
        # configHomeAirportBtn was in the lower airport card and should be removed
        self.assertNotIn(b'id="configHomeAirportBtn"', res.data)
        # setDepAsHomeBtn was also removed in favor of top search unification
        self.assertNotIn(b'id="setDepAsHomeBtn"', res.data)

    def test_home_airport_user_isolation(self):
        import uuid
        uid_alice = f"usr_alice_{uuid.uuid4().hex[:8]}"
        uid_bob = f"usr_bob_{uuid.uuid4().hex[:8]}"

        # User 1 (Alice)
        headers_alice = {"X-User-ID": uid_alice}
        res_get_alice_init = self.client.get('/api/sky_art/home_airport', headers=headers_alice)
        self.assertEqual(res_get_alice_init.status_code, 200)
        self.assertEqual(res_get_alice_init.get_json().get("status"), "not_found")

        # Alice saves KPAO
        res_save_alice = self.client.post(
            '/api/sky_art/home_airport',
            headers=headers_alice,
            json={
                "icao": "KPAO",
                "name": "Palo Alto Airport",
                "lat": 37.4611,
                "lon": -122.1150
            }
        )
        self.assertEqual(res_save_alice.status_code, 200)
        self.assertEqual(res_save_alice.get_json()["airport"]["icao"], "KPAO")

        # User 2 (Bob)
        headers_bob = {"X-User-ID": uid_bob}
        res_get_bob = self.client.get('/api/sky_art/home_airport', headers=headers_bob)
        self.assertEqual(res_get_bob.status_code, 200)
        self.assertEqual(res_get_bob.get_json().get("status"), "not_found")

        # Bob saves KCCR
        res_save_bob = self.client.post(
            '/api/sky_art/home_airport',
            headers=headers_bob,
            json={
                "icao": "KCCR",
                "name": "Buchanan Field Airport",
                "lat": 37.9897,
                "lon": -122.0569
            }
        )
        self.assertEqual(res_save_bob.status_code, 200)
        self.assertEqual(res_save_bob.get_json()["airport"]["icao"], "KCCR")

        # Verify Alice still gets KPAO
        res_get_alice_final = self.client.get('/api/sky_art/home_airport', headers=headers_alice)
        self.assertEqual(res_get_alice_final.status_code, 200)
        self.assertEqual(res_get_alice_final.get_json()["airport"]["icao"], "KPAO")
        self.assertEqual(res_get_alice_final.get_json()["airport"]["name"], "Palo Alto Airport")

        # Verify Bob still gets KCCR
        res_get_bob_final = self.client.get('/api/sky_art/home_airport', headers=headers_bob)
        self.assertEqual(res_get_bob_final.status_code, 200)
        self.assertEqual(res_get_bob_final.get_json()["airport"]["icao"], "KCCR")

    def test_ip_access_logging(self):
        """Verify server logs client IP addresses for requests accessing the website."""
        with self.assertLogs('sky_art', level='INFO') if 'sky_art' in app.logger.name else self.assertLogs(app.logger, level='INFO') as cm:
            # 1. Access with X-Forwarded-For header
            res1 = self.client.get('/', headers={'X-Forwarded-For': '198.51.100.42, 10.0.0.1'})
            self.assertEqual(res1.status_code, 200)

            # 2. Access with X-Real-IP header
            res2 = self.client.get('/api/airports/search?q=SFO', headers={'X-Real-IP': '203.0.113.19'})
            self.assertEqual(res2.status_code, 200)

            # 3. Access with CF-Connecting-IP header
            res3 = self.client.get('/', headers={'CF-Connecting-IP': '192.0.2.77'})
            self.assertEqual(res3.status_code, 200)

        logs = "\n".join(cm.output)
        self.assertIn("198.51.100.42", logs)
        self.assertIn("[ACCESS]", logs)
        self.assertIn("203.0.113.19", logs)
        self.assertIn("192.0.2.77", logs)

    def test_saved_art_ip_logging(self):
        """Verify server logs the names of saved art associated with the client IP address."""
        import uuid
        uid = f"usr_test_{uuid.uuid4().hex[:8]}"
        art_name = "Golden Gate Star"
        client_ip = "198.51.100.99"

        # Register test user to authenticate session
        self.client.post("/api/auth/register", json={
            "email": f"{uid}@example.com",
            "password": "Password123!",
            "termsAccepted": True
        })

        with self.assertLogs(app.logger, level='INFO') as cm:
            res_save = self.client.post(
                '/api/sky_art/drawings',
                headers={
                    'X-User-ID': uid,
                    'X-Forwarded-For': client_ip
                },
                json={
                    "name": art_name,
                    "basePoints": [
                        {"lat": 37.7749, "lon": -122.4194},
                        {"lat": 37.8044, "lon": -122.2712}
                    ],
                    "sizeNM": 15.0
                }
            )
            self.assertEqual(res_save.status_code, 200)
            data = res_save.get_json()
            self.assertEqual(data["status"], "success")
            self.assertEqual(data["drawing"]["name"], art_name)
            self.assertEqual(data["drawing"]["ipAddress"], client_ip)
            drawing_id = data["drawing"]["id"]

            # Also verify delete logging
            res_del = self.client.delete(
                f'/api/sky_art/drawings/{drawing_id}',
                headers={
                    'X-User-ID': uid,
                    'X-Forwarded-For': client_ip
                }
            )
            self.assertEqual(res_del.status_code, 200)

        logs = "\n".join(cm.output)
        # Check that saved art name and IP are logged
        self.assertIn("[SAVED ART]", logs)
        self.assertIn(client_ip, logs)
        self.assertIn(art_name, logs)
        # Check that deleted art name and IP are logged
        self.assertIn("[DELETED ART]", logs)

    def test_feedback_api(self):
        # 1. Validation test: Empty message returns 400
        res_empty = self.client.post(
            '/api/sky_art/feedback',
            json={"name": "Pilot", "email": "pilot@example.com", "message": ""}
        )
        self.assertEqual(res_empty.status_code, 400)

        # Validation test: Missing / empty email is optional and returns 200
        res_no_email = self.client.post(
            '/api/sky_art/feedback',
            json={"name": "Anonymous Pilot", "email": "", "message": "Great tool! Love the RV-7 preset."}
        )
        self.assertEqual(res_no_email.status_code, 200)
        self.assertTrue(res_no_email.get_json().get("success"))

        # Validation test: Invalid email format missing @ (e.g. "test") returns 400
        res_bad_email = self.client.post(
            '/api/sky_art/feedback',
            json={"name": "Pilot", "email": "test", "message": "Great tool!"}
        )
        self.assertEqual(res_bad_email.status_code, 400)
        self.assertIn("@", res_bad_email.get_json().get("error", ""))

        # 2. Valid submission test
        test_msg = "Fantastic tool! Flying the RV-7 silhouette over the bay was incredible."
        res_ok = self.client.post(
            '/api/sky_art/feedback',
            headers={'X-User-ID': 'usr_tester_123', 'X-Forwarded-For': '198.51.100.42'},
            json={
                "name": "Capt. Sully",
                "email": "sully@example.com",
                "category": "Feature Request",
                "subject": "SkyArt Feedback",
                "message": test_msg,
                "diagnostics": {
                    "pointsCount": 55,
                    "artSource": "preset",
                    "speedKTAS": 160
                }
            }
        )
        self.assertEqual(res_ok.status_code, 200)
        data = res_ok.get_json()
        self.assertTrue(data.get("success"))
        self.assertTrue(data.get("saved"))
        self.assertEqual(data.get("recipient"), "vans.rv7.pilot@gmail.com")
        self.assertEqual(data.get("subject"), "SkyArt Feedback")
        self.assertIn("vans.rv7.pilot@gmail.com", data.get("mailto_url", ""))
        self.assertIn("SkyArt%20Feedback", data.get("mailto_url", ""))

        # 3. Check database record
        from app import SkyArtFeedback
        with app.app_context():
            fb = SkyArtFeedback.query.filter_by(id=data["id"]).first()
            self.assertIsNotNone(fb)
            self.assertEqual(fb.sender_name, "Capt. Sully")
            self.assertEqual(fb.sender_email, "sully@example.com")
            self.assertEqual(fb.category, "Feature Request")
            self.assertEqual(fb.subject, "SkyArt Feedback")
            self.assertEqual(fb.message, test_msg)
            self.assertEqual(fb.ip_address, "198.51.100.42")
            self.assertIn("preset", fb.diagnostics_json)

    def test_terms_of_service_routes(self):
        """Verify standalone Terms of Service pages and in-app dialog markup load cleanly."""
        res_terms = self.client.get('/terms')
        self.assertEqual(res_terms.status_code, 200)
        self.assertIn(b'Terms of Service', res_terms.data)
        self.assertIn(b'NOT FOR PRIMARY NAVIGATION', res_terms.data)
        self.assertNotIn(b'Author: N890GF', res_terms.data)

        res_alias = self.client.get('/terms-of-service')
        self.assertEqual(res_alias.status_code, 200)
        self.assertIn(b'Terms of Service', res_alias.data)

        res_home = self.client.get('/')
        self.assertEqual(res_home.status_code, 200)
        self.assertIn(b'termsOfServiceDialog', res_home.data)
        self.assertIn(b'authTermsCheck', res_home.data)
        self.assertIn(b'/terms', res_home.data)

    def test_privacy_policy_routes(self):
        """Verify standalone Privacy Policy pages and in-app dialog markup load cleanly."""
        res_privacy = self.client.get('/privacy')
        self.assertEqual(res_privacy.status_code, 200)
        self.assertIn(b'Privacy Policy', res_privacy.data)
        self.assertIn(b'scrypt', res_privacy.data)
        self.assertIn(b'skyart_uid', res_privacy.data)
        self.assertNotIn(b'Author: N890GF', res_privacy.data)

        res_alias = self.client.get('/privacy-policy')
        self.assertEqual(res_alias.status_code, 200)
        self.assertIn(b'Privacy Policy', res_alias.data)

        res_home = self.client.get('/')
        self.assertEqual(res_home.status_code, 200)
        self.assertIn(b'privacyPolicyDialog', res_home.data)
        self.assertIn(b'/privacy', res_home.data)

    def test_health_check_endpoints(self):
        """Verify /health and /healthz return 200 without cookies or [ACCESS] logs."""
        for method, path, headers in [
            ("GET", "/health", {}),
            ("GET", "/healthz", {}),
            ("HEAD", "/health", {}),
            ("GET", "/health", {"X-Forwarded-For": "172.22.0.1"}),
            ("GET", "/healthz", {"CF-Connecting-IP": "192.0.2.50"}),
        ]:
            with self.assertNoLogs(app.logger, level="INFO"):
                res = self.client.open(path, method=method, headers=headers)
            self.assertEqual(res.status_code, 200)
            if method == "GET":
                self.assertEqual(res.get_json(), {"status": "ok"})
            set_cookies = "\n".join(res.headers.getlist("Set-Cookie"))
            self.assertNotIn("skyart_uid=", set_cookies)

    def test_loopback_root_probe_not_logged_but_proxied_is(self):
        """Verify unproxied loopback GET/HEAD / probes are not logged, while proxied requests are."""
        for method in ("GET", "HEAD"):
            fresh_client = app.test_client()
            with self.assertNoLogs(app.logger, level="INFO"):
                res = fresh_client.open("/", method=method)
            self.assertEqual(res.status_code, 200)
            set_cookies = "\n".join(res.headers.getlist("Set-Cookie"))
            self.assertIn("skyart_uid=", set_cookies)

        with self.assertLogs(app.logger, level="INFO") as cm_ext:
            res_ext = self.client.get("/", headers={"X-Forwarded-For": "198.51.100.42"})
        self.assertEqual(res_ext.status_code, 200)
        self.assertIn("[ACCESS] IP: 198.51.100.42", "\n".join(cm_ext.output))

        with self.assertLogs(app.logger, level="INFO") as cm_proxied_loopback:
            res_proxied = self.client.get("/", headers={"X-Forwarded-For": "127.0.0.1"})
        self.assertEqual(res_proxied.status_code, 200)
        self.assertIn("[ACCESS] IP: 127.0.0.1", "\n".join(cm_proxied_loopback.output))

    def test_admin_insights_filters_historical_loopback_healthchecks(self):
        """Verify Admin Insights views exclude historical loopback GET/HEAD / -> 200 probes."""
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "sky_art.log")
            db_file = os.path.join(tmpdir, "missing.db")
            lines = [
                "2026-12-11 08:45:27,247 [INFO] [ACCESS] IP: 127.0.0.1 | User: Anonymous (usr_ffd9a58b3ac249d58a4fd8195555593e4) | GET / -> 200",
                "2026-12-11 08:45:57,760 [INFO] [ACCESS] IP: ::1 | User: Anonymous (usr_d6877ab8cde645c0a749f97166b5c07e) | HEAD / -> 200",
                "2026-12-11 08:46:10,100 [INFO] [ACCESS] IP: 68.189.58.242 | User: Anonymous (usr_abc12345) | GET / -> 200",
                "2026-12-11 08:47:15,200 [INFO] [ACCESS] IP: 127.0.0.1 | User: pilot@example.com | POST /api/auth/login -> 200",
            ]
            with open(log_path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")

            test_app = Flask(__name__)
            test_app.register_blueprint(create_admin_insights_blueprint(db_file, log_path))
            admin_client = test_app.test_client()
            headers = {
                "X-Auth-Proxy-Secret": "test-portal-secret",
                "X-Auth-User-Role": "admin",
            }

            with patch.dict(os.environ, {"PORTAL_PROXY_SECRET": "test-portal-secret"}):
                res_access = admin_client.get("/api/admin/views/access", headers=headers)
                self.assertEqual(res_access.status_code, 200)
                access_data = res_access.get_json()
                self.assertEqual(access_data["total"], 2)
                joined_access = "\n".join(access_data["lines"])
                self.assertIn("68.189.58.242", joined_access)
                self.assertIn("POST /api/auth/login -> 200", joined_access)
                self.assertNotIn("usr_ffd9a58b3ac249d58a4fd8195555593e4", joined_access)
                self.assertNotIn("usr_d6877ab8cde645c0a749f97166b5c07e", joined_access)

                res_ips = admin_client.get("/api/admin/views/ips", headers=headers)
                self.assertEqual(res_ips.status_code, 200)
                ip_rows = {row["ip"]: row for row in res_ips.get_json()["rows"]}
                self.assertEqual(set(ip_rows.keys()), {"68.189.58.242", "127.0.0.1"})
                self.assertEqual(ip_rows["68.189.58.242"]["requests"], 1)
                self.assertEqual(ip_rows["68.189.58.242"]["share"], "50.0%")
                self.assertEqual(ip_rows["127.0.0.1"]["requests"], 1)
                self.assertEqual(ip_rows["127.0.0.1"]["share"], "50.0%")

                res_users = admin_client.get("/api/admin/views/user-stats", headers=headers)
                self.assertEqual(res_users.status_code, 200)
                users = {row["user"] for row in res_users.get_json()["rows"]}
                self.assertEqual(users, {"Anonymous (usr_abc12345)", "pilot@example.com"})

                res_all = admin_client.get("/api/admin/views/all", headers=headers)
                self.assertEqual(res_all.status_code, 200)
                self.assertEqual(res_all.get_json()["total"], 4)

    def test_self_hosted_vendor_assets(self):
        """Verify UI pages use self-hosted vendor assets and all vendored files are served."""
        for route in ("/", "/terms", "/privacy"):
            res = self.client.get(route)
            self.assertEqual(res.status_code, 200)
            html = res.get_data(as_text=True)
            self.assertIn("/static/vendor/bootstrap/bootstrap.min.css", html)
            self.assertIn("/static/vendor/bootstrap-icons/bootstrap-icons.min.css", html)
            self.assertNotIn("cdn.jsdelivr.net", html)
            self.assertNotIn("unpkg.com", html)
            self.assertNotIn("cdnjs.cloudflare.com", html)

        vendor_paths = (
            "/static/vendor/bootstrap/bootstrap.min.css",
            "/static/vendor/bootstrap/bootstrap.bundle.min.js",
            "/static/vendor/bootstrap-icons/bootstrap-icons.min.css",
            "/static/vendor/bootstrap-icons/fonts/bootstrap-icons.woff2",
            "/static/vendor/bootstrap-icons/fonts/bootstrap-icons.woff",
            "/static/vendor/leaflet/leaflet.css",
            "/static/vendor/leaflet/leaflet.js",
            "/static/vendor/leaflet/images/marker-icon.png",
            "/static/vendor/leaflet/images/marker-icon-2x.png",
            "/static/vendor/leaflet/images/marker-shadow.png",
            "/static/vendor/leaflet/images/layers.png",
            "/static/vendor/leaflet/images/layers-2x.png",
            "/static/vendor/qrcodejs/qrcode.min.js",
            "/static/vendor/heic2any/heic2any.min.js",
        )
        for path in vendor_paths:
            with self.client.get(path) as res:
                self.assertEqual(res.status_code, 200, f"Failed to load {path}")
                self.assertGreater(len(res.data), 0, f"Empty vendor asset {path}")

    def test_stable_anonymous_user_id_and_cookie_policy(self):
        """Verify cookieless requests from the same IP+UA share one stable usr_ ID and skip static/error cookies."""
        headers_a = {
            "X-Forwarded-For": "198.51.100.88",
            "User-Agent": "SkyArtBot/1.0",
        }
        anon_re = re.compile(r"Anonymous \((usr_[0-9a-f]+)\)")

        with self.assertLogs(app.logger, level="INFO") as cm:
            c1 = app.test_client()
            res_home = c1.get("/", headers=headers_a)
            self.assertEqual(res_home.status_code, 200)
            self.assertIn("skyart_uid=", "\n".join(res_home.headers.getlist("Set-Cookie")))

            c2 = app.test_client()
            with c2.get("/static/css/sky_art.css", headers=headers_a) as res_css:
                self.assertEqual(res_css.status_code, 200)
                self.assertNotIn("skyart_uid=", "\n".join(res_css.headers.getlist("Set-Cookie")))

            c3 = app.test_client()
            res_404 = c3.get("/nonexistent-probe", headers=headers_a)
            self.assertEqual(res_404.status_code, 404)
            self.assertNotIn("skyart_uid=", "\n".join(res_404.headers.getlist("Set-Cookie")))

        ids_a = [m.group(1) for line in cm.output if (m := anon_re.search(line))]
        self.assertEqual(len(ids_a), 3)
        self.assertEqual(len(set(ids_a)), 1)

        # Different User-Agent from same IP produces a different stable ID
        with self.assertLogs(app.logger, level="INFO") as cm_b:
            c4 = app.test_client()
            res_b = c4.get("/", headers={
                "X-Forwarded-For": "198.51.100.88",
                "User-Agent": "OtherBrowser/2.0",
            })
            self.assertEqual(res_b.status_code, 200)
        ids_b = [m.group(1) for line in cm_b.output if (m := anon_re.search(line))]
        self.assertEqual(len(ids_b), 1)
        self.assertNotEqual(ids_b[0], ids_a[0])

        # X-User-ID header from localStorage syncs stale skyart_uid cookie
        sync_client = app.test_client()
        sync_client.get("/", headers=headers_a)
        res_sync = sync_client.get(
            "/api/sky_art/home_airport",
            headers={**headers_a, "X-User-ID": "usr_synced_1234"},
        )
        self.assertEqual(res_sync.status_code, 200)
        self.assertIn("skyart_uid=usr_synced_1234", "\n".join(res_sync.headers.getlist("Set-Cookie")))


if __name__ == '__main__':
    unittest.main()

