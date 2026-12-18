"""The nine tests from the build plan, in the same order."""

import random

import pytest

from conftest import all_at_once, tap
from store import Refused


def test_1_fifty_claims_on_one_bundle_give_one_winner(world):
    [bundle] = world.stock(5)
    world.want("home", 500)

    results = all_at_once(
        world, [lambda n=n: world.claim(f"v{n}", bundle, "home", tap()) for n in range(50)]
    )

    winners = [r for kind, r in results if kind == "ok"]
    losers = [r for kind, r in results if kind == "refused"]
    assert len(winners) == 1
    assert len(losers) == 49
    holder = world.run(winners[0]["run_id"])["volunteer_name"]
    for no in losers:
        assert no.code == "ALREADY_CLAIMED"
        assert no.message == f"{holder} claimed this bundle first."
    assert world.need("home")["still_needed"] == 495
    world.audit()


def test_2_ten_different_bundles_for_one_shelter_all_succeed(world):
    bundles = world.stock(50)
    world.want("home", 50)

    results = all_at_once(
        world, [lambda n=n: world.claim(f"v{n}", bundles[n], "home", tap()) for n in range(10)]
    )

    assert [kind for kind, _ in results] == ["ok"] * 10
    assert world.need("home")["still_needed"] == 0
    world.audit()


def test_3_claims_beyond_the_need_are_refused(world):
    bundles = world.stock(20)
    world.want("home", 12)

    results = all_at_once(
        world, [lambda n=n: world.claim(f"v{n}", bundles[n], "home", tap()) for n in range(4)]
    )

    assert sorted(kind for kind, _ in results) == ["ok", "ok", "refused", "refused"]
    assert {r.code for kind, r in results if kind == "refused"} == {"NOT_NEEDED"}
    assert world.need("home")["still_needed"] == 2
    world.audit()


def test_4_the_same_tap_twice_makes_one_run(world):
    bundles = world.stock(10)
    world.want("home", 10)
    same = tap()

    first = world.claim("v1", bundles[0], "home", same)
    again = world.claim("v1", bundles[0], "home", same)
    assert again == {**first, "repeat": True}

    same = tap()
    together = all_at_once(world, [lambda: world.claim("v2", bundles[1], "home", same)] * 2)
    assert [kind for kind, _ in together] == ["ok", "ok"]
    assert together[0][1]["run_id"] == together[1][1]["run_id"]

    assert len(world._list("RUN")) == 2
    world.audit()


def test_5_lowering_a_need_flags_the_newest_run_and_offers_the_nearest_shelter(world):
    bundles = world.stock(15)
    world.want("home", 10)
    world.want("near", 5)
    world.want("far", 50)
    older = world.carry("v1", bundles[0], "home")
    world.clock.skip_minutes(1)
    newer = world.carry("v2", bundles[1], "home")

    answer = world.want("home", 5)

    assert [f["run_id"] for f in answer["flagged"]] == [newer]
    runs = {r["sk"]: r for r in world.board()["runs"]}
    assert "flag" not in runs[older]
    assert runs[newer]["flag"]["too_many"] == 5
    assert runs[newer]["flag"]["offer"]["shelter_id"] == "near"

    world.reroute(newer, "v2", 2, "near", tap())

    assert world.run(newer)["shelter_id"] == "near"
    assert world.need("home")["still_needed"] == 0
    assert world.need("near")["still_needed"] == 0
    assert not any("flag" in r for r in world.board()["runs"])
    world.audit()


@pytest.mark.parametrize("round_number", range(10))
def test_6_a_reroute_and_a_delivery_together_only_one_applies(world, round_number):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.want("near", 5)
    run = world.carry("v1", bundle, "home")
    world.want("home", 0)

    results = all_at_once(
        world,
        [
            lambda: world.reroute(run, "v1", 2, "near", tap()),
            lambda: world.deliver(run, "v1", 2, 5, tap()),
        ],
    )

    assert sorted(kind for kind, _ in results) == ["ok", "refused"]
    assert [r.code for kind, r in results if kind == "refused"] == ["RUN_CHANGED"]
    rerouted = results[0][0] == "ok"
    assert world.run(run)["version"] == 3
    assert world.run(run)["shelter_id"] == ("near" if rerouted else "home")
    assert world.run(run)["status"] == ("picked_up" if rerouted else "delivered")
    world.audit()


