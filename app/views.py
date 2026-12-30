import hmac
from datetime import datetime, timedelta, timezone
from itertools import zip_longest

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import BigInteger, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from . import inventory, packages
from .models import (
    BomLine,
    Brand,
    Item,
    Movement,
    OptionSet,
    OptionSetPart,
    OptionSetSwap,
    OrderLine,
    join_choices,
    option_label,
    split_choices,
    ProcessedOrder,
    Setting,
    ShippedPackage,
    db,
)
from .shopify import ShopifyClient, ShopifyError

bp = Blueprint("views", __name__)


# ---- helpers ----------------------------------------------------------------


def _order_number():
    """Shopify's order id as a number. It goes up with each new order, so it
    sorts orders by when they were placed (not when the app recorded them)."""
    return cast(ProcessedOrder.shopify_order_id, BigInteger)


def _newest_first():
    return _order_number().desc(), ProcessedOrder.id.desc()


def _int(value, default=0):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _float_or_none(value):
    try:
        return float(str(value).strip().lstrip("$"))
    except (TypeError, ValueError):
        return None


def _positive_or_none(value):
    number = _float_or_none(value)
    return number if number and number > 0 else None


def _blank_to_none(value):
    value = (value or "").strip()
    return value or None


# ---- auth -------------------------------------------------------------------


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        expected = current_app.config["APP_PASSWORD"]
        if expected and hmac.compare_digest(request.form.get("password", ""), expected):
            session.permanent = True
            session["logged_in"] = True
            target = request.args.get("next", "")
            return redirect(target if target.startswith("/") and not target.startswith("//") else "/")
        flash("Wrong password.", "error")
    return render_template("login.html")


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("views.login"))


@bp.get("/healthz")
def healthz():
    return {"ok": True}


# ---- dashboard --------------------------------------------------------------


def _with_stock_details(stmt):
    """Load what stock figures need (brand, parts lists, sub-variations, linked
    items) in a few batched queries instead of one or more per item."""
    return stmt.options(
        selectinload(Item.brand),
        selectinload(Item.stock_source),
        selectinload(Item.sharers),
        selectinload(Item.components).selectinload(BomLine.component),
        selectinload(Item.option_sets).selectinload(OptionSet.parts).selectinload(OptionSetPart.component),
        selectinload(Item.option_sets).selectinload(OptionSet.swaps).selectinload(OptionSetSwap.replace_component),
        selectinload(Item.option_sets).selectinload(OptionSet.swaps).selectinload(OptionSetSwap.with_component),
    )


def _tracked_items_query():
    return _with_stock_details(select(Item).outerjoin(Brand).where(Item.tracked_clause()))


@bp.get("/")
def dashboard():
    items = db.session.scalars(_tracked_items_query()).all()
    low = sorted((i for i in items if i.low), key=lambda i: i.on_hand - i.reorder_point)
    negative = [i for i in items if i.on_hand < 0]
    # (product, sub-variation or None, parts to blame or None), one row per thing out of stock.
    sold_out = []
    for i in sorted(items, key=lambda i: i.name.lower()):
        if i.kind != "product" or i.stock_source_id:
            continue
        if i.has_sub_variations:
            for s in i.sub_variations_out:
                sold_out.append((i, s, s.limiting_parts))
        elif i.available <= 0:
            blame = [(l.component, l.quantity) for l in i.limiting_parts] if i.parts_based else None
            sold_out.append((i, None, blame))
    value = sum((i.unit_cost or 0) * max(i.on_hand, 0) for i in items if not i.stock_source_id)
    recent = db.session.scalars(
        select(Movement).order_by(Movement.id.desc()).limit(12)
    ).all()
    orders = db.session.scalars(
        select(ProcessedOrder).order_by(*_newest_first()).limit(8)
    ).all()
    tiles = {"product": [], "part": [], "supply": []}
    for i in sorted(items, key=lambda i: i.name.lower()):
        if i.archived or i.kind not in tiles:
            continue
        from_parts = i.has_sub_variations or i.parts_based
        n = i.available
        status = "out" if n < 0 or (from_parts and n == 0) else ("low" if i.low or i.stock_root.low else "ok")
        tiles[i.kind].append({
            "item": i, "n": n, "from_parts": from_parts, "status": status,
            "brand_id": i.brand_id or "none", "shared": i.stock_source_id is not None or bool(i.sharers),
            "search": " ".join(filter(None, [i.name, i.sku, i.brand.name if i.brand else "", i.location,
                                             i.dimensions_text])).lower(),
        })
    tile_brands = sorted({i.brand for i in items if i.brand}, key=lambda b: b.name.lower())
    return render_template(
        "dashboard.html",
        tiles=tiles,
        tile_brands=tile_brands,
        products=sum(1 for i in items if i.kind == "product"),
        parts=sum(1 for i in items if i.kind == "part"),
        low=low,
        negative=negative,
        sold_out=sold_out,
        value=value,
        recent=recent,
        orders=orders,
    )


# ---- items ------------------------------------------------------------------


@bp.get("/items")
def items():
    kind = request.args.get("kind", "")
    brand_id = request.args.get("brand", "")
    q = request.args.get("q", "").strip()
    show = request.args.get("show", "")
    stmt = select(Item).outerjoin(Brand).order_by(Brand.name.nulls_first(), Item.name)
    if show == "archived":
        stmt = stmt.where(Item.archived.is_(True))
    elif show == "all":
        stmt = stmt.where(Item.archived.is_(False))
    elif show == "dropship":
        stmt = stmt.where(Item.archived.is_(False), ~Item.tracked_clause())
    else:
        stmt = stmt.where(Item.tracked_clause())
    if kind in ("product", "part", "supply"):
        stmt = stmt.where(Item.kind == kind)
    if brand_id == "none":
        stmt = stmt.where(Item.brand_id.is_(None))
    elif brand_id:
        stmt = stmt.where(Item.brand_id == _int(brand_id))
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(Item.name).like(like), func.lower(Item.sku).like(like)))
    rows = db.session.scalars(_with_stock_details(stmt)).all()
    if show == "low":
        rows = [i for i in rows if i.low or i.on_hand < 0]
    brands = db.session.scalars(select(Brand).order_by(Brand.name)).all()
    return render_template(
        "items.html", items=rows, brands=brands, kind=kind, brand_id=brand_id, q=q, show=show
    )


