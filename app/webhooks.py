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


@bp.post("/fulfillments")
def fulfillments():
    """A shipment was created or updated: read the order's shipping labels and
    take the box each one used. Updates (label printed, in transit…) act as
    retries in case the label wasn't on the order's timeline yet."""
    fulfillment = _verified_payload()
    order_id = fulfillment.get("order_id")
    if not order_id:
        return {"result": "no order"}
    try:
        counts = packages.sync_order(ShopifyClient.from_config(), order_id)
    except ShopifyError as e:
        # Answer OK anyway: Sync orders catches up, and repeated failures would
        # make Shopify drop the webhook.
        log.warning("fulfillment for order %s: couldn't read labels: %s", order_id, e)
        return {"result": "couldn't read labels"}
    log.info("fulfillment for order %s: %s", order_id, counts)
    return {"result": counts}
