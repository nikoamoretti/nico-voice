"""A scriptable stand-in for google-genai's AsyncSession and the connect() context manager."""
import asyncio
from types import SimpleNamespace as NS


class FakeSession:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send_realtime_input(self, **kw): self.sent.append(("realtime", kw))
    async def send_tool_response(self, **kw): self.sent.append(("tool_response", kw))
    async def send_context_update(self, **kw): self.sent.append(("context", kw))

    async def receive(self):
        while True:
            m = await self.inbox.get()
            if m is None:
                return
            yield m
            if getattr(getattr(m, "server_content", None), "turn_complete", False):
                return

    def push(self, msg): self.inbox.put_nowait(msg)
    def kinds(self): return [k for k, _ in self.sent]
    def realtime(self, key): return [kw[key] for k, kw in self.sent if k == "realtime" and key in kw]


class FakeConnector:
    def __init__(self):
        self.sessions: list[FakeSession] = []
        self.configs: list = []
        self.models: list[str] = []

    def __call__(self, model, config):
        outer = self
        self.models.append(model); self.configs.append(config)

        class CM:
            async def __aenter__(cm):
                s = FakeSession(); outer.sessions.append(s); return s
            async def __aexit__(cm, *a):
                outer.sessions[-1].closed = True; outer.sessions[-1].inbox.put_nowait(None)
        return CM()


def tool_call(name, args, id="c1"):
    return NS(server_content=None, usage_metadata=None, go_away=None, tool_call_cancellation=None,
              tool_call=NS(function_calls=[NS(name=name, args=args, id=id)]))


def server(input_text=None, output_text=None, turn_complete=False, audio=None):
    sc = NS(input_transcription=NS(text=input_text) if input_text else None,
            output_transcription=NS(text=output_text) if output_text else None,
            model_turn=NS(parts=[NS(inline_data=NS(data=audio))]) if audio else None, turn_complete=turn_complete,
            interaction_status=None)
    return NS(server_content=sc, tool_call=None, usage_metadata=None, go_away=None, tool_call_cancellation=None)


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t
    def advance(self, s): self.t += s