def _fill_item(item, form):
    item.kind = form.get("kind") if form.get("kind") in ("part", "supply") else "product"
    item.name = form.get("name", "").strip()
    if item.kind == "supply":
        item.box_length, item.box_width, item.box_height = (
            _positive_or_none(form.get(f)) for f in ("box_length", "box_width", "box_height")
        )
    item.sku = _blank_to_none(form.get("sku"))
    item.brand_id = _int(form.get("brand_id"), None) or None
    item.reorder_point = max(0, _int(form.get("reorder_point")))
    item.unit_cost = _float_or_none(form.get("unit_cost"))
    item.location = _blank_to_none(form.get("location"))
    item.supplier = _blank_to_none(form.get("supplier"))
    item.notes = _blank_to_none(form.get("notes"))
    item.stocked = {"yes": True, "no": False}.get(form.get("stocked"))
    if item.kind == "product":
        item.stock_root.made_to_order = bool(form.get("made_to_order"))  # shared by the group
    elif not item.stock_source and not item.sharers:
        item.made_to_order = False
    variant = _blank_to_none(form.get("shopify_variant_id"))
    if variant != item.shopify_variant_id:
        item.shopify_variant_id = variant
        item.shopify_inventory_item_id = _blank_to_none(form.get("shopify_inventory_item_id"))


def _fill_bom(item, form):
    """Replace the (group's) parts list from the form's bom_component/bom_qty rows."""
    if "bom_present" not in form:
        return
    group_ids = {i.id for i in item.stock_group}
    if item.kind != "product" and len(group_ids) > 1:
        return  # a part's form has no parts list; leave its group's alone
    wanted = {}
    if item.kind == "product":
        for cid, qty in zip(form.getlist("bom_component"), form.getlist("bom_qty")):
            cid, qty = _int(cid, None), _int(qty, 0)
            if cid and qty > 0 and cid not in group_ids:
                wanted[cid] = wanted.get(cid, 0) + qty
    lines = item.stock_root.components
    for line in list(lines):
        if line.component_id in wanted:
            line.quantity = wanted.pop(line.component_id)
        else:
            lines.remove(line)
    for cid, qty in wanted.items():
        component = db.session.get(Item, cid)
        if component:
            lines.append(BomLine(component=component, quantity=qty))


def _form_context(item):
    others = [
        i
        for i in db.session.scalars(
            select(Item).where(Item.archived.is_(False)).order_by(Item.kind, Item.name)
        )
        if i.id != item.id
    ]
    return {
        "item": item,
        "brands": db.session.scalars(select(Brand).order_by(Brand.name)).all(),
        # Shipping supplies come off with shipping labels, so they're not parts.
        "part_choices": [i for i in others if not i.is_supply],
        "link_choices": others,
        "shared_with": [i for i in item.stock_group if i.id != item.id] if item.id else [],
    }


def _link_warning(item, form):
    """What saving the 'Shares stock with' list would throw away (see
    inventory.link_losses). Empty if nothing would be lost or it's confirmed."""
    if "share_present" not in form or form.get("confirm_link"):
        return []
    wanted = {i for i in (_int(v, None) for v in form.getlist("share_ids")) if i and i != item.id}
    current = {i.id for i in item.stock_group if i.id != item.id}
    new_ids = wanted - current
    if not new_ids:
        return []  # only unlinking: each item keeps a copy of the group's setup
    root = item.stock_root
    # Same as _apply_links: if the item holding the count is dropped, this item takes over.
    target = item if root.id != item.id and root.id not in wanted else root
    rows = db.session.scalars(select(Item).where(Item.id.in_(new_ids))).all()
    joining = sorted({i.stock_root for i in rows if i.stock_root.id != root.id}, key=lambda i: i.id)
    return inventory.link_losses(joining, target.name, item.sub_variations, item.parts_list)


def _confirm_link_page(losses, action):
    """Undo the unsaved changes and ask before linking. The form is re-sent as is."""
    db.session.rollback()
    fields = [(k, v) for k, v in request.form.items(multi=True) if k != "confirm_link"]
    return render_template("link_warning.html", losses=losses, action=action, fields=fields)


def _apply_links(item, form):
    """Handle the 'Shares stock with' list. Returns a message or None."""
    if "share_present" not in form:
        return None
    wanted = {i for i in (_int(v, None) for v in form.getlist("share_ids")) if i and i != item.id}
    current = {i.id for i in item.stock_group if i.id != item.id}
    if wanted == current:
        return None

    old_group = [i for i in item.stock_group if i.id != item.id]
    removed = [i for i in old_group if i.id not in wanted]
    root = item.stock_root
    if root.id != item.id and root.id not in wanted:
        # The item holding the shared count was removed. This item takes over the
        # count, and everything still wanted moves over to it; the removed items
        # stay together with the old holder.
        inventory.unlink_stock(item)
        root = item
        to_link_ids = wanted
    else:
        for other in removed:
            inventory.unlink_stock(other)
        to_link_ids = wanted - current

    to_link = db.session.scalars(select(Item).where(Item.id.in_(to_link_ids))).all()
    added = [i for i in to_link if i.id not in current]
    if to_link:
        # An item from another group brings that whole group (and its parts list) along.
        joining = {i if i in old_group else i.stock_root for i in to_link}
        inventory.link_stock(
            sorted(joining, key=lambda i: i.id), root, add_counts=form.get("share_add_counts") == "1"
        )

    parts = []
    if added:
        parts.append("Now sharing stock with " + ", ".join(i.name for i in added) + ".")
    if removed:
        parts.append(
            "Unlinked " + ", ".join(i.name for i in removed)
            + " (each keeps the shared count; recount if needed)."
        )
    return " ".join(parts) or None


@bp.route("/items/new", methods=["GET", "POST"])
def item_new():
    item = Item(kind=request.args.get("kind", "product"))
    if request.method == "POST":
        _fill_item(item, request.form)
        if not item.name:
            flash("Name is required.", "error")
            return render_template("item_form.html", **_form_context(item))
        db.session.add(item)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            flash("That SKU or Shopify variant is already used by another item.", "error")
            return render_template("item_form.html", **_form_context(item))
        _fill_bom(item, request.form)
        losses = _link_warning(item, request.form)
        if losses:
            return _confirm_link_page(losses, url_for("views.item_new"))
        start = _int(request.form.get("on_hand"))
        if start:
            inventory.change_stock(item, start, "count", note="Starting quantity")
        link_msg = _apply_links(item, request.form)
        db.session.commit()
        flash(f"Added {item.name}." + (f" {link_msg}" if link_msg else ""), "ok")
        if request.form.get("another"):
            return redirect(url_for("views.item_new", kind=item.kind))
        return redirect(url_for("views.item_detail", item_id=item.id))
    return render_template("item_form.html", **_form_context(item))


