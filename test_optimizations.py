"""Tests for CricScorer 5 performance optimizations: pooling, rankings cache, incremental state, indexes, and awards."""

import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("TESTING", "1")
os.environ.setdefault("SQLITE_DB_PATH", os.path.join(tempfile.gettempdir(), "cricscorer_opt_import.db"))
os.environ.setdefault("FIRESTORE_ENABLED", "false")

import postgres_db
import database
import rankings
import awards
import cricket_statistics
import app as cric_app


def _seed_full_teams_and_match(overs_limit=20, single_batting=0):
    conn = database.get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO teams (name, logo_url) VALUES ('OptAlpha', ''), ('OptBeta', '')")
    tids = [r["id"] for r in cur.execute("SELECT id FROM teams ORDER BY id DESC LIMIT 2").fetchall()][::-1]
    pids = []
    for i in range(1, 23):
        cur.execute("INSERT INTO players (name) VALUES (?)", (f"OptPlayer_{i}",))
        pids.append(cur.lastrowid)
    t1_pids, t2_pids = pids[:11], pids[11:22]
    cur.execute(
        """
        INSERT INTO matches (team1_id, team2_id, match_format, overs_limit, ground, match_date, match_time, status, single_batting)
        VALUES (?, ?, 'T20', ?, 'Opt Ground', '2026-12-18', '18:00', 'live', ?)
        """,
        (tids[0], tids[1], overs_limit, single_batting),
    )
    mid = cur.lastrowid
    for idx, pid in enumerate(t1_pids, 1):
        cur.execute(
            "INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)",
            (mid, tids[0], pid, idx),
        )
    for idx, pid in enumerate(t2_pids, 1):
        cur.execute(
            "INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)",
            (mid, tids[1], pid, idx),
        )
    cur.execute(
        """
        INSERT INTO innings (match_id, innings_number, batting_team_id, bowling_team_id, status, current_striker_id, current_non_striker_id, current_bowler_id)
        VALUES (?, 1, ?, ?, 'ongoing', ?, ?, ?)
        """,
        (mid, tids[0], tids[1], t1_pids[0], t1_pids[1], t2_pids[10]),
    )
    inn1_id = cur.lastrowid
    cur.execute("UPDATE matches SET current_innings_id = ? WHERE id = ?", (inn1_id, mid))
    conn.commit()
    conn.close()
    return mid, inn1_id, tids[0], tids[1], t1_pids, t2_pids


class TestConnectionPooling(unittest.TestCase):
    def test_pool_reuse_rollback_and_recovery(self):
        fake_raw_1 = MagicMock()
        fake_raw_1.closed = False
        fake_pool = MagicMock()
        fake_pool.closed = False
        fake_pool.getconn.return_value = fake_raw_1

        env = {"DATABASE_URL": "postgresql://user:pass@ep-pool.neon.tech/neondb?sslmode=require"}
        with patch.dict(os.environ, env, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False), \
             patch("postgres_db._get_or_create_pg_pool", return_value=fake_pool):
            conn = postgres_db.get_postgres_connection()
            self.assertIsInstance(conn, postgres_db.PostgresConnection)
            # Closing returns to pool once (idempotent) and rolls back any uncommitted work
            conn.close()
            conn.close()
            fake_raw_1.rollback.assert_called_once()
            fake_pool.putconn.assert_called_once_with(fake_raw_1)
            fake_raw_1.close.assert_not_called()

        # Context manager error triggers rollback and returns connection to pool
        fake_raw_2 = MagicMock()
        fake_raw_2.closed = False
        fake_pool.reset_mock()
        fake_pool.getconn.return_value = fake_raw_2
        with patch.dict(os.environ, env, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False), \
             patch("postgres_db._get_or_create_pg_pool", return_value=fake_pool):
            with self.assertRaises(RuntimeError):
                with postgres_db.get_postgres_connection() as c2:
                    raise RuntimeError("boom")
            self.assertGreaterEqual(fake_raw_2.rollback.call_count, 1)
            fake_pool.putconn.assert_called_once_with(fake_raw_2)

        # Pool exhaustion raises DatabaseConnectionError cleanly
        failing_pool = MagicMock()
        failing_pool.getconn.side_effect = TimeoutError("pool exhausted")
        with patch.dict(os.environ, env, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False), \
             patch("postgres_db._get_or_create_pg_pool", return_value=failing_pool):
            with self.assertRaises(postgres_db.DatabaseConnectionError):
                postgres_db.get_postgres_connection()

    def test_pg_pool_and_direct_connect_disable_prepared_statements(self):
        fake_pool = MagicMock()
        fake_pool.closed = False
        with patch("postgres_db.ConnectionPool", return_value=fake_pool) as mock_pool_cls:
            postgres_db._PG_POOLS.clear()
            postgres_db._get_or_create_pg_pool("postgresql://u:p@ep-pooler.neon.tech/neondb?sslmode=require")
            self.assertEqual(mock_pool_cls.call_args.kwargs["kwargs"]["prepare_threshold"], None)
            postgres_db._PG_POOLS.clear()

        fake_conn = MagicMock()
        env = {"DATABASE_URL": "postgresql://u:p@ep-pooler.neon.tech/neondb?sslmode=require", "PG_POOL_DISABLED": "1"}
        with patch.dict(os.environ, env, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False), \
             patch("postgres_db.psycopg.connect", return_value=fake_conn) as mock_connect:
            postgres_db.get_postgres_connection()
            self.assertEqual(mock_connect.call_args.kwargs["prepare_threshold"], None)


