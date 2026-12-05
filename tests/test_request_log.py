import asyncio
import json
import logging
import re
import uuid

import pytest

from anp_agent import request_log
from anp_agent.config import Settings
from anp_agent.graph import AgentContext, answer
from anp_agent.llm import load_prices
from anp_agent.request_log import duplicate_calls, guardrail, tool_calls
from tests.test_graph import FETCH, QUESTION, FakeToolbox, ScriptedLLM, say, use

FIELDS = {"schema", "request_id", "started_at", "agent_version", "agent_commit", "provider",
          "model", "data_latest_month", "question", "question_chars", "question_truncated",
          "question_sha256", "language", "tool_calls", "counts", "tokens", "usd", "latency_s",
          "timeout_s", "guardrail", "status", "budget_reached", "token_limited", "no_llm", "error_kind",
          "error", "answer_chars", "notices"}
GROUNDED = "Em setembro de 2026, Búzios produziu 1.197.657 bbl/d."


DEFAULT = Settings()


def run(script, question=QUESTION, settings=DEFAULT, request_id=None, toolbox=None):
    llm, toolbox = ScriptedLLM(script=script, requests=[]), toolbox or FakeToolbox()
    ctx = AgentContext(settings, toolbox, llm, load_prices())
    return asyncio.run(answer(question, ctx, request_id=request_id))


def test_record_is_serialisable_and_complete(caplog):
    with caplog.at_level(logging.INFO, logger=request_log.LOGGER):
        out = run([use(FETCH), say(GROUNDED)])
    rec = out["request_log"]
    assert set(rec) == FIELDS
    assert rec["schema"] == "request-log/v1" and rec["status"] == "answered"
    assert rec["counts"] == {"llm_calls": 2, "tool_calls": 1, "calculator_calls": 0,
                             "tool_errors": 0, "not_executed": 0, "duplicate_tool_calls": 0}
    assert rec["tokens"] == {"input": 2000, "output": 200, "cache_read": 0, "cache_write": 0,
                             "total": 2200}
    assert rec["data_latest_month"] == "2026-09" and rec["language"] == "pt"
    assert rec["answer_chars"] == len(out["answer"])
    assert rec["timeout_s"] == DEFAULT.question_timeout_s
    # emitted once, as one JSON line equal to the returned record
    lines = [r.getMessage() for r in caplog.records if r.name == request_log.LOGGER]
    assert len(lines) == 1 and "\n" not in lines[0]
    assert json.loads(lines[0]) == json.loads(json.dumps(rec))


def test_cost_equals_usd_used():
    out = run([use(FETCH), say(GROUNDED)])
    assert out["usd_used"] > 0
    assert out["request_log"]["usd"] == out["usd_used"]


