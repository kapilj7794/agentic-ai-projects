"""Builds the demo shop database: a homeware retailer's 2026 orders, customers, products, shipments, refunds and stock.
Fixed seed, so every run (and every eval) sees the same data.

Run:  python -m ask_data.seed
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, email TEXT NOT NULL, phone TEXT NOT NULL,
    region TEXT NOT NULL, segment TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE suppliers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, country TEXT NOT NULL);
CREATE TABLE products (sku TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, supplier_id INTEGER NOT NULL
    REFERENCES suppliers(id), unit_cost REAL NOT NULL, list_price REAL NOT NULL);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id), ordered_at TEXT NOT NULL,
    channel TEXT NOT NULL, region TEXT NOT NULL, status TEXT NOT NULL, promo_code TEXT);
CREATE TABLE order_lines (order_id INTEGER NOT NULL REFERENCES orders(id), sku TEXT NOT NULL REFERENCES products(sku),
    qty INTEGER NOT NULL, unit_price REAL NOT NULL, discount REAL NOT NULL DEFAULT 0, PRIMARY KEY (order_id, sku));
CREATE TABLE warehouses (id INTEGER PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL);
CREATE TABLE shipments (order_id INTEGER PRIMARY KEY REFERENCES orders(id), warehouse_id INTEGER NOT NULL
    REFERENCES warehouses(id), carrier TEXT NOT NULL, shipped_at TEXT NOT NULL, promised_at TEXT NOT NULL, delivered_at TEXT);
CREATE TABLE refunds (id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id), sku TEXT NOT NULL,
    qty INTEGER NOT NULL, amount REAL NOT NULL, reason TEXT NOT NULL, refunded_at TEXT NOT NULL);
CREATE TABLE inventory (warehouse_id INTEGER NOT NULL REFERENCES warehouses(id), sku TEXT NOT NULL REFERENCES products(sku),
    on_hand INTEGER NOT NULL, reorder_point INTEGER NOT NULL, PRIMARY KEY (warehouse_id, sku));

-- The business definitions, written once. Questions about revenue, refunds or delivery use these views.
CREATE VIEW paid_order_lines AS
SELECT o.id AS order_id, o.ordered_at, date(o.ordered_at) AS order_date, o.channel, o.region, o.promo_code,
       o.customer_id, c.segment, ol.sku, p.name AS product, p.category, p.supplier_id, ol.qty,
       ROUND(ol.qty * ol.unit_price - ol.discount, 2) AS net_amount, ROUND(ol.qty * p.unit_cost, 2) AS cost
FROM orders o JOIN order_lines ol ON ol.order_id = o.id JOIN products p ON p.sku = ol.sku
JOIN customers c ON c.id = o.customer_id
WHERE o.status = 'paid';
CREATE VIEW refund_lines AS
SELECT r.id AS refund_id, r.order_id, r.sku, p.name AS product, p.category, r.qty, r.amount, r.reason, r.refunded_at,
       date(r.refunded_at) AS refund_date
FROM refunds r JOIN products p ON p.sku = r.sku;
CREATE VIEW deliveries AS
SELECT s.order_id, o.ordered_at, s.warehouse_id, w.name AS warehouse, s.carrier, s.shipped_at, s.promised_at,
       s.delivered_at,
       CASE WHEN s.delivered_at IS NULL THEN NULL WHEN s.delivered_at <= s.promised_at THEN 1 ELSE 0 END AS on_time,
       ROUND(julianday(s.delivered_at) - julianday(o.ordered_at), 2) AS days_to_deliver
FROM shipments s JOIN orders o ON o.id = s.order_id JOIN warehouses w ON w.id = s.warehouse_id;
"""

