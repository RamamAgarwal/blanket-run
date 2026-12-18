"""The awkward moments of the hard part, one test each.

Three groups: two people wanting one bundle, a shelter changing its mind while
bundles are on the way, and leftovers after a delivery.
"""

import pytest

from conftest import all_at_once, tap
from store import Refused


def refusal(job):
    with pytest.raises(Refused) as no:
        job()
    return no.value


# ------------------------------------------------ two people, one bundle


def test_a_shelter_that_needs_three_takes_three_out_of_a_bundle_of_five(world):
    [bundle] = world.stock(5)
    world.want("home", 3)

    answer = world.claim("v1", bundle, "home", tap(), 3)

    assert world.run(answer["run_id"])["quantity"] == 3
    assert world.bundle(bundle)["quantity"] == 3
    rest = world.bundle(answer["left_behind"]["bundle_id"])
    assert (rest["quantity"], rest["status"], rest["point_id"]) == (2, "available", "point")
    assert world.need("home")["still_needed"] == 0
    totals = world.board()["totals"]
    assert (totals["in_stock"], totals["on_the_road"], totals["holds"]) == (2, 3, True)
    # The volunteer is told which label to leave on the rest, until they pick up.
    assert world.on_board(answer["run_id"])["left_tag"] == rest["sk"]
    world.pick_up(answer["run_id"], "v1", 1, tap())
    assert "left_tag" not in world.run(answer["run_id"])
    world.audit()


def test_nobody_can_take_more_than_the_shelter_needs_or_the_bundle_holds(world):
    [bundle] = world.stock(5)
    world.want("home", 3)

    assert refusal(lambda: world.claim("v1", bundle, "home", tap())).code == "NOT_NEEDED"  # the whole 5
    assert refusal(lambda: world.claim("v1", bundle, "home", tap(), 4)).code == "NOT_NEEDED"
    assert refusal(lambda: world.claim("v1", bundle, "home", tap(), 6)).code == "BUNDLE_CHANGED"
    for nonsense in (0, -1, 2.5, "3", True, [3]):
        assert refusal(lambda: world.claim("v1", bundle, "home", tap(), nonsense)).status == 400
    assert world.in_stock() == [5]
    world.audit()


@pytest.mark.parametrize("round_number", range(5))
def test_two_people_taking_parts_of_one_bundle_both_end_up_served(world, round_number):
    [bundle] = world.stock(5)
    world.want("home", 3)
    world.want("near", 2)

    results = all_at_once(
        world,
        [
            lambda: world.claim("v1", bundle, "home", tap(), 3),
            lambda: world.claim("v2", bundle, "near", tap(), 2),
        ],
    )

    assert sorted(kind for kind, _ in results) == ["ok", "refused"]
    loser, no = next(("v1", r) if n == 0 else ("v2", r) for n, (kind, r) in enumerate(results) if kind == "refused")
    assert no.code == "ALREADY_CLAIMED"
    offer = no.details["next_best"]  # the part the winner left behind
    assert offer["shelter_id"] == ("home" if loser == "v1" else "near")
    world.claim(loser, offer["bundle_id"], offer["shelter_id"], tap(), offer["quantity"])
    assert world.in_stock() == []
    assert (world.need("home")["still_needed"], world.need("near")["still_needed"]) == (0, 0)
    world.audit()


def test_thirty_people_each_wanting_one_from_the_same_bundle(world):
    [bundle] = world.stock(5)
    world.want("home", 500)

    results = all_at_once(
        world, [lambda n=n: world.claim(f"v{n}", bundle, "home", tap(), 1) for n in range(30)]
    )

    assert sum(kind == "ok" for kind, _ in results) == 1
    assert {r.code for kind, r in results if kind == "refused"} == {"ALREADY_CLAIMED"}
    assert world.in_stock() == [4]
    world.audit()


