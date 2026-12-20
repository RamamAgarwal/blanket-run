"""Sign-in: who may do what, and what happens to people who try anyway."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import auth
import demo_data
import template
from catalogue import AREAS
from conftest import ORGANISER, ORGANISER_PIN, SECRET, TABLE, point, shelter, signed_in, tap, volunteer

WHO = {"sub": "vol-zoya", "role": "volunteer", "name": "Zoya"}


# ------------------------------------------------------------------- tokens


def test_a_token_says_who_you_are_until_it_runs_out():
    token = auth.make_token(SECRET, WHO, now=1000)
    assert auth.read_token(SECRET, token, now=1001)["sub"] == "vol-zoya"
    assert auth.read_token(SECRET, token, now=1000 + auth.TOKEN_HOURS * 3600 + 1) is None


def test_a_token_cannot_be_forged_or_edited():
    token = auth.make_token(SECRET, WHO)
    details, signature = token.split(".")
    as_farhan = auth._pack(json.dumps({**WHO, "sub": "vol-farhan", "exp": int(time.time()) + 999}).encode())
    for bad in (
        as_farhan + "." + signature,  # someone else's name with Zoya's signature
        auth.make_token("another-secret-entirely-0123456789abcdef", WHO),
        details + ".",
        details,
        "",
        "a.b.c",
        None,
        12345,
    ):
        assert auth.read_token(SECRET, bad) is None


def test_a_pin_is_stored_as_a_salted_hash(world):
    world.set_pin("home", "shelter", "Home", pin="4821")
    record = world._get("LOGIN", "home")
    assert "4821" not in json.dumps(record)
    assert auth.pin_matches("4821", record["salt"], record["hash"])
    assert not auth.pin_matches("4822", record["salt"], record["hash"])
    assert auth.hash_pin("4821")[1] != auth.hash_pin("4821")[1]  # a new salt every time


# --------------------------------------------------------- who may do what

CHANGES = [(method, pattern, name) for method, pattern, name in template.routes() if name not in ("get_board", "login", "sign_up", "sign_up_shelter", "sign_up_point")]


def test_every_change_needs_a_sign_in(call, world):
    assert len(CHANGES) == 9
    for method, pattern, name in CHANGES:
        path = pattern.pattern.strip("^$").replace("(?P<run_id>[^/]+)", "run-123")
        assert call(method, path, {"request_id": tap()})[0] == 401, name
        assert call(method, path, {"request_id": tap()}, token="not.a-token")[0] == 401, name
        old = signed_in(world, volunteer("v1"), now=time.time() - 13 * 3600)
        assert call(method, path, {"request_id": tap()}, token=old)[0] == 401, name
        no_account = auth.make_token(SECRET, {**volunteer("ghost"), "key": "0" * 16})
        assert call(method, path, {"request_id": tap()}, token=no_account)[0] == 401, name
        unmarked = auth.make_token(SECRET, volunteer("v1"))
        assert call(method, path, {"request_id": tap()}, token=unmarked)[0] == 401, name
    assert call("POST", "/runs", {"request_id": tap()}, volunteer("v1"))[0] != 401  # and a good token gets through
    assert call("GET", "/board")[0] == 200  # the board itself is public


def test_the_board_gives_away_no_pins_and_no_list_of_volunteers(call, world, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    demo_data.load(world)
    board = call("GET", "/board")[1]
    text = json.dumps(board)
    assert "volunteers" not in {k for k in board if k != "demo"}
    assert '"salt"' not in text and '"hash"' not in text and "LOGIN" not in text
    assert board["demo"]["pin"] == demo_data.PIN  # in demo mode the sample PIN is shown on purpose

    monkeypatch.setenv("DEMO_MODE", "false")
    assert call("GET", "/board")[1]["demo"] is None


def test_you_are_who_your_token_says_not_who_the_request_says(call, world):
    first, second = world.stock(10)
    world.want("home", 10)

    # v2 signs in, but writes v1's name in the request.
    status, run = call("POST", "/runs", {"volunteer_id": "v1", "bundle_id": first, "shelter_id": "home", "request_id": tap()}, volunteer("v2"))
    assert status == 200 and world.run(run["run_id"])["volunteer_id"] == "v2"

    mine = call("POST", "/runs", {"bundle_id": second, "shelter_id": "home", "request_id": tap()}, volunteer("v1"))[1]
    path = f"/runs/{mine['run_id']}"
    for action, extra in (("pickup", {}), ("cancel", {}), ("deliver", {"quantity": 5}), ("reroute", {"shelter_id": "near"})):
        body = {"volunteer_id": "v1", "version": 1, "request_id": tap(), **extra}
        status, no = call("POST", f"{path}/{action}", body, volunteer("v2"))
        assert (status, no["error"]) == (403, "NOT_YOURS"), action
    assert world.run(mine["run_id"])["status"] == "claimed"
    world.audit()


def test_each_role_can_only_do_its_own_job(call, world):
    [bundle] = world.stock(5)
    world.want("home", 5)
    need = {"item": "blanket", "size": "single", "needed": 0, "request_id": tap()}
    gift = {"item": "blanket", "size": "single", "quantity": 5, "request_id": tap()}
    claim = {"bundle_id": bundle, "shelter_id": "home", "request_id": tap()}

    assert call("POST", "/needs", need, volunteer("v1"))[1]["error"] == "WRONG_ROLE"
    assert call("POST", "/needs", need, point())[1]["error"] == "WRONG_ROLE"
    assert call("POST", "/donations", gift, shelter("home"))[1]["error"] == "WRONG_ROLE"
    assert call("POST", "/runs", claim, shelter("home"))[1]["error"] == "WRONG_ROLE"
    assert call("POST", "/demo/reset", {}, point())[1]["error"] == "WRONG_ROLE"
    assert call("POST", "/recount", {}, volunteer("v1"))[1]["error"] == "WRONG_ROLE"

    # One shelter cannot change another's request, and one collection point cannot add for another.
    status, no = call("POST", "/needs", {**need, "shelter_id": "near"}, shelter("home"))
    assert (status, no["error"]) == (403, "NOT_YOURS")
    status, no = call("POST", "/donations", {**gift, "point_id": "another-point"}, point())
    assert (status, no["error"]) == (403, "NOT_YOURS")

    assert world.need("home")["needed"] == 5 and world.board()["totals"]["donated"] == 5
    assert call("POST", "/recount", {}, point())[1]["holds"] is True
    world.audit()


# ------------------------------------------------------------------ signing in


@pytest.fixture
def sample(call, world, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    demo_data.load(world)
    return call


def test_signing_in_with_a_name_and_pin(sample, world):
    status, me = sample("POST", "/login", {"name": "  zoya ", "pin": demo_data.PIN})
    assert status == 200 and (me["account_id"], me["role"], me["name"]) == ("vol-zoya", "volunteer", "Zoya")

    board = sample("GET", "/board")[1]
    bundle = next(b for b in board["bundles"] if b["status"] == "available" and b["size"] == "single")
    body = {"bundle_id": bundle["sk"], "shelter_id": "shelter-charbagh", "quantity": 5, "request_id": tap()}
    status, run = sample("POST", "/runs", body, token=me["token"])
    assert status == 200 and world.run(run["run_id"])["volunteer_name"] == "Zoya"

    status, place = sample("POST", "/login", {"account_id": "shelter-chowk", "pin": demo_data.PIN})
    assert status == 200 and place["role"] == "shelter"
    world.audit()


def test_a_wrong_pin_and_an_unknown_name_look_the_same(sample):
    wrong = sample("POST", "/login", {"name": "Zoya", "pin": "0000"})
    nobody = sample("POST", "/login", {"name": "Nobody Here", "pin": demo_data.PIN})
    assert wrong[0] == nobody[0] == 401
    assert wrong[1] == nobody[1] and "token" not in wrong[1]
    for nonsense in ({}, {"name": "Zoya"}, {"name": "Zoya", "pin": 2026}, {"name": ["Zoya"], "pin": "2026"}, {"account_id": {}, "pin": "2026"}):
        assert sample("POST", "/login", nonsense)[0] == 401


def test_five_wrong_pins_lock_the_account_for_five_minutes(sample, world):
    for _ in range(5):
        assert sample("POST", "/login", {"name": "Zoya", "pin": "1111"})[0] == 401
    status, no = sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})  # even the right PIN
    assert (status, no["error"]) == (429, "LOCKED")
    assert sample("POST", "/login", {"name": "Farhan", "pin": demo_data.PIN})[0] == 200  # nobody else is locked

    world.clock.skip_minutes(6)
    assert sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})[0] == 200


def test_a_right_pin_wipes_the_count_of_wrong_ones(sample):
    for _ in range(3):
        for _ in range(4):
            assert sample("POST", "/login", {"name": "Zoya", "pin": "1111"})[0] == 401
        assert sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})[0] == 200


def test_wrong_pins_from_many_devices_at_once_are_all_counted(sample):
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda n: sample("POST", "/login", {"name": "Zoya", "pin": f"{n:04d}"}), range(8)))
    assert all(status in (401, 429) for status, _ in answers)
    assert sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})[0] == 429


def test_a_name_or_id_too_long_to_exist_is_refused_like_any_other_wrong_one(call, world):
    """DynamoDB takes no key over 1024 bytes. Asking for one is "not found", not a crash."""
    [bundle] = world.stock(5)
    world.want("home", 5)
    for long in ("a" * 5000, "\u0939" * 400, "half-a-letter-\ud83d"):
        assert call("POST", "/login", {"name": long, "pin": "2026"})[0] == 401
        assert call("POST", "/login", {"account_id": long, "pin": "2026"})[0] == 401
        for path, body in (
            ("/runs", {"bundle_id": long, "shelter_id": "home"}),
            ("/runs", {"bundle_id": bundle, "shelter_id": long}),
            ("/runs/" + long + "/pickup", {"version": 1}),
        ):
            status, no = call("POST", path, {**body, "request_id": tap()}, volunteer("v1"))
            assert (status, no["error"]) == (404, "NOT_FOUND")
    assert world.bundle(bundle)["status"] == "available"
    world.audit()


# ------------------------------------------------------------------ signing up


def test_a_new_volunteer_signs_up_and_carries_a_bundle(call, world):
    [bundle] = world.stock(5)
    world.want("home", 5)

    status, me = call("POST", "/volunteers", {"name": "Riya  Sen", "pin": "8642"})
    assert status == 200 and (me["account_id"], me["name"], me["role"]) == ("vol-riyasen", "Riya Sen", "volunteer")
    status, run = call("POST", "/runs", {"bundle_id": bundle, "shelter_id": "home", "request_id": tap()}, token=me["token"])
    assert status == 200 and world.run(run["run_id"])["volunteer_name"] == "Riya Sen"

    assert call("POST", "/login", {"name": "riya sen", "pin": "8642"})[0] == 200
    assert call("POST", "/login", {"name": "riya sen", "pin": "8643"})[0] == 401
    world.audit()


def test_a_name_can_only_be_taken_once(call, world):
    assert call("POST", "/volunteers", {"name": "Riya Sen", "pin": "8642"})[0] == 200
    status, no = call("POST", "/volunteers", {"name": "riya-sen", "pin": "0000"})  # same letters, new PIN
    assert (status, no["error"]) == (409, "NAME_TAKEN")
    assert call("POST", "/login", {"name": "Riya Sen", "pin": "0000"})[0] == 401  # the first PIN still stands
    assert call("POST", "/login", {"name": "Riya Sen", "pin": "8642"})[0] == 200


def test_two_people_signing_up_with_one_name_at_the_same_moment(call, world):
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda n: call("POST", "/volunteers", {"name": "Riya Sen", "pin": f"{4000 + n}"}), range(6)))
    assert sorted(status for status, _ in answers) == [200, 409, 409, 409, 409, 409]
    assert len([v for v in world._list("VOLUNTEER") if v["name"] == "Riya Sen"]) == 1


@pytest.mark.parametrize("name, pin", [
    ("R", "8642"), ("", "8642"), ("!!!", "8642"), ("x" * 31, "8642"), (None, "8642"), (["Riya"], "8642"),
    ("Riya Sen", "123"), ("Riya Sen", "abcd"), ("Riya Sen", "1" * 13), ("Riya Sen", 8642), ("Riya Sen", None),
])
def test_bad_names_and_pins_are_refused(call, world, name, pin):
    assert call("POST", "/volunteers", {"name": name, "pin": pin})[0] == 400


def test_a_join_code_keeps_strangers_out(call, world, monkeypatch):
    monkeypatch.setenv("JOIN_CODE", "warm-hands")
    assert call("GET", "/board")[1]["join_code_needed"] is True
    for bad in ({}, {"join_code": "cold-hands"}, {"join_code": ["warm-hands"]}):
        status, no = call("POST", "/volunteers", {"name": "Riya Sen", "pin": "8642", **bad})
        assert (status, no["error"]) == (403, "WRONG_CODE")
    assert call("POST", "/volunteers", {"name": "Riya Sen", "pin": "8642", "join_code": " warm-hands "})[0] == 200


# ---------------------------------------------------- the organiser and the reset


# ---------------------------------------------------------- signing up a place

HALL = {"name": "Station Road Hall", "area": "Charbagh", "pin": "8765"}
STALL = {"name": "Kaiserbagh Tea Stall", "area": "Hazratganj", "pin": "4321"}


def test_a_new_collection_point_and_a_new_shelter_join_and_a_bundle_goes_between_them(call, world):
    status, stall = call("POST", "/points", {**STALL, "name": "  Kaiserbagh   Tea Stall "})
    assert status == 200
    assert (stall["account_id"], stall["role"], stall["name"]) == ("point-kaiserbaghteastall", "point", "Kaiserbagh Tea Stall")
    status, hall = call("POST", "/shelters", HALL)
    assert status == 200 and (hall["account_id"], hall["role"]) == ("shelter-stationroadhall", "shelter")

    board = call("GET", "/board")[1]
    assert board["areas"] == sorted(AREAS)
    on_board = next(p for p in board["points"] if p["sk"] == stall["account_id"])
    assert (on_board["name"], on_board["area"], on_board["lat"], on_board["lng"]) == ("Kaiserbagh Tea Stall", "Hazratganj", *AREAS["Hazratganj"])
    assert any(s["sk"] == hall["account_id"] and s["area"] == "Charbagh" for s in board["shelters"])
    assert [e["text"] for e in board["events"][:2]] == ["joined as a shelter in Charbagh", "joined as a collection point in Hazratganj"]
    assert "8765" not in json.dumps(board) and "hash" not in json.dumps(board)

    status, given = call("POST", "/donations", {"item": "blanket", "size": "single", "quantity": 5, "request_id": tap()}, token=stall["token"])
    assert status == 200
    assert call("POST", "/needs", {"item": "blanket", "size": "single", "needed": 5, "request_id": tap()}, token=hall["token"])[0] == 200
    [bundle] = given["bundle_ids"]
    status, run = call("POST", "/runs", {"bundle_id": bundle, "shelter_id": hall["account_id"], "request_id": tap()}, volunteer("v1"))
    assert status == 200
    assert call("POST", f"/runs/{run['run_id']}/pickup", {"version": 1, "request_id": tap()}, volunteer("v1"))[0] == 200
    assert call("POST", f"/runs/{run['run_id']}/deliver", {"version": 2, "quantity": 5, "request_id": tap()}, volunteer("v1"))[0] == 200
    assert world.need(hall["account_id"])["delivered"] == 5

    # The PIN chosen at sign-up is the way back in, and nothing else is.
    assert call("POST", "/login", {"account_id": hall["account_id"], "pin": "8765"})[1]["role"] == "shelter"
    assert call("POST", "/login", {"account_id": hall["account_id"], "pin": "4321"})[0] == 401
    assert call("POST", "/login", {"account_id": stall["account_id"], "pin": "4321"})[1]["role"] == "point"
    world.audit()


def test_a_place_that_signed_up_can_only_do_its_own_job(call, world):
    hall = call("POST", "/shelters", HALL)[1]
    stall = call("POST", "/points", STALL)[1]
    gift = {"item": "blanket", "size": "single", "quantity": 5, "request_id": tap()}
    ask = {"item": "blanket", "size": "single", "needed": 5, "request_id": tap()}
    assert call("POST", "/donations", gift, token=hall["token"])[1]["error"] == "WRONG_ROLE"
    assert call("POST", "/needs", ask, token=stall["token"])[1]["error"] == "WRONG_ROLE"
    assert call("POST", "/needs", {**ask, "shelter_id": "home"}, token=hall["token"])[1]["error"] == "NOT_YOURS"
    assert call("POST", "/donations", {**gift, "point_id": "point"}, token=stall["token"])[1]["error"] == "NOT_YOURS"
    assert call("POST", "/runs", {"bundle_id": "x", "shelter_id": "home", "request_id": tap()}, token=hall["token"])[1]["error"] == "WRONG_ROLE"
    assert world.board()["totals"]["donated"] == 0 and world.need("home") is None


def test_a_place_name_can_only_be_taken_once(call, world):
    assert call("POST", "/shelters", HALL)[0] == 200
    status, no = call("POST", "/shelters", {"name": "station-road HALL", "area": "Chowk", "pin": "0000"})
    assert (status, no["error"]) == (409, "NAME_TAKEN")
    assert call("POST", "/login", {"account_id": "shelter-stationroadhall", "pin": "0000"})[0] == 401  # the first PIN stands
    # A shelter that was on the board already has an ID of its own, and its name is taken as well.
    status, no = call("POST", "/shelters", {"name": "HOME", "area": "Chowk", "pin": "0000"})
    assert (status, no["error"]) == (409, "NAME_TAKEN")
    # A collection point may share a name with a shelter: they are told apart everywhere.
    assert call("POST", "/points", {**HALL, "pin": "1111"})[1]["account_id"] == "point-stationroadhall"
    assert len(world._list("SHELTER")) == 4 and len(world._list("POINT")) == 2


def test_two_shelters_signing_up_with_one_name_at_the_same_moment(call, world):
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda n: call("POST", "/shelters", {**HALL, "pin": f"{4000 + n}"}), range(6)))
    assert sorted(status for status, _ in answers) == [200, 409, 409, 409, 409, 409]
    assert len([s for s in world._list("SHELTER") if s["name"] == "Station Road Hall"]) == 1
    [winner] = [body for status, body in answers if status == 200]
    assert call("POST", "/needs", {"item": "blanket", "size": "single", "needed": 5, "request_id": tap()}, token=winner["token"])[0] == 200


def test_bad_place_names_areas_and_pins_are_refused(call, world):
    bad = [
        {"name": "St"}, {"name": ""}, {"name": "!!!!"}, {"name": "x" * 41}, {"name": None}, {"name": ["Hall"]}, {"name": 12345},
        {"area": "Atlantis"}, {"area": ""}, {"area": None}, {"area": ["Chowk"]}, {"area": {"Chowk": 1}}, {"area": "chowk"},
        {"pin": "123"}, {"pin": "abcd"}, {"pin": "1" * 13}, {"pin": 8765}, {"pin": None},
    ]
    for path in ("/shelters", "/points"):
        for wrong in bad:
            status, no = call("POST", path, {**HALL, **wrong})
            assert (status, no["error"]) == (400, "BAD_REQUEST"), wrong
        assert call("POST", path, {})[0] == 400
    assert len(world._list("SHELTER")) == 3 and len(world._list("POINT")) == 1 and not world._list("EVENT")


def test_a_join_code_keeps_strangers_from_adding_places(call, world, monkeypatch):
    monkeypatch.setenv("JOIN_CODE", "warm-hands")
    for path in ("/shelters", "/points"):
        for bad in ({}, {"join_code": "cold-hands"}, {"join_code": ["warm-hands"]}):
            status, no = call("POST", path, {**HALL, **bad})
            assert (status, no["error"]) == (403, "WRONG_CODE")
        assert call("POST", path, {**HALL, "join_code": " warm-hands "})[0] == 200


def test_a_race_and_a_change_of_plan_work_the_same_at_places_that_signed_up(call, world):
    """A place that signed up has a position, so "next best" and "nearest other shelter" still work."""
    stall = call("POST", "/points", STALL)[1]["account_id"]
    hall = call("POST", "/shelters", HALL)[1]["account_id"]
    annexe = call("POST", "/shelters", {"name": "Old City Annexe", "area": "Chowk", "pin": "2468"})[1]["account_id"]
    one, two = world.donate(stall, "blanket", "single", 10, tap())["bundle_ids"]
    world.set_need(hall, "blanket", "single", 10, tap())
    world.set_need(annexe, "blanket", "single", 5, tap())

    # Two volunteers ask for the same bundle. One gets it; the other is offered the one beside it.
    wants = {"bundle_id": one, "shelter_id": hall}
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda v: call("POST", "/runs", {**wants, "request_id": tap()}, volunteer(v)), ("v1", "v2")))
    assert sorted(status for status, _ in answers) == [200, 409]
    [won], [lost] = ([b for s, b in answers if s == 200], [b for s, b in answers if s == 409])
    assert lost["error"] == "ALREADY_CLAIMED"
    assert (lost["next_best"]["bundle_id"], lost["next_best"]["shelter_id"]) == (two, hall)
    world.audit()

    # The shelter then needs nothing. The run on its way is flagged and pointed at the other new shelter.
    winner = world.run(won["run_id"])["volunteer_id"]
    world.pick_up(won["run_id"], winner, 1, tap())
    world.set_need(hall, "blanket", "single", 0, tap())
    offer = world.on_board(won["run_id"])["flag"]["offer"]
    assert (offer["shelter_id"], offer["quantity"], offer["by_road"]) == (annexe, 5, False) and 3 < offer["km"] < 6
    body = {"version": 2, "shelter_id": annexe, "request_id": tap()}
    assert call("POST", f"/runs/{won['run_id']}/reroute", body, volunteer(winner))[0] == 200
    assert call("POST", f"/runs/{won['run_id']}/deliver", {"version": 3, "quantity": 5, "request_id": tap()}, volunteer(winner))[0] == 200
    assert world.need(annexe)["delivered"] == 5
    world.audit()


def test_the_sample_pin_is_shown_only_once_the_sample_night_is_loaded(call, world, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    before = call("GET", "/board")[1]
    assert before["demo_mode"] is True and before["demo"] is None
    demo_data.load(world)
    assert call("GET", "/board")[1]["demo"]["pin"] == demo_data.PIN


def test_a_reset_takes_away_places_that_signed_up(sample, world):
    hall = sample("POST", "/shelters", HALL)[1]
    assert sample("POST", "/demo/reset", {}, ORGANISER)[0] == 200
    assert all(s["sk"] != hall["account_id"] for s in world._list("SHELTER"))
    ask = {"item": "blanket", "size": "single", "needed": 5, "request_id": tap()}
    assert sample("POST", "/needs", ask, token=hall["token"])[0] == 401  # its sign-in went with it


def test_only_the_organiser_can_reset_the_sample_data(sample, world):
    assert sample("POST", "/demo/reset", {})[0] == 401
    zoya = sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})[1]["token"]
    assert sample("POST", "/demo/reset", {}, token=zoya)[1]["error"] == "WRONG_ROLE"
    assert sample("POST", "/login", {"account_id": "organiser", "pin": demo_data.PIN})[0] == 401  # not the sample PIN

    world.donate("point-gomti", "blanket", "single", 5, tap())
    before = world.board()["totals"]["donated"]
    status, organiser = sample("POST", "/login", {"account_id": "organiser", "pin": ORGANISER_PIN})
    assert status == 200 and organiser["role"] == "organiser"
    assert sample("POST", "/demo/reset", {}, token=organiser["token"])[0] == 200
    assert world.board()["totals"]["donated"] == before - 5
    world.audit()


def test_a_token_stops_working_when_its_account_is_gone(sample, world):
    riya = sample("POST", "/volunteers", {"name": "Riya Sen", "pin": "8642"})[1]["token"]
    zoya = sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})[1]["token"]
    bundle = lambda: next(b["sk"] for b in world.board()["bundles"] if b["status"] == "available" and b["size"] == "single")  # noqa: E731
    claim = lambda token: sample("POST", "/runs", {"bundle_id": bundle(), "shelter_id": "shelter-charbagh", "quantity": 1, "request_id": tap()}, token=token)  # noqa: E731
    assert claim(riya)[0] == 200

    organiser = sample("POST", "/login", {"account_id": "organiser", "pin": ORGANISER_PIN})[1]["token"]
    assert sample("POST", "/demo/reset", {}, token=organiser)[0] == 200

    status, no = claim(riya)  # Riya's account went with the reset
    assert (status, no["error"]) == (401, "SIGN_IN")
    # Somebody else now takes the same name. The old token must not become theirs.
    namesake = sample("POST", "/volunteers", {"name": "Riya Sen", "pin": "1357"})[1]["token"]
    assert claim(riya)[0] == 401 and claim(namesake)[0] == 200
    # A reset signs everybody out, the sample people too. They sign in again with the same PIN.
    assert claim(zoya)[0] == 401
    zoya = sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})[1]["token"]
    assert claim(zoya)[0] == 200
    world.audit()


def test_a_token_stops_working_when_the_pin_changes(call, world, monkeypatch):
    [bundle] = world.stock(5)
    world.want("home", 5)
    world.set_pin("v1", "volunteer", "Volunteer 1", pin="4821")
    token = signed_in(world, volunteer("v1"))
    world.set_pin("v1", "volunteer", "Volunteer 1", pin="9156")
    assert call("POST", "/runs", {"bundle_id": bundle, "shelter_id": "home", "request_id": tap()}, token=token)[0] == 401

    organiser = signed_in(world, ORGANISER)
    assert call("POST", "/recount", {}, token=organiser)[0] == 200
    monkeypatch.setenv("ORGANISER_PIN", "a-new-organiser-pin")
    assert call("POST", "/recount", {}, token=organiser)[0] == 401


def test_guessing_the_organiser_pin_locks_it(sample, world):
    for _ in range(5):
        assert sample("POST", "/login", {"account_id": "organiser", "pin": "guess"})[0] == 401
    assert sample("POST", "/login", {"account_id": "organiser", "pin": ORGANISER_PIN})[0] == 429
    world.clock.skip_minutes(6)
    assert sample("POST", "/login", {"account_id": "organiser", "pin": ORGANISER_PIN})[0] == 200


def test_with_no_organiser_pin_set_nobody_is_the_organiser(sample, monkeypatch):
    monkeypatch.delenv("ORGANISER_PIN")
    assert sample("POST", "/login", {"account_id": "organiser", "pin": ""})[0] == 401
    assert sample("POST", "/login", {"account_id": "organiser", "pin": ORGANISER_PIN})[0] == 401


def test_without_a_proper_secret_nobody_is_signed_in(sample, world, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "too-short")
    assert sample("POST", "/login", {"name": "Zoya", "pin": demo_data.PIN})[0] == 500
    assert sample("POST", "/runs", {"request_id": tap()}, volunteer("vol-zoya"))[0] == 500
    assert sample("POST", "/volunteers", {"name": "Riya Sen", "pin": "8642"})[0] == 500
    assert not [v for v in world._list("VOLUNTEER") if v["name"] == "Riya Sen"]  # and no half-made account is left
    assert sample("GET", "/board")[0] == 200


def test_the_settings_for_a_laptop_are_complete_and_marked_as_such():
    from pathlib import Path

    settings = json.loads((Path(__file__).parent.parent / "local" / "sam-env.json").read_text())["Parameters"]
    assert len(settings["SESSION_SECRET"]) >= 32 and "laptop" in settings["SESSION_SECRET"]
    assert settings["ORGANISER_PIN"] and TABLE != settings["TABLE_NAME"]


def test_a_copy_on_the_internet_refuses_the_secrets_published_with_the_code():
    """local/server.py --public is how the Dockerfile starts the app for a public demo."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    server = [sys.executable, str(Path(__file__).parent.parent / "local" / "server.py"), "--public", "--prepare-only"]
    plain = {k: v for k, v in os.environ.items() if k not in ("SESSION_SECRET", "ORGANISER_PIN")}

    def start(**settings):  # each of these must stop before it touches the database
        return subprocess.run(server, env={**plain, **settings}, capture_output=True, text=True, timeout=60)

    nothing_set = start()
    assert nothing_set.returncode != 0 and "SESSION_SECRET" in nothing_set.stderr
    only_one = start(SESSION_SECRET="s" * 40)
    assert only_one.returncode != 0 and "ORGANISER_PIN" in only_one.stderr
    too_short = start(SESSION_SECRET="s" * 40, ORGANISER_PIN="1234")
    assert too_short.returncode != 0 and "at least 8" in too_short.stderr
    weak_secret = start(SESSION_SECRET="s" * 10, ORGANISER_PIN="p" * 12)
    assert weak_secret.returncode != 0 and "at least 32" in weak_secret.stderr


