import asyncio
import base64
import json
import logging
import os
import sys
import time
from types import SimpleNamespace

import pytest

from anp_agent import aws_lambda, request_log
from anp_agent.config import ConfigError, Settings
from anp_agent.graph import AgentContext
from anp_agent.llm import load_prices
from tests.test_graph import FETCH, QUESTION, FakeToolbox, ScriptedLLM, SlowLLM, say, use

SECRET = "sk-ant-api03-test-secret-value"
GROUNDED = "Em setembro de 2026, Búzios produziu 1.197.657 bbl/d."


class Context:
    """The Lambda context: the request id and the time left (28 s, the function's timeout)."""

    aws_request_id = "8f1c2d3e-0000-4000-8000-000000000001"

    def __init__(self, remaining_ms=28_000):
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self):
        return self.remaining_ms


CONTEXT = Context()


class Toolbox(FakeToolbox):
    available = True


def event(body, b64=False, waited_s=None):
    """An API Gateway proxy event; `waited_s`: how long ago the request reached API Gateway
    (requestContext.requestTimeEpoch), e.g. a cold start's init. None: a direct invocation."""
    if isinstance(body, dict):
        body = json.dumps(body)
    if b64 and body is not None:
        body = base64.b64encode(body.encode()).decode()
    out = {"httpMethod": "POST", "path": "/ask", "body": body, "isBase64Encoded": b64}
    if waited_s is not None:
        out["requestContext"] = {"requestTimeEpoch": int((time.time() - waited_s) * 1000)}
    return out


def call(body, context=CONTEXT, **kw):
    out = aws_lambda.handler(event(body, **kw), context)
    return out["statusCode"], json.loads(out["body"]), out


@pytest.fixture
def service(monkeypatch):
    """A warm service over the fake toolbox and a scripted LLM."""
    loop = asyncio.new_event_loop()

    def use_script(script, toolbox=None, llm_class=ScriptedLLM):
        llm = llm_class(script=script, requests=[])
        settings = Settings(question_timeout_s=25)  # as in infra/template.yaml
        ctx = AgentContext(settings, toolbox or Toolbox(), llm, load_prices())
        monkeypatch.setattr(aws_lambda, "_service", aws_lambda.Service(loop, ctx))
        return aws_lambda._service
    yield use_script
    loop.close()


@pytest.fixture
def stdout_log():
    """The Lambda's logging set up as in its init; restored afterwards."""
    logger = logging.getLogger(request_log.LOGGER)
    saved = logger.handlers[:], logger.propagate, logger.level
    yield aws_lambda.configure_logging
    logger.handlers[:] = saved[0]
    logger.propagate, logger.level = saved[1], saved[2]
    aws_lambda._log_handler = None


class ReadyService:
    """A started service that an invalid request must never reach."""

    def ask(self, *args, **kwargs):
        raise AssertionError("an invalid request must not reach the agent")


@pytest.fixture
def ready_service(monkeypatch):
    monkeypatch.setattr(aws_lambda, "_service", ReadyService())


@pytest.mark.parametrize(("body", "b64", "status", "code"), [
    (None, False, 400, "empty_body"),
    ("", False, 400, "empty_body"),
    ("   ", False, 400, "empty_body"),
    ("{not json", False, 400, "invalid_json"),
    ('["a list"]', False, 400, "invalid_json"),
    ("!!not base64!!", True, 400, "invalid_json"),
    ({"q": "no question key"}, False, 400, "invalid_question"),
    ({"question": ""}, False, 400, "invalid_question"),
    ({"question": "   "}, False, 400, "invalid_question"),
    ({"question": 42}, False, 400, "invalid_question"),
    ({"question": "x" * 501}, False, 413, "question_too_long"),
    ({"question": "x" * 5000}, False, 413, "body_too_large"),
    ({"question": "x" * 5000}, True, 413, "body_too_large"),
])
def test_invalid_requests(ready_service, body, b64, status, code):
    if body == "!!not base64!!":  # sent as is, flagged as base64
        out = aws_lambda.handler({"body": body, "isBase64Encoded": True}, CONTEXT)
        got_status, got = out["statusCode"], json.loads(out["body"])
    else:
        got_status, got, _ = call(body, b64=b64)
    assert got_status == status
    assert got["error"]["code"] == code and got["error"]["message"]
    assert got["request_id"] == CONTEXT.aws_request_id


