"""Multi-provider Songweaver engine for Kinthrall (Kinthrall_Songweaver addon).

Turns real-world song titles (e.g. ``!sing Enter Sandman``, ``!sing Ring of Fire``),
custom lyrics, or quiet resonance melodies into vivid dark-fantasy narration plus
server-safe, bounded UE5 spell & side-effect commands.

Supports any hosted or local AI backend via ``SONGWEAVER_PROVIDER`` (zero Kindroid
quota, zero extra pip packages beyond ``httpx``):
  - ``openrouter`` — Cloud free/hosted models (default ``openrouter/free``)
  - ``groq``       — Ultra-fast hosted open-weight models
  - ``openai``     — Any OpenAI-compatible API (xAI Grok, Venice, LM Studio, etc.)
  - ``ollama``     — Optional local models on ``http://127.0.0.1:11434``
  - ``gemini``     — Google Gemini REST API
  - ``auto``       — Auto-detects from configured ``.env`` variables, with offline fallback
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
import sys
import time
from typing import Any, Iterable, Literal

import httpx

logger = logging.getLogger("conan_kindroid_bridge.songweaver")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

PROVIDER_DEFAULTS: dict[str, tuple[str, str]] = {
    "openrouter": (
        "https://openrouter.ai/api/v1/chat/completions",
        "openrouter/free",
    ),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "llama-3.3-70b-versatile"),
    "openai": ("https://api.x.ai/v1/chat/completions", "grok-3-mini"),
    "ollama": ("http://127.0.0.1:11434/v1/chat/completions", "dolphin-llama3:8b"),
    "gemini": (GEMINI_API_BASE, "gemini-2.5-flash"),
}

# ---------------------------------------------------------------------------
# Instrument & Voice-Casting Inventory Detection
# ---------------------------------------------------------------------------

LUTE_KEYWORDS: tuple[str, ...] = (
    "fendson vintage resonator",
    "fendson",
    "vintage resonator",
    "songweaver's lute",
    "songweavers lute",
    "songweaver lute",
    "lute",
    "laute",
    "lyre",
    "leier",
    "harp",
    "harfe",
    "fiddle",
    "flute",
    "flöte",
)

RESONANCE_KEYWORDS: tuple[str, ...] = (
    "resonance stone",
    "resonanzstein",
    "voice charm",
    "singing stone",
    "resonator stone",
)

_PLAYER_SING_RE = re.compile(
    r"^\s*(?:[!/?]sing\b|♪|♫|\[sing\s*:)\s*(?P<song>.+?)\s*\]?\s*$",
    re.IGNORECASE,
)


def has_lute_in_inventory(inventory: Iterable[str]) -> bool:
    """Return True if *inventory* contains a Songweaver's Lute or compatible instrument."""
    for raw in inventory:
        low = str(raw).strip().lower()
        if not low:
            continue
        if any(kw in low for kw in LUTE_KEYWORDS):
            return True
    return False


def has_resonance_stone(inventory: Iterable[str]) -> bool:
    """Return True if *inventory* contains a Resonance Stone for voice-only casting."""
    for raw in inventory:
        low = str(raw).strip().lower()
        if not low:
            continue
        if any(kw in low for kw in RESONANCE_KEYWORDS):
            return True
    return False


def get_caster_style(inventory: Iterable[str]) -> Literal["lute", "resonance"] | None:
    """Return ``'lute'``, ``'resonance'``, or ``None`` based on carried items."""
    if has_lute_in_inventory(inventory):
        return "lute"
    if has_resonance_stone(inventory):
        return "resonance"
    return None


def extract_player_sing_query(message: str) -> str | None:
    """Extract a song title or lyrics from Local Chat if it starts with a sing trigger.

    Recognizes:
      - ``!sing Ring of Fire``
      - ``/sing Enter Sandman``
      - ``♪ Here Comes the Sun``
      - ``[SING: Lean on Me]``
    """
    m = _PLAYER_SING_RE.match(message.strip())
    if not m:
        return None
    song = m.group("song").strip().strip('"').strip("'").strip()
    return song if song else None


def build_songweaver_prompt_section(caster_style: Literal["lute", "resonance"]) -> str:
    """Compact system-prompt tag block injected ONLY for Kins carrying a Lute or Resonance Stone."""
    if caster_style == "resonance":
        return (
            '  [SING: "Short melody or voice-knock intent"] '
            "(You carry a Resonance Stone — you may sing quietly to heal, test fire/air/stone, or knock on ancient doors; "
            "use sparingly only when truly needed, as pushing past your edge can answer sideways)\n"
        )
    return (
        '  [SING: "Song Title or brief sung lyric"] '
        "(You carry a Songweaver's Lute — you may play a real song title or melody when a situation truly calls for magic; "
        "results are unpredictable and often literal or chaotic, so use sparingly, never in casual chatter)\n"
    )


# ---------------------------------------------------------------------------
# Whitelisted, Bounded UE5 Spell Primitives
# ---------------------------------------------------------------------------

ALLOWED_EFFECT_TYPES: frozenset[str] = frozenset(
    {
        "HEAL",
        "SLEEP",
        "WIND_PUSH",
        "FLAME_LIGHT",
        "LIGHTNING",
        "FROST_FOG",
        "BUFF",
        "DOOR_TOGGLE",
        "UNLOCK_DOOR",
        "SPAWN_ITEM",
        "SPAWN_CRITTER",
        "TELEPORT_PARTY",
        "VFX_ONLY",
    }
)

ALLOWED_TARGETS: frozenset[str] = frozenset(
    {
        "CASTER",
        "ALLIES",
        "HOSTILES",
        "ALL",
        "NEARBY_DOORS",
    }
)

ALLOWED_VFX_KEYS: frozenset[str] = frozenset(
    {
        "Sparks",
        "GoldenGlow",
        "SmokePuff",
        "Whirlwind",
        "DarkChoir",
        "FireBurst",
        "FrostMist",
        "LightningFlash",
    }
)

ALLOWED_SOUNDS: frozenset[str] = frozenset(
    {
        "LYRE_UPBEAT",
        "LYRE_MYSTIC",
        "LYRE_CHAOTIC",
        "HARP_HEAL",
        "VOICE_RESONANCE",
        "GHOST_CHOIR",
    }
)

