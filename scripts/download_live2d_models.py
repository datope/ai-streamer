"""Helper script: download 4 free official Live2D sample models into models/<streamer>/."""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODELS_DIR = ROOT / "models"

# Official Live2D / pixi-live2d-display free sample model manifests
PRESETS = {
    "gemini": {
        "base": "https://cdn.jsdelivr.net/gh/guansss/pixi-live2d-display/test/assets/haru/",
        "entry": "haru_greeter_t03.model3.json",
    },
    "claude": {
        "base": "https://cdn.jsdelivr.net/gh/guansss/pixi-live2d-display/test/assets/shizuku/",
        "entry": "shizuku.model.json",
    },
    "gpt": {
        "base": "https://cdn.jsdelivr.net/gh/Live2D/CubismWebSamples/Samples/Resources/Mark/",
        "entry": "Mark.model3.json",
    },
    "deepseek": {
        "base": "https://cdn.jsdelivr.net/gh/Live2D/CubismWebSamples/Samples/Resources/Hiyori/",
        "entry": "Hiyori.model3.json",
    },
}


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "ai-streamer/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        dest.write_bytes(resp.read())


def collect_refs(obj) -> list[str]:
    refs: list[str] = []
    if isinstance(obj, str):
        if any(obj.endswith(ext) for ext in (".moc3", ".moc", ".png", ".json", ".mtn", ".motion3.json")):
            refs.append(obj)
    elif isinstance(obj, list):
        for x in obj:
            refs.extend(collect_refs(x))
    elif isinstance(obj, dict):
        for v in obj.values():
            refs.extend(collect_refs(v))
    return refs


def download_model(streamer_id: str, base_url: str, entry: str) -> None:
    target_dir = MODELS_DIR / streamer_id
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = target_dir / entry
    print(f"[{streamer_id}] Downloading {base_url}{entry} ...")
    download_file(base_url + entry, manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    refs = sorted(set(collect_refs(manifest)))
    for rel in refs:
        out = target_dir / rel
        if out.exists():
            continue
        try:
            download_file(base_url + rel, out)
            print(f"  + {rel}")
        except Exception as exc:
            print(f"  ! skipped {rel}: {exc}")
    print(f"[{streamer_id}] Ready at {manifest_path}")


if __name__ == "__main__":
    for sid, cfg in PRESETS.items():
        try:
            download_model(sid, cfg["base"], cfg["entry"])
        except Exception as e:
            print(f"[{sid}] Download failed: {e}")
