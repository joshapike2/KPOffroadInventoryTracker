import base64
import hashlib
import hmac
import json
import os

import pytest

from app import create_app
from app.inventory import apply_order, build, cancel_order
from app.models import BomLine, Brand, Item, Movement, db

SECRET = "test-secret"


@pytest.fixture
def app(tmp_path):
    # Set TEST_DATABASE_URL to run against Postgres instead of a throwaway SQLite file.
    # Every table in that database is dropped and recreated for each test.
    pg = os.environ.get("TEST_DATABASE_URL")
    app = create_app(
        {
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": pg or f"sqlite:///{tmp_path / 'test.db'}",
            "SHOPIFY_WEBHOOK_SECRET": SECRET,
            "SHOPIFY_SHOP": "my-shop",
            "SHOPIFY_PUSH_STOCK": False,
            "APP_PASSWORD": "",
        }
    )
    with app.app_context():
        if pg:
            db.drop_all()
            db.create_all()
        yield app
        db.session.remove()
        if pg:
            db.engine.dispose()


@pytest.fixture
def client(app):
    return app.test_client()


def make(name, on_hand=0, **kw):
    item = Item(name=name, on_hand=on_hand, **kw)
    db.session.add(item)
    db.session.commit()
    return item


def order(oid, *lines, cancelled=False):
    return {
        "id": oid,
        "name": f"#{oid}",
        "cancelled_at": "2026-01-01T00:00:00Z" if cancelled else None,
        "line_items": [
            {"variant_id": v, "sku": s, "quantity": q} for (v, s, q) in lines
        ],
    }


def signed_post(client, path, payload, secret=SECRET, shop="my-shop.myshopify.com"):
    body = json.dumps(payload).encode()
    sig = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return client.post(
        path,
        data=body,
        headers={
            "X-Shopify-Hmac-Sha256": sig,
            "X-Shopify-Shop-Domain": shop,
            "Content-Type": "application/json",
        },
    )


def test_order_deducts_by_variant_and_sku(app):
    a = make("Bolt Shanker", 10, shopify_variant_id="111")
    b = make("Koozie", 5, sku="KOOZ-1")
    assert apply_order(order(1, (111, None, 2), (999, "kooz-1", 3))) == "applied 2 line(s)"
    assert (a.on_hand, b.on_hand) == (8, 2)


def test_duplicate_order_only_counted_once(app):
    a = make("Bolt Shanker", 10, shopify_variant_id="111")
    apply_order(order(1, (111, None, 2)))
    assert apply_order(order(1, (111, None, 2))) == "duplicate"
    assert a.on_hand == 8


def test_drop_ship_brand_and_unknown_items_ignored(app):
    drop = Brand(name="Culwell Fabrication", stocked=False)
    db.session.add(drop)
    db.session.commit()
    a = make("Bedcage", 3, shopify_variant_id="222", brand=drop)
    assert apply_order(order(2, (222, None, 1), (333, "NOPE", 1))) == "applied 0 line(s)"
    assert a.on_hand == 3


def test_product_setting_overrides_brand(app, client):
    drop = Brand(name="Culwell Fabrication", stocked=False)
    ours = Brand(name="Our Shop", stocked=True)
    db.session.add_all([drop, ours])
    db.session.commit()
    stocked_from_drop = make("Hanger Kit", 5, shopify_variant_id="1", brand=drop, stocked=True)
    dropped_from_ours = make("Big Bumper", 5, shopify_variant_id="2", brand=ours, stocked=False)
    follows = make("Koozie", 5, shopify_variant_id="3", brand=ours)
    apply_order(order(10, (1, None, 1), (2, None, 1), (3, None, 1)))
    assert (stocked_from_drop.on_hand, dropped_from_ours.on_hand, follows.on_hand) == (4, 5, 4)
    tracked_page = client.get("/items").data
    assert b"Hanger Kit" in tracked_page and b"Big Bumper" not in tracked_page
    assert b"Big Bumper" in client.get("/items?show=dropship").data
    # Bulk: mark the bumper stocked, then put the hanger kit back to the brand default.
    client.post("/items/bulk", data={"ids": [dropped_from_ours.id], "action": "stock"})
    client.post("/items/bulk", data={"ids": [stocked_from_drop.id], "action": "brand"})
    db.session.expire_all()
    assert dropped_from_ours.tracked and not stocked_from_drop.tracked
    # Edit form setting.
    client.post(f"/items/{follows.id}/edit", data={"kind": "product", "name": "Koozie", "stocked": "no"})
    db.session.expire_all()
    assert follows.stocked is False


