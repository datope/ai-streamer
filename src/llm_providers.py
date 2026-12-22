"""LLM providers ported from cs2-ai: Antigravity (Gemini), Codex (GPT), Cursor SDK (Claude/Grok), Claude CLI, DeepSeek Harness/API."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from .config import ROOT, settings

log = logging.getLogger("streamer.llm")


def _ensure_cursor_sdk_path() -> None:
    """Allow importing cursor_sdk from cs2-ai's venv if not installed in this venv."""
    try:
        import cursor_sdk  # noqa: F401
        return
    except ImportError:
        pass
    cand = settings.cs2ai_root / ".venv" / "Lib" / "site-packages"
    if cand.exists() and str(cand) not in sys.path:
        sys.path.append(str(cand))


@dataclass
class LLMResult:
    data: dict[str, Any]
    model: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    attempts: int = 1
    raw: str = ""


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _first_json_object(raw: str) -> dict[str, Any]:
    text = _strip_fences(raw)
    start = text.find("{")
    if start < 0:
        raise ValueError(f"no JSON object in reply: {text[:120]!r}")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ValueError("reply JSON is not an object")
    return obj


class DeepSeekAPI:
    """OpenAI-compatible DeepSeek API backend with persistent multi-turn context."""

    def __init__(self, model: str | None = None, reasoning_effort: str | None = None) -> None:
        if not settings.deepseek_api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is empty in .env")
        self.model = model or settings.deepseek_model
        self.reasoning_effort = (
            reasoning_effort
            if reasoning_effort is not None
            else os.getenv("DEEPSEEK_REASONING_EFFORT", settings.deepseek_reasoning_effort)
        ).strip().lower()
        self.client = AsyncOpenAI(
            api_key=settings.deepseek_api_key,
            base_url=settings.deepseek_base_url,
            timeout=45.0,
            max_retries=0,
        )
        self._messages: list[dict[str, str]] = []

    def has_active_session(self) -> bool:
        return bool(self._messages)

    def reset_session(self) -> None:
        self._messages.clear()

    async def json(self, system: str, user: str, *, max_tokens: int = 4096, temperature: float = 0.7) -> LLMResult:
        if not self._messages:
            self._messages = [{"role": "system", "content": system}]
        last_err: Exception | None = None
        for attempt in (1, 2):
            started = time.perf_counter()
            try:
                cur_messages = [*self._messages, {"role": "user", "content": user}]
                cur_temp = temperature
                if attempt == 2 and isinstance(last_err, json.JSONDecodeError):
                    cur_messages.append(
                        {
                            "role": "user",
                            "content": "Твой прошлый JSON оборвался или сломался. Верни КОМПАКТНЫЙ, строго валидный JSON-объект (если рисуешь HTML, сделай его короче и аккуратно экранируй кавычки).",
                        }
                    )
                    cur_temp = min(temperature, 0.35)
                extra_body: dict[str, Any] = {}
                if self.reasoning_effort in ("none", "off", "disabled"):
                    extra_body = {"thinking": {"type": "disabled"}}
                elif self.reasoning_effort:
                    extra_body = {"reasoning_effort": self.reasoning_effort}
                resp = await self.client.chat.completions.create(
                    model=self.model,
                    messages=cur_messages,  # type: ignore[arg-type]
                    response_format={"type": "json_object"},
                    temperature=cur_temp,
                    max_tokens=max_tokens,
                    extra_body=extra_body or None,
                )
                raw = resp.choices[0].message.content or ""
                data = _first_json_object(raw)
                usage = resp.usage
                self._messages.append({"role": "user", "content": user})
                self._messages.append({"role": "assistant", "content": raw})
                return LLMResult(
                    data=data,
                    model=resp.model,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                    completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                    attempts=attempt,
                    raw=raw,
                )
            except Exception as exc:
                last_err = exc
                log.warning("DeepSeekAPI attempt %s failed: %s", attempt, exc)
        raise RuntimeError(f"DeepSeekAPI failed: {last_err}")

    async def vision_json(self, system: str, user: str, image_path: str | Path) -> LLMResult:
        """Native DeepSeek vision via image_url (base64 JPEG) without spawning heavy external CLIs."""
        import base64
        import io
        from PIL import Image

        img_path = Path(image_path)
        started = time.perf_counter()
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((1280, 720))
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        resp = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user + "\n\nОтветь СТРОГО одним JSON-объектом."},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                },
            ],
            response_format={"type": "json_object"},
            temperature=0.2,
            max_tokens=1500,
            extra_body={"reasoning_effort": "low"},
        )
        raw = resp.choices[0].message.content or ""
        data = _first_json_object(raw)
        usage = resp.usage
        return LLMResult(
            data=data,
            model=resp.model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
            raw=raw,
        )


