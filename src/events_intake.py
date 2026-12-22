"""Live event intake: DonationAlerts WebSocket + YouTube Live Chat (pytchat)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

from .config import settings
from .safety import extract_urls

log = logging.getLogger("streamer.intake")

DEFAULT_DA_SOCKET_BASE = "wss://socket8.donationalerts.com:443"
DA_SOCKET_URL_RE = re.compile(r"wss://socket\d*\.donationalerts\.com(?::\d+)?", re.IGNORECASE)

CURRENCY_TO_RUB = {
    "RUB": 1.0,
    "USD": 95.0,
    "EUR": 102.0,
    "KZT": 0.20,
    "UAH": 2.3,
    "BYN": 29.0,
}


@dataclass
class DonationEvent:
    sender: str
    amount_rub: int
    raw_amount: float
    currency: str
    message: str
    urls: list[str] = field(default_factory=list)
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "sender": self.sender,
            "amount_rub": self.amount_rub,
            "raw_amount": self.raw_amount,
            "currency": self.currency,
            "message": self.message,
            "urls": self.urls,
            "ts": self.ts,
        }


@dataclass
class ChatMessage:
    author: str
    text: str
    is_member: bool = False
    is_mod: bool = False
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "author": self.author,
            "text": self.text,
            "is_member": self.is_member,
            "is_mod": self.is_mod,
            "ts": self.ts,
        }


def parse_da_payload(raw_data: str | dict) -> DonationEvent | None:
    """Parse a DonationAlerts socket payload into a normalized DonationEvent."""
    try:
        payload = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
        if not isinstance(payload, dict):
            return None
        # alert_type 1 = donation (also accept missing/empty alert_type in test alerts)
        raw_alert_type = payload.get("alert_type")
        alert_type = "1" if raw_alert_type is None or str(raw_alert_type).strip() == "" else str(raw_alert_type).strip()
        if alert_type != "1":
            return None
        sender = str(payload.get("username") or "Аноним").strip() or "Аноним"
        raw_amount_val = payload.get("amount")
        if raw_amount_val is None or raw_amount_val == "":
            raw_amount_val = payload.get("amount_main") or 0
        raw_amount = float(raw_amount_val)
        currency = str(payload.get("currency") or "RUB").upper()
        rate = CURRENCY_TO_RUB.get(currency, 1.0)
        amount_rub = max(0, int(round(raw_amount * rate)))
        message = str(payload.get("message") or "").strip()
        return DonationEvent(
            sender=sender,
            amount_rub=amount_rub,
            raw_amount=raw_amount,
            currency=currency,
            message=message,
            urls=extract_urls(message),
        )
    except Exception as exc:
        log.warning("Failed to parse DonationAlerts payload: %s", exc)
        return None


def parse_eio3_donation_frame(frame: str) -> DonationEvent | None:
    """Parse an Engine.IO v3 / Socket.IO v2 text frame (e.g. `42["donation", {...}]`)."""
    if not isinstance(frame, str) or not frame.startswith("42"):
        return None
    body = frame[2:]
    # Strip optional namespace prefix if present (e.g. `/ns,[...]`)
    if body.startswith("/"):
        comma_idx = body.find(",")
        if comma_idx == -1:
            return None
        body = body[comma_idx + 1 :]
    try:
        packet = json.loads(body)
    except Exception:
        return None
    if not isinstance(packet, list) or len(packet) < 2:
        return None
    event_name = str(packet[0]).strip().lower()
    if event_name != "donation":
        return None
    return parse_da_payload(packet[1])


def discover_da_socket_url_sync(token: str) -> str:
    """Fetch the live DonationAlerts alert widget HTML and extract its current wss://socket*.donationalerts.com URL."""
    widget_url = f"https://www.donationalerts.com/widget/alerts?group_id=1&token={token}"
    try:
        req = Request(
            widget_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml",
            },
        )
        with urlopen(req, timeout=8) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        m = DA_SOCKET_URL_RE.search(html)
        if m:
            found = m.group(0).rstrip("/")
            if ":" not in found.replace("wss://", ""):
                found += ":443"
            return found
    except Exception as exc:
        log.debug("DonationAlerts socket discovery fallback (%s): %s", DEFAULT_DA_SOCKET_BASE, exc)
    return DEFAULT_DA_SOCKET_BASE


