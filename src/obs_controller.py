"""OBS WebSocket v5 controller: deduplicated AI_Streamer scene layers, exact Playwright Chromium capture, Panic Overlay, and audio ducking."""
from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import logging
import os
import sys
import threading
import time
from typing import Any

from .config import settings

log = logging.getLogger("streamer.obs")

DESIRED_LAYER_ORDER = (
    "AI_Browser",
    "AI_Overlay",
    "Stream_Chat",
    "AI_VTuber",
    "DonationAlerts_Goal",
    "DonationAlerts",
    "PanicOverlay",
)
LEGACY_REMOVED_LAYERS = ("AI_Music", "AI_Browser_Audio")

DEFAULT_DA_ALERT_CSS = "body { background-color: rgba(0, 0, 0, 0) !important; margin: 0 auto; overflow: hidden; }"

# High-contrast, large-text transparent OBS CSS for native YouTube Live Chat popout (420px width preserved!)
def build_native_yt_chat_css(hide_header: bool = True) -> str:
    header_rule = (
        "yt-live-chat-header-renderer { display: none !important; }"
        if hide_header
        else "yt-live-chat-header-renderer { display: flex !important; background: rgba(14, 17, 24, 0.96) !important; color: #ffffff !important; border-bottom: 1px solid rgba(255,255,255,0.2) !important; }"
    )
    return f"""
html, body, yt-live-chat-renderer, yt-live-chat-item-list-renderer, #items, #item-scroller {{
  background: transparent !important;
  background-color: transparent !important;
  overflow: hidden !important;
  font-family: 'Segoe UI', 'Inter', system-ui, sans-serif !important;
}}
{header_rule}
yt-live-chat-message-input-renderer,
yt-live-chat-restricted-participation-renderer,
yt-live-chat-viewer-engagement-message-renderer,
yt-live-chat-mode-change-message-renderer,
yt-live-chat-ticker-renderer,
yt-live-chat-banner-manager,
#input-panel,
#panel-pages,
#action-panel,
#separator,
#show-more {{
  display: none !important;
}}
yt-live-chat-text-message-renderer {{
  background: rgba(8, 10, 14, 0.92) !important;
  border: 1px solid rgba(255, 255, 255, 0.18) !important;
  box-shadow: 0 3px 10px rgba(0, 0, 0, 0.6) !important;
  border-radius: 11px !important;
  margin: 5px 4px !important;
  padding: 8px 11px !important;
  line-height: 1.32 !important;
}}
yt-live-chat-text-message-renderer #message {{
  font-size: 19px !important;
  font-weight: 400 !important;
  color: #ffffff !important;
  text-shadow: 0 1px 3px rgba(0, 0, 0, 0.95) !important;
  overflow-wrap: anywhere !important;
  word-break: break-word !important;
}}
""".strip()


NATIVE_YT_CHAT_CSS = build_native_yt_chat_css(hide_header=True)


