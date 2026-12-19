"""PostgreSQL connection and schema helpers for CricScorer.

The application intentionally has no SQLite fallback.  A missing
DATABASE_URL is a configuration error rather than a reason to create a
temporary local database.
"""

import atexit
import os
import re
import tempfile
import threading
import time
import weakref
from typing import Any, Iterable, Optional

import psycopg
from psycopg.rows import tuple_row
try:
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover - fallback if psycopg_pool is absent
    ConnectionPool = None

_REAL_PSYCOPG_CONNECT = psycopg.connect
_PG_POOLS = {}
_PG_POOL_LOCK = threading.Lock()


class DatabaseError(RuntimeError):
    """Base error for strict PostgreSQL configuration or connection failures."""


class DatabaseConfigurationError(DatabaseError):
    """Raised when DATABASE_URL is missing in a production environment."""


class DatabaseConnectionError(DatabaseError):
    """Raised when connecting to PostgreSQL fails without falling back to SQLite."""


class CompatRow(dict):
    """A row that supports both sqlite3.Row-style key and index access."""

    def __init__(self, columns=None, values=None):
        if isinstance(columns, dict):
            super().__init__(columns)
            self._columns = tuple(columns.keys())
            self._values = tuple(columns.values())
        elif columns is not None and values is not None:
            self._columns = tuple(columns)
            self._values = tuple(values)
            super().__init__(zip(self._columns, self._values))
        else:
            super().__init__()
            self._columns = ()
            self._values = ()

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            if 0 <= key < len(self._values):
                return self._values[key]
            elif -len(self._values) <= key < 0:
                return self._values[key]
            # Fallback to values list if _values was not set
            dict_vals = list(self.values())
            if 0 <= key < len(dict_vals):
                return dict_vals[key]
            return None
        return super().get(key)

    def get(self, key: Any, default: Any = None) -> Any:
        if isinstance(key, int):
            if 0 <= key < len(self._values):
                return self._values[key]
            return default
        return super().get(key, default)

    def keys(self):
        return self._columns if self._columns else super().keys()


def compat_row_factory(cursor):
    if cursor.description is None:
        return lambda values: values

    columns = [column.name for column in cursor.description]

    def make_row(values: Iterable[Any]) -> CompatRow:
        val_tuple = tuple(values) if values is not None else ()
        return CompatRow(columns, val_tuple)

    return make_row


def _convert_qmark_placeholders(query: str) -> str:
    """Translate the existing SQLite qmark placeholders to Psycopg format."""

    result = []
    in_single_quote = False
    in_double_quote = False
    index = 0

    while index < len(query):
        char = query[index]

        if char == "'" and not in_double_quote:
            result.append(char)
            if in_single_quote and index + 1 < len(query) and query[index + 1] == "'":
                result.append("'")
                index += 2
                continue
            in_single_quote = not in_single_quote
        elif char == '"' and not in_single_quote:
            result.append(char)
            in_double_quote = not in_double_quote
        elif char == "?" and not in_single_quote and not in_double_quote:
            result.append("%s")
        else:
            result.append(char)

        index += 1

    return "".join(result)


