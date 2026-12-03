"""Security and public-workflow authorization tests for CricScorer."""

import json
import os
import unittest

import app as flask_app
import database
from admin import DEFAULT_ADMIN_PASS, DEFAULT_ADMIN_USER, ensure_admin_table_seeded


class TestAdminAndPublicAuthorization(unittest.TestCase):
    def setUp(self):
        # Keep isolated SQLite test DB via TESTING env var while exercising
        # app.config['TESTING'] = False in production-auth checks.
        os.environ["TESTING"] = "1"
        self.app = flask_app.app
        self.prev_testing = self.app.config.get("TESTING")
        self.prev_secret = self.app.secret_key
        self.prev_secret_cfg = self.app.config.get("SESSION_SECRET_CONFIGURED")
        self.prev_secure = self.app.config.get("SESSION_COOKIE_SECURE")

        self.app.secret_key = "test-production-secret-key"
        self.app.config["SESSION_SECRET_CONFIGURED"] = True
        self.app.config["SESSION_COOKIE_SECURE"] = False
        self.app.config["TESTING"] = False

        database.init_db()
        database.seed_db()
        ensure_admin_table_seeded()
        self.client = self.app.test_client()

    def tearDown(self):
        self.app.config["TESTING"] = self.prev_testing
        self.app.secret_key = self.prev_secret
        self.app.config["SESSION_SECRET_CONFIGURED"] = self.prev_secret_cfg
        self.app.config["SESSION_COOKIE_SECURE"] = self.prev_secure

    def test_no_auto_authentication_on_admin_routes_when_testing_is_false(self):
        protected_get_routes = [
            "/admin",
            "/admin/",
            "/admin/dashboard",
            "/admin/players",
            "/admin/players/new",
            "/admin/teams",
            "/admin/tournaments",
            "/admin/matches",
            "/admin/awards",
            "/admin/rankings",
            "/admin/inactivity",
            "/admin/data-health",
            "/admin/backups",
            "/admin/backups/export",
            "/admin/audit-log",
            "/admin/search",
            "/admin/statistics",
            "/admin/ai-chat",
        ]
        for path in protected_get_routes:
            resp = self.client.get(path, follow_redirects=False)
            self.assertEqual(resp.status_code, 302, f"Expected 302 for {path}, got {resp.status_code}")
            self.assertIn("/admin/login", resp.headers.get("Location", ""), f"Expected login redirect for {path}")
            with self.client.session_transaction() as sess:
                self.assertFalse(sess.get("admin_logged_in"), f"Auto-login occurred on {path}")
                self.assertFalse(sess.get("admin_authenticated"), f"Auto-auth occurred on {path}")

    def test_unauthenticated_admin_write_delete_and_api_operations_blocked(self):
        post_html_routes = [
            "/admin/players/new",
            "/admin/players/1/edit",
            "/admin/players/1/delete",
            "/admin/teams/new",
            "/admin/teams/1/edit",
            "/admin/teams/1/delete",
            "/admin/tournaments/new",
            "/admin/tournaments/1/edit",
            "/admin/tournaments/1/delete",
            "/admin/matches/1/end",
            "/admin/matches/1/rebuild",
            "/admin/matches/1/delete",
            "/admin/deliveries/1/edit",
            "/admin/deliveries/1/delete",
            "/admin/matches/1/awards",
            "/admin/rankings/recalculate",
            "/admin/data-health/heal",
            "/admin/backups/import",
            "/admin/backups/sync_firestore",
            "/admin/audit-log/clear",
            "/admin/statistics/calculate/most_runs",
        ]
        for path in post_html_routes:
            resp = self.client.post(path, data={}, follow_redirects=False)
            self.assertEqual(resp.status_code, 302, f"Expected 302 for POST {path}, got {resp.status_code}")
            self.assertIn("/admin/login", resp.headers.get("Location", ""), f"Expected login redirect for POST {path}")

        api_calls = [
            ("POST", "/admin/api/ai/chat"),
            ("GET", "/admin/api/ai/conversations"),
            ("GET", "/admin/api/ai/history/conv_1"),
            ("DELETE", "/admin/api/ai/history/conv_1"),
            ("POST", "/admin/api/ai/clear"),
            ("GET", "/admin/api/ai/status"),
        ]
        for method, path in api_calls:
            resp = self.client.open(path, method=method, json={}, follow_redirects=False)
            self.assertEqual(resp.status_code, 401, f"Expected 401 for {method} {path}, got {resp.status_code}")

    def test_quick_login_bypass_removed_and_forged_partial_session_rejected(self):
        for method in ("GET", "POST"):
            resp = self.client.open("/admin/quick-login", method=method, follow_redirects=False)
            self.assertEqual(resp.status_code, 404)
            with self.client.session_transaction() as sess:
                self.assertFalse(sess.get("admin_logged_in"))
                self.assertFalse(sess.get("admin_authenticated"))

        with self.client.session_transaction() as sess:
            sess["admin_logged_in"] = True
            sess["admin_user"] = "admin"
        resp = self.client.get("/admin/dashboard", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login", resp.headers.get("Location", ""))

    def test_login_page_does_not_expose_password_and_blocks_open_redirect(self):
        resp = self.client.get("/admin/login")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(b"admin123", resp.data)
        self.assertNotIn(b"quick-login", resp.data)

        login_resp = self.client.post(
            "/admin/login?next=https://evil.example.com/phish",
            data={"username": DEFAULT_ADMIN_USER, "password": DEFAULT_ADMIN_PASS},
            follow_redirects=False,
        )
        self.assertEqual(login_resp.status_code, 302)
        self.assertNotIn("evil.example.com", login_resp.headers.get("Location", ""))

    def test_legitimate_admin_login_and_logout_flow(self):
        bad = self.client.post(
            "/admin/login",
            data={"username": DEFAULT_ADMIN_USER, "password": "wrong-password"},
            follow_redirects=True,
        )
        self.assertEqual(bad.status_code, 200)
        self.assertIn(b"Invalid admin username or password", bad.data)

        ok = self.client.post(
            "/admin/login",
            data={"username": DEFAULT_ADMIN_USER, "password": DEFAULT_ADMIN_PASS},
            follow_redirects=False,
        )
        self.assertEqual(ok.status_code, 302)
        self.assertIn("/admin", ok.headers.get("Location", ""))

        self.assertEqual(self.client.get("/admin/dashboard").status_code, 200)
        self.assertEqual(self.client.get("/admin/backups").status_code, 200)

        out = self.client.get("/admin/logout", follow_redirects=False)
        self.assertEqual(out.status_code, 302)
        after_out = self.client.get("/admin/dashboard", follow_redirects=False)
        self.assertEqual(after_out.status_code, 302)
        self.assertIn("/admin/login", after_out.headers.get("Location", ""))

    def test_public_match_creation_and_full_scoring_workflow_without_admin_login(self):
        # 1. Create players publicly (GET form + POST)
        self.assertEqual(self.client.get("/player/create").status_code, 200)
        player_ids = []
        for idx in range(1, 6):
            r = self.client.post(
                "/player/create",
                data={
                    "name": f"Public Player {idx}",
                    "batting_style": "Right-hand bat",
                    "bowling_style": "Right-arm medium",
                },
                follow_redirects=False,
            )
            self.assertEqual(r.status_code, 302)
            self.assertIn("/player/", r.headers.get("Location", ""))
            player_ids.append(int(r.headers["Location"].rstrip("/").split("/")[-1]))

        # 2. Create teams publicly + add player to team
        self.assertEqual(self.client.get("/team/create").status_code, 200)
        r_t1 = self.client.post(
            "/team/create",
            data={"name": "Public Alpha", "players": [str(player_ids[0]), str(player_ids[1])]},
            follow_redirects=False,
        )
        self.assertEqual(r_t1.status_code, 302)
        t1_id = int(r_t1.headers["Location"].rstrip("/").split("/")[-1])

        r_add = self.client.post(
            f"/team/{t1_id}/add_player",
            data={"existing_player_id": str(player_ids[4])},
            follow_redirects=False,
        )
        self.assertEqual(r_add.status_code, 302)

        r_t2 = self.client.post(
            "/team/create",
            data={"name": "Public Beta", "players": [str(player_ids[2]), str(player_ids[3])]},
            follow_redirects=False,
        )
        self.assertEqual(r_t2.status_code, 302)
        t2_id = int(r_t2.headers["Location"].rstrip("/").split("/")[-1])

        # 3. Create tournament publicly
        r_tour = self.client.post(
            "/tournaments",
            data={"name": "Public Cup", "win_points": "2", "tie_points": "1", "nr_points": "1", "teams": [str(t1_id), str(t2_id)]},
            follow_redirects=False,
        )
        self.assertEqual(r_tour.status_code, 302)
        self.assertIn("/tournament/", r_tour.headers.get("Location", ""))

        # 4. Create match publicly
        self.assertEqual(self.client.get("/match/create").status_code, 200)
        r_m = self.client.post(
            "/match/create",
            data={
                "team1": str(t1_id),
                "team2": str(t2_id),
                "format": "T20",
                "overs_limit": "5",
                "ground": "Public Ground",
                "match_date": "2026-12-03",
                "match_time": "10:00",
                "team1_squad": [str(player_ids[0]), str(player_ids[1])],
                "team2_squad": [str(player_ids[2]), str(player_ids[3])],
            },
            follow_redirects=False,
        )
        self.assertEqual(r_m.status_code, 302)
        self.assertIn("/toss", r_m.headers.get("Location", ""))
        match_id = int(r_m.headers["Location"].split("/match/")[1].split("/")[0])

        # 5. Toss + crease setup publicly
        self.assertEqual(self.client.get(f"/match/{match_id}/toss").status_code, 200)
        r_toss = self.client.post(
            f"/match/{match_id}/toss",
            data={"toss_winner": str(t1_id), "toss_decision": "bat"},
            follow_redirects=False,
        )
        self.assertEqual(r_toss.status_code, 302)
        self.assertEqual(self.client.get(f"/match/{match_id}/setup_crease").status_code, 200)
        r_crease = self.client.post(
            f"/match/{match_id}/setup_crease",
            data={
                "striker": str(player_ids[0]),
                "non_striker": str(player_ids[1]),
                "bowler": str(player_ids[2]),
            },
            follow_redirects=False,
        )
        self.assertEqual(r_crease.status_code, 302)

        # 6. Access scoring console + score + undo + change bowler/batsman + substitute + 2nd innings + end match
        self.assertEqual(self.client.get(f"/match/{match_id}/score").status_code, 200)
        st0 = json.loads(self.client.get(f"/api/match/{match_id}/state").data.decode("utf-8"))
        inn1_id = st0["innings"][0]["innings_id"]

        r_del = self.client.post(
            f"/api/match/{match_id}/delivery",
            json={
                "innings_id": inn1_id,
                "over_number": 1,
                "ball_of_over": 1,
                "delivery_count": 1,
                "striker_id": player_ids[0],
                "non_striker_id": player_ids[1],
                "bowler_id": player_ids[2],
                "runs_batter": 4,
                "runs_extras": 0,
                "extra_type": None,
                "is_legal": 1,
                "is_wicket": 0,
                "wicket_type": None,
                "player_dismissed_id": None,
                "fielder_id": None,
                "is_bowler_wicket": 0,
                "commentary": "Public boundary",
            },
        )
        self.assertEqual(r_del.status_code, 200)

        r_undo = self.client.post(f"/api/match/{match_id}/undo", json={"innings_id": inn1_id})
        self.assertEqual(r_undo.status_code, 200)

        r_cb = self.client.post(
            f"/api/match/{match_id}/change_bowler",
            json={"innings_id": inn1_id, "bowler_id": player_ids[3]},
        )
        self.assertEqual(r_cb.status_code, 200)

        r_cbat = self.client.post(
            f"/api/match/{match_id}/change_batsman",
            json={"innings_id": inn1_id, "striker_id": player_ids[1], "non_striker_id": player_ids[0]},
        )
        self.assertEqual(r_cbat.status_code, 200)

        r_sub = self.client.post(
            f"/api/match/{match_id}/substitute_player",
            json={"outgoing_id": player_ids[1], "incoming_id": player_ids[4], "team_id": t1_id},
        )
        self.assertEqual(r_sub.status_code, 200)

        r_inn2 = self.client.post(
            f"/api/match/{match_id}/start_second_innings",
            json={"striker_id": player_ids[2], "non_striker_id": player_ids[3], "bowler_id": player_ids[0]},
        )
        self.assertEqual(r_inn2.status_code, 200)

        r_end = self.client.post(
            f"/api/match/{match_id}/end_match",
            json={"outcome_type": "completed"},
        )
        self.assertEqual(r_end.status_code, 200)

        # Ensure public workflow never silently created an admin session
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get("admin_logged_in"))
            self.assertFalse(sess.get("admin_authenticated"))

        # And admin routes remain blocked for this same public client
        self.assertEqual(self.client.get("/admin/dashboard", follow_redirects=False).status_code, 302)


if __name__ == "__main__":
    unittest.main()
