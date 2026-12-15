import json
import math

import httpx
import pytest

from voice_os.brain.tier0_aliases import Tier0
from voice_os.brain.tier1_local import (MAX_PROMPT_TOKENS, Calibration, Tier1Router, est_tokens, fit_platt,
                                        intent_probability)
from voice_os.brain.tier2_cloud import Offline, PlanError, Tier2Client, sanitize_plan
from voice_os.brain.tier3_escalation import Tier3

from fakes import sse_plan


@pytest.fixture()
def t0(cfg):
    return Tier0(cfg.aliases)


def router(cfg, t0, handler=None, **kw):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler)) if handler else None
    return Tier1Router(cfg.models, t0, cfg.tau, client=client, allowed_apps=cfg.allowed_apps, **kw)


def llama_reply(intent_json: str, intent_p=0.99, prompt_tokens=900):
    toks, lp = [], []
    for tok in ['{"', 'intent', '":"', intent_json, '"}']:
        toks.append({"token": tok, "logprob": math.log(intent_p) if tok == intent_json else -0.001})
    return {"choices": [{"message": {"content": '{"intent":"%s"}' % intent_json}, "logprobs": {"content": toks}}],
            "usage": {"prompt_tokens": prompt_tokens}, "timings": {"cache_n": 800}}


def snapshot(n=150, battery=None):
    return {"frontmost": {"name": "Notes"}, "window": {"title": "Todo " * 40},
            "tree": [{"id": f"e{i}", "role": "AXButton", "label": "Some fairly long label number %d" % i, "enabled": True, "focused": i == 5}
                     for i in range(1, n + 1)], "battery": battery or {"bypass_local_gpu": False}}


def test_prompt_never_exceeds_2048_tokens_even_with_150_elements(cfg, t0):
    r = router(cfg, t0)
    msgs, est = r.build_messages("open the calendar " * 20, snapshot(150))
    assert est <= MAX_PROMPT_TOKENS - 100
    ui = msgs[1]["content"]
    assert "e5 Button" in ui and "*" in ui            # focused element survives trimming


def test_static_prefix_is_identical_across_requests_for_kv_reuse(cfg, t0):
    r = router(cfg, t0)
    a, _ = r.build_messages("battery", snapshot(10))
    b, _ = r.build_messages("something else entirely", snapshot(120))
    assert a[0]["content"] == b[0]["content"] and len(a[0]["content"]) > 1000


async def test_confident_route_executes_and_low_confidence_escalates(cfg, t0):
    hi = router(cfg, t0, lambda req: httpx.Response(200, json=llama_reply("battery", 0.99)))
    res = await hi.route("how much charge", snapshot(5))
    assert res.intent == "battery" and not res.escalate and res.confidence > 0.92
    lo = router(cfg, t0, lambda req: httpx.Response(200, json=llama_reply("battery", 0.70)))
    res = await lo.route("how much charge", snapshot(5))
    assert res.escalate and "tau" in res.reason


async def test_schema_failure_and_unknown_intent_escalate(cfg, t0):
    bad = router(cfg, t0, lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}], "usage": {}}))
    assert (await bad.route("x", None)).escalate
    unk = router(cfg, t0, lambda req: httpx.Response(200, json=llama_reply("launch_missiles", 0.99)))
    r = await unk.route("x", None)
    assert r.escalate and "unknown intent" in r.reason


async def test_request_carries_json_schema_and_cache_prompt(cfg, t0):
    seen = {}
    def h(req):
        seen.update(json.loads(req.content)); return httpx.Response(200, json=llama_reply("time"))
    await router(cfg, t0, h).route("what time", None)
    assert seen["response_format"]["type"] == "json_schema" and seen["cache_prompt"] is True and seen["temperature"] == 0
    assert "launch_missiles" not in json.dumps(seen["response_format"])
    assert "battery" in seen["response_format"]["json_schema"]["schema"]["properties"]["intent"]["enum"]


async def test_battery_below_10_unplugged_bypasses_local_inference(cfg, t0):
    called = []
    r = router(cfg, t0, lambda req: called.append(1) or httpx.Response(200, json=llama_reply("time")))
    res = await r.route("what time", snapshot(3, {"bypass_local_gpu": True, "percent": 8}))
    assert res.source == "bypass" and res.escalate and not called


async def test_server_down_escalates_instead_of_crashing(cfg, t0):
    def boom(req): raise httpx.ConnectError("down")
    res = await router(cfg, t0, boom).route("x", None)
    assert res.escalate and res.source == "error"


def test_model_never_writes_commands_open_app_is_allowlisted(cfg, t0):
    r = router(cfg, t0)
    from voice_os.brain.tier1_local import Tier1Result
    ok = r.to_steps(Tier1Result("open_app", {"app": "notes"}, escalate=False), t0)
    assert (ok[0].driver, ok[0].op, ok[0].args) == ("app", "open", {"name": "Notes"})
    assert r.to_steps(Tier1Result("open_app", {"app": "Keychain Access"}, escalate=False), t0) is None
    assert r.to_steps(Tier1Result("navigate", {"url": "javascript:alert(1)"}, escalate=False), t0) is None


