"""Devious Desires official pose catalog loader, semantic resolver, and context-aware prompt builder."""

from __future__ import annotations

import difflib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from paths import get_bundled_file

logger = logging.getLogger("conan_kindroid_bridge.dd_poses")

DEFAULT_CATALOG_PATH = get_bundled_file("dd_poses_catalog.json")

STOP_KEYWORDS = {"STOP", "NONE", "CLEAR", "CANCEL", "RESET", "OFF", "STAND", "STAND UP"}

_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "being",
        "by",
        "for",
        "from",
        "her",
        "him",
        "his",
        "i",
        "in",
        "into",
        "is",
        "it",
        "like",
        "me",
        "my",
        "of",
        "on",
        "or",
        "out",
        "pose",
        "position",
        "scene",
        "she",
        "he",
        "that",
        "the",
        "their",
        "them",
        "to",
        "up",
        "with",
        "your",
    }
)

# Lightweight morphology / synonym canonicalization for natural-language descriptions
_TOKEN_SYNONYMS: dict[str, str] = {
    "kneeling": "kneel",
    "kneels": "kneel",
    "knelt": "kneel",
    "sitting": "sit",
    "sits": "sit",
    "seated": "sit",
    "lying": "lie",
    "laying": "lie",
    "lay": "lie",
    "lies": "lie",
    "reclining": "lounge",
    "recline": "lounge",
    "lounging": "lounge",
    "leaning": "lean",
    "leans": "lean",
    "dancing": "dance",
    "dances": "dance",
    "sleeping": "sleep",
    "asleep": "sleep",
    "praying": "pray",
    "prays": "pray",
    "crawling": "crawl",
    "crawls": "crawl",
    "hugging": "hug",
    "hugs": "hug",
    "embracing": "embrace",
    "kissing": "kiss",
    "kisses": "kiss",
    "cuddling": "cuddle",
    "snuggling": "cuddle",
    "snuggle": "cuddle",
    "spooning": "spoon",
    "spanking": "spank",
    "spanked": "spank",
    "groping": "grope",
    "groped": "grope",
    "choking": "choke",
    "straddling": "straddle",
    "riding": "cowgirl",
    "bending": "bend",
    "bent": "bend",
    "spreading": "spread",
    "presenting": "present",
    "struggling": "struggle",
    "bound": "bound",
    "tied": "bound",
    "chained": "bound",
    "shackled": "bound",
    "restrained": "restraint",
    "cuffs": "cuff",
    "handcuffs": "cuff",
    "handcuffed": "cuff",
    "masturbating": "masturbate",
    "masturbation": "masturbate",
    "playing": "play",
    "cooking": "cook",
    "sweeping": "sweep",
    "dusting": "dust",
    "wiping": "wipe",
    "washing": "wash",
    "cleaning": "clean",
    "flirting": "flirt",
    "flirty": "flirt",
    "seductively": "seductive",
    "sensually": "sensual",
    "submissively": "submissive",
    "obediently": "obedient",
    "rear": "butt",
    "ass": "butt",
    "boobs": "breasts",
    "tits": "breasts",
    "cleavage": "breasts",
    "cunnilingus": "eating",
    "licking": "oral",
    "blowjob": "bj",
    "handjob": "hj",
    "doggystyle": "doggy",
    "backwards": "backward",
    "forwards": "forward",
    "shoulders": "shoulder",
    "elbows": "elbow",
    "knees": "knee",
    "legs": "leg",
    "arms": "arm",
    "hands": "hand",
    "feet": "foot",
    "crying": "shame",
    "ashamed": "shame",
    "embarrassed": "shy",
    "blushing": "flustered",
    "unconscious": "unconscious",
    "fainted": "unconscious",
    "collapsed": "defeat",
    "weary": "tired",
    "exhausted": "tired",
}


@dataclass(frozen=True, slots=True)
class PoseMatch:
    """A resolved single-actor Devious Desires montage."""

    layer: str  # "POSE", "ARMS", "EYES", "MOUTH"
    name: str
    asset_path: str
    category: str = ""
    description: str = ""


@dataclass(frozen=True, slots=True)
class PartnerSceneMatch:
    """A resolved 2-actor Devious Desires partner scene (Actor A + Actor B)."""

    name: str
    stem: str
    actor_a_path: str
    actor_b_path: str
    category: str = ""
    roles: str = ""
    description: str = ""


@dataclass(frozen=True, slots=True)
class ExternalPartnerMatch:
    """Resolved player-initiated Devious Desires (or mod) partner animation."""

    scene_name: str
    description: str = ""
    category: str = ""
    roles: str = ""
    kin_role: str = ""
    matched_catalog: bool = False
    is_partner_match: bool = True