def test_request_id_is_passed_through_or_generated():
    assert run([say("Sem números.")], request_id="abc-123")["request_log"]["request_id"] == \
        "abc-123"
    generated = run([say("Sem números.")])["request_log"]["request_id"]
    assert uuid.UUID(generated).version == 4
    started = run([say("Sem números.")])["request_log"]["started_at"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", started)


def test_question_is_truncated():
    long = "Quanto Búzios produziu? " + "x" * 300
    rec = run([say("Sem números.")], question=long)["request_log"]
    assert rec["question"] == long[:200]
    assert rec["question_chars"] == len(long) and rec["question_truncated"]


def test_no_secret_no_answer_no_tool_results(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-secret-value")
    out = run([use(FETCH), say(GROUNDED)])
    line = json.dumps(out["request_log"], ensure_ascii=False)
    assert "sk-ant" not in line and "secret" not in line
    assert "1179084" not in line  # only in the tool result
    assert "1.197.657" not in line and "Fontes" not in line  # the answer text
    assert "BÚZIOS" not in line  # a tool argument value


def test_times_are_non_negative_and_add_up():
    calc = ("calculate", {"operation": "mean", "values": [1179084, 1197657], "unit": "bbl/d"})
    out = run([use(FETCH), use(calc), say("Búzios: 1.197.657 bbl/d, 35% do pré-sal."),
               say("Búzios: 1.197.657 bbl/d, 40% do pré-sal.")])
    lat = out["request_log"]["latency_s"]
    assert all(v >= 0 for v in lat.values())
    parts = lat["llm"] + lat["tools"] + lat["guardrail"] + lat["other"]
    # to the millisecond; floats need a tolerance (0.003 + 0.01 > 0.013 in binary). The
    # fake toolbox reports 0.01 s per call whatever it took, so the parts can reach the total
    assert lat["total"] + 1e-9 >= lat["llm"] + lat["tools"] + lat["guardrail"]
    assert parts == pytest.approx(lat["total"], abs=1e-9)
    assert all("seconds" in e for e in out["llm_log"])
    assert out["guardrail_seconds"] > 0 and out["redact_seconds"] > 0


def test_tool_calls_name_status_seconds_arg_keys():
    calls = [("field_group_production", {"field_group": g}) for g in ("BÚZIOS", "MERO", "TUPI")]
    out = run([use(*calls), say("Búzios: 1.197.657 bbl/d.")],
              settings=Settings(max_tool_calls=2))
    items = out["request_log"]["tool_calls"]
    assert [(i["name"], i["status"]) for i in items] == [
        ("field_group_production", "ok"), ("field_group_production", "ok"),
        ("field_group_production", "not_executed")]
    assert all(i["arg_keys"] == ["field_group"] for i in items)
    assert "error" not in items[0] and "error" not in items[1]  # status ok: no error field
    assert items[2]["error"] == "not executed: tool-call budget reached"
    assert out["request_log"]["counts"]["not_executed"] == 1


def test_tool_error_text_is_kept_short():
    state = {"tool_records": [
        {"name": "national_production", "args": {"frequency": "year", "start": "2019"},
         "status": "tool_error", "seconds": 0.8,
         "result_text": "Error executing tool national_production " + "x" * 300},
        {"name": "search_field_groups", "args": {"text": "my private words"},
         "status": "ok", "seconds": 0.5, "result_text": "{}"}]}
    first, second = tool_calls(state)
    assert first["error"].startswith("Error executing tool national_production")
    assert len(first["error"]) == 120
    assert "error" not in second
    assert second["arg_keys"] == ["text"]
    assert "my private words" not in json.dumps(tool_calls(state))  # names, never values
    assert tool_calls({"tool_records": [{**state["tool_records"][1], "args": "a string"}]})[0][
        "arg_keys"] == []


def test_duplicate_calls_count_exact_repeats_only():
    def state(*calls, refused=()):
        return {"tool_records": [{"name": n, "args": a} for n, a in calls],
                "not_executed": [{"name": n, "args": a} for n, a in refused]}

    s = ("search_field_groups", {"text": "buzios"})
    assert duplicate_calls(state(s, s, s)) == 2
    assert duplicate_calls(state(s, ("search_field_groups", {"text": "Buzios"}))) == 0
    assert duplicate_calls(state(s, ("search_field_groups", {"text": "buzios", "limit": 5}))) == 0
    assert duplicate_calls(state(s, ("field_group_production", {"text": "buzios"}))) == 0
    a, b = {"field_group": "MERO", "start": "2025-01"}, {"start": "2025-01", "field_group": "MERO"}
    assert duplicate_calls(state(("field_group_production", a),
                                 ("field_group_production", b))) == 1  # key order only
    assert duplicate_calls(state(s, refused=[s])) == 1  # a refused repeat counts too
    assert duplicate_calls({}) == 0


def test_first_draft_flagged_is_1_0_or_null():
    regen = run([use(FETCH), say("Búzios produziu 1.197.657 bbl/d, 35% do pré-sal."),
                 say("Búzios produziu 1.197.657 bbl/d.")])["request_log"]["guardrail"]
    assert regen == {"checks": 2, "first_draft_flagged": 1, "ungrounded_first": 1,
                     "regenerated": True, "unconfirmed": 0}
    clean = run([use(FETCH), say(GROUNDED)])["request_log"]["guardrail"]
    assert clean["first_draft_flagged"] == 0 and not clean["regenerated"]
    assert guardrail({})["first_draft_flagged"] is None


def test_error_still_produces_a_line(caplog):
    with caplog.at_level(logging.INFO, logger=request_log.LOGGER):
        out = run([use(FETCH), RuntimeError("overloaded")])
    rec = out["request_log"]
    assert rec["status"] == "error" and rec["error_kind"] == "exception"
    assert rec["error"] == "RuntimeError: overloaded"
    assert rec["guardrail"]["first_draft_flagged"] is None
    assert len([r for r in caplog.records if r.name == request_log.LOGGER]) == 1


def test_timeout_error_kind():
    class Slow(FakeToolbox):
        async def call(self, name, args, call_id=""):
            await asyncio.sleep(1)

    out = run([use(FETCH)], settings=Settings(question_timeout_s=0.05), toolbox=Slow())
    assert out["request_log"]["error_kind"] == "timeout"
    assert out["request_log"]["latency_s"]["total"] >= 0.05


def test_a_broken_builder_never_breaks_the_answer(monkeypatch):
    def boom(*a, **k):
        raise KeyError("x")

    monkeypatch.setattr(request_log, "build", boom)
    out = run([use(FETCH), say(GROUNDED)], request_id="r1")
    assert out["status"] == "answered"
    assert out["request_log"] == {"schema": "request-log/v1", "request_id": "r1",
                                  "started_at": out["started_at"], "status": "answered",
                                  "log_error": "KeyError: 'x'"}
