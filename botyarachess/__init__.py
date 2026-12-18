"""botyarachess — offline-first chess web application.

Flask + python-chess backend with SocketIO-powered online play,
LLM-driven AI opponents and a fully local (no-CDN) frontend.
"""
from __future__ import annotations

from flask import Flask, render_template
from flask_login import current_user

from .config import Config
from .extensions import csrf, db, login_manager, socketio
from .localization.strings import locale_for


def _ensure_schema() -> None:
    """Create new databases and add the small additive migrations we need.

    The project intentionally uses SQLite without an external migration
    framework. ``create_all`` does not alter existing tables, so add columns
    introduced after the first release explicitly and idempotently.
    """
    db.create_all()
    if db.engine.dialect.name != "sqlite":
        return
    additions = (
        ("games", "ai_chat_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
        ("chat_messages", "user_id", "INTEGER"),
    )
    with db.engine.begin() as connection:
        for table, column, definition in additions:
            columns = {
                row[1]
                for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")
            }
            if column not in columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                )


def create_app(config_object: type[Config] = Config) -> Flask:
    app = Flask(__name__, static_folder="../static", template_folder="../templates")
    app.config.from_object(config_object)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
    socketio.init_app(app)

    from .models import User

    @login_manager.user_loader
    def load_user(user_id: str):
        return db.session.get(User, int(user_id))

    # ---------------------------------------------------------------- routes
    from .routes import api, auth, main, play

    app.register_blueprint(auth.auth_bp)
    app.register_blueprint(main.main_bp)
    app.register_blueprint(play.play_bp)
    app.register_blueprint(api.api_bp)

    # ------------------------------------------------------- template globals
    @app.context_processor
    def inject_globals():
        user = current_user if current_user.is_authenticated else None
        return {
            "current_theme": user.theme if user else None,
            "current_locale": locale_for(user),
            "current_username": user.username if user else None,
        }

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("errors/404.html"), 404

    @app.errorhandler(403)
    def forbidden(_error):
        return render_template("errors/403.html"), 403

    with app.app_context():
        _ensure_schema()

    from .games.events import start_flag_watcher
    start_flag_watcher(app)

    return app
