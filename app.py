# app.py
import os
import json
import queue
import mimetypes
import datetime
from flask import Flask, render_template, request, jsonify, Response, redirect, url_for, g
from werkzeug.middleware.proxy_fix import ProxyFix

# Auto-load .env file if present
_env_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.isfile(_env_path):
    try:
        with open(_env_path, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _k = _k.strip()
                    _v = _v.strip().strip("'\"")
                    if _k and _k not in os.environ:
                        os.environ[_k] = _v
    except Exception as _e:
        print(f"Notice loading .env file: {_e}")

import database
import postgres_db
from database import get_db_connection, save_delivery, delete_last_delivery, rebuild_and_cache_match_state
from admin import admin_bp

# Fix Windows registry MIME type association bug
mimetypes.add_type('text/css', '.css')
mimetypes.add_type('application/javascript', '.js')

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
_session_secret = (os.environ.get('SECRET_KEY') or os.environ.get('SESSION_SECRET') or '').strip()
if postgres_db._is_production_mode() and not _session_secret:
    raise RuntimeError(
        "SECRET_KEY environment variable must be configured in production."
    )
app.secret_key = _session_secret or 'cricscorer-super-secret-key-2026'
app.config['SESSION_SECRET_CONFIGURED'] = bool(_session_secret)
app.config['MAX_CONTENT_LENGTH'] = 21 * 1024 * 1024
app.config['PERMANENT_SESSION_LIFETIME'] = datetime.timedelta(days=7)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SECURE'] = bool(
    os.environ.get('RENDER')
    or os.environ.get('SESSION_COOKIE_SECURE', '').strip().lower() in ('1', 'true', 'yes')
)
app.register_blueprint(admin_bp)

# Initialize database schema and default admin account on startup (WSGI & CLI safe)
try:
    database.init_db()
    database.seed_db()
    from admin import ensure_admin_table_seeded
    ensure_admin_table_seeded()
except database.DatabaseError:
    raise
except Exception as _startup_e:
    print(f"Startup DB init notice: {_startup_e}")

@app.route('/health')
def health_check():
    return jsonify({"status": "healthy"}), 200

# Real-time SSE Pub-Sub
match_subscribers = {}

def subscribe_to_match(match_id):
    q = queue.Queue(maxsize=10)
    if match_id not in match_subscribers:
        match_subscribers[match_id] = []
    match_subscribers[match_id].append(q)
    return q

def unsubscribe_from_match(match_id, q):
    if match_id in match_subscribers:
        if q in match_subscribers[match_id]:
            match_subscribers[match_id].remove(q)
        if not match_subscribers[match_id]:
            del match_subscribers[match_id]

def notify_match_update(match_id):
    if match_id in match_subscribers:
        for q in match_subscribers[match_id]:
            try:
                q.put_nowait(True)
            except queue.Full:
                pass

# --- MATCH JSON SERIALIZER ---

def _resolve_player_name(match_state, p_id, conn=None):
    if not p_id:
        return ""
    name = match_state.player_names.get(p_id)
    if name and not name.startswith(f"Player {p_id}"):
        return name
    close_conn = False
    try:
        if conn is None:
            conn = get_db_connection()
            close_conn = True
        c = conn.cursor()
        c.execute("SELECT name FROM players WHERE id = ?", (p_id,))
        row = c.fetchone()
        if row and row['name']:
            match_state.add_player_name(p_id, row['name'])
            return row['name']
    except Exception:
        pass
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return name or f"Player {p_id}"

