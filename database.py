# database.py
import copy
import json
import os
import threading
from collections import OrderedDict
from postgres_db import DatabaseError, ensure_postgres_schema, get_postgres_connection
from scoring import MatchState, InningsState

_MATCH_STATE_LOCK = threading.RLock()
_MATCH_LOCKS = {}
_MATCH_STATE_CACHE: OrderedDict = OrderedDict()
_AWARDS_CACHE: OrderedDict = OrderedDict()
_MAX_CACHED_MATCHES = 32
_AWARDS_STAT_KEY = "match_awards_v1"


def _db_cache_namespace() -> str:
    if os.environ.get("SQLITE_DB_PATH", "").strip():
        return f"sqlite:{os.environ['SQLITE_DB_PATH'].strip()}"
    if os.environ.get("TEST_DATABASE_URL", "").strip():
        return f"pg_test:{os.environ['TEST_DATABASE_URL'].strip()}"
    if os.environ.get("DATABASE_URL", "").strip():
        return f"pg:{hash(os.environ['DATABASE_URL'].strip())}"
    return "sqlite:cricscorer.db"


def _get_match_lock(match_id: int) -> threading.RLock:
    key = (_db_cache_namespace(), int(match_id))
    with _MATCH_STATE_LOCK:
        lock = _MATCH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _MATCH_LOCKS[key] = lock
        return lock


def invalidate_match_state_cache(match_id=None):
    """Invalidate cached incremental MatchState for one match or the active DB namespace."""
    ns = _db_cache_namespace()
    with _MATCH_STATE_LOCK:
        if match_id is None:
            for k in [k for k in _MATCH_STATE_CACHE if k[0] == ns]:
                _MATCH_STATE_CACHE.pop(k, None)
        else:
            _MATCH_STATE_CACHE.pop((ns, int(match_id)), None)


def _clone_match_state(ms: MatchState) -> MatchState:
    return copy.deepcopy(ms)


def _put_cached_match_entry(match_id: int, entry: dict):
    key = (_db_cache_namespace(), int(match_id))
    with _MATCH_STATE_LOCK:
        if key in _MATCH_STATE_CACHE:
            _MATCH_STATE_CACHE.move_to_end(key)
        _MATCH_STATE_CACHE[key] = entry
        while len(_MATCH_STATE_CACHE) > _MAX_CACHED_MATCHES:
            _MATCH_STATE_CACHE.popitem(last=False)


def _get_cached_match_entry(match_id: int):
    key = (_db_cache_namespace(), int(match_id))
    with _MATCH_STATE_LOCK:
        entry = _MATCH_STATE_CACHE.get(key)
        if entry is not None:
            _MATCH_STATE_CACHE.move_to_end(key)
        return entry


def get_player_rankings(conn=None, force_refresh=False):
    """Return career player rankings using persistent + in-memory cache."""
    from rankings import get_cached_player_rankings
    return get_cached_player_rankings(conn=conn, force_refresh=force_refresh)


def invalidate_rankings_cache(conn=None):
    """Invalidate cached career player rankings."""
    from rankings import invalidate_rankings_cache as _invalidate
    _invalidate(conn=conn)


def refresh_player_rankings():
    """Recalculate and persist career player rankings into cache."""
    return get_player_rankings(force_refresh=True)


def invalidate_match_awards_cache(match_id=None, conn=None):
    """Invalidate cached final awards for one match or the active DB namespace."""
    ns = _db_cache_namespace()
    with _MATCH_STATE_LOCK:
        if match_id is None:
            for k in [k for k in _AWARDS_CACHE if k[0] == ns]:
                _AWARDS_CACHE.pop(k, None)
        else:
            _AWARDS_CACHE.pop((ns, int(match_id)), None)

    close_conn = False
    try:
        if conn is None:
            conn = get_db_connection()
            close_conn = True
        cur = conn.cursor()
        if match_id is None:
            cur.execute("DELETE FROM admin_statistics_cache WHERE stat_key = ?", (_AWARDS_STAT_KEY,))
        else:
            params_json = json.dumps({"match_id": int(match_id)}, sort_keys=True)
            cur.execute(
                "DELETE FROM admin_statistics_cache WHERE stat_key = ? AND params_json = ?",
                (_AWARDS_STAT_KEY, params_json),
            )
        if close_conn:
            conn.commit()
    except Exception:
        pass
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def get_cached_match_awards(match_id: int, match_state=None, conn=None, player_teams=None, force_refresh: bool = False):
    """Return cached final awards for completed matches, or compute and persist once."""
    from awards import calculate_awards

    ns = _db_cache_namespace()
    key = (ns, int(match_id))

    if not force_refresh:
        with _MATCH_STATE_LOCK:
            cached = _AWARDS_CACHE.get(key)
            if cached is not None:
                _AWARDS_CACHE.move_to_end(key)
                return copy.deepcopy(cached)

    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True

    params_json = json.dumps({"match_id": int(match_id)}, sort_keys=True)
    try:
        cur = conn.cursor()
        if not force_refresh:
            try:
                cur.execute(
                    "SELECT result_json FROM admin_statistics_cache WHERE stat_key = ? AND params_json = ? LIMIT 1",
                    (_AWARDS_STAT_KEY, params_json),
                )
                row = cur.fetchone()
                if row and row["result_json"]:
                    parsed = json.loads(row["result_json"])
                    with _MATCH_STATE_LOCK:
                        _AWARDS_CACHE[key] = copy.deepcopy(parsed)
                        while len(_AWARDS_CACHE) > _MAX_CACHED_MATCHES:
                            _AWARDS_CACHE.popitem(last=False)
                    return parsed
            except Exception:
                pass

        if match_state is None:
            match_state = load_match_state(match_id, conn=conn)
        if not match_state:
            return None

        computed = calculate_awards(match_state, conn=conn, player_teams=player_teams)
        try:
            res_json = json.dumps(computed)
            cur.execute(
                "DELETE FROM admin_statistics_cache WHERE stat_key = ? AND params_json = ?",
                (_AWARDS_STAT_KEY, params_json),
            )
            cur.execute(
                "INSERT INTO admin_statistics_cache (stat_key, params_json, result_json, completed_matches_count) "
                "VALUES (?, ?, ?, 1)",
                (_AWARDS_STAT_KEY, params_json, res_json),
            )
            if close_conn:
                conn.commit()
        except Exception:
            if close_conn:
                try:
                    conn.rollback()
                except Exception:
                    pass

        with _MATCH_STATE_LOCK:
            _AWARDS_CACHE[key] = copy.deepcopy(computed)
            while len(_AWARDS_CACHE) > _MAX_CACHED_MATCHES:
                _AWARDS_CACHE.popitem(last=False)
        return computed
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def get_db_connection():
    """Return a PostgreSQL connection; SQLite fallback is intentionally disabled."""
    return get_postgres_connection()


def init_db(force_restore=False):
    """Ensure the persistent database schema exists and restore Firestore data if empty."""
    try:
        conn = get_db_connection()
        try:
            ensure_postgres_schema(conn)
            if not os.environ.get("TESTING") and not os.environ.get("PYTEST_CURRENT_TEST"):
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM matches")
                matches_count = cursor.fetchone()[0]
                if matches_count == 0 or force_restore:
                    try:
                        from firestore_sync import is_sync_enabled, restore_firestore_to_sqlite
                        if is_sync_enabled():
                            import threading
                            def _bg_restore():
                                try:
                                    restore_firestore_to_sqlite()
                                except Exception as sync_err:
                                    print(f"Notice: Background Firestore restore: {sync_err}")
                            threading.Thread(target=_bg_restore, daemon=True, name="firestore-restore-bg").start()
                    except Exception as sync_err:
                        print(f"Notice: Firestore restore during init_db: {sync_err}")
        finally:
            conn.close()
    except DatabaseError:
        raise
    except Exception as e:
        print(f"Notice: init_db encountered: {e}")


def restore_firestore_data():
    """Manually restore all collections from Firestore."""
    from firestore_sync import restore_firestore_to_sqlite
    return restore_firestore_to_sqlite()


