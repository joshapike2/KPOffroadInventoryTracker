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


KIND_LABELS = {"product": "Product", "part": "Part", "supply": "Shipping supply"}


class Item(db.Model):
    """A product you sell (kind='product'), a part/raw material (kind='part'), or a
    shipping supply such as a box (kind='supply'). Boxes come off their count when
    an order ships with a Shopify label of the same size, not when it sells."""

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
    # This variant's own options in Shopify, e.g. [["Add Dorman Hubs", "Yes - Add Hubs"]].
    # Sub-variations match these as well as Infinite Options on the order.
    variant_options = db.Column(db.JSON)
    # Shipping supplies: outside size in inches, as entered when buying a label.
    box_length = db.Column(db.Float)
    box_width = db.Column(db.Float)
    box_height = db.Column(db.Float)

    brand = db.relationship("Brand", back_populates="items")
    components = db.relationship(
        "BomLine",
        foreign_keys="BomLine.product_id",
        cascade="all, delete-orphan",
        back_populates="product",
    )
    # Sub-variations. Only meaningful on a group's stock_root; use `sub_variations`.
    option_sets = db.relationship(
        "OptionSet",
        cascade="all, delete-orphan",
        back_populates="product",
        order_by="OptionSet.option_name, OptionSet.option_value",
    )

    stock_source = db.relationship(
        "Item", remote_side="Item.id", foreign_keys=[stock_source_id], back_populates="sharers"
    )
    sharers = db.relationship(
        "Item", foreign_keys=[stock_source_id], back_populates="stock_source", order_by="Item.name"
    )

    @property
    def kind_label(self):
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def is_supply(self):
        return self.kind == "supply"

    @property
    def dimensions(self):
        """(l, w, h) when all three are set, else None."""
        dims = (self.box_length, self.box_width, self.box_height)
        return dims if all(d for d in dims) else None

    @property
    def dimensions_text(self):
        return size_text(self.dimensions) if self.dimensions else ""

    def fits_size(self, dims, tolerance=0.06):
        """Same box as a label of size `dims` (any order of the three sides)."""
        mine = self.dimensions
        if not mine or not dims:
            return False
        return all(abs(a - b) <= tolerance for a, b in zip(sorted(mine), sorted(dims)))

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
    def sub_variations(self):
        """Option sets for this product, shared across its linked-stock group."""
        if self.kind != "product":
            return []
        return self.stock_root.option_sets

    @property
    def has_sub_variations(self):
        return bool(self.sub_variations)

    def option_values(self, properties=()):
        """What sub-variations match against: this variant's Shopify options
        plus the options chosen on the order (Infinite Options)."""
        return [list(o) for o in (self.variant_options or [])] + [list(p) for p in properties or []]

    @property
    def parts_list(self):
        """General parts list, shared across the linked-stock group. Like the
        count, it's kept on stock_root; use this rather than `components`."""
        if self.kind != "product":
            return []
        return self.stock_root.components

    @property
    def is_made_to_order(self):
        """The group's made-to-order setting (also kept on stock_root)."""
        return self.kind == "product" and bool(self.stock_root.made_to_order)

    @property
    def parts_based(self):
        """Made to order from a parts list: availability comes from the parts."""
        return self.is_made_to_order and bool(self.parts_list) and not self.has_sub_variations

    @property
    def available(self):
        """What can be sold right now. For sub-variation products, the most of
        any one sub-variation (they may share parts, so these don't add up)."""
        if self.has_sub_variations:
            # The parts list alone counts too (an order may match no sub-variation).
            extra = [self.buildable] if self.parts_list else []
            return max([s.available for s in self.sub_variations] + extra)
        return self.buildable if self.parts_based else self.on_hand

    @property
    def sub_variations_out(self):
        return [s for s in self.sub_variations if s.available <= 0]

    @property
    def low(self):
        # Linked items are reported once, on the item that holds the count.
        if self.stock_source_id:
            return False
        if self.has_sub_variations:
            return self.reorder_point > 0 and any(
                s.available <= self.reorder_point for s in self.sub_variations
            )
        return self.reorder_point > 0 and self.available <= self.reorder_point

    @property
    def buildable(self):
        """How many could be built from parts currently on hand."""
        if not self.parts_list:
            return None
        return max(
            0, min(line.component.on_hand // line.quantity for line in self.parts_list)
        )

    @property
    def limiting_parts(self):
        """The parts that cap `buildable` (the ones to restock first)."""
        if not self.parts_list:
            return []
        n = self.buildable
        return [
            line for line in self.parts_list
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


def size_text(dims):
    return " × ".join(f"{d:g}" for d in dims) + " in"


class ShippedPackage(db.Model):
    """A package sent with a Shopify shipping label, and the shipping supply
    (box) it used. One row per label, keyed by tracking number, so reading the
    same label twice never takes two boxes."""

    id = db.Column(db.Integer, primary_key=True)
    tracking_number = db.Column(db.String(120), unique=True, nullable=False)
    shopify_order_id = db.Column(db.String(40), index=True)
    order_name = db.Column(db.String(40))
    size = db.Column(db.String(120))  # as Shopify shows it, e.g. "8.75 × 5.5 × 1.75 in • 4.85 lb"
    length = db.Column(db.Float)
    width = db.Column(db.Float)
    height = db.Column(db.Float)
    item_id = db.Column(db.Integer, db.ForeignKey("item.id"), index=True)
    # taken: box taken off the count · unmatched: no single supply has this
    # size (nothing taken yet) · voided: the label was voided (any box went back)
    status = db.Column(db.String(20), nullable=False, default="taken")
    note = db.Column(db.String(255))
    label_at = db.Column(db.DateTime)
    processed_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    item = db.relationship("Item")

    @property
    def dims(self):
        return (self.length, self.width, self.height) if self.length else None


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
    # For sub-variation products: labels of the sub-variations used, "" if none
    # matched (so no parts were deducted), None for other products.
    option_match = db.Column(db.String(500))

    order = db.relationship("ProcessedOrder", back_populates="lines")
    item = db.relationship("Item")


class OptionSet(db.Model):
    """A sub-variation: when `product` sells with option `option_name` =
    `option_value`, it uses up this set's parts (per unit sold).

    Sets belong to the item that holds a shared-stock group's count, so every
    linked item uses the same sub-variations.
    """

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("item.id"), nullable=False, index=True)
    option_name = db.Column(db.String(255), nullable=False)
    # "*" matches any value; several choices are stored as "A | B" (any one matches).
    option_value = db.Column(db.Text, nullable=False)
    # Used when an order doesn't choose this option at all (e.g. a kit ordered
    # with no options counts as "Kit: Cam Tabs Only").
    is_default = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    product = db.relationship("Item", back_populates="option_sets")
    parts = db.relationship(
        "OptionSetPart",
        back_populates="option_set",
        cascade="all, delete-orphan",
        order_by="OptionSetPart.id",
    )
    swaps = db.relationship(
        "OptionSetSwap",
        back_populates="option_set",
        cascade="all, delete-orphan",
        order_by="OptionSetSwap.id",
    )

    @property
    def label(self):
        return option_label(self.option_name, self.option_value)

    def _swapped(self, properties=None, only=None):
        """{component_id: [component, qty, bag]} after swaps, and the swaps applied.
        A replacement goes in the bag of the part it replaces; an added part
        goes in no bag (unless it joins a part already in one)."""
        parts = {p.component_id: [p.component, p.quantity, p.bag] for p in self.parts}
        if only is not None:
            candidates = only
        else:
            candidates = [s for s in self.swaps if s.matches(properties or [])]
        applied = []
        for swap in candidates:
            replaced_qty = replaced_bag = None
            if swap.replace_id:
                if swap.replace_id not in parts:
                    continue  # that part isn't in this sub-variation (any more)
                _c, replaced_qty, replaced_bag = parts.pop(swap.replace_id)
            if swap.with_id:
                n = swap.quantity or replaced_qty or 1
                if swap.with_id in parts:
                    parts[swap.with_id][1] += n
                else:
                    parts[swap.with_id] = [swap.with_component, n, replaced_bag]
            applied.append(swap)
        return parts, applied

    def effective_parts(self, properties=None, only=None):
        """The parts to use, as [(component, qty)], after applying swaps.

        Applies the swaps whose option matches `properties`, or exactly the
        swaps in `only`. Returns (parts, swaps_applied).
        """
        parts, applied = self._swapped(properties, only)
        return [(c, q) for c, q, _bag in parts.values()], applied

    def bags(self, properties=None):
        """The pre-made bags one unit uses, after swaps:
        [(bag name, ((component, qty), ...))], contents sorted by part name."""
        parts, _ = self._swapped(properties)
        grouped = {}
        for component, qty, bag in parts.values():
            if bag:
                grouped.setdefault(bag, []).append((component, qty))
        return [
            (bag, tuple(sorted(contents, key=lambda cq: cq[0].name.lower())))
            for bag, contents in sorted(grouped.items())
        ]

    def with_parts_list(self, parts):
        """`parts` plus the product's parts list, which every order also uses."""
        total = {}
        for c, q in list(parts) + [(l.component, l.quantity) for l in self.product.components]:
            total[c.id] = [c, total.get(c.id, [c, 0])[1] + q]
        return [(c, q) for c, q in total.values()]

    @staticmethod
    def _can_make(parts):
        if not parts:
            return 0
        return max(0, min(max(0, c.on_hand) // q for c, q in parts))

    @property
    def available(self):
        """How many of this sub-variation the parts on hand can make
        (counting the product's parts list, which is used too)."""
        return self._can_make(self.with_parts_list((p.component, p.quantity) for p in self.parts))

    @property
    def swap_choices(self):
        """Swaps grouped by the choice that triggers them, since an order applies
        them together. Each is {label, swaps, available, short}, where
        `available` is how many complete units can be made with that choice and
        `short` is the [(component, qty)] holding it back."""
        groups = {}
        for swap in self.swaps:
            key = (swap.option_name.strip().lower(), swap.option_value.strip().lower())
            groups.setdefault(key, []).append(swap)
        out = []
        for (_name, value), swaps in groups.items():
            if value == "*":
                parts, _ = self.effective_parts(only=swaps)
            else:  # exactly what an order with this choice would use
                parts, _ = self.effective_parts([[swaps[0].option_name, split_choices(value)[0]]])
            parts = self.with_parts_list(parts)
            n = self._can_make(parts)
            out.append(
                {
                    "label": swaps[0].label,
                    "swaps": swaps,
                    "available": n,
                    "short": [(c, q) for c, q in parts if max(0, c.on_hand) // q <= n],
                }
            )
        return out

    @property
    def limiting_parts(self):
        """[(component, qty)] holding back `available`."""
        n = self.available
        parts = self.with_parts_list((p.component, p.quantity) for p in self.parts)
        return [(c, q) for c, q in parts if max(0, c.on_hand) // q <= n]

    @property
    def choices(self):
        return split_choices(self.option_value)

    def same_choice(self, other):
        return self.option_name.strip().lower() == other.option_name.strip().lower() and {
            c.lower() for c in self.choices} == {c.lower() for c in other.choices}

    def matches(self, properties):
        """Return the matching property value, or None."""
        return option_matches(self.option_name, self.option_value, properties)

    def option_missing(self, properties):
        """True if the order didn't choose this option at all."""
        want = self.option_name.strip().lower()
        return not any(str(name).strip().lower() == want for name, _value in properties)


def split_choices(value):
    """A stored choice can list several, any of which matches: "A | B" -> ["A", "B"]."""
    return [c.strip() for c in str(value or "").split("|") if c.strip()]


def join_choices(values):
    """Tidy one or more choices (each may itself hold "|") into the stored form.
    "*" (any value) wins over specific choices. Returns "" if there are none."""
    out, seen = [], set()
    for v in values:
        for c in split_choices(v):
            if c.lower() not in seen:
                seen.add(c.lower())
                out.append(c)
    return "*" if "*" in seen else " | ".join(out)


def option_label(name, value):
    return f"{name}: {'any value' if value.strip() == '*' else ' or '.join(split_choices(value))}"


def option_matches(option_name, option_value, properties):
    """The customer's value if `properties` has option_name set to one of the
    choices in option_value (case-insensitive; '*' matches any value), else None."""
    want_name = option_name.strip().lower()
    wanted = {c.lower() for c in split_choices(option_value)}
    for name, value in properties:
        if str(name).strip().lower() != want_name:
            continue
        value = str(value).strip()
        if "*" in wanted and value:
            return value
        # Checkbox-style options can hold several comma-separated choices.
        chosen = {value.lower()} | {v.strip().lower() for v in value.split(",")}
        if wanted & chosen:
            return value
    return None


class OptionSetSwap(db.Model):
    """Within a sub-variation: if another option is chosen, replace one part
    with another (or just add / just remove a part)."""

    id = db.Column(db.Integer, primary_key=True)
    option_set_id = db.Column(db.Integer, db.ForeignKey("option_set.id"), nullable=False, index=True)
    option_name = db.Column(db.String(255), nullable=False)
    option_value = db.Column(db.Text, nullable=False)  # "A | B" = either one
    replace_id = db.Column(db.Integer, db.ForeignKey("item.id"))  # None = just add
    with_id = db.Column(db.Integer, db.ForeignKey("item.id"))  # None = just remove
    quantity = db.Column(db.Integer)  # None = same as the part it replaces (or 1)

    option_set = db.relationship("OptionSet", back_populates="swaps")
    replace_component = db.relationship("Item", foreign_keys=[replace_id])
    with_component = db.relationship("Item", foreign_keys=[with_id])

    @property
    def label(self):
        return option_label(self.option_name, self.option_value)

    @property
    def describe(self):
        qty = f"{self.quantity} × " if self.quantity else ""
        if self.replace_id and self.with_id:
            same = "" if self.quantity else " (same qty)"
            return f"replace {self.replace_component.name} with {qty}{self.with_component.name}{same}"
        if self.with_id:
            return f"add {qty or '1 × '}{self.with_component.name}"
        return f"remove {self.replace_component.name}"

    def matches(self, properties):
        return option_matches(self.option_name, self.option_value, properties)


class OptionSetPart(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    option_set_id = db.Column(db.Integer, db.ForeignKey("option_set.id"), nullable=False, index=True)
    component_id = db.Column(db.Integer, db.ForeignKey("item.id"), nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    # Pre-made bag this part goes in (e.g. "Nut & washer bag"); parts with the
    # same bag name in a sub-variation make up one bag. None = not bagged.
    bag = db.Column(db.String(80))

    option_set = db.relationship("OptionSet", back_populates="parts")
    component = db.relationship("Item")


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