def get_match_json_state(match_id, include_awards=False):
    meta = None
    try:
        from firestore_scoring import is_firestore_enabled, firestore_get_match_metadata
        if is_firestore_enabled():
            meta = firestore_get_match_metadata(match_id)
    except Exception as e:
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass
        meta = None

    conn = None if meta else get_db_connection()
    try:
        match_state = (
            database.load_match_state(match_id, conn=conn)
            if conn is not None
            else database.load_match_state(match_id)
        )
        if not match_state:
            return None

        if meta:
            team1_name = meta['team1_name']
            team1_logo = meta['team1_logo']
            team2_name = meta['team2_name']
            team2_logo = meta['team2_logo']
            m_details = meta['m_details']
            team1_squad = meta['team1_squad']
            team2_squad = meta['team2_squad']
            player_teams = {p['id']: p['team_id'] for p in (team1_squad + team2_squad) if 'id' in p and 'team_id' in p}
        else:
            cursor = conn.cursor()

            # Get team names & logos
            cursor.execute("SELECT id, name, logo_url FROM teams WHERE id IN (?, ?)", (match_state.team1_id, match_state.team2_id))
            team_rows = {r['id']: r for r in cursor.fetchall()}
            t1_row = team_rows.get(match_state.team1_id)
            t2_row = team_rows.get(match_state.team2_id)

            team1_name = t1_row['name'] if t1_row else "Team 1"
            team1_logo = t1_row['logo_url'] if t1_row else ""
            team2_name = t2_row['name'] if t2_row else "Team 2"
            team2_logo = t2_row['logo_url'] if t2_row else ""

            # Get match details
            cursor.execute("SELECT ground, match_date, match_time, tournament_id FROM matches WHERE id = ?", (match_id,))
            m_details = cursor.fetchone()

            # Retrieve Squad Rosters
            cursor.execute("""
                SELECT mp.team_id, mp.player_id, p.name
                FROM match_players mp
                JOIN players p ON mp.player_id = p.id
                WHERE mp.match_id = ?
            """, (match_id,))
            mp_rows = cursor.fetchall()
            team1_squad = []
            team2_squad = []
            player_teams = {}
            for row in mp_rows:
                p_dict = {"id": row['player_id'], "name": row['name'], "team_id": row['team_id']}
                player_teams[row['player_id']] = row['team_id']
                if row['team_id'] == match_state.team1_id:
                    team1_squad.append(p_dict)
                else:
                    team2_squad.append(p_dict)

        return _serialize_match_state_dict(
            match_id,
            match_state,
            team1_name,
            team1_logo,
            team2_name,
            team2_logo,
            m_details,
            team1_squad,
            team2_squad,
            player_teams=player_teams,
            include_awards=include_awards,
            conn=conn,
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _serialize_match_state_dict(
    match_id,
    match_state,
    team1_name,
    team1_logo,
    team2_name,
    team2_logo,
    m_details,
    team1_squad,
    team2_squad,
    player_teams=None,
    include_awards=False,
    conn=None,
):


    innings_list = []
    for inn in match_state.innings:
        # Resolve striker, non-striker, bowler details
        striker_name = match_state.player_names.get(inn.striker_id, "")
        non_striker_name = match_state.player_names.get(inn.non_striker_id, "")
        bowler_name = match_state.player_names.get(inn.bowler_id, "")

        # Calculate recent over deliveries (visual format)
        # We group deliveries of the active over
        current_over_number = (inn.balls_bowled // 6) + 1
        over_balls_log = []
        for d in inn.deliveries:
            if d.get("over_number") == current_over_number:
                # Format ball visually
                ball_str = ""
                if d.get("extra_type") == "wide":
                    extra_runs = d.get("runs_extras", 0)
                    ball_str = f"{1 + extra_runs}Wd"
                elif d.get("extra_type") == "noball":
                    runs_bat = d.get("runs_batter", 0)
                    runs_ext = d.get("runs_extras", 0)
                    # Show nb
                    nb_total = 1 + runs_bat + runs_ext
                    ball_str = f"{nb_total}Nb"
                elif d.get("is_wicket"):
                    ball_str = "W"
                elif d.get("extra_type") == "bye":
                    ball_str = f"{d.get('runs_extras')}B"
                elif d.get("extra_type") == "legbye":
                    ball_str = f"{d.get('runs_extras')}Lb"
                else:
                    ball_runs = d.get("runs_batter", 0)
                    ball_str = "•" if ball_runs == 0 else str(ball_runs)
                over_balls_log.append(ball_str)

        # Hydrate Batter crease scorecard details
        striker_stats = None
        if inn.striker_id:
            s_data = inn.batting_scores.get(inn.striker_id, {
                "runs": 0,
                "balls": 0,
                "fours": 0,
                "sixes": 0
            })
            striker_stats = {
                "id": inn.striker_id,
                "name": striker_name,
                "runs": s_data["runs"],
                "balls": s_data["balls"],
                "fours": s_data["fours"],
                "sixes": s_data["sixes"],
                "sr": round((s_data["runs"] * 100) / s_data["balls"], 1) if s_data["balls"] > 0 else 0.0
            }

        non_striker_stats = None
        if inn.non_striker_id:
            ns_data = inn.batting_scores.get(inn.non_striker_id, {
                "runs": 0,
                "balls": 0,
                "fours": 0,
                "sixes": 0
            })
            non_striker_stats = {
                "id": inn.non_striker_id,
                "name": non_striker_name,
                "runs": ns_data["runs"],
                "balls": ns_data["balls"],
                "fours": ns_data["fours"],
                "sixes": ns_data["sixes"],
                "sr": round((ns_data["runs"] * 100) / ns_data["balls"], 1) if ns_data["balls"] > 0 else 0.0
            }

        # Hydrate Bowler crease scorecard details
        bowler_stats = None
        if inn.bowler_id:
            b_data = inn.bowling_scores.get(inn.bowler_id, {
                "balls": 0,
                "maidens": 0,
                "runs_conceded": 0,
                "wickets": 0
            })
            bowler_stats = {
                "id": inn.bowler_id,
                "name": bowler_name,
                "overs": f"{b_data['balls'] // 6}.{b_data['balls'] % 6}",
                "maidens": b_data["maidens"],
                "runs": b_data["runs_conceded"],
                "wickets": b_data["wickets"],
                "econ": round((b_data["runs_conceded"] * 6) / b_data["balls"], 2) if b_data["balls"] > 0 else 0.00
            }

        # Compile full scorecard representation
        batting_scorecard = []
        for p_id, b_data in inn.batting_scores.items():
            p_name = _resolve_player_name(match_state, p_id, conn=conn)

            # Construct dismissal text
            dismissal_str = "not out"
            if b_data["status"] == "out":
                w_type = b_data["dismissal_type"]
                fielder_n = match_state.player_names.get(b_data["fielder_id"], "")
                bowler_n = match_state.player_names.get(b_data["bowler_id"], "")

                if w_type == "bowled":
                    dismissal_str = f"b {bowler_n}"
                elif w_type == "caught":
                    dismissal_str = f"c {fielder_n} b {bowler_n}"
                elif w_type == "lbw":
                    dismissal_str = f"lbw b {bowler_n}"
                elif w_type == "stumped":
                    dismissal_str = f"stumped {fielder_n} b {bowler_n}"
                elif w_type == "run_out":
                    if fielder_n:
                        dismissal_str = f"run out ({fielder_n})"
                    else:
                        dismissal_str = "run out"
                elif w_type == "hit_wicket":
                    dismissal_str = f"hit wicket b {bowler_n}"
                elif w_type == "retired_out":
                    dismissal_str = "retired out"
                elif w_type == "obstructing_field":
                    dismissal_str = "obstructing field"
                elif w_type in ["handled_ball", "handled the ball"]:
                    dismissal_str = "handled the ball"
                elif w_type:
                    dismissal_str = w_type.replace('_', ' ')
            elif b_data["status"] == "retired_hurt":
                dismissal_str = "retired hurt"
            elif b_data["status"] == "yet_to_bat":
                continue # don't show yet

            batting_scorecard.append({
                "id": p_id,
                "name": p_name,
                "status": b_data["status"],
                "dismissal": dismissal_str,
                "runs": b_data["runs"],
                "balls": b_data["balls"],
                "fours": b_data["fours"],
                "sixes": b_data["sixes"],
                "sr": round((b_data["runs"] * 100) / b_data["balls"], 1) if b_data["balls"] > 0 else 0.0
            })

        bowling_scorecard = []
        for p_id, b_data in inn.bowling_scores.items():
            p_name = _resolve_player_name(match_state, p_id, conn=conn)
            bowling_scorecard.append({
                "id": p_id,
                "name": p_name,
                "overs": f"{b_data['balls'] // 6}.{b_data['balls'] % 6}",
                "maidens": b_data["maidens"],
                "runs": b_data["runs_conceded"],
                "wickets": b_data["wickets"],
                "wides": b_data["wides"],
                "noballs": b_data["noballs"],
                "econ": round((b_data["runs_conceded"] * 6) / b_data["balls"], 2) if b_data["balls"] > 0 else 0.00
            })

        # Get commentary in reverse order (newest first)
        # Get commentary in reverse order (newest first)
        commentary_feed = []
        for d in reversed(inn.deliveries):
            commentary_feed.append({
                "overs": f"{d.get('over_number') - 1}.{d.get('ball_of_over')}",
                "event": d.get("commentary", ""),
                "runs": d.get("runs_batter", 0) + d.get("runs_extras", 0),
                "is_wicket": d.get("is_wicket", 0),
                "extra_type": d.get("extra_type")
            })

        last_bowler_id = None
        if inn.deliveries:
            last_bowler_id = inn.deliveries[-1].get('bowler_id')

        innings_list.append({
            "innings_id": inn.innings_id,
            "innings_number": inn.innings_number,
            "batting_team_id": inn.batting_team_id,
            "batting_team_name": team1_name if inn.batting_team_id == match_state.team1_id else team2_name,
            "bowling_team_id": inn.bowling_team_id,
            "bowling_team_name": team2_name if inn.bowling_team_id == match_state.team2_id else team1_name,
            "total_runs": inn.total_runs,
            "total_wickets": inn.total_wickets,
            "balls_bowled": inn.balls_bowled,
            "overs": f"{inn.balls_bowled // 6}.{inn.balls_bowled % 6}",
            "wides": inn.wides,
            "noballs": inn.noballs,
            "byes": inn.byes,
            "legbyes": inn.legbyes,
            "status": inn.status,
            "target": getattr(inn, 'target', None),
            "striker": striker_stats,
            "non_striker": non_striker_stats,
            "bowler": bowler_stats,
            "over_balls_log": over_balls_log,
            "free_hit": inn.free_hit,
            "batting_scorecard": batting_scorecard,
            "bowling_scorecard": bowling_scorecard,
            "commentary": commentary_feed,
            "partnerships": inn.partnerships,
            "fall_of_wickets": inn.fall_of_wickets,
            "last_bowler_id": last_bowler_id
        })

    res_dict = {
        "match_id": match_state.match_id,
        "team1_id": match_state.team1_id,
        "team1_name": team1_name,
        "team1_logo": team1_logo,
        "team1_squad": team1_squad,
        "team2_id": match_state.team2_id,
        "team2_name": team2_name,
        "team2_logo": team2_logo,
        "team2_squad": team2_squad,
        "match_format": match_state.match_format,
        "overs_limit": match_state.overs_limit,
        "status": match_state.status,
        "toss_winner_id": match_state.toss_winner_id,
        "toss_decision": match_state.toss_decision,
        "winner_id": match_state.winner_id,
        "result_margin": match_state.result_margin,
        "is_super_over": match_state.is_super_over,
        "single_batting": int(match_state.single_batting),
        "ground": m_details['ground'] if m_details else "",
        "match_date": m_details['match_date'] if m_details else "",
        "match_time": m_details['match_time'] if m_details else "",
        "tournament_id": m_details['tournament_id'] if m_details else None,
        "innings": innings_list,
        "current_innings_idx": match_state.current_innings_idx,
        "substitutions": getattr(match_state, 'substitutions', [])
    }

    if match_state.status == 'completed':
        try:
            res_dict["awards"] = database.get_cached_match_awards(
                match_id,
                match_state=match_state,
                conn=conn,
                player_teams=player_teams,
            )
        except Exception as e:
            print(f"Error calculating completed awards: {e}")
            res_dict["awards"] = None
    elif include_awards:
        try:
            from awards import calculate_awards
            res_dict["awards"] = calculate_awards(match_state, conn=conn, player_teams=player_teams)
        except Exception as e:
            print(f"Error calculating provisional awards: {e}")
            res_dict["awards"] = None
    else:
        res_dict["awards"] = None

    return res_dict


from camera_drs import init_camera_drs
init_camera_drs(app)

# --- PAGE ROUTING ---

@app.route('/')
def index():
    try:
        live_matches = database.get_live_matches()
    except Exception as e:
        print(f"Notice getting live matches on index: {e}")
        live_matches = []

    try:
        recent_matches = database.get_recent_matches(5)
    except Exception as e:
        print(f"Notice getting recent matches on index: {e}")
        recent_matches = []

    # Get top active players & teams to show on home dashboard
    players, teams, tournaments = [], [], []
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, batting_style, avatar_url FROM players ORDER BY id DESC LIMIT 5")
        players = [dict(row) for row in cursor.fetchall()]
        cursor.execute("SELECT id, name, logo_url FROM teams ORDER BY id DESC LIMIT 5")
        teams = [dict(row) for row in cursor.fetchall()]
        cursor.execute("SELECT id, name FROM tournaments ORDER BY id DESC LIMIT 5")
        tournaments = [dict(row) for row in cursor.fetchall()]
    except Exception as e:
        print(f"Notice getting entities on index: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # Calculate career rankings

    try:
        rankings = database.get_player_rankings()
    except Exception as e:
        print(f"Error fetching rankings: {e}")
        rankings = {
            "total_completed_matches": 0,
            "min_participation": 0,
            "batsmen": [],
            "bowlers": [],
            "fielders": []
        }

    return render_template(
        "index.html",
        live_matches=live_matches,
        recent_matches=recent_matches,
        players=players,
        teams=teams,
        tournaments=tournaments,
        rankings=rankings
    )

@app.route('/rankings')
def rankings_page():
    try:
        rankings = database.get_player_rankings()
    except Exception as e:
        print(f"Error fetching rankings: {e}")
        rankings = {
            "total_completed_matches": 0,
            "min_participation": 0,
            "batsmen": [],
            "bowlers": [],
            "fielders": []
        }
    return render_template("rankings.html", rankings=rankings)

@app.route('/api/rankings')
def api_rankings():
    try:
        rankings = database.get_player_rankings()
        return jsonify({"success": True, "data": rankings})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route('/search')
def search():
    query = request.args.get('q', '')
    results = database.search_all(query)
    return render_template("search.html", results=results, query=query)

# --- PLAYER PROFILE & CREATION ---

@app.route('/player/create', methods=['GET', 'POST'])
def player_create():
    if request.method == 'POST':
        name = request.form['name']
        batting_style = request.form['batting_style']
        bowling_style = request.form['bowling_style']
        is_keeper = 1 if 'is_keeper' in request.form else 0
        avatar_url = f"https://api.dicebear.com/7.x/bottts/svg?seed={name.replace(' ', '')}"

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO players (name, batting_style, bowling_style, is_keeper, avatar_url)
                VALUES (?, ?, ?, ?, ?)
            """, (name, batting_style, bowling_style, is_keeper, avatar_url))
            player_id = cursor.lastrowid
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
            from firestore_sync import sync_document_to_firestore
            sync_document_to_firestore("players", str(player_id), {
                "id": player_id,
                "name": name,
                "batting_style": batting_style,
                "bowling_style": bowling_style,
                "is_keeper": is_keeper,
                "avatar_url": avatar_url
            })
        except Exception as sync_e:
            print(f"Notice: sync player to Firestore: {sync_e}")

        return redirect(url_for('player_profile', player_id=player_id))
    return render_template("player_create.html")

@app.route('/player/<int:player_id>')
def player_profile(player_id):
    profile = database.get_player_profile(player_id)
    if not profile:
        return "Player not found", 404
    return render_template("player_profile.html", p=profile)

# --- TEAM PROFILE & CREATION ---

@app.route('/team/create', methods=['GET', 'POST'])
def team_create():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM players ORDER BY name ASC")
        all_players = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    if request.method == 'POST':
        name = request.form['name']
        selected_players = request.form.getlist('players')
        logo_url = f"https://api.dicebear.com/7.x/identicon/svg?seed={name.replace(' ', '')}"

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT INTO teams (name, logo_url) VALUES (?, ?)", (name, logo_url))
            team_id = cursor.lastrowid

            # Add roster players
            for p_id in selected_players:
                cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_id, p_id))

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
            from firestore_sync import sync_document_to_firestore
            sync_document_to_firestore("teams", str(team_id), {
                "id": team_id,
                "name": name,
                "logo_url": logo_url
            })
            for p_id in selected_players:
                sync_document_to_firestore("team_players", f"{team_id}_{p_id}", {
                    "team_id": int(team_id),
                    "player_id": int(p_id)
                })
        except Exception as sync_e:
            print(f"Notice: sync team to Firestore: {sync_e}")

        return redirect(url_for('team_profile', team_id=team_id))

    return render_template("team_create.html", all_players=all_players)

@app.route('/team/<int:team_id>')
def team_profile(team_id):
    team_data = database.get_team_profile(team_id)
    if not team_data:
        return "Team not found", 404

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, name FROM players
            WHERE id NOT IN (SELECT player_id FROM team_players WHERE team_id = ?)
            ORDER BY name
        """, (team_id,))
        available_players = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return render_template("team_profile.html", t=team_data, available_players=available_players)

@app.route('/team/<int:team_id>/add_player', methods=['POST'])
def team_add_player(team_id):
    name = request.form.get('name')
    existing_player_id = request.form.get('existing_player_id')
    player_id = None

    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        if existing_player_id:
            player_id = int(existing_player_id)
            cursor.execute("SELECT COUNT(*) FROM team_players WHERE team_id = ? AND player_id = ?", (team_id, player_id))
            if cursor.fetchone()[0] == 0:
                cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_id, player_id))
        elif name:
            batting_style = request.form.get('batting_style', 'Right-hand bat')
            bowling_style = request.form.get('bowling_style', 'None')
            is_keeper = 1 if 'is_keeper' in request.form else 0
            avatar_url = f"https://api.dicebear.com/7.x/bottts/svg?seed={name.replace(' ', '')}"

            cursor.execute("""
                INSERT INTO players (name, batting_style, bowling_style, is_keeper, avatar_url)
                VALUES (?, ?, ?, ?, ?)
            """, (name, batting_style, bowling_style, is_keeper, avatar_url))
            player_id = cursor.lastrowid

            cursor.execute("INSERT INTO team_players (team_id, player_id) VALUES (?, ?)", (team_id, player_id))

        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if name and player_id:
        try:
            from firestore_sync import sync_document_to_firestore
            from firestore_scoring import _players_cache
            _players_cache["expires"] = 0
            sync_document_to_firestore("players", str(player_id), {
                "id": player_id,
                "name": name,
                "batting_style": batting_style,
                "bowling_style": bowling_style,
                "is_keeper": is_keeper,
                "avatar_url": avatar_url
            })
        except Exception:
            pass
    return redirect(url_for('team_profile', team_id=team_id))