def test_question_limits_are_inclusive(service):
    service([say("Sem números.")])
    assert call({"question": "x" * 500})[0] == 200
    service([say("Sem números.")])
    assert call({"question": "  " + "x" * 500 + "  "})[0] == 200  # stripped first


def test_answer(service):
    svc = service([use(FETCH), say(GROUNDED)])
    status, body, raw = call({"question": QUESTION})
    assert status == 200 and raw["headers"]["content-type"].startswith("application/json")
    assert set(body) == {"answer", "status", "request_id", "notices"}
    assert body["status"] == "answered" and body["answer"].startswith(GROUNDED)
    assert body["request_id"] == CONTEXT.aws_request_id
    assert body["notices"] == ["Dados de jul–set/2026 ainda podem ser revisados pela ANP."]
    assert svc.ctx.toolbox.calls == [FETCH]
    assert "1.197.657" in raw["body"]  # UTF-8 text, not \\u escapes
    assert "\\u00" not in raw["body"]


def test_base64_body(service):
    service([say("Sem números.")])
    assert call({"question": QUESTION}, b64=True)[0] == 200


def test_budget_reached_is_an_answer(service):
    service([use(FETCH, ("field_group_production", {"field_group": "MERO"})),
             say("Búzios: 1.197.657 bbl/d.")])
    aws_lambda._service.ctx = AgentContext(Settings(max_tool_calls=1),
                                           aws_lambda._service.ctx.toolbox,
                                           aws_lambda._service.ctx.llm, load_prices())
    status, body, _ = call({"question": QUESTION})
    assert status == 200 and body["status"] == "budget_reached" and body["notices"]


@pytest.mark.parametrize(("result", "status", "code"), [
    ({"status": "tool_unavailable"}, 503, "data_unavailable"),
    ({"status": "error", "error_kind": "exception"}, 502, "upstream_error"),
    ({"status": "error", "error_kind": "timeout"}, 504, "timeout"),
    ({"status": "error", "error_kind": "recursion_limit"}, 500, "internal_error"),
])
def test_outcomes_that_are_not_answers(service, monkeypatch, result, status, code):
    service([])

    async def fake_answer(question, ctx, request_id=None, timeout_s=None):
        return {**result, "error": f"internal detail {SECRET}", "answer": "partial"}
    monkeypatch.setattr(aws_lambda, "answer", fake_answer)
    got_status, body, raw = call({"question": QUESTION})
    assert (got_status, body["error"]["code"]) == (status, code)
    assert "internal detail" not in raw["body"] and SECRET not in raw["body"]
    assert "answer" not in body


def test_real_outcomes(service):
    service([use(FETCH), RuntimeError(f"overloaded {SECRET}")])
    status, body, raw = call({"question": QUESTION})
    assert (status, body["error"]["code"]) == (502, "upstream_error")
    assert SECRET not in raw["body"] and "overloaded" not in raw["body"]
    service([use(FETCH)], toolbox=Toolbox(broken=True))
    assert call({"question": QUESTION})[1]["error"]["code"] == "data_unavailable"


def test_unexpected_exception_is_500(service, monkeypatch):
    svc = service([])
    monkeypatch.setattr(svc, "ask", lambda *args: 1 / 0)
    status, body, _ = call({"question": QUESTION})
    assert (status, body["error"]["code"]) == (500, "internal_error")


def test_request_log_on_stdout_alone_with_the_request_id(service, stdout_log, capsys):
    stdout_log(SECRET)
    service([use(FETCH), say(GROUNDED)])
    call({"question": QUESTION})
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and lines[0].startswith('{"schema":"request-log/v1"')
    rec = json.loads(lines[0])  # pure JSON: no level, time or request id prefix
    assert rec["request_id"] == CONTEXT.aws_request_id and rec["status"] == "answered"
    logger = logging.getLogger(request_log.LOGGER)
    assert logger.propagate is False
    assert logger.handlers[-1].stream is sys.stdout
    stdout_log(SECRET)  # a retried init replaces the handler: still one line per request
    service([say("Sem números.")])
    call({"question": QUESTION})
    assert len(capsys.readouterr().out.splitlines()) == 1


def test_the_secret_never_reaches_the_log_or_the_body(service, stdout_log, capsys):
    stdout_log(SECRET)
    service([use(FETCH), RuntimeError(f"invalid x-api-key {SECRET}")])
    _, _, raw = call({"question": f"o que é {SECRET}?"})
    out = capsys.readouterr().out
    assert SECRET not in out and SECRET not in raw["body"]
    assert aws_lambda.REDACTED in out  # the error text and the question, filtered


