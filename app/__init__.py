import os
import secrets
from datetime import datetime, timezone

from flask import Flask, redirect, request, session, url_for
from sqlalchemy import inspect, text

from .models import Setting, db


def _database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        os.makedirs("instance", exist_ok=True)
        return "sqlite:///" + os.path.abspath("instance/inventory.db")
    # Hosts hand out postgres:// URLs; SQLAlchemy needs the driver named.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _upgrade_schema():
    """Add columns introduced after a database was first created."""
    existing = {c["name"] for c in inspect(db.engine).get_columns("item")}
    with db.engine.begin() as conn:
        if "stocked" not in existing:
            conn.execute(text("ALTER TABLE item ADD COLUMN stocked BOOLEAN"))
        if "stock_source_id" not in existing:
            conn.execute(text("ALTER TABLE item ADD COLUMN stock_source_id INTEGER REFERENCES item(id)"))


def create_app(test_config=None):
    app = Flask(__name__)
    env = os.environ.get
    app.config.update(
        SECRET_KEY=env("SECRET_KEY") or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=_database_url(),
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=env("APP_URL", "").startswith("https://"),
        APP_PASSWORD=env("APP_PASSWORD", ""),
        APP_URL=env("APP_URL", "").rstrip("/"),
        SHOPIFY_SHOP=env("SHOPIFY_SHOP", ""),
        SHOPIFY_API_VERSION=env("SHOPIFY_API_VERSION", "2026-10"),
        SHOPIFY_ADMIN_TOKEN=env("SHOPIFY_ADMIN_TOKEN", ""),
        SHOPIFY_CLIENT_ID=env("SHOPIFY_CLIENT_ID", ""),
        SHOPIFY_CLIENT_SECRET=env("SHOPIFY_CLIENT_SECRET", ""),
        # Secret used to sign webhooks; defaults to the app's client secret.
        SHOPIFY_WEBHOOK_SECRET=env("SHOPIFY_WEBHOOK_SECRET") or env("SHOPIFY_CLIENT_SECRET", ""),
        SHOPIFY_LOCATION_ID=env("SHOPIFY_LOCATION_ID", ""),
        # Push counts back to Shopify after builds, receipts and adjustments.
        SHOPIFY_PUSH_STOCK=env("SHOPIFY_PUSH_STOCK", "true").lower() in ("1", "true", "yes"),
    )
    if test_config:
        app.config.update(test_config)

    db.init_app(app)
    with app.app_context():
        db.create_all()
        _upgrade_schema()
        # Orders placed before tracking started are already reflected in the
        # starting counts, so order sync never looks further back than this.
        if Setting.get("tracking_started_at") is None:
            Setting.put("tracking_started_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            db.session.commit()

    from .views import bp as views_bp
    from .webhooks import bp as webhooks_bp

    app.register_blueprint(views_bp)
    app.register_blueprint(webhooks_bp)

    @app.before_request
    def require_login():
        if not app.config["APP_PASSWORD"]:
            return None
        if request.endpoint in ("views.login", "views.healthz", "static") or (
            request.blueprint == "webhooks"
        ):
            return None
        if not session.get("logged_in"):
            return redirect(url_for("views.login", next=request.full_path))
        return None

    @app.template_filter("money")
    def money(value):
        return "" if value is None else f"${value:,.2f}"

    @app.template_filter("when")
    def when(value):
        return value.strftime("%b %d, %Y %I:%M %p UTC") if value else ""

    return app
