"""Road distances, and a board that does not slow down as the night goes on."""

import json
from pathlib import Path

import pytest

import demo_data
from conftest import TABLE, tap
from store import Refused, distance_km, road_or_line

ROOT = Path(__file__).resolve().parent.parent


# -------------------------------------------------------------------- roads


def test_every_pair_of_sample_places_has_a_road_distance():
    saved = json.loads((ROOT / "backend" / "roads.json").read_text(encoding="utf-8"))
    places = {p[0]: {"sk": p[0], "lat": p[3], "lng": p[4]} for p in demo_data.POINTS + demo_data.SHELTERS}
    for a in places:
        for b in places:
            if a == b:
                continue
            km = saved["km"][f"{a}|{b}"]
            # A road is never shorter than the straight line, and in a city rarely three times as long.
            assert distance_km(places[a], places[b]) - 0.2 <= km <= 3 * distance_km(places[a], places[b]) + 1
    assert "OpenStreetMap" in saved["source"]


def test_a_road_distance_is_used_when_there_is_one():
    a, b = {"sk": "a", "lat": "26.85", "lng": "80.90"}, {"sk": "b", "lat": "26.85", "lng": "80.91"}
    assert road_or_line({"a|b": 4.2}, a, b) == (4.2, True)
    assert road_or_line({"a|b": 4.2}, b, a) == (distance_km(b, a), False)  # one-way streets: each direction is its own
    assert road_or_line({}, a, b) == (1.0, False)


def test_the_nearest_shelter_is_the_nearest_by_road(world):
    """In a straight line "near" is closer to "home". By road, here, "far" is."""
    [bundle] = world.stock(5)
    for shelter in ("home", "near", "far"):
        world.want(shelter, 5)
    run = world.carry("v1", bundle, "home")
    world.want("home", 0)

    offer = world.on_board(run)["flag"]["offer"]
    assert (offer["shelter_id"], offer["by_road"]) == ("near", False)

    world.set_roads({"home|near": 9.5, "home|far": 2.5})  # a river with one bridge
    offer = world.on_board(run)["flag"]["offer"]
    assert (offer["shelter_id"], offer["km"], offer["by_road"]) == ("far", 2.5, True)
    assert world.board()["roads"] == {"home|near": 9.5, "home|far": 2.5}


def test_the_sample_night_is_loaded_with_its_road_distances(world):
    demo_data.load(world)
    roads = world.board()["roads"]
    assert roads["point-aliganj|shelter-indira"] > 8  # 5.3 km in a straight line, but there is a river in the way
    assert len(roads) == 72
    world.audit()


# ------------------------------------------------------------------ history


class Counting:
    """Passes everything on to DynamoDB, and counts the records that reads bring back."""

    def __init__(self, real):
        self.real, self.records = real, 0

    def __getattr__(self, name):
        return getattr(self.real, name)

    def query(self, **options):
        page = self.real.query(**options)
        self.records += len(page["Items"])
        return page

    def get_item(self, **options):
        found = self.real.get_item(**options)
        self.records += "Item" in found
        return found


def night(world, rounds):
    """Donate, claim, pick up and deliver, over and over."""
    for n in range(rounds):
        [bundle] = world.stock(5)
        run = world.carry(f"v{n % 50}", bundle, "home")
        world.deliver(run, f"v{n % 50}", 2, 5, tap())


def test_the_board_reads_no_more_at_the_end_of_the_night_than_at_the_start(world):
    world.want("home", 1000)
    world.client = Counting(world.client)

    def cost_of_one_board():
        before = world.client.records
        board = world.board()
        assert board["totals"]["holds"]
        return world.client.records - before

    night(world, 10)
    early = cost_of_one_board()
    night(world, 40)
    late = cost_of_one_board()

    assert world.board()["totals"]["delivered"] == 250
    assert late == early, "200 more deliveries, and not one more record read"
    assert len(world._list("RUN_DONE")) == 50 and len(world._list("RUN")) == 0
    world.audit()


def test_the_full_recount_reads_history_and_agrees_with_the_board(world):
    world.want("home", 100)
    night(world, 6)
    [bundle] = world.stock(5)
    world.carry("v1", bundle, "home")
    world.stock(7)

    count = world.recount()
    totals = world.board()["totals"]
    assert (count["donations"], count["bundles"]) == (8, 9)
    assert {k: count[k] for k in ("donated", "in_stock", "on_the_road", "delivered")} == {
        "donated": 42, "in_stock": 7, "on_the_road": 5, "delivered": 30,
    }
    assert count["holds"] and all(count[k] == totals[k] for k in ("donated", "in_stock", "on_the_road", "delivered"))


def test_the_recount_notices_a_delivery_record_that_went_missing(world):
    world.want("home", 100)
    night(world, 3)
    gone = world._list("BUNDLE_DONE")[0]
    world.client.delete_item(TableName=TABLE, Key={"pk": {"S": "BUNDLE_DONE"}, "sk": {"S": gone["sk"]}})

    count = world.recount()
    assert count["holds"] is False and "do not add up" in count["message"]


def test_a_delivered_bundle_cannot_be_claimed_again(world):
    first, second = world.stock(10)
    world.want("home", 10)
    run = world.carry("v1", first, "home")
    world.deliver(run, "v1", 2, 5, tap())

    with pytest.raises(Refused) as no:
        world.claim("v2", first, "home", tap())  # from a screen that has not refreshed
    assert no.value.code == "ALREADY_DELIVERED"
    assert no.value.details["next_best"]["bundle_id"] == second
    with pytest.raises(Refused) as no:
        world.claim("v2", "ZZZZ", "home", tap())
    assert (no.value.code, no.value.status) == ("NOT_FOUND", 404)
    world.audit()


def test_a_finished_run_still_answers_sensibly(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    run = world.carry("v1", bundle, "home")
    world.deliver(run, "v1", 2, 5, tap())

    for late in (
        lambda: world.deliver(run, "v1", 3, 5, tap()),
        lambda: world.cancel(run, "v1", 3, tap()),
        lambda: world.reroute(run, "v1", 3, "near", tap()),
        lambda: world.pick_up(run, "v1", 3, tap()),
    ):
        with pytest.raises(Refused) as no:
            late()
        assert no.value.code == "RUN_CHANGED"
    with pytest.raises(Refused) as no:
        world.cancel(run, "v2", 3, tap())
    assert no.value.code == "NOT_YOURS"
    with pytest.raises(Refused) as no:
        world.pick_up("run-that-never-was", "v1", 1, tap())
    assert no.value.status == 404
    world.audit()
