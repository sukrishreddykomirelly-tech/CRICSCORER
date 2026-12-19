# admin.py
import json
import os
import datetime
import hmac
import secrets
from functools import wraps
from urllib.parse import urlparse
from flask import (
    Blueprint, render_template, request, redirect, url_for,
    flash, session, jsonify, Response, current_app, send_file
)
from werkzeug.security import generate_password_hash, check_password_hash
import database
from database import get_db_connection, rebuild_and_cache_match_state
import awards
import rankings
import ai_chat_routes
from firestore_backup import MAX_BACKUP_BYTES, import_backup_to_firestore
from firestore_db import get_firestore_client
from migrate_postgres_to_firestore import TABLES

admin_bp = Blueprint('admin', __name__, url_prefix='/admin')

# --- CONFIG & DEFAULTS ---
DEFAULT_ADMIN_USER = os.environ.get("ADMIN_USERNAME", "admin")
DEFAULT_ADMIN_PASS = os.environ.get("ADMIN_PASSWORD", "admin123")

_admin_db_ready = False

def ensure_admin_db_ready():
    """Ensure that the database schema and default admin account exist."""
    global _admin_db_ready
    if not _admin_db_ready:
        try:
            database.init_db()
            ensure_admin_table_seeded()
            _admin_db_ready = True
        except database.DatabaseError:
            raise
        except Exception as e:
            print(f"Error initializing admin DB: {e}")


@admin_bp.before_request
def admin_before_request():
    ensure_admin_db_ready()


# --- AUTHENTICATION HELPERS ---

def ensure_admin_table_seeded():
    """Ensure at least one admin account exists in admin_users."""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM admin_users")
        count = cursor.fetchone()[0]
        if count == 0:
            hashed = generate_password_hash(DEFAULT_ADMIN_PASS)
            cursor.execute(
                "INSERT INTO admin_users (username, password_hash) VALUES (?, ?)",
                (DEFAULT_ADMIN_USER, hashed)
            )
            conn.commit()
    except Exception as e:
        print(f"Notice during admin table seeding: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _is_safe_next_url(target):
    if not target or not isinstance(target, str):
        return False
    target = target.strip()
    if not target.startswith("/") or target.startswith("//"):
        return False
    parsed = urlparse(target)
    return not parsed.scheme and not parsed.netloc


def _unauthorized_admin_response(message="Please log in to access the Admin Panel."):
    if request.is_json or (request.path and '/api/' in request.path):
        return jsonify({'success': False, 'error': 'Unauthorized. Admin session required. Please log in.'}), 401
    flash(message, "warning")
    return redirect(url_for('admin.login', next=request.url))


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        is_testing = bool(current_app and current_app.config.get('TESTING'))
        if not session.get('admin_logged_in'):
            return _unauthorized_admin_response()
        if not is_testing and not session.get('admin_authenticated'):
            session.clear()
            return _unauthorized_admin_response()
        return f(*args, **kwargs)
    return decorated_function


def admin_session_required(f):
    """Require a real login and a configured session-signing secret."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_app.config.get("TESTING") and not current_app.config.get("SESSION_SECRET_CONFIGURED"):
            return (
                "Admin backup tools are disabled until SECRET_KEY is set.",
                503,
            )
        if not session.get("admin_logged_in") or not session.get("admin_authenticated"):
            return _unauthorized_admin_response("Please log in to access admin backup tools.")
        return f(*args, **kwargs)
    return decorated_function


def _get_backup_csrf_token():
    token = session.get("admin_backup_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["admin_backup_csrf_token"] = token
    return token


def log_admin_action(action, target_type=None, target_id=None, details=None, result="success", conn=None):
    """Record administrative actions in the audit log, reusing caller conn when provided."""
    username = session.get('admin_user', 'system')
    close_conn = False
    try:
        if conn is None:
            conn = get_db_connection()
            close_conn = True
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO admin_audit_logs (action, target_type, target_id, details, admin_username, result)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (action, target_type, str(target_id) if target_id is not None else None, str(details or ''), username, result))
        if close_conn:
            conn.commit()
    except Exception as e:
        print(f"Error logging admin action: {e}")
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def trigger_live_update(match_id):
    """Notify real-time SSE listeners if available."""
    try:
        from app import notify_match_update
        notify_match_update(match_id)
    except Exception:
        pass


# --- AUTH ROUTES ---

@admin_bp.route('/login', methods=['GET', 'POST'])
def login():
    ensure_admin_db_ready()

    if session.get('admin_authenticated'):
        return redirect(url_for('admin.dashboard'))
    # Older production behavior could mark a visitor as logged in without
    # checking credentials. Do not let that legacy session bypass login here.
    session.pop('admin_logged_in', None)
    session.pop('admin_user', None)
    session.pop('admin_id', None)

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()

        try:
            conn = get_db_connection()
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM admin_users WHERE username = ?", (username,))
                user = cursor.fetchone()
            finally:
                conn.close()

            if user and check_password_hash(user['password_hash'], password):
                session.clear()
                session.permanent = True
                session['admin_logged_in'] = True
                session['admin_authenticated'] = True
                session['admin_user'] = user['username']
                session['admin_id'] = user['id']
                log_admin_action("admin_login", "admin_users", user['id'], f"Logged in from {request.remote_addr}")
                flash(f"Welcome back, {user['username']}!", "success")
                next_url = request.args.get('next')
                if not _is_safe_next_url(next_url):
                    next_url = None
                return redirect(next_url or url_for('admin.dashboard'))
            else:
                flash("Invalid admin username or password.", "danger")
        except Exception as e:
            flash(f"Database error during login: {e}", "danger")

    return render_template('admin/login.html')


@admin_bp.route('/logout')
def logout():
    log_admin_action("admin_logout", "admin_users", session.get('admin_id'), "Logged out")
    session.clear()
    flash("You have been logged out safely.", "info")
    return redirect(url_for('admin.login'))


# --- DASHBOARD ---

@admin_bp.route('')
@admin_bp.route('/')
@admin_bp.route('/dashboard')
@admin_required
def dashboard():
    ensure_admin_db_ready()

    total_players = 0
    total_teams = 0
    total_tournaments = 0
    total_matches = 0
    completed_matches = 0
    live_matches_count = 0
    upcoming_matches = 0
    total_innings = 0
    total_deliveries = 0
    total_runs = 0
    total_wickets = 0
    live_matches = []
    recent_logs = []
    recent_matches = []

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # System metrics
        try:
            cursor.execute("SELECT COUNT(*) FROM players")
            total_players = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM teams")
            total_teams = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM tournaments")
            total_tournaments = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM matches")
            total_matches = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM matches WHERE status = 'completed'")
            completed_matches = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM matches WHERE status IN ('live', 'toss_done')")
            live_matches_count = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM matches WHERE status = 'scheduled'")
            upcoming_matches = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM innings")
            total_innings = cursor.fetchone()[0]
        except Exception:
            pass

        try:
            cursor.execute("SELECT COUNT(*) FROM deliveries")
            total_deliveries = cursor.fetchone()[0]
        except Exception:
            pass

        # Aggregate runs & wickets across deliveries
        try:
            cursor.execute("SELECT COALESCE(SUM(runs_batter + runs_extras), 0), COALESCE(SUM(is_wicket), 0) FROM deliveries")
            runs_row = cursor.fetchone()
            total_runs = runs_row[0] if runs_row else 0
            total_wickets = runs_row[1] if runs_row else 0
        except Exception:
            pass

        # Live matches with rich info
        try:
            cursor.execute("""
                SELECT m.id, m.ground, m.match_format, m.status, m.overs_limit, m.current_innings_id,
                       t1.name AS team1_name, t2.name AS team2_name,
                       t1.logo_url AS team1_logo, t2.logo_url AS team2_logo,
                       i1.id AS i1_id, i1.total_runs AS i1_runs, i1.total_wickets AS i1_wkts, i1.balls_bowled AS i1_balls,
                       i2.id AS i2_id, i2.total_runs AS i2_runs, i2.total_wickets AS i2_wkts, i2.balls_bowled AS i2_balls,
                       t_inn1.name AS i1_batting_team_name, t_inn2.name AS i2_batting_team_name,
                       i_curr.current_striker_id, i_curr.current_non_striker_id, i_curr.current_bowler_id,
                       p1.name AS striker_name, p2.name AS non_striker_name, pb.name AS bowler_name
                FROM matches m
                JOIN teams t1 ON m.team1_id = t1.id
                JOIN teams t2 ON m.team2_id = t2.id
                LEFT JOIN innings i1 ON m.id = i1.match_id AND i1.innings_number = 1
                LEFT JOIN teams t_inn1 ON i1.batting_team_id = t_inn1.id
                LEFT JOIN innings i2 ON m.id = i2.match_id AND i2.innings_number = 2
                LEFT JOIN teams t_inn2 ON i2.batting_team_id = t_inn2.id
                LEFT JOIN innings i_curr ON m.current_innings_id = i_curr.id
                LEFT JOIN players p1 ON i_curr.current_striker_id = p1.id
                LEFT JOIN players p2 ON i_curr.current_non_striker_id = p2.id
                LEFT JOIN players pb ON i_curr.current_bowler_id = pb.id
                WHERE m.status IN ('live', 'toss_done')
                ORDER BY m.id DESC
            """)
            live_matches = [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            print(f"Error fetching live matches for dashboard: {e}")

        # Recent Audit Logs
        try:
            cursor.execute("""
                SELECT * FROM admin_audit_logs ORDER BY timestamp DESC LIMIT 8
            """)
            recent_logs = [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            print(f"Error fetching audit logs for dashboard: {e}")

        # Recent completed matches
        try:
            cursor.execute("""
                SELECT m.id, m.ground, m.match_format, m.status, m.result_margin, m.match_date,
                       t1.name AS team1_name, t2.name AS team2_name,
                       tw.name AS winner_name
                FROM matches m
                JOIN teams t1 ON m.team1_id = t1.id
                JOIN teams t2 ON m.team2_id = t2.id
                LEFT JOIN teams tw ON m.winner_id = tw.id
                ORDER BY m.id DESC LIMIT 5
            """)
            recent_matches = [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            print(f"Error fetching recent matches for dashboard: {e}")
    except Exception as e:
        print(f"Dashboard database connection error: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    metrics = {
        "players": total_players,
        "teams": total_teams,
        "tournaments": total_tournaments,
        "matches": total_matches,
        "completed": completed_matches,
        "live": live_matches_count,
        "upcoming": upcoming_matches,
        "innings": total_innings,
        "deliveries": total_deliveries,
        "total_runs": total_runs,
        "total_wickets": total_wickets
    }

    return render_template(
        'admin/dashboard.html',
        metrics=metrics,
        live_matches=live_matches,
        recent_logs=recent_logs,
        recent_matches=recent_matches
    )


# --- PLAYER MANAGEMENT ---

@admin_bp.route('/players')
@admin_required
def players_list():
    query = request.args.get('q', '').strip()
    role_filter = request.args.get('role', '').strip()
    team_filter = request.args.get('team_id', '').strip()
    page = int(request.args.get('page', 1))
    per_page = 20
    offset = (page - 1) * per_page

    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # Get teams for filter dropdown
        cursor.execute("SELECT id, name FROM teams ORDER BY name ASC")
        all_teams = [dict(row) for row in cursor.fetchall()]

        # Build SQL with dynamic filters
        sql_conditions = []
        sql_params = []

        if query:
            sql_conditions.append("(p.name LIKE ?)")
            sql_params.append(f"%{query}%")

        if role_filter == 'keeper':
            sql_conditions.append("p.is_keeper = 1")
        elif role_filter == 'batter':
            sql_conditions.append("(p.batting_style IS NOT NULL AND p.batting_style != 'None')")
        elif role_filter == 'bowler':
            sql_conditions.append("(p.bowling_style IS NOT NULL AND p.bowling_style != 'None')")

        if team_filter:
            sql_conditions.append("p.id IN (SELECT player_id FROM team_players WHERE team_id = ?)")
            sql_params.append(int(team_filter))

        where_clause = f"WHERE {' AND '.join(sql_conditions)}" if sql_conditions else ""

        # Count query
        count_sql = f"SELECT COUNT(*) FROM players p {where_clause}"
        cursor.execute(count_sql, sql_params)
        total_count = cursor.fetchone()[0]

        # Data query with stats summary
        data_sql = f"""
            SELECT p.id, p.name, p.batting_style, p.bowling_style, p.is_keeper, p.avatar_url,
                   COALESCE((SELECT COUNT(DISTINCT match_id) FROM match_players WHERE player_id = p.id), 0) AS matches_played,
                   COALESCE((SELECT SUM(runs_batter) FROM deliveries WHERE striker_id = p.id), 0) AS total_runs,
                   COALESCE((SELECT COUNT(*) FROM deliveries WHERE bowler_id = p.id AND is_bowler_wicket = 1), 0) AS total_wickets,
                   COALESCE((SELECT COUNT(*) FROM deliveries WHERE fielder_id = p.id AND is_wicket = 1), 0) AS total_catches
            FROM players p
            {where_clause}
            ORDER BY p.id ASC
            LIMIT ? OFFSET ?
        """
        cursor.execute(data_sql, sql_params + [per_page, offset])
        players = [dict(row) for row in cursor.fetchall()]

        # Get team associations
        for p in players:
            cursor.execute("""
                SELECT t.id, t.name FROM teams t
                JOIN team_players tp ON t.id = tp.team_id
                WHERE tp.player_id = ?
            """, (p['id'],))
            p['teams'] = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    total_pages = max(1, (total_count + per_page - 1) // per_page)

    return render_template(
        'admin/players.html',
        players=players,
        all_teams=all_teams,
        query=query,
        role_filter=role_filter,
        team_filter=team_filter,
        page=page,
        total_pages=total_pages,
        total_count=total_count
    )


@admin_bp.route('/players/new', methods=['GET', 'POST'])
@admin_required
def player_create():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        batting_style = request.form.get('batting_style', 'Right-hand bat')
        bowling_style = request.form.get('bowling_style', 'None')
        is_keeper = 1 if request.form.get('is_keeper') == '1' else 0
        avatar_url = request.form.get('avatar_url', '').strip()
        team_id = request.form.get('team_id')

        if not name:
            flash("Player name is required.", "danger")
            return redirect(url_for('admin.player_create'))

        if not avatar_url:
            avatar_url = f"https://api.dicebear.com/7.x/bottts/svg?seed={name.replace(' ', '')}"

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO players (name, batting_style, bowling_style, is_keeper, avatar_url)
                VALUES (?, ?, ?, ?, ?)
            """, (name, batting_style, bowling_style, is_keeper, avatar_url))
            player_id = cursor.lastrowid

            if team_id:
                cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (int(team_id), player_id))

            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

        log_admin_action("create_player", "players", player_id, f"Created player '{name}'")
        flash(f"Player '{name}' successfully created!", "success")
        return redirect(url_for('admin.players_list'))

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM teams ORDER BY name ASC")
        teams = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return render_template('admin/player_form.html', player=None, teams=teams, action_title="Add New Player")


