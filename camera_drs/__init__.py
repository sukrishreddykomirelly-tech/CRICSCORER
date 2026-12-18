"""Single-phone Camera Scoring + DRS Replay module for CricScorer."""

from flask import Flask

from camera_drs.routes import camera_drs_bp


def init_camera_drs(app: Flask) -> None:
    """Register the camera_drs blueprint on the existing Flask application."""
    if "camera_drs" not in app.blueprints:
        app.register_blueprint(camera_drs_bp)
