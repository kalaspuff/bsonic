"""What one command of the in-memory MongoDB holds is bounded (#581).

Each case is a pipeline that made the in-memory MongoDB hold more than the process's memory, so
that it aborted on a failed allocation (taking the test run with it). Each runs in a subprocess
whose address space is limited (``RLIMIT_AS``, Linux only), as a test suite on a small machine
would be: it must end with an error the test can catch, never by the process dying.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_AS bounds what a process maps on Linux")

#: The address space of each subprocess: room for Python, the runtime's threads and a command
#: that holds up to its budget (1 GiB), and far less than what each case held before.
ADDRESS_SPACE = 3 * 1024**3

PROGRAM = """
import asyncio, resource, sys
resource.setrlimit(resource.RLIMIT_AS, ({limit}, {limit}))
import bsonic
from bsonic.testing import memory_client

MiB = 1024 * 1024

async def main():
    client = memory_client()
    database = client.database("test")
    items = database.collection("items")
    others = database.collection("others")
{setup}
    try:
        await items.aggregate({pipeline}{options}).to_list()
    except bsonic.BsonicError as error:
        print(type(error).__name__, getattr(error, "code", None), str(error)[:400])
    else:
        print("answered")

asyncio.run(main())
"""

#: Each document unwinds to 200 copies of 1 MiB, which these stages make 16 MiB each: 3.2 GB.
UNWOUND = """
    await items.insert_one({"_id": 1, "s": "x" * MiB, "u": list(range(200))})
"""
GROWN = [{"$unwind": "$u"}, {"$set": {"b": ["$s"] * 15}}]
SMALL = {"$project": {"_id": 1}}

CASES = {
    # Every result is under 16 MiB, and together they take 3.2 GB.
    "results": (UNWOUND, GROWN, "", "commands that hold more than 1073741824 bytes of documents at once"),
    # A $sort holds every document it sorts before it passes any on.
    "sort": (UNWOUND, [*GROWN, {"$sort": {"u": -1}}, SMALL], "", "here the documents $sort sorts"),
    # A $group holds its groups (each keeps one of the documents' 16 MiB arrays).
    "group": (
        UNWOUND,
        [*GROWN, {"$group": {"_id": "$u", "b": {"$first": "$b"}}}, SMALL],
        "",
        "here the groups of $group",
    ),
    # A $push keeps every value of its group: servers refuse past 100 MiB.
    "push": (
        UNWOUND,
        [*GROWN, {"$group": {"_id": None, "b": {"$push": "$b"}}}, SMALL],
        "",
        "$push used too much memory and cannot spill to disk",
    ),
    # Without allowDiskUse, servers refuse to sort more than 100 MiB.
    "sort without disk use": (
        UNWOUND,
        [*GROWN, {"$sort": {"u": -1}}, SMALL],
        ", allow_disk_use=False",
        "Sort exceeded memory limit of 104857600 bytes",
    ),
    # Each of 300 documents matches 15 MiB of others: 4.5 GB of matches, which the $sort holds (it
    # sorts by what $lookup adds, so that it stays after it).
    "lookup": (
        """
    await others.insert_many([{"_id": i, "k": 1, "s": "y" * MiB} for i in range(15)])
    await items.insert_many([{"_id": i, "k": 1} for i in range(300)])
""",
        [
            {"$lookup": {"from": "others", "localField": "k", "foreignField": "k", "as": "m"}},
            {"$sort": {"m.k": 1, "_id": -1}},
            SMALL,
        ],
        "",
        "here the documents $sort sorts",
    ),
    # Each document matches 120 MiB of others: servers refuse past 100 MiB for one document.
    "lookup of one document": (
        """
    for i in range(12):
        await others.insert_one({"_id": i, "k": 1, "s": "y" * (10 * MiB)})
    await items.insert_one({"_id": 1, "k": 1})
""",
        [
            {"$set": {"t": {"$toUpper": "a"}}},
            {"$lookup": {"from": "others", "localField": "k", "foreignField": "k", "as": "m"}},
            SMALL,
        ],
        "",
        "matching pipeline's $lookup stage exceeds 104857600 bytes",
    ),
    # Each stage keeps 240 MiB for the document (within what one stage may keep) and the document
    # grows by as much at each: 4.8 GB after 20 stages.
    "growth across stages": (
        """
    await items.insert_one({"_id": 1, "s": "x" * (8 * MiB)})
""",
        [{"$set": {f"a{n}": ["$s"] * 30}} for n in range(20)] + [SMALL],
        "",
        "documents of more than 536870912 bytes between stages",
    ),
}


@pytest.mark.parametrize("case", list(CASES))
def test_a_command_that_would_hold_too_much_is_refused_rather_than_abort_the_process(case: str) -> None:
    setup, pipeline, options, refusal = CASES[case]
    program = PROGRAM.format(
        limit=ADDRESS_SPACE, setup=textwrap.indent(textwrap.dedent(setup), "    "), pipeline=pipeline, options=options
    )
    ran = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=300, check=False)
    assert ran.returncode == 0, f"the process ended with {ran.returncode}: {ran.stderr[-2000:]}"
    assert refusal in ran.stdout, ran.stdout