def test_7_an_expired_claim_frees_the_bundle(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    first = world.claim("v1", bundle, "home", tap())["run_id"]

    world.clock.skip_minutes(44)
    with pytest.raises(Refused) as still_held:
        world.claim("v2", bundle, "home", tap())
    assert still_held.value.code == "ALREADY_CLAIMED"

    world.clock.skip_minutes(2)
    second = world.claim("v2", bundle, "home", tap())["run_id"]

    with pytest.raises(Refused) as too_late:
        world.pick_up(first, "v1", 1, tap())
    assert too_late.value.code == "CLAIM_EXPIRED"
    assert world.bundle(bundle)["run_id"] == second
    world.pick_up(second, "v2", 1, tap())
    world.audit()


def test_8_leftovers_go_back_to_stock(world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    run = world.carry("v1", bundle, "home")

    answer = world.deliver(run, "v1", 2, 3, tap())

    # The 2 left over are still on the volunteer's vehicle, so they are not in stock yet.
    assert answer["left_over"] == 2
    assert world.need("home")["delivered"] == 3
    assert world.need("home")["still_needed"] == 2
    totals = world.board()["totals"]
    assert totals == {"donated": 5, "in_stock": 0, "on_the_road": 2, "delivered": 3, "holds": True}
    world.audit()

    world.cancel(answer["left_over_run_id"], "v1", 1, tap())  # brought back to the collection point

    [leftover] = [b for b in world._list("BUNDLE") if b["status"] == "available"]
    assert (leftover["quantity"], leftover["point_id"]) == (2, "point")
    totals = world.board()["totals"]
    assert totals == {"donated": 5, "in_stock": 2, "on_the_road": 0, "delivered": 3, "holds": True}
    world.claim("v2", leftover["sk"], "home", tap())  # and it can go out again
    world.audit()


KINDS = [("blanket", "single"), ("jacket", "child")]


def random_action(world, rng):
    """Do one thing a real person might do, sensible or not. Returns its name."""
    runs = [r for r in world._list("RUN") if r["status"] in ("claimed", "picked_up", "returning")]
    shelter = rng.choice(["home", "near", "far"])
    choice = rng.choices(
        ["donate", "need", "claim", "pick_up", "deliver", "reroute", "cancel", "wait"],
        [8, 14, 30, 18, 16, 8, 5, 1],
    )[0]
    if choice == "donate":
        world.stock(rng.randint(1, 23), *rng.choice(KINDS))
    elif choice == "need":
        world.want(shelter, rng.randint(0, 60), *rng.choice(KINDS))
    elif choice == "claim":
        bundles = [b for b in world._list("BUNDLE") if b["status"] != "delivered"]
        if bundles:
            bundle = rng.choice(bundles)
            part = rng.choice([None, None, rng.randint(1, bundle["quantity"] + 1)])  # sometimes only some of it
            world.claim(f"v{rng.randrange(50)}", bundle["sk"], shelter, tap(), part)
    elif choice == "wait":
        world.clock.skip_minutes(rng.randint(5, 50))
    elif runs:
        run = rng.choice(runs)
        who, version = run["volunteer_id"], run["version"]
        if choice == "pick_up":
            world.pick_up(run["sk"], who, version, tap())
        elif choice == "deliver":
            world.deliver(run["sk"], who, version, rng.randint(1, run["quantity"]), tap())
        elif choice == "reroute":
            part = rng.choice([None, None, rng.randint(1, run["quantity"])])
            world.reroute(run["sk"], who, version, shelter, tap(), part)
        else:
            world.cancel(run["sk"], who, version, tap())
    return choice


def test_9_the_stock_rule_holds_after_500_random_actions(world):
    rng = random.Random(2026)
    worked, refused = {}, {}
    for _ in range(500):
        try:
            choice = random_action(world, rng)
            worked[choice] = worked.get(choice, 0) + 1
        except Refused as no:
            refused[no.code] = refused.get(no.code, 0) + 1
        world.audit()  # after every single action, not only at the end
    print("\nworked:", worked, "\nrefused:", refused)
    for action in ("donate", "need", "claim", "pick_up", "deliver", "reroute", "cancel"):
        assert worked.get(action), f"the random run never managed to {action}"
