import base64
import hashlib
import hmac
import struct

from django.conf import settings

_TAG_LEN = 12
_PAYLOAD_LEN = 8
_RAW_LEN = _TAG_LEN + _PAYLOAD_LEN


def _derive_key() -> bytes:
    return hashlib.sha256(
        f"draft-game-token:{settings.SECRET_KEY}".encode()
    ).digest()


def encode_draft_token(game_id: int) -> str:
    if game_id <= 0:
        raise ValueError("game_id must be a positive integer")
    key = _derive_key()
    payload = struct.pack(">Q", game_id)
    tag = hmac.new(key, b"tag:" + payload, hashlib.sha256).digest()[:_TAG_LEN]
    mask = hmac.new(key, b"mask:" + tag, hashlib.sha256).digest()[
        :_PAYLOAD_LEN
    ]
    obfuscated = bytes(a ^ b for a, b in zip(payload, mask, strict=True))
    return (
        base64.urlsafe_b64encode(tag + obfuscated).rstrip(b"=").decode("ascii")
    )


def decode_draft_token(token: str) -> int | None:
    if not token or not token.isascii():
        return None
    padding = "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(token + padding)
    except Exception:
        return None
    if len(raw) != _RAW_LEN:
        return None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != token:
        return None

    key = _derive_key()
    tag = raw[:_TAG_LEN]
    obfuscated = raw[_TAG_LEN:]
    mask = hmac.new(key, b"mask:" + tag, hashlib.sha256).digest()[
        :_PAYLOAD_LEN
    ]
    payload = bytes(a ^ b for a, b in zip(obfuscated, mask, strict=True))
    expected_tag = hmac.new(key, b"tag:" + payload, hashlib.sha256).digest()[
        :_TAG_LEN
    ]
    if not hmac.compare_digest(tag, expected_tag):
        return None

    (game_id,) = struct.unpack(">Q", payload)
    return game_id if game_id > 0 else None