def test_database_url_forms(monkeypatch):
    from app import _database_url

    base = "postgresql://user:pw@ep-x.neon.tech/neondb?sslmode=require"
    want = "postgresql+psycopg://user:pw@ep-x.neon.tech/neondb?sslmode=require"
    for raw in [base, " " + base + " ", f"'{base}'", f"psql '{base}'", base.replace("postgresql", "postgres", 1)]:
        monkeypatch.setenv("DATABASE_URL", raw)
        assert _database_url() == want, raw
    monkeypatch.setenv("DATABASE_URL", "https://console.neon.tech/app/projects/x")
    with pytest.raises(RuntimeError) as err:
        _database_url()
    assert "starts with 'https'" in str(err.value) and "console.neon.tech" not in str(err.value)


def test_old_database_gets_new_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, kind VARCHAR(10) NOT NULL, name VARCHAR(255) NOT NULL)")
    con.commit()
    con.close()
    create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}"})
    cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(item)")]
    assert "stocked" in cols


def test_made_to_order_uses_parts(app):
    bearing = make("Bearing", 20, kind="part")
    seal = make("Seal", 20, kind="part")
    kit = make("Rear Axle Service Kit", 0, shopify_variant_id="444", made_to_order=True)
    kit.components = [BomLine(component=bearing, quantity=2), BomLine(component=seal, quantity=1)]
    db.session.commit()
    apply_order(order(3, (444, None, 3)))
    assert (kit.on_hand, bearing.on_hand, seal.on_hand) == (0, 14, 17)


def test_cancel_restocks_once(app):
    a = make("Bolt Shanker", 10, shopify_variant_id="111")
    apply_order(order(4, (111, None, 4)))
    cancel_order({"id": 4})
    cancel_order({"id": 4})
    assert a.on_hand == 10
    reasons = [m.reason for m in db.session.query(Movement).order_by(Movement.id)]
    assert reasons == ["sale", "cancel"]


def test_already_cancelled_order_not_applied(app):
    a = make("Bolt Shanker", 10, shopify_variant_id="111")
    apply_order(order(5, (111, None, 4), cancelled=True))
    assert a.on_hand == 10


def test_build_moves_parts_into_finished_stock(app):
    plate = make("Plate", 10, kind="part")
    kit = make("Alignment Kit", 1)
    kit.components = [BomLine(component=plate, quantity=4)]
    db.session.commit()
    build(kit, 2)
    db.session.commit()
    assert (kit.on_hand, plate.on_hand, kit.buildable) == (3, 2, 0)


def test_webhook_requires_valid_signature(app, client):
    a = make("Bolt Shanker", 10, shopify_variant_id="111")
    payload = order(6, (111, None, 1))
    assert signed_post(client, "/webhooks/shopify/orders-create", payload, secret="wrong").status_code == 401
    assert signed_post(client, "/webhooks/shopify/orders-create", payload, shop="other.myshopify.com").status_code == 401
    assert a.on_hand == 10
    resp = signed_post(client, "/webhooks/shopify/orders-create", payload)
    assert resp.status_code == 200
    db.session.expire_all()
    assert a.on_hand == 9
    signed_post(client, "/webhooks/shopify/orders-cancelled", payload)
    db.session.expire_all()
    assert a.on_hand == 10


def test_pages_render(app, client):
    part = make("Plate", 2, kind="part", reorder_point=5)
    kit = make("Alignment Kit", 1)
    kit.components = [BomLine(component=part, quantity=1)]
    db.session.add(Brand(name="Rad Fab Design", stocked=False))
    db.session.commit()
    for path in ["/", "/items", "/items?show=low", "/items?show=all", f"/items/{kit.id}",
                 f"/items/{part.id}", f"/items/{kit.id}/edit", "/items/new", "/brands",
                 "/activity", "/shopify"]:
        assert client.get(path).status_code == 200, path