def seed_db():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Check if players table already has seed data
        cursor.execute("SELECT COUNT(*) FROM players")
        if cursor.fetchone()[0] > 0:
            return
    except Exception as e:
        print(f"Notice: seed_db check encountered: {e}")
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return

    try:
        # Add Legendary Players
        players = [
            # Batters
            ("Virat Kohli", "Right-hand bat", "Right-arm medium", 0, "/static/images/avatars/avatar1.svg"),
            ("Virat Kohli", "Right-hand bat", "Right-arm medium", 0, "/static/images/avatars/avatar1.svg"), # duplicate guard in seeding
        ]
        # We will insert standard set of players
        seed_players = [
            ("Virat Kohli", "Right-hand bat", "Right-arm medium", 0),
            ("Rohit Sharma", "Right-hand bat", "Right-arm offbreak", 0),
            ("MS Dhoni", "Right-hand bat", "Right-arm medium", 1),
            ("Sachin Tendulkar", "Right-hand bat", "Right-arm legbreak", 0),
            ("Steve Smith", "Right-hand bat", "Right-arm legbreak", 0),
            ("Joe Root", "Right-hand bat", "Right-arm offbreak", 0),
            ("AB de Villiers", "Right-hand bat", "Right-arm medium", 1),
            ("Ben Stokes", "Left-hand bat", "Right-arm fast-medium", 0),

            # Bowlers
            ("Jasprit Bumrah", "Right-hand bat", "Right-arm fast", 0),
            ("Rashid Khan", "Right-hand bat", "Right-arm legbreak", 0),
            ("Mitchell Starc", "Left-hand bat", "Left-arm fast", 0),
            ("Trent Boult", "Right-hand bat", "Left-arm fast-medium", 0),
            ("Ravindra Jadeja", "Left-hand bat", "Slow left-arm orthodox", 0),
            ("Ravichandran Ashwin", "Right-hand bat", "Right-arm offbreak", 0),

            # Additional batters & all-rounders to make XIs
            ("Hardik Pandya", "Right-hand bat", "Right-arm fast-medium", 0),
            ("KL Rahul", "Right-hand bat", "None", 1),
            ("Shikhar Dhawan", "Left-hand bat", "None", 0),
            ("Suryakumar Yadav", "Right-hand bat", "None", 0),
            ("Kane Williamson", "Right-hand bat", "Right-arm offbreak", 0),
            ("Glenn Maxwell", "Right-hand bat", "Right-arm offbreak", 0),
            ("Jos Buttler", "Right-hand bat", "None", 1),
            ("Jofra Archer", "Right-hand bat", "Right-arm fast", 0)
        ]

        player_ids = []
        for name, bat, bowl, keeper in seed_players:
            # Give simple generic SVG path or default URL
            avatar = f"https://api.dicebear.com/7.x/bottts/svg?seed={name.replace(' ', '')}"
            cursor.execute("INSERT INTO players (name, batting_style, bowling_style, is_keeper, avatar_url) VALUES (?, ?, ?, ?, ?)",
                           (name, bat, bowl, keeper, avatar))
            player_ids.append(cursor.lastrowid)

        # Add Teams
        teams = [
            ("Apex Titans", "https://api.dicebear.com/7.x/identicon/svg?seed=Titans"),
            ("Velocity Strykers", "https://api.dicebear.com/7.x/identicon/svg?seed=Strykers"),
            ("Desert Vipers", "https://api.dicebear.com/7.x/identicon/svg?seed=Vipers")
        ]

        team_ids = []
        for name, logo in teams:
            cursor.execute("INSERT INTO teams (name, logo_url) VALUES (?, ?)", (name, logo))
            team_ids.append(cursor.lastrowid)

        # Map Players to Teams
        # Titans get first 11
        for p_id in player_ids[:11]:
            cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_ids[0], p_id))
        # Strykers get next 11
        for p_id in player_ids[11:22]:
            cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_ids[1], p_id))
        # Desert Vipers get a mix of players
        for p_id in [player_ids[0], player_ids[2], player_ids[4], player_ids[6], player_ids[8], player_ids[10], player_ids[12], player_ids[14], player_ids[16]]:
            cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_ids[2], p_id))

        # Add a sample Tournament
        cursor.execute("INSERT INTO tournaments (name, win_points, tie_points, nr_points) VALUES (?, ?, ?, ?)",
                       ("Ultimate Champions League 2026", 2, 1, 1))
        tourney_id = cursor.lastrowid
    
        # Map teams to tournament
        for t_id in team_ids:
            cursor.execute("INSERT INTO tournament_teams (tournament_id, team_id) VALUES (?, ?)", (tourney_id, t_id))

        conn.commit()
    finally:
        conn.close()

# --- REPLAY ENGINE LOAD & SAVE STATE ---

def _hydrate_crease_from_innings_rows(match_state: MatchState, innings_rows):
    """Apply active crease pointers from cached innings rows onto non-rebuilding MatchState."""
    by_id = {r['id']: r for r in innings_rows}
    for inn_state in match_state.innings:
        inn_row = by_id.get(inn_state.innings_id)
        if not inn_row:
            continue
        if inn_row['current_striker_id'] is not None:
            inn_state.striker_id = inn_row['current_striker_id']
        if inn_row['current_non_striker_id'] is not None:
            inn_state.non_striker_id = inn_row['current_non_striker_id']
        if inn_row['current_bowler_id'] is not None:
            inn_state.bowler_id = inn_row['current_bowler_id']


def _apply_substitutions_to_match_state(match_state: MatchState):
    for inn_state in match_state.innings:
        for sub in match_state.substitutions:
            if sub.get('innings_id') == inn_state.innings_id or sub.get('innings_id') == 0:
                if inn_state.striker_id == sub['outgoing_id']:
                    inn_state.striker_id = sub['incoming_id']
                if inn_state.non_striker_id == sub['outgoing_id']:
                    inn_state.non_striker_id = sub['incoming_id']
                if inn_state.bowler_id == sub['outgoing_id']:
                    inn_state.bowler_id = sub['incoming_id']


def _get_match_db_fingerprint(cursor, match_id: int, innings_rows):
    innings_ids = [r['id'] for r in innings_rows]
    if innings_ids:
        placeholders = ",".join(["?"] * len(innings_ids))
        cursor.execute(
            f"SELECT COUNT(*), COALESCE(MAX(id), 0) FROM deliveries WHERE innings_id IN ({placeholders})",
            tuple(innings_ids),
        )
        d_row = cursor.fetchone()
        del_count = int(d_row[0] or 0) if d_row else 0
        max_del_id = int(d_row[1] or 0) if d_row else 0
    else:
        del_count = 0
        max_del_id = 0

    cursor.execute("SELECT COUNT(*) FROM substitutions WHERE match_id = ?", (match_id,))
    sub_row = cursor.fetchone()
    sub_count = int(sub_row[0] or 0) if sub_row else 0
    return del_count, max_del_id, sub_count


def _ensure_player_names_for_ids(cursor, match_state: MatchState, player_ids):
    missing = [int(pid) for pid in player_ids if pid and int(pid) not in match_state.player_names]
    if not missing:
        return
    placeholders = ",".join(["?"] * len(missing))
    cursor.execute(f"SELECT id, name FROM players WHERE id IN ({placeholders})", tuple(missing))
    for r in cursor.fetchall():
        match_state.add_player_name(r['id'], r['name'])


