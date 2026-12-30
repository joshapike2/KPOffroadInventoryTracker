"""Shopify Admin GraphQL API client and webhook verification."""

import base64
import hashlib
import hmac
import json
import re
import time

import requests
from flask import current_app


class ShopifyError(Exception):
    pass


_TOKEN_CACHE = {}  # (shop, client_id) -> (token, expires_at)


def verify_webhook(raw_body, hmac_header, secret):
    if not (hmac_header and secret):
        return False
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), hmac_header)


def normalize_shop(shop):
    """'https://My-Store.myshopify.com/admin' or 'my-store' -> 'my-store.myshopify.com'."""
    shop = (shop or "").strip().lower()
    for prefix in ("https://", "http://"):
        if shop.startswith(prefix):
            shop = shop[len(prefix):]
    shop = shop.split("/", 1)[0]
    if shop and "." not in shop:
        shop += ".myshopify.com"
    return shop


def gid_number(gid):
    """'gid://shopify/ProductVariant/123' -> '123'."""
    return str(gid).rsplit("/", 1)[-1] if gid else None


_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*[×xX]\s*(\d+(?:\.\d+)?)\s*[×xX]\s*(\d+(?:\.\d+)?)\s*(in|cm)\b")


def _text_of(node):
    """All the plain text inside a piece of a timeline entry's details."""
    if isinstance(node, list):
        return " ".join(t for t in (_text_of(n) for n in node) if t)
    if isinstance(node, dict):
        if node.get("type") == "text":
            return str(node.get("content") or "")
        return _text_of(node.get("content"))
    return ""


def _key_values(node, out):
    if isinstance(node, list):
        for n in node:
            _key_values(n, out)
    elif isinstance(node, dict):
        if node.get("type") == "key_value_pair":
            out[_text_of(node.get("key")).strip().lower()] = _text_of(node.get("value")).strip()
        else:
            for value in node.values():
                _key_values(value, out)
    return out


def parse_label_details(additional_content):
    """Read a 'purchased a shipping label' timeline entry's details.

    Shopify doesn't offer the label's package through the API, but the order
    timeline shows it, e.g. "Weight and size: 8.75 × 5.5 × 1.75 in • 4.85 lb".
    Returns {"tracking", "size", "dims" (inches, or None), "carrier", "items"}.
    """
    try:
        data = json.loads(additional_content) if isinstance(additional_content, str) else additional_content
    except ValueError:
        data = None
    kv = _key_values(data, {}) if data else {}
    size = kv.get("weight and size") or next((v for k, v in kv.items() if "size" in k), "")
    dims = None
    m = _SIZE.search(size)
    if m:
        dims = tuple(float(m.group(i)) / (2.54 if m.group(4) == "cm" else 1) for i in (1, 2, 3))
    return {
        "tracking": kv.get("tracking number", "").strip(),
        "size": size,
        "dims": dims,
        "carrier": kv.get("carrier", ""),
        "items": kv.get("items in shipment", ""),
    }


