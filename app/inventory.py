"""Stock-changing operations. Every change goes through change_stock so it is logged."""

from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from .models import (
    BomLine,
    Item,
    Movement,
    OptionSet,
    OptionSetPart,
    OptionSetSwap,
    OrderLine,
    ProcessedOrder,
    ShippedPackage,
    db,
)


def change_stock(item, delta, reason, *, order_id=None, reference=None, note=None):
    """Atomically add `delta` to an item's on-hand count and record the movement.

    Items that share stock are changed together: the count lives on the group's
    source item, and every linked item mirrors it.
    """
    if delta == 0:
        return None
    root = item.stock_root
    if root is not item:
        note = f"{note} · via {item.name}" if note else f"via {item.name}"
    new_balance = db.session.execute(
        update(Item)
        .where(Item.id == root.id)
        .values(on_hand=Item.on_hand + delta)
        .returning(Item.on_hand)
    ).scalar_one()
    _mirror(root, new_balance)
    move = Movement(
        item_id=root.id,
        delta=delta,
        balance_after=new_balance,
        reason=reason,
        order_id=order_id,
        reference=reference,
        note=note,
    )
    db.session.add(move)
    return move


def _mirror(root, balance):
    db.session.execute(
        update(Item).where(Item.stock_source_id == root.id).values(on_hand=balance)
    )
    db.session.expire(root, ["on_hand"])
    for sharer in root.sharers:
        db.session.expire(sharer, ["on_hand"])


def set_count(item, counted, note=None):
    """Record a physical count: set on-hand to exactly `counted`."""
    return change_stock(item, counted - item.stock_root.on_hand, "count", note=note)


def link_stock(items, source, add_counts=False):
    """Make `items` share `source`'s stock count.

    add_counts=False keeps the source's count (the others' counts are dropped);
    add_counts=True adds each newly linked item's count to the source.
    Either way, a joining count below zero is carried over: it's units already
    sold (orders still to pick) that no count covers yet, so dropping it would
    leave the shared count too high.
    The group also shares one parts list and one set of sub-variations.
    """
    source = source.stock_root
    added = carried = 0
    for item in items:
        if item.id == source.id or item.stock_source_id == source.id:
            continue
        followers = list(item.sharers)
        if item.stock_source_id is None and add_counts:
            added += item.on_hand
        elif item.stock_source_id is None and item.on_hand < 0:
            carried += item.on_hand
        if item.stock_source_id is None:
            _move_option_sets(item, source)
            _move_parts_list(item, source)
        for f in followers:
            f.stock_source = source
        item.stock_source = source
        db.session.add(
            Movement(
                item_id=item.id,
                delta=0,
                balance_after=item.on_hand,
                reason="adjust",
                note=f"Now shares stock with {source.name}",
            )
        )
    db.session.flush()
    db.session.expire(source, ["sharers"])
    if added:
        change_stock(source, added, "adjust", note="Combined counts of linked items")
    elif carried:
        change_stock(source, carried, "adjust",
                     note=f"Carried over {-carried} sold by linked items before linking (not yet counted)")
    else:
        _mirror(source, source.on_hand)


def _move_option_sets(item, source):
    """A group shares one set of sub-variations, kept on the item holding the
    count. When `item` joins `source`'s group, its sub-variations move across;
    any for a choice the group already has are dropped."""
    for option_set in list(item.option_sets):
        if any(option_set.same_choice(s) for s in source.option_sets):
            db.session.delete(option_set)
            item.option_sets.remove(option_set)
        else:
            option_set.product = source  # moves it between the two collections


def _set_signature(option_set):
    return (
        frozenset((p.component_id, p.quantity, (p.bag or "").strip().lower()) for p in option_set.parts),
        frozenset(
            (w.option_name.strip().lower(), w.option_value.strip().lower(), w.replace_id, w.with_id, w.quantity)
            for w in option_set.swaps
        ),
    )


def _parts_signature(lines):
    return frozenset((l.component_id, l.quantity) for l in lines)


