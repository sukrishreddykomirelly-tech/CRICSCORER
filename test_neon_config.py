"""Tests for strict Neon PostgreSQL configuration, error handling, and Firestore defaults."""

import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import firestore_db
import firestore_scoring
import postgres_db


SAMPLE_SA_JSON = json.dumps({
    "type": "service_account",
    "project_id": "test-project",
    "private_key": "-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----\n",
    "client_email": "test@test-project.iam.gserviceaccount.com",
    "token_uri": "https://oauth2.googleapis.com/token",
})


class TestNeonStrictConfig(unittest.TestCase):
    def test_missing_database_url_in_production_raises_configuration_error(self):
        env = {"RENDER": "true", "DATABASE_URL": ""}
        with patch.dict(os.environ, env, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False):
            with self.assertRaises(postgres_db.DatabaseConfigurationError) as ctx:
                postgres_db.get_postgres_connection()
            self.assertIn("DATABASE_URL is not set in production", str(ctx.exception))

    def test_neon_connection_failure_raises_connection_error_without_sqlite_fallback(self):
        env = {"DATABASE_URL": "postgresql://user:pass@ep-broken.neon.tech/neondb?sslmode=require"}
        with patch.dict(os.environ, env, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False), \
             patch("postgres_db.psycopg.connect", side_effect=RuntimeError("connection refused")):
            with self.assertRaises(postgres_db.DatabaseConnectionError) as ctx:
                postgres_db.get_postgres_connection()
            self.assertIn("Failed to connect to Neon PostgreSQL database", str(ctx.exception))

    def test_successful_neon_connection_returns_postgres_connection(self):
        env = {"DATABASE_URL": "postgresql://user:pass@ep-ok.neon.tech/neondb?sslmode=require"}
        fake_raw = object()
        with patch.dict(os.environ, env, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False), \
             patch("postgres_db.psycopg.connect", return_value=fake_raw) as mock_conn:
            conn = postgres_db.get_postgres_connection()
            self.assertIsInstance(conn, postgres_db.PostgresConnection)
            mock_conn.assert_called_once()

    def test_local_development_without_database_url_preserves_sqlite(self):
        with patch.dict(os.environ, {"DATABASE_URL": "", "RENDER": "", "RENDER_SERVICE_ID": "", "APP_ENV": "", "FLASK_ENV": "", "ENV": "", "REQUIRE_POSTGRES": ""}, clear=False), \
             patch("postgres_db._is_test_mode", return_value=False), \
             patch("postgres_db._get_sqlite_db_path", return_value=":memory:"):
            conn = postgres_db.get_postgres_connection()
            self.assertIsInstance(conn, sqlite3.Connection)
            conn.close()

    def test_unit_test_mode_uses_isolated_sqlite_without_touching_cricscorer_db(self):
        sqlite_path = postgres_db._get_sqlite_db_path()
        self.assertNotEqual(os.path.basename(sqlite_path), "cricscorer.db")
        conn = postgres_db.get_postgres_connection()
        self.assertIsInstance(conn, sqlite3.Connection)
        conn.close()

    def test_firestore_disabled_by_default_when_database_url_set(self):
        env = {
            "DATABASE_URL": "postgresql://user:pass@ep-ok.neon.tech/neondb?sslmode=require",
            "FIREBASE_SERVICE_ACCOUNT_JSON": SAMPLE_SA_JSON,
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("FIRESTORE_ENABLED", None)
            self.assertFalse(firestore_db.is_firestore_configured())
            self.assertFalse(firestore_scoring.is_firestore_enabled())

    def test_firestore_can_be_explicitly_enabled_with_database_url(self):
        env = {
            "DATABASE_URL": "postgresql://user:pass@ep-ok.neon.tech/neondb?sslmode=require",
            "FIREBASE_SERVICE_ACCOUNT_JSON": SAMPLE_SA_JSON,
            "FIRESTORE_ENABLED": "true",
        }
        with patch.dict(os.environ, env, clear=False):
            self.assertTrue(firestore_db.is_firestore_configured())
            self.assertTrue(firestore_scoring.is_firestore_enabled())


if __name__ == "__main__":
    unittest.main()