def load_match_state(match_id, is_rebuilding=False, conn=None, force_full_replay=False):
    """
    Hydrates a MatchState object using incremental cache when synchronized with DB,
    falling back to full delivery-log replay on cache miss, edit, or force_full_replay.
    """
    try:
        from firestore_scoring import is_firestore_enabled, firestore_load_match_state
        if is_firestore_enabled():
            st = firestore_load_match_state(match_id, is_rebuilding=is_rebuilding)
            if st is not None:
                return st
    except Exception as e:
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass

    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True

    try:
        cursor = conn.cursor()

        # Get Match metadata
        cursor.execute("SELECT * FROM matches WHERE id = ?", (match_id,))
        match_row = cursor.fetchone()
        if not match_row:
            invalidate_match_state_cache(match_id)
            return None

        # Fetch Innings for this match
        cursor.execute("SELECT * FROM innings WHERE match_id = ? ORDER BY innings_number ASC", (match_id,))
        innings_rows = cursor.fetchall()

        del_count, max_del_id, sub_count = _get_match_db_fingerprint(cursor, match_id, innings_rows)
        single_batting = bool(match_row['single_batting']) if 'single_batting' in match_row.keys() else False

        with _get_match_lock(match_id):
            if not force_full_replay:
                cached = _get_cached_match_entry(match_id)
                if cached is not None:
                    if (
                        cached["delivery_count"] == del_count
                        and cached["max_delivery_id"] == max_del_id
                        and cached["innings_count"] == len(innings_rows)
                        and cached["sub_count"] == sub_count
                        and cached["match_status"] == match_row['status']
                        and cached["winner_id"] == match_row['winner_id']
                        and cached["result_margin"] == match_row['result_margin']
                        and cached["overs_limit"] == match_row['overs_limit']
                        and cached["single_batting"] == single_batting
                    ):
                        ms_clone = _clone_match_state(cached["match_state"])
                        if not is_rebuilding:
                            _hydrate_crease_from_innings_rows(ms_clone, innings_rows)
                        return ms_clone

            # Full-replay path (cold start, cache miss, undo/edit recovery, or direct SQL edits)
            cursor.execute("SELECT COUNT(*) FROM match_players WHERE match_id = ? AND team_id = ?", (match_id, match_row['team1_id']))
            t1_count = cursor.fetchone()[0] or 11
            cursor.execute("SELECT COUNT(*) FROM match_players WHERE match_id = ? AND team_id = ?", (match_id, match_row['team2_id']))
            t2_count = cursor.fetchone()[0] or 11
            players_per_team = max(t1_count, t2_count)

            match_state = MatchState(
                match_id=match_row['id'],
                team1_id=match_row['team1_id'],
                team2_id=match_row['team2_id'],
                match_format=match_row['match_format'],
                overs_limit=match_row['overs_limit'],
                players_per_team=players_per_team,
                single_batting=single_batting
            )

            match_state.status = match_row['status']
            match_state.toss_winner_id = match_row['toss_winner_id']
            match_state.toss_decision = match_row['toss_decision']
            match_state.winner_id = match_row['winner_id']
            match_state.result_margin = match_row['result_margin']
            match_state.is_super_over = match_row['is_super_over']

            cursor.execute("SELECT innings_id, outgoing_id, incoming_id FROM substitutions WHERE match_id = ?", (match_id,))
            sub_rows = cursor.fetchall()
            match_state.substitutions = [{"innings_id": r['innings_id'], "outgoing_id": r['outgoing_id'], "incoming_id": r['incoming_id']} for r in sub_rows]

            # Hydrate Player Names (match roster + involved players; fallback to players table if needed)
            cursor.execute(
                """
                SELECT DISTINCT p.id, p.name
                FROM players p
                WHERE p.id IN (SELECT player_id FROM match_players WHERE match_id = ?)
                """,
                (match_id,),
            )
            for row in cursor.fetchall():
                match_state.add_player_name(row['id'], row['name'])

            for inn_row in innings_rows:
                match_state.start_innings(
                    innings_id=inn_row['id'],
                    batting_team_id=inn_row['batting_team_id'],
                    bowling_team_id=inn_row['bowling_team_id'],
                    innings_number=inn_row['innings_number']
                )

                inn_state = match_state.get_current_innings()
                if inn_state:
                    inn_state.striker_id = inn_row['current_striker_id']
                    inn_state.non_striker_id = inn_row['current_non_striker_id']
                    inn_state.bowler_id = inn_row['current_bowler_id']

                cursor.execute(
                    "SELECT * FROM deliveries WHERE innings_id = ? ORDER BY id ASC",
                    (inn_row['id'],),
                )
                del_rows = cursor.fetchall()

                # Ensure any non-roster player referenced in deliveries/crease has their name resolved
                referenced_ids = {
                    inn_row['current_striker_id'],
                    inn_row['current_non_striker_id'],
                    inn_row['current_bowler_id'],
                }
                for d_row in del_rows:
                    referenced_ids.update((
                        d_row['striker_id'],
                        d_row['non_striker_id'],
                        d_row['bowler_id'],
                        d_row['player_dismissed_id'],
                        d_row['fielder_id'],
                    ))
                    if 'new_batter_id' in d_row.keys():
                        referenced_ids.add(d_row['new_batter_id'])
                    if 'next_striker_id' in d_row.keys():
                        referenced_ids.add(d_row['next_striker_id'])
                _ensure_player_names_for_ids(cursor, match_state, referenced_ids)

                for d_row in del_rows:
                    inn_state.striker_id = d_row['striker_id']
                    inn_state.non_striker_id = d_row['non_striker_id']
                    inn_state.bowler_id = d_row['bowler_id']

                    new_batter_id = None
                    next_striker_id = None
                    try:
                        new_batter_id = d_row['new_batter_id']
                    except Exception:
                        pass
                    try:
                        next_striker_id = d_row['next_striker_id']
                    except Exception:
                        pass

                    d_dict = {
                        "runs_batter": d_row['runs_batter'],
                        "runs_extras": d_row['runs_extras'],
                        "extra_type": d_row['extra_type'],
                        "is_legal": d_row['is_legal'],
                        "is_wicket": d_row['is_wicket'],
                        "wicket_type": d_row['wicket_type'],
                        "player_dismissed_id": d_row['player_dismissed_id'],
                        "fielder_id": d_row['fielder_id'],
                        "over_number": d_row['over_number'],
                        "ball_of_over": d_row['ball_of_over'],
                        "delivery_count": d_row['delivery_count'],
                        "commentary": d_row['commentary'],
                        "is_bowler_wicket": d_row['is_bowler_wicket'],
                        "striker_id": d_row['striker_id'],
                        "non_striker_id": d_row['non_striker_id'],
                        "bowler_id": d_row['bowler_id'],
                        "new_batter_id": new_batter_id,
                        "next_striker_id": next_striker_id
                    }
                    match_state.apply_delivery(d_dict)

                _apply_substitutions_to_match_state(match_state)
                if inn_state and (inn_row['status'] == 'completed' or match_row['status'] in ('completed', 'abandoned')):
                    inn_state.status = 'completed'

            if match_row['status'] == 'abandoned':
                match_state.status = 'abandoned'
                match_state.winner_id = None
                match_state.result_margin = match_row['result_margin'] or "Match abandoned (No result)"
                for inn in match_state.innings:
                    inn.status = 'completed'
            elif match_row['status'] == 'completed':
                match_state.status = 'completed'
                for inn in match_state.innings:
                    inn.status = 'completed'
                has_db_result_margin = (
                    match_row['result_margin'] is not None
                    and str(match_row['result_margin']).strip() != ""
                )
                if has_db_result_margin or match_row['winner_id'] is not None:
                    match_state.winner_id = match_row['winner_id']
                    if has_db_result_margin:
                        match_state.result_margin = match_row['result_margin']

            pure_state = _clone_match_state(match_state)
            _put_cached_match_entry(match_id, {
                "match_state": pure_state,
                "delivery_count": del_count,
                "max_delivery_id": max_del_id,
                "innings_count": len(innings_rows),
                "sub_count": sub_count,
                "match_status": match_row['status'],
                "winner_id": match_row['winner_id'],
                "result_margin": match_row['result_margin'],
                "overs_limit": match_row['overs_limit'],
                "single_batting": single_batting,
            })

            if not is_rebuilding:
                _hydrate_crease_from_innings_rows(match_state, innings_rows)

            return match_state
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _persist_match_summary_on_conn(cursor, match_id: int, match_state: MatchState):
    cursor.execute(
        "UPDATE matches SET status = ?, winner_id = ?, result_margin = ? WHERE id = ?",
        (match_state.status, match_state.winner_id, match_state.result_margin, match_id),
    )
    for inn in match_state.innings:
        cursor.execute(
            """
            UPDATE innings
            SET total_runs = ?, total_wickets = ?, balls_bowled = ?,
                wides = ?, noballs = ?, byes = ?, legbyes = ?, status = ?,
                current_striker_id = ?, current_non_striker_id = ?, current_bowler_id = ?
            WHERE id = ?
            """,
            (
                inn.total_runs, inn.total_wickets, inn.balls_bowled,
                inn.wides, inn.noballs, inn.byes, inn.legbyes, inn.status,
                inn.striker_id, inn.non_striker_id, inn.bowler_id,
                inn.innings_id,
            ),
        )


def _coerce_optional_int(val, field_name: str):
    """Coerce an optional ID/numeric value to int, returning None for empty inputs."""
    if val is None:
        return None
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if val.is_integer():
            return int(val)
        raise ValueError(f"Invalid integer value for {field_name}: {val!r}")
    if isinstance(val, str):
        cleaned = val.strip()
        if cleaned == "" or cleaned.lower() in ("none", "null"):
            return None
        try:
            return int(cleaned)
        except ValueError as err:
            raise ValueError(f"Invalid integer value for {field_name}: {val!r}") from err
    raise ValueError(f"Invalid integer value for {field_name}: {val!r}")


def _coerce_int(val, field_name: str, default=None) -> int:
    """Coerce a required or defaulted numeric scoring field safely to int."""
    if val is None or (isinstance(val, str) and val.strip().lower() in ("", "none", "null")):
        if default is not None:
            return int(default)
        raise ValueError(f"Missing required integer field: {field_name}")
    parsed = _coerce_optional_int(val, field_name)
    if parsed is None:
        if default is not None:
            return int(default)
        raise ValueError(f"Missing required integer field: {field_name}")
    return parsed


