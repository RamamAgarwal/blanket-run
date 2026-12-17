"""All reads and writes for Blanket Run.

Everything lives in one DynamoDB table. Every change to stock is one
TransactWriteItems call, so it happens completely or not at all.

The shape of every change is the same (see `_change`):

    1. read the current records
    2. refuse with a clear reason if the change makes no sense
    3. write, with conditions that repeat the checks from step 2
    4. if DynamoDB cancels the write, go back to step 1

Step 4 is what keeps messages honest. A cancelled write can mean "someone took
this bundle" or only "someone else touched the same shelter a moment ago". We
never guess which from the error. We read again, and either refuse for a real
reason or try again.
"""

import hashlib
import json
import math
import random
import re
import time
import uuid
from decimal import Decimal

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from catalogue import BUNDLE_SIZE, MAX_DONATION, describe, is_known, kind_name

_to_dynamo = TypeSerializer().serialize
_from_dynamo = TypeDeserializer().deserialize

RETRYABLE = {
    "None",
    "ConditionalCheckFailed",
    "TransactionConflict",
    "ThrottlingError",
    "ProvisionedThroughputExceeded",
}
RETRY_FOR_SECONDS = 8
REQUEST_MEMORY_SECONDS = 24 * 60 * 60
ON_THE_ROAD = ("claimed", "picked_up")
TAG_LETTERS = "ACDEFHJKLMNPQRTUVWXY3479"  # no look-alikes such as O/0 or I/1


class Refused(Exception):
    """The request was understood and turned down. Nothing was changed."""

    def __init__(self, code, message, status=409, **details):
        super().__init__(message)
        self.code, self.message, self.status, self.details = code, message, status, details


def need_key(shelter_id, item, size):
    return f"{shelter_id}#{item}#{size}"


