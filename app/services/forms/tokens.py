"""Stateless, form-bound link tokens: `{exp_hex}.{sig_hex}` (25 chars).

sig = first 8 bytes of HMAC-SHA256(ONBOARDING_SECRET, "<slug>:<exp_hex>"), so a
token for one form can't open another. The onboarding form also accepts the
legacy unbound signature from /onboarding-tokens (used by Make.com), so every
link already sent keeps working.
"""

from __future__ import annotations

import hashlib
import hmac
import struct
import time

from app.core.config import settings


class TokenError(ValueError):
    def __init__(self, reason: str, status: int) -> None:
        super().__init__(reason)
        self.status = status


def _mac(msg: str) -> str:
    raw = hmac.new(settings.ONBOARDING_SECRET.encode(), msg.encode(), hashlib.sha256)
    return raw.digest()[:8].hex()


def issue(slug: str, ttl_hours: int, now: int | None = None) -> tuple[str, int]:
    exp = (now or int(time.time())) + ttl_hours * 3600
    exp_hex = struct.pack(">I", exp).hex()
    return f"{exp_hex}.{_mac(f'{slug}:{exp_hex}')}", exp


def verify(
    token: str, slug: str, *, accept_legacy: bool, grace_seconds: int = 0
) -> int:
    """Return the expiry timestamp, or raise TokenError (400 invalid, 410 expired)."""
    try:
        exp_hex, sig = token.split(".")
        exp = struct.unpack(">I", bytes.fromhex(exp_hex))[0]
    except Exception:
        raise TokenError("malformed token", 400) from None
    ok = hmac.compare_digest(_mac(f"{slug}:{exp_hex}"), sig)
    if not ok and accept_legacy:
        ok = hmac.compare_digest(_mac(exp_hex), sig)
    if not ok:
        raise TokenError("invalid token", 400)
    if int(time.time()) > exp + grace_seconds:
        raise TokenError("token expired", 410)
    return exp
