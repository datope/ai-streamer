"""Isolated Playwright browser controller (connects to Linux VM via CDP or isolated local Chromium).

Provides full AI browser-use hands:
- Screenshot capture for Vision safety & UI inspection
- Strict navigation whitelist (YouTube, TikTok, Instagram, Epidemic Sound, and AI's own /pages/)
- Click (by element_id, coordinates, or visible text), type_text, press_key, scroll, go_back, tabs
- Video controls (pause/play, seek, fullscreen)
- Dedicated Epidemic Sound background tab for DMCA-free music & viewer song requests
- Custom HTML/CSS/JS interactive web page creation & hosting
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from .config import settings
from .safety import (
    inspect_media_url,
    is_allowed_document_url,
    is_music_search_query,
    validate_donation_url,
)

log = logging.getLogger("streamer.browser")

_FILE_LOCKDOWN_INIT_JS = """
(() => {
  const blockedErr = () => new DOMException('File system access is disabled in AI Streamer sandbox', 'NotAllowedError');

  // 1. Disable File System Access API & Print Dialog
  for (const fn of ['showOpenFilePicker', 'showSaveFilePicker', 'showDirectoryPicker']) {
    try {
      Object.defineProperty(window, fn, {
        value: () => Promise.reject(blockedErr()),
        writable: false,
        configurable: false,
      });
    } catch (_) {}
  }
  try {
    Object.defineProperty(window, 'print', { value: () => {}, writable: false, configurable: false });
  } catch (_) {}
  try {
    if (navigator.storage && navigator.storage.getDirectory) {
      Object.defineProperty(navigator.storage, 'getDirectory', {
        value: () => Promise.reject(blockedErr()),
        writable: false,
        configurable: false,
      });
    }
  } catch (_) {}

  // 2. Block programmatic .click() and .showPicker() on <input type="file">
  try {
    const origClick = HTMLElement.prototype.click;
    HTMLElement.prototype.click = function (...args) {
      if (this && this.tagName === 'INPUT' && String(this.type || '').toLowerCase() === 'file') {
        return;
      }
      return origClick.apply(this, args);
    };
  } catch (_) {}
  try {
    if (HTMLInputElement.prototype.showPicker) {
      const origPicker = HTMLInputElement.prototype.showPicker;
      HTMLInputElement.prototype.showPicker = function (...args) {
        if (String(this.type || '').toLowerCase() === 'file') {
          throw blockedErr();
        }
        return origPicker.apply(this, args);
      };
    }
  } catch (_) {}

  // 3. Block user/AI clicks on <input type="file"> and labels pointing to file inputs (on window capture phase)
  window.addEventListener('click', (e) => {
    const t = e.target;
    if (!t || !t.closest) return;
    const inp = t.closest('input[type="file"]');
    if (inp) {
      e.preventDefault();
      e.stopImmediatePropagation();
      return;
    }
    const lbl = t.closest('label');
    if (lbl) {
      const ctrl = lbl.control || (lbl.htmlFor ? document.getElementById(lbl.htmlFor) : null);
      if (ctrl && ctrl.tagName === 'INPUT' && String(ctrl.type || '').toLowerCase() === 'file') {
        e.preventDefault();
        e.stopImmediatePropagation();
      }
    }
  }, true);

  // 4. Block file drag-and-drop
  for (const ev of ['dragover', 'drop']) {
    window.addEventListener(ev, (e) => {
      if (e.dataTransfer && e.dataTransfer.types && Array.from(e.dataTransfer.types).includes('Files')) {
        e.preventDefault();
        e.stopImmediatePropagation();
      }
    }, true);
  }

  // 5. Block file/save/print/downloads browser shortcuts (Ctrl+O / Ctrl+S / Ctrl+P / Ctrl+J)
  window.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && ['o', 's', 'p', 'j'].includes(String(e.key || '').toLowerCase())) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }, true);
})();
"""

_BLOCKED_PROTOCOLS = ("file:", "chrome:", "chrome-extension:", "edge:", "view-source:", "filesystem:")

# Default loudness: background music 2% (0.02), videos 20% (0.20)
DEFAULT_EPIDEMIC_VOLUME = 0.02
MAX_EPIDEMIC_VOLUME = 1.0
DEFAULT_VIDEO_VOLUME = 0.20
DUCKED_VIDEO_VOLUME = 0.20

_AUDIO_VOLUME_CAP_INIT_JS = """
(() => {
  const isEpidemic = () => location.hostname.toLowerCase().includes('epidemicsound.com');
  const tracked = (window.__aiTrackedMedia = window.__aiTrackedMedia || new Set());
  const getTarget = () => {
    if (typeof window.__aiTargetVol === 'number') return window.__aiTargetVol;
    return isEpidemic() ? 0.02 : 0.20;
  };
  const clampEl = (el) => {
    if (!el || typeof el.volume !== 'number') return;
    if (isEpidemic() && window.__aiEpidemicUiManaged) return;
    if (!isEpidemic() && el.muted) {
      try { el.muted = false; } catch (_) {}
    }
    const t = Math.max(0, Math.min(1, getTarget()));
    if (Math.abs(el.volume - t) > 0.008) {
      try { el.volume = t; } catch (_) {}
    }
  };
  try {
    const origPlay = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function(...args) {
      tracked.add(this);
      clampEl(this);
      return origPlay.apply(this, args);
    };
  } catch (_) {}
  window.__aiEnforceAudioVol = () => {
    document.querySelectorAll('video, audio').forEach((el) => { tracked.add(el); clampEl(el); });
    tracked.forEach(clampEl);
  };
  for (const ev of ['play', 'playing', 'loadedmetadata', 'volumechange']) {
    document.addEventListener(ev, (e) => {
      if (e.target && typeof e.target.volume === 'number') { tracked.add(e.target); clampEl(e.target); }
    }, true);
  }
  setInterval(window.__aiEnforceAudioVol, 600);
})();
"""


def _find_playwright_chromium_exe() -> str | None:
    """Find Playwright Chromium and expose it under a unique binary name (`ai_streamer_browser.exe`)
    so OBS Window Capture & Audio Capture NEVER confuse it with the user's personal Google Chrome (`chrome.exe`)."""
    local_app = os.environ.get("LOCALAPPDATA") or ""
    if not local_app:
        return None
    pw_root = Path(local_app) / "ms-playwright"
    if not pw_root.exists():
        return None
    candidates: list[Path] = []
    for folder in sorted(pw_root.glob("chromium-*"), reverse=True):
        for rel in ("chrome-win64/chrome.exe", "chrome-win/chrome.exe"):
            exe = folder / rel
            if exe.exists():
                candidates.append(exe)
    if not candidates:
        return None
    src_exe = candidates[0]
    alias_exe = src_exe.with_name("ai_streamer_browser.exe")
    try:
        need_link = (not alias_exe.exists()) or (os.stat(src_exe).st_ino != os.stat(alias_exe).st_ino)
        if need_link:
            if alias_exe.exists():
                alias_exe.unlink(missing_ok=True)
            os.link(src_exe, alias_exe)
        if alias_exe.exists():
            return str(alias_exe)
    except Exception as exc:
        log.warning("Could not create ai_streamer_browser.exe hardlink (%s), using chrome.exe", exc)
    return str(src_exe)