# --- TOURNAMENTS ---

def _create_tournament_post():
    name = request.form['name']
    win_pts = int(request.form.get('win_points', 2))
    tie_pts = int(request.form.get('tie_points', 1))
    nr_pts = int(request.form.get('nr_points', 1))
    selected_teams = request.form.getlist('teams')

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("INSERT INTO tournaments (name, win_points, tie_points, nr_points) VALUES (?, ?, ?, ?)",
                       (name, win_pts, tie_pts, nr_pts))
        t_id = cursor.lastrowid

        for team_id in selected_teams:
            cursor.execute("INSERT INTO tournament_teams (tournament_id, team_id) VALUES (?, ?)", (t_id, team_id))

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
        from firestore_sync import sync_document_to_firestore
        sync_document_to_firestore("tournaments", str(t_id), {
            "id": t_id,
            "name": name,
            "win_points": win_pts,
            "tie_points": tie_pts,
            "nr_points": nr_pts
        })
        for team_id in selected_teams:
            sync_document_to_firestore("tournament_teams", f"{t_id}_{team_id}", {
                "tournament_id": int(t_id),
                "team_id": int(team_id)
            })
    except Exception as sync_e:
        print(f"Notice: sync tournament to Firestore: {sync_e}")

    return redirect(url_for('tournament_detail', tournament_id=t_id))


