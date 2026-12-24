"""Keys, sealed messages and join codes.

A task makes another laptop run a coding agent, so nobody on the network may forge, change, replay or
read one, also over plain HTTP and also the operator of a tunnel. TLS needs certificates, which the
standard library cannot create. Instead every laptop shares a random 256-bit key with the hub, and
every message is sealed with it: encrypt, then authenticate, with separate keys per direction and use.

  key schedule   HKDF-SHA256 (RFC 5869)
  encryption     XOR with a SHAKE-256(key || nonce) keystream, a fresh 128-bit nonce per message
  integrity      HMAC-SHA256 over the message type, its context, the nonce and the ciphertext

The secret key itself never crosses the network in the clear: `join` runs inside messages sealed with
the secret in the join code. Not provided: forward secrecy. Whoever holds both a recorded join and its
code can read what followed, so treat codes like passwords.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets

NONCE, TAG = 16, 32


class BadSeal(Exception):
    """Wrong key, changed bytes, or a message meant for another context."""


def hkdf(secret: bytes, info: bytes, salt: bytes = b"", size: int = 32) -> bytes:
    prk = hmac.new(salt or bytes(32), secret, hashlib.sha256).digest()
    out, block, i = b"", b"", 1
    while len(out) < size:
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out, i = out + block, i + 1
    return out[:size]


def _stream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    pad = hashlib.shake_256(key + nonce).digest(len(data))
    return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(len(data), "big")


def _tag(key: bytes, what: str, bind: bytes, sealed: bytes) -> bytes:
    head = b"%d|%s|%d|" % (len(what), what.encode(), len(bind))
    return hmac.new(key, head + bind + sealed, hashlib.sha256).digest()


class Box:
    """Seals and opens messages between the hub and one laptop.

    `what` names the message type. `bind` ties a message to its context: a request to the sender's id,
    a reply to the exact request it answers. A sealed message moved elsewhere does not open.
    """

    def __init__(self, secret: bytes, side: str):
        def keys(sender: str) -> tuple:
            return tuple(hkdf(secret, f"agent-company/2 {sender} {use}".encode()) for use in ("encrypt", "sign"))
        self.mine, self.theirs = keys(side), keys("worker" if side == "hub" else "hub")

    def seal(self, what: str, obj, bind: bytes = b"") -> bytes:
        enc, mac = self.mine
        nonce = secrets.token_bytes(NONCE)
        sealed = nonce + _stream(enc, nonce, json.dumps(obj, separators=(",", ":")).encode())
        return sealed + _tag(mac, what, bind, sealed)

    def open(self, what: str, blob: bytes, bind: bytes = b""):
        enc, mac = self.theirs
        sealed, tag = blob[:-TAG], blob[-TAG:]
        if len(blob) < NONCE + TAG or not hmac.compare_digest(_tag(mac, what, bind, sealed), tag):
            raise BadSeal(f"{what} message does not match the key")
        return json.loads(_stream(enc, sealed[:NONCE], sealed[NONCE:]))


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_code(company_id: str, invite: str, secret: bytes, hubs: list) -> str:
    return "AC2-" + b64(json.dumps([company_id, invite, b64(secret), hubs], separators=(",", ":")).encode())


def read_code(code: str) -> tuple:
    """-> (company id, invite id, secret, hub addresses)"""
    code = "".join(code.split())  # chat apps wrap long lines
    if code.startswith("AC1-"):
        raise RuntimeError("this code comes from an agent-company 1.x hub. Update the skill on the manager laptop, "
                           "restart its hub and make a new code.")
    if not code.startswith("AC2-"):
        raise RuntimeError("a join code starts with AC2- (copy the full code from the dashboard)")
    try:
        company_id, invite, secret, hubs = json.loads(unb64(code[4:]))
        return str(company_id), str(invite), unb64(secret), [str(h) for h in hubs]
    except (ValueError, TypeError, binascii.Error):
        raise RuntimeError("the join code is damaged; copy it again from the dashboard") from None
