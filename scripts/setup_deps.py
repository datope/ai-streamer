"""Cold-start dependency checker and interactive auto-installer for AI Streamer.

Uses ONLY Python standard library so it can run on a fresh machine before `.venv`
or `requirements.txt` are installed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
VENV_DIR = ROOT / ".venv"
VENV_PYTHON = VENV_DIR / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
REQUIREMENTS_FILE = ROOT / "requirements.txt"
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"

PIPER_VOICES = ("irina", "dmitri", "denis", "ruslan")
PIPER_HF_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU"
STREAMER_IDS = ("gemini", "claude", "gpt", "deepseek")

CORE_PY_IMPORTS = (
    "fastapi",
    "uvicorn",
    "playwright",
    "obsws_python",
    "openai",
    "pytchat",
    "yt_dlp",
    "PIL",
    "dotenv",
    "httpx",
    "numpy",
)


@dataclass
class ComponentStatus:
    key: str
    name: str
    installed: bool
    detail: str
    optional: bool = False


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _get_env(key: str, default: str = "") -> str:
    if os.environ.get(key):
        return os.environ[key].strip()
    return _read_env_file(ENV_FILE).get(key, default).strip()


def ensure_env_file(print_fn: Callable[[str], None] = print) -> bool:
    """Create `.env` from `.env.example` if missing. Returns True if created."""
    if ENV_FILE.exists():
        return False
    if ENV_EXAMPLE.exists():
        shutil.copy2(ENV_EXAMPLE, ENV_FILE)
        print_fn("[setup] Создан файл .env из .env.example (впиши свои токены/ключи позже).")
        return True
    return False


def _check_python_venv() -> ComponentStatus:
    if not VENV_PYTHON.exists():
        return ComponentStatus("venv", "Python .venv и пакеты", False, "виртуальное окружение .venv не создано")
    check_code = (
        "import importlib.util, sys; "
        f"mods = {CORE_PY_IMPORTS!r}; "
        "missing = [m for m in mods if importlib.util.find_spec(m) is None]; "
        "print(','.join(missing)); sys.exit(1 if missing else 0)"
    )
    try:
        proc = subprocess.run(
            [str(VENV_PYTHON), "-c", check_code],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return ComponentStatus("venv", "Python .venv и пакеты", True, str(VENV_PYTHON))
        missing = (proc.stdout or proc.stderr or "").strip()
        return ComponentStatus("venv", "Python .venv и пакеты", False, f"не хватает пакетов: {missing[:120]}")
    except Exception as exc:
        return ComponentStatus("venv", "Python .venv и пакеты", False, f"ошибка проверки .venv: {exc}")


def _check_playwright_chromium() -> ComponentStatus:
    roots: list[Path] = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        roots.append(Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]))
    elif os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            roots.append(Path(local_app) / "ms-playwright")
    else:
        roots.append(Path.home() / ".cache" / "ms-playwright")

    for base in roots:
        if not base.exists():
            continue
        for cand in sorted(base.glob("chromium-*"), reverse=True):
            if any(cand.rglob("chrome.exe" if os.name == "nt" else "chrome")):
                return ComponentStatus("playwright", "Playwright Chromium", True, str(cand))
    return ComponentStatus("playwright", "Playwright Chromium", False, "браузер Chromium для Playwright не установлен")


def _check_obs() -> ComponentStatus:
    candidates: list[Path] = []
    env_obs = _get_env("OBS_EXE_PATH")
    if env_obs:
        candidates.append(Path(env_obs))
    if os.name == "nt":
        candidates.extend(
            [
                Path(r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"),
                Path(r"C:\Program Files (x86)\obs-studio\bin\64bit\obs64.exe"),
            ]
        )
        which = shutil.which("obs64") or shutil.which("obs64.exe")
    else:
        which = shutil.which("obs")
    if which:
        candidates.insert(0, Path(which))

    for p in candidates:
        if p.exists():
            return ComponentStatus("obs", "OBS Studio", True, str(p))
    return ComponentStatus("obs", "OBS Studio", False, "obs64.exe не найден")


def _check_ffmpeg() -> ComponentStatus:
    found = shutil.which("ffmpeg")
    if not found and os.name == "nt":
        for p in (
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe",
            Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        ):
            if p.exists():
                found = str(p)
                break
    if found:
        return ComponentStatus("ffmpeg", "FFmpeg", True, found, optional=True)
    return ComponentStatus("ffmpeg", "FFmpeg", False, "ffmpeg не найден в PATH (нужен для аудио/yt-dlp)", optional=True)


def _resolve_tts_dir() -> Path:
    raw = _get_env("TTS_DIR")
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (ROOT / p)
    return ROOT / "tts"


def _check_piper_voices() -> ComponentStatus:
    tts_dir = _resolve_tts_dir()
    voices_dir = tts_dir / "voices"
    missing = [
        v
        for v in PIPER_VOICES
        if not (voices_dir / f"ru_RU-{v}-medium.onnx").exists()
        or not (voices_dir / f"ru_RU-{v}-medium.onnx.json").exists()
    ]
    if not missing:
        return ComponentStatus("piper_voices", "Piper TTS голоса (RU)", True, f"4/4 в {voices_dir}")
    return ComponentStatus(
        "piper_voices",
        "Piper TTS голоса (RU)",
        False,
        f"нет голосов: {', '.join(missing)} (папка {voices_dir})",
    )


def _check_live2d_models() -> ComponentStatus:
    models_dir = ROOT / "models"
    missing: list[str] = []
    for sid in STREAMER_IDS:
        sdir = models_dir / sid
        has_model = sdir.exists() and (any(sdir.rglob("*.model3.json")) or any(sdir.rglob("*.model.json")))
        if not has_model:
            missing.append(sid)
    if not missing:
        return ComponentStatus("live2d", "Стартовые Live2D-модели", True, f"4/4 в {models_dir}")
    return ComponentStatus(
        "live2d",
        "Стартовые Live2D-модели",
        False,
        f"нет моделей для: {', '.join(missing)}",
    )


def detect_components(simulate_missing: set[str] | None = None) -> list[ComponentStatus]:
    env_sim = os.environ.get("AI_STREAMER_SIMULATE_MISSING", "")
    sim = {s.strip().lower() for s in (simulate_missing or set()) if s.strip()}
    sim.update(s.strip().lower() for s in env_sim.split(",") if s.strip())
    statuses = [
        _check_python_venv(),
        _check_playwright_chromium(),
        _check_obs(),
        _check_ffmpeg(),
        _check_piper_voices(),
        _check_live2d_models(),
    ]
    if sim:
        for st in statuses:
            if st.key in sim or "all" in sim:
                st.installed = False
                st.detail = f"симуляция отсутствия ({st.key})"
    return statuses


# --- Installers ---

def _run_cmd(cmd: list[str], *, cwd: Path | None = None) -> bool:
    print(f"  > {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(cwd or ROOT))
    return proc.returncode == 0


def install_venv() -> bool:
    if not VENV_PYTHON.exists():
        print("[install] Создаю виртуальное окружение .venv ...")
        if not _run_cmd([sys.executable, "-m", "venv", str(VENV_DIR)]):
            return False
    print("[install] Устанавливаю Python-зависимости из requirements.txt ...")
    _run_cmd([str(VENV_PYTHON), "-m", "pip", "install", "--upgrade", "pip"])
    return _run_cmd([str(VENV_PYTHON), "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE)])


def install_playwright() -> bool:
    py = str(VENV_PYTHON) if VENV_PYTHON.exists() else sys.executable
    print("[install] Скачиваю Playwright Chromium ...")
    return _run_cmd([py, "-m", "playwright", "install", "chromium"])


def install_obs() -> bool:
    if shutil.which("winget"):
        print("[install] Устанавливаю OBS Studio через winget ...")
        ok = _run_cmd(
            [
                "winget",
                "install",
                "--id",
                "OBSProject.OBSStudio",
                "-e",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ]
        )
        if ok:
            return True
    print("[install] winget недоступен или вернул ошибку. Скачай OBS Studio вручную: https://obsproject.com/download")
    return False


def install_ffmpeg() -> bool:
    if shutil.which("winget"):
        print("[install] Устанавливаю FFmpeg через winget ...")
        ok = _run_cmd(
            [
                "winget",
                "install",
                "--id",
                "Gyan.FFmpeg",
                "-e",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ]
        )
        if ok:
            return True
    print("[install] Скачай FFmpeg вручную: https://www.gyan.dev/ffmpeg/builds/")
    return False


def _download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "ai-streamer-setup/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        tmp = dest.with_suffix(dest.suffix + ".part")
        with tmp.open("wb") as f:
            while True:
                chunk = resp.read(1024 * 128)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if total > 0:
                    pct = int(done * 100 / total)
                    print(f"\r    {dest.name}: {pct}% ({done // 1024 // 1024} MB)", end="", flush=True)
        if total > 0:
            print()
        tmp.replace(dest)


def install_piper_voices() -> bool:
    tts_dir = _resolve_tts_dir()
    voices_dir = tts_dir / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    all_ok = True
    for voice in PIPER_VOICES:
        for ext in (".onnx", ".onnx.json"):
            fname = f"ru_RU-{voice}-medium{ext}"
            dest = voices_dir / fname
            if dest.exists():
                continue
            url = f"{PIPER_HF_BASE}/{voice}/medium/{fname}"
            print(f"[install] Скачиваю голос Piper: {fname} ...")
            try:
                _download_file(url, dest)
            except Exception as exc:
                print(f"  ! Не удалось скачать {fname}: {exc}")
                all_ok = False
    return all_ok


def install_live2d() -> bool:
    py = str(VENV_PYTHON) if VENV_PYTHON.exists() else sys.executable
    script = ROOT / "scripts" / "download_live2d_models.py"
    print("[install] Скачиваю 4 стартовых Live2D-модели ...")
    return _run_cmd([py, str(script)])


DEFAULT_INSTALLERS: dict[str, Callable[[], bool]] = {
    "venv": install_venv,
    "playwright": install_playwright,
    "obs": install_obs,
    "ffmpeg": install_ffmpeg,
    "piper_voices": install_piper_voices,
    "live2d": install_live2d,
}


def run_interactive_setup(
    *,
    statuses: list[ComponentStatus] | None = None,
    install_all: bool = False,
    check_only: bool = False,
    dry_run: bool = False,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    installers: dict[str, Callable[[], bool]] | None = None,
) -> dict[str, object]:
    """Check prerequisites and interactively ask whether to install all, one-by-one, or skip."""
    ensure_env_file(print_fn=print_fn)
    comps = statuses if statuses is not None else detect_components()
    missing = [c for c in comps if not c.installed]
    inst_map = installers if installers is not None else DEFAULT_INSTALLERS

    if check_only:
        print_fn("=== Проверка компонентов AI Streamer ===")
        for c in comps:
            mark = "OK  " if c.installed else "MISS"
            print_fn(f"  [{mark}] {c.name}: {c.detail}")
        return {"all_ok": len(missing) == 0, "missing": [c.key for c in missing], "installed": [], "failed": []}

    if not missing:
        print_fn("[setup] Все необходимые компоненты установлены.")
        return {"all_ok": True, "missing": [], "installed": [], "failed": []}

    names_joined = ", ".join(c.name for c in missing)
    print_fn("")
    print_fn("=" * 64)
    print_fn(" AI Streamer — Проверка компонентов (холодный запуск)")
    print_fn("=" * 64)
    print_fn(f"У вас нет на компе: {names_joined}.")
    for idx, c in enumerate(missing, 1):
        opt = " (опционально)" if c.optional else ""
        print_fn(f"  {idx}. {c.name}{opt} — {c.detail}")
    print_fn("")

    to_install: list[ComponentStatus] = []
    if install_all:
        to_install = list(missing)
    else:
        print_fn("Что сделать?")
        print_fn("  [1] Скачать и установить ВСЁ автоматически")
        print_fn("  [2] Выбирать по одному (спрашивать про каждый компонент)")
        print_fn("  [3] Не качать — продолжить запуск как есть")
        while True:
            try:
                choice = input_fn("Ваш выбор [1/2/3]: ").strip().lower()
            except EOFError:
                choice = "3"
            if choice in ("1", "all", "все", "всё", "y", "yes", "д", "да"):
                to_install = list(missing)
                break
            if choice in ("2", "one", "each", "по одному"):
                for c in missing:
                    try:
                        ans = input_fn(f"  Скачать и установить «{c.name}»? [y/n]: ").strip().lower()
                    except EOFError:
                        ans = "n"
                    if ans in ("y", "yes", "д", "да", "1"):
                        to_install.append(c)
                break
            if choice in ("3", "skip", "n", "no", "нет", ""):
                print_fn("[setup] Пропускаю установку, продолжаю запуск...")
                return {"all_ok": False, "missing": [c.key for c in missing], "installed": [], "failed": [], "skipped": True}
            print_fn("Введи 1, 2 или 3.")

    installed: list[str] = []
    failed: list[str] = []
    for c in to_install:
        if dry_run:
            print_fn(f"[dry-run] Установил бы: {c.name} ({c.key})")
            installed.append(c.key)
            continue
        fn = inst_map.get(c.key)
        if fn is None:
            failed.append(c.key)
            continue
        ok = False
        try:
            ok = bool(fn())
        except Exception as exc:
            print_fn(f"[setup] Ошибка установки {c.name}: {exc}")
        if ok:
            installed.append(c.key)
        else:
            failed.append(c.key)

    if failed:
        print_fn(f"[setup] Не удалось установить: {', '.join(failed)} (можно доустановить позже).")
    elif installed:
        print_fn(f"[setup] Установлено: {', '.join(installed)}.")
    return {
        "all_ok": len(failed) == 0 and len(installed) == len(missing),
        "missing": [c.key for c in missing],
        "installed": installed,
        "failed": failed,
        "skipped": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Streamer cold-start dependency checker & installer")
    parser.add_argument("--check", action="store_true", help="Only check dependencies and print status")
    parser.add_argument("--json", action="store_true", help="Output check results as JSON (with --check)")
    parser.add_argument("--install-all", action="store_true", help="Install all missing components without prompting")
    parser.add_argument("--install", default="", help="Comma-separated component keys to install directly")
    parser.add_argument("--skip", action="store_true", help="Skip setup check")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be installed without downloading")
    parser.add_argument(
        "--simulate-missing",
        default="",
        help="Comma-separated component keys to simulate as missing (e.g. obs,playwright,piper_voices,live2d,all)",
    )
    args = parser.parse_args(argv)
    if args.skip:
        return 0
    sim = {x.strip() for x in args.simulate_missing.split(",") if x.strip()}
    if args.install:
        ensure_env_file()
        keys = [k.strip().lower() for k in args.install.split(",") if k.strip()]
        failed = []
        for k in keys:
            if args.dry_run:
                print(f"[dry-run] Установил бы: {k}", flush=True)
                continue
            fn = DEFAULT_INSTALLERS.get(k)
            if not fn or not fn():
                failed.append(k)
        return 1 if failed else 0
    statuses = detect_components(simulate_missing=sim or None)
    if args.check and args.json:
        ensure_env_file(print_fn=lambda _m: None)
        payload = {
            "all_ok": all(c.installed for c in statuses),
            "components": [
                {"key": c.key, "name": c.name, "installed": c.installed, "detail": c.detail, "optional": c.optional}
                for c in statuses
            ],
            "missing": [
                {"key": c.key, "name": c.name, "detail": c.detail, "optional": c.optional}
                for c in statuses
                if not c.installed
            ],
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 0 if payload["all_ok"] else 2
    res = run_interactive_setup(
        statuses=statuses,
        install_all=args.install_all,
        check_only=args.check,
        dry_run=args.dry_run,
    )
    if args.check:
        return 0 if res["all_ok"] else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