CATEGORIES = {
    "Kitchen": ["Copper Kettle", "Cast Iron Pan", "Chef Knife", "Ceramic Mug Set", "Glass Storage Jars", "Bamboo Board",
                "Espresso Maker"],
    "Bedding": ["Linen Duvet Cover", "Cotton Sheet Set", "Down Pillow", "Wool Throw", "Weighted Blanket", "Silk Pillowcase"],
    "Bath": ["Waffle Towel Set", "Bath Mat", "Teak Bath Caddy", "Shower Curtain", "Robe"],
    "Lighting": ["Brass Floor Lamp", "Rattan Pendant", "Desk Lamp", "String Lights", "Table Lamp"],
    "Furniture": ["Oak Side Table", "Lounge Chair", "Bookshelf", "Bench", "Bar Stool", "Coffee Table"],
    "Decor": ["Ceramic Vase", "Wall Mirror", "Scented Candle", "Photo Frame Set", "Cushion Cover", "Planter", "Wall Clock"],
}
SUPPLIERS = [(1, "Pacific Crafts", "Vietnam"), (2, "Lotus Ceramics", "China"), (3, "Nordic Home Co", "Denmark"),
             (4, "Teak & Co", "Indonesia"), (5, "Brightline Lighting", "China"), (6, "Hearth Textiles", "India"),
             (7, "Oakwood Furniture", "Malaysia"), (8, "Kitchen Forge", "Japan")]
CATEGORY_SUPPLIERS = {"Kitchen": [8, 2], "Bedding": [6, 3], "Bath": [6, 4], "Lighting": [5, 3], "Furniture": [7, 4],
                      "Decor": [2, 1]}
PRICE_RANGE = {"Kitchen": (18, 160), "Bedding": (35, 220), "Bath": (15, 90), "Lighting": (25, 260), "Furniture": (80, 640),
               "Decor": (12, 120)}
REGIONS = ["Central", "North", "East", "West", "North-East"]
WAREHOUSES = [(1, "Tuas DC", "West"), (2, "Changi DC", "East"), (3, "Woodlands DC", "North")]
CARRIERS = ["SwiftParcel", "LionExpress", "BayCourier"]
PROMOS = {"WELCOME10": 0.10, "SUMMER15": 0.15, "BFRIDAY25": 0.25, "TRADE5": 0.05}
FIRST = ["Aisha", "Ben", "Chloe", "Daniel", "Elena", "Farid", "Grace", "Hiro", "Isabel", "Jun", "Kavya", "Liam", "Mei",
         "Nikhil", "Olivia", "Priya", "Rahul", "Sofia", "Tom", "Wei"]
LAST = ["Tan", "Lim", "Ng", "Wong", "Koh", "Rahman", "Singh", "Chen", "Goh", "Teo", "Lee", "Kumar", "Ong", "Ho"]
MONTH_WEIGHT = [0.8, 0.75, 0.85, 0.85, 0.9, 0.95, 0.9, 0.9, 0.95, 1.0, 1.45, 0.85]  # December is half a month so far


