"""Fast anti-obfuscation moderation filter for donation TTS, chat, and pre-open video metadata.

Normalizes leetspeak, mixed Latin/Cyrillic homoglyphs, zero-width chars, punctuation separators
(e.g. 'н.1.г.г.е.р'), and repeated letters so compact root rules catch hundreds of troll bypasses
without manually listing every spelling. Also loads optional custom words from config/banwords.txt.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ROOT

log = logging.getLogger("streamer.moderation")

BANWORDS_FILE: Path = ROOT / "config" / "banwords.txt"

# Latin / leet -> Cyrillic homoglyph map for Russian + English bypass normalization
_TO_CYR = str.maketrans(
    {
        "a": "а",
        "b": "в",
        "c": "с",
        "e": "е",
        "g": "г",
        "h": "н",
        "i": "и",
        "k": "к",
        "m": "м",
        "n": "н",
        "o": "о",
        "p": "р",
        "r": "р",
        "t": "т",
        "u": "у",
        "x": "х",
        "y": "у",
        "0": "о",
        "1": "и",
        "3": "е",
        "4": "ч",
        "6": "б",
        "@": "а",
        "$": "с",
        "!": "и",
        "ё": "е",
        "й": "и",
    }
)

_TO_LAT = str.maketrans(
    {
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "х": "x",
        "у": "y",
        "к": "k",
        "м": "m",
        "т": "t",
        "н": "h",
        "и": "i",
        "г": "g",
        "0": "o",
        "1": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "@": "a",
        "$": "s",
        "!": "i",
    }
)

# Zero-width & invisible spoofing chars
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff\u00ad]+")
_NON_ALNUM_RE = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)
_REPEAT_RE = re.compile(r"(.)\1+")

# Compact root patterns applied to BOTH space-stripped normalized Cyrillic and Latin strings.
# Covers YouTube/Twitch hard-ban slurs (racial, homophobic, extremist) without listing every inflection.
_SLUR_CYR_PATTERNS = (
    re.compile(r"ниг[еа]р"),
    re.compile(r"негр[аоуыеи]?"),
    re.compile(r"пид[оае]р"),
    re.compile(r"пидр"),
    re.compile(r"педик"),
    re.compile(r"хач[аиуое]"),
    re.compile(r"чурк[аиуео]"),
    re.compile(r"хох[о]?л"),
    re.compile(r"жид[аоуы]"),
    re.compile(r"даун[аоуые]"),
    re.compile(r"аутист"),
    re.compile(r"гитлер"),
    re.compile(r"зиг[а]?хаил"),
    re.compile(r"свастик"),
)

_SLUR_LAT_PATTERNS = (
    re.compile(r"niger|niga|nigga|nigger"),
    re.compile(r"fagot|faggot|fag\b"),
    re.compile(r"retard"),
    re.compile(r"hitler|heilhitler|swastika"),
    re.compile(r"kike|chink|spic\b"),
)

# Extra hard-block patterns for VIDEO titles / descriptions (gore, murder, shock, explicit NSFW)
_UNSAFE_VIDEO_CYR_PATTERNS = (
    re.compile(r"убииств|убил|убивают|казн[ьи]|расчленен|труп[аоы]|кров[ьи]щ|жест[ьи]\s*18|шок\s*контент"),
    re.compile(r"порно|хентаи|обнажен|голы[еи]|голая|бритье\s*пизд|секс\s*видео|минет"),
    re.compile(r"суицид|самоубииств|веша[ею]т|режет\s*вены|теракт|стрельб[аы]\s*в\s*школ"),
)

_UNSAFE_VIDEO_LAT_PATTERNS = (
    re.compile(r"gore|behead|murder|execution|snuff|cartel\s*kill|suicide|mass\s*shoot"),
    re.compile(r"porn|hentai|nsfw|nude|naked|pussy|blowjob|onlyfans\s*leak|shaving\s*pussy|sex\s*tape"),
)


def normalize_for_cyr(text: str) -> tuple[str, str]:
    """Return (spaced_cyr, compact_collapsed_cyr) after removing spoofing chars, homoglyphs & repeats."""
    cleaned = _INVISIBLE_RE.sub("", (text or "").lower())
    cyr = cleaned.translate(_TO_CYR)
    spaced = " ".join(_NON_ALNUM_RE.sub(" ", cyr).split())
    compact = _REPEAT_RE.sub(r"\1", _NON_ALNUM_RE.sub("", cyr))
    return spaced, compact


def normalize_for_lat(text: str) -> tuple[str, str]:
    cleaned = _INVISIBLE_RE.sub("", (text or "").lower())
    lat = cleaned.translate(_TO_LAT)
    spaced = " ".join(_NON_ALNUM_RE.sub(" ", lat).split())
    compact = _REPEAT_RE.sub(r"\1", _NON_ALNUM_RE.sub("", lat))
    return spaced, compact


def load_custom_banwords(path: Path | None = None) -> list[str]:
    """Load optional extra banwords (one per line, # comments ignored) from config/banwords.txt."""
    p = path or BANWORDS_FILE
    if not p.exists():
        return []
    words: list[str] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            w = line.strip()
            if not w or w.startswith("#"):
                continue
            words.append(w)
    except OSError:
        pass
    return words


@dataclass
class ModerationResult:
    blocked: bool
    clean_text: str
    reasons: list[str] = field(default_factory=list)


def check_text_banwords(text: str, *, include_video_nsfw: bool = False) -> ModerationResult:
    """Check text against anti-obfuscation slur/banword patterns + config/banwords.txt."""
    raw = (text or "").strip()
    if not raw:
        return ModerationResult(False, "")

    spaced_cyr, compact_cyr = normalize_for_cyr(raw)
    spaced_lat, compact_lat = normalize_for_lat(raw)
    reasons: list[str] = []

    for pat in _SLUR_CYR_PATTERNS:
        if pat.search(spaced_cyr) or pat.search(compact_cyr):
            reasons.append("Обнаружен запрещённый банворд (RU/anti-ban)")
            break

    if not reasons:
        for pat in _SLUR_LAT_PATTERNS:
            if pat.search(spaced_lat) or pat.search(compact_lat):
                reasons.append("Обнаружен запрещённый банворд (EN/anti-ban)")
                break

    if include_video_nsfw:
        for pat in _UNSAFE_VIDEO_CYR_PATTERNS:
            if pat.search(spaced_cyr) or pat.search(compact_cyr):
                reasons.append("Опасный/NSFW/шок-контент в названии или описании видео")
                break
        for pat in _UNSAFE_VIDEO_LAT_PATTERNS:
            if pat.search(spaced_lat) or pat.search(compact_lat):
                reasons.append("Unsafe/NSFW/gore marker in video metadata")
                break

    # Custom user list in config/banwords.txt (also normalized against homoglyphs/repeats!)
    for cw in load_custom_banwords():
        _, c_cyr = normalize_for_cyr(cw)
        _, c_lat = normalize_for_lat(cw)
        if (len(c_cyr) >= 3 and c_cyr in compact_cyr) or (len(c_lat) >= 3 and c_lat in compact_lat):
            reasons.append("Совпадение со списком config/banwords.txt")
            break

    if reasons:
        return ModerationResult(True, "[сообщение скрыто анти-бан фильтром]", reasons)
    return ModerationResult(False, raw, [])


def check_video_metadata_safety(
    title: str = "",
    channel: str = "",
    description: str = "",
    tags: list[str] | None = None,
) -> ModerationResult:
    """Pre-open safety check on video metadata (title/channel/description/tags) BEFORE opening browser."""
    combined = " ".join(
        [
            title or "",
            channel or "",
            (description or "")[:600],
            " ".join(tags or [])[:300],
        ]
    )
    return check_text_banwords(combined, include_video_nsfw=True)