def test_ui_stock_actions(app, client):
    part = make("Plate", 10, kind="part")
    resp = client.post("/items/new", data={"kind": "product", "name": "Kit", "sku": "K1", "on_hand": "2"})
    assert resp.status_code == 302
    kit = db.session.query(Item).filter_by(sku="K1").one()
    client.post(f"/items/{kit.id}/bom", data={"component_id": part.id, "quantity": 3})
    client.post(f"/items/{kit.id}/stock", data={"action": "build", "qty": 2})
    client.post(f"/items/{kit.id}/stock", data={"action": "count", "qty": 7})
    client.post(f"/items/{part.id}/stock", data={"action": "receive", "qty": 5})
    db.session.expire_all()
    assert (kit.on_hand, part.on_hand) == (7, 9)


def test_parts_list_on_product_form(app, client):
    bearing = make("Bearing", 10, kind="part")
    seal = make("Seal", 10, kind="part")
    page = client.get("/items/new")
    assert b"Choose a part" in page.data and b"Bearing" in page.data
    client.post("/items/new", data={
        "kind": "product", "name": "Service Kit", "sku": "SK", "bom_present": "1",
        "bom_component": [str(bearing.id), str(seal.id), ""], "bom_qty": ["2", "1", "1"],
    })
    kit = db.session.query(Item).filter_by(sku="SK").one()
    assert {(l.component.name, l.quantity) for l in kit.components} == {("Bearing", 2), ("Seal", 1)}
    # Edit: change bearing qty, drop seal, and same part twice adds up.
    client.post(f"/items/{kit.id}/edit", data={
        "kind": "product", "name": "Service Kit", "sku": "SK", "bom_present": "1",
        "bom_component": [str(bearing.id), str(bearing.id)], "bom_qty": ["3", "1"],
    })
    db.session.expire_all()
    assert [(l.component.name, l.quantity) for l in kit.components] == [("Bearing", 4)]
    assert client.get(f"/items/{kit.id}/edit").status_code == 200


def test_infinite_options_use_option_parts(app, client):
    from app.models import OptionRule, OrderLine

    kit = make("Alignment Kit", 0, shopify_variant_id="500", made_to_order=True)
    hardware = make("Hardware Pack", 50, kind="part")
    bracket_5g = make("5G4R Bracket Set", 10, kind="part")
    bracket_3g = make("3G4R Bracket Set", 10, kind="part")
    tool = make("Alignment Tool", 10, kind="part")
    kit.components = [BomLine(component=hardware, quantity=1)]
    kit.option_rules = [
        OptionRule(option_name="Vehicle", option_value="5th Gen 4Runner", component=bracket_5g, quantity=1),
        OptionRule(option_name="Vehicle", option_value="3rd Gen 4Runner", component=bracket_3g, quantity=1),
        OptionRule(option_name="Add-ons", option_value="Alignment Tool", component=tool, quantity=1),
    ]
    db.session.commit()
    payload = {
        "id": 900, "name": "#1900", "cancelled_at": None,
        "line_items": [{
            "variant_id": 500, "sku": None, "quantity": 2, "name": "Alignment Kit",
            "properties": [
                {"name": "Vehicle", "value": "5th gen 4runner"},  # case differs
                {"name": "Add-ons", "value": "Alignment Tool, Decal"},  # checkbox list
                {"name": "_io_order_group", "value": "abc"},  # hidden app field
                {"name": "Engraving", "value": ""},
            ],
        }],
    }
    resp = signed_post(client, "/webhooks/shopify/orders-create", payload)
    assert resp.status_code == 200
    db.session.expire_all()
    assert (hardware.on_hand, bracket_5g.on_hand, bracket_3g.on_hand, tool.on_hand) == (48, 8, 10, 8)
    line = db.session.query(OrderLine).one()
    assert line.properties == [["Vehicle", "5th gen 4runner"], ["Add-ons", "Alignment Tool, Decal"]]

    page = client.get("/orders").data
    assert b"5th gen 4runner" in page and b"#1900" in page
    csv_text = client.get("/orders.csv").data.decode()
    assert "Vehicle" in csv_text.splitlines()[0] and "5th gen 4runner" in csv_text
    detail = client.get(f"/items/{kit.id}").data
    assert b"Option parts" in detail and b'<option value="Vehicle">' in detail

    signed_post(client, "/webhooks/shopify/orders-cancelled", payload)
    db.session.expire_all()
    assert (hardware.on_hand, bracket_5g.on_hand, tool.on_hand) == (50, 10, 10)


