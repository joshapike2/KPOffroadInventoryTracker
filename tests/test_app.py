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


@pytest.fixture(autouse=True)
def shopify_calls(monkeypatch):
    """Records every request to Shopify and refuses it. No test may make one
    unless it replaces this, so stock changes can't reach the store."""
    from app import shopify

    calls = []

    def blocked(url, **kw):
        calls.append((url, kw))
        raise AssertionError(f"Unexpected request to Shopify: {url}")

    monkeypatch.setattr(shopify.requests, "post", blocked)
    yield calls
    assert calls == []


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
            "SHOPIFY_ADMIN_TOKEN": "test-token",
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


def sub_variation(product, name, value, *parts):
    from app.models import OptionSet, OptionSetPart

    s = OptionSet(option_name=name, option_value=value,
                  parts=[OptionSetPart(component=c, quantity=q) for c, q in parts])
    product.stock_root.option_sets.append(s)
    db.session.commit()
    return s


def test_sub_variations_from_infinite_options(app, client):
    from app.models import OrderLine

    kit = make("Alignment Kit", 0, shopify_variant_id="500", shopify_inventory_item_id="9500")
    hardware = make("Hardware Pack", 6, kind="part")
    bracket_5g = make("5G4R Bracket Set", 10, kind="part")
    bracket_3g = make("3G4R Bracket Set", 1, kind="part")
    db.session.commit()
    s5 = sub_variation(kit, "Vehicle", "5th Gen 4Runner", (bracket_5g, 1), (hardware, 2))
    s3 = sub_variation(kit, "Vehicle", "3rd Gen 4Runner", (bracket_3g, 1), (hardware, 2))

    # Each sub-variation's availability comes from its own parts, and they share the hardware.
    assert (s5.available, s3.available) == (3, 1)
    assert [c.name for c, _q in s5.limiting_parts] == ["Hardware Pack"]
    assert kit.has_sub_variations and not kit.parts_based and kit.available == 3

    payload = {
        "id": 900, "name": "#1900", "cancelled_at": None,
        "line_items": [{
            "variant_id": 500, "sku": None, "quantity": 2, "name": "Alignment Kit",
            "properties": [
                {"name": "Vehicle", "value": "5th gen 4runner"},  # case differs
                {"name": "_io_order_group", "value": "abc"},  # hidden app field
            ],
        }],
    }
    assert signed_post(client, "/webhooks/shopify/orders-create", payload).status_code == 200
    db.session.expire_all()
    # Only the chosen sub-variation's parts are used; the product's own count is untouched.
    assert (bracket_5g.on_hand, hardware.on_hand, bracket_3g.on_hand) == (8, 2, 1)
    assert kit.on_hand == 0
    assert (s5.available, s3.available) == (1, 1)
    line = db.session.query(OrderLine).one()
    assert line.option_match == "Vehicle: 5th Gen 4Runner"

    # An order whose option matches no sub-variation uses nothing and is flagged.
    signed_post(client, "/webhooks/shopify/orders-create", {
        "id": 901, "name": "#1901", "cancelled_at": None,
        "line_items": [{"variant_id": 500, "quantity": 1, "properties": [{"name": "Vehicle", "value": "FJ Cruiser"}]}],
    })
    db.session.expire_all()
    assert hardware.on_hand == 2
    page = client.get("/orders").data
    assert b"used Vehicle: 5th Gen 4Runner" in page and b"no sub-variation matched" in page
    assert "(none matched)" in client.get("/orders.csv").data.decode()

    detail = client.get(f"/items/{kit.id}").data
    assert b"Sub-variations" in detail and b"5th Gen 4Runner" in detail and b"(main parts)" in detail
    assert b"sub-variations " in client.get("/items").data

    # Selling the last hardware puts both sub-variations out; the dashboard lists each.
    signed_post(client, "/webhooks/shopify/orders-create", {
        "id": 902, "name": "#1902", "cancelled_at": None,
        "line_items": [{"variant_id": 500, "quantity": 1, "properties": [{"name": "Vehicle", "value": "3rd Gen 4Runner"}]}],
    })
    db.session.expire_all()
    assert (s5.available, s3.available) == (0, 0)
    dash = client.get("/").data.decode()
    assert "Vehicle: 5th Gen 4Runner" in dash and "Vehicle: 3rd Gen 4Runner" in dash and "Hardware Pack (0/2)" in dash

    signed_post(client, "/webhooks/shopify/orders-cancelled", payload)
    db.session.expire_all()
    assert (bracket_5g.on_hand, hardware.on_hand) == (10, 4)


def test_sub_variation_form(app, client):
    kit = make("Alignment Kit", 0)
    a = make("Bracket", 5, kind="part")
    b = make("Bolt", 40, kind="part")
    page = client.get(f"/items/{kit.id}/sub-variations/new").data
    assert b"+ Add part" in page and b'id="pf-q"' in page
    client.post(f"/items/{kit.id}/sub-variations/new", data={
        "option_name": "Vehicle", "option_value": "Tacoma",
        "set_component": [str(a.id), str(b.id), str(b.id), ""], "set_qty": ["1", "4", "2", "1"]})
    db.session.expire_all()
    (s,) = kit.option_sets
    assert {(p.component.name, p.quantity) for p in s.parts} == {("Bracket", 1), ("Bolt", 6)}
    assert s.available == 5

    # Duplicate choice and no parts are refused.
    resp = client.post(f"/items/{kit.id}/sub-variations/new", data={
        "option_name": "vehicle", "option_value": "TACOMA", "set_component": [str(a.id)], "set_qty": ["1"]},
        follow_redirects=True)
    assert b"already a sub-variation" in resp.data
    resp = client.post(f"/items/{kit.id}/sub-variations/new", data={
        "option_name": "Vehicle", "option_value": "4Runner", "set_component": [""], "set_qty": ["1"]})
    assert b"Add at least one part" in resp.data
    db.session.expire_all()
    assert len(kit.option_sets) == 1

    # Edit: drop the bracket, change the bolts; wildcard choice.
    client.post(f"/items/{kit.id}/sub-variations/{s.id}", data={
        "option_name": "Vehicle", "option_value": "", "set_component": [str(b.id)], "set_qty": ["8"]})
    db.session.expire_all()
    assert [(p.component.name, p.quantity) for p in s.parts] == [("Bolt", 8)]
    assert s.option_value == "*" and s.matches([["VEHICLE", "anything"]]) == "anything"
    assert b"any value" in client.get(f"/items/{kit.id}").data
    client.post(f"/items/{kit.id}/sub-variations/{s.id}/delete")
    db.session.expire_all()
    assert kit.option_sets == []


def test_swaps_change_a_sub_variations_parts(app, client):
    from app.models import OptionSetSwap, OrderLine

    kit = make("Alignment Kit", 0, shopify_variant_id="600")
    mild = make("Mild Steel Octagon", 10, kind="part")
    stainless = make("Stainless Octagon", 3, kind="part")
    bracket = make("5G4R Bracket", 20, kind="part")
    tool = make("Alignment Tool", 5, kind="part")
    s = sub_variation(kit, "Vehicle", "5th Gen 4Runner", (bracket, 1), (mild, 2))

    # Set up through the form: a replace swap (same qty) and an add-only swap.
    resp = client.post(f"/items/{kit.id}/sub-variations/{s.id}", data={
        "option_name": "Vehicle", "option_value": "5th Gen 4Runner",
        "set_component": [str(bracket.id), str(mild.id)], "set_qty": ["1", "2"],
        "swap_name": ["Octagons", "Add-ons", ""], "swap_value": ["Stainless", "Alignment Tool", ""],
        "swap_replace": [str(mild.id), "", ""], "swap_with": [str(stainless.id), str(tool.id), ""],
        "swap_qty": ["", "", ""]})
    assert resp.status_code == 302
    db.session.expire_all()
    assert [(w.option_name, w.replace_id, w.with_id, w.quantity) for w in s.swaps] == [
        ("Octagons", mild.id, stainless.id, None), ("Add-ons", None, tool.id, None)]
    # Normal: 10 mild / 2 = 5. With stainless: 3 / 2 = 1.
    assert s.available == 5
    assert [(c["label"], c["available"]) for c in s.swap_choices] == [
        ("Octagons: Stainless", 1), ("Add-ons: Alignment Tool", 5)]
    page = client.get(f"/items/{kit.id}").data
    assert b"replace Mild Steel Octagon with Stainless Octagon (same qty)" in page
    assert b"(3 on hand)" in page and b"can make 1<" in page

    # An order choosing stainless octagons uses stainless instead of mild steel.
    apply_order({"id": 1000, "name": "#2000", "line_items": [{"variant_id": 600, "quantity": 1, "properties": [
        {"name": "Vehicle", "value": "5th Gen 4Runner"}, {"name": "Octagons", "value": "Stainless"}]}]})
    db.session.expire_all()
    assert (bracket.on_hand, mild.on_hand, stainless.on_hand, tool.on_hand) == (19, 10, 1, 5)
    assert db.session.query(OrderLine).one().option_match == "Vehicle: 5th Gen 4Runner + Octagons: Stainless"

    # Without that option the default parts are used; the add-on adds the tool.
    apply_order({"id": 1001, "name": "#2001", "line_items": [{"variant_id": 600, "quantity": 2, "properties": [
        {"name": "Vehicle", "value": "5th Gen 4Runner"}, {"name": "Add-ons", "value": "Alignment Tool, Decal"}]}]})
    db.session.expire_all()
    assert (bracket.on_hand, mild.on_hand, stainless.on_hand, tool.on_hand) == (17, 6, 1, 3)

    # Explicit quantity, and remove-only.
    s.swaps.append(OptionSetSwap(option_name="Hardware", option_value="None", replace_component=bracket))
    db.session.commit()
    parts, applied = s.effective_parts([["Hardware", "none"], ["Octagons", "stainless"]])
    assert sorted((c.name, q) for c, q in parts) == [("Stainless Octagon", 2)]
    assert len(applied) == 2

    # Validation: the replaced part must be in the sub-variation's parts.
    resp = client.post(f"/items/{kit.id}/sub-variations/{s.id}", data={
        "option_name": "Vehicle", "option_value": "5th Gen 4Runner",
        "set_component": [str(bracket.id)], "set_qty": ["1"],
        "swap_name": ["Octagons"], "swap_value": ["Stainless"],
        "swap_replace": [str(mild.id)], "swap_with": [str(stainless.id)], "swap_qty": ["2"]})
    assert b"must be in this sub-variation" in resp.data and b"Octagons" in resp.data
    db.session.expire_all()
    assert len(s.swaps) == 3  # unchanged