def _coerce_optional_str(val):
    if val is None:
        return None
    cleaned = str(val).strip()
    if cleaned == "" or cleaned.lower() in ("none", "null"):
        return None
    return cleaned


def _normalize_delivery_payload(innings_id, d: dict):
    """Normalize numeric IDs, flags, and counters so SQL and incremental replay agree identically."""
    if not isinstance(d, dict):
        raise ValueError("Delivery payload must be a JSON object")

    norm_innings_id = _coerce_int(innings_id, "innings_id")
    striker_id = _coerce_optional_int(d.get("striker_id"), "striker_id")
    non_striker_id = _coerce_optional_int(d.get("non_striker_id"), "non_striker_id")
    bowler_id = _coerce_optional_int(d.get("bowler_id"), "bowler_id")
    is_wicket = 1 if _coerce_int(d.get("is_wicket"), "is_wicket", default=0) else 0
    dismissed_id = _coerce_optional_int(d.get("player_dismissed_id"), "player_dismissed_id")
    if is_wicket and dismissed_id is None:
        dismissed_id = striker_id

    normalized = {
        "over_number": _coerce_int(d.get("over_number"), "over_number", default=1),
        "ball_of_over": _coerce_int(d.get("ball_of_over"), "ball_of_over", default=1),
        "delivery_count": _coerce_int(d.get("delivery_count"), "delivery_count", default=1),
        "striker_id": striker_id,
        "non_striker_id": non_striker_id,
        "bowler_id": bowler_id,
        "runs_batter": max(0, _coerce_int(d.get("runs_batter"), "runs_batter", default=0)),
        "runs_extras": max(0, _coerce_int(d.get("runs_extras"), "runs_extras", default=0)),
        "extra_type": _coerce_optional_str(d.get("extra_type")),
        "is_legal": 1 if _coerce_int(d.get("is_legal"), "is_legal", default=1) else 0,
        "is_wicket": is_wicket,
        "wicket_type": _coerce_optional_str(d.get("wicket_type")),
        "player_dismissed_id": dismissed_id,
        "fielder_id": _coerce_optional_int(d.get("fielder_id"), "fielder_id"),
        "is_bowler_wicket": 1 if _coerce_int(d.get("is_bowler_wicket"), "is_bowler_wicket", default=0) else 0,
        "commentary": "" if d.get("commentary") is None else str(d.get("commentary")),
        "new_batter_id": _coerce_optional_int(d.get("new_batter_id"), "new_batter_id"),
        "next_striker_id": _coerce_optional_int(d.get("next_striker_id"), "next_striker_id"),
    }
    return norm_innings_id, normalized