def link_losses(joining, target_name, target_sets, target_parts):
    """What linking would throw away, worked out without changing anything.

    `joining` are the items whose own setup merges into the target group, in the
    order link_stock handles them; the target group currently has `target_sets`
    and `target_parts`. Mirrors _move_option_sets and _move_parts_list: the first
    setup for a choice (or the first parts list) wins, later ones are deleted.
    Setups identical to the one kept lose nothing and aren't listed.

    Returns [{"item", "sets": [(label, kept_from)], "parts": [text], "parts_from"}],
    all plain strings.
    """
    group_sets = [(s, target_name) for s in target_sets]
    kept_parts = (target_name, list(target_parts)) if target_parts else None
    out = []
    for item in joining:
        lost_sets = []
        for s in item.option_sets:
            match = next(((g, owner) for g, owner in group_sets if s.same_choice(g)), None)
            if match is None:
                group_sets.append((s, item.name))  # moves into the group
            elif _set_signature(s) != _set_signature(match[0]):
                lost_sets.append((s.label, match[1]))
        lost_parts, parts_from = [], None
        if item.components:
            if kept_parts is None:
                kept_parts = (item.name, list(item.components))  # becomes the group's list
            elif _parts_signature(item.components) != _parts_signature(kept_parts[1]):
                lost_parts = [f"{l.quantity} × {l.component.name}" for l in item.components]
                parts_from = kept_parts[0]
        if lost_sets or lost_parts:
            out.append({"item": item.name, "sets": lost_sets, "parts": lost_parts, "parts_from": parts_from})
    return out


def _move_parts_list(item, source):
    """A group shares one parts list and made-to-order setting, kept on the item
    holding the count. If the group has no list yet it takes `item`'s; otherwise
    the group's list wins and `item`'s is dropped."""
    if item.components and not source.components:
        for line in list(item.components):
            if line.component_id != source.id:
                line.product = source  # moves it between the two collections
        source.made_to_order = item.made_to_order
    item.components.clear()


def _copy_parts_list(source, item):
    item.components.clear()
    db.session.flush()  # delete old rows before adding ones for the same parts
    for line in source.components:
        if line.component_id != item.id:
            item.components.append(BomLine(component=line.component, quantity=line.quantity))
    item.made_to_order = source.made_to_order


def _copy_option_sets(source, item):
    for s in source.option_sets:
        item.option_sets.append(
            OptionSet(
                option_name=s.option_name,
                option_value=s.option_value,
                is_default=s.is_default,
                parts=[OptionSetPart(component=p.component, quantity=p.quantity, bag=p.bag) for p in s.parts],
                swaps=[
                    OptionSetSwap(
                        option_name=w.option_name,
                        option_value=w.option_value,
                        replace_component=w.replace_component,
                        with_component=w.with_component,
                        quantity=w.quantity,
                    )
                    for w in s.swaps
                ],
            )
        )


def unlink_stock(item):
    """Give a linked item its own count again (starting from the shared count).
    It keeps a copy of the group's parts list and sub-variations."""
    source = item.stock_source
    if source is None:
        return
    if item.kind == "product":
        _copy_option_sets(source, item)
        _copy_parts_list(source, item)
    item.stock_source = None
    db.session.flush()
    db.session.expire(source, ["sharers"])
    db.session.add(
        Movement(
            item_id=item.id,
            delta=0,
            balance_after=item.on_hand,
            reason="adjust",
            note=f"No longer shares stock with {source.name}",
        )
    )


def build(item, qty, note=None):
    """Build `qty` finished units: add them to stock and use up their parts."""
    for line in item.parts_list:
        change_stock(
            line.component,
            -line.quantity * qty,
            "build",
            reference=item.name,
            note=note or f"Built {qty} x {item.name}",
        )
    change_stock(item, qty, "build", note=note)


def chosen_sub_variations(item, properties):
    """The sub-variations an order line with these options uses: [(set, note)].

    The ones whose option matches; if none do, the default for any option the
    order didn't choose at all (one per option). A choice the app doesn't know
    matches nothing and is flagged by the caller.
    """
    chosen = [(s, "") for s in item.sub_variations if s.matches(properties) is not None]
    if not chosen:
        seen = set()
        for s in item.sub_variations:
            key = s.option_name.strip().lower()
            if s.is_default and key not in seen and s.option_missing(properties):
                seen.add(key)
                chosen.append((s, " (default)"))
    return chosen


