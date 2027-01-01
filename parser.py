"""System prompt builder and structured [TAG: ...] parser for Kindroid replies."""

from __future__ import annotations

import math
import random
import re
from typing import Iterable

from crafting_catalog import (
    chat_mentions_gathering,
    has_any_gather_tool,
    has_nearby_workstation_or_chest,
)
from dd_poses import build_dd_prompt_section
from models import ActionCommand, CombatTargetPolicy, Position, ThrallMode, ThrallRecord
from songweaver import build_songweaver_prompt_section, get_caster_style

# Matches any [TAG: value] block, supporting quoted strings (with escaped quotes)
# as well as unquoted values up to the closing bracket.
_TAG_BLOCK_RE = re.compile(
    r"""
    \[
        \s*
        (?P<tag>[A-Za-z_][A-Za-z0-9_]*)
        \s*:\s*
        (?P<value>
            "(?:[^"\\]|\\.)*"
            |
            '(?:[^'\\]|\\.)*'
            |
            [^\]]*
        )
        \s*
    \]
    """,
    re.VERBOSE | re.DOTALL,
)

# Bare zero-argument wardrobe tags such as [UNDRESS], [STRIP], [DRESS]
_BARE_WARDROBE_TAG_RE = re.compile(
    r"\[\s*(?P<tag>UNDRESS|STRIP|UNEQUIP|DRESS|REDRESS|GET_DRESSED)\s*\]",
    re.IGNORECASE,
)

# Matches 3D coordinates such as:
#   "1200, -3400, 150"
#   "X=1200.5, Y=-3400.2, Z=150"
#   "(1200, -3400, 150)"
_COORD_RE = re.compile(
    r"""
    ^\s*\(?
    (?:[xX]\s*[=:]\s*)?(?P<x>[-+]?\d+(?:\.\d+)?)
    \s*,\s*
    (?:[yY]\s*[=:]\s*)?(?P<y>[-+]?\d+(?:\.\d+)?)
    \s*,\s*
    (?:[zZ]\s*[=:]\s*)?(?P<z>[-+]?\d+(?:\.\d+)?)
    \)?\s*$
    """,
    re.VERBOSE,
)

_MODE_MAP: dict[str, ThrallMode] = {
    "AUTONOMOUS": ThrallMode.AUTONOMOUS,
    "FOLLOW": ThrallMode.FOLLOW,
    "GUARD": ThrallMode.GUARD,
}

_TARGET_MAP: dict[str, str] = {
    "HOSTILE": CombatTargetPolicy.HOSTILE.value,
    "PASSIVE": CombatTargetPolicy.PASSIVE.value,
    "CLEAR": CombatTargetPolicy.CLEAR.value,
}

# Conan Exiles Exiled Lands world compass vectors (verified from locations.json):
# North = -Y (Volcano), South = +Y (Noob River), East = +X (Buccaneer Bay), West = -X (Sepermeru)
_CARDINAL_VECTORS: dict[str, tuple[float, float]] = {
    "NORTH": (0.0, -1.0),
    "N": (0.0, -1.0),
    "SOUTH": (0.0, 1.0),
    "S": (0.0, 1.0),
    "EAST": (1.0, 0.0),
    "E": (1.0, 0.0),
    "WEST": (-1.0, 0.0),
    "W": (-1.0, 0.0),
    "NORTHEAST": (0.7071, -0.7071),
    "NE": (0.7071, -0.7071),
    "NORTHWEST": (-0.7071, -0.7071),
    "NW": (-0.7071, -0.7071),
    "SOUTHEAST": (0.7071, 0.7071),
    "SE": (0.7071, 0.7071),
    "SOUTHWEST": (-0.7071, 0.7071),
    "SW": (-0.7071, 0.7071),
}

_WANDER_KEYWORDS = {
    "WANDER",
    "NEARBY",
    "AROUND",
    "PATROL",
    "ROAM",
    "EXPLORE",
    "STROLL",
    "WALK",
    "STEP",
    "AHEAD",
    "AWAY",
}

_RELATIVE_DIR_RE = re.compile(
    r"^\s*(?P<dir>NORTH\s*EAST|NORTH\s*WEST|SOUTH\s*EAST|SOUTH\s*WEST|NORTH|SOUTH|EAST|WEST|NE|NW|SE|SW|N|S|E|W)"
    r"(?:\s+(?P<dist>\d+(?:\.\d+)?)\s*(?P<unit>m|meters?|u|units?|cm)?)?\s*$",
    re.IGNORECASE,
)

