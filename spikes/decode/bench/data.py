"""Deterministic documents of the benchmark's shape (about 15 fields, ~450 bytes of BSON)."""

from __future__ import annotations

import datetime
import random
from typing import Any

import bson

FIRST = [
    "Anna",
    "Erik",
    "Maria",
    "Lars",
    "Karin",
    "Johan",
    "Åsa",
    "Björn",
    "Zoë",
    "Mikael",
    "Elin",
    "Jörgen",
    "Sofia",
    "Nils",
    "Chloé",
]
LAST = [
    "Andersson",
    "Johansson",
    "Karlsson",
    "Nilsson",
    "Eriksson",
    "Larsson",
    "Olsson",
    "Persson",
    "Svensson",
    "Gustafsson",
    "Öberg",
    "Müller",
]
STREETS = ["Storgatan", "Kungsgatan", "Drottninggatan", "Vasagatan", "Sveavägen", "Götgatan", "Hornsgatan"]
CITIES = ["Stockholm", "Göteborg", "Malmö", "Uppsala", "Västerås", "Örebro", "Linköping", "Helsingborg"]
TAGS = [
    "new",
    "vip",
    "beta",
    "newsletter",
    "churn-risk",
    "enterprise",
    "trial",
    "referral",
    "mobile",
    "eu",
    "gdpr",
    "support",
]
STATUSES = ["active", "pending", "suspended", "deleted"]
UTC = datetime.UTC
EPOCH_2020 = 1_577_836_800_000


def document(index: int, rng: random.Random) -> dict[str, Any]:
    first, last = rng.choice(FIRST), rng.choice(LAST)
    created = EPOCH_2020 + rng.randrange(0, 5 * 365 * 86_400_000)
    updated = created + rng.randrange(0, 365 * 86_400_000)
    return {
        "_id": bson.ObjectId(rng.randbytes(12)),
        "name": f"{first} {last}",
        "email": f"{first.lower()}.{last.lower()}{index}@example.com",
        "status": rng.choice(STATUSES),
        "age": rng.randint(18, 90),
        "score": rng.random() * 100,
        # Most fit an int32; some need an int64.
        "balance": rng.randint(-1_000_000, 1_000_000) if rng.random() < 0.8 else rng.randint(2**31, 2**40),
        "active": rng.random() < 0.8,
        "verified": rng.random() < 0.5,
        "created_at": datetime.datetime.fromtimestamp(created / 1000, UTC),
        "updated_at": datetime.datetime.fromtimestamp(updated / 1000, UTC),
        "address": {
            "street": f"{rng.choice(STREETS)} {rng.randint(1, 120)}",
            "city": rng.choice(CITIES),
            "zip": f"{rng.randint(10000, 99999)}",
            "country": "SE",
        },
        "tags": rng.sample(TAGS, k=rng.randint(2, 6)),
        "items": [
            {"sku": f"SKU-{rng.randint(1000, 9999)}", "qty": rng.randint(1, 10), "price": round(rng.random() * 500, 2)}
            for _ in range(rng.randint(1, 4))
        ],
        "notes": rng.choice([None, None, "Prefers e-mail.", "Called support about an invoice in March; follow up."]),
    }


def documents(count: int, seed: int = 4) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    return [document(index, rng) for index in range(count)]


def encoded(count: int, seed: int = 4) -> bytes:
    """The documents as BSON, one after another (what a reply's batch holds)."""
    return b"".join(bson.encode(doc) for doc in documents(count, seed))