def save_delivery(innings_id, d):
    """
    Saves a delivery inside a single DB transaction and updates cached MatchState incrementally
    when valid, falling back cleanly to full replay on cache miss.
    """
    innings_id, norm_d = _normalize_delivery_payload(innings_id, d)

    try:
        from firestore_scoring import is_firestore_enabled, firestore_save_delivery, _get_db
        if is_firestore_enabled():
            db = _get_db()
            if db.collection("innings").document(str(innings_id)).get().exists:
                return firestore_save_delivery(innings_id, norm_d)
    except Exception as e:
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass

    conn = get_db_connection()
    match_id = None
    became_completed = False
    try:
        cursor = conn.cursor()

        dismissed_id = norm_d["player_dismissed_id"]

        cursor.execute("SELECT match_id FROM innings WHERE id = ?", (innings_id,))
        inn_lookup = cursor.fetchone()
        if not inn_lookup:
            raise ValueError(f"Innings {innings_id} not found")
        match_id = inn_lookup['match_id']

        with _get_match_lock(match_id):
            cursor.execute("SELECT * FROM matches WHERE id = ?", (match_id,))
            match_row = cursor.fetchone()
            cursor.execute("SELECT * FROM innings WHERE match_id = ? ORDER BY innings_number ASC", (match_id,))
            innings_rows = cursor.fetchall()
            pre_del_count, pre_max_id, sub_count = _get_match_db_fingerprint(cursor, match_id, innings_rows)
            single_batting = bool(match_row['single_batting']) if (match_row and 'single_batting' in match_row.keys()) else False

            cursor.execute("""
                INSERT INTO deliveries (
                    innings_id, over_number, ball_of_over, delivery_count,
                    striker_id, non_striker_id, bowler_id,
                    runs_batter, runs_extras, extra_type, is_legal,
                    is_wicket, wicket_type, player_dismissed_id, fielder_id,
                    is_bowler_wicket, commentary, new_batter_id, next_striker_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                innings_id, norm_d['over_number'], norm_d['ball_of_over'], norm_d['delivery_count'],
                norm_d['striker_id'], norm_d['non_striker_id'], norm_d['bowler_id'],
                norm_d['runs_batter'], norm_d['runs_extras'], norm_d['extra_type'], norm_d['is_legal'],
                norm_d['is_wicket'], norm_d['wicket_type'], dismissed_id, norm_d['fielder_id'],
                norm_d['is_bowler_wicket'], norm_d['commentary'], norm_d['new_batter_id'], norm_d['next_striker_id']
            ))
            new_del_id = cursor.lastrowid or (pre_max_id + 1)

            cached = _get_cached_match_entry(match_id)
            can_apply_incrementally = (
                cached is not None
                and match_row is not None
                and cached["delivery_count"] == pre_del_count
                and cached["max_delivery_id"] == pre_max_id
                and cached["innings_count"] == len(innings_rows)
                and cached["sub_count"] == sub_count
                and cached["match_status"] == match_row['status']
                and cached["overs_limit"] == match_row['overs_limit']
                and cached["single_batting"] == single_batting
            )

            prev_status = match_row['status'] if match_row else None
            if can_apply_incrementally:
                ms = cached["match_state"]
                inn_state = ms.get_current_innings()
                if inn_state and inn_state.innings_id == innings_id:
                    inn_state.striker_id = norm_d['striker_id']
                    inn_state.non_striker_id = norm_d['non_striker_id']
                    inn_state.bowler_id = norm_d['bowler_id']
                    d_dict = {
                        "runs_batter": norm_d['runs_batter'],
                        "runs_extras": norm_d['runs_extras'],
                        "extra_type": norm_d['extra_type'],
                        "is_legal": norm_d['is_legal'],
                        "is_wicket": norm_d['is_wicket'],
                        "wicket_type": norm_d['wicket_type'],
                        "player_dismissed_id": dismissed_id,
                        "fielder_id": norm_d['fielder_id'],
                        "over_number": norm_d['over_number'],
                        "ball_of_over": norm_d['ball_of_over'],
                        "delivery_count": norm_d['delivery_count'],
                        "commentary": norm_d['commentary'],
                        "is_bowler_wicket": norm_d['is_bowler_wicket'],
                        "striker_id": norm_d['striker_id'],
                        "non_striker_id": norm_d['non_striker_id'],
                        "bowler_id": norm_d['bowler_id'],
                        "new_batter_id": norm_d['new_batter_id'],
                        "next_striker_id": norm_d['next_striker_id'],
                    }
                    _ensure_player_names_for_ids(
                        cursor,
                        ms,
                        (
                            norm_d['striker_id'],
                            norm_d['non_striker_id'],
                            norm_d['bowler_id'],
                            dismissed_id,
                            norm_d['fielder_id'],
                            norm_d['new_batter_id'],
                            norm_d['next_striker_id'],
                        ),
                    )
                    ms.apply_delivery(d_dict)
                    _apply_substitutions_to_match_state(ms)
                    cached["delivery_count"] = pre_del_count + 1
                    cached["max_delivery_id"] = new_del_id
                    cached["match_status"] = ms.status
                    cached["winner_id"] = ms.winner_id
                    cached["result_margin"] = ms.result_margin
                else:
                    ms = load_match_state(match_id, is_rebuilding=True, conn=conn, force_full_replay=True)
            else:
                ms = load_match_state(match_id, is_rebuilding=True, conn=conn, force_full_replay=True)

            if ms:
                _persist_match_summary_on_conn(cursor, match_id, ms)
                became_completed = (prev_status != "completed" and ms.status == "completed")

            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        if match_id is not None:
            invalidate_match_state_cache(match_id)
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass

    if became_completed and match_id is not None:
        try:
            invalidate_match_awards_cache(match_id)
        except Exception:
            pass
        try:
            refresh_player_rankings()
        except Exception:
            invalidate_rankings_cache()

    return match_id


def delete_last_delivery(innings_id):
    """
    Deletes the last delivery for an innings (Undo action) and rebuilds verified state in one transaction.
    """
    try:
        from firestore_scoring import is_firestore_enabled, firestore_delete_last_delivery, _get_db
        if is_firestore_enabled():
            db = _get_db()
            if db.collection("innings").document(str(innings_id)).get().exists:
                return firestore_delete_last_delivery(innings_id)
    except Exception as e:
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass

    conn = get_db_connection()
    match_id = None
    was_completed = False
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT match_id FROM innings WHERE id = ?", (innings_id,))
        inn_row = cursor.fetchone()
        if not inn_row:
            return None
        match_id = inn_row['match_id']

        cursor.execute("SELECT status FROM matches WHERE id = ?", (match_id,))
        m_row = cursor.fetchone()
        was_completed = bool(m_row and m_row['status'] in ('completed', 'abandoned'))

        with _get_match_lock(match_id):
            cursor.execute("SELECT id FROM deliveries WHERE innings_id = ? ORDER BY id DESC LIMIT 1", (innings_id,))
            row = cursor.fetchone()
            if row:
                cursor.execute("DELETE FROM deliveries WHERE id = ?", (row['id'],))
                # If undoing from a completed match, reopen match/innings status before full replay rebuild
                if was_completed:
                    cursor.execute("UPDATE matches SET status = 'live', winner_id = NULL, result_margin = NULL WHERE id = ?", (match_id,))
                    cursor.execute("UPDATE innings SET status = 'ongoing' WHERE id = ?", (innings_id,))

            invalidate_match_state_cache(match_id)
            ms = load_match_state(match_id, is_rebuilding=True, conn=conn, force_full_replay=True)
            if ms:
                _persist_match_summary_on_conn(cursor, match_id, ms)
            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        if match_id is not None:
            invalidate_match_state_cache(match_id)
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass

    if match_id is not None:
        try:
            invalidate_match_awards_cache(match_id)
        except Exception:
            pass
        if was_completed:
            invalidate_rankings_cache()

    return match_id


def rebuild_and_cache_match_state(match_id, conn=None, force_full_replay=True):
    """
    Replays all deliveries for a match, then saves the precomputed totals
    (runs, wickets, balls, status, winner, margin) in the database.
    """
    try:
        from firestore_scoring import is_firestore_enabled, firestore_rebuild_and_cache_match_state, _get_db
        if is_firestore_enabled():
            db = _get_db()
            if db.collection("matches").document(str(match_id)).get().exists:
                return firestore_rebuild_and_cache_match_state(match_id)
    except Exception as e:
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass

    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True

    try:
        with _get_match_lock(match_id):
            if force_full_replay:
                invalidate_match_state_cache(match_id)
            match_state = load_match_state(
                match_id,
                is_rebuilding=True,
                conn=conn,
                force_full_replay=force_full_replay,
            )
            if not match_state:
                return
            cursor = conn.cursor()
            _persist_match_summary_on_conn(cursor, match_id, match_state)
            try:
                invalidate_match_awards_cache(match_id, conn=conn)
            except Exception:
                pass
            if close_conn:
                conn.commit()
    except Exception:
        if close_conn:
            try:
                conn.rollback()
            except Exception:
                pass
        invalidate_match_state_cache(match_id)
        raise
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# --- SEARCH & CREATION ENDPOINTS ---

def search_all(query):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        q = f"%{query}%"

        # Players
        cursor.execute("SELECT id, name, batting_style, bowling_style, avatar_url FROM players WHERE name LIKE ? LIMIT 10", (q,))
        players = [dict(row) for row in cursor.fetchall()]

        # Teams
        cursor.execute("SELECT id, name, logo_url FROM teams WHERE name LIKE ? LIMIT 10", (q,))
        teams = [dict(row) for row in cursor.fetchall()]

        # Matches
        cursor.execute("""
            SELECT m.id, m.match_date, m.ground, m.match_format, m.status, m.result_margin,
                   t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            WHERE t1.name LIKE ? OR t2.name LIKE ? OR m.ground LIKE ?
            ORDER BY m.id DESC LIMIT 10
        """, (q, q, q))
        matches = [dict(row) for row in cursor.fetchall()]

        # Tournaments
        cursor.execute("SELECT id, name FROM tournaments WHERE name LIKE ? LIMIT 10", (q,))
        tournaments = [dict(row) for row in cursor.fetchall()]

        return {
            "players": players,
            "teams": teams,
            "matches": matches,
            "tournaments": tournaments
        }
    finally:
        conn.close()

def _map_match_team_scores(m):
    """
    Maps innings scores to team1 and team2 based on batting_team_id.
    Ensures scores are accurately attributed to the respective teams.
    """
    m['team1_runs'] = None
    m['team1_wkts'] = None
    m['team1_balls'] = None
    m['team2_runs'] = None
    m['team2_wkts'] = None
    m['team2_balls'] = None
    m.setdefault('i1_runs', None)
    m.setdefault('i1_wkts', None)
    m.setdefault('i1_balls', None)
    m.setdefault('i2_runs', None)
    m.setdefault('i2_wkts', None)
    m.setdefault('i2_balls', None)

    t1_id = m.get('team1_id')
    t2_id = m.get('team2_id')
    i1_bat = m.get('i1_batting_team_id')
    i2_bat = m.get('i2_batting_team_id')

    if i1_bat is not None:
        if i1_bat == t1_id:
            m['team1_runs'] = m.get('i1_runs')
            m['team1_wkts'] = m.get('i1_wkts')
            m['team1_balls'] = m.get('i1_balls')
        elif i1_bat == t2_id:
            m['team2_runs'] = m.get('i1_runs')
            m['team2_wkts'] = m.get('i1_wkts')
            m['team2_balls'] = m.get('i1_balls')

    if i2_bat is not None:
        if i2_bat == t1_id:
            m['team1_runs'] = m.get('i2_runs')
            m['team1_wkts'] = m.get('i2_wkts')
            m['team1_balls'] = m.get('i2_balls')
        elif i2_bat == t2_id:
            m['team2_runs'] = m.get('i2_runs')
            m['team2_wkts'] = m.get('i2_wkts')
            m['team2_balls'] = m.get('i2_balls')

    # Fallback if batting_team_id was missing (e.g. legacy records or mock tests)
    if m['team1_runs'] is None and m['team2_runs'] is None and (m.get('i1_runs') is not None or m.get('i2_runs') is not None):
        m['team1_runs'] = m.get('i1_runs')
        m['team1_wkts'] = m.get('i1_wkts')
        m['team1_balls'] = m.get('i1_balls')
        m['team2_runs'] = m.get('i2_runs')
        m['team2_wkts'] = m.get('i2_wkts')
        m['team2_balls'] = m.get('i2_balls')

    return m

def get_recent_matches(limit=5):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT m.id, m.match_date, m.match_time, m.ground, m.match_format, m.status, m.result_margin,
                   m.team1_id, m.team2_id,
                   t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo,
                   i1.batting_team_id AS i1_batting_team_id,
                   i1.total_runs AS i1_runs, i1.total_wickets AS i1_wkts, i1.balls_bowled AS i1_balls,
                   i2.batting_team_id AS i2_batting_team_id,
                   i2.total_runs AS i2_runs, i2.total_wickets AS i2_wkts, i2.balls_bowled AS i2_balls
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            LEFT JOIN innings i1 ON m.id = i1.match_id AND i1.innings_number = 1
            LEFT JOIN innings i2 ON m.id = i2.match_id AND i2.innings_number = 2
            ORDER BY m.id DESC LIMIT ?
        """, (limit,))
        rows = cursor.fetchall()
        return [_map_match_team_scores(dict(row)) for row in rows]
    finally:
        conn.close()

