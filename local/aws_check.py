"""Run the claim races against real DynamoDB, where two transactions can truly collide.

    python local/aws_check.py --region ap-south-1

DynamoDB Local never cancels a transaction because another one touched the same
record at the same moment. Real DynamoDB does. This script is how to see our retry
handle that for real.

It needs AWS credentials on this machine, for example from `aws configure`. It
makes its own table (blanket-run-check-xxxxxx), runs for about a minute, prints
what happened and deletes the table again. It never touches a deployed Blanket Run
table, and with on-demand pricing it costs a fraction of a rupee.

To try the script itself without AWS, point it at DynamoDB Local:

    python local/aws_check.py --endpoint http://127.0.0.1:8000
"""

import argparse
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
from botocore.config import Config

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "local")]

import template  # noqa: E402
from store import Refused, Store  # noqa: E402


def tap():
    return uuid.uuid4().hex


def together(store, jobs):
    """Start every job, hold each one just before it writes, then let them all go at once."""
    gate = threading.Barrier(len(jobs))
    waited = threading.local()

    def hold():
        if not getattr(waited, "done", False):
            waited.done = True
            gate.wait(timeout=60)

    def run(job):
        try:
            return "ok", job()
        except Refused as no:
            return no.code, no

    store.before_write = hold
    try:
        with ThreadPoolExecutor(len(jobs)) as pool:
            return [kind for kind, _ in pool.map(run, jobs)]
    finally:
        store.before_write = lambda: None


def check(store):
    store.add_place("POINT", "point", name="Point", area="A", lat="26.85", lng="80.90")
    store.add_place("SHELTER", "home", name="Home", area="B", lat="26.85", lng="80.91")
    for n in range(50):
        store.add_place("VOLUNTEER", f"v{n}", name=f"Volunteer {n}")
    store.set_need("home", "blanket", "single", 1000, tap())
    passed = True

    [bundle] = store.donate("point", "blanket", "single", 5, tap())["bundle_ids"]
    results = together(store, [lambda n=n: store.claim(f"v{n}", bundle, "home", tap()) for n in range(50)])
    good = results.count("ok") == 1 and results.count("ALREADY_CLAIMED") == 49
    passed &= good
    print(f"1. 50 people, one bundle: {results.count('ok')} won, {results.count('ALREADY_CLAIMED')} told who has it."
          f"  {'PASS' if good else 'FAIL ' + str(sorted(set(results)))}")

    before = dict(store.cancelled)
    bundles = store.donate("point", "blanket", "single", 100, tap())["bundle_ids"]
    results = together(store, [lambda n=n: store.claim(f"v{n}", bundles[n], "home", tap()) for n in range(20)])
    collisions = {reason: count - before.get(reason, 0) for reason, count in store.cancelled.items()}
    collisions = {reason: count for reason, count in collisions.items() if count}
    good = results.count("ok") == 20
    passed &= good
    print(f"2. 20 people, 20 different bundles, one shelter: {results.count('ok')} of 20 claimed."
          f"  {'PASS' if good else 'FAIL ' + str(sorted(set(results)))}")
    print(f"   Writes DynamoDB cancelled, and we tried again: {collisions or 'none'}")
    if not collisions.get("TransactionConflict"):
        print("   No TransactionConflict was seen. That is expected on DynamoDB Local. On real AWS, run it again:")
        print("   it should appear here, and every claim should still go through.")

    board, count = store.board()["totals"], store.recount()
    good = board["holds"] and count["holds"]
    passed &= good
    print(f"3. Stock: {board['donated']} = {board['in_stock']} + {board['on_the_road']} + {board['delivered']},"
          f" and the full recount agrees: {count['holds']}.  {'PASS' if good else 'FAIL'}")
    return passed


if __name__ == "__main__":
    options = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    options.add_argument("--region", default=None, help="AWS region, for example ap-south-1")
    options.add_argument("--endpoint", default=None, help="only for trying this script against DynamoDB Local")
    chosen = options.parse_args()

    settings = {"config": Config(max_pool_connections=60, retries={"mode": "standard", "max_attempts": 4})}
    if chosen.endpoint:  # made-up credentials, so a laptop's real AWS keys are never used here
        settings.update(endpoint_url=chosen.endpoint, region_name="ap-south-1",
                        aws_access_key_id="local", aws_secret_access_key="local")
    elif chosen.region:
        settings["region_name"] = chosen.region
    client = boto3.client("dynamodb", **settings)

    table = "blanket-run-check-" + uuid.uuid4().hex[:6]
    print(f"Making the table {table} on {'DynamoDB Local' if chosen.endpoint else 'AWS'} ...")
    template.create_table(client, table)
    try:
        ok = check(Store(client, table))
    finally:
        client.delete_table(TableName=table)
        print(f"Deleted the table {table}.")
    sys.exit(0 if ok else 1)