@app.route('/tournaments', methods=['GET', 'POST'])
def tournaments_list():
    if request.method == 'POST':
        return _create_tournament_post()

    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM tournaments ORDER BY id DESC")
        tournaments = [dict(row) for row in cursor.fetchall()]
        cursor.execute("SELECT id, name FROM teams ORDER BY name ASC")
        teams = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return render_template("tournaments.html", tournaments=tournaments, teams=teams)

@app.route('/tournament/<int:tournament_id>')
def tournament_detail(tournament_id):
    details = database.get_tournament_details(tournament_id)
    if not details:
        return "Tournament not found", 404
    return render_template("tournament_detail.html", tourney=details)

# --- MATCH SETUP & TOSS ---

@app.route('/match/create', methods=['GET', 'POST'])
def match_create():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        if request.method == 'POST':
            team1_id = int(request.form['team1'])
            team2_id = int(request.form['team2'])
            match_format = request.form['format']
            overs_limit = int(request.form['overs_limit'])
            ground = request.form['ground']
            match_date = request.form['match_date']
            match_time = request.form['match_time']
            tournament_id = request.form.get('tournament')
            tournament_id = int(tournament_id) if tournament_id else None

            team1_xi = request.form.getlist('team1_xi')
            team2_xi = request.form.getlist('team2_xi')
            single_batting = 1 if 'single_batting' in request.form else 0

            cursor.execute("""
                INSERT INTO matches (tournament_id, team1_id, team2_id, match_format, overs_limit, ground, match_date, match_time, status, single_batting)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', ?)
            """, (tournament_id, team1_id, team2_id, match_format, overs_limit, ground, match_date, match_time, single_batting))
            match_id = cursor.lastrowid

            # Insert playing XI rosters
            inserted_players = set()
            for order, p_id in enumerate(team1_xi):
                key = (team1_id, int(p_id))
                if key not in inserted_players:
                    cursor.execute("INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)",
                                   (match_id, team1_id, p_id, order + 1))
                    inserted_players.add(key)
            for order, p_id in enumerate(team2_xi):
                key = (team2_id, int(p_id))
                if key not in inserted_players:
                    cursor.execute("INSERT INTO match_players (match_id, team_id, player_id, batting_order) VALUES (?, ?, ?, ?)",
                                   (match_id, team2_id, p_id, order + 1))
                    inserted_players.add(key)

            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if request.method == 'POST':

        try:
            from firestore_scoring import is_firestore_enabled, _get_db
            if is_firestore_enabled():
                db = _get_db()
                doc = {
                    "id": match_id,
                    "tournament_id": tournament_id,
                    "team1_id": team1_id,
                    "team2_id": team2_id,
                    "match_format": match_format,
                    "overs_limit": overs_limit,
                    "ground": ground,
                    "match_date": match_date,
                    "match_time": match_time,
                    "status": "scheduled",
                    "single_batting": single_batting,
                    "toss_winner_id": None,
                    "toss_decision": None,
                    "winner_id": None,
                    "result_margin": None,
                    "current_innings_id": None,
                    "is_super_over": 0
                }
                db.collection("matches").document(str(match_id)).set(doc)
                for order, p_id in enumerate(team1_xi, start=1):
                    key = f"{match_id}_{team1_id}_{p_id}"
                    db.collection("match_players").document(key).set({
                        "match_id": match_id,
                        "team_id": team1_id,
                        "player_id": int(p_id),
                        "batting_order": order
                    })
                for order, p_id in enumerate(team2_xi, start=1):
                    key = f"{match_id}_{team2_id}_{p_id}"
                    db.collection("match_players").document(key).set({
                        "match_id": match_id,
                        "team_id": team2_id,
                        "player_id": int(p_id),
                        "batting_order": order
                    })
        except Exception:
            pass

        return redirect(url_for('match_toss', match_id=match_id))

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM teams ORDER BY name ASC")
        teams = [dict(row) for row in cursor.fetchall()]
        cursor.execute("SELECT id, name FROM tournaments ORDER BY name ASC")
        tourneys = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()

    return render_template("match_create.html", teams=teams, tournaments=tourneys)

