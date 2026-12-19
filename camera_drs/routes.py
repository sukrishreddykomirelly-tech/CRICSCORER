"""Flask routes for the single-phone Camera Scoring + DRS Replay system."""

from flask import Blueprint, redirect, render_template, url_for

import database

camera_drs_bp = Blueprint(
    "camera_drs",
    __name__,
    template_folder="templates",
    static_folder="static",
    static_url_path="/camera_drs/static",
)


@camera_drs_bp.route("/match/<int:match_id>/camera_scoring")
def camera_scoring_page(match_id: int):
    """Render the dedicated full-screen landscape camera scoring + DRS interface."""
    try:
        from firestore_scoring import is_firestore_enabled, _get_db

        if is_firestore_enabled():
            db = _get_db()
            doc = db.collection("matches").document(str(match_id)).get()
            if not doc.exists:
                return "Match not found", 404
            row = doc.to_dict() or {}
            if row.get("status") == "completed":
                return redirect(url_for("match_view", match_id=match_id))
            return render_template(
                "camera_scoring.html",
                match_id=match_id,
                innings_id=row.get("current_innings_id") or 0,
            )
    except Exception:
        pass

    conn = database.get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT status, current_innings_id FROM matches WHERE id = ?",
            (match_id,),
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if not row:
        return "Match not found", 404
    if row["status"] == "completed":
        return redirect(url_for("match_view", match_id=match_id))

    return render_template(
        "camera_scoring.html",
        match_id=match_id,
        innings_id=row["current_innings_id"] or 0,
    )