def _write_locked_preferences(profile_dir: Path, sandbox_empty_dir: Path) -> None:
    """Lock Chromium Preferences so file dialogs/downloads/FS APIs can never browse host folders."""
    sandbox_empty_dir.mkdir(parents=True, exist_ok=True)
    default_dir = profile_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = default_dir / "Preferences"
    prefs: dict[str, Any] = {}
    if prefs_path.exists():
        try:
            prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
        except Exception:
            prefs = {}

    empty_str = str(sandbox_empty_dir.resolve())
    prefs.setdefault("download", {})
    prefs["download"].update(
        {
            "prompt_for_download": False,
            "default_directory": empty_str,
            "directory_upgrade": True,
            "extensions_to_open": "",
        }
    )
    prefs["selectfile"] = {"last_directory": empty_str}
    prefs["savefile"] = {"default_directory": empty_str}
    prefs.setdefault("profile", {})
    prefs["profile"].setdefault("default_content_setting_values", {})
    prefs["profile"]["default_content_setting_values"].update(
        {
            "automatic_downloads": 2,
            "notifications": 2,
            "geolocation": 2,
            "media_stream_mic": 2,
            "media_stream_camera": 2,
            "file_system_write_guard": 2,
            "file_system_read_guard": 2,
        }
    )
    try:
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        log.warning("Could not write locked Chromium preferences: %s", exc)


def _ensure_start_page() -> str:
    """Create a clean dark landing page under pages/_start.html with distinctive window title for OBS."""
    start_file = settings.pages_dir / "_start.html"
    html = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <title>AI Streamer Browser</title>
  <style>
    html, body {
      margin: 0; width: 100%; height: 100%;
      background: #0c0d10; color: #5b6270;
      display: flex; align-items: center; justify-content: center;
      font-family: 'Bahnschrift', 'Segoe UI', sans-serif;
      user-select: none; overflow: hidden;
    }
    .box { text-align: center; letter-spacing: 2px; font-size: 16px; text-transform: uppercase; }
  </style>
</head>
<body>
  <div class="box">AI Streamer · Ready</div>