SSM_CALLS: list[dict] = []


class FakeSSM:
    value = SECRET

    def get_parameter(self, **kw):
        SSM_CALLS.append(kw)
        return {"Parameter": {"Value": self.value}}


@pytest.fixture
def ssm(monkeypatch):
    """boto3's SSM client, faked; ANP_AGENT_API_KEY_PARAMETER set."""
    fake = FakeSSM()
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda name: fake))
    monkeypatch.setenv("ANP_AGENT_API_KEY_PARAMETER", "/anp-agent/anthropic-api-key")
    SSM_CALLS.clear()
    return fake


def test_init_reads_the_key_from_ssm_once_and_keeps_it_out_of_the_environment(
        ssm, monkeypatch, stdout_log, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(aws_lambda, "_service", None)
    started = {}

    def start(key):
        started["key"] = key
        return "service"
    monkeypatch.setattr(aws_lambda.Service, "start", staticmethod(start))
    aws_lambda.init()
    assert aws_lambda._service == "service" and started["key"] == SECRET
    assert SSM_CALLS == [{"Name": "/anp-agent/anthropic-api-key", "WithDecryption": True}]
    assert SECRET not in "".join(f"{k}={v}" for k, v in os.environ.items())


def test_the_parameter_wins_over_the_environment(ssm, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-the-environment")
    assert aws_lambda.api_key() == SECRET
    assert len(SSM_CALLS) == 1


def test_an_empty_parameter_is_an_error(ssm, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-the-environment")
    ssm.value = " "
    with pytest.raises(ConfigError, match="/anp-agent/anthropic-api-key is empty"):
        aws_lambda.api_key()


def test_without_the_parameter_the_key_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("ANP_AGENT_API_KEY_PARAMETER", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    assert aws_lambda.api_key() == "test-key-not-real"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_key_at_all_fails_the_init_early_and_clearly(monkeypatch, stdout_log, caplog, value):
    monkeypatch.delenv("ANP_AGENT_API_KEY_PARAMETER", raising=False)
    if value is None:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    else:
        monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    monkeypatch.setattr(aws_lambda, "_service", None)
    started = []
    monkeypatch.setattr(aws_lambda.Service, "start", staticmethod(started.append))
    with caplog.at_level(logging.ERROR, logger="anp_agent.lambda"):
        assert call({"question": QUESTION})[1]["error"]["code"] == "service_unavailable"
    assert started == []
    assert ("init failed: ConfigError: no Anthropic key: set ANP_AGENT_API_KEY_PARAMETER"
            in caplog.text)


def test_a_failed_init_answers_503_and_is_retried(monkeypatch, stdout_log, caplog):
    monkeypatch.delenv("ANP_AGENT_API_KEY_PARAMETER", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(aws_lambda, "_service", None)
    attempts = []

    def start(key):
        attempts.append(key)
        raise FileNotFoundError("no prices in /var/task/pricing.yaml")
    monkeypatch.setattr(aws_lambda.Service, "start", staticmethod(start))
    with caplog.at_level(logging.ERROR, logger="anp_agent.lambda"):
        assert call({"question": QUESTION})[1]["error"]["code"] == "service_unavailable"
        assert call({"question": QUESTION})[0] == 503
    assert len(attempts) == 2
    assert "init failed: FileNotFoundError: no prices" in caplog.text


@pytest.fixture
def failed_init(monkeypatch):
    """No service yet; each init attempt is recorded and, by default, fails."""
    monkeypatch.delenv("ANP_AGENT_API_KEY_PARAMETER", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(aws_lambda, "_service", None)
    attempts = []

    def start(key):
        attempts.append(key)
        raise FileNotFoundError("no prices in /var/task/pricing.yaml")
    monkeypatch.setattr(aws_lambda.Service, "start", staticmethod(start))
    return attempts


def test_a_failed_init_answers_503_even_to_an_invalid_body(failed_init, stdout_log, caplog):
    with caplog.at_level(logging.ERROR, logger="anp_agent.lambda"):
        status, body, _ = call("{not json")
    assert (status, body["error"]["code"]) == (503, "service_unavailable")
    assert len(failed_init) == 1
    assert "init failed: FileNotFoundError: no prices" in caplog.text


def test_an_init_that_succeeds_on_retry_then_validates_the_body(
        failed_init, monkeypatch, stdout_log):
    monkeypatch.setattr(aws_lambda.Service, "start", staticmethod(lambda key: ReadyService()))
    status, body, _ = call("{not json")
    assert (status, body["error"]["code"]) == (400, "invalid_json")
    assert isinstance(aws_lambda._service, ReadyService)


def test_no_key_at_all_answers_503_to_an_invalid_body(monkeypatch, stdout_log, caplog):
    monkeypatch.delenv("ANP_AGENT_API_KEY_PARAMETER", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(aws_lambda, "_service", None)
    with caplog.at_level(logging.ERROR, logger="anp_agent.lambda"):
        assert call("{not json")[:2] == (503, {
            "error": {"code": "service_unavailable",
                      "message": aws_lambda.ERRORS["service_unavailable"][1]},
            "request_id": CONTEXT.aws_request_id})
    assert "init failed: ConfigError: no Anthropic key" in caplog.text


def test_service_start_requires_prices(monkeypatch, tmp_path):
    monkeypatch.setenv("ANP_AGENT_PRICING", str(tmp_path / "missing.yaml"))
    with pytest.raises(FileNotFoundError, match="no prices"):
        aws_lambda.Service.start("sk-ant-x")


def test_an_unavailable_toolbox_is_replaced(service, monkeypatch):
    svc = service([say("Sem números.")])
    svc.ctx.toolbox.available = False
    reopened = []
    monkeypatch.setattr(svc, "reopen_toolbox", lambda: reopened.append(True))
    assert call({"question": QUESTION})[0] == 200
    assert reopened == [True]


def test_the_server_gets_no_aws_credentials(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "aws-token")
    monkeypatch.setenv("ANP_MCP_DATA_DIR", "/opt/anp-data")
    env = aws_lambda.server().env
    assert not any(k.startswith("AWS_") for k in env)
    assert env["ANP_MCP_DATA_DIR"] == "/opt/anp-data"


@pytest.fixture
def timeouts(monkeypatch):
    """The timeout_s each question ran with, from its request log."""
    seen = []
    real = aws_lambda.answer

    async def spy(question, ctx, request_id=None, timeout_s=None):
        out = await real(question, ctx, request_id=request_id, timeout_s=timeout_s)
        seen.append(out["request_log"]["timeout_s"])
        return out
    monkeypatch.setattr(aws_lambda, "answer", spy)
    return seen


def test_a_warm_question_gets_the_full_question_timeout(service, timeouts):
    service([say("Sem números.")])
    assert call({"question": QUESTION}, waited_s=0.05)[0] == 200
    assert timeouts == [25]  # 29 - 0.05 - 1.5 = 27.45 is more than the 25 s cap


def test_after_a_cold_start_the_question_gets_what_is_left(service, timeouts):
    service([say("Sem números.")])
    assert call({"question": QUESTION}, waited_s=5.6)[0] == 200  # the init took 5.6 s
    assert timeouts == [pytest.approx(29 - 5.6 - 1.5, abs=0.1)]


def test_the_lambda_clock_counts_when_it_ends_first(service, timeouts):
    service([say("Sem números.")])
    assert call({"question": QUESTION}, context=Context(10_000), waited_s=0.05)[0] == 200
    service([say("Sem números.")])
    assert call({"question": QUESTION}, context=Context(20_000))[0] == 200  # direct: no epoch
    assert timeouts == [pytest.approx(10 - 1.5, abs=0.1), pytest.approx(20 - 1.5, abs=0.1)]


def test_no_time_left_on_arrival_is_our_504_without_an_llm_call(service, timeouts):
    svc = service([say("Sem números.")])
    status, body, raw = call({"question": QUESTION}, waited_s=28)  # 29 - 28 - 1.5 < 0
    assert status == 504 and body["error"]["code"] == "timeout"
    assert body["error"]["message"] and body["request_id"] == CONTEXT.aws_request_id
    assert raw["headers"]["content-type"].startswith("application/json")
    assert svc.ctx.llm.requests == [] and timeouts[0] < 0


def test_a_reduced_deadline_that_runs_out_gives_the_emergency_answer_or_our_504(service):
    service([use(FETCH)], llm_class=SlowLLM)  # a tool result, then the LLM hangs
    status, body, _ = call({"question": QUESTION}, waited_s=29 - 1.5 - 0.3)
    assert status == 200 and body["status"] == "budget_reached"
    assert "limite de tempo" in body["answer"]
    service([], llm_class=SlowLLM)  # hangs before any tool result
    status, body, _ = call({"question": QUESTION}, waited_s=29 - 1.5 - 0.3)
    assert (status, body["error"]["code"]) == (504, "timeout")
