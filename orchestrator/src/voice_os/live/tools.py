"""The tools gemini-4-live may call, and the host-side router that turns each call into a gated Step.

The model supplies intent only. The frontmost app, window title, and the label of whatever sits under a click are resolved here
from the daemon's world snapshot, so a model (or an injected instruction) cannot describe a dangerous control as harmless.
Every call goes through `Orchestrator.run_step`, i.e. the same PolicyGate + taint tracking + confirm + snapshot path as Tier 0/1.
"""
from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from google.genai import types

from ..brain.phonetic import PhoneticAppIndex
from ..plan import Step
from ..safety.policy_gate import BUTTON_ROLES
from .coord_mapper import DisplayGeometry

APP_NAME = re.compile(r"^[\w .&+'\-]{1,60}$")
ELEMENT_ID = re.compile(r"^e\d{1,4}$")

# Tools that change what is on screen: a fresh frame follows them (if the pixels really changed).
UI_MUTATING = {"open_app", "open_url", "close_tab", "ax_action", "click_xy", "drag_xy", "scroll_xy", "type_text", "press_hotkey", "jxa_run", "cdp_browser"}
READ_ONLY_CDP = {"get_title", "get_url", "get_text", "get_html", "read_dom", "query"}

TOOL_SPECS: list[dict[str, Any]] = [
    {"name": "open_app", "description": "Bring an installed macOS app to the front (launches it if needed). Prefer this to clicking the Dock.",
     "properties": {"app_name": {"type": "string"}}, "required": ["app_name"]},
    {"name": "list_controls", "description": "The named controls of the window in front, each with an element id (e12) for ax_action.",
     "properties": {}, "required": []},
    {"name": "ax_action", "description": "Press or set a control by its element id from list_controls. More precise than click_xy.",
     "properties": {"element_id": {"type": "string"}, "action": {"type": "string", "enum": ["press", "set_value"]},
                    "value": {"type": "string"}}, "required": ["element_id", "action"]},
    {"name": "click_xy", "description": "Click a point on the screenshot you were shown. x,y are 0..1000 (0,0 top-left; 1000,1000 bottom-right). "
     "Only for visual elements that have no accessibility id.",
     "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "button": {"type": "string", "enum": ["left", "right"]},
                    "clicks": {"type": "integer"}}, "required": ["x", "y"]},
    {"name": "drag_xy", "description": "Drag from one screenshot point to another (both 0..1000).",
     "properties": {"x1": {"type": "number"}, "y1": {"type": "number"}, "x2": {"type": "number"}, "y2": {"type": "number"}},
     "required": ["x1", "y1", "x2", "y2"]},
    {"name": "scroll_xy", "description": "Scroll at a screenshot point (0..1000). dy>0 scrolls up, dy<0 down, in pixels.",
     "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "dy": {"type": "integer"}}, "required": ["x", "y", "dy"]},
    {"name": "type_text", "description": "Type text into the focused field.",
     "properties": {"text": {"type": "string"}, "press_enter": {"type": "boolean"}}, "required": ["text"]},
    {"name": "press_hotkey", "description": "Press a key combination such as cmd+shift+t, cmd+l, return, esc.",
     "properties": {"keys": {"type": "string"}}, "required": ["keys"]},
    {"name": "jxa_run", "description": "Run a short JavaScript-for-Automation script: activate an app, read a name, title or address, play/pause, set volume. "
     "Anything else asks the user first, so click and type with the other tools.",
     "properties": {"script": {"type": "string"}}, "required": ["script"]},
    {"name": "cli_run", "description": "Run one command (argv, no shell, no pipes) such as 'git status' or 'rg TODO'.",
     "properties": {"command": {"type": "string"}, "cwd": {"type": "string"}}, "required": ["command"]},
    {"name": "open_url", "description": "Open a web address in the user's default browser.",
     "properties": {"url": {"type": "string"}}, "required": ["url"]},
    {"name": "close_tab", "description": "Close a browser tab, in any window, even when the browser is not in front. Leave name empty for the tab in front.",
     "properties": {"name": {"type": "string", "description": "the site or page as the user said it, e.g. New York Times"}}, "required": []},
    {"name": "cdp_browser", "description": "Drive a separate hidden Chromium, only when the user asks for background web work. Never for what is on screen.",
     "properties": {"op": {"type": "string"}, "url": {"type": "string"}, "selector": {"type": "string"}, "text": {"type": "string"}},
     "required": ["op"]},
    {"name": "undo_last", "description": "Restore the files changed by the last task from its APFS snapshot.", "properties": {}, "required": []},
]