def test_option_rule_ui(app, client):
    kit = make("Alignment Kit", 0)
    part = make("Bracket", 5, kind="part")
    client.post(f"/items/{kit.id}/options", data={"option_name": "Vehicle", "option_value": "",
                                                  "component_id": part.id, "quantity": 2})
    db.session.expire_all()
    (rule,) = kit.option_rules
    assert (rule.option_value, rule.quantity) == ("*", 2)
    assert rule.matches([["vehicle", "Anything"]]) == "Anything"
    client.post(f"/items/{kit.id}/options/{rule.id}/delete")
    db.session.expire_all()
    assert kit.option_rules == []


class RecordingShopify:
    def __init__(self):
        self.pushed = {}

    def primary_location_id(self):
        return "1"

    def set_available(self, inventory_item_id, quantity, location_id):
        self.pushed[inventory_item_id] = quantity


def test_shared_stock_across_variants(app, client, monkeypatch):
    from app import sync

    fake = RecordingShopify()
    monkeypatch.setattr(sync.ShopifyClient, "from_config", classmethod(lambda cls: fake))
    app.config["SHOPIFY_PUSH_STOCK"] = True
    a = make("Solo Double Shear - Tacoma", 6, shopify_variant_id="11", shopify_inventory_item_id="911", reorder_point=3)
    b = make("Solo Double Shear - 4Runner", 6, shopify_variant_id="12", shopify_inventory_item_id="912")
    c = make("Solo Double Shear - FJ", 2, shopify_variant_id="13", shopify_inventory_item_id="913")

    page = client.post("/items/bulk", data={"ids": [a.id, b.id, c.id], "action": "link"})
    assert b"Whose count should the group keep?" in page.data
    client.post("/items/link", data={"ids": [a.id, b.id, c.id], "source_id": a.id, "mode": "keep"})
    db.session.expire_all()
    assert (a.on_hand, b.on_hand, c.on_hand) == (6, 6, 6)
    assert fake.pushed == {"911": 6, "912": 6, "913": 6}

    # Selling any variant lowers the shared count, and the other listings are pushed.
    fake.pushed.clear()
    signed_post(client, "/webhooks/shopify/orders-create", order(300, (12, None, 2), (13, None, 1)))
    db.session.expire_all()
    assert (a.on_hand, b.on_hand, c.on_hand) == (3, 3, 3)
    assert fake.pushed == {"911": 3, "912": 3, "913": 3}
    assert a.low and not b.low  # reported once, on the source
    signed_post(client, "/webhooks/shopify/orders-cancelled", order(300))
    db.session.expire_all()
    assert (a.on_hand, c.on_hand) == (6, 6)

    # Manual changes on a linked item change the group.
    client.post(f"/items/{b.id}/stock", data={"action": "count", "qty": 10})
    db.session.expire_all()
    assert (a.on_hand, b.on_hand, c.on_hand) == (10, 10, 10)
    assert b"Shares stock with" in client.get(f"/items/{b.id}").data
    assert b"This count is shared with" in client.get(f"/items/{a.id}").data
    assert b"shared stock" in client.get("/items").data

    # Unlink gives an item its own count again.
    client.post(f"/items/{c.id}/unlink")
    client.post(f"/items/{c.id}/stock", data={"action": "remove", "qty": 4})
    db.session.expire_all()
    assert (a.on_hand, c.on_hand) == (10, 6)


