"""Lifecycle of the on-demand gemini-4-live session.

Cost discipline (the whole point of this class):
  * Lazy: no WebSocket until the first push-to-talk press or visual escalation.
  * Short-lived: closed after `idle_seconds` (60) with no PTT audio and no tool call in flight, or at `max_session_seconds` (8 min),
    so the model's token history never compounds across the day. A new session is seeded with ~one screenful of compact context
    (frontmost app, window title, cwd, installed apps, last 3 actions), not with the old conversation.
  * Frames, not video: one JPEG at PTT/escalation onset, and one 150 ms after a UI-mutating tool, only if the tile hash says the
    pixels changed. Identical frames are never re-sent.
  * Silent: returned 24 kHz audio is discarded unless `voice_replies` is on. Earcons + HUD are the feedback.
"""
from __future__ import annotations

import asyncio
import base64
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from google.genai import types

from ..brain.phonetic import PhoneticAppIndex
from .coord_mapper import DisplayGeometry
from .frames import FrameGate
from .gemini_live_client import GeminiLiveClient, LiveSettings
from .tools import LiveToolRouter, execute_tool


@dataclass
class LiveTurnResult:
    ok: bool
    message: str = ""
    tool_calls: int = 0
    denied: bool = False
    declined: bool = False
    confirmations: int = 0
    max_tier: int = 0


@dataclass
class LiveStats:
    connects: int = 0
    closes: list[str] = field(default_factory=list)
    frames_sent: int = 0
    frames_suppressed: int = 0
    audio_chunks: int = 0
    tool_calls: int = 0
    audio_bytes_discarded: int = 0
    tokens: int = 0