def test_swaps_for_one_choice_count_together(app, client):
    """Like the FJ Cruiser kit: stainless swaps two octagon sizes, and a part
    that isn't swapped is what's out of stock."""
    from app.models import OptionSetSwap

    kit = make("FJ Kit", 0, shopify_variant_id="610")
    m20, m20_ss = make("M20 Octagon", 392, kind="part"), make("M20 SS Octagon", 81, kind="part")
    five8, five8_ss = make("5/8 Octagon", 404, kind="part"), make("5/8 SS Octagon", 9, kind="part")
    nut = make("Stover Nut", 0, kind="part")
    s = sub_variation(kit, "Kit", "Octagons and Bolts", (m20, 4), (five8, 4), (nut, 2))
    for old, new in ((m20, m20_ss), (five8, five8_ss)):
        s.swaps.append(OptionSetSwap(option_name="Octagons", option_value="Stainless Steel",
                                     replace_component=old, with_component=new))
    db.session.commit()

    # Plenty of octagons, but no nuts: say so, and still show the octagons on hand.
    (choice,) = s.swap_choices
    assert choice["available"] == 0 and [c.name for c, _ in choice["short"]] == ["Stover Nut"]
    page = client.get(f"/items/{kit.id}").data.decode()
    assert "(81 on hand)" in page and "can make 0<" in page
    assert page.count("short on Stover Nut (0 on hand, needs 2)") == 2  # normal and stainless

    # With nuts, both swaps apply at once, so the 9 small stainless ones are the limit.
    client.post(f"/items/{nut.id}/stock", data={"action": "receive", "qty": 40})
    db.session.expire_all()
    (choice,) = s.swap_choices
    assert (s.available, choice["available"], len(choice["swaps"])) == (20, 2, 2)
    apply_order({"id": 1100, "name": "#2100", "line_items": [{"variant_id": 610, "quantity": 1, "properties": [
        {"name": "Kit", "value": "Octagons and Bolts"}, {"name": "Octagons", "value": "Stainless Steel"}]}]})
    db.session.expire_all()
    assert (m20.on_hand, m20_ss.on_hand, five8.on_hand, five8_ss.on_hand, nut.on_hand) == (392, 77, 404, 5, 38)
    assert s.swap_choices[0]["available"] == 1
    assert b"used Kit: Octagons and Bolts + Octagons: Stainless Steel<" in client.get("/orders").data


def test_default_sub_variation_when_option_not_chosen(app, client):
    from app.models import OptionSetSwap, OrderLine

    plate, key, tool = make("Cam Tab", 40, kind="part"), make("Key", 100, kind="part"), make("Tool", 5, kind="part")
    octagon = make("Octagon", 40, kind="part")
    kit = make("FJ Kit", 0, shopify_variant_id="720")
    cams = sub_variation(kit, "Kit", "Cam Tabs Only", (plate, 4), (key, 16))
    full = sub_variation(kit, "Kit", "Octagons and Bolts Only", (octagon, 4))
    cams.swaps.append(OptionSetSwap(option_name="Alignment Tool", option_value="Yes", with_component=tool))
    db.session.commit()

    # Make Cam Tabs Only the default through the form.
    client.post(f"/items/{kit.id}/sub-variations/{cams.id}", data={
        "option_name": "Kit", "option_value": "Cam Tabs Only", "is_default": "1",
        "set_component": [str(plate.id), str(key.id)], "set_qty": ["4", "16"],
        "swap_name": ["Alignment Tool"], "swap_value": ["Yes"], "swap_replace": [""],
        "swap_with": [str(tool.id)], "swap_qty": [""]})
    db.session.expire_all()
    assert cams.is_default and not full.is_default
    assert b">default</span>" in client.get(f"/items/{kit.id}").data

    def sell(oid, *props):
        apply_order({"id": oid, "name": f"#{oid}", "line_items": [{"variant_id": 720, "quantity": 1,
                     "properties": [{"name": n, "value": v} for n, v in props]}]})
        db.session.expire_all()
        return db.session.query(OrderLine).filter(OrderLine.order.has(shopify_order_id=str(oid))).one().option_match

    # No options at all: Cam Tabs Only.
    assert sell(1) == "Kit: Cam Tabs Only (default)"
    assert (plate.on_hand, key.on_hand, tool.on_hand, octagon.on_hand) == (36, 84, 5, 40)
    # No Kit option, but other options still apply.
    assert sell(2, ("Alignment Tool", "Yes")) == "Kit: Cam Tabs Only (default) + Alignment Tool: Yes"
    assert (plate.on_hand, tool.on_hand) == (32, 4)
    # A Kit choice the app doesn't know is flagged, not defaulted.
    assert sell(3, ("Kit", "Something New")) == ""
    assert plate.on_hand == 32
    # A normal choice is unaffected.
    assert sell(4, ("Kit", "Octagons and Bolts Only")) == "Kit: Octagons and Bolts Only"

    # Making the other one the default unticks this one.
    client.post(f"/items/{kit.id}/sub-variations/{full.id}", data={
        "option_name": "Kit", "option_value": "Octagons and Bolts Only", "is_default": "1",
        "set_component": [str(octagon.id)], "set_qty": ["4"]})
    db.session.expire_all()
    assert full.is_default and not cams.is_default


def test_shopify_variant_options_and_main_parts(app, client, monkeypatch):
    """Spindle kits: four Shopify variants linked together, sharing a main parts
    list, with extra parts added by each variant's own Shopify options."""
    from app import views
    from app.inventory import link_stock
    from app.models import OrderLine

    bearing, seal = make("Wheel Bearing", 20, kind="part"), make("Wheel Seal", 20, kind="part")
    hub, gusset = make("Dorman Hub", 10, kind="part"), make("Spindle Gusset Set", 3, kind="part")
    HUBS, GUSSETS = "Add Dorman Hubs", "Add Heavy Friction Works Spindle Gussets"
    kits = {}
    for vid, h, g in [("61", "No", "No"), ("62", "Yes - Add Hubs", "No"),
                      ("63", "No", "Yes - Add Spindle Gussets"), ("64", "Yes - Add Hubs", "Yes - Add Spindle Gussets")]:
        kits[vid] = make(f"Spindle Rebuild Kit - {h} / {g}", 0, shopify_variant_id=vid,
                         variant_options=[[HUBS, h], [GUSSETS, g]])
    root = kits["61"]
    link_stock([kits[v] for v in ("62", "63", "64")], root)
    root.made_to_order = True
    root.components = [BomLine(component=bearing, quantity=2), BomLine(component=seal, quantity=2)]
    db.session.commit()

    # The sub-variation form suggests the Shopify option names and choices.
    form = client.get(f"/items/{kits['64'].id}/sub-variations/new").data.decode()
    assert f'<option value="{HUBS}">' in form and '<option value="Yes - Add Hubs">' in form
    client.post(f"/items/{kits['64'].id}/sub-variations/new", data={
        "option_name": HUBS, "option_value": "Yes - Add Hubs", "set_component": [str(hub.id)], "set_qty": ["2"]})
    client.post(f"/items/{kits['64'].id}/sub-variations/new", data={
        "option_name": GUSSETS, "option_value": "Yes - Add Spindle Gussets",
        "set_component": [str(gusset.id)], "set_qty": ["1"]})
    db.session.expire_all()
    hubs_set = next(s for s in root.option_sets if s.option_name == HUBS)
    # Availability counts the main parts too: 20 bearings / 2 = 10, 10 hubs / 2 = 5.
    assert hubs_set.available == 5 and root.available == 10

    detail = client.get(f"/items/{kits['63'].id}").data.decode()
    assert "Shopify options:" in detail and "Yes - Add Spindle Gussets" in detail
    assert "(main parts)" in detail and "Wheel Bearing" in detail

    def sell(oid, vid):
        signed_post(client, "/webhooks/shopify/orders-create", {
            "id": oid, "name": f"#{oid}", "cancelled_at": None,
            "line_items": [{"variant_id": int(vid), "quantity": 1, "properties": []}]})
        db.session.expire_all()
        return db.session.query(OrderLine).filter(OrderLine.order.has(shopify_order_id=str(oid))).one().option_match

    assert sell(1, "61") == "Parts list only"
    assert (bearing.on_hand, seal.on_hand, hub.on_hand, gusset.on_hand) == (18, 18, 10, 3)
    assert sell(2, "62") == f"{HUBS}: Yes - Add Hubs"
    assert (bearing.on_hand, hub.on_hand, gusset.on_hand) == (16, 8, 3)
    assert sell(3, "64") == f"{HUBS}: Yes - Add Hubs; {GUSSETS}: Yes - Add Spindle Gussets"
    assert (bearing.on_hand, seal.on_hand, hub.on_hand, gusset.on_hand) == (14, 14, 6, 2)
    assert root.on_hand == 0  # the kits' own count isn't used

    # The Part Picker agrees.
    orders = [{"id": "9", "name": "#9", "created_at": "2026-12-22T10:00:00Z", "status": "UNFULFILLED",
               "line_items": [{"name": "kit", "variant_id": "63", "sku": None, "quantity": 2, "properties": []}]}]
    grab, kits_list, rows = views._pick_list(orders)
    assert {(g["item"].name, g["qty"]) for g in grab} == {("Wheel Bearing", 4), ("Wheel Seal", 4),
                                                           ("Spindle Gusset Set", 2)}
    assert rows[0]["status"] == "ok"


def test_variant_options_from_shopify(app, client, monkeypatch):
    from app import views

    kit = make("Spindle Kit - Yes / No", 0, kind="product", shopify_variant_id="71", shopify_title="Spindle Kit - Yes / No")
    plain = make("Sticker", 0, kind="product", shopify_variant_id="72", shopify_title="Sticker")
    db.session.commit()

    class Fake:
        def variants(self):
            v = lambda vid, title, opts: {"variant_id": vid, "inventory_item_id": "9", "tracked": True, "sku": None,
                                          "title": title, "vendor": "(no vendor)", "status": "ACTIVE",
                                          "quantity": 0, "options": opts}
            return [v("71", "Spindle Kit - Yes / No", [["Add Hubs", "Yes"], ["Add Gussets", "No"]]),
                    v("72", "Sticker", [])]

    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    page = client.post("/shopify/update-products").data.decode()
    assert "Variant options" in page and "Add Hubs: Yes; Add Gussets: No" in page
    assert f"{plain.id}:options" not in page  # no options, nothing to change
    client.post("/shopify/update-products/apply", data={"change": [f"{kit.id}:options"]})
    db.session.expire_all()
    assert kit.variant_options == [["Add Hubs", "Yes"], ["Add Gussets", "No"]] and plain.variant_options is None
    assert "Everything matches Shopify" in client.post("/shopify/update-products").data.decode()


