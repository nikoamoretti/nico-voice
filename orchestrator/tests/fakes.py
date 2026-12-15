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