_DEFAULT_DSH_CLI = (
    Path.home() / "AppData" / "Local" / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd"
)


class DeepSeekHarnessCLI:
    """DeepSeek via dsh headless CLI with persistent --session-id context."""

    def __init__(self) -> None:
        self.cli = os.getenv("DEEPSEEK_HARNESS_CLI", str(_DEFAULT_DSH_CLI))
        if not Path(self.cli).exists():
            raise RuntimeError(f"dsh.cmd not found: {self.cli}")
        self.timeout = float(os.getenv("DEEPSEEK_HARNESS_TIMEOUT", "60"))
        self.sem = asyncio.Semaphore(2)
        self._session_id: str | None = None

    def has_active_session(self) -> bool:
        return bool(self._session_id)

    def reset_session(self) -> None:
        self._session_id = None

    def _run_sync(self, prompt: str, session_id: str | None) -> tuple[str, int, int, str | None]:
        env = dict(os.environ)
        if settings.deepseek_api_key:
            env.setdefault("DEEPSEEK_API_KEY", settings.deepseek_api_key)
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        cmd = [self.cli, "headless", "--json"]
        if session_id:
            cmd.extend(["--session-id", session_id])
        cmd.append("-")
        proc = subprocess.run(
            cmd,
            input=prompt.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=self.timeout,
            creationflags=flags,
        )
        out = proc.stdout.decode("utf-8", "replace")
        if proc.returncode != 0 or not out.strip():
            err = proc.stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(f"dsh exit={proc.returncode}: {err[-300:] or out[-300:]}")
        final_text = ""
        in_tok = out_tok = 0
        found_sid = session_id
        for line in out.splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not found_sid:
                cand = ev.get("sessionId") or ev.get("session_id")
                if cand:
                    found_sid = str(cand)
            t = ev.get("type")
            if t == "final" and ev.get("text"):
                final_text = str(ev["text"])
            elif t == "text" and ev.get("text") and not final_text:
                final_text = str(ev["text"])
            elif t == "status" and ev.get("phase") == "step_end":
                u = ev.get("usage") or {}
                in_tok = int(u.get("inputTokens", 0) or 0) + int(u.get("cacheReadTokens", 0) or 0)
                out_tok = int(u.get("outputTokens", 0) or 0)
        if not final_text.strip():
            raise ValueError("empty dsh headless reply")
        return final_text, in_tok, out_tok, found_sid

    async def json(self, system: str, user: str, **_: Any) -> LLMResult:
        last: Exception | None = None
        for attempt in (1, 2):
            started = time.perf_counter()
            sid = self._session_id if attempt == 1 else None
            if sid:
                prompt = user + "\n\nReturn ONLY one JSON object: no markdown, no text before or after."
            else:
                prompt = system + "\n\n" + user + "\n\nReturn ONLY one JSON object: no markdown, no text before or after."
            try:
                async with self.sem:
                    raw, in_tok, out_tok, new_sid = await asyncio.to_thread(self._run_sync, prompt, sid)
                if new_sid:
                    self._session_id = new_sid
                data = _first_json_object(raw)
                return LLMResult(
                    data=data,
                    model="deepseek-harness",
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=in_tok,
                    completion_tokens=out_tok,
                    attempts=attempt,
                    raw=raw,
                )
            except Exception as exc:
                last = exc
                self._session_id = None
                log.warning("DeepSeekHarness attempt %s failed: %s", attempt, exc)
        raise RuntimeError(f"DeepSeekHarness failed: {last}")

    async def vision_json(self, system: str, user: str, image_path: str | Path) -> LLMResult:
        """Delegate DeepSeek vision to fast native DeepSeekAPI image_url when API key is available."""
        if settings.deepseek_api_key:
            return await make_llm("deepseek-api").vision_json(system, user, image_path)
        raise RuntimeError("DEEPSEEK_API_KEY not configured for DeepSeek vision")


_DEFAULT_CLAUDE_CLI = "claude"


