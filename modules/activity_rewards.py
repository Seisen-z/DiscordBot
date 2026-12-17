"""
modules/activity_rewards.py
Random key rewards for genuinely active chat members.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import aiohttp
import discord
from discord.ext import tasks
from discord import app_commands

from modules.utils import load_json, save_json
from modules.junkie_keys import create_key

_bot: discord.ext.commands.Bot | None = None

ACTIVITY_REWARDS_STATS_FILE = "activity_rewards_stats"
ACTIVITY_REWARDS_CONFIG_FILE = "activity_rewards_configs"
ACTIVITY_REWARDS_STATE_FILE = "activity_rewards_states"

DEFAULT_CONFIG = {
    "enabled": True,
    # Milestone rewards: every `small_every` messages -> `small_days` day premium key,
    # every `big_every` messages -> `big_days` day premium key (replaces the small one).
    "small_every": 400,
    "small_days": 3,
    "big_every": 600,
    "big_days": 7,
    "key_pool": "activity_pool",
    "logging_channel_id": None,
}

def _parse_id(val: any) -> int | None:
    try:
        return int(str(val or "").strip())
    except (ValueError, TypeError):
        return None

# OFFICIAL_GUILD_ID removed - configuration is now guild-agnostic via dashboard.

_recent_fingerprints: Dict[str, tuple[str, datetime]] = {}


def _env_bool(name: str, default: bool) -> bool:
    raw = str(os.getenv(name, "")).strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _guild_cfg(guild_id: int) -> dict:
    root = load_json(ACTIVITY_REWARDS_CONFIG_FILE, {})
    if not isinstance(root, dict):
        root = {}
    cfg = root.get(str(guild_id), {})
    if not isinstance(cfg, dict):
        cfg = {}
    merged = {**DEFAULT_CONFIG, **cfg}
    merged["enabled"] = bool(merged.get("enabled", True))

    def _int(name: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(merged.get(name, default))))
        except (TypeError, ValueError):
            return default

    merged["small_every"] = _int("small_every", 400, 1, 100000)
    merged["small_days"] = _int("small_days", 3, 1, 3650)
    merged["big_every"] = _int("big_every", 600, 0, 1000000)  # 0 disables the big tier
    merged["big_days"] = _int("big_days", 7, 1, 3650)
    key_pool = str(merged.get("key_pool", "activity_pool")).strip().lower()
    merged["key_pool"] = key_pool if key_pool in {"activity_pool", "giveaway"} else "activity_pool"

    log_ch = merged.get("logging_channel_id")
    merged["logging_channel_id"] = str(log_ch) if log_ch else None
    
    # Remove old webhook keys if they exist in DB
    for old_key in ["event_webhook_url", "event_webhook_enabled", "event_webhook_retry_count",
                    "min_messages_low", "min_messages_high", "draw_interval_minutes", "cooldown_days",
                    "max_rewards_per_draw", "daily_winner_cap", "weekly_winner_cap", "rng_mode_enabled",
                    "rng_chance_per_message", "min_messages_rng_threshold"]:
        merged.pop(old_key, None)
        
    return merged


def _load_stats() -> dict:
    data = load_json(ACTIVITY_REWARDS_STATS_FILE, {})
    return data if isinstance(data, dict) else {}


def _save_stats(data: dict) -> None:
    save_json(ACTIVITY_REWARDS_STATS_FILE, data)


def _load_state() -> dict:
    data = load_json(ACTIVITY_REWARDS_STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def _save_state(data: dict) -> None:
    save_json(ACTIVITY_REWARDS_STATE_FILE, data)


def _append_reward_history(guild_id: int, event: dict) -> None:
    state = _load_state()
    guild_state = state.get(str(guild_id), {})
    if not isinstance(guild_state, dict):
        guild_state = {}
    history = guild_state.get("reward_history", [])
    if not isinstance(history, list):
        history = []
    history.append(event)
    guild_state["reward_history"] = history[-200:]
    state[str(guild_id)] = guild_state
    _save_state(state)


def _append_reward_audit(guild_id: int, event: dict) -> None:
    """Append action-level audit entries to shared config audit log stream."""
    path = "config_audit_logs"
    root = load_json(path, {})
    if not isinstance(root, dict):
        root = {}
    bucket = root.get(str(guild_id), [])
    if not isinstance(bucket, list):
        bucket = []
    bucket.append(
        {
            "at": _now().isoformat(),
            "guild_id": str(guild_id),
            "module": "activity_rewards_action",
            "changed_keys": [],
            "before": None,
            "after": event,
            "actor_id": event.get("actor_user_id"),
            "actor_name": event.get("actor_name"),
            "actor_token_hash": None,
        }
    )
    root[str(guild_id)] = bucket[-300:]
    save_json(path, root)
    
    # Send embed to logging channel if configured
    if _bot:
        cfg = _guild_cfg(guild_id)
        log_ch_id = cfg.get("logging_channel_id")
        if log_ch_id:
            try:
                log_ch_id = int(log_ch_id)
            except ValueError:
                return
            
            async def _send_log():
                guild = _bot.get_guild(guild_id)
                if not guild:
                    return
                channel = guild.get_channel(log_ch_id)
                if not channel or not isinstance(channel, discord.TextChannel):
                    return
                embed = discord.Embed(
                    title="Activity Reward Event",
                    color=discord.Color.blue(),
                    timestamp=_now()
                )
                
                action = str(event.get("action", ""))
                embed.add_field(name="Action", value=action.replace("_", " ").title(), inline=False)
                
                winner_id = event.get("winner_user_id")
                if winner_id:
                    embed.add_field(name="Winner", value=f"<@{winner_id}>", inline=True)
                
                tier = event.get("tier")
                if tier:
                    embed.add_field(name="Tier", value=str(tier), inline=True)
                    
                reason = event.get("reason")
                if reason:
                    embed.add_field(name="Reason", value=str(reason), inline=True)
                
                try:
                    await channel.send(embed=embed, delete_after=60)
                except discord.HTTPException:
                    pass
            
            asyncio.create_task(_send_log())


def _tier_and_product(days: int = 3) -> tuple[str, str]:
    """Tier id + display name for a premium key lasting `days` days."""
    return f"{days}days", f"{days} Day Premium Key"


def _webhook_url_for_tier(tier: str, key_pool: str) -> str:
    if tier == "weekly":
        if key_pool == "giveaway":
            return str(os.getenv("GIVEAWAY_KEY_WEBHOOK_WEEKLY", "")).strip()
        return str(os.getenv("ACTIVITY_REWARDS_WEBHOOK_WEEKLY", "")).strip()
    if tier == "5days":
        if key_pool == "giveaway":
            return str(os.getenv("GIVEAWAY_KEY_WEBHOOK_WEEKLY", "")).strip()
        return str(os.getenv("ACTIVITY_REWARDS_WEBHOOK_5D", "")).strip()
    return ""


def _parse_key_from_response(text: str) -> Optional[str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        plain = text.strip()
        return plain if plain and "<html" not in plain.lower() else None

    if isinstance(data, dict):
        keys = data.get("keys")
        if isinstance(keys, list) and keys:
            return str(keys[0] or "").strip() or None
        single = data.get("key")
        if single:
            return str(single).strip() or None
    elif isinstance(data, list) and data:
        return str(data[0] or "").strip() or None
    return None


def _days_from_tier(tier: str) -> Optional[int]:
    text = str(tier or "").strip().lower()
    if text == "weekly":
        return 7
    digits = "".join(ch for ch in text if ch.isdigit())
    return int(digits) if digits else None


async def _request_key(product_name: str, tier: str, cfg: dict) -> tuple[Optional[str], Optional[str]]:
    """Create a premium key through the Junkie REST API."""
    days = _days_from_tier(tier)
    if days is None:
        return None, f"Unknown key tier '{tier}'."
    return await create_key(premium=True, days=days)


def _milestone_days(count: int, cfg: dict) -> Optional[int]:
    """Days of premium earned by reaching exactly `count` messages, or None."""
    big = int(cfg.get("big_every", 0) or 0)
    small = int(cfg.get("small_every", 0) or 0)
    if big > 0 and count % big == 0:
        return int(cfg["big_days"])
    if small > 0 and count % small == 0:
        return int(cfg["small_days"])
    return None


def _next_milestone(count: int, cfg: dict) -> tuple[int, int]:
    """(message count, days) of the next reward after `count` messages."""
    n = count + 1
    for _ in range(100000):
        days = _milestone_days(n, cfg)
        if days:
            return n, days
        n += 1
    return n, int(cfg["small_days"])


def _safe_slug(text: str) -> str:
    clean = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(text or ""))
    while "--" in clean:
        clean = clean.replace("--", "-")
    clean = clean.strip("-")
    return clean or "winner"


class ActivityRewardsClaimView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="✅ I have saved my key",
        style=discord.ButtonStyle.success,
        custom_id="activity_rewards_claim_key_button",
    )
    async def claim_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message("❌ This button only works in server key channels.", ephemeral=True)
            return

        state = _load_state()
        guild_state = state.get(str(interaction.guild.id), {})
        if not isinstance(guild_state, dict):
            guild_state = {}
        tracking = guild_state.get("key_claim_tracking", {})
        if not isinstance(tracking, dict):
            tracking = {}

        ticket = tracking.get(str(interaction.channel.id))
        if not isinstance(ticket, dict):
            await interaction.response.send_message("❌ This key ticket is no longer active.", ephemeral=True)
            return

        owner_id = int(ticket.get("user_id", 0) or 0)
        if interaction.user.id != owner_id:
            await interaction.response.send_message("❌ Only the winner can claim this key.", ephemeral=True)
            return

        status = str(ticket.get("claim_status", "pending")).strip().lower()
        if status != "pending":
            await interaction.response.send_message("ℹ️ This key has already been claimed.", ephemeral=True)
            return

        now_utc = _now()
        close_at = now_utc + timedelta(minutes=5)
        ticket["claim_status"] = "claimed"
        ticket["claim_confirmed_at"] = now_utc.isoformat()
        ticket["auto_close_at"] = close_at.isoformat()
        ticket["closed_at"] = None
        ticket["close_reason"] = None
        tracking[str(interaction.channel.id)] = ticket
        guild_state["key_claim_tracking"] = tracking
        state[str(interaction.guild.id)] = guild_state
        _save_state(state)

        embed = interaction.message.embeds[0] if interaction.message and interaction.message.embeds else None
        if embed is not None:
            embed.color = discord.Color.green()
            embed.description = (
                "✅ **Key Claimed Successfully!**\n\n"
                f"{interaction.user.mention}, you confirmed that you saved your key.\n"
                "This channel will close automatically in **5 minutes**."
            )

        disabled_view = ActivityRewardsClaimView()
        for child in disabled_view.children:
            if getattr(child, "custom_id", None) == "activity_rewards_claim_key_button":
                child.disabled = True
                child.label = "✅ Key Claimed"
            elif getattr(child, "custom_id", None) == "activity_rewards_close_channel_button":
                child.disabled = True
        await interaction.response.edit_message(embed=embed, view=disabled_view)
        await interaction.followup.send(
            "🎉 Claim recorded. This key channel will auto-close in 5 minutes.",
            ephemeral=False,
        )

    @discord.ui.button(
        label="🔒 Close Channel",
        style=discord.ButtonStyle.danger,
        custom_id="activity_rewards_close_channel_button",
    )
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message("❌ This button only works in server key channels.", ephemeral=True)
            return

        state = _load_state()
        guild_state = state.get(str(interaction.guild.id), {})
        if not isinstance(guild_state, dict):
            guild_state = {}
        tracking = guild_state.get("key_claim_tracking", {})
        if not isinstance(tracking, dict):
            tracking = {}

        ticket = tracking.get(str(interaction.channel.id))
        if not isinstance(ticket, dict):
            await interaction.response.send_message("❌ This key ticket is no longer active.", ephemeral=True)
            return

        owner_id = int(ticket.get("user_id", 0) or 0)
        is_owner = interaction.user.id == owner_id
        is_admin = interaction.user.guild_permissions.manage_channels
        if not is_owner and not is_admin:
            await interaction.response.send_message("❌ Only the winner or a moderator can close this channel.", ephemeral=True)
            return

        now_utc = _now()
        ticket["claim_status"] = "closed"
        ticket["closed_at"] = now_utc.isoformat()
        ticket["close_reason"] = "manual_close"
        tracking[str(interaction.channel.id)] = ticket
        guild_state["key_claim_tracking"] = tracking
        state[str(interaction.guild.id)] = guild_state
        _save_state(state)

        disabled_view = ActivityRewardsClaimView()
        for child in disabled_view.children:
            child.disabled = True
        await interaction.response.edit_message(view=disabled_view)
        await interaction.followup.send("🔒 Closing channel in 5 seconds...", ephemeral=False)
        await asyncio.sleep(5)
        try:
            await interaction.channel.delete(reason="Activity rewards key channel closed manually")
        except Exception:
            pass


async def _create_activity_reward_key_ticket(
    guild: discord.Guild,
    member: discord.Member,
    *,
    key_value: str,
    tier: str,
    milestone: Optional[int] = None,
) -> tuple[Optional[discord.TextChannel], Optional[str]]:
    from modules.boost import load_boost_config

    cfg_root = load_boost_config()
    guild_cfg = cfg_root.get(str(guild.id), {}) if isinstance(cfg_root, dict) else {}

    category = None
    category_id = int(guild_cfg.get("category_id", 0) or 0)
    if category_id:
        category = guild.get_channel(category_id)
        if category is None:
            try:
                category = await guild.fetch_channel(category_id)
            except Exception:
                category = None

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
        ),
    }
    for raw_role_id in guild_cfg.get("roles", []):
        try:
            role_id = int(raw_role_id)
        except (TypeError, ValueError):
            continue
        role = guild.get_role(role_id)
        if role:
            overwrites[role] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
            )

    base = _safe_slug(member.display_name or member.name)
    channel_name = f"activity-key-{base}"[:95]
    if any(str(ch.name).lower() == channel_name.lower() for ch in guild.text_channels):
        channel_name = f"{channel_name[:86]}-{str(member.id)[-4:]}"

    try:
        ticket_channel = await guild.create_text_channel(
            name=channel_name,
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
            reason=f"Activity rewards key delivery for winner {member.id}",
        )
    except Exception as e:
        return None, f"Failed to create key ticket channel: {e}"

    now_utc = _now()
    embed = discord.Embed(
        title="🎁 Activity Reward Key",
        description=(
            (
                f"Congrats {member.mention}! You reached **{milestone:,} messages** in **{guild.name}** and earned a free premium key.\n\n"
                if milestone
                else f"Congrats {member.mention}! Here is your activity reward from **{guild.name}**.\n\n"
            )
            + "**How to claim:**\n"
            "1) Copy the key\n"
            "2) Save it somewhere safe\n"
            "3) Click **✅ I have saved my key**\n\n"
            "After you claim, this channel auto-closes in **5 minutes**."
        ),
        color=discord.Color.gold(),
        timestamp=now_utc,
    )
    embed.add_field(name="Tier", value=tier, inline=True)
    embed.add_field(name="Your Key", value=f"```{key_value}```", inline=False)
    embed.set_footer(text="Keep this key private and do not share it.")

    claim_view = ActivityRewardsClaimView()
    try:
        sent_message = await ticket_channel.send(
            content=f"{member.mention} 🎉",
            embed=embed,
            view=claim_view,
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )
    except Exception as e:
        return None, f"Created key channel but failed to send key message: {e}"

    state = _load_state()
    guild_state = state.get(str(guild.id), {})
    if not isinstance(guild_state, dict):
        guild_state = {}
    tracking = guild_state.get("key_claim_tracking", {})
    if not isinstance(tracking, dict):
        tracking = {}

    tracking[str(ticket_channel.id)] = {
        "user_id": member.id,
        "channel_id": ticket_channel.id,
        "message_id": sent_message.id,
        "claim_status": "pending",
        "claim_confirmed_at": None,
        "auto_close_at": None,
        "closed_at": None,
        "close_reason": None,
        "created_at": now_utc.isoformat(),
        "key_tier": tier,
    }

    guild_state["key_claim_tracking"] = tracking
    state[str(guild.id)] = guild_state
    _save_state(state)
    return ticket_channel, None


async def _deliver_reward(guild: discord.Guild, user_id: int, tier: str, key_value: str, milestone: Optional[int] = None) -> bool:
    user = guild.get_member(user_id)
    if user is None:
        try:
            user = await guild.fetch_member(user_id)
        except Exception:
            user = None
    if user is None:
        return False

    ticket_channel, err = await _create_activity_reward_key_ticket(guild, user, key_value=key_value, tier=tier, milestone=milestone)
    if ticket_channel is None:
        print(f"[ActivityRewards] Ticket creation failed for guild={guild.id} user={user_id}: {err}")
        return False
    return True


def _update_winner_stats(guild_id: int, user_id: int, milestone: Optional[int] = None) -> None:
    all_stats = _load_stats()
    guild_stats = all_stats.get(str(guild_id), {})
    if not isinstance(guild_stats, dict):
        guild_stats = {}
    row = guild_stats.get(str(user_id), {})
    if not isinstance(row, dict):
        row = {}
    row["last_reward_at"] = _now().isoformat()
    row["total_rewards"] = int(row.get("total_rewards", 0)) + 1
    if milestone is not None:
        row["last_milestone"] = max(int(row.get("last_milestone", 0) or 0), int(milestone))
    guild_stats[str(user_id)] = row
    all_stats[str(guild_id)] = guild_stats
    _save_stats(all_stats)


async def _award_milestone(
    guild: discord.Guild,
    cfg: dict,
    *,
    user_id: int,
    milestone: int,
    days: int,
    reason: str = "milestone",
    actor_user_id: int | None = None,
) -> tuple[bool, str]:
    """Create a `days`-day premium key for reaching `milestone` messages and deliver it."""
    now_utc = _now()
    tier, product = _tier_and_product(days)
    base = {
        "at": now_utc.isoformat(),
        "winner_user_id": str(user_id),
        "tier": tier,
        "milestone": milestone,
        "reason": reason,
    }
    key_value, err = await _request_key(product, tier, cfg)
    if not key_value:
        _append_reward_history(guild.id, {**base, "status": "webhook_failed", "error": str(err or "unknown")})
        return False, str(err or "key request failed")

    delivered = await _deliver_reward(guild, user_id, tier, key_value, milestone=milestone)
    if not delivered:
        _append_reward_history(guild.id, {**base, "status": "ticket_failed"})
        _append_reward_audit(guild.id, {"action": "activity_reward_ticket_failed", "winner_user_id": str(user_id), "tier": tier, "reason": reason})
        return False, "ticket creation failed"

    await asyncio.to_thread(_update_winner_stats, guild.id, user_id, milestone)
    _append_reward_history(guild.id, {**base, "status": "delivered"})
    _append_reward_audit(
        guild.id,
        {
            "action": "activity_reward_delivered",
            "winner_user_id": str(user_id),
            "tier": tier,
            "milestone": milestone,
            "reason": reason,
            "actor_user_id": str(actor_user_id) if actor_user_id else None,
        },
    )
    return True, f"{days}d"


_milestone_locks: Dict[tuple[int, int], asyncio.Lock] = {}
_milestone_retry_after: Dict[tuple[int, int], datetime] = {}
_MAX_MILESTONES_PER_PASS = 5


async def _process_milestones(guild: discord.Guild, user_id: int, *, reason: str = "milestone") -> int:
    """Pay out every milestone the member has reached but not yet been paid for. Returns keys delivered."""
    lock_key = (guild.id, user_id)
    lock = _milestone_locks.setdefault(lock_key, asyncio.Lock())
    if lock.locked():
        return 0
    async with lock:
        cfg = await asyncio.to_thread(_guild_cfg, guild.id)
        if not cfg.get("enabled", True):
            return 0
        retry_after = _milestone_retry_after.get(lock_key)
        if retry_after and _now() < retry_after:
            return 0

        all_stats = await asyncio.to_thread(_load_stats)
        row = (all_stats.get(str(guild.id), {}) or {}).get(str(user_id), {})
        if not isinstance(row, dict):
            return 0
        count = int(row.get("message_count", 0) or 0)

        # Members who existed before milestones: start counting from where they are now,
        # so nobody receives a backlog of keys. Only a crossing from this point on pays out.
        if row.get("last_milestone") is None:
            step = max(1, int(cfg["small_every"]))
            last = ((count - 1) // step) * step if count > 0 else 0
        else:
            last = int(row.get("last_milestone", 0) or 0)

        delivered = 0
        n = last
        end = min(count, last + 10000)
        while n < end and delivered < _MAX_MILESTONES_PER_PASS:
            n += 1
            days = _milestone_days(n, cfg)
            if not days:
                continue
            ok, detail = await _award_milestone(guild, cfg, user_id=user_id, milestone=n, days=days, reason=reason)
            if not ok:
                print(f"[ActivityRewards] Milestone {n} for user={user_id} guild={guild.id} failed: {detail}; retrying in 5 min")
                _milestone_retry_after[lock_key] = _now() + timedelta(minutes=5)
                return delivered
            delivered += 1
            print(f"[ActivityRewards] Delivered {days}d key for {n} messages to user={user_id} guild={guild.id}")

        if delivered == 0 and row.get("last_milestone") is None and last > 0:
            await asyncio.to_thread(_set_last_milestone, guild.id, user_id, last)
        return delivered


def _set_last_milestone(guild_id: int, user_id: int, value: int) -> None:
    all_stats = _load_stats()
    guild_stats = all_stats.setdefault(str(guild_id), {})
    row = guild_stats.setdefault(str(user_id), {})
    if row.get("last_milestone") is None:
        row["last_milestone"] = int(value)
        _save_stats(all_stats)


@tasks.loop(seconds=30)
async def activity_rewards_claim_check():
    if _bot is None:
        return
    state = await asyncio.to_thread(_load_state)
    changed = False
    now_utc = _now()

    for guild_id, guild_state in state.items():
        if not isinstance(guild_state, dict):
            continue
        try:
            gid = int(guild_id)
        except ValueError:
            continue
        guild = _bot.get_guild(gid)
        if guild is None:
            continue

        tracking = guild_state.get("key_claim_tracking", {})
        if not isinstance(tracking, dict):
            continue

        for channel_id, ticket in list(tracking.items()):
            if not isinstance(ticket, dict):
                continue
            status = str(ticket.get("claim_status", "pending")).strip().lower()
            if status != "claimed":
                continue

            close_at = _parse_iso(ticket.get("auto_close_at"))
            if close_at is None or now_utc < close_at:
                continue

            try:
                cid = int(channel_id)
            except ValueError:
                ticket["claim_status"] = "closed"
                ticket["closed_at"] = now_utc.isoformat()
                ticket["close_reason"] = "invalid_channel_id"
                changed = True
                continue

            channel = guild.get_channel(cid)
            if channel is None:
                try:
                    channel = await guild.fetch_channel(cid)
                except Exception:
                    channel = None

            if channel is not None and hasattr(channel, "delete"):
                try:
                    await channel.send(
                        embed=discord.Embed(
                            title="✅ Key Claim Complete",
                            description="This key ticket is now closing. Your claim was already recorded.",
                            color=discord.Color.green(),
                        )
                    )
                except Exception:
                    pass
                
                try:
                    await channel.delete(reason="Activity rewards key claimed - auto close after 5 minutes")
                except Exception:
                    pass

            ticket["claim_status"] = "closed"
            ticket["closed_at"] = now_utc.isoformat()
            ticket["close_reason"] = "claimed_auto_close_5m"
            tracking[channel_id] = ticket
            changed = True

        guild_state["key_claim_tracking"] = tracking
        state[guild_id] = guild_state

    if changed:
        await asyncio.to_thread(_save_state, state)


@activity_rewards_claim_check.before_loop
async def _before_activity_rewards_claim_check():
    if _bot is not None:
        await _bot.wait_until_ready()


async def _track_message_activity(message: discord.Message) -> None:
    if _bot is None:
        return
    if not _env_bool("ACTIVITY_REWARDS_ENABLED", True):
        return
    if not message.guild or message.author.bot:
        return

    content = (message.content or "").strip()
    if len(content) < 8:
        return

    guild_id = message.guild.id
    user_id = message.author.id
    now_utc = _now()

    # Duplicate suppression: ignore repeated same-content bursts.
    fp_key = f"{guild_id}:{user_id}"
    digest = hashlib.sha256(content.lower().encode("utf-8")).hexdigest()
    prev = _recent_fingerprints.get(fp_key)
    if prev and prev[0] == digest and (now_utc - prev[1]) < timedelta(seconds=45):
        return
    _recent_fingerprints[fp_key] = (digest, now_utc)

    all_stats = _load_stats()
    guild_stats = all_stats.get(str(guild_id), {})
    if not isinstance(guild_stats, dict):
        guild_stats = {}
    row = guild_stats.get(str(user_id), {})
    if not isinstance(row, dict):
        row = {}

    minute_bucket = now_utc.strftime("%Y-%m-%dT%H:%M")
    prev_bucket = str(row.get("minute_bucket", ""))
    minute_count = int(row.get("minute_count", 0))
    if prev_bucket != minute_bucket:
        minute_count = 0
    if minute_count >= 12:
        return
    minute_count += 1

    message_count = int(row.get("message_count", 0)) + 1
    day_key = now_utc.date().isoformat()
    active_days = row.get("active_days", [])
    if not isinstance(active_days, list):
        active_days = []
    if day_key not in active_days:
        active_days.append(day_key)
    active_days = sorted(active_days)[-45:]
    daily_counts = row.get("daily_counts", {})
    if not isinstance(daily_counts, dict):
        daily_counts = {}
    daily_counts[day_key] = int(daily_counts.get(day_key, 0) or 0) + 1
    # Keep rolling 45-day activity window.
    daily_counts = {k: v for k, v in daily_counts.items() if k in set(active_days)}

    row.update(
        {
            "message_count": message_count,
            "unique_days": len(active_days),
            "active_days": active_days,
            "last_message_at": now_utc.isoformat(),
            "minute_bucket": minute_bucket,
            "minute_count": minute_count,
            "daily_counts": daily_counts,
        }
    )
    guild_stats[str(user_id)] = row
    all_stats[str(guild_id)] = guild_stats
    _save_stats(all_stats)

    cfg = _guild_cfg(guild_id)
    if cfg.get("enabled", True) and _milestone_pending(message_count, row.get("last_milestone"), cfg):
        asyncio.create_task(_process_milestones(message.guild, user_id))


def _milestone_pending(count: int, last_milestone: Any, cfg: dict) -> bool:
    """Cheap check so we only do work when a milestone has been reached and not yet paid."""
    if last_milestone is None:
        return count % max(1, int(cfg["small_every"])) == 0 or _milestone_days(count, cfg) is not None
    last = int(last_milestone or 0)
    for n in range(last + 1, min(count, last + 5000) + 1):
        if _milestone_days(n, cfg) is not None:
            return True
    return False


def get_activity_rewards_leaderboard(guild_id: int, limit: int = 15) -> list[dict]:
    stats = _load_stats().get(str(guild_id), {})
    if not isinstance(stats, dict):
        return []
    
    guild = _bot.get_guild(guild_id) if _bot else None

    rows: list[dict] = []
    for uid, row in stats.items():
        if not isinstance(row, dict):
            continue
        try:
            user_id = int(uid)
        except ValueError:
            continue
        
        user_name = None
        if guild:
            member = guild.get_member(user_id)
            if member:
                user_name = member.display_name or member.name
        if not user_name and _bot:
            user = _bot.get_user(user_id)
            if user:
                user_name = user.display_name or user.name

        rows.append(
            {
                "user_id": str(user_id),
                "user_name": user_name or "Unknown User",
                "message_count": int(row.get("message_count", 0) or 0),
                "unique_days": int(row.get("unique_days", 0) or 0),
                "total_rewards": int(row.get("total_rewards", 0) or 0),
                "last_message_at": row.get("last_message_at"),
                "last_reward_at": row.get("last_reward_at"),
                "next_milestone": _next_milestone(int(row.get("message_count", 0) or 0), _guild_cfg(guild_id))[0],
            }
        )
    rows.sort(key=lambda r: (r["message_count"], r["unique_days"], r["total_rewards"]), reverse=True)
    return rows[: max(1, min(50, int(limit or 15)))]


# ----- Slash commands: activity leaderboard & user stats -----
activity_group = app_commands.Group(name="activity", description="Activity rewards commands")


@activity_group.command(name="leaderboard", description="Show the activity leaderboard for this server")
@app_commands.describe(limit="How many rows to show (max 50)")
async def activity_leaderboard(interaction: discord.Interaction, limit: int = 15):
    await interaction.response.defer(ephemeral=False)
    limit = max(1, min(50, int(limit or 15)))
    # Per-guild leaderboard only
    if interaction.guild is None:
        await interaction.followup.send("This command must be used in a server.", ephemeral=True)
        return
    rows = get_activity_rewards_leaderboard(interaction.guild.id, limit=limit)
    if not rows:
        await interaction.followup.send("No activity stats available for this server.", ephemeral=True)
        return
    desc_lines = []
    for idx, r in enumerate(rows, start=1):
        name = r.get("user_name") or "Unknown User"
        msgs = r.get('message_count', 0)
        days = r.get('unique_days', 0)
        rewards = r.get('total_rewards', 0)
        desc_lines.append(f"**#{idx}** • {name}\n╰─ `{msgs}` messages • `{days}` days • `{rewards}` rewards")
        
    embed = discord.Embed(
        title=f"Activity Leaderboard — {interaction.guild.name}", 
        description="\n".join(desc_lines), 
        color=discord.Color.blue()
    )
    if interaction.guild.icon:
        embed.set_thumbnail(url=interaction.guild.icon.url)
    embed.set_footer(text=f"Showing top {len(rows)} active members", icon_url=interaction.user.display_avatar.url)
    await interaction.followup.send(embed=embed)


@activity_group.command(name="me", description="Show your activity stats in this server")
async def activity_me(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("This command must be used in a server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    stats = _load_stats().get(str(interaction.guild.id), {})
    row = stats.get(str(interaction.user.id)) if isinstance(stats, dict) else None
    if not row or not isinstance(row, dict):
        await interaction.followup.send("No activity recorded for you in this server.", ephemeral=True)
        return
    msg_count = int(row.get("message_count", 0) or 0)
    unique_days = int(row.get("unique_days", 0) or 0)
    total_rewards = int(row.get("total_rewards", 0) or 0)
    last_msg_iso = row.get("last_message_at")
    last_reward_iso = row.get("last_reward_at")
    
    embed = discord.Embed(
        title=f"👤 Activity Stats — {interaction.user.display_name}", 
        color=discord.Color.blue(),
        timestamp=discord.utils.utcnow()
    )
    embed.set_thumbnail(url=interaction.user.display_avatar.url)
    
    embed.add_field(name="💬 Messages", value=f"`{msg_count}`", inline=True)
    embed.add_field(name="🗓️ Active Days", value=f"`{unique_days}`", inline=True)
    embed.add_field(name="🎁 Rewards", value=f"`{total_rewards}`", inline=True)
    
    if last_msg_iso:
        last_msg_dt = datetime.fromisoformat(last_msg_iso)
        embed.add_field(name="🛰️ Last Message", value=f"<t:{int(last_msg_dt.timestamp())}:R>", inline=False)
    if last_reward_iso:
        last_reward_dt = datetime.fromisoformat(last_reward_iso)
        embed.add_field(name="✨ Last Reward", value=f"<t:{int(last_reward_dt.timestamp())}:R>", inline=False)
        
    embed.set_footer(text=f"Requested by {interaction.user}", icon_url=interaction.user.display_avatar.url)
    await interaction.followup.send(embed=embed, ephemeral=True)


@activity_group.command(name="test", description="Test activity command (shows a sample response)")
async def activity_test(interaction: discord.Interaction):
    # Test flow: request a key and deliver it to the invoking user as a test reward.
    if interaction.guild is None:
        await interaction.response.send_message("This command must be used in a server.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    cfg = _guild_cfg(interaction.guild.id)
    tier, product = _tier_and_product(int(cfg["small_days"]))
    key_value, err = await _request_key(product, tier, cfg)
    if not key_value:
        await interaction.followup.send(f"Test failed: could not request key — {err}", ephemeral=True)
        return

    delivered = await _deliver_reward(interaction.guild, interaction.user.id, tier, key_value)
    if delivered:
        await interaction.followup.send(
            f"Test reward delivered to you in **{interaction.guild.name}**. A private ticket channel was created with the test key.",
            ephemeral=True,
        )
    else:
        await interaction.followup.send("Test failed: could not create key ticket channel for you.", ephemeral=True)


async def manual_reroll_reward(guild: discord.Guild, actor_user_id: int | None = None) -> tuple[bool, str]:
    """Dashboard "retry missed": pay any milestone a member reached but never received (e.g. key API was down)."""
    stats = _load_stats().get(str(guild.id), {})
    if not isinstance(stats, dict):
        return False, "No activity tracked yet."
    for key in list(_milestone_retry_after):
        if key[0] == guild.id:
            _milestone_retry_after.pop(key, None)
    total = 0
    for uid, row in list(stats.items()):
        if not isinstance(row, dict) or row.get("last_milestone") is None:
            continue
        try:
            total += await _process_milestones(guild, int(uid), reason="manual_retry")
        except Exception as e:
            print(f"[ActivityRewards] retry failed for {uid}: {e}")
    if total == 0:
        return False, "No missed rewards to deliver."
    return True, f"Delivered {total} missed reward(s)."


async def manual_revoke_reward(
    guild: discord.Guild,
    target_user_id: int,
    actor_user_id: int | None = None,
) -> tuple[bool, str]:
    state = _load_state()
    guild_state = state.get(str(guild.id), {})
    if not isinstance(guild_state, dict):
        guild_state = {}
    tracking = guild_state.get("key_claim_tracking", {})
    if not isinstance(tracking, dict):
        tracking = {}

    affected = 0
    for channel_id, ticket in list(tracking.items()):
        if not isinstance(ticket, dict):
            continue
        if int(ticket.get("user_id", 0) or 0) != int(target_user_id):
            continue
        status = str(ticket.get("claim_status", "pending")).strip().lower()
        if status in {"closed", "voided", "revoked"}:
            continue
        try:
            cid = int(channel_id)
        except ValueError:
            cid = 0
        if cid:
            channel = guild.get_channel(cid)
            if channel is None:
                try:
                    channel = await guild.fetch_channel(cid)
                except Exception:
                    channel = None
            if channel is not None and hasattr(channel, "delete"):
                try:
                    await channel.delete(reason=f"Activity reward revoked by {actor_user_id or 'system'}")
                except Exception:
                    pass
        ticket["claim_status"] = "revoked"
        ticket["closed_at"] = _now().isoformat()
        ticket["close_reason"] = "manual_revoke"
        tracking[str(channel_id)] = ticket
        affected += 1

    guild_state["key_claim_tracking"] = tracking
    state[str(guild.id)] = guild_state
    _save_state(state)

    _append_reward_history(
        guild.id,
        {
            "at": _now().isoformat(),
            "status": "revoked",
            "winner_user_id": str(target_user_id),
            "reason": "manual_revoke",
            "actor_user_id": str(actor_user_id) if actor_user_id else None,
            "affected_channels": affected,
        },
    )
    _append_reward_audit(
        guild.id,
        {
            "action": "activity_reward_revoked",
            "winner_user_id": str(target_user_id),
            "reason": "manual_revoke",
            "actor_user_id": str(actor_user_id) if actor_user_id else None,
            "affected_channels": affected,
        },
    )
    return True, f"Revoked reward channels: {affected}"


def register(bot: discord.ext.commands.Bot):
    global _bot
    _bot = bot

    async def _activity_rewards_on_message(message: discord.Message):
        await _track_message_activity(message)

    # Use listener to avoid replacing other on_message handlers.
    bot.add_listener(_activity_rewards_on_message, "on_message")
    bot.add_view(ActivityRewardsClaimView())
    try:
        bot.tree.add_command(activity_group)
    except Exception:
        # If command already added or tree not ready, ignore
        pass


