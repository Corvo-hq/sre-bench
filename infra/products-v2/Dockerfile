ARG PRODUCT=opensre
ARG PRODUCT_SOURCE
ARG PRODUCT_REVISION
FROM node:24.21.0-bookworm-slim@sha256:d6aa754f16b3197301076f047b5def2f02ea1dbbc2ca920407d46d7ec7f87b20 AS node
FROM golang:1.26.11-bookworm@sha256:ea47ee45f1284d60f9cc09cb2c3bb4f508c256b640bd8bb30342ff13d1adcb52 AS go
FROM registry.k8s.io/kubectl:v1.36.4@sha256:b8d523e7b8cdc5e3caa0f8891ee9f504abf137dec786e6e0ddd33e4f272c2f13 AS kubectl

FROM python:3.13.9-bookworm@sha256:4f26056fb6ace322265b99c8441e7adae065a56720432e4e722ca921217a68e3 AS source
ARG PRODUCT
ARG PRODUCT_SOURCE
ARG PRODUCT_REVISION
COPY demo_products/versions.py /tmp/product-sources.py
RUN set -eu; \
    python3 /tmp/product-sources.py "$PRODUCT" > /tmp/product-source; \
    read -r url revision < /tmp/product-source; \
    test "$url" = "$PRODUCT_SOURCE"; \
    test "$revision" = "$PRODUCT_REVISION"; \
    git init -q /src; \
    git -C /src fetch --depth=1 "$url" "$revision"; \
    git -C /src checkout --detach FETCH_HEAD; \
    test "$(git -C /src rev-parse HEAD)" = "$revision"; \
    mkdir -p /opt/product/bin; \
    cp /tmp/product-source /opt/product/source.txt
WORKDIR /src

FROM source AS opensre
RUN pip install --no-cache-dir uv==0.13.0 \
 && UV_PROJECT_ENVIRONMENT=/opt/product/venv uv sync --locked --no-dev --no-editable \
 && /opt/product/venv/bin/opensre --json ask --help >/dev/null

FROM source AS holmesgpt
ARG TARGETARCH
COPY --from=kubectl /bin/kubectl /opt/product/bin/kubectl
COPY infra/products-v2/jq.sha256 /tmp/jq.sha256
RUN set -eu; \
    cd /tmp; \
    jq_artifact="jq-linux-$TARGETARCH"; \
    curl -fsSL "https://github.com/jqlang/jq/releases/download/jq-1.8.1/$jq_artifact" -o "$jq_artifact"; \
    grep -F "  $jq_artifact" jq.sha256 | sha256sum --check -; \
    install -m 0755 "$jq_artifact" /opt/product/bin/jq; \
    /opt/product/bin/jq --version
RUN pip install --no-cache-dir uv==0.13.0 poetry==2.2.1 poetry-plugin-export==1.9.0 \
 && poetry export --only main --format=requirements.txt --output=/tmp/holmes-requirements.txt \
 && python3 -m venv /opt/product/venv \
 && uv pip install --python /opt/product/venv/bin/python --no-deps --require-hashes -r /tmp/holmes-requirements.txt \
 && uv pip install --python /opt/product/venv/bin/python --no-deps . \
 && /opt/product/venv/bin/holmes investigate alertmanager --help >/dev/null

FROM source AS signoz-agent
ARG TARGETARCH
COPY --from=go /usr/local/go /usr/local/go
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /opt/npm
ENV PATH="/usr/local/go/bin:${PATH}" GOTOOLCHAIN=local CGO_ENABLED=0
RUN go mod verify \
 && go build -mod=readonly -buildvcs=true -trimpath -o /opt/product/bin/signoz-mcp-server ./cmd/server \
 && go version -m /opt/product/bin/signoz-mcp-server > /opt/product/mcp-build.txt \
 && grep -F "vcs.revision=$(git rev-parse HEAD)" /opt/product/mcp-build.txt \
 && /opt/product/bin/signoz-mcp-server --version \
 && install -m 0755 /usr/local/bin/node /opt/product/bin/node
COPY infra/products-v2/claude-code/package*.json /opt/product/claude-code/
# Use the lockfile's platform binary directly, without the wrapper's postinstall.
RUN set -eu; \
    case "$TARGETARCH" in amd64) claude_arch=x64 ;; arm64) claude_arch=arm64 ;; *) exit 1 ;; esac; \
    node /opt/npm/bin/npm-cli.js --prefix /opt/product/claude-code ci --ignore-scripts --omit=dev --no-audit --no-fund; \
    ln -s "../claude-code/node_modules/@anthropic-ai/claude-code-linux-$claude_arch/claude" /opt/product/bin/claude; \
    DISABLE_AUTOUPDATER=1 /opt/product/bin/claude --version | grep -E '^2[.]1[.]337([[:space:]]|$)'
COPY infra/products-v2/signoz-mcp-readonly.py /opt/product/bin/signoz-mcp-readonly.py

FROM ${PRODUCT} AS built
FROM python:3.13.9-slim-bookworm@sha256:b685a4fa58bb19d1814d78a1ec0f0208f351452724f78b20212c984d6e124a34
ARG PRODUCT_SOURCE
ARG PRODUCT_REVISION
LABEL org.opencontainers.image.source="$PRODUCT_SOURCE" \
      org.opencontainers.image.revision="$PRODUCT_REVISION"
COPY --from=built /opt/product /opt/product
ENV PATH="/opt/product/venv/bin:/opt/product/bin:/opt/product/claude-code/node_modules/.bin:${PATH}" \
    HOME=/tmp \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
USER 65532:65532
