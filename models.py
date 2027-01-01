"""Pydantic data models for the conan_kindroid_bridge middleware service."""

from __future__ import annotations

import math
import time
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class ThrallMode(str, Enum):
    """High-level behavioral state for a Kindroid-linked Conan Exiles thrall."""

    FOLLOW = "FOLLOW"
    GUARD = "GUARD"
    AUTONOMOUS = "AUTONOMOUS"


class KeyHostingMode(str, Enum):
    """Where a player's Kindroid API key lives and whether the Kin runs 24/7."""

    SERVER_24_7 = "SERVER_24_7"
    CLIENT_LOCAL = "CLIENT_LOCAL"


class CombatTargetPolicy(str, Enum):
    """Combat targeting policy passed to UE5 Behavior Tree / Blackboard."""

    HOSTILE = "Hostile"
    PASSIVE = "Passive"
    CLEAR = "Clear"


class Position(BaseModel):
    """Unreal Engine world-space coordinate (100 UE units ≈ 1 meter)."""

    x: float
    y: float
    z: float

    def distance_to(self, other: Position) -> float:
        """Compute 3D Euclidean distance in Unreal Engine units."""
        return math.sqrt(
            (self.x - other.x) ** 2
            + (self.y - other.y) ** 2
            + (self.z - other.z) ** 2
        )

    def distance_2d(self, other: Position) -> float:
        """Compute horizontal (XY) Euclidean distance in Unreal Engine units."""
        return math.hypot(self.x - other.x, self.y - other.y)

    def step_toward(self, target: Position, max_step: float) -> tuple[Position, bool]:
        """Advance toward *target* by up to *max_step* UE units.

        Returns ``(new_position, arrived)``.
        """
        dist = self.distance_to(target)
        if dist <= max_step or dist == 0.0:
            return target.model_copy(), True

        ratio = max_step / dist
        new_pos = Position(
            x=round(self.x + (target.x - self.x) * ratio, 2),
            y=round(self.y + (target.y - self.y) * ratio, 2),
            z=round(self.z + (target.z - self.z) * ratio, 2),
        )
        return new_pos, False

    def format_short(self) -> str:
        """Compact coordinate string for prompts and logs."""
        return f"({self.x:.0f}, {self.y:.0f}, {self.z:.0f})"


class ThrallRecord(BaseModel):
    """Persistent state record for a single registered Kindroid thrall."""

    thrall_id: str
    thrall_name: str
    kin_id: str
    owner_steam_id: str = ""
    key_mode: KeyHostingMode = KeyHostingMode.SERVER_24_7
    owner_online: bool = True
    mode: ThrallMode = ThrallMode.GUARD
    current_pos: Position = Field(
        default_factory=lambda: Position(x=0.0, y=0.0, z=0.0)
    )
    target_pos: Position | None = None
    target_location_name: str | None = None
    equipped_weapon: str = "Fists"
    inventory: list[str] = Field(default_factory=list)
    nearby_objects: list[str] = Field(default_factory=list)
    active_pose: str = ""
    active_partner_id: str = ""
    active_partner_name: str = ""
    last_chat_player_name: str = ""
    combat_target: str = CombatTargetPolicy.HOSTILE.value
    combat_tactics: str = "LETHAL"
    combat_tactics_target: str = ""
    nearby_players_count: int = 0
    is_mounted: bool = False
    conversation_turns: dict[str, int] = Field(default_factory=dict)
    conversation_cooldown_until: dict[str, float] = Field(default_factory=dict)
    last_human_chat_ts: float = 0.0
    last_active_ts: float = Field(default_factory=time.time)

    @property
    def is_online(self) -> bool:
        """Whether this Kin is currently active (24/7 server-hosted or owner online)."""
        return self.key_mode == KeyHostingMode.SERVER_24_7 or self.owner_online


class ActionCommand(BaseModel):
    """Structured output parsed from a Kindroid AI reply."""

    chat_text: str = ""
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
    equip_on_items: list[str] = Field(default_factory=list)
    unequip_item: str | None = None
    dress_item: str | None = None
    unequip_items: list[str] = Field(default_factory=list)
    dress_items: list[str] = Field(default_factory=list)
    sing: str | None = None
    gather: str | None = None
    craft: tuple[str, int, str] | None = None
    store: tuple[str, str, int] | None = None
    take: tuple[str, str, int] | None = None
    stores: list[tuple[str, str, int]] = Field(default_factory=list)
    takes: list[tuple[str, str, int]] = Field(default_factory=list)
    mark_location: str | None = None
    unmark_location: str | None = None
    raw_response: str = ""


InboxEventType = Literal[
    "PLAYER_CHAT",
    "KIN_REGISTER",
    "KIN_UNREGISTER",
    "COMBAT_ALERT",
    "STATE_SYNC",
    "PLAYER_PROXIMITY_UPDATE",
    "CLIENT_KINDROID_REPLY",
    "PLAYER_CLIENT_ONLINE",
    "PLAYER_CLIENT_OFFLINE",
    "ADDON_REGISTER",
    "POSE_EVENT",
    "SPELL_EVENT",
    "TASK_EVENT",
]


class InboxEvent(BaseModel):
    """Event emitted by the Conan Exiles UE5 server mod into ``inbox.json``."""

    event_type: InboxEventType
    thrall_id: str | None = None
    timestamp: float = Field(default_factory=time.time)
    payload: dict[str, Any] = Field(default_factory=dict)


OutboxCommandType = Literal[
    "SPAWN_OR_TELEPORT",
    "LOCAL_CHAT",
    "SET_MODE",
    "MOVE_TO",
    "EQUIP_WEAPON",
    "WARDROBE",
    "SET_TARGET",
    "SET_TACTICS",
    "USE_OBJECT",
    "PLAY_EMOTE",
    "PLAY_POSE",
    "PLAY_POSE_AT",
    "PLAY_PARTNER_POSE",
    "CAST_SPELL",
    "SET_INVENTORY_SLOTS",
    "GATHER_RESOURCE",
    "CRAFT_ITEM",
    "TRANSFER_ITEM",
    "CLIENT_KINDROID_REQUEST",
]


class OutboxCommand(BaseModel):
    """Command queued by Python into ``outbox.json`` for the UE5 server mod."""

    command_type: OutboxCommandType
    thrall_id: str
    timestamp: float = Field(default_factory=time.time)
    payload: dict[str, Any] = Field(default_factory=dict)