def _row_is_uniform_light_strip(row_pixels: list[tuple[int, int, int]]) -> bool:
    """Detect stray uniform white/light-grey border or gutter bars."""
    if not row_pixels:
        return False
    step = max(1, len(row_pixels) // 64)
    sample = row_pixels[::step]
    n = len(sample)
    light_neutral = 0
    for r, g, b in sample:
        if r >= 220 and g >= 220 and b >= 220 and max(abs(r - g), abs(g - b), abs(r - b)) <= 18:
            light_neutral += 1
    return (light_neutral / n) >= 0.94


def detect_edge_chrome_crop(
    img_bytes: bytes,
    *,
    expected_w: int = 1920,
    expected_h: int = 1080,
) -> dict[str, int]:
    """Inspect a PNG/JPEG capture of AI_Browser and compute exact edge crops to remove stray chrome/white strips."""
    crop = {"cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0}
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        w, h = im.size
        if w < 320 or h < 200:
            return crop

        px = im.load()

        # 1. Bottom edge uniform light strip (up to 120px)
        max_bottom_scan = min(120, h // 6)
        bottom_crop = 0
        for dy in range(max_bottom_scan):
            y = h - 1 - dy
            row = [px[x, y] for x in range(0, w, max(1, w // 96))]
            if _row_is_uniform_light_strip(row):
                bottom_crop += 1
            else:
                break
        if 2 <= bottom_crop < max_bottom_scan:
            crop["cropBottom"] = bottom_crop

        # 2. Right edge uniform light strip (up to 40px)
        max_right_scan = min(40, w // 24)
        right_crop = 0
        for dx in range(max_right_scan):
            x = w - 1 - dx
            col = [px[x, y] for y in range(0, h - crop["cropBottom"], max(1, h // 64))]
            if _row_is_uniform_light_strip(col):
                right_crop += 1
            else:
                break
        if 2 <= right_crop < max_right_scan:
            crop["cropRight"] = right_crop

        # 3. Top edge leaked titlebar ONLY if captured height exceeds expected_h
        remaining_h = h - crop["cropBottom"]
        if remaining_h > expected_h and (remaining_h - expected_h) <= 72:
            extra_top = remaining_h - expected_h
            top_uniform = 0
            for y in range(extra_top):
                row = [px[x, y] for x in range(0, w, max(1, w // 64))]
                if _row_is_uniform_light_strip(row):
                    top_uniform += 1
                else:
                    mid = row[len(row) // 6 : (len(row) * 5) // 6]
                    if mid:
                        rs = [c[0] for c in mid]
                        gs = [c[1] for c in mid]
                        bs = [c[2] for c in mid]
                        if (max(rs) - min(rs) <= 12) and (max(gs) - min(gs) <= 12) and (max(bs) - min(bs) <= 12):
                            top_uniform += 1
            if top_uniform >= int(extra_top * 0.65):
                crop["cropTop"] = extra_top

        # 4. Symmetric DWM horizontal frame if width slightly exceeds expected_w
        remaining_w = w - crop["cropRight"]
        if remaining_w > expected_w and (remaining_w - expected_w) <= 24:
            extra_x = remaining_w - expected_w
            crop["cropLeft"] = extra_x // 2
            crop["cropRight"] += extra_x - (extra_x // 2)

    except Exception as exc:
        log.debug("Edge chrome inspection skipped: %s", exc)
    return crop


def fit_browser_window_exact(target_w: int = 1920, target_h: int = 1080) -> dict[str, Any]:
    """Resize the isolated Playwright Chromium window so its client area is exact 16:9 (1920x1080)."""
    result: dict[str, Any] = {"ok": False, "target": f"{target_w}x{target_h}"}
    if sys.platform != "win32":
        result["ok"] = True
        return result

    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except Exception:
            pass

        matched: list[tuple[int, str]] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            tl = title.lower()
            # Match isolated Playwright Chromium ONLY (never the user's personal Google Chrome!)
            is_pw_title = (
                "ai streamer browser" in tl
                or "для тестирования" in tl
                or "chrome for testing" in tl
                or ("chromium" in tl and "google chrome" not in tl)
            )
            if is_pw_title:
                cls_buf = ctypes.create_unicode_buffer(128)
                user32.GetClassNameW(hwnd, cls_buf, 128)
                if "chrome_widgetwin" in cls_buf.value.lower():
                    matched.append((hwnd, title))
            return True

        user32.EnumWindows(_enum_cb, 0)
        if not matched:
            result["reason"] = "Окно Playwright Chromium не найдено"
            return result

        hwnd, title = matched[0]
        if user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.12)

        style = user32.GetWindowLongW(hwnd, -16)
        ex_style = user32.GetWindowLongW(hwnd, -20)
        rect = wintypes.RECT(0, 0, target_w, target_h)
        try:
            dpi = user32.GetDpiForWindow(hwnd) or 96
            user32.AdjustWindowRectExForDpi(ctypes.byref(rect), style, False, ex_style, dpi)
        except Exception:
            user32.AdjustWindowRectEx(ctypes.byref(rect), style, False, ex_style)

        outer_w = rect.right - rect.left
        outer_h = rect.bottom - rect.top
        # SWP_NOZORDER (0x0004) | SWP_NOACTIVATE (0x0010)
        user32.SetWindowPos(hwnd, 0, 24, 16, outer_w, outer_h, 0x0004 | 0x0010)
        time.sleep(0.12)

        crect = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(crect))
        result["ok"] = True
        result["window_title"] = title
        result["client_size"] = f"{crect.right}x{crect.bottom}"
        result["outer_size"] = f"{outer_w}x{outer_h}"
        log.info("Fitted Playwright Chromium window '%s': client=%sx%s", title, crect.right, crect.bottom)
    except Exception as exc:
        log.warning("Could not fit Playwright Chromium window via Win32: %s", exc)
        result["error"] = str(exc)[:180]
    return result


class OBSController:
    """Async wrapper around obsws-python (OBS 28+ built-in WebSocket)."""

    def __init__(self) -> None:
        self._client: Any = None
        self._event_client: Any = None
        self._client_lock = threading.Lock()
        self.connected: bool = False
        self.panic_active: bool = False
        self.scene_ready: bool = False
        self.hide_chat_header: bool = True
        self.last_error: str = ""
        # DonationAlerts audio meter tracking (via OBS InputVolumeMeters)
        self._da_audio_level: float = 0.0
        self._da_audio_last_active_at: float = 0.0
        self._da_audio_meter_seen_at: float = 0.0

    def _start_donation_audio_meter_sync(self) -> None:
        """Subscribe to OBS InputVolumeMeters to detect when DonationAlerts TTS/alert finishes playing."""
        if self._event_client is not None:
            try:
                self._event_client.disconnect()
            except Exception:
                pass
            self._event_client = None
        try:
            import obsws_python as obs

            preferred = os.getenv("OBS_DA_ALERT_SOURCE", "").strip().lower()
            ev_client = obs.EventClient(
                host=settings.obs_host,
                port=settings.obs_port,
                password=settings.obs_password,
                subs=obs.Subs.INPUTVOLUMEMETERS,
                timeout=3,
            )

            def on_input_volume_meters(data: Any) -> None:
                inputs = getattr(data, "inputs", None) or []
                now_m = time.monotonic()
                for item in inputs:
                    if not isinstance(item, dict):
                        continue
                    iname = str(item.get("inputName") or "").lower()
                    if not iname:
                        continue
                    is_da = (
                        (preferred and iname == preferred)
                        or ("donationalerts" in iname and "goal" not in iname)
                        or ("донат" in iname and "цель" not in iname)
                    )
                    if not is_da:
                        continue
                    self._da_audio_meter_seen_at = now_m
                    levels = item.get("inputLevelsMul") or []
                    peak = 0.0
                    for ch in levels:
                        if isinstance(ch, (list, tuple)):
                            for val in ch:
                                try:
                                    f = float(val)
                                    if f > peak:
                                        peak = f
                                except (TypeError, ValueError):
                                    pass
                        else:
                            try:
                                f = float(ch)
                                if f > peak:
                                    peak = f
                            except (TypeError, ValueError):
                                pass
                    self._da_audio_level = peak
                    if peak >= 0.008:
                        self._da_audio_last_active_at = now_m
                    break

            ev_client.callback.register(on_input_volume_meters)
            self._event_client = ev_client
            log.info("Subscribed to OBS InputVolumeMeters for DonationAlerts TTS tracking")
        except Exception as exc:
            self._event_client = None
            log.debug("OBS DonationAlerts volume meter listener unavailable (will use 5s fallback): %s", exc)

    def get_donation_audio_state(self) -> dict[str, Any]:
        """Return real-time DonationAlerts audio playback state from OBS volume meters."""
        now_m = time.monotonic()
        meter_active = self.connected and (self._da_audio_meter_seen_at > 0.0) and ((now_m - self._da_audio_meter_seen_at) <= 2.5)
        is_playing = meter_active and (self._da_audio_last_active_at > 0.0) and ((now_m - self._da_audio_last_active_at) <= 0.75)
        return {
            "meter_active": meter_active,
            "is_playing": is_playing,
            "last_active_at": self._da_audio_last_active_at,
            "level": round(self._da_audio_level, 4),
        }

    def _connect_sync(self) -> bool:
        try:
            import obsws_python as obs

            self._client = obs.ReqClient(
                host=settings.obs_host,
                port=settings.obs_port,
                password=settings.obs_password,
                timeout=3,
            )
            self.connected = True
            self.last_error = ""
            log.info("Connected to OBS WebSocket at %s:%s", settings.obs_host, settings.obs_port)
            self._start_donation_audio_meter_sync()
            return True
        except Exception as exc:
            self._client = None
            self.connected = False
            self.last_error = str(exc)[:180]
            log.info("OBS WebSocket waiting (%s:%s): %s", settings.obs_host, settings.obs_port, self.last_error)
            return False

    async def connect(self, *, auto_setup_scene: bool = False) -> bool:
        ok = await asyncio.to_thread(self._connect_sync)
        if ok and auto_setup_scene:
            await self.ensure_streamer_scene()
        return ok

    def _deduplicate_scene_sync(self, scene: str) -> dict[str, int]:
        """Remove any duplicate or legacy items in `scene`, returning {source_name: kept_item_id}."""
        kept: dict[str, int] = {}
        try:
            resp = self._client.get_scene_item_list(name=scene)
            items = getattr(resp, "scene_items", None) or []
        except Exception as exc:
            log.warning("Could not list OBS scene items for %s: %s", scene, exc)
            return kept

        removed_count = 0
        for item in items:
            src_name = str(item.get("sourceName") or "")
            item_id = item.get("sceneItemId")
            if item_id is None:
                continue
            if src_name in LEGACY_REMOVED_LAYERS or src_name in kept:
                try:
                    self._client.remove_scene_item(scene_name=scene, item_id=int(item_id))
                    removed_count += 1
                except Exception as exc:
                    log.warning("Could not remove duplicate/legacy OBS item %s (%s): %s", src_name, item_id, exc)
            else:
                kept[src_name] = int(item_id)

        if removed_count:
            log.info("Cleaned %d duplicate/legacy items from OBS scene '%s'", removed_count, scene)
        return kept

    def _ensure_input(
        self,
        scene: str,
        name: str,
        kind: str,
        input_settings: dict[str, Any],
        existing_items: dict[str, int],
        *,
        enabled: bool = True,
        transform: dict[str, Any] | None = None,
    ) -> int | None:
        """Update existing scene item in-place (never duplicating!), or create/attach once if absent."""
        item_id = existing_items.get(name)

        if item_id is None:
            try:
                created = self._client.create_input(
                    sceneName=scene,
                    inputName=name,
                    inputKind=kind,
                    inputSettings=input_settings,
                    sceneItemEnabled=enabled,
                )
                item_id = getattr(created, "scene_item_id", None)
            except Exception:
                # Input exists globally in OBS but not yet attached to this scene -> attach once
                try:
                    added = self._client.create_scene_item(
                        scene_name=scene,
                        source_name=name,
                        enabled=enabled,
                    )
                    item_id = getattr(added, "scene_item_id", None)
                    self._client.set_input_settings(name=name, settings=input_settings, overlay=True)
                except Exception as exc:
                    log.warning("Could not create/attach OBS input %s: %s", name, exc)
                    return None
            if item_id is not None:
                existing_items[name] = int(item_id)
        else:
            try:
                skip_update = False
                if kind == "browser_source":
                    try:
                        cur = self._client.get_input_settings(name=name).input_settings or {}
                        if all(cur.get(k) == v for k, v in input_settings.items()):
                            skip_update = True
                    except Exception:
                        pass
                if not skip_update:
                    self._client.set_input_settings(name=name, settings=input_settings, overlay=True)
                self._client.set_scene_item_enabled(scene_name=scene, item_id=item_id, enabled=enabled)
            except Exception as exc:
                log.warning("Could not update OBS input %s: %s", name, exc)

        if item_id is not None and transform:
            try:
                self._client.set_scene_item_transform(scene_name=scene, item_id=item_id, transform=transform)
            except Exception as exc:
                log.warning("Could not transform OBS item %s: %s", name, exc)

        return item_id

    def _pick_chromium_window_target(self) -> tuple[str, int]:
        """Query OBS window list and strictly pick isolated Playwright Chromium (never personal Google Chrome).

        Returns `(window_spec, priority)`:
        - When running under our dedicated `ai_streamer_browser.exe` alias, uses `priority=2` (match by exe),
          which stays locked across all tab title changes and can NEVER match personal `chrome.exe`.
        - When falling back to `chrome.exe` ("Chrome for Testing"), uses `priority=0` (match by title) so OBS
          never falls back to the user's personal Google Chrome window.
        """
        fallback = "AI Streamer Browser:Chrome_WidgetWin_1:ai_streamer_browser.exe"
        try:
            props = self._client.get_input_properties_list_property_items("AI_Browser", "window")
            items = getattr(props, "property_items", None) or []
            # Priority 1: Live dedicated ai_streamer_browser.exe process (100% isolated from personal Chrome!)
            for p in items:
                val = str(p.get("itemValue") or "")
                low = val.lower()
                if val == fallback:
                    continue  # Ignore our own placeholder when ai_streamer_browser.exe isn't running yet
                if low.endswith(":ai_streamer_browser.exe"):
                    return val, 2
            # Priority 2: Running Playwright "Google Chrome для тестирования" / "Chrome for Testing" on chrome.exe
            for p in items:
                val = str(p.get("itemValue") or "")
                low = val.lower()
                if not low.endswith(":chrome.exe"):
                    continue
                if val == "Chromium:Chrome_WidgetWin_1:chrome.exe":
                    continue  # Ignore stale placeholder entry
                if (
                    "для тестирования" in low
                    or "chrome for testing" in low
                    or "ai streamer browser" in low
                    or ("chromium" in low and "google chrome" not in low)
                ):
                    return val, 0
            # Priority 3: Fallback if user still uses VM CDP explicitly
            if settings.browser_cdp_url:
                for p in items:
                    val = str(p.get("itemValue") or "")
                    if "virtualboxvm.exe" in val.lower():
                        return val, 2
        except Exception as exc:
            log.warning("Could not query live OBS window list: %s", exc)
        return fallback, 2

    def _ensure_streamer_scene_sync(self) -> dict[str, Any]:
        if not self.connected or self._client is None:
            return {"ok": False, "error": "OBS WebSocket не подключён"}

        scene = settings.obs_scene_name or "AI_Streamer"
        base = f"http://127.0.0.1:{settings.port}"
        created_layers: list[str] = []

        try:
            scenes_resp = None
            for _ in range(8):
                try:
                    scenes_resp = self._client.get_scene_list()
                    break
                except Exception as exc:
                    if "207" in str(exc) or "not ready" in str(exc).lower():
                        time.sleep(1.0)
                        continue
                    raise
            if scenes_resp is None:
                return {"ok": False, "error": "OBS ещё не закончил загрузку сцен (код 207)"}

            existing_scenes = {s.get("sceneName") for s in (getattr(scenes_resp, "scenes", None) or [])}
            if scene not in existing_scenes:
                self._client.create_scene(name=scene)
                log.info("Created OBS scene: %s", scene)

            try:
                self._client.set_current_program_scene(name=scene)
            except Exception:
                pass

            # Remove any duplicate/legacy items FIRST so the scene always stays spotless
            existing_items = self._deduplicate_scene_sync(scene)

            # Force standard 16:9 FullHD (1920x1080) canvas & output
            cw, ch = 1920.0, 1080.0
            try:
                vs = self._client.get_video_settings()
                cur_w = int(getattr(vs, "base_width", 1920) or 1920)
                cur_h = int(getattr(vs, "base_height", 1080) or 1080)
                if cur_w != 1920 or cur_h != 1080:
                    try:
                        self._client.set_video_settings(60, 1, 1920, 1080, 1920, 1080)
                    except Exception as ve:
                        log.warning("Could not switch OBS to 1920x1080 (stream active?): %s", ve)
                        cw, ch = float(cur_w), float(cur_h)
            except Exception:
                pass

            # Fit isolated Playwright Chromium window to exact 1920x1080 client area before capture
            fit_browser_window_exact(int(cw), int(ch))

            # Layer 0 (Bottom): Isolated Playwright Chromium Window Capture
            win_target = "AI Streamer Browser:Chrome_WidgetWin_1:ai_streamer_browser.exe"
            win_priority = 2
            browser_item_id = self._ensure_input(
                scene,
                "AI_Browser",
                "window_capture",
                {
                    "window": win_target,
                    "method": 2,
                    "client_area": True,
                    "cursor": True,
                    "priority": win_priority,
                },
                existing_items,
                enabled=True,
                transform={
                    "positionX": 0.0,
                    "positionY": 0.0,
                    "boundsType": "OBS_BOUNDS_SCALE_OUTER",
                    "boundsAlignment": 4,
                    "boundsWidth": cw,
                    "boundsHeight": ch,
                },
            )
            if browser_item_id is not None:
                win_target, win_priority = self._pick_chromium_window_target()
                self._client.set_input_settings(
                    name="AI_Browser",
                    settings={
                        "window": win_target,
                        "method": 2,
                        "client_area": True,
                        "cursor": True,
                        "priority": win_priority,
                    },
                    overlay=True,
                )
                self._calibrate_browser_transform_sync(scene, browser_item_id, cw, ch)
                log.info("Locked OBS AI_Browser capture onto window: %s (priority=%d)", win_target, win_priority)
                created_layers.append("AI_Browser")

            # Layer 2: Transparent OBS Overlay (Streamer Badge + Timer + Leaderboard + Subtitles + Widgets)
            if self._ensure_input(
                scene,
                "AI_Overlay",
                "browser_source",
                {
                    "url": f"{base}/overlay",
                    "width": int(cw),
                    "height": int(ch),
                    "fps": 30,
                    "css": "body { background-color: rgba(0, 0, 0, 0) !important; margin: 0 auto; overflow: hidden; }",
                    "reroute_audio": False,
                    "restart_when_active": False,
                },
                existing_items,
                enabled=True,
                transform={
                    "positionX": 0.0,
                    "positionY": 0.0,
                    "scaleX": 1.0,
                    "scaleY": 1.0,
                    "rotation": 0.0,
                    "cropLeft": 0,
                    "cropRight": 0,
                    "cropTop": 0,
                    "cropBottom": 0,
                    "boundsType": "OBS_BOUNDS_NONE",
                },
            ) is not None:
                created_layers.append("AI_Overlay")

            # Layer 2.5: Native Stream Chat Widget (ALWAYS created in OBS so it's visible & positionable;
            # uses CHAT_WIDGET_URL if set, else native YouTube Popout Chat once video_id is known, else transparent placeholder)
            chat_url = (settings.chat_widget_url or "").strip()
            chat_css = ""
            if not chat_url and (settings.youtube_video_id or "").strip():
                vid = settings.youtube_video_id.strip()
                chat_url = f"https://www.youtube.com/live_chat?is_popout=1&v={vid}&dark_theme=1"
                chat_css = build_native_yt_chat_css(hide_header=self.hide_chat_header)
            if not chat_url:
                chat_url = "about:blank"
                chat_css = "body { background-color: rgba(0, 0, 0, 0) !important; margin: 0; overflow: hidden; }"
            ch_w, ch_h = 420, 340
            if self._ensure_input(
                scene,
                "Stream_Chat",
                "browser_source",
                {
                    "url": chat_url,
                    "width": ch_w,
                    "height": ch_h,
                    "fps": 30,
                    "css": chat_css,
                    "reroute_audio": False,
                    "restart_when_active": False,
                },
                existing_items,
                enabled=True,
                transform={
                    "positionX": 28.0,
                    "positionY": max(0.0, ch - ch_h - 28.0),
                    "scaleX": 1.0,
                    "scaleY": 1.0,
                    "rotation": 0.0,
                    "cropLeft": 0,
                    "cropRight": 0,
                    "cropTop": 0,
                    "cropBottom": 0,
                    "boundsType": "OBS_BOUNDS_NONE",
                },
            ) is not None:
                created_layers.append("Stream_Chat")

            # Layer 3: Transparent Live2D VTuber Stage (bottom-right corner) + Piper TTS audio
            vt_w, vt_h = 560, 680
            if self._ensure_input(
                scene,
                "AI_VTuber",
                "browser_source",
                {
                    "url": f"{base}/vtuber",
                    "width": vt_w,
                    "height": vt_h,
                    "fps": 60,
                    "css": "body { background-color: rgba(0, 0, 0, 0) !important; margin: 0 auto; overflow: hidden; }",
                    "reroute_audio": True,
                    "restart_when_active": False,
                },
                existing_items,
                enabled=True,
                transform={
                    "positionX": max(0.0, cw - vt_w),
                    "positionY": max(0.0, ch - vt_h),
                    "scaleX": 1.0,
                    "scaleY": 1.0,
                    "rotation": 0.0,
                    "cropLeft": 0,
                    "cropRight": 0,
                    "cropTop": 0,
                    "cropBottom": 0,
                    "boundsType": "OBS_BOUNDS_NONE",
                },
            ) is not None:
                try:
                    self._client.set_input_audio_monitor_type(
                        name="AI_VTuber",
                        mon_type="OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT",
                    )
                except Exception as exc:
                    log.warning("Could not set AI_VTuber monitor type: %s", exc)
                created_layers.append("AI_VTuber")

            # Layer 4: Native DonationAlerts Goal Bar (kept in scene disabled/hidden by default so user can toggle manually)
            da_goal_url = (settings.da_goal_url or "").strip()
            if da_goal_url:
                gw, gh = 680, 120
                if self._ensure_input(
                    scene,
                    "DonationAlerts_Goal",
                    "browser_source",
                    {
                        "url": da_goal_url,
                        "width": gw,
                        "height": gh,
                        "fps": 30,
                        "css": "",
                        "reroute_audio": False,
                        "restart_when_active": False,
                    },
                    existing_items,
                    enabled=False,
                    transform={
                        "positionX": max(0.0, (cw - gw) / 2.0),
                        "positionY": 24.0,
                        "scaleX": 1.0,
                        "scaleY": 1.0,
                        "rotation": 0.0,
                        "cropLeft": 0,
                        "cropRight": 0,
                        "cropTop": 0,
                        "cropBottom": 0,
                        "boundsType": "OBS_BOUNDS_NONE",
                    },
                ) is not None:
                    created_layers.append("DonationAlerts_Goal")

            # Layer 5: Native DonationAlerts Alert Widget (when DONATIONALERTS_TOKEN is configured)
            da_token = (settings.da_token or "").strip()
            if da_token:
                da_url = f"https://www.donationalerts.com/widget/alerts?group_id=1&token={da_token}"
                da_w, da_h = 760, 420
                if self._ensure_input(
                    scene,
                    "DonationAlerts",
                    "browser_source",
                    {
                        "url": da_url,
                        "width": da_w,
                        "height": da_h,
                        "fps": 30,
                        "css": DEFAULT_DA_ALERT_CSS,
                        "reroute_audio": True,
                        "restart_when_active": False,
                    },
                    existing_items,
                    enabled=True,
                    transform={
                        "positionX": max(0.0, (cw - da_w) / 2.0),
                        "positionY": 145.0,
                        "scaleX": 1.0,
                        "scaleY": 1.0,
                        "rotation": 0.0,
                        "cropLeft": 0,
                        "cropRight": 0,
                        "cropTop": 0,
                        "cropBottom": 0,
                        "boundsType": "OBS_BOUNDS_NONE",
                    },
                ) is not None:
                    try:
                        self._client.set_input_audio_monitor_type(
                            name="DonationAlerts",
                            mon_type="OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT",
                        )
                    except Exception:
                        pass
                    created_layers.append("DonationAlerts")

            # Layer 5 (Top): Panic Overlay (hidden by default; shown on Panic / Safe Preview)
            panic_name = settings.obs_panic_source_name or "PanicOverlay"
            if self._ensure_input(
                scene,
                panic_name,
                "browser_source",
                {
                    "url": f"{base}/panic",
                    "width": int(cw),
                    "height": int(ch),
                    "fps": 30,
                    "reroute_audio": False,
                },
                existing_items,
                enabled=False,
                transform={
                    "positionX": 0.0,
                    "positionY": 0.0,
                    "scaleX": 1.0,
                    "scaleY": 1.0,
                    "rotation": 0.0,
                    "cropLeft": 0,
                    "cropRight": 0,
                    "cropTop": 0,
                    "cropBottom": 0,
                    "boundsType": "OBS_BOUNDS_NONE",
                },
            ) is not None:
                created_layers.append(panic_name)

            # Enforce exact Z-order (0 = bottom AI_Browser -> DonationAlerts -> top PanicOverlay)
            ordered_names = [
                "AI_Browser",
                "AI_Overlay",
                "Stream_Chat",
                "AI_VTuber",
                "DonationAlerts_Goal",
                "DonationAlerts",
                panic_name,
            ]
            z_idx = 0
            for lname in ordered_names:
                iid = existing_items.get(lname)
                if iid is not None:
                    try:
                        self._client.set_scene_item_index(scene_name=scene, item_id=iid, item_index=z_idx)
                        z_idx += 1
                    except Exception:
                        pass

            self.scene_ready = True
            self.panic_active = False
            for src in ("AI_Overlay", "AI_VTuber", "DonationAlerts_Goal", "DonationAlerts", panic_name):
                if src in existing_items:
                    try:
                        self._client.press_input_properties_button(src, "refreshnocache")
                    except Exception:
                        pass
            # YouTube popout chat ignores Custom CSS on initial cold load in OBS CEF; one delayed refreshnocache locks it in cleanly
            if "Stream_Chat" in existing_items:
                def _delayed_chat_css_lock() -> None:
                    time.sleep(3.0)
                    with self._client_lock:
                        try:
                            if self._client is not None:
                                self._client.press_input_properties_button("Stream_Chat", "refreshnocache")
                        except Exception:
                            pass
                threading.Thread(target=_delayed_chat_css_lock, name="obs-chat-css-lock", daemon=True).start()
            log.info("OBS scene '%s' configured cleanly (%d layers): %s", scene, len(created_layers), ", ".join(created_layers))
            return {"ok": True, "scene": scene, "layers": created_layers}
        except Exception as exc:
            self.last_error = str(exc)[:220]
            log.warning("OBS scene setup failed: %s", self.last_error)
            return {"ok": False, "error": self.last_error}

    def _calibrate_browser_transform_sync(self, scene: str, item_id: int, cw: float = 1920.0, ch: float = 1080.0) -> dict[str, Any]:
        """Measure live AI_Browser frame in OBS, strip any stray edge chrome/white bar, and fit exact 16:9."""
        crop = {"cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0}
        src_w, src_h = 0, 0
        try:
            time.sleep(0.25)
            tr_resp = self._client.get_scene_item_transform(scene_name=scene, item_id=item_id)
            tr = getattr(tr_resp, "scene_item_transform", None) or {}
            src_w = int(tr.get("sourceWidth") or 0)
            src_h = int(tr.get("sourceHeight") or 0)
            if src_w >= 320 and src_h >= 200:
                shot = self._client.get_source_screenshot(
                    name="AI_Browser",
                    img_format="png",
                    width=src_w,
                    height=src_h,
                    quality=100,
                )
                b64_data = str(getattr(shot, "image_data", "") or "")
                if "," in b64_data:
                    b64_data = b64_data.split(",", 1)[1]
                if b64_data:
                    crop = detect_edge_chrome_crop(
                        base64.b64decode(b64_data),
                        expected_w=int(cw),
                        expected_h=int(ch),
                    )
        except Exception as exc:
            log.debug("OBS screenshot calibration fallback to zero-crop: %s", exc)

        # OBS_BOUNDS_SCALE_OUTER + boundsAlignment=4 (Top-Center) guarantees ZERO black bars on all 4 sides
        # while keeping the browser address bar & tabs visible at the top (extra 16:10 height trims off the bottom).
        transform = {
            "positionX": 0.0,
            "positionY": 0.0,
            "cropLeft": int(crop["cropLeft"]),
            "cropRight": int(crop["cropRight"]),
            "cropTop": int(crop["cropTop"]),
            "cropBottom": int(crop["cropBottom"]),
            "boundsType": "OBS_BOUNDS_SCALE_OUTER",
            "boundsAlignment": 4,
            "boundsWidth": float(cw),
            "boundsHeight": float(ch),
        }
        try:
            self._client.set_scene_item_transform(scene_name=scene, item_id=item_id, transform=transform)
        except Exception as exc:
            log.warning("Could not apply calibrated transform to AI_Browser: %s", exc)
        log.info("Calibrated AI_Browser (%sx%s): crop=%s", src_w, src_h, crop)
        return {"ok": True, "source_size": f"{src_w}x{src_h}", "crop": crop}

    def _calibrate_vm_window_sync(self) -> dict[str, Any]:
        fit = fit_browser_window_exact(1920, 1080)
        if not self.connected or self._client is None:
            return {"ok": fit.get("ok", False), "fit": fit, "obs_connected": False}
        scene = settings.obs_scene_name or "AI_Streamer"
        try:
            existing = self._deduplicate_scene_sync(scene)
            item_id = existing.get("AI_Browser")
            if item_id is None:
                return {"ok": False, "error": "Источник AI_Browser не найден в сцене", "fit": fit}
            win_target, win_priority = self._pick_chromium_window_target()
            self._client.set_input_settings(
                name="AI_Browser",
                settings={"window": win_target, "method": 2, "client_area": True, "cursor": True, "priority": win_priority},
                overlay=True,
            )
            audio_name = settings.obs_browser_audio_source or "AI_Browser_Audio"
            try:
                self._client.set_input_settings(
                    name=audio_name,
                    settings={"window": win_target, "priority": win_priority},
                    overlay=True,
                )
            except Exception:
                pass
            cal = self._calibrate_browser_transform_sync(scene, item_id, 1920.0, 1080.0)
            return {"ok": True, "fit": fit, "calibration": cal, "window": win_target}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:180], "fit": fit}

    async def calibrate_vm_window(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._calibrate_vm_window_sync)

    def _update_stream_chat_source_sync(self) -> dict[str, Any]:
        """Safely update ONLY the Stream_Chat browser_source URL/CSS without touching WGC/WASAPI or reloading other layers."""
        if not self.connected or self._client is None:
            return {"ok": False, "error": "OBS не подключён"}
        chat_url = (settings.chat_widget_url or "").strip()
        chat_css = ""
        if not chat_url and (settings.youtube_video_id or "").strip():
            vid = settings.youtube_video_id.strip()
            chat_url = f"https://www.youtube.com/live_chat?is_popout=1&v={vid}&dark_theme=1"
            chat_css = build_native_yt_chat_css(hide_header=self.hide_chat_header)
        if not chat_url:
            return {"ok": True, "skipped": True}
        with self._client_lock:
            try:
                cur = self._client.get_input_settings(name="Stream_Chat").input_settings or {}
                if cur.get("url") == chat_url and cur.get("css", "") == chat_css:
                    return {"ok": True, "unchanged": True, "url": chat_url}
                self._client.set_input_settings(
                    name="Stream_Chat",
                    settings={"url": chat_url, "css": chat_css},
                    overlay=True,
                )
                log.info("Updated OBS Stream_Chat URL safely (no scene rebuild): %s", chat_url)
                def _delayed_chat_css_apply() -> None:
                    time.sleep(2.5)
                    with self._client_lock:
                        try:
                            if self._client is not None:
                                self._client.press_input_properties_button("Stream_Chat", "refreshnocache")
                        except Exception:
                            pass
                threading.Thread(target=_delayed_chat_css_apply, name="obs-chat-url-css-lock", daemon=True).start()
                return {"ok": True, "url": chat_url}
            except Exception as exc:
                log.warning("Could not update OBS Stream_Chat directly: %s", exc)
                return {"ok": False, "error": str(exc)[:180]}

    async def update_stream_chat_source(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._update_stream_chat_source_sync)

    def _set_chat_header_hidden_sync(self, hide_header: bool) -> dict[str, Any]:
        """Toggle YouTube chat header visibility in Stream_Chat CSS WITHOUT reloading the page (preserves 'Live chat' selection)."""
        self.hide_chat_header = bool(hide_header)
        if not self.connected or self._client is None:
            return {"ok": True, "obs_connected": False, "hide_chat_header": self.hide_chat_header}
        if (settings.chat_widget_url or "").strip():
            return {"ok": True, "obs_connected": True, "hide_chat_header": self.hide_chat_header, "skipped": "custom_chat_widget"}
        chat_css = build_native_yt_chat_css(hide_header=self.hide_chat_header)
        with self._client_lock:
            try:
                self._client.set_input_settings(
                    name="Stream_Chat",
                    settings={"css": chat_css},
                    overlay=True,
                )
                log.info("Updated OBS Stream_Chat header visibility (no reload): hide_header=%s", self.hide_chat_header)
                return {"ok": True, "obs_connected": True, "hide_chat_header": self.hide_chat_header}
            except Exception as exc:
                log.warning("Could not toggle Stream_Chat header CSS: %s", exc)
                return {"ok": False, "obs_connected": True, "hide_chat_header": self.hide_chat_header, "error": str(exc)[:180]}

    async def set_chat_header_hidden(self, hide_header: bool) -> dict[str, Any]:
        return await asyncio.to_thread(self._set_chat_header_hidden_sync, hide_header)

    async def ensure_streamer_scene(self) -> dict[str, Any]:
        def _locked() -> dict[str, Any]:
            with self._client_lock:
                return self._ensure_streamer_scene_sync()

        return await asyncio.to_thread(_locked)

    def _find_donationalerts_source_sync(self, scene: str) -> tuple[str | None, int | None]:
        """Find user's native DonationAlerts browser_source in OBS (by env name or URL/name match)."""
        preferred = os.getenv("OBS_DA_ALERT_SOURCE", "").strip()
        try:
            resp = self._client.get_scene_item_list(name=scene)
            items = getattr(resp, "scene_items", None) or []
        except Exception:
            return None, None

        for it in items:
            sname = str(it.get("sourceName") or "")
            iid = it.get("sceneItemId")
            if not sname or iid is None:
                continue
            if preferred and sname.lower() == preferred.lower():
                return sname, int(iid)
            if "donationalerts" in sname.lower() or "донат" in sname.lower():
                return sname, int(iid)
            try:
                st = self._client.get_input_settings(name=sname)
                url = str((getattr(st, "input_settings", None) or {}).get("url") or "").lower()
                if "donationalerts" in url:
                    return sname, int(iid)
            except Exception:
                continue
        return None, None

    def _style_donationalerts_sync(self, style: dict[str, Any]) -> dict[str, Any]:
        """Apply AI-chosen Custom CSS, position, scale, and visibility to the native DonationAlerts OBS browser source."""
        if not self.connected or self._client is None:
            return {"ok": False, "obs_connected": False, "reason": "OBS не подключён"}
        scene = settings.obs_scene_name or "AI_Streamer"
        src_name, item_id = self._find_donationalerts_source_sync(scene)
        if not src_name or item_id is None:
            return {
                "ok": False,
                "obs_connected": True,
                "reason": "Источник DonationAlerts не найден в сцене AI_Streamer (добавь Browser Source DonationAlerts в OBS)",
            }

        # Build clean, safe CSS on top of our sleek dark HUD card targeting real DonationAlerts DOM classes
        css_lines = [DEFAULT_DA_ALERT_CSS]
        box_rules: list[str] = []
        if style.get("bg_color"):
            box_rules.append(f"background: {style['bg_color']} !important;")
        if style.get("accent_color"):
            box_rules.append(f"border-color: {style['accent_color']} !important;")
        if style.get("border_radius") is not None:
            box_rules.append(f"border-radius: {int(style['border_radius'])}px !important;")
        if box_rules:
            css_lines.append(f".alert-container #donation-alert:not(:empty) {{ {' '.join(box_rules)} }}")
        if style.get("text_color") or style.get("font_size"):
            t_rules = []
            if style.get("text_color"):
                t_rules.append(f"color: {style['text_color']} !important;")
            if style.get("font_size"):
                t_rules.append(f"font-size: {int(style['font_size'])}px !important;")
            css_lines.append(f".alert-container #donation-alert .message {{ {' '.join(t_rules)} }}")
        if style.get("accent_color"):
            css_lines.append(f".alert-container #donation-alert .amount {{ color: {style['accent_color']} !important; }}")
        if style.get("custom_css"):
            css_lines.append(str(style["custom_css"]))

        try:
            self._client.set_input_settings(name=src_name, settings={"css": "\n".join(css_lines)}, overlay=True)
            if "visible" in style:
                self._client.set_scene_item_enabled(scene_name=scene, item_id=item_id, enabled=bool(style["visible"]))
            tr: dict[str, Any] = {}
            if style.get("pos_x") is not None:
                tr["positionX"] = float(style["pos_x"])
            if style.get("pos_y") is not None:
                tr["positionY"] = float(style["pos_y"])
            if style.get("scale") is not None:
                sc = max(0.3, min(2.5, float(style["scale"])))
                tr["scaleX"] = sc
                tr["scaleY"] = sc
            if tr:
                self._client.set_scene_item_transform(scene_name=scene, item_id=item_id, transform=tr)
            try:
                self._client.press_input_properties_button(src_name, "refreshnocache")
            except Exception:
                pass
            log.info("Styled native OBS DonationAlerts source '%s'", src_name)
            return {"ok": True, "source": src_name, "obs_connected": True}
        except Exception as exc:
            return {"ok": False, "source": src_name, "error": str(exc)[:180]}

    async def style_donationalerts_widget(self, style: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._style_donationalerts_sync, style)

    def _set_panic_sync(self, enabled: bool) -> dict[str, Any]:
        self.panic_active = enabled
        if not self.connected or self._client is None:
            return {"ok": True, "obs_connected": False, "panic": self.panic_active}
        with self._client_lock:
            try:
                scene = settings.obs_scene_name
                source = settings.obs_panic_source_name
                item_resp = self._client.get_scene_item_id(scene_name=scene, source_name=source)
                item_id = getattr(item_resp, "scene_item_id", None)
                if item_id is not None:
                    self._client.set_scene_item_enabled(scene_name=scene, item_id=item_id, enabled=enabled)
                return {"ok": True, "obs_connected": True, "panic": self.panic_active}
            except Exception as exc:
                self.last_error = str(exc)[:180]
                log.warning("OBS set_panic failed: %s", self.last_error)
                return {"ok": False, "obs_connected": self.connected, "panic": self.panic_active, "error": self.last_error}

    async def set_panic(self, enabled: bool) -> dict[str, Any]:
        return await asyncio.to_thread(self._set_panic_sync, enabled)

    def _duck_browser_audio_sync(self, ducked: bool) -> None:
        # Browser audio goes through OBS Desktop Audio (AI_Browser_Audio removed to prevent audio doubling).
        return

    async def set_browser_audio_duck(self, ducked: bool) -> None:
        await asyncio.to_thread(self._duck_browser_audio_sync, ducked)

    def _capture_scene_screenshot_sync(self, label: str = "stream_view") -> dict[str, Any]:
        """Capture the full composed OBS stream scene (what viewers actually see: browser + widgets + chat + VTuber)."""
        if not self.connected or self._client is None:
            return {"ok": False, "error": "OBS WebSocket не подключён"}
        import base64
        import re
        import time

        scene = settings.obs_scene_name or "AI_Streamer"
        vision_dir = settings.state_dir / "vision"
        vision_dir.mkdir(parents=True, exist_ok=True)
        safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label or "stream_view")[:24]
        out_path = vision_dir / f"{int(time.time() * 1000)}_{safe_label}.jpg"
        with self._client_lock:
            try:
                shot = self._client.get_source_screenshot(
                    name=scene,
                    img_format="jpg",
                    width=1280,
                    height=720,
                    quality=82,
                )
                b64 = str(getattr(shot, "image_data", "") or "").split(",", 1)[-1]
                if not b64:
                    return {"ok": False, "error": "OBS вернул пустой скриншот сцены"}
                out_path.write_bytes(base64.b64decode(b64))
                return {"ok": True, "path": str(out_path), "scene": scene}
            except Exception as exc:
                return {"ok": False, "error": str(exc)[:220]}

    async def capture_scene_screenshot(self, label: str = "stream_view") -> dict[str, Any]:
        return await asyncio.to_thread(self._capture_scene_screenshot_sync, label)

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "scene_ready": self.scene_ready,
            "panic_active": self.panic_active,
            "hide_chat_header": self.hide_chat_header,
            "scene": settings.obs_scene_name,
            "panic_source": settings.obs_panic_source_name,
            "error": self.last_error,
        }