class TestDatabaseIndexes(unittest.TestCase):
    def test_sqlite_indexes_and_query_plan(self):
        saved_env = {k: os.environ.get(k) for k in ("TESTING", "SQLITE_DB_PATH")}
        try:
            with tempfile.TemporaryDirectory() as td:
                db_path = os.path.join(td, "idx_test.db")
                os.environ["TESTING"] = "1"
                os.environ["SQLITE_DB_PATH"] = db_path
                database.init_db()
                conn = database.get_db_connection()
                idx_names = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                for expected in (
                    "idx_deliveries_innings_id",
                    "idx_innings_match_id",
                    "idx_substitutions_match_id",
                    "idx_match_players_player_id",
                    "idx_matches_status_id",
                ):
                    self.assertIn(expected, idx_names)

                plan = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT * FROM deliveries WHERE innings_id = ? ORDER BY id ASC",
                    (1,),
                ).fetchall()
                plan_txt = " ".join(str(tuple(r)) for r in plan)
                self.assertIn("idx_deliveries_innings_id", plan_txt)
                conn.close()
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_postgres_concurrent_index_ddl_skips_duplicates_and_repairs_invalid(self):
        fake_cur = MagicMock()
        # Simulate valid covering PK + valid innings index + INVALID deliveries index
        fake_cur.fetchall.return_value = [
            ("match_players_pkey", "match_players", "CREATE UNIQUE INDEX match_players_pkey ON public.match_players USING btree (match_id, team_id, player_id)", True),
            ("idx_innings_match_id", "innings", "CREATE INDEX idx_innings_match_id ON public.innings USING btree (match_id, innings_number)", True),
            ("idx_deliveries_innings_id", "deliveries", "CREATE INDEX idx_deliveries_innings_id ON public.deliveries USING btree (innings_id, id)", False),
        ]
        fake_conn = MagicMock()
        fake_conn.cursor.return_value.__enter__.return_value = fake_cur

        with patch("postgres_db.psycopg.connect", return_value=fake_conn) as mock_connect:
            res = postgres_db.ensure_postgres_indexes(
                database_url="postgresql://u:p@host/db",
                concurrently=True,
                dry_run=False,
            )
            mock_connect.assert_called_once_with(
                "postgresql://u:p@host/db",
                autocommit=True,
                connect_timeout=10,
                prepare_threshold=None,
            )
            self.assertIn("idx_innings_match_id", res["skipped"])
            self.assertIn("idx_deliveries_innings_id", res["invalid_detected"])
            self.assertIn("idx_deliveries_innings_id", res["reindexed"])
            self.assertTrue(
                any("REINDEX INDEX CONCURRENTLY idx_deliveries_innings_id" in s for s in res["sql"])
            )
            self.assertFalse(
                any("CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_deliveries_innings_id" in s for s in res["sql"])
            )
            fake_conn.close.assert_called_once()


