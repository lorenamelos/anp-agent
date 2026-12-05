#!/usr/bin/env bash
# After a deploy: warm one execution environment and check the whole path (API key, usage
# plan, API, Lambda init) without calling the Anthropic API. It sends a body that is not
# JSON: the function goes through its init (SSM, imports, anp-mcp) and answers 400
# invalid_json before any LLM call.
#
#   infra/warm.sh                      # the stack in samconfig.toml: anp-agent, us-east-1
#   STACK=anp-agent AWS_REGION=us-east-1 infra/warm.sh
#
# The API key's value goes to a temporary header file (mode 600, removed on exit), never to
# the terminal or the command line. It retries, for up to 3 minutes:
#   403  a new key takes about a minute to reach the usage plan;
#   504  the first cold start of a new image can pass API Gateway's 29 s (ADR 0003).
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

header=$(mktemp)
body=$(mktemp)
trap 'rm -f "$header" "$body"' EXIT
chmod 600 "$header"
printf 'x-api-key: %s\n' "$(aws apigateway get-api-key --region "$region" --api-key "$key_id" \
  --include-value --query value --output text)" > "$header"

end=$((SECONDS + 180))
while true; do
  code=$(curl -sS -m 40 -o "$body" -w '%{http_code}' -X POST "$url" -H @"$header" \
    -H 'content-type: application/json' -d '{not json' || echo 000)
  echo "$(date -u +%T) HTTP $code"
  if [ "$code" = 400 ] && grep -q '"invalid_json"' "$body"; then
    echo "warm: $url answers through the Lambda (400 invalid_json, no LLM call)"
    exit 0
  fi
  case "$code" in
    403 | 504 | 000) ;;
    *) echo "unexpected answer:"; cat "$body"; echo; exit 1 ;;
  esac
  if [ "$SECONDS" -ge "$end" ]; then
    echo "gave up after 3 minutes"; exit 1
  fi
  sleep 10
done