def sale_uses(item, qty, properties):
    """What selling `qty` of `item` with these options takes from stock.

    Returns ([(item_to_take, count, why)], match). `why` describes the reason
    (None when the product itself is taken). `match` is None for products
    without sub-variations; otherwise the labels of the sub-variations used,
    joined with "; ", "Parts list only" if none matched but the product has a
    parts list, and "" if nothing at all applies (so nothing is taken).
    Sub-variations match the variant's own Shopify options as well as the
    order's options. A product's parts list is used for every order; matching
    sub-variations add their parts on top.
    Used both for sales and for the Part Picker, so they always agree.
    """
    if item.has_sub_variations:
        properties = item.option_values(properties)
        uses = [(line.component, line.quantity * qty, "parts list") for line in item.parts_list]
        labels = []
        for option_set, note in chosen_sub_variations(item, properties):
            parts, swaps = option_set.effective_parts(properties)
            label = option_set.label + note + "".join(f" + {l}" for l in dict.fromkeys(s.label for s in swaps))
            labels.append(label)
            uses += [(component, per_unit * qty, label) for component, per_unit in parts]
        if not labels and item.parts_list:
            labels = ["Parts list only"]
        return _without_supplies(uses), "; ".join(labels)
    if item.is_made_to_order and item.parts_list:
        uses = [(line.component, line.quantity * qty, "made to order") for line in item.parts_list]
        return _without_supplies(uses), None
    return [(item, qty, None)], None


def _without_supplies(uses):
    """Shipping supplies come off when the order ships (from its label), not
    when it sells, even if one is left in a parts list."""
    return [u for u in uses if not u[0].is_supply]


def find_item(variant_id, sku):
    if variant_id:
        item = db.session.scalar(select(Item).where(Item.shopify_variant_id == str(variant_id)))
        if item:
            return item
    if sku and sku.strip():
        return db.session.scalar(
            select(Item).where(func.lower(Item.sku) == sku.strip().lower())
        )
    return None


def apply_order(order, source="webhook"):
    """Deduct stock for a Shopify order. Safe to call more than once for the same order.

    `order` uses the webhook payload shape: id, name, cancelled_at, and
    line_items with variant_id, sku and quantity.
    Returns a short status string.
    """
    order_id = str(order["id"])
    name = order.get("name") or order_id
    if order.get("cancelled_at"):
        return "skipped (already cancelled)"

    record = ProcessedOrder(shopify_order_id=order_id, order_name=name, source=source)
    try:
        with db.session.begin_nested():
            db.session.add(record)
    except IntegrityError:
        return "duplicate"

    applied = 0
    for line in order.get("line_items", []):
        item = find_item(line.get("variant_id"), line.get("sku"))
        qty = int(line.get("quantity") or 0)
        props = clean_properties(line.get("properties"))
        record.lines.append(
            OrderLine(
                item=item,
                title=(line.get("name") or line.get("title") or "")[:255],
                sku=line.get("sku"),
                variant_id=str(line["variant_id"]) if line.get("variant_id") else None,
                quantity=qty,
                properties=props,
            )
        )
        if item is None or not item.tracked or qty <= 0:
            continue
        uses, match = sale_uses(item, qty, props)
        for taken, count, why in uses:
            change_stock(
                taken,
                -count,
                "sale",
                order_id=order_id,
                reference=name,
                note=f"{qty} x {item.name} ({why})" if why else None,
            )
        if match is not None:
            record.lines[-1].option_match = match[:500]
        applied += 1
    record.lines_applied = applied
    db.session.commit()
    return f"applied {applied} line(s)"


def clean_properties(raw):
    """Line-item properties as [[name, value], ...], minus hidden ones.

    Webhooks send [{"name": .., "value": ..}]; the GraphQL API sends
    [{"key": .., "value": ..}]. Names starting with "_" are app internals.
    """
    out = []
    for p in raw or []:
        if isinstance(p, dict):
            name, value = p.get("name", p.get("key")), p.get("value")
        else:
            name, value = p
        name = str(name or "").strip()
        if not name or name.startswith("_") or value in (None, ""):
            continue
        out.append([name, str(value).strip()])
    return out


# ---- shipping supplies ------------------------------------------------------


