"""Send this app's counts back to Shopify."""

from flask import current_app
from sqlalchemy import select

from .models import BomLine, db
from .shopify import ShopifyClient


def related(items, include_self=True):
    """Items whose sellable count depends on `items`.

    That's each item's shared-stock group, plus every parts-based product that
    uses any of them. With include_self=False an item on its own (no group) is
    left out; Shopify already adjusted the variant that sold.
    """
    out = {}
    for item in items:
        group = item.stock_group
        if include_self or len(group) > 1:
            for i in group:
                out[i.id] = i
        ids = [i.id for i in group]
        for line in db.session.scalars(select(BomLine).where(BomLine.component_id.in_(ids))):
            if line.product.parts_based:
                for i in line.product.stock_group:
                    out[i.id] = i
    return list(out.values())


def pushable(items):
    return [
        i
        for i in items
        if i.kind == "product"
        and i.shopify_inventory_item_id
        and i.tracked
        and not i.has_sub_variations  # tracked only in this app, never sent to Shopify
        and (i.parts_based or not i.is_made_to_order)
    ]


def push_counts(items, include_self=True):
    """Set Shopify's available quantity for everything `items` affects.

    Returns how many were updated. Raises ShopifyError on failure. Does nothing
    if pushing is turned off.
    """
    if not current_app.config["SHOPIFY_PUSH_STOCK"]:
        return 0
    targets = pushable(related(items, include_self=include_self))
    if not targets:
        return 0
    client = ShopifyClient.from_config()
    location = client.primary_location_id()
    for item in targets:
        client.set_available(item.shopify_inventory_item_id, max(0, item.available), location)
    return len(targets)
