#!/usr/bin/env bash
# After a deploy: warm one execution environment and check the whole path (API key, usage
# plan, API, Lambda init) without calling the Anthropic API. It sends a body that is not
# JSON. A 400 invalid_json means the init completed (SSM read, client built, anp-mcp up
# with its warm-up query), with no LLM call; a failed init answers 503
# service_unavailable to any body. It does not prove that Anthropic accepts the key: a
# real question does.
#
#   infra/warm.sh                      # the stack in samconfig.toml: anp-agent, us-east-1
#   STACK=anp-agent AWS_REGION=us-east-1 infra/warm.sh
#
# The API key's value goes to a temporary header file (mode 600, removed on exit), never to
# the terminal or the command line. In GitHub Actions it is masked first, so a log line can
# never show it. It retries, for up to 3 minutes:
#   403  a new key takes about a minute to reach the usage plan;
#   504  the first cold start of a new image can pass API Gateway's 29 s (ADR 0003);
#   503  service_unavailable from the handler, 3 times at most: each request retries the
#        init, which covers a transient SSM failure. A 503 without that body comes from
#        the infrastructure, and fails at once.
# It warms one environment only, until Lambda recycles it; later cold starts are covered by
# the per-request deadline in src/anp_agent/aws_lambda.py.
set -euo pipefail

stack=${STACK:-anp-agent}
region=${AWS_REGION:-us-east-1}
output() {
  aws cloudformation describe-stacks --region "$region" --stack-name "$stack" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
url=$(output AskUrl)
key_id=$(output ApiKeyId)
log_group=$(output LogGroupName)

header=$(mktemp)
body=$(mktemp)
trap 'rm -f "$header" "$body"' EXIT
chmod 600 "$header"
key=$(aws apigateway get-api-key --region "$region" --api-key "$key_id" --include-value \
  --query value --output text)
if [ "${GITHUB_ACTIONS:-}" = true ]; then echo "::add-mask::${key}"; fi
printf 'x-api-key: %s\n' "${key}" > "$header"
unset key

# The handler's error code in a response body, or nothing.
code_in() {
  python3 -c 'import json, sys
try: print(json.load(open(sys.argv[1]))["error"]["code"])
except Exception: pass' "$1"
}

end=$((SECONDS + 180))
init_failures=0
while true; do
  code=$(curl -sS -m 40 -o "$body" -w '%{http_code}' -X POST "$url" -H @"$header" \
    -H 'content-type: application/json' -d '{not json' || echo 000)
  echo "$(date -u +%T) HTTP $code"
  if [ "$code" = 400 ] && grep -q '"invalid_json"' "$body"; then
    echo "warm: $url answers through the Lambda, init completed (400 invalid_json, no LLM call)"
    exit 0
  fi
  case "$code" in
    403 | 504 | 000) ;;
    503)
      if [ "$(code_in "$body")" != service_unavailable ]; then
        echo "503 from the infrastructure, not from the handler:"; cat "$body"; echo; exit 1
      fi
      init_failures=$((init_failures + 1))
      if [ "$init_failures" -ge 3 ]; then
        echo "the init failed 3 times (503 service_unavailable): look for \"init failed\" in $log_group"
        exit 1
      fi ;;
    *) echo "unexpected answer:"; cat "$body"; echo; exit 1 ;;
  esac
  if [ "$SECONDS" -ge "$end" ]; then
    echo "gave up after 3 minutes"; exit 1
  fi
  sleep 10
done