@bp.route("/items/<int:item_id>/edit", methods=["GET", "POST"])
def item_edit(item_id):
    item = db.get_or_404(Item, item_id)
    if request.method == "POST":
        _fill_item(item, request.form)
        if not item.name:
            db.session.rollback()
            flash("Name is required.", "error")
            return redirect(url_for("views.item_edit", item_id=item_id))
        try:
            _fill_bom(item, request.form)
            losses = _link_warning(item, request.form)
            if losses:
                return _confirm_link_page(losses, url_for("views.item_edit", item_id=item_id))
            link_msg = _apply_links(item, request.form)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("That SKU or Shopify variant is already used by another item.", "error")
            return redirect(url_for("views.item_edit", item_id=item_id))
        flash("Saved." + (f" {link_msg}" if link_msg else ""), "ok")
        return redirect(url_for("views.item_detail", item_id=item.id))
    return render_template("item_form.html", **_form_context(item))


@bp.get("/items/<int:item_id>")
def item_detail(item_id):
    item = db.get_or_404(Item, item_id)
    # Shared stock is recorded on the group's source, so show its history too.
    history_ids = {item.id, item.stock_root.id}
    history = db.session.scalars(
        select(Movement)
        .where(Movement.item_id.in_(history_ids))
        .order_by(Movement.id.desc())
        .limit(100)
    ).all()
    group_ids = [i.id for i in item.stock_group]
    used_in = db.session.scalars(select(BomLine).where(BomLine.component_id.in_(group_ids))).all()
    used_in_sets = db.session.scalars(
        select(OptionSetPart).where(OptionSetPart.component_id.in_(group_ids))
    ).all()
    candidates, option_totals = [], []
    if item.kind == "product":
        taken = {line.component_id for line in item.parts_list} | set(group_ids)
        candidates = [
            i
            for i in db.session.scalars(
                select(Item).where(Item.archived.is_(False), Item.kind != "supply").order_by(Item.kind, Item.name)
            )
            if i.id not in taken
        ]
        lines = [l for gid in group_ids for l in _lines_since(365, item_id=gid)]
        option_totals = _option_totals(lines)
    shipped = []
    if item.is_supply:
        shipped = db.session.scalars(
            select(ShippedPackage).where(ShippedPackage.item_id.in_(group_ids))
            .order_by(ShippedPackage.id.desc()).limit(50)
        ).all()
    return render_template(
        "item_detail.html",
        item=item,
        history=history,
        used_in=used_in,
        used_in_sets=used_in_sets,
        candidates=candidates,
        option_totals=option_totals,
        shipped=shipped,
    )


@bp.post("/items/<int:item_id>/stock")
def item_stock(item_id):
    item = db.get_or_404(Item, item_id)
    action = request.form.get("action")
    qty = _int(request.form.get("qty"), None)
    note = _blank_to_none(request.form.get("note"))
    if qty is None or qty < 0 or (qty == 0 and action != "count"):
        flash("Enter a quantity.", "error")
        return redirect(url_for("views.item_detail", item_id=item_id))
    if action == "receive":
        inventory.change_stock(item, qty, "receive", note=note)
        msg = f"Received {qty}."
    elif action == "remove":
        inventory.change_stock(item, -qty, "adjust", note=note or "Removed")
        msg = f"Removed {qty}."
    elif action == "count":
        inventory.set_count(item, qty, note=note)
        msg = f"Count set to {qty}."
    elif action == "build":
        if not item.parts_list:
            flash("Add parts to this product before building it.", "error")
            return redirect(url_for("views.item_detail", item_id=item_id))
        short = [
            line.component.name
            for line in item.parts_list
            if line.component.on_hand < line.quantity * qty
        ]
        inventory.build(item, qty, note=note)
        msg = f"Built {qty}."
        if short:
            msg += " Not enough on hand for: " + ", ".join(short) + " (now negative)."
    else:
        flash("Unknown action.", "error")
        return redirect(url_for("views.item_detail", item_id=item_id))
    db.session.commit()
    flash(msg, "ok")
    return redirect(url_for("views.item_detail", item_id=item_id))


@bp.post("/items/<int:item_id>/bom")
def bom_add(item_id):
    item = db.get_or_404(Item, item_id)
    component = db.get_or_404(Item, _int(request.form.get("component_id")))
    qty = max(1, _int(request.form.get("quantity"), 1))
    if component.id in {i.id for i in item.stock_group}:
        flash("An item can't be a part of itself or of an item it's linked to.", "error")
    else:
        lines = item.stock_root.components  # shared by the linked group
        existing = next((l for l in lines if l.component_id == component.id), None)
        if existing:
            existing.quantity = qty
        else:
            lines.append(BomLine(component=component, quantity=qty))
        db.session.commit()
    return redirect(url_for("views.item_detail", item_id=item_id))


@bp.post("/items/<int:item_id>/bom/<int:line_id>/delete")
def bom_delete(item_id, line_id):
    item = db.get_or_404(Item, item_id)
    line = db.get_or_404(BomLine, line_id)
    if line.product_id == item.stock_root.id:
        db.session.delete(line)
        db.session.commit()
    return redirect(url_for("views.item_detail", item_id=item_id))


@bp.post("/items/bulk")
def items_bulk():
    ids = [_int(i) for i in request.form.getlist("ids")]
    action = request.form.get("action")
    if action == "link":
        rows = db.session.scalars(select(Item).where(Item.id.in_(ids)).order_by(Item.name)).all()
        if len(rows) < 2:
            flash("Tick at least two items to share one stock count.", "error")
            return redirect(request.form.get("back") or url_for("views.items"))
        return render_template("link_confirm.html", items=rows, back=request.form.get("back"))
    values = {"stock": True, "dropship": False, "brand": None}
    if not ids or action not in values:
        flash("Tick some items and choose an action.", "error")
    else:
        rows = db.session.scalars(select(Item).where(Item.id.in_(ids))).all()
        for item in rows:
            item.stocked = values[action]
        db.session.commit()
        label = {"stock": "stocked", "dropship": "drop-shipped", "brand": "following their brand"}[action]
        flash(f"{len(rows)} item(s) now {label}.", "ok")
    return redirect(request.form.get("back") or url_for("views.items"))


@bp.post("/items/link")
def items_link():
    rows = db.session.scalars(
        select(Item).where(Item.id.in_([_int(i) for i in request.form.getlist("ids")]))
    ).all()
    source = db.session.get(Item, _int(request.form.get("source_id")))
    if source is None or len(rows) < 2:
        flash("Choose which item's count to use.", "error")
        return redirect(url_for("views.items"))
    source = source.stock_root
    # Already-linked items bring their whole group along.
    joining = sorted({i.stock_root for i in rows}, key=lambda i: i.id)
    if not request.form.get("confirm_link"):
        losses = inventory.link_losses(
            [j for j in joining if j.id != source.id], source.name, source.option_sets, source.components
        )
        if losses:
            return _confirm_link_page(losses, url_for("views.items_link"))
    inventory.link_stock(joining, source, add_counts=request.form.get("mode") == "add")
    db.session.commit()
    flash(f"{len(rows)} items now share one stock count ({source.on_hand} on hand).", "ok")
    return redirect(url_for("views.item_detail", item_id=source.id))


