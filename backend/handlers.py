"""One Lambda function per action. API Gateway calls these.

Each one reads the JSON body, checks who is calling, calls the store, and turns
the answer into HTTP. Who you are comes from your sign-in token and never from the
request body, so nobody can act as somebody else by changing what they send.
"""

import base64
import json
import logging
import os

import boto3
from botocore.config import Config

import auth
import demo_data
from catalogue import AREAS, ITEMS
from store import ORGANISER, Refused, Store, volunteer_account

log = logging.getLogger()
_store = None


def get_store():
    global _store
    if _store is None:
        options = {"config": Config(max_pool_connections=60, retries={"mode": "standard", "max_attempts": 4})}
        local = os.environ.get("DYNAMODB_ENDPOINT")
        if local:
            # DynamoDB Local needs some credentials but does not check them. These are
            # made up, so a laptop's real AWS keys are never used.
            options.update(
                endpoint_url=local, region_name="ap-south-1",
                aws_access_key_id="local", aws_secret_access_key="local",
            )
        _store = Store(
            boto3.client("dynamodb", **options),
            os.environ["TABLE_NAME"],
            claim_minutes=int(os.environ.get("CLAIM_MINUTES", "45")),
        )
    return _store


def demo_mode():
    return os.environ.get("DEMO_MODE", "false").lower() == "true"


def _answer(status, body):
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(body),
    }


ROLES = {"volunteer": "a volunteer", "shelter": "a shelter", "point": "a collection point", ORGANISER: "the organiser"}


def _secret():
    secret = os.environ.get("SESSION_SECRET", "")
    if len(secret) < 32:
        raise RuntimeError("SESSION_SECRET is missing or shorter than 32 characters")
    return secret


def _key(store, account_id, role):
    """The mark a token must carry to be this account's. None if the account is gone."""
    stamp = os.environ.get("ORGANISER_PIN") if role == ORGANISER else store.account_stamp(account_id)
    return auth.mark(_secret(), stamp) if stamp else None


def _caller(event):
    """Who sent this request, from its "Authorization: Bearer <token>" header, or None.

    The token must be signed by us, in date, and made for the account as it is now.
    """
    headers = {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}
    kind, _, token = str(headers.get("authorization", "")).partition(" ")
    who = auth.read_token(_secret(), token.strip()) if kind.lower() == "bearer" and token.strip() else None
    if not (isinstance(who, dict) and all(isinstance(who.get(k), str) for k in ("sub", "role", "name", "key"))):
        return None
    key = _key(get_store(), who["sub"], who["role"])
    return who if key and auth.same(who["key"], key) else None


def _session(found):
    who = {"sub": found["account_id"], "role": found["role"], "name": found["name"]}
    who["key"] = _key(get_store(), who["sub"], who["role"])
    return {
        **found,
        "token": auth.make_token(_secret(), who),
        "hours": auth.TOKEN_HOURS,
        "message": f"Signed in as {found['name']}.",
    }


def action(*roles):
    """Wrap a handler. With roles, only someone signed in with one of them may call it."""

    def wrap(work):
        def handler(event, context):
            try:
                raw = event.get("body") or "{}"
                if event.get("isBase64Encoded"):
                    raw = base64.b64decode(raw)
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("body is not an object")
            except (ValueError, RecursionError):  # RecursionError: brackets nested thousands deep
                return _answer(400, {"error": "BAD_REQUEST", "message": "The request was not valid JSON."})
            try:
                who = _caller(event) if roles else None
                if roles and not who:
                    return _answer(401, {"error": "SIGN_IN", "message": "Please sign in first."})
                if roles and who["role"] not in roles:
                    wanted = " or ".join(ROLES[r] for r in roles)
                    return _answer(403, {"error": "WRONG_ROLE", "message": f"Only {wanted} can do this."})
                return _answer(200, work(get_store(), body, event.get("pathParameters") or {}, who))
            except Refused as no:
                return _answer(no.status, {"error": no.code, "message": no.message, **no.details})
            except (RecursionError, UnicodeError):
                # A value nested almost too deep to read, or half of a character pair that
                # cannot be stored as text: nobody's real request.
                return _answer(400, {"error": "BAD_REQUEST", "message": "The request was not valid JSON."})
            except Exception:
                log.exception("unexpected error in %s", work.__name__)
                return _answer(500, {"error": "SERVER_ERROR", "message": "Something broke on our side. Try again."})

        return handler

    return wrap