def test_claiming_your_own_bundle_again_shows_you_your_run(world):
    [bundle] = world.stock(5)
    world.want("home", 10)
    run = world.claim("v1", bundle, "home", tap())["run_id"]

    no = refusal(lambda: world.claim("v1", bundle, "home", tap()))  # a new tap, say after a reload

    assert (no.code, no.details["run_id"]) == ("ALREADY_YOURS", run)
    assert world.need("home")["still_needed"] == 5
    world.audit()


def test_one_request_id_cannot_claim_a_different_amount(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    same = tap()
    world.claim("v1", bundle, "home", same, 2)

    assert refusal(lambda: world.claim("v1", bundle, "home", same, 3)).status == 400
    assert world.claim("v1", bundle, "home", same, 2)["repeat"] is True
    world.audit()


@pytest.mark.parametrize("round_number", range(10))
def test_a_claim_and_a_lowered_need_at_the_same_moment(world, round_number):
    [bundle] = world.stock(5)
    world.want("home", 5)

    claimed, lowered = all_at_once(
        world,
        [lambda: world.claim("v1", bundle, "home", tap()), lambda: world.want("home", 0)],
    )

    assert lowered[0] == "ok"
    if claimed[0] == "ok":  # the claim got in first, so the volunteer is told at once
        assert world.on_board(claimed[1]["run_id"])["flag"]["too_many"] == 5
    else:  # the shelter got in first, so nothing was promised
        assert claimed[1].code == "NOT_NEEDED"
        assert world.in_stock() == [5]
    world.audit()


# ------------------------------------- a shelter changes its mind mid-route


def test_only_the_spare_part_of_a_load_is_sent_elsewhere(world):
    """10 on the way, the shelter now wants 7: move 3, and still bring it 7."""
    bundles = world.stock(10)
    world.want("home", 10)
    world.want("near", 5)
    older = world.carry("v1", bundles[0], "home")
    world.clock.skip_minutes(1)
    newer = world.carry("v2", bundles[1], "home")

    world.want("home", 7)

    flag = world.on_board(newer)["flag"]
    assert (flag["too_many"], flag["offer"]["shelter_id"], flag["offer"]["quantity"]) == (3, "near", 3)
    answer = world.reroute(newer, "v2", 2, "near", tap(), 3)

    moved = world.run(answer["moved_run_id"])
    assert (moved["quantity"], moved["shelter_id"], moved["status"]) == (3, "near", "picked_up")
    assert (world.run(newer)["quantity"], world.run(newer)["shelter_id"]) == (2, "home")
    assert world.need("home")["still_needed"] == 0  # 5 + 2 are coming, and it wants 7
    assert world.need("near")["still_needed"] == 2
    assert not any("flag" in r for r in world.board()["runs"])
    world.audit()

    world.deliver(older, "v1", 2, 5, tap())
    world.deliver(newer, "v2", 3, 2, tap())
    world.deliver(moved["sk"], "v2", 1, 3, tap())
    assert (world.need("home")["delivered"], world.need("near")["delivered"]) == (7, 3)
    assert world.board()["totals"]["delivered"] == 10
    world.audit()


def test_a_shelter_that_can_take_only_part_of_the_spare_is_still_offered(world):
    bundles = world.stock(10)
    world.want("home", 10)
    world.want("near", 3)
    world.carry("v1", bundles[0], "home")
    world.clock.skip_minutes(1)
    newer = world.carry("v2", bundles[1], "home")
    world.want("home", 5)

    offer = world.on_board(newer)["flag"]["offer"]
    assert (offer["shelter_id"], offer["quantity"]) == ("near", 3)
    world.reroute(newer, "v2", 2, "near", tap(), offer["quantity"])

    # 2 are still spare and nobody else wants them. The volunteer brings them back.
    flag = world.on_board(newer)["flag"]
    assert (flag["too_many"], flag["offer"]) == (2, None)
    world.cancel(newer, "v2", 3, tap())
    assert world.in_stock() == [2]
    assert world.need("home")["still_needed"] == 0
    world.audit()


def test_the_offer_prefers_a_shelter_that_can_take_everything(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 2)  # closer, but can take only 2
    world.want("far", 5)
    run = world.carry("v1", bundle, "home")
    world.want("home", 0)

    offer = world.on_board(run)["flag"]["offer"]
    assert (offer["shelter_id"], offer["quantity"]) == ("far", 5)


def test_someone_who_has_not_set_off_is_redirected_before_someone_already_riding(world):
    bundles = world.stock(10)
    world.want("home", 10)
    waiting = world.claim("v1", bundles[0], "home", tap())["run_id"]
    world.clock.skip_minutes(1)
    riding = world.carry("v2", bundles[1], "home")  # newer, but already on the road

    answer = world.want("home", 5)

    assert [f["run_id"] for f in answer["flagged"]] == [waiting]
    assert "flag" not in world.on_board(riding)
    world.audit()


def test_raising_the_need_again_clears_the_change_of_plan(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 5)
    run = world.carry("v1", bundle, "home")
    world.want("home", 0)
    assert "flag" in world.on_board(run)

    world.want("home", 5)

    assert "flag" not in world.on_board(run)
    assert refusal(lambda: world.reroute(run, "v1", 2, "near", tap())).code == "REROUTE_NOT_NEEDED"
    world.deliver(run, "v1", 2, 5, tap())
    world.audit()


def test_a_need_changed_twice_flags_only_what_is_spare_now(world):
    bundles = world.stock(10)
    world.want("home", 10)
    older = world.carry("v1", bundles[0], "home")
    world.clock.skip_minutes(1)
    newer = world.carry("v2", bundles[1], "home")

    world.want("home", 0)
    assert world.on_board(older)["flag"]["too_many"] == world.on_board(newer)["flag"]["too_many"] == 5
    world.want("home", 7)

    assert "flag" not in world.on_board(older)
    assert world.on_board(newer)["flag"]["too_many"] == 3
    world.audit()


def test_an_offer_that_went_stale_is_refused_and_replaced(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 5)
    run = world.carry("v1", bundle, "home")
    world.want("home", 0)
    seen = world.on_board(run)["flag"]["offer"]
    assert seen["quantity"] == 5

    world.want("near", 3)  # the other shelter changes too, before the volunteer taps
    assert refusal(lambda: world.reroute(run, "v1", 2, "near", tap(), seen["quantity"])).code == "NOT_NEEDED"
    assert world.on_board(run)["flag"]["offer"]["quantity"] == 3

    world.want("home", 3)  # and the first shelter wants some after all: only 2 are spare
    assert refusal(lambda: world.reroute(run, "v1", 2, "near", tap(), 3)).code == "OFFER_CHANGED"
    world.reroute(run, "v1", 2, "near", tap(), 2)
    assert (world.need("home")["still_needed"], world.need("near")["still_needed"]) == (0, 1)
    world.audit()


@pytest.mark.parametrize("round_number", range(5))
def test_two_redirected_volunteers_cannot_both_fill_the_last_place(world, round_number):
    bundles = world.stock(10)
    world.want("home", 10)
    world.want("near", 5)
    first = world.carry("v1", bundles[0], "home")
    second = world.carry("v2", bundles[1], "home")
    world.want("home", 0)

    results = all_at_once(
        world,
        [
            lambda: world.reroute(first, "v1", 2, "near", tap(), 5),
            lambda: world.reroute(second, "v2", 2, "near", tap(), 5),
        ],
    )

    assert sorted(kind for kind, _ in results) == ["ok", "refused"]
    assert [r.code for kind, r in results if kind == "refused"] == ["NOT_NEEDED"]
    assert world.need("near")["still_needed"] == 0
    loser = second if results[0][0] == "ok" else first
    assert world.on_board(loser)["flag"]["offer"] is None  # and their screen now says so
    world.audit()


def test_a_run_sent_to_a_second_shelter_can_be_sent_to_a_third(world):
    [bundle] = world.stock(5)
    for shelter in ("home", "near", "far"):
        world.want(shelter, 5)
    run = world.carry("v1", bundle, "home")

    world.want("home", 0)
    world.reroute(run, "v1", 2, "near", tap())
    world.want("near", 0)
    assert world.on_board(run)["flag"]["offer"]["shelter_id"] == "far"
    world.reroute(run, "v1", 3, "far", tap())

    world.deliver(run, "v1", 4, 5, tap())
    assert [world.need(s)["delivered"] for s in ("home", "near", "far")] == [0, 0, 5]
    world.audit()


def test_with_nowhere_else_to_go_the_volunteer_can_still_deliver_or_bring_it_back(world):
    first, second = world.stock(10)
    world.want("home", 10)
    one = world.carry("v1", first, "home")
    two = world.carry("v2", second, "home")
    world.want("home", 0)
    assert world.on_board(one)["flag"]["offer"] is None

    world.deliver(one, "v1", 2, 5, tap())  # the shelter took them anyway
    world.cancel(two, "v2", 2, tap())  # this one went back

    need = world.need("home")
    assert (need["needed"], need["delivered"], need["still_needed"]) == (0, 5, -5)
    assert refusal(lambda: world.want("home", 3)).code == "BELOW_DELIVERED"
    world.want("home", 8)
    assert world.need("home")["still_needed"] == 3
    assert world.board()["totals"]["holds"]
    world.audit()


@pytest.mark.parametrize("round_number", range(10))
def test_a_delivery_and_a_lowered_need_at_the_same_moment(world, round_number):
    [bundle] = world.stock(5)
    world.want("home", 5)
    run = world.carry("v1", bundle, "home")

    delivered, lowered = all_at_once(
        world,
        [lambda: world.deliver(run, "v1", 2, 5, tap()), lambda: world.want("home", 0)],
    )

    assert delivered[0] == "ok"  # what was handed over is always recorded
    if lowered[0] == "refused":  # the delivery got in first
        assert lowered[1].code == "BELOW_DELIVERED"
    assert world.need("home")["delivered"] == 5
    world.audit()


def test_a_need_cannot_slip_below_a_delivery_that_lands_at_the_last_moment(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    run = world.carry("v1", bundle, "home")

    def the_volunteer_delivers():
        world.before_write = lambda: None
        world.deliver(run, "v1", 2, 5, tap())

    world.before_write = the_volunteer_delivers  # after the shelter's checks, before its write
    assert refusal(lambda: world.want("home", 0)).code == "BELOW_DELIVERED"
    need = world.need("home")
    assert (need["needed"], need["delivered"], need["still_needed"]) == (5, 5, 0)
    world.audit()


def test_a_claim_split_by_a_change_of_plan_expires_as_two_parts(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 2)
    run = world.claim("v1", bundle, "home", tap())["run_id"]
    world.want("home", 3)

    moved = world.reroute(run, "v1", 1, "near", tap(), 2)["moved_run_id"]
    assert world.run(moved)["status"] == "claimed"
    assert world.run(moved)["expires_at"] == world.run(run)["expires_at"]  # no extra time

    world.clock.skip_minutes(46)
    world.board()
    assert world.in_stock() == [2, 3]
    assert (world.need("home")["still_needed"], world.need("near")["still_needed"]) == (3, 2)
    assert refusal(lambda: world.pick_up(moved, "v1", 1, tap())).code == "CLAIM_EXPIRED"
    world.audit()


def test_giving_up_a_claim_that_was_no_longer_wanted_settles_the_count(world):
    bundles = world.stock(10)
    world.want("home", 10)
    riding = world.carry("v1", bundles[0], "home")
    waiting = world.claim("v2", bundles[1], "home", tap())["run_id"]
    world.want("home", 5)
    assert "flag" in world.on_board(waiting)

    world.cancel(waiting, "v2", 1, tap())

    assert "flag" not in world.on_board(riding)
    assert world.need("home")["still_needed"] == 0
    world.audit()


def test_a_bad_amount_to_move_is_refused(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 5)
    run = world.carry("v1", bundle, "home")
    world.want("home", 0)
    for nonsense in (0, -2, 1.5, "2", True):
        assert refusal(lambda: world.reroute(run, "v1", 2, "near", tap(), nonsense)).status == 400
    assert refusal(lambda: world.reroute(run, "v1", 2, "near", tap(), 6)).code == "NOT_NEEDED"
    assert refusal(lambda: world.reroute(run, "v2", 2, "near", tap())).code == "NOT_YOURS"
    assert world.run(run)["shelter_id"] == "home"
    world.audit()


# ------------------------------------------------ leftovers after a delivery


def test_leftovers_are_not_claimable_until_they_are_really_back(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 2)
    run = world.carry("v1", bundle, "home")
    left = world.deliver(run, "v1", 2, 3, tap())["left_over_run_id"]

    still_out = world.run(left)
    assert (still_out["status"], still_out["quantity"]) == ("returning", 2)
    no = refusal(lambda: world.claim("v2", still_out["bundle_id"], "near", tap()))
    assert no.code == "ALREADY_CLAIMED"
    assert refusal(lambda: world.cancel(left, "v2", 1, tap())).code == "NOT_YOURS"
    assert refusal(lambda: world.deliver(left, "v1", 1, 2, tap())).code == "RUN_CHANGED"  # leftovers have no shelter yet

    world.cancel(left, "v1", 1, tap())
    assert world.run(left)["status"] == "returned"
    world.claim("v2", still_out["bundle_id"], "near", tap())
    world.audit()


def test_leftovers_can_go_straight_on_to_another_shelter(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 2)
    world.want("far", 50)
    run = world.carry("v1", bundle, "home")
    left = world.deliver(run, "v1", 2, 3, tap())["left_over_run_id"]

    offer = world.on_board(left)["offer"]
    assert (offer["shelter_id"], offer["quantity"]) == ("near", 2)  # nearest that takes them all
    world.reroute(left, "v1", 1, "near", tap(), 2)

    onward = world.run(left)
    assert (onward["status"], onward["shelter_id"], onward["version"]) == ("picked_up", "near", 2)
    assert world.need("near")["still_needed"] == 0
    world.deliver(left, "v1", 2, 2, tap())
    totals = world.board()["totals"]
    assert (totals["delivered"], totals["on_the_road"], totals["in_stock"]) == (5, 0, 0)
    world.audit()


def test_leftovers_can_be_shared_between_a_shelter_and_the_collection_point(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 1)
    run = world.carry("v1", bundle, "home")
    left = world.deliver(run, "v1", 2, 2, tap())["left_over_run_id"]  # 3 left over

    onward = world.reroute(left, "v1", 1, "near", tap())["moved_run_id"]  # near can take 1

    assert onward != left
    assert (world.run(onward)["quantity"], world.run(onward)["status"]) == (1, "picked_up")
    assert (world.run(left)["quantity"], world.run(left)["status"]) == (2, "returning")
    world.audit()
    world.deliver(onward, "v1", 1, 1, tap())
    world.cancel(left, "v1", 2, tap())
    assert world.in_stock() == [2]
    totals = world.board()["totals"]
    assert (totals["delivered"], totals["on_the_road"], totals["in_stock"], totals["holds"]) == (3, 0, 2, True)
    world.audit()


@pytest.mark.parametrize("round_number", range(5))
def test_two_people_with_leftovers_racing_for_one_place(world, round_number):
    bundles = world.stock(10)
    world.want("home", 10)
    world.want("near", 2)
    left = []
    for volunteer, bundle in zip(("v1", "v2"), bundles):
        run = world.carry(volunteer, bundle, "home")
        left.append(world.deliver(run, volunteer, 2, 3, tap())["left_over_run_id"])

    results = all_at_once(
        world,
        [
            lambda: world.reroute(left[0], "v1", 1, "near", tap(), 2),
            lambda: world.reroute(left[1], "v2", 1, "near", tap(), 2),
        ],
    )

    assert sorted(kind for kind, _ in results) == ["ok", "refused"]
    assert world.need("near")["still_needed"] == 0
    world.audit()