def build_declarations(thinking_level: str = "LOW") -> list[types.FunctionDeclaration]:
    """At MINIMAL thinking tools block; above it they must be NON_BLOCKING (gemini-4-live rule)."""
    behavior = types.Behavior.BLOCKING if thinking_level == "MINIMAL" else types.Behavior.NON_BLOCKING
    out = []
    for t in TOOL_SPECS:
        params = {"type": "object", "properties": t["properties"], "required": t["required"]}
        out.append(types.FunctionDeclaration(name=t["name"], description=t["description"], parameters_json_schema=params,
                                             behavior=behavior))
    return out


@dataclass
class ToolResult:
    ok: bool
    output: str = ""
    error: str = ""
    mutated: bool = False
    cap: int = 600

    def payload(self) -> dict[str, Any]:
        d: dict[str, Any] = {"ok": self.ok}
        if self.output:
            d["output"] = self.output[: self.cap]
        if self.error:
            d["error"] = self.error[:300]
        return d


@dataclass
class LiveToolRouter:
    """Maps a model tool call to a Step and runs it through the orchestrator's gate."""
    orch: Any                                   # Orchestrator (typed loosely to avoid an import cycle)
    apps: list[str] = field(default_factory=list)
    geometry: DisplayGeometry | None = None
    phonetic: PhoneticAppIndex | None = None

    def set_geometry(self, g: DisplayGeometry | None) -> None:
        if g:
            self.geometry = g

    # -- host-resolved context ---------------------------------------------------------------------
    async def list_controls(self, task: Any) -> ToolResult:
        """Read-only, and only when asked for: the screen is already in the video, so no dump travels with every turn."""
        world = await self._world()
        if self.orch.gate.is_denied_app((world.get("frontmost") or {}).get("name") or ""):
            return ToolResult(False, error="this app's controls are not available")
        rows = []
        for el in world.get("tree", []) or []:
            label = str(el.get("label") or "").strip()
            if label and el.get("enabled", True):
                rows.append(f"{el.get('id')} {str(el.get('role', '')).removeprefix('AX')} {label[:50]!r}"
                            + (" (focused)" if el.get("focused") else ""))
            if len(rows) >= 60:
                break
        listing = "; ".join(rows) or "none listed"
        task.ctx.mark_tainted(listing, "ax_tree")
        return ToolResult(True, listing, cap=4000)

    async def _world(self) -> dict[str, Any]:
        try:
            return await self.orch.world(tree=True)
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def label_at(world: dict[str, Any], px: float, py: float) -> str:
        """Smallest AX element whose frame contains the point; '' when the point is over nothing the tree knows."""
        best: tuple[float, str] | None = None
        for el in world.get("tree", []) or []:
            f = el.get("frame") or []
            if len(f) == 4 and f[0] <= px <= f[0] + f[2] and f[1] <= py <= f[1] + f[3]:
                area = f[2] * f[3]
                if best is None or area < best[0]:
                    best = (area, str(el.get("label") or ""))             # a role is not a name: unlabelled stays unlabelled
        return best[1] if best else ""

    @staticmethod
    def focused_button(world: dict[str, Any]) -> str:
        """The button Return or space would press, if the keyboard focus is on one."""
        return next((str(el.get("label") or "") for el in world.get("tree", []) or []
                     if el.get("focused") and el.get("role") in BUTTON_ROLES), "")

    @staticmethod
    def element_label(world: dict[str, Any], element_id: str) -> str | None:
        for el in world.get("tree", []) or []:
            if el.get("id") == element_id:
                return str(el.get("label") or "")
        return None

    # -- call -> step ----------------------------------------------------------------------------------
    async def to_step(self, name: str, a: dict[str, Any], call_id: str) -> Step | ToolResult:
        sid = "live_" + hashlib.sha1(call_id.encode()).hexdigest()[:20]     # the model's ids are too long and too alike to cut short
        world = await self._world()
        front = (world.get("frontmost") or {}).get("name") or ""
        title = (world.get("window") or {}).get("title") or ""
        if name == "open_app":
            app = str(a.get("app_name", "")).strip()
            if not APP_NAME.match(app):
                return ToolResult(False, error="invalid app name")
            hit = self.phonetic.resolve(app) if self.phonetic else None
            if self.phonetic and not hit:
                return ToolResult(False, error=f"{app} is not installed")
            return Step(id=sid, driver="app", op="open", args={"name": hit.app if hit else app}, mutating=True, tier_hint=1)
        if name == "open_url":
            url = str(a.get("url", "")).strip()
            if not re.match(r"[a-z][a-z0-9+.\-]*:(?!\d)", url, re.I):       # "javascript:..." keeps its scheme so the gate refuses it
                url = f"https://{url}"
            return Step(id=sid, driver="app", op="open_url", args={"url": url}, mutating=True, tier_hint=1)
        if name == "close_tab":
            return Step(id=sid, driver="app", op="close_tab", args={"name": str(a.get("name") or "")[:80]}, app=front or None, mutating=True, tier_hint=1)
        if name == "ax_action":
            el = str(a.get("element_id", ""))
            if not ELEMENT_ID.match(el):
                return ToolResult(False, error="element_id must look like e12")
            label = self.element_label(world, el)
            if label is None:
                return ToolResult(False, error="unknown element id; the screen changed, use the latest snapshot or click_xy")
            action = str(a.get("action", "press"))
            if action == "press":
                return Step(id=sid, driver="ax", op="press", args={"element": el, "label": label, "window_title": title}, app=front,
                            mutating=True, tier_hint=1)
            if action in ("set_value", "AXSetValue"):
                return Step(id=sid, driver="ax", op="set_state",
                            args={"element": el, "attribute": "AXValue", "value": str(a.get("value", "")), "label": label},
                            app=front, mutating=True, tier_hint=1)
            return ToolResult(False, error="action must be press or set_value")
        if name in ("click_xy", "drag_xy", "scroll_xy"):
            g = self.geometry
            if g is None:
                return ToolResult(False, error="no screenshot has been shown yet; geometry unknown")
            try:
                if name == "drag_xy":
                    x1, y1 = g.to_points(a["x1"], a["y1"]); x2, y2 = g.to_points(a["x2"], a["y2"])
                    label = self.label_at(world, x1, y1)
                    return Step(id=sid, driver="hid", op="drag", args={"x1": x1, "y1": y1, "x2": x2, "y2": y2, "target_label": label,
                                "window_title": title}, app=front, mutating=True, tier_hint=1)
                px, py = g.to_points(a["x"], a["y"])
            except (KeyError, TypeError, ValueError):
                return ToolResult(False, error="x and y must be numbers in 0..1000")
            label = self.label_at(world, px, py)
            if name == "scroll_xy":
                return Step(id=sid, driver="hid", op="scroll", args={"x": px, "y": py, "dy": int(a.get("dy", 0)), "window_title": title},
                            app=front, mutating=True, tier_hint=0)
            return Step(id=sid, driver="hid", op="click", args={"x": px, "y": py, "button": str(a.get("button", "left")),
                        "clicks": int(a.get("clicks", 1)), "target_label": label, "window_title": title},
                        app=front, mutating=True, tier_hint=1)
        if name == "type_text":
            return Step(id=sid, driver="hid", op="type", args={"text": str(a.get("text", "")), "press_enter": bool(a.get("press_enter", False)),
                        "window_title": title, "focused_button": self.focused_button(world)}, app=front, mutating=True, tier_hint=1)
        if name == "press_hotkey":
            return Step(id=sid, driver="hid", op="hotkey", args={"keys": str(a.get("keys", "")), "window_title": title,
                        "focused_button": self.focused_button(world)},
                        app=front, mutating=True, tier_hint=1)
        if name == "jxa_run":
            return Step(id=sid, driver="jxa", args={"script": str(a.get("script", "")), "mutating": True}, mutating=True, tier_hint=1)
        if name == "cli_run":
            try:
                argv = shlex.split(str(a.get("command", "")))
            except ValueError as e:
                return ToolResult(False, error=f"cannot parse command: {e}")
            if not argv:
                return ToolResult(False, error="empty command")
            return Step(id=sid, driver="cli", cmd=argv, cwd=a.get("cwd") or None, mutating=True, tier_hint=0)
        if name == "cdp_browser":
            op = str(a.get("op", ""))
            args = {k: v for k, v in a.items() if k != "op" and v not in (None, "")}
            return Step(id=sid, driver="cdp", op=op, args=args, mutating=op not in READ_ONLY_CDP, tier_hint=0 if op in READ_ONLY_CDP else 1)
        if name == "undo_last":
            return Step(id=sid, driver="builtin", op="undo_last", mutating=True, tier_hint=1)
        return ToolResult(False, error=f"unknown tool {name}")


async def execute_tool(router: LiveToolRouter, task: Any, name: str, args: dict[str, Any], call_id: str) -> ToolResult:
    """Run one model tool call through the gate. Never raises: the model gets a plain error string it can react to."""
    from ..brain.tier0_aliases import MutationBlocked
    from ..main import Declined, PolicyDenied, StepError
    if name == "list_controls":
        return await router.list_controls(task)
    step = await router.to_step(name, args, call_id)
    if isinstance(step, ToolResult):
        return step
    try:
        res = await router.orch.run_step(task, step, {"cmd": step.cmd, "args": step.args}, {})
    except PolicyDenied as e:
        return ToolResult(False, error=str(e))
    except Declined as e:
        return ToolResult(False, error=str(e))
    except (StepError, MutationBlocked) as e:
        return ToolResult(False, error=str(e))
    except Exception as e:  # noqa: BLE001  a driver crash is reported to the model, not raised into the receive loop
        return ToolResult(False, error=f"{type(e).__name__}: {e}")
    out = res.get("output", "") if isinstance(res, dict) else ""
    return ToolResult(True, str(out), mutated=name in UI_MUTATING and not (name == "cdp_browser" and step.op in READ_ONLY_CDP))
