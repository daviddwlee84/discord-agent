"""Worker tokens: the daemon mints one per Pi worker; the tools service trusts only its tier.

A token is ``base64url(json claims) "." base64url(hmac_sha256(key, payload))``. The
model never sees the key, and a lower-tier worker cannot mint a higher-tier token,
so tier enforcement does not depend on prompt compliance.

A server session's token carries its guild in the scope (the daemon sets it from the
session row): memory and Discord read tools use it to keep every server's data apart.
Direct messages have no guild; their notes and reads stay with the DM channel.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from discord_agent_tools import instance, tiers

# Exec modes (discord_agent.execmode); the token carries the session's mode so the tools
# service can refuse run_python to sessions that were not started with it.
EXEC_MODES = ("none", "run_python", "bash-sandbox", "bash")
# Who holds the token: a Pi worker, or the daemon itself (memory administration).
ROLES = ("worker", "daemon")
# surface, guild, channel, label: where the session lives. memory_global: "1" when the
# place opted in to reading owner-written global notes.
SCOPE_KEYS = ("surface", "guild", "channel", "label", "memory_global")

MIN_KEY_BYTES = 32


class TokenError(Exception):
    """The token is missing, malformed, forged, or expired."""


@dataclass(frozen=True)
class Claims:
    tier: str
    sid: str
    exp: int
    exec: str = "none"
    role: str = "worker"
    # Where the session lives (surface, guild, channel, label); empty at the terminal.
    # Memory tools write to and read from this place, so a worker cannot pick another.
    scope: tuple[tuple[str, str], ...] = ()

    def place(self, key: str) -> str | None:
        return dict(self.scope).get(key)


def tier_rank(tier: str) -> int:
    return tiers.rank(tier)


def all_tiers() -> tuple[str, ...]:
    return tiers.names()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def load_key() -> bytes:
    """Read the HMAC key from ``DAGENT_TOOL_HMAC_KEY_FILE``, ``DAGENT_TOOL_HMAC_KEY``
    or the instance's ``secrets/tool_hmac_key``, in that order."""
    path = os.environ.get("DAGENT_TOOL_HMAC_KEY_FILE")
    if path:
        raw = Path(path).read_bytes().strip()
    elif os.environ.get("DAGENT_TOOL_HMAC_KEY"):
        raw = os.environ["DAGENT_TOOL_HMAC_KEY"].encode()
    else:
        default = instance.default_key_file()
        raw = default.read_bytes().strip() if default.is_file() else b""
    if len(raw) < MIN_KEY_BYTES:
        raise TokenError(
            f"tool HMAC key must be at least {MIN_KEY_BYTES} bytes "
            "(run `discord-agent setup`, or set DAGENT_TOOL_HMAC_KEY_FILE; "
            f"looked in {instance.default_key_file()})"
        )
    return raw


def mint(key: bytes, tier: str, sid: str, ttl_s: int = 12 * 3600, now: float | None = None,
         exec_mode: str = "none", role: str = "worker",
         scope: dict[str, str | None] | None = None) -> str:
    tier_rank(tier)
    if not sid:
        raise ValueError("session id is required")
    if exec_mode not in EXEC_MODES:
        raise ValueError(f"unknown exec mode: {exec_mode!r}")
    if role not in ROLES:
        raise ValueError(f"unknown role: {role!r}")
    issued = int(now if now is not None else time.time())
    claims: dict = {"tier": tier, "sid": sid, "exp": issued + ttl_s, "exec": exec_mode}
    if role != "worker":
        claims["role"] = role
    place = {k: str(v) for k, v in (scope or {}).items() if k in SCOPE_KEYS and v}
    if place:
        claims["scope"] = place
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signature = _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{signature}"


def verify(key: bytes, token: str, now: float | None = None) -> Claims:
    if not token or token.count(".") != 1:
        raise TokenError("malformed token")
    payload, signature = token.split(".")
    expected = _b64(hmac.new(key, payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        raise TokenError("bad signature")
    try:
        data = json.loads(_unb64(payload))
        scope = data.get("scope") or {}
        claims = Claims(tier=str(data["tier"]), sid=str(data["sid"]), exp=int(data["exp"]),
                        exec=str(data.get("exec", "none")), role=str(data.get("role", "worker")),
                        scope=tuple(sorted((str(k), str(v)) for k, v in scope.items()
                                           if k in SCOPE_KEYS)))
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise TokenError("malformed claims") from error
    tier_rank(claims.tier)
    if claims.exec not in EXEC_MODES:
        raise TokenError("unknown exec mode")
    if claims.role not in ROLES:
        raise TokenError("unknown role")
    if claims.exp < int(now if now is not None else time.time()):
        raise TokenError("token expired")
    return claims


def bearer(header: str | None) -> str:
    if not header or not header.lower().startswith("bearer "):
        raise TokenError("missing bearer token")
    return header[7:].strip()
