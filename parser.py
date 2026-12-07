"""System prompt builder and structured [TAG: ...] parser for Kindroid replies."""

from __future__ import annotations

import re
from typing import Iterable

from models import ActionCommand, CombatTargetPolicy, Position, ThrallMode, ThrallRecord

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


def build_system_prompt(
    thrall: ThrallRecord,
    event_prompt: str,
    *,
    location_label: str,
    nearby_kins: Iterable[str] = (),
    known_locations: Iterable[str] = (),
    time_of_day: str = "Day",
) -> str:
    """Build the full message sent to Kindroid with concise in-world system context."""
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
        if thrall.nearby_players_count > 0
        else "None nearby"
    )
    inv_str = ", ".join(thrall.inventory) if thrall.inventory else "Empty"

    system_block = (
        "[SYSTEM CONTEXT — CONAN EXILES EXILED LANDS]\n"
        f"You are {thrall.thrall_name}, a living companion and thrall in the Exiled Lands. "
        "Stay completely in character at all times. Keep spoken lines vivid and concise.\n"
        f"State: Mode={thrall.mode.value} | Location={location_label} {thrall.current_pos.format_short()} "
        f"| Travel={travel_status} | Weapon={thrall.equipped_weapon} "
        f"| Inventory={inv_str} "
        f"| CombatStance={thrall.combat_target} | Time={time_of_day} "
        f"| NearbyPlayers={players_note} | NearbyCompanions={nearby_str}\n"
        f"Known Landmarks: {loc_sample}\n"
        "Append any applicable machine-readable action tags at the END of your reply:\n"
        '  [CHAT: "Spoken text to broadcast in local chat"]\n'
        "  [MODE: AUTONOMOUS] or [MODE: FOLLOW] or [MODE: GUARD]\n"
        "  [MOVE: LocationName] or [MOVE: X, Y, Z]\n"
        "  [EQUIP: WeaponTypeOrName]\n"
        "  [TARGET: Hostile | Passive | Clear]\n"
        "Only include tags when you want to speak or take that action.\n"
        "[END SYSTEM CONTEXT]\n\n"
    )
    return f"{system_block}{event_prompt.strip()}"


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
        raw_response=raw_text,
    )