def distance_km(a, b):
    """Straight-line distance between two records that have lat and lng."""
    lat1, lng1, lat2, lng2 = (math.radians(float(v)) for v in (a["lat"], a["lng"], b["lat"], b["lng"]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return round(6371 * 2 * math.asin(math.sqrt(h)), 1)


def flagged_runs(needs, runs):
    """Work out which runs are no longer wanted, as {run_id: how many too many}.

    When "still needed" is below zero, too much is on the way. The newest runs
    are flagged first, until the excess is covered. This is worked out from the
    records each time and not stored, so a flag can never be out of date.
    """
    flags = {}
    for need in needs:
        excess = -need["still_needed"]
        if excess <= 0:
            continue
        heading_there = [r for r in runs if r["status"] in ON_THE_ROAD and r["need"] == need["sk"]]
        heading_there.sort(key=lambda r: (r["promised_at"], r["sk"]), reverse=True)
        for run in heading_there:
            if excess <= 0:
                break
            flags[run["sk"]] = min(excess, run["quantity"])
            excess -= run["quantity"]
    return flags


def stock_sum(donations, bundles):
    """The rule on the board: donated = in stock + on the road + delivered.

    The two sides come from different records. Donations are written once and
    never edited; bundles change with every action. So the sum is a real check.
    """
    by_status = {"available": 0, "claimed": 0, "picked_up": 0, "delivered": 0}
    for bundle in bundles:
        by_status[bundle["status"]] += bundle["quantity"]
    donated = sum(d["quantity"] for d in donations)
    in_stock, delivered = by_status["available"], by_status["delivered"]
    on_the_road = by_status["claimed"] + by_status["picked_up"]
    return {
        "donated": donated,
        "in_stock": in_stock,
        "on_the_road": on_the_road,
        "delivered": delivered,
        "holds": donated == in_stock + on_the_road + delivered,
    }


class Store:
    def __init__(self, client, table, claim_minutes=45, clock=time.time):
        self.client = client
        self.table = table
        self.claim_minutes = claim_minutes
        self.clock = clock
        self.before_write = lambda: None  # the tests use this to line up races

    # ---------------------------------------------------------------- reading

    def _get(self, pk, sk):
        found = self.client.get_item(
            TableName=self.table, Key={"pk": {"S": pk}, "sk": {"S": sk}}, ConsistentRead=True
        ).get("Item")
        return _plain(found) if found else None

    def _list(self, pk, newest_first=False, limit=None):
        query = {
            "TableName": self.table,
            "KeyConditionExpression": "pk = :pk",
            "ExpressionAttributeValues": {":pk": {"S": pk}},
            "ConsistentRead": True,
            "ScanIndexForward": not newest_first,
        }
        if limit:
            query["Limit"] = limit
        rows = []
        while True:
            page = self.client.query(**query)
            rows += [_plain(row) for row in page["Items"]]
            if "LastEvaluatedKey" not in page or (limit and len(rows) >= limit):
                return rows[:limit]
            query["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def _must_get(self, pk, sk, what):
        found = self._get(pk, sk) if isinstance(sk, str) and sk else None
        if not found:
            raise Refused("NOT_FOUND", f"That {what} could not be found.", 404)
        return found

    def board(self):
        """Everything the screens need, in one answer."""
        self._release_expired()
        # A board is several reads. An action landing between them can make the sum
        # look wrong for an instant, so look again before reporting a mismatch. A
        # real mismatch is still there on the third look, and the board shows it.
        for _ in range(3):
            donations, bundles = self._list("DONATION"), self._list("BUNDLE")
            totals = stock_sum(donations, bundles)
            if totals["holds"]:
                break
        points, shelters = self._list("POINT"), self._list("SHELTER")
        needs, runs = self._list("NEED"), self._list("RUN")
        flags = flagged_runs(needs, runs)
        active = [r for r in runs if r["status"] in ON_THE_ROAD]
        for run in active:
            if run["sk"] in flags:
                run["flag"] = {
                    "too_many": flags[run["sk"]],
                    "offer": self._nearest_shelter_needing(run, needs, shelters),
                }
        return {
            "now": self.clock(),
            "claim_minutes": self.claim_minutes,
            "bundle_size": BUNDLE_SIZE,
            "max_donation": MAX_DONATION,
            "totals": totals,
            "points": points,
            "shelters": shelters,
            "volunteers": sorted(self._list("VOLUNTEER"), key=lambda v: v["name"]),
            "needs": needs,
            "bundles": [b for b in bundles if b["status"] != "delivered"],
            "runs": sorted(active, key=lambda r: r["promised_at"], reverse=True),
            "events": self._list("EVENT", newest_first=True, limit=25),
        }

    @staticmethod
    def _nearest_shelter_needing(run, needs, shelters):
        places = {s["sk"]: s for s in shelters}
        here = places[run["shelter_id"]]
        options = [
            {
                "shelter_id": n["shelter_id"],
                "shelter_name": places[n["shelter_id"]]["name"],
                "area": places[n["shelter_id"]]["area"],
                "still_needed": n["still_needed"],
                "km": distance_km(here, places[n["shelter_id"]]),
            }
            for n in needs
            if n["shelter_id"] != run["shelter_id"]
            and (n["item"], n["size"]) == (run["item"], run["size"])
            and n["still_needed"] >= run["quantity"]
        ]
        return min(options, key=lambda o: o["km"], default=None)

    def _next_best(self, bundle, shelter_id):
        """Another bundle for someone who just missed one.

        Prefer the same thing for the same shelter, then anything else that shelter
        needs, then any bundle that any shelter needs. Among those, prefer the same
        number of items, then the nearest pickup.
        """
        points = {p["sk"]: p for p in self._list("POINT")}
        shelters = {s["sk"]: s for s in self._list("SHELTER")}
        here = points[bundle["point_id"]]
        needs = self._list("NEED")
        best = None
        for other in self._list("BUNDLE"):
            if other["status"] != "available" or other["sk"] == bundle["sk"]:
                continue
            for need in needs:
                if (need["item"], need["size"]) != (other["item"], other["size"]):
                    continue
                if need["still_needed"] < other["quantity"]:
                    continue
                same_shelter = need["shelter_id"] == shelter_id
                same_kind = (other["item"], other["size"]) == (bundle["item"], bundle["size"])
                km = distance_km(here, points[other["point_id"]])
                size_gap = abs(other["quantity"] - bundle["quantity"])
                rank = (not same_shelter, not same_kind, size_gap, km, other["sk"], need["sk"])
                if best is None or rank < best[0]:
                    best = (rank, other, need)
        if not best:
            return None
        _, other, need = best
        return {
            "bundle_id": other["sk"],
            "label": describe(other["quantity"], other["item"], other["size"]),
            "point_name": points[other["point_id"]]["name"],
            "shelter_id": need["shelter_id"],
            "shelter_name": shelters[need["shelter_id"]]["name"],
        }

    # ---------------------------------------------------------------- writing

    def _change(self, action, request_id, details, attempt):
        """Run one change safely. See the note at the top of this file.

        `attempt` reads, checks, and returns (writes, result), or None if it
        tidied something up and wants to start again.
        """
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 80:
            raise Refused("BAD_REQUEST", "Each action needs a request_id of 8 to 80 characters.", 400)
        fingerprint = hashlib.sha256(json.dumps([action, details], sort_keys=True).encode()).hexdigest()
        give_up_at = time.monotonic() + RETRY_FOR_SECONDS
        tries = 0
        while time.monotonic() < give_up_at:
            # A repeat of a tap that already worked gets the first answer again.
            earlier = self._get("REQUEST#" + request_id, "REQUEST")
            if earlier:
                if earlier["fingerprint"] != fingerprint:
                    raise Refused("BAD_REQUEST", "That request_id was already used for something else.", 400)
                return {**json.loads(earlier["result"]), "repeat": True}

            planned = attempt()
            if planned:
                writes, result = planned
                remember = self._put(
                    {
                        "pk": "REQUEST#" + request_id,
                        "sk": "REQUEST",
                        "fingerprint": fingerprint,
                        "result": json.dumps(result),
                        "ttl": int(time.time()) + REQUEST_MEMORY_SECONDS,
                    }
                )
                self.before_write()
                if self._write(writes + [remember]):
                    return result
            # Wait a random moment, longer each time, so that people who collided
            # do not all come back at the same instant.
            tries += 1
            time.sleep(random.uniform(0, min(0.5, 0.02 * 2**tries)))
        raise Refused("BUSY", "The board is very busy. Nothing was changed. Please try again.", 503)

    def _write(self, writes):
        """All or nothing. False means DynamoDB cancelled it and nothing changed."""
        try:
            self.client.transact_write_items(TransactItems=writes)
            return True
        except ClientError as error:
            if error.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            reasons = {r.get("Code", "None") for r in error.response.get("CancellationReasons", [])}
            if not reasons <= RETRYABLE:
                raise
            return False

    def _put(self, record):
        """Create a record that must not exist yet."""
        return {
            "Put": {
                "TableName": self.table,
                "Item": {k: _to_dynamo(v) for k, v in record.items()},
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        }

    def _update(self, pk, sk, change, only_if, **values):
        names = set(re.findall(r"#(\w+)", change + " " + only_if))
        return {
            "Update": {
                "TableName": self.table,
                "Key": {"pk": {"S": pk}, "sk": {"S": sk}},
                "UpdateExpression": change,
                "ConditionExpression": only_if,
                "ExpressionAttributeNames": {"#" + n: n for n in names},
                "ExpressionAttributeValues": {":" + k: _to_dynamo(v) for k, v in values.items()},
            }
        }

    def _event(self, kind, who, text):
        now = self.clock()
        return self._put(
            {
                "pk": "EVENT",
                "sk": f"{int(now * 1000):014d}#{uuid.uuid4().hex[:8]}",
                "kind": kind,
                "who": who,
                "text": text,
                "at": int(now),
            }
        )

    @staticmethod
    def _new_bundle(point_id, item, size, quantity):
        # If this tag is already in use the write is cancelled and tried again with
        # a new one.
        return {
            "pk": "BUNDLE",
            "sk": "".join(random.choices(TAG_LETTERS, k=4)),
            "point_id": point_id,
            "item": item,
            "size": size,
            "quantity": quantity,
            "status": "available",
        }

    # ----------------------------------------------------------------- claims

    def claim(self, volunteer_id, bundle_id, shelter_id, request_id):
        """Reserve a bundle for one volunteer and one shelter.

        Three things happen together or not at all: the bundle becomes claimed, the
        shelter's "still needed" count goes down, and the run is created.
        """
        volunteer = self._must_get("VOLUNTEER", volunteer_id, "volunteer")
        shelter = self._must_get("SHELTER", shelter_id, "shelter")

        def attempt():
            bundle = self._must_get("BUNDLE", bundle_id, "bundle")
            label = describe(bundle["quantity"], bundle["item"], bundle["size"])
            if bundle["status"] in ON_THE_ROAD:
                holder = self._get("RUN", bundle["run_id"])
                if self._has_expired(holder):
                    self._release(holder)
                    return None
                raise Refused(
                    "ALREADY_CLAIMED",
                    f"{holder['volunteer_name']} claimed this bundle first.",
                    claimed_by=holder["volunteer_name"],
                    next_best=self._next_best(bundle, shelter_id),
                )
            if bundle["status"] == "delivered":
                raise Refused(
                    "ALREADY_DELIVERED",
                    "This bundle has already been delivered.",
                    next_best=self._next_best(bundle, shelter_id),
                )
            key = need_key(shelter_id, bundle["item"], bundle["size"])
            need = self._get("NEED", key)
            still_needed = max(0, need["still_needed"]) if need else 0
            if still_needed < bundle["quantity"]:
                if self._release_expired(key):
                    return None
                raise Refused(
                    "NOT_NEEDED",
                    f"{shelter['name']} needs only {still_needed} more of these, "
                    f"and this bundle has {bundle['quantity']}.",
                    still_needed=still_needed,
                    next_best=self._next_best(bundle, shelter_id),
                )

            now = self.clock()
            point = self._get("POINT", bundle["point_id"])
            run_id = "run-" + uuid.uuid4().hex[:12]
            writes = [
                self._update(
                    "BUNDLE", bundle_id,
                    "SET #status = :claimed, #run_id = :run",
                    "#status = :available",
                    claimed="claimed", available="available", run=run_id,
                ),
                self._update(
                    "NEED", key,
                    "SET #still_needed = #still_needed - :quantity",
                    "#still_needed >= :quantity",
                    quantity=bundle["quantity"],
                ),
                self._put(
                    {
                        "pk": "RUN",
                        "sk": run_id,
                        "volunteer_id": volunteer_id,
                        "volunteer_name": volunteer["name"],
                        "bundle_id": bundle_id,
                        "point_id": bundle["point_id"],
                        "shelter_id": shelter_id,
                        "need": key,
                        "item": bundle["item"],
                        "size": bundle["size"],
                        "quantity": bundle["quantity"],
                        "status": "claimed",
                        "version": 1,
                        "promised_at": int(now * 1000),
                        "expires_at": int(now) + self.claim_minutes * 60,
                    }
                ),
                self._event(
                    "claimed", volunteer["name"],
                    f"claimed {label} at {point['name']} for {shelter['name']}",
                ),
            ]
            return writes, {"run_id": run_id, "message": f"{label} reserved for you."}

        details = {"volunteer": volunteer_id, "bundle": bundle_id, "shelter": shelter_id}
        return self._change("claim", request_id, details, attempt)

    def _has_expired(self, run):
        return run["status"] == "claimed" and run["expires_at"] <= self.clock()

    def _release_expired(self, need=None):
        """Free claims that were never picked up. True if any were found.

        DynamoDB's own expiry can take days, so this runs whenever somebody reads the
        board or is short of something.
        """
        late = [r for r in self._list("RUN") if self._has_expired(r) and need in (None, r["need"])]
        for run in late:
            self._release(run)
        return bool(late)

    def _release(self, run):
        # If this is cancelled, someone else released the claim a moment earlier. Fine.
        label = describe(run["quantity"], run["item"], run["size"])
        text = f"did not pick up {label} in time, so the bundle is free again"
        self._write(self._back_to_stock(run, "expired") + [self._event("expired", run["volunteer_name"], text)])

    def _back_to_stock(self, run, outcome):
        return [
            self._update(
                "RUN", run["sk"],
                "SET #status = :outcome, #version = #version + :one",
                "#version = :version AND #status = :status",
                outcome=outcome, one=1, version=run["version"], status=run["status"],
            ),
            self._update(
                "BUNDLE", run["bundle_id"],
                "SET #status = :available REMOVE #run_id",
                "#run_id = :run AND #status = :status",
                available="available", run=run["sk"], status=run["status"],
            ),
            self._update(
                "NEED", run["need"],
                "SET #still_needed = #still_needed + :quantity",
                "attribute_exists(#still_needed)",
                quantity=run["quantity"],
            ),
        ]

    # ------------------------------------------------------------------- runs

    def _my_run(self, run_id, volunteer_id, version, allowed):
        """Read a run and check that this volunteer may act on it right now."""
        run = self._must_get("RUN", run_id, "run")
        if run["volunteer_id"] != volunteer_id:
            raise Refused("NOT_YOURS", f"This run belongs to {run['volunteer_name']}.", 403)
        if run["status"] == "expired" or self._has_expired(run):
            raise Refused(
                "CLAIM_EXPIRED",
                f"This claim ran out because it was not picked up within {self.claim_minutes} minutes. "
                "The bundle is back in stock.",
            )
        if run["version"] != version or run["status"] not in allowed:
            raise Refused(
                "RUN_CHANGED",
                "This run changed after your screen loaded. Check it again before you act.",
                run_status=run["status"],
                version=run["version"],
            )
        return run

    def pick_up(self, run_id, volunteer_id, version, request_id):
        def attempt():
            run = self._my_run(run_id, volunteer_id, version, ("claimed",))
            point = self._get("POINT", run["point_id"])
            label = describe(run["quantity"], run["item"], run["size"])
            writes = [
                self._update(
                    "RUN", run_id,
                    "SET #status = :picked_up, #version = #version + :one REMOVE #expires_at",
                    "#version = :version AND #status = :claimed AND #expires_at > :now",
                    picked_up="picked_up", claimed="claimed", one=1,
                    version=run["version"], now=int(self.clock()),
                ),
                self._update(
                    "BUNDLE", run["bundle_id"],
                    "SET #status = :picked_up",
                    "#run_id = :run AND #status = :claimed",
                    picked_up="picked_up", claimed="claimed", run=run_id,
                ),
                self._event("picked_up", run["volunteer_name"], f"picked up {label} from {point['name']}"),
            ]
            return writes, {"run_id": run_id, "message": "Picked up. Ride safely."}

        details = {"run": run_id, "volunteer": volunteer_id, "version": version}
        return self._change("pick_up", request_id, details, attempt)

    def cancel(self, run_id, volunteer_id, version, request_id):
        """Give a bundle back, before or after picking it up."""

        def attempt():
            run = self._my_run(run_id, volunteer_id, version, ON_THE_ROAD)
            point = self._get("POINT", run["point_id"])
            label = describe(run["quantity"], run["item"], run["size"])
            did = "brought back" if run["status"] == "picked_up" else "gave up the claim on"
            writes = self._back_to_stock(run, "cancelled")
            writes.append(self._event("cancelled", run["volunteer_name"], f"{did} {label} at {point['name']}"))
            return writes, {"run_id": run_id, "message": f"{label} back in stock at {point['name']}."}

        details = {"run": run_id, "volunteer": volunteer_id, "version": version}
        return self._change("cancel", request_id, details, attempt)

    def deliver(self, run_id, volunteer_id, version, quantity, request_id):
        """Hand over some or all of a bundle. Leftovers become a new bundle in stock."""

        def attempt():
            run = self._my_run(run_id, volunteer_id, version, ("picked_up",))
            if not _is_whole(quantity) or not 1 <= quantity <= run["quantity"]:
                raise Refused(
                    "BAD_REQUEST",
                    f"You are carrying {run['quantity']}, so enter a number from 1 to {run['quantity']}.",
                    400,
                )
            left = run["quantity"] - quantity
            point = self._get("POINT", run["point_id"])
            shelter = self._get("SHELTER", run["shelter_id"])
            label = describe(quantity, run["item"], run["size"])
            text = f"delivered {label} to {shelter['name']}"
            message = f"Thank you. {label} handed to {shelter['name']}."
            writes = [
                self._update(
                    "RUN", run_id,
                    "SET #status = :delivered, #version = #version + :one, #delivered_quantity = :quantity",
                    "#version = :version AND #status = :picked_up",
                    delivered="delivered", picked_up="picked_up", one=1,
                    version=run["version"], quantity=quantity,
                ),
                self._update(
                    "BUNDLE", run["bundle_id"],
                    "SET #status = :delivered, #quantity = :quantity",
                    "#run_id = :run AND #status = :picked_up",
                    delivered="delivered", picked_up="picked_up", run=run_id, quantity=quantity,
                ),
                # The whole bundle was promised. What was not handed over is needed again.
                self._update(
                    "NEED", run["need"],
                    "SET #delivered = #delivered + :quantity, #still_needed = #still_needed + :left",
                    "attribute_exists(#still_needed)",
                    quantity=quantity, left=left,
                ),
            ]
            if left:
                writes.append(self._put(self._new_bundle(run["point_id"], run["item"], run["size"], left)))
                text += f" and is taking {left} left over back to {point['name']}"
                message += f" Please take the {left} left over back to {point['name']}."
            writes.append(self._event("delivered", run["volunteer_name"], text))
            return writes, {"run_id": run_id, "left_over": left, "message": message}

        details = {"run": run_id, "volunteer": volunteer_id, "version": version, "quantity": quantity}
        return self._change("deliver", request_id, details, attempt)

    def reroute(self, run_id, volunteer_id, version, shelter_id, request_id):
        """Move a flagged run's promise from one shelter to another."""
        to = self._must_get("SHELTER", shelter_id, "shelter")

        def attempt():
            run = self._my_run(run_id, volunteer_id, version, ON_THE_ROAD)
            needs = self._list("NEED")
            if run["shelter_id"] == shelter_id or run_id not in flagged_runs(needs, self._list("RUN")):
                raise Refused(
                    "REROUTE_NOT_NEEDED",
                    "The shelter you were heading to needs your bundle after all. Carry on as planned.",
                )
            key = need_key(shelter_id, run["item"], run["size"])
            target = next((n for n in needs if n["sk"] == key), None)
            if not target or target["still_needed"] < run["quantity"]:
                if self._release_expired(key):
                    return None
                raise Refused("NOT_NEEDED", f"{to['name']} no longer needs this many. Check the new suggestion.")
            old = self._get("SHELTER", run["shelter_id"])
            label = describe(run["quantity"], run["item"], run["size"])
            writes = [
                self._update(
                    "RUN", run_id,
                    "SET #shelter_id = :shelter, #need = :need, #promised_at = :now, #version = #version + :one",
                    "#version = :version AND #status = :status",
                    shelter=shelter_id, need=key, now=int(self.clock() * 1000), one=1,
                    version=run["version"], status=run["status"],
                ),
                # Only while there is still too much heading to the old shelter.
                self._update(
                    "NEED", run["need"],
                    "SET #still_needed = #still_needed + :quantity",
                    "#still_needed < :zero",
                    quantity=run["quantity"], zero=0,
                ),
                self._update(
                    "NEED", key,
                    "SET #still_needed = #still_needed - :quantity",
                    "#still_needed >= :quantity",
                    quantity=run["quantity"],
                ),
                self._event(
                    "rerouted", run["volunteer_name"],
                    f"is now taking {label} to {to['name']}, not {old['name']}",
                ),
            ]
            return writes, {"run_id": run_id, "message": f"New destination: {to['name']}, {to['area']}."}

        details = {"run": run_id, "volunteer": volunteer_id, "version": version, "shelter": shelter_id}
        return self._change("reroute", request_id, details, attempt)

    # -------------------------------------------------- shelters and donations

    def set_need(self, shelter_id, item, size, needed, request_id):
        """Set the total a shelter wants, counting what it has already received."""
        shelter = self._must_get("SHELTER", shelter_id, "shelter")
        _check_kind(item, size)
        if not _is_whole(needed) or not 0 <= needed <= 1000:
            raise Refused("BAD_REQUEST", "Enter a whole number from 0 to 1000.", 400)
        key = need_key(shelter_id, item, size)

        def attempt():
            need = self._get("NEED", key)
            now = int(self.clock())
            if not need:
                record = {
                    "pk": "NEED", "sk": key, "shelter_id": shelter_id, "item": item, "size": size,
                    "needed": needed, "delivered": 0, "still_needed": needed, "changed_at": now,
                }
                event = self._event("need", shelter["name"], f"asked for {describe(needed, item, size)}")
                return [self._put(record), event], {"message": "Saved."}
            if needed < need["delivered"]:
                raise Refused(
                    "BELOW_DELIVERED",
                    f"{need['delivered']} have already been delivered, so the total cannot be lower than that.",
                    delivered=need["delivered"],
                )
            difference = needed - need["needed"]
            text = f"changed its request for {kind_name(item, size)} from {need['needed']} to {needed}"
            if need["still_needed"] + difference < 0:
                text += f", so {-need['still_needed'] - difference} too many are on the way"
            writes = [
                self._update(
                    "NEED", key,
                    "SET #needed = :needed, #previous_needed = :before, #changed_at = :now, "
                    "#still_needed = #still_needed + :difference",
                    "#needed = :before AND #delivered <= :needed",
                    needed=needed, before=need["needed"], now=now, difference=difference,
                ),
                self._event("need", shelter["name"], text),
            ]
            return writes, {"message": "Saved."}

        details = {"shelter": shelter_id, "item": item, "size": size, "needed": needed}
        result = self._change("set_need", request_id, details, attempt)
        runs = self._list("RUN")
        flags = flagged_runs([self._get("NEED", key)], runs)
        flagged = [{"run_id": r["sk"], "volunteer_name": r["volunteer_name"]} for r in runs if r["sk"] in flags]
        return {**result, "flagged": flagged}

    def donate(self, point_id, item, size, quantity, request_id):
        """Add a donation and split it into bundles one person can carry."""
        point = self._must_get("POINT", point_id, "collection point")
        _check_kind(item, size)
        if not _is_whole(quantity) or not 1 <= quantity <= MAX_DONATION:
            raise Refused("BAD_REQUEST", f"Enter a whole number from 1 to {MAX_DONATION}.", 400)
        sizes = [BUNDLE_SIZE] * (quantity // BUNDLE_SIZE)
        if quantity % BUNDLE_SIZE:
            sizes.append(quantity % BUNDLE_SIZE)

        def attempt():
            bundles = {}
            while len(bundles) < len(sizes):
                bundle = self._new_bundle(point_id, item, size, sizes[len(bundles)])
                bundles.setdefault(bundle["sk"], bundle)
            donation = {
                "pk": "DONATION", "sk": "don-" + uuid.uuid4().hex[:12], "point_id": point_id,
                "item": item, "size": size, "quantity": quantity, "at": int(self.clock()),
            }
            label = describe(quantity, item, size)
            writes = [self._put(donation)] + [self._put(b) for b in bundles.values()]
            writes.append(self._event("donated", point["name"], f"received {label}"))
            packs = "1 bundle" if len(sizes) == 1 else f"{len(sizes)} bundles"
            return writes, {"bundle_ids": list(bundles), "message": f"{label} added as {packs}."}

        details = {"point": point_id, "item": item, "size": size, "quantity": quantity}
        return self._change("donate", request_id, details, attempt)

    # -------------------------------------------------------------- demo data

    def clear(self):
        """Delete every record. Only the demo reset and the tests call this."""
        scan = {"TableName": self.table, "ProjectionExpression": "pk, sk", "ConsistentRead": True}
        while True:
            page = self.client.scan(**scan)
            for row in page["Items"]:
                self.client.delete_item(TableName=self.table, Key=row)
            if "LastEvaluatedKey" not in page:
                return
            scan["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def add_place(self, kind, place_id, **fields):
        """Add a collection point, shelter or volunteer."""
        record = {"pk": kind, "sk": place_id, **fields}
        self.client.put_item(TableName=self.table, Item={k: _to_dynamo(v) for k, v in record.items()})


def _plain(row):
    """DynamoDB returns every number as Decimal. All of ours are whole numbers."""
    record = {k: _from_dynamo(v) for k, v in row.items()}
    return {k: int(v) if isinstance(v, Decimal) else v for k, v in record.items()}


def _is_whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _check_kind(item, size):
    if not (isinstance(item, str) and isinstance(size, str) and is_known(item, size)):
        raise Refused("BAD_REQUEST", "Choose an item and size from the list.", 400)
