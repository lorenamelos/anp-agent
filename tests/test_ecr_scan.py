"""infra/ecr-scan.sh, against a fake `aws` on PATH: it waits while ECR's scan on push does not
exist yet (Deploy #2, run 49911792179), calls the waiter only once the scan exists, gives up
with a clear message, and fails at once on any other error."""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra" / "ecr-scan.sh"
DIGEST = "sha256:" + "a" * 64
FINDINGS = {"imageScanStatus": {"status": "COMPLETE"}, "imageScanFindings": {"findings": []}}

# Logs each call; describe-image-scan-findings fails with $FAKE_ERROR for the first $MISSES
# calls, then answers.
FAKE_AWS = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$2" in
  wait) exit 0 ;;
  describe-image-scan-findings)
    n=$(grep -c describe-image-scan-findings "$FAKE_LOG")
    if [ "$n" -le "$MISSES" ]; then
      echo "An error occurred ($FAKE_ERROR) when calling the DescribeImageScanFindings operation" >&2
      exit 254
    fi
    case "$*" in *--query*) echo COMPLETE ;; *) cat "$FAKE_FINDINGS" ;; esac ;;
esac
"""


def run(tmp_path, misses, error="ScanNotFoundException", appear_seconds="180"):
    fake = tmp_path / "bin" / "aws"
    fake.parent.mkdir()
    fake.write_text(FAKE_AWS)
    fake.chmod(0o755)
    findings = tmp_path / "findings.json"
    findings.write_text(json.dumps(FINDINGS))
    log = tmp_path / "calls.log"
    log.touch()
    env = {**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}", "FAKE_LOG": str(log),
           "FAKE_FINDINGS": str(findings), "FAKE_ERROR": error, "MISSES": str(misses),
           "SCAN_POLL_SECONDS": "0", "SCAN_APPEAR_SECONDS": appear_seconds}
    out = subprocess.run([str(SCRIPT), "anp-agent", DIGEST], env=env, capture_output=True,
                         text=True, timeout=60, check=False)
    return out, [line.split()[1] for line in log.read_text().splitlines()]


def test_it_waits_for_the_scan_to_exist_then_calls_the_waiter(tmp_path):
    out, calls = run(tmp_path, misses=2)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == FINDINGS
    assert calls == ["describe-image-scan-findings"] * 3 + [
        "wait", "describe-image-scan-findings"]
    assert out.stderr.count("no scan of") == 2


def test_it_gives_up_with_a_clear_message(tmp_path):
    out, calls = run(tmp_path, misses=1000, appear_seconds="0")
    assert out.returncode == 1
    assert f"ECR has no scan of {DIGEST} after 0 s. Is scan on push still on?" in out.stderr
    assert "wait" not in calls and out.stdout == ""


def test_any_other_error_fails_at_once(tmp_path):
    out, calls = run(tmp_path, misses=1, error="AccessDeniedException")
    assert out.returncode == 1
    assert "AccessDeniedException" in out.stderr
    assert calls == ["describe-image-scan-findings"]
