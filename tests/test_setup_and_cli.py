"""Tests for cold-start dependency setup (scripts/setup_deps.py) and console CLI (cli.py)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import cli
import setup_deps


def _fake_missing():
    return [
        setup_deps.ComponentStatus("obs", "OBS Studio", False, "obs64.exe не найден"),
        setup_deps.ComponentStatus("playwright", "Playwright Chromium", False, "не установлен"),
        setup_deps.ComponentStatus("piper_voices", "Piper TTS голоса (RU)", False, "нет голосов"),
        setup_deps.ComponentStatus("venv", "Python .venv и пакеты", True, "ok"),
    ]


def test_setup_choice_1_installs_all():
    called = []
    installers = {k: (lambda k=k: (called.append(k) or True)) for k in ("obs", "playwright", "piper_voices")}
    logs = []
    res = setup_deps.run_interactive_setup(
        statuses=_fake_missing(),
        input_fn=lambda _prompt: "1",
        print_fn=logs.append,
        installers=installers,
    )
    assert res["all_ok"] is True
    assert res["installed"] == ["obs", "playwright", "piper_voices"]
    assert called == ["obs", "playwright", "piper_voices"]
    assert any("У вас нет на компе: OBS Studio, Playwright Chromium, Piper TTS голоса (RU)." in line for line in logs)


def test_setup_choice_2_installs_selected_only():
    called = []
    installers = {k: (lambda k=k: (called.append(k) or True)) for k in ("obs", "playwright", "piper_voices")}
    answers = iter(["2", "y", "n", "д"])
    res = setup_deps.run_interactive_setup(
        statuses=_fake_missing(),
        input_fn=lambda _prompt: next(answers),
        print_fn=lambda _msg: None,
        installers=installers,
    )
    assert called == ["obs", "piper_voices"]
    assert res["installed"] == ["obs", "piper_voices"]
    assert res["skipped"] is False


def test_setup_choice_3_skips_everything():
    called = []
    installers = {k: (lambda k=k: (called.append(k) or True)) for k in ("obs", "playwright", "piper_voices")}
    res = setup_deps.run_interactive_setup(
        statuses=_fake_missing(),
        input_fn=lambda _prompt: "3",
        print_fn=lambda _msg: None,
        installers=installers,
    )
    assert called == []
    assert res["installed"] == []
    assert res["skipped"] is True


def test_setup_all_present_does_not_prompt():
    statuses = [setup_deps.ComponentStatus("obs", "OBS Studio", True, "ok")]

    def _fail_input(_prompt):
        raise AssertionError("Should not prompt when all components are installed")

    res = setup_deps.run_interactive_setup(
        statuses=statuses,
        input_fn=_fail_input,
        print_fn=lambda _msg: None,
    )
    assert res["all_ok"] is True
    assert res["missing"] == []


def test_cli_parser_commands():
    p = cli.build_parser()
    a1 = p.parse_args(["run", "--no-browser", "--streamer", "deepseek", "--port", "8777", "--skip-setup"])
    assert a1.command == "run" and a1.no_browser and a1.streamer == "deepseek" and a1.port == 8777 and a1.skip_setup

    a2 = p.parse_args(["setup", "--check"])
    assert a2.command == "setup" and a2.check

    a3 = p.parse_args(["donate", "150", "привет", "чат", "--sender", "Slops"])
    assert a3.command == "donate" and a3.amount == 150 and a3.sender == "Slops" and a3.message == ["привет", "чат"]

    a4 = p.parse_args(["panic", "on"])
    assert a4.command == "panic" and a4.state == "on"