class ShopifyClient:
    def __init__(self, shop, api_version, token=None, client_id=None, client_secret=None):
        if not shop:
            raise ShopifyError("SHOPIFY_SHOP is not set.")
        if not (token or (client_id and client_secret)):
            raise ShopifyError(
                "Set SHOPIFY_ADMIN_TOKEN, or SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET."
            )
        self.shop = normalize_shop(shop)
        self.api_version = api_version
        self._static_token = (token or "").strip()
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()

    @classmethod
    def from_config(cls):
        c = current_app.config
        return cls(
            c["SHOPIFY_SHOP"],
            c["SHOPIFY_API_VERSION"],
            token=c["SHOPIFY_ADMIN_TOKEN"],
            client_id=c["SHOPIFY_CLIENT_ID"],
            client_secret=c["SHOPIFY_CLIENT_SECRET"],
        )

    def _access_token(self):
        if self._static_token:
            return self._static_token
        cached = _TOKEN_CACHE.get((self.shop, self.client_id))
        if cached and time.time() < cached[1] - 60:
            return cached[0]
        # Client-credentials grant for apps made in the Shopify Dev Dashboard.
        resp = requests.post(
            f"https://{self.shop}/admin/oauth/access_token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            timeout=20,
        )
        if resp.status_code != 200:
            detail = resp.text.strip()[:300] or "no details given"
            raise ShopifyError(
                f"Shopify refused the access token request for {self.shop} "
                f"({resp.status_code}: {detail}). Check that: the app version with its scopes is "
                "released and installed on this store; the app belongs to the same Shopify "
                "organization as the store; SHOPIFY_SHOP is the store's .myshopify.com address; "
                "and the client ID and secret are copied exactly."
            )
        data = resp.json()
        token = data["access_token"]
        _TOKEN_CACHE[(self.shop, self.client_id)] = (
            token,
            time.time() + int(data.get("expires_in", 3600)),
        )
        return token

    def graphql(self, query, variables=None):
        # This app only reads from the store. Refuse anything that would change it.
        if "mutation" in query and "webhookSubscriptionCreate(" not in query:
            raise ShopifyError("This app is read-only and doesn't make changes in Shopify.")
        resp = requests.post(
            f"https://{self.shop}/admin/api/{self.api_version}/graphql.json",
            json={"query": query, "variables": variables or {}},
            headers={"X-Shopify-Access-Token": self._access_token()},
            timeout=30,
        )
        if resp.status_code != 200:
            raise ShopifyError(f"Shopify returned {resp.status_code}: {resp.text[:300]}")
        body = resp.json()
        if body.get("errors"):
            raise ShopifyError(f"Shopify error: {body['errors']}")
        return body["data"]

    # ---- reads -------------------------------------------------------------

    def shop_name(self):
        return self.graphql("{ shop { name myshopifyDomain } }")["shop"]

    def variants(self):
        """Every product variant in the store, with its vendor."""
        query = """
        query($cursor: String) {
          productVariants(first: 100, after: $cursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id sku title inventoryQuantity
              selectedOptions { name value }
              product { title vendor status }
              inventoryItem { id tracked }
            }
          }
        }"""
        cursor, out = None, []
        while True:
            page = self.graphql(query, {"cursor": cursor})["productVariants"]
            for n in page["nodes"]:
                title = n["product"]["title"]
                if n["title"] and n["title"] != "Default Title":
                    title = f"{title} - {n['title']}"
                out.append(
                    {
                        "variant_id": gid_number(n["id"]),
                        "inventory_item_id": gid_number(n["inventoryItem"]["id"]),
                        "tracked": n["inventoryItem"]["tracked"],
                        "sku": (n["sku"] or "").strip() or None,
                        "title": title,
                        "vendor": (n["product"]["vendor"] or "").strip() or "(no vendor)",
                        "status": n["product"]["status"],
                        "quantity": n["inventoryQuantity"] or 0,
                        # The variant's own options, minus Shopify's placeholder
                        # for products without variants.
                        "options": [
                            [o["name"], o["value"]]
                            for o in n.get("selectedOptions") or []
                            if not (o["name"] == "Title" and o["value"] == "Default Title")
                        ],
                    }
                )
            if not page["pageInfo"]["hasNextPage"]:
                return out
            cursor = page["pageInfo"]["endCursor"]

    def orders_since(self, since_iso):
        """Orders created at or after `since_iso`, in webhook payload shape."""
        query = """
        query($cursor: String, $q: String) {
          orders(first: 50, after: $cursor, query: $q, sortKey: CREATED_AT) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id name cancelledAt
              lineItems(first: 100) {
                nodes { name quantity sku variant { id } customAttributes { key value } }
              }
            }
          }
        }"""
        cursor, out = None, []
        while True:
            page = self.graphql(query, {"cursor": cursor, "q": f"created_at:>='{since_iso}'"})["orders"]
            for n in page["nodes"]:
                out.append(
                    {
                        "id": gid_number(n["id"]),
                        "name": n["name"],
                        "cancelled_at": n["cancelledAt"],
                        "line_items": [
                            {
                                "name": li.get("name"),
                                "quantity": li["quantity"],
                                "sku": li["sku"],
                                "variant_id": gid_number((li.get("variant") or {}).get("id")),
                                "properties": li.get("customAttributes") or [],
                            }
                            for li in n["lineItems"]["nodes"]
                        ],
                    }
                )
            if not page["pageInfo"]["hasNextPage"]:
                return out
            cursor = page["pageInfo"]["endCursor"]

    _OPEN_ORDERS = """
        query($cursor: String) {
          orders(first: 25, after: $cursor, query: "status:open", sortKey: CREATED_AT) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id name createdAt cancelledAt displayFulfillmentStatus
              lineItems(first: 100) {
                nodes { id name sku unfulfilledQuantity variant { id } customAttributes { key value } }
              }
              %s
            }
          }
        }"""
    _PICKUPS = """
              fulfillmentOrders(first: 5) {
                nodes { status deliveryMethod { methodType }
                        lineItems(first: 100) { nodes { remainingQuantity lineItem { id } } } }
              }"""

    def unfulfilled_orders(self):
        """Open orders with something still to pick, oldest first.

        Each line's quantity is what's left to fulfil, minus anything already
        marked Ready for pickup (Shopify shows that as a pickup fulfillment
        order "in progress"). Those go in "ready_for_pickup" instead. If the app
        can't read fulfillment orders, pickups can't be told apart and every
        order has "pickup_unknown" set.
        """
        try:
            return self._unfulfilled_orders(with_pickups=True)
        except ShopifyError as e:
            if "fulfillmentOrders" not in str(e):
                raise
            return self._unfulfilled_orders(with_pickups=False)

    def _unfulfilled_orders(self, with_pickups):
        query = self._OPEN_ORDERS % (self._PICKUPS if with_pickups else "")
        cursor, out = None, []
        while True:
            page = self.graphql(query, {"cursor": cursor})["orders"]
            for n in page["nodes"]:
                if n["cancelledAt"]:
                    continue
                ready = {}  # line item id -> quantity ready for pickup
                fos = (n.get("fulfillmentOrders") or {}).get("nodes", []) if with_pickups else []
                for fo in fos:
                    method = (fo.get("deliveryMethod") or {}).get("methodType")
                    if method == "PICK_UP" and fo["status"] == "IN_PROGRESS":
                        for fli in fo["lineItems"]["nodes"]:
                            key = fli["lineItem"]["id"]
                            ready[key] = ready.get(key, 0) + fli["remainingQuantity"]
                lines, ready_lines = [], []
                for li in n["lineItems"]["nodes"]:
                    left = li["unfulfilledQuantity"]
                    done = min(left, ready.get(li["id"], 0))
                    line = {
                        "name": li.get("name"),
                        "sku": li["sku"],
                        "variant_id": gid_number((li.get("variant") or {}).get("id")),
                        "properties": li.get("customAttributes") or [],
                    }
                    if left - done > 0:
                        lines.append(dict(line, quantity=left - done))
                    if done > 0:
                        ready_lines.append(dict(line, quantity=done))
                if lines or ready_lines:
                    out.append(
                        {
                            "id": gid_number(n["id"]),
                            "name": n["name"],
                            "created_at": n["createdAt"],
                            "status": n["displayFulfillmentStatus"],
                            "line_items": lines,
                            "ready_for_pickup": ready_lines,
                            "pickup_unknown": not with_pickups,
                        }
                    )
            if not page["pageInfo"]["hasNextPage"]:
                return out
            cursor = page["pageInfo"]["endCursor"]

    # ---- shipping labels ----------------------------------------------------

    _LABEL_FIELDS = """
              id name
              fulfillments(first: 20) { status trackingInfo { number } }
              events(first: 60, sortKey: CREATED_AT, reverse: true) {
                nodes { createdAt ... on BasicEvent { action additionalContent } }
              }"""

    def _labels_of(self, n):
        active = {
            (t.get("number") or "").strip()
            for f in n.get("fulfillments") or []
            if f.get("status") not in ("CANCELLED", "ERROR", "FAILURE")
            for t in f.get("trackingInfo") or []
        }
        labels = []
        for e in (n.get("events") or {}).get("nodes", []):
            if e.get("action") != "shipping_label_created_success":
                continue
            details = parse_label_details(e.get("additionalContent"))
            if details["tracking"]:
                labels.append(dict(details, label_at=e["createdAt"]))
        return {
            "id": gid_number(n["id"]),
            "name": n["name"],
            "labels": labels,
            "active_tracking": sorted(t for t in active if t),
        }

    def shipping_labels(self, since_iso):
        """Shipping labels bought in Shopify on orders updated since `since_iso`:
        [{"id", "name", "labels": [...parse_label_details + label_at], "active_tracking"}].
        A label whose tracking number isn't in active_tracking was voided (or
        isn't attached to a shipment yet)."""
        query = """
        query($cursor: String, $q: String) {
          orders(first: 10, after: $cursor, query: $q, sortKey: UPDATED_AT) {
            pageInfo { hasNextPage endCursor }
            nodes { %s }
          }
        }""" % self._LABEL_FIELDS
        cursor, out = None, []
        while True:
            page = self.graphql(query, {"cursor": cursor, "q": f"updated_at:>='{since_iso}'"})["orders"]
            out += [self._labels_of(n) for n in page["nodes"]]
            if not page["pageInfo"]["hasNextPage"]:
                return out
            cursor = page["pageInfo"]["endCursor"]

    def order_shipping_labels(self, order_id):
        """shipping_labels for one order (by numeric id), or None if not found."""
        data = self.graphql(
            "query($id: ID!) { order(id: $id) { %s } }" % self._LABEL_FIELDS,
            {"id": f"gid://shopify/Order/{order_id}"},
        )
        return self._labels_of(data["order"]) if data.get("order") else None

    # ---- order notifications ------------------------------------------------

    def register_webhook(self, topic, url):
        """Ask Shopify to notify this app about orders. Changes nothing in the store,
        and is the only mutation `graphql` lets through."""
        data = self.graphql(
            """
            mutation($topic: WebhookSubscriptionTopic!, $sub: WebhookSubscriptionInput!) {
              webhookSubscriptionCreate(topic: $topic, webhookSubscription: $sub) {
                webhookSubscription { id }
                userErrors { field message }
              }
            }""",
            {"topic": topic, "sub": {"uri": url, "format": "JSON"}},
        )
        # Already registered for this address is fine (the button can be pressed again).
        errors = [e for e in data["webhookSubscriptionCreate"]["userErrors"]
                  if "already been taken" not in (e.get("message") or "")]
        if errors:
            raise ShopifyError("; ".join(e["message"] for e in errors))