@bp.post("/items/<int:item_id>/unlink")
def item_unlink(item_id):
    item = db.get_or_404(Item, item_id)
    inventory.unlink_stock(item)
    db.session.commit()
    flash(f"{item.name} has its own count again ({item.on_hand}). Recount it if needed.", "ok")
    return redirect(request.form.get("back") or url_for("views.item_detail", item_id=item_id))


@bp.post("/items/<int:item_id>/archive")
def item_archive(item_id):
    item = db.get_or_404(Item, item_id)
    item.archived = not item.archived
    db.session.commit()
    flash("Archived." if item.archived else "Restored.", "ok")
    return redirect(url_for("views.item_detail", item_id=item_id))


# ---- brands -----------------------------------------------------------------


@bp.get("/brands")
def brands():
    rows = db.session.execute(
        select(Brand, func.count(Item.id))
        .outerjoin(Item, (Item.brand_id == Brand.id) & Item.archived.is_(False))
        .group_by(Brand.id)
        .order_by(Brand.name)
    ).all()
    return render_template("brands.html", rows=rows)


@bp.post("/brands")
def brand_create():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Brand name is required.", "error")
    else:
        db.session.add(Brand(name=name, stocked=request.form.get("stocked") == "1"))
        try:
            db.session.commit()
            flash(f"Added {name}.", "ok")
        except IntegrityError:
            db.session.rollback()
            flash("That brand already exists.", "error")
    return redirect(url_for("views.brands"))


@bp.post("/brands/<int:brand_id>")
def brand_update(brand_id):
    brand = db.get_or_404(Brand, brand_id)
    if "stocked" in request.form:
        brand.stocked = request.form["stocked"] == "1"
    if request.form.get("name", "").strip():
        brand.name = request.form["name"].strip()
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("Another brand already has that name.", "error")
    return redirect(url_for("views.brands"))


# ---- orders & options -------------------------------------------------------


def _since(days):
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)


def _option_totals(lines):
    """[(product, option, value, units, orders)] sorted by product, option, units."""
    totals = {}
    for line in lines:
        product = line.item.name if line.item else line.title
        for name, value in line.properties:
            key = (product, name, value)
            units, orders = totals.get(key, (0, set()))
            totals[key] = (units + line.quantity, orders | {line.order_id})
    rows = [(p, n, v, u, len(o)) for (p, n, v), (u, o) in totals.items()]
    return sorted(rows, key=lambda r: (r[0].lower(), r[1].lower(), -r[3]))


def _lines_since(days, item_id=None):
    stmt = (
        select(OrderLine)
        .join(ProcessedOrder)
        .where(ProcessedOrder.processed_at >= _since(days), ProcessedOrder.status == "applied")
    )
    if item_id:
        stmt = stmt.where(OrderLine.item_id == item_id)
    return db.session.scalars(stmt).all()


@bp.get("/orders")
def orders():
    days = _int(request.args.get("days"), 30) or 30
    q = request.args.get("q", "").strip().lower()
    show = "open" if request.args.get("show") == "open" else "all"
    open_info = {}  # shopify order id -> "open" / "ready for pickup"
    if show == "open":
        # Open = not yet fulfilled in Shopify (any age, so the period doesn't apply).
        try:
            for o in ShopifyClient.from_config().unfulfilled_orders():
                open_info[str(o["id"])] = "open" if o["line_items"] else "ready for pickup"
        except ShopifyError as e:
            flash(f"Couldn't load open orders from Shopify: {e}", "error")
        recent = db.session.scalars(
            select(ProcessedOrder)
            .where(ProcessedOrder.shopify_order_id.in_(list(open_info) or [""]))
            .order_by(*_newest_first())
        ).all()
    else:
        recent = db.session.scalars(
            select(ProcessedOrder)
            .where(ProcessedOrder.processed_at >= _since(days))
            .order_by(*_newest_first())
            .limit(300)
        ).all()
    if q:
        recent = [
            o for o in recent
            if q in (o.order_name or "").lower()
            or any(q in (l.title or "").lower() or any(q in v.lower() for _, v in l.properties) for l in o.lines)
        ]
    totals = _option_totals(_lines_since(days))
    by_order = {}
    ids = [o.shopify_order_id for o in recent]
    for p in db.session.scalars(
        select(ShippedPackage).where(ShippedPackage.shopify_order_id.in_(ids or [""])).order_by(ShippedPackage.id)
    ):
        by_order.setdefault(p.shopify_order_id, []).append(p)
    unmatched = db.session.scalars(
        select(ShippedPackage).where(ShippedPackage.status == "unmatched").order_by(ShippedPackage.id.desc())
    ).all()
    supplies = db.session.scalars(
        select(Item).where(Item.kind == "supply", Item.archived.is_(False)).order_by(Item.name)
    ).all() if unmatched else []
    return render_template("orders.html", orders=recent, totals=totals, days=days, q=q,
                           show=show, open_info=open_info, packages_by_order=by_order,
                           unmatched=unmatched, supplies=supplies)


def _back_to_orders():
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("views.orders"))


@bp.post("/packages/rematch")
def packages_rematch():
    taken, left = inventory.rematch_packages()
    flash(f"{taken} package(s) matched and their box taken off."
          + (f" {left} still don't match a shipping supply size." if left else ""), "ok" if taken or not left else "error")
    return _back_to_orders()


@bp.post("/packages/<int:package_id>/assign")
def package_assign(package_id):
    package = db.get_or_404(ShippedPackage, package_id)
    supply = db.session.get(Item, _int(request.form.get("supply_id"), 0))
    if supply and inventory.assign_package(package, supply):
        flash(f"{package.order_name}: took 1 {supply.name} off.", "ok")
    else:
        flash("Choose a shipping supply for that package.", "error")
    return _back_to_orders()


