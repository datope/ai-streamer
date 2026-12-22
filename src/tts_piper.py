"""Piper TTS engine reusing cs2-ai Russian ONNX voices (irina, dmitri, denis, ruslan).

Synthesizes WAV files into state/tts_cache/ so the Live2D OBS Browser Source can play them
through Web Audio API for frame-accurate lip-sync and clean OBS audio mixing.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .config import StreamerProfile, settings

log = logging.getLogger("streamer.tts")

# Inject cs2-ai / skyblock-coop Piper vendor packages before importing piper
_VENDOR = settings.tts_dir / "vendor"
if _VENDOR.exists() and str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))


@dataclass
class SynthesizedClip:
    clip_id: str
    file_path: Path
    url: str
    duration_sec: float
    sample_rate: int
    text: str
    mouth_frames: list[float]


class PiperTTS:
    """Thread-safe lazy-loading Piper voice synthesizer."""

    def __init__(self, tts_dir: Path | None = None, cache_dir: Path | None = None) -> None:
        self.tts_dir = tts_dir or settings.tts_dir
        self.cache_dir = cache_dir or (settings.state_dir / "tts_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._voices: dict[str, Any] = {}
        self._lock = asyncio.Lock()

    def _load_voice_sync(self, base: str):
        if base in self._voices:
            return self._voices[base]
        vendor = self.tts_dir / "vendor"
        if vendor.exists() and str(vendor) not in sys.path:
            sys.path.insert(0, str(vendor))

        for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
            os.environ.setdefault(k, "2")

        import onnxruntime as ort
        from piper import PiperVoice

        model_path = self.tts_dir / "voices" / f"ru_RU-{base}-medium.onnx"
        if not model_path.exists():
            raise FileNotFoundError(f"Piper voice model not found: {model_path}")

        orig_opts = ort.SessionOptions

        def tuned_options():
            opts = orig_opts()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            return opts

        ort.SessionOptions = tuned_options
        try:
            voice = PiperVoice.load(str(model_path))
        finally:
            ort.SessionOptions = orig_opts

        self._voices[base] = voice
        log.info("Loaded Piper voice: %s", model_path.name)
        return voice

    @staticmethod
    def _shape_audio(pcm: np.ndarray, sr: int, tilt: float) -> np.ndarray:
        x = pcm.astype(np.float32) / 32768.0
        if len(x) == 0:
            return x
        if abs(tilt) > 1e-3:
            spec = np.fft.rfft(x)
            f = np.fft.rfftfreq(len(x), 1.0 / sr)
            db = np.clip(tilt * 9.0 * np.log2(np.maximum(f, 120.0) / 1000.0), -14.0, 14.0)
            gain = 10.0 ** (db / 20.0)
            x = np.fft.irfft(spec * gain, n=len(x))
        peak = float(np.max(np.abs(x)) or 1.0)
        return (x / peak * 0.92).astype(np.float32)

    def _synthesize_sync(
        self,
        text: str,
        base: str = "irina",
        pitch: float = 1.0,
        rate: float = 1.0,
        tilt: float = 0.0,
    ) -> SynthesizedClip:
        from piper import SynthesisConfig

        voice = self._load_voice_sync(base)
        cfg = SynthesisConfig(length_scale=rate * pitch, noise_scale=0.667, noise_w_scale=0.8)
        raw_buf = io.BytesIO()
        with wave.open(raw_buf, "wb") as w:
            voice.synthesize_wav(text, w, syn_config=cfg)

        with wave.open(io.BytesIO(raw_buf.getvalue()), "rb") as r:
            sr0 = r.getframerate()
            pcm = np.frombuffer(r.readframes(r.getnframes()), dtype=np.int16)

        shaped = self._shape_audio(pcm, sr0, tilt)
        out_pcm = (shaped * 32767.0).clip(-32768, 32767).astype(np.int16)
        out_sr = max(8000, int(sr0 * pitch))
        duration = len(out_pcm) / float(out_sr) if out_sr > 0 else 0.0

        # Compute 30fps normalized mouth-open envelope directly from Piper PCM samples
        hop = max(1, int(out_sr / 30))
        mouth_frames: list[float] = []
        if len(shaped) > 0:
            for i in range(0, len(shaped), hop):
                chunk = shaped[i : i + hop]
                rms = float(np.sqrt(np.mean(chunk * chunk))) if len(chunk) else 0.0
                val = min(1.0, max(0.0, (rms - 0.015) * 4.8))
                mouth_frames.append(round(val, 3))

        clip_id = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        out_path = self.cache_dir / f"{clip_id}.wav"
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(out_sr)
            w.writeframes(out_pcm.tobytes())

        self._prune_old_clips(keep=40)
        return SynthesizedClip(
            clip_id=clip_id,
            file_path=out_path,
            url=f"/api/tts/audio/{clip_id}.wav",
            duration_sec=round(duration, 2),
            sample_rate=out_sr,
            text=text,
            mouth_frames=mouth_frames,
        )

    def _prune_old_clips(self, keep: int = 40) -> None:
        wavs = sorted(self.cache_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in wavs[keep:]:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass

    async def synthesize(self, text: str, profile: StreamerProfile) -> SynthesizedClip:
        clean = " ".join((text or "").split()).strip()
        if not clean:
            raise ValueError("Empty text for TTS")
        async with self._lock:
            return await asyncio.to_thread(
                self._synthesize_sync,
                clean,
                profile.voice_base,
                profile.voice_pitch,
                profile.voice_rate,
                profile.voice_tilt,
            )

    async def warmup(self, profile: StreamerProfile) -> None:
        if not settings.tts_enabled:
            return
        try:
            await self.synthesize("Проверка связи.", profile)
            log.info("Piper TTS warmed up for %s (%s)", profile.display_name, profile.voice_base)
        except Exception as exc:
            log.warning("Piper TTS warmup skipped/failed: %s", exc)
