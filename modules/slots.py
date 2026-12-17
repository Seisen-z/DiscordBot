"""
modules/slots.py
777 key-gacha: each member opens their OWN game panel (/slots). Only the owner can
press its buttons. Outcomes are decided server-side before the reels animate.

Rolls are earned, not unlimited:
  - N free rolls per day
  - 1 extra roll every `messages_per_roll` activity messages (from Activity Rewards stats)
  - bonus rolls won in-game
Prizes:
  - 7 7 7   -> a prize of N days (default 7 = 1 week). The winner picks from a dropdown:
               extend one of their existing keys, or get a brand-new key.
  - 🔑 🔑 🔑 -> a smaller prize (default 2 days), same claim dropdown
"""

from __future__ import annotations

import asyncio
import random
import secrets
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands

from modules.utils import load_json, save_json
from modules.junkie_keys import create_key
from modules import slots_art

SLOTS_CONFIG_FILE = "slots_configs"
SLOTS_STATE_FILE = "slots_states"

DEFAULT_CONFIG = {
    "enabled": True,
    "daily_rolls": 1,
    "messages_per_roll": 100,
    "jackpot_chance": 0.002,   # 0.2% per spin
    "key_chance": 0.03,        # 3% per spin to land 🔑🔑🔑
    "pity": 400,               # guaranteed prize after this many spins without one
    "jackpot_days": 7,           # days won on 777
    "key_days": 2,               # days won on 🔑🔑🔑
    "max_keys_per_week": 1,
    "bonus_rolls_on_cap": 5,
    "log_channel_id": None,
    "allowed_channel_ids": [],   # empty = any channel
    "allowed_role_ids": [],      # empty = any member
}

FILLERS = ["🍒", "🍋", "🔔", "⭐", "💎"]
SEVEN = "7️⃣"
KEY = "🔑"

_locks: dict[str, asyncio.Lock] = {}
_rng = secrets.SystemRandom()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cfg(guild_id) -> dict:
    data = load_json(SLOTS_CONFIG_FILE, {})
    row = data.get(str(guild_id), {}) if isinstance(data, dict) else {}
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(row, dict):
        cfg.update({k: row[k] for k in DEFAULT_CONFIG if k in row})
    cfg["jackpot_chance"] = min(max(float(cfg["jackpot_chance"]), 0.0), 1.0)
    cfg["key_chance"] = min(max(float(cfg["key_chance"]), 0.0), 1.0)
    for k in ("daily_rolls", "messages_per_roll", "pity", "key_days", "jackpot_days", "max_keys_per_week", "bonus_rolls_on_cap"):
        cfg[k] = max(0, int(cfg[k] or 0))
    cfg["key_days"] = cfg["key_days"] or 2
    cfg["jackpot_days"] = cfg["jackpot_days"] or 7
    for k in ("allowed_channel_ids", "allowed_role_ids"):
        v = cfg.get(k)
        cfg[k] = [str(x) for x in v if str(x).isdigit()] if isinstance(v, list) else []
    return cfg


def access_error(cfg: dict, member, channel_id) -> str | None:
    """Why this member can't open the machine here, or None if allowed."""
    chans = cfg["allowed_channel_ids"]
    if chans and str(channel_id) not in chans:
        return "🎰 The key machine can't be used in this channel. Try " + ", ".join(f"<#{c}>" for c in chans[:5]) + "."
    roles = cfg["allowed_role_ids"]
    if roles:
        have = {str(r.id) for r in getattr(member, "roles", [])}
        if not have.intersection(roles):
            return "🎰 You need one of these roles to play: " + ", ".join(f"<@&{r}>" for r in roles[:5]) + "."
    return None


def _save_cfg(guild_id, patch: dict) -> dict:
    data = load_json(SLOTS_CONFIG_FILE, {})
    if not isinstance(data, dict):
        data = {}
    row = data.get(str(guild_id), {})
    if not isinstance(row, dict):
        row = {}
    row.update(patch)
    data[str(guild_id)] = row
    save_json(SLOTS_CONFIG_FILE, data)
    return _cfg(guild_id)


def _load_state() -> dict:
    d = load_json(SLOTS_STATE_FILE, {})
    return d if isinstance(d, dict) else {}


