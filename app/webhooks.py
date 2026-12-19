import json
import logging

from flask import Blueprint, abort, current_app, request

from .inventory import apply_order, cancel_order, items_changed_by_order
from .sync import push_counts
from .shopify import normalize_shop, verify_webhook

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


def _push_linked(order):
    """Shopify only changes the variant that sold. Bring up to date the variants
    that share its stock and the parts-based products that use the same parts."""
    try:
        push_counts(items_changed_by_order(order["id"]), include_self=False)
    except Exception:  # never fail the webhook over this; counts here are correct
        log.exception("Could not push shared stock to Shopify for %s", order.get("name"))


@bp.post("/orders-create")
def orders_create():
    order = _verified_payload()
    result = apply_order(order, source="webhook")
    log.info("orders/create %s: %s", order.get("name"), result)
    if result.startswith("applied"):
        _push_linked(order)
    return {"result": result}


@bp.post("/orders-cancelled")
def orders_cancelled():
    order = _verified_payload()
    result = cancel_order(order)
    log.info("orders/cancelled %s: %s", order.get("name"), result)
    if result.startswith("restocked"):
        _push_linked(order)
    return {"result": result}