def test_shopify_variants_read_selected_options(app, monkeypatch):
    from app import shopify as shopify_mod

    node = lambda vid, opts: {"id": f"gid://shopify/ProductVariant/{vid}", "sku": "", "title": "x",
                              "inventoryQuantity": 0, "selectedOptions": opts,
                              "product": {"title": "P", "vendor": "V", "status": "ACTIVE"},
                              "inventoryItem": {"id": "gid://shopify/InventoryItem/1", "tracked": True}}
    page = {"productVariants": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
        node(1, [{"name": "Add Hubs", "value": "Yes"}]),
        node(2, [{"name": "Title", "value": "Default Title"}])]}}
    client = shopify_mod.ShopifyClient.__new__(shopify_mod.ShopifyClient)
    monkeypatch.setattr(client, "graphql", lambda q, v=None: page, raising=False)
    got = client.variants()
    assert [v["options"] for v in got] == [[["Add Hubs", "Yes"]], []]


def test_or_choices_in_sub_variations_and_swaps(app, client):
    from app.models import OrderLine, join_choices, option_label

    assert join_choices(["GX 460", " 5th Gen 4Runner | gx 460 ", ""]) == "GX 460 | 5th Gen 4Runner"
    assert join_choices(["GX 460", "*"]) == "*" and join_choices(["", " "]) == ""
    assert option_label("Vehicle", "A | B | C") == "Vehicle: A or B or C"

    m20, m18 = make("M20 Bolt", 20, kind="part"), make("M18 Bolt", 20, kind="part")
    octagon, ss = make("Octagon", 20, kind="part"), make("SS Octagon", 20, kind="part")
    kit = make("Alignment Kit", 0, shopify_variant_id="880")
    db.session.commit()

    client.post(f"/items/{kit.id}/sub-variations/new", data={
        "option_name": "Vehicle", "option_value": ["5th Gen 4Runner", "GX 460", ""],
        "set_component": [str(m20.id), str(octagon.id)], "set_qty": ["2", "4"],
        "swap_name": ["Octagons"], "swap_value": ["Stainless | Black Stainless"], "swap_replace": [str(octagon.id)],
        "swap_with": [str(ss.id)], "swap_qty": [""]})
    s = kit.option_sets[0]
    assert s.option_value == "5th Gen 4Runner | GX 460" and s.label == "Vehicle: 5th Gen 4Runner or GX 460"
    assert s.swaps[0].label == "Octagons: Stainless or Black Stainless"

    # The edit form shows each choice in its own box.
    form = client.get(f"/items/{kit.id}/sub-variations/{s.id}").data.decode()
    assert 'value="5th Gen 4Runner"' in form and 'value="GX 460"' in form and "+ or" in form
    assert 'value="Stainless"' in form and 'value="Black Stainless"' in form
    assert "5th Gen 4Runner or GX 460" in client.get(f"/items/{kit.id}").data.decode()

    # A second sub-variation can't also cover GX 460.
    page = client.post(f"/items/{kit.id}/sub-variations/new", data={
        "option_name": "Vehicle", "option_value": ["GX 460", "4th Gen 4Runner"],
        "set_component": [str(m18.id)], "set_qty": ["2"]}, follow_redirects=True).data.decode()
    assert "can&#39;t be in this one too" in page and len(kit.option_sets) == 1
    client.post(f"/items/{kit.id}/sub-variations/new", data={
        "option_name": "Vehicle", "option_value": ["4th Gen 4Runner", "FJ Cruiser"],
        "set_component": [str(m18.id)], "set_qty": ["2"]})
    assert len(kit.option_sets) == 2

    def sell(oid, *props):
        apply_order({"id": oid, "name": f"#{oid}", "line_items": [{"variant_id": 880, "quantity": 1,
                     "properties": [{"name": n, "value": v} for n, v in props]}]})
        db.session.expire_all()
        return db.session.query(OrderLine).filter(OrderLine.order.has(shopify_order_id=str(oid))).one().option_match

    assert sell(1, ("Vehicle", "gx 460")) == "Vehicle: 5th Gen 4Runner or GX 460"
    assert (m20.on_hand, octagon.on_hand) == (18, 16)
    assert sell(2, ("Vehicle", "5th Gen 4Runner"), ("Octagons", "Black Stainless")) == \
        "Vehicle: 5th Gen 4Runner or GX 460 + Octagons: Stainless or Black Stainless"
    assert (m20.on_hand, octagon.on_hand, ss.on_hand) == (16, 16, 16)
    assert sell(3, ("Vehicle", "FJ Cruiser")) == "Vehicle: 4th Gen 4Runner or FJ Cruiser"
    assert m18.on_hand == 18
    assert sell(4, ("Vehicle", "3rd Gen 4Runner")) == ""  # neither: flagged


def test_swap_with_several_part_changes(app, client):
    from app.models import OrderLine

    octagon, ss_oct = make("Octagon", 20, kind="part"), make("SS Octagon", 20, kind="part")
    nut, ss_nut = make("Nut", 20, kind="part"), make("SS Nut", 20, kind="part")
    tool = make("Alignment Tool", 5, kind="part")
    kit = make("Kit", 0, shopify_variant_id="890")
    db.session.commit()

    # The browser sends each part change with its swap's condition (two for Stainless, one for the tool).
    client.post(f"/items/{kit.id}/sub-variations/new", data={
        "option_name": "Kit", "option_value": ["Full"],
        "set_component": [str(octagon.id), str(nut.id)], "set_qty": ["4", "2"],
        "swap_name": ["Octagons", "Octagons", "Alignment Tool"],
        "swap_value": ["Stainless", "Stainless", "Yes"],
        "swap_replace": [str(octagon.id), str(nut.id), ""],
        "swap_with": [str(ss_oct.id), str(ss_nut.id), str(tool.id)],
        "swap_qty": ["", "", "1"]})
    s = kit.option_sets[0]
    assert len(s.swaps) == 3

    # The edit form shows one swap for Stainless with two part changes, and one for the tool.
    form = client.get(f"/items/{kit.id}/sub-variations/{s.id}").data.decode()
    swaps_html = form.split('id="swap-rows"')[1].split('id="swap-template"')[0]
    assert swaps_html.count('class="swap-cond-name"') == 2
    assert swaps_html.count('class="row swap-line"') == 3
    assert "+ another part" in form

    # On the product page both changes are listed under one "if".
    detail = client.get(f"/items/{kit.id}").data.decode()
    assert detail.count("<b>Octagons: Stainless</b>") == 1
    assert "replace Octagon with SS Octagon" in detail and "replace Nut with SS Nut" in detail

    apply_order({"id": 1, "name": "#1", "line_items": [{"variant_id": 890, "quantity": 1, "properties": [
        {"name": "Kit", "value": "Full"}, {"name": "Octagons", "value": "Stainless"}]}]})
    db.session.expire_all()
    assert (octagon.on_hand, ss_oct.on_hand, nut.on_hand, ss_nut.on_hand, tool.on_hand) == (20, 16, 20, 18, 5)
    assert db.session.query(OrderLine).one().option_match == "Kit: Full + Octagons: Stainless"


def test_bags_to_make(app, client, monkeypatch):
    from app import views
    from app.models import OptionSetSwap
    from app.inventory import link_stock

    nut, washer = make('3/4" Stover Nut', 100, kind="part"), make('3/4" Washer', 100, kind="part")
    m20nut = make("M20 Nut", 100, kind="part")
    plate, plate_ss = make("Cam Tab Plate", 40, kind="part"), make("SS Cam Tab Plate", 40, kind="part")
    bolt, octagon = make("Bolt - Cut to 5\"", 40, kind="part"), make("Octagon", 40, kind="part")
    tacoma = make("2nd Gen Tacoma Kit", 0, shopify_variant_id="801")
    gx = make("GX 470 Kit", 0, shopify_variant_id="802")
    taco1 = make("1st Gen Tacoma Kit", 0, shopify_variant_id="803")
    link_stock([gx], tacoma)
    db.session.commit()

    # Make the 2nd Gen Tacoma's sub-variation through the form, with bag names.
    client.post(f"/items/{tacoma.id}/sub-variations/new", data={
        "option_name": "Kit", "option_value": "Octagons, Bolts, and Cam Tabs",
        "set_component": [str(nut.id), str(washer.id), str(plate.id), str(bolt.id), str(octagon.id)],
        "set_qty": ["2", "4", "2", "2", "2"],
        "set_bag": ["Nut & washer bag", " Nut &  washer bag ", "Cam tab bag", "", ""],
        "swap_name": ["Cam Tabs"], "swap_value": ["Stainless"], "swap_replace": [str(plate.id)],
        "swap_with": [str(plate_ss.id)], "swap_qty": [""]})
    full = tacoma.stock_root.option_sets[0]
    assert {(p.component.name, p.bag) for p in full.parts} == {
        ('3/4" Stover Nut', "Nut & washer bag"), ('3/4" Washer', "Nut & washer bag"),
        ("Cam Tab Plate", "Cam tab bag"), ('Bolt - Cut to 5"', None), ("Octagon", None)}
    page = client.get(f"/items/{tacoma.id}/sub-variations/{full.id}").data.decode()
    assert 'value="Nut &amp; washer bag"' in page and '<option value="Cam tab bag">' in page
    assert ">Nut &amp; washer bag</span>" in client.get(f"/items/{gx.id}").data.decode()

    # 1st Gen Tacoma: a nut & washer bag with 4 nuts, and an M20 one.
    sub_variation(taco1, "Kit", "Octagons and Bolts Only", (nut, 4), (washer, 4), (m20nut, 2))
    for p in taco1.option_sets[0].parts:
        p.bag = "Nut & washer bag" if p.component is not m20nut else "M20 nut bag"
    db.session.commit()

    def line(variant, qty, **props):
        return {"name": f"variant {variant}", "variant_id": variant, "sku": None, "quantity": qty,
                "properties": [{"key": k.replace("_", " "), "value": v} for k, v in props.items()]}

    orders = [
        {"id": "1", "name": "#1500", "created_at": "2026-12-21T10:00:00Z", "status": "UNFULFILLED", "line_items": [
            line("801", 2, Kit="Octagons, Bolts, and Cam Tabs"),
            line("802", 1, Kit="Octagons, Bolts, and Cam Tabs", Cam_Tabs="Stainless")]},
        {"id": "2", "name": "#1501", "created_at": "2026-12-21T11:00:00Z", "status": "UNFULFILLED", "line_items": [
            line("803", 1, Kit="Octagons and Bolts Only")]},
    ]
    _grab, _kits, rows = views._pick_list(orders)
    bags = views._bags_to_make(rows)
    got = [(b["bag"], tuple((c.name, q) for c, q in b["contents"]), b["qty"], b["orders"]) for b in bags]
    assert got == [
        ("Cam tab bag", (("Cam Tab Plate", 2),), 2, ["#1500"]),
        ("Cam tab bag", (("SS Cam Tab Plate", 2),), 1, ["#1500"]),  # the swap stays in its bag
        ("M20 nut bag", (("M20 Nut", 2),), 1, ["#1501"]),
        # Same name, different contents: listed separately. Linked kits add up.
        ("Nut & washer bag", (('3/4" Stover Nut', 2), ('3/4" Washer', 4)), 3, ["#1500"]),
        ("Nut & washer bag", (('3/4" Stover Nut', 4), ('3/4" Washer', 4)), 1, ["#1501"]),
    ]

    class Fake:
        def unfulfilled_orders(self):
            return orders

    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    page = client.get("/picker").data.decode()
    assert "Bags to make" in page and "<b>Nut &amp; washer bag</b>" in page