def _user_state(state: dict, guild_id, user_id) -> dict:
    g = state.setdefault(str(guild_id), {})
    return g.setdefault(
        str(user_id),
        {
            "day": "", "daily_used": 0, "earned_used": 0, "bonus": 0, "free_boost": 0,
            "pity": 0, "total_spins": 0, "keys_won": 0, "key_times": [],
            "pending_prize": 0, "pending_kind": "", "keys": [],
        },
    )


def _message_count(guild_id, user_id) -> int:
    try:
        from modules.activity_rewards import _load_stats
        row = (_load_stats().get(str(guild_id), {}) or {}).get(str(user_id), {}) or {}
        return int(row.get("message_count", 0) or 0)
    except Exception:
        return 0


def _rolls(cfg: dict, st: dict, guild_id, user_id) -> dict:
    today = _now().strftime("%Y-%m-%d")
    if st.get("day") != today:
        st["day"], st["daily_used"] = today, 0
    daily = max(0, cfg["daily_rolls"] - int(st.get("daily_used", 0)))
    per = cfg["messages_per_roll"]
    earned_total = (_message_count(guild_id, user_id) // per) if per else 0
    earned = max(0, earned_total - int(st.get("earned_used", 0)))
    bonus = int(st.get("bonus", 0))
    return {"daily": daily, "earned": earned, "bonus": bonus, "total": daily + earned + bonus}


def _consume(st: dict, r: dict) -> None:
    if r["daily"] > 0:
        st["daily_used"] = int(st.get("daily_used", 0)) + 1
    elif r["earned"] > 0:
        st["earned_used"] = int(st.get("earned_used", 0)) + 1
    else:
        st["bonus"] = max(0, int(st.get("bonus", 0)) - 1)


def _keys_this_week(st: dict) -> int:
    cutoff = _now() - timedelta(days=7)
    out = []
    for t in st.get("key_times", []):
        try:
            if datetime.fromisoformat(t) > cutoff:
                out.append(t)
        except Exception:
            pass
    st["key_times"] = out
    return len(out)


def _filler_row() -> list[str]:
    return [_rng.choice(FILLERS) for _ in range(3)]


def _decide(cfg: dict, st: dict, boosted: bool = False) -> tuple[str, list[str]]:
    """Returns (outcome, reels). outcome: jackpot | key | pair | miss."""
    chance = cfg["jackpot_chance"]
    pity_hit = cfg["pity"] and int(st.get("pity", 0)) + 1 >= cfg["pity"]
    if pity_hit or _rng.random() < chance:
        return "jackpot", [SEVEN] * 3
    if _rng.random() < cfg["key_chance"]:
        return "key", [KEY] * 3
    reels = _filler_row()
    # near-miss flavour: sometimes show two sevens (never three, never a key triple)
    roll = _rng.random()
    if roll < 0.08:
        reels = [SEVEN, SEVEN, _rng.choice(FILLERS)]
        _rng.shuffle(reels)
        return "pair", reels
    if roll < 0.25:
        sym = _rng.choice(FILLERS)
        reels = [sym, sym, _rng.choice([f for f in FILLERS if f != sym])]
        _rng.shuffle(reels)
        return "pair", reels
    while len(set(reels)) == 1:
        reels = _filler_row()
    return "miss", reels


def _lock(guild_id, user_id) -> asyncio.Lock:
    k = f"{guild_id}:{user_id}"
    lk = _locks.get(k)
    if lk is None:
        lk = _locks[k] = asyncio.Lock()
    return lk


def _blur() -> list[str]:
    return [_rng.choice(FILLERS + [SEVEN, KEY]) for _ in range(3)]


def _days_label(days: int) -> str:
    return "1 week" if days == 7 else (f"{days // 7} weeks" if days % 7 == 0 and days > 7 else f"{days} days")


def _panel_embed(cfg: dict, st: dict, member, guild_id, *, reels=None, note: str = "", color=0x5865F2) -> discord.Embed:
    r = _rolls(cfg, st, guild_id, member.id)
    bonus = r["bonus"]
    lines = []
    if note:
        lines.append(note)
        lines.append("")
    lines.append(f"🎟️ **{r['total']}** rolls left · {r['daily']} daily · {r['earned']} earned · {bonus} bonus")
    pity = cfg["pity"]
    extra = f"🍀 Pity `{int(st.get('pity', 0))}/{pity}`  ·  " if pity else ""
    lines.append(f"{extra}🏆 Won `{int(st.get('keys_won', 0))}`")
    e = discord.Embed(description="\n".join(lines), color=color)
    e.set_author(name=f"{member.display_name}'s key machine", icon_url=member.display_avatar.url)
    e.set_image(url="attachment://slots.png")
    e.set_footer(text=f"7️⃣7️⃣7️⃣ = {_days_label(cfg['jackpot_days'])}  ·  🔑🔑🔑 = {_days_label(cfg['key_days'])}")
    return e


async def _frame(cfg, st, member, guild_id, *, reels=None, locked: int = 3, mode: str = "idle",
                 note: str = "", color=0x5865F2) -> dict:
    """Embed + freshly rendered machine image, as kwargs for edit_message / edit_original_response."""
    reels = reels or [SEVEN, SEVEN, SEVEN]
    buf = await asyncio.to_thread(slots_art.render, reels, locked=locked, mode=mode, days=cfg["jackpot_days"])
    return {
        "embed": _panel_embed(cfg, st, member, guild_id, reels=reels, note=note, color=color),
        "attachments": [discord.File(buf, "slots.png")],
    }


class SlotsView(discord.ui.View):
    def __init__(self, owner: discord.Member, guild_id: int):
        super().__init__(timeout=300)
        self.owner = owner
        self.guild_id = guild_id
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message(
                "🚫 This isn't your game panel. Use `/slots` to open your own.", ephemeral=True
            )
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    @discord.ui.button(label="Spin", emoji="🎰", style=discord.ButtonStyle.success)
    async def spin(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = _cfg(self.guild_id)
        lk = _lock(self.guild_id, self.owner.id)
        if lk.locked():
            await interaction.response.send_message("⏳ Reels are still spinning.", ephemeral=True)
            return
        async with lk:
            if not cfg["enabled"]:
                await interaction.response.send_message("The key machine is disabled.", ephemeral=True)
                return
            denied = access_error(cfg, interaction.user, interaction.channel_id)
            if denied:
                await interaction.response.send_message(denied, ephemeral=True)
                return
            state = _load_state()
            st = _user_state(state, self.guild_id, self.owner.id)
            if int(st.get("pending_prize", 0)) > 0:
                save_json(SLOTS_STATE_FILE, state)
                await _show_claim(interaction, cfg, self.owner, self.guild_id, edit=True)
                return
            r = _rolls(cfg, st, self.guild_id, self.owner.id)
            if r["total"] <= 0:
                save_json(SLOTS_STATE_FILE, state)
                await interaction.response.send_message(
                    f"❌ No rolls left. You get {cfg['daily_rolls']} per day and 1 per "
                    f"{cfg['messages_per_roll']} messages you chat.",
                    ephemeral=True,
                )
                return

            outcome, reels = _decide(cfg, st)
            _consume(st, r)
            st["total_spins"] = int(st.get("total_spins", 0)) + 1
            st["pity"] = int(st.get("pity", 0)) + 1

            note, color = "", 0x5865F2
            award_key = False
            if outcome == "jackpot":
                if cfg["max_keys_per_week"] and _keys_this_week(st) >= cfg["max_keys_per_week"]:
                    st["bonus"] = int(st.get("bonus", 0)) + cfg["bonus_rolls_on_cap"]
                    st["pity"] = 0
                    note = (f"**JACKPOT!** Weekly key limit reached, so you got "
                            f"**+{cfg['bonus_rolls_on_cap']} bonus rolls** instead.")
                    color = 0xF1C40F
                else:
                    award_key = True
                    st["pity"] = 0
                    st["pending_prize"] = cfg["jackpot_days"]
                    st["pending_kind"] = "jackpot"
                    color = 0xF1C40F
                    note = f"**JACKPOT!** You won **{_days_label(cfg['jackpot_days'])}** of premium!"
            elif outcome == "key":
                award_key = True
                st["pending_prize"] = cfg["key_days"]
                st["pending_kind"] = "key"
                color = 0x2ECC71
                note = f"**KEY WIN!** You won **{_days_label(cfg['key_days'])}** of premium!"
            elif outcome == "pair":
                note = "😮 **So close…**"
            else:
                note = "**No luck. Spin again!**"
            save_json(SLOTS_STATE_FILE, state)

        # Animate (state already saved, so closing/aborting can't change the result).
        spin_note = "🎰 **Spinning…**"
        await interaction.response.edit_message(
            **await _frame(cfg, st, self.owner, self.guild_id, reels=_blur(), locked=0, mode="spin", note=spin_note),
            view=None,
        )
        try:
            for shown, locked in ((_blur(), 0), (reels, 1), (reels, 2)):
                await interaction.edit_original_response(
                    **await _frame(cfg, st, self.owner, self.guild_id, reels=shown, locked=locked,
                                   mode="spin", note=spin_note)
                )
                await asyncio.sleep(0.25)
        except Exception:
            pass

        if award_key:
            # Prize is already saved as pending, so closing the panel never loses it.
            await _show_claim(interaction, cfg, self.owner, self.guild_id, edit=False, note=note, reels=reels)
            return

        try:
            await interaction.edit_original_response(
                **await _frame(cfg, st, self.owner, self.guild_id, reels=reels, mode={"jackpot": "win", "key": "key", "pair": "pair"}.get(outcome, "miss"),
                               note=note, color=color),
                view=self)
        except Exception:
            pass

    @discord.ui.button(label="My rolls", emoji="📊", style=discord.ButtonStyle.secondary)
    async def rolls(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = _cfg(self.guild_id)
        state = _load_state()
        st = _user_state(state, self.guild_id, self.owner.id)
        save_json(SLOTS_STATE_FILE, state)
        await interaction.response.edit_message(
            **await _frame(cfg, st, self.owner, self.guild_id), view=self
        )

    @discord.ui.button(label="Close", emoji="✖️", style=discord.ButtonStyle.danger)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Game closed.", embed=None, attachments=[], view=None)


def _mask(key: str) -> str:
    return f"{key[:4]}…{key[-4:]}" if len(key) > 10 else key


def _owned_keys(guild_id, user_id, st: dict) -> list[str]:
    """Keys this member owns that the bot knows about: slots wins + their boost key."""
    out = [k["key"] for k in st.get("keys", []) if isinstance(k, dict) and k.get("key")]
    try:
        from modules.boost import load_boost_config
        claim = (load_boost_config().get(str(guild_id), {}).get("key_claims", {}) or {}).get(str(user_id))
        if isinstance(claim, dict) and claim.get("key") and claim.get("revocation_status") not in ("pending", "revoked"):
            out.append(claim["key"])
    except Exception:
        pass
    seen, uniq = set(), []
    for k in reversed(out):  # newest first
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    return uniq[:24]


async def _describe_keys(keys: list[str]) -> list[tuple[str, str]]:
    """[(key, label)] for keys that still exist, are valid and can be extended."""
    from modules.junkie_keys import get_key, key_expiry
    records = await asyncio.gather(*(get_key(k) for k in keys), return_exceptions=True)
    now = _now()
    rows = []
    for k, res in zip(keys, records):
        if isinstance(res, Exception) or res[0] is None:
            continue
        rec = res[0]
        if rec.get("is_invalidated") is True or rec.get("is_premium") is not True:
            continue  # only premium keys can be extended
        exp, label = key_expiry(rec)
        if exp is not None:
            left = exp - now
            label = "expired" if left.total_seconds() <= 0 else (
                f"{left.days}d {left.seconds // 3600}h left" if left.days else f"{left.seconds // 3600}h left")
        if label == "lifetime":
            continue
        rows.append((k, label))
    return rows


class ClaimView(discord.ui.View):
    def __init__(self, owner, guild_id: int, days: int, rows: list[tuple[str, str]]):
        super().__init__(timeout=600)
        self.owner, self.guild_id, self.days, self.rows = owner, guild_id, days, rows
        opts = [discord.SelectOption(
            label=f"New key (+{days} days)", value="new", emoji="🆕", description="Get a brand-new key")]
        for i, (k, label) in enumerate(rows):
            opts.append(discord.SelectOption(
                label=f"Extend {_mask(k)}", value=f"k{i}", emoji="⏫",
                description=f"{label}  →  +{days} days"[:100]))
        sel = discord.ui.Select(placeholder=f"Claim your +{days} days…", options=opts, min_values=1, max_values=1)
        sel.callback = self._picked
        self.add_item(sel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message("🚫 This isn't your prize.", ephemeral=True)
            return False
        return True

    async def _picked(self, interaction: discord.Interaction):
        from modules.junkie_keys import extend_key
        choice = interaction.data["values"][0]
        cfg = _cfg(self.guild_id)
        async with _lock(self.guild_id, self.owner.id):
            state = _load_state()
            st = _user_state(state, self.guild_id, self.owner.id)
            days = int(st.get("pending_prize", 0))
            if days <= 0:
                await interaction.response.edit_message(content="Prize already claimed.", embed=None, view=None)
                return
            await interaction.response.defer()
            if choice == "new":
                key, err = await create_key(premium=True, days=days)
                ok, detail = bool(key), err or ""
            else:
                key = self.rows[int(choice[1:])][0]
                ok, detail = await extend_key(key, days)
            if not ok:
                print(f"[Slots] claim failed guild={self.guild_id} user={self.owner.id}: {detail}")
                await interaction.followup.send(
                    f"⚠️ Couldn't apply it right now ({detail}). Your prize is still saved, pick again.",
                    ephemeral=True)
                return
            # Re-load latest state so concurrent spins/claims by other users are not overwritten.
            state = _load_state()
            st = _user_state(state, self.guild_id, self.owner.id)
            won_kind = st.get("pending_kind") or "777"
            st["pending_prize"] = 0
            st["keys_won"] = int(st.get("keys_won", 0)) + 1
            if won_kind != "key":  # only 777 wins count toward the weekly cap
                st.setdefault("key_times", []).append(_now().isoformat())
            st["pending_kind"] = ""
            if choice == "new":
                st.setdefault("keys", []).append({"key": key, "days": days, "at": _now().isoformat()})
            save_json(SLOTS_STATE_FILE, state)

        if choice == "new":
            body = (f"🎰 **Your new {days}-day premium key:**\n||`{key}`||\n"
                    "Redeem it on the website. Don't share it.")
            summary = f"🆕 New **{days}-day** key created. It's in the message below (only you can see it)."
        else:
            body = f"🎰 Extended `{_mask(key)}` by **+{days} days**."
            summary = f"⏫ `{_mask(key)}` extended by **+{days} days**."
        view = SlotsView(self.owner, self.guild_id)
        view.message = interaction.message
        await interaction.edit_original_response(
            **await _frame(cfg, st, self.owner, self.guild_id, note=summary, color=0x2ECC71), view=view)
        try:
            await interaction.followup.send(body, ephemeral=True)
        except Exception:
            pass
        if choice == "new":
            try:
                await self.owner.send(body)
            except Exception:
                pass
        ch_id = cfg.get("log_channel_id")
        ch = interaction.guild.get_channel(int(ch_id)) if (ch_id and interaction.guild) else None
        if ch:
            try:
                win_label = "🔑🔑🔑" if won_kind == "key" else "777"
                await ch.send(f"🎰 {self.owner.mention} hit **{win_label}** and claimed **+{days} days** "
                              f"({'a new key' if choice == 'new' else 'a key extension'})!")
            except Exception:
                pass


async def _show_claim(interaction, cfg, owner, guild_id, *, edit: bool, note: str = "", reels=None):
    state = _load_state()
    st = _user_state(state, guild_id, owner.id)
    days = int(st.get("pending_prize", 0))
    rows = await _describe_keys(_owned_keys(guild_id, owner.id, st))
    view = ClaimView(owner, guild_id, days, rows)
    kw = await _frame(cfg, st, owner, guild_id, reels=reels or [SEVEN] * 3, mode="win",
                      note=(note + "\n" if note else "") + "🎁 **Choose how to claim it** below.", color=0xF1C40F)
    if edit:
        await interaction.response.edit_message(**kw, view=view)
    else:
        await interaction.edit_original_response(**kw, view=view)


def _register_commands(bot):
    @bot.tree.command(name="slots", description="Open your own 777 key machine")
    @app_commands.guild_only()
    async def slots(interaction: discord.Interaction):
        cfg = _cfg(interaction.guild_id)
        if not cfg["enabled"]:
            await interaction.response.send_message("The key machine is disabled on this server.", ephemeral=True)
            return
        denied = access_error(cfg, interaction.user, interaction.channel_id)
        if denied:
            await interaction.response.send_message(denied, ephemeral=True)
            return
        state = _load_state()
        st = _user_state(state, interaction.guild_id, interaction.user.id)
        save_json(SLOTS_STATE_FILE, state)
        if int(st.get("pending_prize", 0)) > 0:
            await interaction.response.defer()
            await _show_claim(interaction, cfg, interaction.user, interaction.guild_id, edit=False)
            return
        view = SlotsView(interaction.user, interaction.guild_id)
        kw = await _frame(cfg, st, interaction.user, interaction.guild_id)
        await interaction.response.send_message(embed=kw["embed"], file=kw["attachments"][0], view=view)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass

    @bot.tree.command(name="slots_setup", description="Configure the 777 key machine")
    @app_commands.describe(
        enabled="Turn the machine on or off",
        daily_rolls="Free rolls per member per day",
        messages_per_roll="Messages needed for one extra roll (0 = off)",
        jackpot_percent="777 chance per spin, in percent (e.g. 0.2)",
        key_percent="🔑🔑🔑 chance per spin, in percent (e.g. 3)",
        jackpot_days="Days won on 777 (7 = 1 week)",
        key_days="Days won on 🔑🔑🔑 (e.g. 2)",
        pity="Guaranteed 777 after this many spins without one (0 = off)",
        max_keys_per_week="Max 777 wins one member can get per week (0 = unlimited)",
        log_channel="Where to announce winners",
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def slots_setup(
        interaction: discord.Interaction,
        enabled: bool | None = None,
        daily_rolls: app_commands.Range[int, 0, 50] | None = None,
        messages_per_roll: app_commands.Range[int, 0, 100000] | None = None,
        jackpot_percent: app_commands.Range[float, 0.0, 100.0] | None = None,
        key_percent: app_commands.Range[float, 0.0, 100.0] | None = None,
        jackpot_days: app_commands.Range[int, 1, 365] | None = None,
        pity: app_commands.Range[int, 0, 10000] | None = None,
        key_days: app_commands.Range[int, 1, 365] | None = None,
        max_keys_per_week: app_commands.Range[int, 0, 50] | None = None,
        log_channel: discord.TextChannel | None = None,
    ):
        patch = {}
        if enabled is not None: patch["enabled"] = enabled
        if daily_rolls is not None: patch["daily_rolls"] = daily_rolls
        if messages_per_roll is not None: patch["messages_per_roll"] = messages_per_roll
        if jackpot_percent is not None: patch["jackpot_chance"] = jackpot_percent / 100.0
        if key_percent is not None: patch["key_chance"] = key_percent / 100.0
        if jackpot_days is not None: patch["jackpot_days"] = jackpot_days
        if pity is not None: patch["pity"] = pity
        if key_days is not None: patch["key_days"] = key_days
        if max_keys_per_week is not None: patch["max_keys_per_week"] = max_keys_per_week
        if log_channel is not None: patch["log_channel_id"] = log_channel.id
        cfg = _save_cfg(interaction.guild_id, patch) if patch else _cfg(interaction.guild_id)
        await interaction.response.send_message(
            "🎰 **777 Key Machine**\n"
            f"Enabled: **{cfg['enabled']}** · Daily rolls: **{cfg['daily_rolls']}** · "
            f"1 roll / **{cfg['messages_per_roll']}** msgs\n"
            f"777: **{cfg['jackpot_chance'] * 100:.2f}%** → **{cfg['jackpot_days']}d** · "
            f"🔑🔑🔑: **{cfg['key_chance'] * 100:.2f}%** → **{cfg['key_days']}d**\n"
            f"Pity: **{cfg['pity']}** · 777 weekly cap: **{cfg['max_keys_per_week']}**\n"
            "Log channel: " + (f"<#{cfg['log_channel_id']}>" if cfg["log_channel_id"] else "none"),
            ephemeral=True,
        )


def register(bot):
    _register_commands(bot)
