import asyncio
import json


class FakeBrowser:
    """In-memory CDP peer. Records every method so tests can assert what was (not) called."""
    def __init__(self):
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.calls: list[tuple[str, dict]] = []
        self.eval_values: dict[str, object] = {}

    async def send(self, msg):
        self.calls.append((msg["method"], msg.get("params", {})))
        m, p = msg["method"], msg.get("params", {})
        res: dict = {}
        if m == "Target.createTarget": res = {"targetId": "T1"}
        elif m == "Target.attachToTarget": res = {"sessionId": "S1"}
        elif m == "Page.navigate": res = {"frameId": "F1"}
        elif m == "Runtime.evaluate":
            expr = p["expression"]
            val = next((v for k, v in self.eval_values.items() if k in expr), "ok")
            res = {"result": {"type": "string", "value": val}}
        out = {"id": msg["id"], "result": res}
        if msg.get("sessionId"): out["sessionId"] = msg["sessionId"]
        await self.inbox.put(out)

    async def recv(self):
        return await self.inbox.get()

    async def close(self): pass


def sse_plan(plan: dict) -> bytes:
    """An Anthropic-style SSE stream that carries `plan` as forced tool-call JSON."""
    raw = json.dumps(plan)
    chunks = [raw[i:i + 40] for i in range(0, len(raw), 40)]
    lines = ['event: message_start', 'data: {"type":"message_start","message":{"usage":{"input_tokens":10}}}', '']
    for c in chunks:
        lines += ['event: content_block_delta',
                  'data: ' + json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": c}}), '']
    lines += ['event: message_stop', 'data: {"type":"message_stop"}', '']
    return "\n".join(lines).encode()


class FakeDaemon:
    """Records what would have reached the real daemon. `frames` scripts successive screen.capture_frame answers."""
    def __init__(self, frames=None, front="Google Chrome", title="Example", tree=None):
        self.connected = True
        self.calls: list[tuple[str, dict]] = []
        self.huds: list[tuple] = []
        self.earcons: list[str] = []
        self.frames = list(frames or [])
        self.front, self.title = front, title
        self.tree = tree if tree is not None else [
            {"id": "e1", "role": "AXButton", "label": "Reload", "enabled": True, "focused": False, "frame": [10, 10, 40, 20]},
            {"id": "e2", "role": "AXButton", "label": "Send", "enabled": True, "focused": False, "frame": [500, 400, 80, 30]},
            {"id": "e3", "role": "AXTextField", "label": "Search", "enabled": True, "focused": True, "frame": [100, 10, 300, 24]},
        ]

    def snap(self):
        return {"seq": 1, "frontmost": {"name": self.front, "pid": 1}, "window": {"title": self.title}, "tree": self.tree,
                "battery": {"percent": 80, "on_ac": True, "bypass_local_gpu": False}, "paused": False}

    def cached_snapshot(self, _age=0.5): return self.snap()
    async def snapshot(self, include_tree=True, fresh=False): return self.snap()

    async def call(self, method, timeout=10.0, **params):
        self.calls.append((method, params))
        if method == "screen.capture_frame":
            if self.frames:
                return self.frames.pop(0)
            m = frame_meta("same", changed=False)
            if not params.get("only_if_changed"):               # the real daemon sends pixels when asked outright
                m["jpeg_b64"] = frame_meta("same")["jpeg_b64"]
            return m
        return {"ok": True, "output": "(dry)", "rung": 1}

    async def hud(self, title, detail="", style="info", auto_hide_s=None, badge=None): self.huds.append((title, style, badge, detail))
    async def earcon(self, name): self.earcons.append(name)

    def names(self): return [m for m, _ in self.calls]


def frame_meta(h="a", changed=True, display=None, with_pixels=True):
    import base64
    m = {"changed": changed, "frame_hash": h, "width": 1280, "height": 800, "dirty_tiles": 9 if changed else 0, "total_tiles": 100,
         "display": display or {"x": 0, "y": 0, "width": 1440, "height": 900, "scale": 2.0}}
    if with_pixels and changed:
        m["jpeg_b64"] = base64.b64encode(b"\xff\xd8fakejpeg" + h.encode()).decode()
    return m
