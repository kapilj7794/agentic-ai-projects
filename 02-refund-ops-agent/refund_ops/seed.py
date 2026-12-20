"""Builds the demo store: a homeware shop with products, customers, orders, shipments and past refunds.

The customers behind the eval emails are written out by hand below, so every test case is deliberate.
Background customers are generated from a fixed seed so the store looks realistic but never changes.

Run:  python -m refund_ops.seed
"""

from __future__ import annotations

import random
from datetime import timedelta

from . import config
from .store import Store

PRODUCTS = {
    "KET-01": ("Copper Kettle", 89.00),
    "KET-02": ("Glass Kettle", 45.00),
    "MUG-01": ("Stoneware Mug Set (4)", 32.00),
    "POT-01": ("Cast Iron Casserole", 189.00),
    "PAN-01": ("Non-stick Frying Pan", 54.00),
    "KNF-01": ("Chef's Knife", 120.00),
    "BRD-01": ("Oak Chopping Board", 38.00),
    "TEA-01": ("Ceramic Teapot", 42.00),
    "GRN-01": ("Burr Coffee Grinder", 74.00),
    "SCL-01": ("Digital Kitchen Scale", 29.00),
    "BLN-01": ("High-speed Blender", 159.00),
    "TWL-01": ("Linen Tea Towels (3)", 24.00),
    "MXR-01": ("Stand Mixer", 349.00),
    "CAN-01": ("Glass Storage Canisters (3)", 36.00),
}

CARRIERS = ["Ninja Van", "SingPost", "DHL Express"]

# Hand-written customers. Each order: (id, placed days ago, skus, shipped days ago, delivered days ago).
# shipped None = not shipped yet; delivered None = still in transit.
SCENARIOS = [
    ("C001", "Aisha Rahman", [("ORD-1001", 9, ["KET-02"], 8, 5)]),
    ("C002", "Ben Carter", [("ORD-0950", 70, ["SCL-01"], 69, 65), ("ORD-1002", 12, ["MUG-01", "TWL-01"], 11, 7)]),
    ("C003", "Chloe Tan", [("ORD-1003", 20, ["MXR-01"], 18, 15)]),
    ("C004", "Daniel Lim", [("ORD-1004", 60, ["PAN-01"], 59, 56)]),
    ("C005", "Emma Wong", [("ORD-1005", 4, ["GRN-01"], 3, None)]),
    ("C006", "Farah Ali", [("ORD-1006", 1, ["KNF-01"], None, None)]),
    ("C007", "George Ng", [("ORD-1007", 3, ["BLN-01"], 2, None)]),
    ("C008", "Hannah Lee", [("ORD-1008", 18, ["TEA-01"], 16, 13)]),
    ("C009", "Ivan Petrov", [("ORD-1009", 10, ["SCL-01"], 9, 6)]),
    ("C011", "Julia Santos", [("ORD-1010", 17, ["BRD-01"], 16, 14)]),
    ("C012", "Kevin Ong", [("ORD-1011", 15, ["POT-01"], 14, 12)]),
    ("C013", "Lena Fischer", [("ORD-1012", 9, ["CAN-01"], 8, 6)]),
    ("C014", "Mohammed Hassan", [("ORD-1013", 27, ["TWL-01"], 25, None)]),
    ("C015", "Nora Kaur", [("ORD-1014", 8, ["KET-01"], 7, 4)]),
    ("C016", "Oscar Diaz", [("ORD-1015", 14, ["SCL-01"], 13, 10)]),
    ("C017", "Priya Nair", [
        ("ORD-0901", 80, ["MUG-01"], 79, 76),
        ("ORD-0902", 50, ["CAN-01"], 49, 46),
        ("ORD-1016", 13, ["PAN-01"], 12, 9),
    ]),
    ("C018", "Quentin Moreau", [("ORD-1017", 8, ["POT-01", "TWL-01", "BRD-01"], 7, 4)]),
    ("C019", "Rita Gomez", [("ORD-1018", 20, ["KET-02"], 18, 13), ("ORD-1019", 7, ["KET-02"], 6, 3)]),
    ("C020", "Sam Okafor", [("ORD-1020", 5, ["MUG-01"], 4, 2)]),
    ("C021", "Tara Singh", [("ORD-1021", 25, ["CAN-01"], 24, 20)]),
    ("C022", "Uma Patel", [("ORD-1022", 34, ["GRN-01"], 33, 30)]),
    ("C023", "Victor Chen", [("ORD-1023", 35, ["TEA-01"], 34, 31)]),
    ("C024", "Wei Zhang", [("ORD-1024", 0, ["MXR-01"], None, None)]),
    ("C025", "Xavier Dubois", [("ORD-1025", 11, ["KNF-01"], 10, 8)]),
    ("C026", "Yasmin Ismail", [("ORD-1026", 9, ["KET-01"], 8, 6)]),
    ("C027", "Zara Ahmed", [("ORD-1027", 8, ["TWL-01"], 7, 5)]),
    ("C028", "Adam Brooks", [("ORD-1028", 5, ["BRD-01"], 4, None)]),
    ("C029", "Clara Novak", [("ORD-1029", 50, ["BLN-01"], 49, 46)]),
]

