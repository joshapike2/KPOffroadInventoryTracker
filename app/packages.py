"""Shipping supplies: read Shopify shipping labels and take the box each one used."""

from datetime import datetime, timedelta, timezone

from . import inventory
from .models import Setting, ShippedPackage, db

_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _now():
    return datetime.now(timezone.utc).strftime(_FMT)


def started_at():
    """When boxes started coming off with shipping labels. Labels bought before
    this are ignored: those orders took their box when they sold."""
    started = Setting.get("packages_started_at")
    if started is None:
        started = _now()
        Setting.put("packages_started_at", started)
        db.session.commit()
    return started


def sync_recent(client):
    """Read labels on orders updated since the last check (with a day's overlap)."""
    started = started_at()
    since = started
    last = Setting.get("last_package_sync")
    if last:
        overlap = datetime.strptime(last, _FMT) - timedelta(days=1)
        since = max(started, overlap.strftime(_FMT))
    now = _now()
    counts = inventory.record_packages(client.shipping_labels(since), started)
    Setting.put("last_package_sync", now)
    db.session.commit()
    return counts


def _active_tracking(order):
    """Tracking numbers on an order webhook's shipments that aren't cancelled."""
    active = set()
    for f in order.get("fulfillments") or []:
        if (f.get("status") or "").lower() in ("cancelled", "error", "failure"):
            continue
        numbers = list(f.get("tracking_numbers") or []) + [f.get("tracking_number")]
        active.update(n.strip() for n in numbers if n and n.strip())
    return active


def needs_check(order):
    """Whether an order update might mean a new or voided shipping label, so
    the order's labels are worth reading. Saves asking Shopify on every update."""
    active = _active_tracking(order)
    known = {
        p.tracking_number: p.status
        for p in db.session.scalars(
            db.select(ShippedPackage).where(ShippedPackage.shopify_order_id == str(order.get("id")))
        )
    }
    if any(t not in known for t in active):
        return True  # a shipment we haven't handled
    return any(status in ("taken", "unmatched") and t not in active for t, status in known.items())


def sync_order(client, order_id):
    """Read the labels on one order (used when Shopify reports a shipment)."""
    info = client.order_shipping_labels(order_id)
    if info is None:
        return {"taken": 0, "unmatched": 0, "returned": 0}
    return inventory.record_packages([info], started_at())


def describe(counts):
    parts = []
    if counts["taken"]:
        parts.append(f"{counts['taken']} box(es) taken off for shipped packages")
    if counts["unmatched"]:
        parts.append(f"{counts['unmatched']} shipped package(s) didn't match a shipping supply size (see Orders)")
    if counts["returned"]:
        parts.append(f"{counts['returned']} box(es) put back for voided labels")
    return "; ".join(parts)