def build(path: Path | str, seed: int = 42, orders_per_weight: int = 260) -> None:
    rng = random.Random(seed)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO suppliers VALUES (?, ?, ?)", SUPPLIERS)
    conn.executemany("INSERT INTO warehouses VALUES (?, ?, ?)", WAREHOUSES)

    products = []
    for cat, names in CATEGORIES.items():
        lo, hi = PRICE_RANGE[cat]
        for i, name in enumerate(names, 1):
            price = round(rng.uniform(lo, hi), 0) - 0.01
            products.append((f"{cat[:3].upper()}-{i:02d}", name, cat, rng.choice(CATEGORY_SUPPLIERS[cat]),
                             round(price * rng.uniform(0.35, 0.55), 2), price))
    products.append(("DEC-99", "Limited Edition Sculpture", "Decor", 1, 210.00, 489.99))  # never ordered
    conn.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?)", products)
    orderable = [p for p in products if p[0] != "DEC-99"]

    customers = []
    for cid in range(1, 801):
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        created = datetime(2025, 1, 1) + timedelta(days=rng.randint(0, 712))
        customers.append((cid, name, f"{name.lower().replace(' ', '.')}{cid}@mail.example", f"+65 9{rng.randint(1000000, 9999999)}",
                          rng.choice(REGIONS), "trade" if rng.random() < 0.15 else "retail", created.isoformat(timespec="seconds")))
    conn.executemany("INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?)", customers)

    oid, orders, lines, ships, refunds = 0, [], [], [], []
    rid = 0
    for month, weight in enumerate(MONTH_WEIGHT, 1):
        days = 14 if month == 12 else (31 if month in (1, 3, 5, 7, 8, 10) else 30 if month != 2 else 28)
        for _ in range(round(orders_per_weight * weight)):
            oid += 1
            cust = customers[rng.randrange(len(customers))]
            at = datetime(2026, month, rng.randint(1, days), rng.randint(7, 22), rng.randint(0, 59))
            if at.isoformat() < cust[6]:
                at = datetime.fromisoformat(cust[6]) + timedelta(hours=rng.randint(1, 48))
                if at.date() > config.TODAY - timedelta(days=1):
                    at = datetime(2026, 12, 14, 12, 0)
            channel = rng.choices(["web", "app", "marketplace"], [55, 30, 15])[0]
            recent = at.date() >= config.TODAY - timedelta(days=2)
            status = "pending" if recent and rng.random() < 0.5 else rng.choices(["paid", "cancelled"], [94, 6])[0]
            promo = None
            if cust[5] == "trade" and rng.random() < 0.5:
                promo = "TRADE5"
            elif rng.random() < 0.2:
                promo = "BFRIDAY25" if month == 11 else "SUMMER15" if month in (6, 7, 8) else "WELCOME10"
            orders.append((oid, cust[0], at.isoformat(timespec="seconds"), channel, cust[4], status, promo))
            for p in rng.sample(orderable, rng.choice([1, 1, 2, 2, 3, 4])):
                qty = rng.randint(2, 8) if cust[5] == "trade" else rng.choice([1, 1, 1, 2, 3])
                discount = round(qty * p[5] * PROMOS[promo], 2) if promo else 0.0
                lines.append((oid, p[0], qty, p[5], discount))
                if status == "paid" and rng.random() < 0.05:
                    rid += 1
                    rq = rng.randint(1, qty)
                    when = at + timedelta(days=rng.randint(4, 25))
                    if when.date() < config.TODAY:
                        reason = rng.choices(["damaged", "wrong_item", "changed_mind", "late_delivery"], [40, 15, 30, 15])[0]
                        refunds.append((rid, oid, p[0], rq, round(rq * p[5] - (discount * rq / qty), 2), reason,
                                        when.isoformat(timespec="seconds")))
            if status == "paid":
                wh = rng.choices([1, 2, 3], [45, 35, 20])[0]
                shipped = at + timedelta(hours=rng.randint(4, 40))
                promised = at + timedelta(days=5 if channel == "marketplace" else 3)
                delivered = shipped + timedelta(hours=rng.randint(18, 130) + (40 if rng.choice(CARRIERS) == "BayCourier" else 0))
                carrier = rng.choice(CARRIERS)
                if carrier == "BayCourier":
                    delivered += timedelta(hours=30)
                if delivered.date() >= config.TODAY:
                    delivered = None
                if shipped.date() >= config.TODAY:  # not shipped yet: the data ends on the day before today
                    continue
                ships.append((oid, wh, carrier, shipped.isoformat(timespec="seconds"), promised.isoformat(timespec="seconds"),
                              delivered.isoformat(timespec="seconds") if delivered else None))
    conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)", orders)
    conn.executemany("INSERT INTO order_lines VALUES (?, ?, ?, ?, ?)", lines)
    conn.executemany("INSERT INTO shipments VALUES (?, ?, ?, ?, ?, ?)", ships)
    conn.executemany("INSERT INTO refunds VALUES (?, ?, ?, ?, ?, ?, ?)", refunds)
    conn.executemany("INSERT INTO inventory VALUES (?, ?, ?, ?)",
                     [(w[0], p[0], rng.randint(0, 180), rng.choice([20, 30, 40, 50])) for w in WAREHOUSES for p in products])
    conn.commit()
    conn.close()


def main() -> None:
    build(config.DATA_DB)
    conn = sqlite3.connect(config.DATA_DB)
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("customers", "products", "orders", "order_lines", "shipments", "refunds", "inventory")}
    print(f"Built {config.DATA_DB}")
    print(json.dumps(counts, indent=2))


if __name__ == "__main__":
    main()
