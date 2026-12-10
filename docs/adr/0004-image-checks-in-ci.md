# ADR 0004: image checks in CI

Status: accepted, 2026-12-09.

## Context

CI tested the Python code (`test`) and the agent's behaviour (`gate`, ADR 0001), not the
image that goes to AWS.
- PRs #7 and #8 changed only the `Dockerfile`. The evals gate passed without running a case,
  and the image was checked only on the maintainer's machine, with the runtime interface
  emulator (RIE).
- A scan is valid for the day it ran (ADR 0003, "Vulnerabilities in the image"). The image
  of PR #7 had 38 findings that its first scan could not see: the database changed, not the
  packages. ECR's scan on push looks at each image once.
- ECR's basic scanning sees only OS packages. The Python side was audited once, by hand.

## Decision

**A workflow, `.github/workflows/image.yml`, builds the image, smoke-tests it and scans it.**
No secret, no AWS credential, no Anthropic call.

### When it runs

- **Pull requests to `main`** that touch the image or its checks: `Dockerfile`,
  `.dockerignore`, `src/`, `vendor/`, `.gitmodules`, `uv.lock`, `pyproject.toml`,
  `.trivyignore.yaml`, `infra/image-smoke.sh`, `infra/scan_summary.py`, the workflow.
  `README.md` and `LICENSE` go into the image too, but change only package metadata; the
  weekly run covers them.
- **Every Monday at 06:17 UTC**, on `main`, and **by hand** (`workflow_dispatch`).
- **`image-gate` is the required check**, as `gate` is for the evals:
  - green when nothing relevant changed, or when the image job passed;
  - red when `changes` failed, or when the image job failed or was cancelled.
  - A required check that a path filter skips would stay pending forever.
  - It is a separate workflow from the evals: a red image is not an evals failure, and the
    image checks need neither the key nor the `evals` Environment. Fork PRs run it too.

### Build

- `ubuntu-24.04-arm`: native arm64, as on Lambda, no emulation. Free for public
  repositories.
- **The same build as `sam build`.** The template passes no `DockerBuildArgs`, and the
  workflow passes no build argument, target or Dockerfile: both take the `Dockerfile`'s
  pinned defaults (base and uv by digest, `AL2023_RELEASE`, `DATASET_COMMIT`).
  `tests/test_image_ci.py` fails if either side starts passing one.
- Layer cache in the GitHub Actions cache (`type=gha`, `mode=max`). Pull requests read
  `main`'s cache. The weekly and manual runs build with no cache, which also proves the
  image still builds from scratch (PyPI, the dataset's commit on the Hub, the AL2023
  snapshot), and refresh the cache for the PRs.

### Smoke test (`infra/image-smoke.sh`, also runs locally)

The image runs as on Lambda: `--read-only --tmpfs /tmp`, the base image's RIE. And with
**`--network none`**: no call can reach Anthropic or AWS, whatever the code does. The
requests are sent from inside the container (`docker exec … curl`).

