###############################################
#         DUCK COLLECTION SYSTEM             #
###############################################
# A standalone gacha/collection feature, unrelated to the Fortnite side of
# the bot. Lives entirely in this file and is loaded into the main bot as a
# Cog. Shares the main bot's Postgres connection pool (see fortnite_bot.py)
# but keeps its own state and its own storage keys in the same key/value
# bot_state table: 'duck_index', 'duck_users', 'duck_config', 'duck_stats'.
#
# HOW A DROP WORKS:
# A drop is fully public — the bot posts a normal message in the channel
# ("🥚 Alex found an egg!") with "Hatch" and "Inventory" buttons attached
# right away. Only the person who found it can press them (everyone else
# gets a quiet ephemeral "not yours" notice). Whichever button they press
# edits that same message in place with the outcome — no private/ephemeral
# step, no DMs.
#
# ALL staff/config actions live behind the single /editor command (a
# dropdown menu), mirroring the Fortnite side's /settings command. There
# are no separate /duckadd, /duckon, etc. slash commands anymore.

import re
import json
import time
import random
import uuid
import asyncio
from datetime import datetime, timezone, timedelta, date
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks


###############################################
#                CONSTANTS                   #
###############################################

RARITY_ORDER = ["common", "rare", "legendary", "divine", "secret", "quackpot"]

RARITY_WEIGHTS = {
    "common": 60.0,
    "rare": 25.0,
    "legendary": 10.0,
    "divine": 3.0,
    "secret": 1.5,
    "quackpot": 0.5,
}

RARITY_DISPLAY = {
    "common": "Common",
    "rare": "Rare",
    "legendary": "Legendary",
    "divine": "Divine",
    "secret": "Secret",
    "quackpot": "Quackpot",
}

DUPLICATE_BONUS_CHANCE = 0.15  # 15% extra egg on a duplicate hatch
MAX_HATCH_PER_COMMAND = 250    # hard cap per /hatch (including "all")
# --- Fresh / rotten / error eggs ---
ROT_AFTER_SECONDS = 48 * 3600       # base life before a fresh egg is eligible to rot
ROT_CHECK_INTERVAL = 12 * 3600      # at most one rot pass per user per 12h
# Each rot pass: ~10% of eligible fresh eggs, clamped to [MIN, MAX]
ROT_PER_CHECK_PCT = 0.10
ROT_PER_CHECK_MIN = 5
ROT_PER_CHECK_MAX = 20
# Daily qualifying-message thresholds (Eastern) → extra life that day only
# 0–9: +0h | 10–29: +12h | 30–99: +24h | 100+: +36h
ROT_MSG_BONUS_HOURS = [
    (100, 36),
    (30, 24),
    (10, 12),
    (0, 0),
]
# Error *egg item* gain — absolute chances (random.random()), NOT table weights.
# ERROR duck pool uses table weight ERROR_WEIGHT (0.1 vs ~100) ≈ 0.1% of fresh hatches.
ERROR_EGG_GAIN_CHANCE = 0.0005           # 0.05% on fresh — slightly harder than ~0.1% error pool
ERROR_EGG_GAIN_CHANCE_ROTTEN = 0.00005   # 0.005% on rotten — extreme
ROTTEN_RARITY_WEIGHTS = {
    # Noticeably worse than fresh — mass dumped into common
    "common": 88.0,
    "rare": 9.0,
    "legendary": 2.2,
    "divine": 0.55,
    "secret": 0.2,
    "quackpot": 0.05,
}
ERROR_WEIGHT_ROTTEN = 0.005         # rotten only — far below quackpot; Error Mode never boosts this
ERROR_WEIGHT_ERROR_EGG = 0.05       # reserved; error eggs only roll the error duck pool
DROP_COOLDOWN_SECONDS = 60     # 1 minute between roll attempts, per user
DROP_MIN_CONTENT_LENGTH = 8    # letters/digits only — spaces & symbols don't count
CLAIM_TIMEOUT_SECONDS = 600    # 10 minutes before an unclaimed drop expires
# Channel renames (PATCH) are strictly rate-limited by Discord (~2/10min per
# channel). Only attempt updates at these Eastern minutes so we never share
# the :00 / :30 windows used by external Shortcuts renames.
EGG_COUNTER_ALLOWED_MINUTES = (7, 22, 37, 52)  # ~15 min apart, clear of :00 and :30
EGG_COUNTER_MIN_SECONDS_BETWEEN_EDITS = 600  # hard floor between renames of the same VC

# --- Environment: today's drop odds fluctuate, picked once per day ---
ENVIRONMENT_MIN_CHANCE = 6.0
ENVIRONMENT_MAX_CHANCE = 15.0
# Triangular distribution peaked at the low end — most days land near 6%,
# 15% is a genuinely rare high.

# --- Eggs per drop: 5–10, weighted (sums to 100). ---
EGG_COUNT_WEIGHTS = [
    (5, 50.0),   # typical
    (6, 25.0),
    (7, 12.0),
    (8, 7.0),
    (9, 4.0),
    (10, 2.0),  # rare high day
]

# Winter event weather bands (while Naughty vs Nice is live)
WINTER_MIN_CHANCE = 10.0
WINTER_MAX_CHANCE = 15.0
WINTER_EGG_MIN = 5
WINTER_EGG_MAX = 15

# 12 days leading up to Christmas Day 2026 (Eastern). Miss a day = no catch-up.
ADVENT_START = date(2026, 12, 13)
ADVENT_END = date(2026, 12, 24)

# --- Karma ---
HEART_EMOJI_ID = 1295255068483784786  # <:D_ZLove:...>
WAVE_EMOJI = "👋"  # unicode, not a custom emoji — matched by name, not ID
KARMA_PER_EGG = 10
REACTION_KARMA_WINDOW_SECONDS = 60 * 60   # heart/wave reactions must land within 1 hour of the post
WELCOME_WINDOW_SECONDS = 30 * 60          # welcome must happen within 30 min of the join
GM_PATTERN = re.compile(r"\b(gm|good\s?morning)\b", re.IGNORECASE)
WELCOME_PATTERN = re.compile(r"\bwelcome\b", re.IGNORECASE)

# Old internal rarity keys, kept only so load_duck_state() can migrate any
# ducks saved before this rename. Nothing else in the file should ever
# reference these two strings again.
LEGACY_RARITY_RENAMES = {"mythic": "divine", "ghost": "quackpot"}


def format_rarity_percent(r: str) -> str:
    w = RARITY_WEIGHTS[r]
    return f"{int(w)}%" if w == int(w) else f"{w}%"


def rarity_header(r: str) -> str:
    return f"{RARITY_DISPLAY[r]} ({format_rarity_percent(r)})"


# How much of a "win" a hatch announcement should feel like, scaled to how
# hard the rarity actually is to get. Common barely registers; Quackpot
# gets the full fanfare treatment.
# Solo-hatch hype: one line, only the duck emoji. Text decor scales with rarity.
HYPE_STYLE = {
    "common": {
        "color": discord.Color.light_grey(),
        "banner": "{emoji} {mention} hatched **{title}**.",
    },
    "rare": {
        "color": discord.Color.blue(),
        "banner": "{emoji} {mention} hatched **{title}**!",
    },
    "legendary": {
        "color": discord.Color.gold(),
        "banner": "✦ {emoji} {mention} hatched **{title}**! ✦",
    },
    "divine": {
        "color": discord.Color.purple(),
        "banner": "✧ {emoji} {mention} hatched **{title}**!! ✧",
    },
    "secret": {
        "color": discord.Color.red(),
        "banner": "◆ {emoji} {mention} uncovered **{title}**!! ◆",
    },
    "quackpot": {
        "color": discord.Color.dark_purple(),
        "banner": "◈ {emoji} {mention} hit the Quackpot — **{title}**!!! ◈",
    },
}

# Overrides rarity hype when the duck is flagged ERROR:404
ERROR_HYPE_STYLE = {
    "color": discord.Color.from_str("#000000"),
    "banner": "✵ {emoji} {mention} glitched **{title}** ✵",
}


def hype_for_hatch(duck_id: str, rarity: str) -> dict:
    """Pick solo-hatch banner + color; ERROR ducks get the glitch treatment."""
    duck = duck_index.get(duck_id) or {}
    if duck.get("is_error"):
        return ERROR_HYPE_STYLE
    return HYPE_STYLE.get(rarity, HYPE_STYLE["common"])


###############################################
#          STATE (Postgres-backed)           #
###############################################
# duck_index[duck_id] = {
#   "title": str, "emoji": str, "rarity": str,
#   "active": bool, "limited_until": float | None (unix timestamp),
#   "is_error": bool  — ERROR:404 flag. Keeps its normal "rarity" for
#   display purposes (so /collection groups it exactly where it'd
#   otherwise belong), but rolls against a separate hidden pool instead
#   of its assigned tier's odds, and is excluded from /hatchpool and
#   /index entirely. Never settable at creation — only via /error.
# }
duck_index = {}

# duck_series[casefold_name] = {
#   "name": str,           # display name (first casing used)
#   "duck_ids": [str, ...],
# }
# A duck may appear in multiple series. Empty series are deleted automatically.
duck_series: dict = {}
# Manual display order for series (casefold keys). Series not listed here
# append after, sorted by created_at (oldest → newest so new ones land at the end).
series_order: list = []

# duck_users[discord_id] = {
#   "inventory": int, "collection": [duck_id, ...], "last_roll_check_ts": float
# }
duck_users = {}

# duck_config[guild_id] = {
#   "hatching_enabled": bool, "egg_counter_channel_id": int | None,
#   "air_drop_channel_id": int | None, "air_drops_enabled": bool,
#   "duck_giving_enabled": bool,  # /give transfers (50/50; fail = duck runs away)
# }
duck_config = {}

# air_drop_state[guild_id] = {
#   "active": None | {
#     "channel_id": int, "message_id": int, "target": int, "eggs": int,
#     "created_at": float, "progress": {discord_id: int}
#   },
#   "next_drop_at": float | None,
# }
air_drop_state: dict = {}

AIR_DROP_IMAGE_URL = (
    "https://cdn.discordapp.com/attachments/1055252004114546799/"
    "1548518103674265610/Egg_drop.png"
    "?ex=6aa7595d&is=6aa607dd&hm=11bb1f1bf260dd16e22a22aa251c076bc24653bd4fdb7355a137c96710e35600&"
)
# Quiet tier (default when chat is cold)
AIR_DROP_QUIET_MIN = 1 * 60 * 60      # 1 hour
AIR_DROP_QUIET_MAX = 3 * 60 * 60      # 3 hours
# Warm tier
AIR_DROP_WARM_MIN = 30 * 60           # 30 minutes
AIR_DROP_WARM_MAX = 1 * 60 * 60       # 1 hour
# Hot tier
AIR_DROP_HOT_MIN = 10 * 60            # 10 minutes
AIR_DROP_HOT_MAX = 30 * 60            # 30 minutes
AIR_DROP_HEAT_WINDOW = 15 * 60        # look back 15 minutes
AIR_DROP_WARM_MSGS = 3
AIR_DROP_WARM_USERS = 2
AIR_DROP_HOT_MSGS = 4
AIR_DROP_HOT_USERS = 3
AIR_DROP_EXPIRY_SECONDS = 30 * 60     # unclaimed drops expire
AIR_DROP_TARGET_MIN = 2
AIR_DROP_TARGET_MAX = 3
AIR_DROP_EGGS_MIN = 5
AIR_DROP_EGGS_MAX = 30
# Winner slots per drop: 1 / 2 / 3
AIR_DROP_SLOT_WEIGHTS = [(1, 50), (2, 35), (3, 15)]
# Unicode-only emojis for reaction air drops (no custom server emojis)
AIR_DROP_REACTION_EMOJIS = [
    # original set
    "🥚", "🎯", "🪂", "🦆", "⭐", "🔥", "💫", "🎉", "🍀", "💎",
    "⚡", "🌟", "🎁", "🏆", "✨", "🎈", "🔔", "🌙", "☀️", "🌈",
    # nature / weather
    "🌊", "🌸", "🌿", "🍂", "🍁", "🌻", "🌼", "🌺", "🌴",
    "🌵", "🍄", "🌍", "🪐", "☄️", "❄️", "💧", "🌪️", "⛅", "🌤️",
    # animals
    "🐸", "🦊", "🐺", "🐯", "🦁", "🐼", "🐨", "🐰", "🦉", "🐧",
    "🐢", "🐙", "🦋", "🐝", "🐞", "🐠", "🐡", "🦈", "🦢", "🦩",
    # food
    "🍎", "🍊", "🍋", "🍌", "🍉", "🍇", "🍓", "🍒", "🍑", "🥭",
    "🍕", "🍔", "🌮", "🍣", "🍩", "🍪", "🎂", "🧁", "🍫", "🍿",
    # objects / symbols
    "🎵", "🎮", "🎲", "🧩", "🎨", "🎭", "🎬", "🎤", "🎧", "🎷",
    "🚀", "✈️", "🚗", "⛵", "🏠", "🏰", "⛺", "🗼", "🗽", "🌋",
    "💡", "🔑", "🧲", "🧰", "⚙️", "🛡️", "🗡️", "🏹", "💣", "🔮",
    # faces / hands
    "😎", "🤠", "🥳", "😇", "🤓", "👻", "🤖", "👽", "🎃", "💀",
    "👍", "👏", "🙌", "🤝", "💪", "👀", "🧠", "💥", "💢", "💯",
]
_emoji_seen = set()
AIR_DROP_REACTION_EMOJIS = [
    e for e in AIR_DROP_REACTION_EMOJIS if not (e in _emoji_seen or _emoji_seen.add(e))
]
# Back-compat aliases used by older comments / any stragglers
AIR_DROP_MIN_INTERVAL = AIR_DROP_QUIET_MIN
AIR_DROP_MAX_INTERVAL = AIR_DROP_QUIET_MAX

# duck_stats = {"total_dropped": int}  — global count of eggs that have
# ever spawned in the pond (i.e. successful passive-chat drops).
duck_stats = {"total_dropped": 0}

# pending_invite_karma[str(new_member_id)] = str(inviter_id)  — set on join,
# consumed (and karma awarded) the moment that new member sends their first
# message. Persisted so a restart between join and first message doesn't
# lose the credit.
pending_invite_karma = {}

# pending_gifts[gift_id] = {
#   "giver_id": str, "target_id": str, "amount": int,
#   "created_at": float, "giver_color": int | None
# }
# Eggs are removed from the giver immediately and held here until the
# target accepts (loss rolled on accept), declines (full refund), or the
# offer expires after GIFT_EXPIRY_SECONDS (full refund).
GIFT_EXPIRY_SECONDS = 48 * 60 * 60
pending_gifts = {}

# Live ground drops eligible for ⏪ (message_id → EggDropView)
active_egg_drops: dict[int, object] = {}
# Recently finished air drops still within expiry window for ⏪ clone
# message_id -> snapshot dict (same fields as an active air drop)
recent_air_drops: dict[int, dict] = {}

# redeem_codes[code] = {
#   "eggs": int, "duck_ids": [duck_id, ...],
#   "expires_at": float | None, "redeemed_by": [discord_id, ...],
#   "max_uses": int | None  — None = unlimited (until expiry)
# }
redeem_codes = {}

# Crown role: duck_config[guild_id]["crown_role_id"] + "crown_last_paid_date" (YYYY-MM-DD in US/Eastern)
CROWN_ROLE_EGGS = 5

# nest_state[guild_id] = {
#   "pool_total": int (always starts at 8),
#   "entries": {discord_id: eggs_donated_this_cycle},
#   "last_reset_week": "2026-W32" | None  — guards against double-firing
#   "last_winner_id": str | None  — blocked from entering the following week
# }
NEST_BASELINE = 8
NEST_BASE_CAP = 250  # solo entrant cap; +250 per additional unique participant
nest_state = {}


def get_nest_state(guild_id: str) -> dict:
    state = nest_state.setdefault(guild_id, {"pool_total": NEST_BASELINE, "entries": {}, "last_reset_week": None})
    state.setdefault("pool_total", NEST_BASELINE)
    state.setdefault("entries", {})
    state.setdefault("last_reset_week", None)
    state.setdefault("last_winner_id", None)
    return state


def nest_participant_count(state: dict) -> int:
    """Unique members with at least one entry this cycle."""
    return sum(1 for v in (state.get("entries") or {}).values() if int(v or 0) > 0)


def nest_individual_cap(state: dict, *, including_new: bool = False) -> int:
    """Cap per person. Solo = 250; each additional unique participant raises it by 250.

    including_new: count a brand-new entrant that isn't in entries yet.
    """
    n = nest_participant_count(state)
    if including_new:
        n += 1
    return NEST_BASE_CAP * max(1, n)


def is_nest_last_winner(state: dict, discord_id: str) -> bool:
    last = state.get("last_winner_id")
    return bool(last) and str(last) == str(discord_id)


def is_nest_enabled(guild_id: str) -> bool:
    return bool(duck_config.get(str(guild_id), {}).get("nest_enabled", True))


def refund_nest_donations(guild_id: str) -> tuple[int, int]:
    """Return each member's donated eggs (entries only, not doubled pool).

    Clears the nest pool back to baseline. Does not touch already-paid
    nest *prizes*. Returns (users_refunded, eggs_returned).
    """
    state = get_nest_state(str(guild_id))
    entries = dict(state.get("entries") or {})
    users = 0
    eggs = 0
    for uid, amt in entries.items():
        amt = int(amt or 0)
        if amt <= 0:
            continue
        add_eggs(str(uid), amt, kind="fresh", skip_status_mods=True)
        users += 1
        eggs += amt
    state["entries"] = {}
    state["pool_total"] = NEST_BASELINE
    return users, eggs


def format_nest_countdown() -> str:
    """Short-form time remaining until the next nest draw (Saturday 00:00 UTC)."""
    now = datetime.now(timezone.utc)
    days_until_sat = (5 - now.weekday()) % 7  # Saturday = weekday 5
    next_reset = (now + timedelta(days=days_until_sat)).replace(hour=0, minute=0, second=0, microsecond=0)
    if next_reset <= now:
        next_reset += timedelta(days=7)

    delta = next_reset - now
    days = delta.days
    hours = delta.seconds // 3600

    if days > 0:
        return f"{days} day{'s' if days != 1 else ''}, {hours} hour{'s' if hours != 1 else ''}"
    return f"{hours} hour{'s' if hours != 1 else ''}"


def format_limited_remaining(limited_until: float | None) -> str:
    """Simple remaining time for a limited duck, e.g. '(2 days, 5 hours)'."""
    if not limited_until:
        return ""
    remaining = limited_until - time.time()
    if remaining <= 0:
        return " (expired)"
    days = int(remaining // 86400)
    hours = int((remaining % 86400) // 3600)
    if days > 0:
        return f" ({days} day{'s' if days != 1 else ''}, {hours} hour{'s' if hours != 1 else ''})"
    return f" ({hours} hour{'s' if hours != 1 else ''})"


# environment_state = {
#   "date": "2026-08-16", "drop_chance_percent": 8.42, "egg_count": 1,
#   "error_mode": False  — locks weather at max + boosts ERROR weight
#   "purge_mode": False  — drop chance 15%, Steal button on drops (egg count unchanged)
# }
# Global, not per-guild — one "weather" for the whole bot. Both values are
# re-rolled together, once per UTC day, the first time anything checks
# that day (a message, or someone running /weather) — unless a mode locks it.
environment_state = {
    "date": None,
    "drop_chance_percent": ENVIRONMENT_MIN_CHANCE,
    "egg_count": 5,
    "error_mode": False,
    "purge_mode": False,
    "rewind_mode": False,  # November Rewind package (tokens, ⏪, retro weather)
    # Custom egg emojis (editor) — fresh replaces default 🥚 everywhere
    "egg_emoji_fresh": "🥚",
    "egg_emoji_rotten": "🦠",
    "egg_emoji_error": "🪲",
}

# Full Moon Purge (monthly auto + /purge admin)
# 24h window centered on full-moon peak (America/New_York).
full_moon_purge_state: dict = {
    "warning_channel_id": None,
    "moon_duck_ids": [],          # configured pool (clear-immune)
    "active_moon_duck_id": None,  # 1 of N chosen for this window
    "manual_lock": False,         # True = forced ON, auto schedule paused
    "warning_sent_for": None,     # window_id string
    "started_for": None,          # window_id we auto/manual-started
}

# ---------------------------------------------------------------------------
# DECEMBER / WINTER PACKAGE (isolated — toggle off + delete this block later)
# Naughty vs Nice · snowball fight · winter egg pool · /santa · /snowstorm
# ---------------------------------------------------------------------------
WINTER_SNOWBALL_EGG_CHANCE = 0.03  # 3% winter egg; else 5 fresh
WINTER_SNOWBALL_FAIL_EGGS = 5
WINTER_SNOWBALL_MISS_CHANCE = 0.10  # throw fails — no points, no eggs
WINTER_CATCHUP_GAP = 25  # trailing by this much → 2 pts per snowball (3 with Ken's)
WINTER_DUPE_CONVERT_EGGS = 5
WINTER_MIN_SNOWBALLS_FOR_PAYOUT = 15
WINTER_COMMON_WEIGHT = 99.0
WINTER_RARE_WEIGHT = 1.0
WINTER_COLOR_NICE = 0x2ECC71
WINTER_COLOR_NAUGHTY = 0xE74C3C
WINTER_COLOR_ICE = 0xA5F2F3

winter_state: dict = {
    "enabled": False,
    "finished": False,
    "nice_role_id": None,
    "naughty_role_id": None,
    "nice_duck_id": None,        # join reward per team; no_gift while event on
    "naughty_duck_id": None,
    "santa_duck_id": None,       # legacy alias cleared on save paths
    "score_nice": 0,
    "score_naughty": 0,
    "pot_nice": 0,               # +1 per nice throw
    "pot_naughty": 0,
    "egg_pot": 0,                # legacy
    "egg_emoji_frozen": "🧊",    # /hatch frozen · set in Winter menu
    # uid -> {team, snowballs, gifts, snowballed_drops}
    "players": {},
}


def is_winter_event() -> bool:
    return bool(winter_state.get("enabled")) and not bool(winter_state.get("finished"))


def is_advent_frozen_day(day: date | None = None) -> bool:
    """True on Dec 13–24 2026 (Eastern) while the winter event is live."""
    if not is_winter_event():
        return False
    if day is None:
        day = datetime.now(ZoneInfo("America/New_York")).date()
    return ADVENT_START <= day <= ADVENT_END


def winter_player(uid: str) -> dict | None:
    return (winter_state.get("players") or {}).get(str(uid))


def winter_team_of(uid: str) -> str | None:
    p = winter_player(uid)
    if not p:
        return None
    t = p.get("team")
    return t if t in ("nice", "naughty") else None


def winter_join_duck_ids() -> list[str]:
    ids = []
    for key in ("nice_duck_id", "naughty_duck_id", "santa_duck_id"):
        did = winter_state.get(key)
        if did and did not in ids:
            ids.append(did)
    return ids


def winter_is_no_gift_duck(duck_id: str) -> bool:
    """Team join ducks cannot be gifted while winter marks them no_gift."""
    if not duck_id:
        return False
    if duck_id in winter_join_duck_ids():
        return True
    duck = duck_index.get(duck_id) or {}
    return bool(duck.get("no_gift"))


def winter_clear_join_no_gift() -> None:
    """When event is disabled/finished, lift no_gift on join ducks."""
    for did in winter_join_duck_ids():
        duck = duck_index.get(did)
        if duck is not None:
            duck["no_gift"] = False


def winter_reset_battle_stats() -> None:
    winter_state["score_nice"] = 0
    winter_state["score_naughty"] = 0
    winter_state["pot_nice"] = 0
    winter_state["pot_naughty"] = 0
    winter_state["egg_pot"] = 0
    winter_state["players"] = {}
    winter_state["neutral_hits"] = {}


def winter_count_teams() -> tuple[int, int]:
    nice = naughty = 0
    for p in (winter_state.get("players") or {}).values():
        if p.get("team") == "nice":
            nice += 1
        elif p.get("team") == "naughty":
            naughty += 1
    return nice, naughty


def winter_pick_balanced_team() -> str:
    """Random with soft balance — never let one side run away by more than keeping equal-ish."""
    nice, naughty = winter_count_teams()
    if nice < naughty:
        return "nice"
    if naughty < nice:
        return "naughty"
    return random.choice(["nice", "naughty"])


def winter_ensure_player(uid: str, team: str) -> dict:
    players = winter_state.setdefault("players", {})
    uid = str(uid)
    if uid not in players:
        players[uid] = {
            "team": team,
            "snowballs": 0,
            "gifts": 0,
            "elves": 0,
            "elves_max": 5,
            "snowballed_drops": [],  # message ids already hit
        }
    else:
        players[uid]["team"] = team
    return players[uid]


def winter_note_neutral_hit(owner_id: str, team: str) -> int:
    """Count a team hit on a neutral drop owner. Returns the new count for that team."""
    hits = winter_state.setdefault("neutral_hits", {})
    rec = hits.setdefault(str(owner_id), {"nice": 0, "naughty": 0})
    rec[team] = int(rec.get(team) or 0) + 1
    return rec[team]


def winter_clear_neutral_hits(owner_id: str) -> None:
    hits = winter_state.get("neutral_hits") or {}
    hits.pop(str(owner_id), None)


async def winter_force_join(guild: discord.Guild, user_id: str, team: str) -> str:
    """Assign a team (role + join duck). Used by /santa and the 8-hit auto-join."""
    uid = str(user_id)
    winter_ensure_player(uid, team)
    winter_clear_neutral_hits(uid)
    member = guild.get_member(int(uid))
    if member is not None:
        role_id = winter_state.get("nice_role_id" if team == "nice" else "naughty_role_id")
        if role_id:
            role = guild.get_role(int(role_id))
            if role is not None:
                try:
                    await member.add_roles(role, reason="Winter team join")
                except Exception as e:
                    print(f"[winter] role assign failed for {uid}: {e}")
    duck_line = ""
    sid = winter_state.get("nice_duck_id" if team == "nice" else "naughty_duck_id")
    if not sid:
        sid = winter_state.get("santa_duck_id")
    if sid and sid in duck_index:
        rec = get_user_record(uid)
        duck_index[sid]["no_gift"] = True
        d = duck_index[sid]
        if sid not in rec.get("collection", []):
            rec.setdefault("collection", []).append(sid)
            duck_line = f" {d['emoji']} **{d['title']}** joined your collection."
        else:
            duck_line = f" {d['emoji']} **{d['title']}** — already owned."
    emoji = "🟢" if team == "nice" else "🔴"
    return f"{emoji} Joined **{team.title()}**!{duck_line}"


def roll_snowball_reward() -> tuple[str, int]:
    """Successful snowball egg reward. ('frozen', 1) or ('fresh', 5)."""
    if random.random() < WINTER_SNOWBALL_EGG_CHANCE:
        return "frozen", 1
    return "fresh", WINTER_SNOWBALL_FAIL_EGGS


def grant_snowball_reward(uid: str, *, subject: str = "You") -> str:
    """Grant the throw reward and return the flavor line."""
    kind, amt = roll_snowball_reward()
    add_eggs(uid, amt, kind=kind)
    if kind == "frozen":
        p = winter_player(uid)
        if p is not None:
            p["gifts"] = int(p.get("gifts") or 0) + 1
        return (
            f"\n{egg_emoji('frozen')} {subject} found a **frozen egg**! "
            f"Hatch it with `/hatch` → **Frozen**."
        )
    return f"\n🪺 **{amt}** fresh eggs from the snowball!"


def get_winter_ducks() -> list[str]:
    return [d for d, duck in duck_index.items() if duck.get("is_winter")]


def winter_tier_for_duck(duck_id: str) -> str:
    """common (99%) = legendary and below; rare (1%) = secret+."""
    duck = duck_index.get(duck_id) or {}
    rar = duck.get("rarity") or "common"
    if rar in ("secret", "quackpot") or duck.get("is_error"):
        return "rare"
    return "common"


def roll_winter_duck_id() -> str | None:
    ids = get_winter_ducks()
    if not ids:
        return None
    common = [d for d in ids if winter_tier_for_duck(d) == "common"]
    rare = [d for d in ids if winter_tier_for_duck(d) == "rare"]
    # If one tier empty, fall back to the other
    if common and rare:
        tier = random.choices(
            ["common", "rare"],
            weights=[WINTER_COMMON_WEIGHT, WINTER_RARE_WEIGHT],
            k=1,
        )[0]
        pool = common if tier == "common" else rare
    else:
        pool = common or rare
    return random.choice(pool) if pool else None


def winter_try_grant_egg(uid: str) -> dict | None:
    """Grant a winter-pool duck. Dupes convert to fresh eggs. Returns result or None."""
    duck_id = roll_winter_duck_id()
    if not duck_id or duck_id not in duck_index:
        return None
    rec = get_user_record(uid)
    col = rec.setdefault("collection", [])
    is_dup = duck_id in col
    if not is_dup:
        col.append(duck_id)
    else:
        add_eggs(uid, WINTER_DUPE_CONVERT_EGGS, kind="fresh")
    duck = duck_index[duck_id]
    p = winter_player(uid)
    if p is not None:
        p["gifts"] = int(p.get("gifts") or 0) + 1
    return {
        "duck_id": duck_id,
        "title": duck.get("title"),
        "emoji": duck.get("emoji"),
        "duplicate": is_dup,
        "dupe_eggs": WINTER_DUPE_CONVERT_EGGS if is_dup else 0,
    }


def winter_pad3(n: int) -> str:
    return f"{int(n):03d}"


def winter_elf_progress(uid: str) -> tuple[int, int]:
    """Owned winter-pool ducks / total winter pool size (elves)."""
    pool = get_winter_ducks()
    total = len(pool)
    if total <= 0:
        return 0, 0
    owned = set(get_user_record(str(uid)).get("collection") or [])
    have = sum(1 for d in pool if d in owned)
    return have, total


def build_snowstorm_embed(uid: str, display_name: str) -> discord.Embed:
    p = winter_player(uid)
    team = (p or {}).get("team")
    if team == "nice":
        team_line = "# 🟢 Team: Nice"
        color = WINTER_COLOR_NICE
    else:
        team_line = "# 🔴 Team: Naughty"
        color = WINTER_COLOR_NAUGHTY
    snowballs = int((p or {}).get("snowballs") or 0)
    gifts = int((p or {}).get("gifts") or 0)
    elves, elves_max = winter_elf_progress(uid)
    sn = int(winter_state.get("score_nice") or 0)
    sa = int(winter_state.get("score_naughty") or 0)
    lines = [
        team_line,
        f"-# ⚪️ Snowballs thrown: **{snowballs}**",
        f"-# {egg_emoji('frozen')} Eggs found: **{gifts}**",
        f"-# 🧝 Elves: **{elves}/{elves_max}**",
        "",
        "## Score",
        f"# 🟢 {winter_pad3(sn)} | {winter_pad3(sa)} 🔴",
    ]
    gap = abs(sn - sa)
    if gap >= WINTER_CATCHUP_GAP:
        behind = "Nice" if sn < sa else "Naughty"
        lines.append(f"-# 📈 **{behind}** is 25+ behind — 2 pts per snowball")
    emb = discord.Embed(description="\n".join(lines), color=color)
    emb.set_footer(text=f"Winter snowstorm · {display_name}")
    return emb


# ---------------------------------------------------------------------------
# Pond Status Perks (hourly presence) — duck-side, not Fortnite wins
# Status format: "EMOJI DisplayName" for perks, plain mood text for Nobody
# ---------------------------------------------------------------------------
POND_STATUS_DURATION = 3600  # 1 hour
POND_STATUS_ACTIVE_WINDOW = 24 * 3600
POND_STATUS_MIN_MSGS = 10
BLESSED_HOUR_CAP = 200
# Charm only boosts drops while the holder has chatted recently
CHARM_ACTIVE_SECONDS = 5 * 60  # 5 min after holder's last qualifying message

# Mood lines when nobody holds a perk (no emoji — bot mood from drop odds)
POND_STATUS_MOOD_LOW = [
    "kinda quiet today…",
    "not feeling it",
    "low energy",
    "just drifting",
    "heavy water today",
    "moving slow",
    "bit of a lull",
    "soft and sleepy",
    "not much spark",
    "taking it easy",
]
POND_STATUS_MOOD_MID = [
    "steady as usual",
    "just hanging out",
    "normal pond day",
    "vibing",
    "keeping pace",
    "nothing wild",
    "even waters",
    "same old rhythm",
    "cruising along",
    "middle of the road",
]
POND_STATUS_MOOD_HIGH = [
    "feeling lucky",
    "pond's buzzing",
    "good energy today",
    "amped up",
    "something's cooking",
    "high tide mood",
    "can't sit still",
    "good vibes only",
    "feeling generous",
    "locked in",
]

# perk_id -> (emoji, display_name, tier)  tier: common | uncommon | rare
POND_PERKS = {
    "charm": ("❤️", "Charm", "common"),
    "blessed": ("🌟", "Blessed", "common"),
    "santa": ("🧑‍🎄", "Santa", "common"),
    "slippery": ("🧼", "Slippery", "common"),
    "mirror": ("🪞", "Mirror", "common"),
    "lucky": ("🍀", "Lucky", "uncommon"),
    "rewinder": ("⏪", "Rewinder", "uncommon"),
    "infected": ("🧪", "Infected", "uncommon"),
    "rotten_luck": ("🤢", "Rotten Luck", "uncommon"),
    "yellow_snow": ("🟡", "Ken's Snowball", "uncommon"),
    "fort": ("🏰", "Fort", "uncommon"),
    "thief": ("🥷", "Thief", "rare"),
    "phantom": ("👻", "Phantom", "rare"),
    "magnetic": ("🧲", "Magnetic", "rare"),
    "fragile": ("💔", "Fragile", "rare"),
    "hauler": ("💪", "Hauler", "rare"),
    "sunshine": ("☀️", "Sunshine", "rare"),
    "rage": ("🤬", "Rage", "rare"),
}

# Tier roll weights (nobody is rolled inside common)
POND_TIER_WEIGHTS = [
    ("common", 50),
    ("uncommon", 35),
    ("rare", 15),
]
# Within common: chance to be Nobody vs a real common perk
POND_COMMON_NOBODY_WEIGHT = 55  # % of common rolls that are nobody
POND_COMMON_PERK_IDS = ["charm", "blessed", "santa", "slippery", "mirror"]
POND_UNCOMMON_PERK_IDS = ["lucky", "rewinder", "infected", "rotten_luck", "yellow_snow", "fort"]
POND_RARE_PERK_IDS = ["thief", "phantom", "magnetic", "fragile", "hauler", "sunshine", "rage"]

# Lucky hatcher: no common rolls — mass moved into higher tiers
LUCKY_RARITY_WEIGHTS = {
    "common": 0.0,
    "rare": 48.0,
    "legendary": 26.0,
    "divine": 14.0,
    "secret": 8.0,
    "quackpot": 4.0,
}

pond_status_state: dict = {
    "enabled": True,
    "perk_id": None,          # None = nobody / mood only
    "holder_id": None,        # discord id str
    "holder_guild_id": None,
    "expires_at": 0.0,
    "status_text": "steady as usual",  # presence: EMOJI DisplayName or mood
    "perk_label": None,       # footer: "🪞 Mirror" or mood text
    "blessed_eggs_given": 0,
    "yellow_snow_shots": 0,  # Yellow Snowball: shots that scored 2 pts this hour
    "mirror_pending": None,   # {"amount": int, "from_id": str} or None
    "charm_last_active_at": 0.0,  # last qualifying msg from Charm holder
}


def next_pond_status_hour_ts(now: float | None = None) -> float:
    """Unix time of the next top-of-hour in America/New_York (status rotates on the hour)."""
    eastern = ZoneInfo("America/New_York")
    dt = (
        datetime.now(eastern)
        if now is None
        else datetime.fromtimestamp(float(now), tz=eastern)
    )
    # If we're exactly on the hour, next boundary is +1h
    base = dt.replace(minute=0, second=0, microsecond=0)
    if dt > base:
        base = base + timedelta(hours=1)
    else:
        base = base + timedelta(hours=1)
    return base.timestamp()


# Synodic month reference (UTC). Good enough for ±1h event windows.
_FULL_MOON_REF_UTC = datetime(2025, 1, 13, 22, 27, tzinfo=timezone.utc)
_SYNODIC_DAYS = 29.530588853


def full_moon_peak_around(now: datetime) -> datetime:
    """Nearest full-moon peak to `now`, returned in America/New_York."""
    eastern = ZoneInfo("America/New_York")
    if now.tzinfo is None:
        now = now.replace(tzinfo=eastern)
    now_utc = now.astimezone(timezone.utc)
    days = (now_utc - _FULL_MOON_REF_UTC).total_seconds() / 86400.0
    n = round(days / _SYNODIC_DAYS)
    peak_utc = _FULL_MOON_REF_UTC + timedelta(days=_SYNODIC_DAYS * n)
    return peak_utc.astimezone(eastern)


def full_moon_window(now: datetime | None = None) -> tuple[datetime, datetime, datetime, str]:
    """Return (start, peak, end, window_id) for the 24h window around the nearest peak."""
    eastern = ZoneInfo("America/New_York")
    now = now or datetime.now(eastern)
    peak = full_moon_peak_around(now)
    start = peak - timedelta(hours=12)
    end = peak + timedelta(hours=12)
    wid = peak.strftime("%Y-%m-%d")
    return start, peak, end, wid


def is_in_full_moon_window(now: datetime | None = None) -> bool:
    start, _peak, end, _wid = full_moon_window(now)
    eastern = ZoneInfo("America/New_York")
    now = now or datetime.now(eastern)
    return start <= now <= end


def seconds_until_full_moon_start(now: datetime | None = None) -> float:
    """Seconds until the *next* window start (if currently before it)."""
    eastern = ZoneInfo("America/New_York")
    now = now or datetime.now(eastern)
    start, peak, end, wid = full_moon_window(now)
    if now < start:
        return (start - now).total_seconds()
    # After this window begins: look at the following moon
    next_peak = peak + timedelta(days=_SYNODIC_DAYS)
    next_start = next_peak - timedelta(hours=12)
    return (next_start - now).total_seconds()


def is_moon_duck(duck_id: str) -> bool:
    return duck_id in (full_moon_purge_state.get("moon_duck_ids") or [])


def is_active_moon_duck(duck_id: str) -> bool:
    return duck_id == full_moon_purge_state.get("active_moon_duck_id")


def pick_and_activate_moon_duck() -> str | None:
    """Pick 1 of N configured moon ducks and force it into the hatch pool."""
    ids = [d for d in (full_moon_purge_state.get("moon_duck_ids") or []) if d in duck_index]
    if not ids:
        full_moon_purge_state["active_moon_duck_id"] = None
        print("[full_moon] no moon ducks configured in /purge — pool unchanged")
        return None
    # Prefer a fresh pick; if one is already active and still valid, keep it
    current = full_moon_purge_state.get("active_moon_duck_id")
    if current in ids:
        choice = current
    else:
        choice = random.choice(ids)
    full_moon_purge_state["active_moon_duck_id"] = choice
    duck = duck_index[choice]
    duck["active"] = True
    duck["clear_immune"] = True
    print(f"[full_moon] moon duck activated: {choice} ({duck.get('title')})")
    return choice


def deactivate_moon_duck() -> None:
    aid = full_moon_purge_state.get("active_moon_duck_id")
    if aid and aid in duck_index:
        # Moon ducks stay out of the normal pool when the event ends
        duck_index[aid]["active"] = False
        duck_index[aid]["clear_immune"] = True  # still protected from clear-pool
    full_moon_purge_state["active_moon_duck_id"] = None


def start_purge_event(*, manual: bool = False, window_id: str | None = None) -> str | None:
    """Enable purge mode and activate one moon duck. Returns chosen duck_id."""
    if is_error_mode():
        return None
    environment_state["purge_mode"] = True
    environment_state["drop_chance_percent"] = ENVIRONMENT_MAX_CHANCE
    if manual:
        full_moon_purge_state["manual_lock"] = True
    if window_id:
        full_moon_purge_state["started_for"] = window_id
    return pick_and_activate_moon_duck()


def resolve_purge_announce_channel(bot: commands.Bot):
    """Warning channel, else first configured air-drop channel."""
    ch_id = full_moon_purge_state.get("warning_channel_id")
    if ch_id:
        channel = bot.get_channel(int(ch_id))
        if channel is not None:
            return channel
        try:
            # May still be fetchable later; try guilds' cache only here
            pass
        except Exception:
            pass
    for _gid, cfg in (duck_config or {}).items():
        aid = cfg.get("air_drop_channel_id")
        if not aid:
            continue
        channel = bot.get_channel(int(aid))
        if channel is not None:
            return channel
    return None


def stop_purge_event() -> None:
    environment_state["purge_mode"] = False
    full_moon_purge_state["manual_lock"] = False
    deactivate_moon_duck()
    # Re-roll drop chance if not locked by error mode
    if not is_error_mode():
        # leave egg_count; restore drop chance from today's roll path on next ensure
        pass


# ---------------------------------------------------------------------------
# Rewind (event toggle) + Yearbook (separate toggle)
# ---------------------------------------------------------------------------
REWIND_TOKEN_CAP = 5
REWIND_EGGS_PER_TOKEN = 50  # hatched eggs → +1 token (Rewind package)
REWIND_REACT = "⏪"

# Dictionary-style words for reverse air drops (random pick)
REVERSE_AIR_WORDS = [
    # pond / duck
    "quack", "pond", "feather", "mallard", "ripple", "drift", "nest", "shell",
    "bread", "waddle", "splash", "current", "reed", "lily", "fog", "mist",
    "drake", "duckling", "paddle", "float", "bank", "shore", "marsh", "swamp",
    "creek", "brook", "river", "lake", "pool", "dock", "pier", "boat",
    "anchor", "buoy", "kelp", "algae", "moss", "willow", "birch", "oak",
    # weather / sky
    "storm", "cloud", "rain", "thunder", "breeze", "gust", "shine", "glow",
    "sunrise", "sunset", "midnight", "dawn", "dusk", "moon", "star", "comet",
    "frost", "snow", "hail", "drizzle", "humid", "chilly", "balmy", "crisp",
    # retro / rewind vibe
    "neon", "tape", "static", "synth", "pulse", "echo", "wave", "tide",
    "pixel", "arcade", "cassette", "rewind", "future", "past", "clock", "tower",
    "hover", "flux", "chrome", "violet", "indigo", "laser", "radar", "signal",
    "modem", "floppy", "beep", "boop", "retro", "vhs", "walkman", "pager",
    # server / chat energy
    "lucky", "clutch", "yapper", "lurker", "screenshot", "thread", "buffer", "glitch",
    "ping", "reply", "scroll", "emoji", "sticker", "react", "voice", "stream",
    "queue", "lag", "crash", "update", "patch", "bug", "feature", "bot",
    # colors / materials
    "orange", "purple", "silver", "golden", "copper", "marble", "pebble", "stone",
    "amber", "coral", "teal", "mint", "ivory", "onyx", "ruby", "pearl",
    # everyday short words (good for reverse puzzles)
    "apple", "banana", "orange", "grape", "lemon", "mango", "peach", "berry",
    "table", "chair", "window", "door", "light", "shadow", "mirror", "frame",
    "music", "dance", "sing", "laugh", "smile", "sleep", "dream", "wake",
    "coffee", "sugar", "honey", "spice", "bread", "toast", "butter", "cheese",
    "tiger", "panda", "eagle", "whale", "shark", "otter", "fox", "wolf",
    "rocket", "planet", "orbit", "space", "alien", "robot", "laser", "beam",
    "magic", "spell", "wizard", "dragon", "knight", "castle", "quest", "map",
    "candy", "cookie", "cake", "pie", "fudge", "syrup", "cream", "soda",
    "jacket", "hoodie", "boots", "gloves", "scarf", "hat", "socks", "belt",
    "garden", "flower", "petal", "seed", "sprout", "bloom", "vine", "thorn",
    "puzzle", "riddle", "secret", "clue", "code", "cipher", "lock", "key",
    "hammer", "wrench", "drill", "nail", "screw", "wire", "spark", "flame",
]
# de-dupe while keeping order
_seen = set()
REVERSE_AIR_WORDS = [w for w in REVERSE_AIR_WORDS if not (w in _seen or _seen.add(w))]

# yearbook_state is global (one pond)
# {
#   "enabled": bool,
#   "channel_id": int | None,
#   "message_id": int | None,  # editable results message
#   "role_id": int | None,
#   "winner_duck_id": str | None,
#   "winner_eggs": int,
#   "disqualified": [discord_id, ...],
#   "week_id": "2026-W44",
#   "nominate_titles": [ {title, line}, ... ]  # 4 this week
#   "used_titles": [title, ...],
#   "votes": { title: { nominee_id: { "count", "first_at", "voters": [] } } },
#   "ballots": { discord_id: True },  # submitted this week
#   "stats": { discord_id: { hatched, earned, karma, luck } },
#   "last_winners": [ {kind, title, line, user_id}, ... ],
# }
yearbook_state: dict = {
    "enabled": False,
    "channel_id": None,
    "message_id": None,
    "banner_message_id": None,  # separate banner image message (not the seat embeds)
    "banner_url": None,  # optional override of YEARBOOK_BANNER_URL
    "log_channel_id": None,  # plain text winner log for staff recovery
    "role_id": None,
    "winner_duck_id": None,
    "winner_eggs": 500,
    "disqualified": [],
    "week_id": None,
    "nominate_titles": [],
    "used_titles": [],
    "votes": {},
    "ballots": {},
    "stats": {},
    "last_winners": [],
}

# Discord CDN ?ex= links expire — re-set via /ybe → Update banner when needed.
YEARBOOK_BANNER_URL = (
    "https://cdn.discordapp.com/attachments/1055252004114546799/"
    "1570321911303377007/Yearbookliquid.png"
    "?ex=6af6abbe&is=6af55a3e&hm=61a86219937928abac7729797f7c97268f5829be1f25676926501bceeb172107&"
)
YEARBOOK_EMBED_COLORS = [0xF02AE0, 0x169EFC, 0xF4F4F4]


def yearbook_color_sequence(n: int) -> list[int]:
    """Rotate F02AE0 / 169EFC / F4F4F4 with no same color back-to-back."""
    if n <= 0:
        return []
    colors = list(YEARBOOK_EMBED_COLORS)
    out = [random.choice(colors)]
    for _ in range(1, n):
        choices = [c for c in colors if c != out[-1]]
        out.append(random.choice(choices))
    return out


def build_yearbook_seat_embed(
    title: str,
    line: str,
    *,
    user_id: str | None = None,
    color: int = 0xF02AE0,
    avatar_url: str | None = None,
    empty_label: str | None = None,
) -> discord.Embed:
    if user_id:
        body = (
            f"# ⭐️ {title}\n"
            f"## <@{user_id}>\n"
            f"-# ❝{line}❞"
        )
    else:
        label = empty_label or "Awaiting winners"
        body = (
            f"# ⭐️ {title}\n"
            f"## {label}\n"
            f"-# ❝{line}❞"
        )
    emb = discord.Embed(description=body, color=discord.Color(color))
    if avatar_url:
        emb.set_thumbnail(url=avatar_url)
    return emb


def yearbook_all_seats() -> list[dict]:
    """Canonical 8 seats: 4 competitive + up to 4 nomination titles."""
    seats = []
    for key, title, desc in YEARBOOK_COMPETITIVE:
        seats.append({"kind": "comp", "key": key, "title": title, "line": desc})
    for t in (yearbook_state.get("nominate_titles") or [])[:4]:
        seats.append({
            "kind": "nom",
            "key": t.get("title") or "",
            "title": t.get("title") or "Nomination",
            "line": t.get("line") or "",
        })
    # Pad nomination slots if titles missing
    while len([s for s in seats if s["kind"] == "nom"]) < 4:
        n = len([s for s in seats if s["kind"] == "nom"]) + 1
        seats.append({
            "kind": "nom",
            "key": f"open_{n}",
            "title": f"Nomination {n}",
            "line": "Open seat",
        })
    return seats[:8]


def yearbook_winners_by_title(winners: list | None = None) -> dict:
    winners = winners if winners is not None else (yearbook_state.get("last_winners") or [])
    by = {}
    for w in winners:
        title = w.get("title")
        if not title:
            continue
        by.setdefault(title, []).append(w)
    return by


def build_yearbook_log_embed(winners: list | None = None, *, note: str = "") -> discord.Embed:
    """Single plain embed listing every winner — for staff log / recovery."""
    winners = winners if winners is not None else (yearbook_state.get("last_winners") or [])
    wid = yearbook_state.get("week_id") or yearbook_week_id()
    lines = [
        f"**Yearbook log** · `{wid}`",
        f"-# {note}" if note else "-# Copy this if you need to re-grant rewards",
        "",
    ]
    if not winners:
        lines.append("_No winners recorded._")
    else:
        for i, w in enumerate(winners, 1):
            uid = w.get("user_id")
            title = w.get("title") or "Seat"
            eggs = int(w.get("eggs_awarded") or yearbook_state.get("winner_eggs") or 500)
            kind = w.get("kind") or "?"
            manual = " · manual" if w.get("manual") else ""
            mention = f"<@{uid}>" if uid else "—"
            lines.append(
                f"**{i}.** {title} → {mention} · `{uid}` · **{eggs}** eggs · {kind}{manual}"
            )
    emb = discord.Embed(
        description="\n".join(lines)[:4000],
        color=discord.Color.dark_grey(),
    )
    emb.set_footer(text=f"{len(winners)} entry(ies)")
    return emb


async def post_yearbook_log(
    bot: commands.Bot,
    winners: list | None = None,
    *,
    note: str = "",
) -> str:
    """Post the plain winners log to the configured log channel."""
    ch_id = yearbook_state.get("log_channel_id")
    if not ch_id:
        return "No log channel set."
    emb = build_yearbook_log_embed(winners, note=note)
    for guild in bot.guilds:
        channel = guild.get_channel(int(ch_id))
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(ch_id))
            except Exception:
                continue
        try:
            await channel.send(embed=emb)
            return f"log posted in #{getattr(channel, 'name', ch_id)}"
        except Exception as e:
            return f"log post failed: {e}"
    return "Log channel not found."


def build_yearbook_banner_embed(banner_url: str) -> discord.Embed:
    """Full-width banner image (much larger than a bare link unfurl)."""
    emb = discord.Embed(color=YEARBOOK_EMBED_COLORS[0])
    emb.set_image(url=banner_url)
    return emb


async def update_yearbook_banner(bot: commands.Bot) -> str:
    """Post banner as a plain image link (Discord unfurl — no embed frame).

    Never downloads the file (that hit Cloudflare). Never clears last_winners.
    """
    ch_id = yearbook_state.get("channel_id")
    if not ch_id:
        return "No yearbook channel set."
    banner = yearbook_state.get("banner_url") or YEARBOOK_BANNER_URL
    if not banner:
        return "No banner URL configured."
    for guild in bot.guilds:
        channel = guild.get_channel(int(ch_id))
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(ch_id))
            except Exception:
                continue

        banner_mid = yearbook_state.get("banner_message_id")
        if banner_mid:
            try:
                msg = await channel.fetch_message(int(banner_mid))
                await msg.edit(content=banner, embed=None, embeds=[])
                return f"banner updated in place in #{getattr(channel, 'name', ch_id)} (winners untouched)"
            except Exception as e:
                print(f"[yearbook] banner edit failed: {e}")
                try:
                    await msg.delete()
                except Exception:
                    pass
                yearbook_state["banner_message_id"] = None

        try:
            sent = await channel.send(banner)
            yearbook_state["banner_message_id"] = sent.id
            await save_duck_state()
            return (
                f"banner link posted in #{getattr(channel, 'name', ch_id)}. "
                f"Winners were not cleared — use Repost stack if order needs fixing."
            )
        except Exception as e:
            return f"banner post failed: {e}"
    return "Yearbook channel not found."


async def repost_yearbook_stack(bot: commands.Bot) -> str:
    """Delete tracked banner+board messages and repost banner then embeds.

    Uses last_winners — names are preserved. Safe for banner art swaps when
    edit-in-place is not possible.
    """
    ch_id = yearbook_state.get("channel_id")
    if not ch_id:
        return "No yearbook channel set."
    winners = yearbook_state.get("last_winners") or []
    for guild in bot.guilds:
        channel = guild.get_channel(int(ch_id))
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(ch_id))
            except Exception:
                continue
        for key in ("banner_message_id", "message_id"):
            mid = yearbook_state.get(key)
            if not mid:
                continue
            try:
                msg = await channel.fetch_message(int(mid))
                await msg.delete()
            except Exception:
                pass
            yearbook_state[key] = None
        # Force publish path to post banner + embeds fresh, in order
        yearbook_state["message_id"] = None
        await save_duck_state()
        status = await publish_yearbook_board(bot, winners)
        return f"stack reposted (names kept from last_winners). {status}"
    return "Yearbook channel not found."


async def publish_yearbook_board(bot: commands.Bot, winners: list | None = None) -> str:
    """Rebuild the yearbook channel message (all seats). Returns status text."""
    ch_id = yearbook_state.get("channel_id")
    if not ch_id:
        return "No yearbook channel set."
    winners = winners if winners is not None else (yearbook_state.get("last_winners") or [])
    by_title = yearbook_winners_by_title(winners)
    seats = yearbook_all_seats()
    colors = yearbook_color_sequence(len(seats))

    status_bits = []
    for guild in bot.guilds:
        channel = guild.get_channel(int(ch_id))
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(ch_id))
            except Exception:
                continue
        embeds = []
        for i, seat in enumerate(seats):
            placed = by_title.get(seat["title"]) or []
            if placed:
                # One embed per tied winner, or a single "Nominations not met" placeholder
                for j, w in enumerate(placed):
                    if w.get("unmet") or not w.get("user_id"):
                        embeds.append(build_yearbook_seat_embed(
                            seat["title"], seat.get("line") or "",
                            color=colors[i],
                            empty_label="Nominations not met",
                        ))
                        break
                    uid = w.get("user_id")
                    member = guild.get_member(int(uid)) if uid else None
                    av = member.display_avatar.url if member else None
                    col = colors[i] if j == 0 else yearbook_color_sequence(2)[1]
                    embeds.append(build_yearbook_seat_embed(
                        seat["title"], seat.get("line") or "",
                        user_id=str(uid),
                        color=col,
                        avatar_url=av,
                    ))
            else:
                embeds.append(build_yearbook_seat_embed(
                    seat["title"], seat.get("line") or "",
                    color=colors[i],
                ))
        embeds = embeds[:10]
        msg_id = yearbook_state.get("message_id")
        ok = False
        if msg_id:
            try:
                msg = await channel.fetch_message(int(msg_id))
                await msg.edit(content=None, embeds=embeds)
                ok = True
            except Exception as e:
                status_bits.append(f"edit failed: {e}")
        if not ok:
            try:
                banner = yearbook_state.get("banner_url") or YEARBOOK_BANNER_URL
                if banner:
                    try:
                        bmsg = await channel.send(banner)
                        yearbook_state["banner_message_id"] = bmsg.id
                    except Exception as e:
                        print(f"[yearbook] banner send: {e}")
                sent = await channel.send(embeds=embeds)
                yearbook_state["message_id"] = sent.id
                await save_duck_state()
                ok = True
                status_bits.append("reposted board message")
            except Exception as e:
                status_bits.append(f"repost failed: {e}")
        if ok:
            status_bits.append(f"board updated in #{getattr(channel, 'name', ch_id)}")
    return "; ".join(status_bits) if status_bits else "No guild channel found."


async def grant_yearbook_manual_winner(
    bot: commands.Bot,
    *,
    user_id: str,
    title: str,
    line: str,
    kind: str = "manual",
) -> dict:
    """Grant one yearbook seat to a user and append to last_winners."""
    eggs_amt = int(yearbook_state.get("winner_eggs") or 500)
    duck_id = yearbook_state.get("winner_duck_id")
    role_id = yearbook_state.get("role_id")
    w = {
        "kind": kind,
        "title": title,
        "line": line or "",
        "user_id": str(user_id),
        "score": 0,
        "eggs_awarded": eggs_amt,
        "manual": True,
    }
    add_eggs(str(user_id), eggs_amt, kind="fresh")
    rec = get_user_record(str(user_id))
    rec["nest_locked"] = int(rec.get("nest_locked") or 0) + eggs_amt
    if duck_id and duck_id not in rec.get("collection", []):
        rec.setdefault("collection", []).append(duck_id)
        w["duck_given"] = True
    else:
        w["duck_given"] = False
    last = yearbook_state.setdefault("last_winners", [])
    # Replace existing entry for same title+user if re-granted
    last = [x for x in last if not (x.get("title") == title and str(x.get("user_id")) == str(user_id))]
    last.append(w)
    yearbook_state["last_winners"] = last
    await save_duck_state()

    for guild in bot.guilds:
        member = guild.get_member(int(user_id))
        if not member:
            continue
        if role_id:
            role = guild.get_role(int(role_id))
            if role and role not in member.roles:
                try:
                    await member.add_roles(role, reason="Yearbook manual winner")
                except Exception:
                    pass
        try:
            duck_line = ""
            if w.get("duck_given") and duck_id and duck_id in duck_index:
                d = duck_index[duck_id]
                duck_line = f"\n{d['emoji']} **{d['title']}** added to your collection!"
            elif duck_id:
                duck_line = "\n-# Winner duck already owned (no duplicate)."
            await member.send(
                f"📖 You were awarded **{title}** in the Pond Yearbook!\n"
                f"**+{eggs_amt}** eggs.{duck_line}"
            )
        except Exception:
            pass
    return w


YEARBOOK_NOMINATE_MIN_VOTES = 2
YEARBOOK_BALLOT_REWARD = 50
YEARBOOK_MSG_REQUIREMENT = 50
YEARBOOK_COMPETITIVE = [
    ("shell_breaker", "Shell Breaker", "Accomplished the most hatches"),
    ("pond_provider", "Pond Provider", "Earned the most eggs from drops"),
    ("good_egg", "Good Egg", "Earned the most karma"),
    ("lucky_duck", "Lucky Duck", "Most Secret, Quackpot & Error pulls"),
]
YEARBOOK_NOMINATION_POOL = [
    ("Ghost Mallard", "Most likely to reply days later."),
    ("Quacks-a-lot", "Most likely still up at 3am."),
    ("Golden Egg", "Most likely to change the subject."),
    ("Pond Weed", "Most likely watching chat quietly."),
    ("Sitting Duck", "Most likely the joke of the day."),
    ("Ugly Duckling", "Most likely \"new era unlocked.\""),
    ("Mother Duck", "Most likely checking on everyone."),
    ("Bread Duck", "Most likely repeating your own joke."),
    ("Full Pond", "Most likely in every chat at once."),
    ("Hatchling", "Most likely needs the backstory."),
    ("Rare Duck", "Most likely one great line, then gone."),
    ("Nest Egg", "Most likely always \"busy.\""),
    ("Midnight Mallard", "Most likely funnier at night."),
    ("Feather Cap", "Most likely shy about compliments."),
    ("Duck Outta Water", "Most likely confused but committed."),
    ("Plot Duck", "Most likely \"anyway…\" into a new topic."),
    ("Teacher's Duck", "Most likely remembers the rules."),
    ("Class Duck", "Most likely trying to organize chaos."),
    ("Quiet Duck", "Most likely says little, hits hard."),
    ("Online Duck", "Most likely always typed first."),
    ("Lurker Duck", "Most likely reacts, never types."),
    ("Yapper Duck", "Most likely writes a whole essay."),
    ("Chaos Duck", "Most likely adds one more idea."),
    ("Soft Duck", "Most likely big news, tiny message."),
    ("Finale Duck", "Most likely says bye then stays."),
    ("NPC Duck", "Most likely in the background of the story."),
    ("Protag Duck", "Most likely somehow in every story."),
    ("Buffer Duck", "Most likely froze at the worst time."),
    ("Day-One Duck", "Most likely starts with \"remember when.\""),
    ("Screenshot Duck", "Most likely already saved it."),
    ("Lucky Duck", "Most likely wins by accident."),
    ("Wish Duck", "Most likely jokes it into happening."),
    ("Hoarder Duck", "Most likely keeps every link."),
    ("Speed Duck", "Most likely sends five messages in a row."),
    ("Overthink Duck", "Most likely \"wait, ignore that.\""),
    ("Peace Duck", "Most likely wants everyone to get along."),
    ("Thread Duck", "Most likely lost in replies."),
    ("GM Duck", "Most likely says good morning and leaves."),
    ("One-Liner Duck", "Most likely shortest message wins."),
    ("Humble Duck", "Most likely good and won't brag."),
    ("Flex Duck", "Most likely slipped it into chat."),
    ("Bad Timing Duck", "Most likely right words, wrong time."),
    ("Clutch Duck", "Most likely shows up late but useful."),
    ("Lore Duck", "Most likely explains everything."),
    ("Regret Duck", "Most likely wants that message back."),
    ("Vintage Duck", "Most likely using old jokes."),
    ("Throwback Duck", "Most likely brings back old bits."),
    ("Glitch Duck", "Most likely misunderstood, still helped."),
    ("Boss Duck", "Most likely ends the chat with a sticker."),
    ("Yearbook Duck", "Most likely here for the nomination bit."),
]

# Luck tiers that score Best Luck / Lucky Duck
LUCK_RARITIES = {"secret", "quackpot", "mythic", "error"}  # error via is_error flag too


def _roll_egg_count() -> int:
    counts = [c for c, _ in EGG_COUNT_WEIGHTS]
    weights = [w for _, w in EGG_COUNT_WEIGHTS]
    return random.choices(counts, weights=weights, k=1)[0]


def _roll_winter_egg_count() -> int:
    return random.randint(WINTER_EGG_MIN, WINTER_EGG_MAX)


def _roll_winter_drop_chance() -> float:
    return round(
        random.triangular(WINTER_MIN_CHANCE, WINTER_MAX_CHANCE, WINTER_MIN_CHANCE),
        2,
    )


def is_error_mode() -> bool:
    return bool(environment_state.get("error_mode"))


def is_purge_mode() -> bool:
    return bool(environment_state.get("purge_mode"))


def is_rewind_mode() -> bool:
    """Rewind *event* package removed — always False. Status Rewinder is separate."""
    return False


def is_yearbook_enabled() -> bool:
    return bool(yearbook_state.get("enabled"))


def yearbook_week_id() -> str:
    eastern = ZoneInfo("America/New_York")
    return datetime.now(eastern).strftime("%G-W%V")


def yearbook_week_range_footer() -> str:
    """Compact start–end for the active Yearbook cycle.

    If carry_next_monday is set (enabled mid-week), the cycle runs through the
    *next* full week so the first Monday is skipped and progress isn't cut short.
    """
    eastern = ZoneInfo("America/New_York")
    now = datetime.now(eastern)
    week_start = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    start = week_start
    enabled_at = yearbook_state.get("enabled_at")
    if enabled_at:
        try:
            start = datetime.fromtimestamp(float(enabled_at), tz=eastern).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        except (TypeError, ValueError, OSError):
            pass

    end = week_start + timedelta(days=6)  # Sunday of current ISO week
    if yearbook_state.get("carry_next_monday"):
        end = end + timedelta(days=7)  # through next Sunday

    if start.month == end.month:
        span = f"{start.strftime('%b')} {start.day} – {end.day}"
    else:
        span = f"{start.strftime('%b')} {start.day} – {end.strftime('%b')} {end.day}"
    return f"{span} · results Mon"


def _yb_stat(uid: str) -> dict:
    stats = yearbook_state.setdefault("stats", {})
    rec = stats.setdefault(uid, {"hatched": 0, "earned": 0, "karma": 0, "luck": 0, "msgs": 0})
    for k in ("hatched", "earned", "karma", "luck", "msgs"):
        rec.setdefault(k, 0)
    return rec


def yb_add_hatched(uid: str, n: int = 1) -> None:
    if not is_yearbook_enabled():
        return
    if uid in (yearbook_state.get("disqualified") or []):
        return
    _yb_stat(uid)["hatched"] += n


def yb_add_earned(uid: str, n: int) -> None:
    """Drops + air drops only (not gifts/nest/yearbook payouts)."""
    if not is_yearbook_enabled() or n <= 0:
        return
    if uid in (yearbook_state.get("disqualified") or []):
        return
    _yb_stat(uid)["earned"] += n


def yb_add_karma(uid: str, n: int = 1) -> None:
    if not is_yearbook_enabled() or n <= 0:
        return
    if uid in (yearbook_state.get("disqualified") or []):
        return
    _yb_stat(uid)["karma"] += n


def yb_add_luck(uid: str, duck: dict | None) -> None:
    if not is_yearbook_enabled() or not duck:
        return
    if uid in (yearbook_state.get("disqualified") or []):
        return
    rarity = (duck.get("rarity") or "").lower()
    if duck.get("is_error") or rarity in LUCK_RARITIES:
        _yb_stat(uid)["luck"] += 1


def yb_add_msg(uid: str) -> None:
    if not is_yearbook_enabled():
        return
    if uid in (yearbook_state.get("disqualified") or []):
        return
    _yb_stat(uid)["msgs"] += 1


def grant_rewind_from_hatch(uid: str, eggs_hatched: int) -> int:
    """No-op — Rewind event tokens removed. Status Rewinder does not use tokens."""
    return 0


def try_spend_rewind_token(uid: str) -> bool:
    """Allow a free ⏪ only for the hourly Status Rewinder holder."""
    return is_pond_perk("rewinder", str(uid))


def rewind_weather_label(chance: float) -> str:
    if chance <= 8:
        return "📼 Static Mist"
    if chance <= 10:
        return "💧 Neon Drizzle"
    if chance <= 12:
        return "🌆 Synthwave Skies"
    if chance <= 13.5:
        return "💜 Purple Haze"
    return "📺 Static Overload"


def pick_yearbook_titles(n: int = 4) -> list:
    used = set(yearbook_state.get("used_titles") or [])
    pool = [(t, line) for t, line in YEARBOOK_NOMINATION_POOL if t not in used]
    if len(pool) < n:
        yearbook_state["used_titles"] = []
        pool = list(YEARBOOK_NOMINATION_POOL)
    chosen = random.sample(pool, min(n, len(pool)))
    yearbook_state.setdefault("used_titles", []).extend([t for t, _ in chosen])
    return [{"title": t, "line": line} for t, line in chosen]


def ensure_yearbook_week() -> None:
    """Keep week_id in sync when the ISO week changes (if enabled).

    IMPORTANT: never clear stats/votes/ballots here. Monday 00:05 calls this
    *before* resolve; wiping first is what caused empty winner boards.
    Only resolve_yearbook_week() clears counters *after* a successful payout.

    Mid-week enable still uses carry_next_monday / hold_stats_until_payout in
    the week loop so the first Monday can skip pay without destroying data.
    """
    if not yearbook_state.get("enabled"):
        return
    wid = yearbook_week_id()
    if yearbook_state.get("week_id") == wid:
        if not yearbook_state.get("nominate_titles"):
            yearbook_state["nominate_titles"] = pick_yearbook_titles(4)
        return
    # Week boundary — update id only. Keep stats/votes/titles for resolve.
    yearbook_state["week_id"] = wid
    if not yearbook_state.get("nominate_titles"):
        yearbook_state["nominate_titles"] = pick_yearbook_titles(4)



def effective_error_weight() -> float:
    return ERROR_WEIGHT_EVENT if is_error_mode() else ERROR_WEIGHT


async def ensure_environment_for_today() -> dict:
    environment_state.setdefault("error_mode", False)
    environment_state.setdefault("purge_mode", False)
    environment_state.setdefault("egg_emoji_fresh", "🥚")
    environment_state.setdefault("egg_emoji_rotten", "🦠")
    environment_state.setdefault("egg_emoji_error", "🪲")

    # Error Mode: lock at maximum drop stats; skip daily re-roll
    if environment_state.get("error_mode"):
        environment_state["drop_chance_percent"] = ENVIRONMENT_MAX_CHANCE
        environment_state["egg_count"] = 10
        return environment_state

    # Purge Mode: lock drop chance only; keep today's egg_count (or roll if none yet)
    if environment_state.get("purge_mode"):
        environment_state["drop_chance_percent"] = ENVIRONMENT_MAX_CHANCE
        today_str = time.strftime("%Y-%m-%d", time.gmtime())
        if environment_state.get("date") != today_str:
            environment_state["date"] = today_str
            environment_state["egg_count"] = (
                _roll_winter_egg_count() if is_winter_event() else _roll_egg_count()
            )
            await save_duck_state()
        return environment_state

    today_str = time.strftime("%Y-%m-%d", time.gmtime())
    if environment_state.get("date") != today_str:
        environment_state["date"] = today_str
        if is_winter_event():
            environment_state["drop_chance_percent"] = _roll_winter_drop_chance()
            environment_state["egg_count"] = _roll_winter_egg_count()
        else:
            environment_state["drop_chance_percent"] = round(
                random.triangular(
                    ENVIRONMENT_MIN_CHANCE, ENVIRONMENT_MAX_CHANCE, ENVIRONMENT_MIN_CHANCE
                ),
                2,
            )
            environment_state["egg_count"] = _roll_egg_count()
        await save_duck_state()
    elif is_winter_event():
        # Keep live day inside winter bands if event was toggled mid-day
        ch = float(environment_state.get("drop_chance_percent") or 0)
        eggs = int(environment_state.get("egg_count") or 0)
        if ch < WINTER_MIN_CHANCE or ch > WINTER_MAX_CHANCE or eggs < WINTER_EGG_MIN or eggs > WINTER_EGG_MAX:
            environment_state["drop_chance_percent"] = _roll_winter_drop_chance()
            environment_state["egg_count"] = _roll_winter_egg_count()
            await save_duck_state()
    return environment_state


# Last message body per user (normalized) — exact repeat spam cannot roll drops.
# In-memory only; fine to reset on restart.
_last_egg_drop_message_content: dict[int, str] = {}


def _egg_drop_meaningful_len(content: str) -> int:
    """Count only letters and digits — spaces and symbols ($, @, (, etc.) don't count."""
    return sum(1 for ch in content if ch.isalnum())


def message_qualifies_for_egg_drop(message: discord.Message) -> bool:
    """Anti-spam gates for passive egg drops. Karma / daily egg ignore this."""
    content = (message.content or "").strip()
    meaningful = _egg_drop_meaningful_len(content)

    # Stickers / attachments / GIF embeds with little or no real text
    has_stickers = bool(getattr(message, "stickers", None))
    has_attachments = bool(message.attachments)
    has_gif = False
    for att in message.attachments:
        ct = (att.content_type or "").lower()
        fn = (att.filename or "").lower()
        if "gif" in ct or fn.endswith(".gif"):
            has_gif = True
            break
    if not has_gif:
        for emb in message.embeds:
            if emb.type in ("gifv", "image"):
                has_gif = True
                break

    if has_stickers or has_attachments or has_gif:
        if meaningful < DROP_MIN_CONTENT_LENGTH:
            return False

    if meaningful < DROP_MIN_CONTENT_LENGTH:
        return False

    # Exact same text as this user's previous message (copy-paste farming)
    uid = message.author.id
    normalized = content.casefold()
    if _last_egg_drop_message_content.get(uid) == normalized:
        return False
    _last_egg_drop_message_content[uid] = normalized
    return True


# --- In-memory only (short-lived windows, fine to lose on restart) ---
# reaction_karma_granted[str(message_id)] = {
#   "author_id": int,          # message author (receiver of the heart)
#   "reactors": set[user_id],  # who already earned credit for reacting
# }
# Each distinct reactor grants 1 karma to themselves and 1 to the author.
# Re-adding the same reaction after removal does not farm extra points.
reaction_karma_granted = {}
# wave_karma_granted — same shape as reaction_karma_granted, but tracked
# separately since it's a different trigger (👋 in the intro channel).
wave_karma_granted = {}
# recent_joins[member_id] = {"joined_at": float, "welcomed_by": set()}
recent_joins = {}
# invite_cache[guild_id] = {invite_code: uses} — snapshot used to detect
# which invite incremented on a new join.
invite_cache = {}


def default_user_record():
    return {
        "inventory": 0,  # always = fresh + rotten + error (synced)
        "inventory_fresh": 0,
        "inventory_rotten": 0,
        "inventory_error": 0,  # never rots; hidden in UI until > 0
        "inventory_frozen": 0,  # winter; never rots
        # FIFO batches of fresh eggs: {"amount": int, "acquired_at": float}
        "egg_batches": [],
        "last_qualifying_activity_at": None,
        # Eggs won from the nest — still hatchable/giftable, but cannot be
        # donated back into the nest (stops win → re-donate loops). Fresh only.
        "nest_locked": 0,
        "collection": [],
        "last_roll_check_ts": 0,
        "last_daily_egg_date": None,
        "last_gm_date": None,
        "karma": 0,
        "favorites": [],
        # role_id strings already granted — kept even if the role is removed
        "role_rewards_claimed": [],
        "treats": 0,
        "treats_given": 0,
        "treats_received": 0,
        "reply_karma_date": None,
        "reply_karma_count": 0,
        # Egg-gift karma farm cap: 10 counting gifts, then 48h cooldown
        "gift_karma_count": 0,
        "gift_karma_cooldown_until": 0,
        # Pond status preferences (member-controlled via /perks)
        "perk_reminder": False,       # DM when selected (opt-in)
        "perk_anonymous": False,      # status shows perk name only, not display name
        "perk_off_enabled": False,    # skip selection during local quiet hours
        "perk_off_start": 0,          # local hour 0–23 inclusive start
        "perk_off_end": 0,            # local hour 0–23 exclusive end (cross-midnight OK)
        "perk_off_tz": "America/New_York",
    }


def egg_emoji(kind: str = "fresh") -> str:
    """Configured egg emoji; fresh is the default 🥚 replacement everywhere."""
    if kind == "rotten":
        return environment_state.get("egg_emoji_rotten") or "🦠"
    if kind == "error":
        return environment_state.get("egg_emoji_error") or "🪲"
    if kind == "frozen":
        return winter_state.get("egg_emoji_frozen") or "🧊"
    return environment_state.get("egg_emoji_fresh") or "🥚"


# /give transfer fortune — permanent, tied to today's weather drop %. Odds never shown.
# (name, success_rate) ordered by rising drop-chance bands 6–15%.
GIVE_FORTUNE_TIERS = [
    ("Blackwater", 0.30),   # 6–7%
    ("Low Tide", 0.40),     # 8–9%
    ("Still Water", 0.50),  # 10–11%
    ("Tailwind", 0.60),     # 12–13%
    ("Golden Hour", 0.70),  # 14–15%
]


def give_fortune_for_drop_chance(chance: float) -> tuple[str, float]:
    """Map today's drop % into a named fortune + success probability."""
    if chance < 8:
        return GIVE_FORTUNE_TIERS[0]
    if chance < 10:
        return GIVE_FORTUNE_TIERS[1]
    if chance < 12:
        return GIVE_FORTUNE_TIERS[2]
    if chance < 14:
        return GIVE_FORTUNE_TIERS[3]
    return GIVE_FORTUNE_TIERS[4]


def pond_status_active() -> bool:
    if not pond_status_state.get("enabled", True):
        return False
    exp = float(pond_status_state.get("expires_at") or 0)
    return exp > time.time()


def pond_status_perk_id() -> str | None:
    if not pond_status_active():
        return None
    return pond_status_state.get("perk_id")


def pond_status_holder_id() -> str | None:
    if not pond_status_active():
        return None
    return pond_status_state.get("holder_id")


def is_pond_perk(perk_id: str, discord_id: str | None = None) -> bool:
    current = pond_status_perk_id()
    # Legacy id from before Auto Win → Phantom rename
    if perk_id == "phantom" and current == "auto_win":
        current = "phantom"
    if current != perk_id:
        return False
    if discord_id is None:
        return True
    return str(discord_id) == str(pond_status_state.get("holder_id") or "")


def is_phantom_perk(discord_id: str | None = None) -> bool:
    """Ghost air-drop claimer (Phantom / legacy Auto Win)."""
    return is_pond_perk("phantom", discord_id) or is_pond_perk("auto_win", discord_id)


# Short timezone labels → IANA (global server; users type short codes)
_TZ_SHORTCUTS = {
    "et": "America/New_York", "est": "America/New_York", "edt": "America/New_York",
    "eastern": "America/New_York", "ny": "America/New_York", "nyc": "America/New_York",
    "toronto": "America/Toronto", "ca": "America/Toronto", "canada": "America/Toronto",
    "ct": "America/Chicago", "cst": "America/Chicago", "cdt": "America/Chicago", "central": "America/Chicago",
    "mt": "America/Denver", "mst": "America/Denver", "mdt": "America/Denver", "mountain": "America/Denver",
    "pt": "America/Los_Angeles", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
    "pacific": "America/Los_Angeles", "la": "America/Los_Angeles",
    "az": "America/Phoenix", "phoenix": "America/Phoenix",
    "utc": "UTC", "gmt": "UTC", "z": "UTC",
    "uk": "Europe/London", "bst": "Europe/London", "london": "Europe/London",
    "cet": "Europe/Paris", "cest": "Europe/Paris", "eu": "Europe/Paris", "paris": "Europe/Paris",
    "berlin": "Europe/Berlin", "de": "Europe/Berlin",
    "ist": "Asia/Kolkata", "india": "Asia/Kolkata",
    "jst": "Asia/Tokyo", "tokyo": "Asia/Tokyo", "jp": "Asia/Tokyo",
    "aest": "Australia/Sydney", "aedt": "Australia/Sydney", "sydney": "Australia/Sydney", "au": "Australia/Sydney",
    "nz": "Pacific/Auckland", "nzst": "Pacific/Auckland",
    "sgt": "Asia/Singapore", "singapore": "Asia/Singapore",
    "hkt": "Asia/Hong_Kong", "hk": "Asia/Hong_Kong",
    "kst": "Asia/Seoul", "kr": "Asia/Seoul",
    "brt": "America/Sao_Paulo", "br": "America/Sao_Paulo",
}


def resolve_timezone_input(raw: str) -> str | None:
    """Map short codes or IANA names to a valid zone. Case-insensitive."""
    s = (raw or "").strip().strip(".")
    if not s:
        return None
    # Strip common noise: "ET.", "e.t.", "US Eastern"
    key = s.casefold().replace(" ", "_").replace(".", "").replace("-", "_")
    if key in _TZ_SHORTCUTS:
        return _TZ_SHORTCUTS[key]
    # Title-case IANA segments: america/new_york → America/New_York
    def _iana_title(text: str) -> str:
        parts = text.replace(" ", "_").split("/")
        return "/".join(
            "_".join(seg.capitalize() for seg in part.split("_"))
            for part in parts
        )

    candidates = [
        s,
        s.replace(" ", "_"),
        key,
        _iana_title(s),
        _iana_title(s.casefold()),
    ]
    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            ZoneInfo(candidate)
            return candidate
        except Exception:
            continue
    return None


def user_in_perk_off_hours(rec: dict, when: float | None = None) -> bool:
    """True if this member's local clock is inside their off-hours window."""
    if not rec.get("perk_off_enabled"):
        return False
    tz_name = rec.get("perk_off_tz") or "America/New_York"
    try:
        tz = ZoneInfo(str(tz_name))
    except Exception:
        tz = ZoneInfo("America/New_York")
    now = datetime.fromtimestamp(when if when is not None else time.time(), tz=tz)
    hour = now.hour
    try:
        start = int(rec.get("perk_off_start") or 0) % 24
        end = int(rec.get("perk_off_end") or 0) % 24
    except (TypeError, ValueError):
        return False
    if start == end:
        # Full-day quiet if enabled with identical ends — treat as always off
        return True
    if start < end:
        return start <= hour < end
    # Crosses midnight e.g. 22 → 8
    return hour >= start or hour < end


def perk_off_hours_span(rec: dict) -> int:
    """Length of configured off-hours window in hours (0 if disabled)."""
    if not rec.get("perk_off_enabled"):
        return 0
    try:
        start = int(rec.get("perk_off_start") or 0) % 24
        end = int(rec.get("perk_off_end") or 0) % 24
    except (TypeError, ValueError):
        return 0
    if start == end:
        return 24
    if start < end:
        return end - start
    return (24 - start) + end


def pond_status_selection_weight(discord_id: str) -> float:
    """Higher weight for larger off-hours windows. Cap 2×. Min 4h before any boost."""
    rec = get_user_record(str(discord_id))
    span = perk_off_hours_span(rec)
    if span < 4:
        return 1.0
    # ~+0.05 per hour past the floor, hard-capped at 2×
    weight = 1.0 + 0.05 * span
    return min(2.0, max(1.25, weight))


def note_status_activity(discord_id: str) -> None:
    """Rolling 24h qualifying message count for status eligibility."""
    rec = get_user_record(discord_id)
    now = time.time()
    last = float(rec.get("last_qualifying_activity_at") or 0)
    if last and (now - last) > POND_STATUS_ACTIVE_WINDOW:
        rec["status_msgs_48h"] = 0
    rec["status_msgs_48h"] = int(rec.get("status_msgs_48h") or 0) + 1
    # Charm: only "on" while the holder is actually chatting
    if is_pond_perk("charm", str(discord_id)):
        pond_status_state["charm_last_active_at"] = now


def eligible_pond_status_holders() -> list[str]:
    """Members active in last 24h with enough msgs, not in personal off-hours."""
    now = time.time()
    out = []
    for uid, rec in duck_users.items():
        last = float(rec.get("last_qualifying_activity_at") or 0)
        if not last or (now - last) > POND_STATUS_ACTIVE_WINDOW:
            continue
        if int(rec.get("status_msgs_48h") or 0) < POND_STATUS_MIN_MSGS:
            continue
        if user_in_perk_off_hours(rec, now):
            continue
        out.append(str(uid))
    return out


def _mood_band_for_drop_chance(chance: float) -> list[str]:
    if chance < 9:
        return POND_STATUS_MOOD_LOW
    if chance < 13:
        return POND_STATUS_MOOD_MID
    return POND_STATUS_MOOD_HIGH


def pick_pond_status_mood(chance: float | None = None) -> str:
    if chance is None:
        chance = float(environment_state.get("drop_chance_percent") or ENVIRONMENT_MIN_CHANCE)
    return random.choice(_mood_band_for_drop_chance(chance))


def _perk_ids_for_tier(tier: str) -> list[str]:
    if tier == "common":
        return list(POND_COMMON_PERK_IDS)
    if tier == "uncommon":
        return list(POND_UNCOMMON_PERK_IDS)
    return list(POND_RARE_PERK_IDS)


def roll_pond_status_selection() -> tuple[str | None, str | None, str]:
    """Return (perk_id|None, holder_id|None, status_text)."""
    chance = float(environment_state.get("drop_chance_percent") or ENVIRONMENT_MIN_CHANCE)
    tiers = [t for t, _w in POND_TIER_WEIGHTS]
    weights = [w for _t, w in POND_TIER_WEIGHTS]
    tier = random.choices(tiers, weights=weights, k=1)[0]

    if tier == "common" and random.random() * 100 < POND_COMMON_NOBODY_WEIGHT:
        text = pick_pond_status_mood(chance)
        return None, None, text

    candidates = _perk_ids_for_tier(tier)
    # Suppress thief during purge, rewinder optional during rewind event
    filtered = []
    for pid in candidates:
        if pid == "thief" and is_purge_mode():
            continue
        if pid in ("yellow_snow", "fort") and not is_winter_event():
            continue
        filtered.append(pid)
    if not filtered:
        text = pick_pond_status_mood(chance)
        return None, None, text

    perk_id = random.choice(filtered)
    holders = eligible_pond_status_holders()
    if not holders:
        text = pick_pond_status_mood(chance)
        return None, None, text
    weights = [pond_status_selection_weight(h) for h in holders]
    holder = random.choices(holders, weights=weights, k=1)[0]
    # status_text filled in rotate_pond_status as "EMOJI DisplayName"
    return perk_id, holder, ""


async def apply_pond_status_presence(bot: commands.Bot) -> None:
    text = (pond_status_state.get("status_text") or "steady as usual")[:128]
    try:
        await bot.change_presence(activity=discord.CustomActivity(name=text))
    except Exception as e:
        print(f"[pond_status] presence failed: {e}")


async def rotate_pond_status(bot: commands.Bot) -> None:
    """Pick a new perk/mood and push bot presence. Expires at next Eastern top-of-hour."""
    if not pond_status_state.get("enabled", True):
        return
    await ensure_environment_for_today()
    perk_id, holder_id, status_text = roll_pond_status_selection()
    pond_status_state["perk_id"] = perk_id
    pond_status_state["holder_id"] = holder_id
    # Align to clock hours (ET), not a rolling 60 minutes from whenever we started
    pond_status_state["expires_at"] = next_pond_status_hour_ts()
    pond_status_state["blessed_eggs_given"] = 0
    pond_status_state["yellow_snow_shots"] = 0
    pond_status_state["mirror_pending"] = None
    pond_status_state["charm_last_active_at"] = 0.0
    pond_status_state["holder_guild_id"] = None
    pond_status_state["perk_label"] = None

    if perk_id and holder_id:
        emoji, name, _t = POND_PERKS[perk_id]
        pond_status_state["perk_label"] = f"{emoji} {name}"
        display = None
        for g in bot.guilds:
            member = g.get_member(int(holder_id))
            if member is not None:
                display = member.display_name
                pond_status_state["holder_guild_id"] = str(g.id)
                break
        if not pond_status_state["holder_guild_id"] and bot.guilds:
            pond_status_state["holder_guild_id"] = str(bot.guilds[0].id)
        if not display:
            display = "Someone"
        # Anonymous: show perk name only (no display name)
        holder_rec = get_user_record(holder_id)
        if holder_rec.get("perk_anonymous"):
            status_text = f"{emoji} {name}"[:128]
        else:
            status_text = f"{emoji} {display}"[:128]
    else:
        mood = status_text or pick_pond_status_mood()
        status_text = mood
        pond_status_state["perk_label"] = mood

    pond_status_state["status_text"] = status_text
    await save_duck_state()
    await apply_pond_status_presence(bot)
    who = f"holder={holder_id} perk={perk_id}" if holder_id else "nobody"
    print(
        f"[pond_status] {pond_status_state['status_text']} "
        f"label={pond_status_state.get('perk_label')} ({who}) "
        f"until {pond_status_state['expires_at']:.0f}"
    )
    # Opt-in reminder DM (skipped if they somehow had off-hours — already filtered)
    if perk_id and holder_id:
        try:
            rec = get_user_record(holder_id)
            if rec.get("perk_reminder") and not user_in_perk_off_hours(rec):
                label = pond_status_state.get("perk_label") or perk_id
                left = max(0, int(float(pond_status_state.get("expires_at") or 0) - time.time()))
                mins = left // 60
                user = await bot.fetch_user(int(holder_id))
                await user.send(
                    f"**{label}** is on you for about **{mins}** minute(s).\n"
                    f"-# Presence shows your name · details in `/perks`"
                )
        except Exception as e:
            print(f"[pond_status] reminder DM failed for {holder_id}: {e}")


def charm_is_hot() -> bool:
    """True if Charm is active and the holder chatted within CHARM_ACTIVE_SECONDS."""
    if not is_pond_perk("charm"):
        return False
    last = float(pond_status_state.get("charm_last_active_at") or 0)
    return last > 0 and (time.time() - last) <= CHARM_ACTIVE_SECONDS


YELLOW_SNOW_MAX_SHOTS = 10


def winter_team_is_trailing(team: str) -> bool:
    """True if this team is 25+ points behind the other."""
    sn = int(winter_state.get("score_nice") or 0)
    sa = int(winter_state.get("score_naughty") or 0)
    if team == "nice":
        return (sa - sn) >= WINTER_CATCHUP_GAP
    if team == "naughty":
        return (sn - sa) >= WINTER_CATCHUP_GAP
    return False


def snowball_points(discord_id: str, team: str) -> tuple[int, str]:
    """Points for one snowball plus a short reason tag.

    Trailing by 25+: 2 pts. Ken's on the trailing team: 3 pts (first 10 this hour).
    Otherwise Ken's = 2 (first 10), else 1. Boost drops as soon as the gap is under 25.
    """
    trailing = winter_team_is_trailing(team)
    ken = False
    if is_pond_perk("yellow_snow", discord_id):
        used = int(pond_status_state.get("yellow_snow_shots") or 0)
        if used < YELLOW_SNOW_MAX_SHOTS:
            ken = True
            pond_status_state["yellow_snow_shots"] = used + 1
    if trailing and ken:
        return 3, "📈🟡"
    if trailing:
        return 2, "📈"
    if ken:
        return 2, "🟡"
    return 1, ""


def effective_drop_chance_percent(discord_id: str | None = None) -> float:
    """Base weather chance, modified by Charm / Magnetic.

    Magnetic doubles whatever the current rate is (weather, winter, error mode).
    It does not keep its own static number.
    """
    base = float(environment_state.get("drop_chance_percent") or ENVIRONMENT_MIN_CHANCE)
    if is_pond_perk("magnetic", discord_id):
        return min(100.0, base * 2.0)
    # Charm: 2x for everyone only while the holder is actively chatting
    if charm_is_hot():
        return min(100.0, base * 2.0)
    return base


def effective_eggs_per_drop(discord_id: str | None = None) -> int:
    """Magnetic doubles the current eggs-per-drop. No static cap of its own."""
    base = int(environment_state.get("egg_count") or 5)
    if is_pond_perk("magnetic", discord_id):
        return max(1, base * 2)
    return base


def apply_earn_egg_modifiers(discord_id: str, amount: int) -> int:
    """Fragile halves earned eggs (floor at 1 if amount > 0)."""
    if amount <= 0:
        return 0
    if is_pond_perk("fragile", discord_id):
        return max(1, amount // 2) if amount > 1 else amount
    return amount



def _sync_inventory_total(rec: dict) -> None:
    rec["inventory"] = (
        int(rec.get("inventory_fresh") or 0)
        + int(rec.get("inventory_rotten") or 0)
        + int(rec.get("inventory_error") or 0)
        + int(rec.get("inventory_frozen") or 0)
    )


def _migrate_egg_inventory(rec: dict) -> None:
    """One-time: old single inventory → all fresh with one batch."""
    if (
        "inventory_fresh" in rec
        and "inventory_rotten" in rec
        and "inventory_error" in rec
    ):
        rec.setdefault("inventory_frozen", 0)
        return
    inv = int(rec.get("inventory") or 0)
    rec["inventory_fresh"] = inv
    rec["inventory_rotten"] = 0
    rec["inventory_error"] = 0
    rec["inventory_frozen"] = 0
    rec["egg_batches"] = [{"amount": inv, "acquired_at": time.time()}] if inv > 0 else []
    _sync_inventory_total(rec)


def _eastern_today_str() -> str:
    return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def _rot_bonus_seconds_today(rec: dict) -> int:
    """Extra life from today's qualifying messages (Eastern day). Not cumulative across days."""
    if rec.get("activity_date") != _eastern_today_str():
        return 0
    msgs = int(rec.get("activity_msgs_today") or 0)
    for threshold, hours in ROT_MSG_BONUS_HOURS:
        if msgs >= threshold:
            return hours * 3600
    return 0


def _batch_is_eligible(batch: dict, now: float, bonus_seconds: int) -> bool:
    acquired = float(batch.get("acquired_at") or 0)
    return (now - acquired) >= (ROT_AFTER_SECONDS + bonus_seconds)


def maybe_apply_egg_rot(rec: dict) -> int:
    """At most once per 12h: rot ~10% of eligible fresh eggs (min 5, max 20).
    Oldest eligible batches first. Never drives inventory negative.
    """
    now = time.time()
    last = rec.get("last_rot_check_at")
    if last is not None and (now - float(last)) < ROT_CHECK_INTERVAL:
        return 0
    rec["last_rot_check_at"] = now

    batches = rec.get("egg_batches") or []
    if not batches and int(rec.get("inventory_fresh") or 0) > 0:
        batches = [{"amount": int(rec["inventory_fresh"]), "acquired_at": now}]
        rec["egg_batches"] = batches

    bonus = _rot_bonus_seconds_today(rec)
    eligible = sum(
        int(b.get("amount") or 0)
        for b in batches
        if _batch_is_eligible(b, now, bonus)
    )
    if eligible <= 0:
        return 0

    # ~10% of eligible, clamped to [5, 20], never more than eligible
    to_rot = int(eligible * ROT_PER_CHECK_PCT)
    to_rot = max(ROT_PER_CHECK_MIN, min(ROT_PER_CHECK_MAX, to_rot))
    to_rot = min(eligible, to_rot)
    remaining = to_rot
    new_batches = []
    for b in batches:
        amt = int(b.get("amount") or 0)
        acquired = float(b.get("acquired_at") or 0)
        if remaining <= 0 or not _batch_is_eligible(b, now, bonus):
            if amt > 0:
                new_batches.append({"amount": amt, "acquired_at": acquired})
            continue
        take = min(amt, remaining)
        amt -= take
        remaining -= take
        if amt > 0:
            new_batches.append({"amount": amt, "acquired_at": acquired})

    actually = to_rot - remaining
    if actually <= 0:
        return 0

    rec["egg_batches"] = new_batches
    fresh = max(0, int(rec.get("inventory_fresh") or 0) - actually)
    rec["inventory_fresh"] = fresh
    rec["inventory_rotten"] = int(rec.get("inventory_rotten") or 0) + actually
    locked = int(rec.get("nest_locked") or 0)
    if locked > fresh:
        rec["nest_locked"] = fresh
    _sync_inventory_total(rec)
    return actually


def get_user_record(discord_id: str) -> dict:
    """Like duck_users.setdefault(), but also backfills new fields onto
    older records that were saved before this feature existed.
    """
    rec = duck_users.setdefault(discord_id, default_user_record())
    rec.setdefault("last_daily_egg_date", None)
    rec.setdefault("last_gm_date", None)
    rec.setdefault("karma", 0)
    rec.setdefault("favorites", [])
    rec.setdefault("role_rewards_claimed", [])
    rec.setdefault("nest_locked", 0)
    rec.setdefault("treats", 0)
    rec.setdefault("treats_given", 0)
    rec.setdefault("treats_received", 0)
    rec.setdefault("rewind_tokens", 0)
    rec.setdefault("rewind_hatch_progress", 0)
    rec.setdefault("egg_batches", [])
    rec.setdefault("last_qualifying_activity_at", None)
    rec.setdefault("last_rot_check_at", None)
    rec.setdefault("activity_date", None)
    rec.setdefault("activity_msgs_today", 0)
    rec.setdefault("gift_karma_count", 0)
    rec.setdefault("gift_karma_cooldown_until", 0)
    rec.setdefault("perk_reminder", False)
    rec.setdefault("perk_anonymous", False)
    rec.setdefault("perk_off_enabled", False)
    rec.setdefault("perk_off_start", 0)
    rec.setdefault("perk_off_end", 0)
    rec.setdefault("perk_off_tz", "America/New_York")
    # One-time style cleanup: duplicate ids inflate /collection summary
    col = rec.get("collection")
    if isinstance(col, list) and len(col) != len(set(col)):
        rec["collection"] = dedupe_owned_ids(col)
    favs = rec.get("favorites")
    if isinstance(favs, list) and len(favs) != len(set(favs)):
        rec["favorites"] = dedupe_owned_ids(favs)
    _migrate_egg_inventory(rec)
    rec.setdefault("inventory_fresh", 0)
    rec.setdefault("inventory_rotten", 0)
    rec.setdefault("inventory_error", 0)
    rec.setdefault("inventory_frozen", 0)
    # Scheduled rot only (max once / 12h) — not every inventory glance
    maybe_apply_egg_rot(rec)
    if rec["nest_locked"] > int(rec.get("inventory_fresh") or 0):
        rec["nest_locked"] = int(rec.get("inventory_fresh") or 0)
    _sync_inventory_total(rec)
    return rec


def donatable_egg_count(discord_id: str) -> int:
    """Fresh eggs that may go in the nest (fresh minus nest-locked). Rotten/error excluded."""
    rec = get_user_record(discord_id)
    return max(0, int(rec.get("inventory_fresh") or 0) - int(rec.get("nest_locked") or 0))


def record_qualifying_activity(discord_id: str) -> None:
    """Track last activity + Eastern-day qualifying message count (for rot life bonus)."""
    rec = get_user_record(discord_id)
    rec["last_qualifying_activity_at"] = time.time()
    today = _eastern_today_str()
    if rec.get("activity_date") != today:
        rec["activity_date"] = today
        rec["activity_msgs_today"] = 0
    rec["activity_msgs_today"] = int(rec.get("activity_msgs_today") or 0) + 1
    note_status_activity(discord_id)
    yb_add_msg(discord_id)


GIFT_KARMA_MAX_GIFTS = 10
GIFT_KARMA_COOLDOWN_SECONDS = 48 * 3600


def try_award_gift_karma(discord_id: str, points: int) -> bool:
    """Award gift-related karma if under the 10-gift / 48h cap. Returns True if awarded."""
    if points <= 0:
        return False
    rec = get_user_record(discord_id)
    now = time.time()
    until = float(rec.get("gift_karma_cooldown_until") or 0)
    if until and now < until:
        return False
    # Cooldown finished — reset the window
    if until and now >= until:
        rec["gift_karma_count"] = 0
        rec["gift_karma_cooldown_until"] = 0
    count = int(rec.get("gift_karma_count") or 0)
    if count >= GIFT_KARMA_MAX_GIFTS:
        # Safety: force cooldown if somehow over without until
        rec["gift_karma_cooldown_until"] = now + GIFT_KARMA_COOLDOWN_SECONDS
        return False
    award_karma(discord_id, points)
    count += 1
    rec["gift_karma_count"] = count
    if count >= GIFT_KARMA_MAX_GIFTS:
        rec["gift_karma_cooldown_until"] = now + GIFT_KARMA_COOLDOWN_SECONDS
    return True


def award_karma(discord_id: str, points: int = 1):
    rec = get_user_record(discord_id)
    rec["karma"] = rec.get("karma", 0) + points
    if points > 0:
        yb_add_karma(discord_id, points)
    # Normal: 10 karma → 1 egg. Sunshine perk: 10 karma → 50 eggs (that hour only).
    # Each conversion also has a tiny chance at an error egg (same as rotten item rate).
    eggs_per_threshold = 50 if is_pond_perk("sunshine", discord_id) else 1
    error_eggs_found = 0
    while rec["karma"] >= KARMA_PER_EGG:
        rec["karma"] -= KARMA_PER_EGG
        add_eggs(discord_id, eggs_per_threshold, kind="fresh")
        if random.random() < ERROR_EGG_GAIN_CHANCE_ROTTEN:
            add_eggs(discord_id, 1, kind="error")
            error_eggs_found += 1
    if error_eggs_found and _bot is not None:
        try:
            asyncio.create_task(_dm_karma_error_egg(discord_id, error_eggs_found))
        except Exception:
            pass


async def _dm_karma_error_egg(discord_id: str, count: int = 1):
    try:
        user = await _bot.fetch_user(int(discord_id))
        if count <= 1:
            await user.send("Woah! You just found an error egg through karma.")
        else:
            await user.send(
                f"Woah! You just found **{count}** error eggs through karma."
            )
    except Exception:
        pass


def remove_karma(discord_id: str, points: int = 1):
    rec = get_user_record(discord_id)
    rec["karma"] = max(rec.get("karma", 0) - points, 0)


def add_eggs(discord_id: str, amount: int, kind: str = "fresh", *, skip_status_mods: bool = False):
    """Add eggs. kind: 'fresh' | 'rotten' | 'error'. Fresh gets a FIFO batch timestamp.
    Does not save — caller should await save_duck_state().

    Status mods (unless skip_status_mods):
    - Fragile: half amount
    - Slippery: fresh eggs go to nest instead of inventory (still nest entries)
    - Mirror: 50% chance next other chatter mirrors the amount
    """
    if amount <= 0:
        return
    discord_id = str(discord_id)
    if not skip_status_mods:
        amount = apply_earn_egg_modifiers(discord_id, amount)
        if amount <= 0:
            return

    # Slippery: divert fresh earnings into the community nest (if nest is online)
    if (
        not skip_status_mods
        and kind == "fresh"
        and is_pond_perk("slippery", discord_id)
        and amount > 0
    ):
        gid = pond_status_state.get("holder_guild_id")
        if gid and is_nest_enabled(str(gid)):
            st = get_nest_state(str(gid))
            if not is_nest_last_winner(st, discord_id):
                entries = st.setdefault("entries", {})
                current = int(entries.get(discord_id) or 0)
                is_new = current == 0
                cap = nest_individual_cap(st, including_new=is_new)
                room = max(0, cap - current)
                put = min(amount, room)
                if put > 0:
                    st["pool_total"] = int(st.get("pool_total") or NEST_BASELINE) + put
                    entries[discord_id] = current + put
                    amount -= put
                    if is_pond_perk("mirror", discord_id) and random.random() < 0.5:
                        pond_status_state["mirror_pending"] = {
                            "amount": put,
                            "from_id": discord_id,
                        }
                if amount <= 0:
                    return
                # Cap/block leftover falls through to inventory
        # Nest offline / blocked / over cap → fall through and put eggs in inventory normally

    rec = get_user_record(discord_id)
    if kind == "rotten":
        rec["inventory_rotten"] = int(rec.get("inventory_rotten") or 0) + amount
    elif kind == "error":
        rec["inventory_error"] = int(rec.get("inventory_error") or 0) + amount
    elif kind == "frozen":
        rec["inventory_frozen"] = int(rec.get("inventory_frozen") or 0) + amount
    else:
        rec["inventory_fresh"] = int(rec.get("inventory_fresh") or 0) + amount
        batches = rec.setdefault("egg_batches", [])
        batches.append({"amount": amount, "acquired_at": time.time()})
    _sync_inventory_total(rec)

    # Mirror: next different chatter may receive the same amount
    if (
        not skip_status_mods
        and is_pond_perk("mirror", discord_id)
        and amount > 0
        and random.random() < 0.5
    ):
        pond_status_state["mirror_pending"] = {
            "amount": amount,
            "from_id": discord_id,
        }


# Set once in DuckCog.cog_load() from bot.db_pool — avoids any circular
# import back into the main bot file.
_pool = None
_bot = None


async def load_duck_state():
    global duck_index, duck_users, duck_config, duck_stats, pending_invite_karma, redeem_codes, nest_state, environment_state, pending_gifts, air_drop_state, duck_series, series_order, yearbook_state, full_moon_purge_state, winter_state, pond_status_state
    if _pool is None:
        return
    try:
        async with _pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, value FROM bot_state WHERE key IN "
                "('duck_index','duck_users','duck_config','duck_stats','duck_pending_invites',"
                "'duck_redeem_codes','duck_nest_state','duck_environment','duck_pending_gifts',"
                "'duck_air_drop_state','duck_series','duck_series_order','duck_yearbook',"
                "'duck_full_moon_purge','duck_winter','duck_pond_status')"
            )
            data = {row["key"]: json.loads(row["value"]) for row in rows}
            duck_index = data.get("duck_index", {})
            duck_users = data.get("duck_users", {})
            duck_config = data.get("duck_config", {})
            duck_stats = data.get("duck_stats", {"total_dropped": 0})
            pending_invite_karma = data.get("duck_pending_invites", {})
            redeem_codes = data.get("duck_redeem_codes", {})
            nest_state = data.get("duck_nest_state", {})
            pending_gifts = data.get("duck_pending_gifts", {})
            air_drop_state = data.get("duck_air_drop_state", {})
            duck_series = data.get("duck_series", {})
            so = data.get("duck_series_order")
            series_order = list(so) if isinstance(so, list) else []
            yb = data.get("duck_yearbook")
            if isinstance(yb, dict):
                yearbook_state.update(yb)
            fmp = data.get("duck_full_moon_purge")
            if isinstance(fmp, dict):
                full_moon_purge_state.update(fmp)
            wn = data.get("duck_winter")
            if isinstance(wn, dict):
                winter_state.update(wn)
                pl = winter_state.get("players") or {}
                if isinstance(pl, dict):
                    winter_state["players"] = {str(k): v for k, v in pl.items()}
            ps = data.get("duck_pond_status")
            if isinstance(ps, dict):
                pond_status_state.update(ps)
            environment_state = data.get(
                "duck_environment",
                {
                    "date": None,
                    "drop_chance_percent": ENVIRONMENT_MIN_CHANCE,
                    "egg_count": 1,
                    "error_mode": False,
                    "purge_mode": False,
                },
            )
            environment_state.setdefault("egg_count", 5)  # backfill for saves from before this field existed
            environment_state.setdefault("error_mode", False)
            environment_state.setdefault("purge_mode", False)
            environment_state["rewind_mode"] = False  # event package removed
            environment_state.setdefault("egg_emoji_fresh", "🥚")
            environment_state.setdefault("egg_emoji_rotten", "🦠")
            environment_state.setdefault("egg_emoji_error", "🪲")
            print(f"[duck_db] loaded {len(duck_index)} duck(s), {len(duck_users)} user record(s), {len(pending_gifts)} pending gift(s)")

        # One-time migration: fix any ducks saved under the old rarity
        # keys ('mythic'/'ghost') before this rename.
        migrated = 0
        for duck in duck_index.values():
            old_rarity = duck.get("rarity")
            if old_rarity in LEGACY_RARITY_RENAMES:
                duck["rarity"] = LEGACY_RARITY_RENAMES[old_rarity]
                migrated += 1
        if migrated:
            print(f"[duck_db] migrated {migrated} duck(s) off legacy rarity names")
            await save_duck_state()
    except Exception as e:
        print(f"[duck_db] load failed: {e}")


_debounced_save_task: asyncio.Task | None = None


async def save_duck_state() -> bool:
    if _pool is None:
        return False
    try:
        async with _pool.acquire() as conn:
            await conn.executemany(
                """
                INSERT INTO bot_state (key, value) VALUES ($1, $2::jsonb)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """,
                [
                    ("duck_index", json.dumps(duck_index)),
                    ("duck_users", json.dumps(duck_users)),
                    ("duck_config", json.dumps(duck_config)),
                    ("duck_stats", json.dumps(duck_stats)),
                    ("duck_pending_invites", json.dumps(pending_invite_karma)),
                    ("duck_redeem_codes", json.dumps(redeem_codes)),
                    ("duck_nest_state", json.dumps(nest_state)),
                    ("duck_environment", json.dumps(environment_state)),
                    ("duck_pending_gifts", json.dumps(pending_gifts)),
                    ("duck_air_drop_state", json.dumps(air_drop_state)),
                    ("duck_series", json.dumps(duck_series)),
                    ("duck_series_order", json.dumps(series_order)),
                    ("duck_yearbook", json.dumps(yearbook_state)),
                    ("duck_full_moon_purge", json.dumps(full_moon_purge_state)),
                    ("duck_winter", json.dumps(winter_state)),
                    ("duck_pond_status", json.dumps(pond_status_state)),
                ],
            )
        return True
    except Exception as e:
        print(f"[duck_db] save failed: {e}")
        return False


def schedule_debounced_save(delay: float = 4.0) -> None:
    """Coalesce bursty writes (e.g. many treats) into one DB save."""
    global _debounced_save_task

    async def _flush():
        global _debounced_save_task
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        _debounced_save_task = None
        await save_duck_state()

    if _debounced_save_task is not None and not _debounced_save_task.done():
        return
    _debounced_save_task = asyncio.create_task(_flush())


def series_key(name: str) -> str:
    return name.strip().casefold()


def ordered_series_keys(candidate_keys: list[str] | None = None) -> list[str]:
    """Manual series_order first, then any remaining by created_at (oldest → newest)."""
    if candidate_keys is None:
        pool = set(duck_series.keys())
    else:
        pool = set(candidate_keys)
    ordered: list[str] = []
    seen: set[str] = set()
    for key in series_order:
        k = str(key).casefold()
        if k in pool and k not in seen and k in duck_series:
            ordered.append(k)
            seen.add(k)
    rest = [
        k for k in pool
        if k not in seen and k in duck_series
    ]
    rest.sort(key=lambda k: float((duck_series.get(k) or {}).get("created_at") or 0))
    ordered.extend(rest)
    return ordered


def set_series_order_from_names(names: list[str]) -> tuple[list[str], list[str]]:
    """Replace series_order from typed names. Returns (applied_display_names, missing_names)."""
    global series_order
    applied: list[str] = []
    missing: list[str] = []
    new_order: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = (raw or "").strip()
        if not name:
            continue
        key = series_key(name)
        entry = duck_series.get(key)
        if not entry:
            missing.append(name)
            continue
        if key in seen:
            continue
        seen.add(key)
        new_order.append(key)
        applied.append(entry.get("name") or name)
    series_order = new_order
    return applied, missing


def prune_series_order() -> None:
    """Drop order entries that no longer exist."""
    global series_order
    series_order = [k for k in series_order if k in duck_series]


def list_series_names() -> list[str]:
    """Display names in configured order (manual list, then creation order)."""
    return [
        (duck_series[k].get("name") or k)
        for k in ordered_series_keys()
    ]


def toggle_duck_in_series(series_name: str, duck_id: str) -> str:
    """Add duck to series, or remove if already present. Returns
    'added' | 'removed' | 'removed_series' (series deleted because empty).
    """
    key = series_key(series_name)
    if not key:
        raise ValueError("Series name cannot be empty.")
    if duck_id not in duck_index:
        raise ValueError("Duck not in index.")

    entry = duck_series.get(key)
    if entry is None:
        duck_series[key] = {
            "name": series_name.strip(),
            "duck_ids": [duck_id],
            "created_at": time.time(),
            "hidden_from_archive": False,
        }
        return "added"

    ids = entry.setdefault("duck_ids", [])
    if duck_id in ids:
        ids.remove(duck_id)
        if not ids:
            duck_series.pop(key, None)
            prune_series_order()
            return "removed_series"
        return "removed"

    ids.append(duck_id)
    return "added"


def remove_duck_from_all_series(duck_id: str) -> None:
    """Drop a duck id from every series (e.g. on permanent delete / rename)."""
    empty_keys = []
    for key, entry in duck_series.items():
        ids = entry.get("duck_ids") or []
        if duck_id in ids:
            ids.remove(duck_id)
        if not ids:
            empty_keys.append(key)
    for key in empty_keys:
        duck_series.pop(key, None)
    if empty_keys:
        prune_series_order()


def get_air_drop_state(guild_id: str) -> dict:
    state = air_drop_state.setdefault(
        guild_id,
        {
            "active": None,
            "next_drop_at": None,
            "last_activity_at": None,
            "last_drop_ended_at": None,
            "heat_events": [],
        },
    )
    state.setdefault("active", None)
    state.setdefault("next_drop_at", None)
    state.setdefault("last_activity_at", None)
    state.setdefault("last_drop_ended_at", None)
    state.setdefault("heat_events", [])
    return state


def prune_air_drop_heat(guild_id: str, now: float | None = None) -> list:
    """Drop heat events older than the window. Returns remaining events."""
    now = now if now is not None else time.time()
    state = get_air_drop_state(guild_id)
    cutoff = now - AIR_DROP_HEAT_WINDOW
    events = [e for e in state.get("heat_events") or [] if float(e.get("ts", 0)) >= cutoff]
    state["heat_events"] = events
    return events


def record_air_drop_heat(guild_id: str, user_id: str) -> None:
    """Log a qualifying message toward heat (air-drop channel only)."""
    now = time.time()
    state = get_air_drop_state(guild_id)
    events = state.setdefault("heat_events", [])
    events.append({"ts": now, "uid": str(user_id)})
    prune_air_drop_heat(guild_id, now)


def measure_air_drop_heat(guild_id: str) -> str:
    """Return 'hot' | 'warm' | 'quiet' from recent qualifying chat."""
    events = prune_air_drop_heat(guild_id)
    if not events:
        return "quiet"
    msgs = len(events)
    users = len({e.get("uid") for e in events if e.get("uid")})
    if msgs >= AIR_DROP_HOT_MSGS and users >= AIR_DROP_HOT_USERS:
        return "hot"
    if msgs >= AIR_DROP_WARM_MSGS and users >= AIR_DROP_WARM_USERS:
        return "warm"
    return "quiet"


def schedule_next_air_drop(guild_id: str) -> float:
    """Set next_drop_at from current chat heat. Returns that timestamp."""
    tier = measure_air_drop_heat(guild_id)
    if tier == "hot":
        delay = random.randint(AIR_DROP_HOT_MIN, AIR_DROP_HOT_MAX)
    elif tier == "warm":
        delay = random.randint(AIR_DROP_WARM_MIN, AIR_DROP_WARM_MAX)
    else:
        delay = random.randint(AIR_DROP_QUIET_MIN, AIR_DROP_QUIET_MAX)
    when = time.time() + delay
    get_air_drop_state(guild_id)["next_drop_at"] = when
    return when


def roll_air_drop_slots() -> int:
    slots = [s for s, _ in AIR_DROP_SLOT_WEIGHTS]
    weights = [w for _, w in AIR_DROP_SLOT_WEIGHTS]
    return random.choices(slots, weights=weights, k=1)[0]


def build_air_drop_announce_embed(
    eggs: int,
    *,
    kind: str = "messages",
    target: int | None = None,
    emoji: str | None = None,
    slots: int = 1,
) -> discord.Embed:
    slots = max(1, int(slots))
    if kind == "reaction":
        title = "# 🎯 Egg Drop"
        if slots == 1:
            body = f"First person to react {emoji} to this post gets **{eggs}** eggs!"
        else:
            body = (
                f"First **{slots}** people to react {emoji} to this post "
                f"get **{eggs}** eggs each!"
            )
    elif kind == "snowball":
        title = "# 🎯 Egg Drop"
        if slots == 1:
            body = (
                f"First person to hit ⚪️ **Snowball** gets **{eggs}** eggs "
                f"+ **1** team point!"
            )
        else:
            body = (
                f"First **{slots}** people to hit ⚪️ **Snowball** get **{eggs}** eggs each "
                f"+ **1** team point!"
            )
    else:
        title = "# 🎯 Egg Drop"
        if slots == 1:
            body = f"First person to send **{target}** messages gets **{eggs}** eggs!"
        else:
            body = (
                f"First **{slots}** people to send **{target}** messages "
                f"get **{eggs}** eggs each!"
            )
    color = discord.Color(0xC4A35A)
    embed = discord.Embed(description=f"{title}\n{body}", color=color)
    embed.set_thumbnail(url=AIR_DROP_IMAGE_URL)
    return embed


def build_air_drop_claim_embed(
    mention: str,
    inventory: int,
    *,
    slots: int = 1,
    winners_so_far: int = 1,
) -> discord.Embed:
    if slots > 1:
        desc = (
            f"## 🧺 {mention} claimed a slot!\n"
            f"-# You now have **{inventory}** eggs in your inventory.\n"
            f"-# Winners **{winners_so_far}/{slots}**"
        )
    else:
        desc = (
            f"## 🧺 {mention} claimed the drop!\n"
            f"-# You now have **{inventory}** eggs in your inventory."
        )
    embed = discord.Embed(description=desc, color=discord.Color.green())
    return embed


def reserve_air_drop_slot(cur: dict, uid: str, is_ghost: bool) -> bool:
    """Claim a winner slot synchronously, before any await.

    Returns False if this user already claimed or the slots are full.
    Prevents a fast second click (before the claim embed posts) from also winning.
    """
    winners = cur.setdefault("winners", [])
    ghost_wins = cur.setdefault("ghost_wins", [])
    if uid in winners or uid in ghost_wins:
        return False
    if is_ghost:
        ghost_wins.append(uid)
        return True
    slots = max(1, int(cur.get("slots") or 1))
    if len(winners) >= slots:
        return False
    winners.append(uid)
    return True


def release_air_drop_slot(cur: dict, uid: str) -> None:
    """Undo a reservation when the claim doesn't go through (miss, abort)."""
    winners = cur.get("winners") or []
    ghost_wins = cur.get("ghost_wins") or []
    if uid in winners:
        winners.remove(uid)
    if uid in ghost_wins:
        ghost_wins.remove(uid)


def build_air_drop_expired_embed(active: dict) -> discord.Embed:
    eggs = active.get("eggs", "?")
    slots = int(active.get("slots") or 1)
    winners = active.get("winners") or []
    if active.get("kind") == "reaction":
        if slots == 1:
            line = f"~~First person to react {active.get('emoji', '❓')} to this post gets **{eggs}** eggs!~~"
        else:
            line = (
                f"~~First **{slots}** people to react {active.get('emoji', '❓')} "
                f"get **{eggs}** eggs each!~~"
            )
    else:
        if slots == 1:
            line = (
                f"~~First person to send **{active.get('target', '?')}** messages "
                f"gets **{eggs}** eggs!~~"
            )
        else:
            line = (
                f"~~First **{slots}** people to send **{active.get('target', '?')}** messages "
                f"get **{eggs}** eggs each!~~"
            )
    extra = ""
    if winners:
        extra = f"\n-# Claimed by {len(winners)}/{slots} before it floated away."
    embed = discord.Embed(
        description=f"# 🎯 Egg Drop — Expired\n{line}\n**This drop expired.**{extra}",
        color=0x555555,
    )
    embed.set_thumbnail(url=AIR_DROP_IMAGE_URL)
    embed.set_footer(text="🪂 Floated away")
    return embed


###############################################
#              HELPER FUNCTIONS              #
###############################################

def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")


async def fav_duck_autocomplete(interaction: discord.Interaction, current: str):
    """Suggests only ducks the requester actually owns, matched against
    what they've typed so far — avoids typos entirely and scales past
    Discord's 25-option select limit since it's computed per-keystroke.
    """
    discord_id = str(interaction.user.id)
    rec = duck_users.get(discord_id, default_user_record())
    owned_ids = rec.get("collection", [])

    current_lower = current.lower()
    matches = []
    for duck_id in owned_ids:
        duck = duck_index.get(duck_id)
        if duck and current_lower in duck["title"].lower():
            matches.append(duck["title"])

    return [app_commands.Choice(name=title, value=title) for title in matches[:25]]


# Same owned-duck suggestions for /give
give_duck_autocomplete = fav_duck_autocomplete


def rename_duck(old_id: str, new_title: str) -> str:
    """Rename a duck, moving its index entry to a new key if the slug
    changes, and migrating every owner's collection reference so nobody's
    existing collection silently breaks. Raises ValueError if the new
    title collides with a different existing duck.
    """
    new_id = slugify(new_title)
    if new_id == old_id:
        duck_index[old_id]["title"] = new_title
        return old_id
    if new_id in duck_index:
        raise ValueError(f"A duck titled '{new_title}' already exists.")

    duck_index[new_id] = duck_index.pop(old_id)
    duck_index[new_id]["title"] = new_title

    for rec in duck_users.values():
        collection = rec.get("collection", [])
        if old_id in collection:
            rec["collection"] = [new_id if d == old_id else d for d in collection]

    # Keep series membership pointed at the new id
    for entry in duck_series.values():
        ids = entry.get("duck_ids") or []
        if old_id in ids:
            entry["duck_ids"] = [new_id if d == old_id else d for d in ids]

    return new_id


ERROR_WEIGHT = 0.1  # ERROR:404's odds — a hidden 7th pool, shared across however many error ducks are active
ERROR_WEIGHT_EVENT = 0.5  # while Error Mode is on (Quackpot-tier)


def get_active_ducks_by_rarity():
    """Active, non-error ducks only, grouped by their display rarity."""
    by_rarity = {r: [] for r in RARITY_ORDER}
    for duck_id, duck in duck_index.items():
        if duck.get("active") and not duck.get("is_error"):
            by_rarity[duck["rarity"]].append(duck_id)
    return by_rarity


def get_active_error_ducks():
    """Active ERROR:404 ducks, regardless of their (hidden) display rarity."""
    return [d for d, duck in duck_index.items() if duck.get("active") and duck.get("is_error")]


def roll_duck_id(*, rotten: bool = False, error_egg: bool = False, lucky: bool = False):
    """Pick one active duck. error_egg=True → only ERROR pool.
    rotten=True → ROTTEN_RARITY_WEIGHTS only (no ERROR duck pool).
    lucky=True → LUCKY_RARITY_WEIGHTS (common cut, higher tiers boosted).
    Otherwise normal weights + effective_error_weight().
    """
    error_ducks = get_active_error_ducks()
    if error_egg:
        if not error_ducks:
            return None
        return random.choice(error_ducks)

    by_rarity = get_active_ducks_by_rarity()
    if rotten:
        table = ROTTEN_RARITY_WEIGHTS
    elif lucky:
        table = LUCKY_RARITY_WEIGHTS
    else:
        table = RARITY_WEIGHTS
    # Skip tiers with no ducks or zero weight (Lucky must never roll common)
    available_tiers = [
        r for r in RARITY_ORDER
        if by_rarity[r] and float(table.get(r) or 0) > 0
    ]
    weights = [float(table[r]) for r in available_tiers]

    # ERROR ducks only on fresh (or dedicated error-egg hatches) — never from rotten
    if error_ducks and not rotten:
        available_tiers = available_tiers + ["_error"]
        weights = weights + [effective_error_weight()]

    if not available_tiers:
        return None

    chosen = random.choices(available_tiers, weights=weights, k=1)[0]
    if chosen == "_error":
        return random.choice(error_ducks)
    return random.choice(by_rarity[chosen])


def _trim_fresh_batches(rec: dict, amount: int) -> None:
    left = amount
    new_batches = []
    for b in rec.get("egg_batches") or []:
        amt = int(b.get("amount") or 0)
        if left <= 0:
            if amt > 0:
                new_batches.append(b)
            continue
        take = min(amt, left)
        amt -= take
        left -= take
        if amt > 0:
            new_batches.append({"amount": amt, "acquired_at": b.get("acquired_at")})
    rec["egg_batches"] = new_batches


def try_spend_eggs(
    discord_id: str,
    amount: int,
    *,
    for_nest: bool = False,
    for_gift: bool = False,
) -> bool:
    """Nest/gift: fresh only. Hatch/general: fresh → rotten → error."""
    rec = get_user_record(discord_id)
    fresh = int(rec.get("inventory_fresh") or 0)
    locked = int(rec.get("nest_locked") or 0)

    if for_nest or for_gift:
        free = max(0, fresh - locked) if for_nest else fresh
        if free < amount:
            return False
        rec["inventory_fresh"] = fresh - amount
        _trim_fresh_batches(rec, amount)
        if locked > rec["inventory_fresh"]:
            rec["nest_locked"] = rec["inventory_fresh"]
        _sync_inventory_total(rec)
        return True

    rotten = int(rec.get("inventory_rotten") or 0)
    error = int(rec.get("inventory_error") or 0)
    if fresh + rotten + error < amount:
        return False

    left = amount
    take_f = min(fresh, left)
    if take_f:
        rec["inventory_fresh"] = fresh - take_f
        _trim_fresh_batches(rec, take_f)
        rec["nest_locked"] = max(0, locked - take_f)
        left -= take_f
    if left:
        take_r = min(int(rec.get("inventory_rotten") or 0), left)
        rec["inventory_rotten"] = int(rec.get("inventory_rotten") or 0) - take_r
        left -= take_r
    if left:
        take_e = min(int(rec.get("inventory_error") or 0), left)
        rec["inventory_error"] = int(rec.get("inventory_error") or 0) - take_e
        left -= take_e
    _sync_inventory_total(rec)
    return left == 0


def try_spend_one_egg(discord_id: str) -> str | None:
    """Spend one egg for hatch (fresh → rotten → error). Returns kind or None."""
    rec = get_user_record(discord_id)
    if int(rec.get("inventory_fresh") or 0) > 0:
        return try_spend_one_egg_of_kind(discord_id, "fresh")
    if int(rec.get("inventory_rotten") or 0) > 0:
        return try_spend_one_egg_of_kind(discord_id, "rotten")
    if int(rec.get("inventory_error") or 0) > 0:
        return try_spend_one_egg_of_kind(discord_id, "error")
    return None


def try_spend_one_egg_of_kind(discord_id: str, kind: str) -> str | None:
    """Spend exactly one egg of the given kind.

    Returns 'fresh' | 'rotten' | 'error' on success, else None.
    Nest-locked fresh eggs return 'fresh_nest' so Yearbook stats can be skipped.
    """
    rec = get_user_record(discord_id)
    if kind == "fresh":
        if int(rec.get("inventory_fresh") or 0) < 1:
            return None
        locked = int(rec.get("nest_locked") or 0)
        was_nest = locked > 0
        rec["inventory_fresh"] = int(rec["inventory_fresh"]) - 1
        _trim_fresh_batches(rec, 1)
        rec["nest_locked"] = max(0, locked - 1)
        _sync_inventory_total(rec)
        return "fresh_nest" if was_nest else "fresh"
    if kind == "rotten":
        if int(rec.get("inventory_rotten") or 0) < 1:
            return None
        rec["inventory_rotten"] = int(rec["inventory_rotten"]) - 1
        _sync_inventory_total(rec)
        return "rotten"
    if kind == "error":
        if int(rec.get("inventory_error") or 0) < 1:
            return None
        rec["inventory_error"] = int(rec["inventory_error"]) - 1
        _sync_inventory_total(rec)
        return "error"
    if kind == "frozen":
        if int(rec.get("inventory_frozen") or 0) < 1:
            return None
        rec["inventory_frozen"] = int(rec["inventory_frozen"]) - 1
        _sync_inventory_total(rec)
        return "frozen"
    return None


def _inventory_count_for_kind(rec: dict, kind: str) -> int:
    if kind == "fresh":
        return int(rec.get("inventory_fresh") or 0)
    if kind == "rotten":
        return int(rec.get("inventory_rotten") or 0)
    if kind == "error":
        return int(rec.get("inventory_error") or 0)
    if kind == "frozen":
        return int(rec.get("inventory_frozen") or 0)
    return 0


def resolve_hatch(
    discord_id: str,
    *,
    egg_kind: str = "fresh",
    skip_yearbook: bool = False,
    skip_bonus: bool = False,
):
    """Roll one hatch. egg_kind: fresh | rotten | error | frozen.
    Does NOT spend inventory — caller spends first.
    skip_yearbook: nest eggs must not affect any Yearbook category.
    skip_bonus: nest-won eggs never grant duplicate bonus eggs.
    """
    # Frozen → winter pool only (never rots; no error-egg side rolls)
    if egg_kind == "frozen":
        duck_id = roll_winter_duck_id()
        if duck_id is None:
            return None
        rec = get_user_record(discord_id)
        duck = duck_index[duck_id]
        is_duplicate = duck_id in rec["collection"]
        if is_duplicate:
            add_eggs(discord_id, WINTER_DUPE_CONVERT_EGGS, kind="fresh")
        else:
            rec["collection"].append(duck_id)
        if not skip_yearbook:
            yb_add_luck(discord_id, duck)
        return {
            "duck_id": duck_id,
            "title": duck["title"],
            "emoji": duck["emoji"],
            "rarity": duck["rarity"],
            "duplicate": is_duplicate,
            "bonus_egg": False,
            "error_egg_gained": False,
            "egg_kind": "frozen",
            "dupe_eggs": WINTER_DUPE_CONVERT_EGGS if is_duplicate else 0,
        }

    error_egg = egg_kind == "error"
    rotten = egg_kind == "rotten"
    lucky = (not rotten) and (not error_egg) and is_pond_perk("lucky", discord_id)
    duck_id = roll_duck_id(rotten=rotten, error_egg=error_egg, lucky=lucky)
    if duck_id is None:
        return None

    # Full moon duck cannot be hatched from rotten eggs — re-roll a few times
    if rotten:
        for _ in range(8):
            if not is_active_moon_duck(duck_id) and not is_moon_duck(duck_id):
                break
            duck_id = roll_duck_id(rotten=True, error_egg=False)
            if duck_id is None:
                return None
        if is_active_moon_duck(duck_id) or is_moon_duck(duck_id):
            return None

    rec = get_user_record(discord_id)
    duck = duck_index[duck_id]

    if duck.get("is_error"):
        error_ids = get_active_error_ducks()
        unowned = [eid for eid in error_ids if eid not in rec["collection"]]
        if unowned:
            duck_id = random.choice(unowned)
            duck = duck_index[duck_id]
        elif error_ids:
            duck_id = random.choice(error_ids)
            duck = duck_index[duck_id]

    is_duplicate = duck_id in rec["collection"]
    bonus_egg = False
    error_egg_gained = False

    # Duplicate bonus is a fresh-egg thing only.
    # - rotten: never
    # - frozen: never (uses its own dupe-convert, handled above)
    # - nest-won fresh (skip_bonus): never
    # - fresh / error: 15%
    # Hatching frozen does not change this. The next fresh hatch still rolls.
    allow_bonus = (egg_kind in ("fresh", "error")) and not skip_bonus and not rotten
    if is_duplicate:
        if allow_bonus and random.random() < DUPLICATE_BONUS_CHANCE:
            add_eggs(discord_id, 1, kind="fresh")
            bonus_egg = True
    else:
        rec["collection"].append(duck_id)

    egg_gain_p = ERROR_EGG_GAIN_CHANCE_ROTTEN if rotten else ERROR_EGG_GAIN_CHANCE
    if random.random() < egg_gain_p:
        add_eggs(discord_id, 1, kind="error")
        error_egg_gained = True

    # Luck is yearbook-related — caller may skip via skip_yearbook on the result
    if not skip_yearbook:
        yb_add_luck(discord_id, duck)

    return {
        "duck_id": duck_id,
        "title": duck["title"],
        "emoji": duck["emoji"],
        "rarity": duck["rarity"],
        "duplicate": is_duplicate,
        "bonus_egg": bonus_egg,
        "error_egg_gained": error_egg_gained,
        "egg_kind": egg_kind,
    }


def group_by_rarity(duck_ids):
    grouped = {r: [] for r in RARITY_ORDER}
    for duck_id in duck_ids:
        duck = duck_index.get(duck_id)
        if duck:
            grouped[duck["rarity"]].append(duck)
    return grouped



COLLECTION_PAGE_SIZE = 60
MAX_FAVORITES = 100

RARITY_SUMMARY_ICONS = {
    "common": "🟢",
    "rare": "🔵",
    "legendary": "🟡",
    "divine": "🟠",
    "secret": "🔴",
    "quackpot": "⭕️",
}


def format_flat_row(duck_ids) -> str:
    """One large-emoji block — single '# ' line so Discord doesn't insert
    huge gaps between multiple heading rows."""
    ducks = [duck_index[d] for d in duck_ids if d in duck_index]
    if not ducks:
        return ""
    return "# " + " ".join(duck["emoji"] for duck in ducks)


def pad3(n: int) -> str:
    return f"{int(n):03d}"


def owned_series_keys(owned: list) -> list[str]:
    """Series keys the user owns at least one duck from, in display order."""
    owned_set = set(owned)
    owned_keys = []
    for key, entry in duck_series.items():
        ids = [d for d in (entry.get("duck_ids") or []) if d in owned_set and d in duck_index]
        if ids:
            owned_keys.append(key)
    return ordered_series_keys(owned_keys)


def filter_owned_ids(owned: list, *, series_key_name: str | None = None, rarity: str | None = None) -> list:
    """Owned duck ids in acquire order, optional series + rarity/error filter."""
    ids = [d for d in owned if d in duck_index]
    if series_key_name:
        entry = duck_series.get(series_key_name) or {}
        series_set = set(entry.get("duck_ids") or [])
        ids = [d for d in ids if d in series_set]
    if rarity == "error":
        ids = [d for d in ids if duck_index[d].get("is_error")]
    elif rarity:
        ids = [d for d in ids if duck_index[d].get("rarity") == rarity]
    return ids


def dedupe_owned_ids(owned: list) -> list:
    """Preserve acquire order; drop duplicate duck ids."""
    seen = set()
    out = []
    for d in owned or []:
        if d in seen:
            continue
        seen.add(d)
        out.append(d)
    return out


def build_collection_home_embed(owned: list, favorites: list, display_name: str, color: discord.Color) -> discord.Embed:
    owned = dedupe_owned_ids(owned)
    fav_ids = [d for d in favorites if d in owned and d in duck_index][:MAX_FAVORITES]
    by_rarity = {r: 0 for r in RARITY_ORDER}
    errors = 0
    valid = 0
    for duck_id in owned:
        duck = duck_index.get(duck_id)
        if not duck:
            continue
        valid += 1
        # Error ducks only count toward 💢 — not their display rarity (avoids double-count)
        if duck.get("is_error"):
            errors += 1
            continue
        r = duck.get("rarity")
        if r in by_rarity:
            by_rarity[r] += 1

    parts = [f"**Favorite ({len(fav_ids)}/{MAX_FAVORITES})**"]
    if fav_ids:
        parts.append(format_flat_row(fav_ids))
    else:
        parts.append("-# No favorites yet — use `/fav`")

    parts.append("")
    parts.append("**Summary**")
    row1 = " ".join(
        f"{RARITY_SUMMARY_ICONS[r]} {pad3(by_rarity[r])}"
        for r in ("common", "rare", "legendary", "divine")
    )
    row2 = " ".join(
        f"{RARITY_SUMMARY_ICONS[r]} {pad3(by_rarity[r])}"
        for r in ("secret", "quackpot")
    )
    row2 += f" 💢 {pad3(errors)}"
    parts.append(f"-# {row1}")
    parts.append(f"-# {row2}")

    embed = discord.Embed(description="\n".join(parts), color=color)
    embed.set_footer(text=f"🎒 {display_name}'s Collection - {valid}/{len(duck_index)} indexed")
    return embed


def build_collection_page_embed(
    ids: list,
    *,
    page: int,
    display_name: str,
    color: discord.Color,
    header: str | None = None,
    footer: str,
) -> discord.Embed:
    total = len(ids)
    pages = max(1, (total + COLLECTION_PAGE_SIZE - 1) // COLLECTION_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * COLLECTION_PAGE_SIZE
    chunk = ids[start : start + COLLECTION_PAGE_SIZE]

    lines = [f"-# Page {page + 1}/{pages}"]
    if header:
        lines.append(header)
    if chunk:
        lines.append(format_flat_row(chunk))
    else:
        lines.append("-# No ducks in this view.")

    embed = discord.Embed(description="\n".join(lines), color=color)
    embed.set_footer(text=footer)
    return embed


def format_grouped_row(grouped) -> str:
    """Large-emoji rows by rarity for /index. One '# ' line per tier."""
    lines = []
    for r in RARITY_ORDER:
        ducks = grouped.get(r, [])
        if not ducks:
            continue
        icon = RARITY_SUMMARY_ICONS.get(r, "🦆")
        lines.append(f"**`{icon}` {rarity_header(r)}**")
        lines.append("# " + " ".join(duck["emoji"] for duck in ducks))
    return "\n".join(lines).strip()


def all_series_member_ids() -> set:
    ids: set = set()
    for entry in duck_series.values():
        for d in entry.get("duck_ids") or []:
            ids.add(d)
    return ids


def index_series_keys_newest_first() -> list[str]:
    """Series keys for /index navigation — respects manual order when set."""
    return ordered_series_keys()


def index_filter_ids(ids: list, activity: str) -> list:
    """activity: all | active | inactive"""
    out = []
    for duck_id in ids:
        duck = duck_index.get(duck_id)
        if not duck:
            continue
        if activity == "active" and not duck.get("active"):
            continue
        if activity == "inactive" and duck.get("active"):
            continue
        out.append(duck_id)
    return out


def format_grouped_plain(active_ids, owned_ids: set | None = None) -> str:
    """Single-column style for /hatchpool: bold rarity header, one
    'emoji title' line per duck. Limited ducks append a short remaining-time tag.

    Owned ducks are shown as small text (-#); missing ducks are bolded.
    """
    if owned_ids is None:
        owned_ids = set()

    grouped_ids = {r: [] for r in RARITY_ORDER}
    for duck_id in active_ids:
        duck = duck_index.get(duck_id)
        if duck:
            grouped_ids[duck["rarity"]].append(duck_id)

    lines = []
    for r in RARITY_ORDER:
        ids = grouped_ids[r]
        if not ids:
            continue
        icon = RARITY_SUMMARY_ICONS.get(r, "🦆")
        lines.append(f"**`{icon}` {rarity_header(r)}**")
        for duck_id in ids:
            duck = duck_index[duck_id]
            entry = f"{duck['emoji']} {duck['title']}"
            entry += format_limited_remaining(duck.get("limited_until"))
            if is_active_moon_duck(duck_id):
                entry += " 🌕"
            if duck_id in owned_ids:
                lines.append(f"-# {entry}")
            else:
                lines.append(f"**{entry}**")
        lines.append("")
    return "\n".join(lines).strip()


ARCHIVE_PAGE_SIZE = 20  # duck rows per archive page (rarity headers don't count)


def series_archive_rows(series_entry: dict, owned_ids: set) -> tuple[list[str], int, int]:
    """Ordered display rows for a series. Returns (rows, owned_count, total)."""
    ids = [d for d in (series_entry.get("duck_ids") or []) if d in duck_index]
    if not ids:
        return [], 0, 0

    grouped = {r: [] for r in RARITY_ORDER}
    for duck_id in ids:
        duck = duck_index[duck_id]
        r = duck.get("rarity") or "common"
        grouped.setdefault(r, []).append(duck_id)

    rows = []
    for r in RARITY_ORDER:
        bucket = grouped.get(r) or []
        if not bucket:
            continue
        icon = RARITY_SUMMARY_ICONS.get(r, "🦆")
        rows.append(("header", f"**`{icon}` {rarity_header(r)}**"))
        for duck_id in bucket:
            duck = duck_index[duck_id]
            entry = f"{duck['emoji']} {duck['title']}"
            if duck.get("is_error"):
                entry += " 💢"
            if duck_id in owned_ids:
                rows.append(("duck", f"-# {entry}"))
            else:
                rows.append(("duck", f"**{entry}**"))
    owned_n = sum(1 for d in ids if d in owned_ids)
    return rows, owned_n, len(ids)


def format_series_archive_page(
    series_entry: dict, owned_ids: set, page: int = 0
) -> tuple[str, int, int]:
    """One page of archive text. Returns (body, page_index, page_count).

    Sorted by rarity. Groups stay together when they fit. If a single tier
    is larger than ARCHIVE_PAGE_SIZE it can span pages, but the rarity
    header is repeated so a page never starts with orphan ducks.
    """
    rows, owned_n, total = series_archive_rows(series_entry, owned_ids)
    if total == 0:
        return "This series is empty.", 0, 1

    groups: list[tuple[str, list[str]]] = []
    header = None
    ducks: list[str] = []
    for kind, text in rows:
        if kind == "header":
            if header is not None:
                groups.append((header, ducks))
            header = text
            ducks = []
        else:
            ducks.append(text)
    if header is not None:
        groups.append((header, ducks))

    pages: list[list[str]] = []
    current: list[str] = []
    ducks_on_page = 0

    for header, duck_lines in groups:
        remaining = list(duck_lines)
        while remaining:
            # New page if this tier won't fit on the current one (and page isn't empty)
            need = len(remaining)
            if ducks_on_page > 0 and (ducks_on_page >= ARCHIVE_PAGE_SIZE or need > (ARCHIVE_PAGE_SIZE - ducks_on_page)):
                # Prefer moving the whole remaining tier to the next page when possible
                if need <= ARCHIVE_PAGE_SIZE or ducks_on_page > 0:
                    pages.append(current)
                    current = []
                    ducks_on_page = 0

            space = max(1, ARCHIVE_PAGE_SIZE - ducks_on_page)
            chunk = remaining[:space]
            remaining = remaining[space:]
            # Blank line between rarity tiers (not before the first block on a page)
            if current:
                current.append("")
            current.append(header)
            current.extend(chunk)
            ducks_on_page += len(chunk)

            if remaining:
                pages.append(current)
                current = []
                ducks_on_page = 0

    if current:
        pages.append(current)
    if not pages:
        pages = [[]]

    page = max(0, min(page, len(pages) - 1))
    body_lines = [f"-# **{owned_n}/{total}** owned · page **{page + 1}/{len(pages)}**", ""]
    body_lines.extend(pages[page])
    return "\n".join(body_lines).strip(), page, len(pages)


def archive_visible_series_keys() -> list[str]:
    """Series shown in /archive (not hidden, has at least one duck). Display order."""
    keys = []
    for key, entry in duck_series.items():
        if entry.get("hidden_from_archive"):
            continue
        ids = [d for d in (entry.get("duck_ids") or []) if d in duck_index]
        if not ids:
            continue
        keys.append(key)
    return ordered_series_keys(keys)


def format_egg_channel_name(count: int) -> str:
    return f"🥚: {count}"


###############################################
#                 UI: VIEWS                   #
###############################################


class AirDropSnowballView(discord.ui.View):
    """Winter air drop — grey snowball; first N teamed members claim eggs + 1 team point."""

    def __init__(self, cog: "DuckCog", guild_id: str, active: dict):
        super().__init__(timeout=float(AIR_DROP_EXPIRY_SECONDS))
        self.cog = cog
        self.guild_id = str(guild_id)
        self.active = active
        btn = discord.ui.Button(
            label="Snowball",
            style=discord.ButtonStyle.secondary,
            emoji="⚪",
            custom_id=f"air_snow:{active.get('created_at')}:{id(self)}",
        )
        btn.callback = self.on_snowball
        self.add_item(btn)

    async def on_snowball(self, interaction: discord.Interaction):
        if interaction.user.bot:
            return
        if not is_winter_event():
            return await interaction.response.send_message(
                "The snowstorm isn't active.", ephemeral=True
            )
        uid = str(interaction.user.id)
        team = winter_team_of(uid)
        if not team:
            return await interaction.response.send_message(
                "Pick a side with **/santa** before throwing snowballs!",
                ephemeral=True,
            )
        # Resolve live active matching this drop
        state = get_air_drop_state(self.guild_id)
        mid = int(self.active.get("message_id") or 0)
        cur = None
        for key in ("active", "secondary"):
            cand = state.get(key)
            if cand and int(cand.get("message_id") or 0) == mid:
                cur = cand
                break
        if not cur or cur.get("kind") != "snowball":
            return await interaction.response.send_message(
                "This snowball drop is over.", ephemeral=True
            )
        created = float(cur.get("created_at") or 0)
        if created and (time.time() - created) > AIR_DROP_EXPIRY_SECONDS:
            return await interaction.response.send_message(
                "This drop has expired.", ephemeral=True
            )
        winners = cur.setdefault("winners", [])
        if uid in winners or uid in (cur.get("ghost_wins") or []):
            return await interaction.response.send_message(
                "You already claimed this drop!", ephemeral=True
            )
        slots = max(1, int(cur.get("slots") or 1))
        is_ghost = is_phantom_perk(uid)
        if not is_ghost and len(winners) >= slots:
            return await interaction.response.send_message(
                "All snowball slots are taken!", ephemeral=True
            )

        # Reserve the slot BEFORE any await so a fast second click cannot also win
        if not reserve_air_drop_slot(cur, uid, is_ghost):
            return await interaction.response.send_message(
                "All snowball slots are taken!", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        # 10% miss — throw happens, nothing is awarded. Release the slot.
        if random.random() < WINTER_SNOWBALL_MISS_CHANCE:
            release_air_drop_slot(cur, uid)
            p = winter_player(uid)
            if p is not None:
                p["snowballs"] = int(p.get("snowballs") or 0) + 1
            schedule_debounced_save()
            try:
                await interaction.followup.send(
                    "💨 Your snowball missed. Nothing awarded.",
                    ephemeral=True,
                )
            except Exception:
                pass
            return

        # Only award team points if the egg claim actually lands
        claimed = await self.cog._complete_air_drop(self.guild_id, interaction.channel, interaction.user, cur)
        if not claimed:
            release_air_drop_slot(cur, uid)
            try:
                await interaction.followup.send(
                    "This snowball drop is over.", ephemeral=True
                )
            except Exception:
                pass
            return

        pts, tag = snowball_points(uid, team)
        if team == "nice":
            winter_state["score_nice"] = int(winter_state.get("score_nice") or 0) + pts
            winter_state["pot_nice"] = int(winter_state.get("pot_nice") or 0) + pts
        else:
            winter_state["score_naughty"] = int(winter_state.get("score_naughty") or 0) + pts
            winter_state["pot_naughty"] = int(winter_state.get("pot_naughty") or 0) + pts
        p = winter_player(uid)
        if p is not None:
            p["snowballs"] = int(p.get("snowballs") or 0) + 1
        schedule_debounced_save()
        sn = int(winter_state.get("score_nice") or 0)
        sa = int(winter_state.get("score_naughty") or 0)
        team_emoji = "🟢" if team == "nice" else "🔴"
        try:
            await interaction.followup.send(
                f"{team_emoji} **+{pts}**{tag} for **{team.title()}**! "
                f"Score 🟢 {winter_pad3(sn)} | {winter_pad3(sa)} 🔴",
                ephemeral=True,
            )
        except Exception:
            pass


class EggDropView(discord.ui.View):
    """Drop claim UI. Hatch/Inventory are finder-only. Purge adds Steal."""

    def __init__(self, owner_id: int, egg_count: int = 1, purge: bool = False, egg_kind: str = "fresh"):
        super().__init__(timeout=CLAIM_TIMEOUT_SECONDS)
        self.owner_id = owner_id
        self.egg_count = egg_count
        self.base_egg_count = egg_count
        self.egg_kind = egg_kind if egg_kind in ("fresh", "rotten") else "fresh"
        self.infected = False  # 🧪 Infected perk flipped this drop to rotten
        self.message: discord.Message | None = None
        self.steal_failed: set[int] = set()
        self.claimed = False
        self.purge = purge
        self.rewound = False  # one ⏪ per drop
        self.created_at = time.time()  # ⏪ allowed until CLAIM_TIMEOUT_SECONDS
        self._public_edit_task: asyncio.Task | None = None
        self._last_public_edit_at: float = 0.0

        if purge:
            steal_btn = discord.ui.Button(
                label="Steal",
                style=discord.ButtonStyle.danger,
                emoji="🥷",
                custom_id=f"egg_steal:{owner_id}:{id(self)}",
            )
            steal_btn.callback = self.steal
            self.add_item(steal_btn)

        # Winter: snowball on every drop
        # Teamed owner → opposing team color (Nice drop = red, Naughty drop = green)
        # Unteamed owner → grey (either team can throw for points)
        if is_winter_event():
            owner_team = winter_team_of(str(owner_id))
            if owner_team == "nice":
                sb_style = discord.ButtonStyle.danger  # red — Naughty throws
            elif owner_team == "naughty":
                sb_style = discord.ButtonStyle.success  # green — Nice throws
            else:
                sb_style = discord.ButtonStyle.secondary  # grey
            snow_btn = discord.ui.Button(
                label="Snowball",
                style=sb_style,
                emoji="⚪",
                custom_id=f"egg_snow:{owner_id}:{id(self)}",
            )
            snow_btn.callback = self.snowball
            self.add_item(snow_btn)
            for item in self.children:
                if isinstance(item, discord.ui.Button) and item.label == "Hatch":
                    item.style = discord.ButtonStyle.secondary

    def effective_kind(self) -> str:
        if self.infected or self.egg_kind == "rotten":
            return "rotten"
        return "fresh"

    def drop_content(self, mention: str) -> str:
        egg_word = "egg" if self.egg_count == 1 else "eggs"
        kind = self.effective_kind()
        line = f"{egg_emoji(kind)} {mention} found {self.egg_count} {egg_word} on the ground!"
        if kind == "rotten":
            line += "\n-# 🤢 These eggs are **rotten**"
        if self.purge:
            line += "\n-# 🚨 Purge — others can try **🥷 Steal** (50/50)"
        if is_pond_perk("rage", str(self.owner_id)):
            line += "\n-# 🤬 **Rage** — anyone but the finder can Hatch / Inventory these"
        if is_winter_event():
            line += "\n-# ⚪️ **Snowball** — throw for your team"
        return line

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.bot:
            return False
        return True

    async def _require_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This egg isn't yours!", ephemeral=True)
            return False
        if self.claimed:
            await interaction.response.send_message("These eggs are already gone.", ephemeral=True)
            return False
        return True

    async def _require_claim_access(self, interaction: discord.Interaction) -> bool:
        """Normal drops: finder only. Rage: everyone *except* the finder."""
        if self.claimed:
            await interaction.response.send_message("These eggs are already gone.", ephemeral=True)
            return False
        owner_raged = is_pond_perk("rage", str(self.owner_id))
        if owner_raged:
            if interaction.user.id == self.owner_id:
                await interaction.response.send_message(
                    "😂 You thought these were for you!",
                    ephemeral=True,
                )
                return False
            return True
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This egg isn't yours!", ephemeral=True)
            return False
        return True

    async def _finish_drop_message(
        self,
        interaction: discord.Interaction,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
    ):
        try:
            await interaction.edit_original_response(content=content, embed=embed, view=None)
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            print(f"[duck_system] drop message edit failed: {e}")

    @discord.ui.button(label="Hatch", style=discord.ButtonStyle.success, emoji="🐣")
    async def hatch(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._require_claim_access(interaction):
            return
        await interaction.response.defer()
        self.claimed = True
        discord_id = str(interaction.user.id)
        
        if self.egg_count == 1:
            result = resolve_hatch(discord_id, egg_kind=self.effective_kind())
            if result is None:
                schedule_debounced_save()
                self.stop()
                return await self._finish_drop_message(
                    interaction,
                    content="The pool is empty right now — nothing to hatch. Sorry, egg's gone!",
                )
            grant_rewind_from_hatch(discord_id, 1)
            schedule_debounced_save()
            self.stop()
            if result["duplicate"]:
                text = f"{result['emoji']} {interaction.user.mention} hatched **{result['title']}** — already owned, duplicate!"
                if result["bonus_egg"]:
                    inv = get_user_record(discord_id)["inventory"]
                    text += f"\n🍀 Lucky! A bonus egg was awarded. Inventory: **{inv}**"
                if result.get("error_egg_gained"):
                    text += f"\n{egg_emoji('error')} An **error egg** appeared in your inventory!"
                await self._finish_drop_message(interaction, content=text)
            else:
                style = hype_for_hatch(result["duck_id"], result["rarity"])
                color = style["color"]
                banner = style["banner"].format(
                    emoji=result["emoji"], mention=interaction.user.mention, title=result["title"]
                )
                if result.get("error_egg_gained"):
                    banner += f"\n{egg_emoji('error')} An **error egg** appeared in your inventory!"
                embed = discord.Embed(description=banner, color=color)
                await self._finish_drop_message(interaction, content=None, embed=embed)
            return

        pre_existing = set(get_user_record(discord_id)["collection"])
        results = []
        error_eggs_got = 0
        for _ in range(self.egg_count):
            r = resolve_hatch(discord_id, egg_kind=self.effective_kind())
            if r is None:
                break
            results.append(r)
            if r.get("error_egg_gained"):
                error_eggs_got += 1
        if results:
            grant_rewind_from_hatch(discord_id, len(results))
        schedule_debounced_save()
        self.stop()
        if not results:
            return await self._finish_drop_message(
                interaction,
                content="The pool is empty right now — nothing to hatch. Sorry, eggs gone!",
            )
        grouped = {}
        for r in results:
            g = grouped.setdefault(r["duck_id"], {
                "emoji": r["emoji"], "title": r["title"], "rarity": r["rarity"], "count": 0,
            })
            g["count"] += 1
        lines = [f"{egg_emoji('fresh')} {interaction.user.mention} hatched {len(results)} egg(s):"]
        for duck_id, g in grouped.items():
            err_mark = " 💢" if duck_index.get(duck_id, {}).get("is_error") else ""
            entry = (
                f"{g['emoji']} {g['title']} (x{g['count']}) — "
                f"{RARITY_DISPLAY[g['rarity']]}{err_mark}"
            )
            if duck_id in pre_existing:
                lines.append(f"-# {entry}")
            else:
                lines.append(f"**{entry} (NEW)**")
        await self._finish_drop_message(interaction, content="\n".join(lines))

    @discord.ui.button(label="Inventory", style=discord.ButtonStyle.secondary, emoji="🎒")
    async def store(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._require_claim_access(interaction):
            return
        await interaction.response.defer()
        self.claimed = True
        discord_id = str(interaction.user.id)
        rec = get_user_record(discord_id)
        add_eggs(discord_id, self.egg_count, kind=self.effective_kind())
        yb_add_earned(discord_id, self.egg_count)
        schedule_debounced_save()
        self.stop()
        egg_word = "egg" if self.egg_count == 1 else "eggs"
        bag = "Inventory"
        await self._finish_drop_message(
            interaction,
            content=(
                f"🎒 {interaction.user.mention} stored {self.egg_count} {egg_word}! "
                f"{bag}: **{rec['inventory']}**"
            ),
        )

    async def snowball(self, interaction: discord.Interaction):
        """Winter event — opponents throw for team points (+ rewards)."""
        if not is_winter_event():
            return await interaction.response.send_message(
                "The snowstorm isn't active.", ephemeral=True
            )
        # Active window only (same window as claim)
        if self.claimed or (time.time() - float(self.created_at or 0)) > CLAIM_TIMEOUT_SECONDS:
            return await interaction.response.send_message(
                "This drop has expired — no more snowballs.", ephemeral=True
            )
        if interaction.user.id == self.owner_id:
            return await interaction.response.send_message(
                "You can't snowball your own drop!", ephemeral=True
            )
        thrower = str(interaction.user.id)
        team = winter_team_of(thrower)
        if not team:
            return await interaction.response.send_message(
                "Pick a side with **/santa** before throwing snowballs!",
                ephemeral=True,
            )
        owner_team = winter_team_of(str(self.owner_id))
        # Same team = not cool → 1 rotten egg once per drop
        if owner_team and owner_team == team:
            penalized = getattr(self, "_teammate_snow_penalty", None)
            if penalized is None:
                self._teammate_snow_penalty = set()
                penalized = self._teammate_snow_penalty
            if interaction.user.id in penalized:
                return await interaction.response.send_message(
                    "You already learned that lesson on this drop.", ephemeral=True
                )
            penalized.add(interaction.user.id)
            add_eggs(thrower, 1, kind="rotten")
            schedule_debounced_save()
            try:
                await interaction.response.send_message(
                    "Throwing a snowball at a team mate is not cool! "
                    "You deserve a rotten egg 🦠",
                    ephemeral=True,
                )
            except (discord.NotFound, discord.HTTPException):
                pass
            return
        p = winter_player(thrower)
        mid = self.message.id if self.message else 0
        hit = list(p.get("snowballed_drops") or [])
        if mid and mid in hit:
            return await interaction.response.send_message(
                "You already snowballed this drop!", ephemeral=True
            )

        try:
            await interaction.response.defer(ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            return
        if mid:
            hit.append(mid)
            p["snowballed_drops"] = hit[-80:]
        p["snowballs"] = int(p.get("snowballs") or 0) + 1

        # 10% miss — throw is spent, no points, no eggs
        if random.random() < WINTER_SNOWBALL_MISS_CHANCE:
            schedule_debounced_save()
            try:
                await interaction.followup.send(
                    "💨 Your snowball missed. Nothing awarded.",
                    ephemeral=True,
                )
            except Exception:
                pass
            return

        # Fort on the drop owner: bounce — thrower gets nothing, owner takes the egg reward
        if is_pond_perk("fort", str(self.owner_id)):
            reward_line = grant_snowball_reward(str(self.owner_id), subject="They")
            schedule_debounced_save()
            try:
                await interaction.followup.send(
                    "🏰 **Fort!** Your snowball bounced off and hit you.\n"
                    f"They took the reward.{reward_line}",
                    ephemeral=True,
                )
            except Exception:
                pass
            return

        # Neutral owner: count the hit; 8 from one team auto-joins them
        join_line = ""
        if not owner_team and interaction.guild is not None:
            n = winter_note_neutral_hit(str(self.owner_id), team)
            if n >= WINTER_NEUTRAL_JOIN_HITS:
                join_line = "\n" + await winter_force_join(
                    interaction.guild, str(self.owner_id), team
                )

        pts, tag = snowball_points(thrower, team)
        if team == "nice":
            winter_state["score_nice"] = int(winter_state.get("score_nice") or 0) + pts
            winter_state["pot_nice"] = int(winter_state.get("pot_nice") or 0) + pts
        else:
            winter_state["score_naughty"] = int(winter_state.get("score_naughty") or 0) + pts
            winter_state["pot_naughty"] = int(winter_state.get("pot_naughty") or 0) + pts

        gift_line = grant_snowball_reward(thrower)

        schedule_debounced_save()
        sn = int(winter_state.get("score_nice") or 0)
        sa = int(winter_state.get("score_naughty") or 0)
        team_emoji = "🟢" if team == "nice" else "🔴"
        await interaction.followup.send(
            f"{team_emoji} **+{pts}**{tag} for **{team.title()}**! "
            f"Score 🟢 {winter_pad3(sn)} | {winter_pad3(sa)} 🔴"
            f"\n-# Your snowballs: **{p['snowballs']}**"
            f"{gift_line}{join_line}",
            ephemeral=True,
        )

    async def steal(self, interaction: discord.Interaction):
        """Purge Mode only — 50/50 steal attempt by a non-owner."""
        if not self.purge:
            return await interaction.response.send_message("Purge isn't active.", ephemeral=True)
        if self.claimed:
            return await interaction.response.send_message("These eggs are already gone.", ephemeral=True)
        if interaction.user.id == self.owner_id:
            return await interaction.response.send_message(
                "You can't steal your own eggs — use Hatch or Inventory.", ephemeral=True
            )
        if interaction.user.id in self.steal_failed:
            return await interaction.response.send_message(
                "You already failed to steal these eggs — someone else can still try, "
                "or the finder can claim them.",
                ephemeral=True,
            )

        if random.random() < 0.5:
            await interaction.response.defer()
            self.claimed = True
            stealer_id = str(interaction.user.id)
            # Finder didn't claim — no treats_received credit
            add_eggs(stealer_id, self.egg_count, kind=self.effective_kind())
            yb_add_earned(stealer_id, self.egg_count)
            await save_duck_state()
            self.stop()
            egg_word = "egg" if self.egg_count == 1 else "eggs"
            await self._finish_drop_message(
                interaction,
                content=(
                    f"🥷 {interaction.user.mention} stole **{self.egg_count}** {egg_word} "
                    f"from <@{self.owner_id}>!"
                ),
            )
        else:
            self.steal_failed.add(interaction.user.id)
            try:
                await interaction.response.send_message(
                    "🥷 Steal **failed**! You can't try again on this drop — "
                    "the finder can still claim, and other members can still attempt a steal.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass

    async def on_timeout(self):
        if self.message is None:
            return
        try:
            await self.message.edit(content=f"~~{self.message.content}~~ (expired, unclaimed)", view=None)
        except Exception:
            pass


class RaritySelectView(discord.ui.View):
    """Used by both Add and Edit flows — on_result is called with the
    chosen rarity value instead of hardcoding what happens next.
    """

    def __init__(self, on_result):
        super().__init__(timeout=180)
        self.on_result = on_result
        select = discord.ui.Select(
            placeholder="Choose a rarity",
            options=[discord.SelectOption(label=rarity_header(r), value=r) for r in RARITY_ORDER],
        )
        select.callback = self._callback
        self.add_item(select)

    async def _callback(self, interaction: discord.Interaction):
        rarity = interaction.data["values"][0]
        await self.on_result(interaction, rarity)


class DuckAddModal(discord.ui.Modal, title="Add a New Duck"):
    duck_title = discord.ui.TextInput(label="Duck Title", placeholder="e.g. Golden Duck", max_length=100)
    duck_emoji = discord.ui.TextInput(
        label="Emoji",
        placeholder="🦆 or <:customduck:123456789012345678>",
        max_length=100,
    )

    async def on_submit(self, interaction: discord.Interaction):
        title_text = str(self.duck_title)
        emoji_text = str(self.duck_emoji)

        async def finish(inner_interaction: discord.Interaction, rarity: str):
            duck_id = slugify(title_text)
            if duck_id in duck_index:
                return await inner_interaction.response.edit_message(
                    content=f"A duck titled **{title_text}** already exists in the index.",
                    view=None,
                )
            duck_index[duck_id] = {
                "title": title_text,
                "emoji": emoji_text,
                "rarity": rarity,
                "active": False,
                "limited_until": None,
                "is_error": False,
            }
            await save_duck_state()
            await inner_interaction.response.edit_message(
                content=(
                    f"{emoji_text} **{title_text}** added to the index as {RARITY_DISPLAY[rarity]}.\n"
                    f"Use `/editor` → Activate Duck to move it into the earnable pool."
                ),
                view=None,
            )

        await interaction.response.send_message(
            f"Pick a rarity for **{title_text}** {emoji_text}:",
            view=RaritySelectView(finish),
            ephemeral=True,
        )


class RarityEditSelectView(discord.ui.View):
    """Final step of editing a duck — rarity change is optional, so this
    includes a 'keep current' choice alongside the six tiers.
    """

    def __init__(self, duck_id: str, pending_title: str | None, pending_emoji: str | None):
        super().__init__(timeout=180)
        self.duck_id = duck_id
        self.pending_title = pending_title
        self.pending_emoji = pending_emoji

        options = [discord.SelectOption(label="Keep Current Rarity", value="_keep", emoji="↩️")]
        options += [discord.SelectOption(label=rarity_header(r), value=r) for r in RARITY_ORDER]
        select = discord.ui.Select(placeholder="Change rarity? (optional)", options=options)
        select.callback = self.on_select
        self.add_item(select)

    async def on_select(self, interaction: discord.Interaction):
        duck = duck_index.get(self.duck_id)
        if not duck:
            return await interaction.response.edit_message(content="That duck no longer exists.", view=None)

        rarity_choice = interaction.data["values"][0]
        summary = []
        current_id = self.duck_id

        if self.pending_title and self.pending_title != duck["title"]:
            try:
                current_id = rename_duck(current_id, self.pending_title)
            except ValueError as e:
                return await interaction.response.edit_message(content=str(e), view=None)
            duck = duck_index[current_id]
            summary.append(f"title → **{duck['title']}**")

        if self.pending_emoji and self.pending_emoji != duck["emoji"]:
            old_emoji = duck["emoji"]
            duck["emoji"] = self.pending_emoji
            summary.append(f"emoji {old_emoji} → {duck['emoji']}")

        if rarity_choice != "_keep" and rarity_choice != duck["rarity"]:
            duck["rarity"] = rarity_choice
            summary.append(f"rarity → {rarity_header(rarity_choice)}")

        await save_duck_state()

        if not summary:
            content = f"No changes made to **{duck['title']}**."
        else:
            content = (
                f"Updated **{duck['title']}**: " + ", ".join(summary) +
                "\nThis applies everywhere instantly, including everyone's existing collections."
            )
        await interaction.response.edit_message(content=content, view=None)


class DuckEditModal(discord.ui.Modal, title="Edit Duck"):
    duck_title = discord.ui.TextInput(label="Duck Title (exact, to find it)", max_length=100)
    new_title = discord.ui.TextInput(label="New Title (optional)", required=False, max_length=100)
    new_emoji = discord.ui.TextInput(label="New Emoji (optional)", required=False, max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        duck_id = slugify(str(self.duck_title))
        duck = duck_index.get(duck_id)
        if not duck:
            return await interaction.response.send_message(
                f"No duck found matching **{self.duck_title}**.", ephemeral=True
            )

        pending_title = str(self.new_title).strip() or None
        pending_emoji = str(self.new_emoji).strip() or None

        view = RarityEditSelectView(duck_id, pending_title, pending_emoji)
        await interaction.response.send_message(
            f"Optionally change the rarity for **{duck['title']}** (currently {rarity_header(duck['rarity'])}):",
            view=view,
            ephemeral=True,
        )


class ConfirmRemoveView(discord.ui.View):
    def __init__(self, duck_id: str, owner_id: int):
        super().__init__(timeout=60)
        self.duck_id = duck_id
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        duck = duck_index.pop(self.duck_id, None)
        if not duck:
            return await interaction.response.edit_message(content="That duck no longer exists.", view=None)

        remove_duck_from_all_series(self.duck_id)

        affected = 0
        for rec in duck_users.values():
            if self.duck_id in rec.get("collection", []):
                rec["collection"].remove(self.duck_id)
                affected += 1
        await save_duck_state()

        await interaction.response.edit_message(
            content=(
                f"🗑️ **{duck['title']}** has been permanently removed from the system, "
                f"including {affected} member collection(s) that had it."
            ),
            view=None,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled — nothing was removed.", view=None)


class DuckRemoveModal(discord.ui.Modal, title="Remove a Duck"):
    duck_title = discord.ui.TextInput(label="Duck Title (exact)", max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        duck_id = slugify(str(self.duck_title))
        duck = duck_index.get(duck_id)
        if not duck:
            return await interaction.response.send_message(
                f"No duck found matching **{self.duck_title}**.", ephemeral=True
            )
        await interaction.response.send_message(
            f"Are you sure you want to permanently delete {duck['emoji']} **{duck['title']}**?\n"
            f"This removes it from the index **and** from every member's collection who owns it. "
            f"This can't be undone.",
            view=ConfirmRemoveView(duck_id, interaction.user.id),
            ephemeral=True,
        )


class ConfirmClearPoolView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Confirm Clear Pool", style=discord.ButtonStyle.danger, emoji="🧹")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        count = 0
        skipped = 0
        for duck_id, duck in duck_index.items():
            if not duck.get("active"):
                continue
            if duck.get("clear_immune") or is_moon_duck(duck_id) or is_active_moon_duck(duck_id):
                skipped += 1
                continue
            duck["active"] = False
            duck["limited_until"] = None
            count += 1
        await save_duck_state()
        extra = f" ({skipped} moon/immune left active)" if skipped else ""
        await interaction.response.edit_message(
            content=f"🧹 Pool cleared — {count} duck(s) deactivated{extra}.",
            view=None,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled — nothing was changed.", view=None)


class DuckToggleActiveModal(discord.ui.Modal, title="Toggle Duck Activation"):
    """Duck titles toggle individually. Optional series name *activates*
    every duck in that series (no limited timer). Need at least one of
    titles or series name.
    """
    duck_titles = discord.ui.TextInput(
        label="Duck Title(s)",
        style=discord.TextStyle.paragraph,
        required=False,
        placeholder="One per line or comma-separated (optional if series set)",
        max_length=2000,
    )
    series_name = discord.ui.TextInput(
        label="Series Name (optional)",
        required=False,
        max_length=100,
        placeholder="Activates ALL ducks in this series (no limited time)",
    )
    hours = discord.ui.TextInput(
        label="Limited Hours (optional)",
        required=False,
        max_length=10,
        placeholder="Only applies to individual duck activations above",
    )

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.duck_titles)
        titles = [t.strip() for line in raw.split("\n") for t in line.split(",")]
        titles = [t for t in titles if t]
        series_raw = str(self.series_name).strip()

        if not titles and not series_raw:
            return await interaction.response.send_message(
                "❌ Enter duck title(s) and/or a series name.", ephemeral=True
            )

        hours_raw = str(self.hours).strip()
        hours_val = None
        if hours_raw:
            try:
                hours_val = float(hours_raw)
                if hours_val <= 0:
                    raise ValueError
            except ValueError:
                return await interaction.response.send_message(
                    "❌ Hours must be a positive number.", ephemeral=True
                )

        activated, deactivated, missing = [], [], []
        for title in titles:
            duck = duck_index.get(slugify(title))
            if not duck:
                missing.append(title)
                continue

            if duck["active"]:
                duck["active"] = False
                duck["limited_until"] = None
                deactivated.append(duck["title"])
            else:
                duck["active"] = True
                duck["limited_until"] = time.time() + hours_val * 3600 if hours_val else None
                activated.append(duck["title"])

        series_activated = []
        series_missing = None
        if series_raw:
            entry = duck_series.get(series_key(series_raw))
            if not entry:
                series_missing = series_raw
            else:
                for duck_id in list(entry.get("duck_ids") or []):
                    duck = duck_index.get(duck_id)
                    if not duck:
                        continue
                    if not duck.get("active"):
                        duck["active"] = True
                        duck["limited_until"] = None  # series activate = permanent for this action
                        series_activated.append(duck["title"])
                    else:
                        # Already active — clear limited timer so series means "fully on"
                        duck["limited_until"] = None

        if activated or deactivated or series_activated:
            await save_duck_state()

        lines = []
        if activated:
            suffix = f" (limited, {hours_val}h)" if hours_val else ""
            lines.append(f"✅ Activated{suffix}: " + ", ".join(activated))
        if deactivated:
            lines.append("⛔ Deactivated: " + ", ".join(deactivated))
        if series_activated:
            lines.append(
                f"✅ Series **{entry['name']}** activated: " + ", ".join(series_activated)
            )
        elif series_raw and entry and not series_activated:
            lines.append(
                f"✅ Series **{entry['name']}** — all members already active "
                f"(limited timers cleared)."
            )
        if series_missing:
            lines.append(f"⚠️ Series not found: **{series_missing}**")
        if missing:
            lines.append("⚠️ Not found in the index: " + ", ".join(missing))
        await interaction.response.send_message("\n".join(lines) or "Nothing to do.", ephemeral=True)


class SeriesHubView(discord.ui.View):
    """Editor → Manage Series: ducks, hide, and display order."""

    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="Manage ducks", style=discord.ButtonStyle.primary, emoji="📚")
    async def manage_ducks(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SeriesToggleModal())

    @discord.ui.button(label="Hide", style=discord.ButtonStyle.secondary, emoji="🙈")
    async def hide_series(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SeriesHideModal())

    @discord.ui.button(label="Arrange", style=discord.ButtonStyle.secondary, emoji="↕️")
    async def arrange_series(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SeriesArrangeModal())


class ArchiveBrowserView(discord.ui.View):
    """Member /archive — series select + paginated hatchpool-style list (ephemeral)."""

    def __init__(self, user_id: int, series_keys: list[str]):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.series_keys = series_keys
        self.page_key = series_keys[0]
        self.page = 0
        self.page_count = 1
        entry = duck_series.get(self.page_key) or {}
        owned = set(get_user_record(str(user_id)).get("collection", []))
        _, _, self.page_count = format_series_archive_page(entry, owned, 0)
        self._rebuild()

    def _rebuild(self):
        self.clear_items()
        opts = []
        for key in self.series_keys[:25]:
            entry = duck_series.get(key) or {}
            name = (entry.get("name") or key)[:100]
            opts.append(discord.SelectOption(
                label=name,
                value=key,
                default=(key == self.page_key),
            ))
        select = discord.ui.Select(placeholder="Choose a series", options=opts)
        select.callback = self.on_select
        self.add_item(select)

        prev_btn = discord.ui.Button(
            label="Prev", style=discord.ButtonStyle.secondary, emoji="◀️",
            disabled=(self.page <= 0),
        )
        next_btn = discord.ui.Button(
            label="Next", style=discord.ButtonStyle.secondary, emoji="▶️",
            disabled=(self.page >= self.page_count - 1),
        )
        prev_btn.callback = self.on_prev
        next_btn.callback = self.on_next
        self.add_item(prev_btn)
        self.add_item(next_btn)

    def build_embed(self) -> discord.Embed:
        entry = duck_series.get(self.page_key) or {}
        name = entry.get("name") or self.page_key
        owned = set(get_user_record(str(self.user_id)).get("collection", []))
        body, self.page, self.page_count = format_series_archive_page(
            entry, owned, self.page
        )
        embed = discord.Embed(
            title=f"📚 {name}",
            description=body,
            color=discord.Color.teal(),
        )
        embed.set_footer(text="Bold = missing · fine print = owned · 💢 = error · private")
        return embed

    async def on_select(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("Not your archive.", ephemeral=True)
        self.page_key = interaction.data["values"][0]
        self.page = 0
        # build_embed updates page_count
        embed = self.build_embed()
        self._rebuild()
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_prev(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("Not your archive.", ephemeral=True)
        self.page = max(0, self.page - 1)
        embed = self.build_embed()
        self._rebuild()
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_next(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("Not your archive.", ephemeral=True)
        self.page = min(self.page_count - 1, self.page + 1)
        embed = self.build_embed()
        self._rebuild()
        await interaction.response.edit_message(embed=embed, view=self)


class SeriesArrangeModal(discord.ui.Modal, title="Arrange Series Order"):
    """Type series names top→bottom; unlisted series stay after in creation order."""

    names = discord.ui.TextInput(
        label="Series names (top = first)",
        style=discord.TextStyle.paragraph,
        max_length=2000,
        placeholder="One per line or comma-separated",
        required=True,
    )

    def __init__(self):
        super().__init__()
        current = list_series_names()
        if current:
            self.names.default = "\n".join(current[:40])

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.names.value or "")
        parts = []
        for line in raw.replace(",", "\n").split("\n"):
            line = line.strip()
            if line:
                parts.append(line)
        applied, missing = set_series_order_from_names(parts)
        await save_duck_state()
        lines = []
        if applied:
            numbered = "\n".join(f"**{i}.** {n}" for i, n in enumerate(applied, 1))
            lines.append(f"✅ **Series order set** ({len(applied)}):\n{numbered}")
        else:
            lines.append("⚠️ No matching series names — order cleared.")
        if missing:
            lines.append("⚠️ Not found: " + ", ".join(missing))
        unlisted = [
            (duck_series[k].get("name") or k)
            for k in ordered_series_keys()
            if k not in series_order
        ]
        if unlisted:
            lines.append(
                "-# Not on the list (show after, by creation): "
                + ", ".join(unlisted[:20])
                + ("…" if len(unlisted) > 20 else "")
            )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


class SeriesHideModal(discord.ui.Modal, title="Hide / Unhide Series"):
    """Toggle whether a series appears in /archive."""
    series_name = discord.ui.TextInput(
        label="Series Name",
        max_length=100,
        placeholder="Exact series name",
    )

    async def on_submit(self, interaction: discord.Interaction):
        name = str(self.series_name).strip()
        key = series_key(name)
        entry = duck_series.get(key)
        if not entry:
            return await interaction.response.send_message(
                f"❌ No series named **{name}**.", ephemeral=True
            )
        entry["hidden_from_archive"] = not bool(entry.get("hidden_from_archive"))
        await save_duck_state()
        display = entry.get("name") or name
        if entry["hidden_from_archive"]:
            msg = f"🙈 **{display}** is now **hidden** from `/archive`."
        else:
            msg = f"👁️ **{display}** is now **visible** in `/archive`."
        await interaction.response.send_message(msg, ephemeral=True)


class SeriesToggleModal(discord.ui.Modal, title="Manage Series"):
    """Toggle listed ducks into/out of a series (same name = same series)."""
    series_name = discord.ui.TextInput(
        label="Series Name",
        max_length=100,
        placeholder="e.g. Sep 2026",
    )
    duck_titles = discord.ui.TextInput(
        label="Duck Title(s)",
        style=discord.TextStyle.paragraph,
        placeholder="One per line or comma-separated — already in series = remove",
        max_length=2000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        name = str(self.series_name).strip()
        if not name:
            return await interaction.response.send_message(
                "❌ Series name cannot be empty.", ephemeral=True
            )

        raw = str(self.duck_titles)
        titles = [t.strip() for line in raw.split("\n") for t in line.split(",")]
        titles = [t for t in titles if t]
        if not titles:
            return await interaction.response.send_message(
                "❌ List at least one duck title.", ephemeral=True
            )

        added, removed, missing = [], [], []
        series_deleted = False
        for title in titles:
            duck_id = slugify(title)
            duck = duck_index.get(duck_id)
            if not duck:
                missing.append(title)
                continue
            result = toggle_duck_in_series(name, duck_id)
            if result == "added":
                added.append(duck["title"])
            elif result == "removed":
                removed.append(duck["title"])
            elif result == "removed_series":
                removed.append(duck["title"])
                series_deleted = True

        await save_duck_state()

        display = duck_series.get(series_key(name), {}).get("name", name)
        lines = [f"**Series: {display}**"]
        if added:
            lines.append("✅ Added: " + ", ".join(added))
        if removed:
            lines.append("➖ Removed: " + ", ".join(removed))
        if series_deleted:
            lines.append("-# Series is now empty and was removed.")
        elif series_key(name) in duck_series:
            n = len(duck_series[series_key(name)].get("duck_ids") or [])
            lines.append(f"-# Now has **{n}** duck(s).")
        if missing:
            lines.append("⚠️ Not found: " + ", ".join(missing))
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


# --- Winter admin (from /error → Winter) ---

class WinterAdminView(discord.ui.View):
    """Configure December naughty/nice event. Isolated package."""

    def __init__(self, guild: discord.Guild | None):
        super().__init__(timeout=300)
        self.guild = guild

    def build_embed(self) -> discord.Embed:
        st = winter_state
        on = "ON" if st.get("enabled") and not st.get("finished") else (
            "FINISHED" if st.get("finished") else "OFF"
        )
        nice_r = f"<@&{st['nice_role_id']}>" if st.get("nice_role_id") else "— not set —"
        naughty_r = f"<@&{st['naughty_role_id']}>" if st.get("naughty_role_id") else "— not set —"

        def _duck_label(did):
            if did and did in duck_index:
                d = duck_index[did]
                return f"{d['emoji']} **{d['title']}**"
            return "— not set —"

        nice_duck_s = _duck_label(st.get("nice_duck_id") or st.get("santa_duck_id"))
        naughty_duck_s = _duck_label(st.get("naughty_duck_id"))
        wducks = get_winter_ducks()
        common_n = sum(1 for d in wducks if winter_tier_for_duck(d) == "common")
        rare_n = sum(1 for d in wducks if winter_tier_for_duck(d) == "rare")
        nice_c, naughty_c = winter_count_teams()
        pn = int(st.get("pot_nice") or 0)
        pa = int(st.get("pot_naughty") or 0)
        lines = [
            "# ❄️ Winter Event",
            f"**Status:** {on}",
            f"**Teams:** 🟢 Nice **{nice_c}** · 🔴 Naughty **{naughty_c}**",
            f"**Score:** 🟢 {winter_pad3(int(st.get('score_nice') or 0))} | {winter_pad3(int(st.get('score_naughty') or 0))} 🔴",
            f"**Pots:** 🟢 **{pn}** · 🔴 **{pa}** (winners ×2 · ≥{WINTER_MIN_SNOWBALLS_FOR_PAYOUT} throws)",
            f"**Nice role:** {nice_r}",
            f"**Naughty role:** {naughty_r}",
            f"**Nice join duck:** {nice_duck_s}",
            f"**Naughty join duck:** {naughty_duck_s}",
            f"**Winter pool:** {len(wducks)} ducks · 99% tier **{common_n}** · 1% tier **{rare_n}**",
            f"**Frozen egg emoji:** {st.get('egg_emoji_frozen') or '🧊'}",
            "-# Pool: legendary & below → 99% · secret+ → 1%",
        ]
        return discord.Embed(description="\n".join(lines), color=WINTER_COLOR_ICE)

    @discord.ui.button(label="Toggle event", style=discord.ButtonStyle.primary, emoji="❄️")
    async def toggle_event(self, interaction: discord.Interaction, button: discord.ui.Button):
        if winter_state.get("finished"):
            winter_state["finished"] = False
            winter_state["enabled"] = True
            for did in winter_join_duck_ids():
                if did in duck_index:
                    duck_index[did]["no_gift"] = True
            msg = "❄️ **Winter ON** again (scores kept)."
        elif winter_state.get("enabled"):
            winter_state["enabled"] = False
            winter_clear_join_no_gift()
            msg = "❄️ **Winter OFF** (scores kept — use Finish Battle to pay out). Join-duck gift lock cleared."
        else:
            winter_state["enabled"] = True
            winter_state["finished"] = False
            for did in winter_join_duck_ids():
                if did in duck_index:
                    duck_index[did]["no_gift"] = True
            msg = "❄️ **Winter ON** — /santa and snowballs are live."
        await save_duck_state()
        await interaction.response.send_message(msg, ephemeral=True)
        try:
            await interaction.followup.send(embed=self.build_embed(), view=self, ephemeral=True)
        except Exception:
            pass

    @discord.ui.button(label="Set roles", style=discord.ButtonStyle.secondary, emoji="🎭")
    async def set_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.guild is None:
            return await interaction.response.send_message("Guild only.", ephemeral=True)
        await interaction.response.send_message(
            "Pick **Nice** role, then **Naughty** role:",
            view=WinterRolePickView(self),
            ephemeral=True,
        )

    @discord.ui.button(label="Team ducks", style=discord.ButtonStyle.secondary, emoji="🎅")
    async def set_santa_duck(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WinterTeamDucksModal(self))

    @discord.ui.button(label="Frozen emoji", style=discord.ButtonStyle.secondary, emoji="🧊")
    async def set_frozen_emoji(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WinterFrozenEmojiModal(self))

    @discord.ui.button(label="Winter ducks", style=discord.ButtonStyle.secondary, emoji="🎁")
    async def set_winter_ducks(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WinterDucksModal(self, remove=False))

    @discord.ui.button(label="Remove winter ducks", style=discord.ButtonStyle.secondary, emoji="🗑️")
    async def remove_winter_ducks(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WinterDucksModal(self, remove=True))

    @discord.ui.button(label="Finish battle", style=discord.ButtonStyle.danger, emoji="🏁")
    async def finish_battle(self, interaction: discord.Interaction, button: discord.ui.Button):
        if winter_state.get("finished"):
            return await interaction.response.send_message(
                "Battle already finished.", ephemeral=True
            )
        sn = int(winter_state.get("score_nice") or 0)
        sa = int(winter_state.get("score_naughty") or 0)
        await interaction.response.send_message(
            f"Finish battle?\nScore 🟢 {winter_pad3(sn)} | {winter_pad3(sa)} 🔴\n"
            f"Pots 🟢 {int(winter_state.get('pot_nice') or 0)} · 🔴 {int(winter_state.get('pot_naughty') or 0)}",
            view=WinterFinishConfirmView(),
            ephemeral=True,
        )


class WinterRolePickView(discord.ui.View):
    def __init__(self, parent: WinterAdminView):
        super().__init__(timeout=120)
        self.parent = parent
        self.stage = "nice"
        sel = discord.ui.RoleSelect(placeholder="Nice role (green)", min_values=1, max_values=1)
        sel.callback = self.on_select
        self.add_item(sel)

    async def on_select(self, interaction: discord.Interaction):
        role_id = int(interaction.data["values"][0])
        if self.stage == "nice":
            winter_state["nice_role_id"] = role_id
            self.stage = "naughty"
            self.clear_items()
            sel = discord.ui.RoleSelect(
                placeholder="Naughty role (red)", min_values=1, max_values=1
            )
            sel.callback = self.on_select
            self.add_item(sel)
            await save_duck_state()
            return await interaction.response.edit_message(
                content=f"Nice role set to <@&{role_id}>. Now pick **Naughty**:",
                view=self,
            )
        winter_state["naughty_role_id"] = role_id
        await save_duck_state()
        await interaction.response.edit_message(
            content=f"Naughty role set to <@&{role_id}>.",
            view=None,
        )


class WinterFrozenEmojiModal(discord.ui.Modal, title="Frozen egg emoji"):
    emoji_in = discord.ui.TextInput(
        label="Emoji for frozen eggs",
        placeholder="🧊 or a custom emoji",
        max_length=80,
        required=True,
    )

    def __init__(self, parent: "WinterAdminView"):
        super().__init__()
        self.parent = parent
        cur = winter_state.get("egg_emoji_frozen") or "🧊"
        self.emoji_in.default = str(cur)[:80]

    async def on_submit(self, interaction: discord.Interaction):
        val = str(self.emoji_in.value or "").strip() or "🧊"
        winter_state["egg_emoji_frozen"] = val
        await save_duck_state()
        await interaction.response.send_message(
            f"Frozen egg emoji set to {val}",
            ephemeral=True,
        )


class WinterTeamDucksModal(discord.ui.Modal, title="Team join ducks"):
    nice_in = discord.ui.TextInput(
        label="Nice team duck title",
        placeholder="Exact title from the index",
        max_length=100,
        required=False,
    )
    naughty_in = discord.ui.TextInput(
        label="Naughty team duck title",
        placeholder="Exact title from the index",
        max_length=100,
        required=False,
    )

    def __init__(self, parent: WinterAdminView):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        notes = []
        for field, key in ((self.nice_in, "nice_duck_id"), (self.naughty_in, "naughty_duck_id")):
            raw = str(field.value or "").strip()
            if not raw:
                continue
            did = slugify(raw)
            if did not in duck_index:
                notes.append(f"❌ No duck matching **{raw}**")
                continue
            winter_state[key] = did
            if is_winter_event():
                duck_index[did]["no_gift"] = True
            d = duck_index[did]
            notes.append(f"✅ {key}: {d['emoji']} **{d['title']}**")
        await save_duck_state()
        await interaction.response.send_message(
            "\n".join(notes) or "Nothing changed.",
            ephemeral=True,
        )


class WinterFinishConfirmView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)

    @discord.ui.button(label="Reward", style=discord.ButtonStyle.success, emoji="🎁")
    async def do_reward(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        msg = await winter_finish_battle(reward=True, bot=interaction.client, guild=interaction.guild)
        await interaction.followup.send(msg, ephemeral=True)
        self.stop()

    @discord.ui.button(label="No reward", style=discord.ButtonStyle.secondary, emoji="🚫")
    async def do_no_reward(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        msg = await winter_finish_battle(reward=False, bot=interaction.client, guild=interaction.guild)
        await interaction.followup.send(msg, ephemeral=True)
        self.stop()


async def winter_finish_battle(*, reward: bool, bot, guild) -> str:
    """Pay optional pots, log scores, reset stats, clear no_gift."""
    sn = int(winter_state.get("score_nice") or 0)
    sa = int(winter_state.get("score_naughty") or 0)
    pn = int(winter_state.get("pot_nice") or 0)
    pa = int(winter_state.get("pot_naughty") or 0)
    if sn > sa:
        winning = "nice"
    elif sa > sn:
        winning = "naughty"
    else:
        winning = None

    pay_lines = []
    if reward:
        for team, pot in (("nice", pn), ("naughty", pa)):
            mult = 2 if winning and team == winning else 1
            total = pot * mult
            quals = [
                uid
                for uid, p in (winter_state.get("players") or {}).items()
                if p.get("team") == team
                and int(p.get("snowballs") or 0) >= WINTER_MIN_SNOWBALLS_FOR_PAYOUT
            ]
            if not quals:
                pay_lines.append(
                    f"**{team.title()}**: no qualifiers (≥{WINTER_MIN_SNOWBALLS_FOR_PAYOUT})"
                )
                continue
            share = total // len(quals) if total > 0 else 0
            for uid in quals:
                if share > 0:
                    add_eggs(uid, share, kind="fresh")
            tag = " (×2 win)" if mult == 2 else ""
            pay_lines.append(
                f"**{team.title()}**{tag}: pot {pot} → **{share}** eggs × {len(quals)} players"
            )
    else:
        pay_lines.append("No egg rewards distributed.")

    log_id = yearbook_state.get("log_channel_id")
    if log_id and bot is not None:
        ch = bot.get_channel(int(log_id))
        if ch is None:
            try:
                ch = await bot.fetch_channel(int(log_id))
            except Exception:
                ch = None
        if ch is not None:
            try:
                await ch.send(
                    f"❄️ **Winter battle closed**\n"
                    f"Score 🟢 {winter_pad3(sn)} | {winter_pad3(sa)} 🔴\n"
                    f"Pots 🟢 {pn} · 🔴 {pa}\n"
                    f"Winner: **{winning.title() if winning else 'Tie'}**\n"
                    f"Reward: **{'yes' if reward else 'no'}**\n"
                    + "\n".join(pay_lines)
                )
            except Exception as e:
                print(f"[winter] log failed: {e}")

    winter_state["enabled"] = False
    winter_state["finished"] = True
    winter_clear_join_no_gift()
    winter_reset_battle_stats()
    await save_duck_state()

    win_txt = winning.title() if winning else "Tie"
    return (
        f"🏁 Battle finished — **{win_txt}**\n"
        f"Score was 🟢 {winter_pad3(sn)} | {winter_pad3(sa)} 🔴\n"
        + "\n".join(pay_lines)
        + "\n-# Stats reset · roles left in place · join-duck gift lock cleared"
    )


class WinterDucksModal(discord.ui.Modal):
    def __init__(self, parent: WinterAdminView, *, remove: bool):
        title = "Remove winter ducks" if remove else "Add winter pool ducks"
        super().__init__(title=title)
        self.parent = parent
        self.remove = remove
        self.titles = discord.ui.TextInput(
            label="Duck title(s)",
            style=discord.TextStyle.paragraph,
            placeholder="One per line or comma-separated",
            max_length=2000,
        )
        self.add_item(self.titles)

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.titles.value)
        titles = [t.strip() for line in raw.split("\n") for t in line.split(",")]
        titles = [t for t in titles if t]
        added, removed, missing = [], [], []
        for title in titles:
            did = slugify(title)
            duck = duck_index.get(did)
            if not duck:
                missing.append(title)
                continue
            if self.remove:
                if duck.get("is_winter"):
                    duck["is_winter"] = False
                    removed.append(duck["title"])
            else:
                duck["is_winter"] = True
                added.append(f"{duck['title']} ({winter_tier_for_duck(did)})")
        await save_duck_state()
        parts = []
        if added:
            parts.append("✅ Winter pool: " + ", ".join(added))
        if removed:
            parts.append("➖ Removed: " + ", ".join(removed))
        if missing:
            parts.append("⚠️ Not found: " + ", ".join(missing))
        await interaction.response.send_message(
            "\n".join(parts) or "Nothing changed.", ephemeral=True
        )


class ErrorToggleModal(discord.ui.Modal, title="Toggle ERROR:404 Status"):

    """Converts an existing duck to/from ERROR:404. Not creatable directly
    at /duckadd — this is the only place is_error ever gets set.
    """
    duck_title = discord.ui.TextInput(label="Duck Title (exact)", max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        duck_id = slugify(str(self.duck_title))
        duck = duck_index.get(duck_id)
        if not duck:
            return await interaction.response.send_message(
                f"No duck found matching **{self.duck_title}**.", ephemeral=True
            )

        duck["is_error"] = not duck.get("is_error", False)
        await save_duck_state()

        state_text = "marked as" if duck["is_error"] else "removed from"
        await interaction.response.send_message(
            f"{duck['emoji']} **{duck['title']}** ({RARITY_DISPLAY[duck['rarity']]}) has been "
            f"{state_text} ERROR:404.",
            ephemeral=True,
        )


class ErrorAdminView(discord.ui.View):
    """Server-owner ERROR zone — same tray/series browser as /index, ERROR ducks only."""

    def __init__(self):
        super().__init__(timeout=300)
        self.page_key = "unsorted"
        self.activity = "all"
        self._rebuild_items()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        guild = interaction.guild
        if guild is None or interaction.user.id != guild.owner_id:
            await interaction.response.send_message("Server owner only.", ephemeral=True)
            return False
        return True

    def _album_keys(self) -> list[str]:
        keys = []
        for key in index_series_keys_newest_first():
            entry = duck_series.get(key) or {}
            if any(
                duck_index.get(d, {}).get("is_error")
                for d in (entry.get("duck_ids") or [])
            ):
                keys.append(key)
        return ["unsorted"] + keys

    def _current_ids(self) -> list:
        if self.page_key == "unsorted":
            in_series = all_series_member_ids()
            ids = [
                d for d, duck in duck_index.items()
                if duck.get("is_error") and d not in in_series
            ]
        else:
            entry = duck_series.get(self.page_key) or {}
            ids = [
                d for d in (entry.get("duck_ids") or [])
                if duck_index.get(d, {}).get("is_error")
            ]
        return index_filter_ids(ids, self.activity)

    def build_embed(self) -> discord.Embed:
        ids = self._current_ids()
        content = format_grouped_row(group_by_rarity(ids)) or "-# No ERROR ducks in this view."

        if self.page_key == "unsorted":
            header = "**ERROR tray** — error ducks not in any series"
        else:
            entry = duck_series.get(self.page_key) or {}
            header = f"**ERROR · Series · {entry.get('name') or self.page_key}**"

        act = {"all": "All", "active": "Active only", "inactive": "Inactive only"}[self.activity]
        modes = []
        if is_error_mode():
            modes.append("⚠️ Error Mode ON")
        if is_purge_mode():
            modes.append("🚨 Purge Mode ON")
        mode_line = " · ".join(modes) if modes else "Modes off"

        desc = f"{header}\n-# {mode_line} · Filter: {act} · {len(ids)} duck(s)\n\n{content}"
        if len(desc) > 4096:
            desc = desc[:4000] + "\n-# …truncated"

        color = discord.Color.dark_red()
        embed = discord.Embed(description=desc, color=color)
        embed.set_footer(text="🚫 ERROR zone · server owner")
        return embed

    def _rebuild_items(self):
        self.clear_items()
        keys = self._album_keys()
        if self.page_key not in keys:
            self.page_key = "unsorted"
        try:
            idx = keys.index(self.page_key)
        except ValueError:
            idx = 0

        prev_btn = discord.ui.Button(style=discord.ButtonStyle.primary, emoji="◀")
        next_btn = discord.ui.Button(style=discord.ButtonStyle.primary, emoji="▶")
        prev_btn.disabled = idx <= 0
        next_btn.disabled = idx >= len(keys) - 1
        prev_btn.callback = self.on_prev
        next_btn.callback = self.on_next
        self.add_item(prev_btn)
        self.add_item(next_btn)

        s_opts = [
            discord.SelectOption(
                label="ERROR tray (no series)",
                value="unsorted",
                default=(self.page_key == "unsorted"),
            )
        ]
        for key in keys[1:24]:
            entry = duck_series.get(key) or {}
            s_opts.append(discord.SelectOption(
                label=(entry.get("name") or key)[:100],
                value=key,
                default=(self.page_key == key),
            ))
        s_select = discord.ui.Select(placeholder="Series", options=s_opts)
        s_select.callback = self.on_series
        self.add_item(s_select)

        a_opts = [
            discord.SelectOption(label="All (active + inactive)", value="all", default=(self.activity == "all")),
            discord.SelectOption(label="Active only", value="active", default=(self.activity == "active")),
            discord.SelectOption(label="Inactive only", value="inactive", default=(self.activity == "inactive")),
        ]
        a_select = discord.ui.Select(placeholder="Active / inactive filter", options=a_opts)
        a_select.callback = self.on_activity
        self.add_item(a_select)

        toggle_btn = discord.ui.Button(label="Toggle Error Status", style=discord.ButtonStyle.danger, emoji="🚫")
        toggle_btn.callback = self.toggle
        self.add_item(toggle_btn)

        err_on = is_error_mode()
        err_mode = discord.ui.Button(
            label="Error Mode ON" if err_on else "Error Mode",
            style=discord.ButtonStyle.success if err_on else discord.ButtonStyle.secondary,
            emoji="⚠️",
        )
        err_mode.callback = self.toggle_error_mode
        self.add_item(err_mode)

        win_on = is_winter_event()
        winter_btn = discord.ui.Button(
            label="Winter ON" if win_on else "Winter",
            style=discord.ButtonStyle.primary if win_on else discord.ButtonStyle.secondary,
            emoji="❄️",
        )
        winter_btn.callback = self.open_winter
        self.add_item(winter_btn)

    async def open_winter(self, interaction: discord.Interaction):
        view = WinterAdminView(interaction.guild)
        await interaction.response.send_message(
            embed=view.build_embed(), view=view, ephemeral=True
        )

    async def _edit(self, interaction: discord.Interaction):
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
        except discord.HTTPException:
            return
        self._rebuild_items()
        try:
            await interaction.edit_original_response(embed=self.build_embed(), view=self)
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            print(f"[error_zone] edit failed: {e}")

    async def on_prev(self, interaction: discord.Interaction):
        keys = self._album_keys()
        try:
            idx = keys.index(self.page_key)
        except ValueError:
            idx = 0
        if idx > 0:
            self.page_key = keys[idx - 1]
        await self._edit(interaction)

    async def on_next(self, interaction: discord.Interaction):
        keys = self._album_keys()
        try:
            idx = keys.index(self.page_key)
        except ValueError:
            idx = 0
        if idx < len(keys) - 1:
            self.page_key = keys[idx + 1]
        await self._edit(interaction)

    async def on_series(self, interaction: discord.Interaction):
        self.page_key = interaction.data["values"][0]
        await self._edit(interaction)

    async def on_activity(self, interaction: discord.Interaction):
        self.activity = interaction.data["values"][0]
        await self._edit(interaction)

    async def toggle(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ErrorToggleModal())


    async def toggle_error_mode(self, interaction: discord.Interaction):
        environment_state.setdefault("error_mode", False)
        environment_state.setdefault("purge_mode", False)
        turning_on = not environment_state["error_mode"]
        environment_state["error_mode"] = turning_on

        if turning_on:
            environment_state["drop_chance_percent"] = ENVIRONMENT_MAX_CHANCE
            environment_state["egg_count"] = 10
            await save_duck_state()
            msg = (
                "⚠️ **Error Mode ON**\n"
                f"• Drop chance locked at **{ENVIRONMENT_MAX_CHANCE:g}%**\n"
                "• Eggs per drop locked at **10**\n"
                f"• ERROR weight **{ERROR_WEIGHT} → {ERROR_WEIGHT_EVENT}** (Quackpot-tier)\n"
                "• Daily weather re-roll paused until you turn this off"
            )
        else:
            today_str = time.strftime("%Y-%m-%d", time.gmtime())
            environment_state["date"] = today_str
            if is_purge_mode():
                environment_state["drop_chance_percent"] = ENVIRONMENT_MAX_CHANCE
                environment_state["egg_count"] = _roll_egg_count()
                await save_duck_state()
                msg = (
                    "✅ **Error Mode OFF** (Purge Mode still active)\n"
                    f"• Drop chance stays **{ENVIRONMENT_MAX_CHANCE:g}%**\n"
                    f"• Eggs per drop re-rolled to **{environment_state['egg_count']}**\n"
                    f"• ERROR weight back to **{ERROR_WEIGHT}**"
                )
            else:
                chance = round(
                    random.triangular(ENVIRONMENT_MIN_CHANCE, ENVIRONMENT_MAX_CHANCE, ENVIRONMENT_MIN_CHANCE), 2
                )
                environment_state["drop_chance_percent"] = chance
                environment_state["egg_count"] = _roll_egg_count()
                await save_duck_state()
                msg = (
                    "✅ **Error Mode OFF**\n"
                    f"• Weather re-rolled: **{chance}%** drop · "
                    f"**{environment_state['egg_count']}** egg(s) per drop\n"
                    f"• ERROR weight back to **{ERROR_WEIGHT}**"
                )

        await interaction.response.send_message(msg, ephemeral=True)

    async def toggle_purge_mode(self, interaction: discord.Interaction):
        environment_state.setdefault("purge_mode", False)
        environment_state.setdefault("error_mode", False)
        turning_on = not environment_state["purge_mode"]
        environment_state["purge_mode"] = turning_on

        if turning_on:
            environment_state["drop_chance_percent"] = ENVIRONMENT_MAX_CHANCE
            await save_duck_state()
            msg = (
                "🚨 **Purge Mode ON**\n"
                f"• Drop chance locked at **{ENVIRONMENT_MAX_CHANCE:g}%**\n"
                "• Eggs per drop **unchanged**\n"
                "• Drops gain a **🥷 Steal** button (50/50 — fail locks only that person out)\n"
                "• Daily drop-chance re-roll paused while this is on"
            )
        else:
            if is_error_mode():
                environment_state["drop_chance_percent"] = ENVIRONMENT_MAX_CHANCE
                environment_state["egg_count"] = 10
                await save_duck_state()
                msg = (
                    "✅ **Purge Mode OFF** (Error Mode still active)\n"
                    f"• Drop chance stays **{ENVIRONMENT_MAX_CHANCE:g}%** · eggs per drop **10**\n"
                    "• Steal button removed from new drops"
                )
            else:
                today_str = time.strftime("%Y-%m-%d", time.gmtime())
                chance = round(
                    random.triangular(ENVIRONMENT_MIN_CHANCE, ENVIRONMENT_MAX_CHANCE, ENVIRONMENT_MIN_CHANCE), 2
                )
                environment_state["date"] = today_str
                environment_state["drop_chance_percent"] = chance
                environment_state["egg_count"] = _roll_egg_count()
                await save_duck_state()
                msg = (
                    "✅ **Purge Mode OFF**\n"
                    f"• Weather re-rolled: **{chance}%** drop · "
                    f"**{environment_state['egg_count']}** egg(s) per drop\n"
                    "• Steal button removed from new drops"
                )

        await interaction.response.send_message(msg, ephemeral=True)



class EggEmojiModal(discord.ui.Modal, title="Egg Emojis"):
    """Set custom emojis for fresh / rotten / error eggs (one editor action)."""

    fresh = discord.ui.TextInput(
        label="Fresh egg emoji",
        placeholder="🥚 or a custom emoji",
        required=True,
        max_length=80,
    )
    rotten = discord.ui.TextInput(
        label="Rotten egg emoji",
        placeholder="🦠 or a custom emoji",
        required=True,
        max_length=80,
    )
    error = discord.ui.TextInput(
        label="Error egg emoji",
        placeholder="🪲 or a custom emoji",
        required=True,
        max_length=80,
    )

    def __init__(self):
        super().__init__()
        self.fresh.default = environment_state.get("egg_emoji_fresh") or "🥚"
        self.rotten.default = environment_state.get("egg_emoji_rotten") or "🦠"
        self.error.default = environment_state.get("egg_emoji_error") or "🪲"

    async def on_submit(self, interaction: discord.Interaction):
        environment_state["egg_emoji_fresh"] = str(self.fresh.value).strip() or "🥚"
        environment_state["egg_emoji_rotten"] = str(self.rotten.value).strip() or "🦠"
        environment_state["egg_emoji_error"] = str(self.error.value).strip() or "🪲"
        await save_duck_state()
        await interaction.response.send_message(
            "Egg emojis updated:\n"
            f"{environment_state['egg_emoji_fresh']} fresh · "
            f"{environment_state['egg_emoji_rotten']} rotten · "
            f"{environment_state['egg_emoji_error']} error",
            ephemeral=True,
        )


def build_system_toggles_embed(guild_id: str) -> discord.Embed:
    """Staff overview of major on/off switches for this guild + global status perks."""
    cfg = duck_config.get(guild_id, {})
    drops_on = cfg.get("hatching_enabled", True)
    air_on = cfg.get("air_drops_enabled", True)
    hatch_on = cfg.get("hatch_enabled", True)
    nest_on = cfg.get("nest_enabled", True)
    status_on = pond_status_state.get("enabled", True)
    air_ch = cfg.get("air_drop_channel_id")
    air_line = f"{'🟢 ON' if air_on else '🔴 OFF'}"
    if air_ch:
        air_line += f" · <#{air_ch}>"
    nest_state_now = get_nest_state(guild_id)
    nest_entries = sum(int(v or 0) for v in (nest_state_now.get("entries") or {}).values())
    nest_line = f"{'🟢 ON' if nest_on else '🔴 OFF'}"
    if nest_on and nest_entries:
        nest_line += f" · **{nest_entries}** donated this cycle"
    lines = [
        "# 🎛️ System Toggles",
        "",
        f"**🪂 Air Drops** — {air_line}",
        f"**🥚 Ground Drops** — {'🟢 ON' if drops_on else '🔴 OFF'}",
        f"**🐣 Hatch Command** — {'🟢 ON' if hatch_on else '🔴 OFF'}",
        f"**🪺 Nest** — {nest_line}",
        f"**🎭 Status Perks** — {'🟢 ON' if status_on else '🔴 OFF'}",
        "",
        "-# Nest OFF returns donated eggs to members (not past prizes).",
        "-# Status perks are bot-wide; the rest are this server.",
    ]
    return discord.Embed(description="\n".join(lines), color=discord.Color.blurple())


class SystemTogglesView(discord.ui.View):
    """Editor → Toggles: air drops, ground drops, /hatch, nest, status perks."""

    def __init__(self, guild_id: str):
        super().__init__(timeout=180)
        self.guild_id = str(guild_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Nothing to see here.", ephemeral=True)
            return False
        return True

    async def _refresh(self, interaction: discord.Interaction, extra: str | None = None):
        content = extra or None
        await interaction.response.edit_message(
            content=content,
            embed=build_system_toggles_embed(self.guild_id),
            view=self,
        )

    @discord.ui.button(label="Air Drops", style=discord.ButtonStyle.primary, emoji="🪂", row=0)
    async def toggle_air(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = duck_config.setdefault(self.guild_id, {})
        cfg["air_drops_enabled"] = not cfg.get("air_drops_enabled", True)
        if cfg["air_drops_enabled"]:
            state = get_air_drop_state(self.guild_id)
            if not state.get("next_drop_at") and not state.get("active"):
                schedule_next_air_drop(self.guild_id)
        await save_duck_state()
        await self._refresh(interaction)

    @discord.ui.button(label="Ground Drops", style=discord.ButtonStyle.primary, emoji="🥚", row=0)
    async def toggle_drops(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = duck_config.setdefault(self.guild_id, {})
        cfg["hatching_enabled"] = not cfg.get("hatching_enabled", True)
        await save_duck_state()
        await self._refresh(interaction)

    @discord.ui.button(label="Hatch Cmd", style=discord.ButtonStyle.primary, emoji="🐣", row=0)
    async def toggle_hatch(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = duck_config.setdefault(self.guild_id, {})
        cfg["hatch_enabled"] = not cfg.get("hatch_enabled", True)
        await save_duck_state()
        await self._refresh(interaction)

    @discord.ui.button(label="Nest", style=discord.ButtonStyle.primary, emoji="🪺", row=0)
    async def toggle_nest(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = duck_config.setdefault(self.guild_id, {})
        turning_off = cfg.get("nest_enabled", True)
        # turning_off True means currently ON → about to disable
        if turning_off:
            users, eggs = refund_nest_donations(self.guild_id)
            cfg["nest_enabled"] = False
            await save_duck_state()
            note = (
                f"🪺 Nest **OFF** — returned **{eggs}** donated egg(s) to **{users}** member(s). "
                f"Past nest prizes are kept."
            )
            await self._refresh(interaction, extra=note)
        else:
            cfg["nest_enabled"] = True
            # Fresh empty cycle
            st = get_nest_state(self.guild_id)
            st["entries"] = {}
            st["pool_total"] = NEST_BASELINE
            await save_duck_state()
            await self._refresh(interaction, extra="🪺 Nest **ON** — open for donations again.")

    @discord.ui.button(label="Status Perks", style=discord.ButtonStyle.primary, emoji="🎭", row=1)
    async def toggle_status(self, interaction: discord.Interaction, button: discord.ui.Button):
        pond_status_state["enabled"] = not pond_status_state.get("enabled", True)
        if not pond_status_state["enabled"]:
            # Clear active hour so presence doesn't look like a live perk
            pond_status_state["perk_id"] = None
            pond_status_state["holder_id"] = None
            pond_status_state["expires_at"] = 0
            pond_status_state["status_text"] = "status perks off"
            pond_status_state["mirror_pending"] = None
            try:
                await apply_pond_status_presence(interaction.client)
            except Exception:
                pass
        else:
            # Rotate soon on next loop tick
            pond_status_state["expires_at"] = 0
        await save_duck_state()
        await self._refresh(interaction)



def build_perks_embed(discord_id: str) -> discord.Embed:
    """Public /perks legend + eligibility + personal reminder/off-hours state."""
    rec = get_user_record(discord_id)
    now = time.time()
    last = float(rec.get("last_qualifying_activity_at") or 0)
    msgs = int(rec.get("status_msgs_48h") or 0)
    eligible = (
        last > 0
        and (now - last) <= POND_STATUS_ACTIVE_WINDOW
        and msgs >= POND_STATUS_MIN_MSGS
    )
    elig_line = (
        "## ```✅ Currently: Eligible ```"
        if eligible
        else f"## ```❌ Currently: Not eligible ({msgs}/{POND_STATUS_MIN_MSGS} msgs) ```"
    )
    lines = [
        "**Every hour** the bot may pick **one** active member for a perk/curse, or nobody. "
        "Status will display `EMOJI DisplayName` for perks, or a mood when nobody is chosen. "
        f"**{POND_STATUS_MIN_MSGS}** messages in the last **24 hours** to qualify.",
        elig_line,
    ]
    # Only show while the member is inside their quiet window (not merely configured)
    if user_in_perk_off_hours(rec, now):
        lines.append("-# ⚠️ Off-hours currently enabled")
    if rec.get("perk_anonymous"):
        lines.append("-# 🎭 Anonymous status enabled")
    lines += [
        "## Common",
        "**`❤️` Charm**",
        "-# 2x drop rate for everyone while Charm is actively chatting",
        "**`🌟` Blessed**",
        "-# Replies can grant 1-3 eggs to others (cap 200)",
        "**`🧑‍🎄` Santa**",
        "-# Your egg gifts never lose eggs; duck gifts always succeed",
        "**`🧼` Slippery**",
        "-# Eggs you earn go straight to the nest",
        "**`🪞` Mirror**",
        "-# 50% chance the next chatter mirrors your gain",
        "## Uncommon",
        "**`🍀` Lucky**",
        "-# No common hatches — odds shifted up the tiers",
        "**`⏪` Rewinder**",
        "-# Free ⏪ on drops / air drops for the hour",
        "**`🧪` Infected**",
        "-# React 🧪 on unclaimed drops to rot them — you gain that many fresh eggs",
        "**`🤢` Rotten Luck**",
        "-# Your ground drops are rotten",
        "**`🟡` Ken's Snowball**",
        "-# Winter only · 2 points per snowball (first 10 shots this hour)",
        "**`🏰` Fort**",
        "-# Winter only · snowballs thrown at you bounce — you take the egg reward",
        "## Rare",
        "**`🥷` Thief**",
        "-# React 🥷 to steal drops (50/50 | off on Purge)",
        "**`👻` Phantom**",
        "-# Claim air drops as a ghost until they expire (doesn't take a slot)",
        "**`🧲` Magnetic**",
        "-# 2× the current drop rate and egg amount (follows whatever is live)",
        "**`💔` Fragile**",
        "-# Half eggs earned",
        "**`💪` Hauler**",
        "-# 2x eggs from air drops",
        "**`☀️` Sunshine**",
        "-# Karma payout is 50 eggs per threshold (instead of 1)",
        "**`🤬` Rage**",
        "-# Others can Hatch/Inventory your drops — you can't",
    ]
    emb = discord.Embed(description="\n".join(lines), color=0x373B3D)
    label = pond_status_state.get("perk_label") or pond_status_state.get("status_text") or "—"
    if not pond_status_state.get("enabled", True):
        emb.set_footer(text="Last: status perks off")
    elif pond_status_active():
        left = max(0, int(float(pond_status_state.get("expires_at") or 0) - time.time()))
        mins = left // 60
        emb.set_footer(text=f"Now: {label} - {mins:02d}m remaining")
    else:
        emb.set_footer(text=f"Last: {label}")
    return emb


class PerkOffHoursModal(discord.ui.Modal, title="Off-hours"):
    """Hour-only quiet window in the member's timezone."""

    start_hour = discord.ui.TextInput(
        label="Start hour (0–23)",
        placeholder="22",
        max_length=2,
        required=True,
    )
    end_hour = discord.ui.TextInput(
        label="End hour (0–23, exclusive)",
        placeholder="8",
        max_length=2,
        required=True,
    )
    timezone = discord.ui.TextInput(
        label="Timezone short or IANA",
        placeholder="ET, PT, UTC, Europe/London…",
        max_length=40,
        required=True,
    )

    def __init__(self, user_id: int):
        super().__init__()
        self.user_id = user_id
        rec = get_user_record(str(user_id))
        self.start_hour.default = str(int(rec.get("perk_off_start") or 0))
        self.end_hour.default = str(int(rec.get("perk_off_end") or 0))
        self.timezone.default = str(rec.get("perk_off_tz") or "ET")

    async def on_submit(self, interaction: discord.Interaction):
        try:
            start = int(str(self.start_hour.value).strip())
            end = int(str(self.end_hour.value).strip())
        except ValueError:
            return await interaction.response.send_message(
                "Hours must be whole numbers from **0** to **23**.", ephemeral=True
            )
        if not (0 <= start <= 23 and 0 <= end <= 23):
            return await interaction.response.send_message(
                "Hours must be between **0** and **23**.", ephemeral=True
            )
        tz = resolve_timezone_input(str(self.timezone.value))
        if not tz:
            return await interaction.response.send_message(
                "Unknown timezone. Try a short code like **ET**, **PT**, **UTC**, "
                "**UK**, **JST**, or a full name like **Europe/London**.",
                ephemeral=True,
            )
        rec = get_user_record(str(self.user_id))
        rec["perk_off_start"] = start
        rec["perk_off_end"] = end
        rec["perk_off_tz"] = tz
        rec["perk_off_enabled"] = True
        await save_duck_state()
        cross = " (crosses midnight)" if start > end else ""
        await interaction.response.edit_message(
            embed=build_perks_embed(str(self.user_id)),
            view=PerksMenuView(self.user_id),
        )
        await interaction.followup.send(
            f"⚠️ Off-hours **ON**: **{start:02d}:00–{end:02d}:00** local "
            f"({tz}){cross}. You won't be picked for perks in that window.",
            ephemeral=True,
        )


class PerksMenuView(discord.ui.View):
    """Reminder + off-hours controls under /perks."""

    def __init__(self, owner_id: int):
        super().__init__(timeout=300)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This menu is only for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Reminder", style=discord.ButtonStyle.primary, emoji="🔔", row=0)
    async def toggle_reminder(self, interaction: discord.Interaction, button: discord.ui.Button):
        rec = get_user_record(str(self.owner_id))
        rec["perk_reminder"] = not bool(rec.get("perk_reminder"))
        await save_duck_state()
        on = rec["perk_reminder"]
        await interaction.response.edit_message(
            embed=build_perks_embed(str(self.owner_id)),
            view=self,
        )
        await interaction.followup.send(
            f"🔔 Perk reminders are now **{'ON' if on else 'OFF'}**."
            + (" You'll get a DM when you're selected." if on else ""),
            ephemeral=True,
        )

    @discord.ui.button(label="Off-hours", style=discord.ButtonStyle.secondary, emoji="🌙", row=0)
    async def off_hours(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PerkOffHoursModal(self.owner_id))

    @discord.ui.button(label="Clear off-hours", style=discord.ButtonStyle.danger, emoji="☀️", row=0)
    async def clear_off(self, interaction: discord.Interaction, button: discord.ui.Button):
        rec = get_user_record(str(self.owner_id))
        rec["perk_off_enabled"] = False
        await save_duck_state()
        await interaction.response.edit_message(
            embed=build_perks_embed(str(self.owner_id)),
            view=self,
        )
        await interaction.followup.send("☀️ Off-hours cleared — you can be selected any hour.", ephemeral=True)

    @discord.ui.button(label="Anonymous", style=discord.ButtonStyle.secondary, emoji="🎭", row=1)
    async def toggle_anonymous(self, interaction: discord.Interaction, button: discord.ui.Button):
        rec = get_user_record(str(self.owner_id))
        rec["perk_anonymous"] = not bool(rec.get("perk_anonymous"))
        await save_duck_state()
        on = rec["perk_anonymous"]
        await interaction.response.edit_message(
            embed=build_perks_embed(str(self.owner_id)),
            view=self,
        )
        await interaction.followup.send(
            f"🎭 Anonymous status is now **{'ON' if on else 'OFF'}**."
            + (" When selected, status shows the perk name only." if on else " Status will show your display name."),
            ephemeral=True,
        )


class DuckGivingToggleView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)

    @discord.ui.button(label="Turn On", style=discord.ButtonStyle.success)
    async def turn_on(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild_id = str(interaction.guild.id)
        duck_config.setdefault(guild_id, {})["duck_giving_enabled"] = True
        await save_duck_state()
        await interaction.response.edit_message(
            content=(
                "Duck giving is now **On**.\n"
                "-# `/gift` duck transfers follow today's pond fortune. Fail = the duck runs away."
            ),
            view=None,
        )

    @discord.ui.button(label="Turn Off", style=discord.ButtonStyle.danger)
    async def turn_off(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild_id = str(interaction.guild.id)
        duck_config.setdefault(guild_id, {})["duck_giving_enabled"] = False
        await save_duck_state()
        await interaction.response.edit_message(content="Duck giving is now **Off**.", view=None)


class EggChannelSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.select = discord.ui.ChannelSelect(
            placeholder="Choose a voice channel for the egg counter",
            channel_types=[discord.ChannelType.voice],
            min_values=1,
            max_values=1,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        channel = self.select.values[0]
        guild_id = str(interaction.guild.id)
        duck_config.setdefault(guild_id, {})["egg_counter_channel_id"] = channel.id
        await save_duck_state()
        try:
            resolved = await channel.fetch()
            await resolved.edit(name=format_egg_channel_name(duck_stats.get("total_dropped", 0)))
        except Exception as e:
            print(f"[duck_system] initial egg counter rename failed: {e}")
        await interaction.response.edit_message(
            content=(
                f"Egg counter channel set to {channel.mention}. "
                f"It refreshes around :07 / :22 / :37 / :52 Eastern "
                f"(never on the hour or half-hour)."
            ),
            view=None,
        )


class NestPrizeDuckModal(discord.ui.Modal, title="Set Nest Prize Duck"):
    duck_title = discord.ui.TextInput(label="Duck Title (exact)", max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        duck_id = slugify(str(self.duck_title))
        duck = duck_index.get(duck_id)
        if not duck:
            return await interaction.response.send_message(
                f"No duck found matching **{self.duck_title}**.", ephemeral=True
            )

        guild_id = str(interaction.guild.id)
        duck_config.setdefault(guild_id, {})["nest_prize_duck_id"] = duck_id
        await save_duck_state()
        await interaction.response.send_message(
            f"{duck['emoji']} **{duck['title']}** is now the weekly Nest prize duck.",
            ephemeral=True,
        )


class NestConfirmView(discord.ui.View):
    def __init__(self, owner_id: int, amount: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.amount = amount

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger, emoji="🪺")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Defer first — save can exceed Discord's ~3s window under load
        try:
            await interaction.response.defer()
        except discord.NotFound:
            return
        except discord.HTTPException:
            return

        discord_id = str(interaction.user.id)
        rec = get_user_record(discord_id)
        guild_id = str(interaction.guild.id) if interaction.guild else None

        if not guild_id or not is_nest_enabled(guild_id):
            try:
                await interaction.edit_original_response(
                    content="The nest is currently offline",
                    view=None,
                )
            except (discord.NotFound, discord.HTTPException):
                pass
            return

        if not try_spend_eggs(discord_id, self.amount, for_nest=True):
            free = donatable_egg_count(discord_id)
            locked = rec.get("nest_locked", 0)
            msg = f"You only have **{free}** egg(s) available to donate now — donation cancelled."
            if locked > 0:
                msg += f"\n-# **{locked}** egg(s) from nest wins can't go back into the nest (hatch or gift them instead)."
            try:
                await interaction.edit_original_response(content=msg, view=None)
            except (discord.NotFound, discord.HTTPException):
                pass
            return

        state = get_nest_state(guild_id)
        if is_nest_last_winner(state, discord_id):
            # Refund what we just spent
            add_eggs(discord_id, self.amount, kind="fresh", skip_status_mods=True)
            try:
                await interaction.edit_original_response(
                    content="Relax winner! Take this week off to give another pond member a chance.",
                    view=None,
                )
            except (discord.NotFound, discord.HTTPException):
                pass
            return

        current = int((state.get("entries") or {}).get(discord_id) or 0)
        is_new = current == 0
        cap = nest_individual_cap(state, including_new=is_new)
        if current + self.amount > cap:
            add_eggs(discord_id, self.amount, kind="fresh", skip_status_mods=True)
            try:
                await interaction.edit_original_response(
                    content=(
                        f"Nest cap is **{cap}** eggs each right now. "
                        f"You already have **{current}** — donation cancelled."
                    ),
                    view=None,
                )
            except (discord.NotFound, discord.HTTPException):
                pass
            return

        state["pool_total"] += self.amount * 2
        state["entries"][discord_id] = state["entries"].get(discord_id, 0) + self.amount
        await save_duck_state()

        my_entries = state["entries"][discord_id]
        try:
            await interaction.edit_original_response(
                content=(
                    f"🪺 You donated **{self.amount}** egg(s) to the nest! The pool doubled your "
                    f"contribution — it's now at **{state['pool_total']}** eggs.\n"
                    f"You have **{my_entries}** entr{'y' if my_entries == 1 else 'ies'} in this week's draw."
                ),
                view=None,
            )
        except (discord.NotFound, discord.HTTPException):
            pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.edit_message(content="Cancelled — no eggs were donated.", view=None)
        except (discord.NotFound, discord.HTTPException):
            pass


# --- Gift eggs: transit loss flavor ---
# Loss fraction is triangular on [0, 0.30] with the peak away from 0,
# so a clean 0% delivery is possible but less common than a small spill.

GIFT_LOSS_SENDER_FLAVOR = [
    "You got startled and dropped **{lost}** egg(s).",
    "A few slipped out of your hands — **{lost}** egg(s) lost.",
    "You tripped and **{lost}** egg(s) hit the ground too hard.",
    "You lost your grip; **{lost}** egg(s) didn’t make it.",
    "You sneezed mid-handoff and **{lost}** egg(s) went flying.",
    "You stacked them poorly and **{lost}** egg(s) fell off.",
    "You got distracted and **{lost}** egg(s) slipped away.",
    "Your bag tore open — **{lost}** egg(s) gone.",
]

GIFT_LOSS_RECEIVER_FLAVOR = [
    "They flinched and dropped **{lost}** egg(s).",
    "They couldn’t hold them all — **{lost}** egg(s) slipped through.",
    "They got startled and lost **{lost}** egg(s).",
    "They fumbled the catch; **{lost}** egg(s) didn’t survive.",
    "They were careless and **{lost}** egg(s) broke.",
    "They tripped while carrying them and lost **{lost}** egg(s).",
    "Their hands were full and **{lost}** egg(s) fell.",
    "They miscounted and **{lost}** egg(s) never got secured.",
]

GIFT_SAFE_FLAVOR = [
    "Everything arrived in one piece.",
    "Clean handoff — nothing lost.",
    "Full amount delivered safely.",
    "No drops, no breaks. All good.",
]


def roll_gift_loss(amount: int, giver_id: str | None = None) -> int:
    """Return how many eggs break/sink in transit (0 .. amount)."""
    if amount <= 0:
        return 0
    if giver_id and is_pond_perk("santa", str(giver_id)):
        return 0
    # Mode at 0.15 so pure 0% is possible but not the typical result.
    frac = random.triangular(0.0, 0.30, 0.15)
    lost = int(amount * frac)
    return min(max(lost, 0), amount)


def format_gift_loss_flavor(lost: int) -> str:
    if lost <= 0:
        return random.choice(GIFT_SAFE_FLAVOR)
    template = random.choice(
        GIFT_LOSS_SENDER_FLAVOR if random.random() < 0.5 else GIFT_LOSS_RECEIVER_FLAVOR
    )
    return template.format(lost=lost)


async def return_pending_gift(bot: commands.Bot, gift_id: str, reason: str = "declined") -> bool:
    """Refund a pending gift in full to the giver. reason: 'declined' | 'expired'."""
    gift = pending_gifts.pop(gift_id, None)
    if not gift:
        return False

    giver_id = gift["giver_id"]
    amount = gift["amount"]
    add_eggs(giver_id, amount, kind="fresh")
    # Expired only — declined is abusable (friend declines on purpose)
    # Egg gifts under 10 don't grant karma
    if reason == "expired" and int(amount) >= 10:
        try_award_gift_karma(giver_id, 1)
    await save_duck_state()

    try:
        giver = await bot.fetch_user(int(giver_id))
    except Exception:
        return True

    egg_word = "egg" if amount == 1 else "eggs"
    if reason == "expired":
        text = (
            f"🎁 Your gift of **{amount}** {egg_word} to <@{gift['target_id']}> expired "
            f"after 48 hours with no response. Your eggs have been returned."
        )
    else:
        text = (
            f"🎁 <@{gift['target_id']}> declined to receive your gift. "
            f"Your **{amount}** {egg_word} have been returned."
        )
    try:
        await giver.send(text)
    except Exception:
        pass
    return True


class GiftOfferView(discord.ui.View):
    """Target accepts or declines a pending gift. Persistent across restarts."""

    def __init__(self, gift_id: str):
        super().__init__(timeout=None)
        self.gift_id = gift_id

        accept_btn = discord.ui.Button(
            label="✅ Accept",
            style=discord.ButtonStyle.success,
            custom_id=f"gift_accept:{gift_id}",
        )
        decline_btn = discord.ui.Button(
            label="❌ Decline",
            style=discord.ButtonStyle.secondary,
            custom_id=f"gift_decline:{gift_id}",
        )
        accept_btn.callback = self.accept
        decline_btn.callback = self.decline
        self.add_item(accept_btn)
        self.add_item(decline_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        gift = pending_gifts.get(self.gift_id)
        if not gift:
            await interaction.response.edit_message(
                content="This gift is no longer available.", embed=None, view=None
            )
            return False
        if interaction.user.id != int(gift["target_id"]):
            await interaction.response.send_message("This gift isn't for you.", ephemeral=True)
            return False
        return True

    async def accept(self, interaction: discord.Interaction):
        gift = pending_gifts.pop(self.gift_id, None)
        if not gift:
            return await interaction.response.edit_message(
                content="This gift is no longer available.", embed=None, view=None
            )

        amount = gift["amount"]
        lost = roll_gift_loss(amount, gift.get("giver_id"))
        received = amount - lost
        if received > 0:
            add_eggs(gift["target_id"], received, kind="fresh")
        # Sender karma: successful gift of at least 10 eggs (capped 10 gifts / 48h)
        if int(amount) >= 10:
            try_award_gift_karma(gift["giver_id"], 5)
        await save_duck_state()

        flavor = format_gift_loss_flavor(lost)
        egg_word = "egg" if received == 1 else "eggs"
        color = discord.Color(gift["giver_color"]) if gift.get("giver_color") else discord.Color.blurple()

        if received > 0:
            body = f"<@{gift['giver_id']}> sent you **{received}** {egg_word}!\n\n{flavor}"
            embed = discord.Embed(title="🎁 You received a gift", description=body, color=color)
            embed.set_footer(text="❤️ Good luck on the hatches!")
            await interaction.response.edit_message(content=None, embed=embed, view=None)
        else:
            body = f"<@{gift['giver_id']}> sent a gift, but none of the eggs made it through.\n\n{flavor}"
            embed = discord.Embed(title="🎁 Gift opened", description=body, color=color)
            embed.set_footer(text="❤️ Better luck next time!")
            await interaction.response.edit_message(content=None, embed=embed, view=None)

        # Notify giver (best-effort)
        try:
            giver = await interaction.client.fetch_user(int(gift["giver_id"]))
            sent_word = "egg" if amount == 1 else "eggs"
            if received == amount:
                note = f"🎁 <@{gift['target_id']}> accepted your gift of **{amount}** {sent_word}."
            elif received == 0:
                note = (
                    f"🎁 <@{gift['target_id']}> accepted your gift of **{amount}** {sent_word}, "
                    f"but none survived the handoff."
                )
            else:
                note = (
                    f"🎁 <@{gift['target_id']}> accepted your gift — "
                    f"they received **{received}** of **{amount}** {sent_word}."
                )
            await giver.send(note)
        except Exception:
            pass

    async def decline(self, interaction: discord.Interaction):
        ok = await return_pending_gift(interaction.client, self.gift_id, reason="declined")
        if not ok:
            return await interaction.response.edit_message(
                content="This gift is no longer available.", embed=None, view=None
            )
        await interaction.response.edit_message(
            content="You declined the gift. The eggs have been returned to the sender.",
            embed=None,
            view=None,
        )


class GiftConfirmView(discord.ui.View):
    """Giver confirms creating a pending gift offer."""

    def __init__(self, owner_id: int, target_id: int, amount: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.target_id = target_id
        self.amount = amount

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="✅ Send", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        giver_id = str(interaction.user.id)
        target_id = str(self.target_id)
        giver_rec = get_user_record(giver_id)

        # Hold eggs in pending until accept / decline / expiry
        if not try_spend_eggs(giver_id, self.amount, for_gift=True):
            return await interaction.response.edit_message(
                content=f"You only have **{giver_rec.get('inventory_fresh', giver_rec['inventory'])}** fresh egg(s) now — gift cancelled (rotten/error can't be gifted).",
                view=None,
            )

        gift_id = uuid.uuid4().hex
        giver_color = None
        if isinstance(interaction.user, discord.Member) and interaction.user.color.value != 0:
            giver_color = interaction.user.color.value

        pending_gifts[gift_id] = {
            "giver_id": giver_id,
            "target_id": target_id,
            "amount": self.amount,
            "created_at": time.time(),
            "giver_color": giver_color,
        }
        await save_duck_state()

        sent_word = "egg" if self.amount == 1 else "eggs"
        await interaction.response.edit_message(
            content=(
                f"🎁 Gift of **{self.amount}** {sent_word} offered to <@{self.target_id}>.\n"
                f"-# Waiting for them to accept. If they decline or don't respond within 48 hours, "
                f"your eggs come back in full."
            ),
            view=None,
        )

        # DM the target with Accept / Decline
        target = interaction.guild.get_member(self.target_id) if interaction.guild else None
        if target is None:
            try:
                target = await interaction.client.fetch_user(self.target_id)
            except Exception:
                target = None

        if target is None:
            return

        color = discord.Color(giver_color) if giver_color else discord.Color.blurple()
        embed = discord.Embed(
            description=f"## 🎁 A gift has arrived!\nFrom {interaction.user.mention}",
            color=color,
        )
        embed.set_footer(text="Accept to open · Decline to return · Expires in 48 hours")
        view = GiftOfferView(gift_id)
        interaction.client.add_view(view)
        try:
            await target.send(embed=embed, view=view)
        except Exception:
            # Can't DM target — refund immediately so eggs aren't stuck
            pending_gifts.pop(gift_id, None)
            add_eggs(giver_id, self.amount, kind="fresh")
            await save_duck_state()
            try:
                await interaction.user.send(
                    f"🎁 Couldn't DM <@{self.target_id}> (they may have DMs closed). "
                    f"Your **{self.amount}** {sent_word} have been returned."
                )
            except Exception:
                pass

    @discord.ui.button(label="❌ Change Mind", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled — no eggs were sent.", view=None)


class KarmaChannelSelectView(discord.ui.View):
    """Pick which text channels count for heart-reaction karma. Selecting
    zero channels means 'allow everywhere' (the default).
    """

    def __init__(self):
        super().__init__(timeout=180)
        self.select = discord.ui.ChannelSelect(
            placeholder="Channels where heart reactions grant karma (none = all channels)",
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=25,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        channels = self.select.values
        guild_id = str(interaction.guild.id)
        duck_config.setdefault(guild_id, {})["karma_reaction_channel_ids"] = [c.id for c in channels]
        await save_duck_state()

        if channels:
            content = "Heart-reaction karma is now limited to: " + ", ".join(c.mention for c in channels)
        else:
            content = "Heart-reaction karma is now allowed in every channel."
        await interaction.response.edit_message(content=content, view=None)


def _blocked_egg_channel_ids(guild_id: str) -> list[int]:
    """Always return int channel IDs (JSON may have left them as ints already)."""
    raw = duck_config.get(guild_id, {}).get("egg_blocked_channel_ids", []) or []
    out = []
    for x in raw:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def _format_blocked_egg_channels(guild: discord.Guild | None, ids: list[int]) -> str:
    if not ids:
        return "None — eggs can drop in every channel."
    if guild is None:
        return ", ".join(f"`{i}`" for i in ids)
    parts = []
    for i in ids:
        ch = guild.get_channel(i)
        parts.append(ch.mention if ch else f"`{i}` (deleted?)")
    return ", ".join(parts)


class EggBlockedChannelSelectView(discord.ui.View):
    """Pick channels where the passive egg drop can never trigger — a
    block-list, not an allow-list. Selecting channels *replaces* the whole
    list. Use **Clear All Blocks** to unblock everything (Discord channel
    selects cannot reliably submit an empty selection).
    """

    def __init__(self, guild: discord.Guild | None = None):
        super().__init__(timeout=180)
        self.select = discord.ui.ChannelSelect(
            placeholder="Select channels to block (replaces the current list)",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=25,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        channels = self.select.values
        guild_id = str(interaction.guild.id)
        # Full replace — not a merge — so re-running with a new set unblocks the old ones
        duck_config.setdefault(guild_id, {})["egg_blocked_channel_ids"] = [c.id for c in channels]
        await save_duck_state()

        content = (
            "**Egg-drop block list updated** (previous blocks cleared).\n"
            "Blocked: " + ", ".join(c.mention for c in channels)
        )
        await interaction.response.edit_message(content=content, view=None)

    @discord.ui.button(label="Clear All Blocks", style=discord.ButtonStyle.danger, emoji="✅")
    async def clear_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild_id = str(interaction.guild.id)
        duck_config.setdefault(guild_id, {})["egg_blocked_channel_ids"] = []
        await save_duck_state()
        await interaction.response.edit_message(
            content="✅ **All egg-drop channel blocks cleared.** Eggs can drop anywhere again.",
            view=None,
        )


class IntroChannelSelectView(discord.ui.View):
    """Pick the single channel where 👋 reactions grant karma."""

    def __init__(self):
        super().__init__(timeout=180)
        self.select = discord.ui.ChannelSelect(
            placeholder="Choose the introduction channel",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        channel = self.select.values[0]
        guild_id = str(interaction.guild.id)
        duck_config.setdefault(guild_id, {})["intro_channel_id"] = channel.id
        await save_duck_state()
        await interaction.response.edit_message(
            content=f"Introduction channel set to {channel.mention}. 👋 reactions there now grant karma.",
            view=None,
        )


class IndexBrowserView(discord.ui.View):
    """Staff /index — unsorted sorting tray + series album + active/inactive filter."""

    def __init__(self):
        super().__init__(timeout=300)
        self.page_key = "unsorted"  # or series key
        self.activity = "all"  # all | active | inactive
        self._rebuild_items()

    def _album_keys(self) -> list[str]:
        return ["unsorted"] + index_series_keys_newest_first()

    def _current_ids(self) -> list:
        if self.page_key == "unsorted":
            in_series = all_series_member_ids()
            ids = [
                d for d in duck_index.keys()
                if d not in in_series and not duck_index[d].get("is_error")
            ]
        else:
            entry = duck_series.get(self.page_key) or {}
            ids = [
                d for d in (entry.get("duck_ids") or [])
                if d in duck_index and not duck_index[d].get("is_error")
            ]
        return index_filter_ids(ids, self.activity)

    def build_embed(self) -> discord.Embed:
        ids = self._current_ids()
        content = format_grouped_row(group_by_rarity(ids)) or "-# No ducks in this view."

        if self.page_key == "unsorted":
            header = "**Sorting tray** — ducks not in any series"
        else:
            entry = duck_series.get(self.page_key) or {}
            header = f"**Series · {entry.get('name') or self.page_key}**"

        act = {"all": "All", "active": "Active only", "inactive": "Inactive only"}[self.activity]
        desc = f"{header}\n-# Filter: {act} · {len(ids)} duck(s)\n\n{content}"
        if len(desc) > 4096:
            desc = desc[:4000] + "\n-# …truncated"

        embed = discord.Embed(description=desc, color=discord.Color.blurple())
        embed.set_footer(text="📖 Index · staff")
        return embed

    def _rebuild_items(self):
        self.clear_items()
        keys = self._album_keys()
        try:
            idx = keys.index(self.page_key)
        except ValueError:
            idx = 0
            self.page_key = "unsorted"

        prev_btn = discord.ui.Button(style=discord.ButtonStyle.primary, emoji="◀", custom_id="idx_prev")
        next_btn = discord.ui.Button(style=discord.ButtonStyle.primary, emoji="▶", custom_id="idx_next")
        prev_btn.disabled = idx <= 0
        next_btn.disabled = idx >= len(keys) - 1
        prev_btn.callback = self.on_prev
        next_btn.callback = self.on_next
        self.add_item(prev_btn)
        self.add_item(next_btn)

        series_keys = index_series_keys_newest_first()[:24]
        s_opts = [
            discord.SelectOption(
                label="Sorting tray (no series)",
                value="unsorted",
                default=(self.page_key == "unsorted"),
            )
        ]
        for key in series_keys:
            entry = duck_series.get(key) or {}
            s_opts.append(discord.SelectOption(
                label=(entry.get("name") or key)[:100],
                value=key,
                default=(self.page_key == key),
            ))
        s_select = discord.ui.Select(placeholder="Series", options=s_opts, custom_id="idx_series")
        s_select.callback = self.on_series
        self.add_item(s_select)

        a_opts = [
            discord.SelectOption(label="All (active + inactive)", value="all", default=(self.activity == "all")),
            discord.SelectOption(label="Active only", value="active", default=(self.activity == "active")),
            discord.SelectOption(label="Inactive only", value="inactive", default=(self.activity == "inactive")),
        ]
        a_select = discord.ui.Select(placeholder="Active / inactive filter", options=a_opts, custom_id="idx_activity")
        a_select.callback = self.on_activity
        self.add_item(a_select)

    async def _edit(self, interaction: discord.Interaction):
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
        except discord.HTTPException:
            return
        self._rebuild_items()
        try:
            await interaction.edit_original_response(embed=self.build_embed(), view=self)
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            print(f"[index] edit failed: {e}")

    async def on_prev(self, interaction: discord.Interaction):
        keys = self._album_keys()
        try:
            idx = keys.index(self.page_key)
        except ValueError:
            idx = 0
        if idx > 0:
            self.page_key = keys[idx - 1]
        await self._edit(interaction)

    async def on_next(self, interaction: discord.Interaction):
        keys = self._album_keys()
        try:
            idx = keys.index(self.page_key)
        except ValueError:
            idx = 0
        if idx < len(keys) - 1:
            self.page_key = keys[idx + 1]
        await self._edit(interaction)

    async def on_series(self, interaction: discord.Interaction):
        self.page_key = interaction.data["values"][0]
        await self._edit(interaction)

    async def on_activity(self, interaction: discord.Interaction):
        self.activity = interaction.data["values"][0]
        await self._edit(interaction)


class RedeemCodeModal(discord.ui.Modal, title="Create Redeem Code"):
    code_input = discord.ui.TextInput(label="Redeem Code", max_length=50)
    expiration_input = discord.ui.TextInput(
        label="Expires In (hours, optional)",
        required=False,
        max_length=10,
        placeholder="Leave blank for no expiration",
    )
    max_uses_input = discord.ui.TextInput(
        label="Max uses (optional)",
        required=False,
        max_length=10,
        placeholder="Leave blank for unlimited uses",
    )
    eggs_input = discord.ui.TextInput(
        label="Egg Amount (optional)", required=False, max_length=10
    )
    ducks_input = discord.ui.TextInput(
        label="Duck Title(s) (optional)",
        required=False,
        style=discord.TextStyle.paragraph,
        placeholder="One per line, or comma-separated",
    )

    async def on_submit(self, interaction: discord.Interaction):
        code_key = str(self.code_input).strip().upper()
        if not code_key:
            return await interaction.response.send_message("❌ Code cannot be empty.", ephemeral=True)

        eggs_raw = str(self.eggs_input).strip()
        eggs_amount = 0
        if eggs_raw:
            try:
                eggs_amount = int(eggs_raw)
                if eggs_amount < 1:
                    raise ValueError
            except ValueError:
                return await interaction.response.send_message(
                    "❌ Egg amount must be a whole number of at least 1.", ephemeral=True
                )

        ducks_raw = str(self.ducks_input).strip()
        duck_ids = []
        if ducks_raw:
            titles = [t.strip() for line in ducks_raw.split("\n") for t in line.split(",")]
            titles = [t for t in titles if t]
            missing = []
            for title in titles:
                duck_id = slugify(title)
                if duck_id not in duck_index:
                    missing.append(title)
                elif duck_id not in duck_ids:
                    duck_ids.append(duck_id)
            if missing:
                return await interaction.response.send_message(
                    "❌ These duck titles weren't found in the index: " + ", ".join(missing),
                    ephemeral=True,
                )

        if eggs_amount < 1 and not duck_ids:
            return await interaction.response.send_message(
                "❌ You must set at least an egg amount or one duck as the reward.", ephemeral=True
            )

        expires_raw = str(self.expiration_input).strip()
        expires_at = None
        if expires_raw:
            try:
                hours = float(expires_raw)
                if hours <= 0:
                    raise ValueError
            except ValueError:
                return await interaction.response.send_message(
                    "❌ Expiration must be a positive number of hours.", ephemeral=True
                )
            expires_at = time.time() + hours * 3600

        max_uses = None
        max_uses_raw = str(self.max_uses_input).strip()
        if max_uses_raw:
            try:
                max_uses = int(max_uses_raw)
                if max_uses < 1:
                    raise ValueError
            except ValueError:
                return await interaction.response.send_message(
                    "❌ Max uses must be a whole number of at least 1, or blank for unlimited.",
                    ephemeral=True,
                )

        redeem_codes[code_key] = {
            "eggs": eggs_amount,
            "duck_ids": duck_ids,
            "expires_at": expires_at,
            "redeemed_by": [],
            "max_uses": max_uses,
        }
        await save_duck_state()

        reward_parts = []
        if eggs_amount:
            reward_parts.append(f"{egg_emoji('fresh')} {eggs_amount} egg(s)")
        if duck_ids:
            names = ", ".join(duck_index[d]["title"] for d in duck_ids)
            reward_parts.append(f"🦆 {names}")

        expiry_text = f"in {expires_raw} hour(s)" if expires_at else "never"
        uses_text = f"**{max_uses}** total" if max_uses is not None else "unlimited"
        await interaction.response.send_message(
            f"✅ Code **{code_key}** created — grants {' + '.join(reward_parts)}.\n"
            f"Expires: {expiry_text} · Uses: {uses_text}\n"
            f"-# Creating a code with the same text again overwrites it, including its redemption history.",
            ephemeral=True,
        )


class RedeemModal(discord.ui.Modal, title="Redeem a Code"):
    code_input = discord.ui.TextInput(label="Enter your code", max_length=50)

    async def on_submit(self, interaction: discord.Interaction):
        code_key = str(self.code_input).strip().upper()
        entry = redeem_codes.get(code_key)

        if not entry:
            return await interaction.response.send_message("❌ That code isn't valid.", ephemeral=True)

        if entry.get("expires_at") and time.time() > entry["expires_at"]:
            return await interaction.response.send_message("❌ That code has expired.", ephemeral=True)

        max_uses = entry.get("max_uses")
        if max_uses is not None and len(entry.get("redeemed_by", [])) >= max_uses:
            return await interaction.response.send_message(
                "❌ That code has reached its maximum number of uses.", ephemeral=True
            )

        discord_id = str(interaction.user.id)
        if discord_id in entry.get("redeemed_by", []):
            return await interaction.response.send_message(
                "❌ You've already redeemed this code.", ephemeral=True
            )

        rec = get_user_record(discord_id)
        gained = []

        if entry["eggs"]:
            add_eggs(discord_id, entry["eggs"], kind="fresh")
            gained.append(f"{egg_emoji('fresh')} {entry['eggs']} egg(s)")

        new_ducks = []
        already_owned = []
        for duck_id in entry["duck_ids"]:
            duck = duck_index.get(duck_id)
            if not duck:
                continue  # duck was removed from the system since the code was made
            if duck_id in rec["collection"]:
                already_owned.append(duck["title"])
            else:
                rec["collection"].append(duck_id)
                new_ducks.append(f"{duck['emoji']} {duck['title']}")

        if new_ducks:
            gained.append("🦆 " + ", ".join(new_ducks))

        entry["redeemed_by"].append(discord_id)
        await save_duck_state()

        if not gained and not already_owned:
            return await interaction.response.send_message(
                "⚠️ This code's reward is no longer available (the duck(s) may have been removed).",
                ephemeral=True,
            )

        lines = ["✅ Code redeemed!"]
        if gained:
            lines.append("You received: " + " + ".join(gained))
        if already_owned:
            lines.append("(Already owned, skipped: " + ", ".join(already_owned) + ")")

        await interaction.response.send_message("\n".join(lines), ephemeral=True)



class CollectionBrowserView(discord.ui.View):
    """/collection V2 — home summary, paged full collection, series, rarities."""

    def __init__(self, target_id: int, target_display_name: str, color: discord.Color):
        super().__init__(timeout=300)
        self.target_id = target_id
        self.target_display_name = target_display_name
        self.color = color
        self.mode = "home"  # home | collection | series
        self.series_key_name: str | None = None
        self.rarity: str | None = None
        self.page = 0
        self._rebuild_items()

    def _rec(self):
        return get_user_record(str(self.target_id))

    def _owned(self):
        return self._rec().get("collection", [])

    def _series_list(self):
        return owned_series_keys(self._owned())

    def _filtered_ids(self):
        return filter_owned_ids(
            self._owned(),
            series_key_name=self.series_key_name if self.mode == "series" else None,
            rarity=self.rarity,
        )

    def _page_count(self, n: int) -> int:
        return max(1, (n + COLLECTION_PAGE_SIZE - 1) // COLLECTION_PAGE_SIZE)

    def build_embed(self) -> discord.Embed:
        owned = self._owned()
        rec = self._rec()
        favs = rec.get("favorites", [])
        if self.mode == "home":
            return build_collection_home_embed(owned, favs, self.target_display_name, self.color)

        ids = self._filtered_ids()
        if self.mode == "series" and self.series_key_name:
            entry = duck_series.get(self.series_key_name) or {}
            sname = entry.get("name") or self.series_key_name
            series_ids = [d for d in (entry.get("duck_ids") or []) if d in duck_index]
            owned_in = len([d for d in series_ids if d in owned])
            header = f"**{sname}**"
            if self.rarity == "error":
                header += " · ERROR"
            elif self.rarity:
                header += f" · {RARITY_DISPLAY.get(self.rarity, self.rarity)}"
            footer = f"🎒 {self.target_display_name} · {sname} {owned_in}/{len(series_ids)}"
        else:
            header = None
            if self.rarity == "error":
                header = "**ERROR**"
            elif self.rarity:
                header = f"**{RARITY_DISPLAY.get(self.rarity, self.rarity)}**"
            footer = f"🎒 {self.target_display_name}'s Collection - {len(owned)}/{len(duck_index)} indexed"

        return build_collection_page_embed(
            ids,
            page=self.page,
            display_name=self.target_display_name,
            color=self.color,
            header=header,
            footer=footer,
        )

    def _rebuild_items(self):
        self.clear_items()

        home_btn = discord.ui.Button(style=discord.ButtonStyle.success, emoji="🏠", custom_id="col_home")
        prev_btn = discord.ui.Button(style=discord.ButtonStyle.primary, emoji="◀", custom_id="col_prev")
        next_btn = discord.ui.Button(style=discord.ButtonStyle.primary, emoji="▶", custom_id="col_next")

        # Enable/disable arrows
        if self.mode == "home":
            prev_btn.disabled = True
            next_btn.disabled = len(self._owned()) == 0
        elif self.mode == "collection":
            ids = self._filtered_ids()
            pages = self._page_count(len(ids))
            prev_btn.disabled = self.page <= 0
            next_btn.disabled = self.page >= pages - 1
        else:  # series
            ids = self._filtered_ids()
            pages = self._page_count(len(ids))
            series_keys = self._series_list()
            idx = series_keys.index(self.series_key_name) if self.series_key_name in series_keys else 0
            prev_btn.disabled = self.page <= 0 and idx <= 0
            next_btn.disabled = self.page >= pages - 1 and idx >= len(series_keys) - 1

        home_btn.callback = self.on_home
        prev_btn.callback = self.on_prev
        next_btn.callback = self.on_next
        self.add_item(home_btn)
        self.add_item(prev_btn)
        self.add_item(next_btn)

        # Series select — only series with owned ducks, newest first (max 25)
        series_keys = self._series_list()[:25]
        if series_keys:
            s_opts = []
            for key in series_keys:
                entry = duck_series.get(key) or {}
                label = (entry.get("name") or key)[:100]
                s_opts.append(discord.SelectOption(
                    label=label,
                    value=f"series:{key}",
                    default=(self.mode == "series" and self.series_key_name == key),
                ))
            s_select = discord.ui.Select(placeholder="Series", options=s_opts, custom_id="col_series")
            s_select.callback = self.on_series
            self.add_item(s_select)

        # Rarities — hidden on home
        if self.mode != "home":
            r_opts = [
                discord.SelectOption(
                    label="All rarities",
                    value="rarity:_all",
                    default=(self.rarity is None),
                )
            ]
            for r in RARITY_ORDER:
                # No component emojis — Discord rejects some unicode (e.g. ⭕️)
                # on select options and fails the whole interaction edit.
                r_opts.append(discord.SelectOption(
                    label=RARITY_DISPLAY[r],
                    value=f"rarity:{r}",
                    default=(self.rarity == r),
                ))
            owned = self._owned()
            if any(duck_index.get(d, {}).get("is_error") for d in owned):
                r_opts.append(discord.SelectOption(
                    label="ERROR",
                    value="rarity:error",
                    default=(self.rarity == "error"),
                ))
            r_select = discord.ui.Select(placeholder="Rarities", options=r_opts, custom_id="col_rarity")
            r_select.callback = self.on_rarity
            self.add_item(r_select)

    async def _edit(self, interaction: discord.Interaction):
        """Defer first so slow embed/view rebuilds don't hit Unknown Interaction."""
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
        except discord.HTTPException:
            return

        self._rebuild_items()
        embed = self.build_embed()
        # Embed hard limit 4096 — trim rather than fail the whole click
        if embed.description and len(embed.description) > 4096:
            embed.description = embed.description[:4000] + "\n-# …truncated"

        try:
            await interaction.edit_original_response(embed=embed, view=self)
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            print(f"[collection] edit failed: {e}")

    async def on_home(self, interaction: discord.Interaction):
        self.mode = "home"
        self.series_key_name = None
        self.rarity = None
        self.page = 0
        await self._edit(interaction)

    async def on_prev(self, interaction: discord.Interaction):
        if self.mode == "home":
            try:
                await interaction.response.defer()
            except discord.HTTPException:
                pass
            return
        if self.mode == "collection":
            if self.page > 0:
                self.page -= 1
            await self._edit(interaction)
            return
        # series: prev page, or previous series
        if self.page > 0:
            self.page -= 1
        else:
            keys = self._series_list()
            if self.series_key_name in keys:
                idx = keys.index(self.series_key_name)
                if idx > 0:
                    self.series_key_name = keys[idx - 1]
                    n = len(self._filtered_ids())
                    self.page = max(0, self._page_count(n) - 1)
        await self._edit(interaction)

    async def on_next(self, interaction: discord.Interaction):
        if self.mode == "home":
            self.mode = "collection"
            self.series_key_name = None
            self.rarity = None
            self.page = 0
            await self._edit(interaction)
            return
        if self.mode == "collection":
            ids = self._filtered_ids()
            pages = self._page_count(len(ids))
            if self.page < pages - 1:
                self.page += 1
            await self._edit(interaction)
            return
        # series
        ids = self._filtered_ids()
        pages = self._page_count(len(ids))
        if self.page < pages - 1:
            self.page += 1
        else:
            keys = self._series_list()
            if self.series_key_name in keys:
                idx = keys.index(self.series_key_name)
                if idx < len(keys) - 1:
                    self.series_key_name = keys[idx + 1]
                    self.page = 0
        await self._edit(interaction)

    async def on_series(self, interaction: discord.Interaction):
        val = interaction.data["values"][0]
        key = val.split(":", 1)[1]
        self.mode = "series"
        self.series_key_name = key
        self.page = 0
        await self._edit(interaction)

    async def on_rarity(self, interaction: discord.Interaction):
        val = interaction.data["values"][0]
        choice = val.split(":", 1)[1]
        self.rarity = None if choice == "_all" else choice
        self.page = 0
        if self.mode == "home":
            self.mode = "collection"
        await self._edit(interaction)



def format_role_reward_line(guild: discord.Guild | None, role_id: str, reward: dict) -> str:
    """One embed line: role mention + eggs and/or duck."""
    role = guild.get_role(int(role_id)) if guild else None
    role_bit = role.mention if role else f"`role {role_id}`"
    parts = []
    eggs = int(reward.get("eggs") or 0)
    duck_id = reward.get("duck_id")
    if eggs > 0:
        parts.append(f"{egg_emoji('fresh')} **{eggs}** egg{'s' if eggs != 1 else ''}")
    if duck_id and duck_id in duck_index:
        d = duck_index[duck_id]
        parts.append(f"{d['emoji']} **{d['title']}**")
    elif duck_id:
        parts.append(f"🦆 `{duck_id}` (missing from index)")
    return f"{role_bit} — " + (" + ".join(parts) if parts else "*(empty)*")


def parse_level_from_role_name(name: str) -> int | None:
    """First integer in a role name (e.g. 'Level 12' → 12). Used for cumulative backfill."""
    if not name:
        return None
    m = re.search(r"\d+", name)
    return int(m.group()) if m else None


def grant_role_reward_to_user(discord_id: str, role_id_str: str, reward: dict) -> list[str]:
    """Apply one role reward if not already claimed. Returns human-readable grant lines."""
    rec = get_user_record(discord_id)
    claimed = rec.setdefault("role_rewards_claimed", [])
    if role_id_str in claimed:
        return []

    got = []
    eggs = int(reward.get("eggs") or 0)
    duck_id = reward.get("duck_id")

    if eggs > 0:
        add_eggs(discord_id, eggs, kind="fresh")
        got.append(f"{egg_emoji('fresh')} **{eggs}** egg{'s' if eggs != 1 else ''}")

    if duck_id and duck_id in duck_index:
        duck = duck_index[duck_id]
        if duck_id not in rec["collection"]:
            rec["collection"].append(duck_id)
            got.append(f"{duck['emoji']} **{duck['title']}**")
        else:
            got.append(f"{duck['emoji']} **{duck['title']}** (already owned)")

    claimed.append(role_id_str)
    return got


def member_qualifies_for_role_reward(
    member: discord.Member,
    role_id_str: str,
    reward_role: discord.Role | None,
) -> bool:
    """True if they currently have the role, OR their highest numbered role
    is >= this reward role's number (covers level bots that only keep the top tier).
    """
    if any(str(r.id) == role_id_str for r in member.roles):
        return True

    tier = parse_level_from_role_name(reward_role.name) if reward_role else None
    if tier is None:
        return False

    member_levels = [parse_level_from_role_name(r.name) for r in member.roles]
    member_levels = [n for n in member_levels if n is not None]
    if not member_levels:
        return False
    return max(member_levels) >= tier


def build_role_rewards_embed(guild: discord.Guild | None) -> discord.Embed:
    guild_id = str(guild.id) if guild else ""
    cfg = duck_config.get(guild_id, {})
    rewards = cfg.get("role_rewards", {})
    lines = []

    crown_id = cfg.get("crown_role_id")
    if crown_id and guild:
        crown_role = guild.get_role(int(crown_id))
        crown_bit = crown_role.mention if crown_role else f"`role {crown_id}`"
        lines.append(
            f"👑 **Crown** {crown_bit} — 🥚 **{CROWN_ROLE_EGGS}** eggs daily at 00:01 Eastern "
            f"(whoever holds the role)"
        )
    elif crown_id:
        lines.append(f"👑 **Crown** `{crown_id}` — 🥚 **{CROWN_ROLE_EGGS}** eggs / day @ 00:01 Eastern")

    if rewards:
        lines.extend(format_role_reward_line(guild, rid, rew) for rid, rew in rewards.items())

    if not lines:
        desc = (
            "No role rewards configured yet.\n"
            "Use **Add Reward** for one-time grants, or **Crown Role** for a daily 5-egg holder payout."
        )
    else:
        desc = "\n".join(lines)

    embed = discord.Embed(
        title="🎖️ Role Rewards",
        description=desc,
        color=discord.Color.gold(),
    )
    embed.set_footer(
        text="One-time rewards: kept if role removed · Crown: paid daily to current holders @ 00:01 Eastern"
    )
    return embed


class RoleRewardDetailsModal(discord.ui.Modal, title="Role Reward Details"):
    """Eggs and/or duck title — at least one required. Role already chosen."""

    def __init__(self, role_id: int, role_name: str):
        super().__init__()
        self.role_id = role_id
        self.role_name = role_name
        self.eggs_input = discord.ui.TextInput(
            label="Egg amount (optional)",
            required=False,
            max_length=10,
            placeholder="e.g. 5 — leave blank for none",
        )
        self.duck_input = discord.ui.TextInput(
            label="Duck title (optional)",
            required=False,
            max_length=100,
            placeholder="Exact title from the index",
        )
        self.add_item(self.eggs_input)
        self.add_item(self.duck_input)

    async def on_submit(self, interaction: discord.Interaction):
        eggs = 0
        eggs_raw = str(self.eggs_input).strip()
        if eggs_raw:
            try:
                eggs = int(eggs_raw)
                if eggs < 1:
                    raise ValueError
            except ValueError:
                return await interaction.response.send_message(
                    "❌ Egg amount must be a whole number of at least 1, or blank.",
                    ephemeral=True,
                )

        duck_id = None
        duck_raw = str(self.duck_input).strip()
        if duck_raw:
            duck_id = slugify(duck_raw)
            if duck_id not in duck_index:
                return await interaction.response.send_message(
                    f"❌ No duck found matching **{duck_raw}**.",
                    ephemeral=True,
                )

        if eggs < 1 and not duck_id:
            return await interaction.response.send_message(
                "❌ Set at least an egg amount or a duck title.",
                ephemeral=True,
            )

        guild_id = str(interaction.guild.id)
        cfg = duck_config.setdefault(guild_id, {})
        rewards = cfg.setdefault("role_rewards", {})
        rewards[str(self.role_id)] = {"eggs": eggs, "duck_id": duck_id}
        await save_duck_state()

        embed = build_role_rewards_embed(interaction.guild)
        await interaction.response.send_message(
            content=f"✅ Reward saved for **{self.role_name}**.",
            embed=embed,
            view=RoleRewardsAdminView(),
            ephemeral=True,
        )


class RoleRewardAddRoleView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.select = discord.ui.RoleSelect(
            placeholder="Choose a role to reward",
            min_values=1,
            max_values=1,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        role = self.select.values[0]
        await interaction.response.send_modal(RoleRewardDetailsModal(role.id, role.name))


class RoleRewardRemoveView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=180)
        rewards = duck_config.get(str(guild.id), {}).get("role_rewards", {})
        options = []
        for role_id in list(rewards.keys())[:25]:
            role = guild.get_role(int(role_id))
            label = role.name if role else f"Unknown ({role_id})"
            options.append(discord.SelectOption(label=label[:100], value=role_id))
        if not options:
            options.append(discord.SelectOption(label="(none configured)", value="_none"))
        select = discord.ui.Select(placeholder="Role reward to remove", options=options)
        select.callback = self.on_select
        self.add_item(select)

    async def on_select(self, interaction: discord.Interaction):
        choice = interaction.data["values"][0]
        if choice == "_none":
            return await interaction.response.edit_message(
                content="Nothing to remove.", embed=None, view=None
            )
        guild_id = str(interaction.guild.id)
        rewards = duck_config.get(guild_id, {}).get("role_rewards", {})
        removed = rewards.pop(choice, None)
        if removed is not None:
            await save_duck_state()
        embed = build_role_rewards_embed(interaction.guild)
        await interaction.response.edit_message(
            content="🗑️ Role reward removed." if removed else "That reward was already gone.",
            embed=embed,
            view=RoleRewardsAdminView(),
        )


class RoleRewardBackfillConfirmView(discord.ui.View):
    """One-shot scan: grant any configured role rewards members already qualify for."""

    def __init__(self, owner_id: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Run Backfill", style=discord.ButtonStyle.danger, emoji="📦")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            return await interaction.followup.send("No guild.", ephemeral=True)

        guild_id = str(guild.id)
        rewards_map = duck_config.get(guild_id, {}).get("role_rewards", {})
        if not rewards_map:
            return await interaction.followup.send("No role rewards configured.", ephemeral=True)

        # Prefer an accurate member list when the guild is available
        try:
            if not guild.chunked:
                await guild.chunk()
        except Exception:
            pass

        members_hit = 0
        grants = 0
        for member in guild.members:
            if member.bot:
                continue
            member_grants = 0
            for role_id_str, reward in rewards_map.items():
                reward_role = guild.get_role(int(role_id_str))
                if not member_qualifies_for_role_reward(member, role_id_str, reward_role):
                    continue
                got = grant_role_reward_to_user(str(member.id), role_id_str, reward)
                if got:
                    member_grants += 1
                    grants += 1
            if member_grants:
                members_hit += 1

        if grants:
            await save_duck_state()

        await interaction.followup.send(
            f"📦 Backfill complete.\n"
            f"• **{members_hit}** member(s) received something\n"
            f"• **{grants}** individual role reward(s) granted\n"
            f"-# Uses current roles **or** highest level number in their roles vs each reward tier. "
            f"Already-claimed rewards are skipped.",
            ephemeral=True,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Backfill cancelled.", view=None)


class RoleRewardsAdminView(discord.ui.View):
    """Staff menu for role → eggs/duck rewards (mirrors /error style)."""

    def __init__(self):
        super().__init__(timeout=300)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Nothing to see here.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add Reward", style=discord.ButtonStyle.success, emoji="➕")
    async def add_reward(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Pick the role that should grant a reward when someone receives it:",
            view=RoleRewardAddRoleView(),
            ephemeral=True,
        )

    @discord.ui.button(label="Remove Reward", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def remove_reward(self, interaction: discord.Interaction, button: discord.ui.Button):
        rewards = duck_config.get(str(interaction.guild.id), {}).get("role_rewards", {})
        if not rewards:
            return await interaction.response.send_message(
                "No role rewards to remove.", ephemeral=True
            )
        await interaction.response.send_message(
            "Pick a role reward to remove:",
            view=RoleRewardRemoveView(interaction.guild),
            ephemeral=True,
        )

    @discord.ui.button(label="Backfill Missing", style=discord.ButtonStyle.primary, emoji="📦")
    async def backfill(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "**Backfill role rewards** for everyone who already qualifies.\n\n"
            "A member qualifies if they **have the role**, or if the **highest number** "
            "in any of their role names is ≥ that reward role’s number "
            "(so level bots that only keep the top role still get lower tiers).\n\n"
            "Already claimed rewards are never given twice. This can take a moment on large servers.",
            view=RoleRewardBackfillConfirmView(interaction.user.id),
            ephemeral=True,
        )

    @discord.ui.button(label="Crown Role", style=discord.ButtonStyle.secondary, emoji="👑")
    async def crown_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            f"Pick the **crown role**. Whoever holds it at **00:01 Eastern** each day gets "
            f"**{CROWN_ROLE_EGGS}** eggs (including back-to-back winners).\n"
            f"-# Same role again overwrites the previous crown setting.",
            view=CrownRoleSelectView(),
            ephemeral=True,
        )


class CrownRoleSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.select = discord.ui.RoleSelect(
            placeholder="Choose the daily crown role",
            min_values=1,
            max_values=1,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        role = self.select.values[0]
        guild_id = str(interaction.guild.id)
        cfg = duck_config.setdefault(guild_id, {})
        cfg["crown_role_id"] = role.id
        await save_duck_state()
        embed = build_role_rewards_embed(interaction.guild)
        await interaction.response.edit_message(
            content=(
                f"👑 Crown role set to {role.mention}.\n"
                f"Each day at **00:01 Eastern**, everyone with this role receives "
                f"**{CROWN_ROLE_EGGS}** eggs."
            ),
            embed=embed,
            view=None,
        )


class ChannelSetterView(discord.ui.View):
    """One menu for egg counter, karma, intro, and air-drop channels + air-drop toggle."""

    def __init__(self, guild: discord.Guild | None = None):
        super().__init__(timeout=300)
        self.guild = guild
        options = [
            discord.SelectOption(label="Egg Counter Channel", value="counter", emoji="🔢"),
            discord.SelectOption(label="Karma Reaction Channels", value="karma", emoji="😇"),
            discord.SelectOption(label="Introduction Channel", value="intro", emoji="👋"),
            discord.SelectOption(label="Air Drop Channel", value="air_drop", emoji="🪂"),
        ]
        select = discord.ui.Select(placeholder="Choose which channel to set", options=options)
        select.callback = self.on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Nothing to see here.", ephemeral=True)
            return False
        return True

    async def on_select(self, interaction: discord.Interaction):
        choice = interaction.data["values"][0]
        if choice == "counter":
            await interaction.response.send_message(
                "Pick the voice channel to use as the live egg counter:",
                view=EggChannelSelectView(),
                ephemeral=True,
            )
        elif choice == "karma":
            await interaction.response.send_message(
                "Pick which channels count for heart-reaction karma:",
                view=KarmaChannelSelectView(),
                ephemeral=True,
            )
        elif choice == "intro":
            await interaction.response.send_message(
                "Pick the introduction channel for 👋 karma:",
                view=IntroChannelSelectView(),
                ephemeral=True,
            )
        elif choice == "air_drop":
            await interaction.response.send_message(
                "Pick the text channel for **air drops** (random parachute egg challenges):",
                view=AirDropChannelSelectView(),
                ephemeral=True,
            )


class AirDropChannelSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.select = discord.ui.ChannelSelect(
            placeholder="Choose the air drop channel",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )
        self.select.callback = self.on_select
        self.add_item(self.select)

    async def on_select(self, interaction: discord.Interaction):
        channel = self.select.values[0]
        guild_id = str(interaction.guild.id)
        cfg = duck_config.setdefault(guild_id, {})
        cfg["air_drop_channel_id"] = channel.id
        cfg.setdefault("air_drops_enabled", True)
        state = get_air_drop_state(guild_id)
        if not state.get("next_drop_at") and not state.get("active"):
            schedule_next_air_drop(guild_id)
        await save_duck_state()
        await interaction.response.edit_message(
            content=(
                f"🪂 Air drop channel set to {channel.mention}.\n"
                f"Timing scales with chat heat (quiet **1–3h**, warm **30m–1h**, hot **10–30m**). "
                f"Unclaimed drops expire after **30 minutes**.\n"
                f"-# Use **/editor → Toggles** to pause air drops."
            ),
            view=None,
        )


class EditorView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        options = [
            discord.SelectOption(label="Add Duck", value="add", emoji="➕"),
            discord.SelectOption(label="Edit Duck Emoji", value="edit", emoji="✏️"),
            discord.SelectOption(label="Remove Duck", value="remove", emoji="🗑️"),
            discord.SelectOption(label="Toggle Duck Activation", value="toggle_active", emoji="🔁"),
            discord.SelectOption(label="Manage Series", value="series", emoji="📚"),
            discord.SelectOption(label="Clear Pool", value="clear_pool", emoji="🧹"),
            discord.SelectOption(label="Toggles", value="toggles", emoji="🎛️"),
            discord.SelectOption(label="Egg Emojis", value="egg_emojis", emoji="🎨"),
            discord.SelectOption(label="Toggle Duck Giving", value="toggle_give", emoji="🎁"),
            discord.SelectOption(label="Channel Setter", value="channels", emoji="📡"),
            discord.SelectOption(label="Block Egg-Drop Channels", value="egg_blocked_channels", emoji="🚫"),
            discord.SelectOption(label="Create Redeem Code", value="redeem_code", emoji="🎟️"),
            discord.SelectOption(label="Set Nest Prize Duck", value="nest_prize_duck", emoji="🎁"),
            discord.SelectOption(label="Role Rewards", value="role_rewards", emoji="🎖️"),
        ]
        select = discord.ui.Select(placeholder="Choose an action", options=options)
        select.callback = self.on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "You do not have permission to use this.", ephemeral=True
            )
            return False
        return True

    async def on_select(self, interaction: discord.Interaction):
        choice = interaction.data["values"][0]
        try:
            if choice == "add":
                await interaction.response.send_modal(DuckAddModal())
            elif choice == "edit":
                await interaction.response.send_modal(DuckEditModal())
            elif choice == "remove":
                await interaction.response.send_modal(DuckRemoveModal())
            elif choice == "toggle_active":
                await interaction.response.send_modal(DuckToggleActiveModal())
            elif choice == "series":
                await interaction.response.send_message(
                    "**📚 Series**\n"
                    "• **Manage ducks** — add/remove ducks in a series\n"
                    "• **Hide** — toggle whether a series shows in `/archive`",
                    view=SeriesHubView(),
                    ephemeral=True,
                )
            elif choice == "clear_pool":
                await interaction.response.send_message(
                    "Deactivate every currently active duck? They stay in the index, just leave the earnable pool.",
                    view=ConfirmClearPoolView(interaction.user.id),
                    ephemeral=True,
                )
            elif choice == "toggles":
                gid = str(interaction.guild.id)
                await interaction.response.send_message(
                    embed=build_system_toggles_embed(gid),
                    view=SystemTogglesView(gid),
                    ephemeral=True,
                )
            elif choice == "egg_emojis":
                await interaction.response.send_modal(EggEmojiModal())
            elif choice == "toggle_give":
                guild_id = str(interaction.guild.id)
                on = duck_config.get(guild_id, {}).get("duck_giving_enabled", False)
                await interaction.response.send_message(
                    f"**Duck giving** is currently **{'ON' if on else 'OFF'}**.\n"
                    "When on, `/gift` can send **ducks** (odds follow today's weather fortune; "
                    "fail = runs away). Eggs always work via `/gift`.\n"
                "Cannot gift a duck the target already owns.",
                view=DuckGivingToggleView(),
                ephemeral=True,
            )
            elif choice == "channels":
                guild_id = str(interaction.guild.id)
                cfg = duck_config.get(guild_id, {})
                air_on = cfg.get("air_drops_enabled", True)
                air_ch = cfg.get("air_drop_channel_id")
                air_line = f"Air drops: **{'ON' if air_on else 'OFF'}**"
                if air_ch:
                    air_line += f" in <#{air_ch}>"
                await interaction.response.send_message(
                    f"**📡 Channel Setter**\n{air_line}\n"
                    "Pick what to configure.\n"
                    "-# On/off for air drops is under **Toggles**.",
                    view=ChannelSetterView(interaction.guild),
                    ephemeral=True,
                )
            elif choice == "egg_blocked_channels":
                guild_id = str(interaction.guild.id)
                current = _blocked_egg_channel_ids(guild_id)
                current_txt = _format_blocked_egg_channels(interaction.guild, current)
                await interaction.response.send_message(
                    "**Block egg-drop channels**\n"
                    f"Currently blocked: {current_txt}\n\n"
                    "• Use the menu to set a **new** block list (replaces the old one).\n"
                    "• Use **Clear All Blocks** to unblock every channel.\n"
                    "-# Does not affect karma reactions in those channels.",
                    view=EggBlockedChannelSelectView(interaction.guild),
                    ephemeral=True,
                )
            elif choice == "redeem_code":
                await interaction.response.send_modal(RedeemCodeModal())
            elif choice == "nest_prize_duck":
                await interaction.response.send_modal(NestPrizeDuckModal())
            elif choice == "role_rewards":
                embed = build_role_rewards_embed(interaction.guild)
                await interaction.response.send_message(
                    embed=embed, view=RoleRewardsAdminView(), ephemeral=True
                )
        except (discord.NotFound, discord.HTTPException) as e:
            # Interaction expired before we could ack (bot under load) — don't crash the log
            print(f"[duck_system] editor select expired: {e}")


class FavEditModal(discord.ui.Modal, title="Edit Favorites"):
    """Toggle and reorder favorites. Typed order becomes the display order."""

    duck_titles = discord.ui.TextInput(
        label="Duck Title(s)",
        style=discord.TextStyle.paragraph,
        required=True,
        placeholder="One per line or comma-separated\nType a favorite again to remove it\nOrder typed = display order",
        max_length=2000,
    )

    def __init__(self, user_id: int):
        super().__init__()
        self.user_id = user_id

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.duck_titles)
        titles = [t.strip() for line in raw.split("\n") for t in line.split(",")]
        titles = [t for t in titles if t]
        if not titles:
            return await interaction.response.send_message(
                "Type at least one duck title.", ephemeral=True
            )

        rec = get_user_record(str(self.user_id))
        owned = set(rec.get("collection") or [])
        favorites = list(rec.get("favorites") or [])
        added, removed, missing, capped = [], [], [], []
        for title in titles:
            duck_id = slugify(title)
            if duck_id not in owned or duck_id not in duck_index:
                missing.append(title)
                continue
            duck = duck_index[duck_id]
            label = f"{duck['emoji']} {duck['title']}"
            if duck_id in favorites:
                favorites.remove(duck_id)
                removed.append(label)
            else:
                if len(favorites) >= MAX_FAVORITES:
                    capped.append(label)
                    continue
                favorites.append(duck_id)
                added.append(label)

        # Typed order first (only ones still favorited), then unmentioned leftovers
        still = set(favorites)
        ordered: list[str] = []
        seen: set[str] = set()
        for title in titles:
            duck_id = slugify(title)
            if duck_id in still and duck_id not in seen:
                ordered.append(duck_id)
                seen.add(duck_id)
        for duck_id in favorites:
            if duck_id not in seen:
                ordered.append(duck_id)
                seen.add(duck_id)
        rec["favorites"] = ordered
        await save_duck_state()

        lines = []
        if added:
            lines.append("✅ Added: " + ", ".join(added))
        if removed:
            lines.append("💔 Removed: " + ", ".join(removed))
        if capped:
            lines.append(f"⚠️ Cap ({MAX_FAVORITES}): " + ", ".join(capped))
        if missing:
            lines.append("⚠️ Not owned: " + ", ".join(missing))
        color = (
            interaction.user.color
            if isinstance(interaction.user, discord.Member) and interaction.user.color.value
            else discord.Color.blurple()
        )
        await interaction.response.edit_message(
            embed=build_fav_embed(str(self.user_id), interaction.user.display_name, color),
            view=FavMenuView(self.user_id),
        )
        await interaction.followup.send("\n".join(lines) or "Nothing changed.", ephemeral=True)


def build_fav_embed(discord_id: str, display_name: str, color: discord.Color) -> discord.Embed:
    rec = get_user_record(discord_id)
    owned = rec.get("collection") or []
    favs = [d for d in (rec.get("favorites") or []) if d in owned and d in duck_index][:MAX_FAVORITES]
    parts = [f"**Favorite ({len(favs)}/{MAX_FAVORITES})**"]
    if favs:
        parts.append(format_flat_row(favs))
    else:
        parts.append("-# No favorites yet")
    parts.append("")
    parts.append("-# **Edit** to add, remove, or reorder · **Clear** wipes all")
    emb = discord.Embed(description="\n".join(parts), color=color)
    emb.set_footer(text=display_name)
    return emb


class FavMenuView(discord.ui.View):
    """Favorites menu under /fav — edit order/toggles, or clear all."""

    def __init__(self, owner_id: int):
        super().__init__(timeout=180)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This menu is only for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary, emoji="✏️")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(FavEditModal(self.owner_id))

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger, emoji="🧹")
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        rec = get_user_record(str(self.owner_id))
        rec["favorites"] = []
        await save_duck_state()
        color = (
            interaction.user.color
            if isinstance(interaction.user, discord.Member) and interaction.user.color.value
            else discord.Color.blurple()
        )
        await interaction.response.edit_message(
            embed=build_fav_embed(str(self.owner_id), interaction.user.display_name, color),
            view=self,
        )
        await interaction.followup.send("🧹 Cleared all favorites.", ephemeral=True)


###############################################
#                   COG                      #
###############################################

class DuckCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        global _pool, _bot
        _pool = self.bot.db_pool
        _bot = self.bot
        await load_duck_state()
        self.check_expired_limited.start()
        self.update_egg_counter_channels.start()
        self.nest_reset_loop.start()
        self.expire_pending_gifts_loop.start()
        self.crown_role_payout_loop.start()
        self.air_drop_loop.start()
        self.yearbook_week_loop.start()
        self.full_moon_purge_loop.start()
        self.pond_status_loop.start()

        # Re-register persistent gift offer buttons after restart
        for gift_id in list(pending_gifts.keys()):
            self.bot.add_view(GiftOfferView(gift_id))

        # Prime the invite-use snapshot BEFORE any joins happen — without
        # this, the first join after every restart would look like it used
        # every invite at once (old count defaults to 0).
        for guild in self.bot.guilds:
            try:
                invites = await guild.invites()
                invite_cache[guild.id] = {inv.code: inv.uses for inv in invites}
            except Exception as e:
                print(f"[duck_system] initial invite cache failed for {guild.name}: {e}")

    async def cog_unload(self):
        self.check_expired_limited.cancel()
        self.update_egg_counter_channels.cancel()
        self.nest_reset_loop.cancel()
        self.expire_pending_gifts_loop.cancel()
        self.crown_role_payout_loop.cancel()
        self.yearbook_week_loop.cancel()
        self.air_drop_loop.cancel()
        self.full_moon_purge_loop.cancel()
        self.pond_status_loop.cancel()

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        orig = getattr(error, "original", error)
        # Interaction timed out (>~3s) or was already acknowledged — nothing useful to send
        if isinstance(orig, discord.NotFound):
            return
        if isinstance(error, app_commands.MissingPermissions):
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "You do not have permission to use this command.", ephemeral=True
                    )
            except discord.HTTPException:
                pass
            return
        print(f"[duck_system] command error: {error}")
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Something went wrong running that command.", ephemeral=True
                )
        except discord.HTTPException:
            pass

    # ---------- daily egg, GM karma, welcome karma, invite karma, passive drop ----------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return

        discord_id = str(message.author.id)
        guild_id = str(message.guild.id)
        content = message.content or ""
        rec = get_user_record(discord_id)
        today_str = time.strftime("%Y-%m-%d", time.gmtime())
        state_changed = False

        # --- Advent: 12 days before Christmas — first message that Eastern day = 1 frozen egg ---
        # No catch-up. Counts as an egg found on /snowstorm if they are already on a team.
        if is_advent_frozen_day():
            advent_today = _eastern_today_str()
            if rec.get("advent_frozen_date") != advent_today:
                rec["advent_frozen_date"] = advent_today
                add_eggs(discord_id, 1, kind="frozen", skip_status_mods=True)
                p = winter_player(discord_id)
                if p is not None:
                    p["gifts"] = int(p.get("gifts") or 0) + 1
                state_changed = True
                try:
                    await message.author.send(
                        f"{egg_emoji('frozen')} Advent egg! **+1** frozen egg for chatting today.\n"
                        f"-# Miss a day and it's gone."
                    )
                except Exception:
                    pass

        # --- Daily egg: silent, first message after the 00:00 UTC reset ---
        if rec.get("last_daily_egg_date") != today_str:
            rec["last_daily_egg_date"] = today_str
            add_eggs(discord_id, 1, kind="fresh")
            state_changed = True

        # --- GM karma: once per day, "GM"/"good morning" anywhere in the message ---
        if rec.get("last_gm_date") != today_str and GM_PATTERN.search(content):
            rec["last_gm_date"] = today_str
            award_karma(discord_id, 1)
            state_changed = True

        # --- Welcome karma: saying 'welcome' anywhere, within 30 min of a pending join ---
        # No @mention required — just the word. Every distinct person who
        # says it gets their own point (capped per-person-per-join, so the
        # same person can't farm it by repeating "welcome"). If several
        # joins are pending, the oldest one this author hasn't already
        # welcomed gets credited.
        if WELCOME_PATTERN.search(content):
            now = time.time()
            candidate_id = None
            for member_id, info in recent_joins.items():
                if message.author.id in info["welcomed_by"]:
                    continue
                if member_id == message.author.id:
                    continue
                if now - info["joined_at"] > WELCOME_WINDOW_SECONDS:
                    continue
                if candidate_id is None or info["joined_at"] < recent_joins[candidate_id]["joined_at"]:
                    candidate_id = member_id
            if candidate_id is not None:
                recent_joins[candidate_id]["welcomed_by"].add(message.author.id)
                award_karma(discord_id, 1)
                state_changed = True

        # --- Invite karma: this is the new member's first message since joining ---
        pending_inviter = pending_invite_karma.pop(discord_id, None)
        if pending_inviter:
            award_karma(pending_inviter, 1)
            state_changed = True

        # --- Reply karma: 1 per reply to another human, max 5/day (UTC) ---
        if message.reference and message.reference.message_id and not message.author.bot:
            try:
                ref = message.reference.resolved
                if ref is None:
                    ref = await message.channel.fetch_message(message.reference.message_id)
                if (
                    ref
                    and getattr(ref, "author", None)
                    and not ref.author.bot
                    and ref.author.id != message.author.id
                ):
                    today = time.strftime("%Y-%m-%d", time.gmtime())
                    if rec.get("reply_karma_date") != today:
                        rec["reply_karma_date"] = today
                        rec["reply_karma_count"] = 0
                    if int(rec.get("reply_karma_count") or 0) < 5:
                        rec["reply_karma_count"] = int(rec.get("reply_karma_count") or 0) + 1
                        award_karma(discord_id, 1)
                        state_changed = True
                    # Blessed: 25% chance to grant 1–3 eggs to the person you replied to
                    if is_pond_perk("blessed", discord_id):
                        given = int(pond_status_state.get("blessed_eggs_given") or 0)
                        if given < BLESSED_HOUR_CAP and random.random() < 0.25:
                            n = random.randint(1, 3)
                            n = min(n, BLESSED_HOUR_CAP - given)
                            if n > 0:
                                add_eggs(str(ref.author.id), n, kind="fresh")
                                pond_status_state["blessed_eggs_given"] = given + n
                                state_changed = True
            except Exception:
                pass

        # --- Mirror: next chatter after Mirror holder may receive mirrored eggs ---
        pending = pond_status_state.get("mirror_pending")
        if pending and isinstance(pending, dict):
            from_id = str(pending.get("from_id") or "")
            amt = int(pending.get("amount") or 0)
            if from_id and amt > 0 and discord_id != from_id:
                pond_status_state["mirror_pending"] = None
                add_eggs(discord_id, amt, kind="fresh", skip_status_mods=True)
                state_changed = True

        if state_changed:
            await save_duck_state()


        # Shared anti-spam gate for passive drops + air-drop challenge progress
        qualifies = message_qualifies_for_egg_drop(message)

        # Track air-drop channel activity + heat (qualifying messages only)
        air_ch = duck_config.get(guild_id, {}).get("air_drop_channel_id")
        if air_ch and message.channel.id == int(air_ch):
            st = get_air_drop_state(guild_id)
            now_act = time.time()
            prev = st.get("last_activity_at")
            st["last_activity_at"] = now_act
            if qualifies:
                record_air_drop_heat(guild_id, discord_id)
            if prev is None or (now_act - float(prev)) >= 120:
                await save_duck_state()

        # --- Air drop challenge progress (same channel only, while a drop is active) ---
        # Reverse-word claims bypass the 8-char spam gate (answers are short on purpose)
        if qualifies or self._message_is_reverse_air_answer(message):
            await self._process_air_drop_message(message)

        # --- Passive egg drop (separate toggle: /editor → Toggle Egg Drops) ---
        if not duck_config.get(guild_id, {}).get("hatching_enabled", True):
            return

        blocked_channels = _blocked_egg_channel_ids(guild_id)
        if message.channel.id in blocked_channels:
            return  # karma (reactions, GM, welcome, invite) still works here — only the drop itself is blocked

        if not qualifies:
            return

        record_qualifying_activity(discord_id)

        now = time.time()
        if now - rec.get("last_roll_check_ts", 0) < DROP_COOLDOWN_SECONDS:
            return
        rec["last_roll_check_ts"] = now  # kept in-memory only — not worth a DB write on every message

        env = await ensure_environment_for_today()
        drop_pct = effective_drop_chance_percent(discord_id)
        if random.random() >= (drop_pct / 100):
            return
        if roll_duck_id() is None:
            return  # pool is empty, nothing to give right now

        egg_count = effective_eggs_per_drop(discord_id)
        purge = is_purge_mode()
        drop_kind = "rotten" if is_pond_perk("rotten_luck", discord_id) else "fresh"
        view = EggDropView(message.author.id, egg_count, purge=purge, egg_kind=drop_kind)
        drop_text = view.drop_content(message.author.mention)
        try:
            sent = await message.channel.send(content=drop_text, view=view)
            view.message = sent
            active_egg_drops[sent.id] = view
            duck_stats["total_dropped"] = duck_stats.get("total_dropped", 0) + egg_count
            await save_duck_state()
        except Exception as e:
            print(f"[duck_system] failed to post egg drop: {e}")

    # ---------- welcome/invite tracking: new member joins ----------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return

        recent_joins[member.id] = {"joined_at": time.time(), "welcomed_by": set()}

        guild = member.guild
        try:
            new_invites = await guild.invites()
        except Exception as e:
            print(f"[duck_system] couldn't fetch invites for {guild.name} (needs Manage Server): {e}")
            return

        old_counts = invite_cache.get(guild.id, {})
        inviter_id = None
        for inv in new_invites:
            if inv.uses > old_counts.get(inv.code, 0):
                inviter_id = inv.inviter.id if inv.inviter else None
                break
        invite_cache[guild.id] = {inv.code: inv.uses for inv in new_invites}

        if inviter_id and inviter_id != member.id:
            pending_invite_karma[str(member.id)] = str(inviter_id)
            await save_duck_state()

    # ---------- role rewards: grant once when a configured role is added ----------

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.bot:
            return
        if before.roles == after.roles:
            return

        added = {r.id for r in after.roles} - {r.id for r in before.roles}
        if not added:
            return

        guild_id = str(after.guild.id)
        rewards_map = duck_config.get(guild_id, {}).get("role_rewards", {})
        if not rewards_map:
            return

        summary_parts = []
        for role_id in added:
            key = str(role_id)
            reward = rewards_map.get(key)
            if not reward:
                continue
            got = grant_role_reward_to_user(str(after.id), key, reward)
            if got:
                role = after.guild.get_role(role_id)
                role_label = role.name if role else key
                summary_parts.append(f"**{role_label}** → " + " + ".join(got))

        if not summary_parts:
            return

        await save_duck_state()

        try:
            await after.send("🎖️ Role reward unlocked!\n" + "\n".join(summary_parts))
        except Exception:
            pass

    # ---------- heart-reaction karma ----------

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        # Rewind ⏪ on ground drops / air drops
        try:
            await self._process_rewind_reaction(payload)
        except Exception as e:
            print(f"[rewind] reaction handle failed: {e}")

        # Air-drop reaction challenges (unicode emoji, first correct react wins)
        try:
            await self._process_air_drop_reaction(payload)
        except Exception as e:
            print(f"[air_drop] reaction handle failed: {e}")

        # Status Thief 🥷 / Infected 🧪
        try:
            await self._process_status_perk_reaction(payload)
        except Exception as e:
            print(f"[pond_status] reaction handle failed: {e}")

        if payload.guild_id is None:
            return
        if payload.member is not None and payload.member.bot:
            return
        if payload.emoji.id != HEART_EMOJI_ID:
            return

        allowed_channels = duck_config.get(str(payload.guild_id), {}).get("karma_reaction_channel_ids")
        if allowed_channels and payload.channel_id not in allowed_channels:
            return

        message_key = str(payload.message_id)
        entry = reaction_karma_granted.setdefault(message_key, {"author_id": None, "reactors": set()})
        if payload.user_id in entry["reactors"]:
            return  # this specific person already earned their point here — no farming via remove/re-add

        posted_at = discord.utils.snowflake_time(payload.message_id)
        if (discord.utils.utcnow() - posted_at).total_seconds() > REACTION_KARMA_WINDOW_SECONDS:
            return

        try:
            channel = self.bot.get_channel(payload.channel_id) or await self.bot.fetch_channel(payload.channel_id)
            message = await channel.fetch_message(payload.message_id)
        except Exception:
            return

        if message.author.id == payload.user_id:
            return  # no self-karma for reacting to your own post

        entry["author_id"] = message.author.id
        entry["reactors"].add(payload.user_id)

        award_karma(str(payload.user_id), 1)  # the REACTOR earns a point
        if not message.author.bot:
            award_karma(str(message.author.id), 1)  # the RECEIVER earns a point too
        await save_duck_state()

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if payload.emoji.id != HEART_EMOJI_ID:
            return

        message_key = str(payload.message_id)
        entry = reaction_karma_granted.get(message_key)
        if not entry or payload.user_id not in entry.get("reactors", ()):
            return  # this person never earned a point here

        entry["reactors"].discard(payload.user_id)
        remove_karma(str(payload.user_id), 1)  # take the point back from the reactor
        author_id = entry.get("author_id")
        if author_id and author_id != payload.user_id:
            remove_karma(str(author_id), 1)  # take the point back from the receiver
        await save_duck_state()

    # ---------- wave-reaction karma (introduction channel) ----------
    # Same rules as heart-reaction karma — 1 hour window, one point per
    # distinct reactor per message, no self-karma — just a different
    # trigger emoji and scoped to a single configured channel instead of
    # an optional allow-list.

    @commands.Cog.listener(name="on_raw_reaction_add")
    async def on_wave_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None:
            return
        if payload.member is not None and payload.member.bot:
            return
        if payload.emoji.name != WAVE_EMOJI:
            return

        intro_channel_id = duck_config.get(str(payload.guild_id), {}).get("intro_channel_id")
        if not intro_channel_id or payload.channel_id != intro_channel_id:
            return

        message_key = str(payload.message_id)
        already_credited = wave_karma_granted.setdefault(message_key, set())
        if payload.user_id in already_credited:
            return

        posted_at = discord.utils.snowflake_time(payload.message_id)
        if (discord.utils.utcnow() - posted_at).total_seconds() > REACTION_KARMA_WINDOW_SECONDS:
            return

        try:
            channel = self.bot.get_channel(payload.channel_id) or await self.bot.fetch_channel(payload.channel_id)
            message = await channel.fetch_message(payload.message_id)
        except Exception:
            return

        if message.author.id == payload.user_id:
            return  # no self-karma for waving at your own intro

        already_credited.add(payload.user_id)
        award_karma(str(payload.user_id), 1)
        await save_duck_state()

    @commands.Cog.listener(name="on_raw_reaction_remove")
    async def on_wave_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if payload.emoji.name != WAVE_EMOJI:
            return

        message_key = str(payload.message_id)
        credited = wave_karma_granted.get(message_key)
        if not credited or payload.user_id not in credited:
            return

        credited.discard(payload.user_id)
        remove_karma(str(payload.user_id), 1)
        await save_duck_state()

    # ---------- staff: single consolidated config/management command ----------

    @app_commands.command(name="editor", description="Staff: manage ducks, activation, and settings from one menu.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def editor(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "**🛠️ Duck System Editor**\nChoose an action below:",
            view=EditorView(),
            ephemeral=True,
        )

    @app_commands.command(name="series", description="Staff: list series and their ducks.")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def series_cmd(self, interaction: discord.Interaction):
        if not duck_series:
            return await interaction.response.send_message(
                "No series defined yet. Use `/editor` → **Manage Series**.",
                ephemeral=True,
            )

        lines = []
        for key in sorted(duck_series.keys(), key=lambda k: (duck_series[k].get("name") or k).casefold()):
            entry = duck_series[key]
            name = entry.get("name") or key
            ids = [d for d in (entry.get("duck_ids") or []) if d in duck_index]
            if not ids:
                lines.append(f"**{name}** — empty")
                continue
            emojis = " ".join(duck_index[d]["emoji"] for d in ids)
            titles = ", ".join(duck_index[d]["title"] for d in ids)
            lines.append(f"**{name}** · {len(ids)}\n{emojis}\n-# {titles}")

        # Stay under embed limits by splitting if needed
        text = "\n\n".join(lines)
        if len(text) > 4000:
            text = text[:3900] + "\n-# …truncated for length. Use Manage Series to inspect."

        embed = discord.Embed(
            title="📚 Duck Series",
            description=text,
            color=discord.Color.teal(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ---------- staff only, hidden from everyone else: ERROR:404 ----------
    # default_permissions restricts this command's visibility in the slash
    # command picker itself — non-admins won't even see /error exists,
    # unless a server admin manually overrides that in Integration settings.
    # The one thing that can't be hidden: Discord always shows "X used
    # /error" as a channel system message, even for ephemeral responses.

    @app_commands.command(name="error", description="Server owner: ERROR duck zone and modes.")
    @app_commands.default_permissions(administrator=True)
    async def error_cmd(self, interaction: discord.Interaction):
        if interaction.guild is None or interaction.user.id != interaction.guild.owner_id:
            return await interaction.response.send_message(
                "Server owner only.", ephemeral=True
            )
        view = ErrorAdminView()
        await interaction.response.send_message(
            embed=view.build_embed(), view=view, ephemeral=True
        )

    @app_commands.command(name="santa", description="Join Naughty or Nice for the winter snowball fight.")
    async def santa_cmd(self, interaction: discord.Interaction):
        if not is_winter_event():
            return await interaction.response.send_message(
                "❄️ The winter event isn't running right now.", ephemeral=True
            )
        if interaction.guild is None:
            return await interaction.response.send_message("Guild only.", ephemeral=True)
        uid = str(interaction.user.id)
        existing = winter_team_of(uid)
        if existing:
            return await interaction.response.send_message(
                f"You're already on **{existing.title()}**! Use `/snowstorm` for your stats.",
                ephemeral=True,
            )
        team = winter_pick_balanced_team()
        join_line = await winter_force_join(interaction.guild, uid, team)
        await save_duck_state()
        color = WINTER_COLOR_NICE if team == "nice" else WINTER_COLOR_NAUGHTY
        emb = discord.Embed(
            description=(
                f"# {join_line}\n"
                f"Welcome to the snowball fight! Throw ⚪️ on other members' drops.\n"
                f"-# Use `/snowstorm` for live scores."
            ),
            color=color,
        )
        await interaction.response.send_message(embed=emb, ephemeral=True)

    @app_commands.command(name="snowstorm", description="Your winter snowball fight stats.")
    async def snowstorm_cmd(self, interaction: discord.Interaction):
        if not is_winter_event() and not winter_state.get("finished"):
            return await interaction.response.send_message(
                "❄️ The winter event isn't running right now.", ephemeral=True
            )
        uid = str(interaction.user.id)
        if not winter_team_of(uid):
            return await interaction.response.send_message(
                "You can't view this yet — pick a side with **/santa** first!",
                ephemeral=True,
            )
        emb = build_snowstorm_embed(uid, interaction.user.display_name)
        await interaction.response.send_message(embed=emb)

    @app_commands.command(name="purge", description="Staff: Full Moon Purge config (channel, ducks, toggle).")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def purge_cmd(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("Guild only.", ephemeral=True)
        view = PurgeAdminView(interaction.guild)
        await interaction.response.send_message(
            embed=view.build_embed(), view=view, ephemeral=True
        )

    @app_commands.command(name="drop", description="Staff: force an air drop in the air-drop channel now.")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def drop_cmd(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message("Guild only.", ephemeral=True)

        guild_id = str(guild.id)
        cfg = duck_config.get(guild_id, {})
        channel_id = cfg.get("air_drop_channel_id")
        if not channel_id:
            return await interaction.response.send_message(
                "No air drop channel set. Use `/editor` → **Channel Setter** → **Air Drop Channel** first.",
                ephemeral=True,
            )

        channel = guild.get_channel(int(channel_id)) or self.bot.get_channel(int(channel_id))
        if channel is None:
            return await interaction.response.send_message(
                "Air drop channel not found — it may have been deleted. Set it again in Channel Setter.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)

        state = get_air_drop_state(guild_id)
        active = state.get("active")
        if active:
            # Close out the current drop so a fresh one can post
            state["active"] = None
            state["last_drop_ended_at"] = time.time()
            msg_id = active.get("message_id")
            try:
                if msg_id:
                    old = await channel.fetch_message(int(msg_id))
                    expired = discord.Embed(
                        title="🎯 Egg Drop — Ended early",
                        description=(
                            f"~~First person to send **{active.get('target', '?')}** messages "
                            f"gets **{active.get('eggs', '?')}** eggs!~~\n"
                            f"**A staff member started a new drop.**"
                        ),
                        color=0x555555,
                    )
                    expired.set_thumbnail(url=AIR_DROP_IMAGE_URL)
                    await old.edit(embed=expired)
            except Exception:
                pass

        await self._post_air_drop(guild, guild_id, channel)
        await interaction.followup.send(
            f"🪂 Air drop posted in {channel.mention}.",
            ephemeral=True,
        )

    # ---------- public: redeem a code ----------

    @app_commands.command(name="redeem", description="Redeem a code for eggs or ducks.")
    async def redeem_cmd(self, interaction: discord.Interaction):
        await interaction.response.send_modal(RedeemModal())

    # ---------- background: expire limited-time ducks ----------

    @tasks.loop(minutes=1)
    async def check_expired_limited(self):
        now = time.time()
        changed = False
        for duck in duck_index.values():
            if duck.get("active") and duck.get("limited_until") and now >= duck["limited_until"]:
                duck["active"] = False
                duck["limited_until"] = None
                changed = True
        if changed:
            await save_duck_state()

        # Housekeeping: drop join records once their welcome window has passed.
        stale_joins = [mid for mid, info in recent_joins.items() if now - info["joined_at"] > WELCOME_WINDOW_SECONDS]
        for mid in stale_joins:
            recent_joins.pop(mid, None)

        # Housekeeping: drop reaction-tracking for messages past the karma window
        # (derived from the message's own snowflake timestamp — no extra API calls).
        now_dt = discord.utils.utcnow()
        stale_reactions = [
            mkey for mkey in reaction_karma_granted
            if (now_dt - discord.utils.snowflake_time(int(mkey))).total_seconds() > REACTION_KARMA_WINDOW_SECONDS
        ]
        for mkey in stale_reactions:
            reaction_karma_granted.pop(mkey, None)

        stale_wave_reactions = [
            mkey for mkey in wave_karma_granted
            if (now_dt - discord.utils.snowflake_time(int(mkey))).total_seconds() > REACTION_KARMA_WINDOW_SECONDS
        ]
        for mkey in stale_wave_reactions:
            wave_karma_granted.pop(mkey, None)

    @check_expired_limited.before_loop
    async def before_check_expired_limited(self):
        await self.bot.wait_until_ready()

    # ---------- background: keep the egg counter VC name in sync ----------
    # Runs every minute but only renames at Eastern :07/:22/:37/:52 so it
    # never lands on the :00/:30 windows used by iPhone Shortcuts renames.

    @tasks.loop(minutes=1)
    async def update_egg_counter_channels(self):
        try:
            eastern = ZoneInfo("America/New_York")
        except Exception:
            eastern = timezone(timedelta(hours=-4))
        now_eastern = datetime.now(eastern)
        if now_eastern.minute not in EGG_COUNTER_ALLOWED_MINUTES:
            return

        if not hasattr(self, "_egg_counter_last_edit"):
            self._egg_counter_last_edit = {}  # channel_id -> monotonic timestamp

        desired_egg_name = format_egg_channel_name(duck_stats.get("total_dropped", 0))
        now_mono = time.monotonic()

        for guild_id, config in duck_config.items():
            channel_id = config.get("egg_counter_channel_id")
            if not channel_id:
                continue
            channel = self.bot.get_channel(channel_id)
            if not channel or channel.name == desired_egg_name:
                continue

            last = self._egg_counter_last_edit.get(channel_id, 0)
            if now_mono - last < EGG_COUNTER_MIN_SECONDS_BETWEEN_EDITS:
                continue

            try:
                await channel.edit(name=desired_egg_name)
                self._egg_counter_last_edit[channel_id] = time.monotonic()
            except discord.HTTPException as e:
                if e.status == 429:
                    # Back off this channel; don't spam logs
                    self._egg_counter_last_edit[channel_id] = time.monotonic()
                else:
                    print(f"[duck_system] failed to rename egg counter channel: {e}")
            except Exception as e:
                print(f"[duck_system] failed to rename egg counter channel: {e}")

    @update_egg_counter_channels.before_loop
    async def before_update_egg_counter_channels(self):
        await self.bot.wait_until_ready()

    # ---------- background: weekly nest draw (Saturday 00:00 UTC) ----------
    # Uses catch-up logic (last_reset_week) rather than an exact-minute
    # match, and wraps each guild in its own try/except with an .error
    # restart handler — the same hardening pattern applied to the daily
    # champion reset after it silently missed a day from an unhandled
    # exception with no retry.

    @tasks.loop(minutes=1)
    async def nest_reset_loop(self):
        now = datetime.now(timezone.utc)
        if now.weekday() != 5:  # only consider Saturdays (Mon=0 ... Sat=5)
            return
        week_id = now.strftime("%G-W%V")

        for guild in list(self.bot.guilds):
            guild_id_str = str(guild.id)
            try:
                if not is_nest_enabled(guild_id_str):
                    continue
                state = get_nest_state(guild_id_str)
                if state.get("last_reset_week") == week_id:
                    continue

                await self.run_nest_reset(guild, guild_id_str, state)
                state["last_reset_week"] = week_id
                await save_duck_state()
            except Exception as e:
                print(f"[nest] reset failed for guild {guild_id_str}: {e}")
                continue

    @nest_reset_loop.before_loop
    async def before_nest_reset_loop(self):
        await self.bot.wait_until_ready()

    @nest_reset_loop.error
    async def nest_reset_loop_error(self, error):
        print(f"[nest] loop crashed, restarting: {error}")
        if not self.nest_reset_loop.is_running():
            self.nest_reset_loop.start()

    # ---------- background: expire unaccepted gifts after 48h ----------

    @tasks.loop(minutes=5)
    async def expire_pending_gifts_loop(self):
        now = time.time()
        expired_ids = [
            gid for gid, g in list(pending_gifts.items())
            if now - g.get("created_at", 0) >= GIFT_EXPIRY_SECONDS
        ]
        for gift_id in expired_ids:
            try:
                await return_pending_gift(self.bot, gift_id, reason="expired")
            except Exception as e:
                print(f"[gift] expire failed for {gift_id}: {e}")

    @expire_pending_gifts_loop.before_loop
    async def before_expire_pending_gifts_loop(self):
        await self.bot.wait_until_ready()

    # ---------- air drops: random parachute challenges ----------

    async def _complete_air_drop(
        self,
        guild_id: str,
        channel: discord.abc.Messageable,
        winner: discord.abc.User,
        active: dict,
    ):
        """Award eggs for one winner slot. Clears the drop only when all slots are filled.

        Returns True only if this user was newly awarded. Phantom can still claim
        from a completed drop until AIR_DROP_EXPIRY_SECONDS. The slot is reserved
        synchronously before any await so a fast second click cannot also win.
        """
        state = get_air_drop_state(guild_id)
        slot_key = None
        cur = None
        mid = int(active.get("message_id") or 0)
        for key in ("active", "secondary"):
            cand = state.get(key)
            if cand and int(cand.get("message_id") or 0) == mid:
                slot_key, cur = key, cand
                break

        uid = str(winner.id)
        is_ghost = is_phantom_perk(uid)

        # Drop already finished (slots full) — still allow Phantom until expiry
        if not cur and mid:
            snap = recent_air_drops.get(mid)
            if snap and is_ghost:
                created = float(snap.get("created_at") or 0)
                if created and (time.time() - created) <= AIR_DROP_EXPIRY_SECONDS:
                    cur = snap
                    slot_key = "recent"
        if not cur:
            return False  # finished / expired / not found

        # Already paid — never award twice
        paid = cur.setdefault("paid", [])
        if uid in paid:
            return False

        winners = cur.setdefault("winners", [])
        ghost_wins = cur.setdefault("ghost_wins", [])
        already = uid in winners or uid in ghost_wins
        if not already and not reserve_air_drop_slot(cur, uid, is_ghost):
            return False

        slots = max(1, int(cur.get("slots") or 1))
        eggs = int(cur["eggs"])
        # Hauler: 2× air-drop payout for the selected member
        if is_pond_perk("hauler", uid):
            eggs = eggs * 2

        paid.append(uid)
        add_eggs(uid, eggs, kind="fresh")
        yb_add_earned(uid, eggs)
        rec = get_user_record(uid)

        if is_ghost:
            if slot_key == "recent" and mid:
                recent_air_drops[mid] = cur
            await save_duck_state()
            try:
                await channel.send(
                    embed=build_air_drop_claim_embed(
                        winner.mention,
                        rec["inventory"],
                        slots=slots,
                        winners_so_far=len(winners),
                    )
                )
            except Exception as e:
                print(f"[air_drop] ghost claim announce failed: {e}")
            return True

        filled = len(winners)
        if filled >= slots and slot_key in ("active", "secondary"):
            try:
                mid = int(cur.get("message_id") or 0)
                if mid:
                    snap = dict(cur)
                    snap["completed_at"] = time.time()
                    recent_air_drops[mid] = snap
            except Exception:
                pass
            state[slot_key] = None
            if slot_key == "active" and not state.get("secondary"):
                state["last_drop_ended_at"] = time.time()
                schedule_next_air_drop(guild_id)
            elif slot_key == "active" and state.get("secondary"):
                state["active"] = state["secondary"]
                state["secondary"] = None
            elif slot_key == "secondary" and not state.get("active"):
                state["last_drop_ended_at"] = time.time()
                schedule_next_air_drop(guild_id)

        await save_duck_state()

        try:
            await channel.send(
                embed=build_air_drop_claim_embed(
                    winner.mention,
                    rec["inventory"],
                    slots=slots,
                    winners_so_far=filled,
                )
            )
        except Exception as e:
            print(f"[air_drop] claim announce failed: {e}")
        return True

    def _iter_air_drop_actives(self, guild_id: str):
        state = get_air_drop_state(guild_id)
        for key in ("active", "secondary"):
            a = state.get(key)
            if a:
                yield key, a

    def _message_is_reverse_air_answer(self, message: discord.Message) -> bool:
        """True if this message matches any live reverse air-drop answer in this channel."""
        if not message.guild:
            return False
        guild_id = str(message.guild.id)
        content = (message.content or "").strip().lower()
        if not content:
            return False
        for _key, active in self._iter_air_drop_actives(guild_id):
            if active.get("kind") != "reverse":
                continue
            if int(active.get("channel_id", 0)) != message.channel.id:
                continue
            if content == (active.get("answer") or ""):
                return True
        return False

    def _air_drops_for_channel(self, guild_id: str, channel_id: int, *, phantom_only_recent: bool = False):
        """Live actives, plus completed-but-not-expired drops for Phantom claims."""
        drops = []
        for key, active in self._iter_air_drop_actives(guild_id):
            if int(active.get("channel_id", 0)) == channel_id:
                drops.append(active)
        if phantom_only_recent:
            now = time.time()
            seen = {int(d.get("message_id") or 0) for d in drops}
            for mid, snap in list(recent_air_drops.items()):
                if mid in seen:
                    continue
                if int(snap.get("channel_id", 0)) != channel_id:
                    continue
                created = float(snap.get("created_at") or 0)
                if not created or (now - created) > AIR_DROP_EXPIRY_SECONDS:
                    continue
                drops.append(snap)
        return drops

    async def _process_air_drop_message(self, message: discord.Message):
        """Count a qualifying message toward a message-type air drop, or reverse-word claim."""
        guild_id = str(message.guild.id)
        cfg = duck_config.get(guild_id, {})
        if not cfg.get("air_drops_enabled", True):
            return
        channel_id = cfg.get("air_drop_channel_id")
        if not channel_id or message.channel.id != int(channel_id):
            return

        uid = str(message.author.id)
        phantom = is_phantom_perk(uid)
        for active in self._air_drops_for_channel(
            guild_id, message.channel.id, phantom_only_recent=phantom
        ):
            if message.created_at.timestamp() < float(active.get("created_at", 0)):
                continue
            if uid in (active.get("winners") or []) or uid in (active.get("ghost_wins") or []):
                continue
            # Non-phantoms never claim from a completed snapshot
            mid = int(active.get("message_id") or 0)
            live = any(
                int((c or {}).get("message_id") or 0) == mid
                for _k, c in self._iter_air_drop_actives(guild_id)
            )
            if not live and not phantom:
                continue

            kind = active.get("kind", "messages")
            if kind == "reverse":
                content = (message.content or "").strip().lower()
                if content == (active.get("answer") or ""):
                    await self._complete_air_drop(guild_id, message.channel, message.author, active)
                continue

            if kind != "messages":
                continue

            progress = active.setdefault("progress", {})
            progress[uid] = progress.get(uid, 0) + 1
            target = int(active["target"])

            if progress[uid] < target:
                if mid and mid in recent_air_drops:
                    recent_air_drops[mid] = active
                await save_duck_state()
                continue

            # Reserve before the await so a second person hitting the target
            # in the same moment cannot also win.
            if not reserve_air_drop_slot(active, uid, phantom):
                continue
            await self._complete_air_drop(guild_id, message.channel, message.author, active)

    async def _process_status_perk_reaction(self, payload: discord.RawReactionActionEvent):
        """Thief (🥷 50/50 steal) and Infected (🧪 turn unclaimed drop rotten)."""
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return
        if payload.emoji.id is not None:
            return  # unicode only
        name = payload.emoji.name or ""
        uid = str(payload.user_id)
        mid = payload.message_id

        # Infected: holder reacts 🧪 on an unclaimed ground drop → rot it, gain that many fresh
        if name == "🧪" and is_pond_perk("infected", uid):
            view = active_egg_drops.get(mid)
            if view is None or view.claimed:
                return
            if getattr(view, "infected", False):
                return
            view.infected = True
            view.egg_kind = "rotten"
            amount = int(view.egg_count or 0)
            if amount > 0:
                add_eggs(uid, amount, kind="fresh")
                yb_add_earned(uid, amount)
                await save_duck_state()
            channel = self.bot.get_channel(payload.channel_id)
            if channel and view.message:
                try:
                    owner_mention = f"<@{view.owner_id}>"
                    await view.message.edit(content=view.drop_content(owner_mention))
                except Exception:
                    pass
            return

        # Thief: holder reacts 🥷 — disabled during purge (button handles that)
        if name == "🥷" and is_pond_perk("thief", uid) and not is_purge_mode():
            view = active_egg_drops.get(mid)
            if view is None or view.claimed:
                return
            if payload.user_id == view.owner_id:
                return
            if payload.user_id in view.steal_failed:
                return
            channel = self.bot.get_channel(payload.channel_id)
            member = payload.member
            if member is None and channel and getattr(channel, "guild", None):
                member = channel.guild.get_member(payload.user_id)
            if random.random() < 0.5:
                view.claimed = True
                stealer_id = uid
                add_eggs(stealer_id, view.egg_count, kind=view.effective_kind())
                yb_add_earned(stealer_id, view.egg_count)
                await save_duck_state()
                view.stop()
                egg_word = "egg" if view.egg_count == 1 else "eggs"
                content = (
                    f"🥷 <@{uid}> stole **{view.egg_count}** {egg_word} "
                    f"from <@{view.owner_id}>!"
                )
                if view.message:
                    try:
                        await view.message.edit(content=content, view=None)
                    except Exception:
                        if channel:
                            await channel.send(content, delete_after=20)
                active_egg_drops.pop(mid, None)
            else:
                view.steal_failed.add(payload.user_id)
                if channel:
                    try:
                        await channel.send(
                            f"🥷 <@{uid}> failed to steal <@{view.owner_id}>'s drop.",
                            delete_after=12,
                        )
                    except Exception:
                        pass
            return

    async def _process_rewind_reaction(self, payload: discord.RawReactionActionEvent):
        """Status Rewinder only — free ⏪ on drops / air-drop clones."""
        uid_early = str(payload.user_id)
        if not is_pond_perk("rewinder", uid_early):
            return
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return
        if payload.emoji.id is not None:
            return
        if payload.emoji.name != REWIND_REACT:
            return
        # Rewind package: ⏪ stays available during Purge so owners can recover after a steal

        uid = str(payload.user_id)
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        member = guild.get_member(payload.user_id) or payload.member
        if member is None or member.bot:
            return

        # Ground drop? (works after claim until claim timeout expires)
        view = active_egg_drops.get(payload.message_id)
        if view is not None:
            if getattr(view, "rewound", False):
                return
            created = float(getattr(view, "created_at", 0) or 0)
            if created and (time.time() - created) > CLAIM_TIMEOUT_SECONDS:
                active_egg_drops.pop(payload.message_id, None)
                return
            if not try_spend_rewind_token(uid):
                return
            view.rewound = True
            eggs = int(getattr(view, "egg_count", 1) or 1)
            # Own drop → you; someone else's → they get the eggs
            target_id = str(view.owner_id)
            add_eggs(target_id, eggs, kind="fresh")
            yb_add_earned(target_id, eggs)
            # Tokens only from hatching — no refunds from ⏪ usage
            await save_duck_state()
            channel = self.bot.get_channel(payload.channel_id)
            if channel:
                try:
                    if str(view.owner_id) == uid:
                        who = "their own"
                    else:
                        who = f"<@{view.owner_id}>'s"
                    await channel.send(
                        f"⏪ {member.mention} rewound {who} drop — "
                        f"**+{eggs}** eggs to <@{view.owner_id}>!",
                        delete_after=20,
                    )
                except Exception:
                    pass
            return

        # Air drop (active, secondary, or recently claimed — until expiry window)
        guild_id = str(payload.guild_id)
        state = get_air_drop_state(guild_id)
        active = state.get("active")
        secondary = state.get("secondary")
        target_active = None
        if active and int(active.get("message_id") or 0) == payload.message_id:
            target_active = active
        elif secondary and int(secondary.get("message_id") or 0) == payload.message_id:
            target_active = secondary
        else:
            # Prune expired recent air drops
            now = time.time()
            expired = [
                mid for mid, snap in recent_air_drops.items()
                if now - float(snap.get("created_at") or 0) > AIR_DROP_EXPIRY_SECONDS
            ]
            for mid in expired:
                recent_air_drops.pop(mid, None)
            target_active = recent_air_drops.get(payload.message_id)

        if not target_active:
            return
        if target_active.get("rewound"):
            return
        created = float(target_active.get("created_at") or 0)
        if created and (time.time() - created) > AIR_DROP_EXPIRY_SECONDS:
            recent_air_drops.pop(payload.message_id, None)
            return
        # Only one live secondary clone at a time
        if state.get("secondary") and target_active is not secondary:
            # Allow rewind of a finished primary while secondary is up? User said clone still
            # works after claim — if a secondary is already open, skip stacking another.
            return
        if not try_spend_rewind_token(uid):
            return
        target_active["rewound"] = True
        if payload.message_id in recent_air_drops:
            recent_air_drops[payload.message_id]["rewound"] = True
        await save_duck_state()
        channel = self.bot.get_channel(payload.channel_id)
        if channel and isinstance(channel, discord.TextChannel):
            await self._post_air_drop_clone(guild, guild_id, channel, target_active)

    async def _process_air_drop_reaction(self, payload: discord.RawReactionActionEvent):
        """Correct emoji reaction claims one winner slot on a reaction-type air drop."""
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return
        guild_id = str(payload.guild_id)
        cfg = duck_config.get(guild_id, {})
        if not cfg.get("air_drops_enabled", True):
            return

        if payload.emoji.id is not None:
            return  # custom emoji

        uid = str(payload.user_id)
        phantom = is_phantom_perk(uid)

        active = None
        for _key, cand in self._iter_air_drop_actives(guild_id):
            if cand.get("kind") != "reaction":
                continue
            if int(cand.get("message_id", 0)) != payload.message_id:
                continue
            if int(cand.get("channel_id", 0)) != payload.channel_id:
                continue
            if payload.emoji.name != cand.get("emoji"):
                continue
            active = cand
            break
        # Phantom can still react-claim a filled drop until expiry
        if not active and phantom:
            snap = recent_air_drops.get(payload.message_id)
            if snap and snap.get("kind") == "reaction":
                created = float(snap.get("created_at") or 0)
                if (
                    created
                    and (time.time() - created) <= AIR_DROP_EXPIRY_SECONDS
                    and int(snap.get("channel_id", 0)) == payload.channel_id
                    and payload.emoji.name == snap.get("emoji")
                ):
                    active = snap
        if not active:
            return

        if uid in (active.get("winners") or []) or uid in (active.get("ghost_wins") or []):
            return

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        member = guild.get_member(payload.user_id) or payload.member
        if member is None or member.bot:
            return

        channel = self.bot.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(payload.channel_id)
            except Exception:
                return

        await self._complete_air_drop(guild_id, channel, member, active)

    async def _post_air_drop_clone(
        self,
        guild: discord.Guild,
        guild_id: str,
        channel: discord.TextChannel,
        source: dict,
    ):
        """Exact clone of an air drop (same kind, eggs, target/emoji/word/answer, slots)."""
        eggs = int(source.get("eggs") or AIR_DROP_EGGS_MIN)
        kind = source.get("kind") or "messages"
        slots = max(1, int(source.get("slots") or 1))
        view = None

        if kind == "reaction":
            emoji = source.get("emoji") or random.choice(AIR_DROP_REACTION_EMOJIS)
            embed = build_air_drop_announce_embed(
                eggs, kind="reaction", emoji=emoji, slots=slots
            )
            active = {
                "kind": "reaction",
                "channel_id": channel.id,
                "message_id": None,
                "emoji": emoji,
                "eggs": eggs,
                "slots": slots,
                "winners": [],
                "created_at": time.time(),
                "progress": {},
                "rewound": True,
            }
        elif kind == "reverse":
            word = source.get("word") or random.choice(REVERSE_AIR_WORDS)
            answer = source.get("answer") or word[::-1].lower()
            if slots == 1:
                body = (
                    f"First person to type **`{word}`** backwards "
                    f"claims **{eggs}** eggs!"
                )
            else:
                body = (
                    f"First **{slots}** people to type **`{word}`** backwards "
                    f"claim **{eggs}** eggs each!"
                )
            embed = discord.Embed(
                description=f"# ⏪ Reverse Drop\n{body}",
                color=discord.Color.purple(),
            )
            try:
                embed.set_thumbnail(url=AIR_DROP_IMAGE_URL)
            except Exception:
                pass
            active = {
                "kind": "reverse",
                "channel_id": channel.id,
                "message_id": None,
                "word": word,
                "answer": answer,
                "eggs": eggs,
                "slots": slots,
                "winners": [],
                "created_at": time.time(),
                "progress": {},
                "rewound": True,
            }
        else:
            target = int(source.get("target") or random.randint(AIR_DROP_TARGET_MIN, AIR_DROP_TARGET_MAX))
            embed = build_air_drop_announce_embed(
                eggs, kind="messages", target=target, slots=slots
            )
            active = {
                "kind": "messages",
                "channel_id": channel.id,
                "message_id": None,
                "target": target,
                "eggs": eggs,
                "slots": slots,
                "winners": [],
                "created_at": time.time(),
                "progress": {},
                "rewound": True,
            }

        # Mark as clone in the embed footer/header
        try:
            if embed.description:
                embed.description = embed.description + "\n-# ⏪ Rewind clone"
        except Exception:
            pass

        try:
            sent = await channel.send(embed=embed, view=view)
        except Exception as e:
            print(f"[air_drop] clone post failed in {guild.name}: {e}")
            return

        active["message_id"] = sent.id
        state = get_air_drop_state(guild_id)
        state["secondary"] = active
        await save_duck_state()

    async def _post_air_drop(self, guild: discord.Guild, guild_id: str, channel: discord.TextChannel):
        eggs = random.randint(AIR_DROP_EGGS_MIN, AIR_DROP_EGGS_MAX)
        if is_winter_event():
            kind = random.choice(["messages", "reaction", "snowball"])
        else:
            kind = random.choice(["messages", "reaction"])
        slots = roll_air_drop_slots()

        view = None
        if kind == "snowball":
            embed = build_air_drop_announce_embed(
                eggs, kind="snowball", slots=slots
            )
            active = {
                "kind": "snowball",
                "channel_id": channel.id,
                "message_id": None,
                "eggs": eggs,
                "slots": slots,
                "winners": [],
                "created_at": time.time(),
                "progress": {},
            }
            view = AirDropSnowballView(self, guild_id, active)
        elif kind == "reaction":
            emoji = random.choice(AIR_DROP_REACTION_EMOJIS)
            embed = build_air_drop_announce_embed(
                eggs, kind="reaction", emoji=emoji, slots=slots
            )
            active = {
                "kind": "reaction",
                "channel_id": channel.id,
                "message_id": None,
                "emoji": emoji,
                "eggs": eggs,
                "slots": slots,
                "winners": [],
                "created_at": time.time(),
                "progress": {},
            }
        elif kind == "reverse":
            word = random.choice(REVERSE_AIR_WORDS)
            answer = word[::-1].lower()
            if slots == 1:
                body = (
                    f"First person to type **`{word}`** backwards "
                    f"claims **{eggs}** eggs!"
                )
            else:
                body = (
                    f"First **{slots}** people to type **`{word}`** backwards "
                    f"claim **{eggs}** eggs each!"
                )
            embed = discord.Embed(
                description=f"# ⏪ Reverse Drop\n{body}",
                color=discord.Color.purple(),
            )
            try:
                embed.set_thumbnail(url=AIR_DROP_IMAGE_URL)
            except Exception:
                pass
            active = {
                "kind": "reverse",
                "channel_id": channel.id,
                "message_id": None,
                "word": word,
                "answer": answer,
                "eggs": eggs,
                "slots": slots,
                "winners": [],
                "created_at": time.time(),
                "progress": {},
            }
        else:
            target = random.randint(AIR_DROP_TARGET_MIN, AIR_DROP_TARGET_MAX)
            embed = build_air_drop_announce_embed(
                eggs, kind="messages", target=target, slots=slots
            )
            active = {
                "kind": "messages",
                "channel_id": channel.id,
                "message_id": None,
                "target": target,
                "eggs": eggs,
                "slots": slots,
                "winners": [],
                "created_at": time.time(),
                "progress": {},
            }

        try:
            sent = await channel.send(embed=embed, view=view)
        except Exception as e:
            print(f"[air_drop] post failed in {guild.name}: {e}")
            schedule_next_air_drop(guild_id)
            await save_duck_state()
            return

        active["message_id"] = sent.id
        state = get_air_drop_state(guild_id)
        state["active"] = active
        state["next_drop_at"] = None
        await save_duck_state()

    @tasks.loop(minutes=1)
    async def air_drop_loop(self):
        now = time.time()
        changed = False
        for guild in self.bot.guilds:
            guild_id = str(guild.id)
            cfg = duck_config.get(guild_id, {})
            if not cfg.get("air_drops_enabled", True):
                continue
            channel_id = cfg.get("air_drop_channel_id")
            if not channel_id:
                continue

            state = get_air_drop_state(guild_id)
            active = state.get("active")

            # Expire unclaimed drops after 30 minutes — edit the original post
            if active:
                created = float(active.get("created_at", 0))
                if now - created >= AIR_DROP_EXPIRY_SECONDS:
                    state["active"] = None
                    state["last_drop_ended_at"] = now
                    schedule_next_air_drop(guild_id)
                    changed = True
                    channel = self.bot.get_channel(int(active.get("channel_id", channel_id)))
                    msg_id = active.get("message_id")
                    if channel and msg_id:
                        try:
                            drop_msg = await channel.fetch_message(int(msg_id))
                            await drop_msg.edit(embed=build_air_drop_expired_embed(active))
                        except Exception as e:
                            print(f"[air_drop] expire edit failed: {e}")
                continue  # never post a new one while one is active (or just expired this tick)

            # Schedule first timer if missing
            if not state.get("next_drop_at"):
                schedule_next_air_drop(guild_id)
                changed = True
                continue

            if now < float(state["next_drop_at"]):
                continue

            # Dead-channel guard: only post if someone chatted since the last drop ended.
            # (First drop ever has no last_drop_ended_at — timer alone is enough.)
            last_ended = state.get("last_drop_ended_at")
            last_activity = state.get("last_activity_at")
            if last_ended is not None:
                if last_activity is None or float(last_activity) <= float(last_ended):
                    # No new chat — push the timer again instead of posting into a dead channel
                    schedule_next_air_drop(guild_id)
                    changed = True
                    continue

            channel = self.bot.get_channel(int(channel_id))
            if channel is None:
                continue
            await self._post_air_drop(guild, guild_id, channel)

        if changed:
            await save_duck_state()

    @air_drop_loop.before_loop
    async def before_air_drop_loop(self):
        await self.bot.wait_until_ready()

    # ---------- background: crown role daily eggs @ 00:01 America/New_York ----------

    @tasks.loop(minutes=1)
    async def crown_role_payout_loop(self):
        try:
            eastern = ZoneInfo("America/New_York")
        except Exception:
            eastern = timezone(timedelta(hours=-4))  # fallback EDT-ish
        now = datetime.now(eastern)
        # Pay once per calendar day after 00:01 Eastern (role is assigned at 00:00 by another bot)
        if now.hour != 0 or now.minute < 1:
            return

        date_str = now.strftime("%Y-%m-%d")
        changed = False

        for guild in self.bot.guilds:
            guild_id = str(guild.id)
            cfg = duck_config.get(guild_id, {})
            role_id = cfg.get("crown_role_id")
            if not role_id:
                continue
            if cfg.get("crown_last_paid_date") == date_str:
                continue

            role = guild.get_role(int(role_id))
            if role is None:
                continue

            paid = 0
            for member in role.members:
                if member.bot:
                    continue
                rec = get_user_record(str(member.id))
                add_eggs(str(member.id), CROWN_ROLE_EGGS, kind="fresh")
                paid += 1
                try:
                    await member.send(
                        f"👑 Crown reward: **+{CROWN_ROLE_EGGS}** eggs for holding **{role.name}** today."
                    )
                except Exception:
                    pass

            cfg = duck_config.setdefault(guild_id, {})
            cfg["crown_last_paid_date"] = date_str
            cfg["crown_role_id"] = role_id
            changed = True
            print(f"[crown] {guild.name}: paid {CROWN_ROLE_EGGS} eggs to {paid} member(s) on {date_str}")

        if changed:
            await save_duck_state()

    @crown_role_payout_loop.before_loop
    async def before_crown_role_payout_loop(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def yearbook_week_loop(self):
        """Pay winners once per ISO week after Monday 00:05 Eastern (with catch-up)."""
        if not is_yearbook_enabled():
            return
        try:
            eastern = ZoneInfo("America/New_York")
        except Exception:
            return
        now = datetime.now(eastern)
        wid = yearbook_week_id()
        if yearbook_state.get("last_resolved_week") == wid:
            return

        # Monday 00:00 of this ISO week; eligible from 00:05 onward (Tue–Sun = catch-up)
        week_monday = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        resolve_after = week_monday + timedelta(minutes=5)
        if now < resolve_after:
            return

        # Mid-week enable: skip *this* Monday only; hold stats until the next payout
        if yearbook_state.get("carry_next_monday"):
            yearbook_state["carry_next_monday"] = False
            yearbook_state["hold_stats_until_payout"] = True
            yearbook_state["week_id"] = wid
            yearbook_state["last_resolved_week"] = wid
            await save_duck_state()
            print(f"[yearbook] carried mid-week progress into {wid}; first payout next Monday")
            return

        # Resolve while stats/votes still present (ensure_yearbook_week never wipes them)
        try:
            await self.resolve_yearbook_week(wid)
        except Exception as e:
            print(f"[yearbook] resolve failed for {wid}: {e}")
            return
        yearbook_state["week_id"] = wid
        await save_duck_state()

    async def resolve_yearbook_week(self, wid: str | None = None, *, force: bool = False):
        """Pay competitive + nomination seats, update board, reset cycle counters."""
        wid = wid or yearbook_week_id()
        if not force and yearbook_state.get("last_resolved_week") == wid:
            return

        # Snapshot before any mutation — used for logging / safety
        stats_snapshot = dict(yearbook_state.get("stats") or {})
        votes_snapshot = dict(yearbook_state.get("votes") or {})
        titles_snapshot = list(yearbook_state.get("nominate_titles") or [])
        stats_n = len(stats_snapshot)
        votes_n = len(votes_snapshot)

        winners = []
        # Competitive
        key_map = {
            "shell_breaker": "hatched",
            "pond_provider": "earned",
            "good_egg": "karma",
            "lucky_duck": "luck",
        }
        for key, title, desc in YEARBOOK_COMPETITIVE:
            best_uid, best_n = None, -1
            for uid, st in stats_snapshot.items():
                if uid in (yearbook_state.get("disqualified") or []):
                    continue
                n = int((st or {}).get(key_map[key]) or 0)
                if n > best_n:
                    best_n, best_uid = n, uid
            if best_uid and best_n > 0:
                winners.append({
                    "kind": "comp",
                    "title": title,
                    "line": desc,
                    "user_id": best_uid,
                    "score": best_n,
                })
        # Nominations — min votes required; exact first-place ties all win
        nom_titles_resolved = set()
        for t in titles_snapshot:
            title = t["title"]
            seat = votes_snapshot.get(title) or {}
            best_n = 0
            for nid, entry in seat.items():
                if nid in (yearbook_state.get("disqualified") or []):
                    continue
                c = int((entry or {}).get("count") or 0)
                if c < YEARBOOK_NOMINATE_MIN_VOTES:
                    continue
                if c > best_n:
                    best_n = c
            if best_n < YEARBOOK_NOMINATE_MIN_VOTES:
                # Placeholder so the board can show “Nominations not met”
                winners.append({
                    "kind": "nom",
                    "title": title,
                    "line": t.get("line") or "",
                    "user_id": None,
                    "score": 0,
                    "unmet": True,
                })
                nom_titles_resolved.add(title)
                continue
            tied = []
            for nid, entry in seat.items():
                if nid in (yearbook_state.get("disqualified") or []):
                    continue
                if int((entry or {}).get("count") or 0) == best_n:
                    tied.append(nid)
            tied.sort(
                key=lambda nid: float((seat.get(nid) or {}).get("first_at") or 0)
            )
            for nid in tied:
                winners.append({
                    "kind": "nom",
                    "title": title,
                    "line": t.get("line") or "",
                    "user_id": nid,
                    "score": best_n,
                    "tie_count": len(tied),
                })
            nom_titles_resolved.add(title)

        eggs_amt = int(yearbook_state.get("winner_eggs") or 500)
        duck_id = yearbook_state.get("winner_duck_id")
        role_id = yearbook_state.get("role_id")

        # Pay real winners only (skip unmet nomination placeholders)
        paid = []
        for w in winners:
            if w.get("unmet") or not w.get("user_id"):
                continue
            uid = str(w["user_id"])
            share = eggs_amt
            if w.get("kind") == "nom" and int(w.get("tie_count") or 1) > 1:
                share = max(1, eggs_amt // int(w["tie_count"]))
            w["eggs_awarded"] = share
            add_eggs(uid, share, kind="fresh")
            rec = get_user_record(uid)
            rec["nest_locked"] = int(rec.get("nest_locked") or 0) + share
            if duck_id and duck_id not in rec.get("collection", []):
                rec.setdefault("collection", []).append(duck_id)
                w["duck_given"] = True
            else:
                w["duck_given"] = False
            paid.append(w)

        # Always store this cycle's results (includes unmet nom seats for board text)
        yearbook_state["last_winners"] = winners
        if not paid:
            print(
                f"[yearbook] {wid}: 0 paid winners "
                f"(stats_users={stats_n}, vote_seats={votes_n}) — board will show unmet noms if any"
            )

        yearbook_state["last_resolved_week"] = wid
        yearbook_state["hold_stats_until_payout"] = False
        yearbook_state["carry_next_monday"] = False
        yearbook_state["week_id"] = wid
        await save_duck_state()
        print(f"[yearbook] resolved {wid}: {len(winners)} winner slot(s)")

        # Roles + DMs (real winners only)
        for guild in self.bot.guilds:
            role = guild.get_role(int(role_id)) if role_id else None
            for w in winners:
                if w.get("unmet") or not w.get("user_id"):
                    continue
                member = guild.get_member(int(w["user_id"]))
                if member and role and role not in member.roles:
                    try:
                        await member.add_roles(role, reason="Yearbook winner")
                    except Exception:
                        pass
                if member:
                    try:
                        duck_line = ""
                        if w.get("duck_given") and duck_id and duck_id in duck_index:
                            d = duck_index[duck_id]
                            duck_line = f"\n{d['emoji']} **{d['title']}** added to your collection!"
                        elif duck_id:
                            duck_line = "\n-# Winner duck already owned (no duplicate)."
                        share = int(w.get("eggs_awarded") or eggs_amt)
                        tie_n = int(w.get("tie_count") or 1)
                        tie_note = (
                            f"\n-# Tied with {tie_n - 1} other(s) — eggs split."
                            if w.get("kind") == "nom" and tie_n > 1
                            else ""
                        )
                        await member.send(
                            f"📖 You won **{w['title']}** in the Pond Yearbook!\n"
                            f"**+{share}** eggs.{tie_note}{duck_line}"
                        )
                    except Exception:
                        pass

        # Always republish so competitive winners + “Nominations not met” seats show
        yearbook_state["nominate_titles"] = titles_snapshot
        try:
            status = await publish_yearbook_board(self.bot, winners)
            print(f"[yearbook] board: {status}")
        except Exception as e:
            print(f"[yearbook] board publish failed: {e}")
        try:
            log_status = await post_yearbook_log(
                self.bot,
                [w for w in winners if not w.get("unmet") and w.get("user_id")],
                note=(
                    f"Automatic weekly resolve — paid={len(paid)} "
                    f"unmet_noms={sum(1 for w in winners if w.get('unmet'))} "
                    f"(stats={stats_n}, votes={votes_n})"
                ),
            )
            print(f"[yearbook] log: {log_status}")
        except Exception as e:
            print(f"[yearbook] log post failed: {e}")

        # New cycle counters only after payout attempt is fully recorded
        yearbook_state["votes"] = {}
        yearbook_state["ballots"] = {}
        yearbook_state["stats"] = {}
        yearbook_state["nominate_titles"] = pick_yearbook_titles(4)
        await save_duck_state()

    @yearbook_week_loop.before_loop
    async def before_yearbook_week_loop(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def full_moon_purge_loop(self):
        """Auto full-moon purge: 1h warning, 24h window, activate 1 moon duck."""
        if full_moon_purge_state.get("manual_lock"):
            return  # rotation paused while staff force-on
        if is_error_mode():
            return  # error mode blocks purge from turning on

        eastern = ZoneInfo("America/New_York")
        now = datetime.now(eastern)
        start, peak, end, wid = full_moon_window(now)
        changed = False

        async def _announce(text: str) -> None:
            channel = resolve_purge_announce_channel(self.bot)
            if channel is None:
                # Last resort: fetch warning id if cache miss
                ch_id = full_moon_purge_state.get("warning_channel_id")
                if ch_id:
                    try:
                        channel = await self.bot.fetch_channel(int(ch_id))
                    except Exception as e:
                        print(f"[full_moon] fetch warning channel failed: {e}")
                if channel is None:
                    for _gid, cfg in (duck_config or {}).items():
                        aid = cfg.get("air_drop_channel_id")
                        if not aid:
                            continue
                        try:
                            channel = await self.bot.fetch_channel(int(aid))
                            break
                        except Exception:
                            continue
            if channel is None:
                print("[full_moon] no warning/air-drop channel available for announce")
                return
            try:
                await channel.send(text)
            except Exception as e:
                print(f"[full_moon] announce failed: {e}")

        # 1h warning (only before the window)
        secs_to_start = (start - now).total_seconds()
        if 0 < secs_to_start <= 3600:
            if full_moon_purge_state.get("warning_sent_for") != wid:
                ts = int(start.timestamp())
                await _announce(f"-# ☠️ Purge mode enabled in <t:{ts}:R>")
                full_moon_purge_state["warning_sent_for"] = wid
                changed = True

        in_window = start <= now <= end
        if in_window:
            need_start = (
                not is_purge_mode()
                or full_moon_purge_state.get("started_for") != wid
            )
            if need_start:
                chosen = start_purge_event(manual=False, window_id=wid)
                changed = True
                print(f"[full_moon] purge ON for {wid}; moon duck={chosen}")
                # If we missed the 1h warning (bot offline), announce live now
                if full_moon_purge_state.get("warning_sent_for") != wid:
                    await _announce("-# ☠️ Purge mode is **live** — stealing enabled")
                    full_moon_purge_state["warning_sent_for"] = wid
            else:
                # Recovery: purge is on but moon duck never made it into the pool
                aid = full_moon_purge_state.get("active_moon_duck_id")
                if not aid or aid not in duck_index or not duck_index[aid].get("active"):
                    chosen = pick_and_activate_moon_duck()
                    changed = True
                    print(f"[full_moon] recovered moon duck={chosen}")
        else:
            # End of window — only auto-stop if we started this (or an older) window
            if is_purge_mode() and not full_moon_purge_state.get("manual_lock"):
                started = full_moon_purge_state.get("started_for")
                if started == wid or (started and now > end):
                    stop_purge_event()
                    today_str = time.strftime("%Y-%m-%d", time.gmtime())
                    chance = round(
                        random.triangular(
                            ENVIRONMENT_MIN_CHANCE,
                            ENVIRONMENT_MAX_CHANCE,
                            ENVIRONMENT_MIN_CHANCE,
                        ),
                        2,
                    )
                    environment_state["date"] = today_str
                    environment_state["drop_chance_percent"] = chance
                    changed = True
                    print(f"[full_moon] purge OFF after window {wid}")

        if changed:
            await save_duck_state()

    @full_moon_purge_loop.before_loop
    async def before_full_moon_purge_loop(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def pond_status_loop(self):
        """Rotate pond status at each Eastern top-of-hour (and on first boot)."""
        if not pond_status_state.get("enabled", True):
            return
        now = time.time()
        exp = float(pond_status_state.get("expires_at") or 0)
        # First boot (0) or past the hour boundary → roll now
        if exp <= now:
            try:
                await rotate_pond_status(self.bot)
            except Exception as e:
                print(f"[pond_status] rotate failed: {e}")
                # Avoid tight failure loop — try again next minute, not every tick forever
                pond_status_state["expires_at"] = now + 60

    @pond_status_loop.before_loop
    async def before_pond_status_loop(self):
        await self.bot.wait_until_ready()
        # If a valid hour is already in progress, just restore presence;
        # otherwise the loop will rotate on the first tick.
        if pond_status_active():
            try:
                await apply_pond_status_presence(self.bot)
            except Exception:
                pass
        else:
            # Force a rotate on first minute after ready
            pond_status_state["expires_at"] = 0

    async def run_nest_reset(self, guild: discord.Guild, guild_id_str: str, state: dict):
        entries = state.get("entries", {})
        pool_total = state.get("pool_total", NEST_BASELINE)

        # Only members still in the guild are eligible to win — if someone
        # left, their donated eggs stay in the pool but their entries are
        # dropped from the draw.
        weighted_entries = []
        for discord_id, ticket_count in entries.items():
            if guild.get_member(int(discord_id)) is not None:
                weighted_entries.extend([discord_id] * ticket_count)

        winner_id = random.choice(weighted_entries) if weighted_entries else None
        prize_duck_id = duck_config.get(guild_id_str, {}).get("nest_prize_duck_id")

        if winner_id:
            state["last_winner_id"] = str(winner_id)
            winner_rec = get_user_record(winner_id)
            add_eggs(winner_id, pool_total, kind="fresh")
            # Nest prize eggs cannot be donated back into the nest
            winner_rec["nest_locked"] = winner_rec.get("nest_locked", 0) + pool_total

            duck_text = ""
            if prize_duck_id and prize_duck_id in duck_index:
                duck = duck_index[prize_duck_id]
                if prize_duck_id in winner_rec["collection"]:
                    duck_text = f"\nYou also won {duck['emoji']} **{duck['title']}** — (duplicate), already owned."
                else:
                    winner_rec["collection"].append(prize_duck_id)
                    duck_text = f"\nYou also won {duck['emoji']} **{duck['title']}**!"

            winner_member = guild.get_member(int(winner_id))
            if winner_member:
                try:
                    await winner_member.send(
                        f"🪺 You won the Nest! You received **{pool_total}** egg(s)!{duck_text}\n"
                        f"-# Nest-win eggs can be hatched or gifted, but can't be donated back into the nest."
                    )
                except Exception:
                    pass

            winner_label = (
                winner_member.mention
                if winner_member
                else f"<@{winner_id}>"
            )
            for discord_id in entries:
                if discord_id == winner_id:
                    continue
                loser_member = guild.get_member(int(discord_id))
                if loser_member:
                    try:
                        await loser_member.send(
                            f"🪺 The nest has been claimed by {winner_label} "
                            f"(**{pool_total}** eggs). Better luck next week!"
                        )
                    except Exception:
                        pass

        # Reset for the next cycle regardless of whether anyone entered.
        state["pool_total"] = NEST_BASELINE
        state["entries"] = {}

    # ---------- public: donate to the nest ----------

    @app_commands.command(name="nest", description="Donate eggs to the community nest for a chance to win it all.")
    @app_commands.describe(amount="How many eggs to donate")
    async def nest_cmd(self, interaction: discord.Interaction, amount: app_commands.Range[int, 1, 1000]):
        if not interaction.guild or not is_nest_enabled(str(interaction.guild.id)):
            return await interaction.response.send_message(
                "The nest is currently offline",
                ephemeral=True,
            )
        discord_id = str(interaction.user.id)
        rec = get_user_record(discord_id)
        free = donatable_egg_count(discord_id)
        locked = rec.get("nest_locked", 0)

        state = get_nest_state(str(interaction.guild.id))
        if is_nest_last_winner(state, discord_id):
            return await interaction.response.send_message(
                "Relax winner! Take this week off to give another pond member a chance.",
                ephemeral=True,
            )

        current = int((state.get("entries") or {}).get(discord_id) or 0)
        is_new = current == 0
        cap = nest_individual_cap(state, including_new=is_new)
        if current + amount > cap:
            return await interaction.response.send_message(
                f"Nest cap is **{cap}** eggs each right now "
                f"({nest_participant_count(state) + (1 if is_new else 0)} member(s) in). "
                f"You already have **{current}** — you can add **{max(0, cap - current)}** more.",
                ephemeral=True,
            )

        if free < amount:
            msg = f"You only have **{free}** egg(s) available to donate — you can't donate {amount}."
            if locked > 0:
                msg += (
                    f"\n-# You have **{locked}** nest-win egg(s) that can't go back into the nest "
                    f"(hatch or gift them instead). Total inventory: **{rec['inventory']}**."
                )
            return await interaction.response.send_message(msg, ephemeral=True)

        note = ""
        if locked > 0:
            note = f"\n-# **{locked}** nest-win egg(s) stay out of this donation."
        await interaction.response.send_message(
            f"Are you sure you wish to put **{amount}** eggs into the nest? You might lose these for good.{note}",
            view=NestConfirmView(interaction.user.id, amount),
            ephemeral=True,
        )

    @app_commands.command(
        name="gift",
        description="Send fresh eggs or a duck to someone (separate odds for each).",
    )
    @app_commands.describe(
        member="Who should receive the gift",
        eggs="How many fresh eggs to send (leave empty if gifting a duck)",
        duck="Duck to send — start typing; only ones you own (leave empty if sending eggs)",
    )
    @app_commands.autocomplete(duck=give_duck_autocomplete)
    async def gift_cmd(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        eggs: app_commands.Range[int, 1, 10000] = None,
        duck: str = None,
    ):
        if member.bot:
            return await interaction.response.send_message(
                "Bots can't receive gifts.", ephemeral=True
            )
        if member.id == interaction.user.id:
            return await interaction.response.send_message(
                "You can't gift yourself.", ephemeral=True
            )

        has_eggs = eggs is not None
        has_duck = bool(duck and duck.strip())
        if has_eggs and has_duck:
            return await interaction.response.send_message(
                "Pick **either** eggs **or** a duck — not both in one gift.",
                ephemeral=True,
            )
        if not has_eggs and not has_duck:
            return await interaction.response.send_message(
                "Provide **eggs** (amount) or **duck** (name).",
                ephemeral=True,
            )

        # ----- Eggs path (accept/decline DM + spill on open) -----
        if has_eggs:
            discord_id = str(interaction.user.id)
            rec = get_user_record(discord_id)
            fresh = int(rec.get("inventory_fresh") or 0)
            if fresh < eggs:
                return await interaction.response.send_message(
                    f"You only have **{fresh}** fresh egg(s) — rotten/error eggs can't be gifted.",
                    ephemeral=True,
                )
            egg_word = "egg" if eggs == 1 else "eggs"
            return await interaction.response.send_message(
                f"Offer **{eggs}** {egg_word} to {member.mention}?\n"
                f"-# They get a DM to Accept or Decline. Some may spill on open "
                f"(up to ~30%). Decline or 48h timeout returns your eggs in full.",
                view=GiftConfirmView(interaction.user.id, member.id, eggs),
                ephemeral=True,
            )

        # ----- Duck path (weather fortune; fail = runs away) -----
        if not interaction.guild:
            return await interaction.response.send_message(
                "Duck gifts can only be used in a server.", ephemeral=True
            )
        guild_id = str(interaction.guild.id)
        if not duck_config.get(guild_id, {}).get("duck_giving_enabled", False):
            return await interaction.response.send_message(
                "Duck giving is currently **off**. A staff member can enable it in `/editor`.",
                ephemeral=True,
            )

        giver_id = str(interaction.user.id)
        target_id = str(member.id)
        giver = get_user_record(giver_id)
        target = get_user_record(target_id)

        duck_id = slugify(duck)
        if duck_id not in giver.get("collection", []):
            return await interaction.response.send_message(
                f"You don't own a duck matching **{duck}** — pick one of the suggestions as you type.",
                ephemeral=True,
            )
        if duck_id in target.get("collection", []):
            return await interaction.response.send_message(
                f"{member.display_name} already owns that duck — no duplicates allowed.",
                ephemeral=True,
            )
        if winter_is_no_gift_duck(duck_id):
            return await interaction.response.send_message(
                "That duck is bound by winter magic — it **cannot** be gifted "
                "(even with Santa).",
                ephemeral=True,
            )

        duck_info = duck_index.get(duck_id)
        duck_title = duck_info["title"] if duck_info else duck
        duck_emoji = duck_info["emoji"] if duck_info else "🦆"

        # Remove from giver first (and favorites)
        giver["collection"] = [d for d in giver.get("collection", []) if d != duck_id]
        favs = giver.get("favorites") or []
        if duck_id in favs:
            giver["favorites"] = [d for d in favs if d != duck_id]

        env = await ensure_environment_for_today()
        fortune_name, success_rate = give_fortune_for_drop_chance(
            float(env.get("drop_chance_percent") or 10)
        )
        # Santa: 100% duck gift success for the status holder
        if is_pond_perk("santa", giver_id):
            success_rate = 1.0
            fortune_name = "Santa"
        fortune_line = f"🧧 The pond reads: **{fortune_name}**"

        if random.random() < success_rate:
            if duck_id not in target.get("collection", []):
                target.setdefault("collection", []).append(duck_id)
            award_karma(giver_id, 5)
            await save_duck_state()
            return await interaction.response.send_message(
                f"{duck_emoji} **{duck_title}** made it to {member.mention}!\n-# {fortune_line}",
            )

        award_karma(giver_id, 1)
        await save_duck_state()
        await interaction.response.send_message(
            f"{duck_emoji} **{duck_title}** ran away and is gone… "
            f"{interaction.user.mention} lost it, {member.mention} never got it.\n"
            f"-# {fortune_line}",
        )

    # ---------- public: view pool / index / collection ----------

    @app_commands.command(name="weather", description="Check today's egg-drop odds and eggs per drop.")
    async def weather_cmd(self, interaction: discord.Interaction):
        # Defer immediately — ensure_environment may hit the DB and Discord
        # expires interactions after ~3s (Unknown interaction / 10062).
        await interaction.response.defer()
        env = await ensure_environment_for_today()
        chance = env["drop_chance_percent"]
        egg_count = env.get("egg_count", 5)
        egg_word = "egg" if egg_count == 1 else "eggs"

        fortune_name, _ = give_fortune_for_drop_chance(float(chance))
        fortune_line = f"🧧 The pond reads: **{fortune_name}**"
        eggs_line = f"🪺 Eggs per Drop Today: **{egg_count}** {egg_word}"
        drop_line = f"{egg_emoji('fresh')} Drop Chance: **{chance:g}%** per check"

        footer = None
        color = discord.Color.blue()

        if is_error_mode():
            lines = [
                "# ⚠️ Error - Connection Issues",
                drop_line,
                eggs_line,
                fortune_line,
                f"🪲 Admin: Error odds **{ERROR_WEIGHT} > {ERROR_WEIGHT_EVENT}**",
            ]
            color = discord.Color.from_str("#000000")
            footer = "📶 Attempting to reconnect.."
        elif is_winter_event():
            lines = [
                "# ❄️ Winter Snowstorm",
                drop_line,
                eggs_line,
                fortune_line,
                "",
                (
                    f"-# ⚪️ Snowball on drops · /santa to join · /snowstorm for stats"
                    f" · Drops **{WINTER_MIN_CHANCE:g}–{WINTER_MAX_CHANCE:g}%**"
                    f" · Eggs **{WINTER_EGG_MIN}–{WINTER_EGG_MAX}**"
                ),
            ]
            color = discord.Color.from_str("#A5F2F3")
            footer = "Naughty vs Nice"
        else:
            if chance <= 8:
                label = "🌦️ Calm"
            elif chance <= 11:
                label = "🌤️ Active"
            elif chance <= 13:
                label = "⚡ Energetic"
            else:
                label = "🌩️ Frenzy"
            lines = [
                f"# {label}",
                drop_line,
                eggs_line,
                fortune_line,
            ]
            color = discord.Color.blue()

        # Purge overlays a single line + forced red; does not replace the rest
        if is_purge_mode():
            # Insert purge line directly under the title (# line)
            if lines and lines[0].startswith("#"):
                lines.insert(1, "-# ☠️ Purge Mode - Stealing Enabled ☠️")
            else:
                lines.insert(0, "-# ☠️ Purge Mode - Stealing Enabled ☠️")
            color = discord.Color.from_str("#FF0000")

        embed = discord.Embed(description="\n".join(lines), color=color)
        if footer:
            embed.set_footer(text=footer)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="hatchpool", description="View the current earnable duck pool.")
    async def hatchpool(self, interaction: discord.Interaction):
        active_ids = [d for d, v in duck_index.items() if v["active"] and not v.get("is_error")]
        owned_ids = set(get_user_record(str(interaction.user.id)).get("collection", []))
        content = format_grouped_plain(active_ids, owned_ids) or "The pool is currently empty."
        embed = discord.Embed(description=content, color=discord.Color.gold())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="archive", description="Browse past series and see which ducks you're missing.")
    async def archive_cmd(self, interaction: discord.Interaction):
        keys = archive_visible_series_keys()
        if not keys:
            return await interaction.response.send_message(
                "No series are in the archive yet.",
                ephemeral=True,
            )
        view = ArchiveBrowserView(interaction.user.id, keys)
        await interaction.response.send_message(
            embed=view.build_embed(), view=view, ephemeral=True
        )

    @app_commands.command(name="index", description="Staff: browse ducks by series / sorting tray.")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def index_cmd(self, interaction: discord.Interaction):
        if not duck_index:
            return await interaction.response.send_message(
                "No ducks have been added yet.", ephemeral=True
            )
        view = IndexBrowserView()
        await interaction.response.send_message(
            embed=view.build_embed(), view=view, ephemeral=True
        )

    @app_commands.command(name="collection", description="View your (or someone else's) duck collection.")
    @app_commands.describe(member="Whose collection to view")
    async def collection_cmd(self, interaction: discord.Interaction, member: discord.Member = None):
        target = member or interaction.user
        role_color = target.color if target.color.value != 0 else discord.Color.teal()
        view = CollectionBrowserView(target.id, target.display_name, role_color)
        await interaction.response.send_message(embed=view.build_embed(), view=view)

    @app_commands.command(name="fav", description="View and edit your favorite ducks.")
    async def fav_cmd(self, interaction: discord.Interaction):
        discord_id = str(interaction.user.id)
        color = (
            interaction.user.color
            if isinstance(interaction.user, discord.Member) and interaction.user.color.value
            else discord.Color.blurple()
        )
        await interaction.response.send_message(
            embed=build_fav_embed(discord_id, interaction.user.display_name, color),
            view=FavMenuView(interaction.user.id),
            ephemeral=True,
        )

    @app_commands.command(
        name="give",
        description="Alias of /gift — send fresh eggs or a duck.",
    )
    @app_commands.describe(
        member="Who should receive the gift",
        eggs="Fresh eggs to send (leave empty if gifting a duck)",
        duck="Duck to send (leave empty if sending eggs)",
    )
    @app_commands.autocomplete(duck=give_duck_autocomplete)
    async def give_cmd(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        eggs: app_commands.Range[int, 1, 10000] = None,
        duck: str = None,
    ):
        # Same handler as /gift
        await self.gift_cmd.callback(self, interaction, member, eggs, duck)

    @app_commands.command(name="inventory", description="Check how many eggs you have in storage.")
    async def duckinventory_cmd(self, interaction: discord.Interaction):
        discord_id = str(interaction.user.id)
        rec = get_user_record(discord_id)

        locked = rec.get("nest_locked", 0)
        free = donatable_egg_count(discord_id)
        fresh_n = int(rec.get("inventory_fresh") or 0)
        rotten_n = int(rec.get("inventory_rotten") or 0)
        error_n = int(rec.get("inventory_error") or 0)
        frozen_n = int(rec.get("inventory_frozen") or 0)
        total = rec["inventory"]
        egg_lines = (
            f"{egg_emoji('fresh')} **Fresh: {fresh_n}**\n"
            f"{egg_emoji('rotten')} **Rotten: {rotten_n}**\n"
        )
        if error_n > 0:
            egg_lines += f"{egg_emoji('error')} **Error: {error_n}**\n"
        if frozen_n > 0 or is_winter_event():
            egg_lines += f"{egg_emoji('frozen')} **Frozen: {frozen_n}**\n"
        description = (
            f"## {egg_emoji('fresh')} You have **{total}** egg(s) stored\n"
            f"{egg_lines}"
            f"> **😇 Karma: {rec.get('karma', 0)}/{KARMA_PER_EGG}**\n"
        )
        if locked > 0:
            description += (
                f"> -# 🔒 **{locked}** from nest wins (hatch/gift only · "
                f"**{free}** free to donate)\n"
            )

        if interaction.guild:
            guild_id = str(interaction.guild.id)
            nest = get_nest_state(guild_id)
            description += f"> -# 🪺 Nest: {nest['pool_total']}\n"

            my_entries = int(nest["entries"].get(discord_id, 0) or 0)
            cap = nest_individual_cap(nest)
            description += f"> -# 🎟️ Entries: {my_entries}/{cap}\n"
            if my_entries > 0:
                description += f"> -# 🗓️ Deadline: {format_nest_countdown()}\n"

        user = interaction.user
        role_color = user.color if isinstance(user, discord.Member) and user.color.value != 0 else discord.Color.blurple()
        color = role_color
        embed = discord.Embed(description=description.strip(), color=color)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ---------- open eggs from inventory    # ---------- open eggs from inventory ----------

    @app_commands.command(name="hatch", description="Open eggs from your inventory by type.")
    @app_commands.describe(
        type="Which eggs to hatch",
        amount='How many, or type "all" (max 300 per hatch)',
    )
    @app_commands.choices(type=[
        app_commands.Choice(name="Fresh", value="fresh"),
        app_commands.Choice(name="Rotten", value="rotten"),
        app_commands.Choice(name="Error", value="error"),
        app_commands.Choice(name="Frozen", value="frozen"),
    ])
    async def open_eggs(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str],
        amount: str,
    ):
        if interaction.guild:
            gid = str(interaction.guild.id)
            if not duck_config.get(gid, {}).get("hatch_enabled", True):
                return await interaction.response.send_message(
                    "🐣 Hatching is currently **off** on this server.",
                    ephemeral=True,
                )
        await interaction.response.defer()
        discord_id = str(interaction.user.id)
        rec = get_user_record(discord_id)
        egg_kind = type.value  # fresh | rotten | error | frozen
        # Frozen option is for the winter event; leftover frozen eggs remain hatchable after
        if egg_kind == "frozen" and not is_winter_event() and int(rec.get("inventory_frozen") or 0) < 1:
            return await interaction.followup.send(
                f"{egg_emoji('frozen')} **Frozen** eggs are only available during the winter event."
            )
        available = _inventory_count_for_kind(rec, egg_kind)
        em = egg_emoji(egg_kind)

        raw = amount.strip().lower()
        capped = False
        if raw == "all":
            hatch_count = available
            if hatch_count < 1:
                return await interaction.followup.send(
                    f"You don't have any {em} **{egg_kind}** eggs to hatch."
                )
        else:
            try:
                hatch_count = int(raw)
                if hatch_count < 1:
                    raise ValueError
            except ValueError:
                return await interaction.followup.send(
                    'Amount must be a whole number of at least 1, or **all**.'
                )
            if available < hatch_count:
                return await interaction.followup.send(
                    f"You only have **{available}** {em} **{egg_kind}** egg(s) — "
                    f"you can't open {hatch_count}."
                )

        if hatch_count > MAX_HATCH_PER_COMMAND:
            hatch_count = MAX_HATCH_PER_COMMAND
            capped = True

        pre_existing = set(rec["collection"])

        results = []
        error_eggs_got = 0
        yearbook_hatches = 0
        for _ in range(hatch_count):
            spent = try_spend_one_egg_of_kind(discord_id, egg_kind)
            if spent is None:
                break
            skip_yb = spent == "fresh_nest"
            # Nest-won eggs never get the duplicate bonus. Fresh otherwise always can,
            # even if the previous hatch was frozen. Rotten never can.
            result = resolve_hatch(
                discord_id,
                egg_kind=egg_kind,
                skip_yearbook=skip_yb,
                skip_bonus=skip_yb,
            )
            if result is None:
                add_eggs(discord_id, 1, kind=egg_kind)
                break
            results.append(result)
            if not skip_yb:
                yearbook_hatches += 1
            if result.get("error_egg_gained"):
                error_eggs_got += 1

        if results:
            if yearbook_hatches:
                yb_add_hatched(discord_id, yearbook_hatches)
            grant_rewind_from_hatch(discord_id, len(results))

        await save_duck_state()

        if not results:
            if egg_kind == "error":
                return await interaction.followup.send(
                    "No ERROR ducks are active in the pool right now — nothing could be hatched."
                )
            if egg_kind == "frozen":
                return await interaction.followup.send(
                    "No winter ducks are in the frozen pool right now — nothing could be hatched."
                )
            return await interaction.followup.send(
                "The pool is currently empty — nothing could be hatched."
            )

        grouped = {}
        for r in results:
            g = grouped.setdefault(r["duck_id"], {
                "emoji": r["emoji"], "title": r["title"], "rarity": r["rarity"],
                "count": 0, "bonus_eggs": 0, "dupe_eggs": 0,
            })
            g["count"] += 1
            if r["bonus_egg"]:
                g["bonus_eggs"] += 1
            g["dupe_eggs"] += int(r.get("dupe_eggs") or 0)

        lines = [f"{em} Opened **{len(results)}** {egg_kind} egg(s):"]
        if capped:
            left = _inventory_count_for_kind(get_user_record(discord_id), egg_kind)
            lines.append(
                f"-# Capped at **{MAX_HATCH_PER_COMMAND}** per hatch "
                f"(**{left}** {egg_kind} still in inventory)."
            )
        for duck_id, g in grouped.items():
            bonus = f" · 🍀+{g['bonus_eggs']} bonus egg(s)" if g["bonus_eggs"] else ""
            if g.get("dupe_eggs"):
                bonus += f" · 🪺+{g['dupe_eggs']} fresh from duplicate(s)"
            err_mark = " 💢" if duck_index.get(duck_id, {}).get("is_error") else ""
            entry = (
                f"{g['emoji']} {g['title']} (x{g['count']}) — "
                f"{RARITY_DISPLAY[g['rarity']]}{err_mark}{bonus}"
            )
            if duck_id in pre_existing:
                lines.append(f"-# {entry}")
            else:
                lines.append(f"**{entry} (NEW)**")

        if error_eggs_got:
            inv_e = get_user_record(discord_id).get("inventory_error", 0)
            lines.append(
                f"{egg_emoji('error')} **{error_eggs_got}** error egg(s) found · "
                f"Error eggs: **{inv_e}**"
            )

        await interaction.followup.send("\n".join(lines))


    # ---------- Yearbook + Rewind public/staff commands ----------

    @app_commands.command(name="ybe", description="Staff: configure Yearbook (works while disabled).")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ybe_cmd(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("Server only.", ephemeral=True)
        view = YearbookAdminView(interaction.guild)
        await interaction.response.send_message(
            embed=view.build_embed(), view=view, ephemeral=True
        )

    @app_commands.command(name="perks", description="Pond status perks, curses, and your eligibility.")
    async def perks_cmd(self, interaction: discord.Interaction):
        uid = str(interaction.user.id)
        emb = build_perks_embed(uid)
        await interaction.response.send_message(
            embed=emb,
            view=PerksMenuView(interaction.user.id),
            ephemeral=True,
        )

    @app_commands.command(name="yearbook", description="View live competitive Yearbook standings.")
    async def yearbook_cmd(self, interaction: discord.Interaction):
        if not is_yearbook_enabled():
            return await interaction.response.send_message(
                "Yearbook isn't running right now.", ephemeral=True
            )
        ensure_yearbook_week()
        lines = ["# 📖 Pond Yearbook", ""]
        for key, title, desc in YEARBOOK_COMPETITIVE:
            best_uid, best_n = None, -1
            for uid, st in (yearbook_state.get("stats") or {}).items():
                if uid in (yearbook_state.get("disqualified") or []):
                    continue
                n = int(st.get({"shell_breaker": "hatched", "pond_provider": "earned",
                                "good_egg": "karma", "lucky_duck": "luck"}[key]) or 0)
                if n > best_n:
                    best_n, best_uid = n, uid
            if best_uid and best_n > 0:
                lines.append(f"**{title}** — <@{best_uid}> · **{best_n}**")
            else:
                lines.append(f"**{title}** — —")
            lines.append(f"-# {desc}")
        lines.append("")
        lines.append("## Nomination categories")
        titles = yearbook_state.get("nominate_titles") or []
        if not titles:
            lines.append("-# Rolling… try again in a moment.")
        else:
            for t in titles:
                lines.append(f"**{t['title']}**")
                lines.append(f"-# {t['line']}")
        lines.append("")
        lines.append("-# Use `/nominate` to cast your ballot (standings stay secret until results).")
        embed = discord.Embed(description="\n".join(lines), color=discord.Color.purple())
        embed.set_footer(text=yearbook_week_range_footer())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="nominate", description="Cast your weekly Yearbook ballot (4 nominees).")
    async def nominate_cmd(self, interaction: discord.Interaction):
        if not is_yearbook_enabled():
            return await interaction.response.send_message(
                "Yearbook isn't running right now.", ephemeral=True
            )
        if not interaction.guild:
            return await interaction.response.send_message("Server only.", ephemeral=True)
        ensure_yearbook_week()
        uid = str(interaction.user.id)
        if uid in (yearbook_state.get("disqualified") or []):
            return await interaction.response.send_message(
                "You're disqualified from Yearbook participation.", ephemeral=True
            )
        if (yearbook_state.get("ballots") or {}).get(uid):
            return await interaction.response.send_message(
                "You already submitted a ballot this week.", ephemeral=True
            )
        msgs = int(_yb_stat(uid).get("msgs") or 0)
        if msgs < YEARBOOK_MSG_REQUIREMENT:
            return await interaction.response.send_message(
                f"You need **{YEARBOOK_MSG_REQUIREMENT}** qualifying messages this week to nominate.\n"
                f"**{msgs}/{YEARBOOK_MSG_REQUIREMENT}** so far.",
                ephemeral=True,
            )
        titles = yearbook_state.get("nominate_titles") or []
        if len(titles) < 4:
            yearbook_state["nominate_titles"] = pick_yearbook_titles(4)
            titles = yearbook_state["nominate_titles"]
        cat_lines = []
        for t in titles[:4]:
            cat_lines.append(f"## {t['title']}")
            cat_lines.append(f"-# {t.get('line') or ''}")
        body = (
            "Pick **4 different members** — one for each category.\n"
            "-# No self-nominations. One ballot per week.\n\n"
            + "\n".join(cat_lines)
        )
        await interaction.response.send_message(
            body,
            view=NominateBallotView(interaction.user.id, titles),
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(DuckCog(bot))


# ---- Yearbook UI helpers (admin + nominate ballot) ----

class NominateBallotView(discord.ui.View):
    def __init__(self, owner_id: int, titles: list):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.titles = titles[:4]
        self.picks: dict[str, int] = {}  # title -> user_id

        for i, t in enumerate(self.titles):
            sel = discord.ui.UserSelect(
                placeholder=f"{t['title'][:80]}",
                min_values=1,
                max_values=1,
                row=i,
                custom_id=f"yb_nom_{i}",
            )
            sel.callback = self._make_cb(t["title"])
            self.add_item(sel)

        done = discord.ui.Button(label="Submit ballot", style=discord.ButtonStyle.success, row=4)
        done.callback = self.submit
        self.add_item(done)

    def _make_cb(self, title: str):
        async def cb(interaction: discord.Interaction):
            if interaction.user.id != self.owner_id:
                return await interaction.response.send_message("Not your ballot.", ephemeral=True)
            uid = int(interaction.data["values"][0])
            self.picks[title] = uid
            await interaction.response.defer()
        return cb

    async def submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            return await interaction.response.send_message("Not your ballot.", ephemeral=True)
        if len(self.picks) < len(self.titles):
            return await interaction.response.send_message(
                "Pick someone for every category first.", ephemeral=True
            )
        vals = list(self.picks.values())
        if len(set(vals)) != len(vals):
            return await interaction.response.send_message(
                "You can't nominate the same person for multiple categories.", ephemeral=True
            )
        if interaction.user.id in vals:
            return await interaction.response.send_message(
                "You can't nominate yourself.", ephemeral=True
            )
        uid = str(interaction.user.id)
        if (yearbook_state.get("ballots") or {}).get(uid):
            return await interaction.response.send_message(
                "You already submitted this week.", ephemeral=True
            )
        votes = yearbook_state.setdefault("votes", {})
        now = time.time()
        for title, nominee in self.picks.items():
            nid = str(nominee)
            if nid in (yearbook_state.get("disqualified") or []):
                continue
            seat = votes.setdefault(title, {})
            entry = seat.setdefault(nid, {"count": 0, "first_at": now, "voters": []})
            if uid in entry["voters"]:
                continue
            entry["voters"].append(uid)
            entry["count"] = int(entry["count"]) + 1
            if entry["count"] == 1:
                entry["first_at"] = now
        yearbook_state.setdefault("ballots", {})[uid] = True
        add_eggs(uid, YEARBOOK_BALLOT_REWARD, kind="fresh")
        await save_duck_state()
        await interaction.response.edit_message(
            content=f"✅ Ballot in! **+{YEARBOOK_BALLOT_REWARD}** eggs for voting.",
            view=None,
        )
        # Personal log DM
        try:
            log_lines = ["# 📖 Your Yearbook ballot", ""]
            for t in self.titles:
                title = t["title"]
                nominee = self.picks.get(title)
                if nominee:
                    log_lines.append(f"**{title}** → <@{nominee}>")
                    if t.get("line"):
                        log_lines.append(f"-# {t['line']}")
            log_lines.append("")
            log_lines.append(f"-# +{YEARBOOK_BALLOT_REWARD} eggs · one ballot per week")
            emb = discord.Embed(
                description="\n".join(log_lines),
                color=discord.Color.purple(),
            )
            await interaction.user.send(embed=emb)
        except Exception:
            pass


class YearbookAdminView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=180)
        self.guild = guild

    def build_embed(self) -> discord.Embed:
        yb = yearbook_state
        duck = duck_index.get(yb.get("winner_duck_id") or "")
        duck_s = f"{duck['emoji']} {duck['title']}" if duck else "— not set —"
        lines = [
            f"# 📖 Yearbook config",
            f"**Enabled:** {'Yes' if yb.get('enabled') else 'No (commands hidden from members when off)'}",
            f"**Channel:** {('<#' + str(yb['channel_id']) + '>') if yb.get('channel_id') else '— not set —'}",
            f"**Log channel:** {('<#' + str(yb['log_channel_id']) + '>') if yb.get('log_channel_id') else '— not set —'}",
            f"**Role:** {('<@&' + str(yb['role_id']) + '>') if yb.get('role_id') else '— not set —'}",
            f"**Winner duck:** {duck_s}",
            f"**Eggs per seat:** **{int(yb.get('winner_eggs') or 500)}**",
            f"**Disqualified:** {len(yb.get('disqualified') or [])}",
            f"**Week:** `{yb.get('week_id') or '—'}`",
        ]
        return discord.Embed(description="\n".join(lines), color=discord.Color.purple())

    @discord.ui.button(label="Toggle ON/OFF", style=discord.ButtonStyle.primary, emoji="📖")
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        yearbook_state["enabled"] = not bool(yearbook_state.get("enabled"))
        if yearbook_state["enabled"]:
            # Fold any partial week into the next full Monday cycle
            yearbook_state["carry_next_monday"] = True
            yearbook_state["enabled_at"] = time.time()
            ensure_yearbook_week()
        else:
            # Reset used-title history on disable
            yearbook_state["used_titles"] = []
            yearbook_state["nominate_titles"] = []
            yearbook_state["votes"] = {}
            yearbook_state["ballots"] = {}
            yearbook_state["stats"] = {}
            yearbook_state["week_id"] = None
            yearbook_state["carry_next_monday"] = False
            yearbook_state["hold_stats_until_payout"] = False
            yearbook_state["enabled_at"] = None
        await save_duck_state()
        # Re-sync slash visibility: members only see nominate/yearbook when on
        try:
            if interaction.guild:
                await interaction.client.tree.sync(guild=interaction.guild)
        except Exception as e:
            print(f"[yearbook] tree sync: {e}")
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        on = yearbook_state["enabled"]
        extra = (
            "\n-# First Monday after enable **carries** stats into the next week (no early payout)."
            if on else ""
        )
        await interaction.followup.send(
            f"Yearbook is now **{'ON' if on else 'OFF'}**.{extra}",
            ephemeral=True,
        )

    @discord.ui.button(label="Set channel", style=discord.ButtonStyle.secondary)
    async def set_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Pick the yearbook channel:",
            view=YearbookChannelPickView(self),
            ephemeral=True,
        )

    @discord.ui.button(label="Set role", style=discord.ButtonStyle.secondary)
    async def set_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(YearbookRoleModal(self))

    @discord.ui.button(label="Set winner duck", style=discord.ButtonStyle.secondary)
    async def set_duck(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(YearbookDuckModal(self))

    @discord.ui.button(label="Disqualify member", style=discord.ButtonStyle.danger, row=1)
    async def dq(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(YearbookDQModal(self))

    @discord.ui.button(label="Force resolve now", style=discord.ButtonStyle.danger, emoji="📖", row=1)
    async def force_resolve(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Pay out current stats/votes immediately (recovery / manual close)."""
        if not yearbook_state.get("enabled"):
            return await interaction.response.send_message(
                "Yearbook is OFF — turn it on first.", ephemeral=True
            )
        stats_n = len(yearbook_state.get("stats") or {})
        votes_n = sum(len(v) for v in (yearbook_state.get("votes") or {}).values())
        await interaction.response.defer(ephemeral=True)
        cog = interaction.client.get_cog("DuckCog")
        if cog is None:
            return await interaction.followup.send("Duck cog not loaded.", ephemeral=True)
        try:
            await cog.resolve_yearbook_week(force=True)
        except Exception as e:
            return await interaction.followup.send(f"Resolve failed: `{e}`", ephemeral=True)
        winners = yearbook_state.get("last_winners") or []
        await interaction.followup.send(
            f"📖 Forced resolve complete.\n"
            f"-# Had **{stats_n}** scored member(s), **{votes_n}** nomination entr(y/ies).\n"
            f"-# **{len(winners)}** seat result(s) written. Board updated if channel is set.",
            ephemeral=True,
        )

    @discord.ui.button(label="Refresh board", style=discord.ButtonStyle.secondary, emoji="🔄", row=1)
    async def refresh_board(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Rebuild seat embeds only — keeps last_winners names."""
        await interaction.response.defer(ephemeral=True)
        try:
            status = await publish_yearbook_board(interaction.client)
        except Exception as e:
            return await interaction.followup.send(f"Board refresh failed: `{e}`", ephemeral=True)
        await interaction.followup.send(f"🔄 {status}", ephemeral=True)

    @discord.ui.button(label="Update banner", style=discord.ButtonStyle.secondary, emoji="🖼️", row=1)
    async def update_banner(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Swap the header image only — does not clear winner names."""
        await interaction.response.defer(ephemeral=True)
        try:
            status = await update_yearbook_banner(interaction.client)
        except Exception as e:
            return await interaction.followup.send(f"Banner update failed: `{e}`", ephemeral=True)
        await interaction.followup.send(f"🖼️ {status}", ephemeral=True)

    @discord.ui.button(label="Repost stack", style=discord.ButtonStyle.secondary, emoji="📌", row=2)
    async def repost_stack(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Banner + embeds, correct order. Keeps last_winners names."""
        await interaction.response.defer(ephemeral=True)
        try:
            status = await repost_yearbook_stack(interaction.client)
        except Exception as e:
            return await interaction.followup.send(f"Repost failed: `{e}`", ephemeral=True)
        await interaction.followup.send(f"📌 {status}", ephemeral=True)

    @discord.ui.button(label="Manual winner", style=discord.ButtonStyle.primary, emoji="✋", row=2)
    async def manual_winner(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Pick a **seat**, then a **member**. They get eggs + duck + role, and the board refreshes.",
            view=YearbookManualWinnerView(interaction.guild),
            ephemeral=True,
        )

    @discord.ui.button(label="Set log channel", style=discord.ButtonStyle.secondary, emoji="📋", row=3)
    async def set_log_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = discord.ui.View(timeout=120)
        sel = discord.ui.ChannelSelect(
            placeholder="Yearbook staff log channel",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )

        async def picked(inter: discord.Interaction):
            yearbook_state["log_channel_id"] = int(inter.data["values"][0])
            await save_duck_state()
            await inter.response.edit_message(
                content=f"Log channel set to <#{yearbook_state['log_channel_id']}>.",
                view=None,
            )

        sel.callback = picked
        view.add_item(sel)
        await interaction.response.send_message(
            "Pick a channel for the plain winners log (recovery copy):",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="Post log now", style=discord.ButtonStyle.secondary, emoji="📝", row=3)
    async def post_log_now(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        status = await post_yearbook_log(
            interaction.client,
            note="Manual log dump from /ybe",
        )
        await interaction.followup.send(f"📋 {status}", ephemeral=True)


class YearbookManualWinnerView(discord.ui.View):
    """Staff: assign a yearbook seat to a member (missed week recovery)."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=300)
        self.guild = guild
        self.seat_title: str | None = None
        self.seat_line: str = ""
        self.seat_kind: str = "manual"
        seats = yearbook_all_seats()
        options = []
        for s in seats:
            label = s["title"][:100]
            desc = (s.get("line") or s.get("kind") or "")[:100]
            options.append(discord.SelectOption(label=label, value=s["title"], description=desc or None))
        seat_sel = discord.ui.Select(
            placeholder="Yearbook seat",
            options=options[:25],
            min_values=1,
            max_values=1,
            row=0,
        )
        seat_sel.callback = self.on_seat
        self.add_item(seat_sel)
        user_sel = discord.ui.UserSelect(
            placeholder="Winner",
            min_values=1,
            max_values=1,
            row=1,
        )
        user_sel.callback = self.on_user
        self.add_item(user_sel)

    async def on_seat(self, interaction: discord.Interaction):
        title = interaction.data["values"][0]
        self.seat_title = title
        for s in yearbook_all_seats():
            if s["title"] == title:
                self.seat_line = s.get("line") or ""
                self.seat_kind = s.get("kind") or "manual"
                break
        await interaction.response.defer()

    async def on_user(self, interaction: discord.Interaction):
        if not self.seat_title:
            return await interaction.response.send_message(
                "Pick a **seat** first, then the member.", ephemeral=True
            )
        uid = interaction.data["values"][0]
        member = interaction.guild.get_member(int(uid)) if interaction.guild else None
        if member is None or member.bot:
            return await interaction.response.send_message(
                "Pick a real (non-bot) member.", ephemeral=True
            )
        await interaction.response.defer(ephemeral=True)
        try:
            w = await grant_yearbook_manual_winner(
                interaction.client,
                user_id=str(member.id),
                title=self.seat_title,
                line=self.seat_line,
                kind=self.seat_kind,
            )
            status = await publish_yearbook_board(interaction.client)
            log_status = await post_yearbook_log(
                interaction.client,
                note=f"Manual: {self.seat_title}",
            )
        except Exception as e:
            return await interaction.followup.send(f"Failed: `{e}`", ephemeral=True)
        eggs = int(w.get("eggs_awarded") or 500)
        await interaction.followup.send(
            f"✅ **{self.seat_title}** → {member.mention} (**+{eggs}** eggs, nest-locked).\n"
            f"-# {status}\n-# {log_status}",
            ephemeral=True,
        )


class YearbookChannelPickView(discord.ui.View):
    def __init__(self, parent: YearbookAdminView):
        super().__init__(timeout=60)
        self.parent = parent
        sel = discord.ui.ChannelSelect(
            placeholder="Yearbook results channel",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )
        sel.callback = self.picked
        self.add_item(sel)

    async def picked(self, interaction: discord.Interaction):
        ch_id = int(interaction.data["values"][0])
        yearbook_state["channel_id"] = ch_id
        yearbook_state["message_id"] = None  # force fresh post
        await save_duck_state()
        try:
            status = await publish_yearbook_board(interaction.client, yearbook_state.get("last_winners") or [])
        except Exception as e:
            status = f"post failed: {e}"
            print(f"[yearbook] channel setup post failed: {e}")
        await interaction.response.edit_message(
            content=f"Yearbook channel set to <#{ch_id}>. {status}",
            view=None,
        )


class YearbookRoleModal(discord.ui.Modal, title="Yearbook winner role"):
    role_id = discord.ui.TextInput(label="Role ID", placeholder="Numeric role id")

    def __init__(self, parent):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        try:
            yearbook_state["role_id"] = int(str(self.role_id.value).strip())
        except ValueError:
            return await interaction.response.send_message("Invalid role id.", ephemeral=True)
        await save_duck_state()
        await interaction.response.send_message(
            f"Winner role set to <@&{yearbook_state['role_id']}>.", ephemeral=True
        )


class YearbookDuckModal(discord.ui.Modal, title="Yearbook winner duck"):
    duck_name = discord.ui.TextInput(label="Duck name / id", placeholder="As in activate")

    def __init__(self, parent):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        did = slugify(str(self.duck_name.value))
        if did not in duck_index:
            return await interaction.response.send_message("Duck not found.", ephemeral=True)
        yearbook_state["winner_duck_id"] = did
        await save_duck_state()
        d = duck_index[did]
        await interaction.response.send_message(
            f"Winner duck: {d['emoji']} **{d['title']}**", ephemeral=True
        )


class YearbookDQModal(discord.ui.Modal, title="Disqualify member"):
    user_id = discord.ui.TextInput(label="User ID", placeholder="Discord user id")

    def __init__(self, parent):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        uid = str(self.user_id.value).strip()
        dq = yearbook_state.setdefault("disqualified", [])
        if uid not in dq:
            dq.append(uid)
        await save_duck_state()
        await interaction.response.send_message(
            f"Disqualified <@{uid}> from all Yearbook participation.", ephemeral=True
        )



class PurgeAdminView(discord.ui.View):
    """Staff /purge — full moon config + manual toggle."""

    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=300)
        self.guild = guild

    def build_embed(self) -> discord.Embed:
        st = full_moon_purge_state
        ch_id = st.get("warning_channel_id")
        ch = f"<#{ch_id}>" if ch_id else "— not set —"
        ids = st.get("moon_duck_ids") or []
        duck_lines = []
        for did in ids:
            d = duck_index.get(did)
            if d:
                mark = " 🌕" if did == st.get("active_moon_duck_id") else ""
                duck_lines.append(f"{d['emoji']} **{d['title']}**{mark}")
            else:
                duck_lines.append(f"`{did}` (missing)")
        ducks_s = "\n".join(duck_lines) if duck_lines else "-# None configured"
        start, peak, end, wid = full_moon_window()
        purge_s = "ON" if is_purge_mode() else "OFF"
        lock_s = "yes (auto paused)" if st.get("manual_lock") else "no"
        lines = [
            "# ☠️ Full Moon Purge",
            f"**Status:** {purge_s} · manual lock: **{lock_s}**",
            f"**Warning channel:** {ch}",
            f"**Next/current window:** `{wid}`",
            f"-# <t:{int(start.timestamp())}:f> → <t:{int(end.timestamp())}:f>",
            "",
            "**Moon ducks (1 picked per event):**",
            ducks_s,
        ]
        return discord.Embed(description="\n".join(lines), color=discord.Color.from_str("#FF0000"))

    @discord.ui.button(label="Warning channel", style=discord.ButtonStyle.secondary, emoji="📢")
    async def set_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Pick the channel for the 1-hour purge warning:",
            view=PurgeChannelSelectView(self),
            ephemeral=True,
        )

    @discord.ui.button(label="Set ducks", style=discord.ButtonStyle.primary, emoji="🌕")
    async def set_ducks(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PurgeDucksModal(self, remove=False))

    @discord.ui.button(label="Remove ducks", style=discord.ButtonStyle.secondary, emoji="🗑️")
    async def remove_ducks(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PurgeDucksModal(self, remove=True))

    @discord.ui.button(label="Toggle purge", style=discord.ButtonStyle.danger, emoji="☠️")
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        if is_purge_mode() or full_moon_purge_state.get("manual_lock"):
            stop_purge_event()
            if not is_error_mode():
                today_str = time.strftime("%Y-%m-%d", time.gmtime())
                chance = round(
                    random.triangular(ENVIRONMENT_MIN_CHANCE, ENVIRONMENT_MAX_CHANCE, ENVIRONMENT_MIN_CHANCE), 2
                )
                environment_state["date"] = today_str
                environment_state["drop_chance_percent"] = chance
            await save_duck_state()
            await interaction.response.send_message(
                "✅ **Purge OFF** — auto full-moon rotation will resume.",
                ephemeral=True,
            )
        else:
            if is_error_mode():
                return await interaction.response.send_message(
                    "Can't enable purge while **Error Mode** is on.", ephemeral=True
                )
            _, _, _, wid = full_moon_window()
            chosen = start_purge_event(manual=True, window_id=wid)
            await save_duck_state()
            duck_s = ""
            if chosen and chosen in duck_index:
                d = duck_index[chosen]
                duck_s = f"\nMoon duck: {d['emoji']} **{d['title']}** 🌕"
            await interaction.response.send_message(
                f"☠️ **Purge ON** (manual lock — auto schedule paused).{duck_s}",
                ephemeral=True,
            )
        try:
            await interaction.followup.send(embed=self.build_embed(), view=self, ephemeral=True)
        except Exception:
            pass


class PurgeChannelSelectView(discord.ui.View):
    def __init__(self, parent: PurgeAdminView):
        super().__init__(timeout=120)
        self.parent = parent
        select = discord.ui.ChannelSelect(
            placeholder="Warning channel",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )
        select.callback = self.on_select
        self.add_item(select)

    async def on_select(self, interaction: discord.Interaction):
        ch = interaction.data["values"][0]
        full_moon_purge_state["warning_channel_id"] = int(ch)
        await save_duck_state()
        await interaction.response.edit_message(
            content=f"Warning channel set to <#{ch}>.",
            view=None,
        )


class PurgeDucksModal(discord.ui.Modal):
    def __init__(self, parent: PurgeAdminView, *, remove: bool):
        title = "Remove moon ducks" if remove else "Set moon ducks"
        super().__init__(title=title)
        self.parent = parent
        self.remove = remove
        self.titles = discord.ui.TextInput(
            label="Duck title(s)",
            style=discord.TextStyle.paragraph,
            placeholder="One per line or comma-separated",
            max_length=2000,
        )
        self.add_item(self.titles)

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.titles.value)
        titles = [t.strip() for line in raw.split("\n") for t in line.split(",")]
        titles = [t for t in titles if t]
        ids = full_moon_purge_state.setdefault("moon_duck_ids", [])
        added, removed, missing = [], [], []
        for title in titles:
            did = slugify(title)
            duck = duck_index.get(did)
            if not duck:
                missing.append(title)
                continue
            if self.remove:
                if did in ids:
                    ids.remove(did)
                    duck["clear_immune"] = False
                    if full_moon_purge_state.get("active_moon_duck_id") == did:
                        duck["active"] = False
                        full_moon_purge_state["active_moon_duck_id"] = None
                    removed.append(duck["title"])
            else:
                if did not in ids:
                    ids.append(did)
                duck["clear_immune"] = True
                # Stay out of the pool until a purge activates one
                if full_moon_purge_state.get("active_moon_duck_id") != did:
                    duck["active"] = False
                added.append(duck["title"])
        await save_duck_state()
        parts = []
        if added:
            parts.append("✅ Registered: " + ", ".join(added))
        if removed:
            parts.append("➖ Removed: " + ", ".join(removed))
        if missing:
            parts.append("⚠️ Not found: " + ", ".join(missing))
        await interaction.response.send_message(
            "\n".join(parts) or "Nothing changed.",
            ephemeral=True,
        )