def test_old_database_gets_default_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE option_set (id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL,"
                " option_name VARCHAR(255) NOT NULL, option_value VARCHAR(255) NOT NULL)")
    con.execute("INSERT INTO option_set (product_id, option_name, option_value) VALUES (1, 'Kit', 'Cam Tabs Only')")
    con.commit()
    con.close()
    create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}"})
    con = sqlite3.connect(path)
    assert con.execute("SELECT is_default FROM option_set").fetchall() == [(0,)]
    assert "bag" in {r[1] for r in con.execute("PRAGMA table_info(option_set_part)")}


def test_linked_items_share_sub_variations(app, client):
    from app.inventory import link_stock, unlink_stock

    nut = make("Nut", 9, kind="part")
    plate = make("Plate", 4, kind="part")
    a = make("Double Shear - Tacoma", 0, shopify_variant_id="71")
    b = make("Double Shear - 4Runner", 0, shopify_variant_id="72")
    sub_variation(a, "Finish", "Raw", (plate, 1), (nut, 3))
    sub_variation(b, "Finish", "Raw", (plate, 2))  # same choice as A's: dropped on link
    sub_variation(b, "Finish", "Black", (plate, 1), (nut, 3))
    link_stock([b], a)
    db.session.commit()
    db.session.expire_all()
    assert {s.option_value for s in a.sub_variations} == {"Raw", "Black"}
    assert b.sub_variations == a.sub_variations and b.option_sets == []
    assert {(s.option_value, s.available) for s in b.sub_variations} == {("Raw", 3), ("Black", 3)}

    # Selling the linked variant uses the shared sub-variations.
    apply_order(order(800, (72, None, 1)) | {"line_items": [
        {"variant_id": 72, "quantity": 1, "properties": [{"name": "Finish", "value": "Black"}]}]})
    db.session.expire_all()
    assert (nut.on_hand, plate.on_hand) == (6, 3)

    # Editing from the linked item edits the group's sub-variations.
    black = next(s for s in b.sub_variations if s.option_value == "Black")
    client.post(f"/items/{b.id}/sub-variations/{black.id}", data={
        "option_name": "Finish", "option_value": "Black", "set_component": [str(nut.id)], "set_qty": ["2"]})
    db.session.expire_all()
    assert [(p.component.name, p.quantity) for p in black.parts] == [("Nut", 2)]
    assert b"Shared by all linked items" in client.get(f"/items/{b.id}").data

    # Unlinking gives the item its own copy, swaps included.
    from app.models import OptionSetSwap

    black.swaps.append(OptionSetSwap(option_name="Hardware", option_value="Stainless", replace_component=nut,
                                     with_component=plate, quantity=1))
    db.session.commit()
    unlink_stock(b)
    db.session.commit()
    db.session.expire_all()
    assert {s.option_value for s in b.sub_variations} == {"Raw", "Black"}
    assert {s.id for s in b.sub_variations}.isdisjoint({s.id for s in a.sub_variations})
    b_black = next(s for s in b.sub_variations if s.option_value == "Black")
    assert [(w.option_value, w.replace_id, w.with_id) for w in b_black.swaps] == [("Stainless", nut.id, plate.id)]


def test_linked_items_share_parts_list(app, client):
    from app.inventory import link_stock, unlink_stock

    bolt = make("Bolt", 20, kind="part")
    tab = make("Tab", 9, kind="part")
    a = make("Tools - 4Runner", 0, shopify_variant_id="81", made_to_order=True)
    b = make("Tools - Tacoma", 0, shopify_variant_id="82")
    c = make("Tools - GX470", 0, shopify_variant_id="83")
    a.components = [BomLine(component=bolt, quantity=2), BomLine(component=tab, quantity=3)]
    db.session.commit()
    link_stock([b, c], a)
    db.session.commit()
    db.session.expire_all()
    assert (a.available, b.available, c.available) == (3, 3, 3)
    assert b.parts_based and b.is_made_to_order

    # Selling a linked item uses up the shared parts, not a finished count.
    apply_order(order(810, (82, None, 1)))
    db.session.expire_all()
    assert (bolt.on_hand, tab.on_hand, a.on_hand, b.on_hand) == (18, 6, 0, 0)
    page = client.get(f"/items/{c.id}").data
    assert b"Shared by all linked items" in page and b"Tab" in page
    assert b"and 2 linked: Tools - GX470, Tools - Tacoma" in client.get(f"/items/{tab.id}").data

    # Edits from any linked item change the group's list.
    client.post(f"/items/{c.id}/bom", data={"component_id": tab.id, "quantity": 1})
    db.session.expire_all()
    assert {(l.component.name, l.quantity) for l in a.parts_list} == {("Bolt", 2), ("Tab", 1)}
    tab_line = next(l for l in a.components if l.component_id == tab.id)
    client.post(f"/items/{b.id}/bom/{tab_line.id}/delete")
    db.session.expire_all()
    assert [l.component.name for l in c.parts_list] == ["Bolt"]
    client.post(f"/items/{b.id}/edit", data={
        "kind": "product", "name": b.name, "made_to_order": "1", "bom_present": "1",
        "bom_component": [str(bolt.id), str(tab.id), str(a.id)], "bom_qty": ["1", "2", "1"]})
    db.session.expire_all()
    # The linked item itself can't be one of the parts.
    assert {(l.component.name, l.quantity) for l in a.components} == {("Bolt", 1), ("Tab", 2)}
    assert b.components == [] and a.made_to_order

    # Unlinking keeps a separate copy.
    unlink_stock(c)
    db.session.commit()
    client.post(f"/items/{c.id}/bom", data={"component_id": tab.id, "quantity": 6})
    db.session.expire_all()
    assert {(l.component.name, l.quantity) for l in c.parts_list} == {("Bolt", 1), ("Tab", 6)}
    assert {(l.component.name, l.quantity) for l in a.parts_list} == {("Bolt", 1), ("Tab", 2)}
    assert c.made_to_order

    # Linking when only the joining item has a list: the group takes it over.
    # When both have one, the group's is kept.
    d = make("Tools - FJ", 0)
    link_stock([c], d)
    db.session.commit()
    db.session.expire_all()
    assert {(l.component.name, l.quantity) for l in d.components} == {("Bolt", 1), ("Tab", 6)}
    assert d.made_to_order and c.components == []
    link_stock([d], a)
    db.session.commit()
    db.session.expire_all()
    for i in (a, b, c, d):
        assert {(l.component.name, l.quantity) for l in i.parts_list} == {("Bolt", 1), ("Tab", 2)}
    assert db.session.query(BomLine).count() == 2


@pytest.mark.parametrize("how", ["form", "bulk"])
def test_linking_to_any_member_brings_the_whole_group(app, client, how):
    from app.inventory import link_stock

    bolt = make("Bolt", 20, kind="part")
    a = make("A", 4, made_to_order=True)
    b = make("B", 0)
    a.components = [BomLine(component=bolt, quantity=2)]
    new = make("New", 0)
    link_stock([b], a)
    db.session.commit()

    # Pick B, which is linked but isn't the item holding the count.
    if how == "form":
        client.post(f"/items/{new.id}/edit", data={
            "kind": "product", "name": "New", "bom_present": "1",
            "share_present": "1", "share_ids": [str(b.id)]})
    else:
        client.post("/items/link", data={"ids": [new.id, b.id], "source_id": new.id, "mode": "keep"})
    db.session.expire_all()
    for i in (a, b, new):
        assert {x.name for x in i.stock_group} == {"A", "B", "New"}
        assert [(l.component.name, l.quantity) for l in i.parts_list] == [("Bolt", 2)]
        assert i.is_made_to_order and i.available == 10


def _kit_with_setup(name, octagon, cam_tab):
    kit = make(name, 0, made_to_order=True)
    sub_variation(kit, "Kit", "Cam Tabs Only", (cam_tab, 4))
    sub_variation(kit, "Kit", "Octagons and Bolts Only", (octagon, 4))
    return kit


def _setup_counts():
    from app.models import OptionSet

    return db.session.query(OptionSet).count(), db.session.query(Item).filter(Item.stock_source_id.is_not(None)).count()