def get_live_matches():
    try:
        from firestore_scoring import is_firestore_enabled, firestore_get_live_matches
        if is_firestore_enabled():
            return firestore_get_live_matches()
    except Exception as e:
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT m.id, m.ground, m.match_format, m.status, m.overs_limit,
                   m.team1_id, m.team2_id,
                   t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo,
                   i1.id AS i1_id, i1.batting_team_id AS i1_batting_team_id, i1.total_runs AS i1_runs, i1.total_wickets AS i1_wkts, i1.balls_bowled AS i1_balls,
                   i2.id AS i2_id, i2.batting_team_id AS i2_batting_team_id, i2.total_runs AS i2_runs, i2.total_wickets AS i2_wkts, i2.balls_bowled AS i2_balls,
                   m.current_innings_id
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            LEFT JOIN innings i1 ON m.id = i1.match_id AND i1.innings_number = 1
            LEFT JOIN innings i2 ON m.id = i2.match_id AND i2.innings_number = 2
            WHERE m.status IN ('live', 'toss_done')
            ORDER BY m.id DESC
        """, ())
        rows = cursor.fetchall()
        return [_map_match_team_scores(dict(row)) for row in rows]
    finally:
        conn.close()


# --- DYNAMIC PLAYER PROFILE STATISTICS ---

def get_player_profile(player_id):
    """
    Returns player info and calculates dynamic career stats and match performances.
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # 1. Info
        cursor.execute("SELECT * FROM players WHERE id = ?", (player_id,))
        player_row = cursor.fetchone()
        if not player_row:
            return None
        player_info = dict(player_row)

        # 2. Batting career stats
        cursor.execute("SELECT COUNT(DISTINCT match_id) AS matches_played FROM match_players WHERE player_id = ?", (player_id,))
        matches_played = cursor.fetchone()[0] or 0

        cursor.execute("""
            SELECT
                SUM(runs_batter) AS total_runs,
                COUNT(CASE WHEN extra_type IS NULL OR extra_type != 'wide' THEN 1 END) AS balls_faced,
                SUM(CASE WHEN runs_batter = 4 THEN 1 ELSE 0 END) AS fours,
                SUM(CASE WHEN runs_batter = 6 THEN 1 ELSE 0 END) AS sixes
            FROM deliveries
            WHERE striker_id = ?
        """, (player_id,))
        row = cursor.fetchone()
        bat_row = dict(row) if row else {"total_runs": 0, "balls_faced": 0, "fours": 0, "sixes": 0}
        bat_row['matches_played'] = matches_played

        # Number of innings actually batted (faced at least 1 ball or was in crease)
        cursor.execute("""
            SELECT COUNT(DISTINCT innings_id)
            FROM deliveries
            WHERE striker_id = ? OR non_striker_id = ?
        """, (player_id, player_id))
        bat_innings = cursor.fetchone()[0]

        # Dismissals count (Innings - Not Outs)
        cursor.execute("""
            SELECT COUNT(*)
            FROM deliveries
            WHERE is_wicket = 1
              AND (player_dismissed_id = ? OR (player_dismissed_id IS NULL AND striker_id = ?))
              AND (wicket_type IS NULL OR wicket_type != 'retired_hurt')
        """, (player_id, player_id))
        dismissals = cursor.fetchone()[0]

        not_outs = max(0, bat_innings - dismissals)

        # Highest score in an innings
        cursor.execute("""
            SELECT innings_id, SUM(runs_batter) AS innings_runs
            FROM deliveries
            WHERE striker_id = ?
            GROUP BY innings_id
            ORDER BY innings_runs DESC LIMIT 1
        """, (player_id,))
        high_row = cursor.fetchone()
        high_score = high_row['innings_runs'] if high_row else 0
        # check if not out in that high score innings
        if high_row:
            cursor.execute("""
                SELECT COUNT(*) FROM deliveries
                WHERE innings_id = ?
                  AND is_wicket = 1
                  AND (player_dismissed_id = ? OR (player_dismissed_id IS NULL AND striker_id = ?))
                  AND (wicket_type IS NULL OR wicket_type != 'retired_hurt')
            """, (high_row['innings_id'], player_id, player_id))
            was_out = cursor.fetchone()[0] > 0
            high_score_str = f"{high_score}" if was_out else f"{high_score}*"
        else:
            high_score_str = "0"

        # Count of 30s, 50s, 100s
        cursor.execute("""
            SELECT innings_runs FROM (
                SELECT SUM(runs_batter) AS innings_runs
                FROM deliveries
                WHERE striker_id = ?
                GROUP BY innings_id
            ) AS bat_hundreds WHERE innings_runs >= 100
        """, (player_id,))
        hundreds = len(cursor.fetchall())

        cursor.execute("""
            SELECT innings_runs FROM (
                SELECT SUM(runs_batter) AS innings_runs
                FROM deliveries
                WHERE striker_id = ?
                GROUP BY innings_id
            ) AS bat_fifties WHERE innings_runs >= 50 AND innings_runs < 100
        """, (player_id,))
        fifties = len(cursor.fetchall())

        cursor.execute("""
            SELECT innings_runs FROM (
                SELECT SUM(runs_batter) AS innings_runs
                FROM deliveries
                WHERE striker_id = ?
                GROUP BY innings_id
            ) AS bat_thirties WHERE innings_runs >= 30 AND innings_runs < 50
        """, (player_id,))
        thirties = len(cursor.fetchall())

        cursor.execute("""
            SELECT innings_runs FROM (
                SELECT SUM(runs_batter) AS innings_runs
                FROM deliveries
                WHERE striker_id = ?
                GROUP BY innings_id
            ) AS bat_zeros WHERE innings_runs = 0
        """, (player_id,))
        # Ducks count (out for 0)
        cursor.execute("""
            SELECT COUNT(DISTINCT d.innings_id)
            FROM deliveries d
            WHERE d.is_wicket = 1
              AND (d.player_dismissed_id = ? OR (d.player_dismissed_id IS NULL AND d.striker_id = ?))
              AND (d.wicket_type IS NULL OR d.wicket_type != 'retired_hurt')
              AND (SELECT COALESCE(SUM(runs_batter), 0) FROM deliveries WHERE striker_id = ? AND innings_id = d.innings_id) = 0
        """, (player_id, player_id, player_id))
        ducks = cursor.fetchone()[0]

        # Assemble Batting Stats
        total_runs = bat_row['total_runs'] or 0
        balls_faced = bat_row['balls_faced'] or 0
        bat_average = round(total_runs / dismissals, 2) if dismissals > 0 else "-"
        bat_sr = round((total_runs * 100) / balls_faced, 2) if balls_faced > 0 else 0.0

        batting_stats = {
            "matches": bat_row['matches_played'] or 0,
            "innings": bat_innings,
            "runs": total_runs,
            "balls": balls_faced,
            "high_score": high_score_str,
            "average": bat_average,
            "strike_rate": bat_sr,
            "fours": bat_row['fours'] or 0,
            "sixes": bat_row['sixes'] or 0,
            "thirties": thirties,
            "fifties": fifties,
            "hundreds": hundreds,
            "ducks": ducks,
            "not_outs": not_outs
        }

        # 3. Bowling career stats
        # Overs and runs conceded
        # Under MCC bowler is charged with runs_batter + Wides + No Balls
        cursor.execute("""
            SELECT
                COUNT(CASE WHEN is_legal = 1 THEN 1 END) AS legal_balls,
                SUM(CASE WHEN extra_type = 'wide' THEN 1 + runs_extras
                         WHEN extra_type = 'noball' THEN 1 + runs_batter
                         ELSE runs_batter END) AS runs_conceded,
                SUM(CASE WHEN is_wicket = 1 AND is_bowler_wicket = 1 THEN 1 ELSE 0 END) AS wickets
            FROM deliveries
            WHERE bowler_id = ?
        """, (player_id,))
        bowl_row = cursor.fetchone()

        # Bowling Innings count
        cursor.execute("SELECT COUNT(DISTINCT innings_id) FROM deliveries WHERE bowler_id = ?", (player_id,))
        bowl_innings = cursor.fetchone()[0]

        # Maidens count:
        # Need to load all completed bowler overs and count where over total bowler runs = 0 and no illegal deliveries
        # In sqlite, we can compute it by grouping by (innings_id, over_number)
        cursor.execute("""
            SELECT innings_id, over_number,
                   COUNT(CASE WHEN is_legal = 1 THEN 1 END) AS legal_balls,
                   SUM(CASE WHEN extra_type = 'wide' THEN 1 + runs_extras
                            WHEN extra_type = 'noball' THEN 1 + runs_batter
                            ELSE runs_batter END) AS bowler_runs
            FROM deliveries
            WHERE bowler_id = ?
            GROUP BY innings_id, over_number
            HAVING COUNT(CASE WHEN is_legal = 1 THEN 1 END) = 6
               AND COALESCE(SUM(CASE WHEN extra_type = 'wide' THEN 1 + runs_extras
                                     WHEN extra_type = 'noball' THEN 1 + runs_batter
                                     ELSE runs_batter END), 0) = 0
               AND COUNT(CASE WHEN is_legal = 0 THEN 1 END) = 0
        """, (player_id,))
        maidens = len(cursor.fetchall())

        # Best Bowling Figures
        cursor.execute("""
            SELECT innings_id,
                   SUM(CASE WHEN is_wicket = 1 AND is_bowler_wicket = 1 THEN 1 ELSE 0 END) AS wickets_inn,
                   SUM(CASE WHEN extra_type = 'wide' THEN 1 + runs_extras
                            WHEN extra_type = 'noball' THEN 1 + runs_batter
                            ELSE runs_batter END) AS runs_inn
            FROM deliveries
            WHERE bowler_id = ?
            GROUP BY innings_id
            ORDER BY wickets_inn DESC, runs_inn ASC LIMIT 1
        """, (player_id,))
        best_row = cursor.fetchone()
        best_bowling = f"{best_row['wickets_inn']}/{best_row['runs_inn']}" if best_row else "-"

        # 3-wicket and 5-wicket hauls
        cursor.execute("""
            SELECT wickets_inn FROM (
                SELECT SUM(CASE WHEN is_wicket = 1 AND is_bowler_wicket = 1 THEN 1 ELSE 0 END) AS wickets_inn
                FROM deliveries
                WHERE bowler_id = ?
                GROUP BY innings_id
            ) AS bowl_five_wkts WHERE wickets_inn >= 5
        """, (player_id,))
        five_wkt = len(cursor.fetchall())

        cursor.execute("""
            SELECT wickets_inn FROM (
                SELECT SUM(CASE WHEN is_wicket = 1 AND is_bowler_wicket = 1 THEN 1 ELSE 0 END) AS wickets_inn
                FROM deliveries
                WHERE bowler_id = ?
                GROUP BY innings_id
            ) AS bowl_three_wkts WHERE wickets_inn >= 3 AND wickets_inn < 5
        """, (player_id,))
        three_wkt = len(cursor.fetchall())

        legal_balls = bowl_row['legal_balls'] or 0
        runs_conceded = bowl_row['runs_conceded'] or 0
        wickets = bowl_row['wickets'] or 0

        bowl_average = round(runs_conceded / wickets, 2) if wickets > 0 else "-"
        bowl_econ = round((runs_conceded * 6) / legal_balls, 2) if legal_balls > 0 else 0.0
        bowl_overs = f"{legal_balls // 6}.{legal_balls % 6}"

        bowling_stats = {
            "innings": bowl_innings,
            "overs": bowl_overs,
            "balls": legal_balls,
            "runs_conceded": runs_conceded,
            "wickets": wickets,
            "average": bowl_average,
            "economy": bowl_econ,
            "maidens": maidens,
            "best_bowling": best_bowling,
            "three_wickets": three_wkt,
            "five_wickets": five_wkt
        }

        # 4. Fielding stats
        cursor.execute("SELECT COUNT(*) FROM deliveries WHERE fielder_id = ? AND wicket_type = 'caught'", (player_id,))
        catches = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM deliveries WHERE fielder_id = ? AND wicket_type = 'stumped'", (player_id,))
        stumpings = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM deliveries WHERE fielder_id = ? AND wicket_type = 'run_out'", (player_id,))
        run_outs = cursor.fetchone()[0]

        fielding_stats = {
            "catches": catches,
            "stumpings": stumpings,
            "run_outs": run_outs
        }

        # 5. Recent Match Performances (Last 5 batting/bowling scores)
        cursor.execute("""
            SELECT m.id, m.match_date, t1.name AS team1, t2.name AS team2,
                   (SELECT SUM(d.runs_batter) FROM deliveries d JOIN innings i ON d.innings_id = i.id WHERE d.striker_id = ? AND i.match_id = m.id) AS batter_runs,
                   (SELECT COUNT(CASE WHEN d.extra_type IS NULL OR d.extra_type != 'wide' THEN 1 END) FROM deliveries d JOIN innings i ON d.innings_id = i.id WHERE d.striker_id = ? AND i.match_id = m.id) AS batter_balls,
                   (SELECT COUNT(*) FROM deliveries d JOIN innings i ON d.innings_id = i.id WHERE d.is_wicket = 1 AND (d.player_dismissed_id = ? OR (d.player_dismissed_id IS NULL AND d.striker_id = ?)) AND (d.wicket_type IS NULL OR d.wicket_type != 'retired_hurt') AND i.match_id = m.id) AS was_dismissed,
                   (SELECT SUM(CASE WHEN d.is_wicket = 1 AND d.is_bowler_wicket = 1 THEN 1 ELSE 0 END) FROM deliveries d JOIN innings i ON d.innings_id = i.id WHERE d.bowler_id = ? AND i.match_id = m.id) AS bowler_wkts,
                   (SELECT SUM(CASE WHEN d.extra_type = 'wide' THEN 1 + d.runs_extras WHEN d.extra_type = 'noball' THEN 1 + d.runs_batter ELSE d.runs_batter END) FROM deliveries d JOIN innings i ON d.innings_id = i.id WHERE d.bowler_id = ? AND i.match_id = m.id) AS bowler_runs
            FROM match_players mp
            JOIN matches m ON mp.match_id = m.id
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            WHERE mp.player_id = ?
            GROUP BY m.id, m.match_date, t1.name, t2.name
            ORDER BY m.id DESC LIMIT 5
        """, (player_id, player_id, player_id, player_id, player_id, player_id, player_id))
        recent_performances = [dict(row) for row in cursor.fetchall()]

        # Get Teams player is part of
        cursor.execute("""
            SELECT t.id, t.name, t.logo_url
            FROM team_players tp
            JOIN teams t ON tp.team_id = t.id
            WHERE tp.player_id = ?
        """, (player_id,))
        teams_list = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    # 6. Career Rankings Summary
    try:
        from rankings import get_player_career_ranking_summary
        ranking_summary = get_player_career_ranking_summary(player_id)
    except Exception:
        ranking_summary = {
            "batting": None,
            "bowling": None,
            "fielding": None,
            "total_completed_matches": 0,
            "min_participation": 0
        }
    
    return {
        "info": player_info,
        "batting": batting_stats,
        "bowling": bowling_stats,
        "fielding": fielding_stats,
        "recent": recent_performances,
        "teams": teams_list,
        "rankings": ranking_summary
    }


