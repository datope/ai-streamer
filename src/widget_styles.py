"""AI-editable appearance settings for stream chat widget and native OBS DonationAlerts Browser Source."""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any

from .config import settings

log = logging.getLogger("streamer.widget_styles")

VALID_CHAT_POS = ("bottom_left", "top_left", "bottom_right")

DEFAULT_WIDGET_STYLES: dict[str, Any] = {
    "donationalerts_obs": {
        "visible": True,
        "bg_color": "",
        "accent_color": "",
        "text_color": "",
        "font_size": None,
        "border_radius": None,
        "pos_x": None,
        "pos_y": None,
        "scale": None,
        "custom_css": "",
    },
    "chat_widget": {
        "enabled": False,
        "position": "bottom_left",
        "width": 380,
        "height": 290,
        "max_messages": 8,
        "bg_color": "rgba(14, 15, 19, 0.88)",
        "border_color": "rgba(255, 255, 255, 0.14)",
        "author_color": "#60a5fa",
        "text_color": "#f3f4f6",
        "font_size": 16,
        "border_radius": 10,
        "custom_css": "",
    },
    "chat_highlight": {
        "bg_color": "rgba(12, 13, 16, 0.94)",
        "border_color": "#4285F4",
        "author_color": "#60a5fa",
        "text_color": "#ffffff",
        "font_size": 21,
    },
}


def _safe_css_val(val: Any, max_len: int = 48) -> str:
    s = str(val or "").strip()[:max_len]
    for bad in (";", "{", "}", "<", ">", "url(", "@import"):
        s = s.replace(bad, "")
    return s.strip()


def _safe_custom_css(val: Any) -> str:
    s = str(val or "").strip()[:1400]
    for bad in ("<", ">", "@import", "url(", "expression("):
        s = s.replace(bad, "")
    return s


class WidgetStylesStore:
    """Persists AI-customized chat widget and native OBS DonationAlerts CSS/transform settings."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (settings.state_dir / "widget_styles.json")
        self.data: dict[str, Any] = copy.deepcopy(DEFAULT_WIDGET_STYLES)
        self.load()

    def load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._apply_patch(raw)
                return self.data
            except Exception as exc:
                log.warning("Could not load widget_styles.json, resetting defaults: %s", exc)
        self.save()
        return self.data

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def reset(self) -> dict[str, Any]:
        self.data = copy.deepcopy(DEFAULT_WIDGET_STYLES)
        self.save()
        return self.data

    def _apply_patch(self, patch: dict[str, Any]) -> None:
        if not isinstance(patch, dict):
            return

        if isinstance(patch.get("donationalerts_obs"), dict):
            p = patch["donationalerts_obs"]
            d = self.data["donationalerts_obs"]
            if "visible" in p:
                d["visible"] = bool(p["visible"])
            for k in ("bg_color", "accent_color", "text_color"):
                if k in p:
                    d[k] = _safe_css_val(p[k]) if p[k] else ""
            if "font_size" in p:
                d["font_size"] = max(14, min(48, int(p["font_size"]))) if p["font_size"] is not None else None
            if "border_radius" in p:
                d["border_radius"] = max(0, min(32, int(p["border_radius"]))) if p["border_radius"] is not None else None
            if "pos_x" in p:
                d["pos_x"] = max(0.0, min(1920.0, float(p["pos_x"]))) if p["pos_x"] is not None else None
            if "pos_y" in p:
                d["pos_y"] = max(0.0, min(1080.0, float(p["pos_y"]))) if p["pos_y"] is not None else None
            if "scale" in p:
                d["scale"] = max(0.3, min(2.5, float(p["scale"]))) if p["scale"] is not None else None
            if "custom_css" in p:
                d["custom_css"] = _safe_custom_css(p["custom_css"])

        if isinstance(patch.get("chat_widget"), dict):
            p = patch["chat_widget"]
            d = self.data["chat_widget"]
            if "enabled" in p:
                d["enabled"] = bool(p["enabled"])
            if p.get("position") in VALID_CHAT_POS:
                d["position"] = p["position"]
            if "width" in p and p["width"] is not None:
                d["width"] = max(240, min(620, int(p["width"])))
            if "height" in p and p["height"] is not None:
                d["height"] = max(140, min(680, int(p["height"])))
            if "max_messages" in p and p["max_messages"] is not None:
                d["max_messages"] = max(3, min(20, int(p["max_messages"])))
            for k in ("bg_color", "border_color", "author_color", "text_color"):
                if p.get(k):
                    d[k] = _safe_css_val(p[k])
            if "font_size" in p and p["font_size"] is not None:
                d["font_size"] = max(12, min(28, int(p["font_size"])))
            if "border_radius" in p and p["border_radius"] is not None:
                d["border_radius"] = max(0, min(28, int(p["border_radius"])))
            if "custom_css" in p:
                d["custom_css"] = _safe_custom_css(p["custom_css"])

        if isinstance(patch.get("chat_highlight"), dict):
            p = patch["chat_highlight"]
            d = self.data["chat_highlight"]
            for k in ("bg_color", "border_color", "author_color", "text_color"):
                if p.get(k):
                    d[k] = _safe_css_val(p[k])
            if "font_size" in p and p["font_size"] is not None:
                d["font_size"] = max(14, min(32, int(p["font_size"])))

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if patch.get("reset_defaults"):
            return self.reset()
        self._apply_patch(patch)
        self.save()
        return self.data

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)