</body>
</html>"""
    try:
        start_file.write_text(html, encoding="utf-8")
    except Exception:
        pass
    return f"http://127.0.0.1:{settings.port}/pages/_start.html"

_DOM_EXTRACTOR_JS = """
() => {
  const selectors = 'a[href], button, input, textarea, select, [role="button"], [role="link"], video';
  const nodes = Array.from(document.querySelectorAll(selectors));
  const items = [];
  let idx = 1;
  for (const el of nodes) {
    const rect = el.getBoundingClientRect();
    if (rect.width < 8 || rect.height < 8) continue;
    if (rect.bottom < 0 || rect.top > window.innerHeight * 1.4) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') continue;
    const tag = el.tagName.toLowerCase();
    const text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder') || el.value || '')
      .replace(/\\s+/g, ' ').trim().slice(0, 75);
    if (!text && tag !== 'video' && tag !== 'input' && tag !== 'textarea') continue;
    el.setAttribute('data-ai-id', String(idx));
    items.push({
      id: idx,
      tag,
      text: text || (tag === 'video' ? '[VIDEO PLAYER]' : '[INPUT]'),
      x: Math.round(rect.left + rect.width / 2),
      y: Math.round(rect.top + rect.height / 2),
      href: tag === 'a' ? (el.href || '').slice(0, 130) : ''
    });
    idx++;
    if (items.length >= 35) break;
  }
  const vid = document.querySelector('video');
  const bodyText = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 650);
  return {
    title: document.title || '',
    url: location.href,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    has_video: !!vid,
    video_paused: vid ? vid.paused : null,
    video_time: vid ? Math.round(vid.currentTime || 0) : null,
    video_duration: vid && Number.isFinite(vid.duration) ? Math.round(vid.duration) : null,
    visible_text: bodyText,
    elements: items
  };
}
"""

_YOUTUBE_SCRAPE_VIDEOS_JS = """
(limit) => {
  const maxItems = Math.max(1, Math.min(12, Number(limit) || 10));
  const seen = new Set();
  const out = [];
  const cards = Array.from(document.querySelectorAll(
    'ytd-video-renderer, ytd-rich-item-renderer, ytd-compact-video-renderer, ytm-shorts-lockup-view-model, ytd-reel-item-renderer'
  ));
  for (const card of cards) {
    const link = card.querySelector('a#video-title, a#video-title-link, a[href*="/watch?v="], a[href*="/shorts/"]');
    if (!link) continue;
    const rawHref = link.href || '';
    if (!rawHref || (!rawHref.includes('/watch?v=') && !rawHref.includes('/shorts/'))) continue;
    // Strip tracking params, keep clean watch/shorts URL
    let cleanUrl = rawHref;
    try {
      const u = new URL(rawHref);
      if (u.pathname === '/watch' && u.searchParams.get('v')) {
        cleanUrl = `https://www.youtube.com/watch?v=${u.searchParams.get('v')}`;
      } else if (u.pathname.startsWith('/shorts/')) {
        cleanUrl = `https://www.youtube.com${u.pathname}`;
      }
    } catch (_) {}
    if (seen.has(cleanUrl)) continue;
    const titleEl = card.querySelector('#video-title, h3, span#video-title');
    const title = ((titleEl && (titleEl.innerText || titleEl.getAttribute('title'))) || link.getAttribute('title') || link.innerText || '')
      .replace(/\\s+/g, ' ').trim().slice(0, 110);
    if (!title) continue;
    const chEl = card.querySelector('#channel-name a, ytd-channel-name a, #text.ytd-channel-name, .ytd-channel-name');
    const channel = (chEl ? (chEl.innerText || '') : '').replace(/\\s+/g, ' ').trim().slice(0, 50);
    const durEl = card.querySelector('span.ytd-thumbnail-overlay-time-status-renderer, badge-shape .badge-shape-wiz__text, #time-status');
    const duration = (durEl ? (durEl.innerText || '') : '').replace(/\\s+/g, ' ').trim().slice(0, 16);
    seen.add(cleanUrl);
    out.push({
      index: out.length + 1,
      title,
      channel,
      duration,
      url: cleanUrl,
    });
    if (out.length >= maxItems) break;
  }
  return out;
}
"""

_EPIDEMIC_DISMISS_COOKIES_JS = """
() => {
  const btns = Array.from(document.querySelectorAll('button, a'));
  for (const b of btns) {
    const t = (b.innerText || b.getAttribute('aria-label') || '').toLowerCase().trim();
    if (
      t === 'accept all cookies' ||
      t === 'accept all' ||
      t === 'accept cookies' ||
      t === 'allow all' ||
      t === 'принять все' ||
      b.id === 'onetrust-accept-btn-handler'
    ) {
      b.click();
      return true;
    }
  }
  return false;
}
"""

_EPIDEMIC_SCRAPE_TRACKS_JS = """
() => {
  const playBtns = Array.from(document.querySelectorAll(
    'button[aria-label*="Play" i], button[data-testid*="play" i], button[title*="Play" i]'
  )).filter((btn) => {
    const rect = btn.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return false;
    const label = (btn.getAttribute('aria-label') || '').toLowerCase();
    // Skip global bottom player bar play/pause button if it sits at very bottom
    if (rect.top > window.innerHeight - 90 && (label.includes('player') || rect.left < 180)) return false;
    return true;
  });

  const tracks = [];
  let idx = 0;
  for (const btn of playBtns) {
    // Walk up to find the track row container
    let row = btn.closest('[data-testid*="track" i], [role="row"], li, article');
    if (!row) {
      row = btn.parentElement;
      for (let i = 0; i < 4 && row && row.parentElement; i++) {
        if ((row.innerText || '').trim().length > 8) break;
        row = row.parentElement;
      }
    }
    const rawLines = ((row ? row.innerText : '') || '')
      .split('\\n')
      .map((s) => s.trim())
      .filter((s) => s && s.length <= 80 && !/^play$/i.test(s));
    const title = rawLines[0] || btn.getAttribute('aria-label') || `Track ${idx + 1}`;
    const artist = rawLines[1] || '';
    const extra = rawLines.slice(2, 5).join(' · ');
    btn.setAttribute('data-ep-idx', String(idx));
    tracks.push({
      index: idx,
      title: title.slice(0, 80),
      artist: artist.slice(0, 60),
      info: extra.slice(0, 90),
    });
    idx++;
    if (tracks.length >= 8) break;
  }
  const needsLogin = /log in|sign in|start free trial/i.test((document.body ? document.body.innerText : '').slice(0, 500));
  return {
    url: location.href,
    count: tracks.length,
    tracks,
    needs_login_hint: needsLogin,
  };
}
"""


class BrowserAgent:
    """Safe, sandboxed Playwright browser agent for the AI streamer."""

    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._epidemic_page = None
        self._lock = asyncio.Lock()
        self.connected_mode: str = "disconnected"
        self.login_mode: bool = False
        self.last_blocked_url: str = ""
        self.last_screenshot_path: str = ""
        self.epidemic_state: dict[str, Any] = {
            "playing": False,
            "query": "",
            "track_index": 0,
            "title": "",
            "artist": "",
            "requested_by": "",
            "volume": DEFAULT_EPIDEMIC_VOLUME,
            "ducked": False,
            "video_ducked": False,
            "url": "",
            "results": [],
        }

    @property
    def local_pages_origins(self) -> set[str]:
        return {
            f"http://127.0.0.1:{settings.port}",
            f"http://localhost:{settings.port}",
            f"http://10.0.2.2:{settings.port}",
            settings.pages_base_url.lower().rstrip("/"),
        }

    def _is_epidemic_page(self, page: Any) -> bool:
        if page is None:
            return False
        if page == self._epidemic_page:
            return True
        try:
            return "epidemicsound.com" in (page.url or "").lower()
        except Exception:
            return False

    async def _lock_page_file_dialogs(self, page: Any) -> None:
        """Disable native OS Open/Save file dialogs via CDP and guard against file:// navigation on every tab."""
        try:
            cdp = await self._context.new_cdp_session(page)
            await cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        except Exception as exc:
            log.debug("CDP file chooser intercept note: %s", exc)

        def _on_filechooser(fc: Any) -> None:
            log.warning("BLOCKED OS file chooser dialog attempt on %s", getattr(page, "url", "?"))
            # Intentionally do NOT pick any host file; keep dialog suppressed

        def _on_navigated(frame: Any) -> None:
            try:
                if frame != page.main_frame:
                    return
                u = (frame.url or "").lower()
                if any(u.startswith(proto) for proto in _BLOCKED_PROTOCOLS):
                    log.warning("BLOCKED local/internal protocol navigation: %s", frame.url)
                    asyncio.create_task(page.goto(_ensure_start_page(), wait_until="domcontentloaded"))
            except Exception:
                pass

        try:
            page.on("filechooser", _on_filechooser)
            page.on("framenavigated", _on_navigated)
        except Exception:
            pass

    async def start(self) -> dict[str, Any]:
        """Launch isolated local Playwright Chromium with strict file-system & dialog lockdown (no VM needed)."""
        async with self._lock:
            if self._context is not None:
                try:
                    live_pages = [p for p in self._context.pages if not p.is_closed()]
                except Exception:
                    live_pages = []
                if live_pages or self.connected_mode != "disconnected":
                    try:
                        if self._page is None or self._page.is_closed():
                            regular = [p for p in live_pages if not self._is_epidemic_page(p)]
                            self._page = regular[0] if regular else await self._context.new_page()
                            await self._lock_page_file_dialogs(self._page)
                            if (self._page.url or "") in ("", "about:blank", "chrome://newtab/"):
                                try:
                                    await self._page.goto(_ensure_start_page(), wait_until="domcontentloaded", timeout=5000)
                                except Exception:
                                    pass
                        return {"ok": True, "mode": self.connected_mode}
                    except Exception as exc:
                        log.warning("Existing browser context unreachable, relaunching cleanly: %s", exc)
                        self._context = None
                        self._page = None
                        self._epidemic_page = None
                        self.connected_mode = "disconnected"

            from playwright.async_api import async_playwright

            if self._pw is None:
                self._pw = await async_playwright().start()

            if settings.browser_cdp_url:
                log.info("Connecting to external Chromium via CDP: %s", settings.browser_cdp_url)
                self._browser = await self._pw.chromium.connect_over_cdp(settings.browser_cdp_url)
                contexts = self._browser.contexts
                self._context = contexts[0] if contexts else await self._browser.new_context(no_viewport=True)
                self.connected_mode = f"cdp ({settings.browser_cdp_url})"
            else:
                profile_dir = settings.state_dir / "browser_profile"
                sandbox_empty_dir = settings.state_dir / "sandbox_empty"
                profile_dir.mkdir(parents=True, exist_ok=True)
                _write_locked_preferences(profile_dir, sandbox_empty_dir)

                exe_path = _find_playwright_chromium_exe()
                log.info(
                    "Launching isolated file-locked Playwright Chromium (exe=%s, profile=%s)",
                    exe_path or "default",
                    profile_dir,
                )
                # Use DPI-aware DIP window size so 1920x1080 physical fits cleanly on 150%/125% Windows scaling
                dip_w, dip_h = 1280, 720
                if os.name == "nt":
                    try:
                        import ctypes

                        hdc = ctypes.windll.user32.GetDC(0)
                        dpi_x = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
                        ctypes.windll.user32.ReleaseDC(0, hdc)
                        scale = max(1.0, float(dpi_x or 96) / 96.0)
                        dip_w = int(round(1920 / scale))
                        dip_h = int(round(1080 / scale))
                    except Exception:
                        pass

                launch_kwargs: dict[str, Any] = {
                    "user_data_dir": str(profile_dir),
                    "headless": settings.browser_headless,
                    "no_viewport": True,
                    "accept_downloads": False,
                    "timeout": 25000,
                    "ignore_default_args": ["--enable-automation"],
                    "args": [
                        "--disable-blink-features=AutomationControlled",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-sync",
                        "--disable-extensions",
                        "--disable-file-system",
                        "--disable-features=FileSystemAccessAPI,NativeFileSystemAPI,DownloadBubble,DownloadBubbleV2",
                        "--autoplay-policy=no-user-gesture-required",
                        "--window-position=24,16",
                        f"--window-size={dip_w},{dip_h}",
                    ],
                }
                if exe_path:
                    launch_kwargs["executable_path"] = exe_path

                self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)
                self.connected_mode = "local_playwright_sandboxed"

            # Install multi-layer file-dialog lockdown + audio volume cap (-25dB music / -12dB video) + navigation guard
            await self._context.add_init_script(_FILE_LOCKDOWN_INIT_JS)
            await self._context.add_init_script(_AUDIO_VOLUME_CAP_INIT_JS)
            self._context.on("page", lambda p: asyncio.create_task(self._lock_page_file_dialogs(p)))
            await self._install_navigation_guard()

            pages = [p for p in self._context.pages if not p.is_closed()]
            for p in pages:
                await self._lock_page_file_dialogs(p)

            main_candidates = [p for p in pages if not self._is_epidemic_page(p)]
            ep_candidates = [p for p in pages if self._is_epidemic_page(p)]
            if ep_candidates:
                self._epidemic_page = ep_candidates[0]
            self._page = main_candidates[0] if main_candidates else await self._context.new_page()
            await self._lock_page_file_dialogs(self._page)

            # Open clean dark landing page so OBS captures exact 16:9 Chromium window cleanly
            if (self._page.url or "") in ("", "about:blank", "chrome://newtab/"):
                try:
                    await self._page.goto(_ensure_start_page(), wait_until="domcontentloaded", timeout=5000)
                except Exception:
                    pass
            await self._page.bring_to_front()
            return {"ok": True, "mode": self.connected_mode}

    async def _install_navigation_guard(self) -> None:
        if not self._context:
            return

        # Skip intercepting heavy video/CDN subresource hosts in Python so YouTube/TikTok playback never stalls or crashes Chromium!
        _SAFE_CDN_SKIP_RE = re.compile(
            r"^https?://[^/]*(?:googlevideo\.com|ytimg\.com|ggpht\.com|gstatic\.com|googleapis\.com|"
            r"youtube\.com/api/|youtube\.com/youtubei/|youtube\.com/s/|tiktokcdn\.com|cdninstagram\.com|fbcdn\.net)/",
            re.IGNORECASE,
        )
        _last_logged: dict[str, float] = {}

        async def _route_guard(route):
            try:
                req = route.request
                # Fast-path non-document requests (video chunks, images, XHR, scripts) immediately
                if req.resource_type != "document" or not req.is_navigation_request():
                    await route.continue_()
                    return
                try:
                    is_main = req.frame == req.frame.page.main_frame
                except Exception:
                    await route.continue_()
                    return
                if is_main:
                    url = req.url
                    # During manual Epidemic Sound / Google login (stream paused), allow OAuth redirects cleanly
                    if self.login_mode:
                        if not any((url or "").lower().startswith(p) for p in _BLOCKED_PROTOCOLS):
                            await route.continue_()
                            return
                    if not is_allowed_document_url(url, self.local_pages_origins):
                        self.last_blocked_url = url
                        now = time.monotonic()
                        if now - _last_logged.get(url, 0.0) >= 10.0:
                            _last_logged[url] = now
                            log.warning("BLOCKED navigation outside whitelist: %s", url)
                        await route.abort("blockedbyclient")
                        return
                await route.continue_()
            except Exception:
                try:
                    await route.continue_()
                except Exception:
                    pass

        await self._context.route(lambda u: not _SAFE_CDN_SKIP_RE.match(u or ""), _route_guard)

    async def _ensure_page(self):
        if self._context is not None and (self._page is None or self._page.is_closed()):
            try:
                live = [p for p in self._context.pages if not p.is_closed()]
                regular = [p for p in live if not self._is_epidemic_page(p)]
                self._page = regular[0] if regular else await self._context.new_page()
                await self._lock_page_file_dialogs(self._page)
                return self._page
            except Exception:
                pass
        if self._page is None or self._page.is_closed():
            await self.start()
        return self._page

    async def _trim_tabs(self) -> None:
        if not self._context:
            return
        pages = [p for p in self._context.pages if not p.is_closed()]
        # Never close the active page or the dedicated Epidemic Sound background tab
        non_protected = [p for p in pages if p != self._page and not self._is_epidemic_page(p)]
        max_regular = max(2, settings.browser_max_tabs - 1)
        while len(non_protected) > max_regular:
            oldest = non_protected.pop(0)
            try:
                await oldest.close()
            except Exception:
                pass

    async def stop(self) -> None:
        async with self._lock:
            try:
                if self._context and self.connected_mode.startswith("local_"):
                    await self._context.close()
                elif self._browser:
                    await self._browser.close()
            except Exception as exc:
                log.warning("Browser close warning: %s", exc)
            finally:
                if self._pw:
                    await self._pw.stop()
                self._pw = None
                self._browser = None
                self._context = None
                self._page = None
                self._epidemic_page = None
                self.connected_mode = "disconnected"
                self.epidemic_state["playing"] = False

    # --- URL Inspection & Safe Navigation ---
    async def check_url(self, url: str) -> dict[str, Any]:
        """Inspect a URL without opening it in the browser (whitelist + yt-dlp copyright/18+ metadata)."""
        check = validate_donation_url(url)
        if not check.allowed:
            return {"ok": True, "allowed": False, "url": url, "reason": check.reason}
        insp = await inspect_media_url(check.url)
        return {
            "ok": True,
            "allowed": True,
            "platform": check.platform,
            "url": check.url,
            "inspection": insp.to_dict(),
        }

    async def open_donation_url(self, url: str, *, allow_copyright_risk: bool = False) -> dict[str, Any]:
        """Validate whitelist, inspect copyright via yt-dlp, and open in isolated browser."""
        check = validate_donation_url(url)
        if not check.allowed:
            return {"ok": False, "blocked": True, "reason": check.reason, "url": url}

        inspection = await inspect_media_url(check.url)
        if inspection.unsafe_content:
            return {
                "ok": False,
                "blocked": True,
                "unsafe_content": True,
                "reason": "Заблокировано ДО открытия анти-бан фильтром: " + "; ".join(inspection.risk_reasons),
                "inspection": inspection.to_dict(),
            }
        if inspection.age_restricted:
            return {
                "ok": False,
                "blocked": True,
                "reason": "Видео имеет возрастное ограничение 18+",
                "inspection": inspection.to_dict(),
            }
        if inspection.copyright_risk and not allow_copyright_risk:
            return {
                "ok": False,
                "blocked": True,
                "copyright_risk": True,
                "reason": "Высокий риск копирайта/Content ID: " + "; ".join(inspection.risk_reasons),
                "inspection": inspection.to_dict(),
            }

        page = await self._ensure_page()
        try:
            await page.goto(check.url, wait_until="domcontentloaded", timeout=15000)
            await self._trim_tabs()
            await asyncio.sleep(0.9)
            await page.evaluate(
                """() => {
                    const v = document.querySelector('video');
                    if (v) { v.muted = false; v.play().catch(() => {}); }
                }"""
            )
            return {
                "ok": True,
                "platform": check.platform,
                "url": page.url,
                "title": inspection.title or await page.title(),
                "inspection": inspection.to_dict(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240], "url": check.url}

    async def open_url(self, url: str) -> dict[str, Any]:
        """Navigate the main streamer tab to an allowed URL (YouTube, TikTok, Instagram, /pages/)."""
        raw = (url or "").strip()
        if not raw:
            return {"ok": False, "error": "Пустой URL"}
        if not is_allowed_document_url(raw, self.local_pages_origins):
            return {
                "ok": False,
                "blocked": True,
                "reason": "URL заблокирован политикой безопасности (вне расширенного белого списка стримерских сайтов)",
                "url": raw,
            }
        # For video platforms, still run safety & copyright metadata check
        don_check = validate_donation_url(raw)
        if don_check.allowed:
            return await self.open_donation_url(raw)
        page = await self._ensure_page()
        try:
            await page.goto(raw, wait_until="domcontentloaded", timeout=15000)
            await asyncio.sleep(0.6)
            return {"ok": True, "url": page.url, "title": await page.title()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240], "url": raw}

    async def youtube_search(self, query: str, wait_timeout_sec: float = 10.0) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"ok": False, "error": "Пустой поисковый запрос"}
        if is_music_search_query(q):
            return {
                "ok": False,
                "blocked": True,
                "reason": "Поиск музыки на YouTube полностью запрещён! Искать и включать музыку можно ТОЛЬКО через search_epidemic_music / play_epidemic_music (Epidemic Sound).",
            }
        url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
        page = await self._ensure_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            timeout_ms = max(2000, min(30000, int(wait_timeout_sec * 1000)))
            try:
                await page.wait_for_selector(
                    'ytd-video-renderer a#video-title, ytm-shorts-lockup-view-model a[href*="/shorts/"]',
                    timeout=timeout_ms,
                )
                await asyncio.sleep(0.35)
            except Exception:
                pass
            videos = await page.evaluate(_YOUTUBE_SCRAPE_VIDEOS_JS, 10)
            if not isinstance(videos, list):
                videos = []
            return {
                "ok": True,
                "url": page.url,
                "query": q,
                "results_loaded": len(videos) > 0,
                "videos": videos,
                "note": (
                    f"Найдено {len(videos)} видео — выбери подходящее и открой по его url через open_url (или safe_preview_url)."
                    if videos
                    else f"Видео-карточки не подгрузились за {int(wait_timeout_sec)}с (возможно, пустая выдача или лаг YouTube — попробуй другой запрос)."
                ),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240]}

    # --- Vision Screenshot Capture ---
    async def capture_screenshot(self, label: str = "screen") -> dict[str, Any]:
        """Capture current main browser page to state/vision/<ts>_<label>.jpg for Vision inspection."""
        if self._page is None or self._page.is_closed():
            return {"ok": False, "error": "Браузер не подключён — нечего скриншотить"}
        vision_dir = settings.state_dir / "vision"
        vision_dir.mkdir(parents=True, exist_ok=True)
        # Keep disk tidy: retain last 20 screenshots
        existing = sorted(vision_dir.glob("*.jpg"), key=lambda p: p.stat().st_mtime)
        for old in existing[:-20]:
            try:
                old.unlink()
            except OSError:
                pass
        safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label or "screen")[:24]
        out_path = vision_dir / f"{int(time.time() * 1000)}_{safe_label}.jpg"
        try:
            await self._page.screenshot(path=str(out_path), type="jpeg", quality=82, full_page=False)
            self.last_screenshot_path = str(out_path)
            return {
                "ok": True,
                "path": str(out_path),
                "url": self._page.url,
                "title": await self._page.title(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:220]}

    # --- Epidemic Sound Browser-Use Music Engine ---
    async def _get_epidemic_page(self):
        await self._ensure_page()
        if not self._context:
            return None
        if self._epidemic_page is not None and not self._epidemic_page.is_closed():
            return self._epidemic_page
        for p in self._context.pages:
            if not p.is_closed() and "epidemicsound.com" in (p.url or "").lower():
                self._epidemic_page = p
                return p
        self._epidemic_page = await self._context.new_page()
        return self._epidemic_page

    async def _apply_epidemic_volume(self) -> None:
        if self._epidemic_page is None or self._epidemic_page.is_closed():
            return
        base_vol = max(0.0, min(MAX_EPIDEMIC_VOLUME, float(self.epidemic_state.get("volume", DEFAULT_EPIDEMIC_VOLUME))))
        eff_vol = base_vol
        ui_pct = max(0.0, min(1.0, base_vol))
        try:
            slider_box = await self._epidemic_page.evaluate(
                """(pct) => {
                    // 1. Try native <input type="range"> volume slider in Epidemic Sound bottom player
                    const ranges = Array.from(document.querySelectorAll('input[type="range"]'));
                    const volInput = ranges.find((el) => {
                        const meta = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('data-testid') || '') + ' ' + (el.name || '')).toLowerCase();
                        return meta.includes('vol') || meta.includes('громк') || meta.includes('sound') || meta.includes('audio');
                    });
                    if (volInput) {
                        const min = parseFloat(volInput.min || '0');
                        const max = parseFloat(volInput.max || '100');
                        const target = min + (max - min) * pct;
                        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                        if (setter) setter.call(volInput, String(target));
                        else volInput.value = String(target);
                        volInput.dispatchEvent(new Event('input', { bubbles: true }));
                        volInput.dispatchEvent(new Event('change', { bubbles: true }));
                        window.__aiEpidemicUiManaged = true;
                        return { mode: 'input', ok: true };
                    }
                    // 2. Try ARIA [role="slider"] volume control (returns bounding rect for Playwright click)
                    const sliders = Array.from(document.querySelectorAll('[role="slider"]'));
                    const volSlider = sliders.find((el) => {
                        const meta = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('data-testid') || '')).toLowerCase();
                        return meta.includes('vol') || meta.includes('громк') || meta.includes('sound') || meta.includes('audio');
                    });
                    if (volSlider) {
                        const r = volSlider.getBoundingClientRect();
                        if (r.width >= 20 && r.height >= 4) {
                            return { mode: 'aria_click', x: r.left + r.width * pct, y: r.top + r.height / 2 };
                        }
                    }
                    return { mode: 'fallback' };
                }""",
                ui_pct,
            )
            if isinstance(slider_box, dict) and slider_box.get("mode") == "input" and slider_box.get("ok"):
                return
            if isinstance(slider_box, dict) and slider_box.get("mode") == "aria_click":
                try:
                    await self._epidemic_page.mouse.click(float(slider_box["x"]), float(slider_box["y"]))
                    await self._epidemic_page.evaluate("() => { window.__aiEpidemicUiManaged = true; }")
                    return
                except Exception:
                    pass

            # 3. Single-layer fallback (only if native UI slider wasn't found): control detached/DOM HTMLMediaElements directly
            await self._epidemic_page.evaluate(
                """(v) => {
                    window.__aiEpidemicUiManaged = false;
                    window.__aiTargetVol = v;
                    if (window.__aiEnforceAudioVol) window.__aiEnforceAudioVol();
                    document.querySelectorAll('audio, video').forEach((el) => { el.volume = v; el.muted = false; });
                }""",
                eff_vol,
            )
        except Exception:
            pass

    async def open_epidemic_login(self) -> dict[str, Any]:
        """Temporarily allow OAuth redirects and open Epidemic Sound login in the browser so user can sign in with Google."""
        page = await self._ensure_page()
        self.login_mode = True
        try:
            await page.goto("https://www.epidemicsound.com/login/", wait_until="domcontentloaded", timeout=20000)
            await page.bring_to_front()
            return {"ok": True, "login_mode": True, "url": page.url}
        except Exception as exc:
            return {"ok": False, "login_mode": True, "error": str(exc)[:220]}

    async def finish_login_mode(self) -> dict[str, Any]:
        """Re-enable strict domain whitelist after user finished logging into Epidemic Sound."""
        self.login_mode = False
        if self._page and not self._page.is_closed():
            try:
                await self._page.goto(_ensure_start_page(), wait_until="domcontentloaded", timeout=6000)
            except Exception:
                pass
        return {"ok": True, "login_mode": False}

    async def search_epidemic_sound(self, query: str = "lofi") -> dict[str, Any]:
        """Search Epidemic Sound in the dedicated background tab and return a structured list of tracks."""
        q = (query or "lofi").strip()
        ep_page = await self._get_epidemic_page()
        if ep_page is None:
            return {"ok": False, "error": "Браузер не подключён"}

        url = f"https://www.epidemicsound.com/music/search/?term={quote_plus(q)}"
        try:
            await ep_page.goto(url, wait_until="domcontentloaded", timeout=18000)
            try:
                await ep_page.wait_for_selector(
                    'button[aria-label*="Play" i], button[data-testid*="play" i]',
                    timeout=7500,
                )
            except Exception:
                await asyncio.sleep(2.0)

            await ep_page.evaluate(_EPIDEMIC_DISMISS_COOKIES_JS)
            await asyncio.sleep(0.3)
            scraped = await ep_page.evaluate(_EPIDEMIC_SCRAPE_TRACKS_JS)

            self.epidemic_state["query"] = q
            self.epidemic_state["url"] = ep_page.url
            self.epidemic_state["results"] = scraped.get("tracks") or []

            # Return focus to main stream tab so viewers never lose the stream screen
            if self._page and not self._page.is_closed():
                await self._page.bring_to_front()

            return {
                "ok": True,
                "source": "epidemicsound",
                "query": q,
                "url": ep_page.url,
                "tracks": self.epidemic_state["results"],
                "needs_login_hint": bool(scraped.get("needs_login_hint")),
            }
        except Exception as exc:
            return {"ok": False, "source": "epidemicsound", "error": str(exc)[:220]}

    async def play_epidemic_sound(
        self,
        mood_or_query: str | None = None,
        *,
        track_index: int = 0,
        volume: float | None = None,
        requested_by: str = "",
    ) -> dict[str, Any]:
        """Search (if query provided) and play a specific track from Epidemic Sound via browser-use."""
        if volume is not None:
            self.epidemic_state["volume"] = max(0.015, min(MAX_EPIDEMIC_VOLUME, float(volume)))

        q = (mood_or_query or "").strip()
        if q or not self.epidemic_state.get("results"):
            search_res = await self.search_epidemic_sound(q or "lofi chill")
            if not search_res.get("ok"):
                return search_res

        ep_page = await self._get_epidemic_page()
        if ep_page is None:
            return {"ok": False, "error": "Вкладка Epidemic Sound недоступна"}

        tracks = self.epidemic_state.get("results") or []
        idx = max(0, min(int(track_index), max(0, len(tracks) - 1)))

        try:
            await ep_page.evaluate(_EPIDEMIC_DISMISS_COOKIES_JS)
            clicked = await ep_page.evaluate(
                """(targetIdx) => {
                    let btn = document.querySelector(`button[data-ep-idx="${targetIdx}"]`);
                    if (!btn) {
                        const all = Array.from(document.querySelectorAll('button[aria-label*="Play" i], button[data-testid*="play" i]'));
                        btn = all[targetIdx] || all[0];
                    }
                    if (!btn) return false;
                    btn.scrollIntoView({ block: 'center' });
                    btn.click();
                    return true;
                }""",
                idx,
            )
            await asyncio.sleep(0.8)
            await self._apply_epidemic_volume()

            chosen = tracks[idx] if idx < len(tracks) else {"title": q or "Epidemic Sound", "artist": ""}
            self.epidemic_state.update(
                {
                    "playing": bool(clicked),
                    "track_index": idx,
                    "title": chosen.get("title") or (q or "Epidemic Sound"),
                    "artist": chosen.get("artist") or "",
                    "requested_by": (requested_by or "").strip(),
                    "url": ep_page.url,
                }
            )

            if self._page and not self._page.is_closed():
                await self._page.bring_to_front()

            return {
                "ok": bool(clicked),
                "source": "epidemicsound",
                "query": self.epidemic_state["query"],
                "track_index": idx,
                "title": self.epidemic_state["title"],
                "artist": self.epidemic_state["artist"],
                "requested_by": self.epidemic_state["requested_by"],
                "volume": self.epidemic_state["volume"],
                "url": ep_page.url,
                "auto_played": bool(clicked),
                "reason": "" if clicked else "Кнопка Play на Epidemic Sound не найдена (проверь вход в аккаунт в браузере VM)",
            }
        except Exception as exc:
            return {"ok": False, "source": "epidemicsound", "error": str(exc)[:220]}

    async def control_epidemic_sound(self, action: str = "pause", volume: float | None = None) -> dict[str, Any]:
        """Control Epidemic Sound playback: pause, resume, next, volume."""
        act = (action or "pause").strip().lower()
        if act == "volume" and volume is not None:
            self.epidemic_state["volume"] = max(0.015, min(MAX_EPIDEMIC_VOLUME, float(volume)))
            await self._apply_epidemic_volume()
            return {"ok": True, "action": "volume", "volume": self.epidemic_state["volume"]}
        if act == "next":
            tracks = self.epidemic_state.get("results") or []
            next_idx = (int(self.epidemic_state.get("track_index", 0)) + 1) % max(1, len(tracks))
            return await self.play_epidemic_sound(None, track_index=next_idx)
        if act == "pause" or act == "stop":
            return await self.stop_epidemic_sound()
        if act == "resume" or act == "play":
            ep_page = self._epidemic_page
            if ep_page is None or ep_page.is_closed():
                return await self.play_epidemic_sound(self.epidemic_state.get("query") or "lofi")
            try:
                await ep_page.evaluate(
                    """() => {
                        const audios = Array.from(document.querySelectorAll('audio, video'));
                        let resumed = false;
                        audios.forEach((el) => { if (el.src) { el.play().catch(() => {}); resumed = true; } });
                        if (!resumed) {
                            const btn = document.querySelector('button[aria-label*="Play" i]');
                            if (btn) btn.click();
                        }
                    }"""
                )
                self.epidemic_state["playing"] = True
                await self._apply_epidemic_volume()
                return {"ok": True, "action": "resume", "title": self.epidemic_state.get("title", "")}
            except Exception as exc:
                return {"ok": False, "error": str(exc)[:180]}
        return {"ok": False, "error": f"Unknown music action: {action}"}

    async def stop_epidemic_sound(self) -> dict[str, Any]:
        self.epidemic_state["playing"] = False
        if not self._context:
            return {"ok": True}
        for p in self._context.pages:
            if not p.is_closed() and self._is_epidemic_page(p):
                try:
                    await p.evaluate(
                        """() => {
                            const btn = document.querySelector('button[aria-label*="Pause" i]');
                            if (btn) btn.click();
                            document.querySelectorAll('audio, video').forEach(el => el.pause());
                        }"""
                    )
                except Exception:
                    pass
        return {"ok": True, "playing": False}

    def get_epidemic_status(self) -> dict[str, Any]:
        return {
            "playing": bool(self.epidemic_state.get("playing")),
            "query": self.epidemic_state.get("query", ""),
            "title": self.epidemic_state.get("title", ""),
            "artist": self.epidemic_state.get("artist", ""),
            "requested_by": self.epidemic_state.get("requested_by", ""),
            "volume": self.epidemic_state.get("volume", DEFAULT_EPIDEMIC_VOLUME),
            "results_count": len(self.epidemic_state.get("results") or []),
            "url": self.epidemic_state.get("url", ""),
        }

    # --- Custom AI HTML Pages ---
    def list_custom_pages(self) -> list[dict[str, str]]:
        pages: list[dict[str, str]] = []
        if settings.pages_dir.exists():
            for p in sorted(settings.pages_dir.glob("*.html"), key=lambda x: x.stat().st_mtime, reverse=True)[:15]:
                pages.append({"file": p.name, "url": f"{settings.pages_base_url}/pages/{p.name}"})
        return pages

    async def open_custom_page(self, title: str, html_body: str) -> dict[str, Any]:
        """Save AI-generated interactive HTML/CSS/JS into isolated pages/ directory with strict CSP and open in browser."""
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (title or "page").strip().lower()).strip("_") or "page"
        filename = f"{slug[:40]}.html"
        file_path = settings.pages_dir / filename

        # Strict CSP: allows full inline CSS/JS/Canvas/SVG/data images while blocking external network exfiltration
        csp = (
            "default-src 'none'; "
            "style-src 'unsafe-inline'; "
            "script-src 'unsafe-inline'; "
            "img-src data: blob:; "
            "font-src data:; "
            "media-src data: blob:; "
            "connect-src 'none'; "
            "frame-src 'none';"
        )
        raw = (html_body or "").strip()
        if "<html" in raw.lower():
            if "<head>" in raw.lower():
                wrapped = re.sub(
                    r"(?i)<head>",
                    f'<head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{csp}">',
                    raw,
                    count=1,
                )
            else:
                wrapped = f'<meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{csp}">\n' + raw
        else:
            wrapped = f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="{csp}">
  <title>{title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font-family: 'Segoe UI', system-ui, sans-serif; background:#0b0e17; color:#f3f4f6; min-height:100vh; padding:28px; }}
  </style>
</head>
<body>
{raw}
</body>
</html>"""

        file_path.write_text(wrapped, encoding="utf-8")
        page_url = f"{settings.pages_base_url}/pages/{filename}"

        try:
            page = await self._ensure_page()
            await page.goto(page_url, wait_until="domcontentloaded", timeout=10000)
            return {"ok": True, "url": page_url, "file": filename}
        except Exception as exc:
            return {"ok": True, "url": page_url, "file": filename, "browser_note": str(exc)[:180]}

    # --- Interactive Browser Hands ---
    async def scroll(self, direction: str = "down", amount: int = 650) -> dict[str, Any]:
        page = await self._ensure_page()
        dy = abs(int(amount)) if direction != "up" else -abs(int(amount))
        await page.mouse.wheel(0, dy)
        await asyncio.sleep(0.3)
        return {"ok": True, "scrolled": dy}

    async def click_element(self, element_id: int) -> dict[str, Any]:
        page = await self._ensure_page()
        loc = page.locator(f'[data-ai-id="{int(element_id)}"]').first
        if await loc.count() == 0:
            return {"ok": False, "error": f"Элемент #{element_id} не найден на странице"}
        try:
            await loc.click(timeout=5000)
            await asyncio.sleep(0.5)
            return {"ok": True, "clicked": element_id, "url": page.url}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    async def click_coords(self, x: int, y: int) -> dict[str, Any]:
        page = await self._ensure_page()
        try:
            await page.mouse.click(float(x), float(y))
            await asyncio.sleep(0.4)
            return {"ok": True, "clicked_coords": [int(x), int(y)], "url": page.url}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    async def click_text(self, text: str) -> dict[str, Any]:
        page = await self._ensure_page()
        q = (text or "").strip()
        if not q:
            return {"ok": False, "error": "Пустой текст для клика"}
        try:
            loc = page.get_by_text(q, exact=False).first
            await loc.click(timeout=5000)
            await asyncio.sleep(0.5)
            return {"ok": True, "clicked_text": q, "url": page.url}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    async def type_text(self, text: str, element_id: int | None = None, press_enter: bool = True) -> dict[str, Any]:
        page = await self._ensure_page()
        val = str(text or "")
        try:
            if element_id is not None and int(element_id) > 0:
                loc = page.locator(f'[data-ai-id="{int(element_id)}"]').first
                await loc.click(timeout=4000)
                await loc.fill(val, timeout=4000)
            else:
                await page.keyboard.type(val, delay=20)
            if press_enter:
                await page.keyboard.press("Enter")
            await asyncio.sleep(0.45)
            return {"ok": True, "typed": val[:80], "pressed_enter": press_enter, "url": page.url}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    async def press_key(self, key: str) -> dict[str, Any]:
        page = await self._ensure_page()
        k = (key or "").strip()
        if not k:
            return {"ok": False, "error": "Не указана клавиша"}
        try:
            await page.keyboard.press(k)
            await asyncio.sleep(0.25)
            return {"ok": True, "key": k}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:180]}

    async def toggle_pause(self) -> dict[str, Any]:
        page = await self._ensure_page()
        res = await page.evaluate(
            """() => {
                const v = document.querySelector('video');
                if (!v) return { found: false };
                if (v.paused) { v.play().catch(() => {}); return { found: true, paused: false }; }
                v.pause();
                return { found: true, paused: true };
            }"""
        )
        return {"ok": True, **res}

    async def seek_video(self, seconds: float) -> dict[str, Any]:
        page = await self._ensure_page()
        res = await page.evaluate(
            """(sec) => {
                const v = document.querySelector('video');
                if (!v) return { found: false };
                const target = Math.max(0, Math.min(v.duration || 1e9, sec));
                v.currentTime = target;
                return { found: true, currentTime: Math.round(v.currentTime) };
            }""",
            float(seconds),
        )
        return {"ok": True, **res}

    async def toggle_fullscreen(self) -> dict[str, Any]:
        page = await self._ensure_page()
        try:
            await page.keyboard.press("f")
            await asyncio.sleep(0.25)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:180]}

    # --- Tab Management ---
    async def list_tabs(self) -> list[dict[str, Any]]:
        if not self._context:
            return []
        out = []
        for idx, p in enumerate(self._context.pages):
            if p.is_closed():
                continue
            try:
                title = await p.title()
            except Exception:
                title = ""
            out.append(
                {
                    "index": idx,
                    "url": p.url,
                    "title": title[:70],
                    "is_active": p == self._page,
                    "is_music_tab": self._is_epidemic_page(p),
                }
            )
        return out

    async def new_tab(self, url: str = "about:blank") -> dict[str, Any]:
        await self._ensure_page()
        if not self._context:
            return {"ok": False, "error": "Браузер не подключён"}
        target = (url or "about:blank").strip()
        if target != "about:blank" and not is_allowed_document_url(target, self.local_pages_origins):
            return {"ok": False, "blocked": True, "reason": "URL вне белого списка"}
        p = await self._context.new_page()
        self._page = p
        if target != "about:blank":
            await p.goto(target, wait_until="domcontentloaded", timeout=15000)
        await p.bring_to_front()
        await self._trim_tabs()
        return {"ok": True, "url": p.url}

    async def switch_tab(self, tab_index: int) -> dict[str, Any]:
        if not self._context:
            return {"ok": False, "error": "Браузер не подключён"}
        pages = [p for p in self._context.pages if not p.is_closed()]
        if not (0 <= int(tab_index) < len(pages)):
            return {"ok": False, "error": f"Вкладка #{tab_index} не существует"}
        self._page = pages[int(tab_index)]
        await self._page.bring_to_front()
        return {"ok": True, "url": self._page.url}

    async def close_current_or_tab(self, tab_index: int | None = None) -> dict[str, Any]:
        """Safely close a suspicious/unwanted tab (or reset main tab to clean about:blank)."""
        if not self._context:
            return {"ok": False, "error": "Браузер не подключён"}
        pages = [p for p in self._context.pages if not p.is_closed()]
        target = self._page if tab_index is None else (pages[int(tab_index)] if 0 <= int(tab_index) < len(pages) else None)
        if target is None:
            return {"ok": False, "error": "Вкладка не найдена"}
        if self._is_epidemic_page(target):
            await self.stop_epidemic_sound()
        regular = [p for p in pages if not self._is_epidemic_page(p)]
        if len(regular) <= 1 and target == self._page:
            await target.goto("about:blank")
            return {"ok": True, "action": "cleared_to_blank", "url": "about:blank"}
        try:
            await target.close()
        except Exception:
            pass
        remaining = [p for p in self._context.pages if not p.is_closed() and not self._is_epidemic_page(p)]
        self._page = remaining[-1] if remaining else await self._context.new_page()
        await self._page.bring_to_front()
        return {"ok": True, "action": "closed", "active_url": self._page.url}

    async def set_epidemic_video_duck(self, video_playing: bool) -> None:
        """Drop Epidemic Sound music to 5% while a video is playing and restore it when video pauses/stops."""
        want = bool(video_playing)
        if bool(self.epidemic_state.get("video_ducked")) == want:
            return
        self.epidemic_state["video_ducked"] = want
        await self._apply_epidemic_volume()

    async def set_browser_volume(self, volume: float) -> dict[str, Any]:
        """No forced volume cap on videos — AI controls background music volume itself via control_epidemic_music."""
        return {"ok": True, "volume": 1.0, "ducked": False}

    async def go_back(self) -> dict[str, Any]:
        page = await self._ensure_page()
        await page.go_back(timeout=8000)
        return {"ok": True, "url": page.url}

    async def fetch_youtube_subtitles_from_tab(self) -> dict[str, Any]:
        """Fetch original-language json3 subtitles directly from the open YouTube tab (fast & bypasses yt-dlp 429)."""
        if self._page is None or self._page.is_closed():
            return {"ok": False}
        url = self._page.url or ""
        if "youtube.com" not in url.lower():
            return {"ok": False}
        try:
            res = await self._page.evaluate(
                """async () => {
                    const pr = window.ytInitialPlayerResponse
                        || (document.querySelector('ytd-app')?.data?.playerResponse)
                        || null;
                    const tracks = pr?.captions?.playerCaptionsTracklistRenderer?.captionTracks;
                    if (!Array.isArray(tracks) || !tracks.length) return { ok: false };
                    // Prefer original Russian or English track (avoid auto-translate 429)
                    const pick = tracks.find(t => /^ru/i.test(t.languageCode || '') && t.kind !== 'asr')
                        || tracks.find(t => /^ru/i.test(t.languageCode || ''))
                        || tracks.find(t => /^en/i.test(t.languageCode || '') && t.kind !== 'asr')
                        || tracks.find(t => /^en/i.test(t.languageCode || ''))
                        || tracks[0];
                    if (!pick || !pick.baseUrl) return { ok: false };
                    const sep = pick.baseUrl.includes('?') ? '&' : '?';
                    const r = await fetch(pick.baseUrl + sep + 'fmt=json3');
                    if (!r.ok) return { ok: false, status: r.status };
                    const text = await r.text();
                    return { ok: text.length > 20, language: pick.languageCode || '', raw: text };
                }"""
            )
            return res if isinstance(res, dict) else {"ok": False}
        except Exception as exc:
            log.debug("Tab subtitle fetch skipped: %s", exc)
            return {"ok": False}

    async def get_page_state(self) -> dict[str, Any]:
        if self._page is None or self._page.is_closed():
            return {"connected": False, "url": "", "title": "", "elements": [], "tabs": []}
        try:
            state = await self._page.evaluate(_DOM_EXTRACTOR_JS)
            state["connected"] = True
            state["tabs"] = await self.list_tabs()
            if "youtube.com" in (state.get("url") or "").lower():
                try:
                    yt_vids = await self._page.evaluate(_YOUTUBE_SCRAPE_VIDEOS_JS, 8)
                    if isinstance(yt_vids, list) and yt_vids:
                        state["youtube_videos"] = yt_vids
                except Exception:
                    pass
            return state
        except Exception as exc:
            return {
                "connected": True,
                "url": self._page.url,
                "title": "",
                "elements": [],
                "tabs": [],
                "error": str(exc)[:120],
            }
