"""Sample data: one cold December night in Lucknow.

Every organisation and person here is made up. The areas are real parts of the
city, and the positions are rough.
"""

import json
import uuid
from pathlib import Path

import auth

# Every sample person and place signs in with this PIN. The page shows it in demo mode.
PIN = "2026"
# A reset first signs everybody out, then waits this long for requests already under way.
SETTLE_SECONDS = 0.5

POINTS = [
    ("point-gomti", "Gomti Nagar Library Desk", "Gomti Nagar", "26.8500", "80.9990"),
    ("point-hazratganj", "Hazratganj Tea Stall Counter", "Hazratganj", "26.8505", "80.9460"),
    ("point-aliganj", "Aliganj Sector C Hall", "Aliganj", "26.8935", "80.9420"),
    ("point-alambagh", "Alambagh Cycle Shop", "Alambagh", "26.8140", "80.9020"),
]

SHELTERS = [
    ("shelter-charbagh", "Charbagh Night Shelter", "Charbagh", "26.8320", "80.9190"),
    ("shelter-aminabad", "Aminabad Raahat Ghar", "Aminabad", "26.8460", "80.9280"),
    ("shelter-chowk", "Chowk Family Shelter", "Chowk", "26.8680", "80.9040"),
    ("shelter-daliganj", "Daliganj Bridge Shelter", "Daliganj", "26.8720", "80.9330"),
    ("shelter-indira", "Indira Nagar Rain Basera", "Indira Nagar", "26.8870", "80.9950"),
]

VOLUNTEERS = ["Aarav", "Farhan", "Ishaan", "Kabir", "Meher", "Nandini", "Simran", "Zoya"]

DONATIONS = [
    ("point-hazratganj", "blanket", "single", 25),
    ("point-hazratganj", "jacket", "medium", 10),
    ("point-gomti", "blanket", "double", 15),
    ("point-gomti", "jacket", "child", 13),
    ("point-aliganj", "blanket", "single", 15),
    ("point-aliganj", "jacket", "large", 10),
    ("point-alambagh", "blanket", "single", 10),
    ("point-alambagh", "jacket", "child", 5),
]

NEEDS = [
    ("shelter-charbagh", "blanket", "single", 20),
    ("shelter-charbagh", "jacket", "medium", 10),
    ("shelter-aminabad", "blanket", "single", 15),
    ("shelter-aminabad", "jacket", "child", 10),
    ("shelter-chowk", "blanket", "double", 10),
    ("shelter-chowk", "jacket", "child", 10),
    ("shelter-daliganj", "blanket", "single", 15),
    ("shelter-daliganj", "jacket", "large", 10),
    ("shelter-indira", "blanket", "double", 5),
    ("shelter-indira", "jacket", "large", 5),
]


def volunteer_id(name):
    return "vol-" + name.lower()


def load(store):
    """Wipe the table and start the sample night again.

    Donations, needs and the first runs go through the same code as real use, so
    the stock sum is right from the first screen.
    """
    store.clear(settle=SETTLE_SECONDS)
    for place_id, name, area, lat, lng in POINTS:
        store.add_place("POINT", place_id, name=name, area=area, lat=lat, lng=lng)
    for place_id, name, area, lat, lng in SHELTERS:
        store.add_place("SHELTER", place_id, name=name, area=area, lat=lat, lng=lng)
    for name in VOLUNTEERS:
        store.add_place("VOLUNTEER", volunteer_id(name), name=name)
    # Driving distances between the sample places, looked up once by local/roads.py.
    store.set_roads(json.loads((Path(__file__).parent / "roads.json").read_text(encoding="utf-8"))["km"])

    def tap():
        return "sample-" + uuid.uuid4().hex

    for shelter, item, size, needed in NEEDS:
        store.set_need(shelter, item, size, needed, tap())
    bundles = {}
    for point, item, size, quantity in DONATIONS:
        bundles[point, item, size] = store.donate(point, item, size, quantity, tap())["bundle_ids"]

    # Two runs already happening, so the board is not empty when someone opens it.
    nandini, kabir = volunteer_id("Nandini"), volunteer_id("Kabir")
    done = store.claim(nandini, bundles["point-hazratganj", "blanket", "single"][0], "shelter-aminabad", tap())
    store.pick_up(done["run_id"], nandini, 1, tap())
    store.deliver(done["run_id"], nandini, 2, 5, tap())
    moving = store.claim(kabir, bundles["point-aliganj", "jacket", "large"][0], "shelter-daliganj", tap())
    store.pick_up(moving["run_id"], kabir, 1, tap())

    # The sign-ins come last. Until they exist nobody can sign in, so nobody can act on a
    # night that is only half loaded.
    salted = auth.hash_pin(PIN)  # worked out once and shared, so a reset stays quick
    for place_id, name, *_ in POINTS:
        store.set_pin(place_id, "point", name, salted=salted)
    for place_id, name, *_ in SHELTERS:
        store.set_pin(place_id, "shelter", name, salted=salted)
    for name in VOLUNTEERS:
        store.set_pin(volunteer_id(name), "volunteer", name, salted=salted)
