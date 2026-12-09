"""
modules/junkie_keys.py
Shared key creation through the Junkie REST API (POST /api/v2/keys).

Env:
  JUNKIE_API_KEY               token with rest-api:* scope
  JUNKIE_PROVIDER_ID           premium provider (e.g. SeisenPremium)
  JUNKIE_SERVICE_ID            premium service (optional)
  JUNKIE_REGULAR_PROVIDER_ID   regular provider (e.g. Seisen Hub)
  JUNKIE_REGULAR_SERVICE_ID    regular service (optional)
"""

from __future__ import annotations

import json
import os

import aiohttp

API_URL = "https://api.jnkie.com/api/v2/keys"


async def create_key(*, premium: bool = True, days: int | None = None,
                     expiry_on_first_use: bool = True) -> tuple[str | None, str | None]:
    """Create one key. days=None creates a lifetime key. Returns (key, error).

    expiry_on_first_use=False starts the duration at creation instead of first redeem.
    """
    token = os.getenv("JUNKIE_API_KEY", "").strip()
    prefix = "JUNKIE" if premium else "JUNKIE_REGULAR"
    provider_id = os.getenv(f"{prefix}_PROVIDER_ID", "").strip()
    service_id = os.getenv(f"{prefix}_SERVICE_ID", "").strip()
    if not token:
        return None, "JUNKIE_API_KEY is not set."
    if not provider_id.isdecimal():
        return None, f"{prefix}_PROVIDER_ID is not set."

    payload: dict = {"provider_id": int(provider_id), "is_premium": premium}
    if days:
        payload["validity_minutes"] = int(days) * 1440
        payload["expiry_on_first_use"] = bool(expiry_on_first_use)
    else:
        payload["validity_minutes"] = 0  # forever
    if service_id.isdecimal():
        payload["service_id"] = int(service_id)

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(API_URL, json=payload, headers={"Authorization": f"Bearer {token}"},
                                    allow_redirects=False) as resp:
                text = await resp.text()
                if resp.status not in (200, 201):
                    return None, f"HTTP {resp.status}: {text[:200]}"
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    return None, "API returned invalid JSON."
                record = data.get("key") if isinstance(data, dict) else None
                value = record.get("key_value") if isinstance(record, dict) else None
                return (value, None) if value else (None, "API returned success but no key_value.")
    except Exception as e:
        return None, f"request error: {type(e).__name__}"


def _headers() -> dict | None:
    token = os.getenv("JUNKIE_API_KEY", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else None


def _key_url(key: str) -> str:
    from urllib.parse import quote
    return f"{API_URL}/{quote(key, safe='')}"


async def get_key(key: str) -> tuple[dict | None, str | None]:
    """Fetch one key record. Returns (record, error)."""
    headers = _headers()
    if not headers:
        return None, "JUNKIE_API_KEY is not set."
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.get(_key_url(key), headers=headers, allow_redirects=False) as resp:
                if resp.status != 200:
                    return None, f"HTTP {resp.status}"
                data = await resp.json()
                record = data.get("key") if isinstance(data, dict) else None
                if not isinstance(record, dict) or record.get("key_value") != key:
                    return None, "unexpected response"
                return record, None
    except Exception as e:
        return None, f"request error: {type(e).__name__}"


def key_expiry(record: dict):
    """(datetime|None, label). Unused first-use keys have no expiry date yet."""
    from datetime import datetime, timezone
    raw = record.get("expires_at")
    if raw:
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt, "expires"
        except ValueError:
            pass
    minutes = record.get("validity_minutes")
    if record.get("expiry_on_first_use") is True and isinstance(minutes, int) and minutes > 0:
        return None, f"unused, {minutes // 1440}d"
    return None, "lifetime"


async def extend_key(key: str, days: int) -> tuple[bool, str]:
    """Add `days` to an existing key and confirm by reading it back. Returns (ok, message)."""
    from datetime import datetime, timedelta, timezone
    headers = _headers()
    if not headers:
        return False, "JUNKIE_API_KEY is not set."
    record, err = await get_key(key)
    if record is None:
        return False, err or "key not found"
    if record.get("is_invalidated") is True:
        return False, "that key has been invalidated"
    delta = timedelta(days=int(days))
    expires, _ = key_expiry(record)
    minutes = record.get("validity_minutes")
    if record.get("expires_at") and expires:
        now = datetime.now(timezone.utc)
        target = {"expires_at": (max(expires, now) + delta).isoformat()}
    elif record.get("expiry_on_first_use") is True and isinstance(minutes, int) and minutes > 0:
        target = {"validity_minutes": minutes + int(days) * 1440}
    else:
        return False, "that key is a lifetime key, nothing to extend"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.put(_key_url(key), json=target, headers=headers, allow_redirects=False) as resp:
                if resp.status != 200:
                    return False, f"HTTP {resp.status}"
    except Exception as e:
        return False, f"request error: {type(e).__name__}"
    after, _ = await get_key(key)
    if after is None:
        return False, "extended, but could not confirm"
    if "expires_at" in target:
        got, _ = key_expiry(after)
        if got is None or abs((got - datetime.fromisoformat(target["expires_at"])).total_seconds()) > 5:
            return False, "provider did not apply the extension"
    elif after.get("validity_minutes") != target["validity_minutes"]:
        return False, "provider did not apply the extension"
    return True, "ok"