@bp.post("/orders/lines/<int:line_id>/recheck")
def order_line_recheck(line_id):
    """Retry a line that matched no sub-variation when it came in (e.g. the
    sub-variation was set up afterwards) and take its parts if it matches now."""
    line = db.get_or_404(OrderLine, line_id)
    back = request.form.get("next") or url_for("views.orders")
    back = back if back.startswith("/") and not back.startswith("//") else url_for("views.orders")
    order = line.order
    if line.option_match != "" or line.item is None or order.status != "applied":
        flash("That line doesn't need re-checking.", "error")
        return redirect(back)
    uses, match = inventory.sale_uses(line.item, line.quantity, line.properties)
    if not match:
        flash(f"{order.order_name}: still no sub-variation matches {line.item.name}. "
              "Check the option names and choices on the product.", "error")
        return redirect(back)
    for taken, count, why in uses:
        inventory.change_stock(taken, -count, "sale", order_id=order.shopify_order_id, reference=order.order_name,
                               note=f"{line.quantity} x {line.item.name} ({why}) · taken when re-checked")
    line.option_match = match[:500]
    order.lines_applied = (order.lines_applied or 0) + 1
    db.session.commit()
    flash(f"{order.order_name}: now uses {match}. Took " +
          ", ".join(f"{n} × {t.name}" for t, n, _ in uses) + " off the counts.", "ok")
    return redirect(back)


@bp.get("/orders.csv")
def orders_csv():
    import csv
    import io

    days = _int(request.args.get("days"), 30) or 30
    rows = db.session.execute(
        select(OrderLine, ProcessedOrder)
        .join(ProcessedOrder)
        .where(ProcessedOrder.processed_at >= _since(days))
        .order_by(_order_number(), ProcessedOrder.id, OrderLine.id)
    ).all()
    names = []
    for line, _ in rows:
        for name, _v in line.properties:
            if name not in names:
                names.append(name)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Order", "Date (UTC)", "Status", "Product", "SKU", "Qty", "Tracked item", "Sub-variation"] + names)
    for line, order in rows:
        props = dict(line.properties)
        match = line.option_match
        out.writerow(
            [order.order_name, order.processed_at.strftime("%Y-%m-%d %H:%M"), order.status,
             line.title, line.sku or "", line.quantity, line.item.name if line.item else "",
             "(none matched)" if match == "" else (match or "")]
            + [props.get(n, "") for n in names]
        )
    return current_app.response_class(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=orders-last-{days}-days.csv"},
    )


def _seen_options(item):
    """Option names and choices customers have picked for this product's group."""
    ids = [i.id for i in item.stock_group]
    lines = db.session.scalars(select(OrderLine).where(OrderLine.item_id.in_(ids))).all()
    names, values = set(), set()
    pairs = [p for line in lines for p in line.properties]
    pairs += [p for i in item.stock_group for p in (i.variant_options or [])]  # Shopify's own options
    for n, v in pairs:
        names.add(n)
        values.add(v)
    return sorted(names), sorted(values)


def _raw_swap_rows(form):
    """Swap rows as typed: [(name, value, replace_id, with_id, qty)]."""
    out = []
    for name, value, rep, wth, qty in zip(
        form.getlist("swap_name"), form.getlist("swap_value"), form.getlist("swap_replace"),
        form.getlist("swap_with"), form.getlist("swap_qty"),
    ):
        out.append((name.strip(), join_choices([value]), _int(rep, None), _int(wth, None), _int(qty, None)))
    return out


def _group_swaps(rows):
    """Swap rows [(name, value, replace_id, with_id, qty)] grouped by condition, for
    the form: [(name, value, [(replace_id, with_id, qty), ...])], first-seen order."""
    groups = {}
    for name, value, rep, wth, qty in rows:
        key = (name.strip().lower(), frozenset(c.lower() for c in split_choices(value)))
        groups.setdefault(key, (name, value, []))[2].append((rep, wth, qty))
    return list(groups.values())


def _parse_swaps(form, wanted_parts):
    """Validated swap rows (blank rows skipped) and an error message or None."""
    rows = []
    for name, value, rep, wth, qty in _raw_swap_rows(form):
        if not (name or value or rep or wth):
            continue
        what = f"the swap for {option_label(name or '?', value or '?')}"
        if not name or not value:
            return [], f"Enter both the option and the choice for every swap ({what})."
        if not rep and not wth:
            return [], f"Choose a part to replace or a part to use for {what}."
        if rep and rep not in wanted_parts:
            return [], f"For {what}, the part it replaces must be in this sub-variation's parts."
        if rep and rep == wth:
            return [], f"For {what}, the replacement is the same part."
        if qty is not None and qty < 1:
            qty = None
        rows.append((name, value, rep, wth, qty))
    return rows, None


def _option_set_form(item, option_set):
    """Shared by new and edit. Returns a response."""
    root = item.stock_root
    parts = [
        i
        for i in db.session.scalars(
            select(Item).where(Item.archived.is_(False), Item.kind != "supply").order_by(Item.kind, Item.name)
        )
        if i.id not in {g.id for g in item.stock_group}
    ]
    if request.method == "POST":
        name = request.form.get("option_name", "").strip()
        value = join_choices(request.form.getlist("option_value"))  # one or more choices, any matches
        wanted, bags = {}, {}
        for cid, qty, bag in _part_rows(request.form):
            cid, qty = _int(cid, None), _int(qty, 0)
            if cid and qty > 0:
                wanted[cid] = wanted.get(cid, 0) + qty
                bags[cid] = bags.get(cid) or _bag_name(bag)
        # Another sub-variation for the same option can't cover the same choice.
        mine = {c.lower() for c in split_choices(value or "*")}
        clash, overlap = None, None
        for s in root.option_sets:
            if s is option_set or s.option_name.strip().lower() != name.lower():
                continue
            shared = mine & {c.lower() for c in s.choices}
            if shared:
                clash = s
                overlap = next(c for c in split_choices(value or "*") if c.lower() in shared)
                break
        swap_rows, swap_error = _parse_swaps(request.form, wanted)
        error = None
        if not name:
            error = "Enter the option name exactly as it appears on orders (e.g. Vehicle)."
        elif not wanted:
            error = "Add at least one part."
        elif clash:
            error = (f"There's already a sub-variation for {clash.label}, so "
                     f"{option_label(name, overlap)} can't be in this one too.")
        else:
            error = swap_error
        if error:
            flash(error, "error")
        else:
            if option_set is None:
                option_set = OptionSet(product=root)
                db.session.add(option_set)
            option_set.option_name = name
            option_set.option_value = value or "*"
            option_set.is_default = bool(request.form.get("is_default"))
            if option_set.is_default:  # one default per option
                for other in root.option_sets:
                    if other is not option_set and other.option_name.strip().lower() == name.lower():
                        other.is_default = False
            for p in list(option_set.parts):
                if p.component_id in wanted:
                    p.quantity = wanted.pop(p.component_id)
                    p.bag = bags.get(p.component_id)
                else:
                    option_set.parts.remove(p)
                    db.session.delete(p)
            for cid, qty in wanted.items():
                component = db.session.get(Item, cid)
                if component:
                    option_set.parts.append(OptionSetPart(component=component, quantity=qty, bag=bags.get(cid)))
            for old in list(option_set.swaps):
                option_set.swaps.remove(old)
                db.session.delete(old)
            for sname, svalue, replace_id, with_id, sqty in swap_rows:
                option_set.swaps.append(
                    OptionSetSwap(
                        option_name=sname,
                        option_value=svalue,
                        replace_component=db.session.get(Item, replace_id) if replace_id else None,
                        with_component=db.session.get(Item, with_id) if with_id else None,
                        quantity=sqty,
                    )
                )
            db.session.commit()
            flash(f"Saved sub-variation {option_set.label}.", "ok")
            return redirect(url_for("views.item_detail", item_id=item.id) + "#options")
        # Re-show what was typed.
        form = {"option_name": name, "option_value": value, "is_default": bool(request.form.get("is_default")),
                "rows": [(_int(c, None), _int(q, 1), _bag_name(b) or "") for c, q, b in _part_rows(request.form)],
                "swap_groups": _group_swaps(_raw_swap_rows(request.form))}
    else:
        form = {
            "option_name": option_set.option_name if option_set else "",
            "option_value": option_set.option_value if option_set else "",
            "is_default": option_set.is_default if option_set else False,
            "rows": [(p.component_id, p.quantity, p.bag or "") for p in option_set.parts] if option_set else [],
            "swap_groups": _group_swaps([
                (w.option_name, w.option_value, w.replace_id, w.with_id, w.quantity)
                for w in option_set.swaps
            ]) if option_set else [],
        }
    seen_names, seen_values = _seen_options(item)
    return render_template(
        "option_set_form.html",
        item=item,
        option_set=option_set,
        form=form,
        parts=parts,
        brands=db.session.scalars(select(Brand).order_by(Brand.name)).all(),
        seen_names=seen_names,
        seen_values=seen_values,
        bag_names=_bag_names(),
        split_choices=split_choices,
    )