# Refunds already on file: (order, sku, days ago).
PAST_REFUNDS = [
    ("ORD-1008", "TEA-01", 10),  # Hannah's teapot was already refunded
    ("ORD-0901", "MUG-01", 70),  # Priya has two refunds in the last 90 days
    ("ORD-0902", "CAN-01", 40),
]

FIRST = ["Alex", "Bea", "Chen", "Dev", "Elif", "Finn", "Gita", "Hiro", "Ines", "Jon", "Kai", "Lina", "Marco",
         "Nia", "Omar", "Pia", "Raj", "Sara", "Tom", "Vera", "Yuki", "Zoe"]
LAST = ["Abbott", "Bose", "Cruz", "Dang", "Ellis", "Foo", "Gupta", "Hale", "Iyer", "Joshi", "Koh", "Lowe",
        "Menon", "Nash", "Ortiz", "Quek", "Reyes", "Sato", "Teo", "Varga"]


def _day(days_ago: int | None) -> str | None:
    return None if days_ago is None else (config.TODAY - timedelta(days=days_ago)).isoformat()


def _email(name: str) -> str:
    return name.lower().replace(" ", ".") + "@example.com"


def _tracking(rng: random.Random) -> str:
    return "SG" + "".join(rng.choice("0123456789") for _ in range(10))


def build(store: Store, background_customers: int = 40, seed: int = 42) -> dict[str, int]:
    rng = random.Random(seed)
    store.init()

    customers, orders, lines, shipments = [], [], [], []

    def add_order(order_id: str, customer_id: str, placed: int, skus: list[str], shipped: int | None,
                  delivered: int | None) -> None:
        status = "unfulfilled" if shipped is None else "fulfilled"
        orders.append({"id": order_id, "customer_id": customer_id, "placed_at": _day(placed), "status": status})
        for sku in skus:
            lines.append({"order_id": order_id, "sku": sku, "qty": 1, "unit_price": PRODUCTS[sku][1]})
        if shipped is not None:
            shipments.append({
                "order_id": order_id,
                "carrier": rng.choice(CARRIERS),
                "tracking_number": _tracking(rng),
                "status": "in_transit" if delivered is None else "delivered",
                "shipped_at": _day(shipped),
                "delivered_at": _day(delivered),
            })

    for customer_id, name, their_orders in SCENARIOS:
        customers.append({"id": customer_id, "name": name, "email": _email(name)})
        for order_id, placed, skus, shipped, delivered in their_orders:
            add_order(order_id, customer_id, placed, skus, shipped, delivered)

    # Background customers: 1-3 orders each, spread over the last four months, almost all delivered.
    used_names = {c["name"] for c in customers}
    next_order = 2001
    for n in range(background_customers):
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        while name in used_names:
            name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        used_names.add(name)
        customer_id = f"C{100 + n}"
        customers.append({"id": customer_id, "name": name, "email": _email(name)})
        for _ in range(rng.randint(1, 3)):
            placed = rng.randint(2, 120)
            shipped = placed - rng.randint(0, 2) if placed > 2 else None
            delivered = shipped - rng.randint(1, 5) if shipped and shipped > 6 else None
            skus = rng.sample(sorted(PRODUCTS), k=rng.randint(1, 3))
            add_order(f"ORD-{next_order}", customer_id, placed, skus, shipped, delivered)
            next_order += 1

    refunds = [
        {"order_id": order_id, "sku": sku, "amount": PRODUCTS[sku][1], "created_at": _day(days),
         "idempotency_key": f"seed:{order_id}:{sku}", "ticket_id": None}
        for order_id, sku, days in PAST_REFUNDS
    ]

    store.insert("products", [{"sku": s, "name": n, "price": p} for s, (n, p) in PRODUCTS.items()])
    store.insert("customers", customers)
    store.insert("orders", orders)
    store.insert("order_lines", lines)
    store.insert("shipments", shipments)
    store.insert("refunds", refunds)
    return {"customers": len(customers), "orders": len(orders), "order_lines": len(lines),
            "shipments": len(shipments), "refunds": len(refunds)}


def main() -> None:
    if config.DB_PATH.exists():
        config.DB_PATH.unlink()
    for suffix in ("-wal", "-shm"):
        config.DB_PATH.with_name(config.DB_PATH.name + suffix).unlink(missing_ok=True)
    counts = build(Store(config.DB_PATH))
    print(f"Built {config.DB_PATH}: " + ", ".join(f"{v} {k}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