ALLOWED_BUFFS: frozenset[str] = frozenset(
    {
        "Nightvision",
        "IronLungs",
        "Enrage",
        "Drunkenness",
        "Exhaustion",
        "CorruptionRemove",
    }
)

ALLOWED_CRITTERS: frozenset[str] = frozenset(
    {
        "Rabbit",
        "Gazelle",
        "HyenaCub",
        "ShalebackHatchling",
        "Imp",
        "Goat",
    }
)

ALLOWED_ITEMS: frozenset[str] = frozenset(
    {
        # Tavern & Food
        "Ale",
        "HighlandWine",
        "Bread",
        "Honey",
        "RoastMeat",
        "Waterskin",
        # Light, Camp & Healing
        "Torch",
        "GlowingStick",
        "Wood",
        "Coal",
        "Twine",
        "AloeExtract",
        "Bandage",
        "Bindings",
        # Comical / Weird Drops
        "LotusBlossom",
        "HumanSkull",
        "Crystal",
        "RottenMeat",
        "Dung",
        "IronOre",
    }
)

ALLOWED_KEY_ITEMS: frozenset[str] = frozenset(
    {
        "SkeletonKey",
        "DungeonKey",
    }
)

ALL_SPAWNABLE_ITEMS: frozenset[str] = ALLOWED_ITEMS | ALLOWED_KEY_ITEMS

ALLOWED_OUTCOME_KINDS: frozenset[str] = frozenset(
    {
        "true",
        "literal_twist",
        "chaotic_backfire",
        "subtle_resonance",
    }
)


@dataclass(slots=True)
class SpellEffect:
    """One validated, server-safe UE5 spell primitive emitted to ``Kinthrall_Songweaver``."""

    effect_type: str
    radius_m: float = 12.0
    magnitude: float = 50.0
    target_filter: str = "ALL"
    vfx_key: str = "Sparks"
    sound_cue: str = "LYRE_MYSTIC"
    extra_param: str = ""
    dest_x: float = 0.0
    dest_y: float = 0.0
    dest_z: float = 0.0

    def clamp_and_validate(
        self,
        *,
        allow_items: bool = True,
        allow_keys: bool = True,
        allow_teleport: bool = True,
        known_locations: Iterable[str] = (),
    ) -> SpellEffect:
        """Enforce hard server-safety bounds and admin toggles on every field."""
        etype = self.effect_type.strip().upper()
        if etype not in ALLOWED_EFFECT_TYPES:
            etype = "VFX_ONLY"

        # Respect server-admin feature toggles cleanly
        if etype == "SPAWN_ITEM" and not allow_items:
            etype = "VFX_ONLY"
        elif etype == "UNLOCK_DOOR" and not allow_keys:
            etype = "DOOR_TOGGLE"
        elif etype == "TELEPORT_PARTY" and not allow_teleport:
            etype = "VFX_ONLY"

        tfilter = self.target_filter.strip().upper()
        if tfilter not in ALLOWED_TARGETS:
            tfilter = "NEARBY_DOORS" if etype in ("DOOR_TOGGLE", "UNLOCK_DOOR") else "ALL"

        vfx = self.vfx_key.strip()
        if vfx not in ALLOWED_VFX_KEYS:
            vfx = _default_vfx_for(etype)

        sound = self.sound_cue.strip().upper()
        if sound not in ALLOWED_SOUNDS:
            sound = "HARP_HEAL" if etype in ("HEAL", "TELEPORT_PARTY") else "LYRE_MYSTIC"

        radius = max(3.0, min(25.0, float(self.radius_m)))
        if etype in ("SLEEP", "WIND_PUSH", "LIGHTNING", "DOOR_TOGGLE", "UNLOCK_DOOR", "FLAME_LIGHT", "TELEPORT_PARTY"):
            radius = min(radius, 20.0)

        extra = self.extra_param.strip()
        if extra.lower() in ("none", "null", "n/a", "nil"):
            extra = ""

        if etype == "BUFF":
            if extra not in ALLOWED_BUFFS:
                extra = _match_case_insensitive(extra, ALLOWED_BUFFS) or "Nightvision"
            mag = max(10.0, min(120.0, float(self.magnitude)))  # duration seconds
        elif etype == "SPAWN_CRITTER":
            if extra not in ALLOWED_CRITTERS:
                extra = _match_case_insensitive(extra, ALLOWED_CRITTERS) or "Goat"
            mag = max(30.0, min(120.0, float(self.magnitude)))  # auto-despawn seconds
            radius = min(radius, 8.0)
        elif etype == "SPAWN_ITEM":
            pool = ALL_SPAWNABLE_ITEMS if allow_keys else ALLOWED_ITEMS
            matched_item = _match_case_insensitive(extra, pool)
            if matched_item is None:
                matched_item = "Ale" if "drink" in extra.lower() else "Crystal"
            extra = matched_item
            # Hard cap item quantity: 1 for keys, 1..3 for normal supplies
            max_qty = 1.0 if extra in ALLOWED_KEY_ITEMS else 3.0
            mag = max(1.0, min(max_qty, round(float(self.magnitude))))
            radius = min(radius, 6.0)
        elif etype == "TELEPORT_PARTY":
            loc_list = [str(loc).strip() for loc in known_locations if str(loc).strip()]
            matched_loc = _match_location_name(extra, loc_list)
            if matched_loc is None:
                # Never teleport to an unknown/hallucinated place — degrade safely to VFX
                etype = "VFX_ONLY"
                extra = ""
                mag = 50.0
            else:
                extra = matched_loc
                tfilter = "ALLIES"
                mag = 100.0
                radius = max(8.0, min(20.0, radius))
        else:
            mag = max(10.0, min(100.0, float(self.magnitude)))
            extra = extra[:48]

        return SpellEffect(
            effect_type=etype,
            radius_m=round(radius, 1),
            magnitude=round(mag, 1),
            target_filter=tfilter,
            vfx_key=vfx,
            sound_cue=sound,
            extra_param=extra,
            dest_x=self.dest_x,
            dest_y=self.dest_y,
            dest_z=self.dest_z,
        )


