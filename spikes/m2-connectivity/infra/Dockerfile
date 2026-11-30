# リポジトリルートをビルドコンテキストにする。
FROM --platform=linux/amd64 ghcr.io/astral-sh/uv:0.12.17@sha256:1194b357d63b7bea6c121d8eef5d08d29c26ffbcfc64ec5ebcefd642ea759edb AS uv

FROM --platform=linux/amd64 docker.io/library/python:3.12.13-slim-bookworm@sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af AS builder
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app/spikes/m2-connectivity
COPY --from=uv /uv /usr/local/bin/uv
# 公式 MCP の固定 Git source を uv.lock どおり取得するため、builder だけに git を入れる。
RUN apt-get update \
    && apt-get install --yes --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY spikes/m2-connectivity/pyproject.toml spikes/m2-connectivity/uv.lock ./
RUN python -c "import sys; assert sys.version_info[:3] == (3, 12, 13)" \
    && uv sync --locked --no-dev --no-install-project --python /usr/local/bin/python3.12 \
    && /opt/venv/bin/python -c "from importlib.metadata import distribution; import json; assert json.loads(distribution('analytics-mcp').read_text('direct_url.json'))['vcs_info']['commit_id'] == '7df9ffe45ded970ed5d3950cc035b6556ad31a9f'"

FROM --platform=linux/amd64 docker.io/library/python:3.12.13-slim-bookworm@sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af AS runtime-base
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
# HOME は上書きせず、passwd に専用の home と固定 UID/GID を登録する。
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/app --shell /usr/sbin/nologin app
COPY --from=builder /opt/venv /opt/venv
# 製品Gatewayと上流は同じ検証済みlockを使い、別プロセスの入口を持つ。
FROM runtime-base AS product-gateway
ENV PYTHONPATH=/app/spikes/m2-connectivity
COPY spikes/m2-connectivity/admin_http.py spikes/m2-connectivity/audit_auth.py \
    spikes/m2-connectivity/audit_maintenance.py spikes/m2-connectivity/audit_outbox.py \
    spikes/m2-connectivity/bridge_probe.py spikes/m2-connectivity/credential_provider.py \
    spikes/m2-connectivity/definition_store.py spikes/m2-connectivity/semantic_definitions.py spikes/m2-connectivity/execution_state.py \
    spikes/m2-connectivity/firestore_probe.py spikes/m2-connectivity/ga4_admin.py \
    spikes/m2-connectivity/ga4_connector.py spikes/m2-connectivity/gateway_application.py \
    spikes/m2-connectivity/gateway_mcp.py spikes/m2-connectivity/google_oidc.py \
    spikes/m2-connectivity/identity_core.py spikes/m2-connectivity/mutation_executor.py \
    spikes/m2-connectivity/oauth_core.py spikes/m2-connectivity/oauth_flows.py \
    spikes/m2-connectivity/oauth_http.py spikes/m2-connectivity/oauth_policy.py \
    spikes/m2-connectivity/oauth_registration.py spikes/m2-connectivity/oauth_store.py \
    spikes/m2-connectivity/operation_store.py spikes/m2-connectivity/registration_profiles.py \
    spikes/m2-connectivity/runtime_credentials.py spikes/m2-connectivity/tool_contracts.py \
    spikes/m2-connectivity/upstream_http.py \
    /app/spikes/m2-connectivity/
COPY spikes/m2-connectivity/fixed_*.py spikes/m2-connectivity/company_resources.py spikes/m2-connectivity/bigquery_*.py /app/spikes/m2-connectivity/
COPY spikes/m2-connectivity/upstream-manifest.json /app/spikes/m2-connectivity/upstream-manifest.json
COPY schemas/*.json /app/schemas/
COPY apps/gateway/*.py /app/apps/gateway/
COPY apps/gateway/admin_assets/ /app/apps/gateway/admin_assets/
USER 10001:10001
EXPOSE 8080
CMD ["python", "/app/apps/gateway/main.py"]

FROM runtime-base AS product-upstream
COPY spikes/m2-connectivity/upstream_runtime.py spikes/m2-connectivity/upstream_health.py /app/upstream/
USER 10001:10001
CMD ["python", "/app/upstream/upstream_runtime.py"]