def _part_rows(form):
    """(component, qty, bag) for each part row of the sub-variation form."""
    return zip_longest(form.getlist("set_component"), form.getlist("set_qty"), form.getlist("set_bag"),
                       fillvalue="")


def _bag_name(text):
    """A tidy bag name, or None."""
    return " ".join((text or "").split())[:80] or None


def _bag_names():
    """Bag names already in use, for the dropdown."""
    names = db.session.scalars(select(OptionSetPart.bag).where(OptionSetPart.bag.is_not(None)).distinct())
    return sorted({n for n in names if n}, key=str.lower)


@bp.route("/items/<int:item_id>/sub-variations/new", methods=["GET", "POST"])
def option_set_new(item_id):
    item = db.get_or_404(Item, item_id)
    return _option_set_form(item, None)


@bp.route("/items/<int:item_id>/sub-variations/<int:set_id>", methods=["GET", "POST"])
def option_set_edit(item_id, set_id):
    item = db.get_or_404(Item, item_id)
    option_set = db.get_or_404(OptionSet, set_id)
    if option_set.product_id != item.stock_root.id:
        return redirect(url_for("views.item_detail", item_id=item_id))
    return _option_set_form(item, option_set)


@bp.post("/items/<int:item_id>/sub-variations/<int:set_id>/delete")
def option_set_delete(item_id, set_id):
    item = db.get_or_404(Item, item_id)
    option_set = db.get_or_404(OptionSet, set_id)
    if option_set.product_id == item.stock_root.id:
        label = option_set.label
        db.session.delete(option_set)
        db.session.commit()
        flash(f"Removed sub-variation {label}.", "ok")
    return redirect(url_for("views.item_detail", item_id=item_id) + "#options")


# ---- part picker ------------------------------------------------------------


def _pick_list(orders):
    """Work out what to grab for these (unfulfilled) orders.

    Returns (to_grab, kits, rows): `to_grab` is [{"item", "qty", "orders"}] for
    every part or product to pull; `kits` counts each product + sub-variation
    combination (like the kit column of a pick sheet); `rows` is one entry per
    order line with what it needs, or why nothing is listed for it.
    """
    to_grab, kits, rows = {}, {}, []
    for order in orders:
        for line in order["line_items"]:
            qty = int(line.get("quantity") or 0)
            props = inventory.clean_properties(line.get("properties"))
            item = inventory.find_item(line.get("variant_id"), line.get("sku"))
            row = {"order": order, "title": line.get("name") or "", "qty": qty, "props": props,
                   "item": item, "uses": [], "match": None, "status": "ok", "bags": []}
            rows.append(row)
            if item is None:
                row["status"] = "unknown"
                continue
            if not item.tracked:
                row["status"] = "dropship"
                continue
            uses, match = inventory.sale_uses(item, qty, props)
            row["uses"], row["match"] = [(t, n) for t, n, _why in uses], match
            if match == "":
                row["status"] = "nomatch"
            if item.has_sub_variations:
                opts = item.option_values(props)
                row["bags"] = [b for s, _note in inventory.chosen_sub_variations(item, opts) for b in s.bags(opts)]
            kit_key = (item.name, "(no sub-variation matched)" if match == "" else match or "")
            kits[kit_key] = kits.get(kit_key, 0) + qty
            for taken, count, _why in uses:
                entry = to_grab.setdefault(taken.id, {"item": taken, "qty": 0, "orders": []})
                entry["qty"] += count
                if order["name"] not in entry["orders"]:
                    entry["orders"].append(order["name"])
    grab = sorted(to_grab.values(), key=lambda e: (e["item"].kind != "part", e["item"].name.lower()))
    kit_rows = sorted(((name, match, n) for (name, match), n in kits.items()), key=lambda k: (k[0].lower(), k[1]))
    return grab, kit_rows, rows


def _bags_to_make(rows):
    """How many of each pre-made bag the pick list needs.

    Bags are counted by what's in them, so a nut & washer bag with 2 nuts and
    one with 4 are separate lines, and the same bag from different kits adds up.
    Returns [{"bag", "contents": [(item, qty)], "qty", "orders"}].
    """
    made = {}
    for row in rows:
        for bag, contents in row["bags"]:
            key = (bag.lower(), tuple((c.id, q) for c, q in contents))
            entry = made.setdefault(key, {"bag": bag, "contents": list(contents), "qty": 0, "orders": []})
            entry["qty"] += row["qty"]
            if row["order"]["name"] not in entry["orders"]:
                entry["orders"].append(row["order"]["name"])
    return sorted(made.values(), key=lambda e: (e["bag"].lower(), [(c.name.lower(), q) for c, q in e["contents"]]))


