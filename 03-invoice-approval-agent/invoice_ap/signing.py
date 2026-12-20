"""HMAC-SHA256 signatures for webhook calls, shared by the API (to verify) and the client (to sign)."""

import hashlib
import hmac


def sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def signature_ok(body: bytes, header: str, secret: str) -> bool:
    if not secret:  # fail closed: with no secret configured, nothing is trusted
        return False
    return hmac.compare_digest(sign(body, secret), header or "")
