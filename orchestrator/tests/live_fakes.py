"""A scriptable stand-in for google-genai's AsyncSession and the connect() context manager, shaped after what gemini-4-live sends."""
import asyncio
from types import SimpleNamespace as NS

DROP = object()                 # push(DROP): the socket dies under the receive loop


class FakeSession:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send_realtime_input(self, **kw): self.sent.append(("realtime", kw))
    async def send_tool_response(self, **kw): self.sent.append(("tool_response", kw))
    async def send_client_content(self, **kw): self.sent.append(("client_content", kw))
    async def send_context_update(self, **kw): self.sent.append(("context", kw))

    async def receive(self):
        """Like the SDK: one iteration ends when the interaction goes IDLE (or on turn_complete when no status is sent)."""
        while True:
            m = await self.inbox.get()
            if m is None:
                return
            if m is DROP:
                raise ConnectionError("socket closed")
            yield m
            sc = getattr(m, "server_content", None)
            if sc is not None:
                status = sc.interaction_status
                if status == "IDLE" or (status is None and sc.turn_complete):
                    return

    def push(self, msg): self.inbox.put_nowait(msg)
    def kinds(self): return [k for k, _ in self.sent]
    def realtime(self, key): return [kw[key] for k, kw in self.sent if k == "realtime" and key in kw]
    def responses(self): return [kw["function_responses"][0] for k, kw in self.sent if k == "tool_response"]


class FakeConnector:
    def __init__(self):
        self.sessions: list[FakeSession] = []
        self.configs: list = []
        self.models: list[str] = []
        self.fail = 0                                   # how many of the next connects are refused

    def __call__(self, model, config):
        outer = self
        self.models.append(model); self.configs.append(config)

        class CM:
            async def __aenter__(cm):
                if outer.fail:
                    outer.fail -= 1
                    raise ConnectionError("refused")
                cm.s = FakeSession(); outer.sessions.append(cm.s); return cm.s

            async def __aexit__(cm, *a):
                cm.s.closed = True; cm.s.inbox.put_nowait(None)
        return CM()


def _msg(**kw):
    base = dict(server_content=None, tool_call=None, usage_metadata=None, go_away=None, tool_call_cancellation=None,
                session_resumption_update=None)
    base.update(kw)
    return NS(**base)


def tool_call(name, args, id="c1"):
    return _msg(tool_call=NS(function_calls=[NS(name=name, args=args, id=id)]))


def tool_calls(*calls):
    return _msg(tool_call=NS(function_calls=[NS(name=n, args=a, id=i) for n, a, i in calls]))


def server(input_text=None, output_text=None, turn_complete=False, audio=None, status=None, interrupted=False, parts=None):
    blobs = parts if parts is not None else ([audio] if audio else [])
    sc = NS(input_transcription=NS(text=input_text) if input_text else None,
            output_transcription=NS(text=output_text) if output_text else None,
            model_turn=NS(parts=[NS(inline_data=NS(data=b)) for b in blobs]) if blobs else None,
            turn_complete=turn_complete, interrupted=interrupted or None, interaction_status=status)
    return _msg(server_content=sc)


def cancellation(*ids):
    return _msg(tool_call_cancellation=NS(ids=list(ids)))


def resumption(handle, resumable=True):
    return _msg(session_resumption_update=NS(new_handle=handle, resumable=resumable))


def go_away():
    return _msg(go_away=NS(time_left="10s"))


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t
    def advance(self, s): self.t += s