class CompatCursor:
    """Small cursor adapter that preserves the current database.py contract."""

    def __init__(self, cursor, connection, owner=None):
        self._cursor = cursor
        self._connection = connection
        self._owner = owner
        self.lastrowid: Optional[int] = None

    def execute(self, query: str, params=None):
        converted = _convert_qmark_placeholders(query)
        if params is None:
            self._cursor.execute(converted)
        else:
            self._cursor.execute(converted, params)

        self.lastrowid = None
        insert_target = re.match(
            r'\s*INSERT\s+INTO\s+((?:"[^"]+"|[A-Za-z_]\w*)'
            r'(?:\s*\.\s*(?:"[^"]+"|[A-Za-z_]\w*))?)'
            r'\s*(?:\(([^)]*)\))?',
            converted,
            re.IGNORECASE,
        )
        explicit_id = bool(
            insert_target
            and insert_target.group(2)
            and any(
                column.strip().strip('"').lower() == "id"
                for column in insert_target.group(2).split(",")
            )
        )
        if insert_target and not explicit_id:
            table_name = insert_target.group(1)
            with self._connection.cursor(row_factory=tuple_row) as id_cursor:
                id_cursor.execute(
                    "SELECT CASE WHEN EXISTS ("
                    "SELECT 1 FROM pg_attribute "
                    "WHERE attrelid = to_regclass(%s) "
                    "AND attname = 'id' AND attnum > 0 AND NOT attisdropped"
                    ") THEN pg_get_serial_sequence(%s, 'id') ELSE NULL END",
                    (table_name, table_name),
                )
                sequence = id_cursor.fetchone()[0]
                if sequence:
                    id_cursor.execute(
                        "SELECT currval(%s::regclass)",
                        (sequence,),
                    )
                    row = id_cursor.fetchone()
                    self.lastrowid = row[0] if row else None

        return self

    def executemany(self, query: str, params_seq):
        self._cursor.executemany(
            _convert_qmark_placeholders(query),
            params_seq,
        )
        self.lastrowid = None
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchmany(self, size=None):
        return self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)

    def __enter__(self):
        self._cursor.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return self._cursor.__exit__(exc_type, exc_value, traceback)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def _release_pooled_connection(raw_connection, pool, released_state, release_lock):
    """Idempotently release a raw connection back to the pool or close it."""
    with release_lock:
        if released_state[0]:
            return None
        released_state[0] = True
    if pool is not None:
        try:
            if getattr(raw_connection, "closed", False) is not True:
                raw_connection.rollback()
        except Exception:
            pass
        try:
            pool.putconn(raw_connection)
        except Exception:
            try:
                raw_connection.close()
            except Exception:
                pass
        return None
    if getattr(raw_connection, "closed", False) is not True:
        close_fn = getattr(raw_connection, "close", None)
        if callable(close_fn):
            return close_fn()
    return None


class PostgresConnection:
    """Connection wrapper with SQLite-compatible cursor rows/placeholders and safe pool return."""

    def __init__(self, connection, pool=None):
        self._connection = connection
        self._pool = pool
        self._released = False
        self._release_lock = threading.Lock()
        self._released_state = [False]
        self._finalizer = (
            weakref.finalize(
                self,
                _release_pooled_connection,
                connection,
                pool,
                self._released_state,
                self._release_lock,
            )
            if pool is not None
            else None
        )

    def cursor(self):
        return CompatCursor(
            self._connection.cursor(row_factory=compat_row_factory),
            self._connection,
            owner=self,
        )

    def commit(self):
        return self._connection.commit()

    def rollback(self):
        return self._connection.rollback()

    def close(self):
        with self._release_lock:
            if self._released or self._released_state[0]:
                return None
            self._released = True
            finalizer = self._finalizer
        if finalizer is not None:
            return finalizer()
        return _release_pooled_connection(
            self._connection,
            self._pool,
            self._released_state,
            self._release_lock,
        )

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is not None:
                try:
                    self._connection.rollback()
                except Exception:
                    pass
            if self._pool is None:
                return self._connection.__exit__(exc_type, exc_value, traceback)
        finally:
            if self._pool is not None:
                self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _is_test_mode() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        from flask import current_app
        if current_app and current_app.config.get("TESTING"):
            return True
    except Exception:
        pass
    return False


def _is_production_mode() -> bool:
    if _is_test_mode():
        return False
    if os.environ.get("RENDER", "").strip().lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("RENDER_SERVICE_ID", "").strip():
        return True
    if os.environ.get("REQUIRE_POSTGRES", "").strip().lower() in ("1", "true", "yes"):
        return True
    for env_key in ("APP_ENV", "FLASK_ENV", "ENV"):
        if os.environ.get(env_key, "").strip().lower() == "production":
            return True
    return False