def test_warning_before_linking_replaces_setups(app, client):
    """Replays the accident: linking the general kit to every vehicle kit."""
    oct_34, tab_34 = make('3/4" Octagon', 100, kind="part"), make('3/4" Cam Tab', 100, kind="part")
    oct_m20, tab_m20 = make("M20 Octagon", 100, kind="part"), make("M20 Cam Tab", 100, kind="part")
    runner = _kit_with_setup("4th Gen 4Runner Kit", oct_34, tab_34)
    tacoma = _kit_with_setup("2nd Gen Tacoma Kit", oct_34, tab_34)  # same setup as the 4Runner
    fj = _kit_with_setup("10-14 FJ Cruiser Kit", oct_m20, tab_m20)
    fj.components = [BomLine(component=oct_m20, quantity=1)]
    general = make("Alignment & Cam Tab Upgrade Kit", 0)
    general.components = [BomLine(component=oct_34, quantity=8)]
    db.session.commit()
    before = _setup_counts()

    # From the general kit's edit form.
    form = {"kind": "product", "name": "Alignment & Cam Tab Upgrade Kit (renamed)", "share_present": "1",
            "share_ids": [str(runner.id), str(tacoma.id), str(fj.id)], "notes": "keep me"}
    page = client.post(f"/items/{general.id}/edit", data=form).data.decode()
    assert "Check before linking" in page
    # The 4Runner's setup comes first and is kept; the Tacoma's is identical, so only the FJ loses.
    assert "Its sub-variation <b>Kit: Cam Tabs Only</b></td><td>4th Gen 4Runner Kit's version" in page
    assert "Kit: Octagons and Bolts Only" in page and "2nd Gen Tacoma" not in page
    assert "Its parts list: 1 × M20 Octagon</td><td>Alignment &amp; Cam Tab Upgrade Kit (renamed)'s parts list" in page
    # Nothing was saved, not even the other edits on the form.
    db.session.expire_all()
    assert _setup_counts() == before and general.name == "Alignment & Cam Tab Upgrade Kit" and general.notes is None
    # The form is re-sent exactly, so confirming saves everything.
    assert f'name="share_ids" value="{fj.id}"' in page and 'name="notes" value="keep me"' in page

    form["confirm_link"] = "1"
    assert client.post(f"/items/{general.id}/edit", data=form).status_code == 302
    db.session.expire_all()
    assert {i.id for i in fj.stock_group} == {general.id, runner.id, tacoma.id, fj.id}
    assert general.name.endswith("(renamed)") and general.notes == "keep me"


def test_warning_before_bulk_linking(app, client):
    oct_34, oct_m20 = make('3/4" Octagon', 100, kind="part"), make("M20 Octagon", 100, kind="part")
    tab = make("Cam Tab", 100, kind="part")
    runner = _kit_with_setup("4Runner Kit", oct_34, tab)
    tacoma = _kit_with_setup("Tacoma Kit", oct_34, tab)
    fj = _kit_with_setup("FJ Kit", oct_m20, tab)

    # Identical setups link straight away.
    resp = client.post("/items/link", data={"ids": [runner.id, tacoma.id], "source_id": runner.id, "mode": "keep"})
    assert resp.status_code == 302
    db.session.expire_all()
    assert tacoma.stock_source_id == runner.id

    # A different one asks first; the chosen item decides whose setup is kept.
    data = {"ids": [fj.id, tacoma.id], "source_id": fj.id, "mode": "keep"}
    page = client.post("/items/link", data=data).data.decode()
    assert "Kit: Octagons and Bolts Only" in page and "FJ Kit's version" in page and "4Runner Kit</td>" in page
    assert "Kit: Cam Tabs Only" not in page  # same parts in both
    db.session.expire_all()
    assert fj.stock_source_id is None and tacoma.stock_source_id == runner.id
    client.post("/items/link", data=data | {"confirm_link": "1"})
    db.session.expire_all()
    assert {i.id for i in fj.stock_group} == {fj.id, runner.id, tacoma.id}


def test_part_picker(app, client, monkeypatch):
    from app import views
    from app.models import OptionSetSwap

    oct_m20, oct_m20_ss = make("M20 Octagon", 100, kind="part", location="A1"), make("M20 SS Octagon", 3, kind="part")
    nut, plate = make("Stover Nut", 50, kind="part"), make("M20 Cam Tab", 40, kind="part")
    fj = make("10-14 FJ Cruiser Kit", 0, shopify_variant_id="701")
    gx = make("GX 460 Kit", 0, shopify_variant_id="702")
    s_oct = sub_variation(fj, "Kit", "Octagons and Bolts Only", (oct_m20, 4), (nut, 2))
    sub_variation(fj, "Kit", "Cam Tabs Only", (plate, 4))
    s_oct.swaps.append(OptionSetSwap(option_name="Octagons", option_value="Stainless Steel",
                                     replace_component=oct_m20, with_component=oct_m20_ss))
    db.session.commit()
    from app.inventory import link_stock

    link_stock([gx], fj)  # shares the FJ's sub-variations
    shirt = make("KP Shirt - XL", 5, shopify_variant_id="703")
    bearing = make("Bearing", 10, kind="part")
    service = make("Service Kit", 0, shopify_variant_id="704", made_to_order=True)
    service.components = [BomLine(component=bearing, quantity=2)]
    drop = Brand(name="Culwell Fabrication", stocked=False)
    make("Bedcage", 0, shopify_variant_id="705", brand=drop)
    db.session.commit()

    def line(variant, qty, **props):
        return {"name": f"variant {variant}", "variant_id": variant, "sku": None, "quantity": qty,
                "properties": [{"key": k.replace("_", " "), "value": v} for k, v in props.items()]}

    orders = [
        {"id": "1", "name": "#1400", "created_at": "2026-12-20T10:00:00Z", "status": "UNFULFILLED", "line_items": [
            line("701", 1, Kit="Octagons and Bolts Only", Octagons="Stainless Steel"),
            line("703", 2)]},
        {"id": "2", "name": "#1401", "created_at": "2026-12-21T10:00:00Z", "status": "PARTIALLY_FULFILLED", "line_items": [
            line("702", 2, Kit="Octagons and Bolts Only"),
            line("702", 1, Kit="Cam Tabs Only"),
            line("704", 1), line("705", 1), line("999", 1), line("701", 1, Kit="Something new")]},
    ]

    class Fake:
        def unfulfilled_orders(self):
            return orders

    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    grab, kits, rows = views._pick_list(orders)
    assert {(g["item"].name, g["qty"]) for g in grab} == {
        ("M20 SS Octagon", 4),  # #1400 chose stainless
        ("M20 Octagon", 8), ("Stover Nut", 2 + 4), ("M20 Cam Tab", 4),
        ("Bearing", 2), ("KP Shirt - XL", 2)}
    assert next(g for g in grab if g["item"].name == "Stover Nut")["orders"] == ["#1400", "#1401"]
    assert grab[-1]["item"].name == "KP Shirt - XL"  # products after parts
    assert ("10-14 FJ Cruiser Kit", "Kit: Octagons and Bolts Only + Octagons: Stainless Steel", 1) in kits
    assert ("GX 460 Kit", "Kit: Octagons and Bolts Only", 2) in kits
    assert ("10-14 FJ Cruiser Kit", "(no sub-variation matched)", 1) in kits
    assert ("KP Shirt - XL", "", 2) in kits
    assert sorted(r["status"] for r in rows) == ["dropship", "nomatch", "ok", "ok", "ok", "ok", "ok", "unknown"]
    # Nothing is taken from stock by looking.
    assert (oct_m20.on_hand, oct_m20_ss.on_hand, nut.on_hand) == (100, 3, 50)

    page = client.get("/picker").data.decode()
    assert "Part Picker" in page and "#1400, #1401" in page and "unfulfilled orders" in page
    assert "not in the app" in page and "no sub-variation matched" in page and "drop-ship" in page
    assert "<td class=\"small\">A1</td>" in page

    # Ready-for-pickup orders are listed separately and left off the pick list.
    orders.append({"id": "3", "name": "#1402", "created_at": "2026-12-21T11:00:00Z", "status": "UNFULFILLED",
                   "line_items": [], "ready_for_pickup": [line("703", 3)]})
    page = client.get("/picker").data.decode()
    assert "Ready for pickup" in page and "<b>#1402</b> · 3 × variant 703" in page
    assert "<b>2</b></td>" in page  # still 2 shirts to grab, not 5
    assert "<b>2</b><span>unfulfilled orders" in page

    del orders[:2]
    page = client.get("/picker").data.decode()
    assert "Nothing to pick" in page and "or is ready for pickup" in page and "#1402" in page


def _li(n, name, qty, variant=None):
    return {"id": f"gid://shopify/LineItem/{n}", "name": name, "sku": None, "unfulfilledQuantity": qty,
            "variant": {"id": f"gid://shopify/ProductVariant/{variant}"} if variant else None,
            "customAttributes": [{"key": "Kit", "value": "Cam Tabs Only"}] if variant else []}


def _fo(status, method, *lines):
    return {"status": status, "deliveryMethod": {"methodType": method},
            "lineItems": {"nodes": [{"remainingQuantity": q, "lineItem": {"id": f"gid://shopify/LineItem/{n}"}}
                                    for n, q in lines]}}


def _order(n, *lines, fos=None, cancelled=None):
    node = {"id": f"gid://shopify/Order/{n}", "name": f"#{n}", "createdAt": "2026-12-21T00:00:00Z",
            "cancelledAt": cancelled, "displayFulfillmentStatus": "UNFULFILLED", "lineItems": {"nodes": list(lines)}}
    if fos is not None:
        node["fulfillmentOrders"] = {"nodes": fos}
    return node


