"""An event loop whose clock jumps to the next timer instead of waiting for it: half a minute of outage takes milliseconds, and
a busy Mac changes no number. For fakes only: a real socket needs a real clock."""
import asyncio


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__()
        self._now = 1000.0
        select = self._selector.select

        def jump(timeout=None):
            events = select(0 if timeout is not None else None)
            if not events and timeout:
                self._now += timeout
            return events
        self._selector.select = jump

    def time(self):
        return self._now


def run(coro):
    with asyncio.Runner(loop_factory=VirtualLoop) as runner:
        return runner.run(coro)
