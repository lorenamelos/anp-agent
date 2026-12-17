#!/usr/bin/env bash
# The CD's plan: wait for ECR's scan on push of one image and print its findings (the JSON
# of describe-image-scan-findings) for `infra/ecr_check.py scan`.
#
#   infra/ecr-scan.sh anp-agent sha256:... > findings.json
#
# Right after a push the scan may not exist yet: on Deploy #2 (run 49911792179),
# DescribeImageScanFindings answered ScanNotFoundException 3 to 4 s after the push. The
# CLI's waiter fails at once on that error (it only knows COMPLETE and FAILED), so this asks
# again every 5 s while the scan does not exist, for up to 3 minutes, and only then calls
# the waiter (every 5 s, 60 times). Any other error fails at once. Messages go to stderr.
set -euo pipefail

repository=$1
digest=$2
limit=${SCAN_APPEAR_SECONDS:-180}
err=$(mktemp)
trap 'rm -f "$err"' EXIT

end=$((SECONDS + limit))
until aws ecr describe-image-scan-findings --repository-name "$repository" \
    --image-id imageDigest="$digest" --query imageScanStatus.status --output text \
    > /dev/null 2> "$err"; do
  if ! grep -q ScanNotFoundException "$err"; then
    cat "$err" >&2; exit 1
  fi
  if [ "$SECONDS" -ge "$end" ]; then
    echo "ECR has no scan of ${digest} after ${limit} s. Is scan on push still on?" \
      "(describe-repositories: imageScanningConfiguration; get-registry-scanning-configuration)" >&2
    exit 1
  fi
  echo "$(date -u +%T) no scan of ${digest} yet" >&2
  sleep "${SCAN_POLL_SECONDS:-5}"
done
# a failed scan ends the waiter; ecr_check.py reports its status
aws ecr wait image-scan-complete --repository-name "$repository" \
  --image-id imageDigest="$digest" || true
aws ecr describe-image-scan-findings --repository-name "$repository" \
  --image-id imageDigest="$digest"