class DonationAlertsClient:
    """Async DonationAlerts listener using live Engine.IO v3 WebSocket protocol."""

    def __init__(
        self,
        on_donation: Callable[[DonationEvent], Awaitable[None]],
        on_status: Callable[[bool], Awaitable[None]] | None = None,
    ) -> None:
        self.on_donation = on_donation
        self.on_status = on_status
        self.connected = False
        self.socket_url = ""
        self.last_error = ""
        self._task: asyncio.Task | None = None

    async def _set_connected(self, state: bool) -> None:
        changed = self.connected != state
        self.connected = state
        if changed and self.on_status:
            try:
                await self.on_status(state)
            except Exception:
                pass

    async def start(self, token: str | None = None) -> bool:
        tok = (token or settings.da_token).strip()
        if not tok:
            log.info("DonationAlerts token not set — running in simulator/manual mode")
            return False
        await self.stop()
        self._task = asyncio.create_task(self._run(tok))
        return True

    async def _run(self, token: str) -> None:
        import websockets

        backoff = 2.0
        while True:
            ping_task: asyncio.Task | None = None
            try:
                ws_base = await asyncio.to_thread(discover_da_socket_url_sync, token)
                ws_url = f"{ws_base}/socket.io/?EIO=3&transport=websocket"
                self.socket_url = ws_base
                async with websockets.connect(
                    ws_url,
                    ping_interval=None,
                    close_timeout=5,
                    open_timeout=12,
                    additional_headers={"Origin": "https://www.donationalerts.com"},
                ) as ws:
                    ping_interval_sec = 25.0
                    # Read initial Engine.IO open frame `0{...}` and Socket.IO connect ack `40`
                    first_raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    if isinstance(first_raw, str) and first_raw.startswith("0"):
                        try:
                            open_meta = json.loads(first_raw[1:])
                            ping_ms = float(open_meta.get("pingInterval") or 25000)
                            ping_interval_sec = max(5.0, min(60.0, ping_ms / 1000.0))
                        except Exception:
                            pass
                        try:
                            ack = await asyncio.wait_for(ws.recv(), timeout=5)
                            if isinstance(ack, str) and ack.startswith("42"):
                                ev = parse_eio3_donation_frame(ack)
                                if ev:
                                    await self.on_donation(ev)
                        except asyncio.TimeoutError:
                            pass

                    # Subscribe with widget token after `40` connect ack
                    add_user_frame = "42" + json.dumps(
                        ["add-user", {"token": token, "type": "alert_widget"}],
                        separators=(",", ":"),
                    )
                    await ws.send(add_user_frame)
                    self.last_error = ""
                    backoff = 2.0
                    await self._set_connected(True)
                    log.info("Connected to DonationAlerts live socket: %s", ws_base)

                    async def _ping_loop() -> None:
                        while True:
                            await asyncio.sleep(ping_interval_sec)
                            await ws.send("2")

                    ping_task = asyncio.create_task(_ping_loop())

                    async for raw_msg in ws:
                        if not isinstance(raw_msg, str):
                            continue
                        if raw_msg == "3":
                            # Engine.IO pong
                            continue
                        if raw_msg == "2":
                            await ws.send("3")
                            continue
                        if raw_msg.startswith("42"):
                            ev = parse_eio3_donation_frame(raw_msg)
                            if ev:
                                log.info(
                                    "DonationAlerts received: %s (%d RUB) %s",
                                    ev.sender,
                                    ev.amount_rub,
                                    ev.message[:80],
                                )
                                await self.on_donation(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)[:180]
                log.warning("DonationAlerts socket disconnected (%s), retrying in %.0fs", self.last_error, backoff)
            finally:
                if ping_task:
                    ping_task.cancel()
                    try:
                        await ping_task
                    except (asyncio.CancelledError, Exception):
                        pass
                await self._set_connected(False)

            await asyncio.sleep(backoff)
            backoff = min(15.0, backoff * 1.5)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._set_connected(False)


