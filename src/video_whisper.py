"""Real-time 'Live Ears' (Windows WASAPI loopback -> RTX 5070 faster-whisper turbo) + optional fast YouTube subtitles."""
from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import settings

log = logging.getLogger("streamer.subs")

WHISPER_ENABLED = os.getenv("WHISPER_ENABLED", "true").lower() in ("1", "true", "on", "yes")
WHISPER_MODEL_NAME = os.getenv("WHISPER_MODEL", "turbo")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "auto")
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "int8_float16")
LIVE_EARS_CHUNK_SEC = float(os.getenv("LIVE_EARS_CHUNK_SEC", "5.0"))

_HALLUCINATION_RE = re.compile(
    r"^(субтитры\s+(сделал|создал|добавил)|продолжение\s+следует|спасибо\s+за\s+просмотр|подписывайтесь\s+на\s+канал|thank\s+you\s+for\s+watching|subtitles?\s+by)\b",
    re.IGNORECASE,
)

_VTT_TIME_RE = re.compile(
    r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})"
)
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class TranscriptSegment:
    start: float
    end: float
    text: str


@dataclass
class VideoTranscript:
    url: str
    status: str = "pending"  # pending | fetching | ready | no_subs | error
    language: str = ""
    segments: list[TranscriptSegment] = field(default_factory=list)
    error: str = ""
    updated_at: float = field(default_factory=time.time)

    def get_window(self, current_sec: float, *, lookback_sec: float = 12.0, lookahead_sec: float = 2.0) -> dict[str, Any]:
        """Return ONLY subtitles spoken around `current_sec` (never dumps the whole video transcript into LLM context!)."""
        if self.status != "ready":
            return {"status": self.status, "error": self.error, "now": "", "earlier": ""}
        t = max(0.0, float(current_sec or 0.0))
        lo = max(0.0, t - lookback_sec)
        hi = t + lookahead_sec
        now_parts: list[str] = []
        earlier_parts: list[str] = []
        earlier_lo = max(0.0, lo - 18.0)
        for seg in self.segments:
            if seg.end >= lo and seg.start <= hi:
                now_parts.append(f"[{int(seg.start)}s] {seg.text}")
            elif seg.end >= earlier_lo and seg.start < lo:
                earlier_parts.append(seg.text)
        return {
            "status": "ready",
            "language": self.language,
            "current_sec": round(t, 1),
            "now": " ".join(now_parts)[:650],
            "earlier": " ".join(earlier_parts)[-260:],
            "total_segments": len(self.segments),
        }


def _to_sec(h: str | None, m: str, s: str, ms: str) -> float:
    return (int(h or 0) * 3600) + (int(m) * 60) + int(s) + (int(ms) / 1000.0)


def _clean_sub_text(raw: str) -> str:
    txt = html.unescape(_TAG_RE.sub("", raw or ""))
    return " ".join(txt.split()).strip()


def _dedupe_segments(segs: list[TranscriptSegment]) -> list[TranscriptSegment]:
    """Deduplicate rolling YouTube auto-caption lines while keeping clean timestamps."""
    out: list[TranscriptSegment] = []
    for seg in segs:
        txt = seg.text.strip()
        if not txt:
            continue
        if out:
            prev = out[-1]
            # Auto-captions often emit rolling prefix overlap across consecutive cues
            if txt == prev.text:
                prev.end = max(prev.end, seg.end)
                continue
            if txt.startswith(prev.text) and (seg.start - prev.start) <= 6.0:
                delta = txt[len(prev.text) :].strip()
                if not delta:
                    prev.end = max(prev.end, seg.end)
                    continue
                txt = delta
        out.append(TranscriptSegment(start=seg.start, end=max(seg.end, seg.start + 0.5), text=txt))
    return out


def parse_json3_subtitles(raw_text: str) -> list[TranscriptSegment]:
    """Parse YouTube json3 subtitle file into timestamped TranscriptSegments."""
    data = json.loads(raw_text)
    segs: list[TranscriptSegment] = []
    for ev in data.get("events") or []:
        if not isinstance(ev, dict):
            continue
        pieces = ev.get("segs")
        if not isinstance(pieces, list):
            continue
        txt = _clean_sub_text("".join(str(p.get("utf8") or "") for p in pieces if isinstance(p, dict)))
        if not txt:
            continue
        start_ms = float(ev.get("tStartMs") or 0.0)
        dur_ms = float(ev.get("dDurationMs") or 2000.0)
        segs.append(TranscriptSegment(start=start_ms / 1000.0, end=(start_ms + max(300.0, dur_ms)) / 1000.0, text=txt))
    return _dedupe_segments(segs)


