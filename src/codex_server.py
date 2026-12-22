"""Persistent Codex app-server JSON-RPC connection (ported from cs2-ai)."""
from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tomllib
from collections import deque
from pathlib import Path

log = logging.getLogger("streamer.codex_server")


class CodexServer:
    def __init__(self, cli: str, cwd: Path, model: str, effort: str, timeout: float):
        self.cli, self.cwd, self.model, self.effort, self.timeout = cli, cwd, model, effort, timeout
        self.proc = None
        self.events = None
        self.pending: list[dict] = []
        self.stderr: deque[str] = deque(maxlen=20)
        self.seq = 0
        self.active_thread: str | None = None
        atexit.register(self.close)

    def _reader(self, stream, events):
        try:
            for line in stream:
                try:
                    events.put(json.loads(line))
                except (ValueError, UnicodeDecodeError):
                    log.warning("invalid Codex server output: %r", line[:200])
        finally:
            events.put(None)

    def _read_stderr(self, stream):
        for line in stream:
            self.stderr.append(line.rstrip())

    def _send(self, obj):
        if not self.proc or self.proc.poll() is not None:
            raise RuntimeError("Codex app-server terminated")
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _next(self, deadline: float):
        try:
            msg = self.events.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError(f"Codex app-server timeout ({self.timeout}s)") from None
        if msg is None:
            raise RuntimeError("Codex app-server terminated: " + " | ".join(self.stderr)[-500:])
        if "method" in msg and "id" in msg:
            self._send({"id": msg["id"], "error": {"code": -32601, "message": "Server requests are not supported"}})
            return self._next(deadline)
        return msg

    def _request(self, method: str, params: dict, deadline: float):
        self.seq += 1
        ident = self.seq
        self._send({"id": ident, "method": method, "params": params})
        while True:
            msg = self._next(deadline)
            if msg.get("id") == ident and ("result" in msg or "error" in msg):
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg["result"]
            if "method" in msg:
                self.pending.append(msg)

    def _start(self, deadline: float):
        if self.proc and self.proc.poll() is None:
            return
        self.close()
        self.events = queue.Queue()
        self.pending = []
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        args = [self.cli, "app-server", "--disable", "plugins", "--listen", "stdio://"]
        configs = [
            Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml",
            self.cwd / ".codex" / "config.toml",
        ]
        names: set[str] = set()
        for config in configs:
            try:
                with config.open("rb") as f:
                    names.update(tomllib.load(f).get("mcp_servers", {}))
            except FileNotFoundError:
                pass
        for name in sorted(names):
            args.extend(["-c", f'mcp_servers.{name}={{command="unused",enabled=false}}'])
        self.proc = subprocess.Popen(
            args,
            cwd=str(self.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=flags,
        )
        threading.Thread(target=self._reader, args=(self.proc.stdout, self.events), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(self.proc.stderr,), daemon=True).start()
        self._request("initialize", {"clientInfo": {"name": "ai_streamer", "version": "1.0"}}, deadline)
        self._send({"method": "initialized", "params": {}})
        log.info("Codex app-server started pid=%s model=%s", self.proc.pid, self.model)

    def close(self):
        proc, self.proc = self.proc, None
        self.active_thread = None
        if proc:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=2)
            except Exception:
                proc.kill()
                proc.wait(timeout=2)
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()

    def _unsubscribe(self, tid: str | None, deadline: float):
        if tid:
            try:
                self._request("thread/unsubscribe", {"threadId": tid}, deadline)
            except Exception as exc:
                log.warning("Codex unsubscribe failed: %s", exc)

    def run(self, prompt: str, cid: str | None, ephemeral: bool, image_path: str | None = None):
        deadline = time.monotonic() + self.timeout
        try:
            self._start(deadline)
            if cid and cid != self.active_thread:
                raise RuntimeError("Codex conversation is no longer active")
            if not cid:
                if not ephemeral:
                    self._unsubscribe(self.active_thread, deadline)
                    self.active_thread = None
                result = self._request(
                    "thread/start",
                    {
                        "model": self.model,
                        "cwd": str(self.cwd),
                        "approvalPolicy": "never",
                        "sandbox": "read-only",
                        "ephemeral": bool(ephemeral),
                    },
                    deadline,
                )
                cid = result["thread"]["id"]
                if not ephemeral:
                    self.active_thread = cid
            turn_input: list[dict] = [{"type": "text", "text": prompt}]
            if image_path and Path(image_path).exists():
                turn_input.append({"type": "localImage", "path": str(Path(image_path).resolve())})
            response = self._request(
                "turn/start",
                {
                    "threadId": cid,
                    "input": turn_input,
                    "model": self.model,
                    "effort": self.effort,
                },
                deadline,
            )
            turn_id = response["turn"]["id"]
            text, inp, out = "", 0, 0
            while True:
                msg = self.pending.pop(0) if self.pending else self._next(deadline)
                method, params = msg.get("method"), msg.get("params") or {}
                if params.get("threadId") != cid:
                    continue
                if params.get("turnId") not in (None, turn_id):
                    continue
                if method == "item/completed":
                    item = params.get("item") or {}
                    if item.get("type") == "agentMessage" and item.get("text"):
                        text = item["text"]
                elif method == "thread/tokenUsage/updated":
                    usage = params.get("tokenUsage", {}).get("last", {})
                    inp, out = int(usage.get("inputTokens", 0)), int(usage.get("outputTokens", 0))
                elif method == "turn/completed" and (params.get("turn") or {}).get("id") == turn_id:
                    turn = params["turn"]
                    if turn.get("status") != "completed":
                        raise RuntimeError(f"Codex turn {turn.get('status')}: {turn.get('error')}")
                    break
            if not text:
                raise ValueError("Codex returned no agent message")
            if ephemeral:
                self._unsubscribe(cid, deadline)
            return text, cid, inp, out
        except Exception:
            self.close()
            raise
