#!/usr/bin/env bash
# After a deploy, after infra/warm.sh: one real question through the API, the way a client
# asks it (API key, usage plan, API Gateway, Lambda, Anthropic). It costs about US$ 0.0007.
# Passes on a 200 with status "answered" whose request-log line carries the expected
# agent_commit: the digest proves the image, agent_commit proves the configuration that runs
# it (docs/adr/0005-continuous-delivery.md).
#
#   EXPECTED_COMMIT=abc1234 infra/ask-check.sh
#   STACK=anp-agent AWS_REGION=us-east-1 QUESTION="..." EXPECTED_COMMIT=abc1234 \
#     infra/ask-check.sh
#   REQUEST_ID=<id> EXPECTED_COMMIT=abc1234 infra/ask-check.sh
#     (re-reads the log of a question of the last 24 h: no question, no cost)
#
# The API key's value goes to a temporary header file (mode 600, removed on exit), masked
# first in GitHub Actions, as in warm.sh. It asks once: a second attempt would be a second
# paid question. The request-log line can take a few seconds to reach CloudWatch, so the log
# is read for up to 90 s.
# With GITHUB_STEP_SUMMARY set (in CI), the results also go to the job's summary.
set -euo pipefail

expected=${EXPECTED_COMMIT:?set EXPECTED_COMMIT to the short commit that should be live}
stack=${STACK:-anp-agent}
region=${AWS_REGION:-us-east-1}
question=${QUESTION:-Quanto Búzios produziu em setembro de 2026?}
summary=${GITHUB_STEP_SUMMARY:-/dev/null}

output() {
  aws cloudformation describe-stacks --region "${region}" --stack-name "${stack}" \
    --query "Stacks[0].Outputs[?OutputKey=='${1}'].OutputValue" --output text
}
url=$(output AskUrl)
key_id=$(output ApiKeyId)
log_group=$(output LogGroupName)

header=$(mktemp)
body=$(mktemp)
trap 'rm -f "${header}" "${body}"' EXIT
chmod 600 "${header}"
key=$(aws apigateway get-api-key --region "${region}" --api-key "${key_id}" --include-value \
  --query value --output text)
if [ "${GITHUB_ACTIONS:-}" = true ]; then echo "::add-mask::${key}"; fi
printf 'x-api-key: %s\n' "${key}" > "${header}"
unset key

fail() {
  echo "ask-check: ${1}"
  echo "❌ Real question: ${1}" >> "${summary}"
  exit 1
}

# json FILE KEY...: a value from a JSON file, or nothing
json() {
  python3 -c 'import json, sys
try:
    v = json.load(open(sys.argv[1]))
    for k in sys.argv[2:]:
        v = v[k]
    print(v)
except Exception:
    pass' "$@"
}

if [ -n "${REQUEST_ID:-}" ]; then
  started_ms=$(( ($(date +%s) - 86400) * 1000 ))
  request_id=${REQUEST_ID} code=- status="(not asked: REQUEST_ID)"
  echo "re-reading the log of ${request_id}"
else
  started_ms=$(( ($(date +%s) - 60) * 1000 ))
  sleep 2  # warm.sh's last request: stay under the throttle (1 request/s, burst 2)
  payload=$(python3 -c 'import json, sys; print(json.dumps({"question": sys.argv[1]}))' \
    "${question}")
  code=$(curl -sS -m 40 -o "${body}" -w '%{http_code}' -X POST "${url}" -H @"${header}" \
    -H 'content-type: application/json' -d "${payload}" || echo 000)
  status=$(json "${body}" status)
  request_id=$(json "${body}" request_id)
  echo "HTTP ${code}, status ${status:-none}, request_id ${request_id:-none}"
  if [ "${code}" != 200 ] || [ "${status}" != answered ]; then
    echo "answer:"; cat "${body}"; echo
    fail "HTTP ${code}, status ${status:-none} (expected 200 answered)"
  fi
fi

# messages FILTER: the messages of the matching log events, as a JSON list. With --output json
# the CLI joins the pages before it applies the query; with --output text it applies it to
# each page, and an empty page prints "None".
messages() {
  aws logs filter-log-events --region "${region}" --log-group-name "${log_group}" \
    --start-time "${started_ms}" --filter-pattern "${1}" --query 'events[].message' \
    --output json
}

# first FILE: the first message of such a list, or nothing
first() {
  python3 -c 'import json, sys
found = json.load(open(sys.argv[1]))
print(found[0].rstrip("\n") if found else "", end="")' "${1}"
}

found=$(mktemp)
line=$(mktemp)
trap 'rm -f "${header}" "${body}" "${found}" "${line}"' EXIT
end=$((SECONDS + 90))
until messages "{ \$.request_id = \"${request_id}\" }" > "${found}" \
    && first "${found}" > "${line}" && [ -s "${line}" ]; do
  if [ "${SECONDS}" -ge "${end}" ]; then
    fail "no request-log line for ${request_id} in ${log_group} after 90 s"
  fi
  sleep 5
done

commit=$(json "${line}" agent_commit)
logged_status=$(json "${line}" status)
usd=$(json "${line}" usd)
usd=$(python3 -c 'import sys; print(f"{float(sys.argv[1]):.6f}")' "${usd}" 2>/dev/null \
  || echo "${usd}")
seconds=$(json "${line}" latency_s total)
llm_calls=$(json "${line}" counts llm_calls)
tool_calls=$(json "${line}" counts tool_calls)
report=$(messages "\"REPORT RequestId: ${request_id}\"" > "${found}" && first "${found}" \
  || true)
echo "request log: agent_commit ${commit:-none}, status ${logged_status}, US\$ ${usd}," \
  "${seconds} s, ${llm_calls} LLM calls, ${tool_calls} tool calls"
echo "${report}"

{
  echo "### Real question"
  echo
  echo "| | |"
  echo "|---|---|"
  echo "| Question | ${question} |"
  echo "| Answer | HTTP ${code}, \`${status}\` |"
  echo "| request_id | \`${request_id}\` |"
  echo "| agent_commit in the request log | \`${commit:-none}\` (expected \`${expected}\`) |"
  echo "| Time, cost | ${seconds} s, US\$ ${usd}, ${llm_calls} LLM calls, ${tool_calls} tool calls |"
  echo "| Lambda | \`$(echo "${report}" | tr '\t' ' ' | sed 's/^REPORT RequestId: [^ ]* *//')\` |"
} >> "${summary}"

if [ "${commit}" != "${expected}" ]; then
  fail "the request log says agent_commit ${commit:-none}, expected ${expected}"
fi
echo "✅ The function answers with commit \`${expected}\`." >> "${summary}"
echo "ask-check: answered by ${expected}"