@admin_bp.route('/players/<int:player_id>/edit', methods=['GET', 'POST'])
@admin_required
def player_edit(player_id):
    conn = get_db_connection()
    edited_name = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM players WHERE id = ?", (player_id,))
        player_row = cursor.fetchone()

        if not player_row:
            flash("Player not found.", "danger")
            return redirect(url_for('admin.players_list'))

        player = dict(player_row)

        if request.method == 'POST':
            name = request.form.get('name', '').strip()
            batting_style = request.form.get('batting_style', 'Right-hand bat')
            bowling_style = request.form.get('bowling_style', 'None')
            is_keeper = 1 if request.form.get('is_keeper') == '1' else 0
            avatar_url = request.form.get('avatar_url', '').strip()
            team_id = request.form.get('team_id')

            if not name:
                flash("Player name cannot be empty.", "danger")
                return redirect(url_for('admin.player_edit', player_id=player_id))

            if not avatar_url:
                avatar_url = f"https://api.dicebear.com/7.x/bottts/svg?seed={name.replace(' ', '')}"

            cursor.execute("""
                UPDATE players
                SET name = ?, batting_style = ?, bowling_style = ?, is_keeper = ?, avatar_url = ?
                WHERE id = ?
            """, (name, batting_style, bowling_style, is_keeper, avatar_url, player_id))

            # Update primary team if selected
            if team_id:
                cursor.execute("DELETE FROM team_players WHERE player_id = ?", (player_id,))
                cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (int(team_id), player_id))

            conn.commit()
            edited_name = name
        else:
            # Get player's current teams
            cursor.execute("SELECT team_id FROM team_players WHERE player_id = ?", (player_id,))
            current_teams = [r['team_id'] for r in cursor.fetchall()]
            player['team_id'] = current_teams[0] if current_teams else None

            cursor.execute("SELECT id, name FROM teams ORDER BY name ASC")
            teams = [dict(row) for row in cursor.fetchall()]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if edited_name is not None:
        database.invalidate_match_state_cache()
        database.invalidate_match_awards_cache()
        database.invalidate_rankings_cache()
        log_admin_action("update_player", "players", player_id, f"Updated player '{edited_name}'")
        flash(f"Player '{edited_name}' updated successfully!", "success")
        return redirect(url_for('admin.players_list'))

    return render_template('admin/player_form.html', player=player, teams=teams, action_title=f"Edit {player['name']}")


@admin_bp.route('/players/<int:player_id>/delete', methods=['POST'])
@admin_required
def player_delete(player_id):
    conn = get_db_connection()
    deleted_name = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM players WHERE id = ?", (player_id,))
        player = cursor.fetchone()

        if not player:
            flash("Player not found.", "danger")
            return redirect(url_for('admin.players_list'))

        # Check if player has match delivery involvement
        cursor.execute("""
            SELECT COUNT(*) FROM deliveries
            WHERE striker_id = ? OR non_striker_id = ? OR bowler_id = ? OR player_dismissed_id = ? OR fielder_id = ?
        """, (player_id, player_id, player_id, player_id, player_id))
        del_count = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM match_players WHERE player_id = ?", (player_id,))
        match_count = cursor.fetchone()[0]

        if del_count > 0 or match_count > 0:
            flash(
                f"Cannot delete player '{player['name']}' because they have active match participation records "
                f"({match_count} matches, {del_count} deliveries involved). Historical integrity requires preserving this player.",
                "danger"
            )
            return redirect(url_for('admin.players_list'))

        cursor.execute("DELETE FROM team_players WHERE player_id = ?", (player_id,))
        cursor.execute("DELETE FROM players WHERE id = ?", (player_id,))
        conn.commit()
        deleted_name = player['name']
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    log_admin_action("delete_player", "players", player_id, f"Deleted player '{deleted_name}'")
    flash(f"Player '{deleted_name}' removed successfully.", "success")
    return redirect(url_for('admin.players_list'))


# --- TEAM MANAGEMENT ---

