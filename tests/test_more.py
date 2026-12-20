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
from conftest import ORGANISER, TABLE, all_at_once, point, shelter, signed_in, tap, volunteer
from store import Refused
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


def test_sample_data_and_a_whole_run_through_the_handlers(call, world, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    assert call("POST", "/demo/reset", {}, ORGANISER)[0] == 200
    status, board = call("GET", "/board")
    assert status == 200
    assert board["totals"]["holds"] and board["totals"]["donated"] == sum(d[3] for d in demo_data.DONATIONS)
    world.audit()

    zoya, aarav = volunteer("vol-zoya"), volunteer("vol-aarav")
    bundle = next(b for b in board["bundles"] if b["status"] == "available" and b["size"] == "single")
    body = {"bundle_id": bundle["sk"], "shelter_id": "shelter-charbagh"}
    status, run = call("POST", "/runs", {**body, "request_id": tap()}, zoya)
    assert status == 200
    status, no = call("POST", "/runs", {**body, "request_id": tap()}, aarav)
    assert (status, no["claimed_by"]) == (409, "Zoya") and no["next_best"]

    path = f"/runs/{run['run_id']}"
    assert call("POST", path + "/pickup", {"version": 1, "request_id": tap()}, zoya)[0] == 200
    need = {"item": "blanket", "size": "single"}
    status, lowered = call("POST", "/needs", {**need, "needed": 0, "request_id": tap()}, shelter("shelter-charbagh"))
    assert status == 200 and lowered["flagged"][0]["volunteer_name"] == "Zoya"
    offer = next(r for r in call("GET", "/board")[1]["runs"] if r["sk"] == run["run_id"])["flag"]["offer"]
    assert offer["by_road"] is True
    move = {"version": 2, "shelter_id": offer["shelter_id"], "request_id": tap()}
    assert call("POST", path + "/reroute", move, zoya)[0] == 200
    assert call("POST", path + "/deliver", {"version": 3, "quantity": 4, "request_id": tap()}, zoya)[0] == 200
    donation = {"item": "jacket", "size": "large", "quantity": 7, "request_id": tap()}
    assert call("POST", "/donations", donation, point("point-gomti"))[0] == 200
    world.audit()


def test_reset_is_refused_outside_demo_mode(call, world, monkeypatch):
    monkeypatch.delenv("DEMO_MODE", raising=False)
    world.stock(5)
    status, no = call("POST", "/demo/reset", {}, ORGANISER)
    assert (status, no["error"]) == (403, "DEMO_ONLY")
    assert world.board()["totals"]["donated"] == 5


def test_nonsense_requests_get_a_clear_answer(call):
    started = time.monotonic()
    assert call("POST", "/runs", {}, volunteer("v1"))[0] == 404
    assert call("POST", "/runs", [1], volunteer("v1"))[0] == 400
    assert call("POST", "/runs/nope/pickup", {"request_id": tap()}, volunteer("v1"))[0] == 404
    assert call("POST", "/needs", {"item": {}, "size": [], "request_id": tap()}, shelter("home"))[0] == 400
    assert call("POST", "/donations", {"item": "blanket", "size": "single", "quantity": 5}, point())[0] == 400
    assert time.monotonic() - started < 2


def test_a_body_nested_absurdly_deep_is_refused_like_any_other_nonsense(call, world):
    """Brackets nested thousands deep stop Python's JSON reader with an error of their own kind."""
    [bundle] = world.stock(5)
    world.want("home", 5)
    headers = {"authorization": "Bearer " + signed_in(world, volunteer("v1"))}

    def answer_to(handler, body):
        answer = handler({"body": body, "headers": headers, "pathParameters": {"run_id": "run-none"}}, None)
        return answer["statusCode"], json.loads(answer["body"]).get("error")

    def nested(depth):
        return "[" * depth + "]" * depth

    for handler in (handlers.claim, handlers.deliver, handlers.login, handlers.get_board):
        assert answer_to(handler, nested(100_000)) == (400, "BAD_REQUEST")
        assert answer_to(handler, '{"bundle_id": %s}' % nested(100_000)) == (400, "BAD_REQUEST")

    # Just shallow enough to be read, and then handed on as a bundle's tag: still only a refusal.
    deepest = max(depth for depth in range(50, 3000, 10) if _reads(nested(depth)))
    for depth in (deepest, deepest - 10, deepest - 50, 60):
        body = '{"bundle_id": %s, "shelter_id": "home", "request_id": "%s"}' % (nested(depth), tap())
        assert answer_to(handlers.claim, body) in ((400, "BAD_REQUEST"), (404, "NOT_FOUND"))
    assert world.bundle(bundle)["status"] == "available"
    world.audit()


def _reads(text):
    try:
        json.loads(text)
        return True
    except RecursionError:
        return False


def test_part_of_a_bundle_and_part_of_a_load_through_the_handlers(call, world):
    [bundle] = world.stock(5)
    world.want("home", 3)
    world.want("near", 5)
    me = volunteer("v1")
    body = {"bundle_id": bundle, "shelter_id": "home"}

    status, no = call("POST", "/runs", {**body, "request_id": tap()}, me)  # the whole bundle is too many
    assert (status, no["error"], no["still_needed"]) == (409, "NOT_NEEDED", 3)
    status, run = call("POST", "/runs", {**body, "quantity": 3, "request_id": tap()}, me)
    assert status == 200 and run["left_behind"]["quantity"] == 2
    status, again = call("POST", "/runs", {**body, "quantity": 3, "request_id": tap()}, me)
    assert (status, again["error"], again["run_id"]) == (409, "ALREADY_YOURS", run["run_id"])
    assert call("POST", "/runs", {**body, "quantity": "3", "request_id": tap()}, me)[0] == 400

    path = f"/runs/{run['run_id']}"
    assert call("POST", path + "/pickup", {"version": 1, "request_id": tap()}, me)[0] == 200
    need = {"item": "blanket", "size": "single"}
    assert call("POST", "/needs", {**need, "needed": 1, "request_id": tap()}, shelter("home"))[0] == 200
    flag = next(r for r in call("GET", "/board")[1]["runs"] if r["sk"] == run["run_id"])["flag"]
    assert (flag["too_many"], flag["offer"]["shelter_id"], flag["offer"]["quantity"]) == (2, "near", 2)
    move = {"version": 2, "shelter_id": "near", "quantity": 2, "request_id": tap()}
    status, moved = call("POST", path + "/reroute", move, me)
    assert status == 200 and moved["moved"] == 2 and moved["moved_run_id"] != run["run_id"]

    assert call("POST", path + "/deliver", {"version": 3, "quantity": 1, "request_id": tap()}, me)[0] == 200
    onward = f"/runs/{moved['moved_run_id']}"
    status, part = call("POST", onward + "/deliver", {"version": 1, "quantity": 1, "request_id": tap()}, me)
    assert status == 200 and part["left_over"] == 1
    status, board = call("GET", "/board")
    left = next(r for r in board["runs"] if r["sk"] == part["left_over_run_id"])
    assert status == 200 and left["status"] == "returning" and board["totals"]["on_the_road"] == 1
    back = f"/runs/{part['left_over_run_id']}/cancel"
    assert call("POST", back, {"version": 1, "request_id": tap()}, me)[0] == 200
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
    # None means the board said "busy, look again". False would be a false alarm.
    assert False not in seen, "the board never claimed stock was missing, even in the middle of it"
    assert seen.count(True) > len(seen) / 2, "and most of the time it could give the sum outright"
    world.audit()


@pytest.mark.parametrize("action", ["claim", "pick_up", "deliver", "cancel", "reroute"])
def test_one_tap_that_arrives_twice_in_the_same_instant_gets_one_answer(world, monkeypatch, action):
    """Two copies of one tap in flight together, as a phone on a bad signal sends them.

    One copy does the work. The other looked for an earlier answer a moment too soon, found
    none, and then finds the run already changed, by its own twin. It must be told what the
    twin was told, not that the run changed after the screen loaded.
    """
    bundles = world.stock(10)
    world.want("home", 10)
    world.want("near", 10)
    same = tap()
    if action == "claim":
        def job():
            return world.claim("v1", bundles[0], "home", same)
    else:
        run_id = world.claim("v1", bundles[0], "home", tap())["run_id"]
        if action == "deliver":
            world.pick_up(run_id, "v1", 1, tap())
        if action == "reroute":
            world.want("home", 0)  # nobody wants it there any more, so the run is flagged

        def job():
            return {
                "pick_up": lambda: world.pick_up(run_id, "v1", 1, same),
                "cancel": lambda: world.cancel(run_id, "v1", 1, same),
                "deliver": lambda: world.deliver(run_id, "v1", 2, 3, same),
                "reroute": lambda: world.reroute(run_id, "v1", 1, "near", same),
            }[action]()

    looks, twin = [], []
    real_get = world._get

    def get(pk, sk):
        found = real_get(pk, sk)
        if pk == "REQUEST#" + same and not looks:
            looks.append(found)
            twin.append(job())  # the other copy does the whole job right after this one's look
        return found

    monkeypatch.setattr(world, "_get", get)
    answer = job()

    assert looks == [None], "this copy looked before its twin had finished"
    assert answer == {**twin[0], "repeat": True}
    assert len(world._list("RUN")) + len(world._list("RUN_DONE")) == (2 if action == "deliver" else 1)
    world.audit()


def test_a_different_tap_on_a_run_that_just_changed_is_still_refused(world):
    """The twin rule above is for one tap sent twice. A second, separate tap is still told to look again."""
    [bundle] = world.stock(5)
    world.want("home", 5)
    run_id = world.claim("v1", bundle, "home", tap())["run_id"]
    world.pick_up(run_id, "v1", 1, tap())

    with pytest.raises(Refused) as no:
        world.pick_up(run_id, "v1", 1, tap())

    assert no.value.code == "RUN_CHANGED"
    world.audit()


# ------------------------------------------------------- reset and recount


def _sample_tokens(world):
    people = [volunteer(demo_data.volunteer_id(name)) for name in demo_data.VOLUNTEERS]
    people += [point(p[0]) for p in demo_data.POINTS] + [shelter(s[0]) for s in demo_data.SHELTERS]
    return {who["sub"]: signed_in(world, who) for who in people}


def test_a_reset_while_people_are_acting_leaves_a_whole_sample_night(call, world, monkeypatch):
    """The organiser wipes the sample night while volunteers, shelters and points are mid-tap.

    Whatever they were doing, what is left afterwards must be one consistent night: every
    run with its bundle, every count adding up, and everybody signed out.
    """
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setattr(demo_data, "SETTLE_SECONDS", 0.2)
    assert call("POST", "/demo/reset", {}, ORGANISER)[0] == 200
    bundles = call("GET", "/board")[1]["bundles"]
    tokens = _sample_tokens(world)
    stop, seen = threading.Event(), []

    def busy(n):
        rng = random.Random(n)
        while not stop.is_set():
            taps = [
                ("/runs", {"bundle_id": rng.choice(bundles)["sk"], "shelter_id": rng.choice(demo_data.SHELTERS)[0]},
                 demo_data.volunteer_id(demo_data.VOLUNTEERS[n % 8])),
                ("/donations", {"item": "blanket", "size": "single", "quantity": 5}, demo_data.POINTS[n % 4][0]),
                ("/needs", {"item": "jacket", "size": "large", "needed": rng.choice([5, 10, 20])}, demo_data.SHELTERS[n % 5][0]),
            ]
            for path, body, who in taps:
                seen.append(call("POST", path, {**body, "request_id": tap()}, token=tokens[who])[0])

    with ThreadPoolExecutor(8) as pool:
        crowd = [pool.submit(busy, n) for n in range(8)]
        patience = time.monotonic() + 20
        while seen.count(200) < 5 and time.monotonic() < patience:  # let them get going first
            time.sleep(0.05)
        for _ in range(2):
            assert call("POST", "/demo/reset", {}, ORGANISER)[0] == 200
        stop.set()
        for one in crowd:
            one.result()

    assert 200 in seen and 401 in seen, "they were acting, and then they were signed out"
    board = call("GET", "/board")[1]
    assert board["totals"]["holds"] is True
    assert {p["sk"] for p in board["points"]} == {p[0] for p in demo_data.POINTS}
    assert {s["sk"] for s in board["shelters"]} == {s[0] for s in demo_data.SHELTERS}
    assert len(board["runs"]) == 1 and board["totals"]["delivered"] == 5, "the two sample runs, and no others"
    world.audit()
    donation = {"item": "blanket", "size": "single", "quantity": 5, "request_id": tap()}
    assert call("POST", "/donations", donation, token=tokens["point-gomti"])[0] == 401, "an old sign-in stays refused"


def test_two_resets_at_once_load_the_sample_night_once(call, world, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setattr(demo_data, "SETTLE_SECONDS", 0.2)

    with ThreadPoolExecutor(3) as pool:
        answers = list(pool.map(lambda _: call("POST", "/demo/reset", {}, ORGANISER), range(3)))

    assert sorted(status for status, _ in answers) == [200, 409, 409]
    assert {answer["error"] for status, answer in answers if status == 409} == {"RESETTING"}
    totals = call("GET", "/board")[1]["totals"]
    assert totals["holds"] and totals["donated"] == sum(d[3] for d in demo_data.DONATIONS)
    world.audit()

    # The note that a reset is under way is gone afterwards, and one left by a reset that died runs out.
    assert call("POST", "/demo/reset", {}, ORGANISER)[0] == 200
    world.client.put_item(TableName=TABLE, Item={**store_module.RESET_KEY, "until": {"N": str(int(time.time()) - 1)}})
    assert call("POST", "/demo/reset", {}, ORGANISER)[0] == 200
    world.client.put_item(TableName=TABLE, Item={**store_module.RESET_KEY, "until": {"N": str(int(time.time()) + 60)}})
    assert call("POST", "/demo/reset", {}, ORGANISER)[0] == 409
    world.end_reset()


def test_a_delivery_in_the_middle_of_a_recount_is_not_a_false_alarm(world, monkeypatch):
    [bundle] = world.stock(5)
    world.want("home", 5)
    run_id = world.carry("v1", bundle, "home")
    real_list, landed = world._list, []

    def listing(pk, **more):
        rows = real_list(pk, **more)
        if pk == "BUNDLE" and not landed:  # counted as on the road, and about to be counted as delivered too
            landed.append(True)
            world.deliver(run_id, "v1", 2, 5, tap())
        return rows

    monkeypatch.setattr(world, "_list", listing)
    count = world.recount()

    assert landed and count["holds"] is True and (count["on_the_road"], count["delivered"]) == (0, 5)


def test_a_recount_that_never_gets_a_still_moment_says_busy_and_not_wrong(world, monkeypatch):
    world.stock(5)
    real_list = world._list

    def listing(pk, **more):
        rows = real_list(pk, **more)
        if pk == "DONATION":  # a new donation lands after every reading of the donations
            world.stock(1)
        return rows

    monkeypatch.setattr(world, "_list", listing)
    count = world.recount()

    assert count["holds"] is None and "kept changing" in count["message"]
    monkeypatch.undo()
    assert world.recount()["holds"] is True
    world.audit()


def test_a_sum_that_is_really_wrong_is_still_reported_by_the_recount(world):
    world.stock(5)
    world.client.update_item(
        TableName=TABLE, Key={"pk": {"S": "TOTALS"}, "sk": {"S": "TOTALS"}},
        UpdateExpression="ADD donated :one", ExpressionAttributeValues={":one": {"N": "1"}},
    )
    count = world.recount()
    assert count["holds"] is False and "do not add up" in count["message"]


def test_the_time_of_pickup_stays_with_leftovers_and_with_a_load_that_is_split(world):
    first, second = world.stock(10)
    world.want("home", 10)
    world.want("near", 2)
    run_id = world.carry("v1", first, "home")
    picked_up_at = world.run(run_id)["picked_up_at"]

    left = world.deliver(run_id, "v1", 2, 3, tap())["left_over_run_id"]
    assert world.run(left)["picked_up_at"] == picked_up_at

    other = world.carry("v2", second, "home")
    world.want("home", 6)  # 3 delivered and 5 on the way: two too many now
    moved = world.reroute(other, "v2", 2, "near", tap())["moved_run_id"]
    assert moved != other and world.run(moved)["picked_up_at"] == world.run(other)["picked_up_at"]
    world.audit()
