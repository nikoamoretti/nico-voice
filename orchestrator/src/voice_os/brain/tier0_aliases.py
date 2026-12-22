"""Tier 0: trie + fuzzy matcher over aliases.yaml and compiled DAGs, plus a tiny DAG executor.

No model is involved. Lookup is a few dict hops; the executor adds well under 5 ms of overhead around
the steps themselves.
"""
from __future__ import annotations

import asyncio
import difflib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..plan import Step, resolve_refs, step_from_alias
from .phonetic import OPEN_VERBS, PhoneticAppIndex, installed_apps

FILLER = {"please", "can", "you", "could", "would", "hey", "kindly", "now", "me", "just", "um", "uh", "okay", "ok",
          "voice", "computer", "the", "a", "to"}


SITE_VERBS = {"open", "go", "visit", "launch", "show", "pull"}


def normalize(text: str) -> list[str]:
    t = text.lower().replace("’", "'")
    t = re.sub(r"[^a-z0-9'{} ]+", " ", t)
    t = t.replace("'", "")
    toks = [x for x in t.split() if x]
    trimmed = [x for x in toks if x not in FILLER]
    return trimmed or toks


@dataclass
class _Node:
    kids: dict[str, "_Node"] = field(default_factory=dict)
    alias: str | None = None


@dataclass
class AliasMatch:
    alias_id: str
    steps: list[Step]
    score: float
    exact: bool
    read_only: bool
    slots: dict[str, str] = field(default_factory=dict)
    compiled: bool = False
    phrase: str = ""

    @property
    def max_tier(self) -> int:
        return max((s.tier_hint or 0) for s in self.steps)


