from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from typing import Any, Optional

from app.core.config import get_settings


def _derive_keys() -> tuple[bytes, bytes]:
    settings = get_settings()
    master = (settings.app_secret_key or settings.auth_jwt_secret or "dev-fallback-key").encode("utf-8")
    enc_key = hashlib.sha256(b"broker-session-enc:" + master).digest()
    mac_key = hashlib.sha256(b"broker-session-mac:" + master).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    counter = 0
    produced = 0
    while produced < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        chunks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(chunks)[:length]


def encrypt_broker_session(payload: dict[str, Any]) -> str:
    """Encrypt and authenticate serialized broker session tokens/metadata for DB persistence."""
    enc_key, mac_key = _derive_keys()
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    nonce = secrets.token_bytes(16)
    stream = _keystream(enc_key, nonce, len(raw))
    ciphertext = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    blob = nonce + tag + ciphertext
    return base64.urlsafe_b64encode(blob).decode("ascii")


def decrypt_broker_session(token: Optional[str]) -> Optional[dict[str, Any]]:
    """Verify HMAC and decrypt persisted broker session state; returns None if invalid."""
    if not token:
        return None
    try:
        blob = base64.urlsafe_b64decode(token.encode("ascii"))
        if len(blob) < 48:
            return None
        nonce = blob[:16]
        tag = blob[16:48]
        ciphertext = blob[48:]
        enc_key, mac_key = _derive_keys()
        expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            return None
        stream = _keystream(enc_key, nonce, len(ciphertext))
        plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
        data = json.loads(plaintext.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None
