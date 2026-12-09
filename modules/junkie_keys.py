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