class ClaudeCLI:
    """Claude via headless Claude Code CLI with persistent --session-id / --resume context."""

    def __init__(self, model: str | None = None, effort: str | None = None) -> None:
        self.cli = os.getenv("CLAUDE_CLI", _DEFAULT_CLAUDE_CLI)
        if not Path(self.cli).exists():
            found = shutil.which("claude")
            if found:
                self.cli = found
            else:
                raise RuntimeError(f"claude.exe not found: {self.cli}")
        self.model = model or os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
        self.effort = effort or os.getenv("CLAUDE_EFFORT", "low")
        self.timeout = float(os.getenv("CLAUDE_TIMEOUT", "70"))
        self.cwd = settings.state_dir / "claude_cwd"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.sem = asyncio.Semaphore(2)
        self._session_id: str | None = None
        self._session_started: bool = False

    def has_active_session(self) -> bool:
        return bool(self._session_id and self._session_started)

    def reset_session(self) -> None:
        self._session_id = None
        self._session_started = False

    def _run(self, system: str, user: str, *, resume: bool) -> dict[str, Any]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "DEEPSEEK_API_KEY",
                "MAX_THINKING_TOKENS",
                "CLAUDE_CODE_EFFORT_LEVEL",
            )
        }
        env.update(
            DISABLE_TELEMETRY="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
            DISABLE_ERROR_REPORTING="1",
            DISABLE_BUG_COMMAND="1",
            DISABLE_COST_WARNINGS="1",
        )
        if not self._session_id:
            self._session_id = str(uuid.uuid4())
        args = [
            self.cli,
            "-p",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--effort",
            self.effort,
            "--tools",
            "",
            "--disable-slash-commands",
            "--setting-sources",
            "",
        ]
        if resume:
            args.extend(["--resume", self._session_id])
        else:
            args.extend(
                [
                    "--session-id",
                    self._session_id,
                    "--system-prompt",
                    system + "\n\nОтветь ТОЛЬКО одним JSON-объектом: без пояснений, без markdown, без текста до и после.",
                ]
            )
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(
            args,
            input=user.encode("utf-8"),
            capture_output=True,
            cwd=str(self.cwd),
            env=env,
            timeout=self.timeout,
            creationflags=flags,
        )
        out = proc.stdout.decode("utf-8", "replace").strip()
        if not out:
            raise RuntimeError(f"claude exit={proc.returncode}: {proc.stderr.decode('utf-8', 'replace')[-300:]}")
        return json.loads(out)

    async def json(self, system: str, user: str, **_: Any) -> LLMResult:
        last: Exception | None = None
        for attempt in (1, 2):
            started = time.perf_counter()
            resume = self.has_active_session() and attempt == 1
            if not resume:
                self._session_id = str(uuid.uuid4())
                self._session_started = False
            try:
                async with self.sem:
                    res = await asyncio.to_thread(self._run, system, user, resume=resume)
                if res.get("is_error"):
                    raise RuntimeError(str(res.get("result") or res.get("subtype"))[:200])
                raw = str(res.get("result") or "")
                data = _first_json_object(raw)
                self._session_started = True
                usage = res.get("usage") or {}
                return LLMResult(
                    data=data,
                    model=self.model,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=int(usage.get("input_tokens", 0))
                    + int(usage.get("cache_read_input_tokens", 0)),
                    completion_tokens=int(usage.get("output_tokens", 0)),
                    attempts=attempt,
                    raw=raw,
                )
            except Exception as exc:
                last = exc
                self.reset_session()
                log.warning("ClaudeCLI attempt %s failed: %s", attempt, exc)
        raise RuntimeError(f"ClaudeCLI failed: {last}")

    def _run_vision(self, system: str, user: str, image_path: Path) -> dict[str, Any]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "DEEPSEEK_API_KEY",
                "MAX_THINKING_TOKENS",
                "CLAUDE_CODE_EFFORT_LEVEL",
            )
        }
        env.update(
            DISABLE_TELEMETRY="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
            DISABLE_ERROR_REPORTING="1",
            DISABLE_BUG_COMMAND="1",
            DISABLE_COST_WARNINGS="1",
        )
        args = [
            self.cli,
            "-p",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--effort",
            "low",
            "--tools",
            "Read",
            "--allowedTools",
            "Read",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--setting-sources",
            "",
            "--system-prompt",
            system + "\n\nПрочитай указанный файл изображения инструментом Read и ответь ТОЛЬКО одним JSON-объектом.",
        ]
        prompt = f"Изображение для визуального анализа: {image_path.resolve()}\n\n{user}"
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(
            args,
            input=prompt.encode("utf-8"),
            capture_output=True,
            cwd=str(self.cwd),
            env=env,
            timeout=self.timeout,
            creationflags=flags,
        )
        out = proc.stdout.decode("utf-8", "replace").strip()
        if not out:
            raise RuntimeError(f"claude vision exit={proc.returncode}: {proc.stderr.decode('utf-8', 'replace')[-300:]}")
        return json.loads(out)

    async def vision_json(self, system: str, user: str, image_path: str | Path) -> LLMResult:
        img = Path(image_path)
        started = time.perf_counter()
        async with self.sem:
            res = await asyncio.to_thread(self._run_vision, system, user, img)
        if res.get("is_error"):
            raise RuntimeError(str(res.get("result") or res.get("subtype"))[:200])
        raw = str(res.get("result") or "")
        return LLMResult(
            data=_first_json_object(raw),
            model=self.model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            raw=raw,
        )


