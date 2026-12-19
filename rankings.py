"""
rankings.py - Player Career Ranking System for CricScorer.

Implements three independent career rankings (Best Batsman, Best Bowler, Best Fielder)
based on completed matches, existing MVP points, 50% participation eligibility rule,
and global inactivity penalties.
"""

import copy
import json
import math
import os
import threading
from typing import Dict, List, Any, Optional
from awards import calculate_awards
import database

RANKINGS_CACHE_KEY = "player_rankings_v1"
_RANKINGS_CACHE_LOCK = threading.Lock()
_RANKINGS_RECALC_LOCK = threading.Lock()
_RANKINGS_MEMORY_CACHE: Dict[str, Any] = {
    "db_id": None,
    "completed_count": None,
    "max_match_id": None,
    "invalidated": True,
    "epoch": 0,
    "data": None,
}


def _current_db_cache_key() -> str:
    if os.environ.get("SQLITE_DB_PATH", "").strip():
        return f"sqlite:{os.environ['SQLITE_DB_PATH'].strip()}"
    if os.environ.get("TEST_DATABASE_URL", "").strip():
        return f"pg_test:{os.environ['TEST_DATABASE_URL'].strip()}"
    if os.environ.get("DATABASE_URL", "").strip():
        return f"pg:{hash(os.environ['DATABASE_URL'].strip())}"
    return "sqlite:cricscorer.db"