@admin_bp.route('/teams')
@admin_required
def teams_list():
    query = request.args.get('q', '').strip()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        sql = """
            SELECT t.id, t.name, t.logo_url,
                   COALESCE((SELECT COUNT(*) FROM team_players WHERE team_id = t.id), 0) AS squad_size,
                   COALESCE((SELECT COUNT(*) FROM matches WHERE (team1_id = t.id OR team2_id = t.id) AND status = 'completed'), 0) AS matches_played,
                   COALESCE((SELECT COUNT(*) FROM matches WHERE winner_id = t.id AND status = 'completed'), 0) AS matches_won
            FROM teams t
        """
        params = []
        if query:
            sql += " WHERE t.name LIKE ?"
            params.append(f"%{query}%")
        sql += " ORDER BY t.id ASC"

        cursor.execute(sql, params)
        teams = [dict(row) for row in cursor.fetchall()]

        for t in teams:
            mp = t['matches_played']
            mw = t['matches_won']
            t['win_rate'] = round((mw / mp * 100), 1) if mp > 0 else 0.0
    finally:
        conn.close()
    return render_template('admin/teams.html', teams=teams, query=query)


@admin_bp.route('/teams/new', methods=['GET', 'POST'])
@admin_required
def team_create():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        logo_url = request.form.get('logo_url', '').strip()
        selected_players = request.form.getlist('player_ids')

        if not name:
            flash("Team name is required.", "danger")
            return redirect(url_for('admin.team_create'))

        if not logo_url:
            logo_url = f"https://api.dicebear.com/7.x/identicon/svg?seed={name.replace(' ', '')}"

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT INTO teams (name, logo_url) VALUES (?, ?)", (name, logo_url))
            team_id = cursor.lastrowid

            for pid in selected_players:
                cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_id, int(pid)))

            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

        log_admin_action("create_team", "teams", team_id, f"Created team '{name}' with {len(selected_players)} players")
        flash(f"Team '{name}' successfully created!", "success")
        return redirect(url_for('admin.teams_list'))

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, batting_style, bowling_style FROM players ORDER BY name ASC")
        all_players = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return render_template('admin/team_form.html', team=None, all_players=all_players, squad_player_ids=[], action_title="Add New Team")


@admin_bp.route('/teams/<int:team_id>/edit', methods=['GET', 'POST'])
@admin_required
def team_edit(team_id):
    conn = get_db_connection()
    edited_info = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM teams WHERE id = ?", (team_id,))
        team_row = cursor.fetchone()

        if not team_row:
            flash("Team not found.", "danger")
            return redirect(url_for('admin.teams_list'))

        team = dict(team_row)

        if request.method == 'POST':
            name = request.form.get('name', '').strip()
            logo_url = request.form.get('logo_url', '').strip()
            selected_players = [int(p) for p in request.form.getlist('player_ids')]

            if not name:
                flash("Team name cannot be empty.", "danger")
                return redirect(url_for('admin.team_edit', team_id=team_id))

            if not logo_url:
                logo_url = f"https://api.dicebear.com/7.x/identicon/svg?seed={name.replace(' ', '')}"

            cursor.execute("UPDATE teams SET name = ?, logo_url = ? WHERE id = ?", (name, logo_url, team_id))

            # Update squad membership without modifying historical match scorecards
            cursor.execute("DELETE FROM team_players WHERE team_id = ?", (team_id,))
            for pid in selected_players:
                cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_id, pid))

            conn.commit()
            edited_info = (name, len(selected_players))
        else:
            # Get squad player IDs
            cursor.execute("SELECT player_id FROM team_players WHERE team_id = ?", (team_id,))
            squad_player_ids = [r['player_id'] for r in cursor.fetchall()]

            cursor.execute("SELECT id, name, batting_style, bowling_style FROM players ORDER BY name ASC")
            all_players = [dict(row) for row in cursor.fetchall()]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if edited_info is not None:
        edited_name, squad_count = edited_info
        database.invalidate_match_state_cache()
        database.invalidate_match_awards_cache()
        database.invalidate_rankings_cache()
        log_admin_action("update_team", "teams", team_id, f"Updated team '{edited_name}' (squad count: {squad_count})")
        flash(f"Team '{edited_name}' updated successfully! Note: Historical scorecards remain intact.", "success")
        return redirect(url_for('admin.teams_list'))

    return render_template(
        'admin/team_form.html',
        team=team,
        all_players=all_players,
        squad_player_ids=squad_player_ids,
        action_title=f"Edit {team['name']}"
    )


@admin_bp.route('/teams/<int:team_id>/delete', methods=['POST'])
@admin_required
def team_delete(team_id):
    conn = get_db_connection()
    deleted_name = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM teams WHERE id = ?", (team_id,))
        team = cursor.fetchone()

        if not team:
            flash("Team not found.", "danger")
            return redirect(url_for('admin.teams_list'))

        # Check if team is part of existing matches
        cursor.execute("SELECT COUNT(*) FROM matches WHERE team1_id = ? OR team2_id = ?", (team_id, team_id))
        match_count = cursor.fetchone()[0]

        if match_count > 0:
            flash(f"Cannot delete team '{team['name']}' because it is associated with {match_count} match records.", "danger")
            return redirect(url_for('admin.teams_list'))

        cursor.execute("DELETE FROM team_players WHERE team_id = ?", (team_id,))
        cursor.execute("DELETE FROM tournament_teams WHERE team_id = ?", (team_id,))
        cursor.execute("DELETE FROM teams WHERE id = ?", (team_id,))
        conn.commit()
        deleted_name = team['name']
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    log_admin_action("delete_team", "teams", team_id, f"Deleted team '{deleted_name}'")
    flash(f"Team '{deleted_name}' removed successfully.", "success")
    return redirect(url_for('admin.teams_list'))


# --- TOURNAMENT MANAGEMENT ---

@admin_bp.route('/tournaments')
@admin_required
def tournaments_list():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("""
            SELECT t.id, t.name, t.win_points, t.tie_points, t.nr_points,
                   COALESCE((SELECT COUNT(*) FROM tournament_teams WHERE tournament_id = t.id), 0) AS team_count,
                   COALESCE((SELECT COUNT(*) FROM matches WHERE tournament_id = t.id), 0) AS match_count,
                   COALESCE((SELECT COUNT(*) FROM matches WHERE tournament_id = t.id AND status = 'completed'), 0) AS completed_match_count
            FROM tournaments t
            ORDER BY t.id DESC
        """)
        tournaments = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return render_template('admin/tournaments.html', tournaments=tournaments)


