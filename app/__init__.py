import os
import secrets
from datetime import datetime, timezone

from flask import Flask, redirect, request, session, url_for
from sqlalchemy import inspect, text

from .models import Setting, db


def _database_url():
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        os.makedirs("instance", exist_ok=True)
        return "sqlite:///" + os.path.abspath("instance/inventory.db")
    # Tolerate the forms Neon's console offers for copying: psql 'postgresql://...'
    # and quoted strings.
    if url.startswith("psql "):
        url = url[5:].strip()
    url = url.strip("'\"")
    scheme = url.split("://", 1)[0].lower() if "://" in url else ""
    # Hosts hand out postgres:// URLs; SQLAlchemy needs the driver named.
    if scheme in ("postgres", "postgresql"):
        return "postgresql+psycopg://" + url.split("://", 1)[1]
    if scheme.startswith(("postgresql+", "sqlite")):
        return url
    # Never echo the value: it may contain a password.
    raise RuntimeError(
        f"DATABASE_URL must be a Postgres connection string starting with postgresql://, "
        f"but it starts with '{scheme or url[:12]}'. In Neon, open the project's Connect "
        "dialog and copy the connection string (postgresql://...@...neon.tech/neondb?sslmode=require), "
        "not a web or API address."
    )


def _upgrade_schema():
    """Bring a database created by an older version up to date."""
    insp = inspect(db.engine)
    item_cols = {c["name"] for c in insp.get_columns("item")}
    line_cols = {c["name"] for c in insp.get_columns("order_line")}
    set_cols = {c["name"] for c in insp.get_columns("option_set")}
    set_part_cols = {c["name"] for c in insp.get_columns("option_set_part")}
    # Choice lists ("A | B | C") can outgrow 255 characters.
    widen = []
    if db.engine.dialect.name == "postgresql":
        for table in ("option_set", "option_set_swap"):
            col = next(c for c in insp.get_columns(table) if c["name"] == "option_value")
            if getattr(col["type"], "length", None):
                widen.append(table)
    with db.engine.begin() as conn:
        for table in widen:
            conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN option_value TYPE TEXT"))
        if "variant_options" not in item_cols:
            conn.execute(text("ALTER TABLE item ADD COLUMN variant_options JSON"))
        for col in ("box_length", "box_width", "box_height"):
            if col not in item_cols:
                conn.execute(text(f"ALTER TABLE item ADD COLUMN {col} FLOAT"))
        if "bag" not in set_part_cols:
            conn.execute(text("ALTER TABLE option_set_part ADD COLUMN bag VARCHAR(80)"))
        if "is_default" not in set_cols:
            conn.execute(text("ALTER TABLE option_set ADD COLUMN is_default BOOLEAN NOT NULL DEFAULT FALSE"))
        if "stocked" not in item_cols:
            conn.execute(text("ALTER TABLE item ADD COLUMN stocked BOOLEAN"))
        if "stock_source_id" not in item_cols:
            conn.execute(text("ALTER TABLE item ADD COLUMN stock_source_id INTEGER REFERENCES item(id)"))
        if "option_match" not in line_cols:
            conn.execute(text("ALTER TABLE order_line ADD COLUMN option_match VARCHAR(500)"))
    if "option_rule" in insp.get_table_names():
        _migrate_option_rules()


def _migrate_option_rules():
    """Old 'option parts' were one part per rule; group rules with the same
    product, option and choice into one sub-variation. The old table is kept,
    renamed to option_rule_backup, so nothing is lost."""
    from .models import Item, OptionSet, OptionSetPart

    rows = db.session.execute(
        text("SELECT product_id, option_name, option_value, component_id, quantity FROM option_rule ORDER BY id")
    ).all()
    sets = {}
    for product_id, name, value, component_id, qty in rows:
        product = db.session.get(Item, product_id)
        if product is None or db.session.get(Item, component_id) is None:
            continue
        root = product.stock_root  # linked items share one set of sub-variations
        key = (root.id, name.strip().lower(), value.strip().lower())
        if key not in sets:
            existing = next(
                (s for s in root.option_sets
                 if (s.option_name.strip().lower(), s.option_value.strip().lower()) == key[1:]),
                None,
            )
            sets[key] = existing or OptionSet(product=root, option_name=name.strip(), option_value=value.strip())
            db.session.add(sets[key])
        option_set = sets[key]
        part = next((p for p in option_set.parts if p.component_id == component_id), None)
        if part:
            part.quantity += qty
        else:
            option_set.parts.append(OptionSetPart(component_id=component_id, quantity=qty))
    if "option_rule_backup" in inspect(db.engine).get_table_names():
        db.session.execute(text("DROP TABLE option_rule"))  # an earlier backup already exists
    else:
        db.session.execute(text("ALTER TABLE option_rule RENAME TO option_rule_backup"))
    db.session.commit()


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