# --- DYNAMIC TEAM STATISTICS & PROFILE ---

def get_team_profile(team_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM teams WHERE id = ?", (team_id,))
        team_row = cursor.fetchone()
        if not team_row:
            return None
        team_info = dict(team_row)

        # Get team players
        cursor.execute("""
            SELECT p.id, p.name, p.batting_style, p.bowling_style, p.avatar_url
            FROM team_players tp
            JOIN players p ON tp.player_id = p.id
            WHERE tp.team_id = ?
        """, (team_id,))
        players = [dict(row) for row in cursor.fetchall()]

        # Calculate Wins, Losses, Ties dynamically
        cursor.execute("""
            SELECT
                COUNT(*) AS played,
                SUM(CASE WHEN winner_id = ? THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN winner_id != ? AND winner_id IS NOT NULL AND status = 'completed' THEN 1 ELSE 0 END) AS losses,
                SUM(CASE WHEN result_margin = 'match tied' THEN 1 ELSE 0 END) AS ties
            FROM matches
            WHERE (team1_id = ? OR team2_id = ?) AND status = 'completed'
        """, (team_id, team_id, team_id, team_id))
        stats_row = cursor.fetchone()

        # Match History
        cursor.execute("""
            SELECT m.id, m.match_date, m.ground, m.match_format, m.status, m.result_margin, m.winner_id,
                   t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            WHERE m.team1_id = ? OR m.team2_id = ?
            ORDER BY m.id DESC LIMIT 10
        """, (team_id, team_id))
        matches = [dict(row) for row in cursor.fetchall()]

        return {
            "info": team_info,
            "players": players,
            "stats": {
                "played": stats_row['played'] or 0,
                "wins": stats_row['wins'] or 0,
                "losses": stats_row['losses'] or 0,
                "ties": stats_row['ties'] or 0
            },
            "matches": matches
        }
    finally:
        conn.close()


# --- DYNAMIC TOURNAMENT POINT TABLE & LEADERBOARDS ---

def get_tournament_details(tournament_id):
    """
    Returns tournament info, points table (with correct NRR calculations),
    fixtures, and player leaderboards.
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # 1. Info
        cursor.execute("SELECT * FROM tournaments WHERE id = ?", (tournament_id,))
        tourney_row = cursor.fetchone()
        if not tourney_row:
            return None
        tourney_info = dict(tourney_row)

        # 2. Get teams in tournament
        cursor.execute("""
            SELECT t.id, t.name, t.logo_url
            FROM tournament_teams tt
            JOIN teams t ON tt.team_id = t.id
            WHERE tt.tournament_id = ?
        """, (tournament_id,))
        teams = [dict(row) for row in cursor.fetchall()]

        # 3. Retrieve all matches for this tournament to calculate points & NRR
        cursor.execute("""
            SELECT m.id, m.team1_id, m.team2_id, m.status, m.winner_id, m.result_margin, m.overs_limit,
                   i1.batting_team_id AS i1_batting_team_id,
                   i1.total_runs AS i1_runs, i1.total_wickets AS i1_wkts, i1.balls_bowled AS i1_balls,
                   i2.batting_team_id AS i2_batting_team_id,
                   i2.total_runs AS i2_runs, i2.total_wickets AS i2_wkts, i2.balls_bowled AS i2_balls
            FROM matches m
            LEFT JOIN innings i1 ON m.id = i1.match_id AND i1.innings_number = 1
            LEFT JOIN innings i2 ON m.id = i2.match_id AND i2.innings_number = 2
            WHERE m.tournament_id = ?
        """, (tournament_id,))
        matches_list = cursor.fetchall()

        # Initialize points table structure for each team
        # team_id -> dict
        table = {}
        for team in teams:
            table[team['id']] = {
                "team_id": team['id'],
                "name": team['name'],
                "logo_url": team['logo_url'],
                "played": 0,
                "won": 0,
                "lost": 0,
                "tied": 0,
                "nr": 0,
                "points": 0,
                "total_runs_scored": 0,
                "total_overs_faced": 0.0,
                "total_runs_conceded": 0,
                "total_overs_bowled": 0.0,
                "nrr": 0.0
            }

        # Win / Tie Points Config
        win_pts = tourney_info['win_points']
        tie_pts = tourney_info['tie_points']
        nr_pts = tourney_info['nr_points']

        # Process each match to calculate NRR and Points
        for m in matches_list:
            t1, t2 = m['team1_id'], m['team2_id']
            status = m['status']
            winner = m['winner_id']
            margin = m['result_margin']
            overs_limit = m['overs_limit']

            # We only count completed or abandoned/tied matches
            if status not in ['completed', 'abandoned']:
                continue

            # Initialize rows if teams are in tourney
            if t1 not in table or t2 not in table:
                continue

            table[t1]['played'] += 1
            table[t2]['played'] += 1

            # Points allocation
            if status == 'abandoned' or margin == 'no result':
                table[t1]['nr'] += 1
                table[t2]['nr'] += 1
                table[t1]['points'] += nr_pts
                table[t2]['points'] += nr_pts
                # No NRR impact for abandoned matches
                continue

            if margin == 'match tied':
                table[t1]['tied'] += 1
                table[t2]['tied'] += 1
                table[t1]['points'] += tie_pts
                table[t2]['points'] += tie_pts
                # Tie typically has 0 NRR difference, but let's count actual runs scored/overs faced to be precise
            elif winner == t1:
                table[t1]['won'] += 1
                table[t1]['points'] += win_pts
                table[t2]['lost'] += 1
            elif winner == t2:
                table[t2]['won'] += 1
                table[t2]['points'] += win_pts
                table[t1]['lost'] += 1

            # NRR Runs and Overs faced accumulation
            # Innings 1 details
            i1_runs = m['i1_runs'] or 0
            i1_wkts = m['i1_wkts'] or 0
            i1_balls = m['i1_balls'] or 0

            # Innings 2 details
            i2_runs = m['i2_runs'] or 0
            i2_wkts = m['i2_wkts'] or 0
            i2_balls = m['i2_balls'] or 0

            # Resolve actual batting & bowling teams for Innings 1 and Innings 2
            bat_team_1 = m['i1_batting_team_id'] if m['i1_batting_team_id'] is not None else t1
            bowl_team_1 = t2 if bat_team_1 == t1 else t1

            bat_team_2 = m['i2_batting_team_id'] if m['i2_batting_team_id'] is not None else bowl_team_1
            bowl_team_2 = t1 if bat_team_2 == t2 else t2

            # --- Innings 1 ---
            if bat_team_1 in table and bowl_team_1 in table:
                table[bat_team_1]['total_runs_scored'] += i1_runs
                table[bowl_team_1]['total_runs_conceded'] += i1_runs

                # ICC Rule: If team is bowled out, overs faced is set to maximum overs limit
                cursor.execute("SELECT COUNT(*) FROM match_players WHERE match_id = ? AND team_id = ?", (m['id'], bat_team_1))
                bat1_players_count = cursor.fetchone()[0] or 11
                bat1_all_out_wkts = bat1_players_count - 1

                if i1_wkts >= bat1_all_out_wkts:
                    table[bat_team_1]['total_overs_faced'] += overs_limit
                    table[bowl_team_1]['total_overs_bowled'] += overs_limit
                else:
                    overs_faced_val = (i1_balls // 6) + (i1_balls % 6) / 6.0
                    table[bat_team_1]['total_overs_faced'] += overs_faced_val
                    table[bowl_team_1]['total_overs_bowled'] += overs_faced_val

            # --- Innings 2 ---
            if bat_team_2 in table and bowl_team_2 in table:
                table[bat_team_2]['total_runs_scored'] += i2_runs
                table[bowl_team_2]['total_runs_conceded'] += i2_runs

                cursor.execute("SELECT COUNT(*) FROM match_players WHERE match_id = ? AND team_id = ?", (m['id'], bat_team_2))
                bat2_players_count = cursor.fetchone()[0] or 11
                bat2_all_out_wkts = bat2_players_count - 1

                if i2_wkts >= bat2_all_out_wkts:
                    table[bat_team_2]['total_overs_faced'] += overs_limit
                    table[bowl_team_2]['total_overs_bowled'] += overs_limit
                else:
                    overs_faced_val = (i2_balls // 6) + (i2_balls % 6) / 6.0
                    table[bat_team_2]['total_overs_faced'] += overs_faced_val
                    table[bowl_team_2]['total_overs_bowled'] += overs_faced_val

        # Finalize NRR calculations and sort table
        points_table = []
        for team_id, t_stats in table.items():
            scored_rate = t_stats['total_runs_scored'] / t_stats['total_overs_faced'] if t_stats['total_overs_faced'] > 0 else 0.0
            conceded_rate = t_stats['total_runs_conceded'] / t_stats['total_overs_bowled'] if t_stats['total_overs_bowled'] > 0 else 0.0
            t_stats['nrr'] = round(scored_rate - conceded_rate, 3)
            points_table.append(t_stats)

        # Sort by Points (descending), then Net Run Rate (descending), then Wins
        points_table.sort(key=lambda x: (x['points'], x['nrr'], x['won']), reverse=True)

        # 4. Tournament Fixtures/Matches
        cursor.execute("""
            SELECT m.id, m.match_date, m.ground, m.match_format, m.status, m.result_margin,
                   t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            WHERE m.tournament_id = ?
            ORDER BY m.id DESC
        """, (tournament_id,))
        fixtures = [dict(row) for row in cursor.fetchall()]

        # 5. Top Run Scorers (Leaderboard)
        cursor.execute("""
            SELECT p.id, p.name, p.avatar_url, t.name AS team_name,
                   SUM(d.runs_batter) AS total_runs,
                   COUNT(DISTINCT d.innings_id) AS innings_batted
            FROM deliveries d
            JOIN players p ON d.striker_id = p.id
            JOIN innings i ON d.innings_id = i.id
            JOIN matches m ON i.match_id = m.id
            JOIN teams t ON i.batting_team_id = t.id
            WHERE m.tournament_id = ?
            GROUP BY p.id, p.name, p.avatar_url, t.name
            ORDER BY total_runs DESC LIMIT 5
        """, (tournament_id,))
        top_scorers = [dict(row) for row in cursor.fetchall()]

        # 6. Top Wicket Takers (Leaderboard)
        cursor.execute("""
            SELECT p.id, p.name, p.avatar_url, t.name AS team_name,
                   SUM(CASE WHEN d.is_wicket = 1 AND d.is_bowler_wicket = 1 THEN 1 ELSE 0 END) AS total_wickets
            FROM deliveries d
            JOIN players p ON d.bowler_id = p.id
            JOIN innings i ON d.innings_id = i.id
            JOIN matches m ON i.match_id = m.id
            JOIN teams t ON i.bowling_team_id = t.id
            WHERE m.tournament_id = ?
            GROUP BY p.id, p.name, p.avatar_url, t.name
            ORDER BY total_wickets DESC LIMIT 5
        """, (tournament_id,))
        top_bowlers = [dict(row) for row in cursor.fetchall()]

        return {
            "info": tourney_info,
            "teams": teams,
            "points_table": points_table,
            "fixtures": fixtures,
            "top_scorers": top_scorers,
            "top_bowlers": top_bowlers
        }
    finally:
        conn.close()
