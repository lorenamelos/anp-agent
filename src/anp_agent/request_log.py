"""One structured log line per question (schema request-log/v1; docs/observability.md).

`build()` turns the final state of `graph.answer()` into a flat, serialisable record: what
operations needs (identity, counts, tokens, cost, latency per stage, guardrail, outcome) and
nothing it does not (the answer text, tool results, tool argument values, prompts). `emit()`
writes it, as one JSON line, to the `anp_agent.request` logger. The library adds no handler
(the package logger has a NullHandler): the CLI's `--log-request` sends it to stderr, the
Lambda to stdout, and the eval runner stores the record that `answer()` returns.

The field names are a contract with the dashboard's queries. Adding an optional field keeps
v1; renaming, removing or changing the meaning of one makes v2.
"""

import hashlib
import json
import logging
import math
import os
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from anp_agent.budget import CALCULATOR, NOT_EXECUTED

SCHEMA = "request-log/v1"
LOGGER = "anp_agent.request"
QUESTION_CHARS = 200  # the longest eval question has 96
ERROR_CHARS = 200
TOOL_ERROR_CHARS = 120  # server or code text, never the user's

try:
    AGENT_VERSION = version("anp-agent")
except PackageNotFoundError:  # running from source without the package installed
    AGENT_VERSION = "0.0.0+unknown"


def _floor_ms(seconds: float) -> float:
    return math.floor(seconds * 1000) / 1000


def _ceil_ms(seconds: float) -> float:
    return math.ceil(seconds * 1000) / 1000


def _arg_keys(args: Any) -> list[str]:
    return sorted(str(k) for k in args) if isinstance(args, dict) else []


def _call_key(name: str, args: Any) -> str:
    return name + "\0" + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


def tool_calls(state: dict) -> list[dict]:
    """Every call the model asked for: the executed ones in order, then the ones a cap (or
    final mode) refused. Names, statuses, seconds and argument names only."""
    out = []
    for r in state.get("tool_records", []):
        item = {"name": r["name"], "status": r["status"], "seconds": round(r["seconds"], 3),
                "arg_keys": _arg_keys(r.get("args"))}
        if r["status"] != "ok":
            item["error"] = (r.get("result_text") or "")[:TOOL_ERROR_CHARS]
        out.append(item)
    for c in state.get("not_executed", []):
        kind = "calculator" if c["name"] == CALCULATOR else "tool-call"
        out.append({"name": c["name"], "status": "not_executed", "seconds": 0.0,
                    "arg_keys": _arg_keys(c.get("args")),
                    "error": NOT_EXECUTED.format(kind=kind)[:TOOL_ERROR_CHARS]})
    return out


def duplicate_calls(state: dict) -> int:
    """Calls that repeat the exact name and arguments of an earlier call of this question,
    executed or refused. Argument key order does not matter; any other difference does."""
    calls = [*state.get("tool_records", []), *state.get("not_executed", [])]
    keys = [_call_key(c["name"], c.get("args")) for c in calls]
    return len(keys) - len(set(keys))


def latency(state: dict) -> dict[str, float]:
    """Seconds per stage. Parts are floored and the total ceiled to the millisecond, so the
    parts never add up to more than the total; `other` is the rest (graph, finalize,
    emergency answer, and any LLM call that failed or was cut by the timeout)."""
    llm = _floor_ms(sum(e.get("seconds", 0.0) for e in state.get("llm_log", [])))
    tools = _floor_ms(sum(r["seconds"] for r in state.get("tool_records", [])))
    guardrail = _floor_ms(state.get("guardrail_seconds", 0.0)
                          + state.get("redact_seconds", 0.0))
    total = max(_ceil_ms(state.get("elapsed_s", 0.0)), round(llm + tools + guardrail, 3))
    other = round(max(0.0, total - llm - tools - guardrail), 3)
    return {"total": total, "llm": llm, "tools": tools, "guardrail": guardrail,
            "other": other}


def guardrail(state: dict) -> dict:
    reports = state.get("reports", [])
    first = reports[0] if reports else None
    return {"checks": len(reports),
            "first_draft_flagged": None if first is None else int(not first["ok"]),
            "ungrounded_first": len(first["ungrounded"]) if first else 0,
            "regenerated": state.get("regen_count", 0) > 0,
            "unconfirmed": len(state.get("removed", []))}


def build(state: dict, *, model: str, provider: str,
          data_latest_month: str | None = None) -> dict:
    """The request-log/v1 record of a finished question (pure; no I/O)."""
    question = state.get("question", "")
    log = state.get("llm_log", [])
    tokens = {k: sum(e.get(k, 0) for e in log)
              for k in ("input", "output", "cache_read", "cache_write")}
    records = state.get("tool_records", [])
    calls = tool_calls(state)
    error = state.get("error")
    timeout_s = state.get("timeout_s")
    return {
        "schema": SCHEMA,
        "request_id": state.get("request_id"),
        "started_at": state.get("started_at"),
        "agent_version": AGENT_VERSION,
        "agent_commit": os.environ.get("ANP_AGENT_COMMIT") or None,
        "provider": provider,
        "model": model,
        "data_latest_month": data_latest_month,
        "question": question[:QUESTION_CHARS],
        "question_chars": len(question),
        "question_truncated": len(question) > QUESTION_CHARS,
        "question_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest()[:16],
        "language": state.get("language"),
        "tool_calls": calls,
        "counts": {
            "llm_calls": state.get("llm_calls", 0),
            "tool_calls": state.get("tool_calls_used", 0),
            "calculator_calls": state.get("calculator_calls_used", 0),
            "tool_errors": sum(r["status"] != "ok" for r in records),
            "not_executed": len(state.get("not_executed", [])),
            "duplicate_tool_calls": duplicate_calls(state),
        },
        "tokens": {**tokens, "total": state.get("tokens_used", 0)},
        "usd": state.get("usd_used", 0.0),
        "latency_s": latency(state),
        "timeout_s": None if timeout_s is None else round(timeout_s, 3),
        "guardrail": guardrail(state),
        "status": state.get("status"),
        "budget_reached": state.get("status") == "budget_reached",
        "token_limited": state.get("token_limited", False),
        "no_llm": state.get("no_llm", False),
        "error_kind": state.get("error_kind"),
        "error": error[:ERROR_CHARS] if error else None,
        "answer_chars": len(state.get("answer") or ""),
        "notices": len(state.get("notices", [])),
    }


def record(state: dict, **kwargs) -> dict:
    """`build()`, or a minimal record if building fails: logging never breaks an answer."""
    try:
        return build(state, **kwargs)
    except Exception as e:  # noqa: BLE001 - any bug here must not reach the user
        return {"schema": SCHEMA, "request_id": state.get("request_id"),
                "started_at": state.get("started_at"), "status": state.get("status"),
                "log_error": f"{type(e).__name__}: {e}"[:ERROR_CHARS]}


def emit(rec: dict) -> None:
    logging.getLogger(LOGGER).info(json.dumps(rec, ensure_ascii=False, separators=(",", ":"),
                                              default=str))
