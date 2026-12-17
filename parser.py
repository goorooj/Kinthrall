"""System prompt builder and structured [TAG: ...] parser for Kindroid replies."""

from __future__ import annotations

import math
import random
import re
from typing import Iterable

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

    # 1. Wander / patrol / roam nearby (8m - 18m in a random horizontal direction)
    if upper in _WANDER_KEYWORDS or first_word in {"WANDER", "PATROL", "ROAM", "NEARBY"}:
        r = rng or random
        angle = r.uniform(0.0, 2.0 * math.pi)
        dist_units = r.uniform(800.0, 1800.0)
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

    loc_sample = ", ".join(list(known_locations)[:8])
    travel_status = (
        f"Traveling toward {thrall.target_location_name or thrall.target_pos.format_short()}"
        if thrall.target_pos is not None
        else "Stationary"
    )
    players_note = (
        f"{thrall.nearby_players_count} nearby"
        + (f" (last spoke: {thrall.last_chat_player_name})" if thrall.last_chat_player_name else "")
        if thrall.nearby_players_count > 0
        else "None nearby"
    )
    pose_clause = f" | ActivePose={thrall.active_pose}" if (dd_addon_active and thrall.active_pose) else ""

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
        landmarks_line = f"Known Landmarks: {loc_sample}\n" if (include_landmarks and loc_sample) else ""
        system_block = (
            "[SYSTEM CONTEXT — CONAN EXILES EXILED LANDS]\n"
            f"You are {thrall.thrall_name}, a living companion and thrall in the Exiled Lands. "
            "Stay completely in character at all times. Keep spoken lines vivid and concise.\n"
            f"State: Mode={thrall.mode.value} | Location={location_label} {thrall.current_pos.format_short()} "
            f"| Travel={travel_status} | Weapon={thrall.equipped_weapon} "
            f"| Inventory={inv_str} "
            f"| NearbyObjects={objects_str}{pose_clause} "
            f"| CombatStance={thrall.combat_target} | Time={time_of_day} "
            f"| NearbyPlayers={players_note} | NearbyCompanions={nearby_str}\n"
            f"{landmarks_line}"
            "Append any applicable machine-readable action tags at the END of your reply:\n"
            '  [CHAT: "Spoken text to broadcast in local chat"]\n'
            "  [MODE: AUTONOMOUS] or [MODE: FOLLOW] or [MODE: GUARD]\n"
            "  [MOVE: WANDER] or [MOVE: NORTH/SOUTH/EAST/WEST/NE/NW/SE/SW 15m] or [MOVE: LocationName] (1m = 100 UE units; prefer direction+meters; never combine [MOVE] with [MODE: FOLLOW])\n"
            "  [USE: ObjectName] (walk to and use an object from NearbyObjects, e.g. [USE: Bed], [USE: Chair], or [USE: Stop] to stop using)\n"
            "  [EMOTE: EmoteName] (standalone, works anywhere: Sit, Sleep, Eat, Drink, Dance, Cheer, Wave, Bow, Salute, Kneel, Laugh, Clap, Sulk, Lean, Pray, Kiss, Lounge, Yawn, HandsOnHips, Stop)\n"
            f"{dd_tags}"
            f"{songweaver_tags}"
            "  [EQUIP: WeaponTypeOrName]\n"
            "  [TARGET: Hostile | Passive | Clear]\n"
            "Only include tags when you want to speak or take that action.\n"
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
    use_object: str | None = None
    emote: str | None = None
    pose: str | None = None
    arm_pose: str | None = None
    face_expression: str | None = None
    partner_pose: str | None = None
    equip_on_partner: str | None = None
    sing: str | None = None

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
        elif tag in ("SING", "SONG", "SONGWEAVE", "SPELLSONG"):
            sing = value

    # Strip every [TAG: ...] block cleanly from spoken prose
    stripped_prose = _TAG_BLOCK_RE.sub("", raw_text)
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
        use_object=use_object,
        emote=emote,
        pose=pose,
        arm_pose=arm_pose,
        face_expression=face_expression,
        partner_pose=partner_pose,
        equip_on_partner=equip_on_partner,
        sing=sing,
        raw_response=raw_text,
    )
