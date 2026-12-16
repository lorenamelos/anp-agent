#!/usr/bin/env bash
# Run the Lambda image locally as Lambda would (read-only filesystem, /tmp writable, the
# runtime interface emulator built into the base image) and send one question through an
# API Gateway proxy event. A real question calls the Anthropic API and costs about US$ 0.001.
#
#   ANTHROPIC_API_KEY must be set in your shell; it is passed to the container by name only
#   (docker run -e ANTHROPIC_API_KEY), never written to a file.
#
#   infra/local-ask.sh "Quanto Búzios produziu em setembro de 2026?"
#   IMAGE=askfunction:latest infra/local-ask.sh "..."    # the image sam build made
set -euo pipefail

question=${1:?usage: infra/local-ask.sh "question"}
image=${IMAGE:-anp-agent:local}
name=anp-agent-local-ask
port=${PORT:-9000}
: "${ANTHROPIC_API_KEY:?set ANTHROPIC_API_KEY in this shell}"

docker rm -f "$name" >/dev/null 2>&1 || true
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$name" --platform linux/arm64 --read-only --tmpfs /tmp \
  -p "127.0.0.1:${port}:8080" \
  -e AWS_LAMBDA_FUNCTION_NAME=anp-agent-ask -e AWS_LAMBDA_FUNCTION_MEMORY_SIZE=1024 \
  -e AWS_LAMBDA_FUNCTION_TIMEOUT=28 -e ANP_AGENT_QUESTION_TIMEOUT_S=25 \
  -e ANP_AGENT_COMMIT="$(git rev-parse --short HEAD)-local" \
  -e ANTHROPIC_API_KEY "$image" >/dev/null
sleep 2

body=$(python3 -c 'import json, sys; print(json.dumps({"body": json.dumps({"question": sys.argv[1]}), "isBase64Encoded": False}))' "$question")
response=$(curl -sS -X POST "http://127.0.0.1:$port/2015-03-31/functions/function/invocations" -d "$body")

echo "== response"
python3 -c 'import json, sys; r = json.loads(sys.argv[1]); print("HTTP", r["statusCode"]); print(json.dumps(json.loads(r["body"]), ensure_ascii=False, indent=2))' "$response"
echo "== request log (stdout of the function)"
docker logs "$name" 2>&1 | grep '^{"schema":"request-log/v1"' || echo "(no request log line)"
echo "== init and duration"
docker logs "$name" 2>&1 | grep -E 'INIT REPORT|^REPORT' || true
