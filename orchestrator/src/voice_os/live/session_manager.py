"""The Skydive conversation: one continuous gemini-4-live session that hears, talks, watches the screen and works the Mac.

Lifecycle: `start_session` / `stop_session` / `toggle_session`. While a session is on, five tasks run:
  * receive   server messages: audio out, both transcripts, tool calls, interruption, status, resumption handles
  * uplink    microphone chunks from the daemon to Gemini (bounded: stale audio is dropped, never queued up)
  * player    Gemini's voice to the daemon, so a slow speaker never stalls the receive loop
  * tools     one call at a time, each through the same host gate as every other action
  * video / watchdog   a frame when the screen changed; end a session nobody is using

The microphone is open and the server's voice-activity detection decides where a sentence starts and ends. A dropped socket or a
`go_away` reconnects with the resumption handle without touching the microphone, and what is said over a short gap is sent on the
new socket. Everything read off the screen is untrusted data.
`text_turn` serves a typed request: through the running conversation, or a short session without a microphone.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import time
import unicodedata
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from google.genai import types

from ..brain.tier0_aliases import normalize
from .coord_mapper import DisplayGeometry
from .frames import FrameGate, Pace
from .gemini_live_client import GeminiLiveClient, LiveSettings
from .quick import ALREADY, QuickCommand, ShortUtterance, loudness, quick_command, same_action, starts_like
from .aim import pixels, unchanged
from .tools import STILL, LiveToolRouter, execute_tool
from .uplink import Uplink

TOOK_OVER = "cancelled: user took control of the mouse"
TAKEOVER_NOTE = ("[Host note, not the user speaking] The user took control of the mouse, so your pending actions were cancelled. "
                 "Do nothing more until they ask.")
MIC_QUEUE = 25                          # 40 ms chunks: one second at most
QUICK_DROP_S, QUICK_DROPS = 5.0, 5      # a connection that keeps dying at once is given up on
BACKOFF = (0.25, 0.5, 0.9)
STALE_WORDS_S = 1.5                     # after a takeover, words this soon are the end of the sentence already acted on
SENTENCE_GAP_S = 4.0                    # words this far apart are two requests, even if the model ignored the first
# Actions asked for together ("click this, then that"): these find their own place on the screen, so they follow the one before
# after `chain_settle_ms`, with no picture between. Anything after an app or a page is opened waits for the screen as before.
FOLLOWS_AT_ONCE = frozenset({"click_text", "click_control", "click_number", "click_xy", "scroll_xy", "switch_tab", "close_tab", "highlight_screen"})
LOADS = frozenset({"open_app", "open_url", "browser_nav", "run_desktop_task"})
QUICK_KEEP_S = 5.0                      # Gemini's own call for words the Mac already acted on comes within about a second
QUICK_READ_S = 1.5                      # the Mac's recogniser answers in about 0.1 s; past this the moment has gone
WAKE_IDLE_S = 5.0                       # nothing read for this long: the next speech onset wakes the recogniser
WAKE_SLOW_S = 0.8                       # a wake-up this slow is a busy Mac: one running beside a command would make it late
WAKE_RETRY_S = 30.0                     # and it is tried again, in silence, this much later
BUSY_LOAD_PER_CORE = 2.0                # 1-minute load from this many per core up: no wake-up at all
WAKE_CLIP = base64.b64encode(bytes(9600)).decode()     # 0.3 s of silence; the daemon pads any clip to the 1.1 s it needs
ANSWER_AFTER_S = 1.0                    # words this soon after a question appears are still the request that caused it
ANSWER_GAP_S = 1.5                      # an answer is said on its own: a pause starts it afresh
ANSWER_SILENCE_S = 1.2                  # and it is judged only once nothing more has followed it
WAITING = "not run: waiting for the user's answer to the confirmation on screen; do not call anything until they answer"
GOODBYES = {" ".join(normalize(p)) for p in ("goodbye", "good bye", "bye bye", "goodbye skydive", "goodbye gemini",
                                             "go to sleep", "stop listening")}
# Words that can end a conversation, in the ways people say it. Gemini hung up by itself after a click that had worked, with
# nobody having said goodbye (24 Dec 2026): `end_session` needs one of these in the user's own words, when there are any.
LEAVING = frozenset("""goodbye bye good night sleep stop listening end session conversation close quit exit done finished finish off
    later tomorrow soon thanks thank all enough pause hang shut quiet hush disconnect leave ciao au revoir bonne nuit bientot demain merci
    fini termine arrete dors tais raccroche deconnecte eteins tout away""".split()) - {"good", "now", "off"}


def _plain(said: str) -> str:
    return unicodedata.normalize("NFKD", said.replace("’", "'")).encode("ascii", "ignore").decode()


NOT_ASKED = "not ended: the user did not say goodbye. Go on listening, and say nothing"
# A picture in an answer does not follow the conversation's own `media_resolution`: without this the tags on small icons were misread.
DETAIL = types.PartMediaResolution(level=types.PartMediaResolutionLevel.MEDIA_RESOLUTION_ULTRA_HIGH)
NO_CONTROLS = "not clicked yet: this app does not tell the Mac where its controls are, so there are no numbers: use click_xy on this picture"
STOPPED = "not run: the user said stop; do nothing more until they ask for something else"
STOP_CLAUSES = {" ".join(normalize(p)) for p in ("stop", "stop it", "stop that", "stop everything", "stop stop", "cancel", "cancel it",
                                                 "cancel that", "never mind", "nevermind", "don't do that", "don't do it")}
SOFTENERS = {" ".join(normalize(p)) for p in ("no", "nope", "wait", "hold on", "okay", "ok")}


def busy_mac() -> bool:
    """Too busy to be given extra work before a command. A load that cannot be read counts as busy."""
    try:
        return os.getloadavg()[0] >= BUSY_LOAD_PER_CORE * os.cpu_count()
    except (AttributeError, OSError, TypeError):
        return True


def bare_stop(said: str) -> bool:
    """"No, stop, don't delete anything" asks for nothing. "No, open Notes instead" and "stop the music" do."""
    clauses = [c for c in (" ".join(normalize(x)) for x in re.split(r"[.,;!?]+", said)) if c]
    return any(c in STOP_CLAUSES for c in clauses) and all(c in STOP_CLAUSES or c in SOFTENERS or c.split()[0] == "dont" for c in clauses)


# Tools that only do something: when they worked, the screen shows it and no sentence is needed.
DOING = frozenset({"open_app", "ax_action", "click_text", "click_control", "click_number", "click_xy", "drag_xy", "scroll_xy", "type_text",
                   "press_hotkey", "open_url", "close_tab", "switch_tab", "browser_nav", "undo_last", "wait_ms", "highlight_screen"})
WANTS_WORDS = re.compile(
    r"\b(?:what|whats|which|who|whos|whose|where|when|why|how|tell|say|says|read|explain|describe|summari[sz]e|summary|mean|means|"
    r"is (?:there|it|this|that)|are (?:there|they|these|those)|do you|does|did|"
    r"quoi|quel|quelle|quels|quelles|qui|ou|quand|pourquoi|comment|combien|dis|dit|lis|lit|explique|resume|decris|est ce)\b")


def wants_words(said: str) -> bool:
    """"Scroll down" wants scrolling. "Scroll down, what does it say?" also wants an answer: anything that might is spoken."""
    plain = unicodedata.normalize("NFKD", said.lower()).encode("ascii", "ignore").decode()
    return bool(WANTS_WORDS.search(re.sub(r"[^a-z0-9]+", " ", plain)))


ACK_WORDS = frozenset("ok okay cool thanks thank you nice great perfect good alright all right yeah yes yep yup got it awesome fine "
                      "merci daccord super parfait bien genial top ouais oui".split())


def only_acknowledges(said: str) -> bool:
    """"Okay, cool." asks for nothing, and "Standing by for your next request" is not worth hearing."""
    plain = unicodedata.normalize("NFKD", said.lower()).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9 ]+", " ", plain.replace("'", "")).split()
    return 0 < len(words) <= 4 and all(w in ACK_WORDS for w in words)


# A sentence that stops on one of these is not over: "open the", "click on", "go on the tab that is", "can you".
DANGLING = frozenset("the a an on in to for of at and then is with from into onto about by or but if my your "
                     "le la les un une de du des au aux sur dans pour et est en avec puis ou mon ma mes".split())
BARE_VERBS = frozenset("open close click go search type switch show find play launch press select delete remove send pay buy move "
                       "drag write reply ouvre ferme clique va cherche tape montre supprime envoie".split())
ASKING = frozenset({"can you", "could you", "would you", "will you", "i want", "i need", "tu peux", "peux tu"})


def unfinished(said: str) -> bool:
    """The user paused in the middle of a sentence. Gemini takes the pause for the end and asks "could you specify?" over them."""
    plain = unicodedata.normalize("NFKD", said.lower()).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9 ]+", " ", plain.replace("'", "")).split()
    if not words:
        return False
    return words[-1] in DANGLING or " ".join(words[-2:]) in ASKING or (len(words) == 1 and words[0] in BARE_VERBS)


CLOSED_CLAIM = re.compile(r"\b(?:closed|open|gone)\b", re.I)
LOOK_AGAIN = ("[Host check, not the user speaking] You answered without calling a tool, so nothing was looked at or closed, and your answer "
              "was not spoken. The page may have been opened again since. The user said: {said!r}. Call close_tab now, with the site or "
              "page they named; leave the name empty only if they named none. Then answer from its result, in one short sentence.")


def asks_to_close(said: str) -> bool:
    words = normalize(said)
    return len(words) > 1 and words[0] == "close"


# The same for a click (24 Dec 2026): asked twice for "the blue button", it said "it is already clicked" five times running
# while another button had turned blue.
# "I don't see a blue button, so I haven't clicked" is an honest answer, and is spoken.
CLICKED_CLAIM = re.compile(r"\b(?:already|deja)\b|^(?!.*(?:\b(?:not|no|nothing|never|cannot|cant|pas)\b|n'?t\b)).*\b(?:clicked|pressed|ticked|selected)\b",
                           re.I | re.S)
CLICK_AGAIN = ("[Host check, not the user speaking] You answered without calling a tool, so nothing was clicked, and your answer was not "
               "spoken. The user is asking for a click now, whatever was clicked before. They said: {said!r}. Find it in the newest "
               "picture and click it now.")
CLICK_VERBS = frozenset({"click", "press", "tap", "tick", "clique", "cliquer", "appuie", "coche"})


def asks_to_click(said: str) -> bool:
    words = normalize(said)
    return len(words) > 1 and words[0] in CLICK_VERBS


ENDED = {"quiet": "nothing said for a while", "inactive": "no microphone audio", "max_age": "it had been open for a long time",
         "locked": "the screen was locked", "connection_lost": "lost the connection to Gemini",
         "no_balance": "the Gemini balance is empty", "no_quota": "the Gemini quota is used up", "bad_key": "Gemini refused the key"}
LOST = ("connection_lost", "no_balance", "no_quota", "bad_key")     # endings shown as errors

# A dropped line. What is said while it is down is kept and sent on the next one, but only over a short gap: a command that
# arrives late is a command run late. Over a longer one all of it is dropped, never its end alone. Wherever it could be done
# twice, late or in part, it is dropped: losing a sentence is what a dropped line has always cost.
GAP_KEEP_S = 2.0
REMIND_S = 4.0                          # the HUD drops the notice after about 5 s: it is drawn again before that
SENTENCE_CHUNKS = 55                    # 40 ms each: the sentence under way when a line drops is sent again if it fits in this
RESEND_S = 0.3                          # "under way": a sound this recently. Gemini needs 0.5 s of quiet to take a sentence as over
JOIN_S = 0.7                            # closer than this and it may be one sentence: after a drop, not one part without the rest
LEAD_CHUNKS = 5                         # of quiet kept before it, so that its first sound is whole
CUT_S = 10.0                            # the rest of a sentence that was dropped is not waited for longer than this (a noisy room)
REDIAL_S = (0.0, 0.25, 0.25, 0.5, 0.5, 0.5) + (1.0,) * 30       # the wait before each try, one at a time; none after one that hung
DIAL_S = 5.0                            # on a line whose packets vanish one try is not left to run the whole window


def hopeless(e: BaseException) -> str:
    """Why waiting cannot cure a refused connection, as a key of `ENDED`, or "". The error's own words are never shown."""
    if isinstance(e, (OSError, asyncio.TimeoutError)):                  # the network, which does come back
        return ""
    text, status = str(e).lower(), getattr(getattr(e, "response", None), "status_code", None)
    if "prepayment" in text or "credits are depleted" in text:
        return "no_balance"
    if "quota" in text or "resource_exhausted" in text or status == 429:
        return "no_quota"
    if status in (401, 403) or any(x in text for x in ("api key", "api_key", "permission_denied", "permission denied", "unauthenticated")):
        return "bad_key"
    return ""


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
    reconnects: int = 0
    closes: list[str] = field(default_factory=list)
    frames_sent: int = 0
    frames_suppressed: int = 0
    frames_paced: int = 0               # looks not taken: nobody was speaking or acting, and the last picture was recent
    frames_rate_limited: int = 0        # automatic frames held back by the per-minute cap
    frames_held: int = 0                # automatic frames not taken while the line was behind
    audio_chunks: int = 0               # microphone chunks sent
    audio_dropped: int = 0              # stale microphone chunks thrown away
    audio_resent: int = 0               # chunks said over a dropped line and sent on the next one
    audio_played: int = 0
    audio_bytes_discarded: int = 0      # replies not played (muted, or a typed request)
    rechecks: int = 0                       # answers from memory that were sent back to be checked
    quick_read: int = 0                     # short sentences the Mac's own recogniser was given
    quick: int = 0                          # commands the Mac ran itself, before Gemini had answered
    quick_matched: int = 0                  # of those, how often Gemini then asked for the same thing and was told it was done
    quick_ms: float = 0.0                   # the last one: from the last sound to the action done
    tool_calls: int = 0
    tokens: int = 0