@bp.get("/picker")
def picker():
    try:
        fetched = ShopifyClient.from_config().unfulfilled_orders()
    except ShopifyError as e:
        flash(f"Couldn't load orders from Shopify: {e}", "error")
        fetched = None
    orders = [o for o in fetched if o["line_items"]] if fetched is not None else None
    ready = [o for o in fetched or [] if o.get("ready_for_pickup")]
    grab, kits, rows = _pick_list(orders or [])
    return render_template(
        "picker.html",
        orders=orders,
        ready=ready,
        pickup_unknown=any(o.get("pickup_unknown") for o in fetched or []),
        grab=grab,
        kits=kits,
        rows=rows,
        bags=_bags_to_make(rows),
        loaded_at=datetime.now(timezone.utc),
    )


# ---- activity ---------------------------------------------------------------


@bp.get("/activity")
def activity():
    reason = request.args.get("reason", "")
    stmt = select(Movement).order_by(Movement.id.desc()).limit(500)
    if reason:
        stmt = stmt.where(Movement.reason == reason)
    return render_template("activity.html", moves=db.session.scalars(stmt).all(), reason=reason)


# ---- shopify ----------------------------------------------------------------


@bp.get("/shopify")
def shopify():
    cfg = current_app.config
    orders = db.session.scalars(
        select(ProcessedOrder).order_by(*_newest_first()).limit(25)
    ).all()
    linked = db.session.scalar(select(func.count(Item.id)).where(Item.shopify_variant_id.is_not(None)))
    return render_template(
        "shopify.html",
        cfg=cfg,
        orders=orders,
        linked=linked,
        last_sync=Setting.get("last_order_sync"),
        tracking_started=Setting.get("tracking_started_at"),
        webhook_base=(cfg["APP_URL"] or request.host_url.rstrip("/")) + "/webhooks/shopify",
    )


@bp.post("/shopify/test")
def shopify_test():
    try:
        shop = ShopifyClient.from_config().shop_name()
        flash(f"Connected to {shop['name']} ({shop['myshopifyDomain']}).", "ok")
    except ShopifyError as e:
        flash(str(e), "error")
    return redirect(url_for("views.shopify"))


@bp.post("/shopify/webhooks")
def shopify_register_webhooks():
    base = current_app.config["APP_URL"]
    if not base.startswith("https://"):
        flash("Set APP_URL to this app's public https:// address first.", "error")
        return redirect(url_for("views.shopify"))
    topics = [
        ("ORDERS_CREATE", "orders-create", "new orders"),
        ("ORDERS_CANCELLED", "orders-cancelled", "cancelled orders"),
        ("ORDERS_UPDATED", "orders-updated", "shipments (boxes from shipping labels)"),
    ]
    try:
        client = ShopifyClient.from_config()
    except ShopifyError as e:
        flash(str(e), "error")
        return redirect(url_for("views.shopify"))
    done, failed = [], []
    for topic, path, what in topics:  # one failing doesn't stop the others
        try:
            client.register_webhook(topic, f"{base}/webhooks/shopify/{path}")
            done.append(what)
        except ShopifyError as e:
            failed.append(f"{what}: {e}")
    if done:
        flash("Webhooks registered for " + ", ".join(done) + ".", "ok")
    for f in failed:
        flash(f"Couldn't register the webhook for {f}", "error")
    return redirect(url_for("views.shopify"))


@bp.post("/shopify/sync-orders")
def shopify_sync_orders():
    # Go back to the page the button was on (only pages within this app).
    nxt = request.form.get("next") or ""
    back = nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("views.shopify")
    started = Setting.get("tracking_started_at")
    last = Setting.get("last_order_sync")
    # Look back a day past the last sync to catch anything a webhook missed.
    since = started
    if last:
        overlap = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ") - timedelta(days=1)
        since = max(started, overlap.strftime("%Y-%m-%dT%H:%M:%SZ"))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        client = ShopifyClient.from_config()
        orders = client.orders_since(since)
    except ShopifyError as e:
        flash(str(e), "error")
        return redirect(back)
    new = 0
    for order in orders:
        result = inventory.apply_order(order, source="sync")
        if result.startswith("applied"):
            new += 1
        elif order.get("cancelled_at"):
            inventory.cancel_order(order)
    Setting.put("last_order_sync", now)
    db.session.commit()
    if new:
        flash(f"Orders synced: {new} new order(s) recorded and their parts taken off the counts.", "ok")
    else:
        flash(f"Orders synced: everything was already up to date ({len(orders)} recent order(s) checked).", "ok")
    # Boxes used by shipped orders (read from their Shopify shipping labels).
    try:
        shipped = packages.describe(packages.sync_recent(client))
        if shipped:
            flash(f"Shipping: {shipped}.", "ok")
    except ShopifyError as e:
        flash(f"Couldn't read shipping labels: {e}", "error")
    return redirect(back)


@bp.post("/shopify/import")
def shopify_import_preview():
    try:
        variants = ShopifyClient.from_config().variants()
    except ShopifyError as e:
        flash(str(e), "error")
        return redirect(url_for("views.shopify"))
    known = {b.name: b for b in db.session.scalars(select(Brand))}
    vendors = {}
    for v in variants:
        if v["status"] == "ARCHIVED":
            continue
        item = inventory.find_item(v["variant_id"], v["sku"])
        v["linked"] = item is not None
        # Pre-tick what's already tracked; for new products, follow the brand.
        if item is not None:
            v["checked"] = item.tracked
        else:
            brand = known.get(v["vendor"])
            v["checked"] = brand.stocked if brand else False
        vendors.setdefault(v["vendor"], []).append(v)
    return render_template(
        "shopify_import.html",
        vendors=sorted(vendors.items(), key=lambda kv: kv[0].lower()),
        known=known,
    )