def invalidate_rankings_cache(conn=None):
    """Invalidate both in-memory and DB-persisted career rankings cache."""
    with _RANKINGS_CACHE_LOCK:
        _RANKINGS_MEMORY_CACHE["invalidated"] = True
        _RANKINGS_MEMORY_CACHE["data"] = None
        _RANKINGS_MEMORY_CACHE["completed_count"] = None
        _RANKINGS_MEMORY_CACHE["max_match_id"] = None
        _RANKINGS_MEMORY_CACHE["epoch"] += 1

    close_conn = False
    try:
        if conn is None:
            conn = database.get_db_connection()
            close_conn = True
        cur = conn.cursor()
        cur.execute(
            "UPDATE admin_statistics_cache SET completed_matches_count = -1 WHERE stat_key = ?",
            (RANKINGS_CACHE_KEY,),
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


def _get_warm_memory_rankings(db_id: str) -> Optional[Dict[str, Any]]:
    with _RANKINGS_CACHE_LOCK:
        if (
            not _RANKINGS_MEMORY_CACHE["invalidated"]
            and _RANKINGS_MEMORY_CACHE["data"] is not None
            and _RANKINGS_MEMORY_CACHE["db_id"] == db_id
        ):
            return copy.deepcopy(_RANKINGS_MEMORY_CACHE["data"])
    return None


def get_cached_player_rankings(conn=None, force_refresh: bool = False) -> Dict[str, Any]:
    """Return cached career rankings from L1 memory (no DB conn) or L2 DB cache with singleflight calculation."""
    if conn is not None:
        return calculate_player_rankings(conn=conn)

    db_id = _current_db_cache_key()
    if not force_refresh:
        warm = _get_warm_memory_rankings(db_id)
        if warm is not None:
            return warm

    with _RANKINGS_RECALC_LOCK:
        if not force_refresh:
            warm = _get_warm_memory_rankings(db_id)
            if warm is not None:
                return warm

        with _RANKINGS_CACHE_LOCK:
            start_epoch = _RANKINGS_MEMORY_CACHE["epoch"]

        conn = database.get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM matches WHERE status = 'completed'")
            c_row = cur.fetchone()
            completed_count = int(c_row[0] or 0) if c_row else 0
            max_match_id = int(c_row[1] or 0) if c_row else 0

            cache_row = None
            try:
                cur.execute(
                    "SELECT id, params_json, result_json, completed_matches_count "
                    "FROM admin_statistics_cache WHERE stat_key = ? LIMIT 1",
                    (RANKINGS_CACHE_KEY,),
                )
                cache_row = cur.fetchone()
            except Exception:
                cache_row = None

            db_cache_invalidated = cache_row is not None and int(cache_row["completed_matches_count"]) < 0

            if not force_refresh and not db_cache_invalidated and cache_row is not None:
                try:
                    cached_cnt = int(cache_row["completed_matches_count"])
                    cached_params = json.loads(cache_row["params_json"] or "{}")
                    if cached_cnt == completed_count and cached_params.get("max_match_id") == max_match_id:
                        parsed = json.loads(cache_row["result_json"])
                        with _RANKINGS_CACHE_LOCK:
                            if _RANKINGS_MEMORY_CACHE["epoch"] == start_epoch:
                                _RANKINGS_MEMORY_CACHE.update({
                                    "db_id": db_id,
                                    "completed_count": completed_count,
                                    "max_match_id": max_match_id,
                                    "invalidated": False,
                                    "data": copy.deepcopy(parsed),
                                })
                        return parsed
                except Exception:
                    pass

            fresh = calculate_player_rankings(conn=conn)
            params_json = json.dumps({"scope": "career", "max_match_id": max_match_id}, sort_keys=True)
            result_json = json.dumps(fresh)
            try:
                if cache_row is not None:
                    cur.execute(
                        "UPDATE admin_statistics_cache "
                        "SET params_json = ?, result_json = ?, completed_matches_count = ?, calculated_at = CURRENT_TIMESTAMP "
                        "WHERE id = ?",
                        (params_json, result_json, completed_count, cache_row["id"]),
                    )
                else:
                    cur.execute(
                        "INSERT INTO admin_statistics_cache (stat_key, params_json, result_json, completed_matches_count) "
                        "VALUES (?, ?, ?, ?)",
                        (RANKINGS_CACHE_KEY, params_json, result_json, completed_count),
                    )
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass

            with _RANKINGS_CACHE_LOCK:
                if _RANKINGS_MEMORY_CACHE["epoch"] == start_epoch:
                    _RANKINGS_MEMORY_CACHE.update({
                        "db_id": db_id,
                        "completed_count": completed_count,
                        "max_match_id": max_match_id,
                        "invalidated": False,
                        "data": copy.deepcopy(fresh),
                    })
            return fresh
        finally:
            try:
                conn.close()
            except Exception:
                pass


def calculate_player_rankings(conn=None) -> Dict[str, Any]:
    """
    Computes career rankings for Best Batsmen, Best Bowlers, and Best Fielders.
    Based on completed matches only.
    """
    close_conn = False
    if conn is None:
        conn = database.get_db_connection()
        close_conn = True

    try:
        cursor = conn.cursor()

        # 1. Fetch all registered players
        cursor.execute("SELECT id, name, avatar_url, batting_style, bowling_style, is_keeper FROM players ORDER BY id ASC")
        players_rows = cursor.fetchall()
        players_dict = {
            row['id']: {
                "id": row['id'],
                "name": row['name'],
                "avatar_url": row['avatar_url'] or f"https://api.dicebear.com/7.x/bottts/svg?seed={row['name'].replace(' ', '')}",
                "batting_style": row['batting_style'] or "",
                "bowling_style": row['bowling_style'] or "",
                "is_keeper": row['is_keeper'] or 0,
                "team_name": "-",
                "team_logo": ""
            }
            for row in players_rows
        }

        # Fetch player latest team mappings
        cursor.execute("""
            SELECT tp.player_id, t.name as team_name, t.logo_url as team_logo
            FROM team_players tp
            JOIN teams t ON tp.team_id = t.id
            ORDER BY tp.team_id DESC
        """)
        for r in cursor.fetchall():
            pid = r['player_id']
            if pid in players_dict:
                players_dict[pid]["team_name"] = r['team_name']
                players_dict[pid]["team_logo"] = r['team_logo'] or ""

        # 2. Fetch all completed matches ordered chronologically by ID
        cursor.execute("""
            SELECT id, match_date, match_time, match_format, overs_limit
            FROM matches
            WHERE status = 'completed'
            ORDER BY id ASC
        """)
        completed_matches = cursor.fetchall()
        total_completed = len(completed_matches)

        if total_completed == 0:
            return {
                "total_completed_matches": 0,
                "min_participation": 0,
                "batsmen": [],
                "bowlers": [],
                "fielders": []
            }

        # 50% Rule Eligibility Calculation
        if total_completed < 4:
            min_participation = 1
        else:
            min_participation = math.ceil(total_completed * 0.5)

        # Initialize tracking dictionaries for all registered players
        total_participations: Dict[int, int] = {pid: 0 for pid in players_dict}
        inactivity_streak: Dict[int, int] = {pid: 0 for pid in players_dict}

        # Batting stats
        batting_total_points: Dict[int, float] = {pid: 0.0 for pid in players_dict}
        batting_raw_points: Dict[int, float] = {pid: 0.0 for pid in players_dict}
        batting_matches_count: Dict[int, int] = {pid: 0 for pid in players_dict}

        # Bowling stats
        bowling_total_points: Dict[int, float] = {pid: 0.0 for pid in players_dict}
        bowling_raw_points: Dict[int, float] = {pid: 0.0 for pid in players_dict}
        bowling_matches_count: Dict[int, int] = {pid: 0 for pid in players_dict}

        # Fielding stats
        fielding_total_points: Dict[int, float] = {pid: 0.0 for pid in players_dict}
        fielding_raw_points: Dict[int, float] = {pid: 0.0 for pid in players_dict}
        fielding_matches_count: Dict[int, int] = {pid: 0 for pid in players_dict}

        # 3. Process completed matches chronologically
        use_shared_conn = type(conn).__name__ != "MockConnection"
        for m_row in completed_matches:
            match_id = m_row['id']
            match_state = (
                database.load_match_state(match_id, conn=conn)
                if use_shared_conn
                else database.load_match_state(match_id)
            )
            if not match_state:
                continue

            # Fetch Playing XI player IDs for this match
            cursor.execute("SELECT player_id FROM match_players WHERE match_id = ?", (match_id,))
            playing_xi_ids = {r['player_id'] for r in cursor.fetchall()}

            # Run existing awards computation for this match
            awards = (
                calculate_awards(match_state, conn=conn)
                if use_shared_conn
                else calculate_awards(match_state)
            )
            perf_table = awards.get("performance_table", [])
            perf_by_id = {p["id"]: p for p in perf_table}

            # Identify all players who participated in this match
            match_participating_ids = set(playing_xi_ids)

            # Also check deliveries and scorecards for any participation
            for inn in match_state.innings:
                for p_id, b_data in inn.batting_scores.items():
                    p_id = int(p_id)
                    if b_data.get("balls", 0) > 0 or b_data.get("runs", 0) > 0 or b_data.get("status") in ["batting", "out", "not_out", "retired_hurt"]:
                        match_participating_ids.add(p_id)

                for p_id, bowl_data in inn.bowling_scores.items():
                    p_id = int(p_id)
                    if bowl_data.get("balls", 0) > 0:
                        match_participating_ids.add(p_id)

                for p_id, f_data in inn.fielding_scores.items():
                    p_id = int(p_id)
                    if (f_data.get("catches", 0) > 0 or f_data.get("stumpings", 0) > 0 or f_data.get("run_outs", 0) > 0):
                        match_participating_ids.add(p_id)

                for d in inn.deliveries:
                    if d.get("fielder_id"):
                        match_participating_ids.add(int(d["fielder_id"]))

            # Update global participation count and inactivity streak for ALL registered players
            for pid in players_dict:
                if pid in match_participating_ids:
                    total_participations[pid] += 1
                    inactivity_streak[pid] = 0
                else:
                    inactivity_streak[pid] += 1
                    if inactivity_streak[pid] >= 2:
                        # Option B: permanently deduct 5% on the 2nd missed match and each consecutive miss thereafter
                        batting_total_points[pid] *= 0.95
                        bowling_total_points[pid] *= 0.95
                        fielding_total_points[pid] *= 0.95

            # Accumulate category MVP points and category participation
            # A) Batting: Only matches in which the player actually batted
            for pid in players_dict:
                p_stat = perf_by_id.get(pid)
                did_bat = False

                if p_stat and (p_stat.get("batting_balls", 0) > 0 or p_stat.get("batting_runs", 0) > 0):
                    did_bat = True
                else:
                    for inn in match_state.innings:
                        b_data = inn.batting_scores.get(pid) or inn.batting_scores.get(str(pid))
                        if b_data and (b_data.get("balls", 0) > 0 or b_data.get("runs", 0) > 0 or b_data.get("status") in ["batting", "out", "not_out", "retired_hurt"]):
                            did_bat = True
                            break

                if did_bat:
                    bat_pts = p_stat.get("batting_impact", 0) if p_stat else 0
                    batting_total_points[pid] += bat_pts
                    batting_raw_points[pid] += bat_pts
                    batting_matches_count[pid] += 1

            # B) Bowling: Only matches in which the player actually bowled
            for pid in players_dict:
                p_stat = perf_by_id.get(pid)
                did_bowl = False

                if p_stat and p_stat.get("bowling_balls", 0) > 0:
                    did_bowl = True
                else:
                    for inn in match_state.innings:
                        bowl_data = inn.bowling_scores.get(pid) or inn.bowling_scores.get(str(pid))
                        if bowl_data and bowl_data.get("balls", 0) > 0:
                            did_bowl = True
                            break

                if did_bowl:
                    bowl_pts = p_stat.get("bowling_impact", 0) if p_stat else 0
                    bowling_total_points[pid] += bowl_pts
                    bowling_raw_points[pid] += bowl_pts
                    bowling_matches_count[pid] += 1

            # C) Fielding: Matches in which the player participated in fielding (Playing XI counts)
            for pid in players_dict:
                if pid in match_participating_ids:
                    p_stat = perf_by_id.get(pid)
                    field_pts = p_stat.get("fielding_impact", 0) if p_stat else 0
                    fielding_total_points[pid] += field_pts
                    fielding_raw_points[pid] += field_pts
                    fielding_matches_count[pid] += 1

        # 4. Construct Rankings with Base Ratings, Inactivity Penalties, and 50% Rule
        batsmen_list = []
        bowlers_list = []
        fielders_list = []

        for pid, p_info in players_dict.items():
            participations = total_participations[pid]
            is_eligible = (participations >= min_participation)
            streak = inactivity_streak[pid]
            has_penalty = (streak >= 2)

            # 1. Batting Ranking
            if is_eligible and batting_matches_count[pid] > 0:
                b_matches = batting_matches_count[pid]
                b_pts = batting_total_points[pid]
                b_avg = b_pts / b_matches
                b_base_rating = (batting_raw_points[pid] / b_matches) * 10
                b_final_rating = b_avg * 10

                batsmen_list.append({
                    "player_id": pid,
                    "name": p_info["name"],
                    "avatar_url": p_info["avatar_url"],
                    "batting_style": p_info["batting_style"],
                    "team_name": p_info["team_name"],
                    "team_logo": p_info["team_logo"],
                    "matches_batted": b_matches,
                    "total_participations": participations,
                    "total_points": round(b_pts, 1),
                    "average_points": round(b_avg, 2),
                    "base_rating": round(b_base_rating, 1),
                    "rating": round(b_final_rating, 1),
                    "inactivity_streak": streak,
                    "has_penalty": has_penalty
                })

            # 2. Bowling Ranking
            if is_eligible and bowling_matches_count[pid] > 0:
                bw_matches = bowling_matches_count[pid]
                bw_pts = bowling_total_points[pid]
                bw_avg = bw_pts / bw_matches
                bw_base_rating = (bowling_raw_points[pid] / bw_matches) * 10
                bw_final_rating = bw_avg * 10

                bowlers_list.append({
                    "player_id": pid,
                    "name": p_info["name"],
                    "avatar_url": p_info["avatar_url"],
                    "bowling_style": p_info["bowling_style"],
                    "team_name": p_info["team_name"],
                    "team_logo": p_info["team_logo"],
                    "matches_bowled": bw_matches,
                    "total_participations": participations,
                    "total_points": round(bw_pts, 1),
                    "average_points": round(bw_avg, 2),
                    "base_rating": round(bw_base_rating, 1),
                    "rating": round(bw_final_rating, 1),
                    "inactivity_streak": streak,
                    "has_penalty": has_penalty
                })

            # 3. Fielding Ranking
            if is_eligible and fielding_matches_count[pid] > 0:
                f_matches = fielding_matches_count[pid]
                f_pts = fielding_total_points[pid]
                f_avg = f_pts / f_matches
                f_base_rating = (fielding_raw_points[pid] / f_matches) * 10
                f_final_rating = f_avg * 10

                fielders_list.append({
                    "player_id": pid,
                    "name": p_info["name"],
                    "avatar_url": p_info["avatar_url"],
                    "is_keeper": p_info["is_keeper"],
                    "team_name": p_info["team_name"],
                    "team_logo": p_info["team_logo"],
                    "matches_fielded": f_matches,
                    "total_participations": participations,
                    "total_points": round(f_pts, 1),
                    "average_points": round(f_avg, 2),
                    "base_rating": round(f_base_rating, 1),
                    "rating": round(f_final_rating, 1),
                    "inactivity_streak": streak,
                    "has_penalty": has_penalty
                })

        # Sort each ranking from highest rating to lowest
        batsmen_list.sort(key=lambda x: (x["rating"], x["average_points"], x["total_points"], x["matches_batted"]), reverse=True)
        bowlers_list.sort(key=lambda x: (x["rating"], x["average_points"], x["total_points"], x["matches_bowled"]), reverse=True)
        fielders_list.sort(key=lambda x: (x["rating"], x["average_points"], x["total_points"], x["matches_fielded"]), reverse=True)

        for i, item in enumerate(batsmen_list, 1):
            item["rank"] = i
        for i, item in enumerate(bowlers_list, 1):
            item["rank"] = i
        for i, item in enumerate(fielders_list, 1):
            item["rank"] = i

        return {
            "total_completed_matches": total_completed,
            "min_participation": min_participation,
            "batsmen": batsmen_list,
            "bowlers": bowlers_list,
            "fielders": fielders_list
        }
    finally:
        if close_conn:
            conn.close()


def get_player_career_ranking_summary(player_id: int, rankings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Returns the career ranking position, ratings, and stats for a specific player across all 3 categories.
    """
    if rankings is None:
        rankings = get_cached_player_rankings()

    bat_entry = next((b for b in rankings["batsmen"] if b["player_id"] == player_id), None)
    bowl_entry = next((bw for bw in rankings["bowlers"] if bw["player_id"] == player_id), None)
    field_entry = next((f for f in rankings["fielders"] if f["player_id"] == player_id), None)

    return {
        "batting": bat_entry,
        "bowling": bowl_entry,
        "fielding": field_entry,
        "total_completed_matches": rankings["total_completed_matches"],
        "min_participation": rankings["min_participation"]
    }
