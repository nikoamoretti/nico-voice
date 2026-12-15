"""Tier 3: what happens when Tier 2 fails. A bounded ladder, never a loop.

  1. re-plan once with the deep model (claude-opus-5-5) given the exact failure and a fresh world snapshot
  2. ask the user (short TTS question + HUD), the only moment speech is used for something other than a confirm
  3. stop, with the failure reported on the HUD
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .tier2_cloud import Offline, Tier2Client, Tier2Result

MAX_ESCALATIONS = 2


@dataclass
class Escalation:
    kind: str                   # "replan" | "ask_user" | "give_up"
    result: Tier2Result | None = None
    question: str = ""
    reason: str = ""


class Tier3:
    def __init__(self, tier2: Tier2Client):
        self.tier2 = tier2
        self.attempts: dict[str, int] = {}

    async def handle(self, task_id: str, utterance: str, failure: str,
                     snapshot_fn: Callable[[], Awaitable[dict[str, Any]]]) -> Escalation:
        n = self.attempts.get(task_id, 0)
        self.attempts[task_id] = n + 1
        if n >= MAX_ESCALATIONS:
            return Escalation("give_up", reason=f"gave up after {n} escalations: {failure[:120]}")
        if "denied by policy" in failure or "declined" in failure:
            # A policy denial or a "no" from the user is an answer, not a failure to retry.
            return Escalation("give_up", reason=failure[:160])
        if n == 0:
            try:
                res = await self.tier2.plan(utterance, await snapshot_fn(), deep=True, failure=failure)
            except Offline as e:
                return Escalation("give_up", reason=str(e))
            if res.plan:
                return Escalation("replan", result=res)
            return Escalation("ask_user", question=self.question(utterance), reason=res.error)
        return Escalation("ask_user", question=self.question(utterance), reason=failure[:160])

    @staticmethod
    def question(utterance: str) -> str:
        return f"I wasn't sure how to {utterance[:60]}. What exactly should I do?"
