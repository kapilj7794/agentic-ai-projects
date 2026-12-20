"""The catalogue the model reads: tables, columns and the business definitions, written once.

"Revenue" means one thing in this company. Writing the definitions here (and as views in the database) means
every question about revenue, refunds or delivery uses the same numbers the finance team uses.
"""

from __future__ import annotations

from . import config

CATALOGUE = f"""Database: {config.COMPANY}, an online homeware retailer in Singapore. SQLite. Today is \
{config.TODAY.isoformat()}; the data runs from 2025 (customers) and 1 Jan 2026 (orders) to {config.TODAY.isoformat()}.
Timestamps are ISO-8601 text ('2026-11-03T14:20:00'). Use date(), strftime() and BETWEEN on dates.
Quarters: Q1 = Jan-Mar, Q2 = Apr-Jun, Q3 = Jul-Sep, Q4 = Oct-Dec.

VIEWS (use these for anything about revenue, refunds or delivery):
paid_order_lines: one row per product line of a PAID order (cancelled and pending orders are excluded).
  order_id, ordered_at, order_date, channel ('web','app','marketplace'), region, promo_code, customer_id,
  segment ('retail','trade'), sku, product, category, supplier_id, qty, net_amount (after line discount), cost
refund_lines: one row per refund. refund_id, order_id, sku, product, category, qty, amount, reason
  ('damaged','wrong_item','changed_mind','late_delivery'), refunded_at, refund_date
deliveries: one row per shipped order. order_id, ordered_at, warehouse_id, warehouse, carrier, shipped_at,
  promised_at, delivered_at (NULL if not yet delivered), on_time (1/0, NULL if not delivered), days_to_deliver

TABLES:
orders: id, customer_id, ordered_at, channel, region, status ('paid','cancelled','pending'), promo_code
order_lines: order_id, sku, qty, unit_price, discount
customers: id, region ('Central','North','East','West','North-East'), segment, created_at
  (full_name, email and phone are personal data: they cannot be read in any query)
products: sku, name, category ('Kitchen','Bedding','Bath','Lighting','Furniture','Decor'), supplier_id, unit_cost, list_price
suppliers: id, name, country
warehouses: id, name ('Tuas DC','Changi DC','Woodlands DC'), region
shipments: order_id, warehouse_id, carrier, shipped_at, promised_at, delivered_at
refunds: id, order_id, sku, qty, amount, reason, refunded_at
inventory: warehouse_id, sku, on_hand, reorder_point

DEFINITIONS (always use these):
- revenue = SUM(net_amount) FROM paid_order_lines, by order_date. Paid orders only, after discounts, before refunds.
- refunds = SUM(amount) FROM refund_lines, by refund_date.
- net revenue for a period = revenue (by order_date) minus refunds (by refund_date) in that period.
- orders = COUNT(DISTINCT order_id) FROM paid_order_lines, unless the question is about cancelled or all orders.
- average order value (AOV) = revenue / orders.
- refund rate = SUM(refund_lines.qty) / SUM(paid_order_lines.qty) for the same products and period (units).
- gross margin % = (revenue - SUM(cost)) / revenue * 100.
- on-time rate = AVG(on_time) over delivered shipments, by ordered_at; days to deliver = AVG(days_to_deliver).
- new customers = customers whose created_at falls in the period.
- below reorder point = inventory.on_hand < inventory.reorder_point.
"""


def describe() -> str:
    return CATALOGUE
