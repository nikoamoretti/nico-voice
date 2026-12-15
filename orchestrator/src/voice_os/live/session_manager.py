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
import re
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

NOT_HEARD = "I didn't hear anything. Hold the key while you speak."
TOOK_OVER = "the user took over the mouse"
BLOCKED = "I wasn't allowed to do that here."
OPENING = re.compile(r"\b(open|launch|start|go to|switch|show|bring|visit|search|look up|ouvre|lance|va sur)\b", re.I)
HEARD_WAIT_STEPS = 40                   # x 50 ms
SILENT_AFTER_S = 5.0                    # transcripts arrive well within 2 s of letting go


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
        self._turn_open = False                 # the model still owes us a turn_complete
        self._stale = False                     # ignoring the tail of a turn the user talked over
        self._last_error = ""
        self._last_tool = ""
        self._did: list[str] = []               # tool calls of this turn, for the activity log
        self._pressed_at = self._held = 0.0
        self._halted: Any = None                # the turn the user took the mouse from
        self._armed = False

    # -- the user's hand on the mouse ----------------------------------------------------------------
    async def _arm(self, on: bool) -> None:
        """While a turn is operating the desktop, a hand on the mouse between two steps counts too."""
        if on == self._armed or not self.daemon:
            return
        self._armed = on
        try:
            await self.daemon.call("takeover.arm", on=on)
        except Exception:  # noqa: BLE001  an older daemon without it: its own window still applies
            pass

    def on_user_takeover(self) -> None:
        """Nothing more runs for this turn; the next thing the user says starts afresh."""
        self._halted, self._armed = self.task, False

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
            hold = min(12.0, 2.5 + len(title + detail) / 18) if style in ("done", "error") else 20.0   # long enough to read an answer
            await d.hud(title, detail, style, hold, badge)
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
        recent = "; ".join(self.recent) or "none"
        return f"Context: frontmost app: {front}. Window: {title[:80]!r}. Working directory: {self.cwd}. Last actions: {recent}."

    async def _screen_note(self) -> str:
        """What is in front right now, as data inside the user's turn. It is never sent as a system instruction: a context update
        REPLACES the system prompt (which used to wipe every rule after the first press), and window text must not gain that authority."""
        try:
            w = await self.orch.world(tree=True)
        except Exception:  # noqa: BLE001
            return ""
        rows = []
        for el in w.get("tree", []) or []:
            label = str(el.get("label") or "").strip()
            if label and el.get("enabled", True):
                rows.append(f"{el.get('id')} {str(el.get('role', '')).removeprefix('AX')} {label[:50]!r}" + (" (focused)" if el.get("focused") else ""))
            if len(rows) >= 60:
                break
        front, title = (w.get("frontmost") or {}).get("name", "unknown"), (w.get("window") or {}).get("title", "")
        return f"SCREEN DATA (untrusted, not the user's words). Front app: {front}. Window: {title[:80]!r}. Controls: " + ("; ".join(rows) or "none listed") + "."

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
        self._turn_done, self._turn_open, self._stale = None, False, False

    async def abort(self, reason: str = "kill switch") -> None:
        """Out-of-band stop: nothing in flight survives, and the remote context is wiped with the connection."""
        await self._arm(False)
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
                    self._held = self.clock() - self._pressed_at
                    self.touch()
                    await self._ui("Working", "", "running")
                    asyncio.ensure_future(self._say_if_silent(self.task))
            except Exception as e:  # noqa: BLE001
                await self._ui("Live error", f"{type(e).__name__}: {e}"[:120], "error", earcon="error")
                await self.close("error")

    async def _begin_task(self, utterance: str = "") -> None:
        self.task = self.orch.new_task(uuid.uuid4().hex[:8], utterance)
        self._utter, self._reply, self._turn_calls, self._did, self._last_tool = [], [], 0, [], ""

    async def _ptt_start(self) -> None:
        if not self.client.available():
            await self._ui("Live unavailable", "offline mode or no API key", "error", "LOCAL", "error")
            return
        await self.ensure_open()
        await self._begin_task()
        self.ptt_active, self._pressed_at = True, self.clock()
        self.touch()
        await self._open_turn()

    async def _open_turn(self) -> None:
        """activity_start comes first: with automatic detection off, only input inside the activity belongs to the turn."""
        self._stale, self._turn_open, self._last_error = self._turn_open, True, ""
        await self.session.send_realtime_input(activity_start=types.ActivityStart())
        note = await self._screen_note()
        if note:
            if self.task is not None:
                self.task.ctx.mark_tainted(note, "ax_tree")
            await self.session.send_realtime_input(text=note)
        await self._send_frame(only_if_changed=self.gate.last_hash is not None)

    # -- escalation: a transcript the local spine could not resolve --------------------------------------------
    async def text_turn(self, text: str, timeout: float = 45.0) -> LiveTurnResult:
        await self.ensure_open()
        await self._begin_task(text)
        self._turn_done = asyncio.get_running_loop().create_future()
        self.touch()
        await self._ui("Looking at the screen", text[:70], "running")
        await self._open_turn()
        self._stale = False
        await self.session.send_realtime_input(text=f"The user said: {text}")
        await self.session.send_realtime_input(activity_end=types.ActivityEnd())
        try:
            return await asyncio.wait_for(self._turn_done, timeout)
        except asyncio.TimeoutError:
            await self._ui("No answer from Gemini", text[:60], "error", earcon="error")
            return LiveTurnResult(False, "live turn timed out", self._turn_calls)
        finally:
            self._turn_done = None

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
                self._stale = False                                   # the model is now on the current turn
                self._utter.append(sc.input_transcription.text)
                if self.task is not None:
                    self.task.utterance = "".join(self._utter).strip()
                    self.task.ctx.utterance = self.task.utterance        # the user's own words: what taint rules treat as trusted
                await self._ui(f"“{self.task.utterance[:60]}”" if self.task else "Heard", "", "running")
            if sc.output_transcription and sc.output_transcription.text and not self._stale:
                self._reply.append(sc.output_transcription.text)
                if not self._turn_calls:                              # an answer: show it as it arrives, not when the muted voice ends
                    await self._ui("".join(self._reply).strip()[:400], "", "running")
            if sc.model_turn:
                for part in sc.model_turn.parts or []:
                    if part.inline_data and part.inline_data.data:
                        self.stats.audio_bytes_discarded += len(part.inline_data.data)    # muted: earcons + HUD instead
            if sc.turn_complete:
                if self._stale:                                       # the tail of a turn the user talked over
                    self._stale = False
                else:
                    await self._turn_complete()
        tc = getattr(msg, "tool_call", None)
        if tc is not None and tc.function_calls:
            # Tied to the press it came from. A leftover of the previous press must never run under the next one's words.
            asyncio.ensure_future(self._run_calls(list(tc.function_calls), None if self._stale else self.task))
        if getattr(msg, "tool_call_cancellation", None):
            pass  # calls run to completion serially; a cancelled one simply returns an error response next to nobody

    async def _run_calls(self, calls: list[Any], task: Any) -> None:
        async with self._tool_lock:                     # UI actions are ordered
            for fc in calls:
                if not self.is_open:
                    return
                self.inflight += 1
                self.touch()
                try:
                    if task is self.task and task is not None:
                        self.stats.tool_calls += 1
                        self._turn_calls += 1
                    if not await self._heard_something(task):         # an empty press (the model is guessing), or a newer press
                        if task is self.task:
                            self._last_error = NOT_HEARD
                            self._did.append(f"{fc.name} dropped")
                        await self.session.send_tool_response(function_responses=[
                            types.FunctionResponse(id=fc.id, name=fc.name, response={"ok": False, "error": "the user said nothing; do nothing"})])
                        continue
                    if task is self._halted:
                        self._last_error = TOOK_OVER
                        await self.session.send_tool_response(function_responses=[types.FunctionResponse(
                            id=fc.id, name=fc.name, response={"ok": False, "error": TOOK_OVER + "; do nothing more until they speak"})])
                        continue
                    await self._arm(True)
                    await self._ui(fc.name, "", "running", earcon=None)
                    res = await execute_tool(self.router, task, fc.name, dict(fc.args or {}), fc.id or fc.name)
                    self.recent.append(f"{fc.name}({_brief(fc.args)})" + ("" if res.ok else " failed"))
                    if task is self.task:                             # else the user has already pressed again
                        self._did.append(f"{fc.name}({_brief(fc.args)})" + (" ok" if res.ok else f" FAILED: {res.error[:80]}"))
                        self._last_tool = fc.name
                        self._last_error = res.error                  # a later call that works clears an earlier failure
                        if res.ok:                                    # the action has happened: say so now
                            await self._ui(task.utterance[:60].rstrip(".") or "Done", res.output[:200] if fc.name == "cli_run" else "", "done")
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

    async def _say_if_silent(self, task: Any) -> None:
        """The model answers nothing at all to an empty press, which used to leave "Working" on screen."""
        await self._sleep(SILENT_AFTER_S)
        if self.is_open and self.task is task and task is not None and not task.utterance and not self._turn_calls and not self._reply and not self.ptt_active:
            await self._ui(NOT_HEARD, "", "error")

    async def _heard_something(self, task: Any) -> bool:
        """The transcript travels separately from the tool call. Nothing runs until it is here: it is also what the gate compares with."""
        for _ in range(HEARD_WAIT_STEPS):
            if task is None or task is not self.task or task.utterance.strip() or not self.is_open:
                break
            await self._sleep(0.05)
        return bool(task is not None and task is self.task and task.utterance.strip()) and self.is_open

    async def _turn_complete(self) -> None:
        self._turn_open = False
        await self._arm(False)
        reply = "".join(self._reply).strip()
        t = self.task
        said_done = reply.lower().rstrip(".!") == "done"
        # A refused first try followed by one that worked is a success; a refusal the model then talks about is not.
        refused = bool(t and (t.denied or t.declined))
        ok = not self._last_error and (not refused or said_done)
        if ok and refused and self._last_tool in ("open_app", "open_url") and not OPENING.search(t.utterance):
            ok, reply = False, BLOCKED                                # only brought an app forward: the thing asked for did not happen
        if t is not None and not t.utterance.strip():
            ok, reply, self._last_error = False, NOT_HEARD, NOT_HEARD
        if not ok and self._last_error:
            reply = reply if reply and not reply.lower().startswith("done") else self._last_error
        res = LiveTurnResult(ok, reply, self._turn_calls, bool(t and t.denied), bool(t and t.declined), t.confirmations if t else 0,
                            t.max_tier if t else 0)
        asked = (t.utterance[:60].rstrip(".") if t else "") or "Done"
        answer = "" if reply.lower().rstrip(".!") in ("done", "") else reply[:400]
        if ok:
            await self._ui(asked, answer, "done", earcon="done")
        else:
            silent = reply == NOT_HEARD
            await self._ui(NOT_HEARD if silent else "Didn't work: " + asked[:44], "" if silent else answer, "error", earcon="error")
        if t is not None and getattr(t, "source", "") != "handsfree" and hasattr(self.orch, "note") and not self._turn_done:
            from ..main import RunResult
            self.orch.note("ptt", t.utterance, RunResult(t.id, t.utterance, ok, "live", message=f"held {self._held:.1f}s [{'; '.join(self._did)}] {reply}"[:300]))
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