class TestRankingsAndAwardsAndIncremental(unittest.TestCase):
    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in ("TESTING", "SQLITE_DB_PATH", "FIRESTORE_ENABLED")}
        self._td = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._td.name, "opt_suite.db")
        os.environ["TESTING"] = "1"
        os.environ["SQLITE_DB_PATH"] = self._db_path
        os.environ["FIRESTORE_ENABLED"] = "false"
        database.invalidate_match_state_cache()
        database.invalidate_match_awards_cache()
        rankings.invalidate_rankings_cache()
        database.init_db()
        self.client = cric_app.app.test_client()

    def tearDown(self):
        database.invalidate_match_state_cache()
        database.invalidate_match_awards_cache()
        rankings.invalidate_rankings_cache()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def _assert_state_matches_full_replay(self, match_id):
        inc = database.load_match_state(match_id)
        full = database.load_match_state(match_id, force_full_replay=True)
        self.assertEqual(inc.status, full.status)
        self.assertEqual(inc.winner_id, full.winner_id)
        self.assertEqual(inc.result_margin, full.result_margin)
        self.assertEqual(len(inc.innings), len(full.innings))
        for i1, i2 in zip(inc.innings, full.innings):
            self.assertEqual(i1.total_runs, i2.total_runs)
            self.assertEqual(i1.total_wickets, i2.total_wickets)
            self.assertEqual(i1.balls_bowled, i2.balls_bowled)
            self.assertEqual(i1.wides, i2.wides)
            self.assertEqual(i1.noballs, i2.noballs)
            self.assertEqual(i1.byes, i2.byes)
            self.assertEqual(i1.legbyes, i2.legbyes)
            self.assertEqual(i1.free_hit, i2.free_hit)
            self.assertEqual(i1.striker_id, i2.striker_id)
            self.assertEqual(i1.non_striker_id, i2.non_striker_id)
            self.assertEqual(i1.bowler_id, i2.bowler_id)
            self.assertEqual(i1.batting_scores, i2.batting_scores)
            self.assertEqual(i1.bowling_scores, i2.bowling_scores)
            self.assertEqual(i1.fielding_scores, i2.fielding_scores)
            self.assertEqual(i1.partnerships, i2.partnerships)
            self.assertEqual(i1.fall_of_wickets, i2.fall_of_wickets)

    def test_incremental_cricket_edge_cases_undo_and_edit_equivalence(self):
        mid, inn1_id, t1_id, t2_id, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=2)

        def post_ball(payload):
            resp = self.client.post(f"/api/match/{mid}/delivery", json=payload)
            self.assertEqual(resp.status_code, 200)
            self._assert_state_matches_full_replay(mid)

        # Warm cache
        self.assertEqual(self.client.get(f"/api/match/{mid}/state").status_code, 200)

        # 1. Legal dot + 1 run + wide (+2 extra) + noball (+4 off bat) + bye (2) + legbye (1) + overthrow (5) + caught wicket
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 0, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "dot"
        })
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 2, "delivery_count": 2,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 1, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "1 run"
        })
        # Wide + 2 runs (odd -> strike swaps)
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 3, "delivery_count": 3,
            "striker_id": t1_pids[1], "non_striker_id": t1_pids[0], "bowler_id": t2_pids[10],
            "runs_batter": 0, "runs_extras": 2, "extra_type": "wide", "is_legal": 0,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "wide+2"
        })
        # No-ball + 4 off bat
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 3, "delivery_count": 4,
            "striker_id": t1_pids[1], "non_striker_id": t1_pids[0], "bowler_id": t2_pids[10],
            "runs_batter": 4, "runs_extras": 0, "extra_type": "noball", "is_legal": 0,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "nb+4"
        })
        # Bye 2 (on free hit)
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 3, "delivery_count": 5,
            "striker_id": t1_pids[1], "non_striker_id": t1_pids[0], "bowler_id": t2_pids[10],
            "runs_batter": 0, "runs_extras": 2, "extra_type": "bye", "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "bye 2"
        })
        # Leg-bye 1 (swaps strike)
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 4, "delivery_count": 6,
            "striker_id": t1_pids[1], "non_striker_id": t1_pids[0], "bowler_id": t2_pids[10],
            "runs_batter": 0, "runs_extras": 1, "extra_type": "legbye", "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "lb 1"
        })
        # Overthrow 5 runs (swaps strike)
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 5, "delivery_count": 7,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 5, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "overthrow 5"
        })
        # Over-ending non-striker Run Out with explicit next_striker_id + bowler reset
        post_ball({
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 6, "delivery_count": 8,
            "striker_id": t1_pids[1], "non_striker_id": t1_pids[0], "bowler_id": t2_pids[10],
            "runs_batter": 1, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 1, "wicket_type": "run_out", "player_dismissed_id": t1_pids[0], "fielder_id": t2_pids[0],
            "new_batter_id": t1_pids[2], "next_striker_id": t1_pids[2],
            "is_bowler_wicket": 0, "commentary": "run out"
        })

        # Manual bowler change + Retired hurt
        self.assertEqual(
            self.client.post(f"/api/match/{mid}/change_bowler", json={"innings_id": inn1_id, "bowler_id": t2_pids[9]}).status_code,
            200,
        )
        post_ball({
            "innings_id": inn1_id, "over_number": 2, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[1], "non_striker_id": t1_pids[2], "bowler_id": t2_pids[9],
            "runs_batter": 0, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": "retired_hurt", "player_dismissed_id": t1_pids[1], "fielder_id": None,
            "new_batter_id": t1_pids[3], "next_striker_id": None,
            "is_bowler_wicket": 0, "commentary": "retired hurt"
        })

        # Manual strike swap + Undo
        self.assertEqual(
            self.client.post(
                f"/api/match/{mid}/change_batsman",
                json={"innings_id": inn1_id, "striker_id": t1_pids[2], "non_striker_id": t1_pids[3]},
            ).status_code,
            200,
        )
        self._assert_state_matches_full_replay(mid)

        self.assertEqual(self.client.post(f"/api/match/{mid}/undo", json={"innings_id": inn1_id}).status_code, 200)
        self._assert_state_matches_full_replay(mid)

        # Direct SQL historical delivery edit (out-of-band) automatically triggers resync
        conn = database.get_db_connection()
        conn.execute("UPDATE deliveries SET runs_batter = 6 WHERE innings_id = ? AND delivery_count = 1", (inn1_id,))
        conn.commit()
        conn.close()
        database.rebuild_and_cache_match_state(mid)
        self._assert_state_matches_full_replay(mid)

    def test_awards_live_omission_provisional_and_completed_caching(self):
        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 4, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "four"
        })

        # Normal live /state must NOT compute awards
        with patch("awards.calculate_awards", side_effect=AssertionError("Awards should not compute on live /state")) as _:
            live_state = self.client.get(f"/api/match/{mid}/state").get_json()
            self.assertIsNone(live_state["awards"])

        # Provisional awards calculated on demand via /awards
        prov = self.client.get(f"/api/match/{mid}/awards").get_json()
        self.assertTrue(prov["provisional"])
        self.assertIsNotNone(prov["awards"])
        self.assertGreater(len(prov["awards"]["performance_table"]), 0)

        # Complete match -> calculates & caches final awards; subsequent /state and /awards hit cache
        end_resp = self.client.post(f"/api/match/{mid}/end_match", json={"outcome_type": "completed"})
        self.assertEqual(end_resp.status_code, 200)

        with patch("awards.calculate_awards", side_effect=AssertionError("Cached completed awards should be served")):
            comp_state = self.client.get(f"/api/match/{mid}/state").get_json()
            self.assertIsNotNone(comp_state["awards"])
            comp_awards = self.client.get(f"/api/match/{mid}/awards").get_json()
            self.assertFalse(comp_awards["provisional"])
            self.assertEqual(comp_awards["awards"]["man_of_the_match"], comp_state["awards"]["man_of_the_match"])

        # Undo invalidates match awards cache safely
        self.client.post(f"/api/match/{mid}/undo", json={"innings_id": inn1_id})
        reopened = self.client.get(f"/api/match/{mid}/state").get_json()
        self.assertEqual(reopened["status"], "live")
        self.assertIsNone(reopened["awards"])

    def test_rankings_cache_hit_restart_hydration_and_invalidation(self):
        mid1, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        self.client.post(f"/api/match/{mid1}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 6, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "six"
        })
        self.client.post(f"/api/match/{mid1}/end_match", json={"outcome_type": "completed"})

        # After end_match, cache is already warm -> opening /rankings should NOT recalculate!
        with patch("rankings.calculate_player_rankings", side_effect=AssertionError("Rankings should be cached")) as _:
            r1 = self.client.get("/api/rankings").get_json()
            self.assertTrue(r1["success"])
            self.assertEqual(r1["data"]["total_completed_matches"], 1)

            # Simulate app restart: clear L1 memory cache only, keep L2 admin_statistics_cache
            with rankings._RANKINGS_CACHE_LOCK:
                rankings._RANKINGS_MEMORY_CACHE["data"] = None
                rankings._RANKINGS_MEMORY_CACHE["invalidated"] = True

            r2 = self.client.get("/api/rankings").get_json()
            self.assertTrue(r2["success"])
            self.assertEqual(r2["data"]["batsmen"], r1["data"]["batsmen"])

        # Invalidate cache (simulating historical correction) -> recomputes identically
        database.invalidate_rankings_cache()
        refreshed = database.get_player_rankings()
        uncached = rankings.calculate_player_rankings()
        self.assertEqual(refreshed["batsmen"], uncached["batsmen"])
        self.assertEqual(refreshed["bowlers"], uncached["bowlers"])
        self.assertEqual(refreshed["fielders"], uncached["fielders"])

    def test_complete_20_over_simulation_matches_full_replay(self):
        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=20)

        def run_20_overs(innings_id, bat_squad, bowl_squad):
            bat_idx = 2
            st = self.client.get(f"/api/match/{mid}/state").get_json()
            for ov in range(1, 21):
                bowler_id = bowl_squad[10 - (ov % 5)]
                if ov > 1:
                    self.client.post(f"/api/match/{mid}/change_bowler", json={"innings_id": innings_id, "bowler_id": bowler_id})
                legal = 0
                del_num = 0
                extra_flag = (ov % 4 == 0)
                while legal < 6:
                    del_num += 1
                    inn = st["innings"][st["current_innings_idx"]]
                    s_id = inn["striker"]["id"] if inn["striker"] else bat_squad[0]
                    ns_id = inn["non_striker"]["id"] if inn["non_striker"] else bat_squad[1]
                    bw_id = inn["bowler"]["id"] if inn["bowler"] else bowler_id
                    if extra_flag and legal == 2:
                        extra_flag = False
                        payload = {
                            "innings_id": innings_id, "over_number": ov, "ball_of_over": legal + 1, "delivery_count": del_num,
                            "striker_id": s_id, "non_striker_id": ns_id, "bowler_id": bw_id,
                            "runs_batter": 0, "runs_extras": 0, "extra_type": "wide" if ov % 8 == 0 else "noball",
                            "is_legal": 0, "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None,
                            "fielder_id": None, "is_bowler_wicket": 0, "commentary": "extra"
                        }
                    else:
                        legal += 1
                        is_wkt = 1 if (ov in (4, 8, 12, 16, 20) and legal == 3 and bat_idx < 11) else 0
                        new_bat = bat_squad[bat_idx] if is_wkt else None
                        if is_wkt:
                            bat_idx += 1
                        runs_b = 0 if is_wkt else (4 if legal == 6 else (1 if legal % 2 == 1 else 0))
                        payload = {
                            "innings_id": innings_id, "over_number": ov, "ball_of_over": legal, "delivery_count": del_num,
                            "striker_id": s_id, "non_striker_id": ns_id, "bowler_id": bw_id,
                            "runs_batter": runs_b, "runs_extras": 0, "extra_type": None, "is_legal": 1,
                            "is_wicket": is_wkt, "wicket_type": "caught" if is_wkt else None,
                            "player_dismissed_id": s_id if is_wkt else None,
                            "fielder_id": bowl_squad[0] if is_wkt else None,
                            "new_batter_id": new_bat, "next_striker_id": new_bat,
                            "is_bowler_wicket": 1 if is_wkt else 0, "commentary": f"Ov {ov}.{legal}"
                        }
                    r = self.client.post(f"/api/match/{mid}/delivery", json=payload)
                    self.assertEqual(r.status_code, 200)
                    if ov in (6, 15) and legal == 4 and payload["is_legal"] == 1:
                        self.client.post(f"/api/match/{mid}/undo", json={"innings_id": innings_id})
                        self.client.post(f"/api/match/{mid}/delivery", json={**payload, "runs_batter": 2})
                    st = self.client.get(f"/api/match/{mid}/state").get_json()

        run_20_overs(inn1_id, t1_pids, t2_pids)
        r2 = self.client.post(
            f"/api/match/{mid}/start_second_innings",
            json={"striker_id": t2_pids[0], "non_striker_id": t2_pids[1], "bowler_id": t1_pids[10]},
        )
        self.assertEqual(r2.status_code, 200)
        inn2_id = r2.get_json()["innings_id"]
        run_20_overs(inn2_id, t2_pids, t1_pids)

        self._assert_state_matches_full_replay(mid)

        # Compare final awards, stats & rankings against fresh uncached calculations
        final_state = self.client.get(f"/api/match/{mid}/state").get_json()
        self.assertEqual(final_state["status"], "completed")
        fresh_ms = database.load_match_state(mid, force_full_replay=True)
        fresh_awards = awards.calculate_awards(fresh_ms)
        self.assertEqual(final_state["awards"]["man_of_the_match"], fresh_awards["man_of_the_match"])
        self.assertEqual(final_state["awards"]["best_batter"], fresh_awards["best_batter"])
        self.assertEqual(final_state["awards"]["best_bowler"], fresh_awards["best_bowler"])
        self.assertEqual(final_state["awards"]["best_fielder"], fresh_awards["best_fielder"])

        cached_rk = database.get_player_rankings()
        uncached_rk = rankings.calculate_player_rankings()
        self.assertEqual(cached_rk["batsmen"], uncached_rk["batsmen"])
        self.assertEqual(cached_rk["bowlers"], uncached_rk["bowlers"])
        self.assertEqual(cached_rk["fielders"], uncached_rk["fielders"])

        most_runs = cricket_statistics.calculate_statistic("most_runs")
        self.assertTrue(len(most_runs["result"]) > 0)

    def test_match_ending_tied_abandoned_early_and_undo_preservation(self):
        # 1. Early manual completion + abandoned match preservation
        mid1, inn1_id, t1_id, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        self.client.post(f"/api/match/{mid1}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 4, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "four"
        })
        end_early = self.client.post(f"/api/match/{mid1}/end_match", json={"outcome_type": "completed"}).get_json()
        self.assertTrue(end_early["success"])
        self.assertEqual(end_early["winner_id"], t1_id)

        st1 = self.client.get(f"/api/match/{mid1}/state").get_json()
        self.assertEqual(st1["status"], "completed")
        self.assertEqual(st1["winner_id"], t1_id)
        self.assertEqual(st1["innings"][0]["status"], "completed")

        # Undo reopens completed match cleanly, add 1 ball, then mark abandoned
        self.client.post(f"/api/match/{mid1}/undo", json={"innings_id": inn1_id})
        self.client.post(f"/api/match/{mid1}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 1, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "one"
        })
        end_ab = self.client.post(f"/api/match/{mid1}/end_match", json={"outcome_type": "abandoned"}).get_json()
        self.assertEqual(end_ab["status"], "abandoned")
        self.assertIsNone(end_ab["winner_id"])

        database.rebuild_and_cache_match_state(mid1)
        st_ab = self.client.get(f"/api/match/{mid1}/state").get_json()
        self.assertEqual(st_ab["status"], "abandoned")
        self.assertIsNone(st_ab["winner_id"])
        self.assertEqual(st_ab["result_margin"], "Match abandoned (No result)")
        self.assertEqual(st_ab["innings"][0]["status"], "completed")

        # Undo also reopens abandoned match
        self.client.post(f"/api/match/{mid1}/undo", json={"innings_id": inn1_id})
        st_reopened = self.client.get(f"/api/match/{mid1}/state").get_json()
        self.assertEqual(st_reopened["status"], "live")

        # 2. Chased 2nd innings auto-winner manually overridden to TIED must stay tied
        mid2, m2_inn1, _, _, m2_t1, m2_t2 = _seed_full_teams_and_match(overs_limit=1)
        for b in range(1, 7):
            self.client.post(f"/api/match/{mid2}/delivery", json={
                "innings_id": m2_inn1, "over_number": 1, "ball_of_over": b, "delivery_count": b,
                "striker_id": m2_t1[0], "non_striker_id": m2_t1[1], "bowler_id": m2_t2[10],
                "runs_batter": 1 if b == 1 else 0, "runs_extras": 0, "extra_type": None, "is_legal": 1,
                "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
                "is_bowler_wicket": 0, "commentary": f"b{b}"
            })
        m2_inn2 = self.client.post(
            f"/api/match/{mid2}/start_second_innings",
            json={"striker_id": m2_t2[0], "non_striker_id": m2_t2[1], "bowler_id": m2_t1[10]},
        ).get_json()["innings_id"]
        self.client.post(f"/api/match/{mid2}/delivery", json={
            "innings_id": m2_inn2, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": m2_t2[0], "non_striker_id": m2_t2[1], "bowler_id": m2_t1[10],
            "runs_batter": 4, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "chase won"
        })
        end_tie = self.client.post(
            f"/api/match/{mid2}/end_match",
            json={"outcome_type": "tied", "result_margin": "Manual tie"},
        ).get_json()
        self.assertIsNone(end_tie["winner_id"])

        database.rebuild_and_cache_match_state(mid2)
        conn = database.get_db_connection()
        db_row = conn.execute("SELECT status, winner_id, result_margin FROM matches WHERE id = ?", (mid2,)).fetchone()
        conn.close()
        self.assertEqual(db_row["status"], "completed")
        self.assertIsNone(db_row["winner_id"])
        self.assertEqual(db_row["result_margin"], "Manual tie")
        st_tie = self.client.get(f"/api/match/{mid2}/state").get_json()
        self.assertIsNone(st_tie["winner_id"])
        self.assertEqual(st_tie["result_margin"], "Manual tie")

    def test_string_id_normalization_and_validation(self):
        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=2)
        self.client.get(f"/api/match/{mid}/state")  # warm cache

        # Send numeric IDs and scoring fields as strings
        res = self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": str(inn1_id),
            "over_number": "1",
            "ball_of_over": "1",
            "delivery_count": "1",
            "striker_id": str(t1_pids[0]),
            "non_striker_id": str(t1_pids[1]),
            "bowler_id": str(t2_pids[10]),
            "runs_batter": "4",
            "runs_extras": "0",
            "extra_type": "",
            "is_legal": "1",
            "is_wicket": "0",
            "wicket_type": "None",
            "player_dismissed_id": "",
            "fielder_id": "",
            "is_bowler_wicket": "0",
            "commentary": "string payload",
        })
        self.assertEqual(res.status_code, 200)
        self._assert_state_matches_full_replay(mid)

        # Invalid numeric input rejected safely with 400
        bad = self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": inn1_id,
            "striker_id": "not-an-id",
            "runs_batter": 1,
        })
        self.assertEqual(bad.status_code, 400)

    def test_admin_player_and_team_edit_invalidate_awards_cache(self):
        mid, inn1_id, t1_id, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 6, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "six"
        })
        self.client.post(f"/api/match/{mid}/end_match", json={"outcome_type": "completed"})
        initial_state = self.client.get(f"/api/match/{mid}/state").get_json()
        self.assertEqual(initial_state["awards"]["man_of_the_match"][0]["name"], "OptPlayer_1")

        # Log in as admin and rename the Man of the Match player + team
        with self.client.session_transaction() as sess:
            sess["admin_logged_in"] = True
            sess["admin_authenticated"] = True
            sess["admin_user"] = "admin"
            sess["admin_id"] = 1

        edit_player = self.client.post(
            f"/admin/players/{t1_pids[0]}/edit",
            data={"name": "OptPlayer_Renamed", "batting_style": "Right-hand bat", "bowling_style": "None"},
        )
        self.assertEqual(edit_player.status_code, 302)
        self.assertNotIn("/login", edit_player.location)

        updated_awards = self.client.get(f"/api/match/{mid}/awards").get_json()
        self.assertEqual(updated_awards["awards"]["man_of_the_match"][0]["name"], "OptPlayer_Renamed")

        # Warm awards cache again then edit team -> cache must clear cleanly
        edit_team = self.client.post(
            f"/admin/teams/{t1_id}/edit",
            data={"name": "OptAlpha_Updated", "players": [str(p) for p in t1_pids]},
        )
        self.assertEqual(edit_team.status_code, 302)
        self.assertNotIn("/login", edit_team.location)
        st_after_team = self.client.get(f"/api/match/{mid}/state").get_json()
        self.assertEqual(st_after_team["team1_name"], "OptAlpha_Updated")
        self.assertEqual(st_after_team["awards"]["man_of_the_match"][0]["name"], "OptPlayer_Renamed")


