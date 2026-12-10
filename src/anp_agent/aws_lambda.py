"""AWS Lambda handler: POST /ask behind API Gateway (REST API, Lambda proxy integration).

    {"question": "Quanto Búzios produziu em setembro de 2026?"}
    -> 200 {"answer": "...", "status": "answered", "request_id": "...", "notices": [...]}

The agent's state lives across warm invocations: one event loop, one anp-mcp subprocess and
session (warmed up), one LLM client and the prices are opened in the init phase and reused.
If the toolbox gave up on the server, the next invocation starts a new one. Each invocation
runs `answer()` on that loop with `request_id = context.aws_request_id`.

The question's time is what is left of the request, not a fixed number: API Gateway answers
504 at 29 s from the request's arrival, and after a cold start the init has already taken
part of that. `deadline()` takes the earlier of that limit and the Lambda's own, less a
margin; the question gets the time up to it, at most settings.question_timeout_s. Past it,
`answer()` gives the emergency answer, or our 504 with no LLM call when none was left.

The Anthropic key is read once from SSM Parameter Store (SecureString; the parameter's name
is in ANP_AGENT_API_KEY_PARAMETER) and passed to the client: it never enters the
environment. When that variable is set, ANTHROPIC_API_KEY is ignored. Without it (local
runs, the image smoke test in CI), the key is ANTHROPIC_API_KEY. No key, or an empty one,
fails the init with a clear message, as a failed SSM call does.

The request-log/v1 line goes to stdout, alone on its line, so Logs Insights discovers its
fields (docs/observability.md). The body never carries internal error text; the log does.
Decisions and alternatives: docs/adr/0003-serving-on-aws.md.
"""

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.client.stdio import StdioServerParameters

from anp_agent import llm, request_log
from anp_agent.config import ConfigError, Settings
from anp_agent.graph import AgentContext, answer
from anp_agent.mcp_client import AnpToolbox

MAX_BODY_BYTES = 4096
MAX_QUESTION_CHARS = 500  # the longest eval question has 96; the log keeps 200
KEY_PARAMETER = "ANP_AGENT_API_KEY_PARAMETER"
KEY_ENV = "ANTHROPIC_API_KEY"
PRICING = "ANP_AGENT_PRICING"
STDERR = Path("/dev/stderr")  # anp-mcp's stderr: the only writable directory is /tmp
STDERR_FALLBACK = Path("/tmp/anp-mcp.stderr.log")
GATEWAY_TIMEOUT_S = 29.0  # API Gateway's integration timeout, from the request's arrival
DEADLINE_MARGIN_S = 1.5  # the response's way back, and the clocks of two services
REDACTED = "[redacted]"
HEADERS = {"content-type": "application/json; charset=utf-8"}
OK_STATUSES = ("answered", "redacted", "budget_reached")
# (HTTP status, code, message) for the outcomes that are not an answer
ERRORS = {
    "empty_body": (400, 'The request body is empty. Send {"question": "..."}.'),
    "body_too_large": (413, f"The request body is larger than {MAX_BODY_BYTES} bytes."),
    "invalid_json": (400, 'The request body must be a JSON object: {"question": "..."}.'),
    "invalid_question": (400, '"question" must be a non-empty string.'),
    "question_too_long": (413, f"The question is longer than {MAX_QUESTION_CHARS} characters."),
    "data_unavailable": (503, "The data server is unavailable. Try again later."),
    "service_unavailable": (503, "The service could not start. Try again later."),
    "upstream_error": (502, "The language model could not answer. Try again later."),
    "timeout": (504, "The question took too long and no data had come back yet."),
    "internal_error": (500, "Internal error."),
}

log = logging.getLogger("anp_agent.lambda")
_log_handler: logging.Handler | None = None