class Tier0:
    FUZZY_READ = 0.86
    FUZZY_MUTATING = 0.93

    def __init__(self, aliases_cfg: dict[str, Any], apps: list[str] | None = None):
        self.root = _Node()
        # dynamic: every installed app is reachable by "open <name>", with phonetic recovery of ASR slips
        self.phonetic = PhoneticAppIndex(installed_apps() if apps is None else apps,
                                         aliases_cfg.get("asr_confusions"), aliases_cfg.get("app_synonyms"))
        self.sites: dict[str, str] = {" ".join(normalize(k)): v for k, v in (aliases_cfg.get("sites") or {}).items()}
        self.aliases: dict[str, AliasMatch] = {}
        self.phrases: list[tuple[str, str]] = []  # (normalized phrase, alias id) for fuzzy
        self.templates: list[tuple[re.Pattern[str], list[str], str]] = []
        for a in aliases_cfg.get("aliases", []):
            steps = [step_from_alias(a["id"], i, s) for i, s in enumerate(a["steps"])]
            ro = all((s.tier_hint or 0) == 0 and s.mutating is False for s in steps)
            self.aliases[a["id"]] = AliasMatch(a["id"], steps, 1.0, True, ro)
            for ph in a["phrases"]:
                self._insert(normalize(ph), a["id"])
                self.phrases.append((" ".join(normalize(ph)), a["id"]))

    def _insert(self, toks: list[str], alias_id: str) -> None:
        n = self.root
        for t in toks:
            n = n.kids.setdefault(t, _Node())
        n.alias = alias_id

    def add_compiled(self, alias_id: str, trigger_template: str, steps: list[Step], read_only: bool) -> None:
        """Register a compiled DAG whose trigger may contain {slots}, e.g. 'open {app}'."""
        slots = re.findall(r"\{(\w+)\}", trigger_template)
        pat = re.escape(" ".join(normalize(trigger_template)))
        for s in slots:
            pat = pat.replace(re.escape("{" + s + "}"), f"(?P<{s}>.+)")
        self.templates.append((re.compile(f"^{pat}$"), slots, alias_id))
        self.aliases[alias_id] = AliasMatch(alias_id, steps, 1.0, True, read_only, compiled=True, phrase=trigger_template)

    def match(self, text: str, allow_fuzzy: bool = True) -> AliasMatch | None:
        toks = normalize(text)
        if not toks:
            return None
        n = self.root
        for t in toks:
            n = n.kids.get(t)  # type: ignore[assignment]
            if n is None:
                break
        if n is not None and n.alias:
            return self.aliases[n.alias]
        joined = " ".join(toks)
        for pat, slots, aid in self.templates:
            m = pat.match(joined)
            if m:
                base = self.aliases[aid]
                return AliasMatch(aid, base.steps, 1.0, True, base.read_only, dict(m.groupdict()), True, base.phrase)
        tab = self._match_close_tab(text, toks)
        if tab:
            return tab
        app_hit = self._match_open_app(toks)
        if not (app_hit and app_hit.exact):         # a site named outright beats an app that merely sounds like it
            app_hit = self._match_open_site(text, toks) or app_hit
        if app_hit:
            return app_hit
        if not allow_fuzzy:
            return None
        best: tuple[float, str] = (0.0, "")
        for ph, aid in self.phrases:
            if abs(len(ph) - len(joined)) > 4 or ph[:1] != joined[:1]:
                continue
            r = difflib.SequenceMatcher(None, joined, ph).ratio()
            if r > best[0]:
                best = (r, aid)
        if best[1]:
            base = self.aliases[best[1]]
            need = self.FUZZY_READ if base.read_only else self.FUZZY_MUTATING
            if best[0] >= need and base.max_tier < 2:
                return AliasMatch(base.alias_id, base.steps, best[0], False, base.read_only, {}, base.compiled)
        return None


    def _match_close_tab(self, text: str, toks: list[str]) -> AliasMatch | None:
        """'close the New York Times tab' / 'close nytimes.com' / 'close YouTube' (a known site). 'close the door' is not one."""
        if len(toks) < 2 or toks[0] != "close" or len(toks) > 8:
            return None
        rest = toks[1:]
        if rest[-1] in ("tab", "page", "website", "site"):
            rest = rest[:-1]
        elif " ".join(rest) not in self.sites and not re.search(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}$", text.lower().strip(" .?!")):
            return None
        name = " ".join(rest)
        if not name or rest[0] in ("this", "that", "your", "all", "every"):
            return None
        step = step_from_alias("close_named_tab", 0, {"driver": "app", "op": "close_tab", "args": {"name": name}, "reversibility": 1, "mutating": True})
        return AliasMatch("close_named_tab", [step], 1.0, True, False, {"tab": name}, False, f"close {name} tab")

    def _match_open_site(self, text: str, toks: list[str]) -> AliasMatch | None:
        """'go to github.com' / 'open YouTube': a spoken domain, or a name from the `sites` table. Opens in the default browser."""
        if len(toks) < 2 or toks[0] not in SITE_VERBS:
            return None
        raw = re.sub(r"\s+dot\s+", ".", text.lower()).strip(" .?!")
        dom = re.search(r"\b((?:[a-z0-9-]+\.)+[a-z]{2,})$", raw)
        host = dom[1] if dom else self.sites.get(" ".join(toks[1:]))
        if not host:
            return None
        step = step_from_alias("open_site", 0, {"driver": "app", "op": "open_url", "args": {"url": f"https://{host}"}, "reversibility": 1, "mutating": True})
        return AliasMatch("open_site", [step], 1.0, True, False, {"site": host}, False, f"open {host}")

    def _match_open_app(self, toks: list[str]) -> AliasMatch | None:
        """'open <app>' with the app name resolved exactly or phonetically against what is installed (<5 ms)."""
        if len(toks) < 2 or toks[0] not in OPEN_VERBS:
            return None
        rest = toks[1:]
        if rest and rest[0] in ("to", "up"):
            rest = rest[1:]
        hit = self.phonetic.resolve(" ".join(rest))
        if not hit:
            return None
        # the name comes from the installed-apps inventory, never from raw speech
        step = step_from_alias("open_app", 0, {"driver": "app", "op": "open", "args": {"name": hit.app}, "reversibility": 1, "mutating": True})
        return AliasMatch("open_app", [step], hit.score, hit.how in ("exact", "synonym"), False, {"app": hit.app}, False,
                          f"open {hit.app}")


class MutationBlocked(Exception):
    """Raised when a mutating step is attempted in read-only (pre-EOU speculative) mode."""


@dataclass
class StepOutcome:
    step: Step
    ok: bool
    result: Any = None
    error: str = ""
    ms: float = 0.0


@dataclass
class DAGResult:
    ok: bool
    outcomes: list[StepOutcome]
    overhead_ms: float = 0.0
    error: str = ""


StepRunner = Callable[[Step, dict[str, Any], dict[str, Any]], Awaitable[Any]]
# runner(step, {"args": resolved args, "cmd": resolved argv}, results_so_far) -> result


