"""One Lambda function per action. API Gateway calls these.

Each one reads the JSON body, calls the store, and turns the answer into HTTP.
"""

import base64
import json
import logging
import os

import boto3
from botocore.config import Config

import demo_data
from catalogue import ITEMS
from store import Refused, Store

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


def action(work):
    def handler(event, context):
        try:
            raw = event.get("body") or "{}"
            if event.get("isBase64Encoded"):
                raw = base64.b64decode(raw)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("body is not an object")
        except ValueError:
            return _answer(400, {"error": "BAD_REQUEST", "message": "The request was not valid JSON."})
        try:
            return _answer(200, work(get_store(), body, event.get("pathParameters") or {}))
        except Refused as no:
            return _answer(no.status, {"error": no.code, "message": no.message, **no.details})
        except Exception:
            log.exception("unexpected error in %s", work.__name__)
            return _answer(500, {"error": "SERVER_ERROR", "message": "Something broke on our side. Try again."})

    return handler


@action
def get_board(store, body, path):
    return {**store.board(), "catalogue": ITEMS, "demo_mode": demo_mode()}


@action
def claim(store, body, path):
    return store.claim(
        body.get("volunteer_id"), body.get("bundle_id"), body.get("shelter_id"), body.get("request_id"),
        body.get("quantity"),
    )


@action
def pick_up(store, body, path):
    return store.pick_up(path.get("run_id"), body.get("volunteer_id"), body.get("version"), body.get("request_id"))


@action
def deliver(store, body, path):
    return store.deliver(
        path.get("run_id"), body.get("volunteer_id"), body.get("version"), body.get("quantity"), body.get("request_id")
    )


@action
def cancel(store, body, path):
    return store.cancel(path.get("run_id"), body.get("volunteer_id"), body.get("version"), body.get("request_id"))


@action
def reroute(store, body, path):
    return store.reroute(
        path.get("run_id"), body.get("volunteer_id"), body.get("version"), body.get("shelter_id"),
        body.get("request_id"), body.get("quantity"),
    )


@action
def set_need(store, body, path):
    return store.set_need(
        body.get("shelter_id"), body.get("item"), body.get("size"), body.get("needed"), body.get("request_id")
    )


@action
def donate(store, body, path):
    return store.donate(
        body.get("point_id"), body.get("item"), body.get("size"), body.get("quantity"), body.get("request_id")
    )


@action
def reset_demo(store, body, path):
    if not demo_mode():
        raise Refused("DEMO_ONLY", "Reset only works in demo mode.", 403)
    demo_data.load(store)
    return {"message": "Sample data is back to the start."}