@admin_bp.route('/tournaments/new', methods=['GET', 'POST'])
@admin_required
def tournament_create():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        win_points = int(request.form.get('win_points', 2))
        tie_points = int(request.form.get('tie_points', 1))
        nr_points = int(request.form.get('nr_points', 1))
        selected_teams = [int(t) for t in request.form.getlist('team_ids')]

        if not name:
            flash("Tournament name is required.", "danger")
            return redirect(url_for('admin.tournament_create'))

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO tournaments (name, win_points, tie_points, nr_points)
                VALUES (?, ?, ?, ?)
            """, (name, win_points, tie_points, nr_points))
            tourney_id = cursor.lastrowid

            for tid in selected_teams:
                cursor.execute("INSERT INTO tournament_teams (tournament_id, team_id) VALUES (?, ?)", (tourney_id, tid))

            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

        log_admin_action("create_tournament", "tournaments", tourney_id, f"Created tournament '{name}' with {len(selected_teams)} teams")
        flash(f"Tournament '{name}' created successfully!", "success")
        return redirect(url_for('admin.tournaments_list'))

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, logo_url FROM teams ORDER BY name ASC")
        all_teams = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return render_template('admin/tournament_form.html', tournament=None, all_teams=all_teams, selected_team_ids=[], action_title="Add New Tournament")


@admin_bp.route('/tournaments/<int:tournament_id>/edit', methods=['GET', 'POST'])
@admin_required
def tournament_edit(tournament_id):
    conn = get_db_connection()
    edited_name = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM tournaments WHERE id = ?", (tournament_id,))
        t_row = cursor.fetchone()

        if not t_row:
            flash("Tournament not found.", "danger")
            return redirect(url_for('admin.tournaments_list'))

        tournament = dict(t_row)

        if request.method == 'POST':
            name = request.form.get('name', '').strip()
            win_points = int(request.form.get('win_points', 2))
            tie_points = int(request.form.get('tie_points', 1))
            nr_points = int(request.form.get('nr_points', 1))
            selected_teams = [int(t) for t in request.form.getlist('team_ids')]

            if not name:
                flash("Tournament name cannot be empty.", "danger")
                return redirect(url_for('admin.tournament_edit', tournament_id=tournament_id))

            cursor.execute("""
                UPDATE tournaments
                SET name = ?, win_points = ?, tie_points = ?, nr_points = ?
                WHERE id = ?
            """, (name, win_points, tie_points, nr_points, tournament_id))

            # Update tournament teams
            cursor.execute("DELETE FROM tournament_teams WHERE tournament_id = ?", (tournament_id,))
            for tid in selected_teams:
                cursor.execute("INSERT INTO tournament_teams (tournament_id, team_id) VALUES (?, ?)", (tournament_id, tid))

            conn.commit()
            edited_name = name
        else:
            cursor.execute("SELECT team_id FROM tournament_teams WHERE tournament_id = ?", (tournament_id,))
            selected_team_ids = [r['team_id'] for r in cursor.fetchall()]

            cursor.execute("SELECT id, name, logo_url FROM teams ORDER BY name ASC")
            all_teams = [dict(row) for row in cursor.fetchall()]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if edited_name is not None:
        log_admin_action("update_tournament", "tournaments", tournament_id, f"Updated tournament '{edited_name}'")
        flash(f"Tournament '{edited_name}' updated successfully!", "success")
        return redirect(url_for('admin.tournaments_list'))

    return render_template(
        'admin/tournament_form.html',
        tournament=tournament,
        all_teams=all_teams,
        selected_team_ids=selected_team_ids,
        action_title=f"Edit {tournament['name']}"
    )


@admin_bp.route('/tournaments/<int:tournament_id>/standings')
@admin_required
def tournament_standings(tournament_id):
    details = database.get_tournament_details(tournament_id)
    if not details:
        flash("Tournament not found.", "danger")
        return redirect(url_for('admin.tournaments_list'))

    return render_template(
        'admin/tournament_standings.html',
        tournament=details.get('info', {}),
        points_table=details.get('points_table', []),
        matches=details.get('fixtures', [])
    )


@admin_bp.route('/tournaments/<int:tournament_id>/delete', methods=['POST'])
@admin_required
def tournament_delete(tournament_id):
    conn = get_db_connection()
    deleted_name = None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM tournaments WHERE id = ?", (tournament_id,))
        t = cursor.fetchone()

        if not t:
            flash("Tournament not found.", "danger")
            return redirect(url_for('admin.tournaments_list'))

        # Unlink matches from tournament or delete tournament
        cursor.execute("UPDATE matches SET tournament_id = NULL WHERE tournament_id = ?", (tournament_id,))
        cursor.execute("DELETE FROM tournament_teams WHERE tournament_id = ?", (tournament_id,))
        cursor.execute("DELETE FROM tournaments WHERE id = ?", (tournament_id,))
        conn.commit()
        deleted_name = t['name']
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    log_admin_action("delete_tournament", "tournaments", tournament_id, f"Deleted tournament '{deleted_name}'")
    flash(f"Tournament '{deleted_name}' deleted. (Associated matches were unlinked).", "success")
    return redirect(url_for('admin.tournaments_list'))


# --- MATCH MANAGEMENT ---

@admin_bp.route('/matches')
@admin_required
def matches_list():
    status_filter = request.args.get('status', 'all')
    tourney_filter = request.args.get('tournament_id', '')
    team_filter = request.args.get('team_id', '')
    query = request.args.get('q', '').strip()
    page = int(request.args.get('page', 1))
    per_page = 15
    offset = (page - 1) * per_page

    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # Dropdown data
        cursor.execute("SELECT id, name FROM tournaments ORDER BY name ASC")
        all_tournaments = [dict(row) for row in cursor.fetchall()]

        cursor.execute("SELECT id, name FROM teams ORDER BY name ASC")
        all_teams = [dict(row) for row in cursor.fetchall()]

        conditions = []
        params = []

        if status_filter != 'all':
            if status_filter == 'live':
                conditions.append("m.status IN ('live', 'toss_done')")
            else:
                conditions.append("m.status = ?")
                params.append(status_filter)

        if tourney_filter:
            conditions.append("m.tournament_id = ?")
            params.append(int(tourney_filter))

        if team_filter:
            conditions.append("(m.team1_id = ? OR m.team2_id = ?)")
            params.extend([int(team_filter), int(team_filter)])

        if query:
            conditions.append("(t1.name LIKE ? OR t2.name LIKE ? OR m.ground LIKE ?)")
            params.extend([f"%{query}%", f"%{query}%", f"%{query}%"])

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        # Count
        count_sql = f"""
            SELECT COUNT(*)
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            {where_clause}
        """
        cursor.execute(count_sql, params)
        total_count = cursor.fetchone()[0]

        # Matches
        sql = f"""
            SELECT m.id, m.match_date, m.match_time, m.ground, m.match_format, m.overs_limit,
                   m.status, m.result_margin, m.single_batting,
                   t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo,
                   tw.name AS winner_name,
                   tour.name AS tournament_name,
                   i1.total_runs AS i1_runs, i1.total_wickets AS i1_wkts, i1.balls_bowled AS i1_balls,
                   i2.total_runs AS i2_runs, i2.total_wickets AS i2_wkts, i2.balls_bowled AS i2_balls,
                   t_inn1.name AS i1_batting_team_name, t_inn2.name AS i2_batting_team_name,
                   (SELECT COUNT(*) FROM deliveries d JOIN innings inn ON d.innings_id = inn.id WHERE inn.match_id = m.id) AS delivery_count
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            LEFT JOIN teams tw ON m.winner_id = tw.id
            LEFT JOIN tournaments tour ON m.tournament_id = tour.id
            LEFT JOIN innings i1 ON m.id = i1.match_id AND i1.innings_number = 1
            LEFT JOIN teams t_inn1 ON i1.batting_team_id = t_inn1.id
            LEFT JOIN innings i2 ON m.id = i2.match_id AND i2.innings_number = 2
            LEFT JOIN teams t_inn2 ON i2.batting_team_id = t_inn2.id
            {where_clause}
            ORDER BY m.id DESC
            LIMIT ? OFFSET ?
        """
        cursor.execute(sql, params + [per_page, offset])
        matches = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    total_pages = max(1, (total_count + per_page - 1) // per_page)

    return render_template(
        'admin/matches.html',
        matches=matches,
        all_tournaments=all_tournaments,
        all_teams=all_teams,
        status_filter=status_filter,
        tourney_filter=tourney_filter,
        team_filter=team_filter,
        query=query,
        page=page,
        total_pages=total_pages,
        total_count=total_count
    )


@admin_bp.route('/matches/<int:match_id>', methods=['GET', 'POST'])
@admin_required
def match_detail(match_id):
    conn = get_db_connection()
    post_action = None
    try:
        cursor = conn.cursor()

        cursor.execute("""
            SELECT m.*, t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo,
                   tour.name AS tournament_name
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            LEFT JOIN tournaments tour ON m.tournament_id = tour.id
            WHERE m.id = ?
        """, (match_id,))
        match_row = cursor.fetchone()

        if not match_row:
            flash("Match not found.", "danger")
            return redirect(url_for('admin.matches_list'))

        match = dict(match_row)

        if request.method == 'POST':
            action = request.form.get('action_type', 'update_metadata')

            if action == 'update_metadata':
                match_format = request.form.get('match_format', 'T20')
                overs_limit = int(request.form.get('overs_limit', 20))
                ground = request.form.get('ground', '').strip()
                match_date = request.form.get('match_date', '')
                match_time = request.form.get('match_time', '')
                status = request.form.get('status', 'scheduled')
                winner_id = request.form.get('winner_id')
                winner_id = int(winner_id) if winner_id and winner_id != 'None' else None
                result_margin = request.form.get('result_margin', '').strip()
                single_batting = 1 if request.form.get('single_batting') == '1' else 0

                cursor.execute("""
                    UPDATE matches
                    SET match_format = ?, overs_limit = ?, ground = ?, match_date = ?, match_time = ?,
                        status = ?, winner_id = ?, result_margin = ?, single_batting = ?
                    WHERE id = ?
                """, (match_format, overs_limit, ground, match_date, match_time, status, winner_id, result_margin, single_batting, match_id))
                conn.commit()
                post_action = "update_metadata"

            elif action == 'update_squad':
                team1_players = [int(p) for p in request.form.getlist('team1_players')]
                team2_players = [int(p) for p in request.form.getlist('team2_players')]

                cursor.execute("DELETE FROM match_players WHERE match_id = ?", (match_id,))
                for idx, pid in enumerate(team1_players):
                    cursor.execute("INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)",
                                   (match_id, match['team1_id'], pid, idx + 1))
                for idx, pid in enumerate(team2_players):
                    cursor.execute("INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)",
                                   (match_id, match['team2_id'], pid, idx + 1))
                conn.commit()
                post_action = "update_squad"
            else:
                post_action = "other"
        else:
            # Fetch Innings summary
            cursor.execute("""
                SELECT * FROM innings WHERE match_id = ? ORDER BY innings_number ASC
            """, (match_id,))
            innings = [dict(row) for row in cursor.fetchall()]

            # Fetch Squad Players
            cursor.execute("""
                SELECT mp.team_id, mp.player_id, mp.batting_order, p.name, p.batting_style, p.bowling_style, p.is_keeper
                FROM match_players mp
                JOIN players p ON mp.player_id = p.id
                WHERE mp.match_id = ?
                ORDER BY mp.team_id, mp.batting_order ASC
            """, (match_id,))
            squad_rows = [dict(row) for row in cursor.fetchall()]
            t1_squad = [p for p in squad_rows if p['team_id'] == match['team1_id']]
            t2_squad = [p for p in squad_rows if p['team_id'] == match['team2_id']]

            # All available players for selection
            cursor.execute("SELECT id, name, batting_style, bowling_style FROM players ORDER BY name ASC")
            all_players = [dict(row) for row in cursor.fetchall()]

            # Delivery count
            cursor.execute("""
                SELECT COUNT(*) FROM deliveries d
                JOIN innings inn ON d.innings_id = inn.id
                WHERE inn.match_id = ?
            """, (match_id,))
            delivery_count = cursor.fetchone()[0]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if post_action == "update_metadata":
        database.invalidate_match_state_cache(match_id)
        database.invalidate_match_awards_cache(match_id)
        database.invalidate_rankings_cache()
        log_admin_action("update_match_metadata", "matches", match_id, f"Updated metadata for Match #{match_id}")
        flash("Match metadata updated successfully!", "success")
        trigger_live_update(match_id)
        return redirect(url_for('admin.match_detail', match_id=match_id))
    elif post_action == "update_squad":
        database.invalidate_match_state_cache(match_id)
        database.invalidate_match_awards_cache(match_id)
        database.invalidate_rankings_cache()
        log_admin_action("update_match_squad", "matches", match_id, f"Updated rosters for Match #{match_id}")
        flash("Match rosters updated successfully!", "success")
        return redirect(url_for('admin.match_detail', match_id=match_id))
    elif post_action is not None:
        return redirect(url_for('admin.match_detail', match_id=match_id))

    return render_template(
        'admin/match_detail.html',
        match=match,
        innings=innings,
        t1_squad=t1_squad,
        t2_squad=t2_squad,
        all_players=all_players,
        delivery_count=delivery_count
    )


@admin_bp.route('/matches/<int:match_id>/end', methods=['POST'])
@admin_required
def match_end_admin(match_id):
    """Concludes the match, marks innings as completed, and triggers awards/rankings."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE matches SET status = 'completed' WHERE id = ?", (match_id,))
        cursor.execute("UPDATE innings SET status = 'completed' WHERE match_id = ? AND status = 'ongoing'", (match_id,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    try:
        database.invalidate_match_state_cache(match_id)
        rebuild_and_cache_match_state(match_id)
        database.invalidate_match_awards_cache(match_id)
        database.get_cached_match_awards(match_id, force_refresh=True)
        database.refresh_player_rankings()
        trigger_live_update(match_id)
        log_admin_action("end_match", "matches", match_id, f"Manually concluded Match #{match_id}")
        flash(f"Match #{match_id} concluded and marked as completed.", "success")
    except Exception as e:
        flash(f"Error concluding match: {e}", "danger")
    return redirect(url_for('admin.match_detail', match_id=match_id))


@admin_bp.route('/matches/<int:match_id>/rebuild', methods=['POST'])
@admin_required
def match_rebuild_state(match_id):
    """Replays the delivery logs and updates precomputed match summaries and rankings."""
    try:
        database.invalidate_match_state_cache(match_id)
        rebuild_and_cache_match_state(match_id)
        database.invalidate_match_awards_cache(match_id)
        database.invalidate_rankings_cache()
        log_admin_action("rebuild_match_state", "matches", match_id, f"Forced full state rebuild for Match #{match_id}")
        trigger_live_update(match_id)
        flash(f"Match #{match_id} state completely rebuilt and synchronized from ball logs!", "success")
    except Exception as e:
        flash(f"Error rebuilding match state: {e}", "danger")
    return redirect(url_for('admin.match_detail', match_id=match_id))


@admin_bp.route('/matches/<int:match_id>/delete', methods=['POST'])
@admin_required
def match_delete(match_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM matches WHERE id = ?", (match_id,))
        if not cursor.fetchone():
            flash("Match not found.", "danger")
            return redirect(url_for('admin.matches_list'))

        # Delete cascading deliveries, substitutions, innings, and match
        cursor.execute("DELETE FROM match_players WHERE match_id = ?", (match_id,))
        cursor.execute("DELETE FROM substitutions WHERE match_id = ?", (match_id,))
        cursor.execute("""
            DELETE FROM deliveries WHERE innings_id IN (SELECT id FROM innings WHERE match_id = ?)
        """, (match_id,))
        cursor.execute("DELETE FROM innings WHERE match_id = ?", (match_id,))
        cursor.execute("DELETE FROM match_awards_override WHERE match_id = ?", (match_id,))
        cursor.execute("DELETE FROM matches WHERE id = ?", (match_id,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    database.invalidate_match_state_cache(match_id)
    database.invalidate_match_awards_cache(match_id)
    database.invalidate_rankings_cache()
    log_admin_action("delete_match", "matches", match_id, f"Deleted Match #{match_id}")
    flash(f"Match #{match_id} and all related innings and delivery records deleted.", "success")
    return redirect(url_for('admin.matches_list'))


# --- DELIVERY / BALL-BY-BALL MANAGEMENT ---

@admin_bp.route('/matches/<int:match_id>/deliveries')
@admin_required
def match_deliveries(match_id):
    innings_num = int(request.args.get('innings', 1))
    over_filter = request.args.get('over', '')
    page = int(request.args.get('page', 1))
    per_page = 30
    offset = (page - 1) * per_page

    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("""
            SELECT m.id, m.ground, m.match_format, m.status,
                   t1.name AS team1_name, t2.name AS team2_name,
                   t1.id AS team1_id, t2.id AS team2_id
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            WHERE m.id = ?
        """, (match_id,))
        match_row = cursor.fetchone()

        if not match_row:
            flash("Match not found.", "danger")
            return redirect(url_for('admin.matches_list'))

        match = dict(match_row)

        # Get innings for this match
        cursor.execute("SELECT * FROM innings WHERE match_id = ? ORDER BY innings_number ASC", (match_id,))
        all_innings = [dict(row) for row in cursor.fetchall()]

        selected_innings = next((inn for inn in all_innings if inn['innings_number'] == innings_num), None)

        deliveries = []
        total_deliveries = 0

        if selected_innings:
            conditions = ["d.innings_id = ?"]
            params = [selected_innings['id']]

            if over_filter:
                conditions.append("d.over_number = ?")
                params.append(int(over_filter))

            where_clause = f"WHERE {' AND '.join(conditions)}"

            cursor.execute(f"SELECT COUNT(*) FROM deliveries d {where_clause}", params)
            total_deliveries = cursor.fetchone()[0]

            sql = f"""
                SELECT d.*,
                       ps.name AS striker_name,
                       pn.name AS non_striker_name,
                       pb.name AS bowler_name,
                       pd.name AS dismissed_name,
                       pf.name AS fielder_name
                FROM deliveries d
                LEFT JOIN players ps ON d.striker_id = ps.id
                LEFT JOIN players pn ON d.non_striker_id = pn.id
                LEFT JOIN players pb ON d.bowler_id = pb.id
                LEFT JOIN players pd ON d.player_dismissed_id = pd.id
                LEFT JOIN players pf ON d.fielder_id = pf.id
                {where_clause}
                ORDER BY d.id ASC
                LIMIT ? OFFSET ?
            """
            cursor.execute(sql, params + [per_page, offset])
            deliveries = [dict(row) for row in cursor.fetchall()]

        # Players list for dropdowns
        cursor.execute("SELECT id, name FROM players ORDER BY name ASC")
        all_players = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    total_pages = max(1, (total_deliveries + per_page - 1) // per_page)

    return render_template(
        'admin/deliveries.html',
        match=match,
        all_innings=all_innings,
        selected_innings=selected_innings,
        deliveries=deliveries,
        all_players=all_players,
        innings_num=innings_num,
        over_filter=over_filter,
        page=page,
        total_pages=total_pages,
        total_deliveries=total_deliveries
    )


@admin_bp.route('/deliveries/<int:delivery_id>/edit', methods=['GET', 'POST'])
@admin_required
def delivery_edit(delivery_id):
    conn = get_db_connection()
    edited = False
    try:
        cursor = conn.cursor()

        cursor.execute("""
            SELECT d.*, inn.match_id, inn.innings_number
            FROM deliveries d
            JOIN innings inn ON d.innings_id = inn.id
            WHERE d.id = ?
        """, (delivery_id,))
        del_row = cursor.fetchone()

        if not del_row:
            flash("Delivery not found.", "danger")
            return redirect(url_for('admin.matches_list'))

        delivery = dict(del_row)
        match_id = delivery['match_id']

        if request.method == 'POST':
            striker_id = int(request.form.get('striker_id'))
            non_striker_id = int(request.form.get('non_striker_id'))
            bowler_id = int(request.form.get('bowler_id'))
            runs_batter = int(request.form.get('runs_batter', 0))
            runs_extras = int(request.form.get('runs_extras', 0))
            extra_type = request.form.get('extra_type') or None
            if extra_type == 'None' or extra_type == '':
                extra_type = None

            is_legal = 1 if request.form.get('is_legal') == '1' else 0
            is_wicket = 1 if request.form.get('is_wicket') == '1' else 0
            wicket_type = request.form.get('wicket_type') or None
            if wicket_type == 'None' or wicket_type == '':
                wicket_type = None

            player_dismissed_id = request.form.get('player_dismissed_id')
            player_dismissed_id = int(player_dismissed_id) if player_dismissed_id and player_dismissed_id != 'None' else None

            fielder_id = request.form.get('fielder_id')
            fielder_id = int(fielder_id) if fielder_id and fielder_id != 'None' else None

            is_bowler_wicket = 1 if is_wicket and wicket_type in ['bowled', 'caught', 'lbw', 'stumped', 'hit_wicket'] else 0
            commentary = request.form.get('commentary', '').strip()

            cursor.execute("""
                UPDATE deliveries
                SET striker_id = ?, non_striker_id = ?, bowler_id = ?,
                    runs_batter = ?, runs_extras = ?, extra_type = ?, is_legal = ?,
                    is_wicket = ?, wicket_type = ?, player_dismissed_id = ?, fielder_id = ?,
                    is_bowler_wicket = ?, commentary = ?
                WHERE id = ?
            """, (
                striker_id, non_striker_id, bowler_id,
                runs_batter, runs_extras, extra_type, is_legal,
                is_wicket, wicket_type, player_dismissed_id, fielder_id,
                is_bowler_wicket, commentary, delivery_id
            ))
            conn.commit()
            edited = True
        else:
            # Match players for dropdowns
            cursor.execute("""
                SELECT mp.player_id, p.name FROM match_players mp
                JOIN players p ON mp.player_id = p.id
                WHERE mp.match_id = ?
                ORDER BY p.name ASC
            """, (match_id,))
            match_players = [dict(row) for row in cursor.fetchall()]

            if not match_players:
                cursor.execute("SELECT id AS player_id, name FROM players ORDER BY name ASC")
                match_players = [dict(row) for row in cursor.fetchall()]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if edited:
        # Recalculate full match state from delivery log
        database.invalidate_match_state_cache(match_id)
        rebuild_and_cache_match_state(match_id)
        database.invalidate_match_awards_cache(match_id)
        database.invalidate_rankings_cache()
        trigger_live_update(match_id)

        log_admin_action(
            "edit_delivery", "deliveries", delivery_id,
            f"Edited delivery #{delivery_id} in Match #{match_id} (Over {delivery['over_number']}.{delivery['ball_of_over']})"
        )
        flash(f"Delivery #{delivery_id} updated and match state recalculated successfully!", "success")
        return redirect(url_for('admin.match_deliveries', match_id=match_id, innings=delivery['innings_number']))

    return render_template(
        'admin/delivery_form.html',
        delivery=delivery,
        match_players=match_players,
        match_id=match_id
    )


@admin_bp.route('/deliveries/<int:delivery_id>/delete', methods=['POST'])
@admin_required
def delivery_delete(delivery_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT d.id, inn.match_id, inn.innings_number, d.over_number, d.ball_of_over
            FROM deliveries d
            JOIN innings inn ON d.innings_id = inn.id
            WHERE d.id = ?
        """, (delivery_id,))
        row = cursor.fetchone()

        if not row:
            flash("Delivery not found.", "danger")
            return redirect(url_for('admin.matches_list'))

        match_id = row['match_id']
        inn_num = row['innings_number']
        ball_desc = f"Over {row['over_number']}.{row['ball_of_over']}"

        cursor.execute("DELETE FROM deliveries WHERE id = ?", (delivery_id,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    # Full recalculation
    database.invalidate_match_state_cache(match_id)
    rebuild_and_cache_match_state(match_id)
    database.invalidate_match_awards_cache(match_id)
    database.invalidate_rankings_cache()
    trigger_live_update(match_id)

    log_admin_action("delete_delivery", "deliveries", delivery_id, f"Deleted ball {ball_desc} from Match #{match_id}")
    flash(f"Delivery #{delivery_id} deleted and match state updated successfully.", "success")
    return redirect(url_for('admin.match_deliveries', match_id=match_id, innings=inn_num))


# --- SCORECARD & INNINGS INSPECTOR ---

@admin_bp.route('/matches/<int:match_id>/scorecard')
@admin_required
def match_scorecard(match_id):
    conn = get_db_connection()
    try:
        match_state = database.load_match_state(match_id, conn=conn)
        if not match_state:
            flash("Match state could not be loaded.", "danger")
            return redirect(url_for('admin.matches_list'))

        cursor = conn.cursor()
        cursor.execute("""
            SELECT m.*, t1.name AS team1_name, t2.name AS team2_name,
                   t1.logo_url AS team1_logo, t2.logo_url AS team2_logo
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            WHERE m.id = ?
        """, (match_id,))
        match_row = cursor.fetchone()
    finally:
        conn.close()

    return render_template(
        'admin/scorecard.html',
        match=dict(match_row),
        match_state=match_state
    )


# --- AWARDS MANAGEMENT & OVERRIDES ---

@admin_bp.route('/awards')
@admin_required
def awards_list():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("""
            SELECT m.id, m.match_date, m.ground, m.match_format, m.result_margin,
                   t1.name AS team1_name, t2.name AS team2_name,
                   tw.name AS winner_name,
                   o.potm_id AS override_potm_id,
                   po.name AS override_potm_name,
                   o.notes AS override_notes
            FROM matches m
            JOIN teams t1 ON m.team1_id = t1.id
            JOIN teams t2 ON m.team2_id = t2.id
            LEFT JOIN teams tw ON m.winner_id = tw.id
            LEFT JOIN match_awards_override o ON m.id = o.match_id
            LEFT JOIN players po ON o.potm_id = po.id
            WHERE m.status = 'completed'
            ORDER BY m.id DESC
        """)
        completed_matches = [dict(row) for row in cursor.fetchall()]

        # Calculate automatic awards for preview using the existing connection
        for m in completed_matches:
            match_state = database.load_match_state(m['id'], conn=conn)
            if match_state:
                calc_awards = awards.calculate_awards(match_state, conn=conn)
                m['calculated_potm'] = calc_awards.get('potm', {})
                m['calculated_mvp'] = calc_awards.get('mvp', {})
            else:
                m['calculated_potm'] = {}
                m['calculated_mvp'] = {}
    finally:
        conn.close()
    return render_template('admin/awards.html', matches=completed_matches)


@admin_bp.route('/matches/<int:match_id>/awards', methods=['GET', 'POST'])
@admin_required
def match_awards_detail(match_id):
    conn = get_db_connection()
    post_redirect = False
    try:
        match_state = database.load_match_state(match_id, conn=conn)
        if not match_state:
            flash("Match state could not be loaded.", "danger")
            return redirect(url_for('admin.awards_list'))

        calculated = awards.calculate_awards(match_state, conn=conn)
        cursor = conn.cursor()

        if request.method == 'POST':
            action = request.form.get('action')
            if action == 'save_override':
                potm_id = request.form.get('potm_id')
                potm_id = int(potm_id) if potm_id and potm_id != 'None' else None
                best_batter_id = request.form.get('best_batter_id')
                best_batter_id = int(best_batter_id) if best_batter_id and best_batter_id != 'None' else None
                best_bowler_id = request.form.get('best_bowler_id')
                best_bowler_id = int(best_bowler_id) if best_bowler_id and best_bowler_id != 'None' else None
                best_fielder_id = request.form.get('best_fielder_id')
                best_fielder_id = int(best_fielder_id) if best_fielder_id and best_fielder_id != 'None' else None
                mvp_id = request.form.get('mvp_id')
                mvp_id = int(mvp_id) if mvp_id and mvp_id != 'None' else None
                notes = request.form.get('notes', '').strip()

                cursor.execute("DELETE FROM match_awards_override WHERE match_id = ?", (match_id,))
                cursor.execute("""
                    INSERT INTO match_awards_override (match_id, potm_id, best_batter_id, best_bowler_id, best_fielder_id, mvp_id, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (match_id, potm_id, best_batter_id, best_bowler_id, best_fielder_id, mvp_id, notes))
                log_admin_action("override_awards", "match_awards_override", match_id, f"Saved manual awards override for Match #{match_id}", conn=conn)
                database.invalidate_match_awards_cache(match_id, conn=conn)
                conn.commit()
                flash("Match awards override saved successfully!", "success")

            elif action == 'clear_override':
                cursor.execute("DELETE FROM match_awards_override WHERE match_id = ?", (match_id,))
                log_admin_action("clear_awards_override", "match_awards_override", match_id, f"Reset awards to automatic calculation for Match #{match_id}", conn=conn)
                database.invalidate_match_awards_cache(match_id, conn=conn)
                conn.commit()
                flash("Awards override cleared. Automatic calculations restored.", "info")
            else:
                database.invalidate_match_awards_cache(match_id, conn=conn)
                conn.commit()

            post_redirect = True
        else:
            # Fetch existing override if any
            cursor.execute("SELECT * FROM match_awards_override WHERE match_id = ?", (match_id,))
            override_row = cursor.fetchone()
            override = dict(override_row) if override_row else None

            # Fetch Match metadata
            cursor.execute("""
                SELECT m.*, t1.name AS team1_name, t2.name AS team2_name
                FROM matches m
                JOIN teams t1 ON m.team1_id = t1.id
                JOIN teams t2 ON m.team2_id = t2.id
                WHERE m.id = ?
            """, (match_id,))
            match_row = cursor.fetchone()

            # Squad players for dropdowns
            cursor.execute("""
                SELECT mp.player_id, p.name FROM match_players mp
                JOIN players p ON mp.player_id = p.id
                WHERE mp.match_id = ?
                ORDER BY p.name ASC
            """, (match_id,))
            match_players = [dict(row) for row in cursor.fetchall()]
            if not match_players:
                cursor.execute("SELECT id AS player_id, name FROM players ORDER BY name ASC")
                match_players = [dict(row) for row in cursor.fetchall()]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if post_redirect:
        return redirect(url_for('admin.match_awards_detail', match_id=match_id))

    return render_template(
        'admin/match_awards_detail.html',
        match=dict(match_row),
        calculated=calculated,
        override=override,
        match_players=match_players
    )


# --- CAREER RANKINGS & INACTIVITY ---

@admin_bp.route('/rankings')
@admin_required
def rankings_view():
    player_rankings = database.get_player_rankings()
    return render_template(
        'admin/rankings.html',
        rankings=player_rankings
    )


@admin_bp.route('/rankings/recalculate', methods=['POST'])
@admin_required
def rankings_recalculate():
    try:
        player_rankings = database.refresh_player_rankings()
        log_admin_action("recalculate_rankings", "rankings", None, "Full career rankings recalculation executed")
        flash("Career player rankings successfully recalculated and verified!", "success")
    except Exception as e:
        flash(f"Error recalculating rankings: {e}", "danger")
    return redirect(url_for('admin.rankings_view'))


@admin_bp.route('/inactivity')
@admin_required
def inactivity_view():
    player_rankings = database.get_player_rankings()
    inactivity_list = player_rankings.get('inactivity_tracking', [])
    return render_template(
        'admin/inactivity.html',
        inactivity_list=inactivity_list,
        total_completed=player_rankings.get('total_completed_matches', 0)
    )


# --- DATA HEALTH & DIAGNOSTICS ---

@admin_bp.route('/data-health')
@admin_required
def data_health():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        diagnostics = {
            "status": "healthy",
            "issues_found": 0,
            "checks": []
        }

        # 1. DB Connectivity Check
        start_t = datetime.datetime.now()
        cursor.execute("SELECT 1")
        latency_ms = round((datetime.datetime.now() - start_t).total_seconds() * 1000, 2)
        diagnostics["checks"].append({
            "name": "Database Connectivity",
            "status": "PASS",
            "detail": f"Connected successfully (Latency: {latency_ms} ms)"
        })

        # 2. Check for orphaned deliveries (deliveries without valid innings)
        cursor.execute("""
            SELECT COUNT(*) FROM deliveries d
            LEFT JOIN innings inn ON d.innings_id = inn.id
            WHERE inn.id IS NULL
        """)
        orphaned_deliveries = cursor.fetchone()[0]
        if orphaned_deliveries > 0:
            diagnostics["status"] = "warning"
            diagnostics["issues_found"] += orphaned_deliveries
            diagnostics["checks"].append({
                "name": "Orphaned Deliveries",
                "status": "FAIL",
                "detail": f"Found {orphaned_deliveries} deliveries referencing non-existent innings."
            })
        else:
            diagnostics["checks"].append({
                "name": "Orphaned Deliveries Check",
                "status": "PASS",
                "detail": "All deliveries belong to valid innings."
            })

        # 3. Check for innings score vs delivery sum discrepancy
        cursor.execute("""
            SELECT inn.id, inn.match_id, inn.innings_number, inn.total_runs,
                   COALESCE(SUM(d.runs_batter + d.runs_extras), 0) AS calc_runs,
                   inn.total_wickets,
                   COALESCE(SUM(d.is_wicket), 0) AS calc_wkts
            FROM innings inn
            LEFT JOIN deliveries d ON inn.id = d.innings_id
            GROUP BY inn.id, inn.match_id, inn.innings_number, inn.total_runs, inn.total_wickets
            HAVING inn.total_runs != COALESCE(SUM(d.runs_batter + d.runs_extras), 0)
                OR inn.total_wickets != COALESCE(SUM(d.is_wicket), 0)
        """)
        mismatched_innings = cursor.fetchall()
        if mismatched_innings:
            diagnostics["status"] = "warning"
            diagnostics["issues_found"] += len(mismatched_innings)
            diagnostics["checks"].append({
                "name": "Innings State Consistency",
                "status": "FAIL",
                "detail": f"Found {len(mismatched_innings)} innings with score mismatches against delivery logs. Use Auto-Heal below to re-synchronize."
            })
        else:
            diagnostics["checks"].append({
                "name": "Innings State Consistency",
                "status": "PASS",
                "detail": "All innings totals match delivery logs perfectly."
            })

        # 4. Check for orphaned match players
        cursor.execute("""
            SELECT COUNT(*) FROM match_players mp
            LEFT JOIN matches m ON mp.match_id = m.id
            WHERE m.id IS NULL
        """)
        orphaned_mp = cursor.fetchone()[0]
        if orphaned_mp > 0:
            diagnostics["issues_found"] += orphaned_mp
            diagnostics["checks"].append({
                "name": "Orphaned Squad Rosters",
                "status": "FAIL",
                "detail": f"Found {orphaned_mp} match_player records without a valid match."
            })
        else:
            diagnostics["checks"].append({
                "name": "Squad Rosters Integrity",
                "status": "PASS",
                "detail": "All squad records have valid match associations."
            })

        # 5. Check for players without valid names
        cursor.execute("SELECT COUNT(*) FROM players WHERE name IS NULL OR TRIM(name) = ''")
        blank_players = cursor.fetchone()[0]
        if blank_players > 0:
            diagnostics["issues_found"] += blank_players
            diagnostics["checks"].append({
                "name": "Player Data Hygiene",
                "status": "FAIL",
                "detail": f"Found {blank_players} players with empty or invalid names."
            })
        else:
            diagnostics["checks"].append({
                "name": "Player Data Hygiene",
                "status": "PASS",
                "detail": "All registered players have valid names."
            })
    finally:
        conn.close()
    return render_template('admin/data_health.html', diagnostics=diagnostics)


@admin_bp.route('/data-health/heal', methods=['POST'])
@admin_required
def data_health_heal():
    """Auto-heals cached state inconsistencies by recalculating all matches."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM matches")
        match_ids = [r['id'] for r in cursor.fetchall()]
    finally:
        conn.close()

    rebuilt_count = 0
    for mid in match_ids:
        try:
            rebuild_and_cache_match_state(mid)
            rebuilt_count += 1
        except Exception as e:
            print(f"Error healing match #{mid}: {e}")

    # Recalculate rankings and clear stale caches
    database.invalidate_match_state_cache()
    database.invalidate_match_awards_cache()
    try:
        database.refresh_player_rankings()
    except Exception:
        database.invalidate_rankings_cache()

    log_admin_action("auto_heal_database", "system", None, f"Executed Auto-Heal over {rebuilt_count} matches")
    flash(f"Auto-Heal complete! Successfully re-synchronized {rebuilt_count} matches and verified all cached states.", "success")
    return redirect(url_for('admin.data_health'))


# --- BACKUPS & JSON EXPORT ---

@admin_bp.route('/backups')
@admin_session_required
def backups():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        stats = {}
        for tbl in ['players', 'teams', 'tournaments', 'matches', 'innings', 'deliveries', 'admin_audit_logs']:
            try:
                cursor.execute(f"SELECT COUNT(*) FROM {tbl}")
                stats[tbl] = cursor.fetchone()[0]
            except Exception:
                stats[tbl] = 0
    finally:
        conn.close()
    return render_template(
        'admin/backups.html',
        stats=stats,
        backup_csrf_token=_get_backup_csrf_token(),
        max_backup_mb=MAX_BACKUP_BYTES // (1024 * 1024),
    )


@admin_bp.route('/backups/export')
@admin_session_required
def backup_export():
    """Dumps all key tables to a JSON payload for download."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        data = {
            "timestamp": datetime.datetime.now().isoformat(),
            "application": "CricScorer",
            "version": "2.0"
        }

        for tbl in TABLES:
            cursor.execute(f'SELECT * FROM "{tbl}"')
            data[tbl] = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    log_admin_action("export_backup", "system", None, f"Exported full JSON backup ({sum(len(v) for k, v in data.items() if isinstance(v, list))} total records)")
    filename = f"cricscorer_backup_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.json"

    return Response(
        json.dumps(data, indent=2, default=str),
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment;filename={filename}"}
    )


@admin_bp.route('/backups/import', methods=['POST'])
@admin_session_required
def backup_import():
    expected_token = session.get("admin_backup_csrf_token", "")
    submitted_token = request.form.get("csrf_token", "")
    if not expected_token or not hmac.compare_digest(expected_token, submitted_token):
        flash("Backup import security check failed. Reload the page and try again.", "danger")
        return redirect(url_for("admin.backups"))

    if request.form.get("confirm_merge") != "yes":
        flash("Confirm the merge behavior before importing the backup.", "warning")
        return redirect(url_for("admin.backups"))

    backup_file = request.files.get("backup_file")
    if not backup_file or not backup_file.filename:
        flash("Choose a CricScorer JSON backup file first.", "warning")
        return redirect(url_for("admin.backups"))
    if not backup_file.filename.lower().endswith(".json"):
        flash("Only .json backup files are accepted.", "danger")
        return redirect(url_for("admin.backups"))

    raw_data = backup_file.stream.read(MAX_BACKUP_BYTES + 1)
    if len(raw_data) > MAX_BACKUP_BYTES:
        flash(f"The backup exceeds the {MAX_BACKUP_BYTES // (1024 * 1024)} MB upload limit.", "danger")
        return redirect(url_for("admin.backups"))

    try:
        counts = import_backup_to_firestore(raw_data, get_firestore_client())
    except ValueError as exc:
        flash(f"Backup was not imported: {exc}", "danger")
        return redirect(url_for("admin.backups"))
    except Exception as exc:
        current_app.logger.error(
            "Firestore JSON backup import failed (%s).", type(exc).__name__
        )
        flash(
            "Firestore import failed before completion. You can safely retry the same file; "
            "same-ID records are overwritten and no records are deleted.",
            "danger",
        )
        return redirect(url_for("admin.backups"))

    total = sum(counts.values())
    try:
        from firestore_sync import restore_firestore_to_sqlite
        restore_firestore_to_sqlite()
    except Exception as sync_exc:
        current_app.logger.warning("Local database restore after backup import: %s", sync_exc)
    database.invalidate_match_state_cache()
    database.invalidate_match_awards_cache()
    database.invalidate_rankings_cache()

    log_admin_action(
        "import_firestore_json",
        "firestore",
        None,
        f"Imported {total} JSON backup records: {json.dumps(counts, sort_keys=True)}",
    )
    flash(
        f"Imported {total} records into Firestore and updated local database. Matching IDs were overwritten; "
        "records missing from the backup were not deleted.",
        "success",
    )
    return redirect(url_for("admin.backups"))


@admin_bp.route('/backups/sync_firestore', methods=['POST'])
@admin_session_required
def backup_sync_firestore():
    expected_token = session.get("admin_backup_csrf_token", "")
    received_token = request.form.get("csrf_token", "")
    if not expected_token or not hmac.compare_digest(expected_token, received_token):
        flash("CSRF token verification failed. Reload and try again.", "danger")
        return redirect(url_for("admin.backups"))

    try:
        from firestore_sync import restore_firestore_to_sqlite
        counts = restore_firestore_to_sqlite()
        database.invalidate_match_state_cache()
        database.invalidate_match_awards_cache()
        database.invalidate_rankings_cache()
        total = sum(counts.values())
        log_admin_action(
            "sync_firestore_to_local",
            "firestore",
            None,
            f"Restored {total} records from Cloud Firestore into local database: {json.dumps(counts, sort_keys=True)}"
        )
        flash(f"Successfully restored {total} records from Cloud Firestore into the local database!", "success")
    except Exception as exc:
        current_app.logger.error("Firestore sync failed: %s", exc)
        flash(f"Failed to restore from Firestore: {exc}", "danger")

    return redirect(url_for("admin.backups"))


# --- AUDIT LOGS ---

@admin_bp.route('/audit-log')
@admin_required
def audit_log():
    page = int(request.args.get('page', 1))
    action_filter = request.args.get('action', '').strip()
    per_page = 25
    offset = (page - 1) * per_page

    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        conditions = []
        params = []

        if action_filter:
            conditions.append("action LIKE ?")
            params.append(f"%{action_filter}%")

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        cursor.execute(f"SELECT COUNT(*) FROM admin_audit_logs {where_clause}", params)
        total_count = cursor.fetchone()[0]

        cursor.execute(f"""
            SELECT * FROM admin_audit_logs
            {where_clause}
            ORDER BY timestamp DESC
            LIMIT ? OFFSET ?
        """, params + [per_page, offset])
        logs = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()
    total_pages = max(1, (total_count + per_page - 1) // per_page)

    return render_template(
        'admin/audit_log.html',
        logs=logs,
        action_filter=action_filter,
        page=page,
        total_pages=total_pages,
        total_count=total_count
    )


@admin_bp.route('/audit-log/clear', methods=['POST'])
@admin_required
def audit_log_clear():
    days = int(request.form.get('days', 30))
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=days)).isoformat()

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM admin_audit_logs WHERE timestamp < ?", (cutoff,))
        deleted = cursor.rowcount if hasattr(cursor, 'rowcount') else 0
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    log_admin_action("clear_audit_logs", "admin_audit_logs", None, f"Purged audit logs older than {days} days")
    flash(f"Audit logs older than {days} days cleared.", "info")
    return redirect(url_for('admin.audit_log'))


# --- GLOBAL ADMIN SEARCH ---

@admin_bp.route('/search')
@admin_required
def search():
    q = request.args.get('q', '').strip()
    if not q:
        return render_template('admin/search.html', query='', results={})

    results = database.search_all(q)
    return render_template('admin/search.html', query=q, results=results)


# --- ADVANCED ON-DEMAND STATISTICS ---

@admin_bp.route('/statistics')
@admin_required
def statistics_dashboard():
    ensure_admin_db_ready()
    import cricket_statistics as stats_service
    overview = stats_service.get_all_statistics_overview()
    
    # Check if a specific statistic is selected for quick preview
    selected_key = request.args.get('stat', '').strip()
    selected_stat = None
    selected_cached = None
    
    if selected_key and selected_key in stats_service.STATISTICS_REGISTRY:
        selected_stat = stats_service.STATISTICS_REGISTRY[selected_key]
        selected_cached = stats_service.get_cached_statistic(selected_key)
        
    return render_template(
        'admin/statistics.html',
        overview=overview,
        selected_stat=selected_stat,
        selected_cached=selected_cached,
        selected_key=selected_key
    )


@admin_bp.route('/statistics/<stat_key>')
@admin_required
def statistic_detail(stat_key):
    ensure_admin_db_ready()
    import cricket_statistics as stats_service
    
    if stat_key not in stats_service.STATISTICS_REGISTRY:
        flash(f"Statistic '{stat_key}' not found.", "danger")
        return redirect(url_for('admin.statistics_dashboard'))
        
    meta = stats_service.STATISTICS_REGISTRY[stat_key]
    
    params = {}
    if meta.get("has_params"):
        p_name = meta["param_name"]
        if p_name in request.args:
            val = request.args.get(p_name)
            try:
                params[p_name] = int(val) if meta["param_type"] == "int" else float(val)
            except ValueError:
                params[p_name] = meta["default_params"].get(p_name)
        else:
            params = dict(meta.get("default_params", {}))
            
    cached_entry = stats_service.get_cached_statistic(stat_key, params)
    current_completed_count = stats_service.get_completed_matches_count()
    
    is_outdated = False
    if cached_entry:
        is_outdated = (cached_entry["completed_matches_count"] < current_completed_count)
        
    return render_template(
        'admin/statistic_detail.html',
        meta=meta,
        stat_key=stat_key,
        params=params,
        cached=cached_entry,
        is_outdated=is_outdated,
        current_completed_count=current_completed_count
    )


@admin_bp.route('/statistics/calculate/<stat_key>', methods=['POST'])
@admin_required
def statistic_calculate(stat_key):
    ensure_admin_db_ready()
    import cricket_statistics as stats_service
    
    if stat_key not in stats_service.STATISTICS_REGISTRY:
        if request.headers.get('Accept') == 'application/json' or request.is_json:
            return jsonify({"success": False, "error": f"Unknown statistic '{stat_key}'"}), 404
        flash(f"Statistic '{stat_key}' not found.", "danger")
        return redirect(url_for('admin.statistics_dashboard'))
        
    meta = stats_service.STATISTICS_REGISTRY[stat_key]
    params = {}
    
    if meta.get("has_params"):
        p_name = meta["param_name"]
        req_val = request.form.get(p_name) or (request.get_json() or {}).get(p_name) or request.args.get(p_name)
        if req_val is not None:
            try:
                params[p_name] = int(req_val) if meta["param_type"] == "int" else float(req_val)
            except ValueError:
                params[p_name] = meta["default_params"].get(p_name)
        else:
            params = dict(meta.get("default_params", {}))
            
    try:
        data = stats_service.calculate_statistic_by_key(stat_key, params)
        log_admin_action("calculate_statistic", "statistics", None, f"Calculated '{meta['title']}' with params {params}")
        
        if request.headers.get('Accept') == 'application/json' or request.is_json:
            return jsonify({"success": True, "data": data})
            
        flash(f"Successfully calculated {meta['title']} across {data['completed_matches_count']} completed matches!", "success")
        return redirect(url_for('admin.statistic_detail', stat_key=stat_key, **params))
    except Exception as e:
        print(f"Error calculating statistic '{stat_key}': {e}")
        if request.headers.get('Accept') == 'application/json' or request.is_json:
            return jsonify({"success": False, "error": str(e)}), 500
        flash(f"Error calculating statistic: {e}", "danger")
        return redirect(url_for('admin.statistic_detail', stat_key=stat_key))


@admin_bp.route('/statistics/export/<stat_key>')
@admin_required
def statistic_export(stat_key):
    ensure_admin_db_ready()
    import cricket_statistics as stats_service
    import csv
    import io
    
    if stat_key not in stats_service.STATISTICS_REGISTRY:
        flash("Statistic not found.", "danger")
        return redirect(url_for('admin.statistics_dashboard'))
        
    meta = stats_service.STATISTICS_REGISTRY[stat_key]
    params = {}
    if meta.get("has_params"):
        p_name = meta["param_name"]
        if p_name in request.args:
            try:
                params[p_name] = int(request.args[p_name]) if meta["param_type"] == "int" else float(request.args[p_name])
            except ValueError:
                params[p_name] = meta["default_params"].get(p_name)
                
    cached_entry = stats_service.get_cached_statistic(stat_key, params)
    if not cached_entry:
        cached_entry = stats_service.calculate_statistic_by_key(stat_key, params)
        
    results = cached_entry.get("result", [])
    columns = meta.get("columns", [])
    
    output = io.StringIO()
    writer = csv.writer(output)
    
    writer.writerow([f"CricScorer Advanced Statistics - {meta['title']}"])
    writer.writerow([f"Calculated: {cached_entry.get('calculated_at', 'Unknown')}"])
    writer.writerow([f"Completed Matches Included: {cached_entry.get('completed_matches_count', 0)}"])
    if params:
        writer.writerow([f"Parameters: {json.dumps(params)}"])
    writer.writerow([])
    writer.writerow(columns)
    
    for r in results:
        row_vals = []
        if stat_key == "most_runs":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("runs"), r.get("matches"), r.get("innings"), r.get("balls"), r.get("fours"), r.get("sixes"), r.get("strike_rate")]
        elif stat_key == "most_wickets":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("wickets"), r.get("matches"), r.get("overs"), r.get("runs_conceded"), r.get("economy"), r.get("bbi")]
        elif stat_key == "best_strike_rate":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("strike_rate"), r.get("runs"), r.get("balls"), r.get("fours"), r.get("sixes")]
        elif stat_key == "best_average":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("average"), r.get("runs"), r.get("innings"), r.get("not_outs"), r.get("matches")]
        elif stat_key == "best_economy":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("economy"), r.get("overs"), r.get("runs_conceded"), r.get("wickets")]
        elif stat_key == "most_catches":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("catches"), r.get("matches"), r.get("stumpings"), r.get("run_outs"), r.get("total_dismissals")]
        elif stat_key == "most_runouts":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("run_outs"), r.get("matches")]
        elif stat_key == "most_boundaries":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("total_boundaries"), r.get("fours"), r.get("sixes"), r.get("runs")]
        elif stat_key == "most_sixes":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("sixes"), r.get("runs"), r.get("matches"), r.get("innings")]
        elif stat_key == "most_fours":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("fours"), r.get("runs"), r.get("matches"), r.get("innings")]
        elif stat_key == "best_spell":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("figures"), r.get("overs"), r.get("runs"), r.get("wickets"), r.get("economy"), f"Match #{r.get('match_id')}", r.get("match_date"), r.get("opponent")]
        elif stat_key == "best_innings":
            row_vals = [r.get("rank"), r.get("player_name"), r.get("runs"), r.get("balls"), r.get("fours"), r.get("sixes"), r.get("strike_rate"), r.get("status"), f"Match #{r.get('match_id')}", r.get("match_date"), r.get("opponent")]
        writer.writerow(row_vals)
        
    filename = f"{stat_key}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    output.seek(0)
    
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename={filename}"}
    )


# --- REGISTER AI CHAT MODULE ROUTES ---
ai_chat_routes.register_ai_chat_routes(admin_bp, admin_required)

