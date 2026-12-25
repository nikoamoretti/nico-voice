"""Trajectory logger (SQLite WAL, 0600) and offline DAG compiler.

Repeated successful Tier-1/Tier-2 solutions to the same intent are compiled into a Tier-0 DAG, so the next
"open notes" costs milliseconds instead of a model call. The compiler is deliberately strict:

  * support: at least 3 successful, structurally identical traces
  * def-use: a parameter may only come from a literal shared by every trace, a slot extracted from the
    utterance, or an earlier step's output, and the same source must explain the value in every trace
  * live assertions: pre/post conditions are kept only where every trace agrees
  * refusal: an under-determined parameter on a Tier-2 step, or untrusted output feeding a Tier-2 step,
    refuses compilation outright (Tier-2 actions are never guessed)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from ..brain.tier0_aliases import normalize
from ..plan import Assertion, Plan, Step

MIN_SUPPORT = 3
MAX_OUTPUT_STORED = 300


class CompileRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class TraceStep:
    driver: str
    op: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    cmd: list[str] | None = None
    tier: int = 0
    output: Any = None
    tainted: bool = False
    pre: dict[str, Any] = field(default_factory=dict)
    post: dict[str, Any] = field(default_factory=dict)


@dataclass
class Trace:
    intent_key: str
    utterance: str
    steps: list[TraceStep]
    slots: dict[str, str] = field(default_factory=dict)
    success: bool = True
    source_tier: int = 2
    ts: float = field(default_factory=time.time)


@dataclass
class CompiledDAG:
    intent_key: str
    trigger_template: str
    steps: list[Step]
    support: int
    read_only: bool
    needs_resolution: bool = False

    def to_json(self) -> str:
        return json.dumps({"intent_key": self.intent_key, "trigger_template": self.trigger_template,
                           "steps": [s.model_dump() for s in self.steps], "support": self.support,
                           "read_only": self.read_only, "needs_resolution": self.needs_resolution})

    @staticmethod
    def from_json(raw: str) -> "CompiledDAG":
        d = json.loads(raw)
        d["steps"] = [Step(**s) for s in d["steps"]]
        return CompiledDAG(**d)


def _redact_output(step: TraceStep) -> Any:
    if step.output is None:
        return None
    text = step.output if isinstance(step.output, str) else json.dumps(step.output, default=str)
    if step.tainted:  # untrusted content is never stored verbatim; a hash still lets def-use edges be detected
        return {"sha256": hashlib.sha256(text.strip().encode()).hexdigest()[:16], "len": len(text)}
    return text[:MAX_OUTPUT_STORED]


class TraceStore:
    def __init__(self, path: str = "~/.voice-os/trajectories.db"):
        self.path = os.path.expanduser(path)
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        old = os.umask(0o077)  # db, -wal and -shm are created 0600 from the start
        try:
            self.db = sqlite3.connect(self.path)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS traces(id INTEGER PRIMARY KEY, ts REAL, intent_key TEXT, utterance TEXT,
                    slots TEXT, steps TEXT, success INTEGER, source_tier INTEGER);
                CREATE INDEX IF NOT EXISTS idx_traces_intent ON traces(intent_key, success);
                CREATE TABLE IF NOT EXISTS compiled(intent_key TEXT PRIMARY KEY, ts REAL, dag TEXT, refused TEXT);
            """)
            self.db.commit()
        finally:
            os.umask(old)
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(self.path + suffix):
                os.chmod(self.path + suffix, 0o600)

    def log(self, t: Trace) -> int:
        steps = []
        for s in t.steps:
            d = asdict(s)
            d["output"] = _redact_output(s)
            steps.append(d)
        cur = self.db.execute(
            "INSERT INTO traces(ts,intent_key,utterance,slots,steps,success,source_tier) VALUES(?,?,?,?,?,?,?)",
            (t.ts, t.intent_key, t.utterance, json.dumps(t.slots), json.dumps(steps), int(t.success), t.source_tier))
        self.db.commit()
        return int(cur.lastrowid or 0)

    def traces_for(self, intent_key: str, success_only: bool = True) -> list[Trace]:
        q = "SELECT ts,intent_key,utterance,slots,steps,success,source_tier FROM traces WHERE intent_key=?"
        if success_only:
            q += " AND success=1"
        out = []
        for ts, ik, utt, slots, steps, ok, st in self.db.execute(q + " ORDER BY id", (intent_key,)):
            out.append(Trace(ik, utt, [TraceStep(**s) for s in json.loads(steps)], json.loads(slots), bool(ok), st, ts))
        return out

    def count(self, intent_key: str) -> int:
        """How many successful traces an intent has, from the index alone: no trace is loaded or parsed."""
        return int(self.db.execute("SELECT COUNT(*) FROM traces WHERE intent_key=? AND success=1", (intent_key,)).fetchone()[0])

    def intents(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT intent_key FROM traces WHERE success=1")]

    def save_compiled(self, dag: CompiledDAG) -> None:
        self.db.execute("INSERT OR REPLACE INTO compiled(intent_key,ts,dag,refused) VALUES(?,?,?,NULL)",
                        (dag.intent_key, time.time(), dag.to_json()))
        self.db.commit()

    def save_refusal(self, intent_key: str, reason: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO compiled(intent_key,ts,dag,refused) VALUES(?,?,NULL,?)",
                        (intent_key, time.time(), reason))
        self.db.commit()

    def load_compiled(self) -> list[CompiledDAG]:
        return [CompiledDAG.from_json(r[0]) for r in self.db.execute("SELECT dag FROM compiled WHERE dag IS NOT NULL")]

    def refusal(self, intent_key: str) -> str | None:
        r = self.db.execute("SELECT refused FROM compiled WHERE intent_key=?", (intent_key,)).fetchone()
        return r[0] if r else None


def _flatten(obj: Any, prefix: str = "", depth: int = 0) -> dict[str, str]:
    """Candidate output paths -> string values, for def-use matching."""
    out: dict[str, str] = {}
    if isinstance(obj, (str, int, float)) and not isinstance(obj, bool):
        out[prefix or "output"] = str(obj).strip()
    elif isinstance(obj, dict) and depth < 2:
        for k, v in obj.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k), depth + 1))
    return out


