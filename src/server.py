"""FastAPI + WebSocket hub serving Live2D VTuber stage, OBS overlay, Music player, AI pages, and Director Dashboard."""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import threading
import time
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .browser_agent import BrowserAgent
from .config import settings
from .events_intake import (
    ChatMessage,
    DonationAlertsClient,
    DonationEvent,
    YouTubeChatClient,
    extract_youtube_video_id,
    resolve_youtube_channel_live_id_sync,
)
from .music_player import MusicPlayer
from .obs_controller import OBSController
from .orchestrator import StreamOrchestrator
from .safety import extract_urls
from .tts_piper import PiperTTS

settings.logs_dir.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            settings.logs_dir / "server.log",
            maxBytes=2_000_000,
            backupCount=2,
            encoding="utf-8",
        ),
    ],
)
log = logging.getLogger("streamer.server")
for _noisy in ("httpx", "httpx2", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


class ChannelHub:
    """Manages WebSocket clients per channel (vtuber, overlay, music, dashboard)."""

    def __init__(self) -> None:
        self.channels: dict[str, set[WebSocket]] = {
            "vtuber": set(),
            "overlay": set(),
            "music": set(),
            "dashboard": set(),
        }

    async def connect(self, channel: str, ws: WebSocket) -> None:
        await ws.accept()
        self.channels.setdefault(channel, set()).add(ws)

    def disconnect(self, channel: str, ws: WebSocket) -> None:
        self.channels.get(channel, set()).discard(ws)

    async def broadcast(self, channel: str, payload: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for ws in list(self.channels.get(channel, set())):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(channel, ws)


hub = ChannelHub()
tts = PiperTTS()
browser = BrowserAgent()
obs = OBSController()
music = MusicPlayer(lambda msg: hub.broadcast("music", msg))
orchestrator = StreamOrchestrator(
    tts=tts,
    browser=browser,
    obs=obs,
    music=music,
    emit_vtuber=lambda msg: hub.broadcast("vtuber", msg),
    emit_overlay=lambda msg: hub.broadcast("overlay", msg),
    emit_dashboard=lambda msg: hub.broadcast("dashboard", msg),
)
async def _broadcast_intake_status(_connected: bool = False) -> None:
    if yt_chat_client.video_id and yt_chat_client.video_id != settings.youtube_video_id:
        settings.youtube_video_id = yt_chat_client.video_id
        if obs.connected and not settings.chat_widget_url:
            asyncio.create_task(obs.update_stream_chat_source())
    await hub.broadcast(
        "dashboard",
        {
            "type": "intake",
            "intake": {
                "da_connected": da_client.connected,
                "da_socket_url": da_client.socket_url,
                "da_goal_url": settings.da_goal_url,
                "chat_widget_url": settings.chat_widget_url,
                "yt_connected": yt_chat_client.connected,
                "yt_video_id": yt_chat_client.video_id,
                "yt_channel": yt_chat_client.channel or settings.youtube_channel,
            },
        },
    )


da_client = DonationAlertsClient(orchestrator.on_donation, on_status=_broadcast_intake_status)
yt_chat_client = YouTubeChatClient(
    orchestrator.on_chat,
    on_status=_broadcast_intake_status,
    on_viewers=orchestrator.on_viewers,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await obs.connect()
    if settings.da_token:
        await da_client.start(settings.da_token)
    if settings.youtube_video_id:
        await yt_chat_client.start(settings.youtube_video_id)
    elif settings.youtube_channel:
        await yt_chat_client.start_auto_channel(settings.youtube_channel)
    asyncio.create_task(tts.warmup(orchestrator.profile))

    loop_hb = [time.monotonic()]
    watchdog_stop = threading.Event()

    async def _hb_task() -> None:
        while not watchdog_stop.is_set():
            loop_hb[0] = time.monotonic()
            await asyncio.sleep(2.0)

    def _watchdog_thread() -> None:
        dumped = False
        while not watchdog_stop.wait(3.0):
            lag = time.monotonic() - loop_hb[0]
            if lag > 12.0 and not dumped:
                dumped = True
                try:
                    with open(settings.logs_dir / "hang_dump.log", "a", encoding="utf-8") as fh:
                        fh.write(f"\n=== EVENT LOOP FROZEN ({lag:.1f}s) at {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
                        faulthandler.dump_traceback(file=fh, all_threads=True)
                    log.error("Event loop frozen for %.1fs — dumped stacktraces to logs/hang_dump.log", lag)
                except Exception:
                    pass
            elif lag <= 4.0:
                dumped = False

    hb_task = asyncio.create_task(_hb_task())
    threading.Thread(target=_watchdog_thread, daemon=True, name="loop-watchdog").start()
    yield
    watchdog_stop.set()
    hb_task.cancel()
    await da_client.stop()
    await yt_chat_client.stop()
    await browser.stop()


app = FastAPI(title="AI Streamer Platform", lifespan=lifespan)

# Static mounts (isolated folders ONLY!)
(settings.web_dir / "assets").mkdir(parents=True, exist_ok=True)
app.mount("/assets", StaticFiles(directory=str(settings.web_dir / "assets")), name="assets")
app.mount("/pages", StaticFiles(directory=str(settings.pages_dir)), name="pages")
app.mount("/models", StaticFiles(directory=str(settings.models_dir)), name="models")
app.mount("/music", StaticFiles(directory=str(settings.music_dir)), name="music")


# --- HTML Pages ---
@app.get("/")
async def index():
    return RedirectResponse("/dashboard")


@app.get("/dashboard", response_class=HTMLResponse)
async def page_dashboard():
    return FileResponse(settings.web_dir / "dashboard.html")


@app.get("/vtuber", response_class=HTMLResponse)
async def page_vtuber():
    return FileResponse(settings.web_dir / "vtuber.html")


@app.get("/overlay", response_class=HTMLResponse)
async def page_overlay():
    return FileResponse(settings.web_dir / "overlay.html")


@app.get("/music-player", response_class=HTMLResponse)
async def page_music():
    return FileResponse(settings.web_dir / "music.html")


@app.get("/panic", response_class=HTMLResponse)
async def page_panic():
    return FileResponse(settings.web_dir / "panic.html")


@app.get("/api/tts/audio/{filename}")
async def serve_tts_audio(filename: str):
    safe_name = filename.replace("/", "").replace("\\", "")
    path = settings.state_dir / "tts_cache" / safe_name
    if not path.exists():
        raise HTTPException(status_code=404, detail="Audio clip not found")
    return FileResponse(path, media_type="audio/wav")


# --- WebSocket Endpoints ---
@app.websocket("/ws/vtuber")
async def ws_vtuber(ws: WebSocket):
    await hub.connect("vtuber", ws)
    p = orchestrator.profile
    local_model = settings.resolve_local_live2d_model(p.id)
    await ws.send_json(
        {
            "type": "init",
            "streamer": {**p.to_dict(), "resolved_live2d_model": local_model or p.live2d_model},
        }
    )
    try:
        while True:
            msg = await ws.receive_json()
            if msg.get("type") == "speak_done":
                await orchestrator.on_speak_done(str(msg.get("clip_id") or ""))
    except WebSocketDisconnect:
        hub.disconnect("vtuber", ws)


@app.websocket("/ws/overlay")
async def ws_overlay(ws: WebSocket):
    await hub.connect("overlay", ws)
    await ws.send_json(
        {
            "type": "status",
            "status": orchestrator.get_status(),
            "widgets": orchestrator.widgets,
        }
    )
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.disconnect("overlay", ws)


@app.websocket("/ws/music")
async def ws_music(ws: WebSocket):
    await hub.connect("music", ws)
    try:
        while True:
            msg = await ws.receive_json()
            if msg.get("type") == "track_ended":
                await music.on_track_ended()
    except WebSocketDisconnect:
        hub.disconnect("music", ws)


@app.websocket("/ws/dashboard")
async def ws_dashboard(ws: WebSocket):
    await hub.connect("dashboard", ws)
    await ws.send_json(
        {
            "type": "init",
            "status": orchestrator.get_status(),
            "widgets": orchestrator.widgets,
            "logs": list(orchestrator.logs),
            "intake": {
                "da_connected": da_client.connected,
                "da_socket_url": da_client.socket_url,
                "da_goal_url": settings.da_goal_url,
                "yt_connected": yt_chat_client.connected,
                "yt_video_id": yt_chat_client.video_id,
            },
        }
    )
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        hub.disconnect("dashboard", ws)


# --- REST API Models & Endpoints ---
class SelectStreamerReq(BaseModel):
    streamer_id: str
    provider_override: str | None = None


class LeaderboardUpdateReq(BaseModel):
    streamer_id: str
    streamed: bool
    donations_rub: int


class LeaderboardVisibilityReq(BaseModel):
    enabled: bool


class StreamDurationReq(BaseModel):
    duration_minutes: int


class PanicReq(BaseModel):
    enabled: bool


class SimDonationReq(BaseModel):
    sender: str = "ТестДонатер"
    amount_rub: int = 500
    message: str = "Привет! Обойди Клода!"


class SimChatReq(BaseModel):
    author: str = "Зритель"
    text: str


class IntakeConnectReq(BaseModel):
    da_token: str = ""
    da_goal_url: str = ""
    chat_widget_url: str = ""
    youtube_video_id: str = ""
    youtube_channel: str = ""


class MusicPlayReq(BaseModel):
    mood: str = "chill"


class MusicVolumeReq(BaseModel):
    volume: float = 0.28


class TestTTSReq(BaseModel):
    text: str = "Йоу, чат! Проверка микрофона и Live2D модели! Закидывайте донаты!"
    emotion: str = "hype"


class WidgetTestReq(BaseModel):
    slot: str = "top_right"
    html: str = ""


class DonationBarReq(BaseModel):
    enabled: bool | None = None
    title: str | None = None
    target_rub: int | None = None
    reset_progress: bool = False
    color: str | None = None
    position: str | None = None


class EpidemicSearchReq(BaseModel):
    query: str = "lofi chill"


class EpidemicPlayReq(BaseModel):
    query: str | None = None
    track_index: int = 0
    volume: float | None = None
    requested_by: str = ""


class EpidemicControlReq(BaseModel):
    action: str = "pause"
    volume: float | None = None


class VisionInspectReq(BaseModel):
    question: str = ""


class ActionExecReq(BaseModel):
    action: dict[str, Any]


class VideoPriceReq(BaseModel):
    min_rub: int = 100


class VideoNextReq(BaseModel):
    safe_preview: bool = True


class DonationRulesPatchReq(BaseModel):
    patch: dict[str, Any]


@app.get("/api/status")
async def api_status():
    return {
        "status": orchestrator.get_status(),
        "widgets": orchestrator.widgets,
        "intake": {
            "da_connected": da_client.connected,
            "da_socket_url": da_client.socket_url,
            "da_goal_url": settings.da_goal_url,
            "yt_connected": yt_chat_client.connected,
            "yt_video_id": yt_chat_client.video_id,
        },
        "urls": {
            "vtuber": f"http://127.0.0.1:{settings.port}/vtuber",
            "overlay": f"http://127.0.0.1:{settings.port}/overlay",
            "music": f"http://127.0.0.1:{settings.port}/music-player",
            "pages_base": f"{settings.pages_base_url}/pages/",
        },
    }


@app.post("/api/streamer/select")
async def api_select_streamer(req: SelectStreamerReq):
    try:
        return await orchestrator.select_streamer(req.streamer_id, req.provider_override)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/leaderboard/update")
async def api_update_leaderboard(req: LeaderboardUpdateReq):
    sid = req.streamer_id.lower()
    if sid not in settings.streamers:
        raise HTTPException(status_code=404, detail="Streamer not found")
    p = settings.streamers[sid]
    p.streamed = req.streamed
    p.donations_rub = max(0, int(req.donations_rub))
    if sid == orchestrator.active_streamer_id:
        orchestrator.session_donations_rub = p.donations_rub
    settings.save_streamers()
    await orchestrator.log_event("system", f"Обновлён результат {p.display_name}: streamed={p.streamed}, {p.donations_rub} ₽")
    await orchestrator.broadcast_status()
    return orchestrator.get_status()


@app.post("/api/leaderboard/reset_all")
async def api_reset_leaderboard_all():
    for p in settings.streamers.values():
        p.streamed = False
        p.donations_rub = 0
    orchestrator.session_donations_rub = 0
    settings.save_streamers()
    await orchestrator.log_event("system", "Весь лидерборд сброшен: все ИИ → «ещё не стримил», 0 ₽")
    await orchestrator.broadcast_status()
    return orchestrator.get_status()


@app.post("/api/leaderboard/visibility")
async def api_leaderboard_visibility(req: LeaderboardVisibilityReq):
    return await orchestrator.set_leaderboard_enabled(req.enabled)


@app.post("/api/stream/duration")
async def api_stream_duration(req: StreamDurationReq):
    return await orchestrator.set_duration(req.duration_minutes)


@app.post("/api/stream/start")
async def api_stream_start():
    return await orchestrator.start_stream()


@app.post("/api/stream/pause")
async def api_stream_pause():
    return await orchestrator.pause_stream()


@app.post("/api/stream/reset")
async def api_stream_reset():
    return await orchestrator.reset_session()


@app.post("/api/donations/reset")
async def api_donations_reset():
    return await orchestrator.reset_donations()


@app.post("/api/stream/finish")
async def api_stream_finish():
    return await orchestrator.finish_and_save_result()


@app.post("/api/stream/trigger_turn")
async def api_trigger_turn():
    return await orchestrator.run_turn("director_nudge")


@app.post("/api/panic")
async def api_panic(req: PanicReq):
    res = await obs.set_panic(req.enabled)
    await orchestrator.log_event("panic", f"ЗАГЛУШКА OBS {'ВКЛЮЧЕНА' if req.enabled else 'ВЫКЛЮЧЕНА'}", res)
    await orchestrator.broadcast_status()
    return res


@app.post("/api/browser/start")
async def api_browser_start():
    try:
        res = await browser.start()
        if obs.connected:
            await obs.calibrate_vm_window()
        await orchestrator.log_event("browser", f"Изолированный Playwright Chromium запущен ({res.get('mode')}, файловые диалоги заблокированы)")
        await orchestrator.broadcast_status()
        return res
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/browser/stop")
async def api_browser_stop():
    await browser.stop()
    await orchestrator.log_event("browser", "Браузер остановлен")
    await orchestrator.broadcast_status()
    return {"ok": True}


@app.post("/api/browser/login_epidemic")
async def api_browser_login_epidemic():
    res = await browser.open_epidemic_login()
    await orchestrator.log_event("browser", "Режим входа в Epidemic Sound (Google OAuth разрешён до завершения входа)")
    await orchestrator.broadcast_status()
    return res


@app.post("/api/browser/finish_login")
async def api_browser_finish_login():
    res = await browser.finish_login_mode()
    await orchestrator.log_event("browser", "Вход завершён — строгий белый список доменов снова активен")
    await orchestrator.broadcast_status()
    return res


@app.post("/api/obs/connect")
async def api_obs_connect():
    ok = await obs.connect(auto_setup_scene=True)
    if ok:
        await orchestrator.log_event("obs", f"OBS подключён и сцена '{settings.obs_scene_name}' настроена!")
    await orchestrator.broadcast_status()
    return {"ok": ok, "obs": obs.status()}


@app.post("/api/obs/setup_scene")
async def api_obs_setup_scene():
    if not obs.connected:
        await obs.connect()
    res = await obs.ensure_streamer_scene()
    if res.get("ok"):
        await orchestrator.log_event("obs", f"Сцена OBS '{res.get('scene')}' собрана: {', '.join(res.get('layers', []))}")
    await orchestrator.broadcast_status()
    return res


class ChatHeaderReq(BaseModel):
    hide_header: bool = True


@app.post("/api/obs/chat_header")
async def api_obs_chat_header(req: ChatHeaderReq):
    res = await obs.set_chat_header_hidden(req.hide_header)
    state_txt = "скрыта" if req.hide_header else "показана (можно переключить на «Все сообщения» через OBS → Взаимодействовать)"
    await orchestrator.log_event("obs", f"Шапка чата YouTube (Stream_Chat): {state_txt}", res)
    await orchestrator.broadcast_status()
    return res


@app.post("/api/obs/calibrate_vm")
async def api_obs_calibrate_vm():
    if not obs.connected:
        await obs.connect()
    res = await obs.calibrate_vm_window()
    await orchestrator.log_event("obs", f"Калибровка окна VM в OBS: ok={res.get('ok')}", res)
    await orchestrator.broadcast_status()
    return res


@app.post("/api/donation_bar")
async def api_donation_bar(req: DonationBarReq):
    return await orchestrator.configure_donation_bar(
        enabled=req.enabled,
        title=req.title,
        target_rub=req.target_rub,
        reset_progress=req.reset_progress,
        color=req.color,
        position=req.position,
    )


@app.post("/api/epidemic/search")
async def api_epidemic_search(req: EpidemicSearchReq):
    return await orchestrator.execute_action({"tool": "search_epidemic_music", "query": req.query})


@app.post("/api/epidemic/play")
async def api_epidemic_play(req: EpidemicPlayReq):
    return await orchestrator.execute_action(
        {
            "tool": "play_epidemic_music",
            "query": req.query,
            "track_index": req.track_index,
            "volume": req.volume,
            "requested_by": req.requested_by,
        }
    )


@app.post("/api/epidemic/control")
async def api_epidemic_control(req: EpidemicControlReq):
    return await orchestrator.execute_action(
        {"tool": "control_epidemic_music", "action": req.action, "volume": req.volume}
    )


@app.post("/api/vision/inspect")
async def api_vision_inspect(req: VisionInspectReq):
    return await orchestrator.run_vision_check(question=req.question, label="manual")


@app.post("/api/action/exec")
async def api_action_exec(req: ActionExecReq):
    return await orchestrator.execute_action(req.action)


@app.post("/api/video/price")
async def api_video_price(req: VideoPriceReq):
    return await orchestrator.set_video_price(req.min_rub)


@app.get("/api/donation_rules")
async def api_get_donation_rules():
    return {
        "rules": orchestrator.rules_store.rules.to_dict(),
        "markdown": orchestrator.rules_store.rules.render_markdown(),
        "json_path": str(orchestrator.rules_store.json_path),
        "md_path": str(orchestrator.rules_store.md_path),
    }


@app.post("/api/donation_rules")
async def api_update_donation_rules(req: DonationRulesPatchReq):
    return await orchestrator.update_donation_rules(req.patch)


@app.get("/api/widget_styles")
async def api_get_widget_styles():
    return {"widget_styles": orchestrator.widget_styles_store.to_dict(), "path": str(orchestrator.widget_styles_store.path)}


@app.post("/api/widget_styles")
async def api_update_widget_styles(req: DonationRulesPatchReq):
    return await orchestrator.update_widget_styles(req.patch)


@app.post("/api/video/next")
async def api_video_next(req: VideoNextReq):
    return await orchestrator.execute_action({"tool": "play_next_video", "safe_preview": req.safe_preview})


@app.post("/api/video/skip")
async def api_video_skip():
    return await orchestrator.execute_action({"tool": "skip_current_video"})


@app.post("/api/context/compact")
async def api_context_compact():
    return await orchestrator.compact_context(reason="manual")


@app.post("/api/intake/connect")
async def api_intake_connect(req: IntakeConnectReq):
    res: dict[str, Any] = {}
    need_obs_scene = False
    need_obs_chat_only = False
    if req.da_token.strip():
        settings.da_token = req.da_token.strip()
        settings.save_env_var("DONATIONALERTS_TOKEN", settings.da_token)
        res["da_started"] = await da_client.start(settings.da_token)
        need_obs_scene = True
    if req.da_goal_url.strip():
        settings.da_goal_url = req.da_goal_url.strip()
        settings.save_env_var("DONATIONALERTS_GOAL_URL", settings.da_goal_url)
        res["da_goal_saved"] = True
        need_obs_scene = True
    if req.chat_widget_url.strip():
        settings.chat_widget_url = req.chat_widget_url.strip()
        settings.save_env_var("CHAT_WIDGET_URL", settings.chat_widget_url)
        res["chat_widget_saved"] = True
        need_obs_chat_only = True
    raw_yt = (req.youtube_video_id or req.youtube_channel or "").strip()
    if raw_yt:
        vid = extract_youtube_video_id(raw_yt)
        if vid:
            settings.youtube_video_id = vid
            settings.save_env_var("YOUTUBE_VIDEO_ID", vid)
            res["yt_video_id"] = vid
            res["yt_started"] = await yt_chat_client.start(vid)
            need_obs_chat_only = True
        else:
            # Treat as YouTube channel handle/URL for automatic live detection!
            settings.youtube_channel = raw_yt
            settings.save_env_var("YOUTUBE_CHANNEL", raw_yt)
            detected = await asyncio.to_thread(resolve_youtube_channel_live_id_sync, raw_yt)
            res["yt_channel"] = raw_yt
            res["yt_auto_detected_id"] = detected
            if detected:
                settings.youtube_video_id = detected
                res["yt_started"] = await yt_chat_client.start(detected)
                need_obs_chat_only = True
            else:
                res["yt_watching"] = await yt_chat_client.start_auto_channel(raw_yt)
    if obs.connected:
        if need_obs_scene:
            res["obs_scene"] = await obs.ensure_streamer_scene()
        elif need_obs_chat_only:
            res["obs_chat"] = await obs.update_stream_chat_source()
    await _broadcast_intake_status()
    await orchestrator.broadcast_status()
    return res


@app.post("/api/simulate/donation")
async def api_sim_donation(req: SimDonationReq):
    ev = DonationEvent(
        sender=req.sender,
        amount_rub=req.amount_rub,
        raw_amount=float(req.amount_rub),
        currency="RUB",
        message=req.message,
        urls=extract_urls(req.message),
    )
    await orchestrator.on_donation(ev)
    return {"ok": True, "donation": ev.to_dict()}


@app.post("/api/simulate/chat")
async def api_sim_chat(req: SimChatReq):
    msg = ChatMessage(author=req.author, text=req.text)
    await orchestrator.on_chat(msg)
    return {"ok": True}


@app.post("/api/tts/test")
async def api_tts_test(req: TestTTSReq):
    return await orchestrator.speak(req.text, emotion=req.emotion)


@app.post("/api/widget/set")
async def api_widget_set(req: WidgetTestReq):
    return await orchestrator.execute_action({"tool": "render_widget", "slot": req.slot, "html": req.html})


@app.post("/api/widgets/clear")
async def api_widgets_clear():
    await orchestrator.clear_all_custom_widgets()
    await orchestrator.log_event("widget", "Все самописные виджеты ИИ очищены вручную")
    await orchestrator.broadcast_status()
    return {"ok": True, "widgets": orchestrator.widgets}


@app.post("/api/music/play")
async def api_music_play(req: MusicPlayReq):
    res = await music.play_mood(req.mood)
    await orchestrator.broadcast_status()
    return res


@app.post("/api/music/stop")
async def api_music_stop():
    res = await music.stop()
    await orchestrator.broadcast_status()
    return res


@app.post("/api/music/volume")
async def api_music_volume(req: MusicVolumeReq):
    await music.set_volume(req.volume)
    return {"ok": True, "volume": music.volume}