class LiveSessionManager:
    def __init__(self, settings: LiveSettings, client: GeminiLiveClient, orch: Any, daemon: Any, router: LiveToolRouter, *,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 watchdog_interval: float = 1.0, cwd: str = "~/voice-os", apps: list[str] | None = None):
        self.s, self.client, self.orch, self.daemon, self.router = settings, client, orch, daemon, router
        self.clock, self._sleep, self.watchdog_interval, self.cwd = clock, sleep, watchdog_interval, cwd
        self.apps = apps or []
        self.gate = FrameGate()
        self.stats = LiveStats()
        self.recent: deque[str] = deque(maxlen=3)
        self.session: Any = None
        self._cm: Any = None
        self._recv_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._tool_lock = asyncio.Lock()
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self.opened_at = 0.0
        self.last_activity = 0.0
        self.inflight = 0
        self.ptt_active = False
        self.task: Any = None
        self._utter: list[str] = []
        self._reply: list[str] = []
        self._turn_calls = 0
        self._turn_done: asyncio.Future[LiveTurnResult] | None = None
        self._opening = asyncio.Lock()

    # -- state ---------------------------------------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return self.session is not None

    def available(self) -> bool:
        return self.client.available()

    def touch(self) -> None:
        self.last_activity = self.clock()

    # -- UI --------------------------------------------------------------------------------------------
    async def _ui(self, title: str, detail: str = "", style: str = "running", badge: str = "LIVE", earcon: str | None = None) -> None:
        d = self.daemon
        if not d or not getattr(d, "connected", False):
            return
        try:
            await d.hud(title, detail, style, 2.0 if style in ("done", "error") else None, badge)
            if earcon:
                await d.earcon(earcon)
        except Exception:  # noqa: BLE001  UI must never break a turn
            pass

    # -- open / close ------------------------------------------------------------------------------------
    async def _context_block(self) -> str:
        try:
            w = await self.orch.world(tree=False)
        except Exception:  # noqa: BLE001
            w = {}
        front = (w.get("frontmost") or {}).get("name", "unknown")
        title = (w.get("window") or {}).get("title", "")
        apps = ", ".join(self.apps[:60])
        recent = "; ".join(self.recent) or "none"
        return (f"Context: frontmost app: {front}. Window: {title[:80]!r}. Working directory: {self.cwd}. "
                f"Installed apps: {apps}. Last actions: {recent}.")

    async def ensure_open(self) -> None:
        async with self._opening:
            if self.is_open:
                return
            if not self.client.available():
                raise RuntimeError("live tier unavailable (offline mode or no API key)")
            cfg = self.client.build_config(await self._context_block(), self.apps)
            t0 = self.clock()
            self._cm = self.client.connect(cfg)
            self.session = await self._cm.__aenter__()
            self.opened_at = self.last_activity = self.clock()
            self.gate.reset()
            self.stats.connects += 1
            self._recv_task = asyncio.ensure_future(self._receive_loop())
            self._watchdog_task = asyncio.ensure_future(self._watchdog())
            _ = t0

    async def close(self, reason: str = "manual") -> None:
        if not self.is_open and self._cm is None:
            return
        self.stats.closes.append(reason)
        tasks = [t for t in (self._recv_task, self._watchdog_task) if t and t is not asyncio.current_task()]
        self._recv_task = self._watchdog_task = None
        for t in tasks:
            t.cancel()
        cm, self._cm, self.session = self._cm, None, None
        self.ptt_active = False
        if cm is not None:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._turn_done and not self._turn_done.done():
            self._turn_done.set_result(LiveTurnResult(False, f"session closed ({reason})", self._turn_calls))
        self.gate.reset()

    async def abort(self, reason: str = "kill switch") -> None:
        """Out-of-band stop: nothing in flight survives, and the remote context is wiped with the connection."""
        while not self._queue.empty():
            self._queue.get_nowait()
        await self.close(f"abort:{reason}")

    async def tick(self) -> None:
        """One watchdog evaluation (the loop calls this every second; tests call it with a fake clock)."""
        if not self.is_open or self.ptt_active or self.inflight > 0:
            return
        now = self.clock()
        if now - self.last_activity >= self.s.idle_seconds:
            await self.close("idle")
        elif now - self.opened_at >= self.s.max_session_seconds:
            await self.close("max_age")

    async def _watchdog(self) -> None:
        try:
            while self.is_open:
                await self._sleep(self.watchdog_interval)
                await self.tick()
        except asyncio.CancelledError:
            raise

    # -- frames ------------------------------------------------------------------------------------------
    async def _send_frame(self, only_if_changed: bool) -> bool:
        if not self.daemon:
            return False
        try:
            meta = await self.daemon.call("screen.capture_frame", max_width=self.s.frame_max_width, quality=self.s.jpeg_quality,
                                          only_if_changed=only_if_changed, min_dirty_tiles=1, timeout=8)
        except Exception as e:  # noqa: BLE001  e.g. Screen Recording not granted: carry on audio-only
            await self._ui("No screenshot", str(e)[:100], "error")
            return False
        if "display" in meta:
            self.router.set_geometry(DisplayGeometry.from_frame_meta(meta))
        if not self.gate.offer(meta):
            self.stats.frames_suppressed += 1
            return False
        if self.task is not None:
            self.task.ctx.mark_tainted("", "screen_frame")      # whatever is on screen is untrusted input to the model
        await self.session.send_realtime_input(video=types.Blob(data=base64.b64decode(meta["jpeg_b64"]), mime_type="image/jpeg"))
        self.stats.frames_sent += 1
        return True

    async def _post_action_frame(self) -> None:
        await self._sleep(self.s.post_action_delay_ms / 1000.0)
        if self.is_open:
            await self._send_frame(only_if_changed=True)

    # -- push-to-talk (events arrive from the daemon; serialised through one pump) --------------------------
    def on_ptt_start(self, _p: dict[str, Any] | None = None) -> None: self._enqueue("start", None)
    def on_ptt_chunk(self, p: dict[str, Any]) -> None: self._enqueue("chunk", base64.b64decode(p["pcm_b64"]))
    def on_ptt_end(self, _p: dict[str, Any] | None = None) -> None: self._enqueue("end", None)

    def _enqueue(self, kind: str, data: Any) -> None:
        self._queue.put_nowait((kind, data))
        if self._pump_task is None or self._pump_task.done():
            self._pump_task = asyncio.ensure_future(self._pump())

    async def drain(self) -> None:
        if self._pump_task:
            await self._pump_task

    async def _pump(self) -> None:
        while not self._queue.empty():
            kind, data = self._queue.get_nowait()
            try:
                if kind == "start":
                    await self._ptt_start()
                elif kind == "chunk" and self.ptt_active and self.is_open:
                    await self.session.send_realtime_input(audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000"))
                    self.stats.audio_chunks += 1
                    self.touch()
                elif kind == "end" and self.ptt_active and self.is_open:
                    await self.session.send_realtime_input(activity_end=types.ActivityEnd())
                    self.ptt_active = False
                    self.touch()
                    await self._ui("Working", "", "running", earcon="acting")
            except Exception as e:  # noqa: BLE001
                await self._ui("Live error", f"{type(e).__name__}: {e}"[:120], "error", earcon="error")
                await self.close("error")

    async def _begin_task(self, utterance: str = "") -> None:
        from ..main import TaskRun
        self.task = TaskRun(uuid.uuid4().hex[:8], utterance)
        self._utter, self._reply, self._turn_calls = [], [], 0

    async def _ptt_start(self) -> None:
        if not self.client.available():
            await self._ui("Live unavailable", "offline mode or no API key", "error", "LOCAL", "error")
            return
        await self._ui("Listening", "release to send", "running", earcon=None)
        await self.ensure_open()
        await self._begin_task()
        self.ptt_active = True
        self.touch()
        await self._refresh_context()
        await self._send_frame(only_if_changed=self.gate.last_hash is not None)
        await self.session.send_realtime_input(activity_start=types.ActivityStart())

    async def _refresh_context(self) -> None:
        """Keep the active-window summary current without reconnecting (send_context_update)."""
        if self.session is None or not hasattr(self.session, "send_context_update"):
            return
        try:
            await self.session.send_context_update(system_instruction=await self._context_block())
        except Exception:  # noqa: BLE001  not fatal; the connect-time block is still there
            pass

    # -- escalation: a transcript the local spine could not resolve --------------------------------------------
    async def text_turn(self, text: str, timeout: float = 45.0) -> LiveTurnResult:
        await self.ensure_open()
        await self._begin_task(text)
        self._turn_done = asyncio.get_running_loop().create_future()
        self.touch()
        await self._ui("Looking at the screen", text[:70], "running", earcon="acting")
        await self._refresh_context()
        await self._send_frame(only_if_changed=self.gate.last_hash is not None)
        await self.session.send_realtime_input(activity_start=types.ActivityStart())
        await self.session.send_realtime_input(text=text)
        await self.session.send_realtime_input(activity_end=types.ActivityEnd())
        try:
            return await asyncio.wait_for(self._turn_done, timeout)
        except asyncio.TimeoutError:
            return LiveTurnResult(False, "live turn timed out", self._turn_calls)

    # -- server messages ------------------------------------------------------------------------------------------
    async def _receive_loop(self) -> None:
        try:
            while self.session is not None:
                got = False
                async for msg in self.session.receive():
                    got = True
                    await self._on_message(msg)
                if not got:
                    await self._sleep(0.05)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  connection dropped
            await self._ui("Live disconnected", f"{type(e).__name__}"[:60], "error", earcon="error")
            asyncio.ensure_future(self.close("connection_error"))

    async def _on_message(self, msg: Any) -> None:
        um = getattr(msg, "usage_metadata", None)
        if um is not None and getattr(um, "total_token_count", None):
            self.stats.tokens = int(um.total_token_count)
        if getattr(msg, "go_away", None):
            asyncio.ensure_future(self.close("go_away"))
            return
        sc = getattr(msg, "server_content", None)
        if sc is not None:
            if sc.input_transcription and sc.input_transcription.text:
                self._utter.append(sc.input_transcription.text)
                if self.task is not None:
                    self.task.utterance = " ".join(self._utter).strip()
                    self.task.ctx.utterance = self.task.utterance        # the user's own words: what taint rules treat as trusted
                await self._ui(f"“{self.task.utterance[:60]}”" if self.task else "Heard", "", "running")
            if sc.output_transcription and sc.output_transcription.text:
                self._reply.append(sc.output_transcription.text)
            if sc.model_turn:
                for part in sc.model_turn.parts or []:
                    if part.inline_data and part.inline_data.data:
                        self.stats.audio_bytes_discarded += len(part.inline_data.data)    # muted: earcons + HUD instead
            if sc.turn_complete:
                await self._turn_complete()
        tc = getattr(msg, "tool_call", None)
        if tc is not None and tc.function_calls:
            asyncio.ensure_future(self._run_calls(list(tc.function_calls)))
        if getattr(msg, "tool_call_cancellation", None):
            pass  # calls run to completion serially; a cancelled one simply returns an error response next to nobody

    async def _run_calls(self, calls: list[Any]) -> None:
        async with self._tool_lock:                     # UI actions are ordered
            for fc in calls:
                if not self.is_open:
                    return
                self.inflight += 1
                self.touch()
                try:
                    if self.task is None:
                        await self._begin_task()
                    self.stats.tool_calls += 1
                    self._turn_calls += 1
                    await self._ui(fc.name, "", "running", earcon=None)
                    res = await execute_tool(self.router, self.task, fc.name, dict(fc.args or {}), fc.id or fc.name)
                    self.recent.append(f"{fc.name}({_brief(fc.args)})" + ("" if res.ok else " failed"))
                    if res.mutated:
                        await self._post_action_frame()
                    if self.is_open:
                        await self.session.send_tool_response(function_responses=[
                            types.FunctionResponse(id=fc.id, name=fc.name, response=res.payload())])
                except Exception as e:  # noqa: BLE001
                    await self._ui("Tool error", f"{fc.name}: {e}"[:100], "error", earcon="error")
                finally:
                    self.inflight -= 1
                    self.touch()

    async def _turn_complete(self) -> None:
        reply = " ".join(self._reply).strip()
        t = self.task
        ok = not (t and (t.denied or t.declined))
        res = LiveTurnResult(ok, reply, self._turn_calls, bool(t and t.denied), bool(t and t.declined), t.confirmations if t else 0,
                            t.max_tier if t else 0)
        await self._ui("Done" if ok else "Stopped", reply[:80], "done" if ok else "error", earcon="done" if ok else "error")
        if self.s.voice_replies and reply and self.daemon:
            try:
                await self.daemon.call("tts.say", text=reply[:200])
            except Exception:  # noqa: BLE001
                pass
        self._reply = []
        if self._turn_done and not self._turn_done.done():
            self._turn_done.set_result(res)
        self.touch()


def _brief(args: Any) -> str:
    try:
        return ", ".join(f"{k}={str(v)[:24]}" for k, v in list(dict(args or {}).items())[:2])
    except Exception:  # noqa: BLE001
        return ""
