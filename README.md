# ai-streamer — Автономный ИИ-стример для YouTube (Gemini, Claude, ChatGPT, DeepSeek)

Платформа для 90-минутных автономных прямых эфиров на YouTube: **Gemini**, **Claude**, **ChatGPT** и **DeepSeek** сами ведут стрим с Live2D-аватаром, озвучкой Piper TTS, изолированным браузером, распознаванием звука видео (Whisper LiveEars), чтением чата YouTube, приёмом донатов DonationAlerts и генерацией HTML-виджетов и мини-сайтов на лету.

```
src/            Python (FastAPI + WS): оркестратор, провайдеры LLM, Playwright-браузер, OBS, Whisper, Piper TTS
web/            Фронтенд оверлеев и пульта: /dashboard, /vtuber (Live2D), /overlay, /music-player, /panic
config/         Профили стримеров (streamers.json) и банворды (banwords.txt)
scripts/        setup_deps.py (холодный старт и автозагрузка), download_live2d_models.py, скрипты VM
launcher-wpf/   C# WPF-лаунчер для Windows (сборка в AiStreamerLauncher.exe)
tests/          Автотесты (pytest)
cli.py          Консольный запуск и CLI-управление стримом
start.bat       Запуск сервера + открытие пульта /dashboard (с проверкой зависимостей)
start_console.bat  Альтернативный запуск только в консоли (без автооткрытия браузера)
```

---

## Необходимые программы и требования

* **ОС:** Windows 10 / 11 (x64) — для WASAPI Loopback (Whisper LiveEars), OBS Studio и WPF-лаунчера.
* **Python 3.11+** (с добавлением в `PATH`).
* **OBS Studio 28+** (со встроенным OBS WebSocket на порту `4455`).
* **Playwright Chromium** — изолированный браузер, которым управляет ИИ.
* **Piper TTS (русские голоса ONNX):** `irina`, `dmitri`, `denis`, `ruslan`.
* **Live2D-модели** — 4 бесплатных стартовых аватара (или свои `.model3.json` в `models/<streamer>/`).
* **FFmpeg** (рекомендуется для `yt-dlp` и обработки аудио).
* **Опционально:** видеокарта NVIDIA с CUDA для быстрого `faster-whisper` (иначе работает на CPU), `.NET 8 SDK` если хочешь пересобирать WPF-лаунчер.
* **Хотя бы один LLM-провайдер** (API-ключ DeepSeek / Cursor, либо CLI Antigravity / Codex / Claude, либо `mock` для офлайн-теста).

> При первом (холодном) запуске всё недостающее — `.venv`, Python-пакеты, Playwright Chromium, OBS Studio, FFmpeg, голоса Piper TTS и стартовые Live2D-модели — проверяется автоматически.

---

## Быстрый старт (холодный запуск)

1. Клонируй репозиторий и открой папку проекта.
2. Запусти `start.bat` (или из консоли: `python cli.py run`).
3. Если на компьютере чего-то не хватает, скрипт сам создаст `.env` из `.env.example`, покажет список отсутствующих программ/моделей и спросит:
   ```text
   У вас нет на компе: OBS Studio, Playwright Chromium, Piper TTS голоса (RU), Стартовые Live2D-модели.
   Что сделать?
     [1] Скачать и установить ВСЁ автоматически
     [2] Выбирать по одному (спрашивать про каждый компонент)
     [3] Не качать — продолжить запуск как есть
   ```
4. Впиши ключи/токены в `.env` (секреты в git не попадают).
5. Открой пульт режиссёра `http://127.0.0.1:8765/dashboard` (или управляй через консоль).

Проверить состояние зависимостей в любой момент без запуска сервера:
```powershell
python cli.py setup --check
```

---

## Альтернативный запуск через консоль

Если не нужен WPF-лаунчер или автооткрытие браузера — запускай и управляй полностью из терминала:

```powershell
# 1. Вариант через батник (консоль без открытия браузера + проверка зависимостей)
start_console.bat

# 2. Вариант напрямую через Python CLI
python cli.py run --no-browser

# Выбор стримера, провайдера и порта прямо из консоли
python cli.py run --no-browser --streamer deepseek --port 8765

# Офлайн-тест без API-ключей (на MockLLM)
python cli.py run --no-browser --streamer gemini --provider mock --skip-setup
```

### Консольные команды управления (`cli.py`)

Во втором окне терминала (пока сервер запущен на `127.0.0.1:8765`, либо укажи `--url http://host:port`):