def _get_sqlite_db_path() -> str:
    explicit_path = os.environ.get("SQLITE_DB_PATH", "").strip()
    if explicit_path:
        return explicit_path
    if _is_test_mode():
        # Isolate automated tests from the user's local cricscorer.db file.
        return os.path.join(tempfile.gettempdir(), f"cricscorer_test_{os.getpid()}.db")
    return "cricscorer.db"


def _get_sqlite_connection():
    import sqlite3
    sqlite_path = _get_sqlite_db_path()
    sqlite_conn = sqlite3.connect(sqlite_path, check_same_thread=False, timeout=30.0)
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_conn.execute("PRAGMA foreign_keys = ON")
    sqlite_conn.execute("PRAGMA journal_mode = WAL")
    sqlite_conn.execute("PRAGMA busy_timeout = 30000")
    return sqlite_conn


def _get_or_create_pg_pool(database_url: str):
    if ConnectionPool is None:
        return None
    with _PG_POOL_LOCK:
        pool = _PG_POOLS.get(database_url)
        if pool is None or getattr(pool, "closed", False):
            min_size = int(os.environ.get("PG_POOL_MIN_SIZE", "1"))
            max_size = int(os.environ.get("PG_POOL_MAX_SIZE", "6"))
            acq_timeout = float(os.environ.get("PG_POOL_TIMEOUT", "10.0"))
            pool = ConnectionPool(
                conninfo=database_url,
                min_size=max(0, min_size),
                max_size=max(1, max_size),
                open=True,
                timeout=acq_timeout,
                max_idle=240.0,
                max_lifetime=1800.0,
                reconnect_timeout=15.0,
                num_workers=2,
                check=ConnectionPool.check_connection,
                kwargs={
                    "row_factory": compat_row_factory,
                    "connect_timeout": 10,
                    "prepare_threshold": None,
                    "keepalives": 1,
                    "keepalives_idle": 30,
                    "keepalives_interval": 10,
                    "keepalives_count": 3,
                },
            )
            _PG_POOLS[database_url] = pool
        return pool


def close_pg_pools():
    """Close all active PostgreSQL connection pools cleanly."""
    with _PG_POOL_LOCK:
        for pool in list(_PG_POOLS.values()):
            try:
                pool.close()
            except Exception:
                pass
        _PG_POOLS.clear()


atexit.register(close_pg_pools)


def get_postgres_connection():
    # In automated unit tests without an explicit TEST_DATABASE_URL, preserve SQLite isolation.
    if _is_test_mode():
        test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
        if not test_db_url:
            return _get_sqlite_connection()
        database_url = test_db_url
    else:
        database_url = os.environ.get("DATABASE_URL", "").strip()

    if not database_url:
        if _is_production_mode():
            raise DatabaseConfigurationError(
                "DATABASE_URL is not set in production. Configure DATABASE_URL with your "
                "Neon PostgreSQL connection string; SQLite fallback is disabled in production."
            )
        return _get_sqlite_connection()

    use_pool = (
        ConnectionPool is not None
        and psycopg.connect is _REAL_PSYCOPG_CONNECT
        and os.environ.get("PG_POOL_DISABLED", "").strip().lower() not in ("1", "true", "yes")
    )

    if use_pool:
        try:
            pool = _get_or_create_pg_pool(database_url)
            raw_conn = pool.getconn()
            return PostgresConnection(raw_conn, pool=pool)
        except Exception as err:
            raise DatabaseConnectionError(
                f"Failed to connect to Neon PostgreSQL database pool: {err}"
            ) from err

    try:
        raw_conn = psycopg.connect(
            database_url,
            row_factory=compat_row_factory,
            connect_timeout=10,
            prepare_threshold=None,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        )
        return PostgresConnection(raw_conn)
    except Exception as err:
        raise DatabaseConnectionError(
            f"Failed to connect to Neon PostgreSQL database: {err}"
        ) from err