def test_unfulfilled_orders_from_shopify(app, monkeypatch):
    from app import shopify

    nodes = [
        # Shipping order: one line left to pick, one already shipped.
        _order(1500, _li(1, "Kit", 2, variant=9), _li(2, "Shipped already", 0),
               fos=[_fo("OPEN", "SHIPPING", (1, 2))]),
        # Pickup marked Ready for pickup (Shopify: pickup fulfillment order in progress).
        _order(1501, _li(3, "Brake Lines", 12), fos=[_fo("IN_PROGRESS", "PICK_UP", (3, 12))]),
        # Pickup not marked ready yet: still to pick.
        _order(1502, _li(4, "Bump Stops", 2), fos=[_fo("OPEN", "PICK_UP", (4, 2))]),
        # Partly ready: 1 of 3 still to pick.
        _order(1503, _li(5, "Stickers", 3), fos=[_fo("IN_PROGRESS", "PICK_UP", (5, 2)), _fo("OPEN", "PICK_UP", (5, 1))]),
        _order(1504, _li(6, "Done", 0), fos=[]),
        _order(1505, _li(7, "Kit", 1, variant=9), cancelled="2026-12-21T01:00:00Z", fos=[]),
    ]
    sent = []

    class Reply:
        status_code = 200

        def json(self):
            return {"data": {"orders": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}

    monkeypatch.setattr(shopify.requests, "post", lambda url, **kw: sent.append(kw["json"]["query"]) or Reply())
    got = {o["name"]: o for o in shopify.ShopifyClient.from_config().unfulfilled_orders()}
    assert list(got) == ["#1500", "#1501", "#1502", "#1503"]
    assert got["#1500"]["line_items"] == [{"name": "Kit", "quantity": 2, "sku": None, "variant_id": "9",
                                           "properties": [{"key": "Kit", "value": "Cam Tabs Only"}]}]
    assert (got["#1501"]["line_items"], [l["quantity"] for l in got["#1501"]["ready_for_pickup"]]) == ([], [12])
    assert ([l["quantity"] for l in got["#1502"]["line_items"]], got["#1502"]["ready_for_pickup"]) == ([2], [])
    assert [l["quantity"] for l in got["#1503"]["line_items"]] == [1]
    assert [l["quantity"] for l in got["#1503"]["ready_for_pickup"]] == [2]
    assert not any(o["pickup_unknown"] for o in got.values())
    assert "fulfillmentOrders" in sent[0] and "mutation" not in sent[0]

    # Without permission to read fulfillment orders, everything is listed and flagged.
    sent.clear()

    def refuse_then_answer(url, **kw):
        sent.append(kw["json"]["query"])
        if "fulfillmentOrders" in kw["json"]["query"]:
            class Denied(Reply):
                def json(self):
                    return {"errors": [{"message": "Access denied for fulfillmentOrders field."}]}
            return Denied()
        return Reply()

    monkeypatch.setattr(shopify.requests, "post", refuse_then_answer)
    got = {o["name"]: o for o in shopify.ShopifyClient.from_config().unfulfilled_orders()}
    assert len(sent) == 2 and all(o["pickup_unknown"] for o in got.values())
    assert [l["quantity"] for l in got["#1501"]["line_items"]] == [12]


def test_old_option_rules_become_sub_variations(tmp_path):
    from sqlalchemy import text as sql

    from app.models import Item as I

    path = tmp_path / "old.db"
    app1 = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}"})
    with app1.app_context():
        kit = make("Kit", 0)
        p1, p2, p3 = make("P1", 9, kind="part"), make("P2", 9, kind="part"), make("P3", 9, kind="part")
        db.session.execute(sql(
            "CREATE TABLE option_rule (id INTEGER PRIMARY KEY, product_id INTEGER, option_name VARCHAR(255),"
            " option_value VARCHAR(255), component_id INTEGER, quantity INTEGER)"))
        rows = [("Vehicle", "Tacoma", p1.id, 1), ("Vehicle", "Tacoma", p2.id, 2),
                ("vehicle ", "TACOMA", p2.id, 1), ("Vehicle", "4Runner", p3.id, 3)]
        for n, v, c, q in rows:
            db.session.execute(sql("INSERT INTO option_rule (product_id, option_name, option_value, component_id, quantity)"
                                   " VALUES (:p, :n, :v, :c, :q)"), {"p": kit.id, "n": n, "v": v, "c": c, "q": q})
        db.session.commit()
        kit_id = kit.id
        db.session.remove()
    app2 = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}"})
    with app2.app_context():
        kit = db.session.get(I, kit_id)
        got = {(s.option_value, frozenset((p.component.name, p.quantity) for p in s.parts)) for s in kit.option_sets}
        assert got == {("Tacoma", frozenset({("P1", 1), ("P2", 3)})), ("4Runner", frozenset({("P3", 3)}))}
        tables = inspect_tables(db.engine)
        assert "option_rule" not in tables and "option_rule_backup" in tables
    # Starting again doesn't convert the rules a second time.
    app3 = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}"})
    with app3.app_context():
        assert len(db.session.get(I, kit_id).option_sets) == 2


def inspect_tables(engine):
    from sqlalchemy import inspect as sa_inspect

    return sa_inspect(engine).get_table_names()


def test_shopify_client_is_read_only(app, client, monkeypatch, shopify_calls):
    from app import shopify

    sent = []

    class Reply:
        status_code = 200

        def json(self):
            return {"data": {"webhookSubscriptionCreate": {"userErrors": []}}}

    def post(url, **kw):
        sent.append(kw["json"]["query"])
        return Reply()

    monkeypatch.setattr(shopify.requests, "post", post)
    api = shopify.ShopifyClient.from_config()
    # Anything that would change the store is refused before it's sent.
    for change in ("mutation { inventorySetQuantities(input: {}) { userErrors { message } } }",
                   "\n  mutation($i: ProductInput!) { productUpdate(input: $i) { product { id } } }"):
        with pytest.raises(shopify.ShopifyError, match="read-only"):
            api.graphql(change)
    assert sent == []
    # Signing up for order notifications still works.
    app.config["APP_URL"] = "https://inventory.example.com"
    client.post("/shopify/webhooks")
    assert len(sent) == 3 and all("webhookSubscriptionCreate" in q for q in sent)
    assert b"read-only" in client.get("/shopify").data


def test_shared_stock_across_variants(app, client):
    a = make("Solo Double Shear - Tacoma", 6, shopify_variant_id="11", shopify_inventory_item_id="911", reorder_point=3)
    b = make("Solo Double Shear - 4Runner", 6, shopify_variant_id="12", shopify_inventory_item_id="912")
    c = make("Solo Double Shear - FJ", 2, shopify_variant_id="13", shopify_inventory_item_id="913")

    page = client.post("/items/bulk", data={"ids": [a.id, b.id, c.id], "action": "link"})
    assert b"Whose count should the group keep?" in page.data
    client.post("/items/link", data={"ids": [a.id, b.id, c.id], "source_id": a.id, "mode": "keep"})
    db.session.expire_all()
    assert (a.on_hand, b.on_hand, c.on_hand) == (6, 6, 6)

    # Selling any variant lowers the shared count.
    signed_post(client, "/webhooks/shopify/orders-create", order(300, (12, None, 2), (13, None, 1)))
    db.session.expire_all()
    assert (a.on_hand, b.on_hand, c.on_hand) == (3, 3, 3)
    assert a.low and not b.low  # reported once, on the source
    signed_post(client, "/webhooks/shopify/orders-cancelled", order(300))
    db.session.expire_all()
    assert (a.on_hand, c.on_hand) == (6, 6)

    # Manual changes on a linked item change the group.
    client.post(f"/items/{b.id}/stock", data={"action": "count", "qty": 10})
    db.session.expire_all()
    assert (a.on_hand, b.on_hand, c.on_hand) == (10, 10, 10)
    # Every item's page lists the whole group, not just the one holding the count.
    for shown in (a, b, c):
        page = client.get(f"/items/{shown.id}").data.decode()
        assert "Shares stock with 2 other items" in page
        for other in {a, b, c} - {shown}:
            assert f'<a href="/items/{other.id}">{other.name}</a>' in page
    assert client.get("/items").data.count(b"shared stock (3 items)") == 3

    # Unlink gives an item its own count again.
    client.post(f"/items/{c.id}/unlink")
    client.post(f"/items/{c.id}/stock", data={"action": "remove", "qty": 4})
    db.session.expire_all()
    assert (a.on_hand, c.on_hand) == (10, 6)


def test_stock_from_shared_parts(app, client):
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

    # Selling A uses the nuts, so both go to 0.
    signed_post(client, "/webhooks/shopify/orders-create", order(400, (31, None, 1), (33, None, 1)))
    db.session.expire_all()
    assert (nuts.on_hand, plate.on_hand, a.available, b.available, plain.on_hand) == (0, 9, 0, 0, 4)
    dash = client.get("/").data
    assert b"Out of stock" in dash and b"Short on Nut (0/3)" in dash

    # Receiving nuts updates every product that uses them.
    client.post(f"/items/{nuts.id}/stock", data={"action": "receive", "qty": 7})
    db.session.expire_all()
    assert (a.available, b.available) == (2, 2)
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

    def shipping_labels(self, since):
        return []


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
    r = client.post("/shopify/sync-orders", follow_redirects=True)
    assert "1 new order(s) recorded" in r.data.decode()
    # From the Part Picker or Orders page, it comes back to that page; nothing new this time.
    r = client.post("/shopify/sync-orders", data={"next": "/orders?days=30"})
    assert r.headers["Location"].endswith("/orders?days=30")
    assert "already up to date" in client.get("/orders").data.decode()
    assert client.post("/shopify/sync-orders", data={"next": "//evil.example"}).headers["Location"].endswith("/shopify")
    db.session.expire_all()
    assert shanker.on_hand == 10
    assert existing.on_hand == 40
    page = client.get("/orders").data.decode()
    assert "Finish" in page and 'action="/shopify/sync-orders"' in page
    assert 'action="/shopify/sync-orders"' in client.get("/shopify").data.decode()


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


def test_update_products_from_shopify(app, client, monkeypatch):
    from app import views

    ours, drop = Brand(name="Our Shop", stocked=True), Brand(name="Old Vendor", stocked=False)
    db.session.add_all([ours, drop])
    renamed_var = make("Bump Stop Kit - 2 inch", 5, kind="product", shopify_variant_id="11", sku="BS-2",
                       brand=ours, shopify_title="Bump Stop Kit - 2 inch")
    custom = make("07-09 FJ Alignment Kit", 0, kind="product", shopify_variant_id="12", brand=ours,
                  shopify_title="Alignment Kit - 07-09 FJ")
    moved = make("Shock", 0, kind="product", shopify_variant_id="13", brand=drop, sku="SH-1",
                 shopify_title="Shock")
    taken = make("Other", 0, kind="part", sku="TAKEN")
    clash = make("Sticker", 2, kind="product", shopify_variant_id="14", sku="ST", brand=ours, shopify_title="Sticker")
    gone = make("Old Hat", 1, kind="product", shopify_variant_id="15", brand=ours, shopify_title="Old Hat")
    db.session.commit()

    class Fake:
        def variants(self):
            v = lambda vid, title, sku, vendor, status="ACTIVE": {
                "variant_id": vid, "inventory_item_id": "9" + vid, "tracked": True, "sku": sku,
                "title": title, "vendor": vendor, "status": status, "quantity": 99}
            return [v("11", "Bump Stop Kit - 2.0 inch", "BS-2", "Our Shop"),
                    v("12", "Alignment Kit - 07-09 FJ Cruiser", None, "Our Shop"),
                    v("13", "Shock", "SH-1", "New Vendor"),
                    v("14", "Sticker", "TAKEN", "Our Shop", status="ARCHIVED"),
                    v("16", "Brand New Thing", "BNT", "Our Shop"),
                    v("17", "Drop-ship Thing", "DST", "Old Vendor")]

    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    page = client.post("/shopify/update-products").data.decode()
    assert "Bump Stop Kit - 2.0 inch" in page
    assert f'value="{renamed_var.id}:name" checked' in page       # changes start ticked
    assert f'value="{custom.id}:name" checked' in page
    assert f'value="{moved.id}:brand" checked' in page
    assert "Other already has this SKU" in page                    # can't take another item's SKU
    assert "Old Hat</a> is no longer in Shopify" in page and "Sticker</a> is archived in Shopify" in page
    assert "1 product variant from brands you stock isn" in page  # not the drop-ship one

    client.post("/shopify/update-products/apply", data={"change": [
        f"{renamed_var.id}:name", f"{moved.id}:brand", f"{clash.id}:sku"]})
    db.session.expire_all()
    assert renamed_var.name == "Bump Stop Kit - 2.0 inch" and renamed_var.on_hand == 5
    assert custom.name == "07-09 FJ Alignment Kit" and custom.shopify_title == "Alignment Kit - 07-09 FJ Cruiser"
    assert moved.brand.name == "New Vendor" and moved.tracked is False  # still drop-ship
    assert clash.sku == "ST" and taken.sku == "TAKEN"
    assert gone.name == "Old Hat"
    # The kit left unticked is still offered next time; applied ones are gone.
    page = client.post("/shopify/update-products").data.decode()
    assert f'value="{custom.id}:name"' in page and f"{renamed_var.id}:name" not in page


