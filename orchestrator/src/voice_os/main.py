"""voice-os orchestrator: routes an utterance through Tier 0 -> 1 -> 2 -> 3, runs the steps through the policy gate,
and keeps everything cancellable by the hardware kill switch.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextvars
import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .brain.hands_free import click_target, find_control, friendly, is_command, means_resume, supports_intent
from .brain.tier0_aliases import AliasMatch, DAGExecutor, DAGResult, MutationBlocked, Tier0, normalize
from .brain.tier1_local import Tier1Router
from .brain.tier2_cloud import Offline, Tier2Client
from .brain.tier3_escalation import Tier3
from .compiler.trace_compiler import CompileRefused, Trace, TraceCompiler, TraceStep, TraceStore
from .config import Config, expand, load_config
from .drivers.cdp_driver import CDPDriver
from .drivers.cli_driver import CLIDriver
from .drivers.lsp_driver import LSPDriver
from .drivers.tabs import TabError, browser_nav, close_tab, read_page, summarize_tabs, switch_tab
from .ipc_client import DaemonClient
from .live.coord_mapper import DisplayGeometry  # noqa: F401  (re-exported for callers)
from .plan import Plan, Step
from .safety.apfs_rollback import SnapshotManager, SnapshotTooLarge
from .safety.policy_gate import Action, Decision, PolicyGate, TaskContext, Verdict

_pre_eou: contextvars.ContextVar[bool] = contextvars.ContextVar("pre_eou", default=False)


class StepError(Exception):
    pass


class PolicyDenied(StepError):
    pass


class Declined(StepError):
    pass


@dataclass
class RunResult:
    task_id: str
    utterance: str
    ok: bool
    route: str = ""
    intent: str = ""
    ms: float = 0.0
    message: str = ""
    outcomes: list[dict[str, Any]] = field(default_factory=list)
    denied: bool = False
    declined: bool = False
    max_tier: int = 0
    confirmations: int = 0


class Confirmer:
    """Tier-2 hard pause. Resolves on a spoken "confirm" or the physical Return key (via the daemon). No answer means no."""
    NO = {" ".join(normalize(x)) for x in ("no", "nope", "cancel", "cancel it", "cancel that", "stop", "stop it", "don't", "never mind", "non", "annule")}

    def __init__(self, daemon: DaemonClient | None, phrases: list[str], timeout: float = 30.0,
                 decider: Callable[[str], Awaitable[bool]] | None = None):
        self.daemon, self.timeout, self.decider = daemon, timeout, decider
        self.phrases = {" ".join(normalize(p)) for p in phrases}
        self._fut: asyncio.Future[bool] | None = None
        self._turn = asyncio.Lock()         # one question on screen at a time; the next waits for its answer
        self.pending_diff = ""
        self.clock: Callable[[], float] = time.monotonic
        self._asked_at = 0.0
        self.question = 0                   # which question is up, so words meant for one never answer the next

    def age(self) -> float:
        """How long the question on screen has been up: words that arrive at once belong to the request, not to the answer."""
        return self.clock() - self._asked_at

    @property
    def pending(self) -> bool:
        return self._fut is not None and not self._fut.done()

    async def ask(self, diff: str, headline: str = "Confirm?") -> bool:
        if self.decider:
            return await self.decider(diff)
        if not self.daemon:
            return False  # nobody can confirm: refuse
        async with self._turn:
            return await self._ask(diff, headline)

    async def _ask(self, diff: str, headline: str) -> bool:
        assert self.daemon
        self._fut = asyncio.get_running_loop().create_future()
        self.pending_diff = diff
        self._asked_at = self.clock()
        self.question += 1
        try:
            if not headline.startswith("Confirm"):
                headline = f"Confirm: {headline}"
            await self.daemon.hud(headline, "Say \"confirm\" or press Return. Say \"cancel\" to drop it.\n" + diff, "confirm")
            return await asyncio.wait_for(self._fut, self.timeout)
        except asyncio.TimeoutError:
            return False
        finally:
            self._fut = None
            try:
                await self.daemon.hud("", "", "info", auto_hide_s=0.1)
            except Exception:  # noqa: BLE001
                pass

    def on_return(self, *_: Any) -> None:
        if self.pending and self._fut:
            self._fut.set_result(True)

    def offer_transcript(self, text: str) -> bool:
        """True if this utterance was consumed as an answer to a pending confirmation."""
        if not self.pending or not self._fut:
            return False
        t = " ".join(normalize(text))
        if t in self.phrases:
            self._fut.set_result(True)
        elif t in self.NO:
            self._fut.set_result(False)
        return True                      # anything else is talk in the room: it neither confirms nor cancels, the question stays

    def cancel(self) -> None:
        if self.pending and self._fut:
            self._fut.set_result(False)


def plain_action(a: Action) -> str:
    """The question a person can answer at a glance; the full technical diff stays underneath."""
    where = f" in {a.app}" if a.app else ""
    label = str(a.args.get("target_label") or a.args.get("label") or a.label or "")
    if a.kind in ("ax", "hid") and label:
        return f"Press \"{label[:40]}\"{where}?"
    if a.op == "type" or a.op == "set_state":
        return f"Type \"{str(a.args.get('text') or a.args.get('value') or '')[:40]}\"{where}?"
    if a.op == "hotkey":
        return f"Press {a.args.get('keys')}{where}?"
    if a.cmd:
        return f"Run {' '.join(a.cmd)[:50]}?"
    if a.kind == "hid" and a.op in ("click", "drag"):
        return f"Click a button with no name{where}?"
    if a.args.get("url"):
        return f"Open {str(a.args['url'])[:50]}?"
    return f"Go ahead{where}?"


@dataclass
class Drivers:
    cli: CLIDriver
    cdp: CDPDriver
    lsp: LSPDriver
    daemon: DaemonClient | None = None


def infer_slots(utterance: str, steps: list[Step]) -> dict[str, str]:
    """String parameters that the user literally said become slots, so a compiled DAG can be re-triggered."""
    slots: dict[str, str] = {}
    low = utterance.lower()
    for s in steps:
        vals = [v for v in (s.cmd or []) if isinstance(v, str)] + [v for v in s.args.values() if isinstance(v, str)]
        for v in vals:
            if len(v) >= 3 and not v.startswith("-") and re.search(rf"\b{re.escape(v.lower())}\b", low) and v not in slots.values():
                slots[f"p{len(slots)}"] = v
    return slots


KEEP_RESULTS = 32                       # finished tasks whose result can still be asked for
SPECULATIVE_BUILTINS = frozenset({"world_snapshot", "ocr_scan_window"})


# Requests that need to *see* the screen: skip the local router and go straight to the visual tier.
VISUAL_INTENT = re.compile(
    r"\b(click|tap|press|drag|scroll|select|highlight|the (blue|red|green|big|small|top|bottom|left|right) (button|icon|link|tab)|"
    r"this (page|screen|window|form|dialog|popup|picture|image|chart)|on (the |my )?screen|what('s| is) (on|in) (the |my )?(screen|window)|"
    r"fill (out|in)|sign (in|up) form|checkbox|dropdown|menu bar|dock|toolbar|where is|show me where|read (this|the) (page|screen))\b",
    re.I)


class Orchestrator:
    def __init__(self, cfg: Config, daemon: DaemonClient | None, drivers: Drivers, gate: PolicyGate,
                 snapshots: SnapshotManager, tier0: Tier0, tier1: Tier1Router | None, tier2: Tier2Client | None,
                 tier3: Tier3 | None, traces: TraceStore | None, confirmer: Confirmer,
                 project_dir: str = "~/voice-os", concurrency: int = 4, supervised: bool = False):
        self.cfg, self.daemon, self.drivers, self.gate, self.snapshots = cfg, daemon, drivers, gate, snapshots
        self.tier0, self.tier1, self.tier2, self.tier3, self.traces, self.confirmer = tier0, tier1, tier2, tier3, traces, confirmer
        self.project_dir = expand(project_dir)
        self.supervised = supervised          # a person is at this Mac driving the session; only the CLI entry points say so
        self.sem = asyncio.Semaphore(concurrency)
        self.tasks: dict[str, asyncio.Task[RunResult]] = {}
        self.paused = False
        self._locks: dict[str, asyncio.Lock] = {}
        self._prefetch: dict[str, asyncio.Task[DAGResult]] = {}
        self._prefetch_ever: set[str] = set()
        self._settle = asyncio.Event()
        self._spawned: set[asyncio.Task[Any]] = set()
        self.activity_log: str | None = None
        self.live: Any = None            # LiveSessionManager, attached by build_live()
        self.compiler = TraceCompiler(traces) if traces else None
        self.metrics: dict[str, int] = {"mutating_blocked_pre_eou": 0, "mutating_executed_pre_eou": 0, "prefetch_started": 0,
                                        "prefetch_used": 0, "denied": 0, "confirmed": 0, "declined": 0, "compiled": 0}
        if traces:
            for dag in traces.load_compiled():
                if not dag.needs_resolution:
                    tier0.add_compiled(dag.intent_key, dag.trigger_template, dag.steps, dag.read_only)

    def new_task(self, task_id: str, utterance: str) -> "TaskRun":
        task = TaskRun(task_id, utterance)
        task.ctx.interactive = self.supervised and self.gate.interactive_mode
        return task

    def _spawn(self, coro: Awaitable[Any]) -> None:
        """Fire and forget, but held on to: the event loop alone may drop a task that nobody references."""
        t = asyncio.ensure_future(coro)
        self._spawned.add(t)
        t.add_done_callback(self._spawned.discard)

    # -- world state ------------------------------------------------------------------------------
    async def world(self, tree: bool = False, fresh: bool = False) -> dict[str, Any]:
        if not self.daemon:
            return {}
        snap = self.daemon.cached_snapshot(0.3)
        # A tree read for an element id is the one last listed, however old: it does not answer for a click or a key.
        if snap is not None and (snap.get("tree") is not None or not tree) and (
                not (tree and fresh) or getattr(self.daemon, "latest_fresh", True)):
            return snap
        return await self.daemon.snapshot(include_tree=tree, fresh=fresh)

    def on_world_changed(self, _: dict[str, Any]) -> None:
        self._settle.set()
        self._forget_world()

    def _forget_world(self) -> None:
        forget = getattr(self.daemon, "forget_snapshot", None)
        if forget:
            forget()

    async def _settle_wait(self) -> None:
        """Wait for the daemon's AXObserver/world.changed event instead of sleeping or taking a screenshot. An event that came
        while the action was still running counts: `run_step` clears the flag before it acts, not here."""
        await self._settle.wait()
        self._settle.clear()

    async def _ui(self, title: str, detail: str = "", style: str = "info", earcon: str | None = None) -> None:
        if not self.daemon or not self.daemon.connected or self.confirmer.pending:
            return                      # any other message over a question would disarm it in the daemon
        try:
            await self.daemon.hud(title, detail, style)
            if earcon:
                await self.daemon.earcon(earcon)
        except Exception:  # noqa: BLE001  UI problems must never fail a task
            pass

    # -- one step, through the gate ---------------------------------------------------------------
    def _lock_for(self, path: str) -> asyncio.Lock:
        return self._locks.setdefault(path, asyncio.Lock())

    async def run_step(self, task: "TaskRun", step: Step, resolved: dict[str, Any], results: dict[str, Any]) -> dict[str, Any]:
        """One step, holding the files it may change for exactly as long as it runs, whoever called it."""
        held: list[asyncio.Lock] = []
        try:
            return await self._step(task, step, resolved, results, held)
        finally:
            for lock in held:
                lock.release()

    async def _step(self, task: "TaskRun", step: Step, resolved: dict[str, Any], results: dict[str, Any],
                    held: list[asyncio.Lock]) -> dict[str, Any]:
        cmd = resolved.get("cmd")
        args = resolved.get("args") or {}
        if step.driver == "hid" and not step.app and self.daemon:      # "close tab" acts on whatever is in front; the host says what that is
            w = await self.world(tree=False)
            step = step.model_copy(update={"app": (w.get("frontmost") or {}).get("name") or None})
            args = {**args, "window_title": (w.get("window") or {}).get("title", "")}
        action = Action(kind=step.driver, op=step.op, args=args, cmd=[str(c) for c in cmd] if cmd else None,
                        cwd=step.cwd or (self.project_dir if step.driver == "cli" else None), app=step.app,
                        declared_tier=step.tier_hint, trusted=step.trusted, label=step.label)
        # model-supplied taint from refs: values that came out of a tainted step stay tainted
        for ref_id in _ref_ids(step):
            if task.step_tainted.get(ref_id):
                task.ctx.mark_tainted(json.dumps(results.get(ref_id), default=str)[:4000], "ref")
        decision = self.gate.evaluate(action, task.ctx)
        task.decisions[step.id] = decision
        task.max_tier = max(task.max_tier, decision.tier)

        if decision.verdict == Verdict.DENY:
            self.metrics["denied"] += 1
            task.denied = True
            raise PolicyDenied("denied by policy: " + "; ".join(decision.reasons))
        if _pre_eou.get() and (decision.tier > 0 or decision.verdict != Verdict.ALLOW):
            self.metrics["mutating_blocked_pre_eou"] += 1
            raise MutationBlocked(f"{step.id} is not read-only; nothing mutates before end of utterance")

        if decision.verdict == Verdict.SNAPSHOT:
            try:
                paths = sorted(set(decision.snapshot_paths))
                for p in paths:                         # sorted, so two tasks never wait for each other
                    lock = self._lock_for(p)
                    await lock.acquire()
                    held.append(lock)
                await asyncio.to_thread(self.snapshots.snapshot, task.id, paths)
            except SnapshotTooLarge as e:
                decision = Decision(Verdict.CONFIRM, 2, decision.reasons + [str(e)], diff=decision.diff or self.gate.describe(action))
        confirmed = False
        if decision.verdict == Verdict.CONFIRM:
            self._still_wanted(task)                    # no question for something already talked over
            approved_snapshot = sorted(set(decision.snapshot_paths))
            task.confirmations += 1
            if not await self.confirmer.ask(decision.diff + "\n" + "\n".join("- " + r for r in decision.reasons), plain_action(action)):
                self.metrics["declined"] += 1
                task.declined = True
                raise Declined("declined by user: " + "; ".join(decision.reasons)[:200])
            self.metrics["confirmed"] += 1
            confirmed = True
            if approved_snapshot:
                try:
                    await asyncio.to_thread(self.snapshots.snapshot, task.id, approved_snapshot)
                except SnapshotTooLarge:
                    pass                      # they have already said yes to losing it
        if decision.tier > 0 and _pre_eou.get():
            self.metrics["mutating_executed_pre_eou"] += 1

        if decision.tier > 0:
            self._spawn(self._ui(f"{step.driver} {step.op or ''}".strip(), " ".join(action.cmd or [])[:80], "running"))
        if not confirmed:                               # their yes is newer than anything said before it
            self._still_wanted(task)
        self._settle.clear()
        result = await self._dispatch(action, step, decision)
        if decision.tier > 0:
            self._forget_world()
        self.gate.after_run(action, decision, result.get("output"), task.ctx)
        if step.taints and not decision.taint_source:
            task.ctx.mark_tainted(result.get("output", ""), "alias")
        task.step_tainted[step.id] = decision.taint_source or step.taints
        if not result.get("ok", True):
            raise StepError(str(result.get("error") or result.get("stderr") or result.get("output") or "step failed")[:300])
        return result

    @staticmethod
    def _still_wanted(task: "TaskRun") -> None:
        if task.dropped and task.dropped():
            raise StepError("cancelled: the user talked over it")

    async def _dispatch(self, a: Action, step: Step, d: Decision) -> dict[str, Any]:
        k = a.kind
        if k == "cli":
            assert a.cmd
            net = d.tier == 2 and bool(d.sinks & {"network_request", "cdp_navigate_external"})
            r = await self.drivers.cli.run(a.cmd, cwd=a.cwd, allow_network=net)
            out = r.as_dict()
            if r.returncode == 1 and os.path.basename(a.cmd[0]) in ("rg", "grep", "egrep", "fgrep", "diff", "cmp", "test", "["):
                out["ok"] = True  # "no match" is an answer, not a failure
            return out
        if k == "jxa":
            if not self.daemon:
                raise StepError("daemon not connected")
            return await self.daemon.call("jxa.run", script=a.args.get("script", ""), isolated=bool(a.args.get("isolated", False)))
        if k == "ax":
            if not self.daemon:
                raise StepError("daemon not connected")
            params = {kk: vv for kk, vv in a.args.items() if kk not in ("label", "window_title")}
            if (label := a.args.get("label")) is not None:
                params["expect_label"] = str(label)         # numbers are reused: not this name any more, not this control
            return await self.daemon.call("ax.perform", op=a.op, **params)
        if k == "hid":
            if not self.daemon:
                raise StepError("daemon not connected")
            host_only = {"target_label", "window_title", "focused_button", "app"}
            return await self.daemon.call(f"hid.{a.op}", **{kk: vv for kk, vv in a.args.items() if kk not in host_only})
        if k == "app":
            if not self.daemon:
                raise StepError("daemon not connected")
            if a.op in ("close_tab", "list_tabs", "switch_tab", "read_page", "browser_nav"):
                front = a.app or ((await self.world(tree=False)).get("frontmost") or {}).get("name")
                browsers = self.gate.browsers(self.supervised and self.gate.interactive_mode)
                name = str(a.args.get("name", ""))
                try:
                    if a.op == "close_tab":
                        return await close_tab(self.daemon, name, front, self.gate.sites, browsers)
                    if a.op == "switch_tab":
                        return await switch_tab(self.daemon, name, front, self.gate.sites, browsers, str(a.args.get("direction", "")))
                    if a.op == "list_tabs":
                        return await summarize_tabs(self.daemon, a.args.get("browser"), a.args.get("query"), front, browsers)
                    if a.op == "read_page":
                        if front and self.gate.is_denied_app(front):
                            raise TabError(f"{front} is never read")
                        return await read_page(self.daemon, front, browsers)
                    return await browser_nav(self.daemon, str(a.args.get("action", "")), front, browsers)
                except TabError as e:
                    raise StepError(str(e)) from None
            return await self.daemon.call(f"app.{a.op}", **a.args)
        if k == "cdp":
            return await self.drivers.cdp.run(a.op, a.args)
        if k == "lsp":
            return await self.drivers.lsp.run(a.op, {"root": self.project_dir, **a.args})
        if k == "builtin":
            return await self._builtin(a.op)
        raise StepError(f"unknown driver {k}")

    async def _builtin(self, op: str) -> dict[str, Any]:
        if op == "undo_last":
            res = await asyncio.to_thread(self.snapshots.undo_last)
            if not res:
                return {"ok": True, "output": "nothing to undo"}
            sid, restored = res
            return {"ok": True, "output": f"restored {len(restored)} path(s) from {sid}", "restored": restored}
        if op == "world_snapshot":
            s = await self.world(tree=False)
            fm = s.get("frontmost", {})
            return {"ok": True, "output": f"{fm.get('name')} - {s.get('window', {}).get('title', '')}", "snapshot": s}
        if op == "ocr_scan_window":
            if not self.daemon:
                raise StepError("daemon not connected")
            r = await self.daemon.call("ocr.scan_window", timeout=15)
            return {"ok": True, "output": r.get("text", ""), "tainted": True}
        if op == "system_abort":
            await self.abort("voice")
            return {"ok": True, "output": "stopped"}
        raise StepError(f"unknown builtin {op}")

    # -- run a step list --------------------------------------------------------------------------
    async def _run_steps(self, task: "TaskRun", steps: list[Step], slots: dict[str, str] | None = None,
                         allow_mutating: bool = True) -> DAGResult:
        async def runner(step: Step, resolved: dict[str, Any], results: dict[str, Any]) -> dict[str, Any]:
            return await self.run_step(task, step, resolved, results)
        ex = DAGExecutor(runner, (lambda: self.world(False)) if self.daemon else None,
                         self._settle_wait if self.daemon else None)
        return await ex.run(steps, allow_mutating=allow_mutating, slots=slots)

    # -- speculative, read-only, pre-EOU ----------------------------------------------------------
    def on_interim(self, text: str, stability: float) -> None:
        """High-stability interim transcript: prefetch only exact Tier-0 read-only aliases. Mutations never start."""
        if stability < 0.66 or self.paused or not self.cfg.flags.get("speculative_prefetch", True):
            return
        m = self.tier0.match(text, allow_fuzzy=False)
        if not m or not m.read_only or m.compiled or m.alias_id in self._prefetch:
            return
        # builtins that change state (undo_last restores files, system_abort pauses everything) never run on an interim
        if any(getattr(st, "driver", None) == "builtin" and st.op not in SPECULATIVE_BUILTINS for st in m.steps):
            return
        self.metrics["prefetch_started"] += 1
        task = self.new_task(f"pre-{uuid.uuid4().hex[:6]}", text)

        async def go() -> DAGResult:
            tok = _pre_eou.set(True)
            try:
                return await self._run_steps(task, m.steps, allow_mutating=False)
            finally:
                _pre_eou.reset(tok)
        fut = asyncio.ensure_future(go())
        fut.add_done_callback(lambda t: t.cancelled() or t.exception())  # mark retrieved
        self._prefetch[m.alias_id] = fut
        self._prefetch_ever.add(m.alias_id)

    @property
    def prefetched(self) -> set[str]:
        return set(self._prefetch) | self._prefetch_ever

    def drop_prefetch(self) -> None:
        for t in self._prefetch.values():
            if not t.done():
                t.cancel()
        self._prefetch.clear()

    # -- main entry -------------------------------------------------------------------------------
    async def handle(self, utterance: str, source: str = "voice") -> RunResult:
        task = self.new_task(uuid.uuid4().hex[:8], utterance)
        task.source = source
        t0 = time.perf_counter()
        res = RunResult(task.id, utterance, False)
        if self.paused:
            res.message = "paused by kill switch"
            return res
        try:
            await self._route(task, res)
        except asyncio.CancelledError:
            res.message = "cancelled"
            res.ok = False
            raise
        finally:
            res.ms = (time.perf_counter() - t0) * 1000
            res.max_tier, res.denied, res.declined = task.max_tier, task.denied, task.declined
            res.confirmations = task.confirmations
            self._prefetch.clear()
        if res.intent == "ignored":
            self.note(source, utterance, why=res.message)
            return res
        self.note(source, utterance, res)
        if res.route == "live":
            return res                                  # the live session has already shown and sounded its own result
        if source == "handsfree" and not res.route:
            if self.daemon:                             # heard a command shape but could not act: show why, without a sound
                await self._ui(utterance[:60].rstrip("."), res.message[:200], "info")
            return res
        title, detail = self._answer(utterance, res)
        await self._ui(title, detail, "done" if res.ok else "error", "done" if res.ok else "error")
        return res

    @staticmethod
    def _answer(utterance: str, res: RunResult) -> tuple[str, str]:
        if not res.ok:
            why = re.sub(r"^\w+_?\d*: (\w+: )?(\[-?\d+\] )?", "", res.message)
            return "Didn't work: " + utterance[:40], why[:200]
        nice = friendly(res.intent, res.message)
        if nice:
            return nice, ""
        quiet = res.intent in ("open_app", "open_site") or res.message.strip() in ("", "ok")
        return utterance[:60].rstrip("."), "" if quiet else res.message[:300]

    def note(self, source: str, heard: str, res: RunResult | None = None, why: str = "") -> None:
        """One line per thing heard, in ~/.voice-os/activity.log (0600). Speech that was not a command is logged as a word count only."""
        if not self.activity_log:
            return
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {source:<9} " + (
            f"{heard!r} -> {res.route or 'none'} {'ok' if res.ok else 'FAILED'} {res.ms:.0f}ms {res.message[:300]!r}" if res else f"ignored, {len(heard.split())} words ({why})")
        try:
            fd = os.open(self.activity_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    async def _route(self, task: "TaskRun", res: RunResult) -> None:
        u = task.utterance
        # Tier 0
        m = self.tier0.match(u)
        if m:
            res.route, res.intent = "tier0", m.alias_id
            pre = self._prefetch.get(m.alias_id)
            dag = None
            if pre is not None and m.read_only:
                try:
                    dag = await pre
                    self.metrics["prefetch_used"] += 1
                except (Exception, asyncio.CancelledError):  # a blocked or failed prefetch just falls back to a normal run
                    dag = None
            if dag is None:
                dag = await self._run_steps(task, m.steps, m.slots)
            self._finish(res, dag)
            return
        world = await self.world(tree=True) if self.daemon else None
        failure = ""
        # Speech picked up by the open microphone never leaves this Mac: no live tier, no cloud planner.
        hands_free = task.source == "handsfree"
        if hands_free and (target := click_target(u)):
            el = find_control(target, (world or {}).get("tree") or [])
            if el is None:                              # "press on regardless", "tap water": nothing on screen has that name
                res.intent, res.message = "ignored", "no control with that name"
                return
            res.route, res.intent = "tier0", "click"
            app = ((world or {}).get("frontmost") or {}).get("name")
            self._finish(res, await self._run_steps(task, [Step(id="c0", driver="ax", op="press", app=app, mutating=True, tier_hint=1,
                                                                args={"element": el["id"], "label": str(el.get("label") or "")})]))
            return
        live_ok = not hands_free and self.live is not None and self.live.available()
        # Needs the screen: straight to the visual tier (when it is reachable)
        if live_ok and VISUAL_INTENT.search(u):
            if await self._live_route(task, res):
                return
            live_ok = False                             # a line that never answers takes 10 s to say so: once a request
        # Tier 1
        if self.tier1:
            r1 = await self.tier1.route(u, world)
            if r1.source == "bypass":
                fz = self.tier0.match(u)  # battery guard: Tier-0 rules, then cloud
                if fz:
                    res.route = "tier0-bypass"
                    self._finish(res, await self._run_steps(task, fz.steps, fz.slots))
                    return
            elif not r1.escalate and (not hands_free or supports_intent(u, r1.intent, self.tier0, self.cfg.aliases.get("intent_words"))):
                steps = self.tier1.to_steps(r1, self.tier0)
                if steps:
                    self._name_controls(steps, world)
                    res.route, res.intent = "tier1", r1.intent
                    dag = await self._run_steps(task, steps)
                    self._finish(res, dag)
                    if dag.ok:
                        self._learn(f"t1:{r1.intent}", u, dag, task, r1.slots, 1)
                    return
        # Visual tier: whatever the local spine could not resolve with confidence
        if live_ok:
            if await self._live_route(task, res):
                return
        if hands_free:
            opened = re.match(r"(?:open|launch)\s+(.+?)[.?!]*$", u.strip(), re.I)
            res.message = f"{opened[1]} isn't an installed app or a site I know." if opened else "I don't know that one."
            return
        # Cloud planner (legacy text Tier 2)
        if self.tier2 and self.tier2.available():
            try:
                r2 = await self.tier2.plan(u, world)
            except Offline as e:
                r2 = None
                failure = str(e)
            if r2 and r2.plan:
                res.route = "tier2"
                self._name_controls(r2.plan.steps, world)
                dag = await self._run_steps(task, r2.plan.steps)
                self._finish(res, dag)
                if dag.ok:
                    key = r2.plan.intent or "t2:" + "_".join(normalize(u)[:3])
                    self._learn(key, u, dag, task, infer_slots(u, r2.plan.steps), 2)
                    return
                failure = dag.error
            elif r2:
                failure = r2.error
        else:
            failure = "no local route matched and cloud tiers are unavailable (offline or no API key)"
        # Tier 3
        if self.tier3 and failure and not (task.denied or task.declined):
            seen: dict[str, Any] = {}

            async def look() -> dict[str, Any]:
                seen.update(await self.world(True))
                return seen
            esc = await self.tier3.handle(task.id, u, failure, look)
            if esc.kind == "replan" and esc.result and esc.result.plan:
                res.route = "tier3"
                self._name_controls(esc.result.plan.steps, seen)
                dag = await self._run_steps(task, esc.result.plan.steps)
                self._finish(res, dag)
                return
            if esc.kind == "ask_user":
                await self._ui("Need a detail", esc.question, "error", "error")
                res.message = esc.question
        if not res.message:
            res.message = failure or "no route"
        res.ok = False

    @staticmethod
    def _name_controls(steps: list[Step], world: dict[str, Any] | None) -> None:
        """The gate judges a control by its name, and the daemon checks it is still there. The name is the one on the screen the
        plan was made from, never the one a model gives it; pressing something nameless, or not on that screen, is asked about."""
        names = {
            el["id"]: str(el.get("label") or "").strip()
            for el in (world or {}).get("tree") or []
            if isinstance(el.get("id"), str)
        }
        for s in steps:
            if s.driver != "ax":
                continue
            # Never let a model-supplied label or window title reach the gate or daemon.
            s.args.pop("label", None)
            s.args.pop("window_title", None)
            s.label = ""
            el = s.args.get("element")
            if isinstance(el, str) and el in names:
                s.args["window_title"] = str(((world or {}).get("window") or {}).get("title") or "")
                if names[el]:
                    s.args["label"] = names[el]
                elif s.op == "press":                       # nameless on the screen: nothing says what it does
                    s.tier_hint = 2
            elif s.op == "press":
                s.tier_hint = 2

    async def _live_route(self, task: "TaskRun", res: RunResult) -> bool:
        """Escalate one transcript to gemini-4-live with a fresh screen frame. True when the live tier produced the answer."""
        try:
            r = await self.live.text_turn(task.utterance)
        except Exception as e:  # noqa: BLE001  connection/key problems fall through to the next route
            await self._ui("Live unavailable", f"{type(e).__name__}: {e}"[:100], "error", "error")
            return False
        res.route = "live"
        res.ok = r.ok
        res.message = r.message or ("done" if r.ok else "live turn failed")
        task.denied, task.declined = r.denied, r.declined
        task.confirmations += r.confirmations
        task.max_tier = max(task.max_tier, r.max_tier)
        return True

    def _finish(self, res: RunResult, dag: DAGResult) -> None:
        res.ok = dag.ok
        res.message = dag.error or ""
        res.outcomes = [{"step": o.step.id, "driver": o.step.driver, "op": o.step.op, "ok": o.ok, "error": o.error,
                         "output": (str(o.result.get("output", ""))[:300] if isinstance(o.result, dict) else ""), "ms": round(o.ms, 1)}
                        for o in dag.outcomes]
        if dag.ok and not res.message and dag.outcomes:
            last = dag.outcomes[-1].result
            if isinstance(last, dict):
                res.message = str(last.get("output", ""))[:200]

    # -- learning: log traces, compile after enough agreement --------------------------------------
    def _learn(self, intent_key: str, utterance: str, dag: DAGResult, task: "TaskRun", slots: dict[str, str], source_tier: int) -> None:
        if not self.traces or not self.compiler:
            return
        steps = []
        for o in dag.outcomes:
            d = task.decisions.get(o.step.id)
            out = o.result.get("output") if isinstance(o.result, dict) else None
            steps.append(TraceStep(o.step.driver, o.step.op, dict(o.step.args), [str(c) for c in o.step.cmd] if o.step.cmd else None,
                                   d.tier if d else 0, out, bool(d and d.taint_source), {"paused": False}, {}))
        self.traces.log(Trace(intent_key, utterance, steps, slots, True, source_tier))
        n = self.traces.count(intent_key)
        if n >= 3 and (n == 3 or n % 5 == 0):
            try:
                dag_c = self.compiler.compile(intent_key)
                if not dag_c.needs_resolution:
                    self.tier0.add_compiled(dag_c.intent_key, dag_c.trigger_template, dag_c.steps, dag_c.read_only)
                    self.metrics["compiled"] += 1
            except CompileRefused:
                pass

    # -- concurrency + kill ---------------------------------------------------------------------
    def submit(self, utterance: str, source: str = "voice") -> str:
        """Queue a spoken task; several run concurrently in isolated background workers."""
        tid = uuid.uuid4().hex[:8]

        async def guarded() -> RunResult:
            async with self.sem:
                return await self.handle(utterance, source)
        t = asyncio.ensure_future(guarded())
        self.tasks[tid] = t
        for old in [k for k, v in self.tasks.items() if v.done()][:-KEEP_RESULTS]:
            del self.tasks[old]
        return tid

    def cancel_running(self) -> bool:
        """Spoken "stop": drop what is running. Unlike the kill switch it does not pause anything."""
        live = [t for t in self.tasks.values() if not t.done()]
        for t in live:
            t.cancel()
        return bool(live)

    def on_user_takeover(self, _params: dict[str, Any]) -> None:
        """A hand on the real mouse: drop the rest of the plan. Not paused, so the next sentence redirects."""
        self.cancel_running()
        if self.live is not None:
            self.live.on_user_takeover()

    async def wait(self, tid: str) -> RunResult:
        return await self.tasks[tid]

    async def wait_all(self) -> list[RunResult]:
        return list(await asyncio.gather(*self.tasks.values(), return_exceptions=False))

    async def abort(self, reason: str = "kill switch") -> None:
        """Host-side emergency stop: no LLM involved. Cancel tasks, kill children, pause."""
        self._stop_now()
        await self._finish_abort(reason)

    def _stop_now(self) -> None:
        self.paused = True
        if self.live is not None:
            self.live.halt()            # before anything yields: a declined question must not let the next queued call start
        self.confirmer.cancel()
        self.drop_prefetch()
        self.cancel_running()

    async def _finish_abort(self, reason: str) -> None:
        await self.drivers.cli.kill_all()
        await self.drivers.cdp.close()
        if self.live is not None:
            await self.live.abort(reason)

    def on_aborted(self, params: dict[str, Any]) -> None:
        # A queued command can run before a newly scheduled cleanup coroutine.
        self._stop_now()
        self._spawn(self._finish_abort(params.get("reason", "daemon")))

    async def resume(self) -> None:
        self.paused = False
        self.tasks = {k: v for k, v in self.tasks.items() if not v.done()}
        if self.daemon:
            await self.daemon.call("system.resume")


@dataclass
class TaskRun:
    id: str
    utterance: str
    ctx: TaskContext = field(init=False)
    decisions: dict[str, Decision] = field(default_factory=dict)
    step_tainted: dict[str, bool] = field(default_factory=dict)
    max_tier: int = 0
    denied: bool = False
    declined: bool = False
    confirmations: int = 0
    source: str = "voice"
    dropped: Callable[[], bool] | None = None      # true once the user has talked over the call being run
    should_stop: Callable[[], bool] | None = None  # true once a long call (run_desktop_task) must stop: takeover, pause, end

    def __post_init__(self) -> None:
        self.ctx = TaskContext(self.id, self.utterance)


def _ref_ids(step: Step) -> set[str]:
    from .plan import refs_in
    return refs_in(step.args) | refs_in(step.cmd)


# --------------------------------------------------------------------------------------------------
def build(cfg: Config, daemon: DaemonClient | None, confirm_decider: Callable[[str], Awaitable[bool]] | None = None,
          use_llama: bool = True, traces_path: str = "~/.voice-os/trajectories.db", snapshot_dir: str | None = None,
          supervised: bool = False) -> Orchestrator:
    tier0 = Tier0(cfg.aliases)
    drivers = Drivers(CLIDriver(deny_paths=cfg.denied_paths), CDPDriver(), LSPDriver(), daemon)
    gate = PolicyGate(cfg)
    snaps = SnapshotManager(snapshot_dir or cfg.snapshot_dir, int(cfg.safety.get("snapshot_max_bytes", 512 * 1024 * 1024)))
    use_llama = use_llama and bool(cfg.models.get("tier1", {}).get("enable_local_llm", True))
    t1 = Tier1Router(cfg.models, tier0, cfg.tau, allowed_apps=cfg.allowed_apps) if use_llama else None
    t2 = Tier2Client(cfg.models, offline=cfg.offline_only or not cfg.flags.get("enable_cloud_tier2", True))
    confirmer = Confirmer(daemon, cfg.safety.get("confirm_phrases", ["confirm"]), decider=confirm_decider)
    return Orchestrator(cfg, daemon, drivers, gate, snaps, tier0, t1, t2, Tier3(t2), TraceStore(traces_path), confirmer,
                        supervised=supervised)


def build_live(orch: Orchestrator, cfg: Config, connector: Any = None, **manager_kw: Any) -> Any:
    """Attach the gemini-4-live tier. Nothing connects until the session toggle or a typed request that needs the screen."""
    from .brain.phonetic import dock_apps, installed_apps
    from .live.gemini_live_client import GeminiLiveClient, LiveSettings
    from .live.session_manager import LiveSessionManager
    from .live.computer_use_worker import ComputerUseSettings, ComputerUseWorker
    from .live.tools import LiveToolRouter
    settings = LiveSettings.from_config(cfg.models)
    client = GeminiLiveClient(settings, connector=connector, offline=cfg.offline_only)
    apps = installed_apps()
    router = LiveToolRouter(orch, apps=apps, phonetic=orch.tier0.phonetic)
    cu = ComputerUseSettings.from_config(cfg.models)
    if cu.enabled and not cfg.offline_only:
        router.computer_use = ComputerUseWorker(cu, orch, orch.daemon, router)
    # the recogniser takes a limited word list: Dock & core UI terms first, then user-installed, then sites & system apps
    core_terms = ["Claude Code", "thread", "threads", "sidebar", "tab", "tabs"]
    user_apps = installed_apps(("/Applications", os.path.expanduser("~/Applications")))
    vocab = list(dict.fromkeys([*core_terms, *dock_apps(), *cfg.allowed_apps, *user_apps, *(s.title() for s in orch.tier0.sites), *apps]))
    mgr = LiveSessionManager(settings, client, orch, orch.daemon, router, cwd=orch.project_dir, apps=vocab, **manager_kw)
    orch.live = mgr
    return mgr


def daemon_starting() -> bool:
    """Whether a daemon of this user is running, whatever its socket says. Only a clear no counts as no."""
    try:
        return subprocess.run(["pgrep", "-x", "-U", str(os.getuid()), "voiceos-daemon"], capture_output=True, timeout=2).returncode != 1
    except (OSError, subprocess.SubprocessError):
        return True


async def connect_daemon(cfg: Config, wait: bool = True) -> DaemonClient:
    """`wait=False`: with nobody at the socket and no daemon starting up, give up at once instead of after 5 s."""
    d = DaemonClient(cfg.socket_path)
    try:
        await d.connect(**({} if wait else {"retries": 1, "delay": 0}))
    except ConnectionError:
        if wait or not daemon_starting():
            raise
        await d.connect()
    await d.call("system.register_orchestrator", pid=os.getpid())
    return d


async def _obey_kill_switch(orch: Orchestrator) -> None:
    def on_resumed(_p: dict[str, Any]) -> None:
        orch.paused = False
    if orch.daemon:
        orch.daemon.on("system.aborted", orch.on_aborted)
        orch.daemon.on("system.resumed", on_resumed)
        await orch.daemon.subscribe(["system.aborted", "system.resumed"])


async def _typed(orch: Orchestrator, text: str) -> RunResult:
    """One typed command, as a task the kill switch can cancel: also while its plan is still being made."""
    await _obey_kill_switch(orch)
    return await _run_typed(orch, text)


async def _run_typed(orch: Orchestrator, text: str) -> RunResult:
    tid = orch.submit(text, "text")
    task = orch.tasks[tid]
    try:
        return await task
    except asyncio.CancelledError:
        if not task.cancelled():                    # this program is being stopped, not the command
            raise
        return RunResult(tid, text, False, message="stopped")


async def _text_loop(orch: Orchestrator) -> None:
    loop = asyncio.get_running_loop()
    await _obey_kill_switch(orch)
    print("voice-os text mode. Type a command, 'quit' to exit.")
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line or line.strip() in ("quit", "exit"):
            return
        if orch.confirmer.offer_transcript(line):
            continue
        if orch.paused and means_resume(line):
            await orch.resume()
            continue
        r = await _run_typed(orch, line.strip())
        print(json.dumps({"ok": r.ok, "route": r.route, "ms": round(r.ms, 1), "message": r.message}))
        if orch.paused:
            print("Stopped by the kill switch. Type 'resume' to go on.")


async def run_voice(orch: Orchestrator, cfg: Config) -> None:
    from .asr.eou_detector import EOUDetector, SemanticScorer, SileroVAD
    from .asr.streaming_asr import KeytermBuilder, make_asr
    assert orch.daemon
    d = orch.daemon
    snap = await d.snapshot(include_tree=True)
    keyterms = KeytermBuilder.build(snap, os.listdir(orch.project_dir) if os.path.isdir(orch.project_dir) else [],
                                    KeytermBuilder.git_branch(orch.project_dir))
    asr = make_asr(cfg.models, cfg.speech_stays_here, keyterms)
    await asr.start()
    eou_cfg = cfg.models["eou"]
    known = {" ".join(normalize(p)) for p, _ in orch.tier0.phrases}
    eou = EOUDetector(SileroVAD(cfg.model_path("vad"), cfg.models["vad"]["threshold"]), eou_cfg["silence_ms_min"],
                      eou_cfg["silence_ms_max"], SemanticScorer() if os.environ.get("VOICEOS_EOU_LLM") == "1" else None, known)
    frames: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
    d.on("audio.frame", lambda p: frames.put_nowait(base64.b64decode(p["pcm_b64"])) if not frames.full() else None)
    d.on("confirm.return", orch.confirmer.on_return)
    d.on("system.aborted", orch.on_aborted)
    d.on("user.takeover", orch.on_user_takeover)
    d.on("world.changed", lambda p: (orch.on_world_changed(p), orch._spawn(d.snapshot(include_tree=True)))[0])
    await d.subscribe(["audio.frame", "confirm.return", "system.aborted", "user.takeover", "world.changed"])
    orch.drivers.lsp.warm(orch.project_dir)
    await d.call("audio.start")
    await d.hud("voice-os listening", "", "info", 1.5)
    print("listening. Ctrl-C to quit.", flush=True)
    while d.connected:
        try:
            frame = await asyncio.wait_for(frames.get(), 5)
        except asyncio.TimeoutError:
            continue
        for ev in await asr.feed(frame):
            eou.set_text(ev.text)
            orch.on_interim(ev.text, ev.stability)
        for e in await eou.push(frame):
            if e.kind == "eou":
                text = await asr.finalize()
                eou.reset()
                if not text:
                    continue
                if orch.confirmer.offer_transcript(text):
                    continue
                if orch.paused and "resume" in text:
                    await orch.resume()
                    continue
                orch.submit(text)
    print(DAEMON_GONE, file=sys.stderr, flush=True)


DAEMON_GONE = "macos-daemon went away: stopping. Start both again with scripts/run.sh."


async def _until_quit(d: DaemonClient, quit_event: asyncio.Event) -> None:
    """Until asked to quit, or until there is no daemon left to be useful with: never a process nobody can reach."""
    waits = [asyncio.ensure_future(quit_event.wait()), asyncio.ensure_future(d.lost.wait())]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            w.cancel()
    if d.lost.is_set() and not quit_event.is_set():
        print(DAEMON_GONE, file=sys.stderr, flush=True)


def voice_mode(cfg: Config, local_only: bool, live_available: bool) -> str:
    """"skydive", "local" or "unavailable". A missing key never turns into an always-open microphone nobody asked for."""
    if local_only or cfg.offline_only or not cfg.flags.get("enable_live_tier", True):
        return "local"
    return "skydive" if live_available else "unavailable"


def hotkey_text(cfg: Config) -> str:
    sp = cfg.models.get("speech", {})
    toggle = str(sp.get("toggle", "both"))
    tap = f"double-tap {str(sp.get('toggle_key', 'right_option')).replace('_', ' ').title()}"
    return {"double_tap": tap, "chord": "⌃⌥Space", "off": "--autostart only"}.get(toggle, f"{tap} (or ⌃⌥Space)")


async def _configure_toggle(d: DaemonClient, sp: dict[str, Any]) -> None:
    await d.call("speech.configure", toggle=str(sp.get("toggle", "both")), toggle_key=str(sp.get("toggle_key", "right_option")),
                 hold_to_talk=bool(sp.get("hold_to_talk", False)))


async def run_skydive(orch: Orchestrator, cfg: Config, autostart: bool = False) -> None:
    """The one voice experience. Idle, no microphone is open: only the toggle is watched. In a conversation, gemini-4-live owns
    the echo-cancelled microphone and the speaker. The on-device recogniser is loaded with its microphone shut, for one job:
    hearing the answer to a question on screen, which the daemon plays to it and not to the model."""
    assert orch.daemon and orch.live is not None
    d = orch.daemon
    sp = cfg.models.get("speech", {})

    def on_transcript(p: dict[str, Any]) -> None:
        orch.confirmer.offer_transcript(str(p.get("text", "")).strip())     # an answer to a question, or nothing at all

    def on_resumed(_p: dict[str, Any]) -> None:
        orch.paused = False

    quit_event = asyncio.Event()

    def on_quit(_p: dict[str, Any]) -> None:
        quit_event.set()

    handlers = {"session.toggle": orch.live.on_toggle, "session.reply_mode": orch.live.on_reply_mode,
                "live_audio.mic_chunk": orch.live.on_mic_chunk,
                "user.takeover": orch.on_user_takeover, "confirm.return": orch.confirmer.on_return,
                "system.aborted": orch.on_aborted, "system.resumed": on_resumed, "system.quit": on_quit,
                "world.changed": orch.on_world_changed, "speech.transcript": on_transcript}
    for topic, handler in handlers.items():
        d.on(topic, handler)
    try:
        st = await d.call("system.status", timeout=5.0)
        if "voice_replies" in st:
            orch.live.set_voice_replies(bool(st["voice_replies"]))
    except Exception:  # noqa: BLE001
        pass
    await _configure_toggle(d, sp)
    try:                                        # before the toggle is claimed, so a first question already has its ears
        await d.call("speech.start", model=str(sp.get("model_version", "v3")), offline=cfg.offline_only, mic=False, timeout=180)
    except Exception as e:  # noqa: BLE001
        orch.live.model_hears_answers = True
        print(f"on-device recogniser unavailable ({e}): answer a question by saying 'confirm' in the conversation, or press Return.",
              flush=True)
    await d.subscribe([*handlers, "speech.error"])      # the daemon only claims the toggle chord once someone subscribes to it
    how = hotkey_text(cfg)
    await d.hud("Skydive ready", how, "info", 3.0, "LOCAL")
    print(f"Skydive ready: {how} to start and stop; double-tap Escape or ⌃⌥⌘K stops everything. Ctrl-C to quit.", flush=True)
    if autostart:
        await orch.live.start_session()
    await _until_quit(d, quit_event)


async def run_local_voice(orch: Orchestrator, cfg: Config) -> None:
    """`--local-only`: macos-daemon runs FluidAudio (Parakeet TDT + Silero VAD on the Neural Engine) and emits
    `speech.transcript`; only sentences shaped like commands are acted on, by Tier 0/1. No model hears anything."""
    assert orch.daemon
    d = orch.daemon

    def on_transcript(p: dict[str, Any]) -> None:
        text = str(p.get("text", "")).strip()
        if not text:
            return
        if orch.confirmer.offer_transcript(text):   # a spoken "confirm" answers a pending request, whatever it sounds like
            return
        plain = " ".join(normalize(text))
        if orch.paused:
            if means_resume(text):
                orch._spawn(orch.resume())
            return
        if plain in ("stop", "stop it", "cancel", "cancel that", "stop that", "never mind"):
            if orch.cancel_running():
                orch.note("handsfree", text, why="stopped the running task")
            return
        if not is_command(text, orch.tier0, cfg.allowed_apps):
            orch.note("handsfree", text, why="not a command")
            return                                  # conversation, TV, dictation: no sound, no HUD, no model, no network
        orch.submit(text, "handsfree")

    def on_resumed(_p: dict[str, Any]) -> None:
        orch.paused = False

    d.on("speech.transcript", on_transcript)
    d.on("confirm.return", orch.confirmer.on_return)
    d.on("system.aborted", orch.on_aborted)
    d.on("system.resumed", on_resumed)
    d.on("world.changed", orch.on_world_changed)
    d.on("user.takeover", orch.on_user_takeover)
    await d.subscribe(["system.resumed", "speech.transcript", "speech.error", "confirm.return", "system.aborted", "world.changed",
                       "user.takeover"])
    sp = cfg.models.get("speech", {})
    await _configure_toggle(d, sp)
    orch.drivers.lsp.warm(orch.project_dir)
    await d.call("speech.start", model=str(sp.get("model_version", "v3")), offline=cfg.offline_only, mic=True, timeout=180)
    await d.call("speech.set_vocabulary", terms=[w for ph, _ in orch.tier0.phrases for w in ph.split()])
    await d.hud("voice-os listening", "on this Mac only", "info", 2.0, "LOCAL")
    print(f"listening (local only, {sp.get('model_version', 'v3')} on Neural Engine). Ctrl-C to quit.", flush=True)
    await _until_quit(d, asyncio.Event())


CHECK_DIR = os.path.expanduser("~/.voice-os/workspace")


async def run_check(cfg: Config) -> int:
    """Health check used by `scripts/run.sh --check`. The conversation's microphone is opened for a moment and closed again;
    nothing is recorded, sent anywhere or connected to Gemini."""
    from .live.gemini_live_client import GeminiLiveClient, LiveSettings
    rows: list[tuple[str, bool, str]] = []

    def row(name: str, ok: bool, detail: str = "") -> None:
        rows.append((name, ok, detail))
        print(f"  {'ok  ' if ok else 'FAIL'} {name}" + (f"  {detail}" if detail else ""), flush=True)

    local = os.environ.get("VOICEOS_LOCAL_ONLY") == "1"
    client = GeminiLiveClient(LiveSettings.from_config(cfg.models), offline=cfg.offline_only or local)
    mode = voice_mode(cfg, local, client.available())
    d = await connect_daemon(cfg)
    st = await d.call("system.status")
    row("daemon", True, f"rss={st['rss_mb']:.0f} MB ax={st['ax_trusted']} kill_switch={st['kill_switch_installed']} "
        f"toggle_hotkey_installed={st['ptt_installed']}")
    sp = cfg.models.get("speech", {})
    t0 = time.perf_counter()
    started = await d.call("speech.start", model=str(sp.get("model_version", "v3")), offline=cfg.offline_only, mic=False, timeout=180)
    row("speech models", started["status"]["loaded"], f"{sp.get('model_version', 'v3')} on {started['status']['encoder_compute']}, "
        f"{started['status']['vocab_terms']} vocab terms, loaded in {time.perf_counter() - t0:.1f}s")
    say, name = ("open Chrome", "local ASR") if mode == "local" else ("confirm", "spoken confirm")
    os.makedirs(CHECK_DIR, exist_ok=True)
    wav = os.path.join(CHECK_DIR, f"check-{os.getpid()}.wav")
    try:
        subprocess.run(["say", "-v", "Samantha", "--file-format=WAVE", "--data-format=LEI16@22050", "-o", wav, say],
                       check=True, capture_output=True, timeout=20)
        r = await d.call("speech.transcribe_file", path=wav, timeout=60)
        row(name, say.split()[-1].lower() in r["text"].lower(), f"{r['text']!r} in {r['asr_ms']:.0f} ms ({r['rtfx']:.0f}x real time)")
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        row(name, False, str(e)[:80])
    finally:
        try:
            os.unlink(wav)
        except OSError:
            pass
    if mode != "local":
        try:
            opened = await d.call("live_audio.start", timeout=20)
            await d.call("live_audio.stop")
            closed = not (await d.call("system.status")).get("live_audio")
            row("live audio", closed, f"echo cancellation {'on' if opened.get('aec') else 'OFF'}; microphone opened and closed again")
        except Exception as e:  # noqa: BLE001
            row("live audio", False, str(e)[:120])
            try:
                await d.call("live_audio.stop")
            except Exception:  # noqa: BLE001
                pass
    t0r = Tier0(cfg.aliases)
    m = t0r.match("open crumb")
    row("phonetic tier-0", bool(m and m.slots.get("app") == "Google Chrome"), f"'open crumb' -> {m.slots if m else None}")
    if st["screen_recording"] and not st.get("display_awake", True):
        row("screen frame", True, "skipped: the display is asleep")
    elif st["screen_recording"]:
        fr = await d.call("screen.capture_frame", max_width=1280, quality=70, shows_cursor=True, timeout=15)
        row("screen frame", fr["width"] <= 1280 and "jpeg_b64" in fr, f"{fr['width']}x{fr['height']} {fr.get('bytes', 0) // 1024} KB "
            f"in {fr['total_ms']:.0f} ms with the pointer, display {fr['display']['width']:.0f}x{fr['display']['height']:.0f} pt")
    else:
        row("screen frame", mode == "local", "Screen Recording not granted to voiceos-daemon")
    if mode == "local":
        try:
            import httpx
            ok = httpx.get("http://127.0.0.1:8089/health", timeout=1.0).status_code == 200
            row("tier-1 llama-server", ok, "127.0.0.1:8089" if ok else "not running (enable_local_llm: false skips it)")
        except Exception:  # noqa: BLE001
            row("tier-1 llama-server", not cfg.models.get("tier1", {}).get("enable_local_llm", True), "not running")
    row("live tier", mode != "unavailable",
        {"skydive": f"{client.s.model}: GEMINI_LIVE_API_KEY found (connects when you start a conversation)",
         "local": "off (local only)", "unavailable": "no GEMINI_LIVE_API_KEY"}[mode])
    await d.call("speech.stop")
    await d.close()
    if mode != "local":
        print(f"  Start and stop Skydive: {hotkey_text(cfg)}. Stop everything: double-tap Escape or ⌃⌥⌘K.", flush=True)
    return 0 if all(ok for _, ok, _ in rows) else 1


async def amain(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.cmd == "check":
        return await run_check(cfg)
    if args.cmd == "status":
        d = await connect_daemon(cfg)
        print(json.dumps(await d.call("system.status"), indent=2))
        await d.close()
        return 0
    daemon = None
    try:
        daemon = await connect_daemon(cfg, wait=args.cmd != "say")
    except (ConnectionError, FileNotFoundError):
        print("warning: macos-daemon not reachable; JXA/AX/HUD/earcons are unavailable", file=sys.stderr)

    async def stdin_confirm(diff: str) -> bool:
        print("\nCONFIRM REQUIRED:\n" + diff + "\nType 'confirm' + Return to proceed: ", end="", flush=True)
        line = await asyncio.get_running_loop().run_in_executor(None, sys.stdin.readline)
        return line.strip().lower() == "confirm"

    # `run` and `say` are a person at this Mac: the one place a session counts as watched (see PolicyGate).
    local = os.environ.get("VOICEOS_LOCAL_ONLY") == "1"
    spoken = bool(daemon) and args.cmd == "run" and not args.text
    orch = build(cfg, daemon, confirm_decider=None if spoken else stdin_confirm, supervised=True,
                 use_llama=not (spoken and voice_mode(cfg, local, True) == "skydive"))     # Gemini does that work
    # Loading google-genai takes 0.2 s, and `_route` never gets as far as Gemini with a command Tier 0 knows.
    known = args.cmd == "say" and orch.tier0.match(" ".join(args.text_words)) is not None
    if not local and not known and cfg.flags.get("enable_live_tier", True):
        build_live(orch, cfg)
    orch.activity_log = expand("~/.voice-os/activity.log")
    try:
        if args.cmd == "say":
            r = await _typed(orch, " ".join(args.text_words))
            print(json.dumps({"ok": r.ok, "route": r.route, "ms": round(r.ms, 1), "message": r.message, "outcomes": r.outcomes}, indent=2))
            return 0 if r.ok else 1
        if args.cmd == "run":
            if args.text or not daemon:
                await _text_loop(orch)
                return 0
            mode = voice_mode(cfg, local, orch.live is not None and orch.live.available())
            if mode == "unavailable" or (args.autostart and mode != "skydive"):
                print("Skydive needs GEMINI_LIVE_API_KEY (try: key run GEMINI_LIVE_API_KEY -- uv run voice-os run). "
                      "For on-device commands only: scripts/run.sh --local-only", file=sys.stderr)
                return 1
            if mode == "skydive":
                await run_skydive(orch, cfg, autostart=args.autostart)
            elif cfg.models.get("speech", {}).get("engine", "fluidaudio") == "sherpa":
                await run_voice(orch, cfg)
            else:
                await run_local_voice(orch, cfg)
    finally:
        if orch.live is not None:
            await orch.live.close("shutdown")
        # close every subprocess transport while the loop is still alive (avoids 'Event loop is closed' noise on Ctrl-C)
        orch.drop_prefetch()
        for closer in (orch.drivers.cli.kill_all, orch.drivers.cdp.close, orch.drivers.lsp.close):
            try:
                await asyncio.shield(closer())
            except BaseException:  # noqa: BLE001 - shutting down; never mask the original exit
                pass
        if daemon:
            await daemon.close()
        await asyncio.sleep(0.05)
    return 0


def cli() -> None:
    p = argparse.ArgumentParser(prog="voice-os")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="start the voice loop")
    r.add_argument("--text", action="store_true", help="type commands instead of speaking")
    r.add_argument("--autostart", action="store_true", help="start a Skydive conversation at once")
    s = sub.add_parser("say", help="run one text utterance through the full pipeline")
    s.add_argument("text_words", nargs="+")
    sub.add_parser("status", help="daemon status")
    sub.add_parser("check", help="health check: daemon, on-device ASR, live audio, screen capture, tiers")
    args = p.parse_args()
    try:
        sys.exit(asyncio.run(amain(args)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    cli()
