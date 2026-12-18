"""Checks beyond the plan: conflicts, crowds, bad input, and the handlers."""

import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from botocore.exceptions import ClientError

import demo_data
import handlers
import store as store_module
import template
from conftest import TABLE, all_at_once, tap
from store import Refused, Store
from test_plan import KINDS, random_action


class ConflictingClient:
    """Passes everything to DynamoDB Local, but fakes some transaction conflicts.

    AWS cancels a transaction with the reason TransactionConflict when two of them
    touch one record together. DynamoDB Local does not do this, so we imitate it.
    """

    def __init__(self, real, conflicts):
        self.real, self.conflicts, self.faked = real, conflicts, 0
        self.lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.real, name)

    def transact_write_items(self, TransactItems):
        with self.lock:
            fake = self.faked < self.conflicts
            self.faked += fake
        if fake:
            reasons = [{"Code": "None"} for _ in TransactItems]
            reasons[1] = {"Code": "TransactionConflict"}
            raise ClientError(
                {"Error": {"Code": "TransactionCanceledException"}, "CancellationReasons": reasons},
                "TransactWriteItems",
            )
        return self.real.transact_write_items(TransactItems=TransactItems)


def test_a_conflict_is_retried_and_not_called_already_claimed(world):
    bundles = world.stock(50)
    world.want("home", 50)
    world.client = ConflictingClient(world.client, conflicts=25)
    results = all_at_once(
        world, [lambda n=n: world.claim(f"v{n}", bundles[n], "home", tap()) for n in range(10)]
    )
    assert world.client.faked == 25
    assert [kind for kind, _ in results] == ["ok"] * 10
    world.audit()


def test_endless_conflicts_say_busy_and_change_nothing(world, monkeypatch):
    monkeypatch.setattr(store_module, "RETRY_FOR_SECONDS", 0.5)
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.client = ConflictingClient(world.client, conflicts=10**9)
    with pytest.raises(Refused) as no:
        world.claim("v1", bundle, "home", tap())
    assert (no.value.code, no.value.status) == ("BUSY", 503)
    assert world.bundle(bundle)["status"] == "available"
    world.audit()


def test_the_loser_is_offered_the_next_best_bundle(world):
    first, second = world.stock(10)
    for _ in range(5):
        world.stock(2)  # smaller bundles are a worse match than another 5
    world.want("home", 10)
    world.claim("v1", first, "home", tap())
    with pytest.raises(Refused) as no:
        world.claim("v2", first, "home", tap())
    offer = no.value.details["next_best"]
    assert (offer["bundle_id"], offer["shelter_id"]) == (second, "home")
    world.claim("v2", offer["bundle_id"], offer["shelter_id"], tap())
    world.audit()


def test_an_expired_claim_also_frees_the_shelters_need(world):
    bundles = world.stock(10)
    world.want("home", 5)
    world.claim("v1", bundles[0], "home", tap())
    world.clock.skip_minutes(46)
    world.claim("v2", bundles[1], "home", tap())  # a different bundle, same shelter
    world.audit()