def test_new_item_shortcuts(app, client):
    page = client.get("/brands").data.decode()  # any page has the shortcuts
    assert 'href="/items/new?kind=product" class="new"' in page and 'href="/items/new?kind=part" class="new"' in page
    form = client.get("/items/new?kind=part").data.decode()
    assert "Save and add another part" in form
    r = client.post("/items/new?kind=part", data={"kind": "part", "name": "Washer A", "another": "1"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/items/new?kind=part")
    r = client.post("/items/new?kind=part", data={"kind": "part", "name": "Washer B"})
    assert "/items/new" not in r.headers["Location"]
    assert {i.name for i in db.session.scalars(db.select(Item))} >= {"Washer A", "Washer B"}


def test_orders_listed_by_when_placed(app, client):
    make("Shirt", 10, shopify_variant_id="950")
    # #1330 is recorded first; #1225 (placed earlier) is caught up later.
    for oid, name in [(5300, "#1330"), (5225, "#1225"), (5310, "#1331")]:
        apply_order({"id": oid, "name": name, "line_items": [{"variant_id": 950, "quantity": 1}]})
    page = client.get("/orders").data.decode()
    assert page.index("#1331") < page.index("#1330") < page.index("#1225")
    shopify_page = client.get("/shopify").data.decode()
    assert shopify_page.index("#1331") < shopify_page.index("#1330") < shopify_page.index("#1225")
    csv = client.get("/orders.csv").data.decode()
    assert csv.index("#1225") < csv.index("#1330") < csv.index("#1331")


def test_linking_carries_over_sold_but_uncounted(app, client):
    from app.inventory import change_stock, link_stock

    pck5, pck4, gx = make("PCK 5th Gen", 0), make("PCK 4th Gen", 0), make("PCK GX 470", 2)
    change_stock(pck4, -1, "sale", reference="#1323")  # sold before anything was counted
    db.session.commit()
    link_stock([pck4, gx], pck5)  # keep pck5's count: the GX's +2 is dropped, the -1 is not
    db.session.commit()
    assert pck5.on_hand == -1 and pck4.on_hand == -1
    change_stock(pck5, 4, "receive")
    db.session.commit()
    assert (pck5.on_hand, pck4.on_hand, gx.on_hand) == (3, 3, 3)
    notes = [m.note for m in db.session.scalars(db.select(Movement).where(Movement.item_id == pck5.id))]
    assert any(n and n.startswith("Carried over 1 sold") for n in notes)


def test_recheck_order_line_after_sub_variation_added(app, client):
    from app.inventory import cancel_order
    from app.models import OrderLine

    rear, clip, front = make("Rear Line", 2, kind="part"), make("Clip", 77, kind="part"), make("Front Line", 5, kind="part")
    lines = make("Brake Lines", 0, shopify_variant_id="960")
    sub_variation(lines, "Vehicle Front", "GX 470", (front, 2))
    order = {"id": 1339, "name": "#1339", "line_items": [{"variant_id": 960, "quantity": 1, "properties": [
        {"name": "Position", "value": "Rear"}, {"name": "Vehicle Rear", "value": "GX 470"}]}]}
    apply_order(order)
    line = db.session.query(OrderLine).one()
    assert line.option_match == ""
    page = client.get("/orders").data.decode()
    assert "no sub-variation matched" in page and f"/orders/lines/{line.id}/recheck" in page

    # Still no match: nothing taken.
    r = client.post(f"/orders/lines/{line.id}/recheck", follow_redirects=True).data.decode()
    assert "still no sub-variation matches" in r and rear.on_hand == 2

    # Add the rear sub-variation, re-check: parts are taken once.
    sub_variation(lines, "Vehicle Rear", "4th Gen 4Runner | GX 470", (rear, 2), (clip, 4))
    r = client.post(f"/orders/lines/{line.id}/recheck", data={"next": "/orders?days=30"})
    assert r.headers["Location"].endswith("/orders?days=30")
    db.session.expire_all()
    assert (rear.on_hand, clip.on_hand, front.on_hand) == (0, 73, 5)
    assert line.option_match.startswith("Vehicle Rear:")
    assert "doesn&#39;t need re-checking" in client.post(f"/orders/lines/{line.id}/recheck",
                                                        follow_redirects=True).data.decode()
    db.session.expire_all()
    assert rear.on_hand == 0
    # Cancelling the order later puts those parts back.
    cancel_order(order)
    db.session.expire_all()
    assert (rear.on_hand, clip.on_hand) == (2, 77)


def test_orders_page_open_filter(app, client, monkeypatch):
    from app import views

    make("Shirt", 10, shopify_variant_id="970")
    for oid, name in [(7001, "#1401"), (7002, "#1402"), (7003, "#1403")]:
        apply_order({"id": oid, "name": name, "line_items": [{"variant_id": 970, "quantity": 1}]})

    class Fake:
        def unfulfilled_orders(self):
            return [{"id": "7001", "name": "#1401", "line_items": [{"quantity": 1}], "ready_for_pickup": []},
                    {"id": "7003", "name": "#1403", "line_items": [], "ready_for_pickup": [{"quantity": 1}]}]

    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    page = client.get("/orders").data.decode()
    assert "#1401" in page and "#1402" in page and "#1403" in page
    assert page.index("<h2>Orders") < page.index("<h2>Options chosen")  # orders first
    page = client.get("/orders?show=open").data.decode()
    assert "#1401" in page and "#1403" in page and "#1402" not in page  # #1402 was fulfilled
    assert "ready for pickup</span>" in page and "Open orders" in page
    assert '<option value="open" selected>' in page


def test_dashboard_tiles(app, client):
    ours = Brand(name="KPOffroad", stocked=True)
    drop = Brand(name="Drop Co", stocked=False)
    db.session.add_all([ours, drop])
    shirt = make("KP Shirt", 7, brand=ours, location="A3")
    bolt = make("Hex Bolt", 2, kind="part", reorder_point=5)
    nut = make("Nut", -1, kind="part")
    kit = make("Service Kit", 0, made_to_order=True)
    kit.components = [BomLine(component=bolt, quantity=1)]
    make("Bedcage", 3, brand=drop)  # drop-shipped: not shown
    old = make("Old Part", 4, kind="part", archived=True)  # archived: not shown
    db.session.commit()

    page = client.get("/").data.decode()
    products = page.split('data-kind="product"')[1].split('data-kind="part"')[0]
    parts = page.split('data-kind="part"')[1]
    assert f'href="/items/{shirt.id}"' in products and f'href="/items/{kit.id}"' in products
    assert f'href="/items/{bolt.id}"' in parts and f'href="/items/{nut.id}"' in parts
    assert "Bedcage" not in page.split('id="tile-filter"')[1].split("Needs reordering")[0]
    assert f'/items/{old.id}"' not in page
    assert 'data-search="kp shirt kpoffroad a3"' in page and "Bin A3" in page
    assert f'data-brand="{ours.id}" data-status="ok"' in page
    assert 'class="tile low"' in parts and 'class="tile out"' in parts  # bolt low, nut below zero
    assert "2<small> can make" in products  # service kit from 2 bolts
    assert '<option value="KPOffroad">' not in page and f'<option value="{ours.id}">KPOffroad</option>' in page


# ---- shipping supplies --------------------------------------------------------


def _label_details(tracking, size, items=("1 × Kit",)):
    """A 'purchased a shipping label' timeline entry's details, as Shopify sends them."""
    text = lambda s: {"type": "text", "content": s, "options": {}}
    pair = lambda k, v: {"type": "key_value_pair", "key": [text(k)], "value": [v], "options": {}}
    return json.dumps({"root_component": {"type": "root_component", "content": [{"type": "key_value_list", "content": [
        pair("Carrier", text("USPS Priority Mail")),
        pair("Tracking number", text(tracking)),
        pair("Items in shipment", {"type": "list", "content": [
            {"type": "list_item", "content": [text(i)], "options": {}} for i in items], "options": {}}),
        pair("Weight and size", text(size)),
    ], "options": {}}]}})


def _shipped(oid, name, *labels, active=None, at="2027-01-05T10:00:00Z"):
    from app.shopify import parse_label_details
    found = [dict(parse_label_details(_label_details(t, s)), label_at=at) for t, s in labels]
    return {"id": str(oid), "name": name, "labels": found,
            "active_tracking": [t for t, _ in labels] if active is None else active}


def test_parse_label_details():
    from app.shopify import parse_label_details
    got = parse_label_details(_label_details("9205590", "8.75 × 5.5 × 1.75 in • 4.85 lb", ["1 × Kit", "1 × Sticker"]))
    assert got["tracking"] == "9205590" and got["dims"] == (8.75, 5.5, 1.75)
    assert got["size"] == "8.75 × 5.5 × 1.75 in • 4.85 lb" and got["carrier"] == "USPS Priority Mail"
    assert "1 × Sticker" in got["items"]
    assert parse_label_details(_label_details("1Z", "30 × 20 × 10 cm • 2 kg"))["dims"] == pytest.approx((11.811, 7.874, 3.937), abs=0.001)
    assert parse_label_details("not json")["dims"] is None and parse_label_details(None)["tracking"] == ""


def test_shipping_supply_form_and_pages(app, client):
    r = client.post("/items/new", data={"kind": "supply", "name": "Small Box", "on_hand": "50",
                                        "box_length": "8.75", "box_width": "5.5", "box_height": "1.75"})
    box = db.session.scalar(db.select(Item).where(Item.name == "Small Box"))
    assert r.status_code == 302 and box.kind == "supply" and box.dimensions == (8.75, 5.5, 1.75)
    assert box.fits_size((1.75, 8.75, 5.5)) and not box.fits_size((9.5, 6.5, 2.25))
    client.post("/items/new", data={"kind": "supply", "name": "Packing Paper", "on_hand": "3"})
    paper = db.session.scalar(db.select(Item).where(Item.name == "Packing Paper"))
    assert paper.dimensions is None and paper.dimensions_text == ""
    page = client.get(f"/items/{box.id}").data.decode()
    assert "Shipping supply · 8.75 × 5.5 × 1.75 in" in page and "Shipped in this" in page
    assert "no size set" in client.get(f"/items/{paper.id}").data.decode()
    assert "Small Box" in client.get("/items?kind=supply").data.decode()
    dash = client.get("/").data.decode()
    supplies = dash.split('data-kind="supply"')[1].split("</section>")[0]
    assert f'/items/{box.id}"' in supplies and "8.75 × 5.5 × 1.75 in" in supplies
    # Supplies aren't offered as parts.
    kit = make("Kit", 0)
    make("Bolt", 4, kind="part")
    form = client.get(f"/items/{kit.id}/edit").data.decode()
    bom_choices = form.split('id="bom-template"')[1]
    assert "Bolt" in bom_choices and "Small Box" not in bom_choices
    options_page = client.get(f"/items/{kit.id}/sub-variations/new").data.decode()
    assert "Bolt" in options_page and "Small Box" not in options_page
    assert "Small Box" not in client.get(f"/items/{kit.id}").data.decode()  # not offered to add as a part


def test_supplies_not_taken_when_order_sells(app):
    box = make("Small Box", 10, kind="supply")
    bolt = make("Bolt", 10, kind="part")
    kit = make("Kit", 0, made_to_order=True)
    kit.components = [BomLine(component=bolt, quantity=2), BomLine(component=box, quantity=1)]
    db.session.commit()
    kit.shopify_variant_id = "901"
    db.session.commit()
    apply_order(order(9001, ("901", None, 1)))
    assert (bolt.on_hand, box.on_hand) == (8, 10)


def test_shipping_labels_take_matching_box(app):
    from app.inventory import assign_package, record_packages, rematch_packages
    from app.models import ShippedPackage

    small = make("Small Box", 10, kind="supply", box_length=8.75, box_width=5.5, box_height=1.75)
    medium = make("Medium Box", 10, kind="supply", box_length=9.5, box_width=6.5, box_height=2.25)
    flat = make("Flat Box", 10, kind="supply")  # size not entered yet
    started = "2027-01-01T00:00:00Z"
    counts = record_packages([
        _shipped(1, "#1", ("T1", "8.75 × 5.5 × 1.75 in • 4 lb")),
        _shipped(2, "#2", ("T2", "6.5 × 9.5 × 2.25 in • 8 lb"), ("T3", "8.75 × 5.5 × 1.75 in • 1 lb")),  # 2 boxes
        _shipped(3, "#3", ("T4", "12 × 9.5 × 1 in • 2 lb")),  # no supply this size
        _shipped(4, "#4", ("T5", "8.75 × 5.5 × 1.75 in • 4 lb"), at="2026-12-20T10:00:00Z"),  # before start
        _shipped(5, "#5", ("T6", "8.75 × 5.5 × 1.75 in • 4 lb"), active=[]),  # not on a shipment yet
    ], started)
    assert counts == {"taken": 3, "unmatched": 1, "returned": 0}
    assert (small.on_hand, medium.on_hand, flat.on_hand) == (8, 9, 10)
    move = db.session.scalar(db.select(Movement).where(Movement.reason == "shipped", Movement.reference == "#1"))
    assert move.delta == -1 and move.order_id == "1" and "T1" in move.note
    # Reading the same labels again changes nothing.
    assert record_packages([_shipped(1, "#1", ("T1", "8.75 × 5.5 × 1.75 in • 4 lb"))], started)["taken"] == 0
    assert small.on_hand == 8
    # The label shows up on its shipment later: taken then.
    assert record_packages([_shipped(5, "#5", ("T6", "8.75 × 5.5 × 1.75 in • 4 lb"))], started)["taken"] == 1
    assert small.on_hand == 7
    # Voided label: the box goes back.
    assert record_packages([_shipped(1, "#1", ("T1", "8.75 × 5.5 × 1.75 in"), active=[])], started)["returned"] == 1
    assert small.on_hand == 8
    # Add the size to the supply, then match again.
    flat.box_length, flat.box_width, flat.box_height = 12, 9.5, 1
    db.session.commit()
    assert rematch_packages() == (1, 0) and flat.on_hand == 9
    # Two supplies the same size: flagged, then chosen by hand.
    make("Other Medium", 5, kind="supply", box_length=9.5, box_width=6.5, box_height=2.25)
    record_packages([_shipped(6, "#6", ("T7", "9.5 × 6.5 × 2.25 in"))], started)
    pkg = db.session.scalar(db.select(ShippedPackage).where(ShippedPackage.tracking_number == "T7"))
    assert pkg.status == "unmatched" and "Several shipping supplies" in pkg.note and "Other Medium" in pkg.note
    assert assign_package(pkg, medium) and medium.on_hand == 8 and pkg.status == "taken"
    assert not assign_package(pkg, medium) and medium.on_hand == 8  # only once


def test_order_updated_webhook_takes_box(app, client, monkeypatch):
    from app import webhooks
    from app.models import Setting

    box = make("Small Box", 10, kind="supply", box_length=8.75, box_width=5.5, box_height=1.75)
    Setting.put("packages_started_at", "2027-01-01T00:00:00Z")
    db.session.commit()
    asked = []
    labels = {"active": ["T1"]}

    class Fake:
        def order_shipping_labels(self, order_id):
            asked.append(order_id)
            return _shipped(order_id, "#1400", ("T1", "8.75 × 5.5 × 1.75 in • 4 lb"), active=labels["active"])

    monkeypatch.setattr(webhooks.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    url = "/webhooks/shopify/orders-updated"
    unshipped = {"id": 1400, "name": "#1400", "fulfillments": []}
    shipped = {"id": 1400, "name": "#1400",
               "fulfillments": [{"status": "success", "tracking_number": "T1", "tracking_numbers": ["T1"]}]}
    assert signed_post(client, url, unshipped).json["result"] == "nothing to check"  # no shipment: Shopify not asked
    assert signed_post(client, url, shipped).status_code == 200
    assert box.on_hand == 9 and asked == [1400]
    assert signed_post(client, url, shipped).json["result"] == "nothing to check"  # already handled
    # Label voided: the shipment is cancelled, the box goes back.
    labels["active"] = []
    voided = {"id": 1400, "fulfillments": [{"status": "cancelled", "tracking_number": "T1"}]}
    signed_post(client, url, voided)
    assert box.on_hand == 10 and asked == [1400, 1400]
    assert client.post(url, json=shipped).status_code == 401  # unsigned


def test_sync_orders_reads_labels_and_orders_page_shows_packages(app, client, monkeypatch):
    from app import views
    from app.models import Setting

    box = make("Small Box", 10, kind="supply", box_length=8.75, box_width=5.5, box_height=1.75)
    shirt = make("Shirt", 5, shopify_variant_id="970")
    apply_order({"id": 1400, "name": "#1400", "line_items": [{"variant_id": 970, "quantity": 1}]})
    apply_order({"id": 1401, "name": "#1401", "line_items": [{"variant_id": 970, "quantity": 1}]})
    Setting.put("packages_started_at", "2027-01-01T00:00:00Z")
    db.session.commit()
    seen = []

    class Fake:
        def orders_since(self, since):
            return []

        def shipping_labels(self, since):
            seen.append(since)
            return [_shipped(1400, "#1400", ("T1", "8.75 × 5.5 × 1.75 in • 4 lb")),
                    _shipped(1401, "#1401", ("T2", "11 × 8.5 × 5.5 in • 7 lb"))]

    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    r = client.post("/shopify/sync-orders", data={"next": "/orders"}, follow_redirects=True)
    page = r.data.decode()
    assert seen == ["2027-01-01T00:00:00Z"] and box.on_hand == 9
    assert "1 box(es) taken off for shipped packages" in page and "1 shipped package(s) didn&#39;t match" in page
    assert "Shipped in" in page and "Small Box</a>" in page and "box not matched" in page
    assert "Packages to sort out" in page and "11 × 8.5 × 5.5 in • 7 lb" in page
    # Pick the box by hand from the Orders page.
    import re
    pkg_id = re.search(r"/packages/(\d+)/assign", page).group(1)
    big = make("Big Box", 4, kind="supply")
    client.post(f"/packages/{pkg_id}/assign", data={"supply_id": big.id, "next": "/orders"})
    assert big.on_hand == 3
    assert "Packages to sort out" not in client.get("/orders").data.decode()
    # The next sync looks back a day before the last one, not before the start.
    client.post("/shopify/sync-orders", data={"next": "/orders"})
    assert len(seen) == 2 and seen[1] >= "2027-01-01T00:00:00Z" and box.on_hand == 9


def test_register_webhooks_includes_shipments(app, client, monkeypatch):
    from app import views

    topics = []

    class Fake:
        def register_webhook(self, topic, url):
            topics.append((topic, url.rsplit("/", 1)[-1]))
            if topic == "ORDERS_CANCELLED":
                raise views.ShopifyError("You cannot create a webhook subscription with the specified topic")

    app.config["APP_URL"] = "https://inv.example.com"
    monkeypatch.setattr(views.ShopifyClient, "from_config", classmethod(lambda cls: Fake()))
    page = client.post("/shopify/webhooks", follow_redirects=True).data.decode()
    # One failing doesn't stop the rest, and each result is reported.
    assert [t for t, _ in topics] == ["ORDERS_CREATE", "ORDERS_CANCELLED", "ORDERS_UPDATED"]
    assert ("ORDERS_UPDATED", "orders-updated") in topics
    assert "Webhooks registered for new orders, shipments" in page
    assert "Couldn&#39;t register the webhook for cancelled orders: You cannot create" in page