def test_stock_from_shared_parts(app, client, monkeypatch):
    from app import sync

    fake = RecordingShopify()
    monkeypatch.setattr(sync.ShopifyClient, "from_config", classmethod(lambda cls: fake))
    app.config["SHOPIFY_PUSH_STOCK"] = True
    nuts = make("Nut", 3, kind="part")
    plate = make("Plate", 10, kind="part")
    a = make("Bracket A", 0, shopify_variant_id="31", shopify_inventory_item_id="931", made_to_order=True)
    b = make("Bracket B", 0, shopify_variant_id="32", shopify_inventory_item_id="932", made_to_order=True)
    plain = make("T-Shirt", 5, shopify_variant_id="33", shopify_inventory_item_id="933")
    a.components = [BomLine(component=nuts, quantity=3), BomLine(component=plate, quantity=1)]
    b.components = [BomLine(component=nuts, quantity=3)]
    db.session.commit()

    # 3 nuts: each product can be made once (a floating pool).
    assert (a.available, b.available) == (1, 1)
    assert [l.component.name for l in a.limiting_parts] == ["Nut"]

    # Selling A uses the nuts, so both go to 0 and both are pushed to Shopify.
    # The T-shirt (sold too) isn't pushed: Shopify already lowered it.
    signed_post(client, "/webhooks/shopify/orders-create", order(400, (31, None, 1), (33, None, 1)))
    db.session.expire_all()
    assert (nuts.on_hand, plate.on_hand, a.available, b.available, plain.on_hand) == (0, 9, 0, 0, 4)
    assert fake.pushed == {"931": 0, "932": 0}
    dash = client.get("/").data
    assert b"Products out of stock" in dash and b"Short on Nut (0/3)" in dash

    # Receiving nuts updates every product that uses them.
    fake.pushed.clear()
    client.post(f"/items/{nuts.id}/stock", data={"action": "receive", "qty": 7})
    db.session.expire_all()
    assert (a.available, b.available) == (2, 2)
    assert fake.pushed == {"931": 2, "932": 2}
    page = client.get(f"/items/{a.id}").data
    assert b"worked out from parts" in page and b"Limited by" in page
    assert b"from parts" in client.get("/items").data

    # Cancelling restores the nuts and the plate.
    signed_post(client, "/webhooks/shopify/orders-cancelled", order(400))
    db.session.expire_all()
    assert (nuts.on_hand, plate.on_hand) == (10, 10)


def test_link_add_counts_and_parts(app, client):
    from app.inventory import link_stock

    left = make("Bracket L", 4, kind="part")
    right = make("Bracket R", 3, kind="part")
    link_stock([left, right], left, add_counts=True)
    db.session.commit()
    assert (left.on_hand, right.on_hand) == (7, 7)
    # A parts list that uses the linked part draws from the shared count.
    kit = make("Kit", 0)
    kit.components = [BomLine(component=right, quantity=2)]
    db.session.commit()
    build(kit, 2)
    db.session.commit()
    assert (left.on_hand, right.on_hand, kit.on_hand) == (3, 3, 2)
    # Linking via the edit form.
    other = make("Bracket L (old SKU)", 9, kind="part")
    # Linking via the edit form: adding an item that's already in a group brings the group.
    client.post(f"/items/{other.id}/edit", data={"kind": "part", "name": other.name, "share_present": "1",
                                                 "share_ids": [str(left.id)], "share_add_counts": "0"})
    db.session.expire_all()
    assert {i.id for i in other.stock_group} == {other.id, left.id, right.id}
    assert (left.on_hand, right.on_hand, other.on_hand) == (9, 9, 9)  # kept this item's count
    form = client.get(f"/items/{other.id}/edit").data
    assert b'id="lf-q"' in form and b'id="lf-brand"' in form and b"+ Add another item" in form
    assert form.count(b'class="row share-row"') == 2 + 1  # two linked rows + the template row
    assert f'value="{left.id}" data-kind="part" data-brand="none" data-search="bracket l"'.encode() in form


