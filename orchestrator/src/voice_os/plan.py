"""Shared plan/step model used by Tier-0 DAGs, Tier-1/2 plans and compiled traces."""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Driver = Literal["cli", "jxa", "cdp", "ax", "builtin", "lsp", "hid", "app"]


def dig(obj: Any, path: str) -> Any:
    """Dotted lookup into nested dicts/lists. 'frontmost.name', 'tree.0.label'. Missing -> None."""
    cur = obj
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            i = int(part)
            cur = cur[i] if i < len(cur) else None
        else:
            return None
    return cur


class Assertion(BaseModel):
    """A live-state precondition/postcondition, evaluated against the daemon's world snapshot."""
    key: str
    op: Literal["eq", "ne", "contains", "gte", "lte", "exists", "matches"] = "eq"
    value: Any = None

    def check(self, state: dict[str, Any]) -> bool:
        got = dig(state, self.key)
        if self.op == "exists":
            return got is not None
        if got is None:
            return self.op == "ne"
        try:
            if self.op in ("eq", "ne") and isinstance(got, str) and isinstance(self.value, str):
                same = got.casefold() == self.value.casefold()
                return same if self.op == "eq" else not same
            if self.op == "eq":
                return got == self.value
            if self.op == "ne":
                return got != self.value
            if self.op == "contains":
                return str(self.value).lower() in str(got).lower()
            if self.op == "gte":
                return float(got) >= float(self.value)
            if self.op == "lte":
                return float(got) <= float(self.value)
            if self.op == "matches":
                return re.search(str(self.value), str(got)) is not None
        except (TypeError, ValueError):
            return False
        return False


class Step(BaseModel):
    id: str
    driver: Driver
    op: str = ""
    args: dict[str, Any] = Field(default_factory=dict)
    cmd: list[Any] | None = None
    cwd: str | None = None
    app: str | None = None
    deps: list[str] = Field(default_factory=list)
    pre: list[Assertion] = Field(default_factory=list)
    post: list[Assertion] = Field(default_factory=list)
    tier_hint: int | None = Field(default=None, ge=0, le=2)
    speculative: bool = False
    mutating: bool | None = None
    trusted: bool = False
    label: str = ""
    taints: bool = False

    @field_validator("id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", v):
            raise ValueError("bad step id")
        return v


class Plan(BaseModel):
    steps: list[Step]
    intent: str | None = None
    max_steps: int = 10

    @model_validator(mode="after")
    def _check(self) -> "Plan":
        if not self.steps:
            raise ValueError("empty plan")
        if len(self.steps) > self.max_steps:
            raise ValueError(f"plan has {len(self.steps)} steps, max {self.max_steps}")
        seen: set[str] = set()
        for s in self.steps:
            if s.id in seen:
                raise ValueError(f"duplicate step id {s.id}")
            for d in s.deps:
                if d not in seen:
                    raise ValueError(f"step {s.id} depends on {d} which is not an earlier step")
            for r in refs_in(s.args) | refs_in(s.cmd):
                if r not in seen:
                    raise ValueError(f"step {s.id} references {r} which is not an earlier step")
            seen.add(s.id)
        return self


def refs_in(obj: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(obj, dict):
        if set(obj) == {"$ref"} and isinstance(obj["$ref"], str):
            out.add(obj["$ref"].split(".", 1)[0])
        else:
            for v in obj.values():
                out |= refs_in(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out |= refs_in(v)
    return out


def resolve_refs(obj: Any, results: dict[str, Any]) -> tuple[Any, set[str]]:
    """Replace {"$ref": "s1.output"} with the earlier step's value. Returns (resolved, ids used)."""
    used: set[str] = set()

    def walk(o: Any) -> Any:
        if isinstance(o, dict):
            if set(o) == {"$ref"} and isinstance(o["$ref"], str):
                sid, _, path = o["$ref"].partition(".")
                used.add(sid)
                base = results.get(sid)
                val = dig(base, path) if path else base
                return val if val is not None else ""
            return {k: walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v) for v in o]
        return o

    return walk(obj), used


def step_from_alias(alias_id: str, i: int, raw: dict[str, Any]) -> Step:
    """aliases.yaml step -> Step. Alias constants are trusted: they never contain model output."""
    driver = raw["driver"]
    args: dict[str, Any] = dict(raw.get("args", {}))
    if driver == "jxa":
        args["script"] = raw["script"]
        args["mutating"] = bool(raw.get("mutating", True))
    cmd = raw.get("cmd")
    return Step(
        id=f"{alias_id[:20]}_{i}", driver=driver, op=raw.get("op", ""), args=args, cmd=cmd,
        cwd=raw.get("cwd"), mutating=raw.get("mutating"), trusted=True, tier_hint=raw.get("reversibility"),
        taints=bool(raw.get("taints", False)), label=alias_id,
    )
