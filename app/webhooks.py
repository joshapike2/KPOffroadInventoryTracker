import json
import logging

from flask import Blueprint, abort, current_app, request

from . import packages
from .inventory import apply_order, cancel_order
from .shopify import ShopifyClient, ShopifyError, normalize_shop, verify_webhook

bp = Blueprint("webhooks", __name__, url_prefix="/webhooks/shopify")
log = logging.getLogger(__name__)


def _verified_payload():
    cfg = current_app.config
    if not verify_webhook(
        request.get_data(),
        request.headers.get("X-Shopify-Hmac-Sha256"),
        cfg["SHOPIFY_WEBHOOK_SECRET"],
    ):
        abort(401)
    shop = normalize_shop(request.headers.get("X-Shopify-Shop-Domain", ""))
    expected = normalize_shop(cfg["SHOPIFY_SHOP"])
    if expected and shop and shop != expected:
        abort(401)
    return json.loads(request.get_data())


@bp.post("/orders-create")
def orders_create():
    order = _verified_payload()
    result = apply_order(order, source="webhook")
    log.info("orders/create %s: %s", order.get("name"), result)
    return {"result": result}


@bp.post("/orders-cancelled")
def orders_cancelled():
    order = _verified_payload()
    result = cancel_order(order)
    log.info("orders/cancelled %s: %s", order.get("name"), result)
    return {"result": result}


@bp.post("/orders-updated")
def orders_updated():
    """An order changed. If its shipments show a tracking number this app hasn't
    handled (a new label) or one that's gone (a voided label), read the order's
    shipping labels and take or put back the boxes. Later updates act as
    retries in case the label wasn't on the order's timeline yet."""
    order = _verified_payload()
    order_id = order.get("id")
    if not order_id or not packages.needs_check(order):
        return {"result": "nothing to check"}
    try:
        counts = packages.sync_order(ShopifyClient.from_config(), order_id)
    except ShopifyError as e:
        # Answer OK anyway: Sync orders catches up, and repeated failures would
        # make Shopify drop the webhook.
        log.warning("orders/updated %s: couldn't read labels: %s", order_id, e)
        return {"result": "couldn't read labels"}
    log.info("orders/updated %s: %s", order_id, counts)
    return {"result": counts}
