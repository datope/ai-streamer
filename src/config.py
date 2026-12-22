"""Configuration, streamer profiles, and competition leaderboard state."""
from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
# Optional fallback-load shared provider API keys (DEEPSEEK_API_KEY, CURSOR_API_KEY, etc.) from CS2AI_ROOT/.env
_cs2ai_env_root = os.getenv("CS2AI_ROOT", "").strip()
if _cs2ai_env_root:
    _CS2AI_FALLBACK_ENV = Path(_cs2ai_env_root) / ".env"
    if _CS2AI_FALLBACK_ENV.exists():
        load_dotenv(_CS2AI_FALLBACK_ENV, override=False)


def detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


@dataclass
class StreamerProfile:
    id: str
    display_name: str
    provider: str
    voice_base: str
    voice_pitch: float = 1.0
    voice_rate: float = 1.0
    voice_tilt: float = 0.0
    accent_color: str = "#4285F4"
    secondary_color: str = "#9B72CB"
    live2d_model: str = ""
    live2d_fallback_url: str = ""
    live2d_zoom: float = 2.55
    live2d_offset_y: float = 0.49
    live2d_anchor_y: float = 0.19
    live2d_flip_x: bool = False
    live2d_rotation_deg: float = 0.0
    live2d_angle_y_bias: float = 0.0
    live2d_mouth_gain: float = 1.35
    live2d_mouth_max: float = 1.0
    live2d_mouth_mesh_amp: float = 1.0
    streamed: bool = False
    donations_rub: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "provider": self.provider,
            "voice_base": self.voice_base,
            "voice_pitch": self.voice_pitch,
            "voice_rate": self.voice_rate,
            "voice_tilt": self.voice_tilt,
            "accent_color": self.accent_color,
            "secondary_color": self.secondary_color,
            "live2d_model": self.live2d_model,
            "live2d_fallback_url": self.live2d_fallback_url,
            "live2d_zoom": self.live2d_zoom,
            "live2d_offset_y": self.live2d_offset_y,
            "live2d_anchor_y": self.live2d_anchor_y,
            "live2d_flip_x": self.live2d_flip_x,
            "live2d_rotation_deg": self.live2d_rotation_deg,
            "live2d_angle_y_bias": self.live2d_angle_y_bias,
            "live2d_mouth_gain": self.live2d_mouth_gain,
            "live2d_mouth_max": self.live2d_mouth_max,
            "live2d_mouth_mesh_amp": self.live2d_mouth_mesh_amp,
            "streamed": self.streamed,
            "donations_rub": self.donations_rub,
        }