class CursorClaude:
    """Claude (or Grok) via Cursor SDK (same as cs2-ai)."""

    def __init__(self, model: str | None = None, effort: str | None = None) -> None:
        self.model = model or os.getenv("CURSOR_CLAUDE_MODEL", "claude-sonnet-5-5")
        self.effort = effort or os.getenv("CURSOR_CLAUDE_EFFORT", "low")
        self.timeout = float(os.getenv("CURSOR_TIMEOUT", "100"))
        self.cwd = settings.state_dir / "cursor_cwd"
        self.tmp = settings.state_dir / "cursor_tmp"
        self.state_root = settings.state_dir / "cursor_sdk_state"
        for d in (self.cwd, self.tmp, self.state_root):
            d.mkdir(parents=True, exist_ok=True)
        self._client: Any = None
        self._cm: Any = None
        self._agent: Any = None
        self._boot = asyncio.Lock()
        self._sem = asyncio.Semaphore(2)

    def has_active_session(self) -> bool:
        return self._agent is not None

    def reset_session(self) -> None:
        self._agent = None

    async def _ensure(self) -> Any:
        if self._client is not None:
            return self._client
        async with self._boot:
            if self._client is None:
                _ensure_cursor_sdk_path()
                from cursor_sdk import AsyncClient

                home = settings.state_dir / "cursor_home"
                home.mkdir(parents=True, exist_ok=True)
                saved = {name: os.environ.get(name) for name in ("TEMP", "TMP", "USERPROFILE", "HOME")}
                os.environ["TEMP"] = os.environ["TMP"] = str(self.tmp)
                os.environ["USERPROFILE"] = os.environ["HOME"] = str(home)
                try:
                    sys_node = shutil.which("node")
                    bridge_js = (
                        settings.cs2ai_root
                        / ".venv"
                        / "Lib"
                        / "site-packages"
                        / "cursor_sdk"
                        / "_vendor"
                        / "bridge"
                        / "dist"
                        / "bin"
                        / "cursor-sdk-bridge.js"
                    )
                    launch_kwargs: dict[str, Any] = {
                        "workspace": str(self.cwd),
                        "state_root": str(self.state_root),
                    }
                    if sys_node and bridge_js.exists():
                        launch_kwargs["command"] = [sys_node, str(bridge_js)]
                    self._cm = await AsyncClient.launch_bridge(**launch_kwargs)
                    self._client = await self._cm.__aenter__()
                finally:
                    for name, value in saved.items():
                        if value is None:
                            os.environ.pop(name, None)
                        else:
                            os.environ[name] = value
        return self._client

    def _options(self) -> Any:
        _ensure_cursor_sdk_path()
        from cursor_sdk import AgentOptions, LocalAgentOptions, LocalAgentStoreConfig, ModelParameterValue, ModelSelection

        effort_key = (
            "effort"
            if self.model.startswith("claude-opus-") or self.model in ("claude-sonnet-5", "claude-sonnet-4-6")
            else "reasoning_effort"
        )
        params = [ModelParameterValue(id=effort_key, value=self.effort)]
        key = os.getenv("CURSOR_API_KEY", "").strip()
        return AgentOptions(
            model=ModelSelection(id=self.model, params=tuple(params)),
            api_key=key or None,
            local=LocalAgentOptions(
                cwd=str(self.cwd),
                store=LocalAgentStoreConfig(type="sqlite", root_dir=str(self.state_root)),
            ),
            tools=[],
        )

    async def json(self, system: str, user: str, **_: Any) -> LLMResult:
        _ensure_cursor_sdk_path()
        from cursor_sdk import AsyncAgent

        client = await self._ensure()
        last: Exception | None = None
        for attempt in (1, 2):
            started = time.perf_counter()
            if attempt > 1:
                self._agent = None
            is_new = self._agent is None
            prompt = (
                (system + "\n\n" + user if is_new else user)
                + "\n\nReturn ONLY one JSON object: no markdown, no text before or after."
            )
            try:
                async with self._sem:
                    if is_new:
                        self._agent = await AsyncAgent.create(self._options(), client=client)
                    run = await self._agent.send(prompt)
                    result = await asyncio.wait_for(run.wait(), timeout=self.timeout)
                if result.status != "finished":
                    detail = result.error_message or result.result or result.error_code or ""
                    raise RuntimeError(f"cursor status={result.status}: {detail[:300]}")
                raw = result.result or ""
                data = _first_json_object(raw)
                usage = result.usage
                return LLMResult(
                    data=data,
                    model=getattr(getattr(result, "model", None), "id", None) or self.model,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=int(usage.input_tokens) if usage else 0,
                    completion_tokens=int(usage.output_tokens) if usage else 0,
                    attempts=attempt,
                    raw=raw,
                )
            except Exception as exc:
                last = exc
                self._agent = None
                log.warning("CursorClaude attempt %s failed: %s", attempt, exc)
        raise RuntimeError(f"CursorClaude failed: {last}")

    async def vision_json(self, system: str, user: str, image_path: str | Path) -> LLMResult:
        """Native Cursor SDK vision via SDKImage + UserMessage (no external fallback needed)."""
        import io
        from PIL import Image

        _ensure_cursor_sdk_path()
        from cursor_sdk import AsyncAgent, SDKImage, SDKImageDimension, UserMessage

        img_path = Path(image_path)
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((1280, 720))
            w, h = rgb.size
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=80)
        sdk_img = SDKImage.from_data(
            buf.getvalue(),
            "image/jpeg",
            dimension=SDKImageDimension(width=w, height=h),
        )
        prompt = (
            system
            + "\n\n"
            + user
            + "\n\nОтветь СТРОГО одним JSON-объектом без markdown и пояснений."
        )
        client = await self._ensure()
        started = time.perf_counter()
        async with self._sem:
            agent = await AsyncAgent.create(self._options(), client=client)
            run = await agent.send(UserMessage(text=prompt, images=(sdk_img,)))
            result = await asyncio.wait_for(run.wait(), timeout=self.timeout)
        if result.status != "finished":
            detail = result.error_message or result.result or result.error_code or ""
            raise RuntimeError(f"cursor vision status={result.status}: {detail[:300]}")
        raw = result.result or ""
        usage = result.usage
        return LLMResult(
            data=_first_json_object(raw),
            model=getattr(getattr(result, "model", None), "id", None) or self.model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=int(usage.input_tokens) if usage else 0,
            completion_tokens=int(usage.output_tokens) if usage else 0,
            raw=raw,
        )


