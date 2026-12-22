"""Generate clean, stark minimalist 1280x720 YouTube stream thumbnails using HTML/CSS + Playwright.

Usage:
    python scripts/generate_thumbnail.py --active gpt --num 1
"""
from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "web" / "assets"
OUT_DIR = ROOT / "thumbnails"

STREAMERS = [
    {"id": "gpt", "name": "ChatGPT", "logo": "gpt.png", "invert_to_black": True},
    {"id": "claude", "name": "Claude", "logo": "claude.png", "invert_to_black": False},
    {"id": "gemini", "name": "Gemini", "logo": "gemini.png", "invert_to_black": False},
    {"id": "deepseek", "name": "DeepSeek", "logo": "deepseek.png", "invert_to_black": False},
]


def _img_data_uri(filename: str) -> str:
    data = (ASSETS / filename).read_bytes()
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def build_html(active_id: str, stream_num: int, total: int = 4) -> str:
    rows_html: list[str] = []
    for item in STREAMERS:
        is_active = item["id"] == active_id
        uri = _img_data_uri(item["logo"])

        if is_active:
            img_cls = "logo active-logo" + (" to-black" if item["invert_to_black"] else "")
            rows_html.append(
                f"""
                <div class="row active-row">
                  <div class="logo-col">
                    <img src="{uri}" class="{img_cls}" alt="{item['name']}" />
                  </div>
                  <div class="active-label">Стримит {item['name']}</div>
                </div>
                """
            )
        else:
            img_cls = "logo inactive-logo" + (" to-black" if item["invert_to_black"] else "")
            rows_html.append(
                f"""
                <div class="row inactive-row">
                  <div class="logo-col">
                    <img src="{uri}" class="{img_cls}" alt="{item['name']}" />
                  </div>
                </div>
                """
            )

    rows_joined = "\n".join(rows_html)

    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1280px;
    height: 720px;
    overflow: hidden;
    background: #FFFFFF;
    font-family: 'Segoe UI', 'Arial', sans-serif;
    color: #0A0A0A;
    -webkit-font-smoothing: antialiased;
  }}

  .canvas {{
    width: 1280px;
    height: 720px;
    padding: 58px 86px 58px 86px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    position: relative;
    background: #FFFFFF;
  }}

  .lineup {{
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    height: 100%;
  }}

  .row {{
    display: flex;
    align-items: center;
    gap: 52px;
  }}

  .logo-col {{
    width: 196px;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }}

  .logo {{
    object-fit: contain;
    display: block;
  }}

  .active-logo {{
    width: 192px;
    height: 192px;
  }}

  .inactive-logo {{
    width: 96px;
    height: 96px;
    filter: grayscale(100%) contrast(0.9);
    opacity: 0.22;
  }}

  .to-black {{
    filter: brightness(0);
  }}

  .inactive-logo.to-black {{
    filter: brightness(0);
    opacity: 0.16;
  }}

  .active-label {{
    font-size: 92px;
    font-weight: 800;
    color: #0A0A0A;
    letter-spacing: -0.03em;
    line-height: 1;
    white-space: nowrap;
  }}

  .stream-counter {{
    position: absolute;
    right: 88px;
    bottom: 68px;
    font-size: 74px;
    font-weight: 800;
    color: #0A0A0A;
    letter-spacing: -0.025em;
    line-height: 1;
  }}
</style>
</head>
<body>
  <div class="canvas">
    <div class="lineup">
      {rows_joined}
    </div>
    <div class="stream-counter">Стрим {stream_num}/{total}</div>
  </div>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--active", default="gpt", choices=["gpt", "claude", "gemini", "deepseek"])
    parser.add_argument("--num", type=int, default=1)
    parser.add_argument("--total", type=int, default=4)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out) if args.out else (OUT_DIR / f"stream_{args.num}_{args.active}.png")
    html = build_html(args.active, args.num, args.total)

    exe_path = None
    local_app = os.environ.get("LOCALAPPDATA") or ""
    if local_app:
        pw_root = Path(local_app) / "ms-playwright"
        for folder in sorted(pw_root.glob("chromium-*"), reverse=True):
            for rel in ("chrome-win64/chrome.exe", "chrome-win/chrome.exe"):
                cand = folder / rel
                if cand.exists():
                    exe_path = str(cand)
                    break
            if exe_path:
                break

    with sync_playwright() as p:
        launch_kw = {"headless": True}
        if exe_path:
            launch_kw["executable_path"] = exe_path
        browser = p.chromium.launch(**launch_kw)
        page = browser.new_page(viewport={"width": 1280, "height": 720}, device_scale_factor=1)
        page.set_content(html, wait_until="load")
        page.screenshot(path=str(out_path), type="png")
        browser.close()

    print(f"Saved thumbnail: {out_path}")


if __name__ == "__main__":
    main()
