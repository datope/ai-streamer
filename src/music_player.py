"""Autonomous DMCA-free background music manager for the AI streamer."""
from __future__ import annotations

import logging
import random
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import settings

log = logging.getLogger("streamer.music")

AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac"}
MOODS = ("chill", "hype", "phonk", "lofi", "sad", "epic")


class MusicPlayer:
    """Manages local DMCA-free audio tracks by mood and broadcasts state to /ws/music."""

    def __init__(self, broadcast_fn: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        self._broadcast = broadcast_fn
        self.current_mood: str = ""
        self.current_track: str = ""
        self.playing: bool = False
        self.volume: float = 0.28
        self.ducked: bool = False

    def list_tracks(self, mood: str | None = None) -> dict[str, list[Path]]:
        result: dict[str, list[Path]] = {}
        target_moods = [mood] if mood and mood in MOODS else list(MOODS)
        for m in target_moods:
            folder = settings.music_dir / m
            files = [p for p in sorted(folder.glob("*")) if p.is_file() and p.suffix.lower() in AUDIO_EXTS] if folder.exists() else []
            result[m] = files
        # Also pick up tracks placed directly in music/ root as 'chill'
        root_files = [p for p in sorted(settings.music_dir.glob("*")) if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
        if root_files and ("chill" in result):
            result["chill"] = result["chill"] + root_files
        return result

    async def play_mood(self, mood: str = "chill") -> dict[str, Any]:
        m = (mood or "chill").lower().strip()
        if m not in MOODS:
            m = "chill"
        all_tracks = self.list_tracks()
        candidates = all_tracks.get(m) or [p for tracks in all_tracks.values() for p in tracks]
        if not candidates:
            return {
                "ok": False,
                "reason": (
                    f"В папке music/{m} пока нет локальных DMCA-free треков (.mp3/.wav/.ogg). "
                    "Добавь туда треки из StreamBeats / NCS / YouTube Audio Library."
                ),
            }
        chosen = random.choice(candidates)
        rel = chosen.relative_to(settings.music_dir).as_posix()
        self.current_mood = m
        self.current_track = chosen.stem
        self.playing = True
        await self._broadcast(
            {
                "type": "play_track",
                "mood": m,
                "title": chosen.stem,
                "url": f"/music/{rel}",
                "volume": self.volume,
            }
        )
        return {"ok": True, "mood": m, "title": chosen.stem, "url": f"/music/{rel}"}

    async def stop(self) -> dict[str, Any]:
        self.playing = False
        self.current_track = ""
        await self._broadcast({"type": "stop"})
        return {"ok": True}

    async def set_ducked(self, ducked: bool) -> None:
        self.ducked = ducked
        await self._broadcast({"type": "duck", "ducked": ducked})

    async def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(1.0, float(volume)))
        await self._broadcast({"type": "volume", "volume": self.volume})

    async def on_track_ended(self) -> None:
        if self.playing and self.current_mood:
            await self.play_mood(self.current_mood)

    def status(self) -> dict[str, Any]:
        counts = {m: len(files) for m, files in self.list_tracks().items()}
        return {
            "playing": self.playing,
            "mood": self.current_mood,
            "track": self.current_track,
            "volume": self.volume,
            "ducked": self.ducked,
            "library_counts": counts,
        }