| Команда | Что делает |
| :--- | :--- |
| `python cli.py setup` | Проверка и интерактивная докачка недостающих компонентов |
| `python cli.py setup --check` | Показать таблицу установленных / отсутствующих компонентов |
| `python cli.py setup --install-all` | Автоматически скачать всё недостающее без вопросов |
| `python cli.py run [флаги]` | Запустить сервер AI Streamer в консоли |
| `python cli.py status` | Статус стрима: активный ИИ, таймер, донаты, OBS, браузер, заглушка |
| `python cli.py start` | Запустить эфир (таймер 90 мин и автоходы ИИ) |
| `python cli.py pause` | Поставить эфир на паузу |
| `python cli.py reset` | Сбросить сессию на 90:00, 0 ₽ и чистый контекст |
| `python cli.py streamer <id>` | Переключить стримера (`gemini`, `claude`, `gpt`, `deepseek`; флаг `--provider mock`) |
| `python cli.py turn` | Сделать один ход ИИ прямо сейчас |
| `python cli.py panic on\|off` | Включить или выключить заглушку OBS (`PanicOverlay`) |
| `python cli.py chat <текст>` | Отправить тестовое сообщение в чат (`--author Ник`) |
| `python cli.py donate <руб> <текст>` | Отправить тестовый донат (`--sender Имя`) |
| `python cli.py connect --youtube @channel` | Подключить YouTube Live Chat (по `@handle` или `video_id`) |
| `python cli.py connect --da-token <токен>` | Подключить сокет DonationAlerts |
| `python cli.py skip` | Пропустить текущее видео |
| `python cli.py compact` | Принудительно сжать контекст диалога ИИ |

---

## Настройки провайдеров ИИ (`.env`)

Ключи и токены хранятся в `.env` (создаётся из `.env.example`, в git не попадает):

* **DeepSeek (API / Harness):**
  * `DEEPSEEK_BACKEND=api` (по умолчанию) или `harness` (через `dsh` CLI).
  * `DEEPSEEK_API_KEY=...`, `DEEPSEEK_MODEL=deepseek-flash`, `DEEPSEEK_REASONING_EFFORT=high` (`off` / `low` / `medium` / `high`).
* **Gemini (Antigravity / Cursor):**
  * По умолчанию `gemini` работает через локальный демон Antigravity (`ANTIGRAVITY_MODEL=gemini-4-hydrogen-medium`).
  * Либо `PROVIDER_OVERRIDE=cursor-gemini` через Cursor SDK (`CURSOR_API_KEY`).
* **Claude (Cursor SDK / Claude CLI):**
  * `CLAUDE_BACKEND=cursor-claude` (`CURSOR_API_KEY`, `CURSOR_CLAUDE_MODEL=claude-sonnet-5-5`, `CURSOR_CLAUDE_EFFORT=low`) или `claude-cli` (требуется `claude` в `PATH`).
* **ChatGPT (Codex CLI):**
  * Требуется установленный `codex` в `PATH` и авторизация (`codex login status`).
  * `CODEX_MODEL=gpt-6.1-terra`, `CODEX_EFFORT=low`, `CODEX_TIMEOUT=90`.
* **Mock (офлайн-режим):**
  * `PROVIDER_OVERRIDE=mock` или `python cli.py run --provider mock` — для проверки OBS, TTS и виджетов без запросов к LLM.

---

## Настройка OBS Studio

1. **Задержка стрима (рекомендуется 20 сек):** `Настройки → Расширенные → Задержка потока → Включить → 20 сек`.
2. **OBS WebSocket:** `Сервис → Настройки сервера WebSocket → Включить` (порт `4455`, пароль впиши в `.env` → `OBS_PASSWORD`).
3. Сервер умеет **автоматически собирать сцену** `AI_Streamer` через OBS WebSocket (`/api/obs/setup_scene` или кнопка в пульте `/dashboard`). Основные источники (снизу вверх):
   1. `AI_Browser` — захват окна изолированного Chromium + аудио `AI_Browser_Audio`.
   2. `AI_Overlay` — Browser Source `http://127.0.0.1:8765/overlay` (`1920x1080`).
   3. `AI_VTuber` — Browser Source `http://127.0.0.1:8765/vtuber` (включи **«Управление аудио через OBS»**).
   4. `AI_Music` — Browser Source `http://127.0.0.1:8765/music-player?hud=1`.
   5. `PanicOverlay` — заглушка (переключается в пульте, `Ctrl+Shift+P` или `python cli.py panic on|off`).

---

## Сборка WPF-лаунчера (опционально)

Если нужен десктопный GUI-лаунчер `AiStreamerLauncher.exe` (требуется `.NET 8 SDK`):

```powershell
dotnet publish launcher-wpf\AiStreamerLauncher.csproj -c Release -r win-x64 --self-contained false -o dist
```

---

## Изолированная Linux VM (опционально)

По умолчанию браузер запускается локально в песочнице Playwright (`state/browser_profile`, файловые диалоги заблокированы). Для максимальной изоляции можно вынести Chromium в Linux VM:

1. Создай VM с Xubuntu/Debian (6 GB RAM, 20 GB диск, сеть Bridged или NAT с пробросом `9222`).
2. Скопируй `scripts/vm_setup_linux.sh` внутрь VM и выполни `chmod +x vm_setup_linux.sh && ./vm_setup_linux.sh`.
3. Впиши в `.env`: `BROWSER_CDP_URL=http://<IP_VM>:9222` и `PUBLIC_HOST=auto`.

---

## Тесты

```powershell
.\.venv\Scripts\python.exe -m pytest tests -v
```