@app.route('/match/<int:match_id>/toss', methods=['GET', 'POST'])
def match_toss(match_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM matches WHERE id = ?", (match_id,))
        match_row = cursor.fetchone()
        if not match_row:
            return "Match not found", 404

        cursor.execute("SELECT name FROM teams WHERE id = ?", (match_row['team1_id'],))
        t1_name = cursor.fetchone()['name']
        cursor.execute("SELECT name FROM teams WHERE id = ?", (match_row['team2_id'],))
        t2_name = cursor.fetchone()['name']

        if request.method == 'POST':
            toss_winner_id = int(request.form['toss_winner'])
            toss_decision = request.form['toss_decision']

            try:
                from firestore_scoring import is_firestore_enabled, firestore_set_toss
                if is_firestore_enabled():
                    firestore_set_toss(match_id, toss_winner_id, toss_decision)
            except Exception:
                pass

            cursor.execute("""
                UPDATE matches
                SET toss_winner_id = ?, toss_decision = ?, status = 'toss_done'
                WHERE id = ?
            """, (toss_winner_id, toss_decision, match_id))
            conn.commit()
            return redirect(url_for('match_setup_crease', match_id=match_id))

        return render_template(
            "match_toss.html",
            match=dict(match_row),
            t1_id=match_row['team1_id'],
            t1_name=t1_name,
            t2_id=match_row['team2_id'],
            t2_name=t2_name
        )
    finally:
        conn.close()

@app.route('/match/<int:match_id>/setup_crease', methods=['GET', 'POST'])
def match_setup_crease(match_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # Load match to identify batting team and lists of players
        cursor.execute("SELECT * FROM matches WHERE id = ?", (match_id,))
        match_row = cursor.fetchone()
        if not match_row:
            return "Match not found", 404

        t1, t2 = match_row['team1_id'], match_row['team2_id']
        toss_winner = match_row['toss_winner_id']
        decision = match_row['toss_decision']

        # Determine batting/bowling teams for Innings 1
        # If Team A wins toss and decides to bat -> Team A bats, Team B bowls
        # If Team A wins toss and decides to bowl -> Team B bats, Team A bowls
        if toss_winner == t1:
            bat_team = t1 if decision == 'bat' else t2
            bowl_team = t2 if decision == 'bat' else t1
        else:
            bat_team = t2 if decision == 'bat' else t1
            bowl_team = t1 if decision == 'bat' else t2

        # Get player squad lists
        cursor.execute("""
            SELECT mp.player_id, p.name
            FROM match_players mp
            JOIN players p ON mp.player_id = p.id
            WHERE mp.match_id = ? AND mp.team_id = ?
        """, (match_id, bat_team))
        batters = [dict(row) for row in cursor.fetchall()]

        cursor.execute("""
            SELECT mp.player_id, p.name
            FROM match_players mp
            JOIN players p ON mp.player_id = p.id
            WHERE mp.match_id = ? AND mp.team_id = ?
        """, (match_id, bowl_team))
        bowlers = [dict(row) for row in cursor.fetchall()]

        if request.method == 'POST':
            striker_id = int(request.form['striker'])
            non_striker_id = int(request.form['non_striker'])
            bowler_id = int(request.form['bowler'])

            # Create Innings 1 row
            cursor.execute("""
                INSERT INTO innings (match_id, innings_number, batting_team_id, bowling_team_id, status)
                VALUES (?, 1, ?, ?, 'ongoing')
            """, (match_id, bat_team, bowl_team))
            innings_id = cursor.lastrowid

            # Update match status to live and current innings ID
            cursor.execute("UPDATE matches SET status = 'live', current_innings_id = ? WHERE id = ?", (innings_id, match_id))
            conn.commit()

            # Set starting crease for the first innings
            cursor.execute("""
                UPDATE innings
                SET current_striker_id = ?, current_non_striker_id = ?, current_bowler_id = ?
                WHERE id = ?
            """, (striker_id, non_striker_id, bowler_id, innings_id))

            conn.commit()
    finally:
        conn.close()

    if request.method == 'POST':
        try:
            from firestore_scoring import is_firestore_enabled, _get_db
            if is_firestore_enabled():
                db = _get_db()
                inn_data = {
                    "id": innings_id,
                    "match_id": int(match_id),
                    "innings_number": 1,
                    "batting_team_id": int(bat_team),
                    "bowling_team_id": int(bowl_team),
                    "status": "ongoing",
                    "total_runs": 0,
                    "total_wickets": 0,
                    "balls_bowled": 0,
                    "wides": 0,
                    "noballs": 0,
                    "byes": 0,
                    "legbyes": 0,
                    "current_striker_id": int(striker_id),
                    "current_non_striker_id": int(non_striker_id),
                    "current_bowler_id": int(bowler_id)
                }
                db.collection("innings").document(str(innings_id)).set(inn_data)
                db.collection("matches").document(str(match_id)).update({
                    "status": "live",
                    "current_innings_id": innings_id
                })
        except Exception:
            pass

        return redirect(url_for('match_scoring_console', match_id=match_id))

    return render_template("match_setup_crease.html", match_id=match_id, batters=batters, bowlers=bowlers)

@app.route('/match/<int:match_id>/score')
def match_scoring_console(match_id):
    # dedicated scoring console
    try:
        from firestore_scoring import is_firestore_enabled, _get_db
        if is_firestore_enabled():
            db = _get_db()
            doc = db.collection("matches").document(str(match_id)).get()
            if not doc.exists:
                return "Match not found", 404
            row = doc.to_dict() or {}
            if row.get('status') == 'completed':
                return redirect(url_for('match_view', match_id=match_id))
            return render_template("scoring.html", match_id=match_id, innings_id=row.get('current_innings_id'))
    except Exception:
        pass

    # Fetch match details
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT status, current_innings_id FROM matches WHERE id = ?", (match_id,))
        row = cursor.fetchone()
    finally:
        conn.close()

    if not row:
        return "Match not found", 404
    if row['status'] == 'completed':
        return redirect(url_for('match_view', match_id=match_id))

    return render_template("scoring.html", match_id=match_id, innings_id=row['current_innings_id'])

@app.route('/match/<int:match_id>')
def match_view(match_id):
    # Public live scorecard viewer
    return render_template("match_view.html", match_id=match_id)


# --- SSE AND API ENDPOINTS ---

@app.route('/api/match/<int:match_id>/live_stream')
def live_stream(match_id):
    def event_stream():
        q = subscribe_to_match(match_id)
        # Send initial state
        state = get_match_json_state(match_id)
        if state:
            yield f"data: {json.dumps(state)}\n\n"

        try:
            while True:
                # Wait for notifications
                try:
                    updated = q.get(timeout=20.0)
                    if updated:
                        state = get_match_json_state(match_id)
                        if state:
                            yield f"data: {json.dumps(state)}\n\n"
                except queue.Empty:
                    # Heartbeat to keep connection alive
                    yield ": ping\n\n"
        except GeneratorExit:
            pass
        finally:
            unsubscribe_from_match(match_id, q)

    return Response(event_stream(), mimetype="text/event-stream")

@app.route('/api/match/<int:match_id>/state')
def api_match_state(match_id):
    include_awards = request.args.get('include_awards', '').strip().lower() in ('1', 'true', 'yes')
    state = get_match_json_state(match_id, include_awards=include_awards)
    if not state:
        return jsonify({"error": "Match not found"}), 404
    return jsonify(state)


@app.route('/api/match/<int:match_id>/awards')
def api_match_awards(match_id):
    conn = get_db_connection()
    try:
        match_state = database.load_match_state(match_id, conn=conn)
        if not match_state:
            return jsonify({"error": "Match not found"}), 404

        cur = conn.cursor()
        cur.execute("SELECT player_id, team_id FROM match_players WHERE match_id = ?", (match_id,))
        player_teams = {r['player_id']: r['team_id'] for r in cur.fetchall()}

        if match_state.status == 'completed':
            awards_data = database.get_cached_match_awards(
                match_id,
                match_state=match_state,
                conn=conn,
                player_teams=player_teams,
            )
            provisional = False
        else:
            from awards import calculate_awards
            awards_data = calculate_awards(match_state, conn=conn, player_teams=player_teams)
            provisional = True

        return jsonify({
            "match_id": match_id,
            "status": match_state.status,
            "provisional": provisional,
            "awards": awards_data,
        })
    finally:
        try:
            conn.close()
        except Exception:
            pass

@app.route('/api/match/<int:match_id>/delivery', methods=['POST'])
def api_add_delivery(match_id):
    req = request.get_json()
    innings_id = req['innings_id']

    # Save the delivery details to database
    try:
        save_delivery(innings_id, req)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400

    notify_match_update(match_id)
    return jsonify({"success": True})

@app.route('/api/match/<int:match_id>/undo', methods=['POST'])
def api_undo_delivery(match_id):
    req = request.get_json()
    innings_id = req['innings_id']

    delete_last_delivery(innings_id)

    notify_match_update(match_id)
    return jsonify({"success": True})

@app.route('/api/match/<int:match_id>/change_bowler', methods=['POST'])
def api_change_bowler(match_id):
    req = request.get_json()
    innings_id = req['innings_id']
    bowler_id = req['bowler_id']

    # 1. Update Firestore if enabled
    try:
        from firestore_scoring import is_firestore_enabled, firestore_change_bowler
        if is_firestore_enabled():
            firestore_change_bowler(match_id, innings_id, bowler_id)
    except Exception as e:
        print(f"Notice updating Firestore bowler: {e}")
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass

    # 2. Always update local database for guaranteed consistency
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE innings SET current_bowler_id = ? WHERE id = ?", (bowler_id, innings_id))
        conn.commit()
    except Exception as e:
        print(f"Notice updating local DB bowler: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    notify_match_update(match_id)
    return jsonify({"success": True})

@app.route('/api/match/<int:match_id>/change_batsman', methods=['POST'])
def api_change_batsman(match_id):
    req = request.get_json()
    innings_id = req['innings_id']
    striker_id = req.get('striker_id')
    non_striker_id = req.get('non_striker_id')

    # 1. Update Firestore if enabled
    try:
        from firestore_scoring import is_firestore_enabled, firestore_change_batsman
        if is_firestore_enabled():
            firestore_change_batsman(match_id, innings_id, striker_id, non_striker_id)
    except Exception as e:
        print(f"Notice updating Firestore batsman: {e}")
        try:
            from firestore_scoring import handle_firestore_error
            handle_firestore_error(e)
        except Exception:
            pass

    # 2. Always update local database for guaranteed consistency
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        if striker_id:
            cursor.execute("UPDATE innings SET current_striker_id = ? WHERE id = ?", (striker_id, innings_id))
        if non_striker_id:
            cursor.execute("UPDATE innings SET current_non_striker_id = ? WHERE id = ?", (non_striker_id, innings_id))
        conn.commit()
    except Exception as e:
        print(f"Notice updating local DB batsman: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    notify_match_update(match_id)
    return jsonify({"success": True})

@app.route('/api/match/<int:match_id>/start_second_innings', methods=['POST'])
def api_start_second_innings(match_id):
    req = request.get_json()
    striker_id = req['striker_id']
    non_striker_id = req['non_striker_id']
    bowler_id = req['bowler_id']

    try:
        from firestore_scoring import is_firestore_enabled, firestore_start_second_innings
        if is_firestore_enabled():
            innings_id = firestore_start_second_innings(match_id, striker_id, non_striker_id, bowler_id)
            notify_match_update(match_id)
            return jsonify({"success": True, "innings_id": innings_id})
    except Exception:
        pass

    # Get match details to identify team IDs
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM matches WHERE id = ?", (match_id,))
        cursor.fetchone()

        # Innings 1 was batted by:
        cursor.execute("SELECT batting_team_id, bowling_team_id FROM innings WHERE match_id = ? AND innings_number = 1", (match_id,))
        inn1_row = cursor.fetchone()

        # Innings 2 batting team is Innings 1 bowling team
        bat_team = inn1_row['bowling_team_id']
        bowl_team = inn1_row['batting_team_id']

        # Create Innings 2 row
        cursor.execute("""
            INSERT INTO innings (match_id, innings_number, batting_team_id, bowling_team_id, status, current_striker_id, current_non_striker_id, current_bowler_id)
            VALUES (?, 2, ?, ?, 'ongoing', ?, ?, ?)
        """, (match_id, bat_team, bowl_team, striker_id, non_striker_id, bowler_id))
        innings_id = cursor.lastrowid

        cursor.execute("UPDATE matches SET current_innings_id = ? WHERE id = ?", (innings_id, match_id))
        database.invalidate_match_state_cache(match_id)
        rebuild_and_cache_match_state(match_id, conn=conn, force_full_replay=True)
        conn.commit()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    notify_match_update(match_id)
    return jsonify({"success": True, "innings_id": innings_id})

@app.route('/api/match/<int:match_id>/substitute_player', methods=['POST'])
def api_substitute_player(match_id):
    req = request.get_json()
    outgoing_id = int(req['outgoing_id'])
    incoming_id = int(req['incoming_id'])
    team_id = int(req['team_id'])

    try:
        from firestore_scoring import is_firestore_enabled, firestore_substitute_player
        if is_firestore_enabled():
            ms = database.load_match_state(match_id)
            curr_inn = ms.get_current_innings() if ms else None
            innings_id = curr_inn.innings_id if curr_inn else 0
            firestore_substitute_player(match_id, innings_id, outgoing_id, incoming_id, team_id)
            notify_match_update(match_id)
            return jsonify({"success": True})
    except Exception:
        pass

    conn = get_db_connection()
    try:
        cursor = conn.cursor()

        # 1. Update match_players table
        cursor.execute("""
            UPDATE match_players
            SET player_id = ?
            WHERE match_id = ? AND team_id = ? AND player_id = ?
        """, (incoming_id, match_id, team_id, outgoing_id))

        # 2. Log substitution in substitutions table
        cursor.execute("SELECT current_innings_id FROM matches WHERE id = ?", (match_id,))
        curr_inn_row = cursor.fetchone()
        innings_id = curr_inn_row['current_innings_id'] if curr_inn_row else 0

        cursor.execute("""
            INSERT INTO substitutions (match_id, innings_id, outgoing_id, incoming_id)
            VALUES (?, ?, ?, ?)
        """, (match_id, innings_id, outgoing_id, incoming_id))

        # 3. If the outgoing player was active at the crease (striker, non-striker, bowler),
        # we should also update the innings crease cache!
        if innings_id:
            cursor.execute("SELECT current_striker_id, current_non_striker_id, current_bowler_id FROM innings WHERE id = ?", (innings_id,))
            inn_row = cursor.fetchone()
            if inn_row:
                if inn_row['current_striker_id'] == outgoing_id:
                    cursor.execute("UPDATE innings SET current_striker_id = ? WHERE id = ?", (incoming_id, innings_id))
                if inn_row['current_non_striker_id'] == outgoing_id:
                    cursor.execute("UPDATE innings SET current_non_striker_id = ? WHERE id = ?", (incoming_id, innings_id))
                if inn_row['current_bowler_id'] == outgoing_id:
                    cursor.execute("UPDATE innings SET current_bowler_id = ? WHERE id = ?", (incoming_id, innings_id))

        database.invalidate_match_state_cache(match_id)
        database.rebuild_and_cache_match_state(match_id, conn=conn, force_full_replay=True)
        conn.commit()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    notify_match_update(match_id)
    return jsonify({"success": True})

@app.route('/api/team/<int:team_id>/players')
def api_team_players(team_id):
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT p.id, p.name
            FROM team_players tp
            JOIN players p ON tp.player_id = p.id
            WHERE tp.team_id = ?
            ORDER BY p.name ASC
        """, (team_id,))
        players = [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()
    return jsonify(players)

@app.route('/api/player/<int:player_id>/profile')
def api_player_profile(player_id):
    profile = database.get_player_profile(player_id)
    if not profile:
        return jsonify({"success": False, "error": "Player not found"}), 404
    return jsonify(profile)


@app.route('/api/match/<int:match_id>/end_match', methods=['POST'])
def api_end_match(match_id):
    req = request.get_json() or {}
    outcome_type = req.get('outcome_type', 'completed')
    custom_winner_id = req.get('winner_id')
    custom_margin = req.get('result_margin', '').strip()

    try:
        from firestore_scoring import is_firestore_enabled, firestore_end_match
        if is_firestore_enabled():
            res = firestore_end_match(match_id, outcome_type, custom_winner_id, custom_margin)
            notify_match_update(match_id)
            return jsonify(res)
    except Exception:
        pass

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM matches WHERE id = ?", (match_id,))
        match_row = cursor.fetchone()
        if not match_row:
            return jsonify({"error": "Match not found"}), 404

        # Load match state using the same connection
        match_state = database.load_match_state(match_id, conn=conn)
        winner_id = match_state.winner_id if match_state else None
        result_margin = match_state.result_margin if match_state else "Match completed"
        status = "completed"

        if outcome_type == 'abandoned':
            status = 'abandoned'
            winner_id = None
            result_margin = custom_margin or "Match abandoned (No result)"
        elif outcome_type == 'tied':
            status = 'completed'
            winner_id = None
            result_margin = custom_margin or "Match tied"
        elif outcome_type == 'custom':
            status = 'completed'
            if custom_winner_id is not None:
                if str(custom_winner_id).strip().lower() in ('none', ''):
                    winner_id = None
                else:
                    winner_id = int(custom_winner_id)
            result_margin = custom_margin or result_margin
        else:
            # Default auto completion
            status = 'completed'
            cursor.execute("SELECT batting_team_id, bowling_team_id, total_runs FROM innings WHERE match_id = ? ORDER BY innings_number ASC", (match_id,))
            inns = cursor.fetchall()
            if len(inns) >= 2:
                t1_runs = inns[0]['total_runs']
                t2_runs = inns[1]['total_runs']
                if t1_runs > t2_runs:
                    winner_id = inns[0]['batting_team_id']
                    result_margin = f"Won by {t1_runs - t2_runs} runs"
                elif t2_runs > t1_runs:
                    winner_id = inns[1]['batting_team_id']
                    result_margin = "Won by wickets"
                else:
                    winner_id = None
                    result_margin = "Match tied"
            elif len(inns) == 1:
                winner_id = inns[0]['batting_team_id']
                result_margin = f"Completed (1st Inn: {inns[0]['total_runs']})"

        # Update match and innings status
        cursor.execute("""
            UPDATE matches
            SET status = ?, winner_id = ?, result_margin = ?
            WHERE id = ?
        """, (status, winner_id, result_margin, match_id))

        cursor.execute("""
            UPDATE innings
            SET status = 'completed'
            WHERE match_id = ? AND status = 'ongoing'
        """, (match_id,))

        database.invalidate_match_state_cache(match_id)
        database.rebuild_and_cache_match_state(match_id, conn=conn, force_full_replay=True)
        conn.commit()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    # Finalize cached match awards and refresh rankings cache on match completion
    try:
        database.invalidate_match_awards_cache(match_id)
        if status == 'completed':
            database.get_cached_match_awards(match_id, force_refresh=True)
            database.refresh_player_rankings()
        else:
            database.invalidate_rankings_cache()
    except Exception as cache_err:
        print(f"Notice refreshing post-match caches: {cache_err}")

    notify_match_update(match_id)

    return jsonify({
        "success": True,
        "match_id": match_id,
        "status": status,
        "winner_id": winner_id,
        "result_margin": result_margin
    })


# --- DYNAMIC INNINGS CREASE HYDRATION IN LOAD STATE ---
# We override load_match_state in database.py to read the active crease values
# from the innings cache if no deliveries have been bowled yet!
# This is a critical glue step so that the crease players are known before the first delivery.

original_load_match_state = database.load_match_state

def custom_load_match_state(match_id, is_rebuilding=False, conn=None, force_full_replay=False):
    if conn is not None or force_full_replay:
        match_state = original_load_match_state(
            match_id,
            is_rebuilding,
            conn=conn,
            force_full_replay=force_full_replay,
        )
    else:
        match_state = original_load_match_state(match_id, is_rebuilding)
    if not match_state or is_rebuilding:
        return match_state

    try:
        from firestore_scoring import is_firestore_enabled
        if is_firestore_enabled():
            return match_state
    except Exception:
        pass

    close_conn = False
    if conn is None:
        conn = get_db_connection()
        close_conn = True

    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, current_striker_id, current_non_striker_id, current_bowler_id "
            "FROM innings WHERE match_id = ?",
            (match_id,),
        )
        inn_rows = {r['id']: r for r in cursor.fetchall()}

        # Sync active crease from database cache
        for inn in match_state.innings:
            row = inn_rows.get(inn.innings_id)
            if row:
                # Overwrite crease batsmen with cache values (which handles manual swaps and wicket selections)
                inn.striker_id = row['current_striker_id']
                inn.non_striker_id = row['current_non_striker_id']

                if row['current_bowler_id'] is not None:
                    # Find the bowler who bowled the last delivery in this innings
                    last_bowler_id = None
                    if inn.deliveries:
                        last_bowler_id = inn.deliveries[-1].get('bowler_id')

                    # If an over just completed, only restore if the database has a newly selected bowler
                    if inn.balls_bowled > 0 and inn.balls_bowled % 6 == 0:
                        if row['current_bowler_id'] != last_bowler_id:
                            inn.bowler_id = row['current_bowler_id']
                    else:
                        inn.bowler_id = row['current_bowler_id']
        return match_state
    finally:
        if close_conn and conn is not None:
            try:
                conn.close()
            except Exception:
                pass

# Inject custom loader into database module
database.load_match_state = custom_load_match_state


if __name__ == '__main__':
    import os
    # Initialize DB on start
    database.init_db()
    database.seed_db()

    port = int(os.environ.get('PORT', 5000))
    debug_mode = os.environ.get('FLASK_DEBUG', 'False').lower() in ('true', '1', 't')
    use_https = os.environ.get('CRICSCORER_HTTPS', '0').strip().lower() in ('1', 'true', 'yes')
    run_kwargs = {"debug": debug_mode, "host": "0.0.0.0", "port": port}
    if use_https:
        from camera_drs.certs import ensure_local_tls_cert, get_local_ipv4_addresses, serve_local_https
        cert_file, key_file = ensure_local_tls_cert()
        print(f"HTTPS enabled for Android Camera Scoring on IPs: {get_local_ipv4_addresses()} (port {port})")
        serve_local_https(app, "0.0.0.0", port, cert_file, key_file)
    else:
        app.run(**run_kwargs)
