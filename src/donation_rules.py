"""AI-editable donation rules store (state/donation_rules.json & state/donation_rules.md).

Gives the AI streamer full freedom to invent/change monetization rules (video pricing by length,
paid skip, outbid/override mode, highest-first priority queue, video auctions, custom perks),
while keeping anti-ban safety rules completely separate and immutable in safety.py.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import settings

log = logging.getLogger("streamer.donation_rules")

VALID_QUEUE_MODES = ("fifo", "highest_first", "override", "auction")
SKIP_KEYWORDS = ("скип", "skip", "пропусти", "пропустить", "выруби", "выключи видео", "следующее")


@dataclass
class DonationRules:
    queue_mode: str = "fifo"  # fifo | highest_first | override | auction
    video_min_rub: int = 100
    long_video_threshold_sec: int = 300  # 0 = disabled (single flat price)
    long_video_min_rub: int = 500
    skip_video_rub: int = 0  # 0 = disabled; >0 = viewers can pay to skip current video
    outbid_enabled: bool = False  # if True, bigger donation can interrupt current video
    outbid_min_step_rub: int = 50
    auction_active: bool = False
    auction_title: str = ""
    auction_lots: list[dict[str, Any]] = field(default_factory=list)
    custom_rules_md: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "queue_mode": self.queue_mode,
            "video_min_rub": self.video_min_rub,
            "long_video_threshold_sec": self.long_video_threshold_sec,
            "long_video_min_rub": self.long_video_min_rub,
            "skip_video_rub": self.skip_video_rub,
            "outbid_enabled": self.outbid_enabled,
            "outbid_min_step_rub": self.outbid_min_step_rub,
            "auction_active": self.auction_active,
            "auction_title": self.auction_title,
            "auction_lots": self.auction_lots,
            "custom_rules_md": self.custom_rules_md,
        }

    def required_rub_for_video(self, duration_sec: int = 0) -> int:
        """Compute required minimum RUB for a video of given duration under current AI rules."""
        if (
            self.long_video_threshold_sec > 0
            and duration_sec > self.long_video_threshold_sec
            and self.long_video_min_rub > self.video_min_rub
        ):
            return self.long_video_min_rub
        return self.video_min_rub

    def is_skip_request(self, amount_rub: int, message: str) -> bool:
        if self.skip_video_rub <= 0 or amount_rub < self.skip_video_rub:
            return False
        low = (message or "").lower()
        return any(kw in low for kw in SKIP_KEYWORDS)

    def can_override_current(self, amount_rub: int, current_video: dict[str, Any] | None) -> bool:
        """Return True if a new video donation should immediately replace/interrupt `current_video`."""
        if current_video is None:
            return False
        if self.queue_mode == "override":
            if self.outbid_enabled:
                cur_amt = int(current_video.get("amount_rub") or 0)
                return amount_rub >= cur_amt + max(1, self.outbid_min_step_rub)
            return True
        if self.outbid_enabled:
            cur_amt = int(current_video.get("amount_rub") or 0)
            return amount_rub >= cur_amt + max(1, self.outbid_min_step_rub)
        return False

    def render_markdown(self) -> str:
        mode_labels = {
            "fifo": "Обычная очередь (кто раньше — тот первый)",
            "highest_first": "Приоритет по сумме (дороже донат — выше в очереди)",
            "override": "Перебивание (новый донат перекрывает текущее видео)",
            "auction": "Аукцион за видео",
        }
        lines = [
            "# Правила донатов (редактируются ИИ-стримером)",
            "",
            f"- Режим очереди: **{mode_labels.get(self.queue_mode, self.queue_mode)}**",
            f"- Обычное видео: от **{self.video_min_rub} ₽**",
        ]
        if self.long_video_threshold_sec > 0 and self.long_video_min_rub > self.video_min_rub:
            mins = round(self.long_video_threshold_sec / 60.0, 1)
            lines.append(f"- Длинное видео (длиннее {mins} мин): от **{self.long_video_min_rub} ₽**")
        if self.skip_video_rub > 0:
            lines.append(f"- Скип текущего видео: от **{self.skip_video_rub} ₽**")
        if self.outbid_enabled:
            lines.append(f"- Перебить текущее видео: **+{self.outbid_min_step_rub} ₽** сверху")
        if self.auction_active:
            lines.append(f"- Активный аукцион: **{self.auction_title or 'Аукцион за видео'}**")
            for lot in self.auction_lots[:8]:
                lines.append(f"  - {lot.get('title', 'Лот')}: {lot.get('total_rub', 0)} ₽")
        if self.custom_rules_md.strip():
            lines.extend(["", "## Доп. правила и прайс-лист ИИ", self.custom_rules_md.strip()])
        return "\n".join(lines) + "\n"


class DonationRulesStore:
    """Persists AI-editable donation rules to state/donation_rules.json and state/donation_rules.md."""

    def __init__(self, json_path: Path | None = None, md_path: Path | None = None) -> None:
        self.json_path = json_path or (settings.state_dir / "donation_rules.json")
        self.md_path = md_path or (settings.state_dir / "donation_rules.md")
        self.rules = DonationRules()
        self.load()

    def load(self) -> DonationRules:
        if self.json_path.exists():
            try:
                raw = json.loads(self.json_path.read_text(encoding="utf-8"))
                self._apply_dict(raw)
                return self.rules
            except Exception as exc:
                log.warning("Could not read donation_rules.json, resetting defaults: %s", exc)
        self.save()
        return self.rules

    def save(self) -> None:
        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        self.json_path.write_text(
            json.dumps(self.rules.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.md_path.write_text(self.rules.render_markdown(), encoding="utf-8")

    def reset(self) -> DonationRules:
        self.rules = DonationRules()
        self.save()
        return self.rules

    def _apply_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        r = self.rules
        if "queue_mode" in data and str(data["queue_mode"]).strip().lower() in VALID_QUEUE_MODES:
            r.queue_mode = str(data["queue_mode"]).strip().lower()
        if "video_min_rub" in data and data["video_min_rub"] is not None:
            r.video_min_rub = max(1, min(1_000_000, int(data["video_min_rub"])))
        if "long_video_threshold_sec" in data and data["long_video_threshold_sec"] is not None:
            r.long_video_threshold_sec = max(0, min(7200, int(data["long_video_threshold_sec"])))
        if "long_video_min_rub" in data and data["long_video_min_rub"] is not None:
            r.long_video_min_rub = max(0, min(1_000_000, int(data["long_video_min_rub"])))
        if "skip_video_rub" in data and data["skip_video_rub"] is not None:
            r.skip_video_rub = max(0, min(1_000_000, int(data["skip_video_rub"])))
        if "outbid_enabled" in data and data["outbid_enabled"] is not None:
            r.outbid_enabled = bool(data["outbid_enabled"])
        if "outbid_min_step_rub" in data and data["outbid_min_step_rub"] is not None:
            r.outbid_min_step_rub = max(1, min(500_000, int(data["outbid_min_step_rub"])))
        if "auction_active" in data and data["auction_active"] is not None:
            r.auction_active = bool(data["auction_active"])
        if "auction_title" in data and data["auction_title"] is not None:
            r.auction_title = str(data["auction_title"]).strip()[:120]
        if "auction_lots" in data and isinstance(data["auction_lots"], list):
            clean_lots: list[dict[str, Any]] = []
            for lot in data["auction_lots"][:12]:
                if isinstance(lot, dict):
                    clean_lots.append(
                        {
                            "title": str(lot.get("title") or "Лот").strip()[:80],
                            "url": str(lot.get("url") or "").strip()[:200],
                            "total_rub": max(0, int(lot.get("total_rub") or 0)),
                            "top_donor": str(lot.get("top_donor") or "").strip()[:48],
                        }
                    )
            r.auction_lots = clean_lots
        if "custom_rules_md" in data and data["custom_rules_md"] is not None:
            r.custom_rules_md = str(data["custom_rules_md"]).strip()[:2000]

    def update(self, patch: dict[str, Any]) -> DonationRules:
        if patch.get("reset_defaults"):
            return self.reset()
        self._apply_dict(patch)
        self.save()
        return self.rules