def _parse_time(iso):
    if not iso:
        return None
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def supplies_of_size(dims):
    if not dims:
        return []
    supplies = db.session.scalars(
        select(Item).where(Item.kind == "supply", Item.archived.is_(False)).order_by(Item.name)
    ).all()
    return [s.stock_root for s in supplies if s.fits_size(dims)]


def _take_box(package, supply):
    change_stock(
        supply, -1, "shipped",
        order_id=package.shopify_order_id,
        reference=package.order_name,
        note=f"Shipping label {package.tracking_number} · {package.size}"[:255],
    )
    package.item = supply
    package.status = "taken"
    package.note = None


def _match(package):
    """Take the shipping supply this package's size matches, or flag it."""
    if not package.dims:
        package.status, package.note = "unmatched", "Couldn't read the package size from Shopify"
        return False
    found = list(dict.fromkeys(supplies_of_size(package.dims)))
    if len(found) == 1:
        _take_box(package, found[0])
        return True
    package.status = "unmatched"
    package.note = (
        "No shipping supply has this size" if not found
        else "Several shipping supplies have this size: " + ", ".join(s.name for s in found)
    )[:255]
    return False


def record_packages(orders, started_at):
    """Take one shipping supply off for every new Shopify shipping label.

    `orders` come from ShopifyClient.shipping_labels / order_shipping_labels.
    Labels bought before `started_at` (when this began) are skipped: those
    orders took their box when they sold. A label not yet on an active
    shipment is left for next time; one recorded earlier whose shipment is now
    cancelled (voided label) puts its box back. Safe to call repeatedly.
    Returns {"taken": n, "unmatched": n, "returned": n}.
    """
    start = _parse_time(started_at)
    counts = {"taken": 0, "unmatched": 0, "returned": 0}
    for order in orders:
        active = set(order.get("active_tracking") or [])
        for label in order.get("labels") or []:
            tracking = label["tracking"]
            package = db.session.scalar(select(ShippedPackage).where(ShippedPackage.tracking_number == tracking))
            if package is not None:
                if package.status == "taken" and tracking not in active:
                    change_stock(package.item, 1, "shipped", order_id=package.shopify_order_id,
                                 reference=package.order_name,
                                 note=f"Shipping label {tracking} voided: box put back")
                    package.status, package.note = "voided", "Label voided, box put back"
                    counts["returned"] += 1
                elif package.status == "unmatched" and tracking not in active:
                    package.status, package.note = "voided", "Label voided"
                continue
            label_at = _parse_time(label.get("label_at"))
            if start and label_at and label_at < start:
                continue
            if tracking not in active:
                continue
            dims = label.get("dims")
            package = ShippedPackage(
                tracking_number=tracking[:120],
                shopify_order_id=str(order["id"]),
                order_name=order.get("name"),
                size=(label.get("size") or "")[:120],
                length=dims[0] if dims else None,
                width=dims[1] if dims else None,
                height=dims[2] if dims else None,
                label_at=label_at,
            )
            db.session.add(package)
            counts["taken" if _match(package) else "unmatched"] += 1
    db.session.commit()
    return counts


def rematch_packages():
    """Try unmatched packages again (e.g. after adding sizes to supplies)."""
    pending = db.session.scalars(select(ShippedPackage).where(ShippedPackage.status == "unmatched")).all()
    taken = sum(1 for p in pending if _match(p))
    db.session.commit()
    return taken, len(pending) - taken


def assign_package(package, supply):
    """Say which supply an unmatched package used, and take it off."""
    if package.status != "unmatched" or not supply.is_supply:
        return False
    _take_box(package, supply.stock_root)
    db.session.commit()
    return True


def cancel_order(order):
    """Put back stock that an order took. Safe to call more than once."""
    order_id = str(order["id"])
    record = db.session.scalar(
        select(ProcessedOrder).where(ProcessedOrder.shopify_order_id == order_id).with_for_update()
    )
    if record is None or record.status == "cancelled":
        return "nothing to restock"
    moves = db.session.scalars(
        select(Movement).where(Movement.order_id == order_id, Movement.reason == "sale")
    ).all()
    for move in moves:
        change_stock(
            move.item,
            -move.delta,
            "cancel",
            order_id=order_id,
            reference=record.order_name,
            note="Order cancelled",
        )
    record.status = "cancelled"
    db.session.commit()
    return f"restocked {len(moves)} movement(s)"