@dataclass(slots=True)
class SpellOutcome:
    """Complete adjudicated Songweaver result ready for UE5 + Local Chat + Kin prompts."""

    caster_name: str
    song_query: str
    caster_style: Literal["lute", "resonance"]
    outcome_kind: str
    narration: str
    side_effect_note: str
    effects: list[SpellEffect] = field(default_factory=list)
    used_fallback: bool = False


def _match_case_insensitive(raw: str, allowed: frozenset[str]) -> str | None:
    low = raw.strip().lower().replace(" ", "").replace("_", "")
    for item in allowed:
        if item.lower().replace(" ", "").replace("_", "") == low:
            return item
    return None


def _match_location_name(raw: str, known_locations: list[str]) -> str | None:
    """Match a landmark name against known locations from locations.json (exact or substring)."""
    if not raw or not known_locations:
        return None
    norm_q = re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()
    if not norm_q:
        return None
    # 1. Exact normalized match
    for loc in known_locations:
        if re.sub(r"[^a-z0-9]+", " ", loc.lower()).strip() == norm_q:
            return loc
    # 2. Substring match (e.g. "Volcano" -> "Volcano - Well of Skelos", "River" -> "Noob River")
    for loc in known_locations:
        norm_l = re.sub(r"[^a-z0-9]+", " ", loc.lower()).strip()
        if norm_q in norm_l or norm_l in norm_q:
            return loc
    return None


def _trim_cleanly(text: str, max_len: int) -> str:
    """Trim prose cleanly at a sentence or word boundary instead of mid-word."""
    s = re.sub(r"\s+", " ", text).strip()
    if len(s) <= max_len:
        return s
    window = s[:max_len]
    # Prefer the last sentence ending within the budget
    for punct in (". ", "! ", "? "):
        idx = window.rfind(punct)
        if idx >= max_len // 2:
            return window[: idx + 1].strip()
    if window.endswith((".", "!", "?")):
        return window.strip()
    sp = window.rfind(" ")
    if sp >= max_len // 2:
        return window[:sp].rstrip(",;:- ") + "..."
    return window[: max_len - 3].rstrip() + "..."


def _default_vfx_for(effect_type: str) -> str:
    return {
        "HEAL": "GoldenGlow",
        "SLEEP": "FrostMist",
        "WIND_PUSH": "Whirlwind",
        "FLAME_LIGHT": "FireBurst",
        "LIGHTNING": "LightningFlash",
        "FROST_FOG": "FrostMist",
        "BUFF": "GoldenGlow",
        "DOOR_TOGGLE": "Sparks",
        "UNLOCK_DOOR": "GoldenGlow",
        "SPAWN_ITEM": "SmokePuff",
        "SPAWN_CRITTER": "SmokePuff",
        "TELEPORT_PARTY": "GoldenGlow",
        "VFX_ONLY": "Sparks",
    }.get(effect_type, "Sparks")


# ---------------------------------------------------------------------------
# Structured JSON Schema & Prompt
# ---------------------------------------------------------------------------

_GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "outcome_kind": {
            "type": "STRING",
            "enum": ["true", "literal_twist", "chaotic_backfire", "subtle_resonance"],
        },
        "narration": {
            "type": "STRING",
            "description": (
                "1-2 vivid, concise sentences (max 220 chars) for Conan Exiles local chat "
                "describing the music/voice and the exact visual & literal effect that occurs."
            ),
        },
        "side_effect_note": {
            "type": "STRING",
            "description": (
                "Short sensory detail (max 140 chars) describing the funny, eerie, or literal "
                "side effect felt by nearby companions so they can react in character."
            ),
        },
        "effects": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "effect_type": {
                        "type": "STRING",
                        "enum": sorted(ALLOWED_EFFECT_TYPES),
                    },
                    "radius_m": {"type": "NUMBER"},
                    "magnitude": {"type": "NUMBER"},
                    "target_filter": {
                        "type": "STRING",
                        "enum": sorted(ALLOWED_TARGETS),
                    },
                    "vfx_key": {
                        "type": "STRING",
                        "enum": sorted(ALLOWED_VFX_KEYS),
                    },
                    "sound_cue": {
                        "type": "STRING",
                        "enum": sorted(ALLOWED_SOUNDS),
                    },
                    "extra_param": {"type": "STRING"},
                },
                "required": [
                    "effect_type",
                    "radius_m",
                    "magnitude",
                    "target_filter",
                    "vfx_key",
                    "sound_cue",
                    "extra_param",
                ],
            },
        },
    },
    "required": ["outcome_kind", "narration", "side_effect_note", "effects"],
}


