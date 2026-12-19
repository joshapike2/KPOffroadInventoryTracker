from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Brand(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    # False = drop-shipped: its products are ignored when orders come in.
    stocked = db.Column(db.Boolean, nullable=False, default=True)
    notes = db.Column(db.Text)

    items = db.relationship("Item", back_populates="brand")


class Item(db.Model):
    """A product you sell (kind='product') or a part/raw material (kind='part')."""

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(10), nullable=False, default="product")
    name = db.Column(db.String(255), nullable=False)
    sku = db.Column(db.String(120), unique=True)
    brand_id = db.Column(db.Integer, db.ForeignKey("brand.id"))
    on_hand = db.Column(db.Integer, nullable=False, default=0)
    reorder_point = db.Column(db.Integer, nullable=False, default=0)
    unit_cost = db.Column(db.Float)
    location = db.Column(db.String(120))
    supplier = db.Column(db.String(120))
    notes = db.Column(db.Text)
    # True = we stock it, False = drop-shipped (orders ignored), None = follow the brand.
    stocked = db.Column(db.Boolean)
    # Shares one stock count with this item (e.g. the same kit sold as several
    # variants). The count lives on the source; this row mirrors it.
    stock_source_id = db.Column(db.Integer, db.ForeignKey("item.id"), index=True)
    # When sold, use up this item's parts list instead of finished stock.
    made_to_order = db.Column(db.Boolean, nullable=False, default=False)
    archived = db.Column(db.Boolean, nullable=False, default=False)

    shopify_variant_id = db.Column(db.String(40), unique=True)
    shopify_inventory_item_id = db.Column(db.String(40))
    shopify_title = db.Column(db.String(255))

    brand = db.relationship("Brand", back_populates="items")
    components = db.relationship(
        "BomLine",
        foreign_keys="BomLine.product_id",
        cascade="all, delete-orphan",
        back_populates="product",
    )
    option_rules = db.relationship(
        "OptionRule",
        foreign_keys="OptionRule.product_id",
        cascade="all, delete-orphan",
        back_populates="product",
        order_by="OptionRule.option_name, OptionRule.option_value",
    )

    stock_source = db.relationship(
        "Item", remote_side="Item.id", foreign_keys=[stock_source_id], back_populates="sharers"
    )
    sharers = db.relationship(
        "Item", foreign_keys=[stock_source_id], back_populates="stock_source", order_by="Item.name"
    )

    @property
    def stock_root(self):
        """The item that actually holds this item's count."""
        return self.stock_source or self

    @property
    def stock_group(self):
        root = self.stock_root
        return [root] + list(root.sharers)

    @property
    def stocked_effective(self):
        if self.stocked is not None:
            return self.stocked
        return self.brand is None or self.brand.stocked

    @property
    def tracked(self):
        return not self.archived and self.stocked_effective

    @staticmethod
    def tracked_clause():
        """SQL version of `tracked`; the query must outer-join Brand."""
        return db.and_(
            Item.archived.is_(False),
            db.or_(
                Item.stocked.is_(True),
                db.and_(
                    Item.stocked.is_(None),
                    db.or_(Brand.id.is_(None), Brand.stocked.is_(True)),
                ),
            ),
        )

    @property
    def parts_based(self):
        """Made to order from a parts list: availability comes from the parts."""
        return self.made_to_order and bool(self.components)

    @property
    def available(self):
        """What can be sold right now."""
        return self.buildable if self.parts_based else self.on_hand

    @property
    def low(self):
        # Linked items are reported once, on the item that holds the count.
        if self.stock_source_id:
            return False
        return self.reorder_point > 0 and self.available <= self.reorder_point

    @property
    def buildable(self):
        """How many could be built from parts currently on hand."""
        if not self.components:
            return None
        return max(
            0, min(line.component.on_hand // line.quantity for line in self.components)
        )

    @property
    def limiting_parts(self):
        """The parts that cap `buildable` (the ones to restock first)."""
        if not self.components:
            return []
        n = self.buildable
        return [
            line for line in self.components
            if max(0, line.component.on_hand) // line.quantity <= n
        ]


class BomLine(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("item.id"), nullable=False)
    component_id = db.Column(db.Integer, db.ForeignKey("item.id"), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=1)

    product = db.relationship("Item", foreign_keys=[product_id], back_populates="components")
    component = db.relationship("Item", foreign_keys=[component_id])

    __table_args__ = (db.UniqueConstraint("product_id", "component_id"),)


class Movement(db.Model):
    """Every stock change, so counts can always be explained."""

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("item.id"), nullable=False, index=True)
    delta = db.Column(db.Integer, nullable=False)
    balance_after = db.Column(db.Integer, nullable=False)
    # sale | cancel | build | receive | adjust | count | import
    reason = db.Column(db.String(20), nullable=False)
    order_id = db.Column(db.String(40), index=True)
    reference = db.Column(db.String(120))
    note = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    item = db.relationship("Item")


class ProcessedOrder(db.Model):
    """One row per Shopify order, so a webhook retry never deducts twice."""

    id = db.Column(db.Integer, primary_key=True)
    shopify_order_id = db.Column(db.String(40), unique=True, nullable=False)
    order_name = db.Column(db.String(40))
    status = db.Column(db.String(20), nullable=False, default="applied")  # applied | cancelled
    lines_applied = db.Column(db.Integer, nullable=False, default=0)
    source = db.Column(db.String(20))
    processed_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    lines = db.relationship(
        "OrderLine", back_populates="order", cascade="all, delete-orphan", order_by="OrderLine.id"
    )


class OrderLine(db.Model):
    """A line from a Shopify order, with the options the customer chose
    (Infinite Options and similar apps send these as line-item properties)."""

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("processed_order.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("item.id"), index=True)
    title = db.Column(db.String(255))
    sku = db.Column(db.String(120))
    variant_id = db.Column(db.String(40))
    quantity = db.Column(db.Integer, nullable=False, default=1)
    properties = db.Column(db.JSON, nullable=False, default=list)  # [[name, value], ...]

    order = db.relationship("ProcessedOrder", back_populates="lines")
    item = db.relationship("Item")


class OptionRule(db.Model):
    """When `product` sells with option `option_name` = `option_value`,
    use up `quantity` of `component` per unit sold."""

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("item.id"), nullable=False, index=True)
    option_name = db.Column(db.String(255), nullable=False)
    option_value = db.Column(db.String(255), nullable=False)  # "*" matches any value
    component_id = db.Column(db.Integer, db.ForeignKey("item.id"), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=1)

    product = db.relationship("Item", foreign_keys=[product_id], back_populates="option_rules")
    component = db.relationship("Item", foreign_keys=[component_id])

    def matches(self, properties):
        """Return the matching property value, or None."""
        want_name = self.option_name.strip().lower()
        want_value = self.option_value.strip().lower()
        for name, value in properties:
            if str(name).strip().lower() != want_name:
                continue
            value = str(value).strip()
            if want_value == "*" and value:
                return value
            # Checkbox-style options can hold several comma-separated choices.
            choices = {value.lower()} | {v.strip().lower() for v in value.split(",")}
            if want_value in choices:
                return value
        return None


class Setting(db.Model):
    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.Text)

    @staticmethod
    def get(key, default=None):
        row = db.session.get(Setting, key)
        return row.value if row else default

    @staticmethod
    def put(key, value):
        row = db.session.get(Setting, key)
        if row:
            row.value = value
        else:
            db.session.add(Setting(key=key, value=value))
