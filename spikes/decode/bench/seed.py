"""Fills `bsonic_spike.users` on a local mongod with 100,000 benchmark documents.

python bench/seed.py [mongodb://127.0.0.1:27017]
"""

from __future__ import annotations

import sys

import data
from pymongo import MongoClient

URI = sys.argv[1] if len(sys.argv) > 1 else "mongodb://127.0.0.1:27017"
COUNT = 100_000


def main() -> None:
    client = MongoClient(URI)
    coll = client.bsonic_spike.users
    coll.drop()
    docs = data.documents(COUNT)
    for start in range(0, COUNT, 10_000):
        coll.insert_many(docs[start : start + 10_000], ordered=True)
    print(
        f"{coll.count_documents({})} documents, {client.bsonic_spike.command('collstats', 'users')['size'] / 1e6:.1f} MB"
    )


if __name__ == "__main__":
    main()