class TestPoolExhaustionRegressions(unittest.TestCase):
    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in ("TESTING", "SQLITE_DB_PATH", "FIRESTORE_ENABLED")}
        self._td = tempfile.TemporaryDirectory()
        self._db_path = os.path.join(self._td.name, "pool_reg_suite.db")
        os.environ["TESTING"] = "1"
        os.environ["SQLITE_DB_PATH"] = self._db_path
        os.environ["FIRESTORE_ENABLED"] = "false"
        database.invalidate_match_state_cache()
        database.invalidate_match_awards_cache()
        rankings.invalidate_rankings_cache()
        database.init_db()
        self.client = cric_app.app.test_client()

    def tearDown(self):
        database.invalidate_match_state_cache()
        database.invalidate_match_awards_cache()
        rankings.invalidate_rankings_cache()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            self._td.cleanup()
        except Exception:
            pass

    def _make_tracked_pool_connector(self, max_size=2):
        import threading

        lock = threading.Lock()
        state = {"in_use": 0, "max_in_use": 0, "total_acquired": 0, "total_released": 0}
        real_get_sqlite = postgres_db._get_sqlite_connection

        class TrackedConn:
            def __init__(self, inner):
                self._inner = inner
                self._closed = False

            def cursor(self):
                return self._inner.cursor()

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                if self._closed:
                    return None
                self._closed = True
                try:
                    return self._inner.close()
                finally:
                    with lock:
                        state["in_use"] -= 1
                        state["total_released"] += 1

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def acquire():
            with lock:
                if state["in_use"] >= max_size:
                    raise postgres_db.DatabaseConnectionError(
                        f"PoolTimeout: simulated pool of size {max_size} exhausted"
                    )
                state["in_use"] += 1
                state["total_acquired"] += 1
                if state["in_use"] > state["max_in_use"]:
                    state["max_in_use"] = state["in_use"]
            return TrackedConn(real_get_sqlite())

        return acquire, state

    def test_exception_and_repeated_profile_failures_do_not_exhaust_pool(self):
        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        acquire, pool_state = self._make_tracked_pool_connector(max_size=2)

        class BrokenCursor:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                if "FROM deliveries" in sql:
                    raise RuntimeError("simulated SQL failure inside get_player_profile")
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        class BrokenConn:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return BrokenCursor(self._inner.cursor())

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def failing_conn():
            return BrokenConn(acquire())

        with patch("database.get_db_connection", side_effect=failing_conn):
            for _ in range(10):
                with self.assertRaises(RuntimeError):
                    database.get_player_profile(t1_pids[0])
            self.assertEqual(pool_state["in_use"], 0)
            self.assertEqual(pool_state["total_acquired"], 10)
            self.assertEqual(pool_state["total_released"], 10)

        # Also test HTTP /api/player/<id>/profile failing repeatedly leaves 0 in-use connections
        cric_app.app.config["PROPAGATE_EXCEPTIONS"] = False
        try:
            with patch("database.get_db_connection", side_effect=failing_conn):
                for _ in range(8):
                    resp = self.client.get(f"/api/player/{t1_pids[0]}/profile")
                    self.assertEqual(resp.status_code, 500)
                self.assertEqual(pool_state["in_use"], 0)
        finally:
            cric_app.app.config["PROPAGATE_EXCEPTIONS"] = True

    def test_player_profile_postgresql_subqueries_aliased_and_valid(self):
        import re

        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        # Seed a delivery so every batting/bowling/fielding stat branch runs
        self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 4, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "four"
        })

        executed_sql = []
        orig_get_conn = database.get_db_connection

        class SpyCursor:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                pg_sql = postgres_db._convert_qmark_placeholders(sql)
                executed_sql.append(pg_sql)
                # PostgreSQL forbids unaliased subqueries in FROM (...)
                if re.search(r"\bFROM\s*\(\s*SELECT\b", pg_sql, re.IGNORECASE):
                    assert re.search(r"\)\s+AS\s+[a-z_]\w*\b", pg_sql, re.IGNORECASE), (
                        f"Unaliased FROM subquery invalid in PostgreSQL: {pg_sql}"
                    )
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        class SpyConn:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return SpyCursor(self._inner.cursor())

            def __getattr__(self, name):
                return getattr(self._inner, name)

        def spy_get_conn():
            return SpyConn(orig_get_conn())

        with patch("database.get_db_connection", side_effect=spy_get_conn):
            profile = database.get_player_profile(t1_pids[0])
            self.assertIsNotNone(profile)
            self.assertEqual(profile["batting"]["runs"], 4)
            self.assertGreaterEqual(len(executed_sql), 15)

        # Verify all 6 subquery aliases specifically exist in executed SQL
        joined_sql = "\n".join(executed_sql)
        for alias in ("bat_hundreds", "bat_fifties", "bat_thirties", "bat_zeros", "bowl_five_wkts", "bowl_three_wkts"):
            self.assertIn(f") AS {alias}", joined_sql)

    def test_warm_rankings_cache_uses_zero_db_connections(self):
        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 6, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "six"
        })
        self.client.post(f"/api/match/{mid}/end_match", json={"outcome_type": "completed"})

        # Prime warm cache
        r1 = database.get_player_rankings()
        self.assertEqual(r1["total_completed_matches"], 1)

        with patch("database.get_db_connection", side_effect=AssertionError("Warm rankings hit must not acquire DB connection")):
            r2 = database.get_player_rankings()
            self.assertEqual(r2["batsmen"], r1["batsmen"])
            api_resp = self.client.get("/api/rankings")
            self.assertEqual(api_resp.status_code, 200)
            self.assertEqual(api_resp.get_json()["data"]["batsmen"], r1["batsmen"])
            page_resp = self.client.get("/rankings")
            self.assertEqual(page_resp.status_code, 200)

    def test_concurrent_rankings_misses_singleflight_and_exception_recovery(self):
        import concurrent.futures
        import threading
        import time

        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 4, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "four"
        })
        self.client.post(f"/api/match/{mid}/end_match", json={"outcome_type": "completed"})
        database.invalidate_rankings_cache()

        orig_calc = rankings.calculate_player_rankings
        call_counter = {"count": 0}
        cnt_lock = threading.Lock()

        def slow_calc(conn=None):
            with cnt_lock:
                call_counter["count"] += 1
            time.sleep(0.12)
            return orig_calc(conn=conn)

        with patch("rankings.calculate_player_rankings", side_effect=slow_calc):
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(lambda _: database.get_player_rankings(), range(8)))

        self.assertEqual(call_counter["count"], 1)
        self.assertEqual(len(results), 8)
        for res in results:
            self.assertEqual(res["total_completed_matches"], 1)

        # Ensure exception inside calculate_player_rankings releases lock + conn cleanly
        database.invalidate_rankings_cache()
        acquire, pool_state = self._make_tracked_pool_connector(max_size=1)
        with patch("database.get_db_connection", side_effect=acquire):
            with patch("rankings.calculate_player_rankings", side_effect=RuntimeError("calc failed")):
                with self.assertRaises(RuntimeError):
                    database.get_player_rankings()
            self.assertEqual(pool_state["in_use"], 0)
            # Subsequent healthy call acquires lock & DB cleanly without deadlock
            recovered = database.get_player_rankings()
            self.assertEqual(recovered["total_completed_matches"], 1)
            self.assertEqual(pool_state["in_use"], 0)

    def test_nested_admin_helpers_and_early_returns_use_at_most_one_connection(self):
        mid, inn1_id, _, _, t1_pids, t2_pids = _seed_full_teams_and_match(overs_limit=5)
        self.client.post(f"/api/match/{mid}/delivery", json={
            "innings_id": inn1_id, "over_number": 1, "ball_of_over": 1, "delivery_count": 1,
            "striker_id": t1_pids[0], "non_striker_id": t1_pids[1], "bowler_id": t2_pids[10],
            "runs_batter": 6, "runs_extras": 0, "extra_type": None, "is_legal": 1,
            "is_wicket": 0, "wicket_type": None, "player_dismissed_id": None, "fielder_id": None,
            "is_bowler_wicket": 0, "commentary": "six"
        })
        self.client.post(f"/api/match/{mid}/end_match", json={"outcome_type": "completed"})

        with self.client.session_transaction() as sess:
            sess["admin_logged_in"] = True
            sess["admin_authenticated"] = True
            sess["admin_user"] = "admin"
            sess["admin_id"] = 1

        acquire, pool_state = self._make_tracked_pool_connector(max_size=1)
        with patch("database.get_postgres_connection", side_effect=acquire), \
             patch("postgres_db.get_postgres_connection", side_effect=acquire):
            self.assertEqual(self.client.get("/admin/awards").status_code, 200)
            self.assertEqual(self.client.get(f"/admin/matches/{mid}/awards").status_code, 200)
            self.assertEqual(
                self.client.post(
                    f"/admin/matches/{mid}/awards",
                    data={"action": "save_override", "potm_id": str(t1_pids[0]), "notes": "test"},
                ).status_code,
                302,
            )
            self.assertEqual(
                self.client.post(
                    f"/admin/matches/{mid}",
                    data={"action_type": "update_metadata", "match_format": "T20", "overs_limit": "5", "status": "completed"},
                ).status_code,
                302,
            )
            # Early return on empty player name must also close conn
            self.assertEqual(
                self.client.post(f"/admin/players/{t1_pids[0]}/edit", data={"name": "  "}).status_code,
                302,
            )

        self.assertEqual(pool_state["in_use"], 0)
        self.assertEqual(pool_state["max_in_use"], 1)

    def test_postgres_connection_idempotent_close_and_gc_finalizer(self):
        import concurrent.futures
        import gc

        fake_raw = MagicMock()
        fake_raw.closed = False
        fake_pool = MagicMock()
        pconn = postgres_db.PostgresConnection(fake_raw, pool=fake_pool)

        # Concurrent repeated .close() returns connection to pool at most once
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(lambda _: pconn.close(), range(12)))
        fake_raw.rollback.assert_called_once()
        fake_pool.putconn.assert_called_once_with(fake_raw)

        # Abandoned wrapper without .close() still releases on GC via weakref.finalize
        fake_raw_2 = MagicMock()
        fake_raw_2.closed = False
        fake_pool_2 = MagicMock()
        abandoned = postgres_db.PostgresConnection(fake_raw_2, pool=fake_pool_2)
        del abandoned
        gc.collect()
        fake_raw_2.rollback.assert_called_once()
        fake_pool_2.putconn.assert_called_once_with(fake_raw_2)


if __name__ == "__main__":
    unittest.main()
