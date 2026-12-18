"""Test setup. Everything runs against a real DynamoDB Local, in its own table."""

import json
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import pytest
from botocore.config import Config

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "local")]

import auth  # noqa: E402
import handlers  # noqa: E402
import template  # noqa: E402
from store import Refused, Store  # noqa: E402

TABLE = "blanket-run-tests"


class Clock:
    """Real time plus however far a test has moved it forward."""

    def __init__(self):
        self.skipped = 0

    def __call__(self):
        return time.time() + self.skipped

    def skip_minutes(self, minutes):
        self.skipped += minutes * 60


@pytest.fixture(scope="session")
def client():
    client = boto3.client(
        "dynamodb", endpoint_url="http://127.0.0.1:8000", region_name="ap-south-1",
        aws_access_key_id="local", aws_secret_access_key="local",
        config=Config(max_pool_connections=60, connect_timeout=3, retries={"max_attempts": 2}),
    )
    try:
        tables = client.list_tables()["TableNames"]
    except Exception as error:
        pytest.exit(f"DynamoDB Local is not answering. Run: docker compose up -d\n{error}", 1)
    if TABLE in tables:
        client.delete_table(TableName=TABLE)
        client.get_waiter("table_not_exists").wait(TableName=TABLE)
    template.create_table(client, TABLE)
    return client


class World(Store):
    """A store with a small town in it, and shortcuts for tests."""

    def __init__(self, client):
        super().__init__(client, TABLE, clock=Clock())
        self.clear()
        # On one line heading east, so "nearest" is obvious: near is closer to home than far.
        self.add_place("POINT", "point", name="Point", area="A", lat="26.85", lng="80.90")
        self.add_place("SHELTER", "home", name="Home", area="B", lat="26.85", lng="80.91")
        self.add_place("SHELTER", "near", name="Near", area="C", lat="26.85", lng="80.92")
        self.add_place("SHELTER", "far", name="Far", area="D", lat="26.85", lng="80.99")
        for n in range(50):
            self.add_place("VOLUNTEER", f"v{n}", name=f"Volunteer {n}")

    def stock(self, quantity, item="blanket", size="single"):
        return self.donate("point", item, size, quantity, tap())["bundle_ids"]

    def want(self, shelter, needed, item="blanket", size="single"):
        return self.set_need(shelter, item, size, needed, tap())

    def need(self, shelter, item="blanket", size="single"):
        return self._get("NEED", f"{shelter}#{item}#{size}")

    def run(self, run_id):
        return self._find_run(run_id)  # still going, or history

    def bundle(self, bundle_id):
        return self._get("BUNDLE", bundle_id)

    def carry(self, volunteer, bundle, shelter):
        """Claim and pick up. Returns the run id, now at version 2."""
        run_id = self.claim(volunteer, bundle, shelter, tap())["run_id"]
        self.pick_up(run_id, volunteer, 1, tap())
        return run_id

    def on_board(self, run_id):
        """A run as the screens see it, with its flag and offer if it has them."""
        return next(r for r in self.board()["runs"] if r["sk"] == run_id)

    def in_stock(self):
        return sorted(b["quantity"] for b in self._list("BUNDLE") if b["status"] == "available")

    def audit(self):
        """Check every rule that must always hold, straight from the raw records."""
        # Opening the board frees any claim that has run out, so do that before reading.
        assert self.board()["totals"]["holds"] and self.recount()["holds"]
        bundles, runs = self._list("BUNDLE"), self._list("RUN")
        delivered_bundles, old_runs = self._list("BUNDLE_DONE"), self._list("RUN_DONE")
        donated = sum(d["quantity"] for d in self._list("DONATION"))
        assert donated == sum(b["quantity"] for b in bundles + delivered_bundles), "nothing lost, nothing invented"
        assert donated == self._donated(), "the running total matches the donations"
        assert all(b["status"] in ("available", "claimed", "picked_up") for b in bundles), "live stock only"
        assert all(r["status"] in ("claimed", "picked_up", "returning") for r in runs), "live runs only"
        assert not {r["sk"] for r in runs} & {r["sk"] for r in old_runs}, "a run is live or history, never both"

        for bundle in bundles:
            assert bundle["quantity"] >= 1, "no empty bundles"
            assert ("run_id" in bundle) == (bundle["status"] != "available"), "only stock has no run"

        # "returning" is leftovers from a delivery, still on the volunteer's vehicle.
        moving = {r["sk"]: r for r in runs if r["status"] in ("claimed", "picked_up", "returning")}
        held = {b["run_id"]: b for b in bundles if b["status"] in ("claimed", "picked_up")}
        assert len(held) == sum(b["status"] in ("claimed", "picked_up") for b in bundles), "one bundle per run"
        assert moving.keys() == held.keys(), "each bundle on the road has exactly one run"
        for run_id, run in moving.items():
            assert held[run_id]["sk"] == run["bundle_id"]
            assert held[run_id]["status"] == ("picked_up" if run["status"] == "returning" else run["status"])
            assert held[run_id]["quantity"] == run["quantity"]
            assert ("need" in run) == (run["status"] != "returning"), "leftovers are promised to nobody"

        for need in self._list("NEED"):
            promised = sum(r["quantity"] for r in moving.values() if r.get("need") == need["sk"])
            delivered = sum(
                r["delivered_quantity"] for r in old_runs if r["status"] == "delivered" and r["need"] == need["sk"]
            )
            assert need["delivered"] == delivered
            assert need["still_needed"] == need["needed"] - delivered - promised, "still needed adds up"