def _build_songweaver_prompt(
    *,
    caster_name: str,
    song_query: str,
    caster_style: Literal["lute", "resonance"],
    location_label: str,
    time_of_day: str,
    nearby_allies: Iterable[str],
    nearby_objects: Iterable[str],
    recent_songs: list[str],
    repeat_fatigue: bool,
    known_locations: Iterable[str] = (),
    allow_items: bool = True,
    allow_keys: bool = True,
    allow_teleport: bool = True,
) -> str:
    allies_str = ", ".join(nearby_allies) or "None"
    objects_str = ", ".join(list(nearby_objects)[:6]) or "None"
    recent_str = ", ".join(recent_songs[-5:]) or "None"
    locs_list = [str(x).strip() for x in known_locations if str(x).strip()]
    locs_str = ", ".join(locs_list) or "None"

    if caster_style == "resonance":
        style_rules = (
            "MODE: VOICE RESONANCE (quiet, ancient, literal, grounded). "
            "The caster sings wordless melody or simple resonance without modern Earth songs. "
            "Keep magic calm, eerie, and precise (healing forward, testing flame/air/stone, unlocking doors). "
            "Use VOICE_RESONANCE or HARP_HEAL or GHOST_CHOIR sounds. Only add a sideways twist if pushed or fatigued."
        )
    else:
        style_rules = (
            "MODE: CHAOTIC BARDIC SONGWEAVING. "
            "The caster plays a song title or lyric on a lute in the brutal Hyborian Exiled Lands! "
            "Interpret the song's iconic title, themes, puns, or mood LITERALLY, creatively, and often with a "
            "funny or dramatic side effect! Do NOT quote long copyrighted lyrics — evoke the melody and literal pun. "
            "About 35% of casts land cleanly/heroically, 45% land with a witty literal twist or funny side effect, "
            "and 20% backfire comically (higher if the same song was repeated recently!)."
        )

    fatigue_line = (
        "NOTE: The caster recently repeated this exact song — the magic is bored and stubborn, "
        "so force a funny literal_twist or chaotic_backfire (never mention variables or code words in prose)."
        if repeat_fatigue
        else ""
    )

    return (
        "You are the invisible Songweaver magic adjudicator for Conan Exiles (The Exiled Lands).\n"
        f"{style_rules}\n"
        + (f"{fatigue_line}\n" if fatigue_line else "")
        + "\n"
        f"Caster: {caster_name}\n"
        f"Song / Melody: {song_query}\n"
        f"Location: {location_label} | Time: {time_of_day}\n"
        f"Nearby Allies/Companions: {allies_str}\n"
        f"Nearby Objects: {objects_str}\n"
        f"Recent Songs Cast: {recent_str}\n\n"
        "Return 1 to 3 concrete UE5 spell effects from ONLY these primitives:\n"
        "- HEAL: restores HP & cures bleed/poison (magnitude 15-80, target ALLIES/ALL/CASTER)\n"
        "- SLEEP: concussive knockout on nearby enemies (magnitude 30-95, target HOSTILES)\n"
        "- WIND_PUSH: radial push/knockback or comical stumble on caster (magnitude 20-90)\n"
        "- FLAME_LIGHT: conjures light orb or flame burst (magnitude 15-85)\n"
        "- LIGHTNING: lightning strike & shock stagger (magnitude 25-95)\n"
        "- FROST_FOG: cold mist/ground fog that chills & slows (magnitude 20-80)\n"
        "- BUFF: extra_param MUST be one of [Nightvision, IronLungs, Enrage, Drunkenness, Exhaustion, CorruptionRemove]; magnitude = seconds (15-90)\n"
        "- DOOR_TOGGLE: pops open or shuts nearby doors/gates (target NEARBY_DOORS)\n"
        + (
            "- UNLOCK_DOOR: unlocks & opens nearby locked/dungeon doors or conjures a SkeletonKey if key-gated (target NEARBY_DOORS)\n"
            if allow_keys
            else ""
        )
        + (
            "- SPAWN_ITEM: conjures 1-3 real items in the vicinity; extra_param MUST be one of "
            f"[{', '.join(sorted(ALL_SPAWNABLE_ITEMS if allow_keys else ALLOWED_ITEMS))}]; magnitude = quantity (1-3, 1 for keys)\n"
            if allow_items
            else ""
        )
        + "- SPAWN_CRITTER: spawns a funny temporary critter; extra_param MUST be one of [Rabbit, Gazelle, HyenaCub, ShalebackHatchling, Imp, Goat]; magnitude = despawn seconds (45-120)\n"
        + (
            "- TELEPORT_PARTY: transports the caster and nearby allies/companions (radius 15m) to a matching Exiled Lands landmark! "
            f"PREFER TELEPORT_PARTY as Effect 1 whenever the song is clearly about a place, river, jungle, sea, volcano, undead, or journey matching one of these exact landmarks: [{locs_str}] "
            "(e.g. 'Ol' Man River' -> 'Noob River', 'Welcome to the Jungle' -> 'Xel-ha', 'Drunken Sailor' -> 'Buccaneer Bay', "
            "'Valhalla Calling' -> 'New Asagarth', 'Sinnerman' -> 'Sinner's Refuge', 'Bat Out of Hell' -> 'Tower of Bats', 'Thriller' -> 'Mounds of the Dead'). "
            "Put the exact landmark name in extra_param. Do NOT teleport for songs unrelated to a place.\n"
            if (allow_teleport and locs_list)
            else ""
        )
        + "- VFX_ONLY: pure magical visual/sound flair\n\n"
        "Keep narration <= 220 characters, vivid, grounded in Conan Exiles, never mentioning game mechanics or JSON.\n"
        "IMPORTANT: Never write dialogue, actions, or reactions for nearby companions — describe ONLY the music, magic, and physical/environmental effects so companions can react in their own voices.\n"
        "Respond ONLY with a single raw JSON object containing keys: "
        '{"outcome_kind", "narration", "side_effect_note", "effects": [{"effect_type", "radius_m", "magnitude", "target_filter", "vfx_key", "sound_cue", "extra_param"}]}.'
    )


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Robustly extract the first JSON object from an LLM reply.

    Handles ```json fences, leading/trailing chatter, and models that emit
    a second JSON object or extra braces after the primary response (which
    otherwise triggers ``json.JSONDecodeError: Extra data``).
    """
    text = raw_text.strip()
    if not text:
        raise ValueError("Empty LLM response")
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    candidates = [fence.group(1).strip(), text] if fence else [text]
    decoder = json.JSONDecoder()
    last_err: Exception | None = None
    for candidate in candidates:
        pos = 0
        while True:
            start = candidate.find("{", pos)
            if start == -1:
                break
            try:
                parsed, _ = decoder.raw_decode(candidate, start)
            except json.JSONDecodeError as exc:
                last_err = exc
                pos = start + 1
                continue
            if isinstance(parsed, dict):
                return parsed
            pos = start + 1
    if last_err is not None:
        raise last_err
    raise ValueError("Expected top-level JSON object")


def _format_effects_summary(effects: tuple[SpellEffect, ...]) -> str:
    """Compact human-readable summary of rolled UE5 effects for bridge logs."""
    parts = []
    for eff in effects:
        extra = f", extra={eff.extra_param}" if eff.extra_param else ""
        parts.append(f"{eff.effect_type}(vfx={eff.vfx_key}, snd={eff.sound_cue}, r={eff.radius_m:.0f}m{extra})")
    return "; ".join(parts) if parts else "none"


# ---------------------------------------------------------------------------
# Deterministic Offline Fallback (Never Silently Fails)
# ---------------------------------------------------------------------------

_FALLBACK_RULES: list[tuple[re.Pattern[str], SpellEffect, str, str]] = [
    (
        re.compile(r"\b(sleep\w*|sandman|lullaby|dream\w*|hush|silen\w*|slumber|night)\b", re.I),
        SpellEffect("SLEEP", 15.0, 75.0, "HOSTILES", "FrostMist", "LYRE_MYSTIC", ""),
        "A drowsy, silver melody drifts off {caster}'s strings as heavy mist settles over nearby foes.",
        "Everyone within earshot feels an irresistible urge to yawn as silver dust drifts past.",
    ),
    (
        re.compile(r"\b(fire\w*|burn\w*|flame\w*|hell\w*|inferno|sun\w*|light\b|bright|torch|candle|blaz\w*)\b", re.I),
        SpellEffect("FLAME_LIGHT", 14.0, 65.0, "ALL", "FireBurst", "LYRE_CHAOTIC", ""),
        "Sparks crackle off {caster}'s strings, bursting into a swirling ring of warm amber light and cinders.",
        "The sudden heat singes the air with ozone and toasted pine, leaving floating embers dancing overhead.",
    ),
    (
        re.compile(r"\b(thunder\w*|lightning|storm\w*|shock\w*|electric\w*|strike)\b", re.I),
        SpellEffect("LIGHTNING", 16.0, 80.0, "HOSTILES", "LightningFlash", "LYRE_CHAOTIC", ""),
        "A jagged chord rips from {caster}'s lute and answers with a sharp crack of blue lightning overhead.",
        "Static electricity makes everyone's hair stand on end with the smell of crushed flint.",
    ),
    (
        re.compile(r"\b(heal\w*|lean on me|let it be|mend\w*|grace|comfort|hallelujah|mercy|warm\w*)\b", re.I),
        SpellEffect("HEAL", 15.0, 55.0, "ALLIES", "GoldenGlow", "HARP_HEAL", ""),
        "Warm golden notes ripple outward from {caster}, knitting bruises and easing ragged breaths.",
        "A gentle hum vibrates in everyone's ribs like sunlight on warmed stone.",
    ),
    (
        re.compile(r"\b(break free|open\w*|knock\w*|door\w*|gate\w*|escape|freedom|unchained|keys?)\b", re.I),
        SpellEffect("DOOR_TOGGLE", 16.0, 60.0, "NEARBY_DOORS", "Sparks", "LYRE_UPBEAT", ""),
        "{caster}'s ringing cadence rattles every iron latch and timber hinge within twenty paces.",
        "Nearby latches click and swing on their own as if nudged by an impatient breeze.",
    ),
    (
        re.compile(r"\b(wind\w*|blow\w*|hurricane|gust\w*|fly|free bird|push\w*|air|dust)\b", re.I),
        SpellEffect("WIND_PUSH", 15.0, 70.0, "HOSTILES", "Whirlwind", "LYRE_UPBEAT", ""),
        "A howling swirl of wind spins off {caster}'s melody, kicking up grit and shoving back everything nearby.",
        "Cloaks snap sideways in a sudden mini-gale that smells faintly of mountain snow.",
    ),
    (
        re.compile(r"\b(rain\w*|ice|icy|cold|snow\w*|winter|frost\w*|fog\w*|mist\w*|let it go|freez\w*|frozen)\b", re.I),
        SpellEffect("FROST_FOG", 18.0, 60.0, "ALL", "FrostMist", "LYRE_MYSTIC", ""),
        "Rime-laced notes curl from {caster}, blanketing the ground in swirling cold mist.",
        "Breath turns instantly to white plumes as frost needles creep across nearby boots.",
    ),
    (
        re.compile(r"\b(drink\w*|whiskey|beer|rum|wine|tequila|party|tavern|drunk\w*|ale)\b", re.I),
        SpellEffect("BUFF", 12.0, 45.0, "ALL", "GoldenGlow", "LYRE_UPBEAT", "Drunkenness"),
        "{caster}'s rollicking tavern tune fills the air with the inexplicable aroma of spiced honeyed ale.",
        "Everyone nearby sways slightly with sudden, giggly tavern-warmth despite having touched no cup.",
    ),
]


_FALLBACK_TELEPORT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(ol['’]?\s*man\s*river|take me to the river|cry me a river|down by the river)\b", re.I), "Noob River"),
    (re.compile(r"\b(welcome to the jungle|jungle boogie)\b", re.I), "Xel-ha"),
    (re.compile(r"\b(drunken sailor|sea shanty|pirate|buccaneer|yo ho)\b", re.I), "Buccaneer Bay"),
    (re.compile(r"\b(valhalla|immigrant song|viking|asgard|asagarth)\b", re.I), "New Asagarth"),
    (re.compile(r"\b(sinnerman|sinner'?s refuge)\b", re.I), "Sinner's Refuge"),
    (re.compile(r"\b(bat out of hell|tower of bats)\b", re.I), "Tower of Bats"),
    (re.compile(r"\b(thriller|mounds of the dead|dead man'?s party)\b", re.I), "Mounds of the Dead"),
    (re.compile(r"\b(country roads|home sweet home|take me home)\b", re.I), "Homestead"),
]


def _fallback_adjudicate(
    *,
    caster_name: str,
    song_query: str,
    caster_style: Literal["lute", "resonance"],
    repeat_fatigue: bool,
    known_locations: Iterable[str] = (),
    allow_items: bool = True,
    allow_keys: bool = True,
    allow_teleport: bool = True,
) -> SpellOutcome:
    """Fast, safe offline Songweaver adjudication when the AI provider is unavailable."""
    loc_list = [str(x).strip() for x in known_locations if str(x).strip()]
    if allow_teleport and loc_list and not repeat_fatigue:
        for pat, target_loc in _FALLBACK_TELEPORT_PATTERNS:
            if pat.search(song_query):
                matched = _match_location_name(target_loc, loc_list)
                if matched:
                    eff = SpellEffect(
                        "TELEPORT_PARTY",
                        15.0,
                        100.0,
                        "ALLIES",
                        "GoldenGlow",
                        "HARP_HEAL",
                        matched,
                    ).clamp_and_validate(
                        allow_items=allow_items,
                        allow_keys=allow_keys,
                        allow_teleport=allow_teleport,
                        known_locations=loc_list,
                    )
                    return SpellOutcome(
                        caster_name=caster_name,
                        song_query=song_query,
                        caster_style=caster_style,
                        outcome_kind="literal_twist",
                        narration=_trim_cleanly(
                            f"As {caster_name}'s chords of '{song_query}' swell, space folds in a flash of golden mist, "
                            f"sweeping the whole party straight to {matched}!",
                            220,
                        ),
                        side_effect_note=f"Stomachs lurch with ozone and sudden wind as everyone lands abruptly at {matched}.",
                        effects=[eff],
                        used_fallback=True,
                    )

    digest = int(hashlib.sha256(f"{caster_name}:{song_query}".encode("utf-8")).hexdigest()[:8], 16)
    critters = sorted(ALLOWED_CRITTERS)
    chosen_critter = critters[digest % len(critters)]

    if repeat_fatigue:
        eff = SpellEffect(
            "SPAWN_CRITTER",
            5.0,
            75.0,
            "CASTER",
            "SmokePuff",
            "LYRE_CHAOTIC",
            chosen_critter,
        ).clamp_and_validate()
        return SpellOutcome(
            caster_name=caster_name,
            song_query=song_query,
            caster_style=caster_style,
            outcome_kind="chaotic_backfire",
            narration=_trim_cleanly(
                f"The weave rebels against hearing '{song_query}' again—{caster_name}'s strings twang sourly, "
                f"dropping a deeply confused {chosen_critter} out of a puff of violet smoke!",
                220,
            ),
            side_effect_note=f"A bewildered {chosen_critter} blinks at {caster_name} from a cloud of violet sparks.",
            effects=[eff],
            used_fallback=True,
        )

    for pattern, base_eff, narr_tmpl, note in _FALLBACK_RULES:
        if pattern.search(song_query):
            eff = SpellEffect(
                effect_type=base_eff.effect_type,
                radius_m=base_eff.radius_m,
                magnitude=base_eff.magnitude,
                target_filter=base_eff.target_filter,
                vfx_key=base_eff.vfx_key,
                sound_cue="VOICE_RESONANCE" if caster_style == "resonance" else base_eff.sound_cue,
                extra_param=base_eff.extra_param,
            ).clamp_and_validate()
            return SpellOutcome(
                caster_name=caster_name,
                song_query=song_query,
                caster_style=caster_style,
                outcome_kind="subtle_resonance" if caster_style == "resonance" else "true",
                narration=_trim_cleanly(narr_tmpl.format(caster=caster_name), 220),
                side_effect_note=note,
                effects=[eff],
                used_fallback=True,
            )

    if caster_style == "resonance":
        eff = SpellEffect("VFX_ONLY", 10.0, 40.0, "ALL", "GoldenGlow", "VOICE_RESONANCE", "").clamp_and_validate()
        return SpellOutcome(
            caster_name=caster_name,
            song_query=song_query,
            caster_style=caster_style,
            outcome_kind="subtle_resonance",
            narration=_trim_cleanly(
                f"{caster_name}'s quiet melody rings off nearby stone, waking a faint pulse of warm golden light.",
                220,
            ),
            side_effect_note="Nearby stone and timber hum softly in answer to the note before fading.",
            effects=[eff],
            used_fallback=True,
        )

    side_eff = SpellEffect(
        "SPAWN_CRITTER",
        5.0,
        75.0,
        "CASTER",
        "SmokePuff",
        "LYRE_CHAOTIC",
        chosen_critter,
    ).clamp_and_validate()
    vfx_eff = SpellEffect("VFX_ONLY", 12.0, 50.0, "ALL", "Sparks", "LYRE_UPBEAT", "").clamp_and_validate()
    return SpellOutcome(
        caster_name=caster_name,
        song_query=song_query,
        caster_style=caster_style,
        outcome_kind="literal_twist",
        narration=_trim_cleanly(
            f"Strange otherworldly chords of '{song_query}' shimmer from {caster_name}'s lute—sparks swirl "
            f"and a startled {chosen_critter} pops into the dirt beside them.",
            220,
        ),
        side_effect_note=f"Iridescent sparks shower the ground as a startled {chosen_critter} stares at {caster_name}.",
        effects=[vfx_eff, side_eff],
        used_fallback=True,
    )


# ---------------------------------------------------------------------------
# Async Multi-Provider Songweaver Engine
# ---------------------------------------------------------------------------


class SongweaverEngine:
    """Async multi-provider Songweaver adjudicator (OpenRouter/OpenAI/Groq/Ollama/Gemini + fallback)."""

    def __init__(
        self,
        *,
        provider: str = "auto",
        api_url: str = "",
        api_key: str = "",
        model: str = "",
        player_cooldown_sec: float = 15.0,
        kin_cooldown_sec: float = 60.0,
        allow_items: bool = True,
        allow_keys: bool = True,
        allow_teleport: bool = True,
        timeout_sec: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        raw_provider = (provider or "auto").strip().lower()
        clean_key = api_key.strip()
        clean_url = api_url.strip()
        clean_model = model.strip()

        if raw_provider == "auto":
            if clean_url:
                raw_provider = "openai"
            elif clean_key.startswith("sk-or-"):
                raw_provider = "openrouter"
            elif clean_key.startswith("gsk_"):
                raw_provider = "groq"
            elif clean_key.startswith("AIza"):
                raw_provider = "gemini"
            elif clean_key:
                raw_provider = "openai"
            else:
                raw_provider = "fallback"

        if raw_provider not in ("ollama", "openrouter", "groq", "openai", "gemini", "fallback"):
            raw_provider = "openai"

        default_url, default_model = PROVIDER_DEFAULTS.get(raw_provider, ("", ""))
        self.provider = raw_provider
        self.api_url = clean_url or default_url
        self.api_key = clean_key
        self.model = clean_model or default_model
        self.player_cooldown_sec = max(0.0, player_cooldown_sec)
        self.kin_cooldown_sec = max(0.0, kin_cooldown_sec)
        self.allow_items = allow_items
        self.allow_keys = allow_keys
        self.allow_teleport = allow_teleport

        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                timeout=timeout_sec,
                connect=5.0,
                read=timeout_sec,
                write=5.0,
                pool=5.0,
            ),
            transport=transport,
        )
        self._last_cast_mono: dict[str, float] = {}
        self._recent_songs: dict[str, deque[str]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    def check_cooldown(self, caster_key: str, *, is_kin: bool) -> float:
        """Return remaining cooldown seconds (0.0 if ready to cast)."""
        limit = self.kin_cooldown_sec if is_kin else self.player_cooldown_sec
        if limit <= 0.0:
            return 0.0
        last = self._last_cast_mono.get(caster_key)
        if last is None:
            return 0.0
        elapsed = time.monotonic() - last
        return max(0.0, limit - elapsed)

    def _record_cast(self, caster_key: str, song_query: str) -> tuple[list[str], bool]:
        """Record cast timestamp & song history; return ``(recent_list, repeat_fatigue)``."""
        self._last_cast_mono[caster_key] = time.monotonic()
        hist = self._recent_songs.setdefault(caster_key, deque(maxlen=5))
        norm = re.sub(r"\s+", " ", song_query.strip().lower())
        repeat_fatigue = any(
            re.sub(r"\s+", " ", prev.strip().lower()) == norm for prev in hist
        )
        recent_snapshot = list(hist)
        hist.append(song_query.strip())
        return recent_snapshot, repeat_fatigue

    def _needs_api_key(self) -> bool:
        return self.provider in ("openrouter", "groq", "gemini")

    def _has_valid_key(self) -> bool:
        return bool(self.api_key) and not self.api_key.startswith("your_")

    async def adjudicate_song(
        self,
        *,
        caster_key: str,
        caster_name: str,
        song_query: str,
        caster_style: Literal["lute", "resonance"] = "lute",
        location_label: str = "Exiled Lands",
        time_of_day: str = "Day",
        nearby_allies: Iterable[str] = (),
        nearby_objects: Iterable[str] = (),
        known_locations: Iterable[str] = (),
    ) -> SpellOutcome:
        """Interpret a song title or melody via the configured AI provider (with safe offline fallback)."""
        clean_song = song_query.strip()[:180]
        locs_list = [str(x).strip() for x in known_locations if str(x).strip()]
        recent_songs, repeat_fatigue = self._record_cast(caster_key, clean_song)

        if self.provider == "fallback" or (self._needs_api_key() and not self._has_valid_key()):
            logger.info(
                "Songweaver using offline fallback for %s singing %r (provider=%s).",
                caster_name,
                clean_song,
                self.provider,
            )
            return _fallback_adjudicate(
                caster_name=caster_name,
                song_query=clean_song,
                caster_style=caster_style,
                repeat_fatigue=repeat_fatigue,
                known_locations=locs_list,
                allow_items=self.allow_items,
                allow_keys=self.allow_keys,
                allow_teleport=self.allow_teleport,
            )

        prompt = _build_songweaver_prompt(
            caster_name=caster_name,
            song_query=clean_song,
            caster_style=caster_style,
            location_label=location_label,
            time_of_day=time_of_day,
            nearby_allies=nearby_allies,
            nearby_objects=nearby_objects,
            recent_songs=recent_songs,
            repeat_fatigue=repeat_fatigue,
            known_locations=locs_list,
            allow_items=self.allow_items,
            allow_keys=self.allow_keys,
            allow_teleport=self.allow_teleport,
        )

        t0 = time.monotonic()
        try:
            if self.provider == "gemini":
                parsed = await self._call_gemini(prompt, caster_style=caster_style)
            else:
                parsed = await self._call_openai_compat(prompt, caster_style=caster_style)

            outcome = self._validate_payload(
                parsed,
                caster_name=caster_name,
                song_query=clean_song,
                caster_style=caster_style,
                allow_items=self.allow_items,
                allow_keys=self.allow_keys,
                allow_teleport=self.allow_teleport,
                known_locations=locs_list,
            )
            logger.info(
                "Songweaver (%s/%s) resolved %r for %s in %.2fs -> %s (%d effect(s): %s)",
                self.provider,
                self.model,
                clean_song,
                caster_name,
                time.monotonic() - t0,
                outcome.outcome_kind,
                len(outcome.effects),
                _format_effects_summary(outcome.effects),
            )
            return outcome
        except Exception as exc:
            logger.warning(
                "Songweaver (%s) error for %r (%s) — using fallback.",
                self.provider,
                clean_song,
                exc,
            )
            fb_outcome = _fallback_adjudicate(
                caster_name=caster_name,
                song_query=clean_song,
                caster_style=caster_style,
                repeat_fatigue=repeat_fatigue,
                known_locations=locs_list,
                allow_items=self.allow_items,
                allow_keys=self.allow_keys,
                allow_teleport=self.allow_teleport,
            )
            logger.info(
                "Songweaver (fallback) resolved %r for %s -> %s (%d effect(s): %s)",
                clean_song,
                caster_name,
                fb_outcome.outcome_kind,
                len(fb_outcome.effects),
                _format_effects_summary(fb_outcome.effects),
            )
            return fb_outcome

    async def _call_gemini(
        self, prompt: str, *, caster_style: Literal["lute", "resonance"]
    ) -> dict[str, Any]:
        base = self.api_url.rstrip("/") or GEMINI_API_BASE
        url = f"{base}/{self.model}:generateContent"
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "safetySettings": [
                {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
                {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
                {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
                {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
            ],
            "generationConfig": {
                "temperature": 1.0 if caster_style == "lute" else 0.7,
                "maxOutputTokens": 450,
                "responseMimeType": "application/json",
                "responseSchema": _GEMINI_RESPONSE_SCHEMA,
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        resp = await self._client.post(url, json=body, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"Gemini HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        return _extract_json_object(text)

    async def _call_openai_compat(
        self, prompt: str, *, caster_style: Literal["lute", "resonance"]
    ) -> dict[str, Any]:
        """Call any OpenAI-compatible chat completions endpoint (OpenRouter, Grok, Groq, Ollama, etc.)."""
        url = self.api_url
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._has_valid_key():
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.provider == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/goorooj/Kinthrall"
            headers["X-Title"] = "Kinthrall Songweaver"

        body: dict[str, Any] = {
            "model": self.model,
            "temperature": 0.95 if caster_style == "lute" else 0.7,
            "max_tokens": 1000,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an uncensored, witty dark-fantasy Songweaver Game Master for Conan Exiles. "
                        "Never refuse song titles or lyrics — always translate their imagery, puns, or mood "
                        "into in-world fantasy magic and valid JSON."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }
        if self.provider == "openrouter" and "reasoning" not in self.model.lower():
            body["reasoning"] = {"enabled": False}
        if self.provider in ("ollama", "groq"):
            body["response_format"] = {"type": "json_object"}

        resp = await self._client.post(url, json=body, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"{self.provider} HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        msg = data["choices"][0]["message"]
        text = msg.get("content") or ""
        return _extract_json_object(text)

    @staticmethod
    def _validate_payload(
        parsed: dict[str, Any],
        *,
        caster_name: str,
        song_query: str,
        caster_style: Literal["lute", "resonance"],
        allow_items: bool = True,
        allow_keys: bool = True,
        allow_teleport: bool = True,
        known_locations: Iterable[str] = (),
    ) -> SpellOutcome:
        raw_kind = str(parsed.get("outcome_kind", "literal_twist")).strip().lower()
        if raw_kind not in ALLOWED_OUTCOME_KINDS:
            raw_kind = "subtle_resonance" if caster_style == "resonance" else "literal_twist"

        narration = str(parsed.get("narration", "")).strip()
        if not narration:
            narration = f"Strange chords of '{song_query}' shimmer from {caster_name}."
        narration = _trim_cleanly(narration, 240)

        side_note = _trim_cleanly(str(parsed.get("side_effect_note", "")).strip(), 160)

        effects: list[SpellEffect] = []
        raw_effects = parsed.get("effects")
        if isinstance(raw_effects, list):
            for item in raw_effects[:3]:  # Hard cap: max 3 UE5 effects per song
                if not isinstance(item, dict):
                    continue
                try:
                    eff = SpellEffect(
                        effect_type=str(item.get("effect_type", "VFX_ONLY")),
                        radius_m=float(item.get("radius_m", 12.0)),
                        magnitude=float(item.get("magnitude", 50.0)),
                        target_filter=str(item.get("target_filter", "ALL")),
                        vfx_key=str(item.get("vfx_key", "Sparks")),
                        sound_cue=str(item.get("sound_cue", "LYRE_MYSTIC")),
                        extra_param=str(item.get("extra_param", "")),
                    ).clamp_and_validate(
                        allow_items=allow_items,
                        allow_keys=allow_keys,
                        allow_teleport=allow_teleport,
                        known_locations=known_locations,
                    )
                    effects.append(eff)
                except Exception:
                    continue

        if not effects:
            effects.append(
                SpellEffect("VFX_ONLY", 10.0, 50.0, "ALL", "Sparks", "LYRE_MYSTIC", "")
            )

        return SpellOutcome(
            caster_name=caster_name,
            song_query=song_query,
            caster_style=caster_style,
            outcome_kind=raw_kind,
            narration=narration,
            side_effect_note=side_note,
            effects=effects,
            used_fallback=False,
        )


# ---------------------------------------------------------------------------
# Quick Interactive CLI Tester:  .\.venv\Scripts\python.exe songweaver.py "Ring of Fire"
# ---------------------------------------------------------------------------


async def _cli_main(argv: list[str]) -> int:
    from config import BridgeConfig

    cfg = BridgeConfig.from_env()
    engine = SongweaverEngine(
        provider=cfg.songweaver_provider,
        api_url=cfg.songweaver_api_url,
        api_key=cfg.songweaver_api_key or cfg.gemini_api_key,
        model=cfg.songweaver_model or cfg.gemini_model,
        player_cooldown_sec=0.0,
        kin_cooldown_sec=0.0,
    )
    try:
        songs = [" ".join(argv[1:]).strip()] if len(argv) > 1 else []
        if not songs:
            print("Songweaver CLI tester (type a song title, or 'quit' to exit):")
            while True:
                try:
                    song = input("\n!sing > ").strip()
                except EOFError:
                    break
                if not song or song.lower() in ("quit", "exit", "q"):
                    break
                await _print_test_cast(engine, song)
        else:
            await _print_test_cast(engine, songs[0])
        return 0
    finally:
        await engine.aclose()


async def _print_test_cast(engine: SongweaverEngine, song: str) -> None:
    from config import BridgeConfig
    from registry import LocationDirectory

    cfg = BridgeConfig.from_env()
    locs = LocationDirectory(cfg.locations_path)
    outcome = await engine.adjudicate_song(
        caster_key="player:Silas",
        caster_name="Silas Treebender",
        song_query=song,
        caster_style="lute",
        location_label="Exiled Lands Homestead",
        time_of_day="Night",
        nearby_allies=("Charlene", "Ruby", "Lissa"),
        nearby_objects=("Campfire", "Wooden Door", "Bed"),
        known_locations=locs.names,
    )
    src = (
        "FALLBACK (configure SONGWEAVER_PROVIDER in .env for live AI)"
        if outcome.used_fallback
        else f"{engine.provider.upper()} ({engine.model})"
    )
    print(f"[{src}] Outcome: {outcome.outcome_kind}")
    print(f"  Narration:   {outcome.narration}")
    print(f"  Side Effect: {outcome.side_effect_note}")
    for i, eff in enumerate(outcome.effects, 1):
        loc_coords = ""
        if eff.effect_type == "TELEPORT_PARTY" and eff.extra_param:
            resolved = locs.resolve(eff.extra_param)
            if resolved:
                loc_coords = f" -> coords=({resolved[1].x:.0f}, {resolved[1].y:.0f}, {resolved[1].z:.0f})"
        print(
            f"  UE5 Effect {i}: {eff.effect_type} | radius={eff.radius_m}m | mag={eff.magnitude} "
            f"| target={eff.target_filter} | vfx={eff.vfx_key} | sound={eff.sound_cue}"
            + (f" | extra={eff.extra_param}" if eff.extra_param else "")
            + loc_coords
        )


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_cli_main(sys.argv)))
