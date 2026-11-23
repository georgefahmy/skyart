import os
import subprocess
import unittest
from unittest.mock import patch

import app as skyart_app
from app import (
    app,
    db,
    SkyArtUser,
    SkyArtDrawing,
    SkyArtAlert,
    SkyArtFeedback,
    SkyArtPasswordResetToken,
    _rate_limit_records,
    _alert_email_cooldowns,
    _scanner_404_records,
    _scanner_burst_cooldowns,
    record_security_alert,
)


class TestSecurityAndPolicyAlerts(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False
        app.config.pop("ALERT_SEND_EMAIL_IN_TESTS", None)
        app.config.pop("ALERT_SYNC_EMAIL", None)
        self.client = app.test_client()
        _rate_limit_records.clear()
        _alert_email_cooldowns.clear()
        _scanner_404_records.clear()
        _scanner_burst_cooldowns.clear()
        with app.app_context():
            db.create_all()
            SkyArtAlert.query.delete()
            SkyArtDrawing.query.delete()
            SkyArtFeedback.query.delete()
            SkyArtPasswordResetToken.query.delete()
            SkyArtUser.query.delete()
            db.session.commit()

    def tearDown(self):
        app.config.pop("ALERT_SEND_EMAIL_IN_TESTS", None)
        app.config.pop("ALERT_SYNC_EMAIL", None)
        with app.app_context():
            db.session.rollback()
            SkyArtAlert.query.delete()
            SkyArtDrawing.query.delete()
            SkyArtFeedback.query.delete()
            SkyArtPasswordResetToken.query.delete()
            SkyArtUser.query.delete()
            db.session.commit()

    def _register_and_login(self, email, password="ValidPassword123!"):
        res = self.client.post(
            "/api/auth/register",
            json={"email": email, "password": password, "termsAccepted": True},
        )
        self.assertEqual(res.status_code, 201)
        return res.get_json()["user"]

    def test_cross_user_tampering_triggers_high_alert(self):
        self._register_and_login("owner@example.com")
        save_res = self.client.post(
            "/api/sky_art/drawings",
            json={
                "id": "art_owner_only",
                "name": "Owner Star",
                "basePoints": [{"x": 0, "y": 0}, {"x": 0.5, "y": 0.5}],
            },
        )
        self.assertEqual(save_res.status_code, 200)
        self.client.post("/api/auth/logout")

        self._register_and_login("attacker@example.com")
        # 1. Overwrite attempt
        res_overwrite = self.client.post(
            "/api/sky_art/drawings",
            json={
                "id": "art_owner_only",
                "name": "Tampered",
                "basePoints": [{"x": 0, "y": 0}, {"x": -0.5, "y": -0.5}],
            },
        )
        self.assertEqual(res_overwrite.status_code, 403)

        # 2. Delete attempt
        res_delete = self.client.delete("/api/sky_art/drawings/art_owner_only")
        self.assertEqual(res_delete.status_code, 403)

        with app.app_context():
            alerts = SkyArtAlert.query.filter_by(category="cross_user_tampering").all()
            self.assertEqual(len(alerts), 2)
            for a in alerts:
                self.assertEqual(a.severity, "HIGH")
                self.assertEqual(a.user_email, "attacker@example.com")

    def test_otp_brute_force_triggers_high_alert(self):
        self._register_and_login("otp_victim@example.com")
        self.client.post("/api/auth/logout")

        req_res = self.client.post(
            "/api/auth/password-reset/request",
            json={"email": "otp_victim@example.com"},
        )
        self.assertEqual(req_res.status_code, 200)

        for _ in range(5):
            res = self.client.post(
                "/api/auth/password-reset/verify",
                json={
                    "email": "otp_victim@example.com",
                    "code": "000000",
                    "new_password": "AnotherPassword123!",
                },
            )
            self.assertEqual(res.status_code, 400)

        with app.app_context():
            alert = SkyArtAlert.query.filter_by(category="otp_brute_force").first()
            self.assertIsNotNone(alert)
            self.assertEqual(alert.severity, "HIGH")
            self.assertEqual(alert.user_email, "otp_victim@example.com")

    def test_feedback_rate_limit_and_alert(self):
        headers = {"X-Forwarded-For": "198.51.100.77"}
        for idx in range(5):
            res = self.client.post(
                "/api/sky_art/feedback",
                headers=headers,
                json={"name": "Pilot", "message": f"Great flight app #{idx}"},
            )
            self.assertEqual(res.status_code, 200)

        blocked = self.client.post(
            "/api/sky_art/feedback",
            headers=headers,
            json={"name": "Pilot", "message": "Spam feedback #6"},
        )
        self.assertEqual(blocked.status_code, 429)

        with app.app_context():
            alert = SkyArtAlert.query.filter_by(category="feedback_rate_limit").first()
            self.assertIsNotNone(alert)
            self.assertEqual(alert.severity, "MEDIUM")
            self.assertEqual(alert.ip_address, "198.51.100.77")

    def test_drawing_save_rate_limit_and_oversized_payload(self):
        self._register_and_login("heavy_artist@example.com")
        headers = {"X-Forwarded-For": "203.0.113.55"}

        # Test oversized payload guard (> 50,000 points)
        huge_points = [{"x": 0.1, "y": 0.1}] * 50001
        res_huge = self.client.post(
            "/api/sky_art/drawings",
            headers=headers,
            json={"name": "Too Big", "basePoints": huge_points},
        )
        self.assertEqual(res_huge.status_code, 400)
        self.assertIn("50,000", res_huge.get_json()["message"])

        with app.app_context():
            oversized_alert = SkyArtAlert.query.filter_by(
                category="oversized_drawing_payload"
            ).first()
            self.assertIsNotNone(oversized_alert)
            self.assertEqual(oversized_alert.severity, "MEDIUM")

        # Note: oversized request incremented the 30-save sliding window counter by 1,
        # so 29 more saves succeed and the 30th additional (31st total) hits 429.
        for i in range(29):
            res_ok = self.client.post(
                "/api/sky_art/drawings",
                headers=headers,
                json={
                    "id": f"art_rate_{i}",
                    "name": f"Route {i}",
                    "basePoints": [{"x": 0, "y": 0}, {"x": 0.3, "y": 0.3}],
                },
            )
            self.assertEqual(res_ok.status_code, 200)

        res_blocked = self.client.post(
            "/api/sky_art/drawings",
            headers=headers,
            json={
                "id": "art_rate_31",
                "name": "Route 31",
                "basePoints": [{"x": 0, "y": 0}, {"x": 0.3, "y": 0.3}],
            },
        )
        self.assertEqual(res_blocked.status_code, 429)

        with app.app_context():
            rate_alert = SkyArtAlert.query.filter_by(category="drawing_rate_limit").first()
            self.assertIsNotNone(rate_alert)
            self.assertEqual(rate_alert.severity, "MEDIUM")
            self.assertEqual(rate_alert.ip_address, "203.0.113.55")

    def test_scanner_probe_burst_alert(self):
        # Benign paths & small number of regular 404s must not trigger
        benign_headers = {"X-Forwarded-For": "192.0.2.10"}
        self.client.get("/apple-touch-icon.png", headers=benign_headers)
        self.client.get("/nonexistent-page-1", headers=benign_headers)
        self.client.get("/nonexistent-page-2", headers=benign_headers)

        with app.app_context():
            self.assertEqual(
                SkyArtAlert.query.filter_by(category="scanner_probe_burst").count(), 0
            )

        # 6 suspicious vulnerability probe 404s trigger scanner_probe_burst
        scanner_headers = {"X-Forwarded-For": "23.251.134.61"}
        probes = [
            "/env.old",
            "/env.txt",
            "/.env",
            "/actuator/metrics",
            "/telescope/requests",
            "/www.zip",
        ]
        for path in probes:
            res = self.client.get(path, headers=scanner_headers)
            self.assertEqual(res.status_code, 404)

        with app.app_context():
            alerts = SkyArtAlert.query.filter_by(category="scanner_probe_burst").all()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].severity, "MEDIUM")
            self.assertEqual(alerts[0].ip_address, "23.251.134.61")

    def test_privacy_deletion_request_and_suspicious_input_alerts(self):
        # 1. Privacy / GDPR deletion request via feedback -> HIGH alert
        res_priv = self.client.post(
            "/api/sky_art/feedback",
            headers={"X-Forwarded-For": "198.51.100.88"},
            json={
                "name": "Pilot Privacy",
                "email": "privacy.user@example.com",
                "subject": "GDPR Data Deletion",
                "message": "Please delete my account and remove all my saved drawings.",
            },
        )
        self.assertEqual(res_priv.status_code, 200)

        # 2. Suspicious script tag in saved drawing name & pilot profile -> MEDIUM alerts
        self._register_and_login("xss_tester@example.com")
        res_draw = self.client.post(
            "/api/sky_art/drawings",
            json={
                "id": "art_xss_test",
                "name": "<script>alert(1)</script> Heart",
                "basePoints": [{"x": 0, "y": 0}, {"x": 0.4, "y": 0.4}],
            },
        )
        self.assertEqual(res_draw.status_code, 200)

        res_prof = self.client.post(
            "/api/user/profile",
            json={"pilotName": "<img src=x onerror=alert(1)>"},
        )
        self.assertEqual(res_prof.status_code, 200)

        with app.app_context():
            priv_alert = SkyArtAlert.query.filter_by(category="privacy_data_request").first()
            self.assertIsNotNone(priv_alert)
            self.assertEqual(priv_alert.severity, "HIGH")

            suspicious_alerts = SkyArtAlert.query.filter_by(category="suspicious_input").all()
            self.assertEqual(len(suspicious_alerts), 2)
            for a in suspicious_alerts:
                self.assertEqual(a.severity, "MEDIUM")

    def test_alert_email_cooldown_throttling(self):
        app.config["ALERT_SEND_EMAIL_IN_TESTS"] = True
        app.config["ALERT_SYNC_EMAIL"] = True

        with patch.object(
            skyart_app, "send_email_via_smtp", return_value=(True, "OK")
        ) as mock_smtp:
            with app.app_context():
                # 1. First alert (category=A, IP=1.1.1.1) -> sends email
                a1 = record_security_alert(
                    "cross_user_tampering",
                    "First tampering attempt",
                    severity="HIGH",
                    ip_address="1.1.1.1",
                    endpoint="DELETE /api/sky_art/drawings/1",
                )
                self.assertTrue(a1.email_sent)
                self.assertEqual(mock_smtp.call_count, 1)

                # 2. Duplicate (category=A, IP=1.1.1.1) within cooldown -> DB row saved, NO email
                a2 = record_security_alert(
                    "cross_user_tampering",
                    "Second tampering attempt",
                    severity="HIGH",
                    ip_address="1.1.1.1",
                    endpoint="DELETE /api/sky_art/drawings/2",
                )
                self.assertFalse(a2.email_sent)
                self.assertEqual(mock_smtp.call_count, 1)

                # 3. Different IP (category=A, IP=2.2.2.2) -> sends email
                a3 = record_security_alert(
                    "cross_user_tampering",
                    "Tampering from another IP",
                    severity="HIGH",
                    ip_address="2.2.2.2",
                    endpoint="DELETE /api/sky_art/drawings/3",
                )
                self.assertTrue(a3.email_sent)
                self.assertEqual(mock_smtp.call_count, 2)

                # 4. Different category (category=B, IP=1.1.1.1) -> sends email
                a4 = record_security_alert(
                    "otp_brute_force",
                    "OTP lockout on same IP",
                    severity="HIGH",
                    ip_address="1.1.1.1",
                    endpoint="POST /api/auth/password-reset/verify",
                )
                self.assertTrue(a4.email_sent)
                self.assertEqual(mock_smtp.call_count, 3)

                self.assertEqual(SkyArtAlert.query.count(), 4)

    def test_view_server_logs_alerts_syntax(self):
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        sh_path = os.path.join(base_dir, "view_server_logs.sh")
        if os.path.exists(sh_path):
            res = subprocess.run(["bash", "-n", sh_path], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