@pytest.fixture
def world(client):
    return World(client)


def tap():
    """A new request ID, as the page makes for every tap."""
    return uuid.uuid4().hex


SECRET = "a-secret-only-these-tests-know-0123456789"
ORGANISER_PIN = "the-organiser-pin-in-tests"


def volunteer(account):
    return {"sub": account, "role": "volunteer", "name": account}


def shelter(account):
    return {"sub": account, "role": "shelter", "name": account}


def point(account="point"):
    return {"sub": account, "role": "point", "name": account}


ORGANISER = {"sub": "organiser", "role": "organiser", "name": "Organiser"}


SALTED = auth.hash_pin("7391")


def signed_in(world, who, **when):
    """A token for this person, as if they had just signed in. Gives them an account if they have none."""
    if who["role"] == "organiser":
        stamp = ORGANISER_PIN
    else:
        if not world.account_stamp(who["sub"]):
            world.set_pin(who["sub"], who["role"], who["name"], salted=SALTED)
        stamp = world.account_stamp(who["sub"])
    return auth.make_token(SECRET, {**who, "key": auth.mark(SECRET, stamp)}, **when)


@pytest.fixture
def call(world, monkeypatch):
    """Call the API the way API Gateway does, using the routes in template.yaml.

    call("POST", "/runs", {...}, volunteer("v1")) sends that person's sign-in token.
    Leave the last part out to call without signing in.
    """
    monkeypatch.setattr(handlers, "_store", world)
    monkeypatch.setenv("SESSION_SECRET", SECRET)
    monkeypatch.setenv("ORGANISER_PIN", ORGANISER_PIN)
    monkeypatch.delenv("JOIN_CODE", raising=False)

    def call(method, path, body=None, who=None, token=None):
        if who:
            token = signed_in(world, who)
        for route_method, pattern, name in template.routes():
            match = pattern.match(path)
            if match and route_method == method:
                event = {
                    "body": json.dumps(body) if body is not None else None,
                    "pathParameters": match.groupdict(),
                    "headers": {"authorization": "Bearer " + token} if token else {},
                }
                answer = getattr(handlers, name)(event, None)
                return answer["statusCode"], json.loads(answer["body"])
        raise AssertionError(f"no route for {method} {path}")

    return call


def all_at_once(world, jobs):
    """Run every job together, and hold them all at the last step before writing.

    Every job has then read the same "before" picture, which is the worst case.
    Returns a list of ("ok", result) or ("refused", error).
    """
    line_up = threading.Barrier(len(jobs))
    waited = threading.local()

    def hold():
        if not getattr(waited, "done", False):
            waited.done = True
            line_up.wait(timeout=30)

    def call(job):
        try:
            return "ok", job()
        except Refused as no:
            return "refused", no

    world.before_write = hold
    try:
        with ThreadPoolExecutor(len(jobs)) as pool:
            return list(pool.map(call, jobs))
    finally:
        world.before_write = lambda: None
