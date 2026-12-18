"""Look up driving distances between the collection points and shelters.

    python local/roads.py

It asks the public OSRM server once, for every pair of places in the sample data,
and saves the answers in backend/roads.json. The app then reads that file, so it
never needs the internet for distances. Run this again if the places change.

Only place IDs and positions are sent. The distances come from OpenStreetMap data,
(c) OpenStreetMap contributors, under the Open Database Licence.
"""

import datetime
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

import demo_data  # noqa: E402

SERVER = "https://router.project-osrm.org"
SOURCE = (
    "Driving distances from the OSRM demo server (router.project-osrm.org), worked out from "
    "OpenStreetMap data. (c) OpenStreetMap contributors, Open Database Licence."
)


def driving_km(places):
    """{"from|to": km} for every ordered pair. places: [(id, lat, lng)]. One request."""
    where = ";".join(f"{lng},{lat}" for _, lat, lng in places)
    request = urllib.request.Request(
        f"{SERVER}/table/v1/driving/{where}?annotations=distance",
        headers={"User-Agent": "blanket-drive-distance-script"},
    )
    with urllib.request.urlopen(request, timeout=30) as answer:
        table = json.load(answer)
    if table.get("code") != "Ok":
        raise RuntimeError(f"The routing server said: {table.get('code')} {table.get('message', '')}")
    km = {}
    for a, row in zip(places, table["distances"]):
        for b, metres in zip(places, row):
            if a is not b and metres is not None:
                km[f"{a[0]}|{b[0]}"] = round(metres / 1000, 1)
    return km


if __name__ == "__main__":
    sample = [(place_id, lat, lng) for place_id, _, _, lat, lng in demo_data.POINTS + demo_data.SHELTERS]
    try:
        km = driving_km(sample)
    except Exception as problem:
        sys.exit(f"Could not get road distances, so backend/roads.json was left as it is.\n{problem}")
    saved = {"source": SOURCE, "fetched": datetime.date.today().isoformat(), "km": dict(sorted(km.items()))}
    (ROOT / "backend" / "roads.json").write_text(json.dumps(saved, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"Saved {len(km)} road distances for {len(sample)} places in backend/roads.json.")