_BARE_DIST_RE = re.compile(
    r"^\s*(?P<dist>\d+(?:\.\d+)?)\s*(?P<unit>m|meters?)\s*$",
    re.IGNORECASE,
)

_COMPASS_8 = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
# Conan Exiles wall/floor height is ~256-300 UE units (~2.6-3.0m)
FLOOR_HEIGHT_DIFF_UNITS = 220.0


def describe_relative_position(
    origin: Position,
    target: Position,
    *,
    landmark_label: str = "",
) -> str:
    """Describe *target* relative to *origin* with distance, compass bearing, and floor delta.

    Uses Exiled Lands compass conventions: North = -Y, South = +Y, East = +X, West = -X,
    and 1 meter = 100 UE units (~3m per building floor).
    """
    dx = target.x - origin.x
    dy = target.y - origin.y
    dz = target.z - origin.z
    dist_3d_m = origin.distance_to(target) / 100.0
    dist_2d_m = origin.distance_2d(target) / 100.0
    abs_dz_m = abs(dz) / 100.0

    compass = ""
    if dist_2d_m >= 1.5:
        angle = math.degrees(math.atan2(dx, -dy))
        compass = _COMPASS_8[int(((angle % 360.0) + 22.5) // 45.0) % 8]

    if abs(dz) >= FLOOR_HEIGHT_DIFF_UNITS:
        floors = max(1, round(abs_dz_m / 3.0))
        floor_word = "1 floor" if floors == 1 else f"{floors} floors"
        vert = "above" if dz > 0 else "below"
        if dist_2d_m >= 2.0 and compass:
            desc = f"{dist_3d_m:.0f}m {compass}, ~{abs_dz_m:.0f}m/{floor_word} {vert} you"
        else:
            desc = f"~{abs_dz_m:.0f}m/{floor_word} {vert} you"
    elif dist_3d_m <= 3.5:
        if compass:
            desc = f"{max(1, round(dist_3d_m))}m {compass}, right beside you"
        else:
            desc = "right beside you"
    else:
        if compass:
            desc = f"{dist_3d_m:.0f}m {compass}, same floor"
        else:
            desc = f"{dist_3d_m:.0f}m away, same floor"

    clean_lm = landmark_label.strip()
    if clean_lm:
        desc = f"{desc}, at {clean_lm}"
    return desc


def resolve_relative_move(
    move_query: str,
    current_pos: Position,
    *,
    rng: random.Random | None = None,
) -> tuple[str, Position] | None:
    """Resolve short-range local move commands like ``WANDER`` or ``NORTH 15m``.

    Distances below 100 without a unit are interpreted in meters (1m = 100 UE units);
    distances >= 100 without ``m`` are interpreted as raw UE units.
    """
    cleaned = move_query.strip()
    if not cleaned:
        return None

    upper = re.sub(r"\s+", " ", cleaned.upper())
    first_word = upper.split(" ", 1)[0]

    # 1. Wander / patrol / roam nearby (4.5m - 11m in a random horizontal direction;
    # kept compact so indoor wandering stays on the same room/floor instead of overshooting walls)
    if upper in _WANDER_KEYWORDS or first_word in {"WANDER", "PATROL", "ROAM", "NEARBY"}:
        r = rng or random
        angle = r.uniform(0.0, 2.0 * math.pi)
        dist_units = r.uniform(450.0, 1100.0)
        dest = Position(
            x=round(current_pos.x + math.cos(angle) * dist_units, 2),
            y=round(current_pos.y + math.sin(angle) * dist_units, 2),
            z=round(current_pos.z, 2),
        )
        return (f"Nearby ({dist_units / 100.0:.0f}m)", dest)

    # 2. Cardinal / intercardinal move: e.g. "NORTH 15", "EAST 20m", "SW 1200"
    m = _RELATIVE_DIR_RE.match(cleaned)
    if m:
        dir_key = re.sub(r"\s+", "", m.group("dir").upper())
        vec = _CARDINAL_VECTORS.get(dir_key)
        if vec is not None:
            raw_dist = m.group("dist")
            unit = (m.group("unit") or "").lower()
            if raw_dist is None:
                dist_units = 1200.0  # Default 12 meters
            else:
                val = float(raw_dist)
                if unit.startswith("m") or (not unit and val < 100.0):
                    dist_units = val * 100.0
                else:
                    dist_units = val
            # Clamp single local step to safe NavMesh range (3m..40m)
            dist_units = max(300.0, min(4000.0, dist_units))
            dest = Position(
                x=round(current_pos.x + vec[0] * dist_units, 2),
                y=round(current_pos.y + vec[1] * dist_units, 2),
                z=round(current_pos.z, 2),
            )
            return (f"{dir_key.title()} ({dist_units / 100.0:.0f}m)", dest)

    # 3. Bare meter distance (e.g. "15m"): walk that distance in a random horizontal direction
    bm = _BARE_DIST_RE.match(cleaned)
    if bm:
        r = rng or random
        angle = r.uniform(0.0, 2.0 * math.pi)
        dist_units = max(300.0, min(4000.0, float(bm.group("dist")) * 100.0))
        dest = Position(
            x=round(current_pos.x + math.cos(angle) * dist_units, 2),
            y=round(current_pos.y + math.sin(angle) * dist_units, 2),
            z=round(current_pos.z, 2),
        )
        return (f"Nearby ({dist_units / 100.0:.0f}m)", dest)

    return None


def _format_compact_inventory(items: Iterable[str], max_items: int) -> str:
    """Deduplicate repeated stackable items (e.g. 'Infused Wraps x2') and cap count."""
    counts: dict[str, int] = {}
    order: list[str] = []
    for raw in items:
        item = str(raw).strip()
        if not item:
            continue
        if item not in counts:
            order.append(item)
            counts[item] = 1
        else:
            counts[item] += 1
    if not order:
        return "Empty"
    formatted = [
        f"{name} x{counts[name]}" if counts[name] > 1 else name
        for name in order[:max_items]
    ]
    if len(order) > max_items:
        formatted.append(f"+{len(order) - max_items} more")
    return ", ".join(formatted)


def _format_compact_objects(objects: Iterable[str], max_items: int) -> str:
    """Cap NearbyObjects list to the closest N entries to stay within prompt budget."""
    clean = [str(o).strip() for o in objects if str(o).strip()]
    if not clean:
        return "None detected"
    shown = clean[:max_items]
    if len(clean) > max_items:
        shown.append(f"+{len(clean) - max_items} more")
    return ", ".join(shown)


_LANDMARK_CHAT_RE = re.compile(
    r"\b("
    r"landmark|waypoint|pin\s+this|mark\s+this|save\s+this|remember\s+this|remember\s+the\s+(?:spot|place|location)"
    r"|forget\s+(?:the\s+)?landmark|remove\s+landmark|delete\s+landmark"
    r"|merk(?:e)?\s+dir|speicher|wegpunkt|ort\s+merken|stelle\s+merken|platz\s+merken|vergiss\s+den\s+ort"
    r")\b",
    re.IGNORECASE,
)


def _chat_mentions_landmark(text: str) -> bool:
    return bool(text and _LANDMARK_CHAT_RE.search(text))


_COMBAT_TACTICS_CHAT_RE = re.compile(
    r"\b("
    r"combat\s+alert|raid|boss|skull|truncheon|knock\s*out|ko\b|capture|named\s+thrall|t4\b|"
    r"village|camp|enemy|enemies|hostile|attack|fight|battle|weapon|focus\s+on|avoid|"
    r"knüppel|knueppel|betäub|betaeub|fang|angriff|kampf|gegner|dorf|lager|waffe|töte|toete"
    r")\b",
    re.IGNORECASE,
)


def _chat_mentions_combat(text: str) -> bool:
    return bool(text and _COMBAT_TACTICS_CHAT_RE.search(text))


_TACTICS_RULE_MAP: dict[str, str] = {
    "LETHAL": "LETHAL",
    "NORMAL": "LETHAL",
    "DEFAULT": "LETHAL",
    "KILL": "LETHAL",
    "KILL_ALL": "LETHAL",
    "CLEAR": "LETHAL",
    "RESET": "LETHAL",
    "NONE": "LETHAL",
    "KO_NAMED": "KO_NAMED",
    "KNOCKOUT_NAMED": "KO_NAMED",
    "CAPTURE_NAMED": "KO_NAMED",
    "TRUNCHEON_NAMED": "KO_NAMED",
    "KO_T4": "KO_NAMED",
    "KO_TARGET": "KO_TARGET",
    "KNOCKOUT_TARGET": "KO_TARGET",
    "CAPTURE_TARGET": "KO_TARGET",
    "TRUNCHEON_TARGET": "KO_TARGET",
    "KO": "KO_TARGET",
    "KNOCKOUT": "KO_TARGET",
    "CAPTURE": "KO_TARGET",
    "KO_ALL": "KO_ALL",
    "KNOCKOUT_ALL": "KO_ALL",
    "CAPTURE_ALL": "KO_ALL",
    "NONLETHAL": "KO_ALL",
    "NON_LETHAL": "KO_ALL",
    "TRUNCHEON_ALL": "KO_ALL",
    "FOCUS": "FOCUS",
    "FOCUS_TARGET": "FOCUS",
    "HUNT": "FOCUS",
    "KILL_TARGET": "FOCUS",
    "ATTACK_TARGET": "FOCUS",
    "AVOID_BOSS": "AVOID_BOSS",
    "NO_BOSS": "AVOID_BOSS",
    "SKIP_BOSS": "AVOID_BOSS",
    "AVOID_BOSSES": "AVOID_BOSS",
    "AVOID_TARGET": "AVOID_TARGET",
    "AVOID": "AVOID_TARGET",
    "SPARE": "AVOID_TARGET",
    "IGNORE_TARGET": "AVOID_TARGET",
}


def _parse_tactics_value(value: str) -> tuple[str, str] | None:
    """Parse ``[TACTICS: Rule (| TargetName)]`` into ``(canonical_rule, target_name)``."""
    cleaned = _unquote(value)
    if not cleaned:
        return None
    parts = [p.strip() for p in cleaned.split("|") if p.strip()]
    if len(parts) == 1 and "/" in cleaned:
        parts = [p.strip() for p in cleaned.split("/") if p.strip()]
    if len(parts) == 1 and "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if len(parts) == 1 and ":" in cleaned:
        parts = [p.strip() for p in cleaned.split(":", 1) if p.strip()]

    raw_rule = parts[0]
    target = parts[1].strip("\"' ") if len(parts) >= 2 else ""

    # Also support space-separated "KO_TARGET Dalinsia Snowhunter" or "FOCUS Dalinsia"
    if not target and " " in raw_rule:
        head, tail = raw_rule.split(" ", 1)
        head_key = re.sub(r"[\s\-]+", "_", head.strip().upper())
        if head_key in _TACTICS_RULE_MAP and _TACTICS_RULE_MAP[head_key] in (
            "KO_TARGET",
            "FOCUS",
            "AVOID_TARGET",
        ):
            raw_rule = head
            target = tail.strip("\"' ")

    rule_key = re.sub(r"[\s\-]+", "_", raw_rule.strip().upper())
    canonical = _TACTICS_RULE_MAP.get(rule_key)
    if canonical is None:
        return None

    # Bare [TACTICS: KO] without a target name defaults to KO_NAMED; bare [TACTICS: AVOID] defaults to AVOID_BOSS
    if canonical == "KO_TARGET" and not target:
        canonical = "KO_NAMED"
    elif canonical == "AVOID_TARGET" and not target:
        canonical = "AVOID_BOSS"
    elif canonical == "FOCUS" and not target:
        return None
    elif canonical in ("LETHAL", "KO_NAMED", "KO_ALL", "AVOID_BOSS"):
        target = ""

    return (canonical, target)


def build_system_prompt(
    thrall: ThrallRecord,
    event_prompt: str,
    *,
    location_label: str,
    nearby_kins: Iterable[str] = (),
    known_locations: Iterable[str] = (),
    time_of_day: str = "Day",
    dd_addon_active: bool = False,
    songweaver_addon_active: bool = False,
    allow_gathering: bool = True,
    allow_crafting: bool = True,
    recipe_hint: str = "",
    player_rel_info: str = "",
) -> str:
    """Build the full message sent to Kindroid with concise in-world system context.

    Guarantees ``[END SYSTEM CONTEXT]`` and ``event_prompt`` are NEVER cut off by
    Kindroid's 4,000-character hard limit: if the prompt exceeds 3,950 chars,
    lower-priority sections inside ``system_block`` are trimmed first.
    """
    max_len = 3950
    clean_event = event_prompt.strip()
    if len(clean_event) > 3500:
        clean_event = clean_event[:3497].rstrip() + "..."

    nearby_list = list(nearby_kins)
    nearby_str = ", ".join(nearby_list) if nearby_list else "None"

    loc_sample = ", ".join(list(known_locations)[:10])
    travel_status = (
        f"Traveling toward {thrall.target_location_name or thrall.target_pos.format_short()}"
        if thrall.target_pos is not None
        else "Stationary"
    )
    if thrall.nearby_players_count > 0:
        if thrall.last_chat_player_name and player_rel_info:
            player_suffix = f" ({thrall.last_chat_player_name}: {player_rel_info})"
        elif thrall.last_chat_player_name:
            player_suffix = f" (last spoke: {thrall.last_chat_player_name})"
        else:
            player_suffix = ""
        players_note = f"{thrall.nearby_players_count} nearby{player_suffix}"
    else:
        players_note = "None nearby"
    pose_clause = f" | ActivePose={thrall.active_pose}" if (dd_addon_active and thrall.active_pose) else ""
    tactics_clause = (
        f" | Tactics={thrall.combat_tactics}"
        + (f" ({thrall.combat_tactics_target})" if thrall.combat_tactics_target else "")
        if thrall.combat_tactics and thrall.combat_tactics != "LETHAL"
        else ""
    )
    mounted_clause = " | Mounted=On Horseback" if thrall.is_mounted else ""
    mounted_note = (
        "You are currently riding a horse alongside the player; stay in FOLLOW mode and do NOT emit "
        "[MOVE], [USE], [EMOTE], [POSE], [GATHER], or [CRAFT] unless explicitly asked to dismount ([MODE: GUARD]).\n"
        if thrall.is_mounted
        else ""
    )

    def _assemble(
        *,
        max_inv: int,
        max_obj: int,
        include_landmarks: bool,
        dd_hints: bool,
    ) -> str:
        inv_str = _format_compact_inventory(thrall.inventory, max_inv)
        objects_str = _format_compact_objects(thrall.nearby_objects, max_obj)
        dd_tags = (
            build_dd_prompt_section(context_hint=clean_event, include_hints=dd_hints)
            if dd_addon_active
            else ""
        )
        caster_style = (
            get_caster_style((thrall.equipped_weapon, *thrall.inventory))
            if songweaver_addon_active
            else None
        )
        songweaver_tags = (
            build_songweaver_prompt_section(caster_style)
            if caster_style is not None
            else ""
        )
        # Context-gated gathering tag (only injected when holding a tool or asked about resources)
        gather_tags = ""
        if allow_gathering and (
            has_any_gather_tool((thrall.equipped_weapon, *thrall.inventory))
            or chat_mentions_gathering(clean_event)
        ):
            gather_tags = (
                "  [GATHER: Wood|Stone|Iron|Coal|Brimstone|Fiber|Stop] "
                "(mine/chop/harvest nearby nodes using a real Pick/Hatchet/Sickle in your inventory; Stop halts)\n"
            )
        # Context-gated workstation crafting & storage tags (only injected near stations/chests)
        craft_tags = ""
        if allow_crafting and has_nearby_workstation_or_chest(thrall.nearby_objects):
            craft_tags = (
                "  [CRAFT: ItemName, Qty] (walk to nearby workstation, deposit matching ingredients & craft, e.g. [CRAFT: Iron Bar, 10] or [CRAFT: Gruel, 5])\n"
                "  [STORE: ItemName, StationOrChest] or [TAKE: ItemName, StationOrChest] (move items to/from nearby chests or stations)\n"
            )
        landmarks_line = f"Landmarks: {loc_sample}\n" if (include_landmarks and loc_sample) else ""
        mark_tags = (
            "  [MARK: PlaceName] or [UNMARK: PlaceName] "
            "(save your current coordinates as a named personal landmark, or remove one)\n"
            if _chat_mentions_landmark(clean_event)
            else ""
        )
        tactics_tags = (
            "  [TACTICS: LETHAL | KO_NAMED | KO_TARGET | Name | KO_ALL | FOCUS | Name | AVOID_BOSS | AVOID | Name] "
            "(instant real-time combat reflex: auto-swap to Truncheon for Named T4 or a specific target, focus an enemy, or avoid 3-skull bosses)\n"
            if (
                (thrall.combat_tactics and thrall.combat_tactics != "LETHAL")
                or _chat_mentions_combat(clean_event)
            )
            else ""
        )
        recipe_line = f"{recipe_hint.strip()}\n" if recipe_hint.strip() else ""
        system_block = (
            "[SYSTEM CONTEXT — CONAN EXILES]\n"
            f"You are ONLY {thrall.thrall_name} (never speak/act as other companions or players). Stay in character; keep spoken lines concise.\n"
            f"State: Mode={thrall.mode.value} | Loc={location_label} {thrall.current_pos.format_short()} "
            f"| Travel={travel_status} | Weapon={thrall.equipped_weapon} "
            f"| Inv={inv_str} | NearbyObjects={objects_str}{pose_clause}{mounted_clause} "
            f"| Stance={thrall.combat_target}{tactics_clause} | Time={time_of_day} "
            f"| Players={players_note} | Companions={nearby_str}\n"
            f"{mounted_note}"
            f"{landmarks_line}"
            f"{recipe_line}"
            "Append applicable action tags at the END of your reply:\n"
            '  [CHAT: "Spoken dialogue for local chat"]\n'
            "  [MODE: AUTONOMOUS | FOLLOW | GUARD]\n"
            "  [MOVE: WANDER | N/S/E/W 15m | CompanionName | LocationName] (never combine with [MODE: FOLLOW])\n"
            "  [USE: ObjectName | Stop] (walk to & use NearbyObjects; prefer chairs/beds/devices over sitting on floor)\n"
            "  [EMOTE: Sit|Sleep|Eat|Drink|Dance|Cheer|Wave|Bow|Salute|Kneel|Laugh|Clap|Sulk|Lean|Pray|Kiss|Lounge|Yawn|Stop]\n"
            f"{dd_tags}"
            f"{songweaver_tags}"
            f"{gather_tags}"
            f"{craft_tags}"
            f"{mark_tags}"
            f"{tactics_tags}"
            "  [EQUIP: WeaponOrTool] | [UNDRESS] / [UNEQUIP: SlotOrItem (| Partner)] | [DRESS] / [DRESS: Item (| Partner)] | [TARGET: Hostile|Passive|Clear]\n"
            "Only include tags you want to perform. Sit/bed/device poses auto-walk to an unoccupied seat/bed/device near the player if one is nearby.\n"
            "[END SYSTEM CONTEXT]\n\n"
        )
        return f"{system_block}{clean_event}"

    # Progressive priority-based trimming — always preserves [END SYSTEM CONTEXT] and event_prompt
    profiles = (
        dict(max_inv=12, max_obj=8, include_landmarks=True, dd_hints=True),
        dict(max_inv=10, max_obj=6, include_landmarks=True, dd_hints=False),
        dict(max_inv=8, max_obj=4, include_landmarks=False, dd_hints=False),
        dict(max_inv=5, max_obj=2, include_landmarks=False, dd_hints=False),
    )
    full_prompt = ""
    for prof in profiles:
        full_prompt = _assemble(**prof)
        if len(full_prompt) <= max_len:
            return full_prompt

    # Hard safety net: if a very long event_prompt still pushes over 3950, trim ONLY inside system_block
    # so [END SYSTEM CONTEXT] + event_prompt are NEVER lost.
    marker = "[END SYSTEM CONTEXT]\n\n"
    suffix = f"{marker}{clean_event}"
    allowed_prefix = max(0, max_len - len(suffix))
    sys_head = full_prompt.split(marker, 1)[0]
    if len(sys_head) > allowed_prefix:
        cut = max(0, allowed_prefix - 4)
        sys_head = sys_head[:cut].rstrip() + "...\n"
    return f"{sys_head}{suffix}"[:max_len]


def _unquote(raw_value: str) -> str:
    """Remove matching outer single/double quotes and unescape escaped quotes."""
    val = raw_value.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        quote = val[0]
        inner = val[1:-1]
        inner = inner.replace(f"\\{quote}", quote).replace("\\\\", "\\")
        return inner.strip()
    return val


def _parse_move_value(value: str) -> Position | str | None:
    """Parse a ``[MOVE: ...]`` argument as either ``Position(x, y, z)`` or a location name."""
    cleaned = _unquote(value)
    if not cleaned:
        return None
    coord_match = _COORD_RE.match(cleaned)
    if coord_match:
        return Position(
            x=float(coord_match.group("x")),
            y=float(coord_match.group("y")),
            z=float(coord_match.group("z")),
        )
    return cleaned


def _parse_craft_value(value: str) -> tuple[str, int, str] | None:
    """Parse ``[CRAFT: ItemName, Qty(, Station)]`` -> ``(item_name, qty, station_hint)``."""
    parts = [p.strip().strip("\"'") for p in value.split(",") if p.strip()]
    if not parts:
        return None
    item_name = parts[0]
    qty = 1
    station = ""
    if len(parts) >= 2:
        m_num = re.search(r"\d+", parts[1])
        if m_num:
            qty = max(1, min(200, int(m_num.group(0))))
        else:
            station = parts[1]
    if len(parts) >= 3:
        if not station:
            station = parts[2]
        else:
            m_num = re.search(r"\d+", parts[2])
            if m_num:
                qty = max(1, min(200, int(m_num.group(0))))
    return (item_name, qty, station)


def _parse_transfer_value(value: str) -> tuple[str, str, int] | None:
    """Parse ``[STORE/TAKE: ItemName, StationOrChest(, Qty)]`` -> ``(item_name, station, qty)``.

    Accepts both comma (``,``) and pipe (``|``) delimiters, optional ``x50`` / ``50 Item``
    quantities, and either ``Item, Station, Qty`` or ``Item, Qty, Station`` order.
    """
    parts = [p.strip().strip("\"'") for p in re.split(r"[,|]", value) if p.strip()]
    if not parts:
        return None
    item_raw = parts[0]
    qty = 0  # 0 = move all available

    # Support leading or trailing quantity attached to item name ("50 Stone", "Stone x50")
    m_lead = re.match(r"^(\d+)\s*x?\s+(.+)$", item_raw, re.IGNORECASE)
    m_trail = re.match(r"^(.+?)\s*[x×]\s*(\d+)$", item_raw, re.IGNORECASE)
    if m_lead:
        qty = max(0, int(m_lead.group(1)))
        item_name = m_lead.group(2).strip()
    elif m_trail:
        item_name = m_trail.group(1).strip()
        qty = max(0, int(m_trail.group(2)))
    else:
        item_name = item_raw

    station = "Chest"
    if len(parts) == 2:
        if re.fullmatch(r"\d+", parts[1]):
            qty = max(0, int(parts[1]))
        else:
            station = parts[1]
    elif len(parts) >= 3:
        if re.fullmatch(r"\d+", parts[1]) and not re.fullmatch(r"\d+", parts[2]):
            qty = max(0, int(parts[1]))
            station = parts[2]
        else:
            station = parts[1]
            m_num = re.search(r"\d+", parts[2])
            if m_num:
                qty = max(0, int(m_num.group(0)))

    if not item_name:
        return None
    return (item_name, station, qty)


def parse_action_response(
    raw_text: str,
    *,
    fallback_to_stripped: bool = True,
) -> ActionCommand:
    """Extract structured action tags and cleanly strip all ``[TAG: ...]`` blocks.

    If one or more ``[CHAT: "..."]`` tags are present, their contents become
    ``ActionCommand.chat_text``. Otherwise, if ``fallback_to_stripped`` is True
    and non-empty narrative text remains after stripping all tags, that clean
    text is used as ``chat_text``.
    """
    chat_parts: list[str] = []
    mode: ThrallMode | None = None
    move_target: Position | str | None = None
    equip_item: str | None = None
    combat_target: str | None = None
    tactics: tuple[str, str] | None = None
    use_object: str | None = None
    emote: str | None = None
    pose: str | None = None
    arm_pose: str | None = None
    face_expression: str | None = None
    partner_pose: str | None = None
    equip_on_partner: str | None = None
    equip_on_items: list[str] = []
    unequip_item: str | None = None
    dress_item: str | None = None
    unequip_items: list[str] = []
    dress_items: list[str] = []
    sing: str | None = None
    gather: str | None = None
    craft: tuple[str, int, str] | None = None
    store: tuple[str, str, int] | None = None
    take: tuple[str, str, int] | None = None
    stores: list[tuple[str, str, int]] = []
    takes: list[tuple[str, str, int]] = []
    mark_location: str | None = None
    unmark_location: str | None = None

    for match in _TAG_BLOCK_RE.finditer(raw_text):
        tag = match.group("tag").strip().upper()
        value = _unquote(match.group("value"))

        if not value:
            continue

        if tag == "CHAT":
            chat_parts.append(value)
        elif tag == "MODE":
            parsed_mode = _MODE_MAP.get(value.upper())
            if parsed_mode is not None:
                mode = parsed_mode
        elif tag == "MOVE":
            parsed_move = _parse_move_value(value)
            if parsed_move is not None:
                move_target = parsed_move
        elif tag == "EQUIP":
            equip_item = value
        elif tag == "TARGET":
            combat_target = _TARGET_MAP.get(value.upper(), value)
        elif tag in ("TACTICS", "TACTIC", "COMBAT_TACTICS", "ORDERS"):
            parsed_tactics = _parse_tactics_value(value)
            if parsed_tactics is not None:
                tactics = parsed_tactics
        elif tag == "USE":
            use_object = value
        elif tag == "EMOTE":
            emote = value
        elif tag in ("POSE", "DD_POSE"):
            pose = value
        elif tag in ("ARMS", "ARM_POSE", "ARM"):
            arm_pose = value
        elif tag in ("FACE", "EXPRESSION", "FACIAL"):
            face_expression = value
        elif tag in ("PARTNER_POSE", "PARTNER", "SCENE", "PARTNER_SCENE"):
            partner_pose = value
        elif tag in ("EQUIP_ON", "EQUIP_PARTNER", "PUT_ON", "RESTRAIN"):
            equip_on_partner = value
            equip_on_items.append(value)
        elif tag in ("UNEQUIP", "UNDRESS", "STRIP", "REMOVE_ARMOR", "REMOVE_CLOTHES", "TAKE_OFF"):
            unequip_item = value
            unequip_items.append(value)
        elif tag in ("DRESS", "REDRESS", "GET_DRESSED", "WEAR", "PUT_ON_CLOTHES"):
            dress_item = value
            dress_items.append(value)
        elif tag in ("SING", "SONG", "SONGWEAVE", "SPELLSONG"):
            sing = value
        elif tag in ("GATHER", "HARVEST", "MINE", "CHOP"):
            gather = value
        elif tag in ("CRAFT", "COOK", "SMELT", "MAKE"):
            parsed_craft = _parse_craft_value(value)
            if parsed_craft is not None:
                craft = parsed_craft
        elif tag in ("STORE", "DEPOSIT", "PUT_IN"):
            parsed_store = _parse_transfer_value(value)
            if parsed_store is not None:
                store = parsed_store
                stores.append(parsed_store)
        elif tag in ("TAKE", "WITHDRAW", "GRAB_FROM"):
            parsed_take = _parse_transfer_value(value)
            if parsed_take is not None:
                take = parsed_take
                takes.append(parsed_take)
        elif tag in ("MARK", "LANDMARK", "SAVE_LANDMARK", "SAVE_LOCATION", "REMEMBER_PLACE", "PIN"):
            mark_location = value
        elif tag in ("UNMARK", "FORGET_LANDMARK", "DELETE_LANDMARK", "REMOVE_LANDMARK"):
            unmark_location = value

    for bare_match in _BARE_WARDROBE_TAG_RE.finditer(raw_text):
        btag = bare_match.group("tag").strip().upper()
        if btag in ("UNDRESS", "STRIP", "UNEQUIP"):
            if unequip_item is None:
                unequip_item = "ALL"
            unequip_items.append("ALL")
        elif btag in ("DRESS", "REDRESS", "GET_DRESSED"):
            if dress_item is None:
                dress_item = "ALL"
            dress_items.append("ALL")

    # Strip every [TAG: ...] and bare wardrobe [TAG] block cleanly from spoken prose
    stripped_prose = _TAG_BLOCK_RE.sub("", raw_text)
    stripped_prose = _BARE_WARDROBE_TAG_RE.sub("", stripped_prose)
    stripped_prose = re.sub(r"[ \t]{2,}", " ", stripped_prose)
    stripped_prose = re.sub(r"\n{3,}", "\n\n", stripped_prose).strip()

    if chat_parts:
        chat_text = " ".join(part for part in chat_parts if part).strip()
    elif fallback_to_stripped and stripped_prose:
        chat_text = stripped_prose
    else:
        chat_text = ""

    return ActionCommand(
        chat_text=chat_text,
        mode=mode,
        move_target=move_target,
        equip_item=equip_item,
        combat_target=combat_target,
        tactics=tactics,
        use_object=use_object,
        emote=emote,
        pose=pose,
        arm_pose=arm_pose,
        face_expression=face_expression,
        partner_pose=partner_pose,
        equip_on_partner=equip_on_partner,
        equip_on_items=equip_on_items,
        unequip_item=unequip_item,
        dress_item=dress_item,
        unequip_items=unequip_items,
        dress_items=dress_items,
        sing=sing,
        gather=gather,
        craft=craft,
        store=store,
        take=take,
        stores=stores,
        takes=takes,
        mark_location=mark_location,
        unmark_location=unmark_location,
        raw_response=raw_text,
    )