def test_hindi_names_that_differ_only_in_their_vowel_signs_are_different_people(call, world):
    assert call("POST", "/volunteers", {"name": "कबीर", "pin": "4821"})[0] == 200
    status, other = call("POST", "/volunteers", {"name": "कुबेर", "pin": "9173"})
    assert status == 200 and other["account_id"] != "vol-कबीर"
    assert call("POST", "/login", {"name": "कुबेर", "pin": "4821"})[0] == 401, "one cannot sign in as the other"
    assert call("POST", "/login", {"name": " कबीर ", "pin": "4821"})[0] == 200
    assert call("POST", "/volunteers", {"name": "कबीर", "pin": "0000"})[1]["error"] == "NAME_TAKEN"

    assert call("POST", "/shelters", {"name": "रीता सदन", "area": "Chowk", "pin": "4821"})[0] == 200
    assert call("POST", "/shelters", {"name": "रीतू सदन", "area": "Chowk", "pin": "4821"})[0] == 200
    # Marks with no letter to belong to are not a name.
    assert call("POST", "/volunteers", {"name": "\u0301\u0301\u0301\u0301", "pin": "4821"})[0] == 400


@pytest.mark.parametrize("path, body", [
    ("/login", {"name": "Volunteer 1", "pin": "\ud800\ud800\ud800\ud800"}),
    ("/login", {"name": "\ud800\ud800\ud800", "pin": "7391"}),
    ("/login", {"account_id": "\udfff", "pin": "7391"}),
    ("/volunteers", {"name": "Half A Pair \ud83e", "pin": "4821"}),
    ("/shelters", {"name": "Half A Pair \ud83e", "area": "Chowk", "pin": "4821"}),
])
def test_text_that_cannot_be_stored_is_refused_and_breaks_nothing(call, world, path, body):
    status, answer = call("POST", path, body)
    assert status in (400, 401) and answer["error"] in ("BAD_REQUEST", "WRONG_PIN")
