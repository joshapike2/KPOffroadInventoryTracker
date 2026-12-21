import json
import logging

from flask import Blueprint, abort, current_app, request

from .inventory import apply_order, cancel_order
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
