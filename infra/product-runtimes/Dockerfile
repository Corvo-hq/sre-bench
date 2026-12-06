ARG PRODUCT=opensre
FROM node:24.21.0-bookworm-slim@sha256:d6aa754f16b3197301076f047b5def2f02ea1dbbc2ca920407d46d7ec7f87b20 AS node
FROM golang:1.26.11-bookworm@sha256:ea47ee45f1284d60f9cc09cb2c3bb4f508c256b640bd8bb30342ff13d1adcb52 AS go

FROM python:3.13.9-bookworm@sha256:4f26056fb6ace322265b99c8441e7adae065a56720432e4e722ca921217a68e3 AS source
ARG PRODUCT
COPY demo_products/versions.py /opt/runner/demo_products/versions.py
RUN set -eu; \
    set -- $(python3 /opt/runner/demo_products/versions.py "$PRODUCT"); \
    git init -q /src; git -C /src fetch --depth=1 "$1" "$2"; \
    git -C /src checkout --detach FETCH_HEAD; \
    test "$(git -C /src rev-parse HEAD)" = "$2"
COPY demo_products/holmes_entry.py /opt/runner/demo_products/holmes_entry.py
WORKDIR /src

FROM source AS opensre
RUN pip install --no-cache-dir uv==0.13.0 \
 && UV_PROJECT_ENVIRONMENT=/opt/product/venv uv sync --locked --no-dev --no-editable \
 && python3 /opt/runner/demo_products/versions.py opensre /src

FROM source AS nuphos-claude
COPY --from=node /usr/local/bin/node /opt/product/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /opt/npm
ENV PATH="/opt/product/bin:$PATH"
WORKDIR /opt/product/acp
RUN cp /src/apps/runtime/image/claude-agent-acp/* . \
 && cp /src/apps/runtime/image/runtime-defaults.mjs /src/apps/runtime/image/reply-image-stream.mjs /src/apps/runtime/image/reply-images.mjs \
       /src/apps/runtime/image/session-home.mjs /src/apps/runtime/image/mcp-bridge-config.mjs \
       /src/apps/runtime/image/process-death.mjs /src/apps/runtime/image/native-question.mjs ..
RUN node /opt/npm/bin/npm-cli.js ci --omit=dev --ignore-scripts
RUN node patch-adapter.mjs node_modules/@agentclientprotocol/claude-agent-acp/dist/acp-agent.js \
 && rm -rf node_modules/@anthropic-ai/claude-agent-sdk-linux-*-musl \
 && ln -s "/opt/product/acp/node_modules/@anthropic-ai/claude-agent-sdk-linux-$(node -p process.arch)/claude" /opt/product/bin/claude \
 && test -x /opt/product/bin/claude \
 && python3 /opt/runner/demo_products/versions.py nuphos-claude /src

FROM source AS signoz-agent
COPY --from=go /usr/local/go /usr/local/go
ENV PATH="/usr/local/go/bin:$PATH" GOTOOLCHAIN=local CGO_ENABLED=0
RUN go mod verify \
 && go build -mod=readonly -buildvcs=true -trimpath -o /opt/product/bin/signoz-mcp-server ./cmd/server \
 && python3 /opt/runner/demo_products/versions.py signoz-agent /src

FROM source AS holmesgpt
RUN pip install --no-cache-dir uv==0.13.0 poetry==2.2.1 poetry-plugin-export==1.9.0 \
 && poetry export --only main --format=requirements.txt --output=/tmp/holmes-requirements.txt \
 && python3 -m venv /opt/product/venv \
 && uv pip install --python /opt/product/venv/bin/python --no-deps --require-hashes -r /tmp/holmes-requirements.txt \
 && uv pip install --python /opt/product/venv/bin/python --no-deps . \
 && python3 /opt/runner/demo_products/versions.py holmesgpt /src

FROM ${PRODUCT} AS built
FROM python:3.13.9-slim-bookworm@sha256:b685a4fa58bb19d1814d78a1ec0f0208f351452724f78b20212c984d6e124a34
COPY --from=built /opt/product /opt/product
COPY demo_products /opt/runner/demo_products
COPY product-worker.py /opt/runner/product-worker.py
USER 65532:65532