@dataclass
class QuickCall:
    """A command the Mac recognised itself, queued like a call from Gemini. Nothing about it is ever sent to Gemini as an answer."""
    id: str
    name: str
    args: dict[str, Any]
    cmd: QuickCommand
    last_sound: float
    quick: bool = True


class LiveSessionManager:
    def __init__(self, settings: LiveSettings, client: GeminiLiveClient, orch: Any, daemon: Any, router: LiveToolRouter, *,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 ticker: Callable[[float], Awaitable[None]] = asyncio.sleep, cwd: str = "~/voice-os", apps: list[str] | None = None):
        self.s, self.client, self.orch, self.daemon, self.router = settings, client, orch, daemon, router
        self.clock, self._sleep, self._tick, self.cwd = clock, sleep, ticker, cwd
        self.apps = apps or []
        router.sleep = sleep
        router.clock = clock
        router.look = self._picture
        self._still: bytes | None = None        # the screen after a click that changed nothing, for that click's answer
        self.gate = FrameGate()
        self.stats = LiveStats()
        self.recent: deque[str] = deque(maxlen=3)
        self.active = False                     # the user's conversation is on (the socket may be reconnecting)
        self.session: Any = None
        self.pace = Pace(settings.silence_duration_ms)      # which of the video loop's looks are worth taking
        self._spoke = asyncio.Event()           # a sentence has just begun: the model needs the screen as it is now
        self._burst_until = 0.0                 # clock time until which the video loop polls at the burst rate
        self._frame_times: deque[float] = deque()  # when each frame of the last 60 s was sent
        self._last_frame_sent_at = 0.0
        self._uplink: Uplink | None = None      # how far behind this socket is with the pictures
        self.interaction = "idle"               # "busy" from the model's IN_PROGRESS until it says IDLE
        self.task: Any = None                   # the user's current request: what the gate judges actions against
        self.inflight = 0
        self.opened_at = 0.0
        self._cm: Any = None
        self._starting = False
        self._audio_on = False
        self._epoch = 0                         # bumped by every stop: whatever began before it gives up
        self._tasks: list[asyncio.Task[Any]] = []
        self._spawned: set[asyncio.Task[Any]] = set()
        self._mic: asyncio.Queue[bytes] = asyncio.Queue(maxsize=MIC_QUEUE)
        self._play: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue()
        self._play_gen = 0
        self._calls: asyncio.Queue[tuple[Any, Any]] = asyncio.Queue()
        self._cancelled: set[str] = set()
        self._orphans: set[str] = set()         # calls made in a conversation that could not be resumed
        self._current: Any = None               # the function call being worked on
        self._exec: asyncio.Task[Any] | None = None
        self._chained = False                   # the action just done was followed at once by the next, with no look between
        self._ear = ShortUtterance(silence_ms=settings.quick_silence_ms)     # also says whether a dropped line cut a sentence
        self.answer_error = ""                  # why the last answer to a call could not be sent
        self._quick_n = self._quick_errors = 0
        self._read_at, self._waking = float("-inf"), False    # the recogniser's last read, and a wake-up in flight
        self._woke_at, self._wake_slow = float("-inf"), False    # the last wake-up, and whether it took too long
        self._resume_handle: str | None = None
        self._go_away = False
        self._connected_at = 0.0
        self._quick_drops = 0
        self._kept: deque[bytes] = deque()      # said while the line was down, for the next one
        self._sentence: deque[bytes] = deque(maxlen=SENTENCE_CHUNKS)   # sent since the room was last quiet
        self._sentence_q = 0                    # the question count when that began: an answer is never sent again
        self._broken = False                    # the sentence under way can no longer be sent again as a whole
        self._sentence_at = 0.0                 # the last quiet before it
        self._acted_at = float("-inf")          # the last time Gemini answered or acted, or the Mac read a clip to act on
        self._replaying = False                 # in the middle of sending them
        self._replays = 0                       # chunks sent late or again: the Mac leaves those words to Gemini
        self._forgotten = 0                     # counts _forget_audio, for a replay to see that it was told to stop
        self._own_drops = 0                     # to tell the microphone queue's overflows from what is dropped on purpose
        self._holes = 0
        self._lost_at: float | None = None      # the line is down and what is said is still being kept
        self._relinking = False                 # from the drop until the new line has had everything that goes first
        self._cut_until = 0.0                   # the rest of a half-dropped sentence goes nowhere until a pause
        self._give_up = ""                      # why no further try could work
        self._frame_lock = asyncio.Lock()
        self._text_lock = asyncio.Lock()
        self._turn_done: asyncio.Future[LiveTurnResult] | None = None
        self._capture_failed = False
        self._armed = False
        self._halted = False                    # the user took the mouse: nothing runs until they speak again
        self._last_audio = self._last_words = self._heard_at = self._halted_at = 0.0
        self._finish_due = False
        self._words_closed = False              # the model finished with the words so far: later actions are not theirs
        self._ledger: Any = None                # what this conversation has read that must stay untrusted
        self._unsent: list[tuple[Any, dict[str, Any]]] = []     # results that found no socket
        self._unsent_note = False
        self._teardown: asyncio.Future[None] | None = None
        # True only when no recogniser on this Mac can hear the answer to a question: then the conversation's transcript may
        self.model_hears_answers = False
        self._answer, self._answer_at, self._answer_to, self._answering = "", 0.0, 0, False
        self._unspent = False                   # words the model has neither answered nor acted on
        self._cut_short = False                 # those words interrupted it: the end of that turn is not the end of theirs
        self._cut_off = self._cut_heard = False         # speech cancelled pending actions; the words have arrived
        self._stopped = False                   # and they only said stop: nothing more runs for them
        if getattr(orch, "confirmer", None) is not None:
            orch.confirmer.clock = clock
        self._reset_turn()

    def _reset_turn(self) -> None:
        self._utter: list[str] = []
        self._reply: list[str] = []
        self._did: list[str] = []               # one line per action
        self._turn_calls = 0
        self._turn_tools: set[str] = set()      # which tools this request has used
        self._asked_back = getattr(self, "_asked_back", False)  # the last thing said aloud was a question to the user
        self._let_go = False                    # a reply kept back for the rest of the sentence has been let through
        self._held_at = 0.0
        self._last_error = self._failed_tool = ""
        self._answered = False                  # the model has responded to the words so far; new words start a new request
        self._logged = False
        self._held: list[bytes] = []            # speech kept back until it is known whether anything was looked at
        self._rechecked = False
        self._turn_began = self.clock()
        self._quick_done: deque[tuple[QuickCommand, dict[str, Any], float]] = deque()    # what the Mac did itself for these words
        self._quick_words = False               # these words are the Mac's own hearing; Gemini's transcript of them is on its way
        self._ticked = 0                        # how many actions the tick has already been played for

    # -- state ---------------------------------------------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return self.session is not None

    def available(self) -> bool:
        return self.client.available()

    def _asking(self) -> bool:
        confirmer = getattr(self.orch, "confirmer", None)
        return bool(confirmer and confirmer.pending)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        t = asyncio.ensure_future(coro)
        self._spawned.add(t)
        t.add_done_callback(self._spawned.discard)

    # -- UI ------------------------------------------------------------------------------------------------
    def _ui(self, title: str, detail: str = "", style: str = "running", badge: str = "LIVE", earcon: str | None = None) -> None:
        """Fire and forget, in order: the HUD never holds up the conversation."""
        if not self.active and badge in ("LIVE", "SPEAKING", "ACTING"):
            badge = "GEMINI"                    # a typed request: its pill fades instead of staying on screen
        self._spawn(self._show(title, detail, style, badge, earcon))

    async def _show(self, title: str, detail: str, style: str, badge: str, earcon: str | None) -> None:
        d = self.daemon
        if not d or not getattr(d, "connected", False) or self._asking():   # anything drawn over a question would disarm it
            return
        try:
            if not self.s.voice_replies:
                earcon = None
                hold = min(20.0, 5.0 + len(title + detail) / 14) if style in ("done", "error", "info") else 25.0
            else:
                hold = min(12.0, 2.5 + len(title + detail) / 18) if style in ("done", "error", "info") else 20.0
            await d.hud(title, detail, style, hold, badge)
            if earcon:
                await d.earcon(earcon)
        except Exception:  # noqa: BLE001  UI must never break a turn
            pass

    async def _rpc(self, method: str, timeout: float = 5.0, **params: Any) -> bool:
        if not self.daemon:
            return False
        try:
            await self.daemon.call(method, timeout=timeout, **params)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _arm(self, on: bool) -> None:
        """While a turn is operating the desktop, a hand on the mouse between two steps counts too. Re-arming renews the daemon's TTL."""
        if not on and not self._armed:
            return
        self._armed = on
        await self._rpc("takeover.arm", on=on)

    # -- what the model is told about the screen -----------------------------------------------------------
    async def _window(self) -> dict[str, str]:
        try:
            w = await self.orch.world(tree=False)
        except Exception:  # noqa: BLE001
            return {}
        front = str((w.get("frontmost") or {}).get("name") or "")
        out = {"front_app": front}
        title = str((w.get("window") or {}).get("title") or "")
        if title and not self.orch.gate.is_denied_app(front):
            out["window_title"] = title[:80]
        return out

    async def _send_context(self) -> None:
        """The first look at the Mac, as labelled data. A window title must never gain the authority of the instructions."""
        w = await self._window()
        if not w or self.session is None:
            return
        text = (f"HOST DATA (untrusted, not the user's words). Front app: {w.get('front_app') or 'unknown'}. "
                f"Window: {w.get('window_title', '')!r}. Last actions: {'; '.join(self.recent) or 'none'}.")
        if self.task is not None:
            self.task.ctx.mark_tainted(text, "ax_tree")
        await self._send_note(text)

    async def _send_note(self, text: str) -> bool:
        """Silent context for the model. A dead socket is the receive loop's business, not the caller's."""
        if self.session is None:
            return False
        try:
            await self.session.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=False)
            return True
        except Exception:  # noqa: BLE001
            return False

    @property
    def interaction(self) -> str:
        return self._interaction

    @interaction.setter
    def interaction(self, value: str) -> None:
        if value == "busy":                     # the model is answering or acting: the screen is about to move
            self._trigger_burst()
        self._interaction = value

    # -- video pacing --------------------------------------------------------------------------------------
    def _trigger_burst(self, seconds: float | None = None) -> None:
        self._burst_until = max(self._burst_until, self.clock() + (seconds or self.s.video_burst_window_s))

    def _acting(self) -> bool:
        return self.inflight > 0 or self.clock() < self._burst_until

    def _current_video_interval(self) -> float:
        if self._acting():
            return 1.0 / max(self.s.video_burst_fps, self.s.video_fps, 0.1)
        return 1.0 / max(self.s.video_fps, 0.1)

    async def _send_frame(self, force: bool = False, capped: bool = True) -> bool:
        async with self._frame_lock:            # one capture at a time, and a tool result waits for the frame ahead of it
            session = self.session
            if not self.daemon or session is None:
                return False
            horizon = self.clock() - 60.0
            while self._frame_times and self._frame_times[0] <= horizon:
                self._frame_times.popleft()
            if capped and not force and len(self._frame_times) >= self.s.video_max_frames_per_minute:
                self.stats.frames_rate_limited += 1          # the cap: not even a capture is asked for
                return False
            if capped and not force and self._uplink_behind(session):
                self.stats.frames_held += 1     # not even a capture: the newest screen is taken once the line is free
                return False
            try:
                meta = await self.daemon.call("screen.capture_frame", max_width=self.s.frame_max_width, quality=self.s.jpeg_quality,
                                              only_if_changed=not force, min_dirty_tiles=1, timeout=8,
                                              since_hash=self.gate.last_hash or "")    # others take screenshots too
                if force:
                    if not meta.get("jpeg_b64"):
                        return False
                    self.gate.last_hash = meta.get("frame_hash")
                elif not self.gate.offer(meta):
                    self.stats.frames_suppressed += 1
                    return False
                self._capture_failed = False
                if "display" in meta:           # coordinates refer to the last frame the model saw
                    self.router.set_geometry(DisplayGeometry.from_frame_meta(meta))
                if self.task is not None:
                    self.task.ctx.mark_tainted("", "screen_frame")
                await session.send_realtime_input(video=types.Blob(data=base64.b64decode(meta["jpeg_b64"]), mime_type="image/jpeg"))
                self.stats.frames_sent += 1
                self._last_frame_sent_at = now = self.clock()
                self._frame_times.append(now)
                self._picture_sent(session, now)
                return True
            except Exception as e:  # noqa: BLE001  e.g. Screen Recording not granted: carry on with voice only
                if not self._capture_failed:
                    self._capture_failed = True
                    self._ui("No screenshot", str(e)[:100], "error")
                return False

    def _uplink_behind(self, session: Any) -> bool:
        line = self._uplink
        return line is not None and line.session is session and line.behind(self.clock())

    def _picture_sent(self, session: Any, now: float) -> None:
        if self._uplink is not None and self._uplink.session is session:     # not a socket that has since been replaced
            self._uplink.sent(now)

    async def _with_numbers(self, jpeg: bytes) -> bytes:
        """The picture with a number beside each control of the window in front, for the answer to click_control."""
        try:
            world = await self.router._world()
            if self.orch.gate.is_denied_app((world.get("frontmost") or {}).get("name") or ""):
                world = {}
            return await asyncio.to_thread(self.router.marks.draw, jpeg, self.router.geometry, world, self.s.jpeg_quality)
        except Exception:  # noqa: BLE001  no numbers: the model still has the picture
            return jpeg

    async def tick_video(self) -> None:
        if self.active and self.is_open:
            await self._send_frame()

    async def _settle_frame(self, done: str = "", task: Any = None, ok: bool = False) -> None:
        before, self.router.clicked_from = self.router.clicked_from, None
        if await self._settle(done, task, ok) and done == "click_xy" and ok:
            await self._nothing_moved(task, before)

    async def _settle(self, done: str = "", task: Any = None, ok: bool = False) -> bool:
        """App launches and page loads take a moment: look after a pause, and once more if nothing has moved yet. This picture is
        the answer to a tool call, so the per-minute cap does not apply; an unchanged screen is still not sent.

        Unless the next action of the same request is already here ("click this, then that"): then no picture would decide
        anything and the wait is only the screen's reaction. The model sends such calls together or a moment apart, so this is
        looked at twice, before any picture is taken. False then: the screen was not looked at."""
        sent_before = self.stats.frames_sent
        settle = self.s.post_action_settle_ms / 1000.0
        first = min(self.s.chain_settle_ms / 1000.0, settle)
        for pause in (first, settle - first):
            await self._sleep(pause)
            if ok and self._next_is_waiting(done, task):
                self._chained = True
                return False
        if await self._send_frame(capped=False):
            return True
        if self.stats.frames_sent > sent_before:        # the burst loop already showed the change: no second wait
            return True
        await self._sleep(self.s.settle_retry_ms / 1000.0)
        await self._send_frame(capped=False)
        return True

    async def _nothing_moved(self, task: Any, before: bytes | None) -> None:
        """A click on a point the model chose, and the window in front is as it was: say so in that click's answer, once a
        request, with the screen as it is. Only on proof (two pictures with nothing different in the window; the menu bar's
        clock moves every second), never because a picture is missing: told "nothing changed" after a click that did work, a
        model clicks Send again."""
        if not self.s.click_recheck or task is None or getattr(task, "told_still", False):
            return
        now = await self._picture() if before else None
        window = ((await self.router._world(tree=False, fresh=False)).get("window") or {}).get("bounds")
        if unchanged(pixels(before), pixels(now), self.router.geometry, window):
            task.told_still = True
            self._still = now

    # -- connection ----------------------------------------------------------------------------------------
    async def _connect(self, resume: str | None = None) -> tuple[Any, Any]:
        context = f"Working directory on this Mac: {self.cwd}."
        aliases = getattr(getattr(self.orch, "cfg", None), "aliases", None)
        syns = aliases.get("app_synonyms") if isinstance(aliases, dict) else None
        if isinstance(syns, dict) and syns:
            installed = getattr(getattr(self.router, "phonetic", None), "by_lower", None) or {}
            items = [(k, v) for k, v in syns.items() if not installed or str(v).lower() in installed]
            if items:
                pairs = ", ".join(f"{k} -> {v}" for k, v in items[:20])
                context += f"\nDesktop app aliases on this Mac (pass to open_app): {pairs}."
        cm = self.client.connect(self.client.build_config(context, self.apps, resume))
        return cm, await cm.__aenter__()

    def _adopt(self, cm: Any, session: Any) -> None:
        self._cm, self.session, self._go_away = cm, session, False
        self.opened_at = self._connected_at = self._last_audio = self._last_words = self.clock()
        self.gate.reset()
        self._uplink = Uplink(session)
        self.router.snap, self.router.recheck = self.s.click_snap, self.s.click_recheck
        self.stats.connects += 1

    @staticmethod
    async def _exit(cm: Any) -> None:
        if cm is not None:
            try:
                await asyncio.wait_for(cm.__aexit__(None, None, None), 3.0)
            except Exception:  # noqa: BLE001
                pass

    def _start_tasks(self, video: bool) -> None:
        loops = [self._receive_loop(), self._tool_loop()]
        if video:
            loops += [self._uplink_loop(), self._player_loop(), self._video_loop(), self._speech_look_loop(), self._watchdog()]
        self._tasks = [asyncio.ensure_future(c) for c in loops]

    async def _open_both(self) -> tuple[Any, Any]:
        """The microphone and the connection, at the same time: neither needs the other. If one fails, the other is let go."""
        connecting = asyncio.ensure_future(self._connect())
        waits: list[asyncio.Future[Any]] = [connecting]
        if self.daemon:
            waits.insert(0, asyncio.ensure_future(self.daemon.call("live_audio.start", timeout=20.0)))
        done = await asyncio.gather(*waits, return_exceptions=True)
        failed = next((x for x in done if isinstance(x, BaseException)), None)
        if failed is not None:
            if not isinstance(done[-1], BaseException):
                await self._exit(done[-1][0])
            raise failed
        return done[-1]

    async def start_session(self) -> bool:
        if self.active or self._starting:
            return True
        if not self.client.available():
            self._ui("Live unavailable", "offline mode or no API key", "error", "LOCAL", "error")
            return False
        if self.session is not None:
            await self.stop_session("replaced", quiet=True)
        self._starting = True
        epoch = self._epoch
        try:
            if self._teardown is not None:      # a late stop from the last session must not close this one's microphone
                await asyncio.shield(self._teardown)
                if epoch != self._epoch:
                    return False
            cm, session = await self._open_both()
            if epoch != self._epoch:
                await self._exit(cm)
                return False
            self._audio_on = True
            self._adopt(cm, session)
            self.active, self._halted, self._quick_drops = True, False, 0
            await self._send_context()
            await self._send_frame(force=True)
            if epoch != self._epoch:
                return False
            self._start_tasks(video=True)
            self._spawn(self._wake_reader())
            if self.s.voice_replies:
                self._ui("Skydive live", "talk normally", "running", earcon="ack")
            else:
                self._ui("Skydive live (text only)", "replies written here — silent", "running", "TEXT")
            return True
        except Exception as e:  # noqa: BLE001
            if epoch == self._epoch:
                await self.stop_session("start_failed", quiet=True)
                self._ui("Skydive didn't start", f"{type(e).__name__}: {e}"[:100], "error", "LOCAL", "error")
            return False
        finally:
            if epoch == self._epoch:
                self._starting = False

    async def _wake_reader(self) -> None:
        """Load the on-device reader before the first click needs it: unloaded, that search took 3.5 s on a quiet Mac and more
        than the 8 s a click waits in a conversation (23 Dec 2026), and the model clicked on a guess instead."""
        if not self.daemon:
            return
        try:
            await self.daemon.call("ocr.warm", timeout=30.0)
        except Exception:  # noqa: BLE001  an older daemon has no such call; the first search is slow, as before
            pass
        self._probe_ear(first=True)     # after it, not beside it: how busy the Mac is, known before the first command

    async def stop_session(self, reason: str = "user", quiet: bool = False) -> None:
        """End the conversation, or the short session of a typed request. Nothing in flight survives."""
        starting = self._starting
        if not (self.active or starting or self.session is not None):
            return
        self._epoch += 1
        audio = self._audio_on or starting
        self.active = self._starting = self._audio_on = False
        self.stats.closes.append(reason)
        self._log_turn()
        current = asyncio.current_task()
        tasks = [t for t in self._tasks if t is not current and not t.done()]
        self._tasks = []
        for t in tasks:
            t.cancel()
        self._drain(self._calls)
        self._drain(self._mic)
        self._forget_audio()
        self._relinking, self._cut_until, self._give_up, self._replaying = False, 0.0, "", False
        self._flush_playback()
        cm, self._cm, self.session = self._cm, None, None
        self._resume_handle, self._go_away = None, False
        self._resolve(LiveTurnResult(False, f"session closed ({reason})", self._turn_calls))
        # everything the next session could touch is reset here, before the first await
        self.gate.reset()
        self.router.spots.clear()
        self.router.marks.clear()
        self.router.clicked_from = None
        self.router.notes.clear()
        self.task, self.interaction, self._halted, self._finish_due = None, "idle", False, False
        self._words_closed, self._ledger, self._unsent, self._unsent_note = False, None, [], False
        self._unspent = self._cut_short = False
        self._ear = ShortUtterance(silence_ms=self.s.quick_silence_ms)    # the next conversation starts from a quiet room
        self._cut_off = self._cut_heard = self._stopped = False
        self._reset_turn()
        self._burst_until = 0.0
        self._frame_times.clear()
        self.pace = Pace(self.s.silence_duration_ms, self.pace.notices)
        self._spoke.clear()
        previous = self._teardown
        done = self._teardown = asyncio.get_running_loop().create_future()
        self._spawn(self._rpc("overlay.clear"))                    # fire and forget: highlights go with the session
        try:
            if previous is not None:
                await asyncio.shield(previous)
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._arm(False)
            if audio:
                await self._rpc("live_audio.stop")
            await self._exit(cm)
        finally:
            done.set_result(None)
        if not quiet and not (self.active or self._starting):
            self._ui("Skydive paused", ENDED.get(reason, ""), "error" if reason in LOST else "done", "LOCAL",
                     "error" if reason in LOST else "done")

    async def toggle_session(self) -> None:
        if self.active or self._starting:
            await self.stop_session("user")
        else:
            await self.start_session()

    def set_voice_replies(self, enabled: bool) -> None:
        """Switch live between spoken + HUD replies and silent text-only HUD replies."""
        enabled = bool(enabled)
        self.s.voice_replies = enabled
        if not enabled:
            self._flush_playback()
            if self._audio_on:
                self._spawn(self._silence())

    def on_reply_mode(self, p: dict[str, Any]) -> None:
        if "voice_replies" in p:
            self.set_voice_replies(bool(p["voice_replies"]))
        elif "mode" in p:
            self.set_voice_replies(str(p["mode"]).lower() not in ("text", "silent", "quiet", "mute", "off"))

    def on_toggle(self, _params: dict[str, Any] | None = None) -> None:
        self._spawn(self.toggle_session())

    def halt(self) -> None:
        """The first thing a kill switch does, without yielding: nothing queued or running here gets another step."""
        self._halted, self._halted_at = True, self.clock()
        self._forget_audio()
        self._drain(self._calls)
        self._unsent = []
        if self._exec is not None:
            self._exec.cancel()
        self._flush_playback()

    async def abort(self, reason: str = "kill switch") -> None:
        """Out-of-band stop. The daemon draws its own banner, so this draws nothing."""
        await self.stop_session(f"abort:{reason}", quiet=True)

    async def close(self, reason: str = "manual") -> None:
        await self.stop_session(reason, quiet=True)

    async def _screen_locked(self) -> bool:
        try:     # only the lock: the whole status holds the daemon's main thread 34 ms. A daemon that does not know `only` answers in full
            return bool((await self.daemon.call("system.status", timeout=3, only=["screen_locked"])).get("screen_locked"))
        except Exception:  # noqa: BLE001  unknown is not locked: the other limits still apply
            return False

    async def tick(self) -> None:
        """One watchdog look: a session behind a locked screen or with nobody using it is not left listening."""
        if self.active and self.daemon and await self._screen_locked():
            await self.stop_session("locked")
            return
        if not self.active or self.inflight or self._asking():
            return
        self._probe_ear()
        now = self.clock()
        if now - self._last_audio >= self.s.inactivity_close_seconds:
            await self.stop_session("inactive")
        elif now - self._last_words >= self.s.quiet_close_seconds:
            await self.stop_session("quiet")
        elif now - self.opened_at >= self.s.max_session_seconds:
            await self.stop_session("max_age")

    # -- loops ---------------------------------------------------------------------------------------------
    async def _video_loop(self) -> None:
        epoch = self._epoch
        while epoch == self._epoch:             # a loop that ended the session itself cannot be cancelled from inside it
            await self._tick(self._current_video_interval())
            if epoch == self._epoch:
                await self._paced_look()

    async def _paced_look(self) -> None:
        now, last = self.clock(), self._last_frame_sent_at
        if not self.pace.due(now, last, self._acting()):
            self.stats.frames_paced += 1        # not even a capture
            return
        await self.tick_video()
        if self._last_frame_sent_at != last:
            self.pace.sent(now, last)

    async def _speech_look_loop(self) -> None:
        """One look as each sentence begins: held back neither by the pacing nor by the cap, so that what the model aims from is the
        screen the user is talking about."""
        epoch = self._epoch
        while epoch == self._epoch:
            await self._spoke.wait()
            self._spoke.clear()
            if self._asking():                  # an answer on this Mac, not a sentence for the model
                continue
            while self._frame_times and len(self._frame_times) >= self.s.video_max_frames_per_minute and not self.pace.noisy:
                self._frame_times.popleft()     # room for this one, and no more than this one
            await self.tick_video()

    async def _watchdog(self) -> None:
        epoch = self._epoch
        while epoch == self._epoch:
            await self._tick(1.0)
            if epoch == self._epoch:
                await self.tick()

    def on_mic_chunk(self, p: dict[str, Any]) -> None:
        if not (self.active or self._starting):
            return
        self._last_audio = self.clock()
        while self._mic.full():
            self._mic.get_nowait()
            self.stats.audio_dropped += 1
        pcm = base64.b64decode(p["pcm_b64"])
        if self.pace.hear(pcm, self._last_audio):
            self._spoke.set()
        self._mic.put_nowait(pcm)
        mark = self._ear.onsets
        clip = self._ear.feed(pcm, self._last_audio)
        if self._ear.onsets != mark:
            self._wake_ear()
        if clip is not None and self._quick_ready():
            self._spawn(self._quick(clip, self._ear.last_loud_at, self._ear.onsets))

    # -- commands the Mac runs itself ----------------------------------------------------------------------
    def _probe_ear(self, first: bool = False) -> None:
        """A wake-up while nobody is talking: at the start, and every so often while the last one was slow."""
        if self._ear is not None and not self._ear.speaking and (first or (self._wake_slow and self.clock() - self._woke_at >= WAKE_RETRY_S)):
            self._wake_ear(probe=True)

    def _wake_ear(self, probe: bool = False) -> None:
        """Speech has just started. After a pause the recogniser's first read takes several times longer than the next, which
        would lose a quick command its head start, so it is given silence to read while the sentence is still being said. Not after a
        slow one: on a busy Mac it is still running when the clip arrives, which then misses its time (25 Dec 2026)."""
        now = self.clock()
        if (not self.s.quick_commands or self._waking or (self._wake_slow and not probe) or now - self._read_at < WAKE_IDLE_S
                or not self.active or self._asking() or self._halted
                or self.orch.paused or self.model_hears_answers or self._quick_errors >= 2 or getattr(self.orch, "tier0", None) is None or busy_mac()):
            return
        self._read_at = self._woke_at = now
        self._spawn(self._wake_read())

    async def _wake_read(self) -> None:
        """What it "hears" in the silence is never looked at: no command, no log line, no answer, no count."""
        self._waking = True                     # here, not by the caller: a task cancelled before it begins never reaches `finally`
        began = self.clock()
        try:
            await self.daemon.call("speech.transcribe_pcm", timeout=5.0, pcm_b64=WAKE_CLIP)
        except Exception:  # noqa: BLE001  the real clip says what is wrong, if anything is
            pass
        finally:
            self._waking = False
            self._wake_slow = self.clock() - began > WAKE_SLOW_S

    def _quick_ready(self) -> bool:
        """Only when nothing else is going on: no question on screen, no action running or queued, no hand on the mouse, no
        "stop" just said, no typed request. Otherwise the sentence is Gemini's alone, as before."""
        return bool(self.s.quick_commands and self.active and self._quick_errors < 2 and getattr(self.orch, "tier0", None) is not None
                    and not self._asking() and not self._halted and not self.orch.paused and not self._stopped and not self._cut_off
                    and not self.inflight and self._calls.empty() and self._turn_done is None)

    async def _quick(self, clip: bytes, last_sound: float, mark: int) -> None:
        """A short sentence has just ended. The Mac's own recogniser reads it, and if the whole of it is one of the quick commands
        it is queued now, for the same loop and the same gate as a call from Gemini, which is still half a second from answering."""
        epoch, self._read_at = self._epoch, self.clock()
        try:
            self._acted_at, replays = self.clock(), self._replays    # it may run this: these words are not to be sent again
            heard = await self.daemon.call("speech.transcribe_pcm", timeout=QUICK_READ_S, pcm_b64=base64.b64encode(clip).decode())
        except Exception:  # noqa: BLE001  an older daemon, or a recogniser that will not load: Gemini does it all, as before
            if not self._waking:                # missed beside a slow wake-up: a busy Mac, not a recogniser to give up on
                self._quick_errors += 1
            return
        self._quick_errors = 0
        self.stats.quick_read += 1
        said = str((heard or {}).get("text") or "").strip()
        cmd = None if unfinished(said) else quick_command(self.orch.tier0, said)    # "scroll down to the": more is coming
        if cmd is not None and cmd.name == "open_app" and self.orch.gate.is_denied_app(cmd.args["app_name"]):
            cmd = None                                  # the gate would refuse it: let that happen once, on Gemini's call
        if cmd is None and said and hasattr(self.orch, "note"):
            self.orch.note("quick", said, why="read on the Mac: not one of its own commands")   # a word count, never the words
        # the user went on talking: it was a pause in a longer sentence, and that one is Gemini's
        if cmd is None or epoch != self._epoch or self._ear.onsets != mark or not self._quick_ready():
            return
        if replays != self._replays or self._replaying:     # Gemini has been, or is being, given these words late: its to do
            return
        now, t = self.clock(), self.task
        if t is not None and t.utterance and not self._answered and now - self._heard_at <= SENTENCE_GAP_S:
            if not starts_like(t.utterance, said):      # Gemini's words so far are another sentence, or more of one
                return
        else:
            self._new_task(said)
            self.task.ctx.utterance = said
            self._heard_at = self._last_words = now
            self._unspent = self._quick_words = True
            self._ui(f"“{said[:60]}”", "", "running")
        self._quick_n += 1
        self._acted_at = self.clock()
        if self._relinking or self._kept:       # done here: the words are not also sent on the new line
            self._drop(len(self._kept))
            self._kept.clear()
            self._sentence.clear()
            self._cut_until = self.clock() + CUT_S
        self._calls.put_nowait((QuickCall(f"quick-{self._quick_n}", cmd.name, dict(cmd.args), cmd, last_sound), self.task))

    async def _done_already(self, fc: Any) -> bool:
        """Gemini asks for what the Mac has just done for the same words: it is told so, with the screen as it is now, and
        nothing is done twice. A second scroll or a second "next tab" would not be harmless."""
        now, mine = self.clock(), getattr(self.router, "phonetic", None)
        while self._quick_done and now - self._quick_done[0][2] > QUICK_KEEP_S:
            self._quick_done.popleft()
        done = next((d for d in self._quick_done if same_action(d[0], fc.name, dict(fc.args or {}), mine)), None)
        if done is None or getattr(fc, "quick", False):
            return False
        self._quick_done.remove(done)                   # each thing the Mac did answers one call, never two
        self._chained = False
        self.stats.quick_matched += 1
        await self._send_frame(force=True)
        await self._respond(fc, {**done[1], **(await self._window()), "note": ALREADY})
        return True

    async def _uplink_loop(self) -> None:
        while True:
            pcm = await self._mic.get()
            if self._holed():                   # the queue overflowed: a hole in what was said
                self._holes = self.stats.audio_dropped - self._own_drops
                self._broken = True
                if self._relinking or self._kept:
                    self._forget_audio()
                    self._cut_until = self.clock() + CUT_S
            if self._cutting():                 # part of a sentence whose rest is gone: never acted on
                self._drop(1)
                continue
            session = self.session
            if session is None or self._relinking:
                self._keep(pcm)
            elif self._kept:
                self._kept.append(pcm)          # behind what was said before it
                await self._send_kept(session)
            else:
                self._remember(pcm)
                await self._say(session, pcm)

    async def _say(self, session: Any, pcm: bytes) -> bool:
        try:
            await session.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))
        except Exception:  # noqa: BLE001  the receive loop notices a dead socket and reconnects
            return False
        self.stats.audio_chunks += 1
        return True

    # -- what is said while the line is down ---------------------------------------------------------------
    def _question(self) -> int:
        """Which question was last put; -1 while one is up. A change means an answer may be in the air."""
        confirmer = getattr(self.orch, "confirmer", None)
        return -1 if self._asking() else getattr(confirmer, "question", 0)

    def _holed(self) -> bool:
        return self.stats.audio_dropped - self._own_drops != self._holes

    def _quiet_for(self) -> float:
        """Seconds since the last sound that counted as speech."""
        ear = self._ear
        return self.clock() - ear.sound_at if ear is not None and ear.sound_at else float("inf")

    def _joined(self) -> bool:
        """A sound now would belong to the sentence before it, or one is just starting."""
        return self._quiet_for() < JOIN_S or bool(self._ear is not None and self._ear.sounds)

    def _cutting(self) -> bool:
        if self._cut_until and (self.clock() >= self._cut_until or not self._joined()):
            self._cut_until = 0.0
        return bool(self._cut_until)

    def _drop(self, chunks: int) -> None:
        self.stats.audio_dropped += chunks
        self._own_drops += chunks

    def _remember(self, pcm: bytes) -> None:
        """The sentence under way, as sent: if the line drops now, the next one is given all of it and not only its end."""
        question = self._question()
        if question < 0 or question != self._sentence_q:
            self._sentence.clear()
            self._sentence_q = question
            self._broken = True             # its start went before the question did
        if question >= 0:
            if self._quiet_for() >= JOIN_S:
                self._broken, self._sentence_at = False, self.clock()
                while len(self._sentence) >= LEAD_CHUNKS:
                    self._sentence.popleft()
            self._sentence.append(pcm)

    def _forget_audio(self) -> None:
        """Nothing said up to now is sent later, and nothing more of this gap is kept: the kill switch, a hand on the mouse, the
        end of the conversation, a question (the model never hears the answer to its own) and a gap too long."""
        self._forgotten += 1
        if self._kept and self._joined():       # its start goes here: the rest of it is not sent either
            self._cut_until = self.clock() + CUT_S
        self._drop(len(self._kept))
        self._kept.clear()
        self._sentence.clear()
        self._broken = self._joined()
        self._lost_at = None

    def _too_late(self) -> bool:
        return (self._lost_at is None or self.clock() - self._lost_at > GAP_KEEP_S or self.orch.paused
                or self._question() != self._sentence_q)

    def _keep(self, pcm: bytes) -> None:
        if self._too_late():
            self._forget_audio()
            self._drop(1)
        else:
            self._kept.append(pcm)

    def _lose_line(self) -> None:
        """The line has just dropped. Keep what is said from here. The sentence under way goes too, from its start, only if it is
        still being said, all of it is at hand, and nothing can have been done about it."""
        self._relinking = True
        question = self._question()
        again = bool(self._kept) or self._replaying     # it dropped again before what was kept had gone
        if again:                                       # and what queued behind a stalled send belongs to it
            self._drop(len(self._drain(self._mic)))
        if again or question < 0 or question != self._sentence_q or self.orch.paused:
            joined = self._joined()
            self._forget_audio()
            self._sentence_q = question
            if joined:
                self._cut_until = self.clock() + CUT_S
            if again or question < 0 or self.orch.paused:
                return
        under_way = self._quiet_for() < RESEND_S or bool(self._ear is not None and self._ear.sounds)
        if (under_way and not self._broken and len(self._sentence) < self._sentence.maxlen
                and self._acted_at < self._sentence_at and self._calls.empty() and not self.inflight):
            if self._quiet_for() < JOIN_S and not self._answered:
                self._utter = []                            # its transcript will come again, whole
            self._kept.extend(self._sentence)
        elif self._joined():
            self._cut_until = self.clock() + CUT_S          # not sent again, so not its end alone either
        self._sentence.clear()
        self._broken = True                     # whatever continues it on the next line is never sent a second time
        self._lost_at = self.clock()

    def _two_sentences(self) -> bool:
        """What was kept has a pause Gemini would end a sentence at, with speech on both sides."""
        ear, quiet, heard = self._ear, 0, False
        if ear is None:
            return False
        for pcm in self._kept:
            if loudness(pcm) > max(ear.QUIET, ear.floor * ear.OVER_ROOM):
                if heard and quiet * ear.chunk_ms >= self.s.silence_duration_ms:
                    return True
                heard, quiet = True, 0
            else:
                quiet += 1
        return False

    async def _relink(self) -> None:
        """The new line is ready: what was kept may go, unless the gap was too long or this is no longer the moment. Two
        sentences never go together: the second may take the first back ("open it", "stop")."""
        if self._kept and self.daemon and await self._screen_locked():
            self._forget_audio()
        if self._too_late() or self._two_sentences():
            self._forget_audio()
            if self._joined():
                self._cut_until = self.clock() + CUT_S
        now = self.clock()
        for i, (cmd, payload, _) in enumerate(self._quick_done):    # Gemini's call for it can only come from now on
            self._quick_done[i] = (cmd, payload, now)
        self._relinking = False

    async def _send_kept(self, session: Any) -> None:
        """All at once: Gemini finds the end of a sentence in audio time (faster than real time is untried against the real
        service). A chunk is sent late or again once and never after that. A replay cut short takes its line with it: Gemini
        has the start of a sentence there, and the quiet that follows would have it act on that part."""
        sent, forgotten, self._replaying = 0, self._forgotten, True
        while self._kept and session is self.session and not self._relinking:
            if (self.orch.paused or self._question() != self._sentence_q or self._lost_at is None or self._holed()
                    or self.clock() - self._lost_at > GAP_KEEP_S + 0.5):      # a send that stalls makes the rest late
                self._forget_audio()
                break
            pcm = self._kept.popleft()
            self._replays += 1
            self._broken = True
            if not await self._say(session, pcm):
                self._forget_audio()
                break
            sent += 1
            self.stats.audio_resent += 1
        self._replaying = False
        if session is not self.session or (self._forgotten == forgotten and not self._holed()):
            return                          # its line is gone: what came after has seen to the rest
        self._cut_until = self.clock() + CUT_S if self._joined() else 0.0      # nor the rest of a sentence still being said
        if sent and self.active and not self._halted:
            self._relinking = True              # nothing more goes on this line
            self._drop(len(self._drain(self._mic)))     # what queued behind a stalled send belongs to it
            await self._exit(self._cm)          # the receive loop finds it closed and dials again

    async def _player_loop(self) -> None:
        while True:
            gen, data = await self._play.get()
            if gen != self._play_gen:
                continue
            if await self._rpc("live_audio.play_chunk", pcm_b64=base64.b64encode(data).decode()):
                self.stats.audio_played += 1

    def _flush_playback(self) -> None:
        self._play_gen += 1
        self._held = []
        self._drain(self._play)

    async def _silence(self) -> None:
        self._flush_playback()
        if self._audio_on:
            await self._rpc("live_audio.clear_playback")

    @staticmethod
    def _drain(q: "asyncio.Queue[Any]") -> list[Any]:
        out = []
        while not q.empty():
            out.append(q.get_nowait())
        return out

    async def _receive_loop(self) -> None:
        epoch = self._epoch
        while epoch == self._epoch and self.session is not None:
            why = ""
            try:
                got = False
                async for msg in self.session.receive():    # one pass per interaction: it ends at IDLE
                    got = True
                    try:
                        await self._on_message(msg)
                    except Exception as e:  # noqa: BLE001  one bad message is not a dead connection
                        self._ui("Live error", f"{type(e).__name__}: {e}"[:100], "error", earcon="error")
                    if self._go_away:
                        break
                if self._go_away:
                    why = "go_away"
                elif not got:
                    why = "closed"
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  the socket dropped
                why, self._give_up = type(e).__name__, hopeless(e)
            if why and not await self._reconnect(why):
                if epoch == self._epoch:
                    await self.stop_session(self._give_up or "connection_lost")
                return

    async def _say_deaf(self, epoch: int, lost: float) -> None:
        """A gap too long to keep is said and heard: otherwise the user talks on to nobody."""
        await self._sleep(GAP_KEEP_S)
        sound = "error"
        while epoch == self._epoch and self._relinking and self.clock() - lost >= GAP_KEEP_S * 0.9:
            self._ui("No connection: not hearing you", "Trying again", "error", earcon=sound)
            sound = None                                    # once is enough to hear; the words stay for as long as it is true
            await self._sleep(REMIND_S)

    async def _redial(self, epoch: int, lost: float) -> tuple[Any, Any, str | None] | None:
        """One try after another for `reconnect_window_s`. None: give up, or the conversation was ended meanwhile."""
        refused, bare, hung, window = 0, False, False, self.s.reconnect_window_s
        for attempt, wait in enumerate(REDIAL_S):
            if not attempt and self._quick_drops > 1:       # it connects and dies at once: not without a pause
                wait = BACKOFF[min(self._quick_drops - 2, len(BACKOFF) - 1)]
            if hung:
                wait = 0.0                                  # it has had its pause, waiting for an answer
            if self.clock() - lost + wait >= window:
                break
            if wait:
                await self._sleep(wait)
            if epoch != self._epoch or self._give_up:
                break
            left = window - (self.clock() - lost)
            # one try gives up on the handle, in case it is what the server is refusing: after two refusals, or at the very end
            handle = self._resume_handle
            if not bare and (refused >= 2 or attempt == len(REDIAL_S) - 1 or left <= 2.0):
                handle, bare = None, True
            try:
                cm, session = await asyncio.wait_for(self._connect(handle), max(0.5, min(DIAL_S, left)))
            except Exception as e:  # noqa: BLE001
                self._give_up = hopeless(e)
                refused += not isinstance(e, (OSError, asyncio.TimeoutError))
                hung = isinstance(e, (TimeoutError, asyncio.TimeoutError))
                continue
            return cm, session, handle
        return None

    async def _reconnect(self, why: str) -> bool:
        """Same conversation, new socket. The microphone and speaker stay as they are."""
        if not self.active:
            return False
        epoch = self._epoch
        self._quick_drops = self._quick_drops + 1 if self.clock() - self._connected_at < QUICK_DROP_S else 0
        if self._quick_drops >= QUICK_DROPS or self._give_up:
            return False
        lost = self.clock()
        cm, self._cm, self.session = self._cm, None, None
        self._lose_line()
        self._ui("Reconnecting…", "", "running")
        notice = asyncio.ensure_future(self._say_deaf(epoch, lost))
        try:
            await self._exit(cm)
            got = await self._redial(epoch, lost)
        finally:
            notice.cancel()
        if got is None:
            return False
        cm, session, handle = got
        if epoch != self._epoch:
            await self._exit(cm)
            return False
        started, last_words = self.opened_at, self._last_words
        self._adopt(cm, session)
        self.opened_at, self._last_words = started, last_words      # a new socket is not someone talking
        self.stats.reconnects += 1
        if handle is None:
            self._unsent, self._unsent_note = [], False     # a fresh conversation does not know those calls
            pending = [item[0] for item in self._calls._queue] + ([self._current] if self._current is not None else [])
            self._orphans.update(fc.id for fc in pending)
            await self._send_context()
            joined = self._joined()                         # nor what "it" meant: it is given nothing kept
            self._forget_audio()
            self._cut_until = self.clock() + CUT_S if joined else 0.0
        await self._flush_unsent()
        await self._send_frame(force=True)
        missed = self.clock() - lost > GAP_KEEP_S
        await self._relink()
        if missed:
            self._ui("Listening again", "say that again", "info", earcon="ack")
        else:
            self._ui("Listening…", "", "info")
        return True

    # -- server messages -----------------------------------------------------------------------------------
    async def _on_message(self, msg: Any) -> None:
        um = getattr(msg, "usage_metadata", None)
        if um is not None and getattr(um, "total_token_count", None):
            self.stats.tokens = int(um.total_token_count)
        update = getattr(msg, "session_resumption_update", None)
        if update is not None and update.resumable and update.new_handle:
            self._resume_handle = update.new_handle
        if getattr(msg, "go_away", None):
            self._go_away = True
        cancelled = getattr(msg, "tool_call_cancellation", None)
        if cancelled is not None and cancelled.ids:
            self._cancelled.update(cancelled.ids)
            queued = self._drain(self._calls)
            for item in queued:
                if item[0].id not in self._cancelled:
                    self._calls.put_nowait(item)
            if any(item[0].id in self._cancelled for item in queued) or (self._current is not None and self._current.id in self._cancelled):
                self._cut_off, self._cut_heard = True, False
                if self._unspent and self.task is not None and bare_stop(self.task.utterance):    # the words came first
                    self._cut_heard = self._stopped = True
            # still waiting for a "confirm" means it has not happened: take the question down with it
            # (when the server is also the only ear, the speech that answers is what made it cancel: the question stays)
            if (not self.model_hears_answers and self._exec is not None and self._current is not None
                    and self._current.id in self._cancelled and self._asking()):
                self._exec.cancel()
            # a desktop task talked over stops now, not after its next action (the question rule above still holds)
            elif (self._exec is not None and self._current is not None and self._current.id in self._cancelled
                    and self._current.name == "run_desktop_task" and not self._asking()):
                self._exec.cancel()
        sc = getattr(msg, "server_content", None)
        if sc is not None:
            await self._on_content(sc)
        tc = getattr(msg, "tool_call", None)
        if tc is not None and tc.function_calls:
            if self.task is None or self._words_closed:     # its own words, if any, are still on the way
                self._new_task()
            self._unspent = self._cut_short = False
            self._acted_at = self.clock()
            self._release()                                 # it is looking: whatever it said on the way may be heard
            self.interaction, self._answered, self._last_words = "busy", True, self.clock()
            waiting = self._asking()                        # the model must not pile up retries behind the question
            for fc in tc.function_calls:
                self.stats.tool_calls += 1
                self._turn_calls += 1
                self._turn_tools.add(fc.name)
                if waiting:
                    self._spawn(self._respond(fc, {"ok": False, "error": WAITING}))
                elif self._stopped and fc.name != "end_session":
                    self._spawn(self._respond(fc, {"ok": False, "error": STOPPED}))
                else:
                    self._calls.put_nowait((fc, self.task))

    async def _on_content(self, sc: Any) -> None:
        if getattr(sc, "interrupted", None):    # the user talked over it: quiet now, and what had not started never does
            self._drain(self._calls)
            await self._silence()
            self._reply = []
            if self._unspent:                   # the words that cut it off are a request still to be acted on
                self._cut_short = True
            else:
                self._answered = self._words_closed = True
            self._ui("Listening…", "", "info")
        heard = sc.input_transcription.text if sc.input_transcription else None
        if heard:
            self._heard(heard)
        said = sc.output_transcription.text if sc.output_transcription else None
        if said or sc.turn_complete or (sc.model_turn and sc.model_turn.parts):
            self._acted_at = self.clock()
        if said or (sc.model_turn and sc.model_turn.parts):
            self.interaction = "busy"       # the status only comes with turn_complete, well after the first words
            if not sc.interrupted:
                self._unspent = self._cut_short = False
        if said:
            self._reply.append(said)
            self._answered, self._last_words = True, self.clock()
            if not self.inflight and self._calls.empty():
                await self._arm(False)              # finished acting and now speaking: user moving the mouse must not cut speech off
            full = "".join(self._reply).strip()
            if self._holding() or self._quiet() or self._waiting():
                pass
            elif self.s.voice_replies:
                self._ui(full[-400:], "", "running", "SPEAKING")     # the HUD shows the end of it
            else:
                asked = (self.task.utterance[:60].rstrip(".") if self.task and self.task.utterance else "Skydive")
                self._ui(asked, full[:500], "running", "TEXT")
        for part in (sc.model_turn.parts or []) if sc.model_turn else []:
            blob = part.inline_data
            if blob and blob.data:
                if (not self._holding() and self._waiting() and self._held
                        and self.clock() - self._held_at >= self.s.hold_unfinished_s):
                    self._let_go = True             # they have stayed silent: it was the whole sentence after all
                    self._release()
                if self._holding() or self._waiting():
                    if not self._held:
                        self._held_at = self.clock()
                    self._held.append(blob.data)
                elif self._quiet():
                    self.stats.audio_bytes_discarded += len(blob.data)
                elif self.s.voice_replies and self._audio_on:
                    self._play.put_nowait((self._play_gen, blob.data))
                else:
                    self.stats.audio_bytes_discarded += len(blob.data)
        if sc.turn_complete and self._reply:
            self._reply.append(" ")             # the next thing said is a new sentence
        status = getattr(sc, "interaction_status", None)
        name = str(getattr(status, "name", status) or "")
        if name in ("IN_PROGRESS", "REQUIRES_ACTION"):
            self.interaction = "busy"
        elif name == "IDLE" or (not name.strip("_") or name.endswith("UNSPECIFIED")) and sc.turn_complete:
            if self._cut_short and sc.turn_complete:        # the end of the reply that was talked over
                self._cut_short, self.interaction = False, "idle"
                if not self.inflight:
                    await self._arm(False)
                return
            await self._idle()

    # -- answers from memory --------------------------------------------------------------------------------
    def _holding(self) -> bool:
        """Asked to close or click something, and no tool called yet: a reply now can only come from memory, and the page may be
        back, or the button may be another one."""
        return (not self._turn_calls and not self._rechecked and self.task is not None
                and (asks_to_close(self.task.utterance) or asks_to_click(self.task.utterance)))

    def _waiting(self) -> bool:
        """The words stop where a sentence cannot ("open the", "click on"): the user is probably still talking. What Gemini says
        now is kept back for a moment and dropped if they go on, instead of cutting in with "could you specify?"."""
        t = self.task
        return bool(self.s.hold_unfinished_s > 0 and not self._turn_calls and not self._let_go and t is not None
                    and unfinished(t.utterance))

    async def _late_release(self, gen: int, task: Any) -> None:
        """A short reply ended before the wait was over: let it be heard then, unless the user has gone on meanwhile."""
        heard_at = self._heard_at
        await self._sleep(max(0.0, self.s.hold_unfinished_s - (self.clock() - self._held_at)))
        if gen == self._play_gen and task is self.task and heard_at == self._heard_at:
            self._let_go = True
            self._release()

    def _release(self) -> None:
        held, self._held = self._held, []
        if self.s.voice_replies and self._audio_on:
            for data in held:
                self._play.put_nowait((self._play_gen, data))

    async def _look_again(self) -> bool:
        """Send a "that is already closed" (or clicked) nobody checked back to be checked. Once per request; Gemini still decides what to do."""
        reply = "".join(self._reply).strip()
        if not self._holding() or self._halted or self.session is None or reply.endswith("?"):
            return False
        task = self.task
        claim, again = (CLOSED_CLAIM, LOOK_AGAIN) if asks_to_close(task.utterance) else (CLICKED_CLAIM, CLICK_AGAIN)
        plain = unicodedata.normalize("NFKD", reply).encode("ascii", "ignore").decode()
        if not claim.search(plain):
            return False
        try:
            await self.session.send_realtime_input(text=again.format(said=task.utterance[:120]))
        except Exception:  # noqa: BLE001  then the unchecked answer is better than none
            return False
        if self.task is task:
            self._rechecked, self._held, self._reply = True, [], []
            self.interaction, self._answered, self._unspent = "busy", True, False
            self.stats.rechecks += 1
        return True

    def _heard_answer(self, text: str) -> None:
        """Words said while a question is up are an answer or room talk, never a new request."""
        confirmer = self.orch.confirmer
        now = self.clock()
        self._last_words = now
        if not self.model_hears_answers:
            return                                  # the recogniser on this Mac has it
        if now - self._answer_at > ANSWER_GAP_S or confirmer.question != self._answer_to:
            # a new run of speech; one that began as the question appeared is the end of the request, all of it
            self._answer, self._answer_to = "", confirmer.question
            self._answering = confirmer.age() >= ANSWER_AFTER_S
        self._answer_at = now
        if self._answering:
            self._answer += text
            self._spawn(self._judge_answer(self._answer, confirmer.question))

    async def _judge_answer(self, said: str, question: int) -> None:
        """Only a finished sentence is an answer: "confirm" followed by more words was never one."""
        await self._sleep(ANSWER_SILENCE_S)
        confirmer = self.orch.confirmer
        if confirmer.pending and confirmer.question == question and self._answer == said:
            confirmer.offer_transcript(said)        # only the exact words approve or decline

    def _heard(self, text: str) -> None:
        if self.pace.words(self.clock()):           # too quiet to be noticed as it began
            self._spoke.set()
        self._trigger_burst()                       # someone is talking: what they point at may be about to change
        if self._asking():
            self._heard_answer(text)
            return
        now = self.clock()
        stale = self._halted and now - self._halted_at < STALE_WORDS_S
        ignored = self.task is not None and bool(self.task.utterance) and not self._answered and now - self._heard_at > SENTENCE_GAP_S
        # the Mac heard this sentence first and has begun on it: these are the same words as Gemini heard them, not a new request
        mine, self._quick_words = self._quick_words and self.task is not None and now - self._heard_at <= SENTENCE_GAP_S, False
        if not stale and not mine and (self.task is None or ignored or (self._answered and self.task.utterance)):
            first = self.task.utterance if self.task is not None and self._first_half(now) else ""
            self._new_task()
            if first:                               # "Delete" ... "the first email": one request, and the gate reads all of it
                self._utter.append(first.rstrip(" .") + " ")
                text = text.lstrip()
        if self.task is None:
            return
        self._utter.append(text)
        said = "".join(self._utter).strip()
        self.task.utterance = self.task.ctx.utterance = said    # the user's own words: what the gate treats as trusted
        self._heard_at = self._last_words = now
        self._words_closed, self._unspent = False, True
        self._stopped = self._cut_off and bare_stop(said)
        self._cut_heard = self._cut_heard or self._cut_off
        if not stale:
            self._answered, self._halted = False, False
        self._ui(f"“{said[:60]}”", "", "running")

    def _first_half(self, now: float) -> bool:
        """The request before this one stopped mid-sentence a moment ago and nothing was done about it: these words finish it."""
        return bool(self.s.hold_unfinished_s > 0 and not self._turn_calls and unfinished(self.task.utterance)
                    and now - self._heard_at <= SENTENCE_GAP_S)

    def _new_task(self, utterance: str = "") -> None:
        self._log_turn()
        self._absorb(self.task)
        self._reset_turn()
        self._words_closed = False
        self.router.marks.clear()               # numbers shown for the last request are good for nothing now
        self.task = self.orch.new_task(uuid.uuid4().hex[:8], utterance)
        self._inherit(self.task)
        if self.stats.frames_sent:
            self.task.ctx.mark_tainted("", "screen_frame")      # the model has been looking at the screen

    def _absorb(self, task: Any) -> None:
        """Remember what a request read from pages, files and mail: the model keeps it long after the sentence ends."""
        if task is None or not task.ctx.context_tainted:
            return
        if self._ledger is None:
            self._ledger = type(task.ctx)("conversation")
        self._merge(task.ctx, self._ledger)

    def _inherit(self, task: Any) -> None:
        if self._ledger is not None and task is not None:
            self._merge(self._ledger, task.ctx)

    @staticmethod
    def _merge(source: Any, into: Any) -> None:
        into.context_tainted = True
        into.tokens |= source.tokens
        known = set(into.snippets)
        into.snippets += [x for x in source.snippets if x not in known]
        into.sources += [x for x in source.sources if x not in into.sources]

    async def _idle(self) -> None:
        if await self._look_again():
            return
        if self._held and self._waiting():
            self._spawn(self._late_release(self._play_gen, self.task))
        else:
            self._release()
        self.interaction, self._answered, self._words_closed = "idle", True, True
        self._unspent = False
        if self._cut_heard:                             # the turn that answered those words is over
            self._cut_off = self._cut_heard = self._stopped = False
        if self.active and self.task is not None and " ".join(normalize(self.task.utterance)) in GOODBYES:
            self._spawn(self.stop_session("goodbye"))       # spawned: stopping cancels the loop that is running this
            return
        if self.inflight or not self._calls.empty():
            self._finish_due = True
            return
        await self._finish_turn()

    def _quiet(self) -> bool:
        """After plain actions that all worked, what the model says about them is not played ("I've opened Chrome for you"): the
        screen shows it. Answers, anything read for the user, failures and actions nobody was heard asking for are still said."""
        t = self.task
        if not (self.s.quiet_actions and self.s.voice_replies and t is not None and t.utterance) or self._failed():
            return False
        if not self._turn_tools:                # nothing asked, nothing done: unless it answers a question the model just put
            return only_acknowledges(t.utterance) and not self._asked_back
        return self._turn_tools <= DOING and not wants_words(t.utterance)

    def _failed(self) -> bool:
        t = self.task
        return bool(self._last_error or (t is not None and (t.denied or t.declined)))

    async def _finish_turn(self) -> None:
        self._finish_due = False
        await self._arm(False)
        t, reply = self.task, "".join(self._reply).strip()
        if t is None:
            return
        quiet = self._quiet()
        if reply or self._did:
            self._asked_back = reply.endswith("?") and not quiet    # a "yes" or "okay" after this is an answer, not small talk
        asked = t.utterance[:60].rstrip(".") or "Done"
        failed = self._failed()
        sound = None if (not self.s.voice_replies or (self.s.voice_replies and self._audio_on)) else ("error" if failed else "done")
        if self._did and quiet:
            sound = "exec" if len(self._did) > self._ticked else None   # the tick that stands for the sentence not said
        if self._did and failed:                                # a failure is never shown as done, whatever was said
            partly = not self._last_error and any(x.endswith(" ok") for x in self._did)     # refused once, something else worked
            self._ui(("Partly refused: " if partly else "Didn't work: ") + asked[:44], (self._last_error or reply)[:400], "error",
                     badge=("TEXT" if not self.s.voice_replies else "LIVE"), earcon=sound)
        elif self._did:
            self._ui(asked, reply[:500], "done", badge=("TEXT" if not self.s.voice_replies else "LIVE"), earcon=sound)
        elif not self.s.voice_replies and reply:
            self._ui(asked if t.utterance else "Skydive", reply[:500], "info", badge="TEXT")
        else:
            self._ui(reply[:400] or "Listening…", "", "info")
        message = (self._last_error or reply) if failed else reply
        self._resolve(LiveTurnResult(not failed, message, self._turn_calls, bool(t.denied), bool(t.declined), t.confirmations, t.max_tier))
        self._log_turn()
        self._reply = []

    def _resolve(self, result: LiveTurnResult) -> None:
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(result)

    def _log_turn(self) -> None:
        """One activity line per request: in full when it did something, a word count when it was only talk."""
        t = self.task
        if self._logged or t is None or not (t.utterance or self._did) or t.source == "typed" or not hasattr(self.orch, "note"):
            return
        self._logged = True
        if not self._did:
            said = len("".join(self._reply).split())        # whether it answered, never what was said: this may be room talk
            self.orch.note("live", t.utterance, why=f"talk, answered in {said} words" if said else "talk, no answer")
            return
        from ..main import RunResult
        self.orch.note("live", t.utterance, RunResult(t.id, t.utterance, not self._failed(), "live", ms=(self.clock() - self._turn_began) * 1000,
                                                      message=f"[{'; '.join(self._did)}] {''.join(self._reply).strip()}"[:300]))

    # -- tools ---------------------------------------------------------------------------------------------
    async def _tool_loop(self) -> None:
        while True:
            fc, task = await self._calls.get()          # one at a time: actions on a screen are ordered
            await self._run_call(fc, task)
            if self._finish_due and self.interaction == "idle" and self._calls.empty():
                await self._finish_turn()

    def _next_is_waiting(self, done: str, task: Any) -> bool:
        """The next action of this same request is already queued, nobody talked over it, and it can follow at once: it finds
        its own place on the screen. Typing and reading go to whatever is in front, so they wait for the screen as before, and
        so does anything after an app or a page was opened."""
        queued = self._drain(self._calls)
        for item in queued:
            self._calls.put_nowait(item)
        ahead = [fc for fc, t in queued if fc.id not in self._cancelled]
        return bool(ahead and done not in LOADS and ahead[0].name in FOLLOWS_AT_ONCE and queued[0][1] is task)

    async def _picture(self) -> bytes | None:
        """The screen as it is now, without the mouse pointer: to go inside an action's answer, or for the host to check a
        point against (`aim.py`). The pointer rests where the last click went, which is the place being compared."""
        try:
            meta = await self.daemon.call("screen.capture_frame", max_width=self.s.frame_max_width, quality=self.s.jpeg_quality,
                                          only_if_changed=False, min_dirty_tiles=1, shows_cursor=False, timeout=8)
            if "display" in meta:
                self.router.set_geometry(DisplayGeometry.from_frame_meta(meta))
            return base64.b64decode(meta["jpeg_b64"]) if meta.get("jpeg_b64") else None
        except Exception:  # noqa: BLE001
            return None

    async def _respond(self, fc: Any, payload: dict[str, Any], picture: bytes | None = None) -> None:
        if fc.id in self._cancelled or getattr(fc, "quick", False):     # the Mac's own command: Gemini never asked for it
            return
        if fc.id in self._orphans:                          # its name and outcome only: what it read stays untrusted data
            self._orphans.discard(fc.id)
            await self._send_note(f"[Host note, not the user speaking] Before the connection was renewed, {fc.name} was asked for: "
                                  + ("it is done." if payload.get("ok") else "it did not work."))
            return
        if (session := self.session) is not None:
            try:
                seen = [types.FunctionResponsePart(inline_data=types.FunctionResponseBlob(data=picture, mime_type="image/jpeg"),
                                                   media_resolution=DETAIL)] if picture else None
                await session.send_tool_response(
                    function_responses=[types.FunctionResponse(id=fc.id, name=fc.name, response=payload, parts=seen)])
                if picture:                                 # never held back, but the next automatic one waits behind it
                    self._picture_sent(session, self.clock())
                return
            except Exception as e:  # noqa: BLE001
                self.answer_error = f"{type(e).__name__}: {e}"[:300]
        if self.active:                                     # reconnecting: the resumed session still expects it
            if picture and not payload.get("ok"):           # "find it in the attached picture", and no picture would be with it
                self.router.marks.clear()
                payload = {"ok": False, "error": "not clicked: the connection was being renewed. Call it again now"}
            self._unsent.append((fc, payload))

    async def _flush_unsent(self) -> None:
        if self._unsent_note and await self._send_note(TAKEOVER_NOTE):
            self._unsent_note = False
        unsent, self._unsent = self._unsent, []
        for fc, payload in unsent:
            await self._respond(fc, payload)

    async def _run_call(self, fc: Any, task: Any) -> None:
        if fc.id in self._cancelled or await self._done_already(fc):
            return
        quick = getattr(fc, "quick", False)
        if self._halted or self.orch.paused:
            await self._respond(fc, {"ok": False, "error": TOOK_OVER + "; do nothing more until they speak"})
            return
        if fc.name == "end_session":
            said = _plain(task.utterance) if task is not None else ""
            words = normalize(said)
            # Only after something was done, or when asked to do something: people end a conversation in more ways than a list has.
            if words and (self._did or words[0] in BARE_VERBS | CLICK_VERBS) and not set(words) & LEAVING:
                self.recent.append("end_session refused")
                await self._respond(fc, {"ok": False, "error": NOT_ASKED})
                return
            await self._respond(fc, {"ok": True, "output": "ending"})
            if self.active:
                self._spawn(self.stop_session("goodbye"))
            return
        self.inflight += 1
        self._current = fc
        self._trigger_burst()
        try:
            await self._arm(True)
            if self._halted or fc.id in self._cancelled:
                await self._respond(fc, {"ok": False, "error": TOOK_OVER})
                return
            self._ui(fc.name.replace("_", " "), "", "running", "ACTING")
            self._absorb(self.task)
            self._inherit(task)                             # an earlier call may have read something since it was queued
            task.dropped = lambda: fc.id in self._cancelled
            # a long call (run_desktop_task) looks at this before every model turn and every action
            task.should_stop = lambda: bool(self._halted or self.orch.paused or fc.id in self._cancelled
                                            or (task.source != "typed" and not self.active))
            chained, self._chained = self._chained, False
            for attempt in (1, 2):
                self._exec = asyncio.ensure_future(execute_tool(self.router, task, fc.name, dict(fc.args or {}), fc.id or fc.name))
                try:
                    await asyncio.wait({self._exec})
                except asyncio.CancelledError:              # the session is closing: take the action down with it
                    self._exec.cancel()
                    await asyncio.gather(self._exec, return_exceptions=True)
                    raise
                if self._exec.cancelled():                  # the user took the mouse; that handler has answered
                    return
                res = self._exec.result()
                # the action before this one was not given its usual time on screen; what it opens may only be there now
                if not (chained and attempt == 1 and res.absent and not res.mutated) or task.should_stop():
                    break
                await self._sleep(self.s.post_action_settle_ms / 1000.0)
                if task.should_stop():
                    break
            if not res.ok and (quick or fc.id in self._cancelled):
                return                                      # talked over before it started: not a failure of anything
                                                            # (or the Mac's own try: Gemini's call for these words still comes)
            self._absorb(task)
            self._inherit(self.task)
            line = f"{fc.name}({_brief(fc.args)})"
            self.recent.append(line + ("" if res.ok else " failed"))
            if quick:
                self.stats.quick += 1
                self.stats.quick_ms = (self.clock() - fc.last_sound) * 1000
                self._turn_calls += 1
                self._turn_tools.add(fc.name)
                self._did.append(f"{line} on the Mac {self.stats.quick_ms:.0f} ms after the last sound, ok")
                self._ticked = len(self._did)
                self._ui((task.utterance[:60].rstrip(".") or "Done"), "", "done", earcon="exec")
            else:
                self._did.append(line + (" ok" if res.ok else f" FAILED: {res.error[:80]}"))
            if not res.ok:
                self._last_error, self._failed_tool = res.error, fc.name
            elif res.mutated or fc.name == self._failed_tool:   # it was done after all; a mere look around proves nothing
                self._last_error = ""
            if res.mutated:
                self._trigger_burst()
                await self._settle_frame(fc.name, task, res.ok)
            elif res.refresh:
                await self._send_frame(force=True)
            res.window = await self._window()
            if quick:
                self._quick_done.append((fc.cmd, res.payload(), self.clock()))
                if self._calls.empty():
                    await self._arm(False)                  # done: a hand on the mouse now is not taking anything over
            still, self._still = self._still, None
            if still and res.ok and fc.name == "click_xy":
                res.note = (res.note + ". " if res.note else "") + STILL
            seen = still or (await self._picture() if (res.picture or self.s.picture_in_answer and res.mutated) and not quick else None)
            if res.numbers and not seen:
                res.error = "not clicked: the screen could not be pictured. Say so"
            elif res.numbers:
                self.router.marks.shown = []
                seen = await self._with_numbers(seen)
                shown = self.router.marks.listing()
                if shown:
                    res.note, res.note_cap = shown, 3500
                    task.ctx.mark_tainted(shown, "ax_tree")         # names off the screen, as in list_controls
                else:
                    res.error = NO_CONTROLS
            await self._respond(fc, res.payload(), seen)
            if res.ok and fc.id in self._cancelled and task.confirmations:
                await self._send_note(f"[Host note, not the user speaking] The user confirmed, and {fc.name} was done.")
        except Exception as e:  # noqa: BLE001
            if not quick:
                self._last_error = f"{type(e).__name__}: {e}"[:200]
                await self._respond(fc, {"ok": False, "error": self._last_error})
        finally:
            self.inflight -= 1
            self._current = self._exec = None

    # -- the user's hand on the mouse ----------------------------------------------------------------------
    def on_user_takeover(self) -> None:
        """Cancel what is running and queued, stop talking, tell the model, and stay in the conversation."""
        if not (self.active or self.session is not None):
            return
        self._forget_audio()
        dropped = [item[0] for item in self._drain(self._calls)]
        if self._exec is not None and not self._exec.done():
            self._exec.cancel()
            dropped.insert(0, self._current)
        actuating = bool(dropped) or self.inflight > 0
        busy = actuating or self.interaction == "busy"
        if busy:
            self._halted, self._answered, self._halted_at = True, True, self.clock()
            if actuating:
                self._last_error = "you took the mouse"
                cut = [f"{x.name}({_brief(x.args)})" for x in dropped if x is not None]
                self._did.append(f"mouse moved, stopped {', '.join(cut)}" if cut else "mouse moved")
        self._armed = False
        if actuating:
            self._flush_playback()
        self._spawn(self._after_takeover(dropped, busy, silence=actuating))

    async def _after_takeover(self, dropped: list[Any], busy: bool, *, silence: bool = True) -> None:
        self._spawn(self._rpc("overlay.clear"))                   # no highlight lingers under the user's hand
        if silence:
            await self._silence()
        if not busy:
            return
        if not await self._send_note(TAKEOVER_NOTE):
            self._unsent_note = self.active
        for fc in dropped:
            await self._respond(fc, {"ok": False, "error": TOOK_OVER})

    # -- a typed request -----------------------------------------------------------------------------------
    async def text_turn(self, text: str, timeout: float = 45.0) -> LiveTurnResult:
        async with self._text_lock:
            temporary = not self.active
            if temporary:
                if self._starting or not self.client.available():
                    raise RuntimeError("live tier unavailable (starting, offline mode or no API key)")
                if self.session is None:
                    self._adopt(*await self._connect())
                    self._start_tasks(video=False)
            try:
                self._new_task(text)
                self.task.source = "typed"
                self._utter = [text]
                self._turn_done = asyncio.get_running_loop().create_future()
                done = self._turn_done
                self._ui("Looking at the screen", text[:70], "running")
                if temporary:
                    await self._send_context()
                await self._send_frame(force=temporary)
                if self.session is None:
                    raise RuntimeError("live tier unavailable (reconnecting)")
                await self.session.send_realtime_input(text=f"The user said: {text}")
                return await asyncio.wait_for(done, timeout)
            except asyncio.TimeoutError:
                self._ui("No answer from Gemini", text[:60], "error", earcon="error")
                return LiveTurnResult(False, "live turn timed out", self._turn_calls)
            finally:
                self._turn_done = None
                if temporary and not self.active and not self._starting:
                    await self.stop_session("turn_done", quiet=True)


def _brief(args: Any) -> str:
    try:
        return ", ".join(f"{k}={str(v)[:28]}" for k, v in list(dict(args or {}).items())[:4])
    except Exception:  # noqa: BLE001
        return ""