def test_edit_form_shares_with_several_items(app, client):
    def save(item, ids, add="0"):
        client.post(f"/items/{item.id}/edit", data={
            "kind": "product", "name": item.name, "share_present": "1",
            "share_ids": [str(i.id) for i in ids] + [""], "share_add_counts": add})
        db.session.expire_all()

    a = make("Double Shear A", 5)
    b = make("Double Shear B", 2)
    c = make("Double Shear C", 1)
    d = make("Double Shear D", 4)
    save(a, [b, c, d], add="1")
    assert (a.on_hand, b.on_hand, c.on_hand, d.on_hand) == (12, 12, 12, 12)
    assert {s.id for s in a.sharers} == {b.id, c.id, d.id}

    # From a linked item's page: drop C, keep the rest.
    save(b, [a, d])
    assert c.stock_source_id is None and c.on_hand == 12
    assert {s.id for s in a.sharers} == {b.id, d.id}

    # From B again: remove A, the item holding the count. B takes over with D; A goes solo.
    save(b, [d])
    assert b.stock_source_id is None and d.stock_source_id == b.id and a.stock_source_id is None
    assert not a.sharers
    client.post(f"/items/{d.id}/stock", data={"action": "remove", "qty": 2})
    db.session.expire_all()
    assert (a.on_hand, b.on_hand, d.on_hand) == (12, 10, 10)

    # Saving with no change does nothing; clearing the list unlinks everything.
    save(b, [d])
    assert d.stock_source_id == b.id
    save(b, [])
    assert d.stock_source_id is None


class FakeShopify:
    def variants(self):
        return [
            {"variant_id": "1", "inventory_item_id": "91", "tracked": True, "sku": "BS-1",
             "title": "Bolt Shanker", "vendor": "Our Shop", "status": "ACTIVE", "quantity": 12},
            {"variant_id": "2", "inventory_item_id": "92", "tracked": True, "sku": None,
             "title": "Koozie - Black", "vendor": "Our Shop", "status": "ACTIVE", "quantity": 0},
            {"variant_id": "3", "inventory_item_id": "93", "tracked": False, "sku": "BC",
             "title": "Bedcage", "vendor": "Culwell Fabrication", "status": "ACTIVE", "quantity": 0},
        ]

    def orders_since(self, since):
        o = order(77, (1, None, 2), (3, None, 1))
        o["line_items"][0]["properties"] = [{"key": "Finish", "value": "Black"}]
        return [o]


def test_shopify_import_and_sync(app, client, monkeypatch):
    from app import views

    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: FakeShopify()))
    existing = make("Koozie (black)", 40)  # linked by... nothing; stays separate
    page = client.post("/shopify/import")
    assert b"Culwell Fabrication" in page.data
    shown = ["1", "2", "3"]
    # Stock the Bolt Shanker only; the Koozie and the Bedcage are drop-shipped.
    client.post("/shopify/import/apply", data={"shown_variant": shown, "stock_variant": ["1"]})
    brands = {b.name: b.stocked for b in db.session.query(Brand)}
    assert brands == {"Our Shop": False, "Culwell Fabrication": False}
    shanker = db.session.query(Item).filter_by(shopify_variant_id="1").one()
    assert shanker.on_hand == 12 and shanker.sku == "BS-1" and shanker.tracked
    assert db.session.query(Item).filter(Item.shopify_variant_id.in_(["2", "3"])).count() == 0
    # Re-running doesn't duplicate or reset counts; unticking marks it drop-shipped.
    client.post("/shopify/import/apply", data={"shown_variant": shown, "stock_variant": ["1"]})
    assert db.session.query(Item).filter_by(shopify_variant_id="1").count() == 1
    client.post("/shopify/import/apply", data={"shown_variant": shown, "stock_variant": []})
    db.session.expire_all()
    assert not shanker.tracked and shanker.on_hand == 12
    client.post("/shopify/import/apply", data={"shown_variant": shown, "stock_variant": ["1"]})
    db.session.expire_all()
    assert shanker.tracked
    client.post("/shopify/sync-orders")
    client.post("/shopify/sync-orders")
    db.session.expire_all()
    assert shanker.on_hand == 10
    assert existing.on_hand == 40
    assert b"Finish" in client.get("/orders").data


def test_login_required_when_password_set(tmp_path):
    app = create_app({"TESTING": True, "APP_PASSWORD": "pw",
                      "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'x.db'}"})
    c = app.test_client()
    assert c.get("/items").status_code == 302
    assert c.post("/login", data={"password": "nope"}).status_code == 200
    c.post("/login", data={"password": "pw"})
    assert c.get("/items").status_code == 200
    # Webhooks stay reachable (they are protected by their signature instead).
    assert c.post("/webhooks/shopify/orders-create", data=b"{}").status_code == 401