def _own(who, asked, what):
    """A shelter or collection point may only change its own records."""
    if asked not in (None, who["sub"]):
        raise Refused("NOT_YOURS", f"You are signed in for {who['name']}, so you cannot change another {what}.", 403)
    return who["sub"]


@action()
def get_board(store, body, path, who):
    board = store.board()
    # The sample PIN is only worth showing once the sample people and places are there to use it.
    loaded = demo_mode() and any(p["sk"] == demo_data.POINTS[0][0] for p in board["points"])
    return {
        **board,
        "catalogue": ITEMS,
        "areas": sorted(AREAS),
        "demo_mode": demo_mode(),
        "demo": {"pin": demo_data.PIN, "volunteers": demo_data.VOLUNTEERS} if loaded else None,
        "join_code_needed": bool(os.environ.get("JOIN_CODE")),
    }


@action()
def login(store, body, path, who):
    _secret()  # without a secret there is no token to give, so stop before counting a wrong PIN
    account = body.get("account_id")
    if account is None:
        account = volunteer_account(body.get("name"))  # volunteers sign in with their name
    return _session(store.sign_in(account, body.get("pin"), organiser_pin=os.environ.get("ORGANISER_PIN") or None))


def _may_join(body):
    """Stop a sign-up that could not be finished, or that lacks the organiser's join code."""
    _secret()  # stop before making an account nobody could be signed in to
    code = os.environ.get("JOIN_CODE", "")
    if code and not (isinstance(body.get("join_code"), str) and auth.same(body["join_code"].strip(), code)):
        raise Refused("WRONG_CODE", "That join code is not right. Ask the organiser for it.", 403)


@action()
def sign_up(store, body, path, who):
    _may_join(body)
    return _session(store.sign_up(body.get("name"), body.get("pin")))


@action()
def sign_up_shelter(store, body, path, who):
    _may_join(body)
    return _session(store.sign_up_place("shelter", body.get("name"), body.get("area"), body.get("pin")))


@action()
def sign_up_point(store, body, path, who):
    _may_join(body)
    return _session(store.sign_up_place("point", body.get("name"), body.get("area"), body.get("pin")))


@action("volunteer")
def claim(store, body, path, who):
    return store.claim(
        who["sub"], body.get("bundle_id"), body.get("shelter_id"), body.get("request_id"), body.get("quantity")
    )


@action("volunteer")
def pick_up(store, body, path, who):
    return store.pick_up(path.get("run_id"), who["sub"], body.get("version"), body.get("request_id"))


@action("volunteer")
def deliver(store, body, path, who):
    return store.deliver(
        path.get("run_id"), who["sub"], body.get("version"), body.get("quantity"), body.get("request_id")
    )


@action("volunteer")
def cancel(store, body, path, who):
    return store.cancel(path.get("run_id"), who["sub"], body.get("version"), body.get("request_id"))


@action("volunteer")
def reroute(store, body, path, who):
    return store.reroute(
        path.get("run_id"), who["sub"], body.get("version"), body.get("shelter_id"),
        body.get("request_id"), body.get("quantity"),
    )


@action("shelter")
def set_need(store, body, path, who):
    shelter_id = _own(who, body.get("shelter_id"), "shelter")
    return store.set_need(shelter_id, body.get("item"), body.get("size"), body.get("needed"), body.get("request_id"))


@action("point")
def donate(store, body, path, who):
    point_id = _own(who, body.get("point_id"), "collection point")
    return store.donate(point_id, body.get("item"), body.get("size"), body.get("quantity"), body.get("request_id"))


@action("point", ORGANISER)
def recount(store, body, path, who):
    return store.recount()


@action(ORGANISER)
def reset_demo(store, body, path, who):
    if not demo_mode():
        raise Refused("DEMO_ONLY", "Reset only works in demo mode.", 403)
    if not store.start_reset():
        raise Refused("RESETTING", "A reset is already under way. Give it a moment, then look again.")
    try:
        demo_data.load(store)
    finally:
        store.end_reset()
    return {"message": "Sample data is back to the start."}