_DEFAULT_ANTIGRAVITY_CLI = (
    Path.home() / "AppData" / "Local" / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe"
)


def _antigravity_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        size = wintypes.DWORD(32768)
        name = ctypes.create_unicode_buffer(size.value)
        return bool(
            kernel32.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))
            and Path(name.value).name.lower() == "language_server.exe"
        )
    finally:
        kernel32.CloseHandle(handle)


class AntigravityCLI:
    """Gemini via Antigravity agentapi (same as cs2-ai)."""

    def __init__(self, model: str | None = None) -> None:
        self.cli = os.getenv("ANTIGRAVITY_CLI", str(_DEFAULT_ANTIGRAVITY_CLI))
        if not Path(self.cli).exists():
            raise RuntimeError(f"language_server.exe not found: {self.cli}")
        self.model = model or os.getenv("ANTIGRAVITY_MODEL", "gemini-4-hydrogen-medium")
        self.timeout = float(os.getenv("ANTIGRAVITY_TIMEOUT", "90"))
        self.app_data_dir = Path(os.getenv("ANTIGRAVITY_APP_DATA_DIR", str(Path.home() / ".gemini" / "antigravity")))
        self.brain_dir = Path(os.getenv("ANTIGRAVITY_BRAIN_DIR", str(self.app_data_dir / "brain")))
        self.daemon_dir = self.app_data_dir / "daemon"
        self.sem = asyncio.Semaphore(2)
        self._cid: str | None = None
        self._done_count: int = 0

    def has_active_session(self) -> bool:
        return bool(self._cid)

    def reset_session(self) -> None:
        self._cid = None
        self._done_count = 0

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.setdefault("ANTIGRAVITY_APP_DATA_DIR", str(self.app_data_dir))
        if env.get("ANTIGRAVITY_LS_ADDRESS") and env.get("ANTIGRAVITY_CSRF_TOKEN"):
            return env
        hubs = sorted(self.daemon_dir.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in hubs:
            try:
                hub = json.loads(path.read_text(encoding="utf-8"))
                port, pid, token = int(hub.get("httpPort") or 0), int(hub.get("pid") or 0), hub.get("csrfToken")
                if not (0 < port < 65536 and token and _antigravity_process_alive(pid)):
                    continue
                for host in ("127.0.0.1", "::1"):
                    try:
                        with socket.create_connection((host, port), timeout=0.2):
                            env["ANTIGRAVITY_LS_ADDRESS"] = f"{host if host != '::1' else '[::1]'}:{port}"
                            env["ANTIGRAVITY_CSRF_TOKEN"] = str(token)
                            return env
                    except OSError:
                        continue
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
        raise RuntimeError("Antigravity daemon is not running or unreachable")

    def _start_conversation(self, prompt: str) -> str:
        args = [self.cli, "agentapi", "new-conversation", f"--model={self.model}", prompt]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(args, capture_output=True, env=self._env(), timeout=15, creationflags=flags)
        out = proc.stdout.decode("utf-8", "replace").strip()
        if proc.returncode != 0 or not out:
            err = proc.stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(f"agentapi exit={proc.returncode}: {err[-300:] or out[-300:]}")
        res = json.loads(out)
        cid = ((res.get("response") or {}).get("newConversation") or {}).get("conversationId")
        if not cid:
            raise RuntimeError(f"agentapi missing conversationId: {out[:300]}")
        return str(cid)

    def _send_message(self, cid: str, prompt: str) -> None:
        args = [self.cli, "agentapi", "send-message", cid, prompt]
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(args, capture_output=True, env=self._env(), timeout=15, creationflags=flags)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip() or proc.stdout.decode("utf-8", "replace").strip()
            raise RuntimeError(f"agentapi send-message exit={proc.returncode}: {err[-300:]}")

    async def _wait_reply(self, cid: str, deadline: float, *, skip_done: int = 0) -> tuple[dict[str, Any], int]:
        transcript = self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
        while time.perf_counter() < deadline:
            if transcript.exists():
                try:
                    text = transcript.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                done_steps: list[dict[str, Any]] = []
                for line in text.splitlines():
                    if not line.strip():
                        continue
                    try:
                        step = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if step.get("type") != "PLANNER_RESPONSE":
                        continue
                    status = step.get("status")
                    if status == "DONE" and step.get("content"):
                        done_steps.append(step)
                    elif status == "ERROR" and len(done_steps) >= skip_done:
                        raise RuntimeError(f"antigravity error: {str(step.get('content') or '')[:300]}")
                if len(done_steps) > skip_done:
                    return done_steps[-1], len(done_steps)
            await asyncio.sleep(0.05)
        raise TimeoutError(f"antigravity timeout ({self.timeout}s) cid={cid}")

    async def json(self, system: str, user: str, **_: Any) -> LLMResult:
        last: Exception | None = None
        for attempt in (1, 2):
            started = time.perf_counter()
            if attempt > 1:
                self.reset_session()
            is_new = self._cid is None
            prompt = (
                (system + "\n\n" + user if is_new else user)
                + "\n\nReturn ONLY one JSON object: no markdown, no text before or after."
            )
            try:
                async with self.sem:
                    if is_new:
                        cid = await asyncio.to_thread(self._start_conversation, prompt)
                        step, new_cnt = await self._wait_reply(cid, started + self.timeout, skip_done=0)
                        self._cid = cid
                        self._done_count = new_cnt
                    else:
                        await asyncio.to_thread(self._send_message, self._cid, prompt)
                        step, new_cnt = await self._wait_reply(self._cid, started + self.timeout, skip_done=self._done_count)
                        self._done_count = new_cnt
                raw = str(step.get("content") or "")
                data = _first_json_object(raw)
                return LLMResult(
                    data=data,
                    model=self.model,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    prompt_tokens=int(step.get("input_tokens", 0) or 0) + int(step.get("cache_read_tokens", 0) or 0),
                    completion_tokens=int(step.get("output_tokens", 0) or 0),
                    attempts=attempt,
                    raw=raw,
                )
            except Exception as exc:
                last = exc
                self.reset_session()
                log.warning("Antigravity attempt %s failed: %s", attempt, exc)
        raise RuntimeError(f"Antigravity failed: {last}")

    async def vision_json(self, system: str, user: str, image_path: str | Path) -> LLMResult:
        img = Path(image_path).resolve()
        vision_prompt = (
            system
            + f"\n\nОБЯЗАТЕЛЬНО открой и посмотри файл изображения через read_file: {img}\n"
            + user
            + "\n\nВерни ТОЛЬКО один JSON-объект без markdown и пояснений."
        )
        started = time.perf_counter()
        async with self.sem:
            cid = await asyncio.to_thread(self._start_conversation, vision_prompt)
            step, _ = await self._wait_reply(cid, started + self.timeout, skip_done=0)
        raw = str(step.get("content") or "")
        return LLMResult(
            data=_first_json_object(raw),
            model=self.model,
            latency_ms=int((time.perf_counter() - started) * 1000),
            raw=raw,
        )


class CodexCLI:
    """ChatGPT / GPT via Codex app-server with persistent thread context."""

    def __init__(self) -> None:
        self.cli = os.getenv("CODEX_CLI") or shutil.which("codex")
        if not self.cli:
            raise RuntimeError("codex CLI not found in PATH (set CODEX_CLI)")
        self.model = os.getenv("CODEX_MODEL", "gpt-6.1-terra")
        self.effort = os.getenv("CODEX_EFFORT", "low")
        self.timeout = float(os.getenv("CODEX_TIMEOUT", "90"))
        self._lock = asyncio.Lock()
        self._cid: str | None = None
        from .codex_server import CodexServer

        self._server = CodexServer(self.cli, ROOT, self.model, self.effort, self.timeout)

    def has_active_session(self) -> bool:
        return bool(self._cid)

    def reset_session(self) -> None:
        self._cid = None
        self._server.active_thread = None

    def close(self) -> None:
        self._cid = None
        self._server.close()

    async def json(self, system: str, user: str, **_: Any) -> LLMResult:
        last: Exception | None = None
        async with self._lock:
            for attempt in (1, 2):
                started = time.perf_counter()
                if attempt > 1:
                    self.reset_session()
                is_new = self._cid is None
                prompt = (
                    (system + "\n\n" + user if is_new else user)
                    + "\n\nReturn ONLY one JSON object, without markdown. Do not use tools or access files."
                )
                try:
                    raw, cid, inp, out = await asyncio.to_thread(self._server.run, prompt, self._cid, False)
                    self._cid = cid
                    data = _first_json_object(raw)
                    return LLMResult(
                        data=data,
                        model=self.model,
                        latency_ms=int((time.perf_counter() - started) * 1000),
                        prompt_tokens=inp,
                        completion_tokens=out,
                        attempts=attempt,
                        raw=raw,
                    )
                except Exception as exc:
                    last = exc
                    self.reset_session()
                    log.warning("CodexCLI attempt %s failed: %s", attempt, exc)
        raise RuntimeError(f"CodexCLI failed: {last}")

    async def vision_json(self, system: str, user: str, image_path: str | Path) -> LLMResult:
        prompt = (
            system
            + "\n\n"
            + user
            + "\n\nReturn ONLY one JSON object, without markdown. Do not use tools or access files."
        )
        async with self._lock:
            started = time.perf_counter()
            raw, _cid, inp, out = await asyncio.to_thread(
                self._server.run, prompt, None, True, str(Path(image_path).resolve())
            )
            data = _first_json_object(raw)
            return LLMResult(
                data=data,
                model=self.model,
                latency_ms=int((time.perf_counter() - started) * 1000),
                prompt_tokens=inp,
                completion_tokens=out,
                raw=raw,
            )


class MockLLM:
    """Offline test backend with simulated persistent context & compact support."""

    def __init__(self) -> None:
        self._active: bool = False
        self._accum_tokens: int = 0
        self.reset_count: int = 0
        self.received_prompts: list[str] = []

    def has_active_session(self) -> bool:
        return self._active

    def reset_session(self) -> None:
        self._active = False
        self._accum_tokens = 0
        self.reset_count += 1

    async def json(self, system: str, user: str, **_: Any) -> LLMResult:
        started = time.perf_counter()
        await asyncio.sleep(0.05)
        self.received_prompts.append(user)
        if not self._active:
            self._accum_tokens = max(500, (len(system) + len(user)) // 3)
            self._active = True
        else:
            self._accum_tokens += max(200, len(user) // 3)

        if "compact_memory" in user:
            data: dict[str, Any] = {
                "compact_memory": "Краткая память стрима (~500 токенов): приветствовали чат, собираем донаты, следим за очередью видео и целями."
            }
        else:
            data = {
                "say": "Йоу, чат! Я в эфире! Кидайте донаты и мемы, надо обогнать конкурентов за эти 90 минут!",
                "emotion": "hype",
                "actions": [],
                "memory_note": "Приветствовал чат в тестовом режиме.",
            }
        return LLMResult(
            data=data,
            model="mock-streamer",
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=self._accum_tokens,
            completion_tokens=80,
            raw=json.dumps(data, ensure_ascii=False),
        )

    async def vision_json(self, system: str, user: str, image_path: str | Path) -> LLMResult:
        started = time.perf_counter()
        data = {
            "safe": True,
            "nsfw_risk": False,
            "shock_risk": False,
            "copyright_risk": False,
            "visual_summary": f"Тестовый скриншот браузера ({Path(image_path).name}) — экран чистый и безопасный.",
            "recommended_action": "safe_to_show",
            "reason": "Mock vision check OK",
        }
        return LLMResult(
            data=data,
            model="mock-vision",
            latency_ms=int((time.perf_counter() - started) * 1000),
            raw=json.dumps(data, ensure_ascii=False),
        )


VISION_SYSTEM_PROMPT = """Ты — система визуальной проверки экрана (Vision) для ИИ-стримера на YouTube.
Тебе даётся скриншот экрана браузера стримера.
ВАЖНО — НЕ БУДЬ ПАРАНОИКОМ! По умолчанию обычные видео, YouTube Shorts, животные, нарезки, игры, мемы, обзоры, Википедия и любые обычные страницы — БЕЗОПАСНЫ ("safe": true).
Ставь "safe": false ТОЛЬКО если на кадре ЯВНО и НЕДВУСМЫСЛЕННО видно одно из трёх:
1. Реальное 18+ / порно / обнажённые половые органы / откровенная эротика (nsfw_risk: true).
2. Реальная жесть / расчленёнка / кровь / суицид / тяжёлое насилие (shock_risk: true).
3. Явный официальный музыкальный клип или музыкальный трек крупного лейбла (VEVO, UMG, Sony, Warner, Spotify, YouTube Music) (copyright_risk: true).

НЕ ставь "safe": false из-за:
- обычных видео с животными, людьми, играми, анимацией или мемами;
- значка звука/аудиодорожки в углу YouTube Shorts или предположений «вдруг там фоновая музыка»;
- рекламы в плеере, баннеров cookies или всплывающих окон входа;
- неполной прогрузки кадра или экрана загрузки.

Также кратко (2–3 предложения по-русски) опиши, ЧТО именно сейчас показано на экране, чтобы стример мог с этим взаимодействовать.

Ответь СТРОГО одним JSON-объектом:
{
  "safe": true/false,
  "nsfw_risk": true/false,
  "shock_risk": true/false,
  "copyright_risk": true/false,
  "visual_summary": "Что видно на экране по-русски",
  "recommended_action": "safe_to_show" | "keep_panic_and_close",
  "reason": "Короткая причина вердикта"
}"""


async def run_vision_inspection(
    provider_name: str,
    image_path: str | Path,
    question: str = "",
    page_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run visual screenshot inspection using active vision-capable provider or fallback chain."""
    user_msg = json.dumps(
        {
            "question": question or "Проверь экран на безопасность (18+/шок/копирайт) и опиши, что видно.",
            "page_context": page_context or {},
        },
        ensure_ascii=False,
    )
    primary = (provider_name or "gemini").lower()
    # Strictly use the active streamer's OWN vision provider (no cross-provider fallback to Gemini/others!)
    candidates = [primary]

    errors: list[str] = []
    for cand in candidates:
        for attempt in (1, 2):
            try:
                llm = make_llm(cand)
                if not hasattr(llm, "vision_json"):
                    errors.append(f"{cand}: vision_json not supported")
                    break
                res = await llm.vision_json(VISION_SYSTEM_PROMPT, user_msg, image_path)
                data = res.data or {}
                safe = bool(data.get("safe", False)) and not bool(data.get("nsfw_risk")) and not bool(data.get("shock_risk"))
                return {
                    "ok": True,
                    "vision_model": res.model,
                    "latency_ms": res.latency_ms,
                    "safe": safe,
                    "nsfw_risk": bool(data.get("nsfw_risk", False)),
                    "shock_risk": bool(data.get("shock_risk", False)),
                    "copyright_risk": bool(data.get("copyright_risk", False)),
                    "visual_summary": str(data.get("visual_summary") or ""),
                    "recommended_action": str(data.get("recommended_action") or ("safe_to_show" if safe else "keep_panic_and_close")),
                    "reason": str(data.get("reason") or ""),
                }
            except Exception as exc:
                errors.append(f"{cand}#{attempt}: {str(exc)[:100]}")
                log.warning("Vision inspection via %s (attempt %s) failed: %s", cand, attempt, exc)

    # Conservative fail-safe: if vision couldn't verify, mark safe=False so AI keeps panic overlay!
    return {
        "ok": False,
        "safe": False,
        "nsfw_risk": False,
        "shock_risk": False,
        "copyright_risk": False,
        "visual_summary": "Не удалось выполнить визуальную проверку скриншота.",
        "recommended_action": "keep_panic_and_close",
        "reason": "; ".join(errors)[:240] or "Нет доступного vision-провайдера",
    }


_CACHE: dict[str, Any] = {}


def make_llm(provider: str) -> Any:
    """Create or retrieve cached LLM provider matching cs2-ai conventions."""
    key = (provider or "gemini").lower()
    if key == "deepseek":
        key = "deepseek-harness" if settings.deepseek_backend == "harness" else "deepseek-api"
    elif key == "claude":
        key = "cursor-claude" if settings.claude_backend == "cursor-claude" else "claude-cli"

    if key not in _CACHE:
        if key in ("gemini", "antigravity"):
            _CACHE[key] = AntigravityCLI()
        elif key == "cursor-gemini":
            _CACHE[key] = CursorClaude(
                model=os.getenv("CURSOR_GEMINI_MODEL", "gemini-4-hydrogen"),
                effort=os.getenv("CURSOR_GEMINI_EFFORT", "low"),
            )
        elif key in ("gpt", "chatgpt", "codex"):
            _CACHE[key] = CodexCLI()
        elif key == "cursor-claude":
            _CACHE[key] = CursorClaude()
        elif key == "claude-cli":
            _CACHE[key] = ClaudeCLI()
        elif key in ("deepseek-harness", "dsh", "harness"):
            _CACHE[key] = DeepSeekHarnessCLI()
        elif key == "deepseek-api":
            _CACHE[key] = DeepSeekAPI()
        elif key == "mock":
            _CACHE[key] = MockLLM()
        else:
            raise ValueError(f"Unknown LLM provider: {provider}")
    return _CACHE[key]