def test_calibration_fit_improves_overconfident_model():
    probs = [0.99] * 40 + [0.95] * 40
    correct = [True] * 20 + [False] * 20 + [True] * 10 + [False] * 30     # 0.99 -> 50% right, 0.95 -> 25% right
    cal = fit_platt(probs, correct)
    assert cal.apply(0.99) < 0.7 and cal.apply(0.95) < cal.apply(0.99)


def test_intent_probability_reads_the_value_tokens():
    toks = [{"token": '{"intent":"', "logprob": -0.0}, {"token": "bat", "logprob": math.log(0.5)},
            {"token": "tery", "logprob": math.log(0.5)}, {"token": '","app":null}', "logprob": -5.0}]
    assert intent_probability(toks) == pytest.approx(0.25)


# ---- tier 2 ----------------------------------------------------------------------------------------------
PLAN = {"intent": "open_two", "steps": [{"id": "a", "driver": "cli", "cmd": ["open", "-g", "-a", "Notes"], "trusted": True, "mutating": False},
                                        {"id": "b", "driver": "cli", "cmd": ["date"], "deps": ["a"], "speculative": True,
                                         "pre": [{"key": "frontmost.name", "op": "eq", "value": "Notes"}]}]}


def t2(cfg, handler, monkeypatch, key=True, offline=False):
    if key:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    else:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return Tier2Client(cfg.models, offline=offline, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_tier2_streams_plan_measures_ttft_and_strips_trust(cfg, monkeypatch):
    seen = {}
    def h(req):
        seen["headers"], seen["body"] = dict(req.headers), json.loads(req.content)
        return httpx.Response(200, content=sse_plan(PLAN), headers={"content-type": "text/event-stream"})
    c = t2(cfg, h, monkeypatch)
    res = await c.plan("open notes then the date", {"frontmost": {"name": "Finder"}, "window": {"title": "x"}, "tree": []})
    assert res.plan and [s.id for s in res.plan.steps] == ["a", "b"]
    assert res.plan.steps[0].trusted is False and res.plan.steps[0].mutating is None   # model claims discarded
    assert res.plan.steps[1].speculative and res.plan.steps[1].pre[0].key == "frontmost.name"
    assert res.ttft_ms > 0 and res.model == "claude-sonnet-5-5"
    assert seen["body"]["tool_choice"] == {"type": "tool", "name": "emit_plan"} and seen["body"]["stream"] is True
    assert seen["body"]["system"][0]["cache_control"]["type"] == "ephemeral"
    assert seen["headers"]["x-api-key"] == "sk-test" and "untrusted" in seen["body"]["messages"][0]["content"]


async def test_tier3_uses_opus_and_includes_failure(cfg, monkeypatch):
    seen = {}
    def h(req):
        seen.update(json.loads(req.content)); return httpx.Response(200, content=sse_plan(PLAN))
    c = t2(cfg, h, monkeypatch)
    esc = await Tier3(c).handle("t", "open notes", "step a: boom", lambda: _snap())
    assert esc.kind == "replan" and seen["model"] == "claude-opus-5-5" and "boom" in seen["messages"][0]["content"]


async def _snap():
    return {}


async def test_tier3_is_bounded_and_respects_denials(cfg, monkeypatch):
    c = t2(cfg, lambda r: httpx.Response(500, text="x"), monkeypatch)
    t3 = Tier3(c)
    assert (await t3.handle("t1", "u", "denied by policy: path", _snap)).kind == "give_up"
    kinds = [(await t3.handle("t2", "u", "failed", _snap)).kind for _ in range(4)]
    assert kinds[-1] == "give_up" and "replan" not in kinds


def test_plan_validation_rejects_forward_refs_and_oversize():
    with pytest.raises(PlanError):
        sanitize_plan({"steps": [{"id": "a", "driver": "cli", "cmd": ["echo", {"$ref": "b.output"}]}, {"id": "b", "driver": "cli", "cmd": ["date"]}]})
    big = {"steps": [{"id": f"s{i}", "driver": "cli", "cmd": ["date"]} for i in range(30)]}
    assert len(sanitize_plan(big).steps) == 10          # capped, not trusted


async def test_tier2_http_error_and_bad_json_are_reported(cfg, monkeypatch):
    c = t2(cfg, lambda r: httpx.Response(529, text="overloaded"), monkeypatch)
    assert (await c.plan("x", None)).error.startswith("HTTP 529")
    c2 = t2(cfg, lambda r: httpx.Response(200, content=b"data: {\"type\":\"message_stop\"}\n"), monkeypatch)
    assert (await c2.plan("x", None)).plan is None


async def test_tier2_offline_and_missing_key(cfg, monkeypatch):
    c = t2(cfg, lambda r: httpx.Response(200), monkeypatch, offline=True)
    assert not c.available()
    with pytest.raises(Offline):
        await c.plan("x", None)
    assert not t2(cfg, lambda r: httpx.Response(200), monkeypatch, key=False).available()


async def test_openai_compatible_endpoint(cfg, monkeypatch):
    models = json.loads(json.dumps(cfg.models)); models["tier2"]["provider"] = "openai_compatible"
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    body = {"choices": [{"message": {"content": json.dumps(PLAN)}}], "usage": {}}
    c = Tier2Client(models, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))))
    res = await c.plan("x", None)
    assert res.plan and res.plan.steps[0].trusted is False
