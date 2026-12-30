"""Shipping supplies: read Shopify shipping labels and take the box each one used."""

from datetime import datetime, timedelta, timezone

from . import inventory
from .models import Setting, db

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
