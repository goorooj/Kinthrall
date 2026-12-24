"""Conan Exiles crafting catalog, harvesting tool matcher, and furniture-pose router.

Loads ``conan_recipes.json`` (exported directly from Conan Exiles Enhanced's
``RecipesTable`` and ``ItemTable``) to resolve real vanilla Recipe IDs,
Item Template IDs, station hints, gathering tools, and smart furniture snapping
for chairs, beds, and mod placeables / bondage devices.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from paths import get_bundled_file

logger = logging.getLogger("conan_kindroid_bridge.crafting_catalog")

_DEFAULT_CATALOG_PATH = get_bundled_file("conan_recipes.json")


# ---------------------------------------------------------------------------
# Resource Gathering Categories & Tool Detection
# ---------------------------------------------------------------------------

RESOURCE_CATEGORY_ALIASES: dict[str, str] = {
    "wood": "WOOD",
    "holz": "WOOD",
    "timber": "WOOD",
    "tree": "WOOD",
    "trees": "WOOD",
    "baum": "WOOD",
    "bäume": "WOOD",
    "baeume": "WOOD",
    "baumstamm": "WOOD",
    "bark": "WOOD",
    "rinde": "WOOD",
    "branch": "WOOD",
    "branches": "WOOD",
    "ast": "WOOD",
    "äste": "WOOD",
    "aeste": "WOOD",
    "stone": "STONE",
    "stein": "STONE",
    "steine": "STONE",
    "fels": "STONE",
    "felsen": "STONE",
    "rock": "STONE",
    "rocks": "STONE",
    "boulder": "STONE",
    "obsidian": "STONE",
    "iron": "IRON",
    "ironstone": "IRON",
    "eisen": "IRON",
    "eisenerz": "IRON",
    "eisenstein": "IRON",
    "silver": "IRON",
    "silber": "IRON",
    "gold": "IRON",
    "starmetal": "IRON",
    "sternmetall": "IRON",
    "ore": "IRON",
    "erz": "IRON",
    "coal": "COAL",
    "kohle": "COAL",
    "brimstone": "BRIMSTONE",
    "schwefel": "BRIMSTONE",
    "sulfur": "BRIMSTONE",
    "crystal": "BRIMSTONE",
    "kristall": "BRIMSTONE",
    "kristalle": "BRIMSTONE",
    "fiber": "FIBER",
    "plant fiber": "FIBER",
    "pflanzenfaser": "FIBER",
    "pflanzenfasern": "FIBER",
    "faser": "FIBER",
    "fasern": "FIBER",
    "plant": "FIBER",
    "plants": "FIBER",
    "pflanze": "FIBER",
    "pflanzen": "FIBER",
    "aloe": "FIBER",
    "bush": "FIBER",
    "bushes": "FIBER",
    "busch": "FIBER",
    "büsche": "FIBER",
    "buesche": "FIBER",
    "strauch": "FIBER",
    "sträucher": "FIBER",
    "straeucher": "FIBER",
    "berry": "FIBER",
    "berries": "FIBER",
    "beere": "FIBER",
    "beeren": "FIBER",
    "herb": "FIBER",
    "herbs": "FIBER",
    "kraut": "FIBER",
    "kräuter": "FIBER",
    "kraeuter": "FIBER",
    "grass": "FIBER",
    "gras": "FIBER",
    "flower": "FIBER",
    "flowers": "FIBER",
    "blume": "FIBER",
    "blumen": "FIBER",
    "lotus": "FIBER",
    "mushroom": "FIBER",
    "pilz": "FIBER",
    "pilze": "FIBER",
    "any": "ANY",
    "all": "ANY",
    "alles": "ANY",
    "rohstoffe": "ANY",
    "resources": "ANY",
    "stop": "STOP",
    "stopp": "STOP",
    "halt": "STOP",
    "aufhören": "STOP",
    "none": "STOP",
    "cancel": "STOP",
}

# Preferred tool keywords per resource category (checked against equipped weapon + inventory)
_TOOL_KEYWORDS_BY_CATEGORY: dict[str, tuple[str, ...]] = {
    "WOOD": ("hatchet", "pickaxe", "axt", "beil", "spitzhacke", "axe"),
    "STONE": ("pick", "pickaxe", "spitzhacke", "hacke"),
    "IRON": ("pick", "pickaxe", "spitzhacke", "hacke"),
    "COAL": ("pick", "pickaxe", "spitzhacke", "hacke"),
    "BRIMSTONE": ("pick", "pickaxe", "spitzhacke", "hacke"),
    "FIBER": ("sickle", "sichel", "scythe"),
    "ANY": ("pick", "pickaxe", "hatchet", "sickle", "spitzhacke", "beil", "sichel", "axe"),
}

_ANY_TOOL_KEYWORDS: tuple[str, ...] = (
    "pick",
    "pickaxe",
    "hatchet",
    "sickle",
    "cleaver",
    "skinning knife",
    "spitzhacke",
    "beil",
    "sichel",
    "hackmesser",
)

_GATHER_HINT_RE = re.compile(
    r"\b(gather|harvest|mine|chop|farm|forage|wood|stone|iron|ironstone|coal|brimstone|fiber|bush\w*|plant\w*|aloe|lotus|berr\w*|"
    r"abbau\w*|sammel\w*|ernt\w*|pflück\w*|mäh\w*|hack\w*|holz|baum\w*|bäum\w*|stein\w*|fels\w*|eisen\w*|kohle|schwefel|kristall\w*|"
    r"faser\w*|pflanz\w*|busch\w*|büsch\w*|strauch\w*|sträuch\w*|beere\w*|kraut\w*|kräut\w*|spitzhacke|axt|beil|sichel)\b",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Workstation / Chest / Furniture Detection
# ---------------------------------------------------------------------------

_WORKSTATION_OR_CHEST_KEYWORDS: tuple[str, ...] = (
    "furnace",
    "campfire",
    "stove",
    "bonfire",
    "fireplace",
    "hearth",
    "cauldron",
    "blacksmith",
    "carpenter",
    "armorer",
    "tanner",
    "tannery",
    "alchem",
    "artisan",
    "tinker",
    "casting",
    "grinder",
    "dryer",
    "fluid press",
    "fermentation",
    "preservation",
    "fridge",
    "ice box",
    "kühlschrank",
    "kuehlschrank",
    "compost",
    "wheel of pain",
    "thaumaturgy",
    "bench",
    "kiln",
    "smelter",
    "forge",
    "grill",
    "firepit",
    "hearth",
    "kitchen",
    "anvil",
    "loom",
    "mill",
    "smoker",
    "barrel",
    "chest",
    "box",
    "cupboard",
    "cabinet",
    "vault",
    "crate",
    "ofen",
    "lagerfeuer",
    "herd",
    "schmiede",
    "werkbank",
    "truhe",
    "kiste",
)

_SEAT_KEYWORDS: tuple[str, ...] = (
    "chair",
    "stool",
    "bench",
    "throne",
    "couch",
    "sofa",
    "loveseat",
    "divan",
    "seat",
    "armchair",
    "stuhl",
    "hocker",
    "bank",
    "thron",
    "sessel",
)

_BED_KEYWORDS: tuple[str, ...] = (
    "bed",
    "bedroll",
    "divan",
    "mattress",
    "cot",
    "bett",
    "lager",
)

_BONDAGE_KEYWORDS: tuple[str, ...] = (
    "pillory",
    "cross",
    "cage",
    "rack",
    "shackle",
    "stock",
    "stocks",
    "post",
    "wheel",
    "gibbet",
    "torture",
    "bondage",
    "frame",
    "restraint",
    "pranger",
    "kreuz",
    "käfig",
    "fessel",
)

# Specific Conan crafting station ID -> readable station search query
_STATION_ID_HINTS: dict[str, str] = {
    "89101": "Furnace",
    "89001": "Campfire",
    "89010": "Stove",
    "18509": "Stove",
    "89102": "Blacksmith",
    "89301": "Blacksmith",
    "89103": "Cauldron",
    "89104": "Tannery",
    "89105": "Armorer",
    "89201": "Armorer",
    "18523": "Armorer",
    "89401": "Carpenter",
    "89402": "Carpenter",
    "18528": "Carpenter",
    "18506": "Dryer",
    "18505": "Fluid Press",
    "18504": "Fermentation",
    "18510": "Grinder",
    "18512": "Artisan",
    "18526": "Delving",
    "18539": "Alchemist",
    "18543": "Dyer",
    "18545": "Tinker",
    "18546": "Casting",
}

_GROUND_OVERRIDE_RE = re.compile(
    r"\b(on the ground|on the floor|in the sand|in the dirt|on the grass|am boden|auf dem boden|im sand)\b",
    re.IGNORECASE,
)


def normalize_resource_category(raw: str) -> str:
    """Normalize a resource name into a canonical UE5 category token."""
    clean = re.sub(r"\s+", " ", (raw or "").strip().lower())
    if not clean:
        return "ANY"
    if clean in RESOURCE_CATEGORY_ALIASES:
        return RESOURCE_CATEGORY_ALIASES[clean]
    for alias, cat in RESOURCE_CATEGORY_ALIASES.items():
        if alias in clean:
            return cat
    return clean.upper()


def has_any_gather_tool(items: Iterable[str]) -> bool:
    """Return True if the thrall has any gathering tool equipped or in inventory."""
    for item in items:
        low = (item or "").strip().lower()
        if not low:
            continue
        if any(kw in low for kw in _ANY_TOOL_KEYWORDS):
            return True
    return False


def detect_gather_tool(items: Iterable[str], category: str) -> str | None:
    """Return the best matching gathering tool item name for *category*, or None."""
    cat = normalize_resource_category(category)
    kws = _TOOL_KEYWORDS_BY_CATEGORY.get(cat, _ANY_TOOL_KEYWORDS)
    # Respect keyword priority order (e.g. Hatchet before Pickaxe for WOOD)
    clean_items = [str(it).strip() for it in items if str(it).strip()]
    for kw in kws:
        for it in clean_items:
            if kw in it.lower():
                return it
    return None


def chat_mentions_gathering(text: str) -> bool:
    """Return True if the incoming event/chat mentions harvesting or resources."""
    return bool(_GATHER_HINT_RE.search(text or ""))


def has_nearby_workstation_or_chest(nearby_objects: Iterable[str]) -> bool:
    """Return True if any crafting station or storage chest is in *nearby_objects*."""
    for obj in nearby_objects:
        low = (obj or "").strip().lower()
        if any(kw in low for kw in _WORKSTATION_OR_CHEST_KEYWORDS):
            return True
    return False


def _nearby_contains_any(nearby_objects: Iterable[str], keywords: tuple[str, ...]) -> str | None:
    """Return the first matching keyword if any object in *nearby_objects* matches."""
    for obj in nearby_objects:
        low = (obj or "").strip().lower()
        for kw in keywords:
            if kw in low:
                return kw
    return None


def infer_furniture_query_for_pose(
    pose_name: str,
    chat_text: str,
    nearby_objects: Iterable[str],
    *,
    is_emote: bool = False,
) -> str | None:
    """Return a UE5 furniture query (``'SEAT'``, ``'BED'``, ``'BONDAGE'``, or specific name)
    when the requested pose/emote should walk to an unoccupied chair, bed, or bondage device.

    Returns ``None`` if the thrall explicitly asked for a ground/floor pose or no matching
    furniture exists in *nearby_objects*.
    """
    objs = list(nearby_objects)
    if not objs:
        return None

    low_pose = (pose_name or "").strip().lower()
    if not low_pose:
        return None

    # Explicit ground/floor intent never snaps onto a chair or bed
    if any(k in low_pose for k in ("ground", "floor", "kneel", "squat", "crouch")):
        if not any(k in low_pose for k in ("pillory", "cross", "cage", "rack", "shackle", "stock", "bondage")):
            return None
    if _GROUND_OVERRIDE_RE.search(chat_text or ""):
        return None

    # 1. Bondage / restraint devices (match specific device first if nearby!)
    if any(k in low_pose for k in ("pillory", "cross", "cage", "rack", "shackle", "stock", "bondage", "tied", "torture", "gibbet", "frame", "restraint", "bound")):
        for specific in ("pillory", "cross", "cage", "rack", "stock", "shackle", "gibbet", "wheel", "post"):
            if specific in low_pose and _nearby_contains_any(objs, (specific,)):
                return specific.capitalize()
        if _nearby_contains_any(objs, _BONDAGE_KEYWORDS):
            return "BONDAGE"

    # 2. Thrones / Chairs / Benches / Stools
    if "throne" in low_pose and _nearby_contains_any(objs, ("throne", "thron")):
        return "Throne"
    if (
        any(k in low_pose for k in ("chair", "armchair", "stool", "bench", "ledge", "sit"))
        or (is_emote and low_pose in ("sit", "sits", "sitting"))
    ):
        if _nearby_contains_any(objs, _SEAT_KEYWORDS):
            return "SEAT"

    # 3. Beds / Divans / Sleeping
    if (
        any(k in low_pose for k in ("bed", "sleep", "lie", "lying", "lounge", "nap"))
        or (is_emote and low_pose in ("sleep", "lounge"))
    ):
        if _nearby_contains_any(objs, _BED_KEYWORDS):
            return "BED"

    return None


# ---------------------------------------------------------------------------
# Real Conan Recipes & Items Catalog
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class ResolvedRecipe:
    recipe_id: int
    name: str
    station_hint: str
    ingredient_ids: tuple[int, ...]
    result_id: int = 0
    ingredients: tuple[tuple[int, int], ...] = ()

    @property
    def output_item_id(self) -> int:
        return self.result_id if self.result_id > 0 else self.recipe_id

    @property
    def ingredients_csv(self) -> str:
        if self.ingredients:
            return ",".join(f"{iid}:{qty}" for iid, qty in self.ingredients)
        return ",".join(str(i) for i in self.ingredient_ids) if self.ingredient_ids else "NONE"


_ITEM_ALIASES: dict[str, str] = {
    "stein": "stone",
    "steine": "stone",
    "fels": "stone",
    "holz": "wood",
    "rinde": "bark",
    "ast": "branch",
    "äste": "branch",
    "aeste": "branch",
    "faser": "plant fiber",
    "fasern": "plant fiber",
    "fiber": "plant fiber",
    "fibers": "plant fiber",
    "pflanzenfaser": "plant fiber",
    "pflanzenfasern": "plant fiber",
    "samen": "seeds",
    "seed": "seeds",
    "eisen": "ironstone",
    "eisenerz": "ironstone",
    "eisenstein": "ironstone",
    "iron": "ironstone",
    "iron ore": "ironstone",
    "eisenbarren": "iron bar",
    "stahl": "steel bar",
    "stahlbarren": "steel bar",
    "kohle": "coal",
    "schwefel": "brimstone",
    "kristall": "crystal",
    "kristalle": "crystal",
    "aloe": "aloe leaves",
    "beere": "highland berries",
    "beeren": "highland berries",
    "berries": "highland berries",
    "brei": "gruel",
    "eis": "ice",
    "leder": "leather",
    "haut": "hide",
    "fell": "hide",
    "knochen": "bone",
    "harz": "resin",
    "öl": "oil",
    "teer": "tar",
    "ziegel": "brick",
    "salz": "salt",
    "fleisch": "savoury flesh",
    "brot": "bread",
}

_STATION_SYNONYM_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("campfire", ("campfire", "bonfire", "grill", "firepit", "fire pit", "cooking", "roast")),
    ("lagerfeuer", ("campfire", "bonfire", "grill", "firepit", "fire pit")),
    ("grill", ("grill", "campfire", "bonfire", "firepit", "fire pit")),
    ("stove", ("stove", "kitchen", "hearth", "oven")),
    ("herd", ("stove", "kitchen", "hearth", "oven")),
    ("ofen", ("stove", "furnace", "kiln", "oven", "hearth")),
    ("oven", ("stove", "furnace", "kiln", "oven", "hearth")),
    ("furnace", ("furnace", "kiln", "smelter", "foundry")),
    ("schmelzofen", ("furnace", "kiln", "smelter", "foundry")),
    ("truhe", ("chest", "box", "cupboard", "cabinet", "vault", "crate")),
    ("kiste", ("chest", "box", "crate", "preservation box")),
    ("kühlbox", ("preservation box", "preservation", "fridge", "ice box")),
    ("kuehlbox", ("preservation box", "preservation", "fridge", "ice box")),
    ("fridge", ("fridge", "preservation box", "preservation", "ice box", "cooler")),
    ("kühlschrank", ("fridge", "preservation box", "preservation", "ice box", "cooler")),
    ("kuehlschrank", ("fridge", "preservation box", "preservation", "ice box", "cooler")),
    ("box", ("preservation box", "box", "chest")),
    ("blacksmith", ("blacksmith", "forge", "anvil", "smithy", "weaponsmith")),
    ("schmiede", ("blacksmith", "forge", "anvil", "smithy")),
    ("carpenter", ("carpenter", "woodwork", "sawmill", "lumber", "bowyer")),
    ("armorer", ("armorer", "armourer", "armor", "tailor", "loom")),
    ("tannery", ("tannery", "tanner", "tanning", "leatherwork")),
    ("cauldron", ("cauldron", "alchem", "apothecary", "brewing", "elixir")),
    ("alchemist", ("alchemist", "alchem", "cauldron", "apothecary")),
    ("dryer", ("dryer", "drying", "smoker", "dehydrat")),
    ("fluid press", ("fluid press", "press", "crusher")),
    ("grinder", ("grinder", "mill", "mortar")),
    ("artisan", ("artisan", "worktable", "craft table", "sculptor")),
    ("tinker", ("tinker", "tinkering")),
    ("dyer", ("dyer", "dye")),
    ("fermentation", ("fermentation", "barrel", "brewer", "brewery")),
    ("werkbank", ("bench", "carpenter", "armorer", "artisan", "tinker")),
)


def build_station_query_spec(station_query: str, nearby_objects: Iterable[str]) -> str:
    """Return a ';'-separated station search spec for UE5 MatchesStationQuery.

    If *station_query* directly matches an object in *nearby_objects* (e.g. ``Grill``
    or ``Improved Stove``), returns ONLY that exact clean name so a closer unrelated
    station can never hijack a targeted ``[TAKE:]`` / ``[STORE:]`` / ``[CRAFT:]``.
    Otherwise expands via non-overlapping synonyms so UE5's 25m scan still finds
    modded stations (e.g. ``Campfire`` -> ``Campfire;Bonfire;Grill;Firepit``) even
    when >10 objects are nearby.
    """
    raw = (station_query or "").strip()
    if not raw:
        return "Chest;Box;Cupboard;Cabinet;Crate"
    if raw.upper() == "ANY":
        return "ANY"

    low = raw.lower()
    objs = [
        re.sub(r"\s*\(\d+m[^)]*\)\s*$", "", str(o)).strip()
        for o in nearby_objects
        if str(o).strip()
    ]

    # 1. Exact/substring match already present in nearby_objects -> stay strictly targeted!
    for obj in objs:
        if low in obj.lower():
            return obj.replace("|", " ").replace(";", " ").strip()

    # 2. Check synonym group (e.g. "Campfire" -> nearby "Grill", or "Ofen" -> nearby "Improved Stove")
    parts: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip().replace("|", " ").replace(";", " ")
        if t and t.lower() not in seen:
            seen.add(t.lower())
            parts.append(t)

    matched_group: tuple[str, ...] | None = None
    for alias, candidates in _STATION_SYNONYM_GROUPS:
        if alias == low or alias in low:
            matched_group = candidates
            # If one of the synonyms IS already right there in nearby_objects, target it directly!
            for cand in candidates:
                for obj in objs:
                    if cand in obj.lower():
                        return obj.replace("|", " ").replace(";", " ").strip()
            break

    # 3. Not seen in NearbyObjects (e.g. >10 objects cap) -> send full ';'-separated alias list
    _add(raw)
    if matched_group:
        for cand in matched_group:
            _add(cand.title())

    return ";".join(parts[:8]) if parts else raw


def normalize_station_query(station_query: str, nearby_objects: Iterable[str]) -> str:
    """Resolve German or colloquial station names (e.g. 'Oven'/'Ofen') to a nearby station name."""
    raw = (station_query or "").strip()
    if not raw:
        return "Chest"
    low = raw.lower()
    objs = [re.sub(r"\s*\(\d+m[^)]*\)\s*$", "", str(o)).strip() for o in nearby_objects if str(o).strip()]

    # 1. Exact/substring match already present in nearby_objects
    for obj in objs:
        if low in obj.lower():
            return raw

    # 2. Try synonym group (e.g. "Oven" / "Ofen" -> nearby "Improved Stove" or "Furnace")
    for alias, candidates in _STATION_SYNONYM_GROUPS:
        if alias in low:
            for cand in candidates:
                for obj in objs:
                    if cand in obj.lower():
                        return obj
            return candidates[0].title()

    return raw


_RECIPE_ALIASES: dict[str, str] = {
    "eisenbarren": "iron bar",
    "stahlbarren": "steel bar",
    "gehärteter stahlbarren": "hardened steel bar",
    "gehaerteter stahlbarren": "hardened steel bar",
    "sternmetallbarren": "star metal bar",
    "geformtes holz": "shaped wood",
    "isoliertes holz": "insulated wood",
    "trockenholz": "dry wood",
    "zwirn": "twine",
    "schnur": "twine",
    "bogen": "hunting bow",
    "jagdbogen": "hunting bow",
    "sternmetallbogen": "star metal bow",
    "brei": "gruel",
    "ziegel": "brick",
    "gehärteter ziegel": "hardened brick",
    "gehaerteter ziegel": "hardened brick",
    "leder": "leather",
    "dickes leder": "thick leather",
    "seide": "silk",
    "brot": "bread",
    "öl": "oil",
    "teer": "tar",
    "stahlfeuer": "steelfire",
    "alchemistische basis": "alchemical base",
    "glas": "glass",
    "eisenverstärkung": "iron reinforcement",
    "stahlverstärkung": "steel reinforcement",
}

_CRAFT_INTENT_RE = re.compile(
    r"\b(craft\w*|make|smelt\w*|cook\w*|bake\w*|brew\w*|forge\w*|build\w*|recipe\w*|bow|bar|bars|gruel|brick\w*|leather|wood|twine|steel|iron|"
    r"fridge|preservation|ingredient\w*|dish\w*|meal\w*|food|menu|"
    r"herstell\w*|mach\w*|schmelz\w*|koch\w*|back\w*|brau\w*|schmied\w*|rezept\w*|bogen|barren|ziegel|leder|brei|holz|zwirn|schnur|brot|seide|"
    r"kühlschrank|kuehlschrank|kühlbox|kuehlbox|zutat\w*|gericht\w*|essen|speise\w*)\b",
    re.IGNORECASE,
)

_COOKING_FOCUS_RE = re.compile(
    r"\b(cook\w*|bake\w*|dish\w*|meal\w*|food|fridge|preservation|stove|grill|campfire|gruel|bread|feast|soup|stew|roast|"
    r"koch\w*|back\w*|gericht\w*|essen|kühlschrank|kuehlschrank|kühlbox|kuehlbox|herd|ofen|brei|brot|suppe|braten|speise\w*)\b",
    re.IGNORECASE,
)

_OPEN_RECIPE_CHOICE_RE = re.compile(
    r"\b(fridge|preservation|ingredient\w*|dish\w*|meal\w*|menu|choose|decide|pick|suggest|what\s+can\s+you|"
    r"kühlschrank|kuehlschrank|kühlbox|kuehlbox|zutat\w*|gericht\w*|such\s+dir|entscheid\w*|aussuch\w*|auswähl\w*|was\s+kannst\s+du|was\s+gibt|vorhanden\w*)\b",
    re.IGNORECASE,
)

_CONTAINER_PEEK_RE = re.compile(r"\(\d+m:\s*(.+?)\)\s*$")


class ConanCraftingCatalog:
    """Lookup index over Conan Exiles Enhanced's exported ``conan_recipes.json``."""

    def __init__(self, catalog_path: Path | None = None) -> None:
        self.path = catalog_path or _DEFAULT_CATALOG_PATH
        self._recipes: dict[str, dict[str, Any]] = {}
        self._items: dict[str, int] = {}
        self._item_names_by_id: dict[int, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            logger.warning("Crafting catalog not found at %s; crafting lookup disabled.", self.path)
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._recipes = data.get("recipes") or {}
            self._items = {str(k).lower(): int(v) for k, v in (data.get("items") or {}).items()}
            self._item_names_by_id = {}
            for k, v in self._items.items():
                # Keep shortest canonical English name per item ID
                if v not in self._item_names_by_id or len(k) < len(self._item_names_by_id[v]):
                    self._item_names_by_id[v] = k.title()
            logger.info(
                "Loaded Conan crafting catalog: %d recipes, %d items from %s",
                len(self._recipes),
                len(self._items),
                self.path.name,
            )
        except Exception as exc:
            logger.warning("Failed to load crafting catalog %s: %s", self.path, exc)

    def resolve_recipe(self, query: str, station_override: str = "") -> ResolvedRecipe | None:
        """Resolve a recipe name (English or German alias) into a ``ResolvedRecipe``."""
        raw = re.sub(r"\s+", " ", (query or "").strip().lower())
        if not raw or not self._recipes:
            return None
        raw = _RECIPE_ALIASES.get(raw, raw)

        entry = self._recipes.get(raw)
        if entry is None:
            # Singularize simple plural ("iron bars" -> "iron bar")
            if raw.endswith("s") and raw[:-1] in self._recipes:
                entry = self._recipes[raw[:-1]]
            else:
                # Shortest substring match wins
                matches = [
                    (len(k), v)
                    for k, v in self._recipes.items()
                    if raw in k or k in raw
                ]
                if matches:
                    matches.sort(key=lambda pair: pair[0])
                    entry = matches[0][1]

        if entry is None:
            return None

        st_hint = station_override.strip()
        if not st_hint:
            raw_st = str(entry.get("stations") or "").strip()
            first_st = raw_st.split(",")[0].strip() if raw_st else ""
            st_hint = _STATION_ID_HINTS.get(first_st, "ANY")

        ing_pairs: list[tuple[int, int]] = []
        for ing in (entry.get("ingredients") or ()):
            if isinstance(ing, (list, tuple)) and ing and int(ing[0]) > 0:
                iid = int(ing[0])
                iqty = int(ing[1]) if len(ing) >= 2 and int(ing[1]) > 0 else 1
                ing_pairs.append((iid, iqty))
        ing_ids = tuple(iid for iid, _ in ing_pairs)
        res_id = int(entry.get("result_id") or entry["id"])
        return ResolvedRecipe(
            recipe_id=int(entry["id"]),
            name=str(entry["name"]),
            station_hint=st_hint or "ANY",
            ingredient_ids=ing_ids,
            result_id=res_id,
            ingredients=tuple(ing_pairs),
        )

    def _station_label_for_entry(self, entry: dict[str, Any]) -> str:
        raw_st = str(entry.get("stations") or "").strip()
        first_st = raw_st.split(",")[0].strip() if raw_st else ""
        if first_st in ("", "0"):
            return "Hand-craft"
        return _STATION_ID_HINTS.get(first_st, "Workstation")

    def _resolve_exact_item_id(self, name: str) -> int | None:
        raw = re.sub(r"\s+", " ", (name or "").strip().lower())
        if not raw or raw == "empty":
            return None
        raw = _ITEM_ALIASES.get(raw, raw)
        if raw in self._items:
            return self._items[raw]
        if raw.endswith("s") and raw[:-1] in self._items:
            return self._items[raw[:-1]]
        return None

    def _collect_available_items(
        self,
        inventory: Iterable[str],
        nearby_objects: Iterable[str],
    ) -> dict[int, int]:
        """Sum exact item template quantities across inventory + <=8m container peeks."""
        available: dict[int, int] = {}

        def _add_token(tok: str) -> None:
            t = tok.strip()
            if not t or t.lower() == "empty":
                return
            qty = 1
            m_tr = re.match(r"^(.+?)\s*[x×]\s*(\d+)$", t, re.IGNORECASE)
            m_ld = re.match(r"^(\d+)\s*[x×]\s+(.+)$", t, re.IGNORECASE)
            if m_tr:
                name = m_tr.group(1).strip()
                qty = max(1, int(m_tr.group(2)))
            elif m_ld:
                qty = max(1, int(m_ld.group(1)))
                name = m_ld.group(2).strip()
            else:
                name = t
            iid = self._resolve_exact_item_id(name)
            if iid is not None:
                available[iid] = available.get(iid, 0) + qty

        for item in inventory:
            _add_token(str(item))
        for obj in nearby_objects:
            m = _CONTAINER_PEEK_RE.search(str(obj))
            if m:
                for part in m.group(1).split(";"):
                    _add_token(part)
        return available

    @staticmethod
    def _station_is_nearby(st_label: str, nearby_objects: Iterable[str]) -> bool:
        """Check whether a workstation matching *st_label* exists in *nearby_objects*."""
        low_st = st_label.strip().lower()
        objs_low = [
            re.sub(r"\s*\(\d+m[^)]*\)\s*$", "", str(o)).strip().lower()
            for o in nearby_objects
            if str(o).strip()
        ]
        if not objs_low:
            return False
        candidates: tuple[str, ...] = (low_st,)
        for alias, grp in _STATION_SYNONYM_GROUPS:
            if alias == low_st:
                candidates = grp
                break
        return any(cand in obj for obj in objs_low for cand in candidates)

    def build_craftable_suggestions(
        self,
        inventory: Iterable[str],
        nearby_objects: Iterable[str],
        *,
        cooking_focus: bool = False,
        max_results: int = 6,
    ) -> str:
        """Return ``CraftableNow: ...`` listing real recipes craftable right now from available items."""
        if not self._recipes:
            return ""
        available = self._collect_available_items(inventory, nearby_objects)
        if not available:
            return ""

        matches: list[tuple[tuple[int, int, int, int], str]] = []
        seen_results: set[int] = set()
        for ent in self._recipes.values():
            st_label = self._station_label_for_entry(ent)
            if st_label in ("Hand-craft", "Workstation"):
                continue
            if cooking_focus and st_label not in ("Stove", "Campfire"):
                continue
            if not self._station_is_nearby(st_label, nearby_objects):
                continue

            ings = [
                (int(i[0]), int(i[1]))
                for i in (ent.get("ingredients") or ())
                if isinstance(i, (list, tuple)) and len(i) >= 2 and int(i[0]) > 0 and int(i[1]) > 0
            ]
            if not ings:
                continue
            if not all(available.get(iid, 0) >= qty for iid, qty in ings):
                continue

            res_id = int(ent.get("result_id") or ent["id"])
            if res_id in seen_results:
                continue
            seen_results.add(res_id)

            rname = str(ent["name"])
            if rname.startswith("XX_") or "Admin" in rname:
                continue

            ing_str = " + ".join(
                f"{qty}x {self._item_names_by_id.get(iid, f'Item#{iid}')}"
                for iid, qty in ings[:4]
            )
            label = f"{rname} (@ {st_label}: {ing_str})"
            # Prefer Stove dishes over basic Campfire items when cooking, and multi-ingredient recipes first
            stove_bonus = 1 if (cooking_focus and st_label == "Stove") else 0
            score = (stove_bonus, len(ings), sum(q for _, q in ings), -len(rname))
            matches.append((score, label))

        if not matches:
            return ""
        matches.sort(key=lambda pair: pair[0], reverse=True)
        chosen = [lbl for _, lbl in matches[:max_results]]
        return f"CraftableNow (using Inv + nearby containers): {', '.join(chosen)}"

    def build_recipe_hint_for_chat(
        self,
        text: str,
        *,
        inventory: Iterable[str] = (),
        nearby_objects: Iterable[str] = (),
    ) -> str:
        """Return compact ``RecipeHint:`` and/or ``CraftableNow:`` lines for crafting/cooking chat.

        - If chat names a specific recipe, returns ``RecipeHint: ...`` with 1 level of sub-ingredients.
        - If chat asks to cook/craft from available items/fridge (or names no specific recipe),
          scans ``inventory`` + ``<=8m`` container peeks in ``nearby_objects`` against all 2,800
          recipes and returns ``CraftableNow: ...`` so the Kin can pick a real recipe herself.
        """
        if not text or not self._recipes or not _CRAFT_INTENT_RE.search(text):
            return ""
        low = re.sub(r"[^\w\s'-]", " ", text.lower())
        low = re.sub(r"\s+", " ", low).strip()
        if not low:
            return ""

        lines: list[str] = []

        # 1. Specific recipe lookup (German aliases + English recipe names; longest match wins)
        candidates: list[tuple[int, dict[str, Any]]] = []
        for alias, en_key in _RECIPE_ALIASES.items():
            if len(alias) >= 3 and re.search(rf"\b{re.escape(alias)}\b", low):
                ent = self._recipes.get(en_key)
                if ent:
                    candidates.append((len(alias) + 10, ent))

        for rkey, ent in self._recipes.items():
            if len(rkey) < 4:
                continue
            if rkey in low and re.search(rf"\b{re.escape(rkey)}s?\b", low):
                candidates.append((len(rkey), ent))

        if candidates:
            candidates.sort(key=lambda pair: pair[0], reverse=True)
            entry = candidates[0][1]
            st_label = self._station_label_for_entry(entry)
            ing_parts: list[str] = []
            for ing in (entry.get("ingredients") or ())[:5]:
                if not isinstance(ing, (list, tuple)) or len(ing) < 2:
                    continue
                iid, qty = int(ing[0]), int(ing[1])
                if iid <= 0 or qty <= 0:
                    continue
                iname = self._item_names_by_id.get(iid, f"Item#{iid}")
                sub_ent = self._recipes.get(iname.lower())
                if sub_ent and sub_ent.get("ingredients"):
                    sub_st = self._station_label_for_entry(sub_ent)
                    sub_ings = [
                        f"{int(si[1])}x {self._item_names_by_id.get(int(si[0]), str(si[0]))}"
                        for si in (sub_ent.get("ingredients") or ())[:3]
                        if isinstance(si, (list, tuple)) and len(si) >= 2 and int(si[0]) > 0
                    ]
                    if sub_ings:
                        ing_parts.append(f"{qty}x {iname} (@ {sub_st}: {' + '.join(sub_ings)})")
                    else:
                        ing_parts.append(f"{qty}x {iname} (@ {sub_st})")
                else:
                    ing_parts.append(f"{qty}x {iname}")
            if ing_parts:
                lines.append(f"RecipeHint: {entry['name']} @ {st_label} needs: {', '.join(ing_parts)}")

        # 2. Open-ended "what can I cook/craft from what's in the fridge/containers?" suggestions
        if (not lines or _OPEN_RECIPE_CHOICE_RE.search(text)) and (inventory or nearby_objects):
            cooking_focus = bool(_COOKING_FOCUS_RE.search(text))
            sugg = self.build_craftable_suggestions(
                inventory,
                nearby_objects,
                cooking_focus=cooking_focus,
            )
            if not sugg and cooking_focus:
                # Fallback to all nearby stations if no cooking recipes matched
                sugg = self.build_craftable_suggestions(
                    inventory,
                    nearby_objects,
                    cooking_focus=False,
                )
            if sugg:
                lines.append(sugg)

        return "\n".join(lines)

    def resolve_item_template_id(self, query: str) -> tuple[int, str] | None:
        """Resolve a Conan item name (English or German alias) into ``(template_id, canonical_name)``."""
        raw = re.sub(r"\s+", " ", (query or "").strip().lower())
        if not raw or not self._items:
            return None
        raw = _ITEM_ALIASES.get(raw, raw)
        if raw in self._items:
            return self._items[raw], raw.title()
        if raw.endswith("s") and raw[:-1] in self._items:
            return self._items[raw[:-1]], raw[:-1].title()
        matches = [(len(k), k, v) for k, v in self._items.items() if raw in k]
        if matches:
            matches.sort(key=lambda t: t[0])
            _, k, v = matches[0]
            return v, k.title()
        return None