| Check | How |
|---|---|
| 400 `invalid_json`, 400 `empty_body`, 413 `question_too_long` | three API Gateway events |
| The init completed | no `init failed` in the log, and anp-mcp still running: it stops if its warm-up query fails, so running means it read the data |
| The init time | the first invocation, init included, under 10 s (Lambda's limit for the init phase) |
| Nothing written | `docker diff` empty, `/tmp` empty |
| Imports and data | `import anp_agent.aws_lambda, anp_mcp.server` and a duckdb count on the parquet |
| The init fails closed | the same image with no key: 503 `service_unavailable` to an invalid body, and `init failed` in the log |

Since PR #12 the handler checks the service before the body: a failed init answers 503 to
any request. So the three 400/413 answers also prove the init completed, and the no-key
case proves the opposite path. Before, they came first and would have passed with a broken
init; the anp-mcp check stays as a direct proof.

The no-key container sets no SSM parameter, so boto3 is never called; it runs with
`--network none` and `AWS_EC2_METADATA_DISABLED=true` all the same. Its 503 comes in about
0.7 s (the init fails in 0.4–0.6 s). The smoke step has a 5-minute timeout.

The 10 s ceiling catches only gross regressions: the runner has 4 vCPUs, Lambda at 1024 MB
about 0.58. The first invocation takes 2.7 s on the runner, 1.4 s locally (Apple Silicon).

**The key.** The init needs one, and the smoke test passes a placeholder
(`ANTHROPIC_API_KEY=ci-smoke-placeholder`) that nothing ever sends. To make this safe, the
init got stricter:
- `ANP_AGENT_API_KEY_PARAMETER` set (Lambda): the key comes from SSM, and
  `ANTHROPIC_API_KEY` is ignored. An empty parameter fails the init.
- Not set (local runs, CI): the key is `ANTHROPIC_API_KEY`.
- Neither: the init fails with `ConfigError: no Anthropic key: set
  ANP_AGENT_API_KEY_PARAMETER … or ANTHROPIC_API_KEY`, and the function answers 503.
  Before, a function without the parameter started healthy and failed only at the first
  question, with a 502 from Anthropic.
- `infra/template.yaml` never names `ANTHROPIC_API_KEY` (a test checks it).

### Scan

**Trivy**, the binary, not the action.
- It reads both the Amazon Linux 2023 packages (ALAS advisories) and the Python packages in
  the image (their `.dist-info`, against GitHub's advisory database), and also Go binaries
  such as the RIE.
- **Supply chain.** On 2026-03-19, `aquasecurity/trivy-action` had almost all its tags
  rewritten with a credential stealer, and the v0.69.4 binary was affected
  (CVE-2026-33634, GHSA-69fq-xp46-6x23). So:
  - no action: the release tarball, version `0.76.2`, with its SHA-256 fixed in the
    workflow and checked with `sha256sum -c`;
  - that hash comes from the release's checksums file, whose sigstore signature was
    verified with cosign against the aquasecurity/trivy release workflow;
  - the job has nothing to steal: no secret, `contents: read`, no persisted token.
  - To move to a newer version: download, verify the signature, update both lines.
- **The vulnerability database** is downloaded fresh on every run (about 10 s, from
  `mirror.gcr.io`, with GitHub's registry as fallback); its date is in the job summary.
  It is not cached: a PR's cache is not shared with other PRs, so a cache would rarely hit.
- Grype covers the same packages. Trivy was chosen because the rule below is built in
  (`--ignore-unfixed`) and its exceptions file has an expiry date built in.

**The rule.** The job fails on **HIGH or CRITICAL findings with a fixed version**. Findings
without a fix, and lower severities, are recorded only:
- the job summary lists every finding, the failing ones first, and the database's date;
- the JSON report is an artifact for 30 days.

The gate is Trivy's own (`--severity HIGH,CRITICAL --ignore-unfixed --exit-code 1`);
`infra/scan_summary.py` only renders the summary.

**`pip-audit` is no longer needed.** The scan covers the Python packages actually in the
image, on every run, not the lock's export once. Neither covers anp-mcp, which is vendored
and not on PyPI.

**Exceptions** go in `.trivyignore.yaml`, one entry per CVE and package, with a statement,
the day it was added and `expired_at` at most 90 days later (`tests/test_image_ci.py`).
When it expires, Trivy reports the finding again and the job turns red. The file is empty.

### Weekly run

It finds what the database learned after the image was pushed, with no AWS credential: it
rebuilds `main` and scans it.
- **The content matches the image in ECR** when `main` is what is deployed: every input is
  pinned. **The digest does not:** file times, the rpm database rewritten by the upgrade,
  and the builders (buildx here, `sam build`'s on the maintainer's machine) all change it.
  So digests are not compared.
- Until deploys run from `main` (PR #10), production can lag behind `main`. The weekly run
  scans `main`.
- **How a finding reaches the maintainer:** the workflow fails, and GitHub emails whoever
  last changed the cron line. No issue is opened, so no `issues: write`.
- **What to do** is in the failed job's summary: the `AL2023_RELEASE` in the `Dockerfile`
  and the newest release (from `releasemd.xml`); the base image's pinned digest and the
  current one; `uv lock --upgrade-package` for a Python package. The OS case is PR #8's
  one-line PR.
- **GitHub disables scheduled workflows** in a public repository after 60 days without
  activity, and says so by email. Re-enable it in the Actions tab.

### What it found on its first run

The image of `main` (`ecf72aa`, 0 findings in ECR's scan) had **5 HIGH findings with a fix
in Python packages**, which ECR's scan does not see: urllib3 2.7.0, msgpack 1.1.2 and
setuptools 70.3.0, vendored inside the **base image's pip** (`pip/_vendor`).
- The final stage was the base image plus a `COPY` of the build stage's `site-packages` on
  top. A `COPY` merges: it kept the base's pip and the metadata of the base's older boto3
  and botocore (1.43.127, beside the installed 1.44.18).
- Nothing at run time uses pip. The build stage now uninstalls it, and the final stage
  deletes the base's `site-packages` before the `COPY`. The build stage's copy still has
  what the runtime needs (`awslambdaric`).
- After the change: no HIGH or CRITICAL with a fix; the smoke test passes.

## Alternatives

| Decision | Chosen | Alternative, and when it becomes worth it |
|---|---|---|
| Required check | `image-gate`, own workflow | **The evals `gate`:** one check fewer, but it mixes a free check with a paid one, and its fork and key logic. |
| Runner | `ubuntu-24.04-arm` | **x86 + QEMU:** 3–5× slower to build. Only if ARM runners were unavailable. |
| Scanner | Trivy binary, checksum pinned | **Grype:** same coverage, no expiry on exceptions. **trivy-action:** pinned by SHA would be safe, but it adds a layer of scripts for nothing. |
| Notification | Workflow failure (email) | **An issue opened by the workflow:** needs `issues: write`. Worth it with more than one maintainer. |
| Updates | By hand, guided by the summary | **Renovate:** PRs for the base digest, the uv digest and `AL2023_RELEASE` (a regex manager). Worth a PR after the deploy is automated (PR #10). |

## Consequences

- The ruleset requires `test`, `gate` and `image-gate`.
- Measured on PR #9, the image job's wall time:

  | Run | Build | Smoke | Scan + gate | Job |
  |---|---|---|---|---|
  | PR, cold cache | 83 s | 5 s | 20 s | 2 min 11 s |
  | PR, warm cache | 57 s | 5 s | 21 s | 1 min 43 s |
  | Manual, no cache (as the weekly run) | 86 s | 5 s | 21 s | 2 min 12 s |

  A PR that does not touch the image: `changes` and `image-gate`, seconds.
- Free: standard runners, ARM included, cost nothing in public repositories.
- A finding can fail a PR that did not cause it: the database moved. That is the point; the
  summary says what to change.
- A PR that edits `image.yml` runs its own version of it, so it could weaken the gate.
  Review it as such.

**Left out:**
- Pushing to ECR and deploying: PR #10 (OIDC, Environment `production`).
- Comparing with the image in production: needs a credential (PR #10), and the digests
  would differ anyway; a comparison would be of package lists (SBOM).
- Image signing and SBOM attestations: with the push, in PR #10 or later.
- Automatic updates (Renovate): a later PR, see the alternatives.
