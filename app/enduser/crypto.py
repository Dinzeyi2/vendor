"""Refresh tokens at rest: AES-256-GCM with APP_TOKEN_KEY. Stored as nonce (12 bytes) + ciphertext; the
business id is the associated data, so a token copied to another business's row doesn't decrypt."""
from __future__ import annotations

import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.enduser import config

KEY_VERSION = 1


def encrypt(plain: str, business_id: str) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(config.token_key()).encrypt(nonce, plain.encode(), business_id.encode())


def decrypt(blob: bytes, business_id: str) -> str:
    blob = bytes(blob)
    return AESGCM(config.token_key()).decrypt(blob[:12], blob[12:], business_id.encode()).decode()
