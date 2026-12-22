"""AI Streamer Console Launcher & CLI Control Utility.

Uses only Python standard library so `python cli.py run` and `python cli.py setup`
work on a cold start before `.venv` is even created.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
VENV_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DEFAULT_URL = f"http://127.0.0.1:{os.getenv('PORT', '8765')}"


def _api_request(base_url: str, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {path}: {err_body[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Сервер недоступен по адресу {base_url} ({exc.reason}). Запусти: python cli.py run") from exc


def _cmd_setup(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(ROOT / "scripts"))
    import setup_deps

    setup_argv: list[str] = []
    if args.check:
        setup_argv.append("--check")
    if args.install_all:
        setup_argv.append("--install-all")
    if args.dry_run:
        setup_argv.append("--dry-run")
    if args.simulate_missing:
        setup_argv.extend(["--simulate-missing", args.simulate_missing])
    return setup_deps.main(setup_argv)


def _cmd_run(args: argparse.Namespace) -> int:
    if not args.skip_setup:
        sys.path.insert(0, str(ROOT / "scripts"))
        import setup_deps

        setup_deps.run_interactive_setup()

    py = str(VENV_PYTHON) if VENV_PYTHON.exists() else sys.executable
    env = dict(os.environ)
    if args.streamer:
        env["ACTIVE_STREAMER"] = args.streamer
    if args.provider:
        env["PROVIDER_OVERRIDE"] = args.provider
    env["HOST"] = args.host
    env["PORT"] = str(args.port)

    dash_url = f"http://127.0.0.1:{args.port}/dashboard"
    print(f"[cli] Запуск AI Streamer ({args.host}:{args.port}) | Пульт: {dash_url}")
    if not args.no_browser:
        try:
            webbrowser.open(dash_url)
        except Exception:
            pass

    cmd = [py, "-m", "uvicorn", "src.server:app", "--host", args.host, "--port", str(args.port)]
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), env=env)
        return proc.returncode
    except KeyboardInterrupt:
        print("\n[cli] Остановлено пользователем (Ctrl+C).")
        return 0


def _cmd_control(args: argparse.Namespace) -> int:
    base = args.url
    cmd = args.command
    if cmd == "status":
        res = _api_request(base, "GET", "/api/status")
        st = res.get("status") or res
        prof = st.get("active_streamer") or st.get("streamer") or {}
        ctx = st.get("context") or {}
        obs = st.get("obs") or {}
        print(
            f"Стример: {prof.get('display_name', '?')} ({prof.get('id', '?')}) | "
            f"Статус: {'LIVE' if st.get('running') else 'PAUSED'} | "
            f"Донаты: {st.get('session_donations_rub', 0)} ₽ | "
            f"Контекст: ~{ctx.get('tokens', 0)} tok"
        )
        print(
            f"OBS: {'OK' if obs.get('connected') else 'OFF'} | "
            f"Браузер: {st.get('browser_mode', '?')} | "
            f"Заглушка: {'ON' if obs.get('panic_active') else 'OFF'}"
        )
        return 0
    if cmd == "start":
        res = _api_request(base, "POST", "/api/stream/start")
    elif cmd == "pause":
        res = _api_request(base, "POST", "/api/stream/pause")
    elif cmd == "reset":
        res = _api_request(base, "POST", "/api/stream/reset")
    elif cmd == "turn":
        res = _api_request(base, "POST", "/api/stream/trigger_turn")
    elif cmd == "skip":
        res = _api_request(base, "POST", "/api/video/skip")
    elif cmd == "compact":
        res = _api_request(base, "POST", "/api/context/compact")
    elif cmd == "streamer":
        payload: dict[str, Any] = {"streamer_id": args.name}
        if args.provider:
            payload["provider_override"] = args.provider
        res = _api_request(base, "POST", "/api/streamer/select", payload)
    elif cmd == "panic":
        res = _api_request(base, "POST", "/api/panic", {"enabled": args.state == "on"})
    elif cmd == "chat":
        res = _api_request(base, "POST", "/api/simulate/chat", {"author": args.author, "text": " ".join(args.text)})
    elif cmd == "donate":
        res = _api_request(
            base,
            "POST",
            "/api/simulate/donation",
            {"sender": args.sender, "amount_rub": args.amount, "message": " ".join(args.message)},
        )
    elif cmd == "connect":
        payload = {}
        if args.youtube:
            if args.youtube.startswith("@") or "youtube.com/@" in args.youtube:
                payload["youtube_channel"] = args.youtube
            else:
                payload["youtube_video_id"] = args.youtube
        if args.da_token:
            payload["da_token"] = args.da_token
        res = _api_request(base, "POST", "/api/intake/connect", payload)
    else:
        raise RuntimeError(f"Unknown command: {cmd}")

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="AI Streamer — консольный запуск, автоустановка компонентов и управление стримом",
    )
    parser.add_argument("--url", default=DEFAULT_URL, help=f"URL сервера AI Streamer (по умолчанию {DEFAULT_URL})")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Проверить и доустановить недостающие компоненты (холодный запуск)")
    p_setup.add_argument("--check", action="store_true", help="Только проверить статус компонентов")
    p_setup.add_argument("--install-all", action="store_true", help="Установить всё недостающее без вопросов")
    p_setup.add_argument("--dry-run", action="store_true", help="Показать план установки без скачивания")
    p_setup.add_argument("--simulate-missing", default="", help="Симуляция отсутствующих компонентов для теста")

    p_run = sub.add_parser("run", help="Запустить сервер AI Streamer в консоли")
    p_run.add_argument("--streamer", choices=("gemini", "claude", "gpt", "deepseek"), help="Выбрать стримера")
    p_run.add_argument("--provider", default="", help="Переопределить провайдер (например: mock, deepseek, gemini)")
    p_run.add_argument("--host", default="0.0.0.0", help="Хост (по умолчанию 0.0.0.0)")
    p_run.add_argument("--port", type=int, default=8765, help="Порт (по умолчанию 8765)")
    p_run.add_argument("--skip-setup", action="store_true", help="Пропустить проверку компонентов при старте")
    p_run.add_argument("--no-browser", action="store_true", help="Не открывать /dashboard в браузере автоматически")

    sub.add_parser("status", help="Показать текущее состояние стрима")
    sub.add_parser("start", help="Запустить эфир (таймер и автоходы ИИ)")
    sub.add_parser("pause", help="Поставить эфир на паузу")
    sub.add_parser("reset", help="Сбросить сессию на 90:00 и чистый контекст")
    sub.add_parser("turn", help="Сделать один ход ИИ прямо сейчас")
    sub.add_parser("skip", help="Пропустить текущее видео")
    sub.add_parser("compact", help="Принудительно сжать контекст ИИ")

    p_str = sub.add_parser("streamer", help="Переключить активного ИИ-стримера")
    p_str.add_argument("name", choices=("gemini", "claude", "gpt", "deepseek"))
    p_str.add_argument("--provider", default="", help="Опциональный provider_override (например: mock)")

    p_panic = sub.add_parser("panic", help="Включить/выключить заглушку OBS (PanicOverlay)")
    p_panic.add_argument("state", choices=("on", "off"))

    p_chat = sub.add_parser("chat", help="Отправить тестовое сообщение в чат")
    p_chat.add_argument("text", nargs="+", help="Текст сообщения")
    p_chat.add_argument("--author", default="ConsoleUser", help="Ник зрителя")

    p_don = sub.add_parser("donate", help="Отправить тестовый донат")
    p_don.add_argument("amount", type=int, help="Сумма в рублях")
    p_don.add_argument("message", nargs="+", help="Текст доната")
    p_don.add_argument("--sender", default="ConsoleDonor", help="Имя донатера")

    p_conn = sub.add_parser("connect", help="Подключить YouTube Live Chat и/или DonationAlerts")
    p_conn.add_argument("--youtube", default="", help="YouTube Video ID или @channel")
    p_conn.add_argument("--da-token", default="", help="Токен DonationAlerts")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "setup":
            return _cmd_setup(args)
        if args.command == "run":
            return _cmd_run(args)
        return _cmd_control(args)
    except Exception as exc:
        print(f"[cli] Ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