def test_many_people_opening_the_board_release_an_expired_claim_once(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.claim("v1", bundle, "home", tap())
    world.clock.skip_minutes(46)
    with ThreadPoolExecutor(12) as pool:
        boards = list(pool.map(lambda _: world.board(), range(12)))
    assert all(b["totals"]["holds"] for b in boards)
    assert world.need("home")["still_needed"] == 5
    world.audit()


def test_a_reroute_is_refused_if_the_old_shelter_needs_it_again_at_the_last_moment(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 5)
    run = world.carry("v1", bundle, "home")
    world.want("home", 0)

    def shelter_changes_its_mind():
        world.before_write = lambda: None
        world.want("home", 5)

    world.before_write = shelter_changes_its_mind  # after the reroute's checks, before its write
    with pytest.raises(Refused) as no:
        world.reroute(run, "v1", 2, "near", tap())
    assert no.value.code == "REROUTE_NOT_NEEDED"
    assert world.run(run)["shelter_id"] == "home"
    world.audit()


def test_cancelling_before_and_after_pickup_returns_the_bundle(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    run = world.claim("v1", bundle, "home", tap())["run_id"]
    world.cancel(run, "v1", 1, tap())
    run = world.carry("v1", bundle, "home")
    world.cancel(run, "v1", 2, tap())
    assert world.bundle(bundle)["status"] == "available"
    assert world.need("home")["still_needed"] == 5
    world.audit()


def test_only_the_holder_can_act_on_a_run(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    run = world.claim("v1", bundle, "home", tap())["run_id"]
    with pytest.raises(Refused) as no:
        world.pick_up(run, "v2", 1, tap())
    assert no.value.code == "NOT_YOURS"


def test_a_need_cannot_go_below_what_was_delivered(world):
    [bundle] = world.stock(5)
    world.want("home", 10)
    world.deliver(world.carry("v1", bundle, "home"), "v1", 2, 5, tap())
    with pytest.raises(Refused) as no:
        world.want("home", 4)
    assert no.value.code == "BELOW_DELIVERED"
    world.want("home", 5)
    world.audit()


def test_a_donation_is_split_into_bundles_of_five(world):
    quantities = [world.bundle(b)["quantity"] for b in world.stock(13)]
    assert sorted(quantities) == [3, 5, 5]
    assert len(world.stock(200)) == 40  # the largest one that is allowed
    world.audit()


@pytest.mark.parametrize("bad", [0, -5, 201, 2.5, "5", None, True])
def test_bad_quantities_are_refused(world, bad):
    with pytest.raises(Refused) as no:
        world.donate("point", "blanket", "single", bad, tap())
    assert no.value.status == 400


def test_one_request_id_cannot_be_reused_for_something_else(world):
    same = tap()
    world.donate("point", "blanket", "single", 5, same)
    with pytest.raises(Refused) as no:
        world.donate("point", "blanket", "single", 10, same)
    assert no.value.status == 400
    world.audit()


def test_the_rules_hold_with_eight_people_acting_at_once(world):
    world.stock(60)
    world.want("home", 40)
    problems = []

    def person(seed):
        rng = random.Random(seed)
        for _ in range(40):
            try:
                random_action(world, rng)
            except Refused as no:
                if no.status >= 500:
                    problems.append(no.code)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(person, range(8)))
    assert not problems
    world.audit()


def test_the_rule_is_able_to_fail(world):
    """If stock went missing, the board must say so."""
    [bundle] = world.stock(5)
    world.client.delete_item(TableName=TABLE, Key={"pk": {"S": "BUNDLE"}, "sk": {"S": bundle}})
    assert world.board()["totals"]["holds"] is False


# ------------------------------------------------------------------ handlers


@pytest.fixture
def call(world, monkeypatch):
    """Call the API the way API Gateway does, using the routes in template.yaml."""
    monkeypatch.setattr(handlers, "_store", Store(world.client, TABLE))

    def call(method, path, body=None):
        for route_method, pattern, name in template.routes():
            match = pattern.match(path)
            if match and route_method == method:
                event = {"body": json.dumps(body) if body is not None else None, "pathParameters": match.groupdict()}
                answer = getattr(handlers, name)(event, None)
                return answer["statusCode"], json.loads(answer["body"])
        raise AssertionError(f"no route for {method} {path}")

    return call


def test_sample_data_and_a_whole_run_through_the_handlers(call, world, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    assert call("POST", "/demo/reset")[0] == 200
    status, board = call("GET", "/board")
    assert status == 200
    assert board["totals"]["holds"] and board["totals"]["donated"] == sum(d[3] for d in demo_data.DONATIONS)
    world.audit()

    bundle = next(b for b in board["bundles"] if b["status"] == "available" and b["size"] == "single")
    body = {"volunteer_id": "vol-zoya", "bundle_id": bundle["sk"], "shelter_id": "shelter-charbagh"}
    status, run = call("POST", "/runs", {**body, "request_id": tap()})
    assert status == 200
    status, no = call("POST", "/runs", {**body, "volunteer_id": "vol-aarav", "request_id": tap()})
    assert (status, no["claimed_by"]) == (409, "Zoya") and no["next_best"]

    me = {"volunteer_id": "vol-zoya"}
    path = f"/runs/{run['run_id']}"
    assert call("POST", path + "/pickup", {**me, "version": 1, "request_id": tap()})[0] == 200
    need = {"shelter_id": "shelter-charbagh", "item": "blanket", "size": "single"}
    status, lowered = call("POST", "/needs", {**need, "needed": 0, "request_id": tap()})
    assert status == 200 and lowered["flagged"][0]["volunteer_name"] == "Zoya"
    offer = next(r for r in call("GET", "/board")[1]["runs"] if r["sk"] == run["run_id"])["flag"]["offer"]
    move = {**me, "version": 2, "shelter_id": offer["shelter_id"], "request_id": tap()}
    assert call("POST", path + "/reroute", move)[0] == 200
    assert call("POST", path + "/deliver", {**me, "version": 3, "quantity": 4, "request_id": tap()})[0] == 200
    donation = {"point_id": "point-gomti", "item": "jacket", "size": "large", "quantity": 7, "request_id": tap()}
    assert call("POST", "/donations", donation)[0] == 200
    world.audit()


def test_reset_is_refused_outside_demo_mode(call, world, monkeypatch):
    monkeypatch.delenv("DEMO_MODE", raising=False)
    world.stock(5)
    status, no = call("POST", "/demo/reset")
    assert (status, no["error"]) == (403, "DEMO_ONLY")
    assert world.board()["totals"]["donated"] == 5


def test_nonsense_requests_get_a_clear_answer(call):
    started = time.monotonic()
    assert call("POST", "/runs", {})[0] == 404
    assert call("POST", "/runs", [1])[0] == 400
    assert call("POST", "/runs/nope/pickup", {"request_id": tap()})[0] == 404
    assert call("POST", "/needs", {"shelter_id": "home", "item": {}, "size": [], "request_id": tap()})[0] == 400
    assert call("POST", "/donations", {"point_id": "point", "item": "blanket", "size": "single", "quantity": 5})[0] == 400
    assert time.monotonic() - started < 2


def test_part_of_a_bundle_and_part_of_a_load_through_the_handlers(call, world):
    [bundle] = world.stock(5)
    world.want("home", 3)
    world.want("near", 5)
    me = {"volunteer_id": "v1"}
    body = {**me, "bundle_id": bundle, "shelter_id": "home"}

    status, no = call("POST", "/runs", {**body, "request_id": tap()})  # the whole bundle is too many
    assert (status, no["error"], no["still_needed"]) == (409, "NOT_NEEDED", 3)
    status, run = call("POST", "/runs", {**body, "quantity": 3, "request_id": tap()})
    assert status == 200 and run["left_behind"]["quantity"] == 2
    status, again = call("POST", "/runs", {**body, "quantity": 3, "request_id": tap()})
    assert (status, again["error"], again["run_id"]) == (409, "ALREADY_YOURS", run["run_id"])
    assert call("POST", "/runs", {**body, "quantity": "3", "request_id": tap()})[0] == 400

    path = f"/runs/{run['run_id']}"
    assert call("POST", path + "/pickup", {**me, "version": 1, "request_id": tap()})[0] == 200
    need = {"shelter_id": "home", "item": "blanket", "size": "single"}
    assert call("POST", "/needs", {**need, "needed": 1, "request_id": tap()})[0] == 200
    flag = next(r for r in call("GET", "/board")[1]["runs"] if r["sk"] == run["run_id"])["flag"]
    assert (flag["too_many"], flag["offer"]["shelter_id"], flag["offer"]["quantity"]) == (2, "near", 2)
    move = {**me, "version": 2, "shelter_id": "near", "quantity": 2, "request_id": tap()}
    status, moved = call("POST", path + "/reroute", move)
    assert status == 200 and moved["moved"] == 2 and moved["moved_run_id"] != run["run_id"]

    assert call("POST", path + "/deliver", {**me, "version": 3, "quantity": 1, "request_id": tap()})[0] == 200
    onward = f"/runs/{moved['moved_run_id']}"
    status, part = call("POST", onward + "/deliver", {**me, "version": 1, "quantity": 1, "request_id": tap()})
    assert status == 200 and part["left_over"] == 1
    status, board = call("GET", "/board")
    left = next(r for r in board["runs"] if r["sk"] == part["left_over_run_id"])
    assert status == 200 and left["status"] == "returning" and board["totals"]["on_the_road"] == 1
    back = f"/runs/{part['left_over_run_id']}/cancel"
    assert call("POST", back, {**me, "version": 1, "request_id": tap()})[0] == 200
    totals = call("GET", "/board")[1]["totals"]
    assert (totals["in_stock"], totals["on_the_road"], totals["delivered"], totals["holds"]) == (3, 0, 2, True)
    world.audit()


def test_a_crowd_while_shelters_keep_changing_their_minds(world):
    """Twelve people at once, and needs moving up and down the whole time."""
    world.stock(120)
    world.stock(40, "jacket", "child")
    for shelter in ("home", "near", "far"):
        world.want(shelter, 30)
        world.want(shelter, 15, "jacket", "child")
    problems, seen = [], []

    def person(seed):
        rng = random.Random(1000 + seed)
        for step in range(45):
            try:
                if seed < 3:  # three of the twelve are shelters, and do nothing but change needs
                    world.want(rng.choice(["home", "near", "far"]), rng.randint(0, 40), *rng.choice(KINDS))
                else:
                    random_action(world, rng)
            except Refused as no:
                if no.status >= 500:
                    problems.append(no.code)
            if step % 15 == 0:
                seen.append(world.board()["totals"]["holds"])

    with ThreadPoolExecutor(12) as pool:
        list(pool.map(person, range(12)))
    assert not problems
    assert all(seen), "the board never showed a wrong sum, even in the middle of it"
    world.audit()