SETTLE_S = 0.35                         # how long an action has to show the result it promised


class DAGExecutor:
    """Runs a validated step list in dependency order; independent read-only steps run concurrently."""

    def __init__(self, run_step: StepRunner, state_fn: Callable[[], Awaitable[dict[str, Any]]] | None = None,
                 settle: Callable[[], Awaitable[None]] | None = None):
        self.run_step = run_step
        self.state_fn = state_fn
        self.settle = settle  # waits for the OS event that proves the mutation landed (no polling, no screenshot)

    async def run(self, steps: list[Step], allow_mutating: bool = True, slots: dict[str, str] | None = None) -> DAGResult:
        t_start = time.perf_counter()
        results: dict[str, Any] = {}
        outcomes: list[StepOutcome] = []
        run_ms = 0.0
        i = 0
        while i < len(steps):
            batch = [steps[i]]
            if self._parallel_ok(steps[i]):
                j = i + 1
                while j < len(steps) and self._parallel_ok(steps[j]) and not (set(steps[j].deps) & {b.id for b in batch}):
                    batch.append(steps[j]); j += 1
                i = j
            else:
                i += 1
            if not allow_mutating:
                for s in batch:
                    if s.mutating is not False or (s.tier_hint or 0) > 0:
                        raise MutationBlocked(f"{s.id} ({s.driver}.{s.op}) is not read-only")
            t0 = time.perf_counter()
            done = await asyncio.gather(*(self._one(s, results, slots or {}) for s in batch))
            run_ms += (time.perf_counter() - t0) * 1000
            for o in done:
                outcomes.append(o)
                results[o.step.id] = o.result
            bad = next((o for o in done if not o.ok), None)
            if bad:
                return DAGResult(False, outcomes, self._overhead(t_start, run_ms), f"{bad.step.id}: {bad.error}")
        return DAGResult(True, outcomes, self._overhead(t_start, run_ms))

    @staticmethod
    def _overhead(t_start: float, run_ms: float) -> float:
        return (time.perf_counter() - t_start) * 1000 - run_ms

    @staticmethod
    def _parallel_ok(s: Step) -> bool:
        return s.mutating is False and (s.tier_hint or 0) == 0 and not s.deps

    async def _one(self, step: Step, results: dict[str, Any], slots: dict[str, str]) -> StepOutcome:
        t0 = time.perf_counter()
        try:
            if self.state_fn and (step.pre):
                state = await self.state_fn()
                for a in step.pre:
                    a = a.model_copy(update={"value": _fill_slots(a.value, slots)})
                    if not a.check(state):
                        return StepOutcome(step, False, None, f"precondition failed: {a.key} {a.op} {a.value!r}")
            args, _ = resolve_refs(step.args, results)
            cmd, _ = resolve_refs(step.cmd, results)
            resolved = {"args": _fill_slots(args, slots), "cmd": _fill_slots(cmd, slots)}
            res = await self.run_step(step, resolved, results)
            if self.state_fn and step.post:
                wanted = [a.model_copy(update={"value": _fill_slots(a.value, slots)}) for a in step.post]
                deadline = time.perf_counter() + SETTLE_S
                while True:                             # look again after every event: the first one may be about something else
                    state = await self.state_fn()
                    bad = next((a for a in wanted if not a.check(state)), None)
                    left = deadline - time.perf_counter()
                    if bad is None or not self.settle or left <= 0:
                        break
                    try:
                        await asyncio.wait_for(self.settle(), left)
                    except asyncio.TimeoutError:
                        pass
                if bad is not None:
                    return StepOutcome(step, False, res, f"postcondition failed: {bad.key} {bad.op} {bad.value!r}",
                                       (time.perf_counter() - t0) * 1000)
            return StepOutcome(step, True, res, "", (time.perf_counter() - t0) * 1000)
        except MutationBlocked:
            raise
        except Exception as e:  # noqa: BLE001  step failures are reported, not raised
            return StepOutcome(step, False, None, f"{type(e).__name__}: {e}", (time.perf_counter() - t0) * 1000)


def _fill_slots(obj: Any, slots: dict[str, str]) -> Any:
    if not slots:
        return obj
    if isinstance(obj, dict):
        if set(obj) == {"$slot"}:
            return slots.get(obj["$slot"], "")
        return {k: _fill_slots(v, slots) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill_slots(v, slots) for v in obj]
    return obj