_YT_VIDEO_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|live/|shorts/|embed/)|youtu\.be/|studio\.youtube\.com/video/)([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)
_YT_BARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_CANONICAL_RE = re.compile(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']https://www\.youtube\.com/watch\?v=([A-Za-z0-9_-]{11})["\']', re.IGNORECASE)


def extract_youtube_video_id(raw: str) -> str:
    """Extract an 11-char YouTube video ID from a bare ID, watch/live/youtu.be/studio URL."""
    s = (raw or "").strip()
    if not s:
        return ""
    if _YT_BARE_ID_RE.match(s):
        return s
    m = _YT_VIDEO_ID_RE.search(s)
    return m.group(1) if m else ""


def normalize_youtube_channel_live_url(channel_or_url: str) -> str:
    """Normalize a YouTube @handle, UC... channel ID, or channel URL into its `/live` URL."""
    s = (channel_or_url or "").strip().rstrip("/")
    if not s:
        return ""
    if s.startswith("http://") or s.startswith("https://"):
        base = re.sub(r"/live$", "", s, flags=re.IGNORECASE)
        return base + "/live"
    if s.startswith("@"):
        return f"https://www.youtube.com/{s}/live"
    if s.startswith("UC") and len(s) >= 20:
        return f"https://www.youtube.com/channel/{s}/live"
    return f"https://www.youtube.com/@{s.lstrip('@')}/live"


_YT_STREAMS_LIVE_RE = re.compile(
    r'"videoId":"([A-Za-z0-9_-]{11})".{0,1600}?"style":"LIVE"',
    re.DOTALL,
)


def resolve_youtube_channel_live_id_sync(channel_or_url: str) -> str:
    """Resolve the currently active public live stream Video ID from a YouTube channel (/live and /streams fallback)."""
    live_url = normalize_youtube_channel_live_url(channel_or_url)
    if not live_url:
        return ""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    # 1. Primary: /@handle/live
    try:
        req = Request(live_url, headers=headers)
        with urlopen(req, timeout=8) as resp:
            final_url = resp.geturl() or ""
            vid = extract_youtube_video_id(final_url)
            if vid:
                return vid
            html_body = resp.read().decode("utf-8", errors="ignore")
        m = _YT_CANONICAL_RE.search(html_body)
        if m and ('"isLive":true' in html_body or '"isLiveNow":true' in html_body):
            return m.group(1)
    except Exception as exc:
        log.debug("YouTube /live auto-detect (%s) skipped: %s", live_url, exc)

    # 2. Fallback: /@handle/streams tab (catches active public streams even when /live is cached)
    streams_url = re.sub(r"/live$", "/streams", live_url, flags=re.IGNORECASE)
    try:
        req2 = Request(streams_url, headers=headers)
        with urlopen(req2, timeout=8) as resp2:
            html2 = resp2.read().decode("utf-8", errors="ignore")
        m2 = _YT_STREAMS_LIVE_RE.search(html2)
        if m2:
            return m2.group(1)
    except Exception as exc:
        log.debug("YouTube /streams auto-detect (%s) skipped: %s", streams_url, exc)
    return ""


_YT_CONCURRENT_VIEWERS_RE = re.compile(r'"concurrentViewers"\s*:\s*"(\d+)"')
_YT_VIEW_COUNT_RENDERER_RE = re.compile(
    r'"videoViewCountRenderer"\s*:\s*\{.{0,400}?"isLive"\s*:\s*true.{0,400}?"text"\s*:\s*"([\d\s\u00a0,\.]+)"',
    re.DOTALL,
)
_YT_ORIGINAL_VIEW_COUNT_RE = re.compile(r'"originalViewCount"\s*:\s*"(\d+)"')


def fetch_youtube_live_viewers_sync(video_id: str) -> int | None:
    """Fetch current concurrent live viewer count from a YouTube watch page (no API key required)."""
    vid = extract_youtube_video_id(video_id)
    if not vid:
        return None
    url = f"https://www.youtube.com/watch?v={vid}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        req = Request(url, headers=headers)
        with urlopen(req, timeout=8) as resp:
            html_body = resp.read().decode("utf-8", errors="ignore")
        m = _YT_CONCURRENT_VIEWERS_RE.search(html_body)
        if m:
            return int(m.group(1))
        if '"isLive":true' in html_body or '"isLiveNow":true' in html_body:
            m2 = _YT_ORIGINAL_VIEW_COUNT_RE.search(html_body)
            if m2:
                return int(m2.group(1))
            m3 = _YT_VIEW_COUNT_RENDERER_RE.search(html_body)
            if m3:
                digits = re.sub(r"\D+", "", m3.group(1))
                if digits:
                    return int(digits)
    except Exception as exc:
        log.debug("YouTube live viewers fetch failed (%s): %s", vid, exc)
    return None


def expand_youtube_chat_run(run: dict) -> str:
    """Extract the full untruncated URL from a YouTube Live Chat message run (YouTube truncates run['text'] with '...')."""
    if not isinstance(run, dict):
        return ""
    nav = run.get("navigationEndpoint")
    if isinstance(nav, dict):
        # 1. Standard YouTube video link (watchEndpoint)
        watch = nav.get("watchEndpoint")
        if isinstance(watch, dict) and watch.get("videoId"):
            vid = str(watch["videoId"]).strip()
            t = watch.get("startTimeSeconds")
            return f"https://www.youtube.com/watch?v={vid}" + (f"&t={int(t)}s" if t else "")
        # 2. YouTube Shorts link (reelWatchEndpoint)
        reel = nav.get("reelWatchEndpoint")
        if isinstance(reel, dict) and reel.get("videoId"):
            return f"https://www.youtube.com/shorts/{str(reel['videoId']).strip()}"
        # 3. External / redirect URL (urlEndpoint)
        url_ep = nav.get("urlEndpoint")
        if isinstance(url_ep, dict) and url_ep.get("url"):
            raw_u = str(url_ep["url"]).strip()
            parsed = urlparse(raw_u)
            if parsed.path.startswith("/redirect"):
                qs = parse_qs(parsed.query)
                if qs.get("q"):
                    return unquote(qs["q"][0]).strip()
            return raw_u
        # 4. Fallback webCommandMetadata path (/watch?v=..., /shorts/...)
        cmd_url = str(((nav.get("commandMetadata") or {}).get("webCommandMetadata") or {}).get("url") or "").strip()
        if cmd_url.startswith("/watch") or cmd_url.startswith("/shorts") or cmd_url.startswith("/live"):
            return "https://www.youtube.com" + cmd_url
        if cmd_url.startswith("http://") or cmd_url.startswith("https://"):
            return cmd_url
    return str(run.get("text") or "")


_PYTCHAT_PATCHED = False


def _patch_pytchat_full_urls() -> None:
    """Monkeypatch pytchat's BaseRenderer.get_message so truncated YouTube chat links ('https://youtu... ') expand to full URLs."""
    global _PYTCHAT_PATCHED
    if _PYTCHAT_PATCHED:
        return
    try:
        from pytchat.processors.default.renderer import base as _pt_base

        def _patched_get_message(self, item):  # type: ignore[no-untyped-def]
            message = ""
            message_ex = []
            runs = item.get("message", {}).get("runs", {})
            for r in runs:
                if not hasattr(r, "get"):
                    continue
                if r.get("emoji"):
                    sc = (r["emoji"].get("shortcuts") or [""])[0]
                    message += sc
                    message_ex.append(
                        {
                            "id": str(r["emoji"].get("emojiId") or "").split("/")[-1],
                            "txt": sc,
                            "url": ((r["emoji"].get("image") or {}).get("thumbnails") or [{}])[0].get("url", ""),
                        }
                    )
                else:
                    piece = expand_youtube_chat_run(r)
                    message += piece
                    message_ex.append(piece)
            return message, message_ex

        _pt_base.BaseRenderer.get_message = _patched_get_message
        _PYTCHAT_PATCHED = True
        log.info("Patched pytchat renderer to expand truncated YouTube chat URLs")
    except Exception as exc:
        log.warning("Could not patch pytchat URL expander: %s", exc)


class YouTubeChatClient:
    """Async YouTube Live Chat listener powered by pytchat, with optional auto-channel live detection."""

    def __init__(
        self,
        on_chat: Callable[[ChatMessage], Awaitable[None]],
        on_status: Callable[[bool], Awaitable[None]] | None = None,
        on_viewers: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.on_chat = on_chat
        self.on_status = on_status
        self.on_viewers = on_viewers
        self.connected = False
        self.video_id = ""
        self.channel = ""
        self.live_viewers: int | None = None
        self._task: asyncio.Task | None = None

    async def _set_connected(self, state: bool) -> None:
        changed = self.connected != state
        self.connected = state
        if changed and self.on_status:
            try:
                await self.on_status(state)
            except Exception:
                pass

    async def start(self, video_id: str | None = None) -> bool:
        vid = extract_youtube_video_id(video_id or settings.youtube_video_id)
        if not vid:
            log.info("YouTube video_id not set — chat listener idle")
            return False
        await self.stop()
        self.video_id = vid
        self._task = asyncio.create_task(self._poll(vid))
        return True

    async def start_auto_channel(self, channel: str | None = None) -> bool:
        ch = (channel or settings.youtube_channel).strip()
        if not ch:
            return False
        await self.stop()
        self.channel = ch
        self._task = asyncio.create_task(self._auto_channel_loop(ch))
        return True

    async def _auto_channel_loop(self, channel: str) -> None:
        log.info("Watching YouTube channel '%s' for live stream auto-connect...", channel)
        while True:
            try:
                vid = await asyncio.to_thread(resolve_youtube_channel_live_id_sync, channel)
                if vid:
                    self.video_id = vid
                    log.info("Auto-detected live YouTube stream on %s -> video_id=%s", channel, vid)
                    await self._poll(vid)
                await asyncio.sleep(15.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("Auto-channel watch error (%s): %s", channel, exc)
                await asyncio.sleep(15.0)

    async def _poll(self, video_id: str) -> None:
        try:
            import pytchat

            _patch_pytchat_full_urls()
            chat = await asyncio.to_thread(pytchat.create, video_id=video_id, interruptable=False)
            await self._set_connected(True)
            log.info("Connected to YouTube Live Chat: %s", video_id)
            last_viewers_poll = 0.0
            while chat.is_alive():
                now_mono = time.monotonic()
                if now_mono - last_viewers_poll >= 30.0:
                    last_viewers_poll = now_mono
                    viewers = await asyncio.to_thread(fetch_youtube_live_viewers_sync, video_id)
                    if viewers is not None:
                        self.live_viewers = viewers
                        if self.on_viewers:
                            try:
                                await self.on_viewers(viewers)
                            except Exception:
                                pass
                items = await asyncio.to_thread(lambda: list(chat.get().items))
                for c in items:
                    msg = ChatMessage(
                        author=str(getattr(c.author, "name", "Зритель")),
                        text=str(getattr(c, "message", "")),
                        is_member=bool(getattr(c.author, "isChatSponsor", False)),
                        is_mod=bool(getattr(c.author, "isChatModerator", False)),
                    )
                    if msg.text.strip():
                        await self.on_chat(msg)
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("YouTube Live Chat error (%s): %s", video_id, exc)
        finally:
            await self._set_connected(False)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._set_connected(False)
