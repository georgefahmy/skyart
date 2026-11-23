#!/usr/bin/env python3
"""
Unit and integration tests for SkyArt user authentication, registration,
password validation, session persistence, drawing isolation, and rate limiting.
"""

import json
import os
import unittest
from app import (
    app,
    db,
    SkyArtUser,
    SkyArtDrawing,
    SkyArtPasswordResetToken,
    SkyArtAlert,
    _rate_limit_records,
    _alert_email_cooldowns,
    _scanner_404_records,
    _scanner_burst_cooldowns,
)


class SkyArtAuthTestCase(unittest.TestCase):
    def setUp(self):
        # Configure app for testing with an isolated in-memory or temporary database
        app.config["TESTING"] = True
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        app.config["WTF_CSRF_ENABLED"] = False
        app.config["SECRET_KEY"] = "test-secret-key-123456"
        self.client = app.test_client()

        with app.app_context():
            db.create_all()

        # Clear rate limit & alert tracking records between tests
        _rate_limit_records.clear()
        _alert_email_cooldowns.clear()
        _scanner_404_records.clear()
        _scanner_burst_cooldowns.clear()

    def tearDown(self):
        with app.app_context():
            db.session.rollback()
            try:
                SkyArtUser.query.delete()
                SkyArtDrawing.query.delete()
                SkyArtAlert.query.delete()
                db.session.commit()
            except Exception:
                pass

    # --- Registration Tests ---

    def test_registration_success(self):
        """Registering with a valid email, strong password, and Terms acceptance must succeed and create a session."""
        payload = {
            "email": "pilot1@example.com",
            "password": "ValidPassword123!",
            "rememberMe": True,
            "termsAccepted": True
        }
        res = self.client.post("/api/auth/register", json=payload)
        self.assertEqual(res.status_code, 201)
        data = res.get_json()
        self.assertEqual(data.get("status"), "success")
        self.assertIn("user", data)
        self.assertEqual(data["user"]["email"], "pilot1@example.com")
        self.assertIsNotNone(data["user"].get("termsAcceptedAt"))
        self.assertEqual(data["user"].get("termsVersion"), "1.0")

        # Verify current user session via /api/auth/me
        me_res = self.client.get("/api/auth/me")
        self.assertEqual(me_res.status_code, 200)
        me_data = me_res.get_json()
        self.assertTrue(me_data.get("authenticated"))
        self.assertEqual(me_data["user"]["email"], "pilot1@example.com")

    def test_registration_requires_terms_acceptance(self):
        """Registration must fail without explicit Terms of Service acceptance and succeed with it."""
        # 1. Missing termsAccepted
        res_missing = self.client.post("/api/auth/register", json={
            "email": "noterms1@example.com",
            "password": "ValidPassword123!"
        })
        self.assertEqual(res_missing.status_code, 400)
        self.assertIn("Terms of Service", res_missing.get_json().get("message", ""))

        # 2. termsAccepted explicitly False
        res_false = self.client.post("/api/auth/register", json={
            "email": "noterms2@example.com",
            "password": "ValidPassword123!",
            "termsAccepted": False
        })
        self.assertEqual(res_false.status_code, 400)
        self.assertIn("Terms of Service", res_false.get_json().get("message", ""))

        # 3. termsAccepted explicitly True succeeds and records timestamp & version
        res_ok = self.client.post("/api/auth/register", json={
            "email": "acceptedterms@example.com",
            "password": "ValidPassword123!",
            "termsAccepted": True
        })
        self.assertEqual(res_ok.status_code, 201)
        user_data = res_ok.get_json()["user"]
        self.assertIsNotNone(user_data.get("termsAcceptedAt"))
        self.assertEqual(user_data.get("termsVersion"), "1.0")

    def test_registration_invalid_email(self):
        """Malformed emails must be rejected with 400 Bad Request."""
        for bad_email in ["notanemail", "pilot@", "pilot@domain", "@domain.com", ""]:
            res = self.client.post("/api/auth/register", json={
                "email": bad_email,
                "password": "ValidPassword123!",
                "termsAccepted": True
            })
            self.assertEqual(res.status_code, 400, f"Expected 400 for bad email: {bad_email}")

    def test_registration_weak_passwords(self):
        """Passwords not meeting strength criteria must be rejected with 400 Bad Request."""
        weak_passwords = [
            ("short1!", "too short"),
            ("nouppercase123!", "missing uppercase"),
            ("NOLOWERCASE123!", "missing lowercase"),
            ("NoNumbersHere!", "missing number"),
            ("NoSpecialChar123", "missing special character")
        ]
        for pw, reason in weak_passwords:
            res = self.client.post("/api/auth/register", json={
                "email": f"test_{reason.replace(' ', '_')}@example.com",
                "password": pw,
                "termsAccepted": True
            })
            self.assertEqual(res.status_code, 400, f"Expected 400 for {reason}: {pw}")

    def test_registration_duplicate_email(self):
        """Attempting to register with an already existing email must return 409 Conflict."""
        payload = {
            "email": "duplicate@example.com",
            "password": "Password123!",
            "termsAccepted": True
        }
        res1 = self.client.post("/api/auth/register", json=payload)
        self.assertEqual(res1.status_code, 201)

        res2 = self.client.post("/api/auth/register", json=payload)
        self.assertEqual(res2.status_code, 409)
        data = res2.get_json()
        self.assertIn("already exists", data.get("message", ""))

    # --- Login & Logout Tests ---

    def test_login_success_and_logout(self):
        """Logging in with correct credentials must succeed, and logging out clears session."""
        # 1. Register user
        reg_payload = {
            "email": "rv7pilot@example.com",
            "password": "SuperSecretPass99#",
            "rememberMe": True,
            "termsAccepted": True
        }
        self.client.post("/api/auth/register", json=reg_payload)

        # 2. Logout
        logout_res = self.client.post("/api/auth/logout")
        self.assertEqual(logout_res.status_code, 200)

        # Confirm unauthenticated
        me_res = self.client.get("/api/auth/me")
        self.assertEqual(me_res.status_code, 401)

        # 3. Log in again
        login_res = self.client.post("/api/auth/login", json={
            "email": "rv7pilot@example.com",
            "password": "SuperSecretPass99#",
            "rememberMe": False
        })
        self.assertEqual(login_res.status_code, 200)
        self.assertEqual(login_res.get_json()["user"]["email"], "rv7pilot@example.com")

        # Confirm authenticated again
        me_res2 = self.client.get("/api/auth/me")
        self.assertEqual(me_res2.status_code, 200)
        self.assertTrue(me_res2.get_json()["authenticated"])

    def test_login_invalid_password(self):
        """Login with wrong password must return 401 Unauthorized."""
        self.client.post("/api/auth/register", json={
            "email": "wrongpass@example.com",
            "password": "CorrectPassword123$",
            "termsAccepted": True
        })
        self.client.post("/api/auth/logout")

        res = self.client.post("/api/auth/login", json={
            "email": "wrongpass@example.com",
            "password": "IncorrectPassword999!"
        })
        self.assertEqual(res.status_code, 401)
        self.assertIn("Invalid email or password", res.get_json()["message"])

    def test_login_nonexistent_email(self):
        """Login with nonexistent email must return 401 Unauthorized."""
        res = self.client.post("/api/auth/login", json={
            "email": "nobody@example.com",
            "password": "AnyPassword123!"
        })
        self.assertEqual(res.status_code, 401)

    # --- Drawing Protection & Isolation Tests ---

    def test_unauthenticated_drawing_access_blocked(self):
        """Unauthenticated requests to get/save drawings must be rejected with 401."""
        get_res = self.client.get("/api/sky_art/drawings")
        self.assertEqual(get_res.status_code, 401)

        post_res = self.client.post("/api/sky_art/drawings", json={
            "name": "Secret Route",
            "basePoints": [{"x": 0, "y": 0}, {"x": 10, "y": 10}]
        })
        self.assertEqual(post_res.status_code, 401)

    def test_drawing_isolation_between_users(self):
        """User A's drawings must never be visible or editable by User B."""
        # User A registers & creates a drawing
        self.client.post("/api/auth/register", json={
            "email": "userA@example.com",
            "password": "PasswordUserA1!",
            "termsAccepted": True
        })
        draw_res = self.client.post("/api/sky_art/drawings", json={
            "id": "art_user_a_1",
            "name": "User A Diamond",
            "basePoints": [{"x": 0, "y": 0}, {"x": 10, "y": 10}, {"x": 20, "y": 0}, {"x": 0, "y": 0}]
        })
        self.assertEqual(draw_res.status_code, 200)

        # User A sees 1 drawing
        drawings_a = self.client.get("/api/sky_art/drawings").get_json()
        self.assertEqual(len(drawings_a), 1)
        self.assertEqual(drawings_a[0]["name"], "User A Diamond")

        # User A logs out
        self.client.post("/api/auth/logout")

        # User B registers
        self.client.post("/api/auth/register", json={
            "email": "userB@example.com",
            "password": "PasswordUserB2!",
            "termsAccepted": True
        })

        # User B sees 0 drawings
        drawings_b = self.client.get("/api/sky_art/drawings").get_json()
        self.assertEqual(len(drawings_b), 0)

        # User B cannot delete User A's drawing
        del_res = self.client.delete("/api/sky_art/drawings/art_user_a_1")
        self.assertEqual(del_res.status_code, 403)

    # --- Local Drawing Migration Tests ---

    def test_drawing_migration_to_user_account(self):
        """Anonymous or local browser drawings migrate cleanly into newly authenticated user account."""
        self.client.post("/api/auth/register", json={
            "email": "migrator@example.com",
            "password": "MigratePassword1!",
            "termsAccepted": True
        })

        local_drawings = [
            {
                "id": "art_local_1",
                "name": "Local RV-7 Outline",
                "basePoints": [{"x": 1, "y": 1}, {"x": 5, "y": 5}],
                "aspectRatio": 1.0,
                "sizeNM": 15.0
            },
            {
                "id": "art_local_2",
                "name": "Local Heart Shape",
                "basePoints": [{"x": 2, "y": 2}, {"x": 6, "y": 6}],
                "aspectRatio": 1.2,
                "sizeNM": 10.0
            }
        ]

        migrate_res = self.client.post("/api/sky_art/drawings/migrate", json={"drawings": local_drawings})
        self.assertEqual(migrate_res.status_code, 200)
        self.assertEqual(migrate_res.get_json()["importedCount"], 2)

        # Check drawings list for user
        user_drawings = self.client.get("/api/sky_art/drawings").get_json()
        self.assertEqual(len(user_drawings), 2)
        names = {d["name"] for d in user_drawings}
        self.assertIn("Local RV-7 Outline", names)
        self.assertIn("Local Heart Shape", names)

    # --- Rate Limiting Tests ---

    def test_rate_limiting_login_endpoint(self):
        """Exceeding max login attempts within sliding window returns 429 Too Many Requests."""
        for _ in range(15):
            res = self.client.post("/api/auth/login", json={
                "email": "nonexistent@example.com",
                "password": "Password123!"
            })
            self.assertEqual(res.status_code, 401)

        # 16th attempt should be rate limited
        blocked_res = self.client.post("/api/auth/login", json={
            "email": "nonexistent@example.com",
            "password": "Password123!"
        })
        self.assertEqual(blocked_res.status_code, 429)
        self.assertIn("Too many login attempts", blocked_res.get_json()["message"])

    # --- Pilot Profile Tests ---

    def test_profile_requires_authentication(self):
        """Unauthenticated profile access returns 401 Unauthorized."""
        res_get = self.client.get("/api/user/profile")
        self.assertEqual(res_get.status_code, 401)

        res_post = self.client.post("/api/user/profile", json={"pilotName": "Capt. Test"})
        self.assertEqual(res_post.status_code, 401)

    def test_profile_update_and_retrieval(self):
        """Authenticated user can save optional pilot profile and retrieve it."""
        self.client.post("/api/auth/register", json={
            "email": "profilepilot@example.com",
            "password": "StrongPassword123!",
            "termsAccepted": True
        })

        profile_payload = {
            "pilotName": "Geoff Fahmy",
            "tailNumber": "N890GF",
            "homeAirport": "KSQL",
            "aircraftType": "Van's RV-7"
        }
        update_res = self.client.post("/api/user/profile", json=profile_payload)
        self.assertEqual(update_res.status_code, 200)
        data = update_res.get_json()
        self.assertEqual(data["status"], "success")
        user = data["user"]
        self.assertEqual(user["pilotName"], "Geoff Fahmy")
        self.assertEqual(user["tailNumber"], "N890GF")
        self.assertEqual(user["homeAirport"], "KSQL")
        self.assertEqual(user["aircraftType"], "Van's RV-7")

        # Verify via GET /api/user/profile
        get_res = self.client.get("/api/user/profile")
        self.assertEqual(get_res.status_code, 200)
        profile_data = get_res.get_json()["profile"]
        self.assertEqual(profile_data["pilotName"], "Geoff Fahmy")
        self.assertEqual(profile_data["tailNumber"], "N890GF")
        self.assertEqual(profile_data["homeAirport"], "KSQL")
        self.assertEqual(profile_data["aircraftType"], "Van's RV-7")

        # Verify via GET /api/auth/me
        me_res = self.client.get("/api/auth/me")
        self.assertEqual(me_res.status_code, 200)
        me_user = me_res.get_json()["user"]
        self.assertEqual(me_user["pilotName"], "Geoff Fahmy")
        self.assertEqual(me_user["tailNumber"], "N890GF")

    def test_profile_home_airport_sync(self):
        """Setting home airport in profile automatically synchronizes user's home airport."""
        self.client.post("/api/auth/register", json={
            "email": "syncpilot@example.com",
            "password": "StrongPassword123!",
            "termsAccepted": True
        })

        self.client.post("/api/user/profile", json={
            "pilotName": "Bay Pilot",
            "homeAirport": "KPAO"
        })

        home_res = self.client.get("/api/sky_art/home_airport")
        self.assertEqual(home_res.status_code, 200)
        home_data = home_res.get_json()
        self.assertEqual(home_data["status"], "success")
        self.assertEqual(home_data["airport"]["icao"], "KPAO")

    # --- Password Reset & Change Verification Tests ---

    def test_password_reset_forgot_flow_success(self):
        """Logged-out user can request a 6-digit code via email and reset their password."""
        self.client.post("/api/auth/register", json={
            "email": "forgotpilot@example.com",
            "password": "OldPassword123!",
            "termsAccepted": True
        })
        self.client.post("/api/auth/logout")

        # Request verification code
        req_res = self.client.post("/api/auth/password-reset/request", json={
            "email": "forgotpilot@example.com"
        })
        self.assertEqual(req_res.status_code, 200)
        req_data = req_res.get_json()
        self.assertEqual(req_data.get("status"), "success")
        code = req_data.get("debug_code")
        self.assertIsNotNone(code)
        self.assertEqual(len(code), 6)

        # Verify code and update password
        verify_res = self.client.post("/api/auth/password-reset/verify", json={
            "email": "forgotpilot@example.com",
            "code": code,
            "new_password": "NewBrandPassword456$"
        })
        self.assertEqual(verify_res.status_code, 200)
        self.assertEqual(verify_res.get_json()["status"], "success")

        # Old password must now fail
        self.client.post("/api/auth/logout")
        fail_login = self.client.post("/api/auth/login", json={
            "email": "forgotpilot@example.com",
            "password": "OldPassword123!"
        })
        self.assertEqual(fail_login.status_code, 401)

        # New password must succeed
        ok_login = self.client.post("/api/auth/login", json={
            "email": "forgotpilot@example.com",
            "password": "NewBrandPassword456$"
        })
        self.assertEqual(ok_login.status_code, 200)

    def test_password_change_logged_in_flow(self):
        """Logged-in user requires correct current password + email code to change password."""
        self.client.post("/api/auth/register", json={
            "email": "loggedin@example.com",
            "password": "InitialPass123!",
            "termsAccepted": True
        })

        # Request code (uses current session user)
        req_res = self.client.post("/api/auth/password-reset/request", json={})
        self.assertEqual(req_res.status_code, 200)
        code = req_res.get_json().get("debug_code")

        # Fails if current password is incorrect
        wrong_curr = self.client.post("/api/auth/password-reset/verify", json={
            "current_password": "WrongPassword999!",
            "code": code,
            "new_password": "UpdatedPassword789#"
        })
        self.assertEqual(wrong_curr.status_code, 400)
        self.assertIn("Incorrect current password", wrong_curr.get_json()["message"])

        # Succeeds when current password + code + new password are correct
        ok_res = self.client.post("/api/auth/password-reset/verify", json={
            "current_password": "InitialPass123!",
            "code": code,
            "new_password": "UpdatedPassword789#"
        })
        self.assertEqual(ok_res.status_code, 200)
        self.assertEqual(ok_res.get_json()["status"], "success")

    def test_password_reset_brute_force_protection(self):
        """Submitting 5 incorrect codes invalidates the token."""
        self.client.post("/api/auth/register", json={
            "email": "bruteforce@example.com",
            "password": "SecurePassword123!",
            "termsAccepted": True
        })
        self.client.post("/api/auth/logout")

        req_res = self.client.post("/api/auth/password-reset/request", json={
            "email": "bruteforce@example.com"
        })
        valid_code = req_res.get_json().get("debug_code")

        # Attempt 1-4 with wrong code
        for _ in range(4):
            res = self.client.post("/api/auth/password-reset/verify", json={
                "email": "bruteforce@example.com",
                "code": "000000",
                "new_password": "AnotherPassword123!"
            })
            self.assertEqual(res.status_code, 400)

        # 5th attempt invalidates token
        res_5 = self.client.post("/api/auth/password-reset/verify", json={
            "email": "bruteforce@example.com",
            "code": "000000",
            "new_password": "AnotherPassword123!"
        })
        self.assertEqual(res_5.status_code, 400)
        self.assertIn("invalidated", res_5.get_json()["message"])

        # Even the correct code now fails because token was invalidated
        res_valid = self.client.post("/api/auth/password-reset/verify", json={
            "email": "bruteforce@example.com",
            "code": valid_code,
            "new_password": "AnotherPassword123!"
        })
        self.assertEqual(res_valid.status_code, 400)

    def test_password_reset_complexity_enforcement(self):
        """Weak new passwords must be rejected."""
        self.client.post("/api/auth/register", json={
            "email": "complex@example.com",
            "password": "InitialPassword123!",
            "termsAccepted": True
        })
        req_res = self.client.post("/api/auth/password-reset/request", json={
            "email": "complex@example.com"
        })
        code = req_res.get_json().get("debug_code")

        # Weak password (no number or special)
        weak_res = self.client.post("/api/auth/password-reset/verify", json={
            "email": "complex@example.com",
            "code": code,
            "new_password": "weakpassword"
        })
        self.assertEqual(weak_res.status_code, 400)


if __name__ == "__main__":
    unittest.main()