@bp.post("/shopify/import/apply")
def shopify_import_apply():
    chosen = set(request.form.getlist("stock_variant"))
    shown = set(request.form.getlist("shown_variant"))
    try:
        variants = ShopifyClient.from_config().variants()
    except ShopifyError as e:
        flash(str(e), "error")
        return redirect(url_for("views.shopify"))

    # Starting counts come from Shopify right now, so until the first order is
    # processed, order sync should start from this moment too (otherwise orders
    # placed between setup and import would be subtracted twice).
    if not db.session.scalar(select(func.count(ProcessedOrder.id))):
        Setting.put("tracking_started_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    # Only touch products that were on the page the user just submitted.
    variants = [v for v in variants if v["variant_id"] in shown]
    brands = {b.name: b for b in db.session.scalars(select(Brand))}
    by_vendor = {}
    for v in variants:
        by_vendor.setdefault(v["vendor"], []).append(v["variant_id"] in chosen)
    for name, picks in by_vendor.items():
        if name not in brands:
            # New brands default to "stocked" only if every product was ticked.
            brands[name] = Brand(name=name, stocked=all(picks))
            db.session.add(brands[name])
    db.session.flush()

    created = linked = stocked = dropped = 0
    for v in variants:
        want = v["variant_id"] in chosen
        item = inventory.find_item(v["variant_id"], v["sku"])
        if item is None and not want:
            continue  # drop-shipped and not in the system: nothing to record
        if item is None:
            item = Item(
                kind="product",
                name=v["title"],
                sku=v["sku"],
                brand=brands[v["vendor"]],
                shopify_variant_id=v["variant_id"],
            )
            db.session.add(item)
            db.session.flush()
            if v["tracked"] and v["quantity"]:
                inventory.change_stock(item, v["quantity"], "import", note="Starting count from Shopify")
            created += 1
        elif not item.shopify_variant_id:
            item.shopify_variant_id = v["variant_id"]
            linked += 1
        item.shopify_inventory_item_id = v["inventory_item_id"]
        item.shopify_title = v["title"]
        item.variant_options = v.get("options") or None
        if item.tracked != want:
            item.stocked = want
            if want:
                item.archived = False
            stocked += want
            dropped += not want
    db.session.commit()
    parts = [f"Imported {created} new product(s)", f"linked {linked} existing item(s)"]
    if stocked:
        parts.append(f"marked {stocked} as stocked")
    if dropped:
        parts.append(f"marked {dropped} as drop-shipped")
    flash(", ".join(parts) + ".", "ok")
    return redirect(url_for("views.items"))


def _product_updates(variants):
    """Compare items linked to Shopify with Shopify's current products.

    Returns {"changes": [...], "gone": [items], "archived": [(item, title)], "new": n}.
    Each change is {"key", "item", "field", "old", "new", "tick", "note"}: tick is
    the suggested default; a change with "blocked" set can't be applied.
    """
    by_variant = {v["variant_id"]: v for v in variants}
    items = db.session.scalars(
        select(Item).where(Item.shopify_variant_id.is_not(None)).order_by(Item.name)
    ).all()
    skus = {i.sku.lower(): i for i in db.session.scalars(select(Item).where(Item.sku.is_not(None)))}
    linked_ids = {i.shopify_variant_id for i in items}
    out = {"changes": [], "gone": [], "archived": [], "new": 0}
    for item in items:
        v = by_variant.get(item.shopify_variant_id)
        if v is None:
            out["gone"].append(item)
            continue
        if v["status"] == "ARCHIVED" and not item.archived:
            out["archived"].append((item, v["title"]))

        def change(field, old, new, tick=True, note=None, blocked=None):
            out["changes"].append({"key": f"{item.id}:{field}", "item": item, "field": field, "old": old,
                                   "new": new, "tick": tick and not blocked, "note": note, "blocked": blocked})

        if v["title"] != item.name:
            change("name", item.name, v["title"])
        if v["sku"] and v["sku"] != item.sku:
            other = skus.get(v["sku"].lower())
            blocked = f"{other.name} already has this SKU" if other is not None and other is not item else None
            change("sku", item.sku or "(none)", v["sku"], blocked=blocked)
        old_brand = item.brand.name if item.brand else None
        if v["vendor"] != "(no vendor)" and v["vendor"] != old_brand:
            change("brand", old_brand or "(no brand)", v["vendor"])
        new_opts = v.get("options") or []
        if new_opts != (item.variant_options or []):
            show = lambda opts: "; ".join(f"{n}: {val}" for n, val in opts) or "(none)"
            change("options", show(item.variant_options or []), show(new_opts))
    # New variants from brands you stock (drop-ship brands' products are left out on purpose).
    stocked = {b.name for b in db.session.scalars(select(Brand).where(Brand.stocked.is_(True)))}
    out["new"] = sum(1 for v in variants if v["status"] != "ARCHIVED" and v["vendor"] in stocked
                     and v["variant_id"] not in linked_ids
                     and inventory.find_item(v["variant_id"], v["sku"]) is None)
    return out


@bp.post("/shopify/update-products")
def shopify_update_preview():
    try:
        variants = ShopifyClient.from_config().variants()
    except ShopifyError as e:
        flash(str(e), "error")
        return redirect(url_for("views.shopify"))
    return render_template("shopify_update.html", **_product_updates(variants))


@bp.post("/shopify/update-products/apply")
def shopify_update_apply():
    chosen = set(request.form.getlist("change"))
    try:
        variants = ShopifyClient.from_config().variants()
    except ShopifyError as e:
        flash(str(e), "error")
        return redirect(url_for("views.shopify"))
    updates = _product_updates(variants)
    picked = [c for c in updates["changes"] if c["key"] in chosen and not c["blocked"]]
    by_variant = {v["variant_id"]: v for v in variants}
    brands ={b.name: b for b in db.session.scalars(select(Brand))}
    # Clear changing SKUs first so two items can trade SKUs without a clash.
    for c in picked:
        if c["field"] == "sku":
            c["item"].sku = None
    db.session.flush()
    for c in picked:
        item = c["item"]
        if c["field"] == "name":
            item.name = c["new"]
        elif c["field"] == "sku":
            item.sku = c["new"]
        elif c["field"] == "options":
            item.variant_options = by_variant[item.shopify_variant_id].get("options") or None
        elif c["field"] == "brand":
            if item.stocked is None:
                item.stocked = item.stocked_effective  # keep it stocked / drop-ship as it is
            if c["new"] not in brands:
                brands[c["new"]] = Brand(name=c["new"], stocked=item.stocked)
                db.session.add(brands[c["new"]])
            item.brand = brands[c["new"]]
    # Remember Shopify's current names.
    for item in db.session.scalars(select(Item).where(Item.shopify_variant_id.is_not(None))):
        v = by_variant.get(item.shopify_variant_id)
        if v is not None:
            item.shopify_title = v["title"]
            item.shopify_inventory_item_id = v["inventory_item_id"]
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("Couldn't save: two items would end up with the same SKU. Nothing was changed.", "error")
        return redirect(url_for("views.shopify"))
    counts = {f: sum(1 for c in picked if c["field"] == f) for f in ("name", "sku", "brand", "options")}
    flash(f"Updated from Shopify: {counts['name']} name(s), {counts['sku']} SKU(s), {counts['brand']} brand(s), "
          f"{counts['options']} variant option list(s). "
          "Stock counts weren't changed.", "ok")
    return redirect(url_for("views.items"))
