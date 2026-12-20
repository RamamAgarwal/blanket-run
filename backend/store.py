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

Records that are still in play (stock, runs on the road) are kept apart from
history. When a run ends or a bundle is delivered, its record moves to "RUN_DONE"
or "BUNDLE_DONE" in the same transaction. So the board reads only what is live,
and costs the same at midnight as it did at the start of the evening.
"""

import collections
import hashlib
import json
import math
import random
import re
import time
import unicodedata
import uuid
from decimal import Decimal

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

import auth
from catalogue import AREAS, BUNDLE_SIZE, MAX_DONATION, describe, is_known, kind_name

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
# A run is "returning" while a volunteer still holds leftovers from a delivery.
CARRYING = ON_THE_ROAD + ("returning",)
TAG_LETTERS = "ACDEFHJKLMNPQRTUVWXY3479"  # no look-alikes such as O/0 or I/1
ORGANISER = "organiser"
MAX_WRONG_PINS = 5
MAX_KEY_BYTES = 1024  # the longest sort key DynamoDB will take
# The two kinds of place that can sign up: {role: (record kind, start of its ID, what to call it)}
PLACES = {"shelter": ("SHELTER", "shelter-", "a shelter"), "point": ("POINT", "point-", "a collection point")}
LOCK_MINUTES = 5
RESET_KEY = {"pk": {"S": "RESET"}, "sk": {"S": "RESET"}}  # present while the sample night is being reloaded
RESET_SECONDS = 60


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


def road_or_line(roads, a, b):
    """(km from a to b, True if that is by road). A straight line if we have no road figure."""
    by_road = roads.get(f"{a['sk']}|{b['sk']}")
    return (by_road, True) if by_road is not None else (distance_km(a, b), False)


def can_be_a_key(text):
    """Could a record be kept under this ID? If not, there is nothing to look for,
    and asking DynamoDB anyway would be an error instead of "not found"."""
    try:
        return len(text.encode()) < MAX_KEY_BYTES
    except UnicodeEncodeError:
        return False  # not text that can be stored at all


def letters_of(name):
    """What is left of a name when case, spaces and punctuation are ignored.

    A mark that belongs to a letter is kept with it. In Hindi the vowel signs are such
    marks, and without them "कबीर" and "कुबेर" would be one name.
    """
    if not isinstance(name, str):
        return ""
    kept, after_a_letter = [], False
    for c in unicodedata.normalize("NFC", name.casefold()):
        after_a_letter = c.isalnum() or (after_a_letter and unicodedata.category(c).startswith("M"))
        if after_a_letter:
            kept.append(c)
    return "".join(kept)


def volunteer_account(name):
    """The account ID for a volunteer's name: "Zoya K." and "zoya k" are the same person."""
    letters = letters_of(name)
    return "vol-" + letters if letters else None


def flagged_runs(needs, runs):
    """Work out which runs are no longer wanted, as {run_id: how many too many}.

    When "still needed" is below zero, too much is on the way. Runs that have not
    been picked up are flagged first, then the newest, until the excess is covered:
    someone who has not set off is easier to redirect than someone already riding.
    This is worked out from the records each time and not stored, so a flag can
    never be out of date.
    """
    flags = {}
    for need in needs:
        excess = -need["still_needed"]
        if excess <= 0:
            continue
        heading_there = [r for r in runs if r["status"] in ON_THE_ROAD and r.get("need") == need["sk"]]
        heading_there.sort(key=lambda r: (r["status"] == "claimed", r["promised_at"], r["sk"]), reverse=True)
        for run in heading_there:
            if excess <= 0:
                break
            flags[run["sk"]] = min(excess, run["quantity"])
            excess -= run["quantity"]
    return flags