class Settings:
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8765"))
    public_host: str = os.getenv("PUBLIC_HOST", "auto")

    active_streamer: str = os.getenv("ACTIVE_STREAMER", "gemini").lower()
    provider_override: str | None = os.getenv("PROVIDER_OVERRIDE", "").strip().lower() or None
    stream_duration_minutes: int = int(os.getenv("STREAM_DURATION_MINUTES", "90"))

    # LLM settings (mirrors cs2-ai)
    cs2ai_root: Path = Path(os.getenv("CS2AI_ROOT", "").strip() or str(ROOT))
    deepseek_api_key: str = os.getenv("DEEPSEEK_API_KEY", "")
    deepseek_base_url: str = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    deepseek_model: str = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
    deepseek_reasoning_effort: str = os.getenv("DEEPSEEK_REASONING_EFFORT", "high").strip().lower()
    deepseek_backend: str = os.getenv("DEEPSEEK_BACKEND", "api").lower()
    claude_backend: str = os.getenv("CLAUDE_BACKEND", "cursor-claude").lower()

    # Piper TTS (defaults to local ./tts folder; override with TTS_DIR in .env)
    tts_dir: Path = Path(os.getenv("TTS_DIR", "").strip() or str(ROOT / "tts"))
    tts_enabled: bool = os.getenv("TTS_ENABLED", "true").lower() in ("1", "true", "on", "yes")

    # Isolated Browser / Linux VM
    browser_cdp_url: str = os.getenv("BROWSER_CDP_URL", "").strip()
    browser_headless: bool = os.getenv("BROWSER_HEADLESS", "false").lower() in ("1", "true", "on", "yes")
    browser_max_tabs: int = int(os.getenv("BROWSER_MAX_TABS", "5"))

    # OBS WebSocket
    obs_host: str = os.getenv("OBS_HOST", "127.0.0.1")
    obs_port: int = int(os.getenv("OBS_PORT", "4455"))
    obs_password: str = os.getenv("OBS_PASSWORD", "")
    obs_scene_name: str = os.getenv("OBS_SCENE_NAME", "Main")
    obs_panic_source_name: str = os.getenv("OBS_PANIC_SOURCE_NAME", "PanicOverlay")
    obs_browser_audio_source: str = os.getenv("OBS_BROWSER_AUDIO_SOURCE", "VM_Browser_Audio")

    # DonationAlerts & YouTube Live Chat
    da_token: str = os.getenv("DONATIONALERTS_TOKEN", "").strip()
    da_access_token: str = os.getenv("DONATIONALERTS_ACCESS_TOKEN", "").strip()
    da_goal_url: str = os.getenv("DONATIONALERTS_GOAL_URL", "").strip()
    chat_widget_url: str = os.getenv("CHAT_WIDGET_URL", "").strip()
    youtube_video_id: str = os.getenv("YOUTUBE_VIDEO_ID", "").strip()
    youtube_channel: str = os.getenv("YOUTUBE_CHANNEL", "").strip()

    # Directories
    config_path: Path = ROOT / "config" / "streamers.json"
    state_dir: Path = ROOT / "state"
    logs_dir: Path = ROOT / "logs"
    pages_dir: Path = ROOT / "pages"
    models_dir: Path = ROOT / "models"
    music_dir: Path = ROOT / "music"
    web_dir: Path = ROOT / "web"

    def __init__(self) -> None:
        self.ensure_dirs()
        self.streamers: dict[str, StreamerProfile] = {}
        self.load_streamers()

    def ensure_dirs(self) -> None:
        for d in (
            self.state_dir,
            self.state_dir / "tts_cache",
            self.state_dir / "browser_profile",
            self.logs_dir,
            self.pages_dir,
            self.models_dir,
            self.music_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        for mood in ("chill", "hype", "phonk", "lofi", "sad", "epic"):
            (self.music_dir / mood).mkdir(parents=True, exist_ok=True)

    @property
    def pages_base_url(self) -> str:
        host = detect_lan_ip() if self.public_host in ("", "auto", "0.0.0.0") else self.public_host
        return f"http://{host}:{self.port}"

    def load_streamers(self) -> None:
        if not self.config_path.exists():
            return
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        valid_keys = {f.name for f in fields(StreamerProfile)}
        self.streamers = {
            sid: StreamerProfile(**{k: v for k, v in cfg.items() if k in valid_keys})
            for sid, cfg in raw.get("streamers", {}).items()
        }

    def save_streamers(self) -> None:
        payload = {"streamers": {sid: p.to_dict() for sid, p in self.streamers.items()}}
        self.config_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_streamer(self, streamer_id: str | None = None) -> StreamerProfile:
        self.load_streamers()
        sid = (streamer_id or self.active_streamer).lower()
        if sid not in self.streamers:
            sid = next(iter(self.streamers))
        return self.streamers[sid]

    def save_env_var(self, key: str, value: str) -> None:
        """Persist a single KEY=VALUE entry into .env without touching other settings."""
        env_path = ROOT / ".env"
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
        prefix = f"{key}="
        replaced = False
        new_lines: list[str] = []
        for line in lines:
            if line.strip().startswith(prefix):
                new_lines.append(f"{key}={value}")
                replaced = True
            else:
                new_lines.append(line)
        if not replaced:
            new_lines.append(f"{key}={value}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        os.environ[key] = value

    def resolve_local_live2d_model(self, streamer_id: str) -> str:
        """Auto-detect a local .model3.json or .model.json inside models/<streamer_id>/."""
        folder = self.models_dir / streamer_id
        if folder.exists():
            for pattern in ("*.model3.json", "**/*.model3.json", "*.model.json", "**/*.model.json"):
                matches = sorted(folder.glob(pattern))
                if matches:
                    rel = matches[0].relative_to(self.models_dir).as_posix()
                    return f"/models/{rel}"
        return ""


settings = Settings()
