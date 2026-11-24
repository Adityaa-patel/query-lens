"""Build the demo database.

Small enough to generate in a couple of seconds, big enough that a sequential
scan actually hurts. Seeds are fixed so the numbers in the README stay roughly
stable between runs.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta

import db

SEED = 20260317
START = datetime(2025, 1, 1)

FIRST_NAMES = [
    "Aarav", "Mira", "Rohan", "Sofia", "Liam", "Nora", "Ishaan", "Emma", "Kai",
    "Priya", "Diego", "Yuki", "Amara", "Noah", "Leila", "Owen", "Zara", "Finn",
    "Ayesha", "Lucas",
]
LAST_NAMES = [
    "Patel", "Sharma", "Garcia", "Kim", "Okafor", "Anders", "Silva", "Haddad",
    "Novak", "Tanaka", "Meyer", "Rossi", "Khan", "Larsen", "Costa", "Ibrahim",
]
COUNTRIES = ["IN", "US", "GB", "DE", "BR", "JP", "ZA", "CA", "AU", "FR"]
CATEGORIES = ["audio", "kitchen", "outdoor", "office", "lighting", "apparel"]
ORDER_STATUS = ["paid", "paid", "paid", "pending", "shipped", "refunded"]
EVENT_KINDS = ["page_view", "page_view", "search", "add_to_cart", "checkout", "login", "signup"]

COUNTS = {
    "users": 8_000,
    "products": 800,
    "orders": 40_000,
    "order_items": 90_000,
    "events": 60_000,
}


def _when(rng: random.Random, spread_days: int = 660) -> str:
    moment = START + timedelta(days=rng.random() * spread_days, seconds=rng.randrange(86400))
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _chunks(iterable, size=1000):
    batch = []
    for item in iterable:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def generate() -> dict[str, int]:
    rng = random.Random(SEED)
    db.init()

    with db.connect(autocommit=True) as conn:
        conn.execute("BEGIN")
        try:
            for table in reversed(db.TABLES):
                conn.execute(f"DELETE FROM {table}")

            users = [
                (
                    i,
                    f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}",
                    f"user{i}@example.com",
                    rng.choice(COUNTRIES),
                    _when(rng),
                )
                for i in range(1, COUNTS["users"] + 1)
            ]
            for batch in _chunks(users):
                conn.executemany("INSERT INTO users VALUES (?, ?, ?, ?, ?)", batch)

            products = []
            for i in range(1, COUNTS["products"] + 1):
                category = rng.choice(CATEGORIES)
                products.append(
                    (
                        i,
                        f"{category.title()} item {i}",
                        category,
                        rng.randrange(499, 49_900),
                        _when(rng),
                    )
                )
            for batch in _chunks(products):
                conn.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?)", batch)

            orders = [
                (
                    i,
                    rng.randint(1, COUNTS["users"]),
                    rng.choice(ORDER_STATUS),
                    rng.randrange(1_000, 120_000),
                    _when(rng),
                )
                for i in range(1, COUNTS["orders"] + 1)
            ]
            for batch in _chunks(orders):
                conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)", batch)

            items = [
                (
                    i,
                    rng.randint(1, COUNTS["orders"]),
                    rng.randint(1, COUNTS["products"]),
                    rng.randint(1, 4),
                    rng.randrange(499, 49_900),
                )
                for i in range(1, COUNTS["order_items"] + 1)
            ]
            for batch in _chunks(items):
                conn.executemany("INSERT INTO order_items VALUES (?, ?, ?, ?, ?)", batch)

            events = [
                (
                    i,
                    rng.randint(1, COUNTS["users"]),
                    rng.choice(EVENT_KINDS),
                    json.dumps({"path": rng.choice(["/", "/pricing", "/docs", "/checkout"]), "ms": rng.randrange(20, 900)}),
                    _when(rng),
                )
                for i in range(1, COUNTS["events"] + 1)
            ]
            for batch in _chunks(events):
                conn.executemany("INSERT INTO events VALUES (?, ?, ?, ?, ?)", batch)

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    with db.connect() as conn:
        conn.execute("ANALYZE")

    return COUNTS


def ensure_seeded() -> dict[str, int] | None:
    if db.is_seeded():
        return None
    return generate()


def reset() -> dict[str, int]:
    return generate()
