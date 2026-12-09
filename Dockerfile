# syntax=docker/dockerfile:1
# The anp-agent Lambda image (arm64): the agent, anp-mcp and the dataset snapshot, offline.
# Built by `sam build` (infra/template.yaml); docs/adr/0003-serving-on-aws.md.

ARG BASE=public.ecr.aws/lambda/python:3.13@sha256:35ed88703c369b1c3cb08485bbb10dd3afee93b950023f0a22f997d1897a30db
ARG UV=ghcr.io/astral-sh/uv:0.12.13@sha256:b485bd65cc2cf1c9a93b3554012c9c3778cf7b1b5fd3d3096ce9e1226c97e1e6

FROM ${UV} AS uv

FROM ${BASE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON=/var/lang/bin/python3.13 UV_SYSTEM_PYTHON=1 UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 UV_LINK_MODE=copy
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
# Locked third-party dependencies, with hashes. anp-mcp comes from the vendored submodule
# below (same commit as the lock's tag, tests/test_vendor_pin.py): no git in the build.
RUN uv export --frozen --no-dev --group aws --no-emit-project --no-emit-package anp-mcp \
        -o /tmp/requirements.txt \
    && uv pip install -r /tmp/requirements.txt
COPY vendor/anp-mcp vendor/anp-mcp
COPY src src
# pip is not needed at run time (uv installs), and its vendored packages (urllib3, msgpack,
# setuptools) lag behind their fixes: scanners report them (docs/adr/0004).
RUN uv pip install --no-deps ./vendor/anp-mcp . \
    && uv pip uninstall pip \
    && python -c "import anp_agent.aws_lambda, anp_mcp.server"

# The dataset at a pinned commit (tag v2026.09), read by anp-mcp from ANP_MCP_DATA_DIR: no
# Hub client, cache or network at run time.
ARG DATASET_REPO=lorenamelos/anp-oil-production
ARG DATASET_COMMIT=e83bdcfbc2b4507cfca910c9ad045ff5a624dc2c
RUN python -c "import sys; from huggingface_hub import hf_hub_download; \
[hf_hub_download(sys.argv[1], f, repo_type='dataset', revision=sys.argv[2], \
local_dir='/opt/anp-data') for f in sys.argv[3:]]" \
        "${DATASET_REPO}" "${DATASET_COMMIT}" \
        field_group_month.parquet national_check.csv field_groups.csv \
    && rm -rf /opt/anp-data/.cache && ls -l /opt/anp-data

FROM ${BASE}
# The OS packages, upgraded to a fixed Amazon Linux 2023 release: a frozen snapshot of the
# repository, so the build stays reproducible. The Lambda base image lags behind the fixes
# (ADR 0003, "Vulnerabilities in the image"). For each round of fixes, move the release to
# the newest one (what https://cdn.amazonlinux.com/al2023/core/mirrors/latest/ points to).
ARG AL2023_RELEASE=2023.12.20261109
RUN microdnf --releasever=${AL2023_RELEASE} -y upgrade \
    && microdnf clean all \
    && rpm -q system-release
ARG DATASET_COMMIT=e83bdcfbc2b4507cfca910c9ad045ff5a624dc2c
LABEL org.opencontainers.image.source="https://github.com/lorenamelos/anp-agent" \
      anp.dataset.revision="${DATASET_COMMIT}"
# The build stage's site-packages replaces the base image's, it is not merged into it: a COPY
# on top would keep the base's pip and the metadata of older boto3 and botocore. It still
# has what the base had and the runtime needs (awslambdaric).
RUN rm -rf /var/lang/lib/python3.13/site-packages
COPY --from=build /var/lang/lib/python3.13/site-packages /var/lang/lib/python3.13/site-packages
COPY --from=build /opt/anp-data /opt/anp-data
COPY vendor/anp-mcp/evals/pricing.yaml ${LAMBDA_TASK_ROOT}/pricing.yaml
# Only /tmp is writable on Lambda.
ENV ANP_MCP_DATA_DIR=/opt/anp-data \
    ANP_AGENT_PRICING=${LAMBDA_TASK_ROOT}/pricing.yaml \
    HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 \
    HOME=/tmp PYTHONDONTWRITEBYTECODE=1
CMD ["anp_agent.aws_lambda.handler"]