def _extract_asset_name(raw: str) -> str:
    """Extract bare UE asset name from either a full soft path or an object name."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    if "." in s:
        s = s.rsplit(".", 1)[-1]
    return s.strip()


def _montage_stem_and_role(asset_name: str) -> tuple[str, str]:
    """Strip montage/actor suffixes -> (lowercased_stem, 'Actor A'|'Actor B'|'Actor C'|'')."""
    base = _extract_asset_name(asset_name)
    if not base:
        return "", ""
    # Strip trailing _Montage or _M (case-insensitive)
    base = re.sub(r"_(?:montage|m)$", "", base, flags=re.I)
    role = ""
    m = re.search(r"_([A-E])(?:_[FM])?$", base, flags=re.I)
    if m:
        role = f"Actor {m.group(1).upper()}"
        base = base[: m.start()]
    return base.lower(), role


def _prettify_montage_name(asset_name: str) -> str:
    """Convert a raw UE montage asset name into a readable pose label."""
    base = _extract_asset_name(asset_name)
    if not base:
        return "Partner Pose"
    base = re.sub(r"^(?:FTDD|DD|RP)_(?:pA|cA|Anim|emote|Conan_Anim)_?", "", base, flags=re.I)
    base = re.sub(r"^(?:FTDD|DD|RP)_", "", base, flags=re.I)
    base = re.sub(r"_(?:montage|m)$", "", base, flags=re.I)
    base = re.sub(r"_[A-E](?:_[FM])?$", "", base, flags=re.I)
    # Split camelCase and underscores
    base = re.sub(r"([a-z])([A-Z])", r"\1 \2", base)
    base = re.sub(r"[_\-]+", " ", base)
    base = re.sub(r"\s+", " ", base).strip()
    return base or _extract_asset_name(asset_name)


def _norm(text: str) -> str:
    """Normalize pose query text for token & fuzzy comparison."""
    s = text.lower().strip()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _semantic_tokens(text: str) -> set[str]:
    """Extract canonicalized non-stopword tokens for semantic matching."""
    out: set[str] = set()
    for tok in _norm(text).split():
        if tok in _STOP_WORDS:
            continue
        if len(tok) <= 1 and not tok.isdigit():
            continue
        out.add(_TOKEN_SYNONYMS.get(tok, tok))
    return out


# Curated high-priority aliases -> verified official DD catalog titles
_SOLO_ALIASES: dict[str, str] = {
    # Sitting & Chairs
    "sit": "Sit On Ground",
    "sit down": "Sit On Ground",
    "sit ground": "Sit On Ground",
    "sit floor": "Sit On Ground",
    "sit crossed": "Sit On Ground - Crossed Legs",
    "sit curled": "Sit On Ground - Curled Up",
    "sit seductive": "Sit On Ground - On Side Relaxed",
    "sit chair": "Sit On Chair - Default",
    "sit throne": "Sit On Chair - Throne (Female)",
    "throne": "Sit On Chair - Throne (Female)",
    "sit chair crossed": "Sit On Chair - Crossed",
    "sit chair relaxed": "Sit On Chair - Relaxed",
    "sit chair tied": "Sit On Chair - Tied",
    "sit chair spread": "Sit On Chair - Legs Up (Spread)",
    "sit edge": "Sit On Ledge - Casual 1",
    "sit ledge": "Sit On Ledge - Casual 1",
    # Lying, Lounging & Sleeping
    "lie": "Lie On Ground - Back",
    "lie down": "Lie On Ground - Back",
    "lay": "Lie On Ground - Back",
    "lay down": "Lie On Ground - Back",
    "lie back": "Lie On Ground - Back",
    "lie prone": "Lie On Ground - Prone",
    "lie belly": "Lie On Ground - Cute Belly",
    "lounge": "Lie On Ground - Lounging",
    "recline": "Lie On Ground - Lounging",
    "seductive lay": "Lie On Ground - Seductive",
    "lounge seductive": "Lie On Ground - Seductive",
    "sleep": "Sleep - On Back (Female)",
    "sleep back": "Sleep - On Back (Female)",
    "sleep side": "Sleep - Left Side (Female)",
    "sleep belly": "Sleep - On Belly (Female)",
    # Kneeling & Submission
    "kneel": "Kneel",
    "kneeling": "Kneel",
    "kneel submissive": "Kneeling - Straight",
    "kneel straight": "Kneeling - Straight",
    "kneel bend": "Kneeling - Bend Down",
    "kneel spread": "Kneeling - Bend Down & Spread",
    "kneel tied": "Kneeling - Hands Tied",
    "grovel": "Grovel (Female)",
    "pray": "Religion - Praying On Knees",
    "praying": "Religion - Praying",
    # Standing Idles & Gestures
    "arms crossed": "Idle - Cross Arms (Female)",
    "cross arms": "Idle - Cross Arms (Female)",
    "hands on hips": "Idle - Arm On Hip",
    "shy": "Idle - Shy",
    "confident": "Idle - Confident",
    "arrogant": "Idle - Arrogant",
    "sassy": "Idle - Sassy",
    "noble": "Idle - Noble",
    "elegant": "Idle - Elegant",
    "stoic": "Idle - Stoic",
    "relax": "Idle - Morrigan",
    "bow": "Formal Bow",
    "curtsy": "Subservient Bow",
    "subservient bow": "Subservient Bow",
    "wave": "Casual Wave (Female)",
    "salute": "Formal Salute",
    "flirt": "Flirt - Charm",
    "come here": "Flirt - Come Here",
    "show off": "Flirt - Show Off",
    "blow kiss": "Passionate Kiss",
    "squirm": "Squirming",
    "self spank": "Self Spank",
    "wiggle": "Sexy Wiggle",
    # Leaning
    "lean": "Lean - On Wall",
    "lean wall": "Lean - On Wall",
    "lean back": "Lean - On Wall",
    "lean table": "Lean On - Table",
    "lean counter": "Lean On - Relaxed",
    "lean bend over": "Lean On - Bend Over",
    # Dance & Music
    "belly dance": "Belly Dance",
    "bellydance": "Belly Dance",
    "sexy dance": "Sexy Dance",
    "dance": "Belly Dance",
    "twerk": "Dance - Twerk",
    "hip hop": "Dance - Hip Hop",
    "salsa": "Dance - Salsa",
    "samba": "Dance - Samba",
    "play lute": "Play Lute",
    "lute": "Play Lute",
    "play fiddle": "Play Fiddle",
    "fiddle": "Play Fiddle",
    "play flute": "Play Flute",
    "flute": "Play Flute",
    "blow horn": "Blow Horn",
    # Magic & Religion
    "magic": "Spell - Idle 1",
    "cast spell": "Spell - Cast Area",
    "spell": "Spell - Flourish",
    "sorcery": "Sorcery - Demonology",
    "ritual": "Sorcery - Ritual",
    "levitate": "Levitate - Standing",
    # Workout & Activities
    "workout": "Air Squats",
    "squat": "Air Squats",
    "pushup": "Push Ups",
    "push ups": "Push Ups",
    "plank": "Plank",
    "jumping jacks": "Jumping Jacks",
    "cook": "Object - Frying",
    "cooking": "Object - Frying",
    "chop food": "Object - Cutting Food",
    "sweep": "Object - Sweeping",
    "dust": "Object - Feather Dusting",
    "clean": "Object - Wiping Surface",
    "wash dishes": "Object - Washing Dishes",
    "craft": "Woodworking",
    "smith": "Smithing",
    "drink": "Drinking (Female)",
    "eat": "Eating (Female)",
    # Combat, Stealth, Injury
    "guard": "Idle - Palace Guard",
    "cower": "Cowering",
    "surrender": "Surrender",
    "stealth": "Sneaky - Peek Right",
    "crouch": "Squat - Crouch Forward",
    "exhausted": "Exhausted",
    "injured": "Injured - Idle",
    "knockout": "Clean Knockout",
    "knocked out": "Defeat - Knocked Out",
    "faint": "Defeat - Unconscious",
    "unconscious": "Defeat - Unconscious",
    "dab": "Dab",
    "box": "Idle - Boxing",
    # BDSM / Bondage / Explicit Solo
    "bound": "Bound - Tied On Floor",
    "tied": "Bound - Frogtie",
    "frogtie": "Bound - Frogtie",
    "hogtied": "Bound - Hogtied",
    "hogtied struggle": "Bound - Hogtied Struggling",
    "spread eagle": "Bound - Spread Eagle",
    "strappado": "Rack - Strappado",
    "bdsm wait": "Pose - Wait",
    "wait": "Pose - Wait",
    "attention": "Pose - Attention",
    "inspection": "Pose - Inspection",
    "doll": "Pose - Doll",
    "present": "Pose - Doll Present",
    "nymph": "Pose - Nymph",
    "stool": "Pose - Stool",
    "table": "Pose - Table",
    "human table": "Pose - Table",
    "trophy": "Pose - Trophy",
    "ready to please": "Pose - Ready To Please",
    "bend over": "Pose - Bend Down",
    "bend down": "Pose - Bend Down",
    "butt spread": "Pose - Butt Spread",
    "spread": "Pose - Head Down & Spread",
    "show ass": "Pose - Show Off Butt",
    "show butt": "Pose - Show Off Butt",
    "massage face down": "Lie Down - Back Massage",
    "masturbate": "Masturbate (Female)",
    "masturbation": "Masturbate (Female)",
    "masturbate female": "Masturbate (Female)",
    "masturbate teasing": "Masturbate - Teasing (Female)",
    "masturbate wild": "Masturbate - Wild (Female)",
    "masturbate male": "Masturbate (Male)",
    "broken": "Pose - Broken",
    "broken ahegao": "Pose - Broken",
}

_ARM_ALIASES: dict[str, str] = {
    "arms crossed": "Restraint - Elbows Folded",
    "elbows folded": "Restraint - Elbows Folded",
    "hands on hips": "Converse - Arm On Hips (Both)",
    "hips": "Converse - Arm On Hips (Both)",
    "hip left": "Converse - Arm On Hips (Left)",
    "hip right": "Converse - Arm On Hips (Right)",
    "pray": "Religion - Arms Pray",
    "facepalm": "Converse - Facepalm",
    "cover face": "Converse - Cover Face",
    "shy": "Converse - Cover Face",
    "middle finger": "Taunt - Flip Off",
    "flip off": "Taunt - Flip Off",
    "surrender": "Surrender - Arms Centered",
    "hands up": "Surrender - Arms Up",
    "arms up": "Surrender - Arms Up",
    "hands behind head": "Surrender - Arms Behind Head",
    "overhead": "Lie On Ground - Arms Overhead",
    "arms down": "Converse - Arms Down",
    "neutral": "Converse - Arms Neutral",
    "interlock fingers": "Converse - Interlock Fingers",
    "armchair": "Sit - Arms On Armchair",
    "hug self": "Restraint - Around Body",
    "read book": "Object - Read Book",
    "read": "Object - Read Book",
    "hold book": "Object - Hold Book",
    "read letter": "Object - Hold Letter",
    "hold journal": "Object - Hold Journal",
    "hold drink": "Object - Hold Tankard",
    "tankard": "Object - Hold Tankard",
    "goblet": "Object - Hold Goblet",
    "carry plate": "Object - Carry Serving Plate",
    "carry crate": "Object - Carry Crate",
    "hold bag": "Object - Hold Bag",
    "cover chest": "Cover Up (Top Only)",
    "cover breasts": "Cover Up (Top Only)",
    "cover body": "Cover Up (Top & Bottom)",
    "cover pussy": "Cover Up (Bottom - Female)",
    "cover groin": "Cover Up (Bottom - Male)",
    "hands behind back": "Restraint - Behind Back",
    "tied behind back": "Restraint - Behind Back",
    "bound behind back": "Restraint - Behind Back",
    "reverse prayer": "Restraint - Reverse Prayer",
    "armbinder": "Restraint - Armbinder",
    "boxbinder": "Restraint - Boxbinder",
    "cuffs": "Restraint - Medieval Cuffs",
    "yoke": "Restraint - Yoke",
    "reach forward": "Converse - Reach Forward",
    "stop": "Converse - Stop / Push",
}

# Friendly mood/expression shorthands -> verified (eyes_title, mouth_title)
_FACE_COMBOS: dict[str, tuple[str | None, str | None]] = {
    "happy": ("Happy", "Happy Smile"),
    "smile": ("Happy", "Happy Smile"),
    "genuine smile": ("Happy", "Happy Smile"),
    "fake smile": ("Happy", "Fake Smile"),
    "grin": ("Joyful Squint", "Grin"),
    "bright smile": ("Happy", "Bright Smile"),
    "wide smile": ("Happy", "Wide Smile"),
    "smirk": ("Smug Left", "Smirk"),
    "smug": ("Smug Left", "Smug"),
    "wink": ("Wink Left", "Neutral Smile"),
    "wink left": ("Wink Left", "Neutral Smile"),
    "wink right": ("Wink Right", "Neutral Smile"),
    "angry": ("Angry Stare", "Angry Gritted"),
    "mad": ("Angry", "Angry"),
    "annoyed": ("Annoyed Stare", "Frown"),
    "scowl": ("Angry Stare", "Scowl Mad"),
    "sad": ("Look Down Shame", "Frown"),
    "frown": ("Look Down", "Frown"),
    "pout": ("Annoyed Stare", "Pouting"),
    "pouting": ("Annoyed Stare", "Pouting"),
    "shy": ("Look Down Shame", "Pursed Lips"),
    "shame": ("Look Down Shame", "Frown"),
    "flustered": ("Uncomfortable Flustered Left", "Neutral Parted"),
    "blush": ("Uncomfortable Flustered Left", "Bite Lip"),
    "pleading": ("Pleading", "Neutral Parted"),
    "scared": ("Fearful", "Scared"),
    "terrified": ("Terrified", "Scared"),
    "fear": ("Fearful", "Scared"),
    "shocked": ("Freaked", "Shocked"),
    "surprised": ("Startled", "Surprise Shocked"),
    "tired": ("Tired", "Neutral Parted"),
    "sleepy": ("Tired", "Neutral Parted"),
    "closed eyes": ("Closed", None),
    "eyes closed": ("Closed", None),
    "dazed": ("Dazed", "Neutral Parted"),
    "lust": ("Lustful", "Bite Lip"),
    "lustful": ("Lustful", "Bite Lip"),
    "seductive": ("Lustful Happy", "Bite Lip"),
    "bite lip": ("Lustful", "Bite Lip"),
    "lip bite": ("Lustful", "Bite Lip"),
    "ahegao": ("Ahegao", "O-Face"),
    "oface": ("Rolled Back", "O-Face"),
    "o face": ("Rolled Back", "O-Face"),
    "o-face": ("Rolled Back", "O-Face"),
    "ecstasy": ("Rolled Back", "O-Face"),
    "pleasure": ("Ahegao", "Open Mouth"),
    "crazed": ("Crazed", "Grin"),
    "confused": ("Suspicious", "Confused"),
    "suspicious": ("Suspicious", "Scoff"),
    "thinking": ("Look Up", "Contemplating"),
    "disgusted": ("Grimacing", "Disgusted"),
    "fang": ("Smug Left", "Flash Fang"),
    "excited": ("Happy", "Excited"),
    "poggers": ("Freaked", "Excited"),
    "kiss": ("Closed", "Pursed Lips"),
}

_PARTNER_ALIASES: dict[str, str] = {
    # Affection, Hugs & Carry
    "hug": "Hug",
    "back hug": "Backwards Hug",
    "backwards hug": "Backwards Hug",
    "romantic hug": "Romantic Hug",
    "side hug": "Romantic Side Hug",
    "clingy hug": "Clingy Side Hug",
    "touchy hug": "Touchy Hug",
    "grope hug": "Touchy Hug",
    "comfort hug": "Sitting - Comforting Hug",
    "comforting hug": "Sitting - Comforting Hug",
    "fia hug": "Sitting - Comforting Hug",
    "lifted hug": "Lifted Embrace",
    "lifted embrace": "Lifted Embrace",
    "kiss": "Romantic Kiss",
    "romantic kiss": "Romantic Kiss",
    "cuddle": "Cuddle 1",
    "cuddle 1": "Cuddle 1",
    "cuddle 2": "Cuddle 2",
    "embrace": "Romantic Side Hug",
    "lovers embrace": "Romantic Side Hug",
    "lap pillow": "Sitting - Lie Head On Lap",
    "head on lap": "Sitting - Lie Head On Lap",
    "lie head on lap": "Sitting - Lie Head On Lap",
    "hold hands": "Hold Hands - Facing Each Other",
    "hand hold": "Hold Hands - Facing Each Other",
    "hold hands side": "Hold Hands - Side By Side",
    "sit on lap": "Sit On Lap",
    "lap sit": "Sit On Lap",
    "spoon": "Spooning (Left)",
    "spooning": "Spooning (Left)",
    "spoon left": "Spooning (Left)",
    "spoon right": "Spooning (Right)",
    "curled spooning": "Curled Up Spooning (Left)",
    "bridal carry": "Carry - Bridal",
    "bridal": "Carry - Bridal",
    "carry": "Carry - Bridal",
    "unconscious carry": "Carry - Unconscious Bridal",
    "fireman carry": "Carry - Fireman",
    "fireman": "Carry - Fireman",
    "piggyback": "Carry - Piggy Back",
    "piggy back": "Carry - Piggy Back",
    "on shoulders": "Carry - On Shoulders",
    "over shoulder": "Carry - Over Shoulder",
    "massage": "Massage - Back",
    "back massage": "Massage - Back",
    "happy ending": "Massage - Happy Ending",
    # Dominance, Foreplay & Discipline
    "spank": "Held And Spanked",
    "spanking": "Held And Spanked",
    "grope": "Groped From Behind",
    "grope behind": "Groped From Behind",
    "grab struggle": "Grabbed - Struggle",
    "kiss feet": "Kiss Feet",
    "worship feet": "Kiss Feet",
    "foot worship": "Kiss Feet",
    "scold": "Scold & Kneel",
    "scold kneel": "Scold & Kneel",
    "sit tease": "Sitting - Teasing",
    "lap dance": "Sitting - Teasing",
    # Explicit Intercourse & Oral
    "cowgirl": "Cowgirl - Standard",
    "reverse cowgirl": "Cowgirl - Reverse",
    "cowgirl hug": "Cowgirl - Hug",
    "cowgirl collapsed": "Cowgirl - Collapsed",
    "cowgirl wild": "Cowgirl - Wild 1",
    "missionary": "Missionary - Standard",
    "missionary folded": "Missionary - Folded",
    "missionary wrapped": "Missionary - Wrapped",
    "missionary lift": "Missionary - Upright Lifted",
    "missionary upright": "Missionary - Upright",
    "missionary fast": "Missionary - Fast",
    "missionary vigorous": "Missionary - Vigorous",
    "mating press": "Missionary - Mating Press",
    "table missionary": "Missionary - On Table",
    "doggy": "Doggy - Standard",
    "doggystyle": "Doggy - Standard",
    "doggy style": "Doggy - Standard",
    "standing doggy": "Doggy - Standing",
    "stand doggy": "Doggy - Standing",
    "doggy upright": "Doggy - Standing Upright",
    "doggy lazy": "Doggy - Lazy",
    "pronebone": "Doggy - Lazy",
    "doggy grovel": "Doggy - Grovel",
    "doggy prison guard": "Doggy - Prison Guard",
    "wall": "Pushed To Wall Penetration",
    "against wall": "Pushed To Wall Penetration",
    "spooning sex": "Lying - Spooning",
    "spoon sex": "Lying - Spooning",
    "side": "Sideways - Curled",
    "spider": "Lying - Spider",
    "lotus": "Lying - Spider",
    "lap fuck": "Lap Fuck",
    "lap sex": "Lap Fuck",
    "full nelson": "Standing Full Nelson",
    "standing full nelson": "Standing Full Nelson",
    "nelson": "Standing Full Nelson",
    "lie full nelson": "Lying Full Nelson",
    "lying full nelson": "Lying Full Nelson",
    "lifted": "Standing Lifted",
    "standing lift": "Standing Lifted",
    "bj": "Blowjob - Kneeling",
    "blowjob": "Blowjob - Kneeling",
    "oral": "Blowjob - Kneeling",
    "kneel bj": "Blowjob - Kneeling",
    "squatting bj": "Squatting - Blowjob",
    "forced bj": "Squatting - Forced Blowjob",
    "lay bj": "Lying - Relaxed BJ",
    "forceful bj": "Lying - Forceful BJ",
    "eating out": "Fellatio - Eating Out",
    "cunnilingus": "Fellatio - Eating Out",
    "hj": "Handjob - Kneeling",
    "handjob": "Handjob - Kneeling",
    "standing hj": "Standing - Handjob",
    "hj choking": "Standing - Handjob & Choking",
    "69": "Handjob - Kneeling 69",
    "kneel 69": "Handjob - Kneeling 69",
    "lesbian 69": "Lesbian - Kneeling 69",
    "boobjob": "Boobjob - Kneeling",
    "titjob": "Boobjob - Kneeling",
    "footjob": "Lying - Footjob",
    "feet": "Lying - Footjob",
    "rimming": "Rimming - Kneeling",
    "rimming lying": "Rimming - Lying Down",
    "fingering": "Fingering",
    "scissoring": "Lesbian - Scissoring",
    "trib": "Lesbian - Scissoring",
    "lesbian kiss": "Lesbian - Romantic Kiss",
    "lesbian oral": "Lesbian - Lying Fellatio",
    "thighjob": "Grabbed - Thighjob Choke",
    "fight": "Resting Pose - Fight",
    "aftermath": "Resting Pose - Aftermath",
    "stand guard": "Doggy - Prison Guard",
}


class DeviousDesiresCatalog:
    """In-memory index & semantic fuzzy matcher for all 826 official Devious Desires poses."""

    def __init__(self, catalog_path: Path | None = None) -> None:
        self.catalog_path = catalog_path or DEFAULT_CATALOG_PATH
        self.solo: list[dict[str, Any]] = []
        self.arms: list[dict[str, Any]] = []
        self.eyes: list[dict[str, Any]] = []
        self.mouth: list[dict[str, Any]] = []
        self.partner: list[dict[str, Any]] = []
        self._partner_by_asset: dict[str, tuple[dict[str, Any], str]] = {}
        self._partner_by_stem: dict[str, dict[str, Any]] = {}
        self._solo_by_asset: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.catalog_path.exists():
            logger.warning("Devious Desires pose catalog not found at %s", self.catalog_path)
            return
        try:
            data = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("Failed to load DD pose catalog %s: %s", self.catalog_path, exc)
            return

        self.solo = list(data.get("solo", []))
        self.arms = list(data.get("arms", []))
        self.eyes = list(data.get("eyes", []))
        self.mouth = list(data.get("mouth", []))
        self.partner = list(data.get("partner", []))
        self._partner_by_asset.clear()
        self._partner_by_stem.clear()
        self._solo_by_asset.clear()
        for entry in self.partner:
            stem = str(entry.get("stem", "")).strip().lower()
            if stem:
                self._partner_by_stem[stem] = entry
            for key, role in (("actor_a", "Actor A"), ("actor_b", "Actor B")):
                asset = _extract_asset_name(str(entry.get(key, ""))).lower()
                if asset:
                    self._partner_by_asset[asset] = (entry, role)
        for entry in self.solo:
            asset = _extract_asset_name(str(entry.get("asset", "") or entry.get("path", ""))).lower()
            if asset:
                self._solo_by_asset[asset] = entry
        logger.info(
            "Loaded official Devious Desires catalog: %d solo, %d arms, %d eyes, %d mouth, %d partner scenes",
            len(self.solo),
            len(self.arms),
            len(self.eyes),
            len(self.mouth),
            len(self.partner),
        )

    @property
    def is_loaded(self) -> bool:
        return bool(self.solo or self.partner)

    @staticmethod
    def _best_entry(
        query: str,
        entries: list[dict[str, Any]],
        *,
        aliases: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        if not entries:
            return None
        q_raw = query.strip()
        if not q_raw:
            return None

        # Direct UE asset path passthrough if already a verified DD path (Anims or AnimObj)
        if q_raw.startswith("/Game/Mods/Devious_Desires/"):
            for e in entries:
                if e.get("path") == q_raw or e.get("actor_a") == q_raw:
                    return e

        q = _norm(q_raw)
        if aliases and q in aliases:
            q = _norm(aliases[q])

        q_tokens = set(q.split())
        q_sem = _semantic_tokens(q)
        best_score = -1.0
        best_item: dict[str, Any] | None = None

        for entry in entries:
            name_raw = str(entry.get("name", ""))
            name_n = _norm(name_raw)
            asset_n = _norm(str(entry.get("asset") or entry.get("stem") or ""))
            row_n = _norm(str(entry.get("row_id", "")))
            cat_n = _norm(str(entry.get("category", "")))
            desc_raw = str(entry.get("description", ""))
            tags_raw = " ".join(str(t) for t in entry.get("tags", []))

            # 1. Exact / tight substring matches on official title or row_id/asset
            if q == name_n or q == asset_n or (row_n and q == row_n):
                score = 120.0
            elif name_n.startswith(q + " ") or name_n == q:
                score = 105.0
            elif q in name_n:
                ratio = len(q) / max(len(name_n), 1)
                score = 84.0 + 14.0 * ratio
            elif q in asset_n or (row_n and q in row_n):
                ref_len = max(len(asset_n), len(row_n), 1)
                ratio = len(q) / ref_len
                score = 76.0 + 10.0 * ratio
            else:
                name_tokens = set(name_n.split())
                name_sem = _semantic_tokens(name_raw)
                meta_sem = _semantic_tokens(f"{tags_raw} {desc_raw} {cat_n}")
                all_sem = name_sem | meta_sem

                overlap_raw = len(q_tokens & (name_tokens | set(asset_n.split())))
                overlap_name_sem = len(q_sem & name_sem) if q_sem else 0
                overlap_all_sem = len(q_sem & all_sem) if q_sem else 0

                seq_ratio = max(
                    difflib.SequenceMatcher(None, q, name_n).ratio(),
                    difflib.SequenceMatcher(None, q, asset_n).ratio() * 0.85,
                )

                if overlap_all_sem > 0 or overlap_raw > 0:
                    denom = max(len(q_sem), 1)
                    name_cov = overlap_name_sem / denom
                    all_cov = overlap_all_sem / denom
                    desc_sem = _semantic_tokens(desc_raw)
                    desc_cov = (len(q_sem & desc_sem) / denom) if desc_sem else 0.0
                    jaccard = (
                        overlap_name_sem / max(len(q_sem | name_sem), 1)
                        if overlap_name_sem > 0
                        else 0.0
                    )
                    score = (
                        28.0
                        + 34.0 * all_cov
                        + 18.0 * name_cov
                        + 14.0 * desc_cov
                        + 8.0 * jaccard
                        + 5.0 * seq_ratio
                    )
                else:
                    score = seq_ratio * 60.0

            # Slight bonus for having a clear visual description on ties, and slight penalty for "(Alt)" variants
            if "(alt" in name_raw.lower():
                score -= 1.5

            if score > best_score:
                best_score = score
                best_item = entry

        # Require reasonable confidence so random gibberish doesn't misfire
        if best_item is not None and best_score >= 42.0:
            return best_item
        return None

    def resolve_solo_pose(self, query: str) -> PoseMatch | None:
        entry = self._best_entry(query, self.solo, aliases=_SOLO_ALIASES)
        if entry is None:
            return None
        return PoseMatch(
            layer="POSE",
            name=str(entry["name"]),
            asset_path=str(entry["path"]),
            category=str(entry.get("category", "")),
            description=str(entry.get("description", "")),
        )

    def resolve_arm_pose(self, query: str) -> PoseMatch | None:
        entry = self._best_entry(query, self.arms, aliases=_ARM_ALIASES)
        if entry is None:
            return None
        return PoseMatch(
            layer="ARMS",
            name=str(entry["name"]),
            asset_path=str(entry["path"]),
            category=str(entry.get("category", "")),
            description=str(entry.get("description", "")),
        )

    def resolve_face(self, query: str) -> list[PoseMatch]:
        """Resolve a facial expression into 1 or 2 PoseMatches (EYES and/or MOUTH)."""
        q_raw = query.strip()
        if not q_raw:
            return []

        results: list[PoseMatch] = []

        # Support explicit "eyes=Lustful, mouth=Bite Lip" syntax
        eyes_explicit = re.search(r"eyes\s*=\s*([^,;]+)", q_raw, re.IGNORECASE)
        mouth_explicit = re.search(r"mouth\s*=\s*([^,;]+)", q_raw, re.IGNORECASE)
        if eyes_explicit or mouth_explicit:
            if eyes_explicit:
                e = self._best_entry(eyes_explicit.group(1), self.eyes)
                if e:
                    results.append(PoseMatch("EYES", str(e["name"]), str(e["path"]), str(e.get("category", "")), str(e.get("description", ""))))
            if mouth_explicit:
                m = self._best_entry(mouth_explicit.group(1), self.mouth)
                if m:
                    results.append(PoseMatch("MOUTH", str(m["name"]), str(m["path"]), str(e.get("category", "")) if (e := m) else "", str(m.get("description", ""))))
            return results

        q_norm = _norm(q_raw)
        if q_norm in _FACE_COMBOS:
            eyes_q, mouth_q = _FACE_COMBOS[q_norm]
            if eyes_q:
                e = self._best_entry(eyes_q, self.eyes)
                if e:
                    results.append(PoseMatch("EYES", str(e["name"]), str(e["path"]), str(e.get("category", "")), str(e.get("description", ""))))
            if mouth_q:
                m = self._best_entry(mouth_q, self.mouth)
                if m:
                    results.append(PoseMatch("MOUTH", str(m["name"]), str(m["path"]), str(m.get("category", "")), str(m.get("description", ""))))
            if results:
                return results

        # Otherwise try matching against eyes and/or mouth catalogs directly
        e = self._best_entry(q_raw, self.eyes)
        m = self._best_entry(q_raw, self.mouth)
        if e:
            results.append(PoseMatch("EYES", str(e["name"]), str(e["path"]), str(e.get("category", "")), str(e.get("description", ""))))
        if m:
            results.append(PoseMatch("MOUTH", str(m["name"]), str(m["path"]), str(m.get("category", "")), str(m.get("description", ""))))
        return results

    def resolve_partner_scene(self, query: str) -> PartnerSceneMatch | None:
        entry = self._best_entry(query, self.partner, aliases=_PARTNER_ALIASES)
        if entry is None:
            return None
        return PartnerSceneMatch(
            name=str(entry["name"]),
            stem=str(entry["stem"]),
            actor_a_path=str(entry["actor_a"]),
            actor_b_path=str(entry["actor_b"]),
            category=str(entry.get("category", "")),
            roles=str(entry.get("roles", "")),
            description=str(entry.get("description", "")),
        )

    def resolve_external_partner_montages(
        self, thrall_montage: str, player_montage: str = ""
    ) -> ExternalPartnerMatch:
        """Reverse-resolve UE5 montage asset names from a player-initiated partner scene."""
        t_name = _extract_asset_name(thrall_montage)
        p_name = _extract_asset_name(player_montage)
        t_low = t_name.lower()
        p_low = p_name.lower()
        t_stem, t_role = _montage_stem_and_role(t_name)
        p_stem, p_role = _montage_stem_and_role(p_name)

        t_hit = self._partner_by_asset.get(t_low) if t_low else None
        p_hit = self._partner_by_asset.get(p_low) if p_low else None

        def _make_catalog_match(
            entry: dict[str, Any], role: str, *, is_match: bool = True
        ) -> ExternalPartnerMatch:
            return ExternalPartnerMatch(
                scene_name=str(entry.get("name", "")),
                description=str(entry.get("description", "")),
                category=str(entry.get("category", "")),
                roles=str(entry.get("roles", "")),
                kin_role=role,
                matched_catalog=True,
                is_partner_match=is_match,
            )

        # 1. Both montages are known official DD partner assets
        if t_hit and p_hit:
            if t_hit[0].get("stem") == p_hit[0].get("stem"):
                return _make_catalog_match(t_hit[0], t_hit[1], is_match=True)
            # Bystander thrall is in a completely different partner scene
            return _make_catalog_match(t_hit[0], t_hit[1], is_match=False)

        # 2. Thrall montage is a known partner asset
        if t_hit:
            if p_low and p_low in self._solo_by_asset and t_stem != p_stem:
                return _make_catalog_match(t_hit[0], t_hit[1], is_match=False)
            return _make_catalog_match(t_hit[0], t_hit[1], is_match=True)

        # 3. Player montage is a known partner asset (e.g. 3-actor scene or variant on Thrall)
        if p_hit:
            if t_low and t_low in self._solo_by_asset:
                return ExternalPartnerMatch(
                    scene_name=str(self._solo_by_asset[t_low].get("name", t_name)),
                    matched_catalog=True,
                    is_partner_match=False,
                )
            inferred_role = t_role or ("Actor B" if p_hit[1] == "Actor A" else "Actor A")
            if not t_stem or not p_stem or t_stem == p_stem or t_stem.startswith(p_stem) or p_stem.startswith(t_stem):
                return _make_catalog_match(p_hit[0], inferred_role, is_match=True)
            return _make_catalog_match(p_hit[0], inferred_role, is_match=False)

        # 4. Neither is in the 118-scene 2-actor subset (e.g. 3-some FTDD_pA_3S_*, DD default idle, or 3rd-party DD pack)
        if t_low and t_low in self._solo_by_asset and t_stem != p_stem:
            return ExternalPartnerMatch(
                scene_name=str(self._solo_by_asset[t_low].get("name", t_name)),
                matched_catalog=True,
                is_partner_match=False,
            )

        # Check stem catalog match first
        for stem_cand, role_cand in ((t_stem, t_role), (p_stem, t_role or p_role)):
            if stem_cand and stem_cand in self._partner_by_stem:
                same = (not t_stem or not p_stem or t_stem == p_stem)
                return _make_catalog_match(self._partner_by_stem[stem_cand], role_cand, is_match=same)

        # Compare stems for uncataloged / 3rd-party partner packs
        if t_stem and p_stem:
            same_stem = (
                t_stem == p_stem
                or t_stem.startswith(p_stem)
                or p_stem.startswith(t_stem)
            )
            if not same_stem:
                # Check substantial shared prefix (excluding generic 'ftdd_pa_' / 'ftdd_')
                t_core = re.sub(r"^(?:ftdd|dd|rp)_(?:pa|ca|anim)?_?", "", t_stem)
                p_core = re.sub(r"^(?:ftdd|dd|rp)_(?:pa|ca|anim)?_?", "", p_stem)
                prefix_len = 0
                for a, b in zip(t_core, p_core):
                    if a == b:
                        prefix_len += 1
                    else:
                        break
                same_stem = prefix_len >= 5
            return ExternalPartnerMatch(
                scene_name=_prettify_montage_name(t_name or p_name),
                category="Partner",
                kin_role=t_role,
                matched_catalog=False,
                is_partner_match=same_stem,
            )

        return ExternalPartnerMatch(
            scene_name=_prettify_montage_name(t_name or p_name),
            category="Partner",
            kin_role=t_role,
            matched_catalog=False,
            is_partner_match=bool(t_name or p_name),
        )


# Compact context-aware prompt hints (~180-230 chars each, max 1 group injected per turn)
_CONTEXT_POSE_HINTS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(collar|leash|bind|bound|tie|tied|restraint|cuff|gag|kneel|obey|submit|submissive|master|mistress|pet|bdsm|discipline|spank|punish|foot|feet|slave)\b", re.I),
        "Submission/BDSM poses: Kneeling - Straight, Pose - Attention, Pose - Wait, Pose - Ready To Please, Pose - Table (all fours), Pose - Stool, Pose - Doll Present, Bound - Frogtie, Bound - Hogtied, Kneeling - Hands Tied; Partner: Scold & Kneel, Kiss Feet, Held And Spanked",
    ),
    (
        re.compile(r"\b(sex|fuck|naked|nude|undress|horny|aroused|desire|lust|pleasure|oral|blowjob|cowgirl|doggy|missionary|intimate|make love|strip|tease)\b", re.I),
        "Intimate/Explicit poses: Lie On Ground - Seductive, Kneeling - Push Up Breasts, Masturbate (Female/Male); Partner: Sitting - Teasing, Cowgirl - Standard/Reverse, Missionary - Standard/Mating Press, Doggy - Standard/Standing, Blowjob - Kneeling, Fellatio - Eating Out, Fingering, Lesbian - Scissoring",
    ),
    (
        re.compile(r"\b(hug|kiss|cuddle|embrace|carry|love|comfort|lap|spoon|romantic|affection)\b", re.I),
        "Affection/Carry scenes: Hug, Romantic Hug, Backwards Hug, Romantic Kiss, Cuddle 1, Sitting - Comforting Hug, Sitting - Lie Head On Lap, Sit On Lap, Spooning (Left), Hold Hands - Facing Each Other, Carry - Bridal, Carry - Piggy Back, Massage - Back",
    ),
    (
        re.compile(r"\b(chair|throne|sit|seat|stool|tavern|bar|drink|eat|ale|wine|tankard)\b", re.I),
        "Chair/Tavern poses: Sit On Chair - Default/Relaxed/Crossed/Throne (Female)/Chill Backward/Lean On Table/Legs Up (Spread)/Tied, Lean On - Table, Drinking (Female); Arms: Object - Hold Tankard, Object - Carry Serving Plate",
    ),
    (
        re.compile(r"\b(sleep|tired|rest|nap|lounge|lie|lay|bed|camp|fire|night)\b", re.I),
        "Rest/Lounge poses: Lie On Ground - Lounging, Lie On Ground - Seductive, Lie On Ground - Cute Belly, Sleep - On Back (Female), Sleep - Left Side (Female), Sit On Ground - Campfire Cross; Partner: Spooning (Left)",
    ),
    (
        re.compile(r"\b(dance|music|sing|lute|fiddle|flute|entertain|perform|party|celebrate)\b", re.I),
        "Dance/Music poses: Belly Dance, Sexy Dance, Dance - Seductive, Dance - Salsa, Dance - Twerk, Play Lute, Play Fiddle, Play Flute, Blow Horn",
    ),
    (
        re.compile(r"\b(cook|clean|sweep|dust|chore|smith|craft|forge|kitchen|maid)\b", re.I),
        "Work/Chore poses: Object - Cutting Food, Object - Frying, Object - Stirring, Object - Sweeping, Object - Feather Dusting, Object - Washing Dishes, Smithing, Woodworking",
    ),
    (
        re.compile(r"\b(magic|spell|sorcery|ritual|pray|god|crom|set|mitra|temple|altar|levitate)\b", re.I),
        "Magic/Religion poses: Spell - Idle 1, Spell - Flourish, Sorcery - Ritual, Sorcery - Bloodritual, Levitate - Standing, Religion - Praying, Religion - Praying On Knees, Summoning",
    ),
    (
        re.compile(r"\b(guard|fight|battle|combat|wound|hurt|injur|defeat|bleed|sneak|hide)\b", re.I),
        "Combat/Injury poses: Idle - Palace Guard, Idle - Weapon On Shoulder, Idle - Boxing, Sneaky - Peek Right, Injured - Idle, Exhausted, Cowering, Defeat - Unconscious, Surrender",
    ),
]


def suggest_poses_for_context(context_hint: str, *, max_groups: int = 1) -> str:
    """Return a compact hint line of accurate official DD pose names matching the current scene."""
    if not context_hint:
        return ""
    matched: list[str] = []
    for pattern, line in _CONTEXT_POSE_HINTS:
        if pattern.search(context_hint):
            matched.append(line)
            if len(matched) >= max_groups:
                break
    if not matched:
        return ""
    return "  Scene-matched poses: " + " | ".join(matched) + "\n"


def build_dd_prompt_section(context_hint: str = "", *, include_hints: bool = True) -> str:
    """Concise prompt block (~750-980 chars) injected ONLY when the Devious Desires addon is active."""
    ctx_line = suggest_poses_for_context(context_hint) if include_hints else ""
    return (
        "  [POSE: PoseName] (DD solo pose — e.g. Belly Dance, Sit On Ground - Crossed Legs, Sit On Chair - Throne (Female), Lie On Ground - Seductive, Sleep - Left Side (Female), Idle - Cross Arms (Female), Lean - On Wall, Kneel, Pose - Table, Bound - Frogtie, Play Lute, Masturbate (Female), or Stop)\n"
        "  [ARMS: ArmPose] (e.g. Converse - Arm On Hips (Both), Converse - Cover Face, Religion - Arms Pray, Surrender - Arms Up, Object - Read Book, Object - Hold Tankard, Cover Up (Top Only), Restraint - Behind Back, or Stop)\n"
        "  [FACE: Expression] (Happy, Smile, Smirk, Wink, Blush, Pleading, Lustful, Bite Lip, Ahegao, Angry, Pout, Scared, Tired, Closed Eyes, or Stop)\n"
        "  [PARTNER_POSE: SceneName | PartnerName] (2-actor: Hug, Romantic Kiss, Cuddle 1, Sitting - Lie Head On Lap, Sit On Lap, Spooning (Left), Carry - Bridal, Massage - Back, Held And Spanked, Scold & Kneel, Kiss Feet, Cowgirl - Standard, Missionary - Standard, Doggy - Standard, Blowjob - Kneeling, Fingering, Lesbian - Scissoring; add | swap; [POSE: Stop] ends)\n"
        "  [EQUIP_ON: Item | PartnerOrSelf] (PUT armor/collar/accessory/restraint from Inventory ONTO Partner or Self; to REMOVE use [UNEQUIP: All|Slot|Item | Partner])\n"
        f"{ctx_line}"
    )
