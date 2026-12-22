"""Core automated tests for AI Streamer safety, leaderboard prompt, Piper TTS, and FastAPI server."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.config import StreamerProfile, settings
from src.orchestrator import build_competitors_brief
from src.safety import (
    analyze_metadata_for_copyright,
    extract_urls,
    is_allowed_document_url,
    validate_donation_url,
)
from src.server import app
from src.tts_piper import PiperTTS


def test_donation_url_whitelist_allows_yt_tt_ig():
    assert validate_donation_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ").allowed is True
    assert validate_donation_url("https://youtu.be/dQw4w9WgXcQ").platform == "youtube"
    assert validate_donation_url("https://www.tiktok.com/@user/video/123456").platform == "tiktok"
    assert validate_donation_url("https://vm.tiktok.com/ZM8abc123/").allowed is True
    assert validate_donation_url("https://www.instagram.com/reel/Cxyz123/").platform == "instagram"


def test_donation_url_whitelist_blocks_other_domains_and_redirects():
    assert validate_donation_url("https://evil.example.com/phish").allowed is False
    assert validate_donation_url("https://www.youtube.com/redirect?q=https://evil.com").allowed is False
    assert validate_donation_url("https://www.instagram.com/linkshim/?u=https://evil.com").allowed is False
    assert validate_donation_url("file:///C:/Windows/win.ini").allowed is False
    assert validate_donation_url("javascript:alert(1)").allowed is False


def test_document_navigation_guard():
    origins = {"http://127.0.0.1:8765"}
    assert is_allowed_document_url("https://www.youtube.com/watch?v=abc", origins) is True
    assert is_allowed_document_url("https://music.youtube.com/watch?v=abc", origins) is False
    assert is_allowed_document_url("https://www.epidemicsound.com/music/search/?term=lofi", origins) is True
    assert is_allowed_document_url("https://login.epidemicsound.com/u/login", origins) is True
    assert is_allowed_document_url("https://accounts.google.com/o/oauth2/auth", origins) is True
    assert is_allowed_document_url("http://127.0.0.1:8765/pages/tierlist.html", origins) is True
    assert is_allowed_document_url("http://127.0.0.1:8765/dashboard", origins) is False
    # Extended streamer whitelist
    assert is_allowed_document_url("https://google.com/search?q=test", origins) is True
    assert is_allowed_document_url("https://ru.wikipedia.org/wiki/Python", origins) is True
    assert is_allowed_document_url("https://vk.com/video", origins) is True
    assert is_allowed_document_url("https://strawpoll.com/polls/123", origins) is True
    # Unknown / phishing / local protocols stay blocked
    assert is_allowed_document_url("https://evil.example.com/phish", origins) is False
    assert is_allowed_document_url("https://web.telegram.org/", origins) is False
    # Viewer donation URLs must still reject Epidemic Sound
    assert validate_donation_url("https://www.epidemicsound.com/track/123").allowed is False


def test_extract_urls():
    urls = extract_urls("Глянь https://youtu.be/abc123, а потом https://evil.ru/bad!")
    assert urls == ["https://youtu.be/abc123", "https://evil.ru/bad"]


def test_copyright_metadata_detector():
    from src.safety import is_music_search_query

    # Official VEVO / UMG clip -> must block
    risky = analyze_metadata_for_copyright(
        {
            "webpage_url": "https://www.youtube.com/watch?v=test1",
            "title": "Artist - Hit Song (Official Music Video)",
            "channel": "ArtistVEVO",
            "categories": ["Music"],
            "track": "Hit Song",
            "artist": "Artist",
            "description": "Provided to YouTube by Universal Music Group",
            "duration": 210,
        }
    )
    assert risky.copyright_risk is True
    assert len(risky.risk_reasons) >= 2

    # Even NCS / fan reuploads on YouTube are BLOCKED (music ONLY on Epidemic Sound!)
    ncs_on_yt = analyze_metadata_for_copyright(
        {
            "webpage_url": "https://www.youtube.com/watch?v=test2",
            "title": "Elektronomia - Sky High [NCS Release]",
            "channel": "NoCopyrightSounds",
            "categories": ["Music"],
            "description": "Free Download / Stream",
            "duration": 230,
        }
    )
    assert ncs_on_yt.copyright_risk is True

    fan_reupload = analyze_metadata_for_copyright(
        {
            "webpage_url": "https://www.youtube.com/watch?v=test2b",
            "title": "Игорь Вихорьков - Главный трек (Slowed + Reverb ремикс)",
            "channel": "ВасяПерезаливы",
            "categories": ["Entertainment"],
            "description": "",
            "duration": 160,
        }
    )
    assert fan_reupload.copyright_risk is True

    # Music search queries on YouTube must be blocked
    assert is_music_search_query("Игорь Вихорьков слушать") is True
    assert is_music_search_query("phonk mix 2026") is True
    assert is_music_search_query("смешная нарезка CS2") is False

    # Gaming meme video -> safe
    meme = analyze_metadata_for_copyright(
        {
            "webpage_url": "https://www.youtube.com/watch?v=test3",
            "title": "Смешная нарезка CS2",
            "channel": "MemeChannel",
            "categories": ["Gaming"],
            "description": "Подпишись на канал",
            "duration": 45,
        }
    )
    assert meme.copyright_risk is False
    assert meme.age_restricted is False


def test_competition_brief_matches_user_scenario():
    streamers = {
        "gemini": StreamerProfile("gemini", "Gemini", "gemini", "irina", streamed=False, donations_rub=0),
        "claude": StreamerProfile("claude", "Claude", "cursor-claude", "dmitri", streamed=False, donations_rub=0),
        "gpt": StreamerProfile("gpt", "ChatGPT", "gpt", "denis", streamed=False, donations_rub=0),
        "deepseek": StreamerProfile("deepseek", "DeepSeek", "deepseek", "ruslan", streamed=False, donations_rub=0),
    }
    first_brief = build_competitors_brief("gemini", streamers)
    assert "ещё не стримили" in first_brief
    assert "Claude" in first_brief and "ChatGPT" in first_brief and "DeepSeek" in first_brief

    streamers["claude"].streamed = True
    streamers["claude"].donations_rub = 15500
    streamers["gpt"].streamed = True
    streamers["gpt"].donations_rub = 23800
    third_brief = build_competitors_brief("gemini", streamers)
    assert "15 500" in third_brief
    assert "23 800" in third_brief
    assert "DeepSeek ещё не стримил" in third_brief


def test_piper_tts_synthesizes_real_wav():
    if not (settings.tts_dir / "voices" / "ru_RU-irina-medium.onnx").exists():
        pytest.skip("Piper voice file not present")
    tts = PiperTTS()
    profile = settings.get_streamer("gemini")
    clip = asyncio.run(tts.synthesize("Привет, чат! Проверка голоса Пайпер.", profile))
    assert clip.file_path.exists()
    assert clip.file_path.stat().st_size > 4000
    assert clip.duration_sec > 0.5


def test_fastapi_endpoints_and_mock_turn():
    client = TestClient(app)

    assert client.get("/dashboard").status_code == 200
    assert client.get("/vtuber").status_code == 200
    assert client.get("/overlay").status_code == 200
    assert client.get("/music-player").status_code == 200

    r = client.post("/api/streamer/select", json={"streamer_id": "gemini", "provider_override": "mock"})
    assert r.status_code == 200
    assert r.json()["active_streamer"]["id"] == "gemini"

    r_don = client.post(
        "/api/simulate/donation",
        json={"sender": "Тестер", "amount_rub": 777, "message": "Обогнать Клода!"},
    )
    assert r_don.status_code == 200

    r_turn = client.post("/api/stream/trigger_turn")
    assert r_turn.status_code == 200
    body = r_turn.json()
    assert body["ok"] is True
    assert len(body["say"]) > 5

    r_wid = client.post("/api/widget/set", json={"slot": "top_right", "html": "<div>Цель: 5000 ₽</div>"})
    assert r_wid.status_code == 200
    assert r_wid.json()["ok"] is True

    # Reset session so streamers.json and session stay clean
    client.post("/api/stream/reset")


def test_obs_edge_chrome_crop_detector():
    import io
    from PIL import Image
    from src.obs_controller import detect_edge_chrome_crop

    # 1. Clean 1920x1080 dark frame -> zero crop
    im_clean = Image.new("RGB", (1920, 1080), (24, 28, 38))
    buf = io.BytesIO()
    im_clean.save(buf, format="PNG")
    assert detect_edge_chrome_crop(buf.getvalue(), expected_w=1920, expected_h=1080) == {
        "cropLeft": 0,
        "cropRight": 0,
        "cropTop": 0,
        "cropBottom": 0,
    }

    # 2. Frame with 36px white bottom VirtualBox gutter + 32px leaked titlebar on top (1920x1148)
    im_bad = Image.new("RGB", (1920, 1148), (20, 24, 34))
    px = im_bad.load()
    for y in range(0, 32):
        for x in range(1920):
            px[x, y] = (32, 32, 32)
    for y in range(1112, 1148):
        for x in range(1920):
            px[x, y] = (248, 248, 248)
    buf2 = io.BytesIO()
    im_bad.save(buf2, format="PNG")
    crop = detect_edge_chrome_crop(buf2.getvalue(), expected_w=1920, expected_h=1080)
    assert crop["cropBottom"] == 36
    assert crop["cropTop"] == 32
    assert crop["cropLeft"] == 0 and crop["cropRight"] == 0


def test_streamer_prompt_and_new_tools():
    from src.server import orchestrator

    prompt = orchestrator._build_system_prompt()
    assert "90 минут" in prompt
    assert "safe_preview_url" in prompt
    assert "vision_inspect" in prompt
    assert "set_panic_overlay" in prompt
    assert "configure_donation_bar" in prompt
    assert "render_widget" in prompt
    assert "inspect_stream_view" in prompt
    assert "1920×1080" in prompt
    assert "По центру экрана идёт основной контент" in prompt
    assert "ПРОАКТИВНОСТЬ И ШОУ" in prompt
    assert "ДО 12 СЛОВ" in prompt
    assert '"say": ""' in prompt
    assert "ПОЛНАЯ СВОБОДА КООРДИНАТ" in prompt
    assert "Виджеты и баннеры" in prompt
    assert "open_custom_page" in prompt
    assert "Epidemic Sound" in prompt
    assert "play_epidemic_music" in prompt

    client = TestClient(app)
    client.post("/api/streamer/select", json={"streamer_id": "gemini", "provider_override": "mock"})

    # Test donation bar configuration tool
    r_bar = client.post(
        "/api/donation_bar",
        json={"enabled": True, "title": "Обгоняем Клода!", "target_rub": 10000, "position": "top_center"},
    )
    assert r_bar.status_code == 200
    bar = r_bar.json()["donation_bar"]
    assert bar["enabled"] is True
    assert bar["title"] == "Обгоняем Клода!"
    assert bar["target_rub"] == 10000

    # Verify highlight_chat is removed & AI chat message + panic toggle work via /api/action/exec
    r_hl = client.post(
        "/api/action/exec",
        json={"action": {"tool": "highlight_chat", "author": "Вася", "text": "Сделай калькулятор!"}},
    )
    assert r_hl.status_code == 200 and r_hl.json()["ok"] is False

    r_chat = client.post(
        "/api/action/exec",
        json={"action": {"tool": "send_chat_message", "text": "Щас сделаю, бро!"}},
    )
    assert r_chat.status_code == 200 and r_chat.json()["ok"] is False

    r_panic = client.post(
        "/api/action/exec",
        json={"action": {"tool": "set_panic_overlay", "enabled": True}},
    )
    assert r_panic.status_code == 200 and r_panic.json()["panic"] is True

    # Test check_url blocks unsafe domains
    r_chk = client.post(
        "/api/action/exec",
        json={"action": {"tool": "check_url", "url": "https://evil.example.com/bad"}},
    )
    assert r_chk.status_code == 200 and r_chk.json()["allowed"] is False

    # Test overlay HTML contains split-corner HUD elements (top-left streamer+timer, top-right leaderboard, 'ещё не стримил')
    overlay_html = client.get("/overlay").text
    assert 'id="hud-streamer"' in overlay_html
    assert 'id="hud-leaderboard"' in overlay_html
    assert 'id="hud-logo"' in overlay_html
    assert 'id="hud-timer"' in overlay_html
    assert 'id="hud-board"' in overlay_html
    assert "Стримит:" in overlay_html
    assert "ещё не стримил" in overlay_html
    assert "<= 600" in overlay_html
    assert 'id="donation-goal-bar"' in overlay_html
    assert "display: none !important;" not in overlay_html

    # Clean up
    client.post("/api/panic", json={"enabled": False})
    client.post("/api/stream/reset")


def test_browser_file_lockdown_script_and_prefs(tmp_path):
    import json
    from src.browser_agent import _FILE_LOCKDOWN_INIT_JS, _write_locked_preferences

    assert "showOpenFilePicker" in _FILE_LOCKDOWN_INIT_JS
    assert "showSaveFilePicker" in _FILE_LOCKDOWN_INIT_JS
    assert "showDirectoryPicker" in _FILE_LOCKDOWN_INIT_JS
    assert 'input[type="file"]' in _FILE_LOCKDOWN_INIT_JS

    prof = tmp_path / "profile"
    empty = tmp_path / "empty"
    _write_locked_preferences(prof, empty)
    prefs = json.loads((prof / "Default" / "Preferences").read_text(encoding="utf-8"))
    assert prefs["download"]["prompt_for_download"] is False
    assert prefs["selectfile"]["last_directory"] == str(empty.resolve())
    assert prefs["profile"]["default_content_setting_values"]["file_system_read_guard"] == 2
    assert prefs["profile"]["default_content_setting_values"]["file_system_write_guard"] == 2


def test_obs_deduplicate_removes_duplicates_and_legacy():
    from types import SimpleNamespace
    from src.obs_controller import OBSController

    removed = []

    class FakeClient:
        def get_scene_item_list(self, name):
            return SimpleNamespace(
                scene_items=[
                    {"sourceName": "AI_Browser", "sceneItemId": 1},
                    {"sourceName": "AI_Browser", "sceneItemId": 8},
                    {"sourceName": "AI_VTuber", "sceneItemId": 4},
                    {"sourceName": "AI_VTuber", "sceneItemId": 7},
                    {"sourceName": "AI_Music", "sceneItemId": 5},
                    {"sourceName": "PanicOverlay", "sceneItemId": 6},
                ]
            )

        def remove_scene_item(self, scene_name, item_id):
            removed.append((scene_name, item_id))

    ctrl = OBSController()
    ctrl._client = FakeClient()
    kept = ctrl._deduplicate_scene_sync("AI_Streamer")
    assert kept == {"AI_Browser": 1, "AI_VTuber": 4, "PanicOverlay": 6}
    assert ("AI_Streamer", 8) in removed
    assert ("AI_Streamer", 7) in removed
    assert ("AI_Streamer", 5) in removed


def test_video_donation_queue_threshold_and_whisper_window(monkeypatch):
    from src.events_intake import DonationEvent
    from src.safety import MediaInspection
    from src.server import orchestrator
    from src.video_whisper import TranscriptSegment, VideoTranscript

    asyncio.run(orchestrator.reset_session())
    assert orchestrator.video_min_rub == 100

    async def fake_inspect(url: str, timeout: float = 8.0):
        return MediaInspection(
            ok=True,
            url=url,
            title="Смешная нарезка CS2",
            channel="MemeChannel",
            duration_sec=90,
            copyright_risk=False,
            age_restricted=False,
        )

    monkeypatch.setattr("src.orchestrator.inspect_media_url", fake_inspect)
    monkeypatch.setattr(orchestrator.whisper, "ensure_transcribing", lambda url: "pending")

    # 1. Donation below 100 RUB default threshold -> NOT queued
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent(
                sender="Жмот",
                amount_rub=50,
                raw_amount=50,
                currency="RUB",
                message="Глянь https://youtu.be/below100",
                urls=["https://youtu.be/below100"],
            )
        )
    )
    assert len(orchestrator.video_queue) == 0
    assert orchestrator.donations_history[-1]["url_reports"][0]["below_threshold"] is True

    # 2. Donation >= 100 RUB -> queued as #1
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent(
                sender="Щедрый",
                amount_rub=150,
                raw_amount=150,
                currency="RUB",
                message="Смотри https://youtu.be/ok150",
                urls=["https://youtu.be/ok150"],
            )
        )
    )
    assert len(orchestrator.video_queue) == 1
    assert orchestrator.video_queue[0]["sender"] == "Щедрый"

    # 3. AI raises threshold to 300 RUB -> 200 RUB rejected, 500 RUB queued as #2
    asyncio.run(orchestrator.execute_action({"tool": "set_video_price", "min_rub": 300}))
    assert orchestrator.video_min_rub == 300
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent(
                sender="Второй",
                amount_rub=200,
                raw_amount=200,
                currency="RUB",
                message="https://youtu.be/low200",
                urls=["https://youtu.be/low200"],
            )
        )
    )
    assert len(orchestrator.video_queue) == 1

    asyncio.run(
        orchestrator.on_donation(
            DonationEvent(
                sender="Мажор",
                amount_rub=500,
                raw_amount=500,
                currency="RUB",
                message="https://youtu.be/high500",
                urls=["https://youtu.be/high500"],
            )
        )
    )
    assert len(orchestrator.video_queue) == 2

    # 4. Whisper timestamped window pulls exact current speech
    tr = VideoTranscript(
        url="https://youtu.be/ok150",
        status="ready",
        language="ru",
        segments=[
            TranscriptSegment(2.0, 6.0, "Всем привет на канале!"),
            TranscriptSegment(18.0, 23.5, "Смотрите какой жёсткий клатч 1 в 5!"),
            TranscriptSegment(45.0, 50.0, "Подписывайтесь!"),
        ],
    )
    win = tr.get_window(current_sec=24.0, lookback_sec=10.0)
    assert "клатч 1 в 5" in win["now"]
    assert "Подписывайтесь" not in win["now"]

    asyncio.run(orchestrator.reset_session())


def test_scheduler_intervals_and_100k_context_compact():
    from src.events_intake import ChatMessage
    from src.llm_providers import make_llm
    from src.server import orchestrator

    asyncio.run(orchestrator.reset_session())
    asyncio.run(orchestrator.select_streamer("gemini", "mock"))
    mock_llm = make_llm("mock")
    mock_llm.received_prompts.clear()
    mock_llm.reset_count = 0

    # --- Scheduler rules: always 5s (both normal and watching video), chat wakes after 15+s silence ---
    orchestrator._last_turn_at = 100.0
    orchestrator._last_watching_video = False
    assert orchestrator._decide_next_trigger(104.0) is None
    assert orchestrator._decide_next_trigger(105.0) == "periodic_tick"

    # Watching video -> every 5s
    orchestrator._last_watching_video = True
    assert orchestrator._decide_next_trigger(104.0) is None
    assert orchestrator._decide_next_trigger(105.0) == "watching_video"
    orchestrator._last_watching_video = False

    # Chat silence >= 15s wakes immediately ONCE; rapid 2nd chat does NOT wake
    orchestrator._last_chat_received_at = 0.0
    asyncio.run(orchestrator.on_chat(ChatMessage(author="Аня", text="Привет!")))
    assert orchestrator._decide_next_trigger(102.0) == "chat_quiet_wakeup"
    asyncio.run(orchestrator.on_chat(ChatMessage(author="Петя", text="Ещё сообщение сразу")))
    assert orchestrator._decide_next_trigger(103.0) is None

    # --- Persistent context + 100k auto-compact with one-shot 500-token memory ---
    r1 = asyncio.run(orchestrator.run_turn("periodic_tick"))
    r2 = asyncio.run(orchestrator.run_turn("periodic_tick"))
    assert r1["ok"] and r2["ok"]
    assert mock_llm.reset_count == 0
    assert "compacted_memory" not in mock_llm.received_prompts[-1]

    # Push context over 100,000 tokens -> next turn MUST compact, reset session, and send compacted_memory ONCE!
    orchestrator.context_tokens = 105_000
    r3 = asyncio.run(orchestrator.run_turn("periodic_tick"))
    assert r3["ok"]
    assert mock_llm.reset_count == 1
    assert orchestrator.context_compactions == 1
    assert "compacted_memory" in mock_llm.received_prompts[-1]
    assert orchestrator.pending_compact_memory == ""

    # Turn after that MUST NOT send compacted_memory again!
    r4 = asyncio.run(orchestrator.run_turn("periodic_tick"))
    assert r4["ok"]
    assert "compacted_memory" not in mock_llm.received_prompts[-1]

    asyncio.run(orchestrator.reset_session())


def test_ai_editable_donation_rules_modes_and_persistence(monkeypatch):
    from src.events_intake import DonationEvent
    from src.safety import MediaInspection
    from src.server import orchestrator

    asyncio.run(orchestrator.reset_session())

    async def fake_inspect(url: str, timeout: float = 8.0):
        dur = 600 if "long" in url else 90
        return MediaInspection(
            ok=True,
            url=url,
            title="Длинный фильм" if dur > 300 else "Короткий мем",
            channel="MemeChannel",
            duration_sec=dur,
            copyright_risk=False,
            age_restricted=False,
        )

    monkeypatch.setattr("src.orchestrator.inspect_media_url", fake_inspect)
    monkeypatch.setattr(orchestrator.whisper, "ensure_transcribing", lambda url: "pending")

    # 1. AI sets custom rules: short 100 RUB, long (>5m) 1000 RUB, paid skip 300 RUB, custom markdown
    res = asyncio.run(
        orchestrator.execute_action(
            {
                "tool": "update_donation_rules",
                "video_min_rub": 100,
                "long_video_threshold_sec": 300,
                "long_video_min_rub": 1000,
                "skip_video_rub": 300,
                "queue_mode": "highest_first",
                "custom_rules_md": "100₽ короткое, 1000₽ длинное, 300₽ скип!",
            }
        )
    )
    assert res["ok"] is True
    assert orchestrator.rules_store.json_path.exists()
    assert orchestrator.rules_store.md_path.exists()
    assert "1000₽ длинное" in orchestrator.rules_store.md_path.read_text(encoding="utf-8")

    # Long video (600s) with 400 RUB -> below 1000 RUB threshold!
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Вася", 400, 400, "RUB", "https://youtu.be/long1", ["https://youtu.be/long1"])
        )
    )
    assert len(orchestrator.video_queue) == 0
    assert orchestrator.donations_history[-1]["url_reports"][0]["required_rub"] == 1000

    # Short video with 150 RUB then short video with 800 RUB -> highest_first puts 800 RUB first!
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Аня", 150, 150, "RUB", "https://youtu.be/short1", ["https://youtu.be/short1"])
        )
    )
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Богач", 800, 800, "RUB", "https://youtu.be/short2", ["https://youtu.be/short2"])
        )
    )
    assert [v["sender"] for v in orchestrator.video_queue] == ["Богач", "Аня"]

    # Paid skip donation >= 300 RUB with keyword 'скип'
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Скипер", 350, 350, "RUB", "Скип эту скукоту!", [])
        )
    )
    assert orchestrator.donations_history[-1]["skip_requested"] is True

    # 2. Override mode: new video overrides current_video immediately at front of queue
    orchestrator.current_video = {"id": 99, "title": "Старое видео", "amount_rub": 200, "url": "https://youtu.be/old"}
    asyncio.run(
        orchestrator.execute_action(
            {"tool": "update_donation_rules", "queue_mode": "override", "outbid_enabled": True, "outbid_min_step_rub": 100}
        )
    )
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Перебила", 500, 500, "RUB", "https://youtu.be/short3", ["https://youtu.be/short3"])
        )
    )
    assert orchestrator.donations_history[-1]["url_reports"][0]["override_current"] is True
    assert orchestrator.video_queue[0]["sender"] == "Перебила"

    # 3. Auction mode accumulates bids per video lot in donation_rules.json
    asyncio.run(
        orchestrator.execute_action(
            {"tool": "update_donation_rules", "queue_mode": "auction", "auction_active": True, "auction_title": "Битва видосов"}
        )
    )
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Фан1", 300, 300, "RUB", "https://youtu.be/short_auc", ["https://youtu.be/short_auc"])
        )
    )
    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Фан2", 700, 700, "RUB", "https://youtu.be/short_auc", ["https://youtu.be/short_auc"])
        )
    )
    lots = orchestrator.rules_store.rules.auction_lots
    assert len(lots) == 1 and lots[0]["total_rub"] == 1000

    asyncio.run(orchestrator.reset_session())


def test_anti_obfuscation_moderation_video_rejection_and_widget_styles(monkeypatch):
    from src.events_intake import DonationEvent
    from src.moderation import check_text_banwords, check_video_metadata_safety
    from src.safety import analyze_metadata_for_copyright
    from src.server import orchestrator

    # 1. Anti-obfuscation banword catches leetspeak, homoglyphs, dots, spaces, repeats
    assert check_text_banwords("Привет, отличный стрим!").blocked is False
    assert check_text_banwords("н.1.г.г.е.р").blocked is True
    assert check_text_banwords("n!gg3rrr").blocked is True
    assert check_text_banwords("п 1 д 0 р а с").blocked is True

    # 2. Pre-open video metadata check rejects dangerous titles BEFORE opening browser!
    bad_vid = analyze_metadata_for_copyright(
        {
            "webpage_url": "https://www.youtube.com/watch?v=bad123",
            "title": "Жесть убийство ниггера без цензуры",
            "channel": "TrollChannel",
            "categories": ["Entertainment"],
            "description": "",
            "duration": 60,
        }
    )
    assert bad_vid.unsafe_content is True
    assert check_video_metadata_safety("Смешной кот прыгает", "CatTV").blocked is False

    # 3. Donation with banword is censored for AI & unsafe video is NOT queued (native DonationAlerts handles alert/TTS)
    asyncio.run(orchestrator.reset_session())

    async def fake_inspect_bad(url: str, timeout: float = 8.0):
        return bad_vid

    monkeypatch.setattr("src.orchestrator.inspect_media_url", fake_inspect_bad)

    asyncio.run(
        orchestrator.on_donation(
            DonationEvent("Тролль", 500, 500, "RUB", "Скажи н1ггер https://youtu.be/bad123", ["https://youtu.be/bad123"])
        )
    )
    assert orchestrator.donations_history[-1]["banword_blocked"] is True
    assert "скрыто" in orchestrator.donations_history[-1]["message"]
    assert len(orchestrator.video_queue) == 0
    assert orchestrator.donations_history[-1]["url_reports"][0]["unsafe_content"] is True

    # Verify our custom donation alert popup is removed from /overlay (DonationAlerts only!)
    overlay_html = TestClient(app).get("/overlay").text
    assert 'id="donation-alert"' not in overlay_html

    # 4. AI customizes native OBS DonationAlerts CSS/position & live chat widget
    wres = asyncio.run(
        orchestrator.execute_action(
            {
                "tool": "configure_stream_widgets",
                "donationalerts_obs": {"accent_color": "#22c55e", "font_size": 26, "pos_x": 420, "pos_y": 50},
                "chat_widget": {"enabled": True, "position": "top_left", "font_size": 18, "author_color": "#f59e0b"},
            }
        )
    )
    assert wres["ok"] is True
    ws = orchestrator.widget_styles_store.to_dict()
    assert ws["donationalerts_obs"]["accent_color"] == "#22c55e"
    assert ws["donationalerts_obs"]["font_size"] == 26
    assert ws["chat_widget"]["enabled"] is False  # Legacy text chat stays disabled over native Stream_Chat
    assert ws["chat_widget"]["font_size"] == 18

    orchestrator.widget_styles_store.reset()
    asyncio.run(orchestrator.reset_session())


def test_da_eio3_frame_parsing_and_reset_donations_endpoint():
    import json
    from src.events_intake import parse_eio3_donation_frame
    from src.obs_controller import DESIRED_LAYER_ORDER, OBSController
    from src.server import orchestrator

    # 1. Engine.IO v3 frame with stringified JSON payload (standard DonationAlerts format)
    inner = json.dumps(
        {
            "id": 9991,
            "alert_type": "1",
            "username": "ТестЗритель",
            "amount": "250.00",
            "currency": "RUB",
            "message": "Тестовый донат с DA!",
        },
        ensure_ascii=False,
    )
    frame_str = "42" + json.dumps(["donation", inner], ensure_ascii=False)
    ev1 = parse_eio3_donation_frame(frame_str)
    assert ev1 is not None
    assert ev1.sender == "ТестЗритель"
    assert ev1.amount_rub == 250
    assert ev1.message == "Тестовый донат с DA!"

    # 2. Engine.IO v3 frame with dict payload and missing alert_type (test alert variant)
    frame_dict = "42" + json.dumps(
        ["donation", {"username": "AnonTest", "amount": 5, "currency": "USD", "message": "Go!"}]
    )
    ev2 = parse_eio3_donation_frame(frame_dict)
    assert ev2 is not None
    assert ev2.sender == "AnonTest"
    assert ev2.amount_rub == 475

    # 3. Non-donation frames cleanly ignored
    assert parse_eio3_donation_frame("3") is None
    assert parse_eio3_donation_frame('42["update-user",{}]') is None

    # 4. POST /api/donations/reset clears donations without resetting elapsed_sec
    client = TestClient(app)
    asyncio.run(orchestrator.reset_session())
    orchestrator.elapsed_sec = 420.0
    client.post("/api/simulate/donation", json={"sender": "Тестер", "amount_rub": 500, "message": "Тест"})
    assert orchestrator.session_donations_rub == 500
    assert len(orchestrator.donor_totals) == 1

    r_reset = client.post("/api/donations/reset")
    assert r_reset.status_code == 200
    st = r_reset.json()
    assert st["session_donations_rub"] == 0
    assert st["top_donors"] == []
    assert st["video_queue"] == []
    assert st["elapsed_sec"] == 420  # Timer preserved!

    # 5. OBS desired layers include DonationAlerts_Goal and calibration enforces OBS_BOUNDS_SCALE_OUTER
    assert "DonationAlerts_Goal" in DESIRED_LAYER_ORDER
    captured_transforms = []

    class FakeObsClient:
        def get_scene_item_transform(self, scene_name, item_id):
            from types import SimpleNamespace

            return SimpleNamespace(scene_item_transform={"sourceWidth": 2560, "sourceHeight": 1528})

        def get_source_screenshot(self, **_kw):
            raise RuntimeError("skip screenshot")

        def set_scene_item_transform(self, scene_name, item_id, transform):
            captured_transforms.append(transform)

    ctrl = OBSController()
    ctrl._client = FakeObsClient()
    ctrl._calibrate_browser_transform_sync("AI_Streamer", 1, 1920.0, 1080.0)
    assert captured_transforms and captured_transforms[0]["boundsType"] == "OBS_BOUNDS_SCALE_OUTER"
    assert captured_transforms[0]["boundsAlignment"] == 4

    # 6. Dashboard HTML contains reset donations button, clear widgets button, stream URL input & DA Goal URL input
    dash_html = client.get("/dashboard").text
    assert "resetTestDonations()" in dash_html
    assert "clearAiWidgets()" in dash_html
    assert 'id="yt-live-url"' in dash_html
    assert 'id="da-goal-url"' in dash_html
    assert 'id="chip-yt"' in dash_html
    assert 'id="chat-highlight"' not in client.get("/overlay").text

    # 6a. Subtitles parser (json3 & vtt) returns ONLY synchronized playback window (never full video!)
    from src.video_whisper import VideoTranscript, parse_json3_subtitles, parse_vtt_subtitles

    sample_json3 = json.dumps(
        {
            "events": [
                {"tStartMs": 1000, "dDurationMs": 3000, "segs": [{"utf8": "Всем привет это начало"}]},
                {"tStartMs": 45000, "dDurationMs": 4000, "segs": [{"utf8": "А вот главный прикол на 45 секунде"}]},
                {"tStartMs": 120000, "dDurationMs": 3000, "segs": [{"utf8": "Конец ролика через две минуты"}]},
            ]
        }
    )
    segs_j3 = parse_json3_subtitles(sample_json3)
    tr = VideoTranscript(url="https://youtu.be/test", status="ready", language="ru", segments=segs_j3)
    win = tr.get_window(current_sec=48.0, lookback_sec=12.0)
    assert "45 секунде" in win["now"]
    assert "начало" not in win["now"]
    assert "Конец ролика" not in win["now"]

    sample_vtt = "WEBVTT\n\n00:00:10.000 --> 00:00:13.500\nПервая фраза\n\n00:01:05.000 --> 00:01:09.000\nВторая фраза\n"
    segs_vtt = parse_vtt_subtitles(sample_vtt)
    assert len(segs_vtt) == 2 and segs_vtt[1].start == 65.0

    # 6b. YouTube chat link expander recovers full URLs instead of YouTube's truncated '...' text
    from src.browser_agent import DEFAULT_EPIDEMIC_VOLUME, DEFAULT_VIDEO_VOLUME
    from src.events_intake import expand_youtube_chat_run

    assert (
        expand_youtube_chat_run(
            {
                "text": "https://www.youtube.com/watch?...",
                "navigationEndpoint": {"watchEndpoint": {"videoId": "dQw4w9WgXcQ"}},
            }
        )
        == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert (
        expand_youtube_chat_run(
            {
                "text": "https://tiktok.com/...",
                "navigationEndpoint": {
                    "urlEndpoint": {
                        "url": "https://www.youtube.com/redirect?event=live_chat&q=https%3A%2F%2Fwww.tiktok.com%2F%40user%2Fvideo%2F12345"
                    }
                },
            }
        )
        == "https://www.tiktok.com/@user/video/12345"
    )
    assert abs(DEFAULT_EPIDEMIC_VOLUME - 0.02) < 0.005  # 2% background music default
    assert abs(DEFAULT_VIDEO_VOLUME - 0.20) < 0.005  # 20% video volume default

    # 6b. POST /api/widgets/clear clears AI widgets manually
    client.post("/api/widget/set", json={"slot": "top_left", "html": "<div>Тест</div>"})
    assert orchestrator.widgets["top_left"] != ""
    r_clr = client.post("/api/widgets/clear")
    assert r_clr.status_code == 200 and r_clr.json()["ok"] is True
    assert all(v == "" for v in orchestrator.widgets.values())

    # 7. YouTube Video ID extractor + channel live URL normalizer
    from src.events_intake import extract_youtube_video_id, normalize_youtube_channel_live_url

    assert extract_youtube_video_id("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://youtube.com/live/dQw4w9WgXcQ?feature=share") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("https://studio.youtube.com/video/dQw4w9WgXcQ/livestreaming") == "dQw4w9WgXcQ"
    assert extract_youtube_video_id("@mychannel") == ""
    assert normalize_youtube_channel_live_url("@mychannel") == "https://www.youtube.com/@mychannel/live"

    # 8. Custom AI widgets clear automatically on finish_and_save_result() (without mutating production streamers.json!)
    from src.config import settings as cfg_settings

    orig_save = cfg_settings.save_streamers
    cfg_settings.save_streamers = lambda: None  # type: ignore[method-assign]
    try:
        client.post("/api/widget/set", json={"slot": "top_left", "html": "<div>Прайс</div>"})
        assert orchestrator.widgets["top_left"] != ""
        asyncio.run(orchestrator.finish_and_save_result())
        assert all(v == "" for v in orchestrator.widgets.values())
    finally:
        cfg_settings.save_streamers = orig_save  # type: ignore[method-assign]
        cfg_settings.load_streamers()

    # 9. Stream duration & leaderboard visibility endpoints
    r_dur = client.post("/api/stream/duration", json={"duration_minutes": 45})
    assert r_dur.status_code == 200 and r_dur.json()["duration_sec"] == 45 * 60
    r_lb = client.post("/api/leaderboard/visibility", json={"enabled": False})
    assert r_lb.status_code == 200 and r_lb.json()["leaderboard_enabled"] is False
    # Restore defaults
    client.post("/api/stream/duration", json={"duration_minutes": 90})
    client.post("/api/leaderboard/visibility", json={"enabled": True})

    asyncio.run(orchestrator.reset_session())
