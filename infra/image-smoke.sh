#!/usr/bin/env bash
# Smoke test of the Lambda image, offline and free (docs/adr/0004-image-checks-in-ci.md).
# The image runs as on Lambda (read-only filesystem, /tmp writable, the runtime interface
# emulator of the base image) and with no network at all, so no call can reach Anthropic or
# AWS. The key is a placeholder: the init needs one, and nothing ever sends it.
#
#   infra/image-smoke.sh anp-agent:ci
#
# Checks: three bodies the handler rejects before any LLM call (400 invalid_json, 400
# empty_body, 413 question_too_long), which it answers only after a complete init; the init
# itself (no "init failed", anp-mcp still running, which it is only after its warm-up query
# read the data); nothing written, not even to /tmp; the imports and a duckdb query on the
# dataset; and, in a second container with no key, that the init fails closed (503
# service_unavailable to the same invalid body). The first invocation, which includes the
# init, must take less than Lambda's 10 s limit for the init phase.
# With GITHUB_STEP_SUMMARY set (in CI), the results also go to the job's summary.
set -euo pipefail

image=${1:?usage: infra/image-smoke.sh IMAGE}
name=anp-agent-smoke
nokey=anp-agent-smoke-nokey
summary=${GITHUB_STEP_SUMMARY:-/dev/null}
init_limit_s=10
failed=0

docker rm -f "$name" "$nokey" >/dev/null 2>&1 || true
trap 'docker rm -f "$name" "$nokey" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$name" --platform linux/arm64 --read-only --tmpfs /tmp --network none \
  -e AWS_LAMBDA_FUNCTION_NAME=anp-agent-ask -e AWS_LAMBDA_FUNCTION_MEMORY_SIZE=1024 \
  -e AWS_LAMBDA_FUNCTION_TIMEOUT=28 -e ANP_AGENT_QUESTION_TIMEOUT_S=25 \
  -e ANP_AGENT_COMMIT=smoke -e ANTHROPIC_API_KEY=ci-smoke-placeholder "$image" >/dev/null

# From inside the container: with --network none there is no port to publish.
invoke() {  # $1 the event, $2 the container (default: the one with the key)
  docker exec "${2:-$name}" curl -sS -m 30 --retry 20 --retry-delay 1 --retry-connrefused \
    -X POST localhost:8080/2015-03-31/functions/function/invocations -d "$1"
}

result() {  # $1 the check, $2 ok or the failure
  if [ "$2" = ok ]; then
    echo "| $1 | ✅ |" >> "$summary"
    echo "ok   $1"
  else
    echo "| $1 | ❌ $2 |" >> "$summary"
    echo "FAIL $1: $2"
    failed=1
  fi
}

expect() {  # $1 the check, $2 the event, $3 the status, $4 the error code, $5 the container
  local response got
  response=$(invoke "$2" "${5:-}")
  got=$(python3 -c 'import json, sys; r = json.loads(sys.argv[1]);
print(r["statusCode"], json.loads(r["body"])["error"]["code"])' "$response" 2>/dev/null) \
    || got="unexpected response: ${response:0:200}"
  if [ "$got" = "$3 $4" ]; then result "$1" ok; else result "$1" "$got"; fi
}

{ echo "### Smoke test"; echo; echo "| Check | Result |"; echo "|---|---|"; } >> "$summary"

start=$(python3 -c 'import time; print(time.time())')
expect "invalid JSON: 400 invalid_json" '{"body": "{", "isBase64Encoded": false}' 400 invalid_json
first_s=$(python3 -c "import time; print(f'{time.time() - ${start}:.2f}')")
expect "empty body: 400 empty_body" '{"body": "", "isBase64Encoded": false}' 400 empty_body
long=$(printf 'a%.0s' $(seq 501))
expect "501 characters: 413 question_too_long" \
  "{\"body\": \"{\\\"question\\\": \\\"$long\\\"}\", \"isBase64Encoded\": false}" \
  413 question_too_long

logs=$(docker logs "$name" 2>&1)
if grep -q "init failed" <<< "$logs"; then
  result "init completed" "$(grep -m1 "init failed" <<< "$logs")"
elif docker exec "$name" sh -c 'grep -qa anp_mcp.server /proc/[0-9]*/cmdline'; then
  result "init completed (anp-mcp up after its warm-up)" ok
else
  result "init completed" "anp-mcp is not running"
fi

if python3 -c "import sys; sys.exit(float(sys.argv[1]) >= $init_limit_s)" "$first_s"; then
  result "first invocation, init included: ${first_s} s (limit ${init_limit_s} s)" ok
else
  result "first invocation, init included" "${first_s} s, over ${init_limit_s} s"
fi
init_report=$(grep -m1 "INIT REPORT" <<< "$logs" || true)

written=$(docker diff "$name"; docker exec "$name" ls -A /tmp)
if [ -z "$written" ]; then
  result "nothing written, not even to /tmp" ok
else
  result "nothing written, not even to /tmp" "$(tr '\n' ' ' <<< "$written")"
fi

rows=$(docker run --rm --platform linux/arm64 --read-only --tmpfs /tmp --network none \
  --entrypoint python "$image" -c 'import os, duckdb, anp_agent.aws_lambda, anp_mcp.server
data = os.environ["ANP_MCP_DATA_DIR"] + "/field_group_month.parquet"
print(duckdb.execute("select count(*) from read_parquet(?)", [data]).fetchone()[0])' \
  2>&1) || true
if [[ "$rows" =~ ^[1-9][0-9]*$ ]]; then
  result "imports, and duckdb reads the dataset ($rows rows)" ok
else
  result "imports, and duckdb reads the dataset" "${rows:0:200}"
fi

# The same image with no key: the init must fail, and fail closed. No SSM parameter is set,
# so boto3 is never called; AWS_EC2_METADATA_DISABLED is a safety net all the same.
docker run -d --name "$nokey" --platform linux/arm64 --read-only --tmpfs /tmp --network none \
  -e AWS_LAMBDA_FUNCTION_NAME=anp-agent-ask -e AWS_EC2_METADATA_DISABLED=true "$image" >/dev/null
start=$(python3 -c 'import time; print(time.time())')
expect "no key: 503 service_unavailable to an invalid body" \
  '{"body": "{", "isBase64Encoded": false}' 503 service_unavailable "$nokey"
nokey_s=$(python3 -c "import time; print(f'{time.time() - ${start}:.2f}')")
if docker logs "$nokey" 2>&1 | grep -q "init failed: ConfigError: no Anthropic key"; then
  result "no key: \"init failed\" logged, answer in ${nokey_s} s" ok
else
  result "no key: \"init failed\" logged" "$(docker logs "$nokey" 2>&1 | tail -3)"
fi

if [ -n "$init_report" ]; then
  { echo; echo "Emulator: \`$init_report\`"; } >> "$summary"
fi
if [ "$failed" -ne 0 ]; then
  echo "== container log"
  echo "$logs"
fi
exit "$failed"