class InvalidRequest(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Redact(logging.Filter):
    """Replaces the API key in any message, should one ever reach a log line."""

    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if self.secret in message:
            record.msg, record.args = message.replace(self.secret, REDACTED), None
        return True


def configure_logging(secret: str | None = None) -> logging.Handler:
    """The request log line on stdout, alone: no level, time or request id prefix (the
    runtime's root format would add them and hide the JSON from Logs Insights). Replaces the
    handler of an earlier call, so a retried init does not write each line twice."""
    global _log_handler
    logger = logging.getLogger(request_log.LOGGER)
    if _log_handler is not None:
        logger.removeHandler(_log_handler)
    handler = _log_handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    if secret:
        handler.addFilter(Redact(secret))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return handler


def api_key() -> str:
    """The Anthropic key: from SSM when ANP_AGENT_API_KEY_PARAMETER is set (ANTHROPIC_API_KEY
    is then ignored), else ANTHROPIC_API_KEY. ConfigError when there is none."""
    name = os.environ.get(KEY_PARAMETER)
    if name:
        import boto3

        ssm = boto3.client("ssm")
        key = ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
        if not key.strip():
            raise ConfigError(f"the SSM parameter {name} is empty")
        return key
    key = os.environ.get(KEY_ENV, "")
    if not key.strip():
        raise ConfigError(f"no Anthropic key: set {KEY_PARAMETER} (an SSM parameter name) "
                          f"or {KEY_ENV}")
    return key


def server() -> StdioServerParameters:
    """anp-mcp from this image, without the function's AWS credentials in its environment."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    return StdioServerParameters(command=sys.executable, args=["-m", "anp_mcp.server"], env=env)


def stderr_log() -> Path:
    try:
        STDERR.open("a").close()
        return STDERR
    except OSError:
        return STDERR_FALLBACK


@dataclass
class Service:
    """What lives across warm invocations."""

    loop: asyncio.AbstractEventLoop
    ctx: AgentContext
    stack: contextlib.AsyncExitStack | None = None

    @classmethod
    def start(cls, key: str) -> "Service":
        settings = Settings.from_env()
        prices = llm.load_prices(Path(os.environ.get(PRICING) or llm.PRICING), required=True)
        model = llm.make_llm(settings, api_key=key)
        loop = asyncio.new_event_loop()
        service = cls(loop, AgentContext(settings, None, model, prices))
        service.open_toolbox()
        return service

    def open_toolbox(self) -> None:
        self.stack = contextlib.AsyncExitStack()
        toolbox = self.loop.run_until_complete(self.stack.enter_async_context(
            AnpToolbox.start(self.ctx.settings, server(), stderr_log())))
        self.ctx = AgentContext(self.ctx.settings, toolbox, self.ctx.llm, self.ctx.prices)

    def reopen_toolbox(self) -> None:
        if self.stack is not None:
            with contextlib.suppress(Exception):
                self.loop.run_until_complete(self.stack.aclose())
        self.open_toolbox()

    def ask(self, question: str, request_id: str,
            deadline_at: float | None = None) -> dict[str, Any]:
        if not self.ctx.toolbox.available:
            log.warning("anp-mcp unavailable: starting a new server")
            self.reopen_toolbox()
        timeout_s = self.ctx.settings.question_timeout_s
        if deadline_at is not None:
            timeout_s = min(timeout_s, deadline_at - time.time())
        return self.loop.run_until_complete(
            answer(question, self.ctx, request_id=request_id, timeout_s=timeout_s))


_service: Service | None = None


def init() -> None:
    """The init phase: logging, the key and the service. A failure is logged and retried on
    the next invocation, which answers 503 meanwhile, whatever its body."""
    global _service
    key = None
    try:
        key = api_key()
        _service = Service.start(key)
    except Exception as e:  # noqa: BLE001 - no key, SSM denied, no prices, anp-mcp down
        log.error("init failed: %s", _describe(e, key))
    finally:
        configure_logging(key)


def parse(event: dict) -> str:
    """The question from an API Gateway proxy event, or InvalidRequest."""
    body = event.get("body") or ""
    raw = body.encode()
    if event.get("isBase64Encoded"):
        try:
            raw = base64.b64decode(raw, validate=True)
        except binascii.Error:
            raise InvalidRequest("invalid_json") from None
    if not raw.strip():
        raise InvalidRequest("empty_body")
    if len(raw) > MAX_BODY_BYTES:
        raise InvalidRequest("body_too_large")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise InvalidRequest("invalid_json") from None
    if not isinstance(data, dict):
        raise InvalidRequest("invalid_json")
    question = data.get("question")
    if not isinstance(question, str) or not question.strip():
        raise InvalidRequest("invalid_question")
    question = question.strip()
    if len(question) > MAX_QUESTION_CHARS:
        raise InvalidRequest("question_too_long")
    return question


def deadline(event: dict, context: Any) -> float:
    """When the question must end (epoch seconds): API Gateway's limit from the request's
    arrival (requestContext.requestTimeEpoch) or the Lambda's own, whichever comes first,
    less the margin. Without requestTimeEpoch (a direct invocation), the Lambda's alone."""
    end = time.time() + context.get_remaining_time_in_millis() / 1000
    arrived = (event.get("requestContext") or {}).get("requestTimeEpoch")
    if isinstance(arrived, int | float):
        end = min(end, arrived / 1000 + GATEWAY_TIMEOUT_S)
    return end - DEADLINE_MARGIN_S


def error_code(result: dict[str, Any]) -> str:
    if result.get("status") == "tool_unavailable":
        return "data_unavailable"
    return {"timeout": "timeout", "exception": "upstream_error"}.get(
        result.get("error_kind"), "internal_error")


def response(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": HEADERS,
            "body": json.dumps(body, ensure_ascii=False)}


def error(code: str, request_id: str) -> dict:
    status, message = ERRORS[code]
    return response(status, {"error": {"code": code, "message": message},
                             "request_id": request_id})


def handler(event: dict, context: Any) -> dict:
    request_id = context.aws_request_id
    deadline_at = deadline(event, context)  # before a retried init, which takes time too
    # The service before the body: a failed init answers 503 to any request, so the 400 of
    # infra/warm.sh proves the init completed.
    if _service is None:
        init()
        if _service is None:
            return error("service_unavailable", request_id)
    try:
        question = parse(event)
    except InvalidRequest as e:
        return error(e.code, request_id)
    try:
        result = _service.ask(question, request_id, deadline_at)
    except Exception as e:  # noqa: BLE001 - answer() itself does not raise; anything else
        log.error("request %s failed: %s", request_id, _describe(e, None))
        return error("internal_error", request_id)
    if result.get("status") not in OK_STATUSES:
        return error(error_code(result), request_id)
    return response(200, {"answer": result["answer"], "status": result["status"],
                          "request_id": request_id, "notices": result.get("notices", [])})


def _describe(e: BaseException, secret: str | None) -> str:
    text = f"{type(e).__name__}: {e}"[:300]
    return text.replace(secret, REDACTED) if secret else text


if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):  # on Lambda (or its emulator): the init phase
    init()