def stock_sum(donated, bundles, delivered):
    """The rule on the board: donated = in stock + on the road + delivered.

    The three parts come from different records: a running total of donations, the
    bundles that are live right now, and what each shelter has received. So the sum
    is a real check, and it never has to read history. `Store.recount` does the
    slow version, from every donation and every bundle there has ever been.
    """
    in_stock = sum(b["quantity"] for b in bundles if b["status"] == "available")
    on_the_road = sum(b["quantity"] for b in bundles if b["status"] in ON_THE_ROAD)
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
        self.cancelled = collections.Counter()  # why DynamoDB cancelled writes, for local/aws_check.py

    # ---------------------------------------------------------------- reading

    def _get(self, pk, sk):
        if not can_be_a_key(sk):
            return None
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

    def _find_run(self, run_id):
        """A run, whether it is still going or already history."""
        if not (isinstance(run_id, str) and run_id):
            return None
        return self._get("RUN", run_id) or self._get("RUN_DONE", run_id)

    def _delivered_bundle(self, bundle_id):
        """The newest delivered bundle that carried this tag, if there was one."""
        if not (isinstance(bundle_id, str) and bundle_id and can_be_a_key(bundle_id)):
            return None
        found = self.client.query(
            TableName=self.table,
            KeyConditionExpression="pk = :pk AND begins_with(sk, :tag)",
            ExpressionAttributeValues={":pk": {"S": "BUNDLE_DONE"}, ":tag": {"S": bundle_id + "#"}},
            ConsistentRead=True, ScanIndexForward=False, Limit=1,
        )["Items"]
        return _plain(found[0]) if found else None

    def _roads(self):
        """{"from|to": km by road} for the pairs of places that have been measured."""
        saved = self._get("ROADS", "ROADS")
        return json.loads(saved["km"]) if saved else {}

    def _donated(self):
        return (self._get("TOTALS", "TOTALS") or {"donated": 0})["donated"]

    def recount(self):
        """Add up every donation and every bundle there has ever been.

        This is the slow, thorough version of the sum on the board. It reads all of
        history, a page at a time, so it runs only when someone asks for it.
        """
        before = None
        for look in range(6):
            time.sleep(0.05 * look)
            donations = self._list("DONATION")
            live, done, needs = self._list("BUNDLE"), self._list("BUNDLE_DONE"), self._list("NEED")
            running_total = self._donated()
            donated = sum(d["quantity"] for d in donations)
            in_stock = sum(b["quantity"] for b in live if b["status"] == "available")
            on_the_road = sum(b["quantity"] for b in live if b["status"] in ON_THE_ROAD)
            delivered = sum(b["quantity"] for b in done)
            holds = (
                donated == in_stock + on_the_road + delivered
                and donated == running_total
                and delivered == sum(n["delivered"] for n in needs)
            )
            if holds:
                break
            # As on the board: these are several reads, and a delivery landing between two of
            # them is counted twice for an instant. A wrong sum is believed only when a second
            # count finds exactly the same records. If they keep moving, the answer is "busy".
            picture = (
                running_total,
                sorted((d["sk"], d["quantity"]) for d in donations),
                sorted((b["sk"], b["status"], b["quantity"]) for b in live),
                sorted((b["sk"], b["quantity"]) for b in done),
                sorted((n["sk"], n["delivered"]) for n in needs),
            )
            if picture == before:
                break
            before, holds = picture, None
        counted = f"{len(donations)} donations and {len(live) + len(done)} bundles"
        return {
            "donations": len(donations),
            "bundles": len(live) + len(done),
            "donated": donated,
            "in_stock": in_stock,
            "on_the_road": on_the_road,
            "delivered": delivered,
            "holds": holds,
            "message": (
                f"Recounted {counted} from the first record: {donated} donated = {in_stock} in stock "
                f"+ {on_the_road} on the road + {delivered} delivered."
                if holds
                else "The records kept changing while they were being counted, so there is no sum yet. "
                "Nothing is known to be wrong. Count again in a moment."
                if holds is None
                else f"Recounted {counted}, and they do not add up. Please tell the organisers."
            ),
        }

    def _count_stock(self):
        """(totals, bundles, needs) for the board.

        The count is several reads, and an action landing between two of them can
        make the sum look wrong for an instant. So a sum that does not add up is only
        believed when a second look finds exactly the same records: nothing moved, so
        that picture is a true one. totals["holds"] is then False. If the records keep
        moving, "holds" is None, which means "busy, look again", not "wrong".
        """
        before = None
        for look in range(6):
            time.sleep(0.03 * look)
            bundles, needs = self._list("BUNDLE"), self._list("NEED")
            totals = stock_sum(self._donated(), bundles, sum(n["delivered"] for n in needs))
            if totals["holds"]:
                break
            picture = (
                totals["donated"],
                sorted((b["sk"], b["status"], b["quantity"]) for b in bundles),
                sorted((n["sk"], n["delivered"]) for n in needs),
            )
            if picture == before:
                break
            before, totals["holds"] = picture, None
        return totals, bundles, needs

    def board(self):
        """Everything the screens need, in one answer."""
        self._release_expired()
        totals, bundles, needs = self._count_stock()
        points, shelters = self._list("POINT"), self._list("SHELTER")
        runs, roads = self._list("RUN"), self._roads()
        flags = flagged_runs(needs, runs)
        active = [r for r in runs if r["status"] in CARRYING]
        for run in active:
            if run["status"] == "returning":
                run["offer"] = self._offer(run, run["quantity"], needs, shelters, roads)
            elif run["sk"] in flags:
                spare = flags[run["sk"]]
                run["flag"] = {"too_many": spare, "offer": self._offer(run, spare, needs, shelters, roads)}
        return {
            "now": self.clock(),
            "claim_minutes": self.claim_minutes,
            "bundle_size": BUNDLE_SIZE,
            "max_donation": MAX_DONATION,
            "totals": totals,
            "points": points,
            "shelters": shelters,
            "roads": roads,
            "needs": needs,
            "bundles": bundles,
            "runs": sorted(active, key=lambda r: r["promised_at"], reverse=True),
            "events": self._list("EVENT", newest_first=True, limit=25),
        }

    @staticmethod
    def _offer(run, spare, needs, shelters, roads):
        """Where else could `spare` items from this run go?

        Best is a shelter that can take all of them, and the nearest of those. If none
        can, the shelter that takes the most. Whatever is not moved stays as it was.
        """
        places = {s["sk"]: s for s in shelters}
        last = run.get("shelter_id") or run.get("from_shelter_id")
        options = []
        for n in needs:
            if n["shelter_id"] == last or (n["item"], n["size"]) != (run["item"], run["size"]) or n["still_needed"] < 1:
                continue
            km, by_road = road_or_line(roads, places[last], places[n["shelter_id"]])
            options.append(
                {
                    "shelter_id": n["shelter_id"],
                    "shelter_name": places[n["shelter_id"]]["name"],
                    "area": places[n["shelter_id"]]["area"],
                    "still_needed": n["still_needed"],
                    "quantity": min(spare, n["still_needed"]),
                    "km": km,
                    "by_road": by_road,
                }
            )
        return min(options, key=lambda o: (-o["quantity"], o["km"], o["shelter_id"]), default=None)

    def _next_best(self, bundle, shelter_id, wanted):
        """Another bundle for someone who could not have the one they asked for.

        Prefer the same thing for the same shelter, then anything else that shelter
        needs, then any bundle that any shelter needs. Among those, prefer the number
        of items they wanted, then the nearest pickup. If a shelter needs fewer than a
        bundle holds, the offer is for part of the bundle.
        """
        points = {p["sk"]: p for p in self._list("POINT")}
        shelters = {s["sk"]: s for s in self._list("SHELTER")}
        here = points[bundle["point_id"]]
        needs, roads = self._list("NEED"), self._roads()
        best = None
        for other in self._list("BUNDLE"):
            if other["status"] != "available":
                continue
            for need in needs:
                if (need["item"], need["size"]) != (other["item"], other["size"]):
                    continue
                taking = min(other["quantity"], need["still_needed"])
                if taking < 1:
                    continue
                same_shelter = need["shelter_id"] == shelter_id
                same_kind = (other["item"], other["size"]) == (bundle["item"], bundle["size"])
                km = road_or_line(roads, here, points[other["point_id"]])[0]
                rank = (not same_shelter, not same_kind, abs(taking - wanted), km, other["sk"], need["sk"])
                if best is None or rank < best[0]:
                    best = (rank, other, need, taking)
        if not best:
            return None
        _, other, need, taking = best
        return {
            "bundle_id": other["sk"],
            "quantity": taking,
            "of": other["quantity"],
            "label": describe(taking, other["item"], other["size"]),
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
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 80 or not can_be_a_key(request_id):
            raise Refused("BAD_REQUEST", "Each action needs a request_id of 8 to 80 characters.", 400)
        fingerprint = hashlib.sha256(json.dumps([action, details], sort_keys=True).encode()).hexdigest()
        give_up_at = time.monotonic() + RETRY_FOR_SECONDS
        tries = 0

        def first_answer():
            """What this same tap was told when it worked before, or None if it has not."""
            earlier = self._get("REQUEST#" + request_id, "REQUEST")
            if not earlier:
                return None
            if earlier["fingerprint"] != fingerprint:
                raise Refused("BAD_REQUEST", "That request_id was already used for something else.", 400)
            return {**json.loads(earlier["result"]), "repeat": True}

        while time.monotonic() < give_up_at:
            # A repeat of a tap that already worked gets the first answer again.
            repeat = first_answer()
            if repeat:
                return repeat

            try:
                planned = attempt()
            except Refused:
                # Two copies of one tap can arrive together. If the other copy finished between
                # our look above and this refusal, then what we were refused for is its own
                # work: the run "changed" because this very tap changed it. Say what it was told.
                repeat = first_answer()
                if repeat:
                    return repeat
                raise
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
            self.cancelled.update(reasons - {"None"})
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

    def _delete(self, pk, sk, only_if, **values):
        return {
            "Delete": {
                "TableName": self.table,
                "Key": {"pk": {"S": pk}, "sk": {"S": sk}},
                "ConditionExpression": only_if,
                "ExpressionAttributeNames": {"#" + n: n for n in set(re.findall(r"#(\w+)", only_if))},
                "ExpressionAttributeValues": {":" + k: _to_dynamo(v) for k, v in values.items()},
            }
        }

    def _finish(self, run, outcome, **more):
        """The writes that end a run: it leaves the live list and is kept as history."""
        done = {**run, "pk": "RUN_DONE", "status": outcome, "version": run["version"] + 1,
                "ended_at": int(self.clock()), **more}
        return [
            self._delete(
                "RUN", run["sk"], "#version = :version AND #status = :status",
                version=run["version"], status=run["status"],
            ),
            self._put(done),
        ]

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

    def claim(self, volunteer_id, bundle_id, shelter_id, request_id, quantity=None):
        """Reserve a bundle, or part of one, for one volunteer and one shelter.

        Three things happen together or not at all: the bundle becomes claimed, the
        shelter's "still needed" count goes down, and the run is created. When the
        shelter needs fewer than the bundle holds, the volunteer takes only that many
        and the rest becomes a new bundle that stays in stock, in the same step.
        """
        volunteer = self._must_get("VOLUNTEER", volunteer_id, "volunteer")
        shelter = self._must_get("SHELTER", shelter_id, "shelter")
        if quantity is not None and (not _is_whole(quantity) or quantity < 1):
            raise Refused("BAD_REQUEST", "Say how many to take as a whole number, 1 or more.", 400)

        def attempt():
            bundle = self._get("BUNDLE", bundle_id) if isinstance(bundle_id, str) and bundle_id else None
            if not bundle:
                gone = self._delivered_bundle(bundle_id)
                if not gone:
                    raise Refused("NOT_FOUND", "That bundle could not be found.", 404)
                raise Refused(
                    "ALREADY_DELIVERED",
                    "This bundle has already been delivered.",
                    next_best=self._next_best(gone, shelter_id, quantity or gone["quantity"]),
                )
            taking = bundle["quantity"] if quantity is None else quantity
            if bundle["status"] in ON_THE_ROAD:
                holder = self._get("RUN", bundle["run_id"])
                if not holder:  # that run ended between our two reads, so look again
                    return None
                if self._has_expired(holder):
                    self._release(holder)
                    return None
                if holder["volunteer_id"] == volunteer_id:
                    raise Refused("ALREADY_YOURS", "You already have this bundle.", run_id=holder["sk"])
                raise Refused(
                    "ALREADY_CLAIMED",
                    f"{holder['volunteer_name']} claimed this bundle first.",
                    claimed_by=holder["volunteer_name"],
                    next_best=self._next_best(bundle, shelter_id, taking),
                )
            if taking > bundle["quantity"]:
                raise Refused(
                    "BUNDLE_CHANGED",
                    f"This bundle now holds {bundle['quantity']}, not {taking}.",
                    next_best=self._next_best(bundle, shelter_id, taking),
                )
            key = need_key(shelter_id, bundle["item"], bundle["size"])
            need = self._get("NEED", key)
            still_needed = max(0, need["still_needed"]) if need else 0
            if still_needed < taking:
                if self._release_expired(key):
                    return None
                asked = "this bundle has" if taking == bundle["quantity"] else "you asked for"
                raise Refused(
                    "NOT_NEEDED",
                    f"{shelter['name']} needs only {still_needed} more of these, and {asked} {taking}.",
                    still_needed=still_needed,
                    next_best=self._next_best(bundle, shelter_id, taking),
                )

            now = self.clock()
            point = self._get("POINT", bundle["point_id"])
            run_id = "run-" + uuid.uuid4().hex[:12]
            label = describe(taking, bundle["item"], bundle["size"])
            staying = bundle["quantity"] - taking
            writes = [
                self._update(
                    "BUNDLE", bundle_id,
                    "SET #status = :claimed, #run_id = :run, #quantity = :taking",
                    "#status = :available AND #quantity = :had",
                    claimed="claimed", available="available", run=run_id, taking=taking, had=bundle["quantity"],
                ),
                self._update(
                    "NEED", key,
                    "SET #still_needed = #still_needed - :quantity",
                    "#still_needed >= :quantity",
                    quantity=taking,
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
                        "quantity": taking,
                        "status": "claimed",
                        "version": 1,
                        "promised_at": int(now * 1000),
                        "expires_at": int(now) + self.claim_minutes * 60,
                    }
                ),
            ]
            result = {"run_id": run_id, "message": f"{label} reserved for you."}
            text = f"claimed {label} at {point['name']} for {shelter['name']}"
            if staying:
                rest = self._new_bundle(bundle["point_id"], bundle["item"], bundle["size"], staying)
                writes[2]["Put"]["Item"].update(left_tag=_to_dynamo(rest["sk"]), left_quantity=_to_dynamo(staying))
                writes.append(self._put(rest))
                result["left_behind"] = {"bundle_id": rest["sk"], "quantity": staying}
                result["message"] = (
                    f"{label} reserved for you. Take {'it' if taking == 1 else 'them'} out of bundle "
                    f"{bundle_id} and leave the other {staying} there, labelled {rest['sk']}."
                )
                text += f", leaving {staying} in stock"
            writes.append(self._event("claimed", volunteer["name"], text))
            return writes, result

        details = {"volunteer": volunteer_id, "bundle": bundle_id, "shelter": shelter_id, "quantity": quantity}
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
        """The writes that end a run and put its bundle back in stock."""
        held_as = "picked_up" if run["status"] == "returning" else run["status"]
        writes = self._finish(run, outcome) + [
            self._update(
                "BUNDLE", run["bundle_id"],
                "SET #status = :available REMOVE #run_id",
                "#run_id = :run AND #status = :status",
                available="available", run=run["sk"], status=held_as,
            ),
        ]
        if run.get("need"):  # leftovers on their way back were not promised to any shelter
            writes.append(
                self._update(
                    "NEED", run["need"],
                    "SET #still_needed = #still_needed + :quantity",
                    "attribute_exists(#still_needed)",
                    quantity=run["quantity"],
                )
            )
        return writes

    # ------------------------------------------------------------------- runs

    def _my_run(self, run_id, volunteer_id, version, allowed):
        """Read a run and check that this volunteer may act on it right now."""
        run = self._find_run(run_id)
        if not run:
            raise Refused("NOT_FOUND", "That run could not be found.", 404)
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
                    "SET #status = :picked_up, #version = #version + :one, #picked_up_at = :now "
                    "REMOVE #expires_at, #left_tag, #left_quantity",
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
        """Give a bundle back: before pickup, after pickup, or as leftovers from a delivery."""

        def attempt():
            run = self._my_run(run_id, volunteer_id, version, CARRYING)
            point = self._get("POINT", run["point_id"])
            label = describe(run["quantity"], run["item"], run["size"])
            if run["status"] == "claimed":
                outcome, text = "cancelled", f"gave up the claim on {label} at {point['name']}"
            elif run["status"] == "picked_up":
                outcome, text = "cancelled", f"brought {label} back to {point['name']}"
            else:
                outcome, text = "returned", f"brought {label} left over back to {point['name']}"
            writes = self._back_to_stock(run, outcome)
            writes.append(self._event(outcome, run["volunteer_name"], text))
            return writes, {"run_id": run_id, "message": f"{label} back in stock at {point['name']}."}

        details = {"run": run_id, "volunteer": volunteer_id, "version": version}
        return self._change("cancel", request_id, details, attempt)

    def deliver(self, run_id, volunteer_id, version, quantity, request_id):
        """Hand over some or all of a bundle.

        Leftovers are still on the volunteer's vehicle, so they do not go back into
        stock yet. They become a run of their own, "returning", until the volunteer
        brings them back or takes them on to another shelter.
        """

        def attempt():
            run = self._my_run(run_id, volunteer_id, version, ("picked_up",))
            if not _is_whole(quantity) or not 1 <= quantity <= run["quantity"]:
                raise Refused(
                    "BAD_REQUEST",
                    f"You are carrying {run['quantity']}, so enter a number from 1 to {run['quantity']}.",
                    400,
                )
            left = run["quantity"] - quantity
            shelter = self._get("SHELTER", run["shelter_id"])
            label = describe(quantity, run["item"], run["size"])
            text = f"delivered {label} to {shelter['name']}"
            message = f"Thank you. {label} handed to {shelter['name']}."
            writes = self._finish(run, "delivered", delivered_quantity=quantity) + [
                # What was handed over leaves the live stock and is kept as history.
                self._delete(
                    "BUNDLE", run["bundle_id"], "#run_id = :run AND #status = :picked_up",
                    run=run_id, picked_up="picked_up",
                ),
                self._put(
                    {
                        "pk": "BUNDLE_DONE",
                        "sk": f"{run['bundle_id']}#{run_id}",
                        "point_id": run["point_id"],
                        "shelter_id": run["shelter_id"],
                        "item": run["item"],
                        "size": run["size"],
                        "quantity": quantity,
                        "status": "delivered",
                        "at": int(self.clock()),
                    }
                ),
                # The whole bundle was promised. What was not handed over is needed again.
                self._update(
                    "NEED", run["need"],
                    "SET #delivered = #delivered + :quantity, #still_needed = #still_needed + :left",
                    "attribute_exists(#still_needed)",
                    quantity=quantity, left=left,
                ),
            ]
            result = {"run_id": run_id, "left_over": left, "message": message}
            if left:
                back = "run-" + uuid.uuid4().hex[:12]
                rest = self._new_bundle(run["point_id"], run["item"], run["size"], left)
                rest.update(status="picked_up", run_id=back)
                writes += [
                    self._put(rest),
                    self._put(
                        {
                            "pk": "RUN",
                            "sk": back,
                            "volunteer_id": run["volunteer_id"],
                            "volunteer_name": run["volunteer_name"],
                            "bundle_id": rest["sk"],
                            "point_id": run["point_id"],
                            "from_shelter_id": run["shelter_id"],
                            "item": run["item"],
                            "size": run["size"],
                            "quantity": left,
                            "status": "returning",
                            "version": 1,
                            "promised_at": int(self.clock() * 1000),
                            **({"picked_up_at": run["picked_up_at"]} if "picked_up_at" in run else {}),
                        }
                    ),
                ]
                text += f" and still has {left} left over"
                result["left_over_run_id"] = back
                result["message"] = message + f" You still have {left} left over."
            writes.append(self._event("delivered", run["volunteer_name"], text))
            return writes, result

        details = {"run": run_id, "volunteer": volunteer_id, "version": version, "quantity": quantity}
        return self._change("deliver", request_id, details, attempt)

    def reroute(self, run_id, volunteer_id, version, shelter_id, request_id, quantity=None):
        """Send the part of a load that is no longer wanted to another shelter.

        Only the spare part moves. What the first shelter still wants stays on its way
        there, and if that splits the load, the part that moves becomes a run of its
        own. Leftovers from a delivery are sent on in the same way.
        """
        to = self._must_get("SHELTER", shelter_id, "shelter")
        if quantity is not None and (not _is_whole(quantity) or quantity < 1):
            raise Refused("BAD_REQUEST", "Say how many to move as a whole number, 1 or more.", 400)

        def attempt():
            run = self._my_run(run_id, volunteer_id, version, CARRYING)
            needs = self._list("NEED")
            leftovers = run["status"] == "returning"
            spare = run["quantity"] if leftovers else flagged_runs(needs, self._list("RUN")).get(run_id, 0)
            if run.get("shelter_id") == shelter_id or not spare:
                raise Refused(
                    "REROUTE_NOT_NEEDED",
                    "The shelter you were heading to needs your bundle after all. Carry on as planned.",
                )
            key = need_key(shelter_id, run["item"], run["size"])
            target = next((n for n in needs if n["sk"] == key), None)
            room = max(0, target["still_needed"]) if target else 0
            moving = min(spare, room) if quantity is None else quantity
            if moving < 1 or moving > room:
                if self._release_expired(key):
                    return None
                raise Refused("NOT_NEEDED", f"{to['name']} no longer needs this many. Check the new suggestion.")
            if moving > spare:
                raise Refused("OFFER_CHANGED", f"Only {spare} are spare now. Check the new suggestion.")

            now = int(self.clock() * 1000)
            label = describe(moving, run["item"], run["size"])
            staying = run["quantity"] - moving
            held_as = "picked_up" if leftovers else run["status"]
            writes = []
            if staying:
                # Split the load: this run keeps what stays, and a new run carries the rest.
                moved_id = "run-" + uuid.uuid4().hex[:12]
                part = self._new_bundle(run["point_id"], run["item"], run["size"], moving)
                part.update(status=held_as, run_id=moved_id)
                moved = {
                    "pk": "RUN",
                    "sk": moved_id,
                    "volunteer_id": run["volunteer_id"],
                    "volunteer_name": run["volunteer_name"],
                    "bundle_id": part["sk"],
                    "point_id": run["point_id"],
                    "shelter_id": shelter_id,
                    "need": key,
                    "item": run["item"],
                    "size": run["size"],
                    "quantity": moving,
                    "status": held_as,
                    "version": 1,
                    "promised_at": now,
                }
                for carried_over in ("expires_at", "picked_up_at"):
                    if carried_over in run:
                        moved[carried_over] = run[carried_over]
                writes += [
                    self._update(
                        "RUN", run_id,
                        "SET #quantity = :staying, #version = #version + :one",
                        "#version = :version AND #status = :status AND #quantity = :had",
                        staying=staying, one=1, version=run["version"], status=run["status"], had=run["quantity"],
                    ),
                    self._update(
                        "BUNDLE", run["bundle_id"],
                        "SET #quantity = :staying",
                        "#run_id = :run AND #status = :held AND #quantity = :had",
                        staying=staying, run=run_id, held=held_as, had=run["quantity"],
                    ),
                    self._put(part),
                    self._put(moved),
                ]
            else:
                moved_id = run_id
                writes.append(
                    self._update(
                        "RUN", run_id,
                        "SET #shelter_id = :shelter, #need = :need, #promised_at = :now, #status = :held, "
                        "#version = #version + :one",
                        "#version = :version AND #status = :status",
                        shelter=shelter_id, need=key, now=now, held=held_as, one=1,
                        version=run["version"], status=run["status"],
                    )
                )
            if not leftovers:
                # Only while this many are still too many for the first shelter.
                writes.append(
                    self._update(
                        "NEED", run["need"],
                        "SET #still_needed = #still_needed + :quantity",
                        "#still_needed <= :spare",
                        quantity=moving, spare=-moving,
                    )
                )
            writes.append(
                self._update(
                    "NEED", key,
                    "SET #still_needed = #still_needed - :quantity",
                    "#still_needed >= :quantity",
                    quantity=moving,
                )
            )
            if leftovers:
                text = f"is taking {label} left over on to {to['name']}"
                message = f"Take {label} to {to['name']}, {to['area']}."
                if staying:
                    message += f" You still have {staying} left over."
            else:
                old = self._get("SHELTER", run["shelter_id"])
                if staying:
                    text = f"is now taking {label} to {to['name']} and the other {staying} to {old['name']}"
                    message = (
                        f"Take {label} to {to['name']}, {to['area']}. "
                        f"The other {staying} still {'goes' if staying == 1 else 'go'} to {old['name']}."
                    )
                else:
                    text = f"is now taking {label} to {to['name']}, not {old['name']}"
                    message = f"New destination: {to['name']}, {to['area']}."
            writes.append(self._event("rerouted", run["volunteer_name"], text))
            return writes, {"run_id": run_id, "moved_run_id": moved_id, "moved": moving, "message": message}

        details = {
            "run": run_id, "volunteer": volunteer_id, "version": version, "shelter": shelter_id, "quantity": quantity,
        }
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
            writes.append(  # the running total the board uses, so it need not re-add every donation
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": {"pk": {"S": "TOTALS"}, "sk": {"S": "TOTALS"}},
                        "UpdateExpression": "ADD #donated :quantity",
                        "ExpressionAttributeNames": {"#donated": "donated"},
                        "ExpressionAttributeValues": {":quantity": _to_dynamo(quantity)},
                    }
                }
            )
            writes.append(self._event("donated", point["name"], f"received {label}"))
            packs = "1 bundle" if len(sizes) == 1 else f"{len(sizes)} bundles"
            return writes, {"bundle_ids": list(bundles), "message": f"{label} added as {packs}."}

        details = {"point": point_id, "item": item, "size": size, "quantity": quantity}
        return self._change("donate", request_id, details, attempt)

    # ---------------------------------------------------------------- sign-in

    def set_pin(self, account_id, role, name, pin=None, salted=None):
        """Give a volunteer, shelter or collection point a PIN. Only its salted hash is kept."""
        salt, hashed = salted or auth.hash_pin(pin)
        record = {"pk": "LOGIN", "sk": account_id, "role": role, "name": name, "salt": salt, "hash": hashed, "fails": 0}
        self.client.put_item(TableName=self.table, Item={k: _to_dynamo(v) for k, v in record.items()})

    def account_stamp(self, account_id):
        """What a sign-in token is tied to, or None if there is no such account.

        It is different after the account is removed and made again, or given a new
        PIN, so a token from before no longer fits.
        """
        login = self._get("LOGIN", account_id) if isinstance(account_id, str) and account_id else None
        return login["salt"] + login["hash"] if login and "hash" in login else None

    def sign_in(self, account_id, pin, organiser_pin=None):
        """Check a PIN. Returns who this is, or refuses.

        Five wrong PINs in a row lock the account for five minutes, so a four-digit
        PIN cannot simply be tried ten thousand times.
        """
        wrong = Refused("WRONG_PIN", "That name and PIN do not match.", 401)
        if not (isinstance(account_id, str) and account_id and isinstance(pin, str) and pin):
            raise wrong
        login = self._get("LOGIN", account_id)
        if account_id == ORGANISER:  # the organiser's PIN is part of the setup, not a record
            login = {**(login or {}), "role": ORGANISER, "name": "Organiser"} if organiser_pin else None
        now = int(self.clock())
        if login and login.get("locked_until", 0) > now:
            minutes = math.ceil((login["locked_until"] - now) / 60)
            raise Refused(
                "LOCKED",
                f"Too many wrong PINs. Try again in {minutes} {'minute' if minutes == 1 else 'minutes'}.",
                429,
            )
        if not login:
            auth.hash_pin(pin)  # take as long as a real check, so a missing name looks like a wrong PIN
            raise wrong
        if account_id == ORGANISER:
            right = auth.same(pin, organiser_pin)
        else:
            right = auth.pin_matches(pin, login["salt"], login["hash"])
        key = {"pk": {"S": "LOGIN"}, "sk": {"S": account_id}}
        if not right:
            fails = self.client.update_item(
                TableName=self.table, Key=key, UpdateExpression="ADD fails :one",
                ExpressionAttributeValues={":one": {"N": "1"}}, ReturnValues="UPDATED_NEW",
            )["Attributes"]["fails"]["N"]
            if int(fails) >= MAX_WRONG_PINS:
                self.client.update_item(
                    TableName=self.table, Key=key, UpdateExpression="SET locked_until = :until, fails = :none",
                    ExpressionAttributeValues={":until": {"N": str(now + LOCK_MINUTES * 60)}, ":none": {"N": "0"}},
                )
            raise wrong
        if login.get("fails"):
            self.client.update_item(
                TableName=self.table, Key=key, UpdateExpression="SET fails = :none",
                ExpressionAttributeValues={":none": {"N": "0"}},
            )
        return {"account_id": account_id, "role": login["role"], "name": login["name"]}

    def sign_up(self, name, pin):
        """A new volunteer chooses a name and a PIN."""
        name = " ".join(name.split()) if isinstance(name, str) else ""
        account_id = volunteer_account(name)
        if not account_id or not 2 <= len(name) <= 30 or len(account_id) < 6 or not can_be_a_key(name):
            raise Refused("BAD_REQUEST", "Enter your name, 2 to 30 letters.", 400)
        if not (isinstance(pin, str) and re.fullmatch(r"\d{4,12}", pin)):
            raise Refused("BAD_REQUEST", "Choose a PIN of 4 to 12 digits.", 400)
        salt, hashed = auth.hash_pin(pin)
        writes = [
            self._put({"pk": "VOLUNTEER", "sk": account_id, "name": name}),
            self._put({"pk": "LOGIN", "sk": account_id, "role": "volunteer", "name": name,
                       "salt": salt, "hash": hashed, "fails": 0}),
            self._event("joined", name, "joined as a volunteer"),
        ]
        if not self._write(writes):
            raise Refused("NAME_TAKEN", "Someone already uses that name. Add an initial or a second name.")
        return {"account_id": account_id, "role": "volunteer", "name": name}

    def sign_up_place(self, role, name, area, pin):
        """A new shelter or collection point gives its name, its part of town and a PIN.

        It starts with nothing: a shelter then says what it needs, and a collection
        point adds what it has been given.
        """
        kind, prefix, what = PLACES[role]
        name = " ".join(name.split()) if isinstance(name, str) else ""
        letters = letters_of(name)
        if not 3 <= len(name) <= 40 or len(letters) < 3 or not can_be_a_key(name):
            raise Refused("BAD_REQUEST", "Enter the name of the place, 3 to 40 letters.", 400)
        if not isinstance(area, str) or area not in AREAS:
            raise Refused("BAD_REQUEST", "Choose the part of town from the list.", 400)
        if not (isinstance(pin, str) and re.fullmatch(r"\d{4,12}", pin)):
            raise Refused("BAD_REQUEST", "Choose a PIN of 4 to 12 digits.", 400)
        taken = Refused("NAME_TAKEN", f"There is already {what} with that name. Add the street or the part of town.")
        # The ID comes from the name, so the write below refuses the same name twice. Places
        # loaded as sample data have short IDs of their own, so compare names as well.
        if any(letters_of(place["name"]) == letters for place in self._list(kind)):
            raise taken
        account_id = prefix + letters
        lat, lng = AREAS[area]
        salt, hashed = auth.hash_pin(pin)
        writes = [
            self._put({"pk": kind, "sk": account_id, "name": name, "area": area, "lat": lat, "lng": lng}),
            self._put({"pk": "LOGIN", "sk": account_id, "role": role, "name": name,
                       "salt": salt, "hash": hashed, "fails": 0}),
            self._event("joined", name, f"joined as {what} in {area}"),
        ]
        if not self._write(writes):
            raise taken
        return {"account_id": account_id, "role": role, "name": name}

    # -------------------------------------------------------------- demo data

    def clear(self, settle=0):
        """Delete every record. Only the demo reset and the tests call this.

        A reset can come while people are in the middle of things, so the order matters.
        The sign-ins go first: from then on every token is refused and nobody can start
        anything new. `settle` seconds are then given to requests that were already past
        that check. Then everything else goes, and the table is read again until a whole
        look finds nothing, because a request still under way can write behind the look.
        """
        self._wipe("LOGIN")
        time.sleep(settle)
        for _ in range(50):
            if not self._wipe():
                return
        raise RuntimeError("the table would not stay empty: something keeps writing to it")

    def _wipe(self, pk=None):
        """Delete every record, or every record of one kind. Returns how many were found."""
        read = {"TableName": self.table, "ProjectionExpression": "pk, sk", "ConsistentRead": True}
        if pk:
            read.update(KeyConditionExpression="pk = :pk", ExpressionAttributeValues={":pk": {"S": pk}})
        found = 0
        while True:
            page = self.client.query(**read) if pk else self.client.scan(**read)
            for key in page["Items"]:
                if key != RESET_KEY:  # the note that a reset is under way outlives the wipe
                    self.client.delete_item(TableName=self.table, Key=key)
                    found += 1
            if "LastEvaluatedKey" not in page:
                return found
            read["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def start_reset(self):
        """Note that a reset is under way. False if another one already is.

        Two resets at once would wipe each other's half-loaded sample night. The note
        runs out by itself after a minute, in case a reset died before removing it.
        """
        now = int(time.time())
        try:
            self.client.put_item(
                TableName=self.table,
                Item={**RESET_KEY, "until": {"N": str(now + RESET_SECONDS)}},
                ConditionExpression="attribute_not_exists(pk) OR #until < :now",
                ExpressionAttributeNames={"#until": "until"},
                ExpressionAttributeValues={":now": {"N": str(now)}},
            )
            return True
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            return False

    def end_reset(self):
        self.client.delete_item(TableName=self.table, Key=RESET_KEY)

    def set_roads(self, km):
        """Save road distances: {"from|to": km}. See local/roads.py."""
        self.client.put_item(
            TableName=self.table,
            Item={"pk": {"S": "ROADS"}, "sk": {"S": "ROADS"}, "km": {"S": json.dumps(km)}},
        )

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