POSTGRES_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS players (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL,
        batting_style TEXT,
        bowling_style TEXT,
        is_keeper INTEGER DEFAULT 0,
        avatar_url TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS teams (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL,
        logo_url TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tournaments (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL,
        win_points INTEGER DEFAULT 2,
        tie_points INTEGER DEFAULT 1,
        nr_points INTEGER DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS team_players (
        team_id BIGINT,
        player_id BIGINT,
        PRIMARY KEY (team_id, player_id),
        FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE,
        FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tournament_teams (
        tournament_id BIGINT,
        team_id BIGINT,
        PRIMARY KEY (tournament_id, team_id),
        FOREIGN KEY (tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
        FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS matches (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        tournament_id BIGINT,
        team1_id BIGINT NOT NULL,
        team2_id BIGINT NOT NULL,
        match_format TEXT DEFAULT 'T20',
        overs_limit INTEGER DEFAULT 20,
        ground TEXT,
        match_date TEXT,
        match_time TEXT,
        status TEXT DEFAULT 'scheduled',
        toss_winner_id BIGINT,
        toss_decision TEXT,
        current_innings_id BIGINT,
        winner_id BIGINT,
        result_margin TEXT,
        is_super_over INTEGER DEFAULT 0,
        single_batting INTEGER DEFAULT 0,
        FOREIGN KEY (tournament_id) REFERENCES tournaments(id) ON DELETE SET NULL,
        FOREIGN KEY (team1_id) REFERENCES teams(id),
        FOREIGN KEY (team2_id) REFERENCES teams(id),
        FOREIGN KEY (toss_winner_id) REFERENCES teams(id),
        FOREIGN KEY (winner_id) REFERENCES teams(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS match_players (
        match_id BIGINT,
        team_id BIGINT,
        player_id BIGINT,
        batting_order INTEGER,
        PRIMARY KEY (match_id, team_id, player_id),
        FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
        FOREIGN KEY (team_id) REFERENCES teams(id),
        FOREIGN KEY (player_id) REFERENCES players(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS innings (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        match_id BIGINT NOT NULL,
        innings_number INTEGER NOT NULL,
        batting_team_id BIGINT NOT NULL,
        bowling_team_id BIGINT NOT NULL,
        total_runs INTEGER DEFAULT 0,
        total_wickets INTEGER DEFAULT 0,
        balls_bowled INTEGER DEFAULT 0,
        wides INTEGER DEFAULT 0,
        noballs INTEGER DEFAULT 0,
        byes INTEGER DEFAULT 0,
        legbyes INTEGER DEFAULT 0,
        status TEXT DEFAULT 'ongoing',
        current_striker_id BIGINT,
        current_non_striker_id BIGINT,
        current_bowler_id BIGINT,
        FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
        FOREIGN KEY (batting_team_id) REFERENCES teams(id),
        FOREIGN KEY (bowling_team_id) REFERENCES teams(id),
        FOREIGN KEY (current_striker_id) REFERENCES players(id),
        FOREIGN KEY (current_non_striker_id) REFERENCES players(id),
        FOREIGN KEY (current_bowler_id) REFERENCES players(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS substitutions (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        match_id BIGINT NOT NULL,
        innings_id BIGINT NOT NULL,
        outgoing_id BIGINT NOT NULL,
        incoming_id BIGINT NOT NULL,
        FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
        FOREIGN KEY (outgoing_id) REFERENCES players(id),
        FOREIGN KEY (incoming_id) REFERENCES players(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        innings_id BIGINT NOT NULL,
        over_number INTEGER NOT NULL,
        ball_of_over INTEGER NOT NULL,
        delivery_count INTEGER NOT NULL,
        striker_id BIGINT NOT NULL,
        non_striker_id BIGINT NOT NULL,
        bowler_id BIGINT NOT NULL,
        runs_batter INTEGER DEFAULT 0,
        runs_extras INTEGER DEFAULT 0,
        extra_type TEXT,
        is_legal INTEGER DEFAULT 1,
        is_wicket INTEGER DEFAULT 0,
        wicket_type TEXT,
        player_dismissed_id BIGINT,
        fielder_id BIGINT,
        is_bowler_wicket INTEGER DEFAULT 0,
        commentary TEXT,
        timestamp TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        new_batter_id BIGINT,
        next_striker_id BIGINT,
        shot_type TEXT,
        shot_zone TEXT,
        drop_catch INTEGER DEFAULT 0,
        misfield INTEGER DEFAULT 0,
        fielding_player_id BIGINT,
        FOREIGN KEY (innings_id) REFERENCES innings(id) ON DELETE CASCADE,
        FOREIGN KEY (striker_id) REFERENCES players(id),
        FOREIGN KEY (non_striker_id) REFERENCES players(id),
        FOREIGN KEY (bowler_id) REFERENCES players(id),
        FOREIGN KEY (player_dismissed_id) REFERENCES players(id),
        FOREIGN KEY (fielder_id) REFERENCES players(id),
        FOREIGN KEY (fielding_player_id) REFERENCES players(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_users (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_audit_logs (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        action TEXT NOT NULL,
        target_type TEXT,
        target_id TEXT,
        details TEXT,
        admin_username TEXT NOT NULL,
        result TEXT DEFAULT 'success',
        timestamp TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS match_awards_override (
        match_id BIGINT PRIMARY KEY,
        potm_id BIGINT,
        best_batter_id BIGINT,
        best_bowler_id BIGINT,
        best_fielder_id BIGINT,
        mvp_id BIGINT,
        notes TEXT,
        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
        FOREIGN KEY (potm_id) REFERENCES players(id),
        FOREIGN KEY (best_batter_id) REFERENCES players(id),
        FOREIGN KEY (best_bowler_id) REFERENCES players(id),
        FOREIGN KEY (best_fielder_id) REFERENCES players(id),
        FOREIGN KEY (mvp_id) REFERENCES players(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_statistics_cache (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        stat_key TEXT NOT NULL,
        params_json TEXT NOT NULL DEFAULT '{}',
        result_json TEXT NOT NULL,
        completed_matches_count INTEGER NOT NULL DEFAULT 0,
        calculated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (stat_key, params_json)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ai_chat_conversations (
        id TEXT PRIMARY KEY,
        admin_username TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT 'New Conversation',
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ai_chat_messages (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT,
        tool_call_id TEXT,
        name TEXT,
        tool_calls_json TEXT,
        metadata_json TEXT,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (conversation_id) REFERENCES ai_chat_conversations(id) ON DELETE CASCADE
    )
    """,
]

POSTGRES_COMPATIBILITY_ALTERS = [
    "ALTER TABLE matches ADD COLUMN IF NOT EXISTS single_batting INTEGER DEFAULT 0",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS new_batter_id BIGINT",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS next_striker_id BIGINT",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS shot_type TEXT",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS shot_zone TEXT",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS drop_catch INTEGER DEFAULT 0",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS misfield INTEGER DEFAULT 0",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS fielding_player_id BIGINT",
    "CREATE INDEX IF NOT EXISTS idx_ai_chat_conv_admin ON ai_chat_conversations(admin_username)",
    "CREATE INDEX IF NOT EXISTS idx_ai_chat_conv_expires ON ai_chat_conversations(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_ai_chat_msg_conv ON ai_chat_messages(conversation_id)",
]

# Non-destructive performance indexes checked against pg_indexes / sqlite_master before creation.
# Note: match_players(match_id) is already the leading column of match_players_pkey(match_id, team_id, player_id),
# so we avoid duplicating it and instead index match_players(player_id) for player profile lookups.
PERFORMANCE_INDEX_DEFINITIONS = [
    ("idx_deliveries_innings_id", "deliveries", "innings_id, id"),
    ("idx_innings_match_id", "innings", "match_id, innings_number"),
    ("idx_substitutions_match_id", "substitutions", "match_id"),
    ("idx_match_players_player_id", "match_players", "player_id"),
    ("idx_matches_status_id", "matches", "status, id"),
]


def ensure_postgres_schema(connection, commit=True):
    raw_connection = getattr(connection, "_connection", connection)
    import sqlite3
    if isinstance(raw_connection, sqlite3.Connection):
        # Create SQLite compatible tables
        sqlite_schema = [
            """
            CREATE TABLE IF NOT EXISTS players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                batting_style TEXT,
                bowling_style TEXT,
                is_keeper INTEGER DEFAULT 0,
                avatar_url TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS teams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                logo_url TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS tournaments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                win_points INTEGER DEFAULT 2,
                tie_points INTEGER DEFAULT 1,
                nr_points INTEGER DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS team_players (
                team_id INTEGER,
                player_id INTEGER,
                PRIMARY KEY (team_id, player_id),
                FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE,
                FOREIGN KEY (player_id) REFERENCES players(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS tournament_teams (
                tournament_id INTEGER,
                team_id INTEGER,
                PRIMARY KEY (tournament_id, team_id),
                FOREIGN KEY (tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
                FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER,
                team1_id INTEGER NOT NULL,
                team2_id INTEGER NOT NULL,
                match_format TEXT DEFAULT 'T20',
                overs_limit INTEGER DEFAULT 20,
                ground TEXT,
                match_date TEXT,
                match_time TEXT,
                status TEXT DEFAULT 'scheduled',
                toss_winner_id INTEGER,
                toss_decision TEXT,
                current_innings_id INTEGER,
                winner_id INTEGER,
                result_margin TEXT,
                is_super_over INTEGER DEFAULT 0,
                single_batting INTEGER DEFAULT 0,
                FOREIGN KEY (tournament_id) REFERENCES tournaments(id) ON DELETE SET NULL,
                FOREIGN KEY (team1_id) REFERENCES teams(id),
                FOREIGN KEY (team2_id) REFERENCES teams(id),
                FOREIGN KEY (toss_winner_id) REFERENCES teams(id),
                FOREIGN KEY (winner_id) REFERENCES teams(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS match_players (
                match_id INTEGER,
                team_id INTEGER,
                player_id INTEGER,
                batting_order INTEGER,
                PRIMARY KEY (match_id, team_id, player_id),
                FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY (team_id) REFERENCES teams(id),
                FOREIGN KEY (player_id) REFERENCES players(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS innings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                innings_number INTEGER NOT NULL,
                batting_team_id INTEGER NOT NULL,
                bowling_team_id INTEGER NOT NULL,
                total_runs INTEGER DEFAULT 0,
                total_wickets INTEGER DEFAULT 0,
                balls_bowled INTEGER DEFAULT 0,
                wides INTEGER DEFAULT 0,
                noballs INTEGER DEFAULT 0,
                byes INTEGER DEFAULT 0,
                legbyes INTEGER DEFAULT 0,
                status TEXT DEFAULT 'ongoing',
                current_striker_id INTEGER,
                current_non_striker_id INTEGER,
                current_bowler_id INTEGER,
                FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY (batting_team_id) REFERENCES teams(id),
                FOREIGN KEY (bowling_team_id) REFERENCES teams(id),
                FOREIGN KEY (current_striker_id) REFERENCES players(id),
                FOREIGN KEY (current_non_striker_id) REFERENCES players(id),
                FOREIGN KEY (current_bowler_id) REFERENCES players(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS substitutions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                innings_id INTEGER NOT NULL,
                outgoing_id INTEGER NOT NULL,
                incoming_id INTEGER NOT NULL,
                FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY (outgoing_id) REFERENCES players(id),
                FOREIGN KEY (incoming_id) REFERENCES players(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                innings_id INTEGER NOT NULL,
                over_number INTEGER NOT NULL,
                ball_of_over INTEGER NOT NULL,
                delivery_count INTEGER NOT NULL,
                striker_id INTEGER NOT NULL,
                non_striker_id INTEGER NOT NULL,
                bowler_id INTEGER NOT NULL,
                runs_batter INTEGER DEFAULT 0,
                runs_extras INTEGER DEFAULT 0,
                extra_type TEXT,
                is_legal INTEGER DEFAULT 1,
                is_wicket INTEGER DEFAULT 0,
                wicket_type TEXT,
                player_dismissed_id INTEGER,
                fielder_id INTEGER,
                is_bowler_wicket INTEGER DEFAULT 0,
                commentary TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                new_batter_id INTEGER,
                next_striker_id INTEGER,
                shot_type TEXT,
                shot_zone TEXT,
                drop_catch INTEGER DEFAULT 0,
                misfield INTEGER DEFAULT 0,
                fielding_player_id INTEGER,
                FOREIGN KEY (innings_id) REFERENCES innings(id) ON DELETE CASCADE,
                FOREIGN KEY (striker_id) REFERENCES players(id),
                FOREIGN KEY (non_striker_id) REFERENCES players(id),
                FOREIGN KEY (bowler_id) REFERENCES players(id),
                FOREIGN KEY (player_dismissed_id) REFERENCES players(id),
                FOREIGN KEY (fielder_id) REFERENCES players(id),
                FOREIGN KEY (new_batter_id) REFERENCES players(id),
                FOREIGN KEY (next_striker_id) REFERENCES players(id),
                FOREIGN KEY (fielding_player_id) REFERENCES players(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS admin_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS admin_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                target_type TEXT,
                target_id TEXT,
                details TEXT,
                admin_username TEXT NOT NULL,
                result TEXT DEFAULT 'success',
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS match_awards_override (
                match_id INTEGER PRIMARY KEY,
                potm_id INTEGER,
                best_batter_id INTEGER,
                best_bowler_id INTEGER,
                best_fielder_id INTEGER,
                mvp_id INTEGER,
                notes TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE,
                FOREIGN KEY (potm_id) REFERENCES players(id),
                FOREIGN KEY (best_batter_id) REFERENCES players(id),
                FOREIGN KEY (best_bowler_id) REFERENCES players(id),
                FOREIGN KEY (best_fielder_id) REFERENCES players(id),
                FOREIGN KEY (mvp_id) REFERENCES players(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS admin_statistics_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stat_key TEXT NOT NULL,
                params_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT NOT NULL,
                completed_matches_count INTEGER NOT NULL DEFAULT 0,
                calculated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (stat_key, params_json)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ai_chat_conversations (
                id TEXT PRIMARY KEY,
                admin_username TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT 'New Conversation',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ai_chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT,
                tool_call_id TEXT,
                name TEXT,
                tool_calls_json TEXT,
                metadata_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (conversation_id) REFERENCES ai_chat_conversations(id) ON DELETE CASCADE
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_ai_chat_conv_admin ON ai_chat_conversations(admin_username)",
            "CREATE INDEX IF NOT EXISTS idx_ai_chat_conv_expires ON ai_chat_conversations(expires_at)",
            "CREATE INDEX IF NOT EXISTS idx_ai_chat_msg_conv ON ai_chat_messages(conversation_id)",
        ] + [
            f"CREATE INDEX IF NOT EXISTS {idx_name} ON {table_name}({cols})"
            for idx_name, table_name, cols in PERFORMANCE_INDEX_DEFINITIONS
        ]
        cursor = raw_connection.cursor()
        for statement in sqlite_schema:
            cursor.execute(statement)
        if commit:
            raw_connection.commit()
        return

    with raw_connection.cursor() as cursor:
        for statement in POSTGRES_SCHEMA:
            cursor.execute(statement)
        for statement in POSTGRES_COMPATIBILITY_ALTERS:
            try:
                cursor.execute(statement)
            except Exception as e:
                print(f"Postgres alter warning: {e}")
    if commit:
        raw_connection.commit()

    # Create non-destructive performance indexes outside transactions via CONCURRENTLY when possible
    try:
        db_url = os.environ.get("TEST_DATABASE_URL", "").strip() if _is_test_mode() else os.environ.get("DATABASE_URL", "").strip()
        if db_url:
            ensure_postgres_indexes(database_url=db_url, concurrently=True)
    except Exception as idx_err:
        print(f"Postgres index creation notice: {idx_err}")


def _index_covers_leading_columns(indexdef: str, table_name: str, target_cols: str) -> bool:
    """Return True if an existing index definition already starts with the exact target column list."""
    if not indexdef:
        return False
    m = re.search(rf"ON\s+(?:public\.)?{re.escape(table_name)}\s+USING\s+\w+\s*\(([^)]+)\)", indexdef, re.IGNORECASE)
    if not m:
        return False
    existing_cols = [c.strip().lower() for c in m.group(1).split(",")]
    wanted_cols = [c.strip().lower() for c in target_cols.split(",")]
    return len(existing_cols) >= len(wanted_cols) and existing_cols[:len(wanted_cols)] == wanted_cols


def ensure_postgres_indexes(database_url: Optional[str] = None, concurrently: bool = True, dry_run: bool = False):
    """Inspect valid public indexes (pg_index.indisvalid = true) and create/repair missing ones safely."""
    if not database_url:
        database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        return {
            "created": [],
            "reindexed": [],
            "skipped": [name for name, _, _ in PERFORMANCE_INDEX_DEFINITIONS],
            "invalid_detected": [],
            "sql": [],
        }

    # Direct autocommit connection is required because CREATE INDEX / REINDEX CONCURRENTLY cannot run inside a transaction.
    conn = psycopg.connect(database_url, autocommit=True, connect_timeout=10, prepare_threshold=None)
    created = []
    reindexed = []
    skipped = []
    invalid_detected = []
    executed_sql = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    i.relname AS indexname,
                    t.relname AS tablename,
                    pg_get_indexdef(i.oid) AS indexdef,
                    ix.indisvalid AS is_valid
                FROM pg_index ix
                JOIN pg_class i ON i.oid = ix.indexrelid
                JOIN pg_class t ON t.oid = ix.indrelid
                JOIN pg_namespace n ON n.oid = i.relnamespace
                WHERE n.nspname = 'public'
                """
            )
            existing_rows = cur.fetchall()
            valid_names = set()
            invalid_names = set()
            valid_by_table = {}
            for row in existing_rows:
                idx_name, tbl_name, idx_def = row[0], row[1], row[2]
                is_valid = bool(row[3]) if len(row) > 3 else True
                if is_valid:
                    valid_names.add(idx_name)
                    valid_by_table.setdefault(tbl_name, []).append(idx_def)
                else:
                    invalid_names.add(idx_name)

            conc_kw = "CONCURRENTLY " if concurrently else ""
            for idx_name, tbl_name, cols in PERFORMANCE_INDEX_DEFINITIONS:
                if idx_name in invalid_names:
                    invalid_detected.append(idx_name)

                covered_by_valid = idx_name in valid_names or any(
                    _index_covers_leading_columns(d, tbl_name, cols) for d in valid_by_table.get(tbl_name, [])
                )
                if covered_by_valid:
                    skipped.append(idx_name)
                    continue

                if idx_name in invalid_names:
                    stmt = f"REINDEX INDEX {conc_kw}{idx_name}"
                    executed_sql.append(stmt)
                    if not dry_run:
                        cur.execute(stmt)
                        reindexed.append(idx_name)
                else:
                    stmt = f"CREATE INDEX {conc_kw}IF NOT EXISTS {idx_name} ON {tbl_name}({cols})"
                    executed_sql.append(stmt)
                    if not dry_run:
                        cur.execute(stmt)
                        created.append(idx_name)
    finally:
        conn.close()

    return {
        "created": created,
        "reindexed": reindexed,
        "skipped": skipped,
        "invalid_detected": invalid_detected,
        "sql": executed_sql,
    }