class TraceCompiler:
    def __init__(self, store: TraceStore, min_support: int = MIN_SUPPORT):
        self.store, self.min_support = store, min_support

    @staticmethod
    def _skeleton(t: Trace) -> tuple:
        return tuple((s.driver, s.op, len(s.cmd) if s.cmd is not None else -1, s.cmd[0] if s.cmd else "",
                      tuple(sorted(s.args))) for s in t.steps)

    def _pick_group(self, traces: list[Trace]) -> list[Trace]:
        groups: dict[tuple, list[Trace]] = {}
        for t in traces:
            if t.success and t.steps:
                groups.setdefault(self._skeleton(t), []).append(t)
        if not groups:
            raise CompileRefused("no successful traces")
        ranked = sorted(groups.values(), key=len, reverse=True)
        if len(ranked[0]) < self.min_support:
            raise CompileRefused(f"insufficient support: best consistent group has {len(ranked[0])} trace(s), need {self.min_support}")
        if len(ranked) > 1 and len(ranked[1]) == len(ranked[0]):
            raise CompileRefused("ambiguous: two equally common step structures")
        return ranked[0]

    @staticmethod
    def _template(group: list[Trace]) -> str:
        templates = set()
        for t in group:
            toks = normalize(t.utterance)
            for name, val in t.slots.items():
                vt = normalize(val)
                for i in range(len(toks) - len(vt) + 1):
                    if toks[i:i + len(vt)] == vt:
                        toks[i:i + len(vt)] = ["{" + name + "}"]
                        break
            templates.add(" ".join(toks))
        if len(templates) != 1:
            raise CompileRefused(f"inconsistent trigger phrasing across traces: {sorted(templates)[:3]}")
        return templates.pop()

    def _bind(self, values: list[Any], group: list[Trace], step_idx: int) -> tuple[Any, bool]:
        """Return (binding, resolved). binding is a literal, {"$slot": n}, {"$ref": "sK.path"} or None."""
        if all(v == values[0] for v in values):
            return values[0], True
        strs = [str(v).strip() for v in values]
        for name in set.intersection(*[set(t.slots) for t in group]) if all(t.slots for t in group) else []:
            if all(strs[i] == group[i].slots[name].strip() or strs[i].lower() == group[i].slots[name].strip().lower()
                   for i in range(len(group))):
                return {"$slot": name}, True
        for k in range(step_idx):
            outs = [t.steps[k].output for t in group]
            if all(isinstance(o, dict) and "sha256" in o for o in outs):
                if all(hashlib.sha256(strs[i].encode()).hexdigest()[:16] == outs[i]["sha256"] for i in range(len(group))):
                    return {"$ref": f"s{k}.output"}, True
            flats = [_flatten(t.steps[k].output) for t in group]
            for path in set.intersection(*[set(f) for f in flats]) if all(flats) else []:
                if all(flats[i][path] == strs[i] and strs[i] != "" for i in range(len(group))):
                    return {"$ref": f"s{k}.{path}"}, True
        return None, False

    def compile(self, intent_key: str) -> CompiledDAG:
        try:
            dag = self._compile(intent_key)
        except CompileRefused as e:
            self.store.save_refusal(intent_key, e.reason)
            raise
        self.store.save_compiled(dag)
        return dag

    def _compile(self, intent_key: str) -> CompiledDAG:
        group = self._pick_group(self.store.traces_for(intent_key))
        template = self._template(group)
        n_steps = len(group[0].steps)
        steps: list[Step] = []
        needs_resolution = False
        for i in range(n_steps):
            ts = [t.steps[i] for t in group]
            tier = max(s.tier for s in ts)
            args: dict[str, Any] = {}
            if ts[0].driver == "ax" and "element" in ts[0].args:
                raise CompileRefused(f"step {i} names a control by its number on one screen; the same number is another control later")
            for key in sorted(ts[0].args):
                b, ok = self._bind([s.args[key] for s in ts], group, i)
                if not ok:
                    if tier >= 2:
                        raise CompileRefused(f"under-determined parameter '{key}' in Tier-2 step {i} ({ts[0].driver}.{ts[0].op}); "
                                             "Tier-2 actions are never guessed")
                    b, needs_resolution = {"$ask": key}, True
                args[key] = b
            cmd = None
            if ts[0].cmd is not None:
                cmd = []
                for j in range(len(ts[0].cmd)):
                    b, ok = self._bind([s.cmd[j] for s in ts], group, i)  # type: ignore[index]
                    if not ok:
                        if tier >= 2:
                            raise CompileRefused(f"under-determined argv[{j}] in Tier-2 step {i} ({ts[0].driver}); Tier-2 actions are never guessed")
                        b, needs_resolution = {"$ask": f"argv{j}"}, True
                    cmd.append(b)
            if tier >= 2:
                for ref in _refs(args) | _refs(cmd):
                    src = int(ref.split(".")[0][1:])
                    if any(t.steps[src].tainted for t in group):
                        raise CompileRefused(f"Tier-2 step {i} would consume untrusted output of step {src}; this must stay a live, confirmed decision")
            steps.append(Step(
                id=f"s{i}", driver=ts[0].driver, op=ts[0].op, args=args, cmd=cmd, deps=sorted({r.split('.')[0] for r in _refs(args) | _refs(cmd)}),
                pre=self._agree([s.pre for s in ts], group), post=self._agree([s.post for s in ts], group),
                tier_hint=tier, mutating=tier > 0, trusted=True))
        Plan(steps=steps, max_steps=max(10, n_steps))  # validates ids, ordering, def-use acyclicity
        return CompiledDAG(intent_key, template, steps, len(group), all(not s.mutating for s in steps), needs_resolution)

    @staticmethod
    def _agree(obs: list[dict[str, Any]], group: list[Trace]) -> list[Assertion]:
        """Keep an assertion only when every trace observed the key with the same value (or the slot value)."""
        out: list[Assertion] = []
        for key in sorted(set.intersection(*[set(o) for o in obs]) if all(obs) else set()):
            vals = [o[key] for o in obs]
            if all(v == vals[0] for v in vals):
                out.append(Assertion(key=key, op="eq", value=vals[0]))
                continue
            for name in set.intersection(*[set(t.slots) for t in group]) if all(t.slots for t in group) else []:
                if all(str(vals[i]).lower() == group[i].slots[name].lower() for i in range(len(group))):
                    out.append(Assertion(key=key, op="eq", value={"$slot": name}))
                    break
        return out


def _refs(obj: Any) -> set[str]:
    found: set[str] = set()
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if "$ref" in o:
                found.add(o["$ref"])
            else:
                stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return found
