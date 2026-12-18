"""Sign-in. PINs are kept salted and hashed, and a signed token says who is calling.

A token is "<details>.<signature>". The details are readable by anyone, but only
the server knows the secret that makes the signature, so nobody can write a token
for somebody else. A token also carries a mark of the account it was made for, so
it stops working when that account is removed, made again or given a new PIN.
It runs the same on a laptop and on Lambda, and needs nothing but Python's
standard library.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time

ROUNDS = 200_000  # how much work it takes to try one PIN against a stolen hash
TOKEN_HOURS = 12  # one night's drive


def hash_pin(pin, salt=None):
    """(salt, hash) for a PIN. Pass the salt back in to check a PIN later."""
    salt = salt or secrets.token_hex(16)
    return salt, hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), ROUNDS).hex()


def pin_matches(pin, salt, expected):
    return hmac.compare_digest(hash_pin(pin, salt)[1], expected)


def same(a, b):
    """Compare two secrets without leaking, through timing, how much of them matched."""
    return hmac.compare_digest(a.encode(), b.encode())


def mark(secret, text):
    """A short fingerprint of an account's sign-in record. It gives nothing away about the record."""
    return hmac.new(secret.encode(), ("mark:" + text).encode(), hashlib.sha256).hexdigest()[:16]


def _pack(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unpack(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(secret, details):
    return _pack(hmac.new(secret.encode(), details.encode(), hashlib.sha256).digest())


def make_token(secret, who, now=None):
    """who: {"sub": account id, "role": ..., "name": ..., "key": the account's mark}"""
    expires = int((time.time() if now is None else now) + TOKEN_HOURS * 3600)
    details = _pack(json.dumps({**who, "exp": expires}, separators=(",", ":")).encode())
    return details + "." + _sign(secret, details)


def read_token(secret, token, now=None):
    """The details inside a token, or None if it is forged, damaged or out of date."""
    try:
        details, signature = token.split(".")
        if not hmac.compare_digest(signature, _sign(secret, details)):
            return None
        who = json.loads(_unpack(details))
        fresh = who["exp"] > (time.time() if now is None else now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return who if fresh else None