def parse_vtt_subtitles(raw_text: str) -> list[TranscriptSegment]:
    """Parse WebVTT subtitle file into timestamped TranscriptSegments."""
    segs: list[TranscriptSegment] = []
    lines = raw_text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        m = _VTT_TIME_RE.search(lines[i])
        if not m:
            i += 1
            continue
        start = _to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        end = _to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        i += 1
        buf: list[str] = []
        while i < n and lines[i].strip():
            buf.append(lines[i])
            i += 1
        txt = _clean_sub_text(" ".join(buf))
        if txt:
            segs.append(TranscriptSegment(start=start, end=max(end, start + 0.5), text=txt))
    return _dedupe_segments(segs)


class VideoWhisperService:
    """Real-time 'Live Ears' via Windows WASAPI Loopback + GPU faster-whisper (transcribes ONLY live playing audio, never whole videos)."""

    def __init__(self) -> None:
        self.cache_dir: Path = settings.state_dir / "whisper_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._transcripts: dict[str, VideoTranscript] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._whisper_model: Any = None
        self._whisper_lock = threading.Lock()

        # Real-time WASAPI loopback ears state
        self._ears_stop = threading.Event()
        self._ears_thread: threading.Thread | None = None
        self._listening: bool = False
        self._self_speaking: bool = False
        self._self_spoke_until: float = 0.0
        self._live_heard: deque[tuple[float, str]] = deque(maxlen=40)
        self._live_status: str = "stopped"  # stopped | idle | listening | error
        self._live_error: str = ""
        self._live_lang: str = ""

    @staticmethod
    def _register_cuda_dll_dirs() -> None:
        """Add pip-installed nvidia/cublas/cudnn bin directories to Windows DLL search path."""
        if sys.platform != "win32":
            return
        try:
            import site

            roots = [Path(p) for p in site.getsitepackages()]
            for root in roots:
                nv = root / "nvidia"
                if not nv.exists():
                    continue
                for bin_dir in nv.glob("*/bin"):
                    if bin_dir.is_dir():
                        try:
                            os.add_dll_directory(str(bin_dir))
                        except OSError:
                            pass
                        if str(bin_dir) not in os.environ.get("PATH", ""):
                            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
        except Exception:
            pass

    def _load_whisper_model_sync(self) -> Any:
        if self._whisper_model is not None:
            return self._whisper_model
        self._register_cuda_dll_dirs()
        from faster_whisper import WhisperModel

        device = WHISPER_DEVICE
        compute = WHISPER_COMPUTE_TYPE
        if device == "auto":
            try:
                import ctranslate2

                if ctranslate2.get_cuda_device_count() > 0:
                    device = "cuda"
                else:
                    device = "cpu"
                    compute = "int8"
            except Exception:
                device = "cpu"
                compute = "int8"

        try:
            t0 = time.perf_counter()
            self._whisper_model = WhisperModel(WHISPER_MODEL_NAME, device=device, compute_type=compute)
            log.info(
                "Loaded faster-whisper '%s' on %s (%s) in %.2fs",
                WHISPER_MODEL_NAME,
                device,
                compute,
                time.perf_counter() - t0,
            )
            return self._whisper_model
        except Exception as exc:
            if device != "cpu":
                log.warning("CUDA Whisper load failed (%s), falling back to CPU small int8", exc)
                self._whisper_model = WhisperModel("small", device="cpu", compute_type="int8")
                return self._whisper_model
            raise

    @staticmethod
    def _resample_to_16k_mono(pcm_bytes: bytes, channels: int, sample_rate: int) -> Any:
        import numpy as np

        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            n = (len(arr) // channels) * channels
            arr = arr[:n].reshape(-1, channels).mean(axis=1)
        if sample_rate == 16000:
            return arr
        if sample_rate == 48000:
            n = (len(arr) // 3) * 3
            return arr[:n].reshape(-1, 3).mean(axis=1)
        # Generic fast linear resample for 44100Hz etc.
        target_len = max(1, int(round(len(arr) * 16000.0 / float(sample_rate))))
        x_old = np.linspace(0.0, 1.0, num=len(arr), endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        return np.interp(x_new, x_old, arr).astype(np.float32)

    def _transcribe_array_sync(self, audio_16k: Any) -> tuple[str, list[TranscriptSegment]]:
        import numpy as np

        if audio_16k is None or len(audio_16k) < 4000:
            return "", []
        rms = float(np.sqrt(np.mean(audio_16k * audio_16k)))
        if rms < 0.0015:
            return "", []

        with self._whisper_lock:
            model = self._load_whisper_model_sync()
            t0 = time.perf_counter()
            raw_segs, info = model.transcribe(
                audio_16k,
                beam_size=1,
                best_of=1,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 350, "threshold": 0.35},
                condition_on_previous_text=False,
            )
            segs: list[TranscriptSegment] = []
            for s in raw_segs:
                if float(getattr(s, "no_speech_prob", 0.0) or 0.0) > 0.72:
                    continue
                txt = " ".join((s.text or "").split()).strip()
                if not txt or _HALLUCINATION_RE.match(txt):
                    continue
                segs.append(TranscriptSegment(start=float(s.start), end=float(s.end), text=txt))
            lang = str(getattr(info, "language", "") or "")
            if segs:
                log.info(
                    "LiveEars (%s, %.2fs): %s",
                    lang,
                    time.perf_counter() - t0,
                    " ".join(s.text for s in segs)[:140],
                )
            return lang, segs

    def _decode_audio_16k_mono(self, audio_path: Path) -> Any:
        """Decode an audio file to 16kHz mono float32 via ffmpeg (for local tests/tools)."""
        import subprocess
        import numpy as np

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg не найден в PATH")
        flags = 0x08000000 if sys.platform == "win32" else 0
        proc = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(audio_path),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                "16000",
                "pipe:1",
            ],
            capture_output=True,
            timeout=25,
            creationflags=flags,
        )
        if proc.returncode != 0 or not proc.stdout:
            err = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()
            raise RuntimeError(f"ffmpeg decode failed: {err[-180:]}")
        return np.frombuffer(proc.stdout, dtype=np.float32)

    def _transcribe_file_sync(self, audio_path: Path) -> tuple[str, list[TranscriptSegment]]:
        audio_np = self._decode_audio_16k_mono(audio_path)
        return self._transcribe_array_sync(audio_np)

    def _live_ears_worker(self) -> None:
        """Continuously capture ~5s live chunks from Windows WASAPI loopback and transcribe with GPU Whisper."""
        try:
            import pyaudiowpatch as pyaudio
        except Exception as exc:
            self._live_status = "error"
            self._live_error = f"PyAudioWPatch недоступен: {exc}"
            log.warning("LiveEars unavailable: %s", exc)
            return

        while not self._ears_stop.is_set():
            p = pyaudio.PyAudio()
            stream = None
            try:
                wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
                default_spk = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
                loopback = None
                for lb in p.get_loopback_device_info_generator():
                    if default_spk["name"] in lb["name"]:
                        loopback = lb
                        break
                if loopback is None:
                    raise RuntimeError("WASAPI Loopback устройство не найдено")

                sr = int(loopback["defaultSampleRate"])
                ch = int(loopback["maxInputChannels"])
                frames_per_read = max(1024, int(sr * 0.25))  # 250ms blocks
                target_bytes = int(sr * ch * 2 * LIVE_EARS_CHUNK_SEC)

                stream = p.open(
                    format=pyaudio.paInt16,
                    channels=ch,
                    rate=sr,
                    input=True,
                    input_device_index=int(loopback["index"]),
                    frames_per_buffer=frames_per_read,
                )
                log.info("LiveEars started on WASAPI Loopback: %s (%dHz, %dch)", loopback["name"], sr, ch)
                self._live_status = "idle"
                self._live_error = ""
                buf = bytearray()
                read_errors = 0

                while not self._ears_stop.is_set():
                    try:
                        data = stream.read(frames_per_read, exception_on_overflow=False)
                        read_errors = 0
                    except Exception as exc:
                        read_errors += 1
                        if read_errors == 1 or read_errors % 5 == 0:
                            log.warning("LiveEars stream.read error (%d): %s", read_errors, exc)
                        if read_errors >= 5:
                            log.warning("LiveEars WASAPI stream seems dead (%d errors), reopening...", read_errors)
                            break
                        time.sleep(0.15)
                        continue

                    now = time.time()
                    # Ignore audio while stream isn't playing a video or while our own Piper TTS is talking (+0.6s tail)
                    if not self._listening or self._self_speaking or now < self._self_spoke_until:
                        if buf:
                            buf.clear()
                        self._live_status = "idle"
                        continue

                    self._live_status = "listening"
                    buf.extend(data)
                    if len(buf) >= target_bytes:
                        chunk = bytes(buf)
                        buf.clear()
                        try:
                            audio_16k = self._resample_to_16k_mono(chunk, ch, sr)
                            lang, segs = self._transcribe_array_sync(audio_16k)
                            if lang:
                                self._live_lang = lang
                            if segs:
                                text = " ".join(s.text for s in segs).strip()
                                if text:
                                    self._live_heard.append((time.time(), text))
                        except Exception as exc:
                            log.warning("LiveEars chunk transcribe error: %s", exc)
            except Exception as exc:
                self._live_status = "error"
                self._live_error = str(exc)[:180]
                log.warning("LiveEars worker error (will retry): %s", exc)
            finally:
                if stream is not None:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                try:
                    p.terminate()
                except Exception:
                    pass

            if not self._ears_stop.is_set():
                time.sleep(1.5)

        if self._live_status != "error":
            self._live_status = "stopped"

    def start_live_ears(self) -> None:
        if not WHISPER_ENABLED:
            return
        if self._ears_thread is not None and self._ears_thread.is_alive():
            return
        self._ears_stop.clear()
        self._ears_thread = threading.Thread(target=self._live_ears_worker, name="live-ears", daemon=True)
        self._ears_thread.start()

    def stop_live_ears(self) -> None:
        self._listening = False
        self._ears_stop.set()
        if self._ears_thread is not None and self._ears_thread.is_alive():
            self._ears_thread.join(timeout=1.5)
        self._ears_thread = None
        self._live_status = "stopped"

    def set_listening(self, enabled: bool) -> None:
        self._listening = bool(enabled)

    def set_self_speaking(self, speaking: bool) -> None:
        self._self_speaking = bool(speaking)
        if not speaking:
            self._self_spoke_until = time.time() + 0.65

    def clear_live_ears(self) -> None:
        self._live_heard.clear()

    def get_live_window(self, *, lookback_sec: float = 14.0) -> dict[str, Any]:
        """Return ONLY what was heard live in the last ~14s (and 14..40s earlier)."""
        now = time.time()
        now_parts: list[str] = []
        earlier_parts: list[str] = []
        for ts, txt in list(self._live_heard):
            age = now - ts
            if age <= lookback_sec:
                now_parts.append(txt)
            elif age <= 42.0:
                earlier_parts.append(txt)
        return {
            "mode": "live_ears",
            "status": self._live_status,
            "language": self._live_lang or "auto",
            "now": " ".join(now_parts)[-650:],
            "earlier": " ".join(earlier_parts)[-260:],
            "error": self._live_error,
        }

    @staticmethod
    def _url_key(url: str) -> str:
        clean = (url or "").strip()
        return hashlib.sha1(clean.encode("utf-8", "replace")).hexdigest()[:16]

    def _cache_json_path(self, url: str) -> Path:
        return self.cache_dir / f"{self._url_key(url)}.json"

    def _load_cached(self, url: str) -> VideoTranscript | None:
        p = self._cache_json_path(url)
        if not p.exists():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            segs = [
                TranscriptSegment(float(s["start"]), float(s["end"]), str(s["text"]))
                for s in (raw.get("segments") or [])
                if s.get("text")
            ]
            return VideoTranscript(
                url=url,
                status="ready" if segs else "no_subs",
                language=str(raw.get("language") or ""),
                segments=segs,
            )
        except Exception:
            return None

    def _save_cached(self, tr: VideoTranscript) -> None:
        p = self._cache_json_path(tr.url)
        payload = {
            "url": tr.url,
            "language": tr.language,
            "segments": [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text} for s in tr.segments],
        }
        try:
            p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            log.debug("Could not cache video subtitles: %s", exc)

    async def _fetch_subtitles(self, url: str) -> tuple[str, list[TranscriptSegment]]:
        ytdlp = shutil.which("yt-dlp")
        if not ytdlp:
            raise RuntimeError("yt-dlp не найден в PATH")
        key = self._url_key(url)
        out_tpl = str(self.cache_dir / f"sub_{key}.%(ext)s")
        flags = 0x08000000 if sys.platform == "win32" else 0
        cmd = [
            ytdlp,
            "--skip-download",
            "--no-playlist",
            "--ignore-errors",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            "ru-orig,en-orig,en,ru",
            "--sub-format",
            "json3/vtt",
            "--no-warnings",
            "--socket-timeout",
            "8",
            "-o",
            out_tpl,
            url,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
        try:
            _out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            raise RuntimeError("Таймаут загрузки субтитров yt-dlp (15с)")

        sub_files = sorted(self.cache_dir.glob(f"sub_{key}.*"))
        try:
            if not sub_files:
                err_txt = (err or b"").decode("utf-8", errors="ignore")
                if "429" in err_txt:
                    raise RuntimeError("YouTube временно ограничил субтитры (HTTP 429)")
                return "", []

            # Prefer native/original tracks (ru-orig / ru / en-orig / en) and json3 over vtt
            def _rank(p: Path) -> tuple[int, int]:
                name = p.name.lower()
                if ".ru-orig." in name or ".ru." in name:
                    lang_rank = 0
                elif ".en-orig." in name or ".en." in name:
                    lang_rank = 1
                else:
                    lang_rank = 2
                ext_rank = 0 if p.suffix.lower() == ".json3" else 1
                return (lang_rank, ext_rank)

            best = sorted(sub_files, key=_rank)[0]
            raw = best.read_text(encoding="utf-8", errors="ignore")
            parts = best.name.split(".")
            lang = parts[-2] if len(parts) >= 3 else ""
            if best.suffix.lower() == ".json3":
                segs = parse_json3_subtitles(raw)
            else:
                segs = parse_vtt_subtitles(raw)
            return lang, segs
        finally:
            for sf in sub_files:
                try:
                    sf.unlink()
                except OSError:
                    pass

    async def _run_job(self, url: str) -> None:
        tr = self._transcripts[url]
        try:
            tr.status = "fetching"
            lang, segments = await self._fetch_subtitles(url)
            tr.language = lang
            tr.segments = segments
            tr.status = "ready" if segments else "no_subs"
            tr.updated_at = time.time()
            self._save_cached(tr)
            log.info("Subtitles fetched for %s (%s, %d segments)", url[:60], lang or "none", len(segments))
        except Exception as exc:
            tr.status = "error"
            tr.error = str(exc)[:200]
            tr.updated_at = time.time()
            log.debug("Subtitle fetch skipped for %s (live ears active): %s", url[:60], tr.error)

    def ingest_raw_subtitles(self, url: str, language: str, raw_json3_or_vtt: str) -> str:
        """Accept subtitles fetched directly from the live browser tab (bypasses yt-dlp HTTP 429!)."""
        clean = (url or "").strip()
        if not clean or not raw_json3_or_vtt:
            return "none"
        try:
            txt = raw_json3_or_vtt.strip()
            segs = parse_json3_subtitles(txt) if txt.startswith("{") else parse_vtt_subtitles(txt)
            if not segs:
                return "no_subs"
            tr = VideoTranscript(url=clean, status="ready", language=language or "auto", segments=segs)
            self._transcripts[clean] = tr
            self._save_cached(tr)
            log.info("Subtitles ingested from browser tab for %s (%s, %d segments)", clean[:60], tr.language, len(segs))
            return "ready"
        except Exception as exc:
            log.debug("Browser subtitle ingest failed: %s", exc)
            return "error"

    def ensure_transcribing(self, url: str) -> str:
        """Fetch lightweight timestamped subtitles in background if not cached yet. Returns current status."""
        clean = (url or "").strip()
        if not clean:
            return "none"
        existing = self._transcripts.get(clean)
        if existing and existing.status in ("ready", "no_subs", "fetching", "transcribing", "error"):
            return existing.status
        cached = self._load_cached(clean)
        if cached:
            self._transcripts[clean] = cached
            return cached.status
        tr = VideoTranscript(url=clean, status="pending")
        self._transcripts[clean] = tr
        task = asyncio.create_task(self._run_job(clean))
        self._tasks[clean] = task
        return tr.status

    def get_window(self, url: str, current_sec: float, *, lookback_sec: float = 12.0) -> dict[str, Any]:
        clean = (url or "").strip()
        if not clean:
            return {"status": "none", "now": "", "earlier": ""}
        tr = self._transcripts.get(clean)
        if tr is None:
            cached = self._load_cached(clean)
            if cached:
                self._transcripts[clean] = cached
                tr = cached
            else:
                return {"status": "none", "now": "", "earlier": ""}
        return tr.get_window(current_sec, lookback_sec=lookback_sec)

    def get_status(self, url: str) -> str:
        clean = (url or "").strip()
        if not clean:
            return "none"
        tr = self._transcripts.get(clean)
        if tr:
            return tr.status
        return "ready" if self._cache_json_path(clean).exists() else "none"